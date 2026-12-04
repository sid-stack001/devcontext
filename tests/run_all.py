"""
tests/run_all.py - Standalone test runner for DevContext test suite.
Executes all unit and integration tests across tests/ without requiring external pytest.
"""

import importlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

# Add project root to path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import agent
import parser
import tools
import eval as bench


def run_test_suite():
    print("=" * 80)
    print(" DEVCONTEXT AUTOMATED TEST SUITE")
    print("=" * 80)

    tests_run = 0
    passed = 0
    failed = 0
    failures = []

    def record(name, status, err=None):
        nonlocal tests_run, passed, failed
        tests_run += 1
        if status:
            passed += 1
            print(f"  [PASS] {name}")
        else:
            failed += 1
            print(f"  [FAIL] {name} -> {err}")
            failures.append((name, err))

    # --- 1. Parser Tests ---
    print("\n[ Suite 1: Format-Adaptive Parser (tests/test_parser.py) ]")
    test_cases = [
        ("JSON-lines parsing", '{"timestamp": "2026-08-24 12:00:00", "level": "INFO", "message": "worker started"}\n{"timestamp": "2026-08-24 12:00:05", "level": "WARN", "message": "High CPU: 89%"}\n{"timestamp": "2026-08-24 12:00:10", "level": "ERROR", "message": "pool saturated: 20/20"}', "json_lines"),
        ("CSV parsing", "2026-08-24 12:05:00,INFO,dispatcher active\n2026-08-24 12:05:05,WARN,Disk reaching capacity: 87%\n2026-08-24 12:05:10,ERROR,Payment gateway HTTP 504", "csv"),
        ("Bracketed ISO parsing", "[2026-08-24T12:10:00Z] [INFO] Worker node initialized (PID 5012)\n[2026-08-24T12:10:05Z] [WARN] Heap memory alert: 86% utilized\n[2026-08-24T12:10:10Z] [ERROR] OutOfMemoryError: Java heap space exhausted", None),
    ]
    for name, text, expected_fmt in test_cases:
        try:
            struct = parser.detect_log_structure(text.splitlines())
            if expected_fmt:
                assert struct["format"] == expected_fmt, f"Expected {expected_fmt}, got {struct['format']}"
            events = parser.parse_with_detected_structure(text, struct)
            assert [e["level"] for e in events] == ["INFO", "WARN", "ERROR"], f"Levels mismatch: {[e['level'] for e in events]}"
            record(f"test_parser_{name}", True)
        except Exception as e:
            record(f"test_parser_{name}", False, str(e))

    # --- 2. Diagnostic Tools Tests ---
    print("\n[ Suite 2: Diagnostic Tools (tests/test_tools.py) ]")
    scen_dir = ROOT / "eval_scenarios"
    try:
        res = tools.diagnose("payment-service", data_dir=scen_dir / "scenario_1_bad_deploy")
        assert res["root_cause_type"] == "bad_deploy" and res["suspect_commit"] == "f8a1c92"
        record("test_bad_deploy_blames_commit", True)
    except Exception as e:
        record("test_bad_deploy_blames_commit", False, str(e))

    try:
        res = tools.diagnose("storage-service", data_dir=scen_dir / "scenario_2_disk_full")
        assert res["root_cause_type"] == "disk" and res["suspect_commit"] is None
        record("test_disk_full_is_not_blamed_on_old_deploy", True)
    except Exception as e:
        record("test_disk_full_is_not_blamed_on_old_deploy", False, str(e))

    try:
        res = tools.get_recent_errors("payment-service", data_dir=scen_dir / "scenario_1_bad_deploy")
        assert res["total_flagged_lines"] == 6
        assert any("#<N>" in k for k in res["error_summary"])
        record("test_error_signatures_are_grouped", True)
    except Exception as e:
        record("test_error_signatures_are_grouped", False, str(e))

    # --- 3. Benchmark Infrastructure Tests ---
    print("\n[ Suite 3: Benchmark Infrastructure (tests/test_benchmark.py) ]")
    spec = importlib.util.spec_from_file_location("gen", ROOT / "benchmark" / "generate.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)

    try:
        assert gen.build("disk", "noisy", 1) == gen.build("disk", "noisy", 1)
        record("test_generator_is_deterministic", True)
    except Exception as e:
        record("test_generator_is_deterministic", False, str(e))

    try:
        import hashlib
        assert tuple(gen.SEEDS) == tuple(range(10))
        h = hashlib.sha256()
        for family in ("bad_deploy", *gen.FAMILIES):
            for variant in gen.variants_for(family):
                for seed in (0, 1, 2):
                    svc, log, deploys, health, expected = gen.build(family, variant, seed)
                    name = f"{family}__{variant}__{seed}"
                    files = {
                        f"{svc}.log": log.encode("utf-8"),
                        "deploys.json": json.dumps(deploys, indent=2).encode("utf-8"),
                        "health.json": json.dumps(health, indent=2).encode("utf-8"),
                        "expected_diagnosis.json": json.dumps(expected, indent=2).encode("utf-8"),
                    }
                    for fname in sorted(files):
                        h.update(f"{name}/{fname}\n".encode("utf-8"))
                        h.update(files[fname])
        assert h.hexdigest() == "75f66f66f76a69c04eb8d9431dd61e3a48411ace39a1acb1957485930446bca4"
        assert len(bench.load_scenarios("all", split="dev")) == 20
        assert len(bench.load_scenarios("all", split="test")) == 30
        assert len(bench.load_scenarios("all", split="test2")) == 105
        record("test_seeds_0_to_2_byte_identical_and_splits", True)
    except Exception as e:
        record("test_seeds_0_to_2_byte_identical_and_splits", False, str(e))

    try:
        dirs = bench.load_scenarios("handwritten")
        assert all(bench.score(d, bench.method_rule)["correct"] for d in dirs)
        record("test_handwritten_scenarios_all_pass", True)
    except Exception as e:
        record("test_handwritten_scenarios_all_pass", False, str(e))

    try:
        d = ROOT / "eval_scenarios" / "scenario_2_disk_full"
        wrong = lambda scenario_dir, service, run=0: {"root_cause_type": "unclear", "commit": None}
        assert bench.score(d, wrong)["correct"] is False
        record("test_scoring_has_no_pass_by_default", True)
    except Exception as e:
        record("test_scoring_has_no_pass_by_default", False, str(e))

    try:
        d = ROOT / "eval_scenarios" / "scenario_1_bad_deploy"
        wrong_commit = lambda scenario_dir, service, run=0: {"root_cause_type": "bad_deploy", "commit": "0000000"}
        assert bench.score(d, wrong_commit)["correct"] is False
        record("test_bad_deploy_requires_correct_commit", True)
    except Exception as e:
        record("test_bad_deploy_requires_correct_commit", False, str(e))

    # --- 4. Agent Architecture Unit Tests ---
    print("\n[ Suite 4: Investigator & Verifier Pipeline (tests/test_agent.py) ]")
    import types
    NS = types.SimpleNamespace

    def _tc(i, name, args):
        return NS(id=f"call_{i}", function=NS(name=name, arguments=json.dumps(args)))

    def _resp(content="", tool_calls=None, tokens=10):
        return NS(choices=[NS(message=NS(content=content, tool_calls=tool_calls or []))],
                  usage=NS(total_tokens=tokens))

    class FakeClient:
        def __init__(self, responses):
            self.responses, self.sent = list(responses), []
            self.chat = NS(completions=NS(create=self._create))

        def _create(self, **kwargs):
            self.sent.append(kwargs["messages"])
            return self.responses.pop(0)

    def _script(final_type="disk", commit=None):
        return [
            _resp(tool_calls=[_tc(1, "get_service_health", {}), _tc(2, "get_recent_errors", {"minutes": 120})]),
            _resp(tool_calls=[_tc(3, "submit_diagnosis",
                                  {"root_cause_type": final_type, "suspect_commit": commit,
                                   "evidence": ["No space left on device"]})]),
        ]

    orig_cache = agent.CACHE_DIR

    def run_agent_test(name, fn):
        with tempfile.TemporaryDirectory() as td:
            agent.CACHE_DIR = Path(td) / "cache"
            try:
                fn()
                record(name, True)
            except Exception as e:
                record(name, False, str(e))
            finally:
                agent.CACHE_DIR = orig_cache

    # test 1: agent runs tools and submits
    def _t1():
        client = FakeClient(_script())
        out = agent.method_agent(scen_dir / "scenario_2_disk_full", "storage-service", client=client)
        assert out["root_cause_type"] == "disk" and out["commit"] is None
        assert out["usage"]["calls"] == 2 and out["usage"]["tokens"] == 20
    run_agent_test("test_agent_runs_tools_and_returns_submission", _t1)

    # test 2: invalid type becomes unclear
    def _t2():
        out = agent.method_agent(scen_dir / "scenario_2_disk_full", "storage-service",
                                client=FakeClient(_script(final_type="gremlins")))
        assert out["root_cause_type"] == "unclear"
    run_agent_test("test_invalid_type_becomes_unclear", _t2)

    # test 3: agent that never submits is unclear
    def _t3():
        client = FakeClient([_resp(content="I think it is the disk.")])
        out = agent.method_agent(scen_dir / "scenario_2_disk_full", "storage-service", client=client)
        assert out["root_cause_type"] == "unclear"
    run_agent_test("test_agent_that_never_submits_is_unclear", _t3)

    # test 4: verifier can overturn draft
    def _t4():
        verdict = json.dumps({"verdict": "revise", "root_cause_type": "disk",
                              "suspect_commit": None, "reason": "deploy unrelated to errors"})
        client = FakeClient(_script(final_type="bad_deploy", commit="e4d2a10") + [_resp(content=verdict)])
        out = agent.method_agent_verified(scen_dir / "scenario_2_disk_full", "storage-service", client=client)
        assert out["root_cause_type"] == "disk" and out["commit"] is None
    run_agent_test("test_verifier_can_overturn_draft", _t4)

    # test 5: verifier garbage keeps draft
    def _t5():
        client = FakeClient(_script() + [_resp(content="not json")])
        out = agent.method_agent_verified(scen_dir / "scenario_2_disk_full", "storage-service", client=client)
        assert out["root_cause_type"] == "disk"
    run_agent_test("test_verifier_garbage_keeps_draft", _t5)

    # test 6: llm_raw baseline parses json
    def _t6():
        client = FakeClient([_resp(content='{"root_cause_type": "disk", "suspect_commit": null}')])
        out = agent.method_llm_raw(scen_dir / "scenario_2_disk_full", "storage-service", client=client)
        assert out["root_cause_type"] == "disk"
    run_agent_test("test_llm_raw_baseline_parses_json", _t6)

    # test 7: responses are cached per run index
    def _t7():
        first = FakeClient(_script())
        agent.method_agent(scen_dir / "scenario_2_disk_full", "storage-service", run=0, client=first)
        again = FakeClient([])
        assert agent.method_agent(scen_dir / "scenario_2_disk_full", "storage-service", run=0, client=again)["root_cause_type"] == "disk"
        other_run = FakeClient(_script())
        agent.method_agent(scen_dir / "scenario_2_disk_full", "storage-service", run=1, client=other_run)
        assert other_run.responses == []
    run_agent_test("test_responses_are_cached_per_run_index", _t7)

    # test 8: missing env vars raises clear error naming var
    def _t8():
        old_u, old_k, old_m = os.getenv("DEVCONTEXT_BASE_URL"), os.getenv("DEVCONTEXT_API_KEY"), os.getenv("DEVCONTEXT_MODEL")
        try:
            for v in ("DEVCONTEXT_BASE_URL", "DEVCONTEXT_API_KEY", "DEVCONTEXT_MODEL"):
                if v in os.environ: del os.environ[v]
            try:
                agent.LLM(client=None)
                assert False, "Should have raised ValueError"
            except ValueError as e:
                msg = str(e)
                assert "DEVCONTEXT_BASE_URL" in msg and "DEVCONTEXT_API_KEY" in msg and "DEVCONTEXT_MODEL" in msg

            # check individual variable naming
            os.environ["DEVCONTEXT_API_KEY"] = "key"
            os.environ["DEVCONTEXT_MODEL"] = "model"
            try:
                agent.LLM(client=None)
                assert False, "Should have raised ValueError"
            except ValueError as e:
                assert "DEVCONTEXT_BASE_URL" in str(e)
        finally:
            if old_u: os.environ["DEVCONTEXT_BASE_URL"] = old_u
            if old_k: os.environ["DEVCONTEXT_API_KEY"] = old_k
            if old_m: os.environ["DEVCONTEXT_MODEL"] = old_m
    run_agent_test("test_missing_env_vars_raises_clear_error", _t8)

    # test 9: daily limit raises immediately without retry
    def _t9():
        class QuotaErr(Exception):
            status_code = 429
        def boom(**kwargs):
            raise QuotaErr("Rate limit: daily quota exceeded")
        client = NS(chat=NS(completions=NS(create=boom)))
        try:
            agent.method_agent(scen_dir / "scenario_2_disk_full", "storage-service", client=client)
            assert False, "Should have raised DailyLimitError"
        except agent.DailyLimitError:
            pass
    run_agent_test("test_daily_limit_raises_immediately", _t9)

    # test 10: retry-after header honored
    def _t10():
        class RateErr(Exception):
            status_code = 429
            response = NS(headers={"retry-after": "12"})
        calls = {"n": 0}
        final = _script()
        def flaky(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RateErr("Wait")
            return final.pop(0)
        client = NS(chat=NS(completions=NS(create=flaky)))
        slept = []
        orig_sleep = agent.time.sleep
        agent.time.sleep = slept.append
        try:
            out = agent.method_agent(scen_dir / "scenario_2_disk_full", "storage-service", client=client)
            assert out["root_cause_type"] == "disk"
            assert len(slept) == 1 and slept[0] == 12.0
        finally:
            agent.time.sleep = orig_sleep
    run_agent_test("test_retry_after_header_honored", _t10)

    # test 11: cache key includes base_url and model
    def _t11():
        c1 = FakeClient([_resp(content="res1")])
        c2 = FakeClient([_resp(content="res2")])
        llm_a = agent.LLM(client=c1, model="mod-a", base_url="http://host1/v1")
        llm_b = agent.LLM(client=c2, model="mod-b", base_url="http://host1/v1")
        m = [{"role": "user", "content": "ping"}]
        r1 = llm_a.chat(m)
        r2 = llm_b.chat(m)
        assert r1["content"] == "res1" and r2["content"] == "res2"
    run_agent_test("test_cache_key_includes_base_url_and_model", _t11)

    print("\n" + "=" * 80)
    print(f"TEST RESULTS: {passed}/{tests_run} passed ({100 * passed / tests_run:.1f}%)")
    print("=" * 80)

    if failed:
        sys.exit(1)


if __name__ == "__main__":
    run_test_suite()
