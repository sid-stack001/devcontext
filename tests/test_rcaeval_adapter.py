"""Unit tests for rcaeval_adapter.py (no LLM/network required)."""
import json
import shutil
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("RCAEval")
pytest.importorskip("pyarrow")
from rcaeval_adapter import MAX_TOOL_CHARS, RCAEvalCaseAdapter

SAMPLE_RAW = Path(__file__).resolve().parent.parent / "rcaeval_data" / "hf" / "re2ob_checkoutservice_cpu_1"


def _make_blind_case(tmp_path: Path, include_traces: bool = True) -> Path:
    case_dir = tmp_path / "re2-ob-0001"
    case_dir.mkdir(parents=True)
    inj = int((SAMPLE_RAW / "inject_time.txt").read_text().strip())
    files = {"metrics": "metrics.parquet", "logs": "logs.parquet"}
    shutil.copy2(SAMPLE_RAW / "metrics.parquet", case_dir / "metrics.parquet")
    shutil.copy2(SAMPLE_RAW / "logs.parquet", case_dir / "logs.parquet")
    if include_traces:
        shutil.copy2(SAMPLE_RAW / "traces.parquet", case_dir / "traces.parquet")
        files["traces"] = "traces.parquet"

    import pandas as pd
    cols = [c for c in pd.read_parquet(case_dir / "metrics.parquet").columns if c not in ("time", "time.1") and not c.endswith("_latency-50")]
    indicators = sorted({c.replace("_latency-90", "_latency") for c in cols})
    from RCAEval.benchmark.scoring import to_service
    services = sorted({to_service(c) for c in indicators})

    task = {
        "schema_version": 1,
        "case_id": "re2-ob-0001",
        "dataset": "re2-ob" if include_traces else "re2-ss",
        "system": "Online Boutique" if include_traces else "Sock Shop",
        "inject_time": inj,
        "standard_window": {"start": inj - 600, "end": inj + 600},
        "files": files,
        "candidate_services": services,
        "candidate_indicators": indicators,
    }
    (case_dir / "task.json").write_text(json.dumps(task, indent=2), encoding="utf-8")
    return case_dir


@pytest.mark.skipif(not SAMPLE_RAW.exists(), reason="re2ob sample case not downloaded")
def test_adapter_compact_outputs_and_no_fake_deploys(tmp_path):
    case_dir = _make_blind_case(tmp_path, include_traces=True)
    ad = RCAEvalCaseAdapter(case_dir)

    for tool_name, args in [
        ("describe_case", {}),
        ("get_service_health", {"top_k": 10}),
        ("get_recent_errors", {"limit": 10}),
        ("trace_summary", {"top_k": 10}),
        ("get_recent_deploys", {}),
    ]:
        out = ad.call(tool_name, args)
        text = json.dumps(out, default=str)
        assert len(text) <= MAX_TOOL_CHARS + 50, f"{tool_name} too large: {len(text)}"

    dep = ad.call("get_recent_deploys", {})
    assert dep["available"] is False
    assert dep["deploys"] == []

    # Submit validates against candidate vocabulary
    sub = ad.call("submit_diagnosis", {"ranks": ["checkoutservice_cpu", "not_a_service", "redis"]})
    assert sub["accepted"] is True
    assert sub["ranks"] == ["checkoutservice_cpu", "redis"]


@pytest.mark.skipif(not SAMPLE_RAW.exists(), reason="re2ob sample case not downloaded")
def test_adapter_handles_missing_traces_gracefully(tmp_path):
    case_dir = _make_blind_case(tmp_path, include_traces=False)
    ad = RCAEvalCaseAdapter(case_dir)
    tr = ad.call("trace_summary", {})
    assert tr["available"] is False
    assert tr["services"] == []


@pytest.mark.skipif(not SAMPLE_RAW.exists(), reason="re2ob sample case not downloaded")
def test_runner_conditions_and_split_determinism(tmp_path, monkeypatch):
    import agent as dev_agent
    import rcaeval_runner as rr

    monkeypatch.setattr(dev_agent, "CACHE_DIR", tmp_path / "cache")
    case_dir = _make_blind_case(tmp_path, include_traces=True)

    # 20/80 split disjointness
    all_ids = [f"re2-ob-{i:04d}" for i in range(1, 91)]
    dev_ids = rr.split_cases(all_ids, "dev")
    test_ids = rr.split_cases(all_ids, "test")
    assert len(dev_ids) == 18 and len(test_ids) == 72
    assert set(dev_ids).isdisjoint(test_ids)

    # BARO produces valid top-5 predictions
    b = rr.run_baro_case(case_dir)
    assert b["case_id"] == "re2-ob-0001" and 1 <= len(b["ranks"]) <= 5

    def _tc(i, name, args):
        return NS(id=f"c{i}", function=NS(name=name, arguments=json.dumps(args)))

    def _resp(content="", tool_calls=None, tokens=15):
        return NS(choices=[NS(message=NS(content=content, tool_calls=tool_calls or []))],
                  usage=NS(total_tokens=tokens))

    class FakeClient:
        def __init__(self, responses):
            self.responses = list(responses)
            self.chat = NS(completions=NS(create=lambda **kw: self.responses.pop(0)))

    # llm_raw
    raw_c = FakeClient([_resp(content=json.dumps({"ranks": ["checkoutservice_cpu", "redis"], "reasoning": "cpu spike"}))])
    out_raw = rr.run_llm_raw_case(case_dir, client=raw_c)
    assert out_raw["ranks"][:2] == ["checkoutservice_cpu", "redis"]

    # devcontext_agent
    ag_c = FakeClient([
        _resp(tool_calls=[_tc(1, "get_service_health", {"top_k": 5})]),
        _resp(tool_calls=[_tc(2, "submit_diagnosis", {"ranks": ["checkoutservice_cpu"], "reasoning": "high z"})]),
    ])
    out_ag = rr.run_devcontext_case(case_dir, verify=False, client=ag_c)
    assert out_ag["ranks"] == ["checkoutservice_cpu"]

    # devcontext_verified
    av_c = FakeClient([
        _resp(tool_calls=[_tc(1, "get_service_health", {"top_k": 5})]),
        _resp(tool_calls=[_tc(2, "submit_diagnosis", {"ranks": ["redis"], "reasoning": "draft"})]),
        _resp(content=json.dumps({"ranks": ["checkoutservice_cpu", "redis"], "reasoning": "verified"})),
    ])
    out_av = rr.run_devcontext_case(case_dir, verify=True, client=av_c, run=1)
    assert out_av["ranks"] == ["checkoutservice_cpu", "redis"]
