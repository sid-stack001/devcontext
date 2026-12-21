"""Agent loop tests with a scripted fake client (no network, no API key)."""
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

import agent

SCEN = Path(__file__).resolve().parent.parent / "eval_scenarios" / "scenario_2_disk_full"
SERVICE = "storage-service"


def _tc(i, name, args):
    return NS(id=f"call_{i}", function=NS(name=name, arguments=json.dumps(args)))


def _resp(content="", tool_calls=None, tokens=10):
    return NS(choices=[NS(message=NS(content=content, tool_calls=tool_calls or []))],
              usage=NS(total_tokens=tokens))


class FakeClient:
    """Plays back a fixed list of responses and records the messages it was sent."""
    def __init__(self, responses):
        self.responses, self.sent, self.kwargs = list(responses), [], []
        self.chat = NS(completions=NS(create=self._create))

    def _create(self, **kwargs):
        self.sent.append(kwargs["messages"])
        self.kwargs.append(kwargs)
        return self.responses.pop(0)


@pytest.fixture(autouse=True)
def tmp_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "CACHE_DIR", tmp_path / "cache")


def _script(final_type="disk", commit=None):
    return [
        _resp(tool_calls=[_tc(1, "get_service_health", {}), _tc(2, "get_recent_errors", {"minutes": 120})]),
        _resp(tool_calls=[_tc(3, "submit_diagnosis",
                              {"root_cause_type": final_type, "suspect_commit": commit,
                               "evidence": ["No space left on device"]})]),
    ]


def test_agent_runs_tools_and_returns_submission():
    client = FakeClient(_script())
    out = agent.method_agent(SCEN, SERVICE, client=client)
    assert out["root_cause_type"] == "disk" and out["commit"] is None
    assert out["usage"]["calls"] == 2 and out["usage"]["tokens"] == 20
    assert client.kwargs[0]["tool_choice"] == "required"
    tool_msgs = [m for m in client.sent[1] if m["role"] == "tool"]
    assert len(tool_msgs) == 2 and "disk_percent" in tool_msgs[0]["content"]


def test_invalid_type_becomes_unclear():
    out = agent.method_agent(SCEN, SERVICE, client=FakeClient(_script(final_type="gremlins")))
    assert out["root_cause_type"] == "unclear"


def test_agent_that_never_submits_is_unclear():
    client = FakeClient([_resp(content="I think it is the disk.")])
    assert agent.method_agent(SCEN, SERVICE, client=client)["root_cause_type"] == "unclear"


def test_verifier_can_overturn_draft():
    verdict = json.dumps({"verdict": "revise", "root_cause_type": "disk",
                          "suspect_commit": None, "reason": "deploy unrelated to errors"})
    client = FakeClient(_script(final_type="bad_deploy", commit="e4d2a10") + [_resp(content=verdict)])
    out = agent.method_agent_verified(SCEN, SERVICE, client=client)
    assert out["root_cause_type"] == "disk" and out["commit"] is None


def test_verifier_garbage_keeps_draft():
    client = FakeClient(_script() + [_resp(content="not json")])
    assert agent.method_agent_verified(SCEN, SERVICE, client=client)["root_cause_type"] == "disk"


def test_llm_raw_baseline_parses_json():
    client = FakeClient([_resp(content='{"root_cause_type": "disk", "suspect_commit": null}')])
    out = agent.method_llm_raw(SCEN, SERVICE, client=client)
    assert out["root_cause_type"] == "disk"


def test_responses_are_cached_per_run_index():
    first = FakeClient(_script())
    agent.method_agent(SCEN, SERVICE, run=0, client=first)
    again = FakeClient([])  # would raise if it were called
    assert agent.method_agent(SCEN, SERVICE, run=0, client=again)["root_cause_type"] == "disk"
    other_run = FakeClient(_script())
    agent.method_agent(SCEN, SERVICE, run=1, client=other_run)
    assert other_run.responses == []  # run 1 is a fresh sample, so it hit the client


def test_daily_quota_raises_instead_of_retrying(monkeypatch):
    class Quota(Exception):
        status_code = 429
    def boom(**kwargs):
        raise Quota("Rate limit reached: tokens per day (TPD) Limit 100000")
    client = NS(chat=NS(completions=NS(create=boom)))
    monkeypatch.setattr(agent.time, "sleep", lambda s: pytest.fail("should not sleep on a daily quota"))
    with pytest.raises(agent.DailyLimitError):
        agent.method_agent(SCEN, SERVICE, client=client)


def test_per_minute_limit_waits_then_succeeds(monkeypatch):
    class Slow(Exception):
        status_code = 429
    calls = {"n": 0}
    final = _script()
    def flaky(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise Slow("Rate limit reached: tokens per minute (TPM)")
        return final.pop(0)
    client = NS(chat=NS(completions=NS(create=flaky)))
    waits = []
    monkeypatch.setattr(agent.time, "sleep", waits.append)
    assert agent.method_agent(SCEN, SERVICE, client=client)["root_cause_type"] == "disk"
    assert len(waits) == 1


def test_missing_env_vars_raises_clear_error(monkeypatch):
    monkeypatch.delenv("DEVCONTEXT_BASE_URL", raising=False)
    monkeypatch.delenv("DEVCONTEXT_API_KEY", raising=False)
    monkeypatch.delenv("DEVCONTEXT_MODEL", raising=False)

    with pytest.raises(ValueError) as excinfo:
        agent.LLM(client=None)
    msg = str(excinfo.value)
    assert "DEVCONTEXT_BASE_URL" in msg
    assert "DEVCONTEXT_API_KEY" in msg
    assert "DEVCONTEXT_MODEL" in msg

    # Missing only base_url
    monkeypatch.setenv("DEVCONTEXT_API_KEY", "dummy_key")
    monkeypatch.setenv("DEVCONTEXT_MODEL", "dummy_model")
    with pytest.raises(ValueError) as excinfo:
        agent.LLM(client=None)
    assert "DEVCONTEXT_BASE_URL" in str(excinfo.value)
    assert "DEVCONTEXT_API_KEY" not in str(excinfo.value)

    # Missing only api_key
    monkeypatch.setenv("DEVCONTEXT_BASE_URL", "http://localhost:8000/v1")
    monkeypatch.delenv("DEVCONTEXT_API_KEY", raising=False)
    with pytest.raises(ValueError) as excinfo:
        agent.LLM(client=None)
    assert "DEVCONTEXT_API_KEY" in str(excinfo.value)

    # Missing only model
    monkeypatch.setenv("DEVCONTEXT_API_KEY", "dummy_key")
    monkeypatch.delenv("DEVCONTEXT_MODEL", raising=False)
    with pytest.raises(ValueError) as excinfo:
        agent.LLM(client=None)
    assert "DEVCONTEXT_MODEL" in str(excinfo.value)


@pytest.mark.parametrize("msg", [
    "Rate limit exceeded: 500 requests per day",
    "Daily quota exhausted for this tier",
    "Exceeded tokens per day (TPD) quota limit",
])
def test_daily_limit_variations_raise_immediately(monkeypatch, msg):
    class QuotaErr(Exception):
        status_code = 429
    def boom(**kwargs):
        raise QuotaErr(msg)
    client = NS(chat=NS(completions=NS(create=boom)))
    monkeypatch.setattr(agent.time, "sleep", lambda s: pytest.fail(f"should not sleep on daily limit: {msg}"))
    with pytest.raises(agent.DailyLimitError):
        agent.method_agent(SCEN, SERVICE, client=client)


def test_retry_after_header_is_honored(monkeypatch):
    class RateErr(Exception):
        status_code = 429
        response = NS(headers={"retry-after": "15"})

    calls = {"n": 0}
    final = _script()
    def flaky(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RateErr("Too many requests")
        return final.pop(0)

    client = NS(chat=NS(completions=NS(create=flaky)))
    waits = []
    monkeypatch.setattr(agent.time, "sleep", waits.append)
    out = agent.method_agent(SCEN, SERVICE, client=client)
    assert out["root_cause_type"] == "disk"
    assert len(waits) == 1
    assert waits[0] == 15.0


def test_min_interval_rate_pacing(monkeypatch):
    client = FakeClient(_script())
    slept = []
    monkeypatch.setattr(agent.time, "sleep", slept.append)
    llm = agent.LLM(client=client, min_interval=0.5)

    # First call
    llm.chat([{"role": "user", "content": "hi 1"}])
    assert len(slept) == 0

    # Second call should pace
    llm.chat([{"role": "user", "content": "hi 2"}])
    assert len(slept) == 1
    assert slept[0] > 0


def test_cache_key_includes_base_url_and_model(monkeypatch, tmp_path):
    monkeypatch.setattr(agent, "CACHE_DIR", tmp_path / "cache")
    client1 = FakeClient([_resp(content="res1")])
    client2 = FakeClient([_resp(content="res2")])

    llm_a = agent.LLM(client=client1, model="model-a", base_url="http://host-a/v1")
    llm_b = agent.LLM(client=client2, model="model-b", base_url="http://host-a/v1")
    llm_c = agent.LLM(client=client2, model="model-a", base_url="http://host-b/v1")

    msg = [{"role": "user", "content": "hello"}]
    r1 = llm_a.chat(msg)
    # Different model -> cache miss, calls client2
    r2 = llm_b.chat(msg)
    # Different base_url -> cache miss
    client3 = FakeClient([_resp(content="res3")])
    llm_c.client = client3
    r3 = llm_c.chat(msg)

    assert r1["content"] == "res1"
    assert r2["content"] == "res2"
    assert r3["content"] == "res3"
