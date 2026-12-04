import hashlib
import importlib.util
import json
from pathlib import Path

import eval as bench

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("gen", ROOT / "benchmark" / "generate.py")
gen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gen)

# Golden SHA-256 over all 45 scenario dirs (seeds 0-2, UTF-8 LF serialized contents)
_SEEDS_0_TO_2_SHA256 = "75f66f66f76a69c04eb8d9431dd61e3a48411ace39a1acb1957485930446bca4"


def test_generator_is_deterministic():
    assert gen.build("disk", "noisy", 1) == gen.build("disk", "noisy", 1)


def test_seeds_0_to_2_byte_identical():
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
    assert h.hexdigest() == _SEEDS_0_TO_2_SHA256


def test_jsonl_rule_and_splits():
    for seed in range(10):
        expected_fmt = "jsonl" if seed % 3 == 2 else "text"
        assert gen.build("disk", "clean", seed)[4]["log_format"] == expected_fmt
    assert len(bench.load_scenarios("all", split="dev")) == 20
    assert len(bench.load_scenarios("all", split="test")) == 30
    test2 = bench.load_scenarios("all", split="test2")
    assert len(test2) == 105
    assert all(3 <= int(d.name.rsplit("__", 1)[-1]) <= 9 for d in test2)
    lo, hi = bench.wilson_ci(28, 30)
    assert 0.78 < lo < 0.80 and 0.98 < hi < 0.99


def test_handwritten_scenarios_all_pass():
    dirs = bench.load_scenarios("handwritten")
    assert all(bench.score(d, bench.method_rule)["correct"] for d in dirs)


def test_scoring_has_no_pass_by_default():
    d = ROOT / "eval_scenarios" / "scenario_2_disk_full"
    wrong = lambda scenario_dir, service, run=0: {"root_cause_type": "unclear", "commit": None}
    assert bench.score(d, wrong)["correct"] is False


def test_bad_deploy_requires_correct_commit():
    d = ROOT / "eval_scenarios" / "scenario_1_bad_deploy"
    wrong_commit = lambda scenario_dir, service, run=0: {"root_cause_type": "bad_deploy", "commit": "0000000"}
    assert bench.score(d, wrong_commit)["correct"] is False
