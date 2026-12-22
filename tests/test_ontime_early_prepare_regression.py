"""Early-prepare window + title/generic-sentence regressions (2026-12-21)."""
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from src.schedule_contract import validate_scheduled_context

TAIPEI = ZoneInfo("Asia/Taipei")
ROOT = Path(__file__).resolve().parents[1]


def _dispatch(slot, dispatch_at, now):
    return validate_scheduled_context(
        slot=slot,
        scheduled_for_at=None,
        now=now,
        contract_version="4",
        time_zone="Asia/Taipei",
        dispatch_unix=str(int(dispatch_at.timestamp())),
        dispatch_trace_id="test-trace",
    )


def test_early_dispatch_15min_before_anchor_accepted():
    dispatch = datetime(2026, 12, 22, 5, 45, tzinfo=TAIPEI)
    result = _dispatch("morning", dispatch, dispatch)
    assert result["contract_status"] == "valid", result


def test_dispatch_31min_before_anchor_rejected():
    # Early-prepare window widened to 30 minutes (2026-12-22 backup tier).
    dispatch = datetime(2026, 12, 22, 5, 29, tzinfo=TAIPEI)
    result = _dispatch("morning", dispatch, dispatch)
    assert result["contract_status"] != "valid"


def test_us_premarket_early_dispatch_accepted():
    dispatch = datetime(2026, 12, 22, 20, 45, tzinfo=TAIPEI)
    result = _dispatch("us_premarket", dispatch, dispatch)
    assert result["contract_status"] == "valid", result


def test_title_label_shown_once_in_app():
    app = (ROOT / "site" / "app.js").read_text(encoding="utf-8")
    assert "stripReportLabel" in app
    assert 'setText("alert-headline", headline)' in app


def test_no_generic_cash_sentences():
    cards = (ROOT / "src" / "briefing_cards.py").read_text(encoding="utf-8")
    assert "各自代表不同的美股現貨指數" not in cards
    assert "不以期貨替代" not in cards
