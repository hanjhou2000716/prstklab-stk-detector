"""2026-12-22 pre-open acceptance regressions.

- Header summary was multi-sentence with a truncated news tail
  (「…新聞輔助（最近交易日參考）：台股開高走高大漲1083。」): the #1299
  one-sentence focus rule never reached report_summary.
- Fixed-column event rows crowded several markets/statistics onto one line.
- Points 2-3 were category templates (政策訊號…) repeated verbatim, and the
  primary-theme event tail was truncated mid-clause.
- The 08:30 early cron never appeared and the external dispatch arrived at
  the anchor, so TG was 7m46s late: add a 30-minute backup cron tier.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path

from src.briefing_cards import _preview_event_titles, _scoped_observations
from src.market_assessment import normalize_headline
from src.market_digest import _specific_detail
from src.scheduled_brief import CRON_SLOT_MAP, EARLY_CRON_OFFSETS, resolve_slot_context
from src.session_news import build_session_news_summary

ROOT = Path(__file__).resolve().parents[1]


def _story(summary: str, title: str = "台股開盤焦點") -> dict:
    return {
        "title": title,
        "summary": summary,
        "canonical_url": "https://news.example/story",
        "published_at": "2026-12-21T01:00:00+00:00",
        "market": "taiwan",
        "public_news_eligible": True,
        "event_cluster_key": "story-1",
        "provider": "Reuters",
    }


def _preopen_summary(story: dict) -> dict:
    payload = {
        "news": {"intelligence": {"taiwan": {"editorial_candidates": [story]}}},
        "taiwan_market_statistics": {
            "turnover": {"trade_value": 753653000000},
            "breadth": {"scope_verified": True, "advancing": 868, "declining": 157},
            "institutional_flows": {"total_net": 64521000000},
        },
    }
    quotes = [
        {"ticker": "TAIEX", "price": 39520.69, "change_percent": 2.82,
         "freshness": "recent_close", "quote_date": "2026-12-21"},
        {"ticker": "TXF", "price": 39873, "change_percent": 2.95,
         "freshness": "recent_close", "quote_date": "2026-12-21",
         "contract_month": "202701"},
    ]
    result = build_session_news_summary(
        payload, "pre_open", datetime(2026, 12, 22, 0, 45, tzinfo=UTC),
        quotes, market_scope_key="taiwan",
    )
    return result["report_summary"]


def test_header_summary_is_one_sentence():
    summary = _preopen_summary(_story("台股昨日大漲，法人買超擴大。"))
    text = summary["text"]
    assert len(summary["sentences"]) == 1
    assert text.count("。") == 1 and text.endswith("。")
    assert "加權指數" in text and "三大法人合計買超" in text


def test_truncated_news_tail_never_enters_summary():
    summary = _preopen_summary(_story("台股開高走高大漲1083", title="台股開高走高大漲1083"))
    assert "大漲1083" not in summary["text"]
    assert summary["text"].count("。") == 1


def test_focus_title_not_hard_truncated():
    long_sentence = "台股" + "權值股領漲" * 30 + "大漲1083點"
    titles = _preview_event_titles({"events": {"items": [
        {"title": "長標題", "brief_summary": long_sentence, "importance": 9},
        {"title": "短標題", "brief_summary": "台積電領漲，台股收高", "importance": 1},
    ]}})
    assert titles == ["台積電領漲，台股收高"]


def test_normalize_headline_rejects_fragment_tail():
    result = normalize_headline(
        {"title": "台股開高走高大漲1083"}, "台股開高走高大漲1083",
    )
    assert result["normalization_complete"] is False


def test_category_templates_are_not_specific_detail():
    assert _specific_detail(
        "政策訊號可能改變供應鏈、成本與需求預期，需區分公告內容與實際執行範圍。"
    ) == ""
    assert _specific_detail(
        "可能連動出口導向、半導體、Nasdaq、費半及台股科技權值。"
    ) == ""


def test_scoped_observation_event_one_item_per_line():
    analysis = {"sections": [{
        "title": "台股現貨與台指期",
        "facts": ["加權現貨 39,520.69（+2.82%）", "台指期近月日盤 39,873（+2.95%）"],
        "why_it_matters": "x", "transmission": "y", "next_catalyst": "z",
    }, {
        "title": "台股輔助統計（官方）",
        "facts": ["成交金額 7,536.53 億元", "漲跌家數 上漲 868／下跌 157",
                  "三大法人合計 買超 645.21 億元"],
        "why_it_matters": "x", "transmission": "y", "next_catalyst": "z",
    }]}
    cards = _scoped_observations(analysis)
    assert cards[0]["event"].splitlines() == [
        "加權現貨 39,520.69（+2.82%）", "台指期近月日盤 39,873（+2.95%）",
    ]
    assert len(cards[1]["event"].splitlines()) == 3
    app = (ROOT / "site/app.js").read_text(encoding="utf-8")
    # Both renderObservation copies split the event into per-item lines.
    assert app.count('split(/[') >= 2 and "briefing-fact-line" in app
    # Primary theme points are not repeated under 本次重點主題 when the
    # fixed columns are present (page-top card already shows them).
    assert "primaryObservations.length && !fixedObservations.length" in app


def test_backup_cron_tier_maps_to_anchor():
    # 30-minute tier (UTC) for all four anchors.
    assert EARLY_CRON_OFFSETS["30 21 * * *"] == 30
    assert EARLY_CRON_OFFSETS["15 0 * * 1-5"] == 30
    assert EARLY_CRON_OFFSETS["50 5 * * 1-5"] == 30
    assert EARLY_CRON_OFFSETS["30 12 * * 1-5"] == 30
    cases = [
        # (cron, run created UTC, now Taipei, slot, anchor Taipei)
        ("15 0 * * 1-5", "2026-12-22T00:15:00+00:00",
         datetime(2026, 12, 22, 8, 16), "pre_open", "2026-12-22T08:45:00+08:00"),
        ("50 5 * * 1-5", "2026-12-22T05:50:00+00:00",
         datetime(2026, 12, 22, 13, 51), "post_close", "2026-12-22T14:20:00+08:00"),
        ("30 12 * * 1-5", "2026-12-22T12:30:00+00:00",
         datetime(2026, 12, 22, 20, 31), "us_premarket", "2026-12-22T21:00:00+08:00"),
        ("30 21 * * *", "2026-12-21T21:30:00+00:00",
         datetime(2026, 12, 22, 5, 31), "morning", "2026-12-22T06:00:00+08:00"),
    ]
    from zoneinfo import ZoneInfo
    for cron, created, now_taipei, slot, anchor in cases:
        assert CRON_SLOT_MAP[cron] == slot
        context = resolve_slot_context(
            "auto", now_taipei.replace(tzinfo=ZoneInfo("Asia/Taipei")),
            scheduled_cron=cron, trigger_kind="schedule",
            run_created_at=created,
        )
        assert context is not None, cron
        assert context["scheduled_slot"] == slot
        assert context["scheduled_for_at"] == anchor, (cron, context)
        assert context["delivery_intent"] == "notify_candidate"


def test_workflow_crons_and_contract_hash_in_sync():
    workflow = (ROOT / ".github/workflows/scheduled-brief.yml").read_text(encoding="utf-8")
    crons = re.findall(r'cron: "([^"]+)"', workflow)
    # The 15-minute tier is live in the workflow.  The 30-minute tier is
    # mapped in code but its cron lines need the GitHub App `workflows`
    # permission (403 on 2026-12-22); until then the widened 30-minute
    # early window accepts an external dispatch moved 30 minutes early.
    for cron, offset in EARLY_CRON_OFFSETS.items():
        if offset == 15:
            assert cron in crons, cron
    contracts = json.loads(
        (ROOT / "src/writer_workflow_contracts.json").read_text(encoding="utf-8")
    )
    recorded = contracts["writer_workflows"][
        ".github/workflows/scheduled-brief.yml"
    ]["workflow_content_sha256"]
    actual = hashlib.sha256(
        (ROOT / ".github/workflows/scheduled-brief.yml").read_bytes()
    ).hexdigest()
    assert recorded == actual
