from datetime import datetime
from zoneinfo import ZoneInfo

from src.alert_budget import decide_alert_budget
from src.scheduled_brief import anchor_key, briefing_correlation, build_brief, resolve_slot, resolve_slot_context


def test_taiwan_price_brief_includes_the_current_percent_move():
    snapshot = {
        "indices": [{"ticker": "TAIEX", "change_percent": -2.1}],
        "events": {"items": [{
            "kind": "market_signal",
            "pattern": "急跌",
            "instrument": {"ticker": "TAIEX", "change_percent": -2.1},
        }]},
    }
    assert build_brief(snapshot, "intraday") == "台股盤中｜台指 -2.1%｜急跌"


def test_resolves_morning_slot_in_taiwan_time():
    now = datetime(2026, 7, 23, 6, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    assert resolve_slot("auto", now) == "morning"


def test_manual_run_honours_explicit_anchor_slot_and_records_phase():
    now = datetime(2026, 9, 6, 16, 58, tzinfo=ZoneInfo("Asia/Taipei"))
    result = resolve_slot_context("morning", now, trigger_kind="workflow_dispatch")
    assert result is not None
    assert result["requested_slot"] == "morning"
    assert result["effective_slot"] == "morning"
    assert result["effective_market_phase"] == "post_close"
    assert result["slot_date"] == "2026-09-06"
    assert result["delivery_intent"] == "notify_candidate"
    assert result["scheduled_slot"] == "morning"
    assert result["scheduled_for_at"] == "2026-09-06T06:00:00+08:00"
    assert result["resolution_reason"] == "manual_explicit_anchor_slot"


def test_manual_auto_run_uses_latest_report_name():
    now = datetime(2026, 9, 6, 16, 58, tzinfo=ZoneInfo("Asia/Taipei"))
    result = resolve_slot_context("auto", now, trigger_kind="workflow_dispatch")
    assert result is not None
    assert result["effective_slot"] == "post_close"
    assert result["scheduled_slot"] == "post_close"
    assert result["scheduled_for_at"] == "2026-09-06T14:20:00+08:00"
    assert result["resolution_reason"] == "manual_actual_market_phase"


def test_manual_run_after_us_open_is_not_labelled_premarket():
    now = datetime(2026, 9, 7, 1, 30, tzinfo=ZoneInfo("Asia/Taipei"))
    result = resolve_slot_context("auto", now, trigger_kind="workflow_dispatch")
    assert result["effective_slot"] == "morning"
    assert result["slot_date"] == "2026-09-07"
    assert result["time_zone"] == "Asia/Taipei"


def test_manual_market_phase_boundaries_are_stable():
    cases = (
        ("06:00", "morning"),
        ("08:29", "morning"),
        ("08:30", "pre_open"),
        ("08:59", "pre_open"),
        ("09:00", "intraday"),
        ("11:29", "intraday"),
        ("11:30", "midday"),
        ("12:44", "midday"),
        ("12:45", "afternoon"),
        ("13:29", "afternoon"),
        ("13:30", "post_close"),
        ("20:59", "post_close"),
        ("21:00", "us_premarket"),
    )
    for clock, expected in cases:
        hour, minute = (int(value) for value in clock.split(":"))
        result = resolve_slot_context(
            "auto", datetime(2026, 9, 8, hour, minute, tzinfo=ZoneInfo("Asia/Taipei")),
            trigger_kind="workflow_dispatch",
        )
        assert result is not None
        assert result["effective_slot"] == expected


def test_repository_dispatch_requires_scheduled_time_and_retires_old_routine_slots():
    now = datetime(2026, 9, 7, 15, 28, tzinfo=ZoneInfo("Asia/Taipei"))
    assert resolve_slot_context("post_close", now, trigger_kind="repository_dispatch") is None
    result = resolve_slot_context(
        "intraday", now,
        trigger_kind="repository_dispatch",
        scheduled_for_at="2026-09-07T10:30:00+08:00",
    )
    assert result is None


def test_us_premarket_uses_2100_taiwan_during_new_york_dst():
    summer_2100 = datetime(2026, 7, 23, 21, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    summer_2200 = datetime(2026, 7, 23, 22, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    assert resolve_slot("auto", summer_2100) == "us_premarket"
    assert resolve_slot("auto", summer_2200) is None


def test_us_premarket_uses_fixed_2100_taiwan_during_new_york_standard_time():
    winter_2100 = datetime(2026, 1, 22, 21, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    winter_2200 = datetime(2026, 1, 22, 22, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    assert resolve_slot("auto", winter_2100) == "us_premarket"
    assert resolve_slot("auto", winter_2200) is None


def test_external_dispatch_accepts_exchange_local_us_premarket_all_year():
    summer = datetime(2026, 7, 27, 21, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    winter = datetime(2026, 1, 22, 21, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    assert resolve_slot("us_premarket", summer, strict_window=True) == "us_premarket"
    assert resolve_slot("us_premarket", winter, strict_window=True) == "us_premarket"


def test_external_dispatch_rejects_an_early_declared_pre_open_slot():
    early = datetime(2026, 7, 27, 8, 5, tzinfo=ZoneInfo("Asia/Taipei"))
    assert resolve_slot("pre_open", early, strict_window=True) is None


def test_external_dispatch_accepts_the_declared_0845_pre_open_slot():
    scheduled = datetime(2026, 7, 27, 8, 45, tzinfo=ZoneInfo("Asia/Taipei"))
    assert resolve_slot("pre_open", scheduled, strict_window=True) == "pre_open"


def test_delayed_cron_run_uses_declared_slot_instead_of_runner_time():
    delayed_runner_time = datetime(2026, 7, 27, 13, 15, tzinfo=ZoneInfo("Asia/Taipei"))
    context = resolve_slot_context(
        "auto",
        delayed_runner_time,
        scheduled_cron="45 0 * * 1-5",
    )
    assert context is not None
    assert context["scheduled_slot"] == "pre_open"
    assert context["effective_slot"] == "afternoon"
    assert context["effective_market_phase"] == "afternoon"
    assert context["delivery_intent"] == "publish_only"
    assert context["resolution_reason"] == "late_schedule_publish_only"
    assert int(context["delay_seconds"]) > 30 * 60


def test_us_premarket_cron_accepts_only_fixed_2100_taipei_all_year():
    summer = datetime(2026, 7, 27, 21, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    winter = datetime(2026, 1, 22, 21, 0, tzinfo=ZoneInfo("Asia/Taipei"))
    assert resolve_slot("auto", summer, scheduled_cron="0 13 * * 1-5") == "us_premarket"
    assert resolve_slot("auto", summer, scheduled_cron="0 14 * * 1-5") is None
    assert resolve_slot("auto", winter, scheduled_cron="0 13 * * 1-5") == "us_premarket"
    assert resolve_slot("auto", winter, scheduled_cron="0 14 * * 1-5") is None


def test_delayed_us_premarket_cron_keeps_previous_taipei_slot_date():
    delayed = datetime(2026, 9, 9, 1, 30, tzinfo=ZoneInfo("Asia/Taipei"))
    context = resolve_slot_context("auto", delayed, scheduled_cron="0 13 * * 1-5")
    assert context is not None
    assert context["scheduled_slot"] == "us_premarket"
    assert context["effective_slot"] == "us_open"
    assert context["slot_date"] == "2026-09-08"
    assert context["delivery_intent"] == "publish_only"


def test_anchor_key_namespaces_market_and_date():
    assert anchor_key("post_close", "2026-09-07") == "taiwan:2026-09-07:post_close"
    assert anchor_key("us_premarket", "2026-09-07") == "us:2026-09-07:us_premarket"


def test_brief_uses_slot_label_and_market_direction():
    snapshot = {"quotes": [{"ticker": "2330", "change_percent": 1.25}]}
    assert build_brief(snapshot, "intraday") == "台股盤中｜2330📈+1.2%"


def test_taiwan_session_uses_taiex_and_does_not_promote_brent_price_signal():
    snapshot = {
        "indices": [{"ticker": "TAIEX", "change_percent": -0.8}],
        "quotes": [{"ticker": "2330", "change_percent": -1.2}],
        "events": {"items": [{
            "kind": "market_signal",
            "brief_title": "BRENT價格訊號觸發｜急跌｜高風險",
            "instrument": {"ticker": "BRENT"},
        }]},
    }

    assert build_brief(snapshot, "midday") == "台股午盤｜TAIEX🟰-0.8%"


def test_taiwan_session_keeps_verified_international_major_event_when_taiwan_has_no_signal():
    snapshot = {
        "indices": [{"ticker": "TAIEX", "change_percent": 0.2}],
        "events": {"items": [{
            "kind": "major_event",
            "brief_title": "Fed／貨幣政策｜重要事件｜觀察",
        }]},
    }

    assert build_brief(snapshot, "intraday") == "台股盤中｜Fed／貨幣政策｜重要事件｜觀察"


def test_brief_handles_missing_data_neutrally():
    assert build_brief({"quotes": []}, "morning") == "晨報｜市場資料暫時無法取得"


def test_brief_preserves_market_move_when_event_label_is_too_long():
    snapshot = {
        "quotes": [{"ticker": "NVDA", "change_percent": -3.25}],
        "events": {"items": [{"short_label": "重大政策與半導體供應鏈長篇事件標籤"}]},
    }

    brief = build_brief(snapshot, "morning")

    assert len(brief) <= 60
    assert brief.endswith("NVDA📉-3.2%")


def test_scheduled_brief_correlation_uses_published_observation_id():
    correlation = briefing_correlation(
        {"snapshot_id": "snap123456789012"},
        "midday",
        {"instrument": {"observation_id": "obs123"}},
    )
    assert correlation == {
        "trace_id": "brief-snap123456789012-midday",
        "snapshot_id": "snap123456789012",
        "observation_id": "obs123",
    }


def test_scheduled_delivery_uses_shared_budget_for_repeated_event():
    now = datetime(2026, 8, 5, 2, 0, tzinfo=ZoneInfo("UTC"))
    result = decide_alert_budget(
        {"event_key": "brief-event", "importance": "warning"},
        [{"event_key": "brief-event", "importance": "warning", "sent_at": now.isoformat()}],
        now=now,
    )
    assert result["allowed"] is False
    assert result["reason"] == "cooldown"



def test_delayed_morning_cron_keeps_original_local_day_after_utc_midnight():
    runner = datetime(2026, 9, 26, 8, 23, tzinfo=ZoneInfo("Asia/Taipei"))
    context = resolve_slot_context(
        "auto",
        runner,
        scheduled_cron="0 22 * * *",
        run_created_at="2026-09-26T00:23:53Z",
    )
    assert context is not None
    assert context["scheduled_slot"] == "morning"
    assert context["slot_date"] == "2026-09-26"
    assert context["scheduled_for_at"] == "2026-09-26T06:00:00+08:00"
    assert context["delivery_intent"] == "publish_only"
    assert context["resolution_reason"] == "late_schedule_publish_only"
    assert context["run_created_at"] == "2026-09-26T00:23:53Z"


def test_morning_cron_occurrence_deadline_boundary_and_no_future_anchor():
    from src.scheduled_brief import _scheduled_time_for_cron

    at_anchor = datetime(2026, 9, 25, 22, 0, tzinfo=ZoneInfo("UTC"))
    resolved = _scheduled_time_for_cron(at_anchor, "0 22 * * *", "2026-09-25T22:00:00Z")
    assert resolved is not None
    assert resolved.isoformat() == "2026-09-26T06:00:00+08:00"

    deadline = datetime(2026, 9, 26, 6, 30, tzinfo=ZoneInfo("Asia/Taipei"))
    exact = resolve_slot_context(
        "auto", deadline, scheduled_cron="0 22 * * *",
        run_created_at="2026-09-25T22:00:00Z",
    )
    assert exact is not None
    assert exact["delay_seconds"] == str(30 * 60)
    assert exact["delivery_intent"] == "publish_only"

    delayed_to_0800 = resolve_slot_context(
        "auto", datetime(2026, 9, 26, 8, 0, tzinfo=ZoneInfo("Asia/Taipei")),
        scheduled_cron="0 22 * * *", run_created_at="2026-09-25T22:00:00Z",
    )
    assert delayed_to_0800 is not None
    assert delayed_to_0800["delay_seconds"] == str(2 * 60 * 60)
    assert delayed_to_0800["delivery_intent"] == "publish_only"

    not_yet_due = datetime(2026, 9, 25, 21, 59, tzinfo=ZoneInfo("Asia/Taipei"))
    future = resolve_slot_context(
        "auto", not_yet_due, scheduled_cron="0 22 * * *",
        run_created_at="2026-09-25T22:00:00Z",
    )
    assert future is not None
    assert future["contract_status"] == "invalid"
    assert future["resolution_reason"] == "scheduled_anchor_in_future"


def _repository_dispatch_context(now: datetime, scheduled_for_at: str) -> dict[str, str] | None:
    from src.schedule_contract import SCHEDULE_CONTRACT_VERSION, timezone_for_slot

    anchor = datetime.fromisoformat(scheduled_for_at)
    return resolve_slot_context(
        "pre_open",
        now,
        trigger_kind="repository_dispatch",
        scheduled_for_at=scheduled_for_at,
        contract_version=SCHEDULE_CONTRACT_VERSION,
        time_zone=timezone_for_slot("pre_open"),
        dispatch_unix=str(int(anchor.timestamp())),
        dispatch_trace_id="test-slot-deadline",
    )


def test_repository_dispatch_delivery_window_is_half_open():
    from src.scheduled_delivery import _resolve_delivery_obligation

    scheduled = "2026-09-28T08:45:00+08:00"
    just_before = _repository_dispatch_context(
        datetime(2026, 9, 28, 9, 14, 59, tzinfo=ZoneInfo("Asia/Taipei")),
        scheduled,
    )
    assert just_before is not None
    assert just_before["delivery_intent"] == "notify_candidate"
    assert just_before["resolution_reason"] == "dispatch_anchor_on_time"

    exact_deadline = _repository_dispatch_context(
        datetime(2026, 9, 28, 9, 15, tzinfo=ZoneInfo("Asia/Taipei")),
        scheduled,
    )
    assert exact_deadline is not None
    assert exact_deadline["delivery_intent"] == "publish_only"
    assert exact_deadline["resolution_reason"] == "late_dispatch_publish_only"
    obligation, reason, _states = _resolve_delivery_obligation(
        {}, "pre_open", exact_deadline, notification_requested=True,
    )
    assert obligation == "late_publish_only"
    assert reason == "late_dispatch_publish_only"


def test_late_repository_dispatch_preserves_original_slot_date_across_midnight():
    scheduled = "2026-09-28T08:45:00+08:00"
    context = _repository_dispatch_context(
        datetime(2026, 9, 29, 6, 15, tzinfo=ZoneInfo("Asia/Taipei")),
        scheduled,
    )
    assert context is not None
    assert context["scheduled_slot"] == "pre_open"
    assert context["slot_date"] == "2026-09-28"
    assert context["scheduled_for_at"] == scheduled
    assert context["delivery_intent"] == "publish_only"
    assert context["resolution_reason"] == "late_dispatch_publish_only"


def test_manual_us_premarket_context_carries_canonical_anchor():
    now = datetime(2026, 12, 17, 21, 24, tzinfo=ZoneInfo("Asia/Taipei"))
    result = resolve_slot_context("us_premarket", now, trigger_kind="workflow_dispatch")
    assert result is not None
    assert result["effective_slot"] == "us_premarket"
    assert result["scheduled_slot"] == "us_premarket"
    assert result["slot_date"] == "2026-12-17"
    assert result["scheduled_for_at"] == "2026-12-17T21:00:00+08:00"
    assert result["delivery_intent"] == "notify_candidate"


def test_manual_us_premarket_after_us_open_keeps_slot_and_anchor():
    # Regression: force+notify at 22:34 Taipei renamed the run to the
    # us_open phase, dropped SCHEDULED_FOR_AT and failed preparation with
    # scheduled_prepare_invalid_context_SCHEDULED_FOR_AT.
    now = datetime(2026, 12, 17, 22, 34, tzinfo=ZoneInfo("Asia/Taipei"))
    result = resolve_slot_context("us_premarket", now, trigger_kind="workflow_dispatch")
    assert result is not None
    assert result["effective_slot"] == "us_premarket"
    assert result["effective_market_phase"] == "us_open"
    assert result["scheduled_slot"] == "us_premarket"
    assert result["slot_date"] == "2026-12-17"
    assert result["scheduled_for_at"] == "2026-12-17T21:00:00+08:00"
    assert result["delivery_intent"] == "notify_candidate"
    assert result["resolution_reason"] == "manual_explicit_anchor_slot"


def test_manual_auto_after_us_open_still_carries_anchor():
    now = datetime(2026, 12, 17, 22, 34, tzinfo=ZoneInfo("Asia/Taipei"))
    result = resolve_slot_context("auto", now, trigger_kind="workflow_dispatch")
    assert result is not None
    assert result["effective_slot"] == "us_open"
    assert result["scheduled_slot"] == "us_premarket"
    assert result["scheduled_for_at"] == "2026-12-17T21:00:00+08:00"
    assert result["delivery_intent"] == "event_only"
