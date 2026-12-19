from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from src import telegram_client
from src.telegram_client import (
    alert_mini_app_url,
    canonical_prstk_risk_level,
    canonical_short_message,
    classify_telegram_error,
    format_text_brief,
    is_valid_public_summary,
    mini_app_button,
    mini_app_menu_button,
    send_brief,
    send_briefs,
    send_photo_brief,
    send_text_briefs_audited,
    summarize_deliveries,
    summarize_photo_deliveries,
    summarize_public_message,
    validate_brief,
    versioned_mini_app_url,
)


def test_accepts_60_character_brief():
    validate_brief("測" * 60)


def test_shared_summary_handles_unicode_boundary_without_ellipsis():
    text = canonical_short_message("🟣 FJ 9/10｜" + "事件" * 23)
    assert text
    assert len(text) <= 60
    assert "…" not in text and "..." not in text


def test_classifies_telegram_failures_without_exposing_provider_details():
    assert classify_telegram_error(telegram_client.TelegramError("Bad Request: chat not found")) == "recipient_unavailable"
    assert classify_telegram_error(telegram_client.TelegramTransientError("HTTP 503")) == "temporary_transport"
    assert classify_telegram_error(telegram_client.TelegramError("HTTP 429: too many requests")) == "rate_limited"
    assert classify_telegram_error(telegram_client.TelegramError("Bad Request: malformed payload")) == "telegram_api"


def test_text_brief_hides_internal_risk_grade_and_stays_bounded():
    text = format_text_brief("台指波動觀察｜+2.9%｜等待官方核對", prstk_risk_level="R1")
    assert text.startswith("🟢 ")
    assert all(level not in text for level in ("R0", "R1", "R2", "R3", "R4"))
    assert len(text) <= 60


def test_canonical_short_message_preserves_colour_and_fj_vendor_score_without_risk_token():
    text = canonical_short_message("快訊｜台指波動觀察｜+2.9%｜R2", prstk_risk_level="R2")
    assert text.startswith("🟡 ")
    assert "R2" not in text
    assert len(text) <= 60

    fj = canonical_short_message("🟣 FJ 8/10｜R2｜北韓發射飛行物", prstk_risk_level="R2")
    assert fj.startswith("🟣 FJ 8/10｜")
    assert "R2" not in fj


def test_canonical_short_message_keeps_colour_cue_without_internal_grade():
    for level, icon in (("R0", "🟢"), ("R1", "🟢"), ("R2", "🟡"), ("R3", "🟠"), ("R4", "🔴")):
        text = canonical_short_message(f"{icon} {level}｜市場觀察｜資料待核對", prstk_risk_level=level)
        assert text.startswith(f"{icon} ")
        assert all(code not in text for code in ("R0", "R1", "R2", "R3", "R4"))


def test_public_photo_caption_removes_risk_grade_and_collapses_separators():
    from src.telegram_client import sanitize_public_photo_caption

    assert sanitize_public_photo_caption("🟡 R2｜市場觀察｜資料待核對") == "🟡 市場觀察｜資料待核對"
    assert sanitize_public_photo_caption("R4｜") == "市場資訊待核對"


def test_rejects_over_60_character_brief():
    with pytest.raises(ValueError, match="超過 60 字"):
        validate_brief("測" * 61)


def test_shared_summary_drops_incomplete_source_attribution_without_raw_cut():
    text = canonical_short_message("🟣 FJ 9/10｜據《The...", prstk_risk_level="R2")
    assert text == ""
    assert "據《The" not in text


def test_shared_summary_keeps_complete_event_fact_and_uses_word_boundary():
    text = canonical_short_message(
        "🟣 FJ 8/10｜Federal Reserve announces emergency liquidity support measures",
    )
    assert text.startswith("🟣 FJ 8/10｜Federal Reserve")
    assert len(text) <= 60
    assert "..." not in text
    assert "…" not in text


def test_shared_summary_never_uses_ellipsis_or_second_public_field_separator():
    text = canonical_short_message(
        "🟣 FJ 9/10｜Nscale稱Anthropic合約簽約營收逾千億美元。｜可能影響美股科技股。",
    )
    assert len(text) <= 60
    assert "…" not in text and "..." not in text
    assert text.count("｜") == 1
    assert text.endswith("。")


def test_shared_summary_drops_impact_fragment_when_no_complete_clause_fits():
    text = canonical_short_message(
        "🟣 FJ 10/10｜伊朗：美國攻擊電信和通信基礎設施。｜可能影響油價與美股能源股",
    )
    assert text == "🟣 FJ 10/10｜伊朗：美國攻擊電信和通信基礎設施，可能影響油價與美股能源股"


def test_rejects_blank_brief():
    with pytest.raises(ValueError, match="不可空白"):
        validate_brief("   ")


def test_mini_app_button_uses_telegram_web_app_field():
    assert mini_app_button("https://example.github.io/app/") == {
        "text": "📡 D.iNV Detector",
        "web_app": {"url": "https://example.github.io/app/"},
    }


def test_public_summary_keeps_only_the_structured_scheduled_icon():
    text = canonical_short_message(
        "🟡 📊晨報｜🔴 聯準會公布利率決策。",
        message_kind="scheduled_brief",
    )
    assert text == "📊 晨報｜聯準會公布利率決策。"
    assert text.count("📊") == 1
    assert all(icon not in text[1:] for icon in ("🟡", "🔴"))


def test_public_summary_removes_flags_skin_tones_and_keycap_decorations():
    text = canonical_short_message(
        "🇺🇸 👍🏽 🟡 📊晨報｜🔴 聯準會公布決策。",
        message_kind="scheduled_brief",
    )
    assert text == "📊 晨報｜聯準會公布決策。"
    assert len(text) <= 60


def test_public_summary_rejects_missing_fj_score_and_scheduled_body():
    assert canonical_short_message("FJ 待核對｜資料待核對", message_kind="financialjuice") == ""
    assert canonical_short_message("📊 晨報｜", message_kind="scheduled_brief") == ""
    assert canonical_short_message("聯準會公布決策。", message_kind="scheduled_brief", label="晨報") == "📊 晨報｜聯準會公布決策。"


def test_public_summary_rejects_standalone_fj_transport_fragment():
    assert canonical_short_message(
        "🟣 FJ 8/10｜直播影片", message_kind="financialjuice",
    ) == ""


def test_public_summary_validates_scheduled_shape_and_unknown_kind():
    assert is_valid_public_summary("📊 晨報｜聯準會公布決策。", source="scheduled_brief") is True
    assert is_valid_public_summary("📊 晨報｜🟡 聯準會公布決策。", source="scheduled_brief") is False
    assert is_valid_public_summary("📊 晨報｜聯準會|公布決策。", source="scheduled_brief") is False
    assert canonical_short_message("事件。", message_kind="unknown") == "🟡 事件。"


def test_public_summary_rejects_incomplete_conditional_fj_fact():
    assert canonical_short_message(
        "🟣 FJ 10/10｜聯準會表示如果通膨過熱。", message_kind="financialjuice",
    ) == ""
    accepted = canonical_short_message(
        "🟣 FJ 10/10｜聯準會表示如果通膨過熱，可能延後降息。",
        message_kind="financialjuice",
    )
    assert accepted.startswith("🟣 FJ 10/10｜")


def test_public_summary_keeps_unless_condition_and_consequence_together():
    accepted = canonical_short_message(
        "🟣 FJ 10/10｜除非通膨降溫，否則聯準會可能維持高利率。",
        message_kind="financialjuice",
    )
    assert accepted == "🟣 FJ 10/10｜除非通膨降溫，否則聯準會可能維持高利率。"
    assert canonical_short_message(
        "🟣 FJ 10/10｜除非通膨降溫。",
        message_kind="financialjuice",
    ) == ""


def test_structured_public_fact_preserves_subject_action_object_and_number():
    event = {
        "structured_fact": {
            "subject": "聯準會",
            "action": "表示",
            "object": "將維持高利率",
            "key_numbers": ["4.5%"],
        }
    }
    projection = telegram_client.structured_public_fact(event)
    assert projection["complete"] is True
    assert projection["text"] == "聯準會表示將維持高利率4.5%"


def test_mini_app_button_rejects_non_https_url():
    with pytest.raises(ValueError, match="HTTPS"):
        mini_app_button("http://example.test/app")


def test_versioned_mini_app_url_busts_webview_cache(monkeypatch):
    monkeypatch.setattr("src.telegram_client.time", lambda: 1.234)
    assert versioned_mini_app_url("https://example.github.io/app/") == "https://example.github.io/app/?v=1234"
    assert versioned_mini_app_url("https://example.github.io/app/?menu=1") == "https://example.github.io/app/?menu=1&v=1234"


def test_alert_mini_app_url_targets_published_alert_release_and_snapshot():
    assert alert_mini_app_url(
        "https://example.github.io/app/",
        alert_id="evt-1",
        release_id="rel-2",
        snapshot_id="snap-3",
    ) == "https://example.github.io/app/?alert=evt-1&release=rel-2&snapshot=snap-3&view=event"


def test_alert_mini_app_url_can_target_source_observation():
    target = alert_mini_app_url(
        "https://example.github.io/app/",
        alert_id="evt-1",
        release_id="rel-2",
        snapshot_id="snap-3",
        observation_id="obs-4",
    )
    assert target.endswith("&observation=obs-4")


def test_mini_app_menu_button_uses_persistent_web_app_shape():
    assert mini_app_menu_button("https://example.github.io/app/") == {
        "type": "web_app",
        "text": "📡D.iNV",
        "web_app": {"url": "https://example.github.io/app/"},
    }


def test_configure_mini_app_menus_isolates_unstarted_chat(monkeypatch):
    calls = []
    class Response:
        ok = True
        def __init__(self, chat_id): self.chat_id = chat_id
        def json(self):
            if self.chat_id == "blocked":
                return {"ok": False, "description": "bot was blocked by the user"}
            return {"ok": True}
    def post(url, json, timeout):
        calls.append(json)
        return Response(json.get("chat_id"))
    monkeypatch.setattr("src.telegram_client.requests.post", post)
    results = telegram_client.configure_mini_app_menus(token="t", chat_ids=("ok", "blocked"), mini_app_url="https://example.test")
    assert [item.delivered for item in results] == [True, False]
    assert len(calls) == 3


def test_send_briefs_rejects_empty_recipients():
    with pytest.raises(ValueError):
        send_briefs(token="t", chat_ids=(), text="ok", dashboard_url="https://example.test")


def test_send_brief_rejects_invalid_json_response(monkeypatch):
    class Response:
        ok = True
        status_code = 200
        def json(self): raise ValueError("bad json")
    monkeypatch.setattr("src.telegram_client.requests.post", lambda *args, **kwargs: Response())
    with pytest.raises(telegram_client.TelegramError):
        send_brief(token="t", chat_id="1", text="ok", dashboard_url="https://example.test")


def test_send_brief_uses_alert_deep_link_when_provided(monkeypatch):
    captured = {}

    class Response:
        ok = True
        status_code = 200
        def json(self): return {"ok": True, "result": {"message_id": 1}}

    def post(url, json, timeout):
        captured.update(json)
        return Response()

    monkeypatch.setattr("src.telegram_client.requests.post", post)
    send_brief(
        token="t", chat_id="1", text="ok", dashboard_url="https://example.test",
        target_url="https://example.test/?alert=evt&release=rel&snapshot=snap&view=event",
    )
    assert captured["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"].startswith(
        "https://example.test/?alert=evt&release=rel&snapshot=snap&view=event&v="
    )


def test_send_brief_can_omit_dashboard_button_for_local_only_report(monkeypatch):
    captured = {}

    class Response:
        ok = True
        status_code = 200

        @staticmethod
        def json():
            return {"ok": True, "result": {"message_id": 1}}

    monkeypatch.setattr(
        "src.telegram_client.requests.post",
        lambda url, json, timeout: (captured.update(json) or Response()),
    )
    send_brief(
        token="t", chat_id="1", text="ok", dashboard_url="https://example.test/app",
        include_dashboard_button=False,
    )

    assert "reply_markup" not in captured


def test_send_briefs_delivers_to_each_configured_recipient(monkeypatch):
    calls = []

    class Response:
        ok = True

        @staticmethod
        def json():
            return {"ok": True, "result": {"message_id": 1}}

    def fake_post(url, json, timeout):
        calls.append((url, json["chat_id"]))
        return Response()

    monkeypatch.setattr("src.telegram_client.requests.post", fake_post)
    results = send_briefs(
        token="token",
        chat_ids=("100", "200"),
        text="測試快報",
        dashboard_url="https://example.github.io/app/",
    )

    assert len(results) == 2
    assert all(result.delivered for result in results)
    assert [chat_id for _, chat_id in calls] == ["100", "200"]


def test_send_briefs_keeps_other_recipients_running_when_one_has_not_started_bot(monkeypatch):
    class Response:
        def __init__(self, chat_id):
            self.ok = chat_id != "missing"

        def json(self):
            if self.ok:
                return {"ok": True, "result": {"message_id": 1}}
            return {"ok": False, "description": "Bad Request: chat not found"}

    monkeypatch.setattr(
        "src.telegram_client.requests.post",
        lambda url, json, timeout: Response(json["chat_id"]),
    )

    results = send_briefs(
        token="token",
        chat_ids=("available", "missing", "also-available"),
        text="市場快報",
        dashboard_url="https://example.github.io/app/",
    )

    assert [result.delivered for result in results] == [True, False, True]
    assert results[1].error == "Bad Request: chat not found"


def test_send_brief_retries_temporary_connection_reset(monkeypatch):
    calls = 0

    class Response:
        ok = True
        status_code = 200

        @staticmethod
        def json():
            return {"ok": True, "result": {"message_id": 7}}

    def fake_post(url, json, timeout):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise requests.ConnectionError("connection reset")
        return Response()

    monkeypatch.setattr("src.telegram_client.requests.post", fake_post)
    monkeypatch.setattr("src.telegram_client.sleep", lambda _: None)

    result = send_brief(
        token="token",
        chat_id="100",
        text="測試快報",
        dashboard_url="https://example.github.io/app/",
    )

    assert result.message_id == 7
    assert calls == 3


def test_send_briefs_records_temporary_failure_without_stopping_other_recipients(monkeypatch):
    class Response:
        ok = True
        status_code = 200

        @staticmethod
        def json():
            return {"ok": True, "result": {"message_id": 1}}

    def fake_post(url, json, timeout):
        if json["chat_id"] == "offline":
            raise requests.ConnectionError("connection reset")
        return Response()

    monkeypatch.setattr("src.telegram_client.requests.post", fake_post)
    monkeypatch.setattr("src.telegram_client.sleep", lambda _: None)

    results = send_briefs(
        token="token",
        chat_ids=("online", "offline", "also-online"),
        text="測試快報",
        dashboard_url="https://example.github.io/app/",
    )

    assert [result.delivered for result in results] == [True, False, True]
    assert "temporary delivery failure" in (results[1].error or "")


def test_send_briefs_retries_only_failed_recipient(monkeypatch):
    calls = []

    class Response:
        ok = True
        status_code = 200

        @staticmethod
        def json():
            return {"ok": True, "result": {"message_id": 8}}

    def fake_post(url, json, timeout):
        calls.append(json["chat_id"])
        if json["chat_id"] == "offline" and calls.count("offline") <= 3:
            raise requests.ConnectionError("connection reset")
        return Response()

    monkeypatch.setattr("src.telegram_client.requests.post", fake_post)
    monkeypatch.setattr("src.telegram_client.sleep", lambda _: None)
    results = send_briefs(token="token", chat_ids=("online", "offline"), text="測試訊息", dashboard_url="https://example.test/app")

    assert [item.delivered for item in results] == [True, True]
    assert calls.count("online") == 1
    assert calls.count("offline") == 4
    summary = summarize_deliveries(results)
    assert (summary.delivered_count, summary.failed_count) == (2, 0)


def test_send_briefs_supports_multiple_bounded_recipient_retry_rounds(monkeypatch):
    calls = 0

    class Response:
        ok = True
        status_code = 200

        @staticmethod
        def json():
            return {"ok": True, "result": {"message_id": 10}}

    def fake_post(url, json, timeout):
        nonlocal calls
        calls += 1
        # The initial send_brief cycle uses three attempts.  The first
        # recipient-scoped retry also fails; the second one succeeds.
        if calls <= 4:
            raise requests.ConnectionError("connection reset")
        return Response()

    monkeypatch.setenv("TELEGRAM_FAILED_RECIPIENT_RETRIES", "2")
    monkeypatch.setattr("src.telegram_client.requests.post", fake_post)
    monkeypatch.setattr("src.telegram_client.sleep", lambda _: None)

    results = send_briefs(
        token="token",
        chat_ids=("offline-then-online",),
        text="測試訊息",
        dashboard_url="https://example.test/app",
    )

    assert results[0].delivered
    assert calls == 5


def test_send_briefs_can_disable_recipient_scoped_retry(monkeypatch):
    calls = 0

    def fake_post(url, json, timeout):
        nonlocal calls
        calls += 1
        raise requests.ConnectionError("connection reset")

    monkeypatch.setenv("TELEGRAM_FAILED_RECIPIENT_RETRIES", "0")
    monkeypatch.setattr("src.telegram_client.requests.post", fake_post)
    monkeypatch.setattr("src.telegram_client.sleep", lambda _: None)

    results = send_briefs(
        token="token",
        chat_ids=("offline",),
        text="測試訊息",
        dashboard_url="https://example.test/app",
    )

    assert not results[0].delivered
    assert calls == 3


def test_send_brief_honors_telegram_retry_after(monkeypatch):
    sleeps = []
    calls = 0

    class Response:
        def __init__(self, status_code):
            self.status_code = status_code
            self.ok = status_code == 200

        def json(self):
            if self.status_code == 429:
                return {"ok": False, "parameters": {"retry_after": 7}}
            return {"ok": True, "result": {"message_id": 9}}

    def fake_post(url, json, timeout):
        nonlocal calls
        calls += 1
        return Response(429 if calls == 1 else 200)

    monkeypatch.setattr("src.telegram_client.requests.post", fake_post)
    monkeypatch.setattr("src.telegram_client.sleep", sleeps.append)
    result = send_brief(token="token", chat_id="100", text="測試訊息", dashboard_url="https://example.test/app")
    assert result.message_id == 9
    assert sleeps == [7]


def test_public_summary_handles_zero_limit_and_invalid_risk_level():
    assert summarize_public_message("事件。", limit=0) == ""
    assert canonical_short_message("事件。", prstk_risk_level="not-a-risk") == "🟡 事件。"


def test_canonical_risk_level_reads_nested_legacy_and_safe_defaults():
    assert canonical_prstk_risk_level(None) == "R2"
    assert canonical_prstk_risk_level({"prstk_risk": {"prstk_risk_level": "R4"}}) == "R4"
    assert canonical_prstk_risk_level({"prstk_risk_level": "R1"}) == "R1"
    assert canonical_prstk_risk_level({"risk_level": "warning"}) == "R3"
    assert canonical_prstk_risk_level({"risk_level": "unknown"}) == "R2"


@pytest.mark.parametrize(
    "fact",
    ["", "…", "https://example.test/story", "直播影片", "🟣", "事件—."],
)
def test_financialjuice_fact_gate_rejects_transport_and_incomplete_fragments(fact):
    assert telegram_client._is_usable_financialjuice_fact(fact) is False


def test_public_summary_validator_rejects_transport_noise_and_bad_fj_shapes():
    assert is_valid_public_summary("這是一段……", source="") is False
    assert is_valid_public_summary("資訊 https://example.test", source="") is False
    assert is_valid_public_summary("市場觀察", source="") is False
    assert is_valid_public_summary("🟣 FJ 9/10｜事件｜另一段", source="financialjuice") is False
    assert is_valid_public_summary("🟣 FJ 9/10｜市場觀察", source="financialjuice") is False
    assert is_valid_public_summary("🟣 FJ 9/10｜🟣", source="financialjuice") is False
    assert is_valid_public_summary("🟣 FJ 9/10｜事件：", source="financialjuice") is False


def test_audited_text_delivery_records_success_and_failure_without_fail_fast(monkeypatch):
    def fake_send_brief(**kwargs):
        if kwargs["chat_id"] == "offline":
            raise requests.ConnectionError("connection reset")
        return telegram_client.TelegramResult(message_id=42)

    monkeypatch.setattr("src.telegram_client.send_brief", fake_send_brief)
    receipts = send_text_briefs_audited(
        token="token",
        chat_ids=("online", "offline"),
        text="市場事件。",
        dashboard_url="https://example.test/app",
        alert_id="alert",
        release_id="release",
        snapshot_id="snapshot",
    )
    assert [item.status for item in receipts] == ["delivered", "failed"]
    assert receipts[0].message_id == 42
    assert receipts[1].error_class == "temporary_transport"


def test_audited_snapshot_publication_and_confirmation_are_distinct(monkeypatch):
    calls = []

    def snapshot_link(chat_id):
        calls.append(("publish", chat_id))
        if chat_id == "blocked":
            raise OSError("publication unavailable")
        return "https://example.test/app/notification/verified"

    def send(**kwargs):
        calls.append(("send", kwargs["chat_id"]))
        if kwargs["chat_id"] == "online":
            assert kwargs["snapshot_url"] == "https://example.test/app/notification/verified"
        else:
            # Pages publication failure must not block Telegram.
            assert kwargs["snapshot_url"] is None
        return telegram_client.TelegramResult(message_id=42, sent_at=1796817750)

    def confirm(chat_id, sent_at):
        calls.append(("confirm", chat_id, sent_at))
        raise OSError("confirmation unavailable")

    monkeypatch.setattr(telegram_client, "send_brief", send)
    blocked, delivered = send_text_briefs_audited(
        token="fake", chat_ids=("blocked", "online"), text="市場事件。",
        dashboard_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot",
        snapshot_link=snapshot_link, confirm_snapshot=confirm,
    )
    assert calls == [
        ("publish", "blocked"), ("send", "blocked"),
        ("publish", "online"), ("send", "online"), ("confirm", "online", 1796817750),
    ]
    assert blocked.status == "delivered" and blocked.snapshot_error == "snapshot_publication_failed"
    assert delivered.status == "delivered" and delivered.message_id == 42
    assert delivered.snapshot_error == "snapshot_confirmation_failed"


def test_audited_fj_sender_preserves_producer_selected_summary(monkeypatch):
    captured = {}

    def fake_send_brief(**kwargs):
        captured.update(kwargs)
        return telegram_client.TelegramResult(message_id=7)

    monkeypatch.setattr("src.telegram_client.send_brief", fake_send_brief)
    text = "🟣 FJ 9/10｜標普500近350家公司下跌；聯準會決策前避險；10年債殖利率觸5%。"
    receipts = send_text_briefs_audited(
        token="token", chat_ids=("online",), text=text,
        dashboard_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", message_kind="financialjuice",
    )
    assert receipts[0].status == "delivered"
    assert captured["text"] == text


def test_guarded_delivery_reserves_once_then_persists_telegram_message(monkeypatch):
    transitions = []
    monkeypatch.setattr(
        "src.telegram_delivery_guard.reserve_and_start",
        lambda **kwargs: telegram_client_guard_reservation(True, "sending", "attempt-1"),
    )
    monkeypatch.setattr(
        "src.telegram_delivery_guard.record_result",
        lambda **kwargs: transitions.append(kwargs) or kwargs["status"],
    )

    class Response:
        status_code = 200
        ok = True

        def json(self):
            return {"ok": True, "result": {"message_id": 42}}

    calls = []
    monkeypatch.setattr("src.telegram_client.requests.post", lambda *args, **kwargs: calls.append(kwargs) or Response())
    receipts = send_text_briefs_audited(
        token="token", chat_ids=("1001",), text="市場事件已確認。",
        dashboard_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="event-key",
    )

    assert len(calls) == 1
    assert [item["status"] for item in transitions] == ["delivered"]
    assert transitions[0]["attempt_id"] == "attempt-1"
    assert receipts[0].status == "delivered"
    assert receipts[0].message_id == 42


def test_guarded_delivery_fails_closed_when_guard_is_not_configured(monkeypatch):
    monkeypatch.delenv("RECEIPT_CALLBACK_URL", raising=False)
    telegram_calls = []
    monkeypatch.setattr("src.telegram_client.requests.post", lambda *args, **kwargs: telegram_calls.append(args))
    receipts = send_text_briefs_audited(
        token="token", chat_ids=("1001",), text="市場事件已確認。",
        dashboard_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="event-key",
    )
    assert telegram_calls == []
    assert receipts[0].status == "failed"
    assert receipts[0].error_class == "delivery_guard_not_configured"


def test_send_briefs_cannot_bypass_required_guard_with_missing_key(monkeypatch):
    monkeypatch.setenv("TELEGRAM_DELIVERY_GUARD_REQUIRED", "true")
    telegram_calls = []
    monkeypatch.setattr("src.telegram_client.requests.post", lambda *args, **kwargs: telegram_calls.append(args))

    deliveries = send_briefs(
        token="token", chat_ids=("1001",), text="市場事件已確認。",
        dashboard_url="https://example.test/app",
    )

    assert telegram_calls == []
    assert len(deliveries) == 1
    assert deliveries[0].delivered is False
    assert "notification key is missing" in (deliveries[0].error or "")


def test_production_guard_rejects_missing_notification_key_before_telegram(monkeypatch):
    monkeypatch.setenv("TELEGRAM_DELIVERY_GUARD_REQUIRED", "true")
    telegram_calls = []
    monkeypatch.setattr("src.telegram_client.requests.post", lambda *args, **kwargs: telegram_calls.append(args))
    receipts = send_text_briefs_audited(
        token="token", chat_ids=("1001",), text="市場事件已確認。",
        dashboard_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot",
    )
    assert telegram_calls == []
    assert receipts[0].status == "failed"
    assert receipts[0].error_class == "delivery_guard_notification_key_missing"


def test_guarded_ambiguous_telegram_timeout_is_unknown_and_never_retried(monkeypatch):
    from src.telegram_delivery_guard import GuardReservation

    recorded = []
    monkeypatch.setattr(
        "src.telegram_delivery_guard.reserve_and_start",
        lambda **kwargs: GuardReservation(True, "sending", "attempt-1"),
    )
    monkeypatch.setattr(
        "src.telegram_delivery_guard.record_result",
        lambda **kwargs: recorded.append(kwargs) or kwargs["status"],
    )
    calls = []

    def timeout(*_args, **_kwargs):
        calls.append(1)
        raise requests.Timeout("response lost")

    monkeypatch.setattr("src.telegram_client.requests.post", timeout)
    receipts = send_text_briefs_audited(
        token="token", chat_ids=("1001",), text="市場事件已確認。",
        dashboard_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="event-key",
    )
    assert len(calls) == 1
    assert recorded[0]["status"] == "delivery_unknown"
    assert receipts[0].status == "delivery_unknown"


def test_guarded_telegram_429_retries_once_after_explicit_retry_after(monkeypatch):
    from datetime import datetime

    from src.telegram_delivery_guard import GuardReservation

    recorded = []
    attempt_number = [0]

    def reserve(**_kwargs):
        attempt_number[0] += 1
        return GuardReservation(True, "sending", f"attempt-{attempt_number[0]}")

    monkeypatch.setattr(
        "src.telegram_delivery_guard.reserve_and_start",
        reserve,
    )
    monkeypatch.setattr(
        "src.telegram_delivery_guard.record_result",
        lambda **kwargs: recorded.append(kwargs) or kwargs["status"],
    )

    class RateLimited:
        ok = False
        status_code = 429

        @staticmethod
        def json():
            return {"ok": False, "error_code": 429, "parameters": {"retry_after": 7}}

    class Accepted:
        ok = True
        status_code = 200

        @staticmethod
        def json():
            return {"ok": True, "result": {"message_id": 77}}

    calls = []

    def post(*args, **kwargs):
        calls.append(args)
        return RateLimited() if len(calls) == 1 else Accepted()

    monkeypatch.setattr("src.telegram_client.requests.post", post)
    delays = []
    monkeypatch.setattr("src.telegram_client.sleep", delays.append)
    receipts = send_text_briefs_audited(
        token="token", chat_ids=("1001",), text="市場事件已確認。",
        dashboard_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="event-key",
    )

    assert len(calls) == 2
    assert delays and 6 <= delays[0] <= 7
    assert [item["status"] for item in recorded] == ["retryable_failed", "delivered"]
    assert recorded[0]["status"] == "retryable_failed"
    assert isinstance(recorded[0]["retry_after_at"], datetime)
    assert receipts[0].status == "delivered"
    assert receipts[0].message_id == 77


def test_guarded_photo_429_retries_once_after_explicit_retry_after(monkeypatch, tmp_path):
    from src.telegram_delivery_guard import GuardReservation

    image = tmp_path / "image.png"
    image.write_bytes(b"png")
    attempt_number = [0]
    recorded = []

    def reserve(**_kwargs):
        attempt_number[0] += 1
        return GuardReservation(True, "sending", f"photo-attempt-{attempt_number[0]}")

    monkeypatch.setattr("src.telegram_delivery_guard.reserve_and_start", reserve)
    monkeypatch.setattr(
        "src.telegram_delivery_guard.record_result",
        lambda **kwargs: recorded.append(kwargs) or kwargs["status"],
    )

    class RateLimited:
        ok = False
        status_code = 429

        @staticmethod
        def json():
            return {"ok": False, "error_code": 429, "parameters": {"retry_after": 7}}

    class Accepted:
        ok = True
        status_code = 200

        @staticmethod
        def json():
            return {"ok": True, "result": {"message_id": 78}}

    calls = []

    def post(*args, **kwargs):
        calls.append((args, kwargs))
        return RateLimited() if len(calls) == 1 else Accepted()

    monkeypatch.setattr("src.telegram_client.requests.post", post)
    delays = []
    monkeypatch.setattr("src.telegram_client.sleep", delays.append)
    receipt = send_photo_brief(
        token="token", chat_id="1001", caption="事件已確認", photo_path=image,
        mini_app_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="photo-event",
        telegram_file_id="cached-photo",
    )

    assert len(calls) == 2
    assert delays and 6 <= delays[0] <= 7
    assert [item["status"] for item in recorded] == ["retryable_failed", "delivered"]
    assert receipt.status == "delivered"
    assert receipt.message_id == 78
    assert receipt.telegram_file_id == "cached-photo"


def test_guarded_photo_ambiguous_timeout_is_not_retried(monkeypatch, tmp_path):
    from src.telegram_delivery_guard import GuardReservation

    image = tmp_path / "image.png"
    image.write_bytes(b"png")
    recorded = []
    monkeypatch.setattr(
        "src.telegram_delivery_guard.reserve_and_start",
        lambda **kwargs: GuardReservation(True, "sending", "photo-attempt"),
    )
    monkeypatch.setattr(
        "src.telegram_delivery_guard.record_result",
        lambda **kwargs: recorded.append(kwargs) or kwargs["status"],
    )
    calls = []

    def timeout(*args, **kwargs):
        calls.append(args)
        raise requests.Timeout("response lost")

    monkeypatch.setattr("src.telegram_client.requests.post", timeout)
    receipt = send_photo_brief(
        token="token", chat_id="1001", caption="事件已確認", photo_path=image,
        mini_app_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="photo-event",
    )

    assert len(calls) == 1
    assert recorded[0]["status"] == "delivery_unknown"
    assert receipt.status == "delivery_unknown"


def test_production_photo_guard_rejects_missing_key_before_telegram(monkeypatch, tmp_path):
    image = tmp_path / "image.png"
    image.write_bytes(b"png")
    monkeypatch.setenv("TELEGRAM_DELIVERY_GUARD_REQUIRED", "true")
    calls = []
    monkeypatch.setattr("src.telegram_client.requests.post", lambda *args, **kwargs: calls.append(args))
    receipt = send_photo_brief(
        token="token", chat_id="1001", caption="事件已確認", photo_path=image,
        mini_app_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot",
    )
    assert calls == []
    assert receipt.status == "failed"
    assert receipt.error_class == "delivery_guard_notification_key_missing"


def telegram_client_guard_reservation(allowed, status, attempt_id):
    from src.telegram_delivery_guard import GuardReservation

    return GuardReservation(allowed, status, attempt_id)


def test_audited_text_delivery_rejects_empty_recipients_and_bad_summary_normalizes_invalid_risk(monkeypatch):
    with pytest.raises(ValueError, match="recipient list"):
        send_text_briefs_audited(
            token="token", chat_ids=(), text="事件。", dashboard_url="https://example.test",
            alert_id="a", release_id="r", snapshot_id="s",
        )
    # Invalid risk level is normalized to R2 at the last mile instead of
    # killing the report (PR #1285 dismantled that gate).
    response = Mock(ok=True, status_code=200)
    response.json.return_value = {"ok": True, "result": {"message_id": 7}}
    monkeypatch.setattr("src.telegram_client.requests.post", Mock(return_value=response))
    receipt, = send_text_briefs_audited(
        token="token", chat_ids=("1",), text="事件。", dashboard_url="https://example.test",
        alert_id="a", release_id="r", snapshot_id="s", prstk_risk_level="bad",
    )
    assert receipt.status == "delivered"
    assert receipt.prstk_risk_level == "R2"
    with pytest.raises(ValueError, match="不完整"):
        send_text_briefs_audited(
            token="token", chat_ids=("1",), text="📊 晨報｜", dashboard_url="https://example.test",
            alert_id="a", release_id="r", snapshot_id="s", message_kind="scheduled_brief",
        )


def test_photo_delivery_handles_caption_request_and_json_failures(monkeypatch):
    photo = Path("site/assets/hero-prism-cover.png")
    with pytest.raises(ValueError, match="1-40"):
        send_photo_brief(
            token="token", chat_id="1", caption="x" * 41, photo_path=photo,
            mini_app_url="https://example.test/app", alert_id="a", release_id="r", snapshot_id="s",
        )

    def request_error(*args, **kwargs):
        raise requests.ConnectionError("connection reset")

    monkeypatch.setattr("src.telegram_client.requests.post", request_error)
    monkeypatch.setattr("src.telegram_client.sleep", lambda _: None)
    failed_transport = send_photo_brief(
        token="token", chat_id="1", caption="事件", photo_path=photo,
        mini_app_url="https://example.test/app", alert_id="a", release_id="r", snapshot_id="s",
    )
    assert failed_transport.status == "failed"
    assert failed_transport.error_class == "temporary_transport"

    class BadJsonResponse:
        ok = True
        status_code = 200

        @staticmethod
        def json():
            raise ValueError("bad json")

    monkeypatch.setattr("src.telegram_client.requests.post", lambda *args, **kwargs: BadJsonResponse())
    failed_json = send_photo_brief(
        token="token", chat_id="1", caption="事件", photo_path=photo,
        mini_app_url="https://example.test/app", alert_id="a", release_id="r", snapshot_id="s",
    )
    assert failed_json.status == "failed"
    assert failed_json.error_class == "telegram_api"


def test_photo_delivery_handles_retry_after_json_failure_and_summary(monkeypatch):
    calls = 0

    class Response:
        ok = True

        def __init__(self, status_code):
            self.status_code = status_code

        def json(self):
            if self.status_code == 429:
                raise ValueError("bad retry metadata")
            return {"ok": True, "result": {"message_id": 8}}

    def fake_post(*args, **kwargs):
        nonlocal calls
        calls += 1
        return Response(429 if calls == 1 else 200)

    monkeypatch.setattr("src.telegram_client.requests.post", fake_post)
    monkeypatch.setattr("src.telegram_client.sleep", lambda _: None)
    delivered = send_photo_brief(
        token="token", chat_id="1", caption="事件", photo_path=Path("site/assets/hero-prism-cover.png"),
        mini_app_url="https://example.test/app", alert_id="a", release_id="r", snapshot_id="s",
    )
    assert delivered.status == "delivered"
    assert calls == 2
    summary = summarize_photo_deliveries([
        delivered,
        telegram_client.PhotoDeliveryReceipt("a", "r", "s", "failed-hash", "failed"),
    ])
    assert (summary.delivered_count, summary.failed_count) == (1, 1)
    assert summary.any_delivered


@pytest.mark.parametrize(
    ("guard_status", "message_id", "expected_status", "expected_error"),
    [
        ("delivered", 91, "delivered", None),
        ("sending", None, "delivery_unknown", "delivery_guard_sending"),
        ("delivery_unknown", None, "delivery_unknown", "delivery_guard_delivery_unknown"),
        ("blocked", None, "failed", "delivery_guard_blocked"),
    ],
)
def test_guarded_text_respects_existing_recipient_state(
    monkeypatch, guard_status, message_id, expected_status, expected_error,
):
    from src.telegram_delivery_guard import GuardReservation

    monkeypatch.setattr(
        "src.telegram_delivery_guard.reserve_and_start",
        lambda **_kwargs: GuardReservation(False, guard_status, message_id=message_id),
    )
    telegram_calls = []
    monkeypatch.setattr(
        "src.telegram_client.requests.post",
        lambda *args, **kwargs: telegram_calls.append(args),
    )

    def unexpected_snapshot_call(*_args):
        pytest.fail("a guarded replay must not publish or confirm a snapshot")

    receipt, = send_text_briefs_audited(
        token="token", chat_ids=("1001",), text="市場事件已確認。",
        dashboard_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="event-key",
        snapshot_link=unexpected_snapshot_call, confirm_snapshot=unexpected_snapshot_call,
    )

    assert telegram_calls == []
    assert receipt.status == expected_status
    assert receipt.error_class == expected_error
    assert receipt.message_id == message_id


def test_guarded_text_sends_anyway_when_snapshot_cannot_publish(monkeypatch):
    from src.telegram_delivery_guard import GuardReservation

    monkeypatch.setattr(
        "src.telegram_delivery_guard.reserve_and_start",
        lambda **_kwargs: GuardReservation(True, "sending", "attempt-1"),
    )
    records = []
    monkeypatch.setattr(
        "src.telegram_delivery_guard.record_result",
        lambda **kwargs: records.append(kwargs) or kwargs["status"],
    )
    response = Mock(ok=True, status_code=200)
    response.json.return_value = {"ok": True, "result": {"message_id": 42}}
    monkeypatch.setattr("src.telegram_client.requests.post", Mock(return_value=response))

    def unavailable(_chat_id):
        raise OSError("snapshot service unavailable")

    receipt, = send_text_briefs_audited(
        token="fixture", chat_ids=("1001",), text="市場事件已確認。",
        dashboard_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="event-key",
        snapshot_link=unavailable,
    )
    assert len(records) == 1 and records[0]["status"] == "delivered"
    assert receipt.status == "delivered" and receipt.snapshot_error == "snapshot_publication_failed"


@pytest.mark.parametrize(
    ("status_code", "ok", "payload", "json_error", "expected_status", "expected_error"),
    [
        (200, True, None, True, "delivery_unknown", "delivery_unknown"),
        (429, False, {"ok": False, "error_code": 429}, False, "failed", "terminal_failed"),
        (503, False, {"ok": False}, False, "delivery_unknown", "delivery_unknown"),
        (400, False, {"ok": False}, False, "failed", "terminal_failed"),
        (200, True, {"ok": True, "result": {}}, False, "delivery_unknown", "delivery_unknown"),
    ],
)
def test_guarded_text_classifies_telegram_uncertainty_without_replay(
    monkeypatch, status_code, ok, payload, json_error, expected_status, expected_error,
):
    from src.telegram_delivery_guard import GuardReservation

    monkeypatch.setattr(
        "src.telegram_delivery_guard.reserve_and_start",
        lambda **_kwargs: GuardReservation(True, "sending", "attempt-1"),
    )
    recorded = []
    monkeypatch.setattr(
        "src.telegram_delivery_guard.record_result",
        lambda **kwargs: recorded.append(kwargs) or kwargs["status"],
    )

    class Response:
        def __init__(self):
            self.status_code = status_code
            self.ok = ok

        def json(self):
            if json_error:
                raise ValueError("invalid Telegram JSON")
            return payload

    telegram_calls = []
    monkeypatch.setattr(
        "src.telegram_client.requests.post",
        lambda *args, **kwargs: telegram_calls.append(args) or Response(),
    )
    receipt, = send_text_briefs_audited(
        token="token", chat_ids=("1001",), text="市場事件已確認。",
        dashboard_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="event-key",
    )

    assert len(telegram_calls) == 1
    assert len(recorded) == 1
    assert recorded[0]["status"] == expected_error
    assert receipt.status == expected_status
    assert receipt.error_class == expected_error


@pytest.mark.parametrize("persistence_mode", ["exception", "unconfirmed"])
def test_guarded_text_success_without_durable_receipt_is_unknown_and_not_retried(
    monkeypatch, persistence_mode,
):
    from src.telegram_delivery_guard import DeliveryGuardError, GuardReservation

    monkeypatch.setattr(
        "src.telegram_delivery_guard.reserve_and_start",
        lambda **_kwargs: GuardReservation(True, "sending", "attempt-1"),
    )
    if persistence_mode == "exception":
        def fail_record(**_kwargs):
            raise DeliveryGuardError("delivery_guard_transport_unknown")

        monkeypatch.setattr("src.telegram_delivery_guard.record_result", fail_record)
    else:
        monkeypatch.setattr("src.telegram_delivery_guard.record_result", lambda **_kwargs: "sending")

    class Accepted:
        status_code = 200
        ok = True

        @staticmethod
        def json():
            return {"ok": True, "result": {"message_id": 42}}

    telegram_calls = []
    monkeypatch.setattr(
        "src.telegram_client.requests.post",
        lambda *args, **kwargs: telegram_calls.append(args) or Accepted(),
    )
    receipt, = send_text_briefs_audited(
        token="token", chat_ids=("1001",), text="市場事件已確認。",
        dashboard_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="event-key",
    )

    assert len(telegram_calls) == 1
    assert receipt.status == "delivery_unknown"
    assert receipt.error_class == "delivery_result_persistence_unknown"


def test_guarded_text_does_not_retry_rate_limit_after_deadline(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from src.telegram_delivery_guard import GuardReservation

    monkeypatch.setattr(
        "src.telegram_delivery_guard.reserve_and_start",
        lambda **_kwargs: GuardReservation(True, "sending", "attempt-1"),
    )
    recorded = []
    monkeypatch.setattr(
        "src.telegram_delivery_guard.record_result",
        lambda **kwargs: recorded.append(kwargs) or kwargs["status"],
    )

    class RateLimited:
        status_code = 429
        ok = False

        @staticmethod
        def json():
            return {"ok": False, "error_code": 429, "parameters": {"retry_after": 60}}

    telegram_calls = []
    monkeypatch.setattr(
        "src.telegram_client.requests.post",
        lambda *args, **kwargs: telegram_calls.append(args) or RateLimited(),
    )
    delays = []
    monkeypatch.setattr("src.telegram_client.sleep", delays.append)
    receipt, = send_text_briefs_audited(
        token="token", chat_ids=("1001",), text="市場事件已確認。",
        dashboard_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="event-key",
        delivery_deadline=datetime.now(UTC) + timedelta(seconds=5),
    )

    assert len(telegram_calls) == 1
    assert delays == []
    assert recorded[0]["status"] == "retryable_failed"
    assert receipt.status == "failed"


@pytest.mark.parametrize(
    ("guard_status", "expected_status"),
    [("delivered", "delivered"), ("delivery_unknown", "delivery_unknown"), ("blocked", "failed")],
)
def test_guarded_photo_respects_existing_recipient_state(
    monkeypatch, tmp_path, guard_status, expected_status,
):
    from src.telegram_delivery_guard import GuardReservation

    image = tmp_path / "image.png"
    image.write_bytes(b"png")
    monkeypatch.setattr(
        "src.telegram_delivery_guard.reserve_and_start",
        lambda **_kwargs: GuardReservation(False, guard_status, message_id=92),
    )
    telegram_calls = []
    monkeypatch.setattr(
        "src.telegram_client.requests.post",
        lambda *args, **kwargs: telegram_calls.append(args),
    )

    receipt = send_photo_brief(
        token="token", chat_id="1001", caption="事件已確認", photo_path=image,
        mini_app_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="photo-event",
    )

    assert telegram_calls == []
    assert receipt.status == expected_status
    assert receipt.message_id == 92


@pytest.mark.parametrize(
    ("status_code", "ok", "payload", "json_error", "expected_status", "expected_error"),
    [
        (200, True, None, True, "delivery_unknown", "delivery_unknown"),
        (429, False, {"ok": False, "error_code": 429}, False, "failed", "terminal_failed"),
        (503, False, {"ok": False}, False, "delivery_unknown", "delivery_unknown"),
        (400, False, {"ok": False}, False, "failed", "terminal_failed"),
        (200, True, {"ok": True, "result": {}}, False, "delivery_unknown", "delivery_unknown"),
    ],
)
def test_guarded_photo_classifies_telegram_uncertainty_without_replay(
    monkeypatch, tmp_path, status_code, ok, payload, json_error, expected_status, expected_error,
):
    from src.telegram_delivery_guard import GuardReservation

    image = tmp_path / "image.png"
    image.write_bytes(b"png")
    monkeypatch.setattr(
        "src.telegram_delivery_guard.reserve_and_start",
        lambda **_kwargs: GuardReservation(True, "sending", "attempt-1"),
    )
    recorded = []
    monkeypatch.setattr(
        "src.telegram_delivery_guard.record_result",
        lambda **kwargs: recorded.append(kwargs) or kwargs["status"],
    )

    class Response:
        def __init__(self):
            self.status_code = status_code
            self.ok = ok

        def json(self):
            if json_error:
                raise ValueError("invalid Telegram JSON")
            return payload

    telegram_calls = []
    monkeypatch.setattr(
        "src.telegram_client.requests.post",
        lambda *args, **kwargs: telegram_calls.append(args) or Response(),
    )
    receipt = send_photo_brief(
        token="token", chat_id="1001", caption="事件已確認", photo_path=image,
        mini_app_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="photo-event",
    )

    assert len(telegram_calls) == 1
    assert len(recorded) == 1
    assert recorded[0]["status"] == expected_error
    assert receipt.status == expected_status
    assert receipt.error_class == expected_error


def test_guarded_photo_success_with_unconfirmed_receipt_is_unknown_and_not_retried(monkeypatch, tmp_path):
    from src.telegram_delivery_guard import GuardReservation

    image = tmp_path / "image.png"
    image.write_bytes(b"png")
    monkeypatch.setattr(
        "src.telegram_delivery_guard.reserve_and_start",
        lambda **_kwargs: GuardReservation(True, "sending", "attempt-1"),
    )
    monkeypatch.setattr("src.telegram_delivery_guard.record_result", lambda **_kwargs: "sending")

    class Accepted:
        status_code = 200
        ok = True

        @staticmethod
        def json():
            return {"ok": True, "result": {"message_id": 43}}

    telegram_calls = []
    monkeypatch.setattr(
        "src.telegram_client.requests.post",
        lambda *args, **kwargs: telegram_calls.append(args) or Accepted(),
    )
    receipt = send_photo_brief(
        token="token", chat_id="1001", caption="事件已確認", photo_path=image,
        mini_app_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", notification_key="photo-event",
    )

    assert len(telegram_calls) == 1
    assert receipt.status == "delivery_unknown"
    assert receipt.error_class == "delivery_result_persistence_unknown"


@pytest.mark.parametrize("sender_name", ["send_brief", "_send_brief_once"])
@pytest.mark.parametrize("slot", ["morning", "pre_open", "post_close", "us_premarket"])
def test_brief_keyboard_opens_app_deep_link_not_plain_snapshot(monkeypatch, sender_name, slot):
    """All four scheduled reports: button opens the app layout for the
    exact alert/release/snapshot, never the plain-text snapshot page."""
    from unittest.mock import Mock

    from src import telegram_client

    live_url = "https://example.test/app/"
    plain_snapshot_url = "https://example.test/app/notification/verified"
    target_url = (
        f"{live_url}?alert={slot}-alert&release=release-1"
        f"&snapshot=snapshot-1&view=event"
    )
    response = Mock(ok=True, status_code=200)
    response.json.return_value = {"ok": True, "result": {"message_id": 42, "date": 1796817750}}
    post = Mock(return_value=response)
    monkeypatch.setattr(telegram_client.requests, "post", post)
    getattr(telegram_client, sender_name)(
        token="token", chat_id="chat", text="快報", dashboard_url=live_url,
        target_url=target_url, snapshot_url=plain_snapshot_url,
    )
    post.assert_called_once()
    result = post.call_args.kwargs["json"]["reply_markup"]
    button_url = result["inline_keyboard"][0][0]["web_app"]["url"]
    assert button_url.startswith(target_url + "&v=")
    assert "/notification/" not in button_url


def test_brief_keyboard_never_falls_back_to_plain_snapshot(monkeypatch):
    from unittest.mock import Mock

    from src import telegram_client

    response = Mock(ok=True, status_code=200)
    response.json.return_value = {"ok": True, "result": {"message_id": 42, "date": 1796817750}}
    post = Mock(return_value=response)
    monkeypatch.setattr(telegram_client.requests, "post", post)
    telegram_client.send_brief(
        token="token", chat_id="chat", text="brief",
        dashboard_url="https://example.test/app/",
        target_url=None, snapshot_url="https://example.test/app/notification/verified",
    )
    result = post.call_args.kwargs["json"]["reply_markup"]
    button_url = result["inline_keyboard"][0][0]["web_app"]["url"]
    assert button_url.startswith("https://example.test/app/?v=")
    assert "/notification/" not in button_url


@pytest.mark.parametrize("day", [12, 13])
def test_weekend_morning_external_and_native_share_one_delivery(monkeypatch, day):
    from datetime import datetime, timedelta
    from unittest.mock import Mock
    from zoneinfo import ZoneInfo

    from src.schedule_contract import SCHEDULE_CONTRACT_VERSION
    from src.scheduled_brief import anchor_key, resolve_slot_context
    from src.telegram_delivery_guard import GuardReservation

    anchor = datetime(2026, 12, day, 6, tzinfo=ZoneInfo("Asia/Taipei"))
    now = anchor + timedelta(minutes=1)
    external = resolve_slot_context(
        "morning", now, trigger_kind="repository_dispatch", scheduled_for_at=anchor.isoformat(),
        contract_version=SCHEDULE_CONTRACT_VERSION, time_zone="Asia/Taipei",
        dispatch_unix=str(int(anchor.timestamp())), dispatch_trace_id="offline-weekend",
    )
    native = resolve_slot_context(
        "auto", now, trigger_kind="schedule", scheduled_cron="0 22 * * *",
        run_created_at=f"2026-12-{day-1}T22:00:00Z",
    )
    stored = {}

    def reserve(*, notification_key, chat_id, deadline_at):
        key = (notification_key, chat_id)
        if key in stored:
            return GuardReservation(False, "delivered", message_id=stored[key])
        return GuardReservation(True, "sending", "offline")

    def record(**kwargs):
        stored[kwargs["notification_key"], kwargs["chat_id"]] = kwargs["message_id"]
        return kwargs["status"]

    monkeypatch.setattr("src.telegram_delivery_guard.reserve_and_start", reserve)
    monkeypatch.setattr("src.telegram_delivery_guard.record_result", record)
    response = Mock(ok=True, status_code=200)
    response.json.return_value = {"ok": True, "result": {"message_id": 42}}
    post = Mock(return_value=response)
    monkeypatch.setattr("src.telegram_client.requests.post", post)
    for ctx in (external, native):
        assert ctx and ctx["delivery_intent"] == "notify_candidate"
        assert ctx["slot_date"] == anchor.date().isoformat()
        assert ctx["effective_slot"] == "morning"
        receipts = send_text_briefs_audited(
            token="fake", chat_ids=("a", "b", "c", "d"), text="ok",
            dashboard_url="https://example.test/", alert_id="alert", release_id="release",
            snapshot_id="snapshot", notification_key=anchor_key(ctx["effective_slot"], ctx["slot_date"]),
        )
        assert [r.message_id for r in receipts] == [42] * 4
        assert post.call_count == len(stored) == 4


def test_scheduled_preview_multiline_preserved():
    preview = "☀️ 晨報｜12/18\n🇺🇸 美股昨收：道瓊 48,973 (+2.21%)\n📅 行事曆：無\n⚠️ 風險：VIX 20"
    assert summarize_public_message(preview, message_kind="scheduled_brief") == preview


def test_preview_report_valid_without_source_at_transport():
    # Regression: send_brief/_send_brief_once call the validator without
    # source; the full preview format must not hit the 60-char contract.
    text = (
        "🌅 晨報｜12/18 06:00\n"
        "📅 今日行事曆：無重大事件\n"
        "📈 美股昨收：道瓊 +0.43%、那斯達克 +1.48%\n"
        "⚠️ 風險：VIX 22.75"
    )
    assert len(text) > 60
    assert is_valid_public_summary(text) is True
    assert summarize_public_message(text, message_kind="scheduled_brief") == text


def test_preview_report_without_risk_calendar_emoji_still_sends():
    # Transport must not re-gate producer-checked content.
    text = "🌆 美股盤後｜12/18\n期貨三指數：NQ +0.5%\n來源 https://example.test/x"
    assert is_valid_public_summary(text, source="scheduled_brief") is True
    assert summarize_public_message(text, message_kind="scheduled_brief") == text


def test_preview_over_1500_chars_still_sends():
    # Regression: the 1500-char transport cap turned a full preview-spec
    # report into text_delivery_failed; Telegram allows 4096.
    text = "🌆 美股盤前 12/18\n" + "\n".join(f"標的{i} 報價與判讀說明文字" for i in range(120))
    assert len(text) > 1500
    assert is_valid_public_summary(text, source="scheduled_brief") is True
    assert is_valid_public_summary(text) is True
    assert summarize_public_message(text, message_kind="scheduled_brief") == text


def test_preview_over_telegram_limit_truncates_at_line_boundary():
    text = "🌆 美股盤前 12/18\n" + "\n".join("x" * 100 for _ in range(60))
    result = summarize_public_message(text, message_kind="scheduled_brief")
    assert result and len(result) <= 4096
    assert result.splitlines()[-1] == "x" * 100


def test_snapshot_link_value_error_still_sends(monkeypatch):
    response = Mock(ok=True, status_code=200)
    response.json.return_value = {"ok": True, "result": {"message_id": 7}}
    monkeypatch.setattr("src.telegram_client.requests.post", Mock(return_value=response))

    def broken(_chat_id):
        raise ValueError("snapshot context invalid")

    receipt, = send_text_briefs_audited(
        token="fixture", chat_ids=("1001",), text="🌆 美股盤前｜12/18\n期貨三指數：NQ +0.5%",
        dashboard_url="https://example.test/app", alert_id="alert",
        release_id="release", snapshot_id="snapshot", message_kind="scheduled_brief",
        target_url="https://example.test/app?release=release&snapshot=snapshot",
        snapshot_link=broken,
    )
    assert receipt.status == "delivered"
    assert receipt.snapshot_error == "snapshot_publication_failed"
