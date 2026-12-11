import io
import json
from pathlib import Path

import pytest

from gcp_stockout_guard import cli
from gcp_stockout_guard.apply import ApplyError, apply_steps, reservation_body
from gcp_stockout_guard.live import LiveClient, LiveError
from gcp_stockout_guard.policy import build_steps, parse_policy

EX = Path(__file__).parent.parent / "examples"
RESERVATIONS = str(EX / "inventory" / "reservations.json")
POLICY = str(EX / "reservation_policy.json")
N2 = "n2-standard-8"


class FakeTransport:
    """Records every request; returns canned responses, raising any that are exceptions."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, body, headers):
        self.calls.append((url, body, headers))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _client(*responses):
    transport = FakeTransport(*responses)
    return LiveClient(transport=transport, token=lambda: "test-token"), transport


def _policy(limit=5000, **over):
    data = {
        "project": "p",
        "max_monthly_spend_usd": limit,
        "price_per_vm_hour_usd": {N2: 0.39},
        "targets": [
            {"zone": "us-central1-a", "machine_type": N2, "vm_count": 16},
            {"zone": "us-central1-b", "machine_type": N2, "vm_count": 4},
        ],
    }
    data.update(over)
    if limit is None:
        del data["max_monthly_spend_usd"]
    return parse_policy(json.dumps(data))


def _steps(policy):
    return build_steps(policy, json.loads(Path(RESERVATIONS).read_text(encoding="utf-8")))


def test_body_is_a_plain_on_demand_reservation():
    step = _steps(_policy())[0]
    assert reservation_body(step) == {
        "name": "stockout-guard-n2-standard-8-us-central1-a",
        "specificReservation": {
            "count": "6",
            "instanceProperties": {"machineType": N2},
        },
        "specificReservationRequired": False,
    }


def test_one_request_per_planned_step_in_order():
    policy = _policy()
    client, transport = _client({"name": "operation-1"}, {"name": "operation-2"})
    outcomes = apply_steps(_steps(policy), policy, client)
    assert [(o.status, o.detail) for o in outcomes] == [
        ("requested", "operation-1"), ("requested", "operation-2"),
    ]
    urls = [call[0] for call in transport.calls]
    assert urls == [
        "https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-a/reservations",
        "https://compute.googleapis.com/compute/v1/projects/p/zones/us-central1-b/reservations",
    ]
    assert transport.calls[1][1]["specificReservation"]["count"] == "4"
    assert transport.calls[0][2]["Authorization"] == "Bearer test-token"


def test_steps_over_the_spend_limit_are_never_sent():
    policy = _policy(limit=2000)  # first step costs 1708.20, second would exceed
    client, transport = _client({"name": "operation-1"})
    outcomes = apply_steps(_steps(policy), policy, client)
    assert len(outcomes) == 1 and len(transport.calls) == 1
    assert "us-central1-a" in transport.calls[0][0]


def test_first_failure_stops_further_purchases():
    policy = _policy()
    client, transport = _client(LiveError("HTTP 409: already exists"))
    outcomes = apply_steps(_steps(policy), policy, client)
    assert [o.status for o in outcomes] == ["failed", "not attempted"]
    assert "409" in outcomes[0].detail and len(transport.calls) == 1


def test_no_spend_limit_is_refused_before_any_call():
    policy = _policy(limit=None)
    client, transport = _client()
    with pytest.raises(ApplyError, match="max_monthly_spend_usd"):
        apply_steps(_steps(policy), policy, client)
    assert transport.calls == []


def test_missing_project_is_refused():
    policy = _policy()
    policy.project = None
    client, transport = _client()
    with pytest.raises(ApplyError, match="project"):
        apply_steps(_steps(policy), policy, client)
    assert transport.calls == []


def test_cli_without_execute_is_a_dry_run_and_makes_no_call():
    client, transport = _client()
    out = io.StringIO()
    args = ["reserve-apply", "--policy", POLICY, "--reservations", RESERVATIONS]
    assert cli.main(args, stdout=out, client=client) == 0
    assert "DRY RUN, nothing was created" in out.getvalue()
    assert transport.calls == []


def test_cli_execute_creates_and_reports():
    client, transport = _client({"name": "operation-9"})
    out = io.StringIO()
    args = ["reserve-apply", "--policy", POLICY, "--reservations", RESERVATIONS,
            "--project", "other-project", "--execute"]
    assert cli.main(args, stdout=out, client=client) == 0
    text = out.getvalue()
    assert "1 of 1 create request(s) accepted" in text and "operation-9" in text
    assert "$1,708.20/month (limit $2,000.00)" in text
    assert "skipped, already covered" in text
    assert "/projects/other-project/zones/us-central1-a/" in transport.calls[0][0]


def test_cli_execute_json_and_failure_exit_code():
    client, _ = _client(LiveError("HTTP 403: permission denied"))
    out = io.StringIO()
    args = ["reserve-apply", "--policy", POLICY, "--reservations", RESERVATIONS,
            "--execute", "--format", "json"]
    assert cli.main(args, stdout=out, client=client) == 1
    data = json.loads(out.getvalue())
    assert data["dry_run"] is False and data["requests"][0]["status"] == "failed"
    assert len(data["skipped"]) == 3


def test_cli_execute_without_limit_exits_2(tmp_path):
    policy = tmp_path / "p.json"
    policy.write_text(json.dumps(
        {"project": "p", "targets": [{"zone": "z-a", "machine_type": "m", "vm_count": 1}]}
    ))
    client, transport = _client()
    err = io.StringIO()
    args = ["reserve-apply", "--policy", str(policy), "--reservations", RESERVATIONS, "--execute"]
    assert cli.main(args, stdout=io.StringIO(), stderr=err, client=client) == 2
    assert "max_monthly_spend_usd" in err.getvalue() and transport.calls == []
