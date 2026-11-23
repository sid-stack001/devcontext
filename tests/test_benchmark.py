import importlib.util
from pathlib import Path

import eval as bench

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("gen", ROOT / "benchmark" / "generate.py")
gen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gen)


def test_generator_is_deterministic():
    assert gen.build("disk", "noisy", 1) == gen.build("disk", "noisy", 1)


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
