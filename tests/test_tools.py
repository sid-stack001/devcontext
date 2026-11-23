from pathlib import Path

import tools

SCEN = Path(__file__).resolve().parent.parent / "eval_scenarios"


def test_bad_deploy_blames_commit():
    res = tools.diagnose("payment-service", data_dir=SCEN / "scenario_1_bad_deploy")
    assert res["root_cause_type"] == "bad_deploy"
    assert res["suspect_commit"] == "f8a1c92"


def test_disk_full_is_not_blamed_on_old_deploy():
    res = tools.diagnose("storage-service", data_dir=SCEN / "scenario_2_disk_full")
    assert res["root_cause_type"] == "disk"
    assert res["suspect_commit"] is None


def test_error_signatures_are_grouped():
    res = tools.get_recent_errors("payment-service", data_dir=SCEN / "scenario_1_bad_deploy")
    assert res["total_flagged_lines"] == 6
    assert any("#<N>" in k for k in res["error_summary"])
