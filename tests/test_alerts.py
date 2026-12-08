import io
import json
from pathlib import Path

import pytest

from gcp_stockout_guard import alerts, cli
from gcp_stockout_guard.advice import SpotAdvice
from gcp_stockout_guard.alerts import WebhookError, build_findings, build_payload
from gcp_stockout_guard.stockouts import find_stockouts, load_entries, summarize

EXAMPLES = Path(__file__).parent.parent / "examples"
LOGS = str(EXAMPLES / "stockout_logs.json")
ADVICE = str(EXAMPLES / "advice_capacity_us-central1.json")


def groups():
    text = (EXAMPLES / "stockout_logs.json").read_text(encoding="utf-8")
    return summarize(find_stockouts(load_entries(text)))


def spot(zone, score):
    return SpotAdvice(zone, "n2-standard-8", 20, score, 3600.0)


def run(argv, sender=None, env=None, monkeypatch=None):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, stdin=io.StringIO(), stdout=out, stderr=err, sender=sender)
    return code, out.getvalue(), err.getvalue()


def test_min_errors_filters_groups():
    assert len(build_findings(groups(), [], min_errors=1)) == 3
    found = build_findings(groups(), [], min_errors=5)
    assert [(f.zone, f.machine_type) for f in found] == [("us-central1-a", "n2-standard-8")]
    assert "6 stockout error(s)" in found[0].detail


def test_low_obtainability_only_below_threshold_and_once_per_zone():
    advice = [spot("us-central1-b", 0.7), spot("us-central1-f", 0.4), spot("us-central1-f", 0.4)]
    found = build_findings([], advice, min_obtainability=0.5)
    assert [f.zone for f in found] == ["us-central1-f"]
    assert found[0].kind == "low-obtainability"
    assert build_findings([], advice) == []  # no threshold, no score alerts


def test_threshold_validation():
    with pytest.raises(ValueError):
        build_findings([], [], min_errors=0)
    with pytest.raises(ValueError):
        build_findings([], [], min_obtainability=1.5)


def test_message_and_payload():
    findings = build_findings(groups(), [], min_errors=5)
    payload = build_payload(findings)
    assert payload["text"].startswith("gcp-stockout-guard: 1 capacity alert(s)")
    assert payload["findings"][0]["zone"] == "us-central1-a"
    assert "No alerts" in build_payload([])["text"]


def test_webhook_must_be_https():
    assert alerts.check_webhook_url("https://hooks.example.com/x")
    for bad in ("http://hooks.example.com/x", "hooks.example.com", "file:///etc/passwd"):
        with pytest.raises(WebhookError):
            alerts.check_webhook_url(bad)


def test_cli_prints_without_posting_when_no_webhook(monkeypatch):
    monkeypatch.delenv(cli.WEBHOOK_ENV, raising=False)
    sent = []
    code, out, err = run(["alert", "--logs", LOGS, "--min-errors", "5"],
                         sender=lambda u, p: sent.append((u, p)))
    assert code == 0 and sent == []
    assert "1 capacity alert(s)" in out and "Posted" not in err


def test_cli_posts_when_findings_exist(monkeypatch):
    monkeypatch.delenv(cli.WEBHOOK_ENV, raising=False)
    sent = []
    code, out, err = run(
        ["alert", "--logs", LOGS, "--advice", ADVICE, "--min-obtainability", "0.5",
         "--webhook", "https://hooks.example.com/abc", "--format", "json"],
        sender=lambda u, p: sent.append((u, p)),
    )
    assert code == 0
    assert sent[0][0] == "https://hooks.example.com/abc"
    assert json.loads(out) == sent[0][1]
    kinds = {f["kind"] for f in sent[0][1]["findings"]}
    assert kinds == {"stockout", "low-obtainability"}
    assert "Posted" in err


def test_cli_webhook_from_environment_and_quiet_when_nothing_found(monkeypatch):
    monkeypatch.setenv(cli.WEBHOOK_ENV, "https://hooks.example.com/env")
    sent = []
    code, out, _ = run(["alert", "--logs", LOGS, "--min-errors", "99"],
                       sender=lambda u, p: sent.append(u))
    assert code == 0 and sent == [] and "No alerts" in out
    run(["alert", "--logs", LOGS], sender=lambda u, p: sent.append(u))
    assert sent == ["https://hooks.example.com/env"]


def test_cli_rejects_http_webhook_and_reports_post_failure(monkeypatch):
    monkeypatch.delenv(cli.WEBHOOK_ENV, raising=False)
    code, _, err = run(["alert", "--logs", LOGS, "--webhook", "http://x.example.com/h"])
    assert code == 2 and "https" in err

    def broken(url, payload):
        raise WebhookError("webhook returned HTTP 500")

    code, _, err = run(["alert", "--logs", LOGS, "--webhook", "https://x.example.com/h"],
                       sender=broken)
    assert code == 2 and "HTTP 500" in err
