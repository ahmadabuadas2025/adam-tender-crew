# ADAM Tender Crew

A CrewAI system that finds Saudi Arabian education tenders, checks them, matches them to
**T-TECKS** training equipment, prices them and drafts a proposal for **ADAM Data Services**
to submit. T-TECKS (Amman, Jordan) manufactures and delivers.

> **The system never submits, emails, uploads, pays or signs anything.** Its last action is to
> write a package to `outputs/pending/`. A person approves it, and a person submits it by hand.

## The seven agents

One tender file passes through seven desks in order. Each agent checks one part and hands the file on.

| # | Agent | Produces | Tools |
|---|---|---|---|
| 1 | Tender Scout | `Tender` record | tender sources, file reader, web search*, page reader |
| 2 | Buyer & Tender Verifier | `BuyerVerification`; **stops scams here** | buyer check, page reader, web search* |
| 3 | Product Fit Matcher | `FitReport` per line item | catalog search |
| 4 | Compliance & Eligibility Officer | `ComplianceReport` and bidder route | KSA rules checklist, company profile |
| 5 | Pricing Analyst | `PriceQuote` | pricing calculator (the only source of numbers) |
| 6 | Proposal Writer | cover letter, technical, financial, compliance matrix, Arabic summary | templates, profile, catalog |
| 7 | Bid Manager | `GoNoGoMemo` with a 0-100 score | templates |

\* only when `SERPER_API_KEY` is set. All web access is read-only.

Hard rules are enforced in code, not left to the LLM:
- the verifier can only make the deterministic buyer check stricter;
- the package uses the pricing tool's own numbers; any other money amount in the financial proposal is rejected by a guardrail;
- suspicious buyer → NO_GO; missing T-TECKS cost → at best GO_WITH_CONDITIONS; score < 50 → NO_GO;
- anything unknown becomes `[PLACEHOLDER: ...]`, and approval is refused while any remain.

## Quick start

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows  (source .venv/bin/activate on macOS/Linux)
pip install -e ".[dev]"
copy .env.example .env            # then add a key (Anthropic or OpenRouter)

python -m pytest                  # 22 tests, no API key needed
python -m adam_tender web         # dashboard on http://127.0.0.1:8765
```

## The dashboard

`python -m adam_tender web` opens a local page with three views:

- **Relay.** Pick a tender from `tenders/inbox/` and run the crew. Watch each agent start, call its tools,
  stamp the file and hand it on. Click any desk to read what that agent produced. *Dry run* uses
  rules and fake sample prices and needs no key. *Live agents* uses your LLM.
- **Packages.** Read every document in a package, see what blocks approval, then approve or reject.
  Approving here does exactly what the CLI does: it moves the folder and logs a line.
- **Catalog.** Browse the T-TECKS range and test how a tender line matches.

CLI runs show up in the dashboard too: both write the same run log to `outputs/runs/<run_id>/`.

## CLI

```bash
python -m adam_tender dry-run                         # whole flow, no LLM, sample tender
python -m adam_tender dry-run --file SAMPLE_scam.md   # watch the verifier stop a scam
python -m adam_tender run --file SAMPLE_tvtc_ev_lab.md   # live 7-agent crew on one file
python -m adam_tender run --all-inbox                  # every file in tenders/inbox/
python -m adam_tender scout                            # search sources, save to tenders/found/
python -m adam_tender run --found <file.json>          # run the crew on scouted tenders
python -m adam_tender list                             # pending packages
python -m adam_tender approve <package_id> --by "Name" --note "..."
python -m adam_tender reject  <package_id> --by "Name" --reason "..."
```

`approve` refuses when the memo is NO_GO (unless `--override "reason"`), any placeholder remains,
the quote is incomplete, or the deadline has passed.

## Layout

```
adam_tender/        code: crew.py, dry_run.py, logic.py, approval.py, package.py, tools/, web/
adam_tender/config/ agents.yaml, tasks.yaml
knowledge/          catalog, price lists, pricing rules, KSA rules, buyers, red flags, profile, templates
tenders/inbox/      drop tender files here (pdf, docx, md, txt)
outputs/            runs/ (logs), pending/, approved/, rejected/ (git-ignored)
```

## Before real use

Items marked **[FILL]** and **[VERIFY]** in `knowledge/` must be completed:
- T-TECKS price list, lead times, weights, HS codes and datasheets (`ttecks_price_list.csv`, `ttecks_catalog.json`).
  Until then every real quote is `NEEDS_TTECKS_QUOTE`. The sample price list is fake.
- ADAM and T-TECKS facts and the written agreement (`company_profile.yaml`).
- A Saudi partner (CR holder) for Etimad tenders, or a MISA licence.
- 60 Hz versions and SABER classification for each product.
- A Saudi procurement lawyer to confirm KSA-01, KSA-02, KSA-08 and KSA-10.
