"""Turn a reservation policy into a dry-run plan.

The policy is a JSON file that says how many on-demand VMs you want reserved in
each zone and machine type, and how much you are willing to spend per month.
Existing READY reservations (saved ``gcloud compute reservations list`` output)
count towards the target. The result is a list of ``gcloud`` commands for a
person to read and run. Nothing here calls Google Cloud or creates a reservation.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .advice import short_zone
from .plan import reservation_command

HOURS_PER_MONTH = 730  # the usual cloud billing convention (365 * 24 / 12)


class PolicyError(ValueError):
    """Raised when the policy file is not usable."""


@dataclass
class Target:
    zone: str
    machine_type: str
    vm_count: int


@dataclass
class Policy:
    targets: list[Target]
    project: str | None = None
    max_monthly_spend_usd: float | None = None
    prices: dict[str, float] = field(default_factory=dict)  # USD per VM-hour, by machine type


@dataclass
class Step:
    zone: str
    machine_type: str
    wanted: int
    reserved: int
    to_add: int
    monthly_cost_usd: float | None = None
    command: str | None = None  # None when the step is skipped
    name: str | None = None  # reservation name used in the command
    skipped: str | None = None  # reason


def _positive_int(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise PolicyError(f"{what} must be a whole number of at least 1")
    return value


def parse_policy(text: str) -> Policy:
    """Parse and validate a policy. Unknown keys are rejected so typos are not silent."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PolicyError(f"policy: not valid JSON ({exc.msg})") from exc
    if not isinstance(data, dict):
        raise PolicyError("policy: expected a JSON object")
    unknown = set(data) - {"project", "max_monthly_spend_usd", "price_per_vm_hour_usd", "targets"}
    if unknown:
        raise PolicyError(f"policy: unknown key(s): {', '.join(sorted(unknown))}")
    raw_targets = data.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise PolicyError("policy: 'targets' must be a non-empty list")
    targets = []
    for i, raw in enumerate(raw_targets, 1):
        if not isinstance(raw, dict):
            raise PolicyError(f"target {i}: expected an object")
        zone, machine_type = raw.get("zone"), raw.get("machine_type")
        if not (isinstance(zone, str) and zone and isinstance(machine_type, str) and machine_type):
            raise PolicyError(f"target {i}: 'zone' and 'machine_type' are required text")
        count = _positive_int(raw.get("vm_count"), f"target {i}: vm_count")
        targets.append(Target(zone, machine_type, count))
    limit = data.get("max_monthly_spend_usd")
    bad_limit = isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit < 0
    if limit is not None and bad_limit:
        raise PolicyError("policy: max_monthly_spend_usd must be a number, 0 or more")
    prices = data.get("price_per_vm_hour_usd") or {}
    if not isinstance(prices, dict) or any(
        isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 for v in prices.values()
    ):
        raise PolicyError("policy: price_per_vm_hour_usd must map machine types to numbers")
    project = data.get("project")
    if project is not None and not isinstance(project, str):
        raise PolicyError("policy: project must be text")
    return Policy(targets, project, limit, {k: float(v) for k, v in prices.items()})


def build_steps(policy: Policy, reservations: list[dict[str, Any]]) -> list[Step]:
    """Work out what is missing for each target, in policy order, within the spend limit.

    Prices are the ones you wrote in the policy; none are built in. When a spend limit
    is set, a step whose price is unknown is skipped rather than guessed. A step is
    never trimmed to fit: it is added whole or skipped.
    """
    reserved: dict[tuple[str, str], int] = {}
    names: set[tuple[str, str]] = set()
    for res in reservations:
        if res.get("status", "READY") != "READY":
            continue
        specific = res.get("specificReservation") or {}
        key = (
            short_zone(res.get("zone")) or "unknown",
            short_zone((specific.get("instanceProperties") or {}).get("machineType")) or "unknown",
        )
        reserved[key] = reserved.get(key, 0) + int(specific.get("count") or 0)
        names.add((key[0], res.get("name", "")))

    steps: list[Step] = []
    spent = 0.0
    for target in policy.targets:
        have = reserved.get((target.zone, target.machine_type), 0)
        to_add = max(0, target.vm_count - have)
        step = Step(target.zone, target.machine_type, target.vm_count, have, to_add)
        steps.append(step)
        if step.to_add == 0:
            step.skipped = "already covered"
            continue
        price = policy.prices.get(target.machine_type)
        if price is not None:
            step.monthly_cost_usd = round(price * HOURS_PER_MONTH * step.to_add, 2)
        if policy.max_monthly_spend_usd is not None:
            if step.monthly_cost_usd is None:
                step.skipped = "no price for this machine type, spend limit cannot be checked"
                continue
            if spent + step.monthly_cost_usd > policy.max_monthly_spend_usd:
                step.skipped = (
                    f"would take the estimate to ${spent + step.monthly_cost_usd:,.2f}/month, "
                    f"over the ${policy.max_monthly_spend_usd:,.2f} limit"
                )
                continue
        spent += step.monthly_cost_usd or 0.0
        command = reservation_command(target.zone, target.machine_type, step.to_add, policy.project)
        # Reservation names are unique per zone: avoid one that already exists.
        base = f"stockout-guard-{target.machine_type}-{target.zone}"
        step.name = base
        if (target.zone, base) in names:
            n = 2
            while (target.zone, f"{base}-{n}") in names:
                n += 1
            step.name = f"{base}-{n}"
            command = command.replace(f" {base} ", f" {step.name} ", 1)
        names.add((target.zone, step.name))
        step.command = command
    return steps


def render_steps_text(steps: list[Step], policy: Policy) -> str:
    todo = [s for s in steps if s.command]
    total = sum(s.monthly_cost_usd or 0.0 for s in todo)
    lines = [f"Reservation plan: {len(todo)} of {len(steps)} target(s) need a new reservation"]
    lines.append("DRY RUN, nothing was created. Review each command, then run it yourself.")
    lines.append("")
    for s in steps:
        head = f"{s.machine_type} in {s.zone}: want {s.wanted}, reserved {s.reserved}"
        if s.command:
            cost = ""
            if s.monthly_cost_usd is not None:
                cost = f", about ${s.monthly_cost_usd:,.2f}/month"
            lines += [f"+ {head}, add {s.to_add}{cost}", f"    {s.command}"]
        else:
            lines.append(f"- {head}: skipped, {s.skipped}")
    if todo and all(s.monthly_cost_usd is not None for s in todo):
        limit = (
            f" (limit ${policy.max_monthly_spend_usd:,.2f})"
            if policy.max_monthly_spend_usd is not None
            else ""
        )
        lines += ["", f"Estimated added cost: ${total:,.2f}/month{limit}, from your policy prices."]
    elif todo:
        lines += ["", "Estimated added cost: unknown, some machine types have no price."]
    return "\n".join(lines)


def render_steps_json(steps: list[Step], policy: Policy) -> str:
    return json.dumps(
        {
            "dry_run": True,
            "max_monthly_spend_usd": policy.max_monthly_spend_usd,
            "steps": [
                {
                    "zone": s.zone,
                    "machine_type": s.machine_type,
                    "wanted": s.wanted,
                    "reserved": s.reserved,
                    "to_add": s.to_add,
                    "monthly_cost_usd": s.monthly_cost_usd,
                    "command": s.command,
                    "skipped": s.skipped,
                }
                for s in steps
            ],
        },
        indent=2,
    )
