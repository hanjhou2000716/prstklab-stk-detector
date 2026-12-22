"""Exercise the workflow-facing CLIs with a fixed clock and offline transports."""

import json
import sys
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from src import scheduled_brief, scheduled_delivery
from src.schedule_contract import scheduled_anchor_key


def _freeze(monkeypatch, at):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz)

    monkeypatch.setattr(scheduled_brief, "datetime", FixedDateTime)


def _dispatch_args(slot, dispatch):
    return [
        "--slot", slot, "--trigger-kind", "repository_dispatch",
        "--schedule-contract-version", "4",
        "--time-zone", "Asia/Taipei",
        "--dispatch-unix", str(int(dispatch.timestamp())), "--dispatch-trace-id", "offline-trigger",
    ]


@pytest.mark.parametrize(("at", "should_run", "reason"), [
    ("2026-11-26T13:00:40+00:00", "false", "market_closed"),
    ("2026-11-27T12:29:39+00:00", "true", "invalid_schedule_context:future_scheduled_for_at"),
    ("2026-11-27T12:59:39+00:00", "true", "dispatch_anchor_on_time"),
    ("2026-11-27T13:00:15+00:00", "true", "dispatch_anchor_on_time"),
])
def test_sender_window_cli_distinguishes_closed_early_and_open_market(monkeypatch, capsys, at, should_run, reason):
    now = datetime.fromisoformat(at)
    _freeze(monkeypatch, now)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setattr(sys, "argv", ["scheduled_brief", "--print-window", *_dispatch_args("us_premarket", now)])
    monkeypatch.setattr(scheduled_brief, "get_settings", lambda: pytest.fail("window inspection must stay read-only"))
    scheduled_brief.main()
    output = dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines() if "=" in line)
    assert output["should_run"] == should_run
    assert output["notification_reason"] == reason
    if reason == "market_closed":
        assert output["slot"] == "skip"
    elif reason.startswith("invalid"):
        assert output["contract_status"] == "invalid"
        assert output["delivery_intent"] == "publish_only"
    else:
        assert output["delivery_intent"] == "notify_candidate"
        assert output["key"] == scheduled_anchor_key("us_premarket", "2026-11-27")


def test_expired_weekend_dispatch_never_loads_the_sender(monkeypatch, tmp_path):
    dispatch = datetime.fromisoformat("2026-11-29T06:00:15+08:00")
    _freeze(monkeypatch, datetime.fromisoformat("2026-11-29T06:31:00+08:00"))
    output = tmp_path / "output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", ["scheduled_brief", *_dispatch_args("morning", dispatch)])
    monkeypatch.setattr(scheduled_brief, "get_settings", lambda: pytest.fail("expired slot reached the sender"))
    scheduled_brief.main()
    assert "sent=false" in output.read_text(encoding="utf-8")
    assert "notification_reason=late_dispatch_publish_only" in output.read_text(encoding="utf-8")


@pytest.mark.parametrize(("scenario", "reason"), [
    ("published", "sent"),
    ("partial", "sent_partial"),
    ("unknown", "delivery_unknown"),
    ("failed", "all_recipients_failed"),
    ("release_missing", "ledger_source_url_invalid"),
    ("ledger_unavailable", "ledger_unavailable"),
    ("budget_block", "already_delivered"),
    ("publish_failed", "snapshot_publish_skipped"),
    ("merge_failed", "snapshot_metadata_merge_skipped"),
])
def test_direct_sender_requires_published_lineage_and_reports_receipt_outcome(monkeypatch, tmp_path, scenario, reason):
    now = datetime.fromisoformat("2026-11-29T06:00:15+08:00")
    _freeze(monkeypatch, now)
    output = tmp_path / "output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.delenv("RELEASE_ID", raising=False)
    monkeypatch.setattr(sys, "argv", ["scheduled_brief", *_dispatch_args("morning", now)])
    monkeypatch.setattr(scheduled_brief, "get_settings", lambda: SimpleNamespace(
        telegram_ready=True, telegram_chat_ids=("fixture-a", "fixture-b"),
        telegram_bot_token="fake", dashboard_url="https://example.test/",
    ))
    snapshot = {"release_id": "" if scenario == "release_missing" else "release-fixture"}
    monkeypatch.setattr(scheduled_brief, "build_market_snapshot", lambda: snapshot)
    monkeypatch.setattr(scheduled_brief, "build_briefing_snapshot", lambda *_: {"public_short_message": "台股晨報"})
    monkeypatch.setattr(scheduled_brief, "write_snapshot", lambda _: scenario != "publish_failed")
    monkeypatch.setattr(scheduled_brief, "merge_published_metadata", lambda *_, **__: scenario != "merge_failed")
    event = {"notification_id": "fake-notice"}
    monkeypatch.setattr(scheduled_brief, "_pick_event", lambda *_: event)
    monkeypatch.setattr(scheduled_brief, "briefing_correlation", lambda *_: {
        "trace_id": "trace-fixture", "observation_id": "observation-fixture", "snapshot_id": "snapshot-fixture",
    })
    operations = []

    class Ledger:
        def delivery_history(self):
            return []

        def preflight_delivery(self, item):
            assert item["source_url"].startswith("https://example.test/")
            operations.append("preflight")
            return {"ok": scenario != "ledger_unavailable", "reason": "ledger_unavailable"}

        def observe(self, item):
            assert item["notification_id"] == "fake-notice"
            operations.append("observe")

        def mark_reminded(self, item):
            assert item["trace_id"] == "trace-fixture"
            operations.append("reminded")

        def save(self):
            operations.append("save")

    monkeypatch.setattr(scheduled_brief, "EventLedger", Ledger)
    monkeypatch.setattr(scheduled_brief, "decide_alert_budget", lambda *_: {
        "allowed": scenario != "budget_block", "reason": "already_delivered" if scenario == "budget_block" else "ok",
    })

    def send(**kwargs):
        operations.append("telegram")
        assert kwargs["text"] == "台股晨報"
        assert kwargs["notification_key"] == scheduled_anchor_key("morning", "2026-11-29")
        assert kwargs["delivery_deadline"] == datetime(2026, 11, 28, 22, 30, tzinfo=UTC)
        assert "release-fixture" in kwargs["target_url"]
        count = {"published": 2, "partial": 1, "unknown": 0, "failed": 0}[scenario]
        return [
            SimpleNamespace(chat_id=chat_id, delivered=i < count, error="delivery_unknown" if scenario == "unknown" else "")
            for i, chat_id in enumerate(kwargs["chat_ids"])
        ]

    monkeypatch.setattr(scheduled_brief, "send_briefs", send)
    scheduled_brief.main()
    fields = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert fields["reason"] == reason
    assert fields["sent"] == ("true" if scenario == "published" else "false")
    if scenario in {"published", "partial", "unknown", "failed"}:
        assert operations[:4] == ["preflight", "observe", "save", "telegram"]
        assert fields["no_resend"] == ("false" if scenario == "failed" else "true")
        assert ("reminded" in operations) is (scenario in {"published", "partial"})
    else:
        assert "telegram" not in operations


def test_workflow_cli_keeps_preparation_and_sending_separate(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(scheduled_delivery, "prepare", lambda *args, **kwargs: calls.append(("prepare", args, kwargs)))
    monkeypatch.setattr(scheduled_delivery, "send", lambda *args, **kwargs: calls.append(("send", args, kwargs)))
    context = {"scheduled_slot": "post_close", "slot_date": "2026-11-27"}
    overrides = tmp_path / "closes.json"
    overrides.write_text(json.dumps({"cash_quote": {"quote_date": "2026-11-27"}}), encoding="utf-8")
    argv = ["scheduled_delivery", "--slot", "post_close"]
    monkeypatch.setattr(sys, "argv", [*argv, "--prepare-only", "--slot-context", json.dumps(context),
                                    "--notification-requested", "false", "--official-close-overrides", str(overrides)])
    assert scheduled_delivery.main() == 0
    assert calls[0][0] == "prepare"
    assert calls[0][2] == {
        "slot_context": context,
        "notification_requested": False,
        "official_close_overrides": {"cash_quote": {"quote_date": "2026-11-27"}},
    }
    monkeypatch.setattr(sys, "argv", [*argv, "--send-only", "--slot-key", "taiwan:2026-11-27:post_close",
                                    "--deployment-identity-verified", "--public-url", "https://example.test/"])
    assert scheduled_delivery.main() == 0
    assert calls[1][0] == "send"
    assert calls[1][1][-1] == "https://example.test/"
    assert calls[1][2]["slot_key"] == "taiwan:2026-11-27:post_close"
    assert calls[1][2]["deployment_identity_verified"] is True
    assert calls[1][2]["allow_local_snapshot_fallback"] is False
    for flags in ([], ["--prepare-only", "--send-only"], ["--prepare-only", "--slot-context", "{broken"]):
        monkeypatch.setattr(sys, "argv", [*argv, *flags])
        with pytest.raises(SystemExit) as caught:
            scheduled_delivery.main()
        assert caught.value.code == 2
    assert len(calls) == 2
