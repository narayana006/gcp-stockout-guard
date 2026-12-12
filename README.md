# gcp-stockout-guard

Find out which Google Cloud zones and machine types are running out of capacity, from the stockout errors already sitting in your Compute Engine logs, and get a ranked list of zones to fall back to.

> **Status: early.** Thirteen commands work today. Eight analyse files: `stockouts` (count `ZONE_RESOURCE_POOL_EXHAUSTED` errors per zone and machine type), `advice` (summarise saved `advice.capacity` and `advice.calendarMode` responses), `plan` (rank fallback zones and print a fallback plan, with any reservation shown as a dry-run command), `reservation-gaps` (compare running VMs and managed group maximums with existing reservations), `unused-reservations` (flag reservations that are unused, partly unused, DEGRADED or INVALID) `capacity-request` (print an `advice.capacity` request body) and `reserve-plan` (dry-run reservation commands from a JSON policy with a spend limit) and `alert` (threshold alerts, printed or posted to a webhook). Four make **read-only** calls to Google Cloud: `watch` (one scheduled run: read recent stockout logs, then alert), `fetch-logs` (stockout errors from Cloud Logging), `fetch-capacity` (Spot advice from `advice.capacity`) and `fetch-calendar` (future-reservation advice from `advice.calendarMode`). One command can spend money: `reserve-apply --execute` creates the on-demand reservations and submits the calendar-mode future reservation requests a policy asks for, within the policy's spend limit; without `--execute` it is a dry run. It has been tested against a fake API only, never against a live project. **Every other command creates, changes and buys nothing.** There is no scheduler of its own (`watch` is meant to be run by cron or a Cloud Run job); see [Roadmap](#roadmap).

## Quick start

Requires Python 3.10 or newer. There are no runtime dependencies.

```bash
pip install git+https://github.com/narayana006/gcp-stockout-guard
```

Clone the repository for the invented sample files in [`examples/`](examples), then ask for a fallback plan for 20 VMs:

```bash
gcp-stockout-guard plan --logs examples/stockout_logs.json \
  --advice examples/advice_capacity_us-central1.json \
  --advice examples/advice_calendar_europe-west4.json \
  --count 20 --project example-project
```

```
Fallback plan for 3 zone and machine type pair(s) that ran out of capacity (11 log entries read)

1. n2-standard-8 in us-central1-a: 6 stockout error(s), risk HIGH, last seen 2026-11-08 14:31 UTC
   Fallback zones, best first:
   #  ZONE           SCORE  EVIDENCE
   1  us-central1-c  1.90   suggested by Google in 7 error(s); Spot obtainability 0.90
   2  us-central1-b  0.99   suggested by Google in 2 error(s); Spot obtainability 0.70
   3  us-central1-f  0.69   suggested by Google in 3 error(s); Spot obtainability 0.40; 1 stockout error(s) of its own
   DRY RUN, not executed. To reserve 20 on-demand VM(s) in us-central1-c, review and run:
     gcloud compute reservations create stockout-guard-n2-standard-8-us-central1-c --zone=us-central1-c --machine-type=n2-standard-8 --vm-count=20 --project=example-project

2. a2-highgpu-1g in europe-west4-b: 2 stockout error(s), risk MEDIUM, last seen 2026-11-07 22:40 UTC
   No fallback zone has supporting evidence. Try another machine type or region.

3. n2-standard-8 in us-central1-f: 1 stockout error(s), risk LOW, last seen 2026-11-06 16:20 UTC
   Fallback zones, best first:
   #  ZONE           SCORE  EVIDENCE
   1  us-central1-c  1.90   suggested by Google in 7 error(s); Spot obtainability 0.90
   2  us-central1-b  0.99   suggested by Google in 2 error(s); Spot obtainability 0.70
   DRY RUN, not executed. To reserve 20 on-demand VM(s) in us-central1-c, review and run:
     gcloud compute reservations create stockout-guard-n2-standard-8-us-central1-c --zone=us-central1-c --machine-type=n2-standard-8 --vm-count=20 --project=example-project

Spot capacity advice (advice.capacity, beta, Spot VMs only)
ZONE           MACHINE TYPE   VMS  OBTAINABILITY  EST. UPTIME
us-central1-c  n2-standard-8  20   0.90           6.0h
us-central1-b  n2-standard-8  20   0.70           4.0h
us-central1-f  n2-standard-8  20   0.40           1.5h

Calendar-mode advice (advice.calendarMode, future reservations)
  gpu-training: recommended europe-west4-a, 2026-12-01 09:00 to 2026-12-08 09:00 UTC
    not recommended: europe-west4-b (CONDITION_NOT_MET) - No capacity for the requested time window.
```

With your own project, fetch the last 7 days of stockout errors straight from Cloud Logging and pipe them into `plan` (needs `gcloud auth login` or an access token; see [Live, read-only fetches](#live-read-only-fetches)):

```bash
gcp-stockout-guard fetch-logs --project my-project --days 7 | gcp-stockout-guard plan --logs -
```

Or export the logs yourself with `gcloud` and pipe them in the same way:

```bash
gcloud logging read '"ZONE_RESOURCE_POOL_EXHAUSTED"' --project my-project --freshness=7d --format=json | gcp-stockout-guard plan --logs -
```

## The problem

When a Google Cloud zone runs out of a machine type, VM creation and autoscaling fail with `ZONE_RESOURCE_POOL_EXHAUSTED`. Teams usually find out during a scale-up or an incident. The errors are in Cloud Logging, but nobody reads them until something breaks, and the zones Google suggests as alternatives are buried inside each error.

This tool is for SRE and platform teams running workloads on Compute Engine or GKE who have been hit by stockouts, or who must guarantee capacity for a launch, a peak or GPU work.

## Commands

The analysis commands read files or standard input and print text (or JSON with `--format json`). The `fetch-*` commands call Google Cloud read-only and print JSON. `reserve-apply` is the one command that can create anything, and only with `--execute`. Exit status is 0 on success and 2 when an input cannot be read or understood or a live call fails.

### `stockouts`: what ran out, and where

```
gcp-stockout-guard stockouts [FILE] [--format text|json] [--fail-on-stockout]
```

```bash
gcp-stockout-guard stockouts examples/stockout_logs.json
```

```
9 stockout errors across 3 zone and machine type pairs (11 log entries read)

ZONE            MACHINE TYPE   ERRORS  FIRST SEEN (UTC)  LAST SEEN (UTC)   GOOGLE SUGGESTS
us-central1-a   n2-standard-8  6       2026-11-03 08:15  2026-11-08 14:31  us-central1-c, us-central1-f, us-central1-b
europe-west4-b  a2-highgpu-1g  2       2026-11-06 22:15  2026-11-07 22:40  -
us-central1-f   n2-standard-8  1       2026-11-06 16:20  2026-11-06 16:20  us-central1-c
```

`FILE` is the output of `gcloud logging read --format=json` (a JSON array of log entries) or one JSON entry per line; `-` or no argument reads standard input. `--fail-on-stockout` exits with status 1 if any stockout is found, for cron or CI.

- **What counts as a stockout.** Any entry containing `ZONE_RESOURCE_POOL_EXHAUSTED` (including `ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS`) or the message "does not have enough resources available to fulfill the request". Other errors, such as `QUOTA_EXCEEDED`, are ignored.
- **Zone and machine type** come from the error's structured details (`zone`, `vmType`) when present; otherwise from the entry's resource labels, resource paths such as `zones/us-central1-a` and `machineTypes/n2-standard-8`, or the error message. If the entry names neither, the value is `unknown`.
- **Google suggests** is the `zonesAvailable` list in the error's structured details, most frequently suggested zone first. A `-` means the errors carried no suggestions.

### `advice`: read saved capacity advice

```
gcp-stockout-guard advice FILE [FILE ...] [--format text|json]
```

```bash
gcp-stockout-guard advice examples/advice_capacity_us-central1.json examples/advice_calendar_europe-west4.json
```

prints the two advice tables shown at the end of the quick start output.

Each file holds one saved response, or a JSON list of responses, from either method. The kind is detected from its shape:

| Method | Fields read from the response |
| --- | --- |
| `advice.capacity` | `recommendations[].scores.obtainability`, `recommendations[].scores.estimatedUptime` (a duration such as `"21600s"`), and `recommendations[].shards[]` with `zone`, `machineType`, `instanceCount`, `provisioningModel` |
| `advice.calendarMode` | `recommendations[].recommendationsPerSpec.<your spec key>` with `location`, `startTime`, `endTime`, `recommendationType`, and `otherLocations.<zone>.status` / `.details` |

Scores in an `advice.capacity` response belong to a whole recommendation, so every zone (shard) in that recommendation is shown with the same score. To compare zones, ask about one zone per request and save each response. Unknown fields are ignored and `status` values are printed as they arrive, not interpreted.

### `plan`: ranked fallback zones

```
gcp-stockout-guard plan --logs FILE [--advice FILE ...] [--machine-type TYPE] [--count N] [--project ID] [--format text|json]
```

For each zone and machine type that stocked out, the plan lists the other zones there is evidence about, best first.

**Score.** For a machine type with *E* stockout errors in the logs, each zone gets

```
score = (errors that suggested this zone) / E
      + Spot obtainability for this zone and machine type (0 if no advice was given)
      - (stockout errors in this zone) / E
```

Zones with a score of zero or less are left out, ties go to the zone name, and when several advice files mention the same zone the lowest obtainability is used. The arithmetic is deliberately simple so you can check it: in the example, `us-central1-f` scores 3/7 + 0.40 - 1/7 = 0.69.

**Risk** is a label from the error count alone: HIGH from 5 errors, MEDIUM from 2, LOW for 1.

**Reservation step.** With `--count N`, each item with a fallback gets a `gcloud compute reservations create` command for the best zone, marked `DRY RUN, not executed`. The tool only prints it. A reservation is billed whether or not you use it, so read the command, check the price and run it yourself if you want it. JSON output always carries `"dry_run": true`.

Calendar-mode advice is listed under the plan but does not affect the ranking: the response names your spec key, not a machine type, so it cannot be matched to a log entry reliably.

### `reservation-gaps`: is what you run covered by reservations?

```
gcp-stockout-guard reservation-gaps --instances FILE --reservations FILE [--groups FILE --templates FILE] [--autoscalers FILE] [--format text|json] [--fail-on-gap]
```

Save your inventory with `gcloud` (read-only list calls) and compare it:

```bash
gcloud compute instances list --format=json > instances.json
gcloud compute reservations list --format=json > reservations.json
gcloud compute instance-groups managed list --format=json > groups.json
gcloud compute instance-templates list --format=json > templates.json
gcloud compute autoscalers list --format=json > autoscalers.json
gcp-stockout-guard reservation-gaps --instances instances.json --reservations reservations.json \
  --groups groups.json --templates templates.json --autoscalers autoscalers.json
```

With the invented files in [`examples/inventory`](examples/inventory):

```
3 of 4 zone and machine type pair(s) need more reserved VMs (14 VM(s) in total)

ZONE            MACHINE TYPE   RUNNING  GROUP MAX  NEEDED  RESERVED  IN USE  GAP
us-central1-a   n2-standard-8  7        12         16      10        7       short 6
us-central1-b   n2-standard-8  1        4          4       0         0       short 4
us-central1-c   n2-standard-8  1        4          4       0         0       short 4
europe-west4-a  a2-highgpu-1g  2        0          2       4         2       spare 2

Not counted:
  group batch: template batch-old not found in --templates
```

For each zone and machine type:

- **RUNNING** counts on-demand VMs in `PROVISIONING`, `STAGING`, `RUNNING` or `REPAIRING` state. Spot and preemptible VMs are skipped, because they cannot use reservations.
- **GROUP MAX** is what the managed instance groups in `--groups` may scale to in that zone: the autoscaler's `maxNumReplicas` (from the group's `autoscaler` field or a matching entry in `--autoscalers`), or the group's `targetSize` when it has no autoscaler or the autoscaler is `OFF`. A regional group's maximum is split evenly across its zones, rounded up. Each group's machine type comes from its instance template, so `--groups` needs `--templates`; a group whose template is missing is listed under "Not counted", and groups built from Spot templates are skipped.
- **NEEDED** is the larger of RUNNING and (VMs not created by a listed group + GROUP MAX). A VM belongs to a group when its `created-by` metadata names that group.
- **RESERVED** and **IN USE** add up `specificReservation.count` and `inUseCount` over reservations with status `READY`. Reservations still being created or deleted are ignored.
- **GAP** is `short N` when NEEDED exceeds RESERVED, `spare N` when reservations exceed NEEDED, otherwise `ok`.

`--fail-on-gap` exits with status 1 when any pair is short, for cron or CI. The command reads files only; it does not create reservations or print a command to do so. Not handled yet: reservations shared from other projects, `specificReservationRequired` (VMs that do not target such a reservation by name will not actually use it), GPUs or local SSDs attached outside the machine type, and regional groups whose instances are spread unevenly.

### `unused-reservations`: which reservations are you paying for but not using?

```
gcp-stockout-guard unused-reservations [FILE] [--min-unused N] [--format text|json] [--fail-on-finding]
```

```bash
gcloud compute reservations list --format=json > reservations.json
gcp-stockout-guard unused-reservations reservations.json
```

With the invented file [`examples/reservation_health.json`](examples/reservation_health.json):

```
4 of 6 reservation(s) need a look (9 reserved VM(s) not in use)

NAME       ZONE            MACHINE TYPE   RESERVED  IN USE  UNUSED  ISSUE
idle-n2    us-central1-b   n2-standard-8  6         0       6       UNUSED
core-n2    us-central1-a   n2-standard-8  10        7       3       PARTLY UNUSED
gpu-train  europe-west4-a  a2-highgpu-1g  4         4       0       DEGRADED
old-batch  us-central1-c   n2-standard-4  3         3       0       INVALID
```

- **UNUSED / PARTLY UNUSED**: `specificReservation.count` minus `inUseCount` is at least `--min-unused` (default 1). Reservations are billed whether or not VMs use them.
- **DEGRADED**: `healthInfo.healthStatus` is `DEGRADED`. **INVALID**: the reservation `status` is `INVALID`.
- Reservations that are `CREATING`, `UPDATING` or `DELETING` are skipped, because their counts are still changing.
- Reads a file (or standard input) only. It never deletes or changes a reservation. `--fail-on-finding` exits with status 1 when anything is flagged. Reservations shared from other projects are not specially handled, and the `healthInfo` field follows Google's reference but has not been checked against a live project.

### `reserve-plan`: dry-run reservation commands from a policy

```
gcp-stockout-guard reserve-plan --policy FILE --reservations FILE [--format text|json]
```

```bash
gcloud compute reservations list --format=json > reservations.json
gcp-stockout-guard reserve-plan --policy examples/reservation_policy.json --reservations reservations.json
```

The policy is a JSON file (not YAML: the tool has no dependencies). See [`examples/reservation_policy.json`](examples/reservation_policy.json), whose prices are invented placeholders:

```json
{
  "project": "example-project",
  "max_monthly_spend_usd": 2000,
  "price_per_vm_hour_usd": {"n2-standard-8": 0.39},
  "targets": [{"zone": "us-central1-a", "machine_type": "n2-standard-8", "vm_count": 16}]
}
```

With the invented files in `examples/`:

```
Reservation plan: 1 of 4 target(s) need a new reservation
DRY RUN, nothing was created. Review each command, then run it yourself.

+ n2-standard-8 in us-central1-a: want 16, reserved 10, add 6, about $1,708.20/month
    gcloud compute reservations create stockout-guard-n2-standard-8-us-central1-a --zone=us-central1-a --machine-type=n2-standard-8 --vm-count=6 --project=example-project
- n2-standard-8 in us-central1-b: want 4, reserved 0: skipped, would take the estimate to $2,847.00/month, over the $2,000.00 limit
- a2-highgpu-1g in europe-west4-a: want 4, reserved 4: skipped, already covered
- n2-standard-8 in us-central1-c: want 4, reserved 0: skipped, would take the estimate to $2,847.00/month, over the $2,000.00 limit

Estimated added cost: $1,708.20/month (limit $2,000.00), from your policy prices.
```

- `vm_count` is the total you want reserved; READY reservations in that zone and machine type count towards it, and only the difference is printed.
- Costs are `price * 730 hours * VMs`, using only the prices you put in the policy. Targets are handled in order; a target that would push the running estimate over `max_monthly_spend_usd` is skipped whole, and with a limit set a target with no price is skipped too.
- If a reservation named `stockout-guard-TYPE-ZONE` already exists, the new name gets a `-2`, `-3` suffix. Unknown policy keys are rejected.
- Dry run only: it reads two files and prints commands. It never calls Google Cloud. A policy can also ask for [calendar-mode future reservation requests](#calendar-mode-future-reservation-requests).

### `reserve-apply`: create the reservations a policy asks for

```
gcp-stockout-guard reserve-apply --policy FILE --reservations FILE [--project ID] [--execute] [--format text|json]
```

**This is the only command that can spend money.** It takes the same inputs as `reserve-plan` and works out the same steps. Without `--execute` it prints the same dry-run plan and calls nothing. With `--execute` it sends one Compute Engine `reservations.insert` request per planned step (and one `futureReservations.insert` request per planned [calendar-mode step](#calendar-mode-future-reservation-requests)), and reservations are billed from the moment they exist until you delete them.

```bash
gcloud compute reservations list --format=json > reservations.json
gcp-stockout-guard reserve-apply --policy policy.json --reservations reservations.json            # dry run
gcp-stockout-guard reserve-apply --policy policy.json --reservations reservations.json --execute  # buys
```

Output of `--execute` with the invented files in `examples/`, run against a fake API that accepts every request (the operation name is made up):

```
Reservations: 1 of 1 create request(s) accepted
EXECUTED, these reservations are billed until you delete them.

+ stockout-guard-n2-standard-8-us-central1-a in us-central1-a: 6 x n2-standard-8: requested, about $1,708.20/month, operation operation-1765400000000-example
- n2-standard-8 in us-central1-b: skipped, would take the estimate to $2,847.00/month, over the $2,000.00 limit
- a2-highgpu-1g in europe-west4-a: skipped, already covered
- n2-standard-8 in us-central1-c: skipped, would take the estimate to $2,847.00/month, over the $2,000.00 limit

Estimated added cost: $1,708.20/month (limit $2,000.00), from your policy prices.
A request Google accepted can still fail later (for example on a stockout); check with `gcloud compute reservations list`.
```

- `--execute` is refused (exit 2, nothing sent) unless the policy sets `max_monthly_spend_usd`. With a limit set, a target with no price in the policy is skipped, so every request sent has a known estimate and the total stays within the limit. The estimate uses your policy prices, not Google's bill.
- The project comes from `--project`, or `project` in the policy; with neither, `--execute` is refused.
- Requests go out one at a time in policy order. The first failed request stops the run: later steps are reported as `not attempted` and the exit status is 1.
- "Requested" means Google accepted the request and started an operation. The tool does not wait for the operation, so confirm the result yourself.
- Existing reservations are read from the file you pass, not live, so save a fresh list first. Reservation names are fixed (`stockout-guard-TYPE-ZONE`), so re-running with a stale file is rejected by Google as a duplicate name rather than bought twice.
- On-demand reservations are plain (zone, machine type, VM count): no GPUs, local SSDs, sharing or commitments. It never deletes or shrinks a reservation.
- **Not verified against a live project.** The request follows Google's public REST reference and is tested with a fake transport only. Authentication is the same as for the [live fetches](#live-read-only-fetches); the caller needs `compute.reservations.create`.

### Calendar-mode future reservation requests

GPU, TPU and H4D capacity is booked ahead for a fixed window with a calendar-mode future reservation request. Add `calendar_targets` to the same policy file and both `reserve-plan` and `reserve-apply` handle them. See [`examples/calendar_policy.json`](examples/calendar_policy.json) (invented prices):

```json
{
  "project": "example-project",
  "max_monthly_spend_usd": 3000,
  "price_per_vm_hour_usd": {"a2-highgpu-1g": 3.67},
  "calendar_targets": [
    {"zone": "europe-west4-a", "machine_type": "a2-highgpu-1g", "vm_count": 4,
     "start": "2027-03-01", "end": "2027-03-08"}
  ]
}
```

```bash
gcp-stockout-guard reserve-plan --policy examples/calendar_policy.json --reservations examples/inventory/reservations.json
```

```
Calendar-mode plan: 1 of 2 future reservation request(s) planned
DRY RUN, nothing was requested. Review each command, then run it yourself.

+ 4 x a2-highgpu-1g in europe-west4-a, 2027-03-01 00:00 to 2027-03-08 00:00 UTC (7 days), about $2,466.24 for the window
    gcloud compute future-reservations create stockout-guard-cal-a2-highgpu-1g-europe-west4-a-20270301 --zone=europe-west4-a --machine-type=a2-highgpu-1g --total-count=4 --start-time=2027-03-01T00:00:00Z --end-time=2027-03-08T00:00:00Z --reservation-mode=CALENDAR --deployment-type=DENSE --planning-status=SUBMITTED --require-specific-reservation --auto-delete-auto-created-reservations --project=example-project
- 8 x a2-highgpu-1g in europe-west4-b, 2027-04-05 09:00 to 2027-04-19 09:00 UTC (14 days): skipped, would take the estimate to $12,331.20/month, over the $3,000.00 limit

A calendar-mode request is a commitment for the whole window once Google approves it; read Google's terms before submitting. Approval is not guaranteed.
```

`reserve-apply --execute` with the same policy sends one `futureReservations.insert` request per planned step (`reservationMode: CALENDAR`, `planningStatus: SUBMITTED`). Output against a fake API that accepts every request (the operation name is made up):

```
Calendar-mode requests: 1 of 1 future reservation request(s) accepted
EXECUTED, an approved request is billed for its whole window.

+ stockout-guard-cal-a2-highgpu-1g-europe-west4-a-20270301 in europe-west4-a: 4 x a2-highgpu-1g, 2027-03-01 00:00 to 2027-03-08 00:00 UTC (7 days): submitted, about $2,466.24 for the window, operation operation-1781300000000-example
- 8 x a2-highgpu-1g in europe-west4-b: skipped, would take the estimate to $12,331.20/month, over the $3,000.00 limit

Submitted means Google accepted the request for review, not that capacity was granted; check with `gcloud compute future-reservations list`.
```

- `start` and `end` are dates or times, UTC unless you give an offset. The window must be 1 to 90 days; anything else is rejected when the policy is read. `vm_count` is the number requested for that window: unlike on-demand targets, existing reservations and existing future reservation requests are **not** subtracted.
- **Spend limit.** The limit is monthly and a calendar request is billed for its whole window, so each request is counted at the most it can cost in one month: `price * VMs * min(window hours, 730)`. The running total starts from the policy's planned on-demand steps, and requests are added in order whether or not their windows overlap, which errs on the side of skipping. A request is planned whole or skipped; with a limit set, a machine type with no price is skipped. The "for the window" figure is the full estimate from your policy prices.
- A policy may have `targets`, `calendar_targets` or both. On-demand reservations are sent first; a failed request of either kind stops everything after it (`not attempted`, exit status 1). The same `--execute` guards apply: no `max_monthly_spend_usd` or no project, nothing is sent.
- Request names are `stockout-guard-cal-TYPE-ZONE-YYYYMMDD` (start date), so sending the same policy twice should be rejected by Google as a duplicate name.
- Every request is `DENSE`, requires a specific reservation and auto-deletes the reservation it creates at the end of the window. Sharing, TPU `aggregateResources`, local SSDs and extra GPUs are not supported. Use [`fetch-calendar`](#live-read-only-fetches) first to see which zone and window Google recommends; the tool does not chain the two for you.
- **Not verified against a live project.** The request body and the printed `gcloud` flags follow Google's public reference for calendar-mode future reservations and are tested with a fake transport only. The caller needs `compute.futureReservations.create`. If Google rejects a request this tool built, please open an issue.

### `alert`: threshold alerts, printed or posted to a webhook

```
gcp-stockout-guard alert --logs FILE [--advice FILE ...] [--min-errors N] [--min-obtainability SCORE] [--webhook URL] [--format text|json]
```

```bash
gcp-stockout-guard alert --logs examples/stockout_logs.json \
  --advice examples/advice_capacity_us-central1.json --min-errors 2 --min-obtainability 0.5
```

```
gcp-stockout-guard: 3 capacity alert(s)
- n2-standard-8 in us-central1-f: Spot obtainability 0.40, below 0.50
- a2-highgpu-1g in europe-west4-b: 2 stockout error(s), last seen 2026-11-07 22:40 UTC
- n2-standard-8 in us-central1-a: 6 stockout error(s), last seen 2026-11-08 14:31 UTC
```

- An alert is raised for each zone and machine type with at least `--min-errors` stockout errors (default 1), and, if you give `--min-obtainability`, for each Spot obtainability score below it. Without that flag, saved advice is not checked.
- The message is always printed. If a webhook is set, the same message is also posted there, **only when there is something to report**.
- Set the webhook with the `STOCKOUT_GUARD_WEBHOOK` environment variable (better, because webhook URLs are secrets and `--webhook` shows up in shell history and process lists) or `--webhook`. It must be an `https://` URL.
- The posted body is JSON: `{"text": "<the message>", "findings": [{"kind", "zone", "machine_type", "detail"}, ...]}`. The `text` field is what Slack incoming webhooks expect; the posting code is tested with a fake sender and has not been run against a live Slack or other service.
- Run it from cron or CI after `fetch-logs`: `gcp-stockout-guard fetch-logs --project my-project --days 1 > logs.json && gcp-stockout-guard alert --logs logs.json`. For a one-command version see `watch` below.

### `watch`: one scheduled run (read logs, then alert)

```
gcp-stockout-guard watch --project PROJECT [--days D] [--min-errors N] [--webhook URL] [--fail-on-alert] [--format text|json]
```

```bash
export STOCKOUT_GUARD_WEBHOOK=https://hooks.example.com/your-webhook
gcp-stockout-guard watch --project my-project --days 1 --min-errors 3
```

- Reads the last `--days` days (default 1) of stockout errors from Cloud Logging (read-only, same call as `fetch-logs`), then prints and posts alerts exactly as `alert` does. The webhook is only posted to when there is something to report.
- It is one stateless run that exits, so you schedule it yourself. A cron line is in [`examples/crontab.example`](examples/crontab.example). With `--fail-on-alert` the exit status is 1 when any alert is raised, 0 otherwise, 2 on errors.
- It does not check Spot obtainability (use `alert` with saved advice for that) and does not remember earlier runs, so a zone that keeps failing alerts on every run.
- A [`Dockerfile`](Dockerfile) is included for a Cloud Run job. It builds and runs `gcp-stockout-guard` here; it has not been deployed to Cloud Run, and you must grant the job's service account log read access (`roles/logging.viewer`) and pass the webhook through a secret-backed environment variable.

```bash
docker build -t gcp-stockout-guard .
docker run --rm gcp-stockout-guard watch --help
```

### `capacity-request`: print an `advice.capacity` request body

```
gcp-stockout-guard capacity-request --machine-type TYPE [--machine-type TYPE ...] --count N [--zone ZONE ...] [--target-shape ANY|ANY_SINGLE_ZONE|BALANCED]
```

```bash
gcp-stockout-guard capacity-request --machine-type n2-standard-8 --count 20 --zone us-central1-c --target-shape ANY_SINGLE_ZONE
```

```json
{
  "instanceProperties": {
    "scheduling": {
      "provisioningModel": "SPOT"
    }
  },
  "instanceFlexibilityPolicy": {
    "instanceSelections": {
      "selection-1": {
        "machineTypes": [
          "n2-standard-8"
        ]
      }
    }
  },
  "size": 20,
  "distributionPolicy": {
    "zones": [
      {
        "zone": "zones/us-central1-c"
      }
    ],
    "targetShape": "ANY_SINGLE_ZONE"
  }
}
```

This prints the body and sends nothing. The method is `POST https://compute.googleapis.com/compute/beta/projects/PROJECT/regions/REGION/advice/capacity` and needs the `compute.advice.capacity` permission; send the body with your own authenticated client and save the response for `advice` and `plan`.

### Live, read-only fetches

```
gcp-stockout-guard fetch-logs --project ID [--days N] [--max-entries N]
gcp-stockout-guard fetch-capacity --project ID [--region REGION] --machine-type TYPE [--machine-type TYPE ...] --count N [--zone ZONE ...] [--target-shape ANY|ANY_SINGLE_ZONE|BALANCED]
gcp-stockout-guard fetch-calendar --project ID [--region REGION] --machine-type TYPE --count N --start TIME [--latest-start TIME] --duration D [--max-duration D] [--zone ZONE ...] [--exclude-zone ZONE ...] [--spec NAME]
```

All three print the raw JSON so you can pipe it on or save it:

```bash
gcp-stockout-guard fetch-logs --project my-project --days 3 > stockouts.json
gcp-stockout-guard fetch-capacity --project my-project --machine-type n2-standard-8 --count 20 --zone us-central1-c > advice-c.json
gcp-stockout-guard plan --logs stockouts.json --advice advice-c.json --count 20

# Where could 8 a2-highgpu-1g VMs run for 7 days, starting between 1 and 5 December?
gcp-stockout-guard fetch-calendar --project my-project --machine-type a2-highgpu-1g --count 8 \
  --start 2026-12-01T09:00 --latest-start 2026-12-05 --duration 7d \
  --zone europe-west4-a --zone europe-west4-b --spec gpu-training > calendar.json
gcp-stockout-guard advice calendar.json
```

| Command | Call made | Permission needed |
| --- | --- | --- |
| `fetch-logs` | `POST https://logging.googleapis.com/v2/entries:list`, newest first, following pages up to `--max-entries` (default 5000) | `logging.logEntries.list` (for example Logs Viewer) |
| `fetch-capacity` | `POST https://compute.googleapis.com/compute/beta/projects/ID/regions/REGION/advice/capacity` with the same body `capacity-request` prints | `compute.advice.capacity` |
| `fetch-calendar` | `POST https://compute.googleapis.com/compute/v1/projects/ID/regions/REGION/advice/calendarMode` with one `futureResourcesSpecs` entry | see Google's Compute Engine IAM reference; not checked against a live project |

- **Logs filter.** `fetch-logs` asks for entries containing `"ZONE_RESOURCE_POOL_EXHAUSTED"` or "does not have enough resources available to fulfill the request" with a timestamp in the last `--days` days (default 7).
- **Region.** `fetch-capacity` and `fetch-calendar` use `--region`, or work it out from `--zone` (and `--exclude-zone`) when all zones are in one region; otherwise they stop with an error.
- **Calendar-mode request.** `fetch-calendar` asks about one machine type (`specificSkuResources`, not TPU `aggregateResources`). `--start` and `--latest-start` set `startTimeNotEarlierThan` and `startTimeNotLaterThan` (dates or times, UTC unless you give an offset; the latest start defaults to `--start`). `--duration` and `--max-duration` set `minDuration` and `maxDuration` and accept `7d`, `36h`, `90m`, `3600s` or a bare number of hours; the maximum defaults to the minimum. `--zone` marks a zone `ALLOW` and `--exclude-zone` marks it `DENY` in `locationPolicy`. `--spec` names the request; the response is keyed by that name, and `advice` shows it. `deploymentType` is not sent, so Google's default (`DENSE`) applies. Bad input is rejected before anything is sent.
- **Credentials.** The access token comes from the `GOOGLE_OAUTH_ACCESS_TOKEN` environment variable if set, otherwise from `gcloud auth print-access-token`. Nothing is stored.
- **Errors.** An HTTP error is shown with Google's message (for example `HTTP 403: Permission denied`) and exit status 2.

All three calls only read: `entries:list` reads logs, and `advice.capacity` and `advice.calendarMode` return advice without reserving anything. They are tested against a fake transport, not recorded from a live project. The `advice.calendarMode` request body follows `CalendarModeAdviceRequest` in Google's Compute Engine v1 discovery document; please open an issue if a real request or response is handled wrongly.

## What Google's APIs can and cannot tell you

- **Spot VMs:** `advice.capacity` (Capacity Advisor) returns an obtainability score from 0.0 to 1.0 and an estimated uptime before preemption. It covers Spot VMs only and is in beta. Google describes the uptime as a best-effort estimate from historical data.
- **GPUs, TPUs and H4D:** `advice.calendarMode` says which zone has capacity for a future time window, so a calendar-mode future reservation request there is likely to be approved.
- **Standard on-demand VMs:** Google publishes no forward-looking availability score. Stockouts can only be detected after they start, from error logs, and reduced with reservations.

That is why the plan treats Spot obtainability as one hint among others. A high Spot score does not promise on-demand capacity in that zone.

## Limitations

- `fetch-calendar` sends one spec for one machine type per call. TPU requests (`aggregateResources`), local SSD partitions and several specs in one request are not supported; build those bodies yourself and save the response for `advice`.
- Stockout detection is after the fact. It tells you where stockouts have already happened.
- The advice files in `examples/` are **illustrative**: written by hand from the field names in Google's public REST reference, not recorded from a real project. The parser has not been run against live responses, and `advice.capacity` is a beta method whose shape may change. The log parser is likewise tested against sample entries modelled on Compute Engine audit logs. If something of yours is parsed wrongly or shows up as `unknown`, please open an issue with a redacted copy.
- The ranking only knows zones that appear in your logs or advice files. A zone nobody mentioned is not ranked, however much capacity it has.
- A suggested zone is Google's hint at the time of the error. Capacity can change before you act on it.
- The printed reservation command covers a plain on-demand reservation (zone, machine type, VM count). It does not add GPUs, local SSDs, sharing or commitments. `plan` itself prints no calendar-mode command; those come from `calendar_targets` in a `reserve-plan` policy.

## Roadmap

Unticked items are not built yet.

- [x] On-demand stockout detection from Cloud Logging: counts ZONE_RESOURCE_POOL_EXHAUSTED errors per zone and machine type, and reads the alternative zones Google suggests in the error (from exported log entries)
- [x] Spot VM check: obtainability score and estimated uptime per zone and machine type, read from saved `advice.capacity` (beta) responses
- [x] GPU, TPU and H4D check: recommended zone and time window, read from saved `advice.calendarMode` responses
- [x] Stockout report: which machine types and zones are at risk, with ranked zones to move to (`plan`)
- [x] Reservation step printed as a dry-run command only
- [x] Live, read-only calls to Cloud Logging (`fetch-logs`) and `advice.capacity` (`fetch-capacity`), so logs and Spot advice no longer have to be exported by hand
- [x] Live, read-only call to `advice.calendarMode` (`fetch-calendar`) for one machine type and time window
- [x] Reservation plan: compares running VMs and autoscaler maximums with existing reservations and lists the gaps (`reservation-gaps`, from saved `gcloud` list output)
- [x] Reservation policy with a spend limit: JSON policy turned into dry-run on-demand reservation commands (`reserve-plan`)
- [x] Reservation automation, on-demand: `reserve-apply --execute` creates the reservations in a policy, real purchases behind an explicit flag and the spend limit (tested with a fake API only)
- [x] Reservation automation, calendar mode: `calendar_targets` in the policy become calendar-mode future reservation requests, dry-run in `reserve-plan` and submitted by `reserve-apply --execute` behind the same flag and spend limit (tested with a fake API only)
- [x] Flags unused and DEGRADED reservations so you stop paying for capacity you cannot use (`unused-reservations`, from saved `gcloud` list output)
- [x] Slack or webhook alerts when stockout errors or Spot scores cross your thresholds (`alert`)
- [x] Scheduled run as a Cloud Run job or cron: `watch` command, `Dockerfile` and a cron example (the container is built and runs locally; not deployed to Cloud Run)

`reserve-apply --execute` is the only thing in the current release that can create or buy a cloud resource. Nothing can change or delete one.

## Development

```bash
git clone https://github.com/narayana006/gcp-stockout-guard
cd gcp-stockout-guard
python -m venv .venv && source .venv/bin/activate
pip install -e . pytest ruff
ruff check .
pytest
```

Tests use fixture files and a fake HTTP transport; they need no credentials and no network.

## Contributing

Issues and pull requests are welcome. Real-world stockout log entries and advice responses (with project names and instance names redacted) are especially useful, because they make the parsers more robust.

## Author

Built and maintained by [Narayana Vemburaj](https://github.com/narayana006).

## License

[MIT](LICENSE)
