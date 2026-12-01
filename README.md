# T-TECKS Tender Crew

Finds Saudi Arabian government tenders, scores them for **T-TECKS** training equipment, and runs a
seven-agent CrewAI crew that checks, matches, prices and drafts a bid. T-TECKS (Amman, Jordan) designs,
manufactures, bids and delivers; for Etimad tenders a Saudi partner (CR holder) is the bidder of record.

> **The system never submits, emails, uploads, pays or signs anything.** Its last action is to
> write a package to `outputs/pending/`. A person approves it, and a person submits it by hand.

## Run it

```powershell
cd adam-tender-crew
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
copy .env.example .env          # then add at least one model key (see below)

.venv\Scripts\python -m ttecks_tender web     # dashboard on http://127.0.0.1:8765
```

## How you use it

1. **Opportunities tab.** Pick *Last day*, *7 days* or *30 days* and choose **Find opportunities**.
   The app reads the public list of new Etimad tenders and scores each one for T-TECKS equipment.
   **Strong** means the tender asks for teaching or training lab equipment *and* names a T-TECKS
   product family (electronics, automation and PLC, renewable energy, automotive and EV, electrical
   machines, HVAC). **Possible** means an education buyer is equipping a lab but the product is unclear.
   Research, medical, IT and ordinary purchases (cars, generators, building solar) are scored low.
   The word lists are in `knowledge/tender_keywords.yaml`; edit them and the list re-scores itself.
   This uses **no AI and costs nothing**, takes 1 to 3 minutes, and results show only after you
   choose Find opportunities. Mechatronics, electrical and electronics labs at universities,
   colleges and TVTC get extra points.
2. On a promising tender, choose **Run the crew**. The listing is saved to `tenders/inbox/` and the
   seven agents start. Only this step uses the language model.
3. **Agents tab.** Watch each agent start, call its tools, stamp the file and hand it on.
4. **Packages tab.** Read the memo and drafts, see what blocks approval, approve or reject.

You can also drop your own tender files (pdf, docx, md, txt) into `tenders/inbox/`.

## Where tenders come from

[mnaqasat.daall.sa](https://mnaqasat.daall.sa) mirrors every Etimad tender. One search (about 3
minutes for 30 days, no AI) uses it three ways:

1. **Keyword search** through the site's public read-only search API (about 35 mechatronics,
   electrical, electronics, renewable, automotive and lab words; the site allows 60 requests a
   minute and asks automated tools to use this API).
2. **Education buyers:** the "open now" list on about 50 buyer pages (universities, colleges, TVTC,
   institutes, Royal Commission bodies). Titles are filtered with the T-TECKS keywords first, and
   only matching tenders get their detail page read.
3. **The newest-tenders list**, so nothing published today is missed.

Pages are read with a pause of about 1.5 s, as `robots.txt` allows. Keywords, search queries and
the buyer list are all in `knowledge/tender_keywords.yaml`.

**Private sector** (private universities, training centres, companies): with a free
`SERPER_API_KEY` from [serper.dev](https://serper.dev) in `.env`, each search also runs about 8 web
searches (Google results) for recent RFQs and tenders. Only result titles and snippets are used.
Use the *Government / Private sector* filter on the Opportunities tab.

**Match % and the AI check.** Every tender gets a keyword match %, and the list shows only those at
**70 % or more** (100 % = fitting out a mechatronics or electrical lab for a university or technical
institute). With *Check matches with AI* on, the plausible candidates (titles only, 20 per request)
go to the first available model in `LLM_PROVIDERS`, which gives a match % and a one-line reason,
and decides whether a web result is a real request to buy. A search uses about 1 to 5 model
requests. Without a model key the keyword % is used. Closed tenders from the last two years that
matched 70 %+ are shown below the list, to show which buyers run this kind of project.

All outgoing POST requests go through `ttecks_tender/readonly_api.py`, which may only call the two
read-only search APIs; the no-submit test enforces this.

Not read automatically: Etimad (CAPTCHA), KSA Tenders Gate (its terms forbid automated extraction)
and KAUST (its own supplier system). The Opportunities tab links to them under *Also check by hand*.
Reference numbers are Etimad's; always confirm a tender on Etimad before acting on it.

## Language models: free and stable

Free tiers have daily limits, so the crew uses a **fallback chain**: list several providers in
`.env` and when one runs out in the middle of a run, the crew retries that step on the next one.
Check them any time with `python -m ttecks_tender check-llm` or **Check models** on the Agents tab.

| Provider | Cost | Notes (limits change often; check the provider's page) |
|---|---|---|
| Groq | free, no card | `openai/gpt-oss-120b`; 8,000 tokens per minute and a daily token cap (a few full runs a day) |
| Gemini | free tier | Flash-Lite has the most generous free daily quota |
| OpenRouter | 50 free requests/day | a one-time $10 credit raises free models to 1,000/day |
| Cerebras | trial credits | fast; paid after the trial |
| Anthropic (Claude) | paid | most reliable for long agent runs |
| Ollama | free, local | unlimited, but needs a PC with plenty of RAM |

A full crew run takes roughly 40-80 model requests. Recommended free setup: **Groq + Gemini +
OpenRouter** keys together.

Each agent runs as its own step, and only a compact summary of earlier results is passed on, so
requests stay small. If every model is out of quota for a step, that step is finished by the
built-in rules (the same deterministic logic the tests use) and the memo says which steps were done
that way. A run therefore always ends with a package, never half-way.

## The seven agents

| # | Agent | Produces | Tools |
|---|---|---|---|
| 1 | Tender Scout | `Tender` record | tender sources, file reader, page reader |
| 2 | Buyer & Tender Verifier | `BuyerVerification`; **stops scams here** | buyer check, page reader |
| 3 | Product Fit Matcher | `FitReport` per line item | catalog search |
| 4 | Compliance & Eligibility Officer | `ComplianceReport` and bidder route | KSA rules checklist, company profile |
| 5 | Pricing Analyst | `PriceQuote` | pricing calculator (the only source of numbers) |
| 6 | Proposal Writer | cover letter, technical, financial, compliance matrix, Arabic summary | templates, profile, catalog |
| 7 | Bid Manager | `GoNoGoMemo` with a 0-100 score | templates |

Hard rules enforced in code: the verifier can only tighten the deterministic buyer check; packages
use the pricing tool's numbers only; suspicious buyer → NO_GO; missing T-TECKS cost → at best
GO_WITH_CONDITIONS; unknown facts become `[PLACEHOLDER: ...]` and block approval.

## CLI

```powershell
python -m ttecks_tender find --days 7            # free opportunity search (1, 7 or 30)
python -m ttecks_tender run --opportunity <ref>  # crew on one opportunity
python -m ttecks_tender run --file <name>        # crew on a file in tenders/inbox/
python -m ttecks_tender check-llm                # which model keys work right now
python -m ttecks_tender list                     # packages waiting for approval
python -m ttecks_tender approve <package_id> --by "Name" --note "..."
python -m ttecks_tender reject  <package_id> --by "Name" --reason "..."
python -m pytest                               # tests (use fixtures, no network, no key)
```

## Before real bids

Items marked **[FILL]** and **[VERIFY]** in `knowledge/` must be completed: the T-TECKS price list
(until then every line is `NEEDS_TTECKS_QUOTE`), T-TECKS company facts, a
Saudi partner (CR holder) for Etimad tenders, 60 Hz versions and SABER classification, and a Saudi
procurement lawyer's review of KSA-01, KSA-02, KSA-08 and KSA-10.
