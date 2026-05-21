# Post-Meeting Email Drafter

*A 30-second AI tool that replaced a 10-minute weekly task. Built solo with Claude Code over three weeks. Used daily.*

## TL;DR

I send a particular kind of email three to five times a week: a polished follow-up after a client kickoff call. Each one used to take me about ten minutes - read the transcript, scan the deck, pick the right template for the client's tier, customize the tone, double-check the action items match what was actually agreed to, send. I built an AI tool that does the same work in under thirty seconds. I use it daily.

This is the story of what I built, why I built it, and what dogfooding it taught me about shipping AI tools you actually want to use.

## The friction was real

Every Friday morning, I had the same internal monologue: I'm about to spend ten minutes writing an email I've written some version of a hundred times. Different client. Same shape.

The shape was non-trivial, which is why it wasn't trivially automate-able. Different clients sit at different service tiers - Bronze through Platinum - and each tier has its own email structure. Bronze has four conditional template variants depending on the client's claims-feed setup and PCP coverage. Silver adds an engagement-strategy paragraph. Gold and Platinum get bi-weekly meeting cadence language. The math of "which template fits this client?" alone is sixteen possible shapes before you write a single word.

I had been using a Claude.ai Project as a stopgap: paste in the transcript, get a draft. It worked for the basic shape, but it couldn't pull my live client list, couldn't grab the meeting deck for context, couldn't handle when the underlying model rate-limited mid-draft. To go further, I needed an actual app.

## What I built

A web tool that runs locally. The interaction is:

- Pick a client from a dropdown (sourced live from the CRM, filtered to my active clients in the "Sales to AM Handoff" stage)
- The tier auto-fills. The kickoff deck URL auto-fills. The meeting transcript auto-pulls from the call-intelligence tool
- Click **Draft email**
- A polished, client-specific email streams in real time
- Click **Copy email** - bullets, hyperlinks, formatting all preserved for paste into Gmail

Cold start to sent email: about thirty seconds.

## Decisions I'm proud of

**The model choice was a product decision, not an engineering one.** I built initially on Claude Sonnet, then hit my organization's saturated Sonnet rate limit. I moved primary inference to Claude Opus 4.7 for quality, and added Claude Haiku 4.5 as a fallback for graceful degradation when Opus rate-limits. The UI displays which model produced each draft, so I can choose to re-run if the Haiku output isn't quite there. Choosing models, choosing fallback chains, surfacing the choice in the UI - those are product decisions about quality, reliability, and user trust.

**Prompt caching pays for itself.** Most of my drafts within a five-minute window share ninety percent of the prompt content (the project context, the tier rules). Anthropic's ephemeral cache reduces the cost of each redraft by 60-80%, which made it psychologically OK to redraft three or four times until the email actually felt right. Without caching, I would have anchored on the first draft to save on cost. With caching, I iterate freely. That changed the user experience meaningfully.

**The client picker started as free text, and that was wrong.** I kept making typos in client names that flowed straight into the email body. Replacing the text input with a CRM-sourced dropdown forced canonical naming, and as a bonus, it auto-fills the tier, the meeting deck URL, and the call transcript. One UI change cascaded into three input fields no longer needing manual entry.

## Decisions I changed my mind on

The model wrote dense paragraphs for the meeting summary section. I kept editing them into bullets so they'd scan faster in Gmail. It took me about a week of editing before I asked the obvious question: why don't I just teach the model to write bullets? So I updated the system prompt to emit hyphen-bullets, and updated the rendering layer to convert those into real HTML lists. Now the copy-paste into Gmail preserves the bullet formatting. This sounds small. It saved me about ninety seconds per email.

Matching call transcripts to clients was the hardest iteration. The CRM stores client names as their full legal entity ("Universal Electronics Inc"). The call-intelligence tool stores meeting subjects however the host typed them ("UEI Kickoff Call"). When I tried to auto-match the two, the tool missed about a third of the time.

My first fix was a hardcoded alias dictionary. Functional, but didn't scale.

My better fix was looking at data I already had and was ignoring. The call-intelligence API returned each participant's email and company name in every response. So when subject-line matching missed, the tool now falls back to scanning participants. If anyone on the call has a `uei.com` email, that's the UEI call. The match rate went from about two-thirds to essentially perfect.

## What I learned

I would not have caught any of these iterations if I weren't using the tool myself. Almost every improvement came from me sitting at my desk, drafting a real email for a real client, noticing my own eyebrow furrow when the output wasn't quite right, and asking what I could change about the prompt or the renderer so my eyebrow wouldn't furrow next time. That's the dogfooding loop, and for AI tools, it's the only feedback I trust.

Prompt design is product design. Telling the model to use hyphen-bullets instead of asterisks instead of numbered lists had material downstream consequences for the rendering pipeline and for the user experience in Gmail. The way you talk to the model shapes what you have to build around it.

Sanitizing a working tool for portfolio distribution is its own design exercise. Pulling out the company name, replacing live API calls with mock data, removing the tokens - this work tells you what was actually load-bearing in the design versus what was specific to your context. If the design still holds after sanitization, the design was solid.

## What's next

Beta with two teammates is in flight. The next product question is whether the prompts, which currently encode my voice and judgment, can be tuned by another PM without breaking. That's the difference between "I built a tool for me" and "I built a tool that scales."

## Tech stack

Anthropic Claude (Opus 4.7 primary, Haiku 4.5 fallback). Prompt caching on system blocks. Python HTTP server with server-sent events for streaming. Vanilla JavaScript single-page frontend. CRM and call-intelligence integrations - mocked in the demo as JSON fixtures, live in the production version.

**Demo source code:** Coming soon (public GitHub repo)

**Live preview:** Coming soon (Loom walkthrough)
