"""Create the on-demand reservations a policy asks for.

This is the only part of the tool that spends money. It takes the steps that
``reserve-plan`` would print and sends one ``reservations.insert`` request per
step. The guards are deliberate:

* the policy must set ``max_monthly_spend_usd``, so every step sent has a known
  price and the running estimate stays within the limit (``build_steps`` skips
  the rest);
* a project must be named, in the policy or on the command line;
* requests go out one at a time, in policy order, and the first failure stops
  the run so nothing further is bought after an error.

Reservation names are fixed by zone and machine type, so sending the same step
twice is rejected by Google as a duplicate name rather than bought twice.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .live import LiveClient, LiveError
from .policy import Policy, Step

REQUESTED = "requested"
FAILED = "failed"
NOT_ATTEMPTED = "not attempted"


class ApplyError(ValueError):
    """Raised when the policy is not safe to execute."""


@dataclass
class Outcome:
    step: Step
    status: str  # REQUESTED, FAILED or NOT_ATTEMPTED
    detail: str = ""  # operation name, or the error message


def reservation_body(step: Step) -> dict[str, Any]:
    """The ``reservations.insert`` body for one step: a plain on-demand reservation."""
    return {
        "name": step.name,
        "specificReservation": {
            "count": str(step.to_add),  # int64 fields are strings in Google's JSON
            "instanceProperties": {"machineType": step.machine_type},
        },
        "specificReservationRequired": False,
    }


def check_executable(policy: Policy, project: str | None) -> str:
    """Return the project to use, or raise if the policy must not be executed."""
    if policy.max_monthly_spend_usd is None:
        raise ApplyError(
            "refusing to create reservations: the policy has no max_monthly_spend_usd"
        )
    project = project or policy.project
    if not project:
        raise ApplyError("no project: set 'project' in the policy or pass --project")
    return project


def apply_steps(
    steps: list[Step], policy: Policy, client: LiveClient, project: str | None = None
) -> list[Outcome]:
    """Send one create request per step that has a command. Stops at the first failure."""
    project = check_executable(policy, project)
    outcomes: list[Outcome] = []
    failed = False
    for step in steps:
        if not step.command:
            continue
        if failed:
            outcomes.append(Outcome(step, NOT_ATTEMPTED, "an earlier request failed"))
            continue
        try:
            operation = client.create_reservation(project, step.zone, reservation_body(step))
        except LiveError as exc:
            failed = True
            outcomes.append(Outcome(step, FAILED, str(exc)))
            continue
        outcomes.append(Outcome(step, REQUESTED, str(operation.get("name") or "")))
    return outcomes


def render_outcomes_text(outcomes: list[Outcome], steps: list[Step], policy: Policy) -> str:
    sent = [o for o in outcomes if o.status == REQUESTED]
    total = sum(o.step.monthly_cost_usd or 0.0 for o in sent)
    lines = [f"Reservations: {len(sent)} of {len(outcomes)} create request(s) accepted"]
    lines.append("EXECUTED, these reservations are billed until you delete them.")
    lines.append("")
    for o in outcomes:
        s = o.step
        head = f"{s.name} in {s.zone}: {s.to_add} x {s.machine_type}"
        if o.status == REQUESTED:
            operation = f", operation {o.detail}" if o.detail else ""
            lines.append(f"+ {head}: requested, about ${s.monthly_cost_usd:,.2f}/month{operation}")
        else:
            lines.append(f"! {head}: {o.status}, {o.detail}")
    for s in steps:
        if not s.command:
            lines.append(f"- {s.machine_type} in {s.zone}: skipped, {s.skipped}")
    lines += [
        "",
        f"Estimated added cost: ${total:,.2f}/month "
        f"(limit ${policy.max_monthly_spend_usd:,.2f}), from your policy prices.",
        "A request Google accepted can still fail later (for example on a stockout); "
        "check with `gcloud compute reservations list`.",
    ]
    return "\n".join(lines)


def render_outcomes_json(outcomes: list[Outcome], steps: list[Step], policy: Policy) -> str:
    return json.dumps(
        {
            "dry_run": False,
            "max_monthly_spend_usd": policy.max_monthly_spend_usd,
            "requests": [
                {
                    "name": o.step.name,
                    "zone": o.step.zone,
                    "machine_type": o.step.machine_type,
                    "vm_count": o.step.to_add,
                    "monthly_cost_usd": o.step.monthly_cost_usd,
                    "status": o.status,
                    "detail": o.detail,
                }
                for o in outcomes
            ],
            "skipped": [
                {"zone": s.zone, "machine_type": s.machine_type, "reason": s.skipped}
                for s in steps
                if not s.command
            ],
        },
        indent=2,
    )
