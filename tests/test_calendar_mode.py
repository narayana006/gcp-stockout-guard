import io
import json
from pathlib import Path

import pytest

from gcp_stockout_guard import cli
from gcp_stockout_guard.apply import ApplyError
from gcp_stockout_guard.calendar_mode import (
    apply_calendar_steps,
    build_calendar_steps,
    future_reservation_body,
)
from gcp_stockout_guard.live import LiveClient, LiveError
from gcp_stockout_guard.policy import PolicyError, build_steps, parse_policy

EX = Path(__file__).parent.parent / "examples"
RESERVATIONS = str(EX / "inventory" / "reservations.json")
POLICY = str(EX / "calendar_policy.json")
A2 = "a2-highgpu-1g"
WEEK = {"zone": "europe-west4-a", "machine_type": A2, "vm_count": 4,
        "start": "2027-03-01", "end": "2027-03-08"}


class FakeTransport:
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


def _policy(limit=3000, calendar=(WEEK,), **over):
    data = {
        "project": "p",
        "max_monthly_spend_usd": limit,
        "price_per_vm_hour_usd": {A2: 3.67, "n2-standard-8": 0.39},
        "calendar_targets": list(calendar),
    }
    data.update(over)
    if limit is None:
        del data["max_monthly_spend_usd"]
    return parse_policy(json.dumps(data))


def test_step_cost_name_and_command():
    (step,) = build_calendar_steps(_policy())
    assert step.total_cost_usd == step.monthly_cost_usd == 2466.24  # 3.67 * 4 VMs * 168 h
    assert step.name == "stockout-guard-cal-a2-highgpu-1g-europe-west4-a-20270301"
    assert step.command.startswith(f"gcloud compute future-reservations create {step.name} ")
    for flag in ("--total-count=4", "--start-time=2027-03-01T00:00:00Z",
                 "--end-time=2027-03-08T00:00:00Z", "--reservation-mode=CALENDAR", "--project=p"):
        assert flag in step.command


def test_body_is_a_calendar_mode_request():
    (step,) = build_calendar_steps(_policy())
    assert future_reservation_body(step) == {
        "name": "stockout-guard-cal-a2-highgpu-1g-europe-west4-a-20270301",
        "specificSkuProperties": {
            "totalCount": "4",
            "instanceProperties": {"machineType": A2},
        },
        "timeWindow": {"startTime": "2027-03-01T00:00:00Z", "endTime": "2027-03-08T00:00:00Z"},
        "reservationMode": "CALENDAR",
        "deploymentType": "DENSE",
        "planningStatus": "SUBMITTED",
        "specificReservationRequired": True,
        "autoDeleteAutoCreatedReservations": True,
    }


def test_long_window_is_charged_one_month_against_the_limit():
    long = {**WEEK, "vm_count": 1, "end": "2027-05-30"}  # 90 days
    (step,) = build_calendar_steps(_policy(calendar=[long]))
    assert step.total_cost_usd == round(3.67 * 90 * 24, 2)
    assert step.monthly_cost_usd == round(3.67 * 730, 2) and step.command


def test_limit_is_shared_with_on_demand_steps():
    policy = _policy(
        targets=[{"zone": "us-central1-b", "machine_type": "n2-standard-8", "vm_count": 4}]
    )
    on_demand = build_steps(policy, [])  # 0.39 * 730 * 4 = 1138.80
    (step,) = build_calendar_steps(policy, on_demand)
    assert step.command is None and "$3,605.04/month, over the $3,000.00 limit" in step.skipped


def test_no_price_is_skipped_under_a_limit_and_planned_without_one():
    other = {**WEEK, "machine_type": "h4d-standard-192"}
    (step,) = build_calendar_steps(_policy(calendar=[other]))
    assert step.command is None and "no price" in step.skipped
    (step,) = build_calendar_steps(_policy(limit=None, calendar=[other]))
    assert step.command and step.total_cost_usd is None


def test_same_zone_type_and_day_get_distinct_names():
    steps = build_calendar_steps(_policy(limit=None, calendar=[WEEK, WEEK]))
    assert steps[1].name == steps[0].name + "-2" and steps[1].name in steps[1].command


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"end": "2027-03-01T12:00"}, "1 to 90 days"),
        ({"end": "2027-07-01"}, "1 to 90 days"),
        ({"end": "2027-02-01"}, "1 to 90 days"),
        ({"start": "next week"}, "cannot read time"),
        ({"start": None}, "'start' is required"),
        ({"vm_count": 0}, "vm_count"),
        ({"duration": "7d"}, "unknown key"),
    ],
)
def test_bad_calendar_targets_are_rejected(change, message):
    with pytest.raises(PolicyError, match=message):
        _policy(calendar=[{**WEEK, **change}])


def test_policy_needs_some_target():
    with pytest.raises(PolicyError, match="targets"):
        parse_policy('{"project": "p", "targets": [], "calendar_targets": []}')


def test_apply_sends_one_request_per_planned_step():
    policy = _policy(limit=10000, calendar=[WEEK, {**WEEK, "zone": "europe-west4-b"}])
    client, transport = _client({"name": "operation-1"}, {"name": "operation-2"})
    outcomes = apply_calendar_steps(build_calendar_steps(policy), policy, client)
    assert [(o.status, o.detail) for o in outcomes] == [
        ("requested", "operation-1"), ("requested", "operation-2"),
    ]
    base = "https://compute.googleapis.com/compute/v1/projects/p/zones/"
    assert [c[0] for c in transport.calls] == [
        base + "europe-west4-a/futureReservations", base + "europe-west4-b/futureReservations",
    ]
    assert transport.calls[0][1]["reservationMode"] == "CALENDAR"


def test_apply_stops_at_first_failure_and_when_blocked():
    policy = _policy(limit=10000, calendar=[WEEK, {**WEEK, "zone": "europe-west4-b"}])
    steps = build_calendar_steps(policy)
    client, transport = _client(LiveError("HTTP 403: denied"))
    assert [o.status for o in apply_calendar_steps(steps, policy, client)] == [
        "failed", "not attempted",
    ]
    assert len(transport.calls) == 1
    client, transport = _client()
    outcomes = apply_calendar_steps(steps, policy, client, blocked=True)
    assert {o.status for o in outcomes} == {"not attempted"} and transport.calls == []


def test_apply_without_spend_limit_is_refused():
    policy = _policy(limit=None)
    client, transport = _client()
    with pytest.raises(ApplyError, match="max_monthly_spend_usd"):
        apply_calendar_steps(build_calendar_steps(policy), policy, client)
    assert transport.calls == []


def test_cli_plan_text_and_json():
    out = io.StringIO()
    args = ["reserve-plan", "--policy", POLICY, "--reservations", RESERVATIONS]
    assert cli.main(args, stdout=out) == 0
    text = out.getvalue()
    assert text.startswith("Calendar-mode plan: 1 of 2 future reservation request(s) planned")
    assert "DRY RUN, nothing was requested" in text and "about $2,466.24 for the window" in text
    assert "skipped, would take the estimate to $12,331.20/month" in text
    out = io.StringIO()
    assert cli.main([*args, "--format", "json"], stdout=out) == 0
    data = json.loads(out.getvalue())
    assert data["dry_run"] is True and data["steps"] == []
    assert [bool(s["command"]) for s in data["calendar_steps"]] == [True, False]


def test_cli_apply_dry_run_makes_no_call():
    client, transport = _client()
    out = io.StringIO()
    args = ["reserve-apply", "--policy", POLICY, "--reservations", RESERVATIONS]
    assert cli.main(args, stdout=out, client=client) == 0
    assert "DRY RUN, nothing was requested" in out.getvalue() and transport.calls == []


def test_cli_execute_submits_and_reports():
    client, transport = _client({"name": "operation-7"})
    out = io.StringIO()
    args = ["reserve-apply", "--policy", POLICY, "--reservations", RESERVATIONS, "--execute"]
    assert cli.main(args, stdout=out, client=client) == 0
    text = out.getvalue()
    assert "1 of 1 future reservation request(s) accepted" in text and "operation-7" in text
    assert "europe-west4-b: skipped" in text
    assert transport.calls[0][0].endswith(
        "/projects/example-project/zones/europe-west4-a/futureReservations"
    )


def test_cli_failed_on_demand_request_blocks_calendar_requests(tmp_path):
    policy = tmp_path / "p.json"
    policy.write_text(json.dumps({
        "project": "p",
        "max_monthly_spend_usd": 10000,
        "price_per_vm_hour_usd": {A2: 3.67, "n2-standard-8": 0.39},
        "targets": [{"zone": "us-central1-b", "machine_type": "n2-standard-8", "vm_count": 4}],
        "calendar_targets": [WEEK],
    }))
    client, transport = _client(LiveError("HTTP 409: already exists"))
    out = io.StringIO()
    args = ["reserve-apply", "--policy", str(policy), "--reservations", RESERVATIONS,
            "--execute", "--format", "json"]
    assert cli.main(args, stdout=out, client=client) == 1
    data = json.loads(out.getvalue())
    assert data["requests"][0]["status"] == "failed"
    assert data["calendar_requests"][0]["status"] == "not attempted"
    assert len(transport.calls) == 1
