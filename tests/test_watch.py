import io
import json
from pathlib import Path

from gcp_stockout_guard import cli
from gcp_stockout_guard.live import LiveClient, LiveError
from gcp_stockout_guard.stockouts import load_entries

EXAMPLES = Path(__file__).parent.parent / "examples"


class FakeTransport:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def __call__(self, url, body, headers):
        self.calls.append((url, body, headers))
        return self.response


def make_client(entries):
    transport = FakeTransport({"entries": entries})
    return LiveClient(transport=transport, token=lambda: "test-token"), transport


def example_entries():
    return load_entries((EXAMPLES / "stockout_logs.json").read_text(encoding="utf-8"))


def run(argv, client, sender=None, monkeypatch=None):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(
        argv, stdin=io.StringIO(), stdout=out, stderr=err, client=client, sender=sender
    )
    return code, out.getvalue(), err.getvalue()


def test_watch_prints_alerts_and_posts_to_webhook():
    client, transport = make_client(example_entries())
    posted = []
    code, out, err = run(
        ["watch", "--project", "example-project", "--min-errors", "5",
         "--webhook", "https://hooks.example.invalid/x"],
        client, sender=lambda url, payload: posted.append((url, payload)),
    )
    assert code == 0
    assert "1 capacity alert(s)" in out and "n2-standard-8 in us-central1-a" in out
    assert posted[0][0] == "https://hooks.example.invalid/x"
    assert posted[0][1]["findings"][0]["zone"] == "us-central1-a"
    assert "Posted to the webhook." in err
    url, body, _ = transport.calls[0]
    assert url.endswith("entries:list")
    assert body["resourceNames"] == ["projects/example-project"]


def test_watch_default_window_is_one_day():
    client, transport = make_client([])
    run(["watch", "--project", "p"], client)
    assert "timestamp>=" in transport.calls[0][1]["filter"]


def test_watch_quiet_run_does_not_post():
    client, _ = make_client([])
    posted = []
    code, out, err = run(
        ["watch", "--project", "p", "--webhook", "https://hooks.example.invalid/x",
         "--fail-on-alert"],
        client, sender=lambda url, payload: posted.append(payload),
    )
    assert code == 0 and posted == []
    assert "No alerts" in out and "Posted" not in err


def test_watch_fail_on_alert_sets_exit_status_1():
    client, _ = make_client(example_entries())
    code, _, _ = run(["watch", "--project", "p", "--fail-on-alert"], client)
    assert code == 1
    code, _, _ = run(["watch", "--project", "p"], client)
    assert code == 0


def test_watch_reads_webhook_from_environment(monkeypatch):
    monkeypatch.setenv("STOCKOUT_GUARD_WEBHOOK", "https://hooks.example.invalid/env")
    client, _ = make_client(example_entries())
    posted = []
    run(["watch", "--project", "p"], client, sender=lambda url, payload: posted.append(url))
    assert posted == ["https://hooks.example.invalid/env"]


def test_watch_json_format():
    client, _ = make_client(example_entries())
    code, out, _ = run(["watch", "--project", "p", "--format", "json"], client)
    assert code == 0
    assert len(json.loads(out)["findings"]) == 3


def test_watch_rejects_bad_arguments_and_http_webhook(monkeypatch):
    monkeypatch.delenv("STOCKOUT_GUARD_WEBHOOK", raising=False)
    client, _ = make_client([])
    code, _, err = run(["watch", "--project", "p", "--days", "0"], client)
    assert code == 2 and "days" in err
    code, _, err = run(["watch", "--project", "p", "--webhook", "http://x.invalid/h"], client)
    assert code == 2 and "https://" in err


def test_watch_reports_live_errors():
    def broken(url, body, headers):
        raise LiveError("cannot reach logging.googleapis.com: offline")

    code, _, err = run(
        ["watch", "--project", "p"], LiveClient(transport=broken, token=lambda: "t")
    )
    assert code == 2 and "offline" in err
