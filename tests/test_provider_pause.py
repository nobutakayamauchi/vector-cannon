"""Synthetic provider holds. No model, credentials, or outbound connections."""
import io
import urllib.error

import pytest

from test_adaptive import QueueExecutor, QueueJudge, job, launcher_result
from test_outcome_control import FixtureAgent, FixtureJudge, make_engine
from test_repo_launcher import make_repo, ticket
from vector_cannon.adaptive import AdaptiveOrchestrator, AdaptiveState
from vector_cannon.availability import ProviderPaused, require_available
from vector_cannon.decision_gate import DecisionGate, DirectShotJudge
from vector_cannon.gateway import OpenAICompatibleGateway
from vector_cannon.launcher import CodexCLI
from vector_cannon.outcome.adapters import CodexAgent, ImportAgent, NativeJev, TextJudge
from vector_cannon.repo_launcher import run_repo_ticket


def forbidden(*args, **kwargs):
    pytest.fail("unexpected external operation")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("RTS_PAUSED_PROVIDERS", raising=False)
    monkeypatch.setattr("urllib.request.urlopen", forbidden)
    monkeypatch.setattr("urllib.request.build_opener", forbidden)


@pytest.mark.parametrize("value", ["", "a,", "a,a", "a, b", "OpenAI", "9a", "a/b", "a" * 65])
def test_invalid_policy_blocks_before_transport(monkeypatch, value):
    monkeypatch.setenv("RTS_PAUSED_PROVIDERS", value)
    with pytest.raises(ProviderPaused, match="INVALID_PAUSE_POLICY"):
        OpenAICompatibleGateway("openai").list_models()


def test_direct_provider_and_aliases(monkeypatch):
    monkeypatch.setenv("RTS_PAUSED_PROVIDERS", "google,github,oracle-1,stripe_us")
    require_available("openai")
    with pytest.raises(ProviderPaused):
        OpenAICompatibleGateway("gemini").list_models()
    with pytest.raises(ProviderPaused, match="UPSTREAM_UNKNOWN"):
        OpenAICompatibleGateway("openrouter").chat_completion({"model": "other"})
    monkeypatch.setenv("RTS_PAUSED_PROVIDERS", "typesafe-ai")
    with pytest.raises(ProviderPaused):
        NativeJev(transport=forbidden).decide(None, {}, 1)


def test_codex_stops_before_any_launch(monkeypatch, tmp_path):
    monkeypatch.setenv("RTS_PAUSED_PROVIDERS", "openai")
    monkeypatch.setattr("subprocess.run", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    agent = CodexAgent("/bin/true")
    with pytest.raises(ProviderPaused):
        agent.identity()
    with pytest.raises(ProviderPaused):
        agent.preflight(tmp_path)
    with pytest.raises(ProviderPaused):
        agent.execute(None, tmp_path, tmp_path / "logs", {}, 1, -1)


def test_legacy_dry_plan_works_but_worker_hold_does_not_trigger_judge(monkeypatch, tmp_path):
    monkeypatch.setenv("RTS_PAUSED_PROVIDERS", "openai")
    monkeypatch.setattr("vector_cannon.repo_launcher._process", forbidden)
    repo = make_repo(tmp_path)
    kwargs = dict(data=ticket(repo, tmp_path / "artifacts"), repo=repo, adapter=CodexCLI("/bin/true"))
    assert run_repo_ticket(**kwargs)["stop_reason"] == "DRY_RUN"
    held = run_repo_ticket(**kwargs, execute=True)
    assert held["state"] == "BLOCKED" and held["launch_count"] == 0
    judge = QueueJudge("jev", [])
    result = AdaptiveOrchestrator(decision_gate=DecisionGate(judge), executor=QueueExecutor([held])).run(job())
    assert result.state == AdaptiveState.BLOCKED and result.shots_fired == judge.calls == 0


@pytest.mark.parametrize("paused", ["vercel", "anthropic", "google", "openai", "claude", ""])
def test_review_holds_same_role_and_resumes_without_worker_replay(monkeypatch, tmp_path, paused):
    calls = []

    def respond(endpoint, body, timeout):
        calls.append(body["model"])
        return {"choices": [{"finish_reason": "stop", "message": {"content": '{"choice":"ACCEPT","confidence":1}'}}]}

    monkeypatch.setenv("RTS_PAUSED_PROVIDERS", paused)
    fallback = FixtureJudge("astra")
    judges = {"sol": TextJudge("sol", "anthropic/claude-example", transport=respond), "astra": fallback}
    engine, _, agent = make_engine(tmp_path, FixtureAgent(("ready\n",)), judges,
                                   semantic_review=True, data_policy="redacted_evidence")
    held = engine.run()
    assert held["state"] == "PROVIDER_PAUSED" and held["in_flight"] is None
    assert held["calls"] == {"worker": 1, "jev": 0, "sol": 0, "astra": 0}
    assert engine.store.load()["next_role"] == "sol" and not calls
    monkeypatch.delenv("RTS_PAUSED_PROVIDERS")
    done = engine.run()
    assert done["state"] == "VERIFIED_DONE" and held["evidence_hash"] == done["evidence_hash"]
    assert agent.calls == 1 and calls == ["anthropic/claude-example"] and fallback.calls == 0


def test_pause_never_clears_an_uncertain_operation(monkeypatch, tmp_path):
    engine, _, agent = make_engine(tmp_path)
    with engine.store.lock():
        engine.store.reserve(engine.store.load(), "worker")
    monkeypatch.setenv("RTS_PAUSED_PROVIDERS", "openai")
    assert engine.run()["reason"] == "UNCERTAIN_EXTERNAL_OPERATION_DO_NOT_REPLAY"
    monkeypatch.delenv("RTS_PAUSED_PROVIDERS")
    assert engine.run()["state"] == "HUMAN_REQUIRED" and agent.calls == 0


def test_offline_import_and_delivery_remain_available(monkeypatch, tmp_path):
    monkeypatch.setenv("RTS_PAUSED_PROVIDERS", "openai,anthropic,google,vercel")
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "out.txt").write_text("ready\n")
    engine, _, _ = make_engine(tmp_path, ImportAgent(candidate))
    assert engine.run()["state"] == "VERIFIED_DONE"


@pytest.mark.parametrize("code", [401, 403, 429, 503])
def test_legacy_catalog_denial_never_escalates_or_posts(monkeypatch, code):
    requests = []

    def deny(request, **kwargs):
        requests.append(request.get_method())
        raise urllib.error.HTTPError(request.full_url, code, "", {}, io.BytesIO(b"sensitive"))

    monkeypatch.setattr("urllib.request.urlopen", deny)
    first = DirectShotJudge(name="jev", provider="vercel", model="fixture/model")
    fallback = QueueJudge("sol", [])
    result = AdaptiveOrchestrator(decision_gate=DecisionGate(first, sol=fallback),
                                  executor=QueueExecutor([launcher_result("shot")])).run(job())
    assert result.state == AdaptiveState.BLOCKED and str(code) in result.stop_reason
    assert "sensitive" not in result.stop_reason and requests == ["GET"] and fallback.calls == 0


def test_denied_after_reservation_requires_human_reconciliation(tmp_path):
    def denied(endpoint, body, timeout):
        raise urllib.error.HTTPError(endpoint, 401, "sensitive", {}, None)

    fallback = FixtureJudge("sol")
    judges = {"jev": NativeJev(transport=denied), "sol": fallback}
    engine, _, _ = make_engine(tmp_path, FixtureAgent(("ready\n",)), judges,
                                semantic_review=True, data_policy="redacted_evidence")
    held = engine.run()
    assert held["state"] == "HUMAN_REQUIRED" and held["in_flight"] == "jev-001"
    assert "sensitive" not in held["reason"]
    assert engine.run()["calls"]["jev"] == 1 and fallback.calls == 0
