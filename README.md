# Post-Meeting Email Drafter

> A tier-aware AI tool that drafts polished follow-up emails after client kickoff calls. Built solo with Claude Code over ~3 weeks. Used daily by the builder; in beta with a small team.

## What it does

After a client kickoff call, the user picks a client from a CRM-sourced dropdown, optionally pastes a meeting transcript (or lets the tool auto-pull from the call-intelligence API), and clicks **Draft email**. The tool produces a polished, client-specific, tier-appropriate email ready to copy into Gmail. Total interaction: ~30 seconds vs. ~10 minutes manually.

## Architecture (at a glance)

- **Backend:** Python HTTP server with Server-Sent Events streaming
- **Frontend:** Vanilla JS, single-page app
- **AI:** Anthropic Claude (Opus 4.7 primary, Haiku 4.5 fallback for rate-limit graceful degradation)
- **Prompt caching:** 5-minute ephemeral cache on system blocks (~60-80% cost reduction on iteration)
- **Integrations:** Mocked here as JSON fixtures; production version connects to CRM + call-intelligence APIs

## Running the demo

1. Set your Anthropic API key: `export ANTHROPIC_API_KEY=sk-ant-...`
2. Install deps: `pip install requests anthropic`
3. Start: `python3 server.py`
4. Open: http://localhost:8000

The demo uses mock data (`mock_data/`) so no live CRM or call-intelligence connection is needed.

## Sample flow

1. Pick **Acme Manufacturing** (Gold tier) from the client dropdown
2. Transcript auto-fills from `mock_data/sample_transcript.txt`
3. Click **Draft email**
4. Streamed output appears in real time
5. Click **Copy email** — formatted output ready to paste into Gmail

## Folder layout

```
post-meeting-email-drafter/
├── server.py              # Python HTTP server + Claude API client
├── index.html             # Single-page UI
├── prompts/               # Tier-specific system prompts (Bronze/Silver/Gold/Platinum)
│   ├── section_1_project.md
│   ├── section_2_bronze.md
│   ├── section_3_silver.md
│   └── section_4_gold_platinum.md
├── mock_data/             # Fixtures (sample clients, sample transcript)
│   ├── sample_clients.json
│   └── sample_transcript.txt
├── screenshots/           # UI captures for the case study
└── README.md              # this file
```

## What's NOT in this demo

- Live CRM or call-intelligence integration (replaced with mock data so the demo runs anywhere)
- Auto-saved draft history (kept in the production version, dropped for portfolio simplicity)
- QR code footer auto-appending (production-specific)

The production version is in active use at a digital healthcare company and is not open-sourced. This demo is the sanitized architecture for portfolio purposes.

## Why this is interesting from an AI PM angle

The interesting parts of this tool are NOT the code. They're the product decisions:

- **Why tier-aware prompts?** Different client tiers get different email shapes. Bronze gets 4 conditional templates based on claims-feed setup + PCP coverage. Silver and Gold/Platinum each have their own structure. The tier picker maps directly to which prompt section gets loaded — keeps individual prompts compact and auditable.
- **Why Opus → Haiku fallback?** The org's Sonnet quota got saturated by another high-volume team. Rather than letting drafts fail, the tool degrades gracefully to a smaller model. The UI surfaces which model produced each draft so the user can judge the trade-off.
- **Why prompt caching?** Most drafts share 90%+ of the prompt content (tier rules + project context). Ephemeral cache makes iteration cheap.
- **Why a client picker instead of free-text?** Free-text client name caused subtle errors (typos, wrong legal name) that flowed through to the draft. Pulling from the CRM enforces canonical naming AND auto-fills tier + meeting deck URL.

See the full case study writeup in the Notion portfolio for more.
