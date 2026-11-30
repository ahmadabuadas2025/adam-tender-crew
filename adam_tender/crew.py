"""Builds the 7 agents and tasks from YAML and runs them once per tender (BUILD_SPEC section 6).

Flow: stage A (scout -> verify) then, unless the verifier says stop, stage B
(match -> compliance -> pricing -> proposal -> review). Splitting into two sequential
crews is how the early stop is done: the remaining tasks never start for a stopped tender.

Hard rules enforced in code after the LLM:
- the verifier can only make the deterministic buyer check stricter, never looser;
- the package uses the pricing tool's own numbers, never the LLM's copy;
- the financial proposal must contain only PriceQuote numbers (guardrail + final check);
- the memo rules (suspicious -> NO_GO, incomplete quote -> at best GO_WITH_CONDITIONS, score < 50 -> NO_GO).
"""
from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from crewai import LLM, Agent, Crew, Process, Task

from . import logic, settings
from .events import AGENTS, RunLog
from .narrate import describe
from .package import mark_seen, seen_refs, write_package, write_rejected
from .schemas import (BuyerVerification, ComplianceReport, FitReport, GoNoGoMemo, PriceQuote, ProposalDraft, Tender,
                      TenderList)
from .tools import (BuyerVerificationTool, CatalogSearchTool, CompanyProfileTool, ComplianceChecklistTool,
                    PricingCalculatorTool, ProposalTemplateTool, TenderFileReaderTool, TenderSourcesTool)
from .tools.buyer_check import verify_buyer
from .tools.company_profile import get_profile
from .tools.pricing import SAMPLE_PRICE_LIST
from .tools.tender_reader import read_tender_file

CONFIG = Path(__file__).parent / "config"
SCHEMAS = {"Tender": Tender, "TenderList": TenderList, "BuyerVerification": BuyerVerification,
           "FitReport": FitReport, "ComplianceReport": ComplianceReport, "PriceQuote": PriceQuote,
           "ProposalDraft": ProposalDraft, "GoNoGoMemo": GoNoGoMemo}
TASK_AGENT = {"scout_task": "scout", "verify_task": "verifier", "match_task": "matcher",
              "compliance_task": "compliance", "pricing_task": "pricing", "proposal_task": "writer",
              "review_task": "manager"}
STAGE_A = ["scout_task", "verify_task"]
STAGE_B = ["match_task", "compliance_task", "pricing_task", "proposal_task", "review_task"]
AGENT_NAMES = dict(AGENTS)
TRUST_ORDER = ["verified", "likely", "unverified", "suspicious"]
REC_ORDER = ["proceed", "proceed_with_caution", "stop"]


class NoLLMConfigured(RuntimeError):
    pass


def load_config() -> tuple[dict, dict]:
    with open(CONFIG / "agents.yaml", encoding="utf-8") as f:
        agents = yaml.safe_load(f)
    with open(CONFIG / "tasks.yaml", encoding="utf-8") as f:
        tasks = yaml.safe_load(f)
    return agents, tasks


def build_llm(kind: str = "main") -> LLM:
    cfg = settings.llm_settings(kind)
    if not cfg:
        raise NoLLMConfigured("No LLM key found. Set ANTHROPIC_API_KEY or OPENROUTER_API_KEY in .env, "
                              "or use `python -m adam_tender dry-run`.")
    kwargs: dict[str, Any] = {"model": cfg["model"], "api_key": cfg["api_key"], "temperature": 0.1}
    if cfg.get("base_url"):
        kwargs["base_url"] = cfg["base_url"]
    return LLM(**kwargs)


def build_tools(names: list[str], price_list: Path | None = None) -> list:
    tools = []
    for n in names:
        if n == "tender_sources":
            tools.append(TenderSourcesTool())
        elif n == "tender_file_reader":
            tools.append(TenderFileReaderTool())
        elif n == "buyer_verification":
            tools.append(BuyerVerificationTool())
        elif n == "catalog_search":
            tools.append(CatalogSearchTool())
        elif n == "compliance_checklist":
            tools.append(ComplianceChecklistTool())
        elif n == "company_profile":
            tools.append(CompanyProfileTool())
        elif n == "pricing_calculator":
            tools.append(PricingCalculatorTool(price_list_path=price_list))
        elif n == "proposal_template":
            tools.append(ProposalTemplateTool())
        elif n == "serper" and os.getenv("SERPER_API_KEY"):
            from crewai_tools import SerperDevTool  # read-only web search
            tools.append(SerperDevTool())
        elif n == "scrape":
            try:
                from crewai_tools import ScrapeWebsiteTool  # read-only page fetch
                tools.append(ScrapeWebsiteTool())
            except Exception:  # noqa: BLE001 - optional tool
                pass
    return tools


class CrewRunner:
    """One live run for one tender, with dashboard events."""

    def __init__(self, run: RunLog, price_list: Path | None = None):
        self.price_list = price_list
        self.run = run
        self.agent_cfg, self.task_cfg = load_config()
        self.main_llm = build_llm("main")
        self.scout_llm = build_llm("scout")
        self.tasks: dict[str, Task] = {}
        self.order: list[str] = []
        self.guard: dict[str, Any] = {"proposal_attempts": 0, "proposal_errors": []}

    # ---- events -----------------------------------------------------------
    def _step_callback(self, key: str):
        def cb(step: Any) -> None:
            text = getattr(step, "thought", None) or getattr(step, "text", None) or getattr(step, "output", None) or str(step)
            tool = getattr(step, "tool", None)
            msg = f"Using {tool}" if tool else str(text)[:280]
            self.run.emit("agent_thought", msg, agent=key, detail=str(text)[:1200])
        return cb

    def _task_callback(self, task_name: str):
        key = TASK_AGENT[task_name]

        def cb(output: Any) -> None:
            obj = getattr(output, "pydantic", None)
            idx = [k for k, _ in AGENTS].index(key) + 1
            self.run.write_json(f"{idx:02d}_{key}.json", obj if obj is not None else {"raw": getattr(output, "raw", "")})
            stamp, summary, tone = describe(key, obj)
            self.run.emit("agent_finished", summary, agent=key, stamp=stamp, tone=tone, output=obj)
            pos = self.order.index(task_name)
            if pos + 1 < len(self.order):
                nxt = TASK_AGENT[self.order[pos + 1]]
                self.run.emit("handoff", f"{AGENT_NAMES[key]} → {AGENT_NAMES[nxt]}", agent=key, to=nxt)
                self._start(self.order[pos + 1])
        return cb

    def _start(self, task_name: str) -> None:
        key = TASK_AGENT[task_name]
        self.run.active_agent = key
        first_line = self.task_cfg[task_name]["expected_output"]
        self.run.emit("agent_started", f"{AGENT_NAMES[key]} started", agent=key, task=first_line)

    # ---- guardrails -------------------------------------------------------
    def _verify_guardrail(self, output):  # no annotation: CrewAI inspects it
        v = getattr(output, "pydantic", None)
        if v is None:
            return False, "Return a BuyerVerification JSON object."
        if any("(critical)" in f for f in v.red_flags) and v.recommendation != "stop":
            return False, "A critical red flag is present: trust_level must be 'suspicious' and recommendation 'stop'."
        return True, output

    def _proposal_guardrail(self, output):  # no annotation: CrewAI inspects it
        p = getattr(output, "pydantic", None)
        quote = self._quote()
        if p is None or quote is None:
            return True, output
        errors = logic.check_financial_numbers(p.financial_proposal_md, quote)
        self.guard["proposal_attempts"] += 1
        if errors and self.guard["proposal_attempts"] <= 2:
            self.run.emit("guardrail", f"Proposal rejected: {len(errors)} number(s) not in the PriceQuote", agent="writer",
                          errors=errors)
            return False, ("These numbers are not in the PriceQuote: " + "; ".join(errors) +
                           ". Copy numbers exactly from the PriceQuote and write no other money amounts.")
        self.guard["proposal_errors"] = errors
        return True, output

    def _quote(self) -> PriceQuote | None:
        if self.run.last_quote:
            return self.run.last_quote["quote"]
        t = self.tasks.get("pricing_task")
        return getattr(getattr(t, "output", None), "pydantic", None) if t else None

    # ---- build ------------------------------------------------------------
    def _agent(self, key: str) -> Agent:
        c = self.agent_cfg[key]
        return Agent(role=c["role"].strip(), goal=c["goal"].strip(), backstory=c["backstory"].strip(),
                     tools=build_tools(c.get("tools", []), self.price_list), llm=self.scout_llm if key == "scout" else self.main_llm,
                     allow_delegation=False, verbose=True, max_iter=15, step_callback=self._step_callback(key))

    def _task(self, name: str, agents: dict[str, Agent], earlier: dict[str, str]) -> Task:
        c = self.task_cfg[name]
        desc = c["description"].strip()
        context = []
        for dep in c.get("context") or []:
            if dep in self.tasks and dep in self.order:
                context.append(self.tasks[dep])
            elif dep in earlier:  # output from an earlier stage, passed as text
                desc = f"Result of {dep} (earlier stage):\n{earlier[dep]}\n\n" + desc
        kwargs: dict[str, Any] = dict(description=desc, expected_output=c["expected_output"].strip(),
                                      agent=agents[c["agent"]], output_pydantic=SCHEMAS[c["output"]],
                                      context=context, callback=self._task_callback(name))
        if name == "verify_task":
            kwargs.update(guardrail=self._verify_guardrail, guardrail_max_retries=2)
        if name == "proposal_task":
            kwargs.update(guardrail=self._proposal_guardrail, guardrail_max_retries=3)
        t = Task(**kwargs)
        self.tasks[name] = t
        return t

    def kickoff_stage(self, names: list[str], inputs: dict, earlier: dict[str, str] | None = None) -> None:
        self.order = names
        agents = {TASK_AGENT[n]: self._agent(TASK_AGENT[n]) for n in names}
        tasks = [self._task(n, agents, earlier or {}) for n in names]
        crew = Crew(agents=list(agents.values()), tasks=tasks, process=Process.sequential, verbose=True)
        self._start(names[0])
        crew.kickoff(inputs=inputs)

    def output(self, name: str):
        return self.tasks[name].output.pydantic


def _stricter(llm: BuyerVerification, det: dict) -> BuyerVerification:
    """Merge the LLM verdict with the deterministic check on the original text.

    The LLM can never loosen the deterministic verdict. A hard "stop" (no package at all) needs a
    critical flag that the deterministic check found in the original wording; an LLM-only stop is
    kept as a suspicious trust level, so the package is still built but the memo is NO_GO and a
    person sees why. This protects against an LLM that invents or misreads tender text.
    """
    v = llm.model_copy()
    if TRUST_ORDER.index(det["trust_level"]) > TRUST_ORDER.index(v.trust_level):
        v.trust_level = det["trust_level"]
    if REC_ORDER.index(det["recommendation"]) > REC_ORDER.index(v.recommendation):
        v.recommendation = det["recommendation"]
    if v.recommendation == "stop" and det["recommendation"] != "stop":
        v.recommendation = "proceed_with_caution"
        v.red_flags.append("Verifier agent recommended stop, but no critical red flag was found in the original "
                           "tender text. Continued so a person can review; the memo will be NO_GO while trust "
                           "is suspicious.")
    v.red_flags = list(dict.fromkeys(det["red_flags"] + v.red_flags))
    v.evidence = list(dict.fromkeys(det["evidence"] + v.evidence))
    return v


def _tender_input(file: str | None, tender: Tender | None) -> tuple[str, str, str]:
    if tender is not None:
        return tender.model_dump_json(indent=1), "The record came from the scout's search.", tender.title_en
    text = read_tender_file(file)
    hint = (f"The text came from tenders/inbox/{Path(file).name}. You may call tender_file_reader with path "
            f"'{Path(file).name}' to re-read it. Set source to the source the file names, or 'inbox file'.")
    if Path(file).name.upper().startswith("SAMPLE"):
        hint += (" TEST MODE: this file is a deliberate test fixture written by ADAM. Its 'SAMPLE - NOT A REAL "
                 "TENDER' and 'fictional' labels are expected and are NOT red flags. Judge every other check "
                 "(buyer, domains, fees, deadlines, documents requested) exactly as if the tender were real.")
    return json.dumps({"file": Path(file).name, "text": text}, ensure_ascii=False), hint, Path(file).name


def friendly_error(e: Exception) -> str:
    """Short, plain message for the dashboard; the full error stays in the server log."""
    text = str(e)
    if "429" in text or "rate limit" in text.lower():
        hint = " OpenRouter's free models allow about 50 requests a day." if "free-models-per-day" in text else ""
        return ("The language model's rate limit was reached." + hint +
                " Try again after the daily reset, add credits or another key, or use a dry run.")
    if "404" in text and "model" in text.lower():
        return "The model in .env is not available. Pick another model (it must support tool calling)."
    if "401" in text or "authentication" in text.lower() or "api key" in text.lower():
        return "The API key in .env was refused. Check the key."
    return f"Run failed: {text[:240]}"


def run_live(file: str | None = None, tender: Tender | None = None, run: RunLog | None = None) -> dict:
    """Run the 7-agent crew on one tender. Writes a package to outputs/pending/ (or rejected/)."""
    settings.ensure_dirs()
    run = run or RunLog("live", label=file or (tender.tender_ref if tender else ""))
    with run:
        try:
            return _run_live(run, file, tender)
        except Exception as e:  # noqa: BLE001 - logged for the dashboard, then re-raised
            msg = friendly_error(e)
            run.write_text("error.txt", str(e))
            run.emit("error", msg, agent=run.active_agent)
            run.emit("run_finished", msg, status="error")
            raise


def _run_live(run: RunLog, file: str | None, tender_in: Tender | None) -> dict:
    cfg = settings.llm_settings()
    tender_json, hint, label = _tender_input(file, tender_in)
    run.write_text("input_tender.json", tender_json)
    run.source_text = read_tender_file(file) if file else tender_in.raw_text_excerpt
    run.emit("run_started", f"Live run on {label} with {cfg.get('model', '?')}", mode="live", file=file,
             model=cfg.get("model"))
    sample = label.upper().startswith("SAMPLE")
    company = json.dumps(get_profile("adam")["adam"], ensure_ascii=False)
    inputs = {"tender_json": tender_json, "today": settings.today().isoformat(), "company": company,
              "min_days": settings.min_days_to_prepare(), "source_hint": hint}

    # SAMPLE files price against the fake sample list (clearly labelled); real tenders use the real list.
    cr = CrewRunner(run, SAMPLE_PRICE_LIST if sample else None)
    cr.kickoff_stage(STAGE_A, inputs)
    tender: Tender = cr.output("scout_task")
    det = verify_buyer(buyer_name=tender.buyer_name, contact_email=tender.contact_email, url=tender.source_url,
                       tender_ref=tender.tender_ref,
                       deadline=tender.submission_deadline.isoformat() if tender.submission_deadline else None,
                       text=run.source_text, source=tender.source)
    ver = _stricter(cr.output("verify_task"), det)
    pkg_id = logic.package_id(tender)
    if ver.recommendation == "stop":
        folder = write_rejected(pkg_id, tender, ver, run.run_id, sample)
        mark_seen(tender)
        run.emit("tender_stopped", f"Stopped: {len(ver.red_flags)} red flag(s). Written to outputs/rejected/",
                 agent="verifier", package_id=pkg_id, red_flags=ver.red_flags)
        msg = f"Tender stopped by the verifier. See outputs/rejected/{pkg_id}"
        run.emit("run_finished", msg, status="stopped", package_id=pkg_id)
        return {"status": "stopped", "package_id": pkg_id, "path": str(folder), "message": msg, "run_id": run.run_id}

    run.emit("handoff", f"{AGENT_NAMES['verifier']} → {AGENT_NAMES['matcher']}", agent="verifier", to="matcher")
    earlier = {"scout_task": tender.model_dump_json(indent=1), "verify_task": ver.model_dump_json(indent=1)}
    cr.kickoff_stage(STAGE_B, inputs, earlier)

    fit: FitReport = cr.output("match_task")
    comp: ComplianceReport = cr.output("compliance_task")
    quote = cr._quote() or cr.output("pricing_task")
    if sample and not any(a.startswith("SAMPLE PRICES") for a in quote.assumptions):
        quote.assumptions.insert(0, "SAMPLE PRICES: costs come from ttecks_price_list.SAMPLE.csv and are fake.")
    prop: ProposalDraft = cr.output("proposal_task")
    memo: GoNoGoMemo = cr.output("review_task")

    # Enforce: tool numbers only.
    fin_errors = logic.check_financial_numbers(prop.financial_proposal_md, quote)
    if fin_errors:
        prop.financial_proposal_md = logic.financial_md(tender, quote, settings.SAMPLE_BANNER if sample else "")
        memo.consistency_errors.append("Writer's financial proposal had numbers not in the PriceQuote; "
                                       "replaced with the calculator's table: " + "; ".join(fin_errors))
    texts = [prop.cover_letter_md, prop.technical_proposal_md, prop.financial_proposal_md,
             prop.compliance_matrix_md, prop.arabic_summary_md or ""]
    prop.placeholders = sorted(set(m for t in texts for m in logic.PLACEHOLDER_RE.findall(t)))
    weights = settings.pricing_rules()["scoring"]["weights"]
    floor = logic.scorecard(ver, fit, comp, quote, tender)
    memo.scorecard = {k: max(0, min(int(memo.scorecard.get(k, floor[k])), w)) for k, w in weights.items()}
    memo = logic.apply_memo_rules(memo, ver, comp, quote)

    folder = write_package(pkg_id, tender, ver, fit, comp, quote, prop, memo, logic.memo_md(tender, memo, sample),
                           run.run_id, sample)
    mark_seen(tender)
    msg = f"{memo.recommendation} ({memo.score}/100). Package in outputs/pending/{pkg_id}"
    run.emit("package_written", f"Package written to outputs/pending/{pkg_id}. Waiting for a person to approve.",
             package_id=pkg_id, recommendation=memo.recommendation, score=memo.score)
    run.emit("run_finished", msg, status="pending", package_id=pkg_id)
    return {"status": "pending", "package_id": pkg_id, "path": str(folder), "recommendation": memo.recommendation,
            "score": memo.score, "message": msg, "run_id": run.run_id}


def run_scout(lookback_days: int | None = None) -> Path:
    """Scout command: search sources and save a TenderList to tenders/found/. Skips seen refs."""
    settings.ensure_dirs()
    lookback = lookback_days or int(os.getenv("TENDER_LOOKBACK_DAYS", "14"))
    run = RunLog("scout", label="search")
    with run:
        agent_cfg, _ = load_config()
        c = agent_cfg["scout"]
        agent = Agent(role=c["role"].strip(), goal=c["goal"].strip(), backstory=c["backstory"].strip(),
                      tools=build_tools(c["tools"]), llm=build_llm("scout"), allow_delegation=False,
                      verbose=True, max_iter=15)
        today = settings.today()
        desc = (f"Today is {today}. Find tenders published in the last {lookback} days that close at least "
                f"{settings.min_days_to_prepare()} days from today, for technical, vocational and engineering lab "
                f"training equipment in Saudi Arabia. Call tender_sources first for the source list, Arabic and "
                f"English search terms, and inbox files. Use web search and page reading only on public pages; never "
                f"log in or submit forms. Skip these already-seen refs: {sorted(seen_refs())}. Record the source URL "
                f"for every tender and leave unknown fields null. If you find nothing reliable, return an empty list.")
        task = Task(description=desc, expected_output="A TenderList (JSON).", agent=agent, output_pydantic=TenderList)
        run.active_agent = "scout"
        run.emit("run_started", "Scout search started", mode="scout")
        run.emit("agent_started", "Tender Scout started", agent="scout", task="Search sources")
        Crew(agents=[agent], tasks=[task], process=Process.sequential, verbose=True).kickoff()
        found: TenderList = task.output.pydantic
        seen = seen_refs()
        found.tenders = [t for t in found.tenders if not t.tender_ref or t.tender_ref not in seen]
        path = settings.FOUND / f"{date.today():%Y%m%d}-{run.run_id}.json"
        path.write_text(found.model_dump_json(indent=2), encoding="utf-8")
        run.emit("agent_finished", f"Found {len(found.tenders)} tender(s)", agent="scout",
                 stamp=f"{len(found.tenders)} found", tone="ok", output=found)
        run.emit("run_finished", f"Saved to {path.name}", status="done", path=str(path))
    return path
