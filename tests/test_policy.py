import io
import json
from pathlib import Path

import pytest

from gcp_stockout_guard import cli
from gcp_stockout_guard.policy import PolicyError, build_steps, parse_policy

EX = Path(__file__).parent.parent / "examples"


def _reservations():
    return json.loads((EX / "inventory" / "reservations.json").read_text(encoding="utf-8"))


def _policy(**over):
    data = {
        "project": "p",
        "targets": [{"zone": "us-central1-a", "machine_type": "n2-standard-8", "vm_count": 16}],
    }
    data.update(over)
    return parse_policy(json.dumps(data))


def test_existing_reservations_count_towards_target():
    (step,) = build_steps(_policy(), _reservations())
    assert (step.reserved, step.to_add) == (10, 6)
    assert "--vm-count=6" in step.command and "--project=p" in step.command


def test_covered_target_is_skipped():
    target = {"zone": "us-central1-a", "machine_type": "n2-standard-8", "vm_count": 10}
    (step,) = build_steps(_policy(targets=[target]), _reservations())
    assert step.command is None and step.skipped == "already covered"


def test_spend_limit_skips_whole_step_and_is_cumulative():
    policy = _policy(
        max_monthly_spend_usd=2000,
        price_per_vm_hour_usd={"n2-standard-8": 0.39},
        targets=[
            {"zone": "us-central1-a", "machine_type": "n2-standard-8", "vm_count": 16},
            {"zone": "us-central1-b", "machine_type": "n2-standard-8", "vm_count": 20},
        ],
    )
    first, second = build_steps(policy, _reservations())
    assert first.monthly_cost_usd == 1708.2 and first.command
    assert second.command is None and "over the $2,000.00 limit" in second.skipped


def test_missing_price_with_limit_is_skipped_not_guessed():
    (step,) = build_steps(_policy(max_monthly_spend_usd=100), _reservations())
    assert step.command is None and "no price" in step.skipped


def test_name_collision_gets_suffix():
    res = _reservations() + [{
        "name": "stockout-guard-n2-standard-8-us-central1-a",
        "zone": "zones/us-central1-a", "status": "READY",
        "specificReservation": {
            "count": "0",
            "instanceProperties": {"machineType": "n2-standard-8"},
        },
    }]
    (step,) = build_steps(_policy(), res)
    assert " stockout-guard-n2-standard-8-us-central1-a-2 " in step.command


@pytest.mark.parametrize("text", [
    "nope", "[]", '{"targets": []}', '{"targets": [{"zone": "z"}]}',
    '{"targets": [{"zone":"z","machine_type":"m","vm_count":0}]}',
    '{"targets": [{"zone":"z","machine_type":"m","vm_count":1}], "typo": 1}',
    '{"targets": [{"zone":"z","machine_type":"m","vm_count":1}], "max_monthly_spend_usd": -1}',
])
def test_bad_policy_rejected(text):
    with pytest.raises(PolicyError):
        parse_policy(text)


def test_cli_text_and_json():
    args = ["reserve-plan", "--policy", str(EX / "reservation_policy.json"),
            "--reservations", str(EX / "inventory" / "reservations.json")]
    out = io.StringIO()
    assert cli.main(args, stdout=out) == 0
    assert "DRY RUN, nothing was created" in out.getvalue()
    out = io.StringIO()
    assert cli.main(args + ["--format", "json"], stdout=out) == 0
    data = json.loads(out.getvalue())
    assert data["dry_run"] is True and len(data["steps"]) == 4


def test_cli_bad_policy_exit_2(tmp_path):
    bad = tmp_path / "p.json"
    bad.write_text("{}")
    err = io.StringIO()
    code = cli.main(["reserve-plan", "--policy", str(bad), "--reservations",
                     str(EX / "inventory" / "reservations.json")], stdout=io.StringIO(), stderr=err)
    assert code == 2 and "targets" in err.getvalue()
