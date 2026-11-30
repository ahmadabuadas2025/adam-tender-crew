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
from pathlib import Path
from typing import Any

import yaml
from crewai import LLM, Agent, Crew, Process, Task

from . import logic, settings
from .events import AGENTS, RunLog
from .narrate import describe
from .package import mark_seen, write_package, write_rejected
from .schemas import (BuyerVerification, ComplianceReport, FitReport, GoNoGoMemo, PriceQuote, ProposalDraft, Tender,
                      TenderList)
from .tools import (BuyerVerificationTool, CatalogSearchTool, CompanyProfileTool, ComplianceChecklistTool,
                    PricingCalculatorTool, ProposalTemplateTool, TenderFileReaderTool, TenderSourcesTool)
from .tools.buyer_check import verify_buyer
from .tools.company_profile import get_profile
from .tools.pricing import calculate_quote
from .tools.tender_reader import read_tender_file

CONFIG = Path(__file__).parent / "config"
SCHEMAS = {"Tender": Tender, "TenderList": TenderList, "BuyerVerification": BuyerVerification,
           "FitReport": FitReport, "ComplianceReport": ComplianceReport, "PriceQuote": PriceQuote,
           "ProposalDraft": ProposalDraft, "GoNoGoMemo": GoNoGoMemo}
TASK_AGENT = {"scout_task": "scout", "verify_task": "verifier", "match_task": "matcher",
              "compliance_task": "compliance", "pricing_task": "pricing", "proposal_task": "writer",
              "review_task": "manager"}
STAGE_A = ["scout_task", "verify_task"]
STAGE_B1 = ["match_task", "compliance_task", "pricing_task"]
STAGE_C = ["proposal_task"]
STAGE_D = ["review_task"]
STAGE_B = STAGE_B1 + STAGE_C + STAGE_D  # all later tasks, for building/inspection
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


NO_LLM_MSG = ("No LLM key found. Add GROQ_API_KEY, GEMINI_API_KEY or OPENROUTER_API_KEY (free tiers) "
              "or ANTHROPIC_API_KEY to .env.")


def build_llm(cfg: dict | None = None, kind: str = "main") -> LLM:
    cfg = cfg or settings.llm_settings(kind)
    if not cfg:
        raise NoLLMConfigured(NO_LLM_MSG)
    kwargs: dict[str, Any] = {"model": cfg["model"], "api_key": cfg["api_key"], "temperature": 0.1,
                              "max_tokens": int(os.getenv("LLM_MAX_TOKENS") or cfg.get("max_tokens", 8000))}
    if cfg.get("base_url"):
        kwargs["base_url"] = cfg["base_url"]
    return LLM(**kwargs)


def is_provider_exhausted(e: BaseException) -> bool:
    """Errors worth retrying on the next provider: limits, quota, outages, bad/missing model or key."""
    t = str(e).lower()
    return any(s in t for s in ("429", "rate limit", "quota", "resource_exhausted", "503", "502", "500 ",
                                "overloaded", "unavailable", "timed out", "timeout", "connection",
                                "404", "not found", "401", "403", "invalid api key", "authentication",
                                "413", "request too large", "rate_limit_exceeded", "tokens per minute",
                                "context length", "context_length", "maximum context"))


def max_rpm() -> int:
    return int(os.getenv("LLM_MAX_RPM", "20"))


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

    def __init__(self, run: RunLog, llm_cfg: dict | None = None, price_list: Path | None = None):
        self.price_list = price_list
        self.run = run
        self.agent_cfg, self.task_cfg = load_config()
        self.llm_cfg = llm_cfg or settings.llm_settings()
        self.main_llm = build_llm(self.llm_cfg)
        self.scout_llm = self.main_llm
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
        crew = Crew(agents=list(agents.values()), tasks=tasks, process=Process.sequential, verbose=True,
                    max_rpm=max_rpm())
        self._start(names[0])
        crew.kickoff(inputs=inputs)

    def output(self, name: str):
        """The task's structured output. If CrewAI could not parse the model's answer (small models
        often wrap JSON in extra text), extract and validate the JSON ourselves."""
        out = self.tasks[name].output
        if getattr(out, "pydantic", None) is not None:
            return out.pydantic
        schema = SCHEMAS[self.task_cfg[name]["output"]]
        parsed = parse_json_output(getattr(out, "raw", "") or "", schema)
        if parsed is not None:
            self.run.emit("agent_thought", f"Read {schema.__name__} from the model's raw answer",
                          agent=TASK_AGENT[name])
            return parsed
        if name == "scout_task" and self.run.source_text:
            self.run.emit("agent_thought", "Model answer was not valid JSON; parsed the tender file by rules instead",
                          agent="scout")
            return logic.parse_tender_text(self.run.source_text, "inbox file")
        raise ValueError(f"{AGENT_NAMES[TASK_AGENT[name]]} returned no valid {schema.__name__}. "
                         f"Try again or use a stronger model.")


def parse_json_output(raw: str, schema):
    """Find the first JSON object in `raw` that validates against `schema`, else None."""
    import re as _re
    text = _re.sub(r"```(?:json)?", "", raw)
    dec = json.JSONDecoder()
    for start in [m.start() for m in _re.finditer(r"\{", text)][:20]:
        try:
            obj, _ = dec.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            try:
                return schema.model_validate(obj)
            except Exception:  # noqa: BLE001 - try the next candidate object
                continue
    return None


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
        return tender.model_dump_json(indent=1), "The record came from the opportunity search.", tender.title_en
    text = read_tender_file(file)
    hint = (f"The text came from tenders/inbox/{Path(file).name}. You may call tender_file_reader with path "
            f"'{Path(file).name}' to re-read it. Set source to the source the file names, or 'inbox file'. "
            f"Files created from the opportunity search hold a public listing summary, not the full tender "
            f"documents: missing details are unknown, not suspicious.")
    return json.dumps({"file": Path(file).name, "text": text}, ensure_ascii=False), hint, Path(file).name


def friendly_error(e: BaseException) -> str:
    """Short, plain message for the dashboard; the full error stays in the run's error.txt."""
    text = str(e)
    low = text.lower()
    if "429" in text or "rate limit" in low or "quota" in low or "resource_exhausted" in low:
        hint = " OpenRouter's free models allow about 50 requests a day." if "free-models-per-day" in text else ""
        return ("Every configured language model hit its rate limit." + hint +
                " Add another free key (Groq or Gemini) to .env, wait for the daily reset, or add credits.")
    if "404" in text and "model" in low:
        return "The model in .env is not available. Pick another model (it must support tool calling)."
    if "401" in text or "403" in text or "authentication" in low or "api key" in low:
        return "An API key in .env was refused. Check the key."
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


class _ProviderChain:
    """Runs a stage on the first provider; on a limit or outage, retries the stage on the next one."""

    def __init__(self, run: RunLog):
        self.run = run
        self.candidates = settings.llm_candidates()
        if not self.candidates:
            raise NoLLMConfigured(NO_LLM_MSG)
        self.i = 0

    @property
    def cfg(self) -> dict:
        return self.candidates[self.i]

    def stage(self, names: list[str], inputs: dict, earlier: dict | None = None) -> CrewRunner:
        while True:
            cr = CrewRunner(self.run, self.cfg)
            self.run.last_quote = None
            try:
                cr.kickoff_stage(names, inputs, earlier)
                return cr
            except Exception as e:  # noqa: BLE001
                if not is_provider_exhausted(e) or self.i + 1 >= len(self.candidates):
                    raise
                self.run.write_text(f"provider_error_{self.cfg['provider']}.txt", str(e))
                old = self.cfg
                self.i += 1
                reason = "hit its rate limit" if any(k in str(e).lower() for k in ("429", "413", "rate", "quota", "tokens per")) \
                    else "is unavailable"
                self.run.emit("provider_switch", f"{old['provider']} {reason}. "
                              f"Retrying this stage with {self.cfg['provider']}.", agent=self.run.active_agent,
                              from_provider=old["provider"], to_provider=self.cfg["provider"], model=self.cfg["model"])


def compact(name: str, obj) -> str:
    """Short JSON of an earlier result, so later prompts stay under free-tier request limits."""
    d = json.loads(obj.model_dump_json())
    if name == "scout_task":
        d["raw_text_excerpt"] = (d.get("raw_text_excerpt") or "")[:800]
    elif name == "verify_task":
        d = {k: d[k] for k in ("trust_level", "recommendation", "red_flags", "matched_known_buyer", "deadline_ok")}
    elif name == "match_task":
        d["lines"] = [{k: l[k] for k in ("requested_item", "quantity", "ttecks_product_id", "ttecks_product_name",
                                         "match_level", "match_score", "gaps", "required_customization")}
                      for l in d["lines"]]
    elif name == "compliance_task":
        d["requirements"] = [f"{r['rule_id']}: {r['description']} ({r['status']}, {r['owner']}"
                             f"{', blocking' if r['blocking'] else ''})" for r in d["requirements"] if r["applies"]]
        d["documents_to_prepare"] = d["documents_to_prepare"][:12]
    elif name == "proposal_task":
        d = {"placeholders": len(d["placeholders"]), "attachments_needed": d["attachments_needed"],
             "financial_proposal_md": d["financial_proposal_md"],
             "technical_proposal_start": d["technical_proposal_md"][:1200],
             "compliance_matrix_md": d["compliance_matrix_md"][:1500]}
    return json.dumps(d, ensure_ascii=False)


def _run_live(run: RunLog, file: str | None, tender_in: Tender | None) -> dict:
    chain = _ProviderChain(run)
    tender_json, hint, label = _tender_input(file, tender_in)
    run.write_text("input_tender.json", tender_json)
    run.source_text = read_tender_file(file) if file else tender_in.raw_text_excerpt
    names = " → ".join(c["provider"] for c in chain.candidates)
    run.emit("run_started", f"Live run on {label} with {chain.cfg['model']}", mode="live", file=file,
             model=chain.cfg["model"], chain=names)
    company = json.dumps(get_profile("ttecks")["ttecks"], ensure_ascii=False)
    inputs = {"tender_json": tender_json, "today": settings.today().isoformat(), "company": company,
              "min_days": settings.min_days_to_prepare(), "source_hint": hint}
    by_rules: list[str] = []

    def stage(names: list[str], earlier: dict | None = None) -> CrewRunner | None:
        """Run a stage on the model chain. If every model is out of quota, return None (rules take over)."""
        try:
            return chain.stage(names, inputs, earlier)
        except Exception as e:  # noqa: BLE001
            if not is_provider_exhausted(e):
                raise
            run.write_text(f"stage_error_{names[0]}.txt", str(e))
            run.emit("provider_switch", f"No language model is available for this step ({friendly_error(e)[:100]}) "
                     f"Finishing it with the built-in rules.", agent=TASK_AGENT[names[0]], to_provider="rules",
                     model="built-in rules")
            return None

    def take(cr: CrewRunner | None, name: str, rules):
        key = TASK_AGENT[name]
        if cr is not None:
            try:
                return cr.output(name)
            except ValueError as e:
                run.emit("agent_thought", f"{e} Using the built-in rules for this step.", agent=key)
        by_rules.append(AGENT_NAMES[key])
        run.active_agent = key
        run.emit("agent_started", f"{AGENT_NAMES[key]} started (built-in rules)", agent=key, task="rules")
        out = rules()
        stamp, summary, tone = describe(key, out)
        run.write_json(f"{[k for k, _ in AGENTS].index(key) + 1:02d}_{key}.json", out)
        run.emit("agent_finished", summary + " (built-in rules)", agent=key, stamp=stamp, tone=tone, output=out)
        return out

    cr = stage(STAGE_A)
    tender: Tender = take(cr, "scout_task", lambda: logic.parse_tender_text(run.source_text, label))
    if not tender.raw_text_excerpt.strip():
        tender.raw_text_excerpt = (run.source_text or "")[:3000]
    if not tender.title_en.strip():
        tender.title_en = tender.title_ar or label
    if not tender.requested_items:
        # Public listings carry no item list; match on the title until the Etimad documents are read.
        tender.requested_items = [tender.title_ar or tender.title_en]
        tender.notes = ((tender.notes + "; ") if tender.notes else "") + (
            "Item list not in the listing: matched on the title only. Buy the documents on Etimad for the real items.")
    det = verify_buyer(buyer_name=tender.buyer_name, contact_email=tender.contact_email, url=tender.source_url,
                       tender_ref=tender.tender_ref,
                       deadline=tender.submission_deadline.isoformat() if tender.submission_deadline else None,
                       text=run.source_text, source=tender.source)
    ver = _stricter(take(cr, "verify_task", lambda: BuyerVerification(**det)), det)
    pkg_id = logic.package_id(tender)
    if ver.recommendation == "stop":
        folder = write_rejected(pkg_id, tender, ver, run.run_id)
        mark_seen(tender)
        run.emit("tender_stopped", f"Stopped: {len(ver.red_flags)} red flag(s). Written to outputs/rejected/",
                 agent="verifier", package_id=pkg_id, red_flags=ver.red_flags)
        msg = f"Tender stopped by the verifier. See outputs/rejected/{pkg_id}"
        run.emit("run_finished", msg, status="stopped", package_id=pkg_id)
        return {"status": "stopped", "package_id": pkg_id, "path": str(folder), "message": msg, "run_id": run.run_id}

    run.emit("handoff", f"{AGENT_NAMES['verifier']} → {AGENT_NAMES['matcher']}", agent="verifier", to="matcher")
    earlier = {"scout_task": compact("scout_task", tender), "verify_task": compact("verify_task", ver)}
    # One agent per stage: if a model runs out mid-way, finished agents' work is kept.
    cr = stage(["match_task"], earlier)
    fit: FitReport = take(cr, "match_task", lambda: logic.fit_report(tender))
    earlier["match_task"] = compact("match_task", fit)
    run.emit("handoff", f"{AGENT_NAMES['matcher']} → {AGENT_NAMES['compliance']}", agent="matcher", to="compliance")
    cr = stage(["compliance_task"], earlier)
    comp: ComplianceReport = take(cr, "compliance_task", lambda: logic.compliance_report(tender, fit))
    earlier["compliance_task"] = compact("compliance_task", comp)
    run.emit("handoff", f"{AGENT_NAMES['compliance']} → {AGENT_NAMES['pricing']}", agent="compliance", to="pricing")
    cr = stage(["pricing_task"], earlier)
    tool_quote = run.last_quote["quote"] if (cr is not None and run.last_quote) else None
    quote: PriceQuote = tool_quote or take(
        cr, "pricing_task", lambda: calculate_quote(**logic.pricing_inputs(tender, fit, comp))["quote"])

    earlier |= {"match_task": compact("match_task", fit), "compliance_task": compact("compliance_task", comp),
                "pricing_task": quote.model_dump_json()}
    run.emit("handoff", f"{AGENT_NAMES['pricing']} → {AGENT_NAMES['writer']}", agent="pricing", to="writer")
    cr = stage(STAGE_C, earlier)
    prop: ProposalDraft = take(cr, "proposal_task", lambda: logic.proposal_draft(tender, fit, comp, quote))

    earlier["proposal_task"] = compact("proposal_task", prop)
    run.emit("handoff", f"{AGENT_NAMES['writer']} → {AGENT_NAMES['manager']}", agent="writer", to="manager")
    cr = stage(STAGE_D, earlier)
    memo: GoNoGoMemo = take(cr, "review_task", lambda: logic.review_memo(tender, ver, fit, comp, quote, prop))
    if by_rules:
        memo.reasons.append("Done by built-in rules because no language model was available: " + ", ".join(by_rules))

    # Enforce: tool numbers only.
    fin_errors = logic.check_financial_numbers(prop.financial_proposal_md, quote)
    if fin_errors:
        prop.financial_proposal_md = logic.financial_md(tender, quote)
        memo.consistency_errors.append("Writer's financial proposal had numbers not in the PriceQuote; "
                                       "replaced with the calculator's table: " + "; ".join(fin_errors))
    texts = [prop.cover_letter_md, prop.technical_proposal_md, prop.financial_proposal_md,
             prop.compliance_matrix_md, prop.arabic_summary_md or ""]
    prop.placeholders = sorted(set(m for t in texts for m in logic.PLACEHOLDER_RE.findall(t)))
    weights = settings.pricing_rules()["scoring"]["weights"]
    floor = logic.scorecard(ver, fit, comp, quote, tender)
    memo.scorecard = {k: max(0, min(int(memo.scorecard.get(k, floor[k])), w)) for k, w in weights.items()}
    memo = logic.apply_memo_rules(memo, ver, comp, quote)

    folder = write_package(pkg_id, tender, ver, fit, comp, quote, prop, memo, logic.memo_md(tender, memo),
                           run.run_id)
    mark_seen(tender)
    msg = f"{memo.recommendation} ({memo.score}/100). Package in outputs/pending/{pkg_id}"
    run.emit("package_written", f"Package written to outputs/pending/{pkg_id}. Waiting for a person to approve.",
             package_id=pkg_id, recommendation=memo.recommendation, score=memo.score)
    run.emit("run_finished", msg, status="pending", package_id=pkg_id)
    return {"status": "pending", "package_id": pkg_id, "path": str(folder), "recommendation": memo.recommendation,
            "score": memo.score, "message": msg, "run_id": run.run_id}


def check_providers() -> list[dict]:
    """Send one tiny request to each configured provider. Costs one request per provider."""
    out = []
    for cfg in settings.llm_candidates():
        item = {"provider": cfg["provider"], "model": cfg["model"]}
        try:
            reply = build_llm(cfg).call("Reply with the single word OK.")
            item.update(ok=True, message=str(reply).strip()[:40] or "OK")
        except Exception as e:  # noqa: BLE001
            item.update(ok=False, message=friendly_error(e))
        out.append(item)
    return out
