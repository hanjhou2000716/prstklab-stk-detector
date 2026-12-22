import hashlib
import json
from datetime import UTC, datetime

import pytest

from src import scheduled_delivery
from src.alert_snapshot_publication import SnapshotTransport
from src.market_digest import build_taiwan_holiday_notice_digest
from src.release_gate import ReleaseGateResult
from src.scheduled_delivery import (
    _briefing_delivery_event,
    _briefing_evidence_ready,
    _closed_market_slot_context,
    _creator_records_from_observations,
    _load_creator_records,
    _resolve_delivery_obligation,
)
from src.telegram_client import TextDeliveryReceipt, alert_mini_app_url

TAIFEX_SOURCE_URLS = [
    "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/%E5%8F%B0%E6%9C%9F%E4%BA%A4%E5%AD%97%E7%AC%AC1140003036%E8%99%9F%E5%87%BD.pdf",
    "https://www.taifex.com.tw/cht/11/newsDetail?idx=17137&newsType=1",
    "https://www.taifex.com.tw/file/taifex/CHINESE/11/attach/%E5%85%AC%E5%91%8A115%E5%B9%B4%E4%B8%AD%E7%A7%8B%E7%AF%80%20%E6%95%99%E5%B8%AB%E7%AF%80%E4%BC%91%E5%B8%82.pdf",
]


def _cash_calendar(is_trading_day: bool, *, next_trading_date: str | None = None) -> dict[str, object]:
    return {
        "is_trading_day": is_trading_day,
        "calendar_status": "confirmed_open" if is_trading_day else "confirmed_closed",
        "calendar": "XTAI",
        "calendar_provider": "pandas_market_calendars",
        "calendar_basis": "pandas_market_calendars:XTAI",
        "next_trading_date": next_trading_date,
    }


def _taifex_calendar(is_trading_day: bool, *, next_trading_date: str | None = None) -> dict[str, object]:
    return {
        "is_trading_day": is_trading_day,
        "calendar_status": "confirmed_open" if is_trading_day else "confirmed_closed",
        "calendar": "TAIFEX",
        "calendar_provider": "TAIFEX",
        "calendar_basis": "TAIFEX_official_annual_schedule+official_closure_notices",
        "calendar_version": "TAIFEX-2026",
        "calendar_coverage_start": "2026-01-01",
        "calendar_coverage_end": "2026-12-31",
        "calendar_source_urls": TAIFEX_SOURCE_URLS,
        "calendar_source_published_on": ["2025-10-30", "2026-07-09", "2026-09-18"],
        "calendar_source_document": "台期交字第1140003036號函",
        "calendar_verified_on": "2026-09-25",
        "next_trading_date": next_trading_date,
    }


def test_creator_observations_are_projected_into_release_records() -> None:
    rows = _creator_records_from_observations([{
        "observation_id": "jenny-1", "source": "jenny", "content_origin": "jenny",
        "episode_title": "Public episode", "public_safe": True, "parse_status": "normalized",
    }, {
        "observation_id": "private", "source": "jenny", "content_origin": "jenny",
        "public_safe": False,
    }])
    assert rows == []


def test_scheduled_brief_requires_three_factors_and_two_evidence_dimensions() -> None:
    base = {"market_assessment": {"confidence": "medium", "factor_count": 3, "evidence_dimensions": ["equity", "rates"]}}
    assert _briefing_evidence_ready(base) is True
    assert _briefing_evidence_ready({"market_assessment": {"confidence": "low", "factor_count": 5, "evidence_dimensions": ["equity", "rates"]}}) is False
    assert _briefing_evidence_ready({"market_assessment": {"confidence": "medium", "factor_count": 2, "evidence_dimensions": ["equity", "rates"]}}) is False
    assert _briefing_evidence_ready({"market_assessment": {"confidence": "medium", "factor_count": 3, "evidence_dimensions": ["equity"]}}) is False


def test_routine_us_report_uses_slot_scope_and_accepts_partial_data_with_valid_summary() -> None:
    briefing = {
        "slot": "us_premarket",
        "scheduled_report": True,
        "market_scope": "us",
        "market_scope_key": "us",
        "market_assessment": {
            "market_scope": "美股",
            "market_scope_key": "us",
            "confidence": "low",
        },
        "digest_status": "ready",
        "data_gap_status": "partial",
        "public_short_message": "📊 美股盤前｜標普500+0.51%；缺漏 ES",
        "public_summary_reason": "",
        "briefing_id": "briefing-us-premarket-regression",
    }

    assert _briefing_evidence_ready(briefing) is True
    assert scheduled_delivery._is_routine_market_report(briefing) is True


def test_routine_scope_or_summary_contract_mismatch_blocks_with_specific_reason() -> None:
    briefing = {
        "slot": "us_premarket",
        "scheduled_report": True,
        "market_scope": "us",
        "market_scope_key": "taiwan",
        "market_assessment": {"market_scope_key": "taiwan"},
        "digest_status": "ready",
        "data_gap_status": "partial",
        "public_short_message": "📊 美股盤前｜標普500+0.51%",
        "briefing_id": "briefing-scope-mismatch",
    }

    assert scheduled_delivery._briefing_evidence_reason(briefing) == "scheduled_market_scope_mismatch"
    briefing["market_scope_key"] = "us"
    briefing["market_assessment"] = {"market_scope_key": "us"}
    briefing["data_gap_status"] = "unavailable"
    assert scheduled_delivery._briefing_evidence_reason(briefing) == "scheduled_market_data_unavailable"
    briefing["data_gap_status"] = "partial"
    briefing["public_short_message"] = "🟡 美股盤前"
    assert scheduled_delivery._briefing_evidence_reason(briefing) == "scheduled_public_summary_invalid"


def test_market_anchor_deadlines_use_the_slot_market_timezone():
    taiwan = {
        "effective_slot": "post_close",
        "slot_date": "2026-09-25",
        "scheduled_for_at": "2026-09-25T14:20:00+08:00",
    }
    assert scheduled_delivery._scheduled_send_window(
        "post_close", taiwan, datetime.fromisoformat("2026-09-25T14:49:00+08:00"),
    ) == (True, "within_delivery_window")
    assert scheduled_delivery._scheduled_send_window(
        "post_close", taiwan, datetime.fromisoformat("2026-09-25T14:50:00+08:00"),
    ) == (False, "delivery_deadline_passed")

    us = {
        "effective_slot": "us_premarket",
        "slot_date": "2026-09-25",
        "scheduled_for_at": "2026-09-25T09:00:00-04:00",
    }
    assert scheduled_delivery._scheduled_send_window(
        "us_premarket", us, datetime.fromisoformat("2026-09-25T09:29:00-04:00"),
    ) == (True, "within_delivery_window")
    assert scheduled_delivery._scheduled_send_window(
        "us_premarket", us, datetime.fromisoformat("2026-09-25T09:30:00-04:00"),
    ) == (False, "delivery_deadline_passed")


def test_deployment_recovery_budget_is_clamped_to_the_original_market_window():
    taiwan = {
        "effective_slot": "post_close",
        "slot_date": "2026-09-25",
        "scheduled_for_at": "2026-09-25T14:20:00+08:00",
    }
    assert scheduled_delivery.scheduled_send_window_remaining_seconds(
        "post_close", taiwan, datetime.fromisoformat("2026-09-25T14:29:00+08:00"),
    ) == 1260
    assert scheduled_delivery.scheduled_send_window_remaining_seconds(
        "post_close", taiwan, datetime.fromisoformat("2026-09-25T14:49:30+08:00"),
    ) == 30
    assert scheduled_delivery.scheduled_send_window_remaining_seconds(
        "post_close", taiwan, datetime.fromisoformat("2026-09-25T14:50:00+08:00"),
    ) == 0

    us = {
        "effective_slot": "us_premarket",
        "slot_date": "2026-09-25",
        "scheduled_for_at": "2026-09-25T09:00:00-04:00",
    }
    assert scheduled_delivery.scheduled_send_window_remaining_seconds(
        "us_premarket", us, datetime.fromisoformat("2026-09-25T09:29:30-04:00"),
    ) == 30
    assert scheduled_delivery.scheduled_send_window_remaining_seconds(
        "us_premarket", us, datetime.fromisoformat("2026-09-25T09:30:00-04:00"),
    ) == 0


def test_early_trigger_pages_window_opens_before_anchor_but_send_stays_held():
    # 2026-12-23 morning: external trigger at 05:45 Taipei prepared fast and
    # reached the Pages artifact-read bound at 05:54:51, more than five
    # minutes before the 06:00 anchor.  The remaining window must cover the
    # deploy (until the 06:30 deadline) while the Telegram send guard still
    # holds the report until the anchor.
    context = {
        "effective_slot": "morning",
        "slot_date": "2026-12-23",
        "scheduled_for_at": "2026-12-23T06:00:00+08:00",
    }
    now = datetime.fromisoformat("2026-12-23T05:54:51+08:00")
    assert scheduled_delivery._scheduled_send_window("morning", context, now) == (
        False, "delivery_before_anchor",
    )
    assert scheduled_delivery.scheduled_send_window_remaining_seconds(
        "morning", context, now,
    ) == 2109


def test_durable_telegram_guard_keeps_the_original_slot_deadline():
    taiwan = {
        "effective_slot": "post_close",
        "slot_date": "2026-09-25",
        "scheduled_for_at": "2026-09-25T14:20:00+08:00",
    }
    assert scheduled_delivery.scheduled_delivery_deadline("post_close", taiwan) == datetime.fromisoformat(
        "2026-09-25T06:50:00+00:00",
    )
    us = {
        "effective_slot": "us_premarket",
        "slot_date": "2026-09-25",
        "scheduled_for_at": "2026-09-25T09:00:00-04:00",
    }
    assert scheduled_delivery.scheduled_delivery_deadline("us_premarket", us) == datetime.fromisoformat(
        "2026-09-25T13:30:00+00:00",
    )


def test_manual_explicit_resend_send_window_after_deadline():
    # 2026-12-18: pre_open anchor 08:45 Taipei, explicit resend at noon.
    context = {
        "effective_slot": "pre_open",
        "scheduled_slot": "pre_open",
        "slot_date": "2026-12-18",
        "scheduled_for_at": "2026-12-18T08:45:00+08:00",
        "trigger_kind": "workflow_dispatch",
        "resolution_reason": "manual_explicit_anchor_slot",
    }
    noon = datetime.fromisoformat("2026-12-18T12:00:00+08:00")
    assert scheduled_delivery._scheduled_send_window("pre_open", context, noon) == (
        True, "manual_explicit_resend_window",
    )
    assert scheduled_delivery.scheduled_send_window_remaining_seconds("pre_open", context, noon) == 1800
    assert scheduled_delivery.scheduled_delivery_deadline(
        "pre_open", context, now=noon,
    ) == datetime.fromisoformat("2026-12-18T04:30:00+00:00")


def test_manual_auto_and_automatic_still_blocked_after_deadline():
    noon = datetime.fromisoformat("2026-12-18T12:00:00+08:00")
    for trigger, reason in (
        ("workflow_dispatch", "manual_actual_market_phase"),
        ("schedule", "scheduled_anchor_on_time"),
    ):
        context = {
            "effective_slot": "pre_open",
            "slot_date": "2026-12-18",
            "scheduled_for_at": "2026-12-18T08:45:00+08:00",
            "trigger_kind": trigger,
            "resolution_reason": reason,
        }
        assert scheduled_delivery._scheduled_send_window("pre_open", context, noon) == (
            False, "delivery_deadline_passed",
        )
        assert scheduled_delivery.scheduled_send_window_remaining_seconds("pre_open", context, noon) == 0


def test_routine_market_report_does_not_require_an_event_candidate():
    assert scheduled_delivery._is_routine_market_report({
        "scheduled_report": True,
        "market_scope_key": "taiwan",
        "slot_context": {"scheduled_slot": "pre_open"},
    }) is True
    assert scheduled_delivery._is_routine_market_report({
        "scheduled_report": True,
        "market_scope_key": "us",
        "slot_context": {"scheduled_slot": "us_premarket"},
    }) is True
    assert scheduled_delivery._is_routine_market_report({
        "scheduled_report": False, "market_scope_key": "us",
    }) is False


def test_closed_non_morning_anchor_is_pages_only() -> None:
    context = {"delivery_intent": "notify_candidate", "slot_date": "2026-09-07"}
    result = _closed_market_slot_context(
        {"markets": {
            "taiwan": {"is_trading_day": False, "calendar_status": "confirmed_closed", "calendar": "XTAI"},
            "taiwan_cash": _cash_calendar(False),
            "taiwan_futures": _taifex_calendar(False),
        }}, "post_close", context,
    )
    assert result["delivery_intent"] == "publish_only"
    assert result["suppression_reason"] == "closed_market_publish_only"


def test_weekend_non_morning_anchor_fails_closed_without_market_status() -> None:
    result = _closed_market_slot_context(
        {}, "post_close", {"delivery_intent": "notify_candidate", "slot_date": "2026-09-06"},
    )
    assert result["delivery_intent"] == "publish_only"
    assert result["suppression_reason"] == "closed_market_weekend_publish_only"


def test_manual_explicit_resend_overrides_weekend_publish_only() -> None:
    # Saturday 2026-12-19 post_close force+notify verification resend:
    # weekend publish-only must not suppress it.
    context = {
        "delivery_intent": "notify_candidate",
        "slot_date": "2026-12-19",
        "trigger_kind": "workflow_dispatch",
        "resolution_reason": "manual_explicit_anchor_slot",
    }
    assert _resolve_delivery_obligation(
        {}, "post_close", context, notification_requested=True,
    )[:2] == ("report_required", "manual_explicit_resend")
    # notify=false still opts out; automatic weekend runs still skip.
    assert _resolve_delivery_obligation(
        {}, "post_close", context, notification_requested=False,
    )[:2] == ("expected_skip", "manual_notification_opt_in_required")
    automatic = {**context, "trigger_kind": "schedule",
                 "resolution_reason": "scheduled_anchor_on_time"}
    assert _resolve_delivery_obligation(
        {}, "post_close", automatic, notification_requested=True,
    )[:2] == ("expected_skip", "closed_market_weekend_publish_only")


def test_manual_explicit_resend_send_window_before_anchor() -> None:
    # Saturday-morning verification of the 14:20 post_close anchor.
    context = {
        "effective_slot": "post_close",
        "scheduled_slot": "post_close",
        "slot_date": "2026-12-19",
        "scheduled_for_at": "2026-12-19T14:20:00+08:00",
        "trigger_kind": "workflow_dispatch",
        "resolution_reason": "manual_explicit_anchor_slot",
    }
    morning = datetime.fromisoformat("2026-12-19T09:24:00+08:00")
    assert scheduled_delivery._scheduled_send_window("post_close", context, morning) == (
        True, "manual_explicit_resend_window",
    )
    assert scheduled_delivery.scheduled_send_window_remaining_seconds(
        "post_close", context, morning,
    ) == 1800
    automatic = {**context, "trigger_kind": "schedule",
                 "resolution_reason": "scheduled_anchor_on_time"}
    assert scheduled_delivery._scheduled_send_window("post_close", automatic, morning) == (
        False, "delivery_before_anchor",
    )
    # The send stays held, but the remaining window until the 14:50 deadline
    # is reported so early preparation can still deploy Pages; workflow
    # callers clamp their timeouts (30s artifact read / 180s recovery).
    assert scheduled_delivery.scheduled_send_window_remaining_seconds(
        "post_close", automatic, morning,
    ) == 19560


def test_open_anchor_keeps_notification_intent() -> None:
    context = {"delivery_intent": "notify_candidate", "slot_date": "2026-09-07"}
    result = _closed_market_slot_context(
        {"markets": {
            "taiwan": {"is_trading_day": True, "calendar_status": "confirmed_open", "calendar": "XTAI"},
            "taiwan_cash": _cash_calendar(True),
            "taiwan_futures": _taifex_calendar(True),
        }}, "post_close", context,
    )
    assert result == context


def test_prepared_obligation_matrix_separates_holiday_report_and_expected_skip():
    holiday = {
        "markets": {
            "taiwan": {"is_trading_day": False, "calendar_status": "confirmed_closed", "calendar": "XTAI"},
            "taiwan_cash": _cash_calendar(False, next_trading_date="2026-09-29"),
            "taiwan_futures": _taifex_calendar(False, next_trading_date="2026-09-29"),
        },
    }
    context = {
        "slot_date": "2026-09-28", "delivery_intent": "notify_candidate",
        "resolution_reason": "taiwan_holiday_notice_required",
    }
    assert _resolve_delivery_obligation(
        holiday, "morning", context, notification_requested=True,
    )[:2] == ("report_required", "routine_morning_report")
    assert _resolve_delivery_obligation(
        holiday, "pre_open", context, notification_requested=True,
    )[:2] == ("holiday_notice_required", "taiwan_exchange_holiday")
    assert _resolve_delivery_obligation(
        holiday, "post_close", context, notification_requested=True,
    )[:2] == ("expected_skip", "closed_market_publish_only")
    assert _resolve_delivery_obligation(
        {}, "pre_open", {"slot_date": "2026-09-27", "delivery_intent": "publish_only"},
        notification_requested=True,
    )[:2] == ("expected_skip", "closed_market_weekend_publish_only")


def test_holiday_pause_dates_skip_non_morning_reports_but_keep_morning():
    # User decision 2026-12-22: 2026-12-25 and 2027-01-01 are Taiwan/US
    # holidays; morning still sends, the other reports pause (no holiday
    # notice). Other holidays keep the existing holiday-notice policy.
    for slot_date, year in (("2026-12-25", "2026"), ("2027-01-01", "2027")):
        futures = {
            **_taifex_calendar(False, next_trading_date="2026-12-28" if year == "2026" else "2027-01-04"),
            "calendar_version": f"TAIFEX-{year}",
            "calendar_coverage_start": f"{year}-01-01",
            "calendar_coverage_end": f"{year}-12-31",
        }
        holiday = {"markets": {
            "taiwan_cash": _cash_calendar(False, next_trading_date=futures["next_trading_date"]),
            "taiwan_futures": futures,
            "us": {"is_trading_day": False, "calendar_status": "confirmed_closed", "calendar": "NYSE"},
        }}
        context = {"slot_date": slot_date, "delivery_intent": "notify_candidate"}
        assert _resolve_delivery_obligation(
            holiday, "morning", context, notification_requested=True,
        )[:2] == ("report_required", "routine_morning_report")
        for slot in ("pre_open", "post_close", "us_premarket"):
            assert _resolve_delivery_obligation(
                holiday, slot, context, notification_requested=True,
            )[:2] == ("expected_skip", "holiday_reports_paused_publish_only")
            paused = _closed_market_slot_context(holiday, slot, context)
            assert paused["delivery_intent"] == "publish_only"
            assert paused["holiday_notice_required"] is False
            assert paused["suppression_reason"] == "holiday_reports_paused_publish_only"


def test_prepared_obligation_blocks_unverified_calendar_and_preserves_market_split():
    base_context = {"slot_date": "2026-09-28", "delivery_intent": "notify_candidate"}
    unknown = {"markets": {"taiwan": {"is_trading_day": False}}}
    assert _resolve_delivery_obligation(
        unknown, "pre_open", base_context, notification_requested=True,
    )[:2] == ("blocked", "market_calendar_unverified")
    split = {"markets": {
        "taiwan": {"is_trading_day": True, "calendar_status": "confirmed_open", "calendar": "XTAI"},
        "taiwan_cash": _cash_calendar(True),
        "taiwan_futures": _taifex_calendar(False),
    }}
    obligation, reason, states = _resolve_delivery_obligation(
        split, "pre_open", base_context, notification_requested=True,
    )
    assert (obligation, reason) == ("report_required", "routine_market_report")
    assert [row["is_trading_day"] for row in states] == [True, False]
    post_close_context = {**base_context, "resolution_reason": "taiwan_market_calendar_split"}
    post_close = _closed_market_slot_context(split, "post_close", post_close_context)
    assert post_close["delivery_intent"] == "notify_candidate"
    assert post_close["resolution_reason"] == "taiwan_market_calendar_split"
    assert _resolve_delivery_obligation(
        split, "post_close", post_close, notification_requested=True,
    )[:2] == ("report_required", "routine_market_report")


def test_prepared_obligation_rejects_shared_xtai_calendar_and_missing_futures_status():
    context = {"slot_date": "2026-09-28", "delivery_intent": "notify_candidate"}
    shared = {"markets": {
        "taiwan_cash": _cash_calendar(False, next_trading_date="2026-09-29"),
        "taiwan_futures": {
            **_cash_calendar(False, next_trading_date="2026-09-29"),
            "calendar_basis": "shared_XTAI_baseline",
        },
    }}
    assert _resolve_delivery_obligation(
        shared, "pre_open", context, notification_requested=True,
    )[:2] == ("blocked", "market_calendars_not_independent")
    assert _resolve_delivery_obligation(
        {"markets": {"taiwan_cash": _cash_calendar(False)}},
        "pre_open", context, notification_requested=True,
    )[:2] == ("blocked", "market_calendar_unavailable")

    stale_coverage = {"markets": {
        "taiwan_cash": _cash_calendar(False),
        "taiwan_futures": {**_taifex_calendar(False), "calendar_coverage_end": "2026-09-27"},
    }}
    assert _resolve_delivery_obligation(
        stale_coverage, "pre_open", context, notification_requested=True,
    )[:2] == ("blocked", "taifex_calendar_unverified")


def test_us_premarket_calendar_failure_blocks_but_confirmed_holiday_skips():
    context = {"slot_date": "2026-09-28", "delivery_intent": "notify_candidate"}
    assert _resolve_delivery_obligation(
        {"markets": {"us": {"is_trading_day": False}}},
        "us_premarket", context, notification_requested=True,
    )[:2] == ("blocked", "market_calendar_unverified")
    assert _resolve_delivery_obligation(
        {"markets": {"us": {
            "is_trading_day": False, "calendar_status": "confirmed_closed", "calendar": "NYSE",
        }}},
        "us_premarket", context, notification_requested=True,
    )[:2] == ("expected_skip", "us_market_closed_publish_only")


def test_us_premarket_expired_publish_only_does_not_revert_to_required_report():
    context = {
        "slot_date": "2026-09-25",
        "delivery_intent": "publish_only",
        "resolution_reason": "market_closed",
    }
    snapshot = {"markets": {"us": {
        "is_trading_day": True,
        "calendar_status": "confirmed_open",
        "calendar": "NYSE",
    }}}

    assert _resolve_delivery_obligation(
        snapshot, "us_premarket", context, notification_requested=True,
    )[:2] == ("late_publish_only", "us_premarket_delivery_window_expired")


def test_holiday_notice_is_ready_for_the_existing_scheduled_sender_contract():
    briefing = build_taiwan_holiday_notice_digest(
        slot="pre_open", slot_date="2026-09-28", next_trading_date="2026-09-29",
        cash_is_trading_day=False, futures_is_trading_day=False,
        calendar_evidence=[
            {
                "provider": "pandas_market_calendars", "calendar_id": "XTAI",
                "calendar_basis": "pandas_market_calendars:XTAI", "source_urls": [],
                "market": "taiwan_cash", "date": "2026-09-28", "is_trading_day": False,
                "next_trading_date": "2026-09-29",
            },
            {
                "provider": "TAIFEX", "calendar_id": "TAIFEX",
                "calendar_basis": "TAIFEX_official_annual_schedule+official_closure_notices",
                "source_urls": TAIFEX_SOURCE_URLS,
                "calendar_version": "TAIFEX-2026", "coverage_start": "2026-01-01",
                "coverage_end": "2026-12-31", "source_published_on": ["2025-10-30", "2026-07-09", "2026-09-18"],
                "source_document": "台期交字第1140003036號函", "verified_on": "2026-09-25",
                "market": "taifex_taiwan_index_futures_day_session", "date": "2026-09-28",
                "is_trading_day": False, "next_trading_date": "2026-09-29",
            },
        ],
    )
    assert _briefing_evidence_ready(briefing) is True
    assert briefing["source_evidence"][0]["provider"] == "pandas_market_calendars"
    assert briefing["source_evidence"][0]["calendar_id"] == "XTAI"
    assert briefing["source_evidence"][1]["provider"] == "TAIFEX"
    assert briefing["source_evidence"][1]["source_urls"] == TAIFEX_SOURCE_URLS
    snapshot = {"briefing": {**briefing, "slot_context": {"slot_date": "2026-09-28"}}}
    event = _briefing_delivery_event(snapshot, "pre_open")
    assert event is not None
    assert event["market_scope"] == "taiwan"
    assert "次一交易日 9/29" in event["public_short_message"]


def test_holiday_notice_rejects_missing_or_conflicting_independent_evidence():
    evidence = [
        {
            "provider": "pandas_market_calendars", "calendar_id": "XTAI",
            "market": "taiwan_cash", "date": "2026-09-28", "is_trading_day": False,
            "next_trading_date": "2026-09-29",
        },
        {
            "provider": "TAIFEX", "calendar_id": "TAIFEX", "source_urls": TAIFEX_SOURCE_URLS,
            "calendar_version": "TAIFEX-2026", "coverage_start": "2026-01-01",
            "coverage_end": "2026-12-31", "source_published_on": ["2025-10-30", "2026-07-09", "2026-09-18"],
            "source_document": "台期交字第1140003036號函", "verified_on": "2026-09-25",
            "market": "taifex_taiwan_index_futures_day_session", "date": "2026-09-28",
            "is_trading_day": False, "next_trading_date": "2026-09-29",
        },
    ]
    with pytest.raises(ValueError, match="independent official TAIFEX"):
        build_taiwan_holiday_notice_digest(
            slot="pre_open", slot_date="2026-09-28", next_trading_date="2026-09-29",
            cash_is_trading_day=False, futures_is_trading_day=False,
            calendar_evidence=[evidence[0], {**evidence[1], "calendar_id": "XTAI"}],
        )
    with pytest.raises(ValueError, match="next trading date mismatch"):
        build_taiwan_holiday_notice_digest(
            slot="pre_open", slot_date="2026-09-28", next_trading_date="2026-09-29",
            cash_is_trading_day=False, futures_is_trading_day=False,
            calendar_evidence=[evidence[0], {**evidence[1], "next_trading_date": "2026-09-30"}],
        )


def test_market_snapshot_failure_is_reported_with_sanitized_blocked_decision(monkeypatch, tmp_path):
    captured = {}

    def fail_snapshot():
        raise ValueError("provider response included sensitive detail")

    monkeypatch.setattr(scheduled_delivery, "build_market_snapshot", fail_snapshot)
    monkeypatch.setattr(
        scheduled_delivery,
        "_write_decision_output",
        lambda values, **kwargs: captured.update(values=values, kwargs=kwargs),
    )
    with pytest.raises(RuntimeError, match="market_snapshot_unavailable:ValueError"):
        scheduled_delivery.prepare("morning", tmp_path / "market.json")
    assert captured["values"]["delivery_obligation"] == "blocked"
    assert captured["values"]["source_health_status"] == "failed"
    assert "sensitive detail" not in str(captured)


@pytest.mark.parametrize(("obligation", "reason"), [
    ("expected_skip", "closed_market_publish_only"),
    ("late_publish_only", "us_premarket_delivery_window_expired"),
])
def test_non_delivery_obligation_stops_before_release_gate_or_sender(monkeypatch, tmp_path, obligation, reason):
    snapshot_path = tmp_path / "market.json"
    snapshot_path.write_text(json.dumps({
        "snapshot_id": "snapshot-holiday",
        "briefing": {
            "slot_context": {"delivery_intent": "publish_only", "slot_date": "2026-09-28"},
            "schedule_decision": {
                "delivery_obligation": obligation,
                "obligation_reason": reason,
            },
        },
    }), encoding="utf-8")
    captured = {}
    monkeypatch.setattr(
        scheduled_delivery,
        "verify_release_for_delivery",
        lambda *args, **kwargs: pytest.fail("release gate must not run for an expected skip"),
    )
    monkeypatch.setattr(
        scheduled_delivery,
        "_write_decision_output",
        lambda values, **kwargs: captured.update(values=values, kwargs=kwargs),
    )
    scheduled_delivery.send(snapshot_path, "us_premarket", tmp_path / "missing-manifest.json")
    assert captured["values"]["delivery_status"] == "suppressed"
    assert captured["values"]["delivery_obligation"] == obligation
    assert captured["values"]["notification_expected"] == "false"
    assert captured["values"]["reason"] == reason


def test_manual_notify_false_is_a_public_not_requested_decision() -> None:
    status, reason = scheduled_delivery._schedule_decision_category(
        {},
        briefing={},
        decision_event=None,
        delivery_eligible=False,
        comparison_reason="",
        notification_requested=False,
    )
    assert status == "not_requested"
    assert reason == "manual_notification_opt_in_required"


def test_manual_notify_false_is_persisted_in_schedule_decision(tmp_path) -> None:
    snapshot = {
        "briefing": {"morning_analysis": {"system_analysis": {}}},
    }
    row = scheduled_delivery._attach_schedule_decision(
        snapshot,
        snapshot_path=tmp_path / "market.json",
        slot="us_premarket",
        context={
            "effective_slot": "us_premarket",
            "scheduled_slot": "us_premarket",
            "slot_date": "2026-09-08",
            "delivery_intent": "notify_candidate",
        },
        production_started_at="2026-09-08T14:00:00+00:00",
        completed_at="2026-09-08T14:01:00+00:00",
        decision_event=None,
        briefing={},
        notification_requested=False,
    )
    assert row["notification_status"] == "not_requested"
    assert row["notification_requested"] is False
    assert row["suppression_reason"] == "manual_notification_opt_in_required"
    assert snapshot["briefing"]["schedule_decision"] == row


def test_scheduled_brief_prioritises_eligible_financialjuice_event() -> None:
    event = {"source_key": "financialjuice", "notification_status": "eligible", "title": "FJ"}
    snapshot = {
        "financialjuice_priority_events": [event],
        "events": {"items": [{"kind": "market_signal", "title": "TAIEX"}]},
    }
    assert scheduled_delivery._pick_event(snapshot, "morning") == event


def test_scheduled_selection_skips_fj_without_release_alert_and_uses_next_candidate(monkeypatch) -> None:
    first = {
        "source_key": "financialjuice", "notification_status": "eligible",
        "vendor_priority_notification": True, "vendor_importance": 9,
            "notification_id": "missing-alert", "event": "First FJ event announced。",
    }
    second = {
        "source_key": "financialjuice", "notification_status": "eligible",
        "vendor_priority_notification": True, "vendor_importance": 9,
        "delivery_policy": "fj_priority", "canonical_fact_key": "financialjuice-fact:second",
        "source_identity_verified": True, "public_signal_eligible": True, "freshness_status": "fresh",
            "notification_id": "published-alert", "event": "Second FJ event announced。",
    }
    candidates = iter((first, second))
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args, **_kwargs: next(candidates, None))

    class Ledger:
        delivery_claims = {}

        @staticmethod
        def delivery_history():
            return []

        @staticmethod
        def theme_decision(_event):
            return {"allowed": True}

        @staticmethod
        def record_decision(*_args, **_kwargs):
            return None

        @staticmethod
        def save():
            return None

    event, _budget, reason = scheduled_delivery._select_scheduled_candidate(
        {"events": {"items": [first, second]}}, "morning", Ledger(),
        release_alert_ids={"published-alert"},
    )
    assert event == second
    assert reason == "candidate_ready"


def test_scheduled_selection_skips_claimed_fj_and_uses_next_candidate(monkeypatch) -> None:
    from src.alert_orchestrator import notification_key_for_event

    first = {
        "source_key": "financialjuice", "notification_status": "eligible",
        "vendor_priority_notification": True, "vendor_importance": 10,
            "notification_id": "already-delivered", "event": "First FJ event announced。",
    }
    second = {
        "source_key": "financialjuice", "notification_status": "eligible",
        "vendor_priority_notification": True, "vendor_importance": 9,
        "delivery_policy": "fj_priority", "canonical_fact_key": "financialjuice-fact:next",
        "source_identity_verified": True, "public_signal_eligible": True, "freshness_status": "fresh",
            "notification_id": "next-event", "event": "Second FJ event announced。",
    }
    candidates = iter((first, second))
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args, **_kwargs: next(candidates, None))
    monkeypatch.setattr(
        scheduled_delivery,
        "decide_alert_budget",
        lambda *_args: {"allowed": True, "reason": "budget_available", "event_key": "next-event"},
    )

    class Ledger:
        delivery_claims = {notification_key_for_event(first): {"status": "delivered"}}

        @staticmethod
        def delivery_history():
            return []

        @staticmethod
        def theme_decision(_event):
            return {"allowed": True}

        @staticmethod
        def record_decision(*_args, **_kwargs):
            return None

        @staticmethod
        def save():
            return None

    event, _budget, reason = scheduled_delivery._select_scheduled_candidate(
        {"events": {"items": [first, second]}}, "morning", Ledger(),
    )
    assert event == second
    assert reason == "candidate_ready"


def test_financialjuice_history_flattens_redacted_recipient_receipts() -> None:
    history = scheduled_delivery._financialjuice_delivery_history([
        {
            "notification_key": "financialjuice:event-1",
            "delivery_receipts": [
                {"recipient_hash": "abc", "delivery_status": "delivered"},
                {"recipient_hash": "def", "delivery_status": "failed"},
            ],
        },
        {"notification_key": "financialjuice:event-2", "recipient_hash": "ghi", "status": "delivered"},
    ])
    assert history == [
        {"notification_key": "financialjuice:event-1", "recipient_hash": "abc", "delivery_status": "delivered"},
        {"notification_key": "financialjuice:event-1", "recipient_hash": "def", "delivery_status": "failed"},
        {"notification_key": "financialjuice:event-2", "recipient_hash": "ghi", "delivery_status": "delivered"},
    ]


def _settings():
    return type(
        "Settings",
        (),
        {
            "telegram_ready": True,
            "telegram_bot_token": "token",
            "telegram_chat_ids": ("test",),
            "dashboard_url": "https://example.test/app",
        },
    )()


def _patch_ready(monkeypatch, output):
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    # Delivery claims are durable by design; keep each test's ledger isolated
    # so an intentional uncertain-delivery case cannot affect the next case.
    monkeypatch.setenv("EVENT_LEDGER_PATH", str(output.with_name("event-ledger.json")))
    monkeypatch.setattr(
        scheduled_delivery,
        "verify_release_for_delivery",
        lambda **_kwargs: ReleaseGateResult(True, release_id="release-1", snapshot_id="market-12345678"),
    )
    monkeypatch.setattr(scheduled_delivery, "get_settings", _settings)
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args: None)
    monkeypatch.setattr(
        scheduled_delivery,
        "briefing_correlation",
        lambda *_args: {"trace_id": "trace-1", "snapshot_id": "market-12345678", "observation_id": "obs-1"},
    )
    monkeypatch.setattr(scheduled_delivery, "build_brief", lambda *_args: "測試摘要")


def test_scheduled_delivery_blocks_when_manifest_is_not_ready(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    snapshot_path.write_text(json.dumps({"snapshot_id": "market-12345678", "quotes": [], "indices": []}), encoding="utf-8")
    manifest_path.write_text(json.dumps({"status": "invalid", "release_id": "release-old"}), encoding="utf-8")
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    def fail_if_called(**_kwargs):
        raise AssertionError("Telegram must not be called when release gate fails")

    monkeypatch.setattr(scheduled_delivery, "send_text_briefs_audited", fail_if_called)
    scheduled_delivery.send(snapshot_path, "morning", manifest_path)
    text = output.read_text(encoding="utf-8")
    assert "sent=false" in text
    assert "reason=release_gate_blocked" in text


def test_expected_report_release_gate_failure_is_not_recorded_as_no_notification(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    snapshot_path.write_text(json.dumps({
        "snapshot_id": "market-12345678",
        "indices": [], "quotes": [],
        "briefing": {
            "slot_context": {
                "effective_slot": "post_close", "slot_date": "2026-09-25",
                "scheduled_for_at": "2026-09-25T14:20:00+08:00",
                "delivery_intent": "notify_candidate",
            },
            "schedule_decision": {"notification_requested": True},
        },
    }), encoding="utf-8")
    manifest_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(scheduled_delivery, "verify_release_for_delivery", lambda **_kwargs: ReleaseGateResult(
        False, release_id="release-older", snapshot_id="market-12345678",
        errors=("public release identity mismatch",),
    ))
    monkeypatch.setattr(
        scheduled_delivery, "send_text_briefs_audited",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("sender must not run")),
    )

    scheduled_delivery.send(snapshot_path, "post_close", manifest_path)

    text = output.read_text(encoding="utf-8")
    assert "notification_expected=true" in text
    assert "notification_status=failed" in text
    assert "last_receipt_status=not_attempted" in text


def test_scheduled_delivery_never_sends_when_public_release_is_superseded(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    snapshot_path.write_text(
        json.dumps({"snapshot_id": "market-12345678", "quotes": [], "indices": []}),
        encoding="utf-8",
    )
    manifest_path.write_text("{}", encoding="utf-8")
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    monkeypatch.setattr(
        scheduled_delivery,
        "verify_release_for_delivery",
        lambda **_kwargs: ReleaseGateResult(
            False,
            release_id="release-old",
            snapshot_id="market-12345678",
            errors=("public release was superseded by a newer valid release",),
            gate_status="superseded",
            error_category="parallel_publish_superseded",
            superseded=True,
        ),
    )
    monkeypatch.setattr(
        scheduled_delivery,
        "send_text_briefs_audited",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("sender must not run for superseded release")),
    )

    scheduled_delivery.send(snapshot_path, "morning", manifest_path)

    text = output.read_text(encoding="utf-8")
    assert "sent=false" in text
    assert "delivery_status=blocked" in text
    assert "notification_status=blocked" in text


def test_scheduled_delivery_never_falls_back_to_event_on_publish_only_snapshot(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    snapshot_path.write_text(json.dumps({
        "snapshot_id": "market-12345678",
        "quotes": [],
        "indices": [],
        "briefing": {
            "briefing_id": "briefing-publish-only",
            "notification_eligible": False,
            "notification_reason": "late_schedule_publish_only",
            "slot_context": {
                "delivery_intent": "publish_only",
                "resolution_reason": "late_schedule_publish_only",
            },
        },
    }), encoding="utf-8")
    manifest_path.write_text("{}", encoding="utf-8")
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    monkeypatch.setattr(
        scheduled_delivery,
        "send_text_briefs_audited",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("publish-only snapshot must not send")),
    )

    scheduled_delivery.send(snapshot_path, "post_close", manifest_path)

    text = output.read_text(encoding="utf-8")
    assert "sent=false" in text
    assert "notification_reason=late_schedule_publish_only" in text


@pytest.mark.parametrize(("snapshot_enabled", "routine_slot"), [(False, ""), (True, ""), (True, "morning"), (True, "pre_open"), (True, "post_close")])
def test_scheduled_delivery_uses_text_delivery_after_release_gate(tmp_path, monkeypatch, snapshot_enabled, routine_slot):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    briefing = {}
    if routine_slot:
        briefing = {**_routine_report_briefing(), "slot": routine_slot, "observation_id": "", "briefing_id": "event-1"}
        clock = {"morning": "06:00", "pre_open": "08:45", "post_close": "14:20"}[routine_slot]
        briefing["slot_context"].update(
            scheduled_slot=routine_slot, effective_slot=routine_slot,
            scheduled_for_at=f"2026-11-19T{clock}:00+08:00",
        )
        monkeypatch.setattr(scheduled_delivery, "_scheduled_send_window", lambda *_args: (True, "within_delivery_window"))
    snapshot_path.write_text(
        json.dumps({"snapshot_id": "market-12345678", "quotes": [], "indices": [], "briefing": briefing}),
        encoding="utf-8",
    )
    manifest_path.write_text("{}", encoding="utf-8")
    output = tmp_path / "output"
    original_correlation = scheduled_delivery.briefing_correlation
    _patch_ready(monkeypatch, output)
    if routine_slot:
        monkeypatch.setattr(scheduled_delivery, "briefing_correlation", original_correlation)
    staged = {}
    confirmed = []
    transport = None
    observation_id = "" if routine_slot else "obs-1"
    if snapshot_enabled:
        data = tmp_path / "data"
        (data / "alerts").mkdir(parents=True)
        alert = {
            "notification_id": "event-1", "release_id": "release-1",
            "snapshot_id": "market-12345678", "observation_id": observation_id,
            "canonical_content_hash": "a" * 64, "title": "原始通知正文",
        }
        if routine_slot:
            alert.update(kind="market_briefing", briefing={"slot": routine_slot})
        body = json.dumps(alert, ensure_ascii=False).encode()
        row = {**alert, "path": "alerts/original.json", "sha256": hashlib.sha256(body).hexdigest()}
        index = json.dumps({"alerts": [row]}).encode()
        (data / row["path"]).write_bytes(body)
        (data / "alert-index.json").write_bytes(index)
        manifest = {"artifact_hashes": {"alert-index.json": hashlib.sha256(index).hexdigest()}}
        monkeypatch.setattr(
            scheduled_delivery, "verify_release_for_delivery",
            lambda **_: ReleaseGateResult(True, "release-1", "market-12345678", manifest=manifest),
        )
        transport = SnapshotTransport(
            stage=lambda key, html, deadline: staged.__setitem__(key, (html, deadline)),
            read_public=lambda url: staged[url.rsplit("/", 1)[-1]][0],
            confirm=lambda key, sent_at: confirmed.append((key, sent_at)),
        )
    event = {
        "source_key": "official",
        "event_cluster_key": "event-1",
        "observation_id": "observation-1",
        "notification_status": "eligible",
        "title": "官方事件",
        "source_url": "https://example.test/source/official-1",
    }
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args: event)
    monkeypatch.setattr(scheduled_delivery, "write_event_lock_key", lambda *_args: None)
    captured = {}

    claim_key = "scheduled-anchor:taiwan:2026-10-07:morning"
    persisted = {}

    class FakeLedger:
        def delivery_history(self):
            return []

        def claim_scheduled_brief(self, *_args, **_kwargs):
            return {"status": "claimed", "notification_key": claim_key, "pending_recipient_hashes": []}

        def complete_notification_claim(self, notification_key, **kwargs):
            persisted["notification_key"] = notification_key
            persisted.update(kwargs)

        def record_delivery(self, payload, **_kwargs):
            persisted["delivery_notification_key"] = payload.get("notification_key")
            return payload

        def save(self):
            return None

    monkeypatch.setattr(scheduled_delivery, "EventLedger", FakeLedger)

    def sender(**kwargs):
        captured.update(kwargs)
        if snapshot_enabled:
            red = kwargs["snapshot_link"](kwargs["chat_ids"][0])
            key = red.rsplit("/", 1)[-1]
            html, deadline = staged[key]
            assert red == f"https://detector.test/prstklab-stk-detector/notification/{key}"
            assert "原始通知正文" in html.decode()
            assert deadline == int(kwargs["delivery_deadline"].timestamp())
            kwargs["confirm_snapshot"](kwargs["chat_ids"][0], deadline - 1)
        return (TextDeliveryReceipt(
            kwargs["alert_id"], kwargs["release_id"], kwargs["snapshot_id"],
            "hash", "delivered", message_id=1, observation_id=kwargs.get("observation_id", ""),
        ),)

    monkeypatch.setattr(
        scheduled_delivery,
        "send_text_briefs_audited",
        sender,
    )
    scheduled_delivery.send(
        snapshot_path, routine_slot or "morning", manifest_path, snapshot_transport=transport,
        snapshot_dashboard_url="https://detector.test/prstklab-stk-detector/",
    )
    text = output.read_text(encoding="utf-8")
    assert "sent=true" in text
    assert "delivery_mode=text" in text
    assert f"notification_key={claim_key}" in text
    assert persisted["notification_key"] == claim_key
    assert persisted["delivery_notification_key"] == claim_key
    assert captured["target_url"] == alert_mini_app_url(
        "https://example.test/app",
        alert_id="event-1",
        release_id="release-1",
        snapshot_id="market-12345678",
        observation_id=observation_id,
    )
    if snapshot_enabled:
        # Button/dashboard stays on the app domain; the snapshot service
        # domain only hosts the plain-text archive copy.
        assert captured["dashboard_url"] == "https://example.test/app"
        assert len(confirmed) == 1
        assert "snapshot_issue_count=0" in text


def test_scheduled_market_delivery_does_not_require_fresh_research(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    snapshot_path.write_text(
        json.dumps({"snapshot_id": "market-12345678", "quotes": [], "indices": [], "briefing": {}}),
        encoding="utf-8",
    )
    manifest_path.write_text("{}", encoding="utf-8")
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    captured: dict[str, object] = {}

    def gate(**kwargs):
        captured.update(kwargs)
        return ReleaseGateResult(True, release_id="release-1", snapshot_id="market-12345678")

    monkeypatch.setattr(scheduled_delivery, "verify_release_for_delivery", gate)
    monkeypatch.setattr(
        scheduled_delivery,
        "send_text_briefs_audited",
        lambda **kwargs: (TextDeliveryReceipt(
            kwargs["alert_id"], kwargs["release_id"], kwargs["snapshot_id"],
            "hash", "delivered", message_id=3, observation_id=kwargs.get("observation_id", ""),
        ),),
    )
    scheduled_delivery.send(snapshot_path, "morning", manifest_path)
    assert captured["require_production_research"] is False
    text = output.read_text(encoding="utf-8")
    assert "notification_expected=false" in text
    assert "notification_status=suppressed" in text
    assert "notification_reason=no_eligible_candidate" in text
    assert "sent=true" not in text


def test_scheduled_market_delivery_falls_back_after_all_candidates_are_suppressed(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    snapshot_path.write_text(
        json.dumps({"snapshot_id": "market-12345678", "quotes": [], "indices": [], "briefing": {}}),
        encoding="utf-8",
    )
    manifest_path.write_text("{}", encoding="utf-8")
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    candidate = {
        "source_key": "financialjuice",
        "notification_status": "eligible",
        "vendor_priority_notification": True,
        "vendor_importance": 9,
        "notification_id": "fj-already-covered",
        "event": "已送達的 FJ 事件。",
        "source_url": "https://example.test/source/fj-covered",
    }

    class FakeLedger:
        delivery_claims = {}

        @staticmethod
        def delivery_history():
            return []

        @staticmethod
        def theme_decision(_event):
            return {"allowed": False, "reason": "same_theme_within_2h"}

        @staticmethod
        def record_decision(*_args, **_kwargs):
            return None

        @staticmethod
        def claim_notification(*_args, **_kwargs):
            return {"status": "claimed", "pending_recipient_hashes": ["hash"]}

        @staticmethod
        def record_delivery(*_args, **_kwargs):
            return None

        @staticmethod
        def save():
            return None

    monkeypatch.setattr(scheduled_delivery, "EventLedger", FakeLedger)
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args, **_kwargs: candidate)
    monkeypatch.setattr(
        scheduled_delivery,
        "send_text_briefs_audited",
        lambda **kwargs: (TextDeliveryReceipt(
            kwargs["alert_id"], kwargs["release_id"], kwargs["snapshot_id"],
            "hash", "delivered", message_id=2, observation_id=kwargs.get("observation_id", ""),
        ),),
    )

    scheduled_delivery.send(snapshot_path, "us_open", manifest_path)
    text = output.read_text(encoding="utf-8")
    assert "sent=false" in text
    assert "notification_status=suppressed" in text
    assert "notification_reason=same_theme_within_2h" in text


def test_scheduled_delivery_does_not_send_generic_fallback_after_fj_already_delivered(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    snapshot_path.write_text(
        json.dumps({"snapshot_id": "market-12345678", "quotes": [], "indices": [], "briefing": {}}),
        encoding="utf-8",
    )


def test_scheduled_delivery_blocks_missing_source_url_before_sender(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    snapshot_path.write_text(
        json.dumps({"snapshot_id": "market-12345678", "quotes": [], "indices": [], "briefing": {}}),
        encoding="utf-8",
    )
    manifest_path.write_text("{}", encoding="utf-8")
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    event = {
        "source_key": "official",
        "event_cluster_key": "event-without-source",
        "observation_id": "observation-without-source",
        "notification_status": "eligible",
        "title": "官方事件",
    }
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args: event)
    monkeypatch.setattr(
        scheduled_delivery,
        "send_text_briefs_audited",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("sender must not be called")),
    )

    scheduled_delivery.send(snapshot_path, "morning", manifest_path)

    text = output.read_text(encoding="utf-8")
    assert "sent=false" in text
    assert "notification_reason=ledger_source_url_invalid" in text
    manifest_path.write_text("{}", encoding="utf-8")
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    candidate = {
        "source_key": "financialjuice",
        "notification_status": "eligible",
            "vendor_priority_notification": True,
            "vendor_importance": 9,
            "delivery_policy": "fj_priority",
            "notification_id": "fj-already-delivered",
            "canonical_fact_key": "financialjuice-fact:delivered",
            "source_identity_verified": True,
            "public_signal_eligible": True,
            "freshness_status": "fresh",
        "event": "已送達的 FJ 事件。",
        "source_url": "https://example.test/source/fj-delivered",
    }

    class FakeLedger:
        delivery_claims = {}

        @staticmethod
        def delivery_history():
            return []

        @staticmethod
        def theme_decision(_event):
            return {"allowed": True}

        @staticmethod
        def record_decision(*_args, **_kwargs):
            return None

        @staticmethod
        def save():
            return None

    monkeypatch.setattr(scheduled_delivery, "EventLedger", FakeLedger)
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args, **_kwargs: candidate)
    monkeypatch.setattr(
        scheduled_delivery,
        "decide_alert_budget",
        lambda *_args: {"allowed": True, "reason": "budget_available", "event_key": "fj-already-delivered"},
    )
    monkeypatch.setattr(
        scheduled_delivery,
        "deliver_financialjuice_event",
        lambda *_args, **_kwargs: {
            "status": "already_delivered",
            "notification_key": "financialjuice:already-delivered",
            "receipts": [],
        },
    )

    def fail_if_called(**_kwargs):
        raise AssertionError("an already-delivered FJ event must not create a generic Telegram fallback")

    monkeypatch.setattr(scheduled_delivery, "send_text_briefs_audited", fail_if_called)
    scheduled_delivery.send(snapshot_path, "us_open", manifest_path)
    text = output.read_text(encoding="utf-8")
    assert "sent=false" in text
    assert "notification_reason=already_delivered" in text
    assert "市場簡報｜本輪無觸發" not in text


def test_scheduled_delivery_emits_financialjuice_release_delivery_trace(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    snapshot_path.write_text(
        json.dumps({"snapshot_id": "market-12345678", "quotes": [], "indices": [], "briefing": {}}),
        encoding="utf-8",
    )
    manifest_path.write_text("{}", encoding="utf-8")
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    event = {
        "source_key": "financialjuice",
        "event_cluster_key": "cluster-1",
        "observation_id": "fj-observation-1",
        "observation_id_hash": "a" * 64,
        "item_id": "item-1",
        "title": "據《The...",
        "vendor_original_headline": "Iran says U.S. strikes telecommunications infrastructure.",
        "vendor_importance": 9,
        "notification_status": "eligible",
        "vendor_priority_notification": True,
        "delivery_policy": "fj_priority",
        "canonical_fact_key": "financialjuice-fact:trace",
        "source_identity_verified": True,
        "public_signal_eligible": True,
        "prstk_risk": {"prstk_risk_level": "R2"},
        "notification_reason": "vendor_priority_importance_ge_9",
        "parser_version": "financialjuice-compound-v1",
        "received_at": "2026-08-21T01:01:00+00:00",
        "source_published_at": datetime.now(UTC).isoformat(),
        "freshness_status": "fresh",
        "alert_eligible": True,
        "source_url": "https://example.test/source/fj-1",
    }
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args: event)
    monkeypatch.setattr(
        scheduled_delivery,
        "decide_alert_budget",
        lambda *_args: {"allowed": True, "reason": "material_change", "event_key": "cluster-1"},
    )
    captured: dict[str, object] = {}

    def sender(**kwargs):
        captured.update(kwargs)
        return (TextDeliveryReceipt(
            kwargs["alert_id"], kwargs["release_id"], kwargs["snapshot_id"],
            scheduled_delivery.recipient_hash(kwargs["chat_ids"][0]),
            "delivered", message_id=2, observation_id=kwargs.get("observation_id", ""),
        ),)

    monkeypatch.setattr(scheduled_delivery, "send_text_briefs_audited", sender)
    monkeypatch.setattr(scheduled_delivery, "write_event_lock_key", lambda *_args: None)
    recorded: dict = {}

    class FakeLedger:
        def delivery_history(self):
            return []

        def claim_notification(self, notification_key, *, recipient_hashes=(), **_kwargs):
            return {
                "status": "claimed",
                "notification_key": notification_key,
                "pending_recipient_hashes": list(recipient_hashes),
            }

        def complete_notification_claim(self, _notification_key, **_kwargs):
            return None

        def record_delivery(self, payload, **_kwargs):
            recorded.update(payload)
            return payload

        def save(self):
            return None

    monkeypatch.setattr(scheduled_delivery, "EventLedger", FakeLedger)
    scheduled_delivery.send(snapshot_path, "morning", manifest_path)
    text = output.read_text(encoding="utf-8")
    assert "financialjuice_delivery_trace=" in text
    assert "release-1" in text
    assert "market-12345678" in text
    assert "delivery_status=delivered" in text
    assert "failed_recipient_hashes=\n" in text or "failed_recipient_hashes=\r\n" in text
    assert recorded["release_id"] == "release-1"
    assert recorded["snapshot_id"] == "market-12345678"
    assert recorded["delivery_status"] == "delivered"
    assert recorded["observation_id_hash"] == "a" * 64
    assert recorded["notification_key"].startswith("financialjuice:")
    assert recorded["delivery_receipts"][0]["delivery_status"] == "delivered"
    assert "據《The" not in captured["text"]
    assert "…" not in captured["text"]
    assert "..." not in captured["text"]
    assert str(captured["text"]).count("｜") == 1
    assert len(captured["text"]) <= 60


def test_scheduled_financialjuice_all_recipient_failure_is_fail_closed(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    snapshot_path.write_text(
        json.dumps({"snapshot_id": "market-12345678", "quotes": [], "indices": [], "briefing": {}}),
        encoding="utf-8",
    )
    manifest_path.write_text("{}", encoding="utf-8")
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    event = {
        "source_key": "financialjuice",
        "event_cluster_key": "cluster-failed",
        "observation_id": "fj-observation-failed",
        "notification_status": "eligible",
        "vendor_priority_notification": True,
        "vendor_importance": 9,
        "title": "Oil supply risk",
        "delivery_policy": "fj_priority",
        "canonical_fact_key": "financialjuice-fact:failed",
        "source_identity_verified": True,
        "public_signal_eligible": True,
        "freshness_status": "fresh",
        "source_url": "https://example.test/source/fj-failed",
    }
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args: event)
    monkeypatch.setattr(
        scheduled_delivery,
        "decide_alert_budget",
        lambda *_args: {"allowed": True, "reason": "budget_available", "event_key": "cluster-failed"},
    )
    monkeypatch.setattr(scheduled_delivery, "deliver_financialjuice_event", lambda *_args, **_kwargs: {
        "status": "failed",
        "receipts": [{"recipient_hash": "hash", "delivery_status": "failed"}],
        "reasons": ["delivery_exception"],
    })
    monkeypatch.setattr(scheduled_delivery, "write_event_lock_key", lambda *_args: None)

    class FakeLedger:
        def delivery_history(self):
            return []

        def record_delivery(self, *_args, **_kwargs):
            raise AssertionError("failed FJ delivery must not be recorded as delivered")

        def save(self):
            return None

    monkeypatch.setattr(scheduled_delivery, "EventLedger", FakeLedger)
    monkeypatch.setattr(scheduled_delivery, "get_settings", _settings)

    with pytest.raises(RuntimeError, match="FinancialJuice delivery failed"):
        scheduled_delivery.send(snapshot_path, "morning", manifest_path)
    text = output.read_text(encoding="utf-8")
    assert "sent=false" in text
    assert "delivery_status=failed" in text
    assert "reason=all_recipients_failed" in text


def test_scheduled_delivery_records_text_delivery_failure(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    snapshot_path.write_text(
        json.dumps({"snapshot_id": "market-12345678", "quotes": [], "indices": [], "briefing": {}}),
        encoding="utf-8",
    )
    manifest_path.write_text("{}", encoding="utf-8")
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    monkeypatch.setattr(
        scheduled_delivery,
        "_pick_event",
        lambda *_args: {
            "source_key": "official",
            "event_key": "official-1",
            "title": "官方事件。",
            "notification_status": "eligible",
            "source_url": "https://example.test/source/official-failure",
        },
    )
    monkeypatch.setattr(
        scheduled_delivery,
        "send_text_briefs_audited",
        lambda **_kwargs: (_ for _ in ()).throw(ValueError("text failure")),
    )
    scheduled_delivery.send(snapshot_path, "morning", manifest_path)
    text = output.read_text(encoding="utf-8")
    assert "sent=false" in text
    assert "reason=text_delivery_failed" in text


def test_scheduled_delivery_blocks_quality_ineligible_event_before_renderer(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    snapshot_path.write_text(
        json.dumps({"snapshot_id": "market-12345678", "quotes": [], "indices": [], "briefing": {}}),
        encoding="utf-8",
    )
    manifest_path.write_text("{}", encoding="utf-8")
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    monkeypatch.setattr(
        scheduled_delivery,
        "_pick_event",
        lambda *_args: {
            "event_key": "stale-event",
            "title": "stale event",
            "alert_eligible": False,
            "quality_reasons": ["quote_stale"],
        },
    )
    scheduled_delivery.send(snapshot_path, "morning", manifest_path)
    text = output.read_text(encoding="utf-8")
    assert "sent=false" in text
    assert "delivery_status=suppressed" in text
    assert "reason=quote_stale" in text
def test_creator_records_are_loaded_only_from_sanitized_external_path(tmp_path, monkeypatch):
    records = tmp_path / "creator-records.json"
    records.write_text(json.dumps({"records": [{"source": "haojiao", "title": "public"}]}), encoding="utf-8")
    monkeypatch.setenv("CREATOR_RECORDS_PATH", str(records))
    assert _load_creator_records() == []


def test_creator_records_inside_site_are_rejected(tmp_path, monkeypatch):
    site = tmp_path / "site"
    site.mkdir()
    records = site / "creator.json"
    records.write_text("[]", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CREATOR_RECORDS_PATH", str(records))
    assert _load_creator_records() == []


def test_creator_records_with_private_body_or_parser_failure_are_rejected(tmp_path, monkeypatch):
    records = tmp_path / "creator-records.json"
    records.write_text(
        json.dumps({"records": [
            {"source": "gooaye", "title": "private", "body": "raw"},
            {"source": "gooaye", "title": "unsupported", "parse_status": "unsupported_template"},
            {"source": "gooaye", "title": "safe", "parse_status": "parsed"},
        ]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CREATOR_RECORDS_PATH", str(records))
    assert _load_creator_records() == []


def test_creator_input_failure_is_not_reported_as_no_event(tmp_path, monkeypatch):
    from src.scheduled_delivery import _creator_input_failures

    monkeypatch.setenv("CREATOR_NOTIFICATION_ENABLED", "true")
    monkeypatch.setenv("CREATOR_RECORDS_PATH", str(tmp_path / "missing.json"))
    assert _creator_input_failures() == {}


def test_creator_filtered_records_are_reported_as_parse_failure(tmp_path, monkeypatch):
    from src.scheduled_delivery import _creator_input_failures

    records = tmp_path / "creator-records.json"
    records.write_text(json.dumps({"records": [{
        "source": "haojiao",
        "parse_status": "unsupported_template",
    }]}), encoding="utf-8")
    monkeypatch.setenv("CREATOR_NOTIFICATION_ENABLED", "true")
    monkeypatch.setenv("CREATOR_RECORDS_PATH", str(records))
    assert _creator_input_failures() == {}


def test_prepare_binds_creator_records_to_the_published_snapshot(tmp_path, monkeypatch):
    records = tmp_path / "creator-records.json"
    records.write_text(json.dumps([{"source": "gooaye", "title": "public"}]), encoding="utf-8")
    snapshot_path = tmp_path / "market.json"
    monkeypatch.setenv("CREATOR_RECORDS_PATH", str(records))
    monkeypatch.setattr(scheduled_delivery, "build_market_snapshot", lambda: {"snapshot_id": "m-1", "quotes": [], "indices": []})
    monkeypatch.setattr(scheduled_delivery, "build_briefing_snapshot", lambda snapshot, _slot: {"creator_release": snapshot.get("creator_insights")})
    monkeypatch.setattr(scheduled_delivery, "write_snapshot", lambda snapshot, path: (path.write_text(json.dumps(snapshot), encoding="utf-8"), True)[1])
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args: None)
    monkeypatch.setattr(scheduled_delivery, "briefing_correlation", lambda *_args: {"trace_id": "t", "snapshot_id": "m-1", "observation_id": ""})
    monkeypatch.setattr(scheduled_delivery, "merge_published_metadata", lambda *_args, **_kwargs: True)
    scheduled_delivery.prepare("morning", snapshot_path)
    published = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert "creator_insights" not in published
    assert published["source_health"]["sources"] == []


def test_prepare_binds_sanitized_external_observations_to_snapshot(tmp_path, monkeypatch):
    records = tmp_path / "external.json"
    records.write_text(json.dumps({"observations": [{
        "observation_id": "fj-1", "source": "financialjuice",
        "headline": "Public headline", "source_identity_verified": True, "public_safe": True,
    }]}), encoding="utf-8")
    snapshot_path = tmp_path / "market.json"
    monkeypatch.setenv("EXTERNAL_OBSERVATIONS_PATH", str(records))
    monkeypatch.setattr(scheduled_delivery, "build_market_snapshot", lambda: {
        "snapshot_id": "m-1", "quotes": [], "indices": [],
        "source_health": {"status": "healthy", "sources": [], "data_gaps": [],
                           "missing_source_count": 0, "runtime_failure_count": 0,
                           "configuration_missing_count": 0, "state_counts": {},
                           "observability": {}},
    })
    monkeypatch.setattr(scheduled_delivery, "build_briefing_snapshot", lambda snapshot, _slot: {
        "external_observations": snapshot.get("external_observations"),
    })
    monkeypatch.setattr(scheduled_delivery, "write_snapshot", lambda snapshot, path: (path.write_text(json.dumps(snapshot), encoding="utf-8"), True)[1])
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args: None)
    monkeypatch.setattr(scheduled_delivery, "briefing_correlation", lambda *_args: {"trace_id": "t", "snapshot_id": "m-1", "observation_id": ""})
    monkeypatch.setattr(scheduled_delivery, "merge_published_metadata", lambda *_args, **_kwargs: True)
    scheduled_delivery.prepare("morning", snapshot_path)
    published = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert published["external_observations"] == []
    assert published["briefing"]["external_observations"] == []
    assert published["external_source_health"]["status"] == "healthy"


def test_prepare_projects_qualifying_financialjuice_into_release_event_lane(tmp_path, monkeypatch):
    records = tmp_path / "external.json"
    records.write_text(json.dumps({"observations": [{
        "observation_id": "fj-9", "item_id": "item-9", "source": "financialjuice",
        "original_headline": "Oil supply risk", "event_type": "energy", "vendor_importance": 9,
        "source_url": "https://financialjuice.com/item/9", "source_identity_verified": True, "public_safe": True,
        "source_published_at": datetime.now(UTC).isoformat(),
    }]}), encoding="utf-8")
    snapshot_path = tmp_path / "market.json"
    monkeypatch.setenv("EXTERNAL_OBSERVATIONS_PATH", str(records))
    monkeypatch.setattr(scheduled_delivery, "build_market_snapshot", lambda: {
        "snapshot_id": "m-1", "quotes": [], "indices": [], "events": {"items": []},
        "source_health": {"status": "healthy", "sources": [], "data_gaps": [],
                           "missing_source_count": 0, "runtime_failure_count": 0,
                           "configuration_missing_count": 0, "state_counts": {},
                           "observability": {}},
    })
    monkeypatch.setattr(scheduled_delivery, "build_briefing_snapshot", lambda snapshot, _slot: {
        "external_event_notifications": snapshot.get("financialjuice_priority_decisions"),
    })
    def write_snapshot(snapshot, path):
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        return True
    monkeypatch.setattr(scheduled_delivery, "write_snapshot", write_snapshot)
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args: None)
    monkeypatch.setattr(scheduled_delivery, "briefing_correlation", lambda *_args: {"trace_id": "t", "snapshot_id": "m-1", "observation_id": ""})
    monkeypatch.setattr(scheduled_delivery, "merge_published_metadata", lambda *_args, **_kwargs: True)
    scheduled_delivery.prepare("morning", snapshot_path)
    published = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert published["financialjuice_priority_decisions"][0]["vendor_priority_notification"] is True
    assert published["financialjuice_priority_events"][0]["notification_status"] == "eligible"
    assert published["events"]["items"][0]["source_key"] == "financialjuice"


def test_prepare_removes_stale_blocked_financialjuice_event_rows(tmp_path, monkeypatch):
    records = tmp_path / "external.json"
    records.write_text(json.dumps({"observations": []}), encoding="utf-8")
    snapshot_path = tmp_path / "market.json"
    monkeypatch.setenv("EXTERNAL_OBSERVATIONS_PATH", str(records))
    monkeypatch.setattr(scheduled_delivery, "build_market_snapshot", lambda: {
        "snapshot_id": "m-clean-1", "quotes": [], "indices": [],
        "events": {"items": [
            {"kind": "external_event", "source": "FinancialJuice", "source_key": "financialjuice",
             "observation_id": "stale-fj", "public_signal_eligible": False,
             "title": "PR run failed: FinancialJuice semantics"},
            {"kind": "market_signal", "title": "Keep official signal"},
        ]},
        "source_health": {"status": "healthy", "sources": [], "data_gaps": [],
                           "missing_source_count": 0, "runtime_failure_count": 0,
                           "configuration_missing_count": 0, "state_counts": {},
                           "observability": {}},
    })
    monkeypatch.setattr(scheduled_delivery, "build_briefing_snapshot", lambda snapshot, _slot: {
        "external_event_notifications": snapshot.get("financialjuice_priority_decisions"),
    })
    monkeypatch.setattr(scheduled_delivery, "write_snapshot", lambda snapshot, path: path.write_text(json.dumps(snapshot), encoding="utf-8") or True)
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args: None)
    monkeypatch.setattr(scheduled_delivery, "briefing_correlation", lambda *_args: {"trace_id": "t", "snapshot_id": "m-clean-1", "observation_id": ""})
    monkeypatch.setattr(scheduled_delivery, "merge_published_metadata", lambda *_args, **_kwargs: True)
    scheduled_delivery.prepare("morning", snapshot_path)
    published = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert published["events"]["items"] == [{"kind": "market_signal", "title": "Keep official signal"}]


def test_prepare_fetches_sanitized_railway_observations_into_release(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    monkeypatch.delenv("EXTERNAL_OBSERVATIONS_PATH", raising=False)
    monkeypatch.setenv("RAILWAY_STATUS_URL", "https://railway.example/status")
    monkeypatch.setenv("RAILWAY_STATUS_SHARED_SECRET", "test-secret")
    monkeypatch.setattr(scheduled_delivery, "load_railway_observations", lambda: ([{
        "observation_id": "fj-remote", "source": "financialjuice", "content_origin": "financialjuice",
        "headline": "Public remote headline", "public_safe": True,
    }, {
        "observation_id": "jenny-remote", "source": "jenny", "content_origin": "jenny",
        "headline": "Public creator headline", "public_safe": True,
    }], {"status": "ready", "count": 2, "rejected_count": 0}))
    monkeypatch.setattr(scheduled_delivery, "build_market_snapshot", lambda: {
        "snapshot_id": "m-1", "quotes": [], "indices": [],
        "source_health": {"status": "healthy", "sources": [], "data_gaps": [],
                           "missing_source_count": 0, "runtime_failure_count": 0,
                           "configuration_missing_count": 0, "state_counts": {},
                           "observability": {}},
    })
    monkeypatch.setattr(scheduled_delivery, "build_briefing_snapshot", lambda snapshot, _slot: {
        "external_observations": snapshot.get("external_observations"),
    })
    monkeypatch.setattr(scheduled_delivery, "write_snapshot", lambda snapshot, path: (path.write_text(json.dumps(snapshot), encoding="utf-8"), True)[1])
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args: None)
    monkeypatch.setattr(scheduled_delivery, "briefing_correlation", lambda *_args: {"trace_id": "t", "snapshot_id": "m-1", "observation_id": ""})
    monkeypatch.setattr(scheduled_delivery, "merge_published_metadata", lambda *_args, **_kwargs: True)
    scheduled_delivery.prepare("morning", snapshot_path)
    published = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert [row["observation_id"] for row in published["external_observations"]] == ["jenny-remote"]
    assert [row["observation_id"] for row in published["financialjuice_observations"]] == ["fj-remote"]
    assert published["external_source_health"]["provider_status"] == "ready"
    assert published["external_source_health"]["status"] == "healthy"


def test_prepare_keeps_local_fallback_when_railway_export_fails(tmp_path, monkeypatch):
    records = tmp_path / "external.json"
    records.write_text(json.dumps({"observations": [{
        "observation_id": "fj-local", "source": "financialjuice", "original_headline": "Local oil update", "source_identity_verified": True, "public_safe": True,
    }]}), encoding="utf-8")
    snapshot_path = tmp_path / "market.json"
    monkeypatch.setenv("EXTERNAL_OBSERVATIONS_PATH", str(records))
    monkeypatch.setenv("RAILWAY_STATUS_URL", "https://railway.example/status")
    monkeypatch.setenv("RAILWAY_STATUS_SHARED_SECRET", "test-secret")
    monkeypatch.setattr(scheduled_delivery, "load_railway_observations", lambda: ([], {"status": "failed", "reason": "http_503", "rejected_count": 0}))
    monkeypatch.setattr(scheduled_delivery, "build_market_snapshot", lambda: {
        "snapshot_id": "m-1", "quotes": [], "indices": [],
        "source_health": {"status": "healthy", "sources": [], "data_gaps": [],
                           "missing_source_count": 0, "runtime_failure_count": 0,
                           "configuration_missing_count": 0, "state_counts": {},
                           "observability": {}},
    })
    monkeypatch.setattr(scheduled_delivery, "build_briefing_snapshot", lambda snapshot, _slot: {
        "external_observations": snapshot.get("external_observations"),
    })
    monkeypatch.setattr(scheduled_delivery, "write_snapshot", lambda snapshot, path: (path.write_text(json.dumps(snapshot), encoding="utf-8"), True)[1])
    monkeypatch.setattr(scheduled_delivery, "_pick_event", lambda *_args: None)
    monkeypatch.setattr(scheduled_delivery, "briefing_correlation", lambda *_args: {"trace_id": "t", "snapshot_id": "m-1", "observation_id": ""})
    monkeypatch.setattr(scheduled_delivery, "merge_published_metadata", lambda *_args, **_kwargs: True)
    scheduled_delivery.prepare("morning", snapshot_path)
    published = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert published["external_observations"] == []
    assert published["external_source_health"]["status"] == "partial"
    assert published["external_source_health"]["issues"] == ["http_503"]




def _routine_report_briefing():
    return {
        "scheduled_report": True,
        "notification_eligible": False,
        "market_scope_key": "taiwan",
        "digest_status": "ready",
        "data_gap_status": "partial",
        "public_short_message": "📊 台股盤前｜加權指數收盤走低",
        "briefing_id": "routine-brief-1",
        "schedule_decision": {
            "delivery_obligation": "report_required",
            "notification_requested": False,
        },
        "slot_context": {
            "scheduled_slot": "morning",
            "effective_slot": "pre_open",
            "slot_date": "2026-11-19",
            "scheduled_for_at": "2026-11-19T08:45:00+08:00",
            "delivery_intent": "routine_report",
        },
        "market_assessment": {
            "market_scope_key": "taiwan",
            "market_scope": "taiwan",
        },
        "primary_theme": {},
    }


def test_mandatory_routine_report_is_projected_without_a_breaking_alert():
    event = _briefing_delivery_event({"briefing": _routine_report_briefing()}, "pre_open")

    assert event is not None
    assert event["routine_report"] is True
    assert event["notification_status"] == "routine_report"


def test_routine_report_uses_local_snapshot_when_pages_is_unavailable(
    tmp_path, monkeypatch,
):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    snapshot_path.write_text(json.dumps({
        "snapshot_id": "market-12345678",
        "quotes": [],
        "indices": [],
        "briefing": _routine_report_briefing(),
    }), encoding="utf-8")
    manifest_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("TELEGRAM_DELIVERY_GUARD_REQUIRED", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", "hanjhou2000716/prstklab-stk-detector")
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    monkeypatch.setattr(
        scheduled_delivery, "_scheduled_send_window",
        lambda *_args: (True, "within_delivery_window"),
    )
    monkeypatch.setattr(
        scheduled_delivery, "event_source_url",
        lambda _event: "https://example.test/original",
    )
    monkeypatch.setattr(scheduled_delivery, "write_event_lock_key", lambda *_args: None)

    gate_calls = []
    def gate(**kwargs):
        gate_calls.append(kwargs)
        if kwargs.get("public_url"):
            return ReleaseGateResult(
                False, release_id="release-local", snapshot_id="market-12345678",
                errors=("Pages is temporarily unavailable",), error_category="pages_unavailable",
            )
        return ReleaseGateResult(
            True, release_id="release-local", snapshot_id="market-12345678",
            manifest={"release_id": "release-local"},
        )
    monkeypatch.setattr(scheduled_delivery, "verify_release_for_delivery", gate)

    class FakeLedger:
        def delivery_history(self):
            return []
        def claim_scheduled_brief(self, *_args, **_kwargs):
            return {
                "status": "claimed",
                "notification_key": "scheduled-anchor:taiwan:2026-11-19:morning",
                "pending_recipient_hashes": [],
            }
        def complete_notification_claim(self, *_args, **_kwargs):
            return None
        def record_delivery(self, payload, **_kwargs):
            return payload
        def save(self):
            return None
    monkeypatch.setattr(scheduled_delivery, "EventLedger", FakeLedger)

    captured = {}
    def sender(**kwargs):
        captured.update(kwargs)
        return (TextDeliveryReceipt(
            kwargs["alert_id"], kwargs["release_id"], kwargs["snapshot_id"],
            "recipient-hash", "delivered", message_id=9,
            observation_id=kwargs.get("observation_id", ""),
        ),)
    monkeypatch.setattr(scheduled_delivery, "send_text_briefs_audited", sender)

    scheduled_delivery.send(
        snapshot_path, "pre_open", manifest_path,
        public_url="https://example.test/pages",
        allow_local_snapshot_fallback=True,
        deployment_identity_verified=False,
    )

    text = output.read_text(encoding="utf-8")
    assert len(gate_calls) == 1
    assert captured["target_url"] and "snapshot=" in captured["target_url"]
    assert captured["include_dashboard_button"] is True
    assert "sent=true" in text
    assert "delivery_mode=local_prepared_snapshot_no_pages" in text
    assert "public_release_verified=false" in text
    assert "durable_receipt_verified=true" in text


def test_non_routine_alert_falls_back_without_pages(tmp_path, monkeypatch):
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    snapshot_path.write_text(json.dumps({
        "snapshot_id": "market-12345678",
        "briefing": {
            "notification_eligible": True,
            "slot_context": {"delivery_intent": "notify_candidate"},
        },
    }), encoding="utf-8")
    manifest_path.write_text("{}", encoding="utf-8")

    # Telegram must not depend on Pages: an unverified deployment falls
    # back to the local snapshot instead of blocking delivery.
    scheduled_delivery.send(
        snapshot_path, "pre_open", manifest_path, public_url="https://example.test/pages",
        allow_local_snapshot_fallback=True, deployment_identity_verified=False,
    )

    result = output.read_text(encoding="utf-8")
    assert "reason=public_release_identity_unverified" not in result
    assert "reason=release_gate_blocked" not in result


def test_local_snapshot_fallback_sends_despite_gate_identity_mismatch(
    tmp_path, monkeypatch,
):
    # Telegram must not depend on Pages or the release gate: even a gate
    # identity mismatch falls back to the locally prepared snapshot,
    # text-only without a Pages button.
    snapshot_path = tmp_path / "market.json"
    manifest_path = tmp_path / "release-manifest.json"
    output = tmp_path / "output"
    _patch_ready(monkeypatch, output)
    snapshot_path.write_text(json.dumps({
        "snapshot_id": "market-12345678", "quotes": [], "indices": [],
        "briefing": _routine_report_briefing(),
    }), encoding="utf-8")
    manifest_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        scheduled_delivery, "_scheduled_send_window",
        lambda *_args: (True, "within_delivery_window"),
    )
    monkeypatch.setattr(
        scheduled_delivery, "verify_release_for_delivery", lambda **_kwargs: ReleaseGateResult(
            False, release_id="release-other", snapshot_id="market-12345678",
            errors=("release identity mismatch",), error_category="contract_mismatch",
        ),
    )
    monkeypatch.setattr(
        scheduled_delivery, "event_source_url",
        lambda _event: "https://example.test/original",
    )
    monkeypatch.setattr(scheduled_delivery, "write_event_lock_key", lambda *_args: None)

    class FakeLedger:
        def delivery_history(self):
            return []
        def claim_scheduled_brief(self, *_args, **_kwargs):
            return {
                "status": "claimed",
                "notification_key": "scheduled-anchor:taiwan:2026-11-19:morning",
                "pending_recipient_hashes": [],
            }
        def complete_notification_claim(self, *_args, **_kwargs):
            return None
        def record_delivery(self, payload, **_kwargs):
            return payload
        def save(self):
            return None
    monkeypatch.setattr(scheduled_delivery, "EventLedger", FakeLedger)

    captured = {}
    def sender(**kwargs):
        captured.update(kwargs)
        return (TextDeliveryReceipt(
            kwargs["alert_id"], kwargs["release_id"], kwargs["snapshot_id"],
            "recipient-hash", "delivered", message_id=9,
            observation_id=kwargs.get("observation_id", ""),
        ),)
    monkeypatch.setattr(scheduled_delivery, "send_text_briefs_audited", sender)

    scheduled_delivery.send(
        snapshot_path, "pre_open", manifest_path,
        public_url="https://example.test/pages", allow_local_snapshot_fallback=True,
    )

    text = output.read_text(encoding="utf-8")
    assert captured["target_url"] and "snapshot=" in captured["target_url"]
    assert captured["include_dashboard_button"] is True
    assert "sent=true" in text
    assert "delivery_mode=local_prepared_snapshot_no_pages" in text


def test_delayed_brief_event_anchor_keeps_the_original_scheduled_slot():
    event = scheduled_delivery._briefing_delivery_event(
        {
            "briefing": {
                "notification_eligible": True,
                "scheduled_report": True,
                "market_scope_key": "taiwan",
                "digest_status": "ready",
                "public_short_message": "📊 台股盤前｜加權指數收盤走低",
                "briefing_id": "brief-cross-day-1",
                "slot_context": {
                    "scheduled_slot": "morning",
                    "effective_slot": "pre_open",
                    "slot_date": "2026-09-26",
                },
                "primary_theme": {},
            }
        },
        "pre_open",
    )
    assert event is not None
    assert event["anchor_key"] == "taiwan:2026-09-26:morning"


def test_manual_explicit_resend_bypasses_briefing_gates():
    def snapshot(trigger, reason):
        return {"briefing": {
            "briefing_id": "b1",
            "public_short_message": "📊 台股盤前｜12/18\n加權昨收：38,267",
            "notification_eligible": False,
            "quality_gate": {"passed": False, "reason": "preview_required_fields_missing"},
            "slot_context": {
                "effective_slot": "pre_open", "scheduled_slot": "pre_open",
                "slot_date": "2026-12-18",
                "scheduled_for_at": "2026-12-18T08:45:00+08:00",
                "trigger_kind": trigger, "resolution_reason": reason,
            },
        }}
    manual = snapshot("workflow_dispatch", "manual_explicit_anchor_slot")
    assert scheduled_delivery._manual_resend_context(manual["briefing"]["slot_context"]) is True
    assert _briefing_delivery_event(manual, "pre_open") is not None
    automatic = snapshot("schedule", "scheduled_anchor_on_time")
    assert scheduled_delivery._manual_resend_context(automatic["briefing"]["slot_context"]) is False
    assert _briefing_delivery_event(automatic, "pre_open") is None


def test_delivery_deadline_missing_slot_date_falls_back():
    now = datetime(2026, 12, 18, 13, 0, tzinfo=UTC)
    deadline = scheduled_delivery.scheduled_delivery_deadline("us_premarket", {}, now=now)
    assert deadline > now


def test_manual_us_premarket_non_session_date_anchor_not_unverifiable():
    # Saturday 2026-12-19: no NYSE session, explicit resend before 21:00.
    context = {
        "effective_slot": "us_premarket",
        "scheduled_slot": "us_premarket",
        "slot_date": "2026-12-19",
        "scheduled_for_at": "2026-12-19T21:00:00+08:00",
        "trigger_kind": "workflow_dispatch",
        "resolution_reason": "manual_explicit_anchor_slot",
    }
    before = datetime.fromisoformat("2026-12-19T18:17:00+08:00")
    assert scheduled_delivery._scheduled_send_window("us_premarket", context, before) == (
        True, "manual_explicit_resend_window",
    )
    assert scheduled_delivery.scheduled_send_window_remaining_seconds(
        "us_premarket", context, before,
    ) == 1800
    assert scheduled_delivery.scheduled_delivery_deadline(
        "us_premarket", context, now=before,
    ) == datetime.fromisoformat("2026-12-19T13:30:00+00:00")
    # After the clock anchor the manual waiver still applies.
    after = datetime.fromisoformat("2026-12-19T22:00:00+08:00")
    assert scheduled_delivery._scheduled_send_window("us_premarket", context, after) == (
        True, "manual_explicit_resend_window",
    )
    # Automatic runs on a non-session date stay fail-closed.
    automatic = {**context, "trigger_kind": "schedule",
                 "resolution_reason": "scheduled_anchor_on_time"}
    assert scheduled_delivery._scheduled_send_window(
        "us_premarket", automatic, before,
    ) == (False, "scheduled_anchor_unverifiable")
    # Declared anchor identity is still verified for manual resends.
    wrong = {**context, "scheduled_for_at": "2026-12-19T20:00:00+08:00"}
    assert scheduled_delivery._scheduled_send_window(
        "us_premarket", wrong, before,
    ) == (False, "scheduled_anchor_mismatch")
