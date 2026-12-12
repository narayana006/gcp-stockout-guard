"""Command-line entry point."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from typing import TextIO

from . import __version__
from .advice import (
    Advice,
    AdviceFormatError,
    build_calendar_request,
    build_capacity_request,
    load_advice,
    parse_duration_arg,
    parse_time_arg,
)
from .alerts import (
    Sender,
    WebhookError,
    build_findings,
    build_payload,
    check_webhook_url,
    post_webhook,
)
from .apply import (
    FAILED,
    ApplyError,
    apply_steps,
    check_executable,
    render_outcomes_json,
    render_outcomes_text,
)
from .calendar_mode import (
    apply_calendar_steps,
    build_calendar_steps,
    calendar_outcomes_payload,
    calendar_steps_payload,
    render_calendar_outcomes_text,
    render_calendar_steps_text,
)
from .live import LiveClient, LiveError, region_of
from .plan import (
    advice_payload,
    build_plan,
    render_advice_text,
    render_plan_json,
    render_plan_text,
)
from .policy import PolicyError, build_steps, parse_policy, render_steps_json, render_steps_text
from .reservations import (
    InventoryFormatError,
    find_gaps,
    find_unused_reservations,
    load_list,
    render_gaps_json,
    render_gaps_text,
    render_unused_json,
    render_unused_text,
)
from .stockouts import (
    LogFormatError,
    find_stockouts,
    load_entries,
    render_json,
    render_text,
    summarize,
)

WEBHOOK_ENV = "STOCKOUT_GUARD_WEBHOOK"
EXIT_OK = 0
EXIT_STOCKOUTS = 1  # also: gaps with --fail-on-gap, a failed reserve-apply request
EXIT_USAGE = 2


class InputError(Exception):
    """A file could not be read or understood; the message is shown to the user."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gcp-stockout-guard",
        description=(
            "Spot Google Cloud capacity stockouts from Compute Engine error logs and saved "
            "capacity advice. Analysis commands read files only; the fetch-* commands make "
            "read-only calls to Google Cloud. Only `reserve-apply --execute` creates (and so "
            "buys) anything; every other command changes nothing."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    stockouts = commands.add_parser(
        "stockouts",
        help="count stockout errors per zone and machine type in exported log entries",
        description=(
            "Read log entries exported with `gcloud logging read --format=json` and count "
            "ZONE_RESOURCE_POOL_EXHAUSTED errors per zone and machine type."
        ),
    )
    stockouts.add_argument(
        "file",
        nargs="?",
        default="-",
        help="JSON file of log entries, or - for standard input (default: -)",
    )
    stockouts.add_argument(
        "--format", choices=("text", "json"), default="text", help="output format"
    )
    stockouts.add_argument(
        "--fail-on-stockout",
        action="store_true",
        help="exit with status 1 when any stockout error is found",
    )

    advice = commands.add_parser(
        "advice",
        help="summarise saved advice.capacity and advice.calendarMode responses",
        description=(
            "Read saved JSON responses from Compute Engine's advice.capacity (beta, Spot VMs "
            "only) or advice.calendarMode methods and list what they recommend."
        ),
    )
    advice.add_argument("files", nargs="+", metavar="FILE", help="saved response (JSON)")
    advice.add_argument("--format", choices=("text", "json"), default="text", help="output format")

    plan = commands.add_parser(
        "plan",
        help="rank fallback zones for stocked-out machine types and print a fallback plan",
        description=(
            "Combine stockout errors from exported logs with optional saved advice responses, "
            "rank fallback zones per machine type and print a plan. Any reservation step is "
            "printed as a command for you to review; nothing is executed."
        ),
    )
    plan.add_argument(
        "--logs", required=True, metavar="FILE", help="exported log entries, or - for stdin"
    )
    plan.add_argument(
        "--advice",
        action="append",
        default=[],
        metavar="FILE",
        help="saved advice response; repeat for several files",
    )
    plan.add_argument("--machine-type", help="only plan for this machine type")
    plan.add_argument(
        "--count",
        type=int,
        metavar="N",
        help="VMs you need; adds a dry-run reservation command for the best fallback zone",
    )
    plan.add_argument("--project", help="project ID to put in the printed reservation command")
    plan.add_argument("--format", choices=("text", "json"), default="text", help="output format")

    gaps = commands.add_parser(
        "reservation-gaps",
        help="compare running VMs and managed group maximums with existing reservations",
        description=(
            "Read saved `gcloud compute ... list --format=json` output and list, per zone and "
            "machine type, how many on-demand VMs you run or may scale to and how many are "
            "covered by READY reservations. Reads files only; reserves nothing."
        ),
    )
    gaps.add_argument(
        "--instances", required=True, metavar="FILE",
        help="output of `gcloud compute instances list --format=json`, or - for stdin",
    )
    gaps.add_argument(
        "--reservations", required=True, metavar="FILE",
        help="output of `gcloud compute reservations list --format=json`",
    )
    gaps.add_argument(
        "--groups", metavar="FILE",
        help="output of `gcloud compute instance-groups managed list --format=json`",
    )
    gaps.add_argument(
        "--templates", metavar="FILE",
        help="output of `gcloud compute instance-templates list --format=json` (with --groups)",
    )
    gaps.add_argument(
        "--autoscalers", metavar="FILE",
        help="output of `gcloud compute autoscalers list --format=json` (optional)",
    )
    gaps.add_argument("--format", choices=("text", "json"), default="text", help="output format")
    gaps.add_argument(
        "--fail-on-gap", action="store_true", help="exit with status 1 when any gap is found"
    )

    reserve = commands.add_parser(
        "reserve-plan",
        help="print dry-run reservation commands from a JSON policy",
        description=(
            "Read a JSON policy (target VM counts per zone and machine type, optional spend "
            "limit and prices) and saved `gcloud compute reservations list` output, and print "
            "the gcloud commands that would close the gaps, plus one future-reservation "
            "command per calendar_targets entry. Dry run only: nothing is created."
        ),
    )
    reserve.add_argument(
        "--policy", required=True, metavar="FILE", help="reservation policy (JSON)"
    )
    reserve.add_argument(
        "--reservations", required=True, metavar="FILE",
        help="output of `gcloud compute reservations list --format=json`, or - for stdin",
    )
    reserve.add_argument("--format", choices=("text", "json"), default="text", help="output format")

    apply = commands.add_parser(
        "reserve-apply",
        help="create the reservations a policy asks for (dry run unless --execute)",
        description=(
            "Same inputs and plan as reserve-plan. Without --execute it prints the dry-run "
            "plan and creates nothing. With --execute it creates each planned on-demand "
            "reservation and submits each planned calendar-mode future reservation request "
            "in Google Cloud, which is billed. --execute needs "
            "max_monthly_spend_usd in the policy and stops at the first failed request."
        ),
    )
    apply.add_argument("--policy", required=True, metavar="FILE", help="reservation policy (JSON)")
    apply.add_argument(
        "--reservations", required=True, metavar="FILE",
        help="output of `gcloud compute reservations list --format=json`, or - for stdin",
    )
    apply.add_argument("--project", help="project ID (default: 'project' in the policy)")
    apply.add_argument(
        "--execute", action="store_true",
        help="really create the reservations (they are billed); without it, dry run",
    )
    apply.add_argument("--format", choices=("text", "json"), default="text", help="output format")

    unused = commands.add_parser(
        "unused-reservations",
        help="flag reservations that are unused, partly unused, DEGRADED or INVALID",
        description=(
            "Read saved `gcloud compute reservations list --format=json` output and list "
            "reservations you pay for but are not (fully) using. Reads files only; deletes "
            "and changes nothing."
        ),
    )
    unused.add_argument(
        "reservations", nargs="?", default="-", metavar="FILE",
        help="output of `gcloud compute reservations list --format=json`; - or omitted: stdin",
    )
    unused.add_argument(
        "--min-unused", type=int, default=1, metavar="N",
        help="ignore reservations with fewer than N unused VMs (default 1)",
    )
    unused.add_argument("--format", choices=("text", "json"), default="text", help="output format")
    unused.add_argument(
        "--fail-on-finding", action="store_true", help="exit with status 1 when anything is flagged"
    )

    alert = commands.add_parser(
        "alert",
        help="raise an alert (printed, or posted to a webhook) when thresholds are crossed",
        description=(
            "Read exported logs and optional saved advice.capacity responses, and report "
            "zones with stockout errors or Spot obtainability below a threshold. Prints the "
            "message; with --webhook (or the STOCKOUT_GUARD_WEBHOOK variable) also posts it "
            "as JSON to that https URL, only when there is something to report."
        ),
    )
    alert.add_argument(
        "--logs", required=True, metavar="FILE", help="exported log entries, or - for stdin"
    )
    alert.add_argument(
        "--advice", action="append", default=[], metavar="FILE",
        help="saved advice response; repeat for several files",
    )
    alert.add_argument(
        "--min-errors", type=int, default=1, metavar="N",
        help="alert when a zone and machine type has at least N stockout errors (default 1)",
    )
    alert.add_argument(
        "--min-obtainability", type=float, metavar="SCORE",
        help="alert when a Spot obtainability score is below SCORE (0 to 1)",
    )
    alert.add_argument(
        "--webhook", metavar="URL",
        help=f"https URL to post to (default: ${WEBHOOK_ENV}); prefer the variable",
    )
    alert.add_argument("--format", choices=("text", "json"), default="text", help="output format")

    watch = commands.add_parser(
        "watch",
        help="one scheduled run: read recent stockout logs (read-only) and alert",
        description=(
            "Read the last --days days of stockout errors from Cloud Logging and report zones "
            "at or over --min-errors, printing the message and, only when there is something "
            "to report, posting it to the webhook. Built to be run from cron, Cloud Scheduler "
            "or a Cloud Run job: it is one stateless run that exits. It makes read-only calls "
            "to Cloud Logging and creates nothing."
        ),
    )
    watch.add_argument("--project", required=True, help="project ID to read logs from")
    watch.add_argument(
        "--days", type=float, default=1, help="how far back to look (default: 1)"
    )
    watch.add_argument(
        "--max-entries", type=int, default=5000, metavar="N", help="stop after N entries"
    )
    watch.add_argument(
        "--min-errors", type=int, default=1, metavar="N",
        help="alert when a zone and machine type has at least N stockout errors (default 1)",
    )
    watch.add_argument(
        "--webhook", metavar="URL",
        help=f"https URL to post to (default: ${WEBHOOK_ENV}); prefer the variable",
    )
    watch.add_argument("--format", choices=("text", "json"), default="text", help="output format")
    watch.add_argument(
        "--fail-on-alert", action="store_true",
        help="exit with status 1 when any alert is raised (so a scheduler can flag the run)",
    )

    request = commands.add_parser(
        "capacity-request",
        help="print the JSON body for an advice.capacity call (prints only, sends nothing)",
        description=(
            "Print the request body for the advice.capacity method (beta, Spot VMs only) so "
            "you can send it yourself and save the response for the `advice` and `plan` commands."
        ),
    )
    request.add_argument(
        "--machine-type", action="append", required=True, help="machine type; repeat for several"
    )
    request.add_argument("--count", type=int, required=True, metavar="N", help="number of VMs")
    request.add_argument("--zone", action="append", default=[], help="limit to this zone")
    request.add_argument(
        "--target-shape", choices=("ANY", "ANY_SINGLE_ZONE", "BALANCED"), help="distribution shape"
    )

    fetch_logs = commands.add_parser(
        "fetch-logs",
        help="read stockout errors from Cloud Logging (read-only) and print them as JSON",
        description=(
            "Call Cloud Logging entries:list for stockout errors in one project and print the "
            "entries as a JSON list, ready for `stockouts -` or `plan --logs -`."
        ),
    )
    fetch_logs.add_argument("--project", required=True, help="project ID to read logs from")
    fetch_logs.add_argument(
        "--days", type=float, default=7, help="how far back to look (default: 7)"
    )
    fetch_logs.add_argument(
        "--max-entries", type=int, default=5000, metavar="N", help="stop after N entries"
    )

    fetch_capacity = commands.add_parser(
        "fetch-capacity",
        help="call advice.capacity (beta, Spot VMs only, read-only) and print the response",
        description=(
            "Send an advice.capacity request and print the JSON response, ready to save for "
            "the `advice` and `plan` commands."
        ),
    )
    fetch_capacity.add_argument("--project", required=True, help="project ID")
    fetch_capacity.add_argument("--region", help="region; derived from --zone when omitted")
    fetch_capacity.add_argument(
        "--machine-type", action="append", required=True, help="machine type; repeat for several"
    )
    fetch_capacity.add_argument(
        "--count", type=int, required=True, metavar="N", help="number of VMs"
    )
    fetch_capacity.add_argument("--zone", action="append", default=[], help="limit to this zone")
    fetch_capacity.add_argument(
        "--target-shape", choices=("ANY", "ANY_SINGLE_ZONE", "BALANCED"), help="distribution shape"
    )

    fetch_calendar = commands.add_parser(
        "fetch-calendar",
        help="call advice.calendarMode (read-only) and print the response",
        description=(
            "Ask advice.calendarMode where and when a future reservation for one machine "
            "type is likely to be approved, and print the JSON response, ready for the "
            "`advice` and `plan` commands. This returns advice only; it reserves nothing."
        ),
    )
    fetch_calendar.add_argument("--project", required=True, help="project ID")
    fetch_calendar.add_argument("--region", help="region; derived from --zone when omitted")
    fetch_calendar.add_argument(
        "--machine-type", required=True, help="machine type, e.g. a3-highgpu-8g"
    )
    fetch_calendar.add_argument(
        "--count", type=int, required=True, metavar="N", help="number of VMs"
    )
    fetch_calendar.add_argument(
        "--start", required=True, metavar="TIME",
        help="earliest start, e.g. 2026-12-01 or 2026-12-01T09:00 (UTC unless an offset is given)",
    )
    fetch_calendar.add_argument(
        "--latest-start", metavar="TIME", help="latest acceptable start (default: --start)"
    )
    fetch_calendar.add_argument(
        "--duration", required=True, help="minimum run time, e.g. 7d, 36h or 90m"
    )
    fetch_calendar.add_argument(
        "--max-duration", help="maximum run time (default: --duration)"
    )
    fetch_calendar.add_argument(
        "--zone", action="append", default=[], help="allow this zone; repeat for several"
    )
    fetch_calendar.add_argument(
        "--exclude-zone", action="append", default=[], help="never recommend this zone"
    )
    fetch_calendar.add_argument(
        "--spec", default="request-1", help="name for this request in the response"
    )
    return parser


def _calendar_body(args: argparse.Namespace) -> dict:
    try:
        return build_calendar_request(
            args.machine_type,
            args.count,
            parse_time_arg(args.start),
            parse_duration_arg(args.duration),
            parse_time_arg(args.latest_start) if args.latest_start else None,
            parse_duration_arg(args.max_duration) if args.max_duration else None,
            args.zone,
            args.exclude_zone,
            args.spec,
        )
    except ValueError as exc:
        raise InputError(str(exc)) from exc


def _read(path: str, stdin: TextIO) -> str:
    if path == "-":
        return stdin.read()
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError as exc:
        raise InputError(f"cannot read {path}: {exc.strerror or exc}") from exc


def _load_logs(path: str, stdin: TextIO):
    try:
        return load_entries(_read(path, stdin))
    except LogFormatError as exc:
        raise InputError(str(exc)) from exc


def _load_advice(paths: Sequence[str], stdin: TextIO) -> Advice:
    merged = Advice()
    for path in paths:
        try:
            parsed = load_advice(_read(path, stdin))
        except AdviceFormatError as exc:
            raise InputError(f"{path}: {exc}") from exc
        merged.spot.extend(parsed.spot)
        merged.calendar.extend(parsed.calendar)
    return merged


def _load_list(path: str | None, what: str, stdin: TextIO) -> list:
    if path is None:
        return []
    try:
        return load_list(_read(path, stdin), f"{what} ({path})")
    except InventoryFormatError as exc:
        raise InputError(str(exc)) from exc


def _emit_alerts(
    args: argparse.Namespace,
    groups,
    spot,
    stdout: TextIO,
    sender: Sender | None,
    stderr: TextIO | None,
) -> list:
    """Print the alert message and post it to the webhook when there are findings."""
    try:
        findings = build_findings(
            groups, spot, args.min_errors, getattr(args, "min_obtainability", None)
        )
        url = args.webhook or os.environ.get(WEBHOOK_ENV)
        if url:
            check_webhook_url(url)
        payload = build_payload(findings)
        if url and findings:
            (sender or post_webhook)(url, payload)
    except (ValueError, WebhookError) as exc:
        raise InputError(str(exc)) from exc
    print(json.dumps(payload, indent=2) if args.format == "json" else payload["text"],
          file=stdout)
    if url and findings:
        print("Posted to the webhook.", file=stderr or sys.stderr)
    return findings


def _print_plan(args: argparse.Namespace, policy, steps, calendar_steps, stdout: TextIO) -> None:
    """The dry-run plan: on-demand steps, then calendar-mode steps when the policy has any."""
    if args.format == "json":
        payload = json.loads(render_steps_json(steps, policy))
        if policy.calendar_targets:
            payload["calendar_steps"] = calendar_steps_payload(calendar_steps)
        print(json.dumps(payload, indent=2), file=stdout)
        return
    parts = []
    if policy.targets:
        parts.append(render_steps_text(steps, policy))
    if policy.calendar_targets:
        parts.append(render_calendar_steps_text(calendar_steps))
    print("\n\n".join(parts), file=stdout)


def _run(
    args: argparse.Namespace,
    stdin: TextIO,
    stdout: TextIO,
    client: LiveClient | None,
    sender: Sender | None = None,
    stderr: TextIO | None = None,
) -> int:
    if args.command == "alert":
        entries = _load_logs(args.logs, stdin)
        advice = _load_advice(args.advice, stdin)
        _emit_alerts(
            args, summarize(find_stockouts(entries)), advice.spot, stdout, sender, stderr
        )
        return EXIT_OK

    if args.command == "watch":
        try:
            entries = (client or LiveClient()).fetch_stockout_logs(
                args.project, args.days, args.max_entries
            )
        except ValueError as exc:
            raise InputError(str(exc)) from exc
        findings = _emit_alerts(
            args, summarize(find_stockouts(entries)), [], stdout, sender, stderr
        )
        return EXIT_STOCKOUTS if findings and args.fail_on_alert else EXIT_OK

    if args.command == "fetch-logs":
        try:
            entries = (client or LiveClient()).fetch_stockout_logs(
                args.project, args.days, args.max_entries
            )
        except ValueError as exc:
            raise InputError(str(exc)) from exc
        print(json.dumps(entries, indent=2), file=stdout)
        return EXIT_OK

    if args.command == "fetch-capacity":
        region = args.region or region_of(args.zone)
        if not region:
            raise InputError("give --region, or --zone values that are all in one region")
        try:
            body = build_capacity_request(
                args.machine_type, args.count, args.zone, args.target_shape
            )
        except ValueError as exc:
            raise InputError(str(exc)) from exc
        response = (client or LiveClient()).fetch_capacity_advice(args.project, region, body)
        print(json.dumps(response, indent=2), file=stdout)
        return EXIT_OK

    if args.command == "fetch-calendar":
        body = _calendar_body(args)
        region = args.region or region_of(args.zone + args.exclude_zone)
        if not region:
            raise InputError("give --region, or --zone values that are all in one region")
        response = (client or LiveClient()).fetch_calendar_advice(args.project, region, body)
        print(json.dumps(response, indent=2), file=stdout)
        return EXIT_OK

    if args.command == "stockouts":
        entries = _load_logs(args.file, stdin)
        groups = summarize(find_stockouts(entries))
        render = render_json if args.format == "json" else render_text
        print(render(groups, len(entries)), file=stdout)
        return EXIT_STOCKOUTS if groups and args.fail_on_stockout else EXIT_OK

    if args.command == "advice":
        advice = _load_advice(args.files, stdin)
        if args.format == "json":
            print(json.dumps(advice_payload(advice), indent=2), file=stdout)
        else:
            print(render_advice_text(advice), file=stdout)
        return EXIT_OK

    if args.command == "reservation-gaps":
        if args.groups and not args.templates:
            raise InputError("--groups needs --templates to know each group's machine type")
        gaps, notes = find_gaps(
            _load_list(args.instances, "instances", stdin),
            _load_list(args.reservations, "reservations", stdin),
            _load_list(args.groups, "groups", stdin),
            _load_list(args.templates, "templates", stdin),
            _load_list(args.autoscalers, "autoscalers", stdin),
        )
        render = render_gaps_json if args.format == "json" else render_gaps_text
        print(render(gaps, notes), file=stdout)
        short = any(g.shortfall for g in gaps)
        return EXIT_STOCKOUTS if short and args.fail_on_gap else EXIT_OK

    if args.command == "reserve-plan":
        try:
            policy = parse_policy(_read(args.policy, stdin))
        except PolicyError as exc:
            raise InputError(str(exc)) from exc
        steps = build_steps(policy, _load_list(args.reservations, "reservations", stdin))
        _print_plan(args, policy, steps, build_calendar_steps(policy, steps), stdout)
        return EXIT_OK

    if args.command == "reserve-apply":
        try:
            policy = parse_policy(_read(args.policy, stdin))
            if args.project:
                policy.project = args.project
            if args.execute:
                check_executable(policy, args.project)
        except (PolicyError, ApplyError) as exc:
            raise InputError(str(exc)) from exc
        steps = build_steps(policy, _load_list(args.reservations, "reservations", stdin))
        calendar_steps = build_calendar_steps(policy, steps)
        if not args.execute:
            _print_plan(args, policy, steps, calendar_steps, stdout)
            return EXIT_OK
        client = client or LiveClient()
        outcomes = apply_steps(steps, policy, client, args.project)
        failed = any(o.status == FAILED for o in outcomes)
        calendar_outcomes = apply_calendar_steps(
            calendar_steps, policy, client, args.project, blocked=failed
        )
        failed = failed or any(o.status == FAILED for o in calendar_outcomes)
        if args.format == "json":
            payload = json.loads(render_outcomes_json(outcomes, steps, policy))
            if policy.calendar_targets:
                payload.update(calendar_outcomes_payload(calendar_outcomes, calendar_steps))
            print(json.dumps(payload, indent=2), file=stdout)
        else:
            parts = []
            if policy.targets:
                parts.append(render_outcomes_text(outcomes, steps, policy))
            if policy.calendar_targets:
                parts.append(render_calendar_outcomes_text(calendar_outcomes, calendar_steps))
            print("\n\n".join(parts), file=stdout)
        return EXIT_STOCKOUTS if failed else EXIT_OK

    if args.command == "unused-reservations":
        reservations = _load_list(args.reservations, "reservations", stdin)
        findings = find_unused_reservations(reservations, args.min_unused)
        render = render_unused_json if args.format == "json" else render_unused_text
        print(render(findings, len(reservations)), file=stdout)
        return EXIT_STOCKOUTS if findings and args.fail_on_finding else EXIT_OK

    if args.command == "plan":
        if args.count is not None and args.count < 1:
            raise InputError("--count must be at least 1")
        entries = _load_logs(args.logs, stdin)
        advice = _load_advice(args.advice, stdin)
        groups = summarize(find_stockouts(entries))
        plan = build_plan(groups, advice, args.machine_type, args.count, args.project)
        render = render_plan_json if args.format == "json" else render_plan_text
        print(render(plan, len(entries)), file=stdout)
        return EXIT_OK

    try:
        body = build_capacity_request(
            args.machine_type, args.count, args.zone, args.target_shape
        )
    except ValueError as exc:
        raise InputError(str(exc)) from exc
    print(json.dumps(body, indent=2), file=stdout)
    return EXIT_OK


def main(
    argv: Sequence[str] | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    client: LiveClient | None = None,
    sender: Sender | None = None,
) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    args = build_parser().parse_args(argv)
    try:
        return _run(args, stdin, stdout, client, sender, stderr)
    except (InputError, LiveError) as exc:
        print(f"error: {exc}", file=stderr)
        return EXIT_USAGE
