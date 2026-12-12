"""Calendar-mode future reservation requests from a policy.

A ``calendar_targets`` entry in the policy asks for a number of VMs of one
machine type in one zone for a fixed window of 1 to 90 days (the way GPU, TPU
and H4D capacity is booked ahead of time). Each entry becomes one
``futureReservations.insert`` request with ``reservationMode: CALENDAR``.

Planning is a dry run and prints the equivalent ``gcloud`` command. Sending the
requests spends money and is reached only from ``reserve-apply --execute``,
behind the same guards as on-demand reservations: a spend limit in the policy,
a named project, one request at a time, stop at the first failure.

The spend limit is monthly, a calendar request is billed for its whole window.
To compare the two, a request is charged against the limit at what it can cost
in a single month: ``price * VMs * min(window hours, 730)``. The running total
starts from what the policy's on-demand steps already use.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .apply import FAILED, NOT_ATTEMPTED, REQUESTED, check_executable
from .live import LiveClient, LiveError
from .policy import HOURS_PER_MONTH, Policy, Step


@dataclass
class CalendarStep:
    zone: str
    machine_type: str
    vm_count: int
    start: datetime
    end: datetime
    name: str
    total_cost_usd: float | None = None  # for the whole window
    monthly_cost_usd: float | None = None  # the most it can cost in one month
    command: str | None = None  # None when the step is skipped
    skipped: str | None = None  # reason

    @property
    def hours(self) -> float:
        return (self.end - self.start).total_seconds() / 3600


@dataclass
class CalendarOutcome:
    step: CalendarStep
    status: str  # REQUESTED, FAILED or NOT_ATTEMPTED
    detail: str = ""  # operation name, or the error message


def _rfc3339(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def future_reservation_command(step: CalendarStep, project: str | None = None) -> str:
    """The gcloud command a person could run to submit the same request."""
    parts = ["gcloud", "compute", "future-reservations", "create", step.name]
    parts += [
        f"--zone={step.zone}",
        f"--machine-type={step.machine_type}",
        f"--total-count={step.vm_count}",
        f"--start-time={_rfc3339(step.start)}",
        f"--end-time={_rfc3339(step.end)}",
        "--reservation-mode=CALENDAR",
        "--deployment-type=DENSE",
        "--planning-status=SUBMITTED",
        "--require-specific-reservation",
        "--auto-delete-auto-created-reservations",
    ]
    if project:
        parts.append(f"--project={project}")
    return " ".join(shlex.quote(p) for p in parts)


def future_reservation_body(step: CalendarStep) -> dict[str, Any]:
    """The ``futureReservations.insert`` body for one calendar-mode request."""
    return {
        "name": step.name,
        "specificSkuProperties": {
            "totalCount": str(step.vm_count),  # int64 fields are strings in Google's JSON
            "instanceProperties": {"machineType": step.machine_type},
        },
        "timeWindow": {"startTime": _rfc3339(step.start), "endTime": _rfc3339(step.end)},
        "reservationMode": "CALENDAR",
        "deploymentType": "DENSE",
        "planningStatus": "SUBMITTED",
        "specificReservationRequired": True,
        "autoDeleteAutoCreatedReservations": True,
    }


def build_calendar_steps(policy: Policy, on_demand: list[Step] | None = None) -> list[CalendarStep]:
    """One step per calendar target, in policy order, within what is left of the spend limit.

    As with on-demand steps, a step is planned whole or skipped, and with a limit set a
    machine type without a price is skipped rather than guessed.
    """
    spent = sum(s.monthly_cost_usd or 0.0 for s in on_demand or [] if s.command)
    limit = policy.max_monthly_spend_usd
    steps: list[CalendarStep] = []
    names: set[tuple[str, str]] = set()
    for target in policy.calendar_targets:
        base = (
            f"stockout-guard-cal-{target.machine_type}-{target.zone}-{target.start:%Y%m%d}"
        )
        step = CalendarStep(
            target.zone, target.machine_type, target.vm_count, target.start, target.end, base
        )
        steps.append(step)
        price = policy.prices.get(target.machine_type)
        if price is not None:
            step.total_cost_usd = round(price * step.hours * step.vm_count, 2)
            step.monthly_cost_usd = round(
                price * min(step.hours, HOURS_PER_MONTH) * step.vm_count, 2
            )
        if limit is not None:
            if step.monthly_cost_usd is None:
                step.skipped = "no price for this machine type, spend limit cannot be checked"
                continue
            if spent + step.monthly_cost_usd > limit:
                step.skipped = (
                    f"would take the estimate to ${spent + step.monthly_cost_usd:,.2f}/month, "
                    f"over the ${limit:,.2f} limit"
                )
                continue
        spent += step.monthly_cost_usd or 0.0
        n = 2
        while (step.zone, step.name) in names:  # two requests that start on the same day
            step.name = f"{base}-{n}"
            n += 1
        names.add((step.zone, step.name))
        step.command = future_reservation_command(step, policy.project)
    return steps


def apply_calendar_steps(
    steps: list[CalendarStep],
    policy: Policy,
    client: LiveClient,
    project: str | None = None,
    blocked: bool = False,
) -> list[CalendarOutcome]:
    """Send one request per planned step. Stops at the first failure.

    ``blocked`` means an earlier (on-demand) request already failed, so nothing is sent.
    """
    project = check_executable(policy, project)
    outcomes: list[CalendarOutcome] = []
    for step in steps:
        if not step.command:
            continue
        if blocked:
            outcomes.append(CalendarOutcome(step, NOT_ATTEMPTED, "an earlier request failed"))
            continue
        try:
            operation = client.create_future_reservation(
                project, step.zone, future_reservation_body(step)
            )
        except LiveError as exc:
            blocked = True
            outcomes.append(CalendarOutcome(step, FAILED, str(exc)))
            continue
        outcomes.append(CalendarOutcome(step, REQUESTED, str(operation.get("name") or "")))
    return outcomes


def _window(step: CalendarStep) -> str:
    days = step.hours / 24
    return f"{step.start:%Y-%m-%d %H:%M} to {step.end:%Y-%m-%d %H:%M} UTC ({days:g} days)"


def _cost(step: CalendarStep) -> str:
    if step.total_cost_usd is None:
        return ""
    return f", about ${step.total_cost_usd:,.2f} for the window"


COMMITMENT_NOTE = (
    "A calendar-mode request is a commitment for the whole window once Google approves it; "
    "read Google's terms before submitting. Approval is not guaranteed."
)


def render_calendar_steps_text(steps: list[CalendarStep]) -> str:
    todo = [s for s in steps if s.command]
    lines = [
        f"Calendar-mode plan: {len(todo)} of {len(steps)} future reservation request(s) planned",
        "DRY RUN, nothing was requested. Review each command, then run it yourself.",
        "",
    ]
    for s in steps:
        head = f"{s.vm_count} x {s.machine_type} in {s.zone}, {_window(s)}"
        if s.command:
            lines += [f"+ {head}{_cost(s)}", f"    {s.command}"]
        else:
            lines.append(f"- {head}: skipped, {s.skipped}")
    if todo:
        lines += ["", COMMITMENT_NOTE]
    return "\n".join(lines)


def render_calendar_outcomes_text(
    outcomes: list[CalendarOutcome], steps: list[CalendarStep]
) -> str:
    sent = [o for o in outcomes if o.status == REQUESTED]
    lines = [
        f"Calendar-mode requests: {len(sent)} of {len(outcomes)} future reservation "
        "request(s) accepted",
        "EXECUTED, an approved request is billed for its whole window.",
        "",
    ]
    for o in outcomes:
        s = o.step
        head = f"{s.name} in {s.zone}: {s.vm_count} x {s.machine_type}, {_window(s)}"
        if o.status == REQUESTED:
            operation = f", operation {o.detail}" if o.detail else ""
            lines.append(f"+ {head}: submitted{_cost(s)}{operation}")
        else:
            lines.append(f"! {head}: {o.status}, {o.detail}")
    for s in steps:
        if not s.command:
            lines.append(f"- {s.vm_count} x {s.machine_type} in {s.zone}: skipped, {s.skipped}")
    lines += [
        "",
        "Submitted means Google accepted the request for review, not that capacity was "
        "granted; check with `gcloud compute future-reservations list`.",
    ]
    return "\n".join(lines)


def _step_payload(s: CalendarStep) -> dict[str, Any]:
    return {
        "name": s.name,
        "zone": s.zone,
        "machine_type": s.machine_type,
        "vm_count": s.vm_count,
        "start": _rfc3339(s.start),
        "end": _rfc3339(s.end),
        "total_cost_usd": s.total_cost_usd,
        "monthly_cost_usd": s.monthly_cost_usd,
    }


def calendar_steps_payload(steps: list[CalendarStep]) -> list[dict[str, Any]]:
    return [{**_step_payload(s), "command": s.command, "skipped": s.skipped} for s in steps]


def calendar_outcomes_payload(
    outcomes: list[CalendarOutcome], steps: list[CalendarStep]
) -> dict[str, Any]:
    return {
        "calendar_requests": [
            {**_step_payload(o.step), "status": o.status, "detail": o.detail} for o in outcomes
        ],
        "calendar_skipped": [
            {**_step_payload(s), "reason": s.skipped} for s in steps if not s.command
        ],
    }
