"""The crew must build (agents, tasks, context wiring, guardrails) without calling any LLM."""
import json

from ttecks_tender import crew as crew_mod
from ttecks_tender.events import RunLog


def test_crew_builds_all_stages(isolated_outputs, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-used")
    run = RunLog("test")
    runner = crew_mod.CrewRunner(run)
    for stage in (crew_mod.STAGE_A, crew_mod.STAGE_B):
        runner.order = stage
        agents = {crew_mod.TASK_AGENT[n]: runner._agent(crew_mod.TASK_AGENT[n]) for n in stage}
        earlier = {"scout_task": "{}", "verify_task": "{}"}
        tasks = [runner._task(n, agents, earlier) for n in stage]
        assert len(tasks) == len(stage)
    assert runner.tasks["verify_task"].guardrail is not None
    assert runner.tasks["proposal_task"].guardrail is not None
    # proposal context wired to match/compliance/pricing in stage B; scout passed as text
    ctx = runner.tasks["proposal_task"].context
    assert len(ctx) == 3
    assert "Result of scout_task" in runner.tasks["proposal_task"].description


def test_tools_have_no_web_for_offline_agents(monkeypatch):
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    cfg, _ = crew_mod.load_config()
    for key in ("matcher", "compliance", "pricing", "writer", "manager"):
        names = [t.name for t in crew_mod.build_tools(cfg[key]["tools"])]
        assert not any("scrape" in n.lower() or "search the internet" in n.lower() for n in names), (key, names)


def test_friendly_errors_hide_raw_payloads():
    raw = Exception("Error code: 429 - {'error': {'message': 'Rate limit exceeded: free-models-per-day'}, 'user_id': 'user_x'}")
    msg = crew_mod.friendly_error(raw)
    assert "rate limit" in msg and "user_x" not in msg


def test_event_outputs_are_structured(isolated_outputs):
    from tests.dry_run_pipeline import run_dry
    res = run_dry()
    lines = (isolated_outputs / "runs" / res["run_id"] / "events.jsonl").read_text(encoding="utf-8").splitlines()
    finished = [json.loads(l) for l in lines if '"agent_finished"' in l]
    for ev in finished:
        assert isinstance(ev["data"]["output"], dict), ev["agent"]
    matcher = next(e for e in finished if e["agent"] == "matcher")
    assert isinstance(matcher["data"]["output"]["lines"], list)
