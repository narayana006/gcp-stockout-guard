"""Turn stockout counts and Spot obtainability scores into alert messages.

An alert is raised when

* a zone and machine type has at least ``min_errors`` stockout errors in the
  logs you pass in, or
* a Spot obtainability score (from saved ``advice.capacity`` responses) is
  below ``min_obtainability``.

The message can be printed or posted to a webhook. The JSON body has a ``text``
field, which Slack incoming webhooks and most chat tools accept, plus a
``findings`` list for anything that wants structured data.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from urllib.parse import urlparse

from .advice import SpotAdvice
from .stockouts import StockoutGroup

Sender = Callable[[str, dict], None]


class WebhookError(Exception):
    """The webhook URL is unusable or the post failed."""


@dataclass(frozen=True)
class Finding:
    kind: str  # "stockout" or "low-obtainability"
    zone: str
    machine_type: str
    detail: str

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "zone": self.zone,
            "machine_type": self.machine_type,
            "detail": self.detail,
        }


def build_findings(
    groups: Iterable[StockoutGroup],
    spot: Iterable[SpotAdvice],
    min_errors: int = 1,
    min_obtainability: float | None = None,
) -> list[Finding]:
    if min_errors < 1:
        raise ValueError("--min-errors must be at least 1")
    if min_obtainability is not None and not 0 <= min_obtainability <= 1:
        raise ValueError("--min-obtainability must be between 0 and 1")
    findings = []
    for group in groups:
        if group.count >= min_errors:
            last = group.last_seen.strftime("%Y-%m-%d %H:%M UTC") if group.last_seen else "unknown"
            findings.append(
                Finding(
                    "stockout",
                    group.zone,
                    group.machine_type,
                    f"{group.count} stockout error(s), last seen {last}",
                )
            )
    if min_obtainability is not None:
        seen = set()
        for item in spot:
            key = (item.zone, item.machine_type)
            if item.obtainability is None or item.obtainability >= min_obtainability or key in seen:
                continue
            seen.add(key)
            findings.append(
                Finding(
                    "low-obtainability",
                    item.zone,
                    item.machine_type,
                    f"Spot obtainability {item.obtainability:.2f}, below {min_obtainability:.2f}",
                )
            )
    return sorted(findings, key=lambda f: (f.kind, f.zone, f.machine_type))


def render_message(findings: list[Finding], title: str = "gcp-stockout-guard") -> str:
    if not findings:
        return "No alerts: nothing crossed your thresholds."
    lines = [f"{title}: {len(findings)} capacity alert(s)"]
    lines += [f"- {f.machine_type} in {f.zone}: {f.detail}" for f in findings]
    return "\n".join(lines)


def build_payload(findings: list[Finding], title: str = "gcp-stockout-guard") -> dict:
    return {
        "text": render_message(findings, title),
        "findings": [f.as_dict() for f in findings],
    }


def check_webhook_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise WebhookError("the webhook URL must start with https://")
    return url


def post_webhook(url: str, payload: dict) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30):
            return
    except urllib.error.HTTPError as exc:
        raise WebhookError(f"webhook returned HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise WebhookError(f"cannot reach the webhook: {exc.reason}") from exc
