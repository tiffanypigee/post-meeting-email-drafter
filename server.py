#!/usr/bin/env python3
"""Post-KO Email Drafting server - serves the UI and proxies Claude API calls."""
import os, re, json, sys, pathlib, subprocess, time

HERE         = pathlib.Path(__file__).parent
HTML         = HERE / "ko_email.html"
PROMPTS_DIR  = HERE / "prompts"
KEY_FILE     = HERE / ".apikey"
DRAFTS_FILE  = HERE / "drafts.json"
QR_FILE_BASE = HERE / "qr"   # actual file is qr.png / qr.jpg / qr.svg etc.
PORT         = 8768

# Salesforce proxy (same pattern as ~/your-dashboard/crm_query.py)
SF_PROXY_URL = "https://crm-proxy.internal.example.com"
SF_USER_ID   = "00500000XXXXXXXXXX"  # Casey's SF user id
_sf_cache    = {"ts": 0, "clients": []}
SF_CACHE_TTL = 600  # 10 min — clients in handoff stage change slowly

# Chorus (vendored chorus_grader package + .chorus_token file)
CHORUS_TOKEN_FILE = HERE / ".chorus_token"
TIFFANY_EMAIL     = "me@example.com"

# ── Drafts history (local JSON store) ─────────────────────────────────────────
def _load_drafts():
    if not DRAFTS_FILE.exists():
        return []
    try:
        return json.loads(DRAFTS_FILE.read_text()).get("drafts", [])
    except Exception:
        return []

def _save_drafts(drafts):
    tmp = DRAFTS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"drafts": drafts}, indent=2))
    os.replace(tmp, DRAFTS_FILE)

def _append_draft(entry):
    drafts = _load_drafts()
    drafts.insert(0, entry)         # newest first
    drafts = drafts[:100]           # cap at 100 entries
    _save_drafts(drafts)

def _delete_draft(draft_id):
    drafts = _load_drafts()
    drafts = [d for d in drafts if d.get("id") != draft_id]
    _save_drafts(drafts)

# ── Salesforce client list (handoff stage) ────────────────────────────────────
def _sf_session():
    import requests
    from simple_salesforce import Salesforce
    token = subprocess.check_output(
        ["cloudflared", "access", "token", "--app", SF_PROXY_URL], text=True
    ).strip()
    if not token:
        raise RuntimeError("cloudflared returned empty SF proxy token")
    session = requests.Session()
    session.headers["CF-Access-Token"] = token
    return Salesforce(instance_url=SF_PROXY_URL, session_id="unused", session=session)

def _sf_clients_for_handoff(force_refresh=False):
    """Active clients = anything not in 'Complete' stage (matches dashboard semantics)."""
    now = time.time()
    if not force_refresh and (now - _sf_cache["ts"]) < SF_CACHE_TTL and _sf_cache["clients"]:
        return _sf_cache["clients"]
    sf = _sf_session()
    soql = (
        "SELECT Client__r.Name, Client_Tier__c, Link_to_KO_Deck__c, "
        "Kickoff_Meeting_Date__c, Onboarding_Stage__c "
        "FROM Client_Onboarding__c "
        f"WHERE Client_Support__c = '{SF_USER_ID}' "
        "AND Onboarding_Stage__c != 'Complete' "
        "ORDER BY Client__r.Name ASC"
    )
    result = sf.query(soql)
    out = []
    for r in result.get("records", []):
        name = (r.get("Client__r") or {}).get("Name")
        if not name:
            continue
        out.append({
            "name": name,
            "tier": (r.get("Client_Tier__c") or "").strip().lower(),
            "ko_deck_url": r.get("Link_to_KO_Deck__c") or "",
            "kickoff_date": r.get("Kickoff_Meeting_Date__c"),
            "stage": r.get("Onboarding_Stage__c") or "—",
        })
    _sf_cache["ts"] = now
    _sf_cache["clients"] = out
    return out

# ── Chorus transcript pull (vendored chorus_grader package) ──────────────────
def _load_chorus_token():
    if not CHORUS_TOKEN_FILE.exists():
        raise RuntimeError(f"Chorus token file missing at {CHORUS_TOKEN_FILE}")
    tok = CHORUS_TOKEN_FILE.read_text().strip()
    if not tok:
        raise RuntimeError(f"{CHORUS_TOKEN_FILE} is empty")
    return tok

# Corporate-suffix stripper. SF stores legal names ("Acme Manufacturing");
# Chorus subjects use the conversational form ("Acme Manufacturing <> the company Kickoff").
# This mirrors the dashboard's calendar-matching pattern ([[project-salesforce-dashboard]]).
_CORP_SUFFIXES = [
    " corporation", " incorporated", " holdings", " company",
    ", inc.", " inc.", " inc",
    ", llc", " llc",
    ", corp.", " corp.", " corp",
    ", ltd.", " ltd.", " ltd",
    ", co.", " co.", " co",
    " group", " holdings",
]

# Manual aliases for clients where the SF legal name and the Chorus call subject
# differ in ways the suffix-stripper can't catch (acronyms, brand names, etc.).
# Casey doesn't always own the calendar invite, so non-the company participants name
# the meeting whatever they want.
#
# Keys: lowercased SF client name OR its suffix-stripped form (both are checked).
# Values: list of additional substrings to look for in the Chorus subject.
#
# To add a new alias: drop a new entry in here. Server re-reads on next request,
# but the running process won't pick it up until restart (launchctl kickstart -k
# gui/$UID/com.example.koemail).
CLIENT_NAME_ALIASES = {
    "universal electronics inc": ["uei"],
    "universal electronics":     ["uei"],
}

def _normalize_client_name(name: str) -> str:
    """Lowercase + strip trailing corporate suffixes. Idempotent."""
    n = (name or "").lower().strip()
    # Loop because some clients have stacked suffixes ("ACME Holdings, Inc.")
    changed = True
    while changed:
        changed = False
        for suf in _CORP_SUFFIXES:
            if n.endswith(suf):
                n = n[: -len(suf)].rstrip(" ,.")
                changed = True
                break
    return n

def _alias_keys_for(name: str) -> list[str]:
    """Return any manual aliases registered for the given SF client name."""
    lookups = {(name or "").lower().strip(), _normalize_client_name(name)}
    out: list[str] = []
    for k in lookups:
        out.extend(CLIENT_NAME_ALIASES.get(k, []))
    return out

def _chorus_kickoff_transcript(client_name: str) -> dict:
    """Find Casey's most recent kickoff call for the given client in Chorus.

    Matching strategy:
    1. Pull her last ~200 engagements
    2. Filter to kind == 'call' AND subject contains 'kickoff' (case-insensitive)
    3. Substring-match client name OR the corporate-suffix-stripped variant
       (e.g., 'Acme Manufacturing' → 'virginia abrasives' to match
       'Acme Manufacturing <> the company Kickoff Call')
    4. Sort matches by date descending, pick most recent
    5. Hydrate transcript

    Returns transcript + metadata, or {'error': '...'} on miss.
    """
    import re
    from chorus_grader.chorus.client import ChorusClient
    client = ChorusClient(token=_load_chorus_token())
    calls = client.find_calls(by_participant_emails=[TIFFANY_EMAIL], limit=200)
    raw = (client_name or "").strip()
    if not raw:
        return {"error": "No client name supplied"}
    name_lower    = raw.lower()
    name_stripped = _normalize_client_name(raw)
    aliases       = _alias_keys_for(raw)
    # Build the candidate-key set. Aliases get included as-is (acronyms like
    # "RVS" can be short on purpose); the SF-derived names need at least 3 chars
    # to avoid matching half the calendar on a 1-letter stem.
    candidate_keys = {k for k in {name_lower, name_stripped} if len(k) >= 3}
    candidate_keys.update(a.lower() for a in aliases if len(a) >= 2)
    # Word-boundary regex matching so "RVS" doesn't accidentally match inside a
    # longer word, but "Acme Manufacturing" still matches "Acme Manufacturing <> ..."
    patterns = [re.compile(r"\b" + re.escape(k) + r"\b", re.IGNORECASE) for k in candidate_keys]

    def _participant_match(eng):
        """True if any prospect participant's company_name or email-domain matches
        a candidate key. Chorus separates 'rep' (the company-side) from 'prospect'
        (client-side); we only check the latter."""
        for p in eng.participants:
            if (p.get("type") or "").lower() != "prospect":
                continue
            haystacks = [
                (p.get("company_name") or "").lower(),
                (p.get("email") or "").split("@", 1)[-1].lower(),  # email domain only
            ]
            for hs in haystacks:
                if not hs:
                    continue
                if any(pat.search(hs) for pat in patterns):
                    return True
        return False

    kickoff_calls = [e for e in calls if e.kind == "call" and "kickoff" in e.subject.lower()]

    # Pass 1: subject contains a candidate key (fast, deterministic, current behavior)
    matches = [e for e in kickoff_calls if any(p.search(e.subject) for p in patterns)]
    matched_via = "subject"
    # Pass 2: fallback — same kickoff filter, but match via participant company/email domain
    if not matches:
        matches = [e for e in kickoff_calls if _participant_match(e)]
        matched_via = "participant_company_or_domain"

    if not matches:
        return {
            "error": (
                f"No Chorus kickoff call found via subject OR participant matching. "
                f"Tried keys: {sorted(candidate_keys)}. "
                f"Either the call hasn't happened yet, Casey wasn't a participant, "
                f"or the host named it something other than 'kickoff' (add an alias "
                f"or expand the search constraint)."
            )
        }
    matches.sort(key=lambda e: e.date_iso, reverse=True)
    best = matches[0]
    client.fetch_transcripts([best])
    return {
        "transcript_text": best.transcript_text or "",
        "subject":         best.subject,
        "date_iso":        best.date_iso,
        "chorus_url":      best.chorus_url,
        "engagement_id":   best.engagement_id,
        "candidates":      len(matches),
        "matched_on":      sorted(candidate_keys),
        "matched_via":     matched_via,
        "aliases_used":    aliases,
    }

# ── QR code (footer image) helpers ────────────────────────────────────────────
import base64, mimetypes
def _find_qr_file():
    """Return the path to the current QR image, or None if not set."""
    for ext in ('.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp'):
        p = QR_FILE_BASE.with_suffix(ext)
        if p.exists(): return p
    return None

QR_URL_FILE = HERE / "qr_url.txt"

def _qr_data_uri():
    """Return the QR image source for the <img src=""> embedding.

    Prefers an external URL (in qr_url.txt) over a local data URI. The URL path
    is more reliable in Gmail: pasted <img src="https://..."> stays inline,
    while large data URIs sometimes get converted to attachments. Falls back to
    a local data URI from qr.png if no URL is configured.
    """
    if QR_URL_FILE.exists():
        url = QR_URL_FILE.read_text().strip()
        if url:
            return url
    p = _find_qr_file()
    if not p: return None
    mt = mimetypes.guess_type(str(p))[0] or 'application/octet-stream'
    b64 = base64.b64encode(p.read_bytes()).decode('ascii')
    return f"data:{mt};base64,{b64}"

def _save_qr(data_uri):
    """Save a data: URI as a file. Clears any prior QR file first."""
    # Wipe existing
    for ext in ('.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp'):
        p = QR_FILE_BASE.with_suffix(ext)
        if p.exists():
            try: p.unlink()
            except Exception: pass
    # Parse mime + payload
    if not data_uri.startswith('data:'): raise ValueError("not a data URI")
    head, b64 = data_uri.split(',', 1)
    mt = head[5:].split(';')[0]  # 'data:image/png;base64' -> 'image/png'
    ext_map = {
        'image/png': '.png', 'image/jpeg': '.jpg', 'image/gif': '.gif',
        'image/svg+xml': '.svg', 'image/webp': '.webp'
    }
    ext = ext_map.get(mt, '.png')
    out = QR_FILE_BASE.with_suffix(ext)
    out.write_bytes(base64.b64decode(b64))

def _delete_qr():
    for ext in ('.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp'):
        p = QR_FILE_BASE.with_suffix(ext)
        if p.exists():
            try: p.unlink()
            except Exception: pass

# Load prompt sections at startup (re-read at request time so edits hot-reload)
def load_prompts():
    return {
        "project": (PROMPTS_DIR / "section_1_project.md").read_text(),
        "bronze":  (PROMPTS_DIR / "section_2_bronze.md").read_text(),
        "silver":  (PROMPTS_DIR / "section_3_silver.md").read_text(),
        "gold":    (PROMPTS_DIR / "section_4_gold_platinum.md").read_text(),
        "platinum":(PROMPTS_DIR / "section_4_gold_platinum.md").read_text(),
    }

# ── API key (same lookup order as Review Tracker) ────────────────────────────
def _load_key():
    if os.environ.get("ANTHROPIC_API_KEY"):
        return os.environ["ANTHROPIC_API_KEY"]
    try:
        s = json.loads((pathlib.Path.home() / ".claude/settings.json").read_text())
        k = s.get("env", {}).get("ANTHROPIC_API_KEY")
        if k: return k
    except Exception: pass
    if KEY_FILE.exists():
        return KEY_FILE.read_text().strip()
    return None

def _client():
    try:
        import anthropic
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "anthropic", "-q"])
        import anthropic
    key = _load_key()
    if not key:
        raise RuntimeError("NO_KEY")
    # max_retries=5 gives ~30s of automatic exponential-backoff retry on 429s,
    # which is usually enough to clear transient the company org-wide saturation.
    return anthropic.Anthropic(api_key=key, max_retries=5)

# ── Google Slides extraction via gws CLI ────────────────────────────────────
def _extract_slides_id(url_or_id):
    """Pull the presentation ID from a Slides URL, or pass through if already an ID."""
    if not url_or_id: return None
    m = re.search(r"/presentation/d/([a-zA-Z0-9_-]+)", url_or_id)
    if m: return m.group(1)
    # If it's already a bare ID (looks like ~30+ char alphanumeric)
    if re.match(r"^[a-zA-Z0-9_-]{20,}$", url_or_id.strip()):
        return url_or_id.strip()
    return None

def _gws_get_slides(presentation_id):
    """Call gws to fetch the presentation; return the JSON."""
    r = subprocess.run(
        ["gws", "slides", "presentations", "get",
         "--params", json.dumps({"presentationId": presentation_id})],
        capture_output=True, text=True, timeout=30
    )
    if r.returncode != 0:
        raise RuntimeError(f"gws slides fetch failed: {r.stderr.strip() or r.stdout.strip()}")
    out = r.stdout
    start = out.find("{")
    if start < 0: raise RuntimeError("gws returned non-JSON")
    return json.loads(out[start:])

def _slides_to_text(presentation):
    """Walk the Slides JSON and extract all visible text as a flat string."""
    out_lines = []
    for i, slide in enumerate(presentation.get("slides", []), 1):
        out_lines.append(f"\n── Slide {i} ──")
        for el in slide.get("pageElements", []):
            # Shape text
            shape = el.get("shape", {})
            text = shape.get("text", {})
            for te in text.get("textElements", []):
                content = te.get("textRun", {}).get("content", "")
                if content.strip():
                    out_lines.append(content.rstrip())
            # Table cells
            table = el.get("table", {})
            for row in table.get("tableRows", []):
                row_cells = []
                for cell in row.get("tableCells", []):
                    cell_text = []
                    for te in cell.get("text", {}).get("textElements", []):
                        c = te.get("textRun", {}).get("content", "")
                        if c.strip(): cell_text.append(c.strip())
                    if cell_text: row_cells.append(" ".join(cell_text))
                if row_cells: out_lines.append(" | ".join(row_cells))
    return "\n".join(out_lines)

def fetch_deck_content(url_or_id):
    pid = _extract_slides_id(url_or_id)
    if not pid:
        return ""  # silently empty if we can't parse — model will work from transcript only
    try:
        pres = _gws_get_slides(pid)
        return _slides_to_text(pres)
    except Exception as e:
        return f"[Could not fetch deck content: {e}]"

# ── HTTP Server ───────────────────────────────────────────────────────────────
from http.server import HTTPServer, BaseHTTPRequestHandler

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin",  "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(200); self._cors(); self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            body = HTML.read_bytes()
            self.send_response(200); self._cors()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)
        elif path == "/api/status":
            key = _load_key()
            body = json.dumps({"ok": bool(key), "hasKey": bool(key)}).encode()
            self.send_response(200); self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)
        elif path == "/api/drafts":
            body = json.dumps({"drafts": _load_drafts()}).encode()
            self.send_response(200); self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)
        elif path == "/api/qr":
            uri = _qr_data_uri()
            body = json.dumps({"data_uri": uri}).encode()
            self.send_response(200); self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)
        elif path == "/api/clients":
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            force = "refresh=1" in qs
            try:
                clients = _sf_clients_for_handoff(force_refresh=force)
                body = json.dumps({"ok": True, "clients": clients}).encode()
            except Exception as e:
                body = json.dumps({
                    "ok": False,
                    "error": f"{type(e).__name__}: {e}",
                    "clients": []
                }).encode()
            self.send_response(200); self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)
        elif path == "/api/transcript":
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            client_name = (qs.get("client") or [""])[0]
            try:
                result = _chorus_kickoff_transcript(client_name)
                if "error" in result:
                    body = json.dumps({"ok": False, **result}).encode()
                else:
                    body = json.dumps({"ok": True, **result}).encode()
            except Exception as e:
                body = json.dumps({
                    "ok": False,
                    "error": f"{type(e).__name__}: {e}"
                }).encode()
            self.send_response(200); self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n)) if n else {}
        if self.path == "/api/draft":
            self._draft(body)
        elif self.path == "/api/drafts/delete":
            _delete_draft((body.get("id") or "").strip())
            resp = json.dumps({"ok": True}).encode()
            self.send_response(200); self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers(); self.wfile.write(resp)
        elif self.path == "/api/qr":
            try:
                _save_qr(body.get("data_uri") or "")
                resp = json.dumps({"ok": True}).encode()
            except Exception as e:
                resp = json.dumps({"ok": False, "error": str(e)}).encode()
            self.send_response(200); self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers(); self.wfile.write(resp)
        elif self.path == "/api/qr/delete":
            _delete_qr()
            resp = json.dumps({"ok": True}).encode()
            self.send_response(200); self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers(); self.wfile.write(resp)
        elif self.path == "/api/drafts/update":
            # Update an existing draft's text in-place (after manual editing in the UI)
            draft_id = (body.get("id") or "").strip()
            new_text = body.get("draft_text") or ""
            drafts = _load_drafts()
            for d in drafts:
                if d.get("id") == draft_id:
                    d["draft_text"] = new_text
                    d["updated_at"] = __import__("datetime").datetime.now().isoformat(timespec="seconds")
                    break
            _save_drafts(drafts)
            resp = json.dumps({"ok": True}).encode()
            self.send_response(200); self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers(); self.wfile.write(resp)
        else:
            self.send_response(404); self.end_headers()

    def _draft(self, body):
        """Stream the email draft as SSE."""
        tier      = (body.get("tier") or "").lower().strip()
        client_name = (body.get("client_name") or "").strip()
        transcript = body.get("transcript") or ""
        deck_url   = body.get("deck_url") or ""
        app_launched = bool(body.get("app_launched"))
        additional_notes = (body.get("additional_notes") or "").strip()
        previous_draft = (body.get("previous_draft") or "").strip()
        feedback = (body.get("feedback") or "").strip()

        # Set up SSE response
        self.send_response(200); self._cors()
        self.send_header("Content-Type",  "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        def send_event(data):
            self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()

        # Validate
        if tier not in ("bronze", "silver", "gold", "platinum"):
            send_event({"error": f"Invalid tier: {tier!r}"})
            self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
            return
        if not client_name:
            send_event({"error": "Client name is required"})
            self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
            return
        if not transcript:
            send_event({"error": "Transcript is required"})
            self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
            return

        # Fetch deck content
        send_event({"status": "Fetching KO deck content from Slides..."})
        deck_content = fetch_deck_content(deck_url) if deck_url else "(no deck URL provided)"

        # Build prompt
        prompts = load_prompts()
        system_blocks = [
            {
                "type": "text",
                "text": prompts["project"],
                "cache_control": {"type": "ephemeral"},
            },
            {
                "type": "text",
                "text": prompts[tier],
                "cache_control": {"type": "ephemeral"},
            },
        ]
        # USER OVERRIDES are placed at the END of the user message (closest to the
        # "Please draft" request) so the model gives them maximum attention. Both
        # content additions (e.g., "UHC will provide COBRA") AND structural/tone
        # instructions (e.g., "keep meeting summary concise", "skip the marketing
        # toolkit paragraph") are treated as authoritative overrides over both the
        # transcript AND the tier-specific section templates.
        overrides = []
        if app_launched:
            overrides.append("App launch: The the company app/experience IS live for this client. INCLUDE the app launch block in the email.")
        else:
            overrides.append("App launch: The the company app/experience has NOT launched yet. DO NOT include the app launch block.")
        if additional_notes:
            overrides.append(
                "Casey's authoritative notes for THIS draft (these are HARD OVERRIDES - they override the tier-specific section templates AND any conflicting transcript content):\n"
                + additional_notes
                + "\n\nHow to apply each note literally:\n"
                + "- If a note describes CONTENT to include (e.g., 'UHC will provide COBRA election updates'): integrate that exact fact into the email. The transcript may not mention it - that's fine, the note overrides the transcript.\n"
                + "- If a note says 'concise' or 'shorter' or 'trim': for the Meeting Summary section, use 2-3 short paragraphs of 1 sentence each (not 3-5 paragraphs of 2-3 sentences). For action items, use the shortest possible phrasing. Cut filler words, soft hedges ('also', 'additionally', 'I'd like to'), and any paragraph that doesn't carry unique information.\n"
                + "- If a note says 'skip the marketing toolkit paragraph' or 'remove X': literally omit that section.\n"
                + "- If a note says 'warmer tone' or 'less formal': loosen the language; use 'we' and 'you' more; drop boilerplate phrases.\n"
                + "These instructions WIN over the tier template. Do not produce the template's default length/structure if a note contradicts it."
            )
        overrides_block = "USER OVERRIDES (these are authoritative and override the tier section templates):\n\n" + "\n\n".join(overrides)

        user_msg = (
            f"Client: {client_name}\n"
            f"Tier: {tier.title()}\n\n"
            f"KO Deck URL: {deck_url or '(none provided)'}\n\n"
            f"KO Deck Content (extracted from Slides):\n{deck_content}\n\n"
            f"Meeting Transcript:\n{transcript}\n\n"
            f"{overrides_block}\n\n"
        )

        if previous_draft and feedback:
            user_msg += (
                f"PREVIOUS DRAFT:\n{previous_draft}\n\n"
                f"REVISION FEEDBACK FROM TIFFANY (incorporate these changes into a new draft):\n{feedback}\n\n"
                f"Please produce a revised draft that addresses the feedback. Keep what worked from the previous draft; change only what's needed to satisfy the feedback. Output the full revised email (not just the changed bits)."
            )
        else:
            user_msg += f"Please draft the post-KO email for {client_name}."

        send_event({"status": f"Drafting email for {client_name} ({tier})..."})

        # Stream from Claude
        try:
            client = _client()
        except RuntimeError:
            send_event({"error": "NO_KEY - set ANTHROPIC_API_KEY env var or add ~/.apikey"})
            self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
            return

        # Try Opus first (best voice quality). If 429-rate-limited even after the SDK's
        # 5 retries, fall back to Haiku 4.5 (separate, less-saturated rate limits).
        models_to_try = [
            ("claude-opus-4-7",         "Opus 4.7"),
            ("claude-haiku-4-5-20251001", "Haiku 4.5"),
        ]
        last_err = None
        succeeded = False
        full_draft_text = ""
        used_model_label = None
        for attempt_idx, (model_id, model_label) in enumerate(models_to_try):
            if attempt_idx > 0:
                send_event({"status": f"Opus rate-limited. Falling back to {model_label} for this draft..."})
            try:
                with client.messages.stream(
                    model=model_id,
                    max_tokens=4096,
                    system=system_blocks,
                    messages=[{"role": "user", "content": user_msg}],
                ) as stream:
                    for text in stream.text_stream:
                        full_draft_text += text
                        send_event({"text": text})
                    final = stream.get_final_message()
                    if final and final.usage:
                        u = final.usage
                        send_event({"usage": {
                            "model": model_label,
                            "input_tokens": u.input_tokens,
                            "output_tokens": u.output_tokens,
                            "cache_creation_input_tokens": getattr(u, "cache_creation_input_tokens", 0),
                            "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0),
                        }})
                succeeded = True
                used_model_label = model_label
                break  # we got a complete draft - don't try the next model
            except Exception as e:
                import anthropic as _anthropic
                last_err = e
                is_rate_limit = (isinstance(e, _anthropic.RateLimitError)
                                 or "429" in str(e)
                                 or "rate_limit" in str(e))
                if is_rate_limit and attempt_idx < len(models_to_try) - 1:
                    continue  # fall through to next model
                else:
                    break  # non-rate-limit error, or already on last fallback

        if not succeeded:
            err_str = str(last_err) if last_err else "Unknown error"
            import anthropic as _anthropic
            if isinstance(last_err, _anthropic.RateLimitError) or "429" in err_str or "rate_limit" in err_str:
                msg = ("Both Opus AND Haiku hit rate limits. "
                       "the company's entire Claude pool is heavily saturated right now. "
                       "Wait 2-3 minutes and try again. "
                       "If this keeps happening, the org's Claude quota needs raising - escalate to platform.")
                send_event({"error": msg})
            else:
                send_event({"error": err_str})
        else:
            # Auto-save the completed draft to the local history
            import datetime, time
            entry = {
                "id": str(int(time.time() * 1000)),
                "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
                "client_name": client_name,
                "tier": tier,
                "deck_url": deck_url,
                "app_launched": app_launched,
                "additional_notes": additional_notes,
                "transcript": transcript,
                "draft_text": full_draft_text,
                "model": used_model_label,
                "is_revision": bool(previous_draft and feedback),
                "feedback": feedback if (previous_draft and feedback) else None,
            }
            try:
                _append_draft(entry)
                send_event({"saved_id": entry["id"]})
            except Exception as e:
                send_event({"status": f"(warning) failed to save to history: {e}"})

        self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()


if __name__ == "__main__":
    key = _load_key()
    if key:
        print(f"✅ API key found.")
    else:
        print("⚠️  No ANTHROPIC_API_KEY found. Set env var or add ~/post-meeting-email-drafter/.apikey")
    server = HTTPServer(("localhost", PORT), Handler)
    print(f"🚀 Post-KO Email Drafter running at http://localhost:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")
