"""Browser-level contract checks for the investor-facing Mini App shell."""

from __future__ import annotations

import functools
import hashlib
import json
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from src.briefing_cards import build_briefing_snapshot

try:  # Keep local/offline unit runs usable when Chromium is not installed.
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - minimal environments
    sync_playwright = None  # type: ignore[assignment]


SITE_ROOT = Path(__file__).resolve().parents[1] / "site"


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, _format: str, *_args: object) -> None:
        return


@pytest.mark.skipif(sync_playwright is None, reason="Playwright is not installed")
def test_mini_app_investor_shell_and_drawer_contract() -> None:
    """Verify real DOM defaults and the one investor opt-in technical drawer."""

    handler = functools.partial(_QuietHandler, directory=str(SITE_ROOT))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            page.route("**/telegram.org/**", lambda route: route.abort())
            page.goto(
                f"http://127.0.0.1:{server.server_port}/index.html?e2e=ui-contract",
                wait_until="domcontentloaded",
            )

            assert page.locator("#briefing-report").get_attribute("open") == ""
            assert page.locator("#source-health").get_attribute("open") is None
            assert page.locator("#source-health").locator("..").get_attribute("id") == "news"
            assert page.locator("#source-health").evaluate(
                "element => Boolean(element.compareDocumentPosition(document.querySelector('footer')) & Node.DOCUMENT_POSITION_FOLLOWING)",
            )
            assert page.locator("#briefing-system-analysis").get_attribute("open") is None
            assert page.locator("#briefing-system-analysis").get_attribute("hidden") is None
            assert page.locator(".technical-details").count() >= 2
            assert page.locator(".technical-details[open]").count() == 0

            body_text = page.locator("body").inner_text()
            assert "歷史百分位未取得" not in body_text
            assert "資料 2026-" not in body_text

            technical = page.locator("#briefing-report > .technical-details")
            technical.locator("summary").click()
            assert technical.get_attribute("open") == ""
            page.locator("#news .news-tab[data-market='us']").click()
            assert page.locator("#source-health").is_visible()
            browser.close()
    except Exception as exc:
        if "Executable doesn't exist" in str(exc) or "executable doesn't exist" in str(exc):
            pytest.skip("Playwright Chromium is not installed")
        raise
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.skipif(sync_playwright is None, reason="Playwright is not installed")
def test_mini_app_renders_financialjuice_evidence_from_release_fixture() -> None:
    """Exercise the real release loader and FJ evidence renderer together.

    The static contract tests prove that the labels exist in ``app.js``.  This
    fixture goes one step further: it serves a self-consistent, hash-bound
    release through the same fetch path used by Pages and asserts that a
    FinancialJuice row is actually rendered with vendor priority separated
    from PRStK risk and with an explicit pending-evidence state.
    """

    market = {
        "snapshot_id": "market-fixture-20260822",
        "generated_at": "2026-08-22T02:00:00+00:00",
        "data_status": "資料可用",
        "markets": {},
        "indices": [],
        "quotes": [],
        "events": {
            "items": [{
                "kind": "external_event",
                "source": "FinancialJuice",
                "source_key": "financialjuice",
                "observation_id": "obs-fj-fixture-1",
                "brief_title": "FJ 快訊｜重要度 10/10｜伊朗：美國攻擊電信和通信基礎設施。",
                "title": "伊朗：美國攻擊電信和通信基礎設施。",
                "event": "伊朗：美國攻擊電信和通信基礎設施。",
                "why_important": "來源快訊標示重要度 10/10；來源影響評估：可能推升全球風險溢酬；仍待官方或第二來源核對。",
                "possible_linkage": "可能影響美股與美國利率預期。關聯市場：NASDAQ、US10Y（資料待更新）。",
                "stock_observation": "NASDAQ、US10Y 為主要關聯市場，目前尚未出現明顯同步異動，持續觀察。",
                "linked_markets": ["NASDAQ", "US10Y"],
                "market_evidence": [
                    {
                        "ticker": "NASDAQ",
                        "name": "那斯達克綜合指數",
                        "price": 26099.77,
                        "change": -271.12,
                        "change_percent": -1.03,
                        "quote_date": "2026-09-01",
                        "quote_source": "Yahoo Finance public daily quote",
                        "freshness": "recent_close",
                        "data_status": "最近收盤",
                        "stale_used": False,
                    },
                    {
                        "ticker": "US10Y",
                        "name": "美國10年債殖利率",
                        "price": 4.79,
                        "change": -0.01,
                        "change_percent": -0.21,
                        "quote_date": "2026-09-02",
                        "quote_source": "Yahoo Finance public daily quote",
                        "freshness": "recent_close",
                        "data_status": "最近收盤",
                        "stale_used": False,
                    },
                ],
            }, {
                "kind": "external_event",
                "source": "FinancialJuice",
                "source_key": "financialjuice",
                "brief_title": "🟣 FJ 10/10｜📰 FinancialJuice新聞 (09-02.",
                "title": "📰 FinancialJuice新聞 (09-02.",
                "event": "📰 FinancialJuice 新聞 (09-02 13:22)",
            }, {
                "kind": "external_event",
                "source": "FinancialJuice",
                "source_key": "financialjuice",
                "brief_title": "🟣 FJ 8/10｜川普表示油價將下跌。🔴.",
                "title": "川普表示油價將下跌。🔴.",
                "event": "川普表示油價將下跌。🔴 川普談伊朗：對伊朗的重新攻勢不會持續太久。",
            }, {
                "kind": "external_event",
                "source": "FinancialJuice",
                "source_key": "financialjuice",
                "brief_title": "🟣 FJ 10/10｜聯準會賭注因沃勒而緩解：股市創一個月來最大漲幅 –.",
                "title": "聯準會賭注因沃勒而緩解：股市創一個月來最大漲幅 –.",
                "event": "聯準會賭注因沃勒而緩解：股市創一個月來最大漲幅 –.",
            }],
        },
        "risk": {},
        "briefing": {},
        "source_health": {"sources": []},
        "external_observations": [
            {
                "observation_id": "obs-fj-fixture-1",
                "source_key": "financialjuice",
                "source": "FinancialJuice",
                "title": "伊朗：美國攻擊電信和通信基礎設施。",
                "event": "伊朗：美國攻擊電信和通信基礎設施。",
                "public_short_message": "🟣 FJ 9/10｜伊朗：美國攻擊電信和通信基礎設施。",
                "brief_title": "🟣 FJ 9/10｜伊朗：美國攻擊電信和通信基礎設施。",
                "summary": "來源快訊標示重要度 9/10。",
                "why_important": "來源快訊標示重要度 9/10；仍待官方與市場證據核對。",
                "possible_linkage": "可能影響美股與美國利率預期。",
                "stock_observation": "觀察 NASDAQ、US10Y 是否同步。",
                "notification_key": "financialjuice:fixture-1",
                "public_signal_eligible": True,
                "official_confirmed": False,
                "market_sync_confirmed": False,
                "vendor_importance": 9,
                "prstk_risk": {"prstk_risk_level": "R2"},
                "release_id": "release-fj-fixture-20260822",
                "snapshot_id": "market-fixture-20260822",
                "published_at": "2026-08-22T01:59:00+00:00",
                "fetched_at": "2026-08-22T02:00:00+00:00",
                "source_url": "https://example.com/financialjuice-fixture",
            },
            {
                "observation_id": "obs-fj-invalid-source-envelope",
                "source_key": "financialjuice",
                "source": "FinancialJuice",
                "public_short_message": "🟣 FJ 10/10｜📰 FinancialJuice新聞 (09-02.",
                "event": "📰 FinancialJuice 新聞 (09-02 13:22)",
                "vendor_importance": 10,
            },
            {
                "observation_id": "obs-fj-invalid-icon-fragment",
                "source_key": "financialjuice",
                "source": "FinancialJuice",
                "public_short_message": "🟣 FJ 8/10｜川普表示油價將下跌。🔴.",
                "event": "川普表示油價將下跌。🔴 川普談伊朗：對伊朗的重新攻勢不會持續太久。",
                "vendor_importance": 8,
            },
            {
                "observation_id": "obs-fj-invalid-dash-fragment",
                "source_key": "financialjuice",
                "source": "FinancialJuice",
                "public_short_message": "🟣 FJ 10/10｜聯準會賭注因沃勒而緩解：股市創一個月來最大漲幅 –.",
                "event": "聯準會賭注因沃勒而緩解：股市創一個月來最大漲幅 –.",
                "vendor_importance": 10,
            },
        ],
        "financialjuice_priority_decisions": [
            {
                "observation_id": "obs-fj-fixture-1",
                "notification_key": "financialjuice:fixture-1",
                "notification_status": "eligible",
                "vendor_importance": 9,
                "notification_reason": "供應商重要度達 8/10",
                "public_signal_eligible": True,
                "public_short_message": "🟣 FJ 9/10｜伊朗：美國攻擊電信和通信基礎設施。",
            }
        ],
        "financialjuice_priority_events": [],
    }
    market_text = json.dumps(market, ensure_ascii=False, separators=(",", ":"))
    manifest = {
        "release_id": "release-fj-fixture-20260822",
        "status": "ready",
        "created_at": "2026-08-22T02:00:00+00:00",
        "market_snapshot_id": "market-fixture-20260822",
        "artifact_hashes": {"market.json": hashlib.sha256(market_text.encode()).hexdigest()},
        "artifact_paths": {"market.json": "data/market.json"},
    }
    manifest_text = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))

    handler = functools.partial(_QuietHandler, directory=str(SITE_ROOT))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            manifest_failed = False

            def fulfill_release(route) -> None:  # type: ignore[no-untyped-def]
                url = route.request.url
                if "/data/release-manifest.json" in url:
                    if manifest_failed:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"status": "invalid", "validation_errors": ["fixture failure"]}),
                        )
                    else:
                        route.fulfill(status=200, content_type="application/json", body=manifest_text)
                elif "/data/market.json" in url:
                    route.fulfill(status=200, content_type="application/json", body=market_text)
                else:
                    route.continue_()

            page.route("**/data/**", fulfill_release)
            page.goto(
                f"http://127.0.0.1:{server.server_port}/index.html?e2e=financialjuice-ui",
                wait_until="domcontentloaded",
            )
            # The external panel is intentionally collapsed by default, so
            # wait for the rendered node rather than its visibility.
            page.wait_for_selector("#external-intelligence-content .external-insight", state="attached")

            external = page.locator("#external-intelligence-content .external-insight").first
            rendered = external.text_content() or ""
            for expected in (
                "伊朗：美國攻擊電信和通信基礎設施。",
                "FinancialJuice｜等待官方核對／市場同步",
                "供應商優先：可通知｜供應商重要度達 8/10",
                "來源重要度：9/10（不等同 PRStK 風險）",
                "PRStK Risk：R2",
                "發布鏈：release release-fj-fixture-20260822｜snapshot market-fixture-20260822｜observation obs-fj-fixture-1",
                "資料時間：",
                "仍待官方與市場證據核對。",
                "公開來源",
            ):
                assert expected in rendered
            alert = page.locator("#alert-card")
            alert_text = alert.text_content() or ""
            for expected in (
                "伊朗：美國攻擊電信和通信基礎設施。",
                "來源快訊標示重要度 9/10",
                "可能影響美股與美國利率預期",
                "NASDAQ",
                "US10Y",
                "26,099.77",
                "4.79",
                "最近收盤",
            ):
                assert expected in alert_text
            assert "本事件暫無可顯示的公開報價" not in alert_text
            external_text = page.locator("#external-intelligence-content").text_content() or ""
            assert "FinancialJuice新聞" not in external_text
            assert "川普表示油價將下跌。🔴." not in external_text
            assert "聯準會賭注因沃勒而緩解" not in external_text
            event_list_text = page.locator("#event-list").text_content() or ""
            assert "FinancialJuice新聞" not in event_list_text
            assert "川普表示油價將下跌。🔴." not in event_list_text
            assert "聯準會賭注因沃勒而緩解" not in event_list_text
            assert page.locator("#briefing-system-analysis").get_attribute("hidden") is None

            # A later invalid publication must keep the same validated release
            # instead of leaving the app in a permanent loading/error state.
            manifest_failed = True
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#external-intelligence-content .external-insight", state="attached")
            assert page.locator("#data-status").text_content() == "資料降級"
            assert "目前沿用上一個成功版本" in (page.locator("#market-focus").text_content() or "")
            assert "資料降級" in (page.locator("#release-health").text_content() or "")
            assert "🟣 FJ 9/10｜伊朗：美國攻擊電信和通信基礎設施。" in (page.locator("#external-intelligence-content").text_content() or "")
            browser.close()
    except Exception as exc:
        if "Executable doesn't exist" in str(exc) or "executable doesn't exist" in str(exc):
            pytest.skip("Playwright Chromium is not installed")
        raise
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.skipif(sync_playwright is None, reason="Playwright is not installed")
def test_deep_link_keeps_event_summary_outside_release_status() -> None:
    """A verified old link must show the event in the hero, not engineering text."""

    event_text = "伊朗：美國攻擊電信和通信基礎設施。"
    public_message = f"🟣 FJ 10/10｜{event_text}"
    old_release = "release-old"
    current_release = "release-current"
    old_snapshot = "snapshot-old"
    observation = "fj-observation-1"
    old_alert = {
        "notification_id": "fj-notification-1",
        "source_key": "financialjuice",
        "release_id": old_release,
        "snapshot_id": old_snapshot,
        "observation_id": observation,
        "public_short_message": public_message,
        "brief_title": public_message,
        "event": event_text,
        "vendor_importance": 10,
        "prstk_risk": {"prstk_risk_level": "R2"},
        "notification_view_context": {
            "schema_version": "1.0",
            "release_id": old_release,
            "snapshot_id": old_snapshot,
            "generated_at": "2026-09-03T21:00:00-04:00",
            "data_status": "通知原版資料",
            "markets": {},
            "indices": [{
                "ticker": "SP500", "name": "標普500", "price": 6000.0, "change_percent": 0.58,
                "quote_source": "S&P Dow Jones Indices", "quote_time": "2026-09-03T16:00:00-04:00",
                "source_url": "https://www.spglobal.com/spdji/en/indices/equity/sp-500/",
            }],
            "quotes": [],
            "macro_quotes": [],
            "risk": {"us": {"label": "美股", "sentiment": {"score": 47.3, "label": "中立"}}},
            "briefing": {
                "slot": "us_premarket",
                "digest_status": "ready",
                "release_id": old_release,
                "snapshot_id": old_snapshot,
                "public_short_message": public_message,
                "report_summary": {
                    "schema_version": "report-summary-v1",
                    "release_id": old_release,
                    "snapshot_id": old_snapshot,
                    "text": "原版總結：標普500最近收盤上漲0.58%。",
                },
            },
        },
    }
    current_alert = {**old_alert, "release_id": current_release}
    old_text = json.dumps(old_alert, ensure_ascii=False, separators=(",", ":"))
    current_text = json.dumps(current_alert, ensure_ascii=False, separators=(",", ":"))
    archive_commit = "a" * 40
    index = {
        "alerts": [
            {"notification_id": old_alert["notification_id"], "release_id": old_release, "snapshot_id": old_snapshot, "observation_id": observation, "path": "alerts/old.json", "sha256": hashlib.sha256(old_text.encode()).hexdigest(), "source_commit": archive_commit},
            {"notification_id": current_alert["notification_id"], "release_id": current_release, "snapshot_id": old_snapshot, "observation_id": observation, "path": "alerts/current.json", "sha256": hashlib.sha256(current_text.encode()).hexdigest()},
        ]
    }
    index_text = json.dumps(index, ensure_ascii=False, separators=(",", ":"))
    lookup_node_path = "alerts/index/node-root.json"
    lookup_node = {
        "schema_version": "1.0",
        "prefix": "",
        "rows": index["alerts"],
    }
    lookup_node_text = json.dumps(lookup_node, ensure_ascii=False, separators=(",", ":"))
    lookup_node_hash = hashlib.sha256(lookup_node_text.encode()).hexdigest()
    lookup_descriptor = {
        "schema_version": "1.0",
        "key": "sha256(notification_id + newline + release_id)",
        "path": lookup_node_path,
        "sha256": lookup_node_hash,
    }
    lookup_descriptor_text = json.dumps(lookup_descriptor, ensure_ascii=False, separators=(",", ":"))
    market = {
        "snapshot_id": "market-current",
        "generated_at": "2026-09-04T08:00:00+00:00",
        "data_status": "資料可用",
        "markets": {},
        "indices": [],
        "quotes": [],
        "events": {"items": [{"title": "不應取代通知的目前事件", "event": "不應取代通知的目前事件"}]},
        "risk": {"us": {"label": "美股", "sentiment": {"score": 99.0, "label": "新版"}}},
        "briefing": {},
        "source_health": {"sources": []},
        "external_observations": [],
    }
    market_text = json.dumps(market, ensure_ascii=False, separators=(",", ":"))
    event_ledger_text = json.dumps({"snapshot_id": "events-current", "items": []}, separators=(",", ":"))
    bootstrap = {
        "schema_version": "1.1",
        "release_id": current_release,
        "snapshot_id": "market-current",
        "generated_at": "2026-09-04T08:00:00+00:00",
        "data_status": "快速載入",
        "markets": {},
        "indices": [],
        "quotes": [],
        "events": {"items": []},
        "risk": {},
        "briefing": {},
    }
    bootstrap_text = json.dumps(bootstrap, ensure_ascii=False, separators=(",", ":"))
    latest_news = {
        "snapshot_id": "news-current",
        "market_snapshot_id": "market-current",
        "release_id": current_release,
        "generated_at": "2026-10-13T09:10:00+08:00",
        "provider_registry": [
            {"provider_id": "anue", "domains": ["news.cnyes.com"]},
            {"provider_id": "google_news", "domains": ["news.google.com"]},
        ],
        "source_health": [],
        "markets": {
            "taiwan": {
                "stories": [{
                    "title": "台股最新已核實焦點",
                    "url": "https://news.cnyes.com/news/id/6628856",
                    "provider": "anue",
                    "source": "鉅亨網",
                    "public_safe": True,
                    "date_eligibility_status": "current",
                    "published_at": "2026-10-13T09:00:00+08:00",
                    "published_local_date": "2026-10-13",
                }],
                "scan_summary": {"provider_count": 1, "final_public_count": 1, "current_eligible": 1},
                "source_diversity": {"status": "single_source", "independent_source_count": 1},
                "checked_at": "2026-10-13T09:10:00+08:00",
                "collection_state": "ready",
            },
            "us": {
                "stories": [{
                    "title": "美股近期已核實參考",
                    "url": "https://news.google.com/rss/articles/fixture",
                    "provider": "google_news",
                    "source": "Google News",
                    "public_safe": True,
                    "date_eligibility_status": "recent_reference",
                    "published_at": "2026-10-12T09:00:00-04:00",
                    "published_local_date": "2026-10-12",
                }],
                "scan_summary": {"provider_count": 1, "final_public_count": 1, "current_eligible": 0, "inventory_selected": 1},
                "source_diversity": {"status": "single_source", "independent_source_count": 1},
                "checked_at": "2026-10-13T09:10:00+08:00",
                "collection_state": "ready",
            },
        },
    }
    news_text = json.dumps(latest_news, ensure_ascii=False, separators=(",", ":"))
    research_groups = {
        ("taiwan", "price_action"): (["2359", "5471", "1810", "2457", "6741"], "2026-10-08", True),
        ("taiwan", "momentum"): (["2466", "6672", "4556", "3624", "6174"], "2026-10-08", True),
        ("taiwan", "resonance"): (["4939", "3090", "3680", "2359", "8114"], "2026-10-08", True),
        ("taiwan", "value"): (["2451", "7610", "2404", "2059", "6691"], "2026-10-08", True),
        ("us", "price_action"): (["HWM", "ROST", "BSX", "UAL", "AVY"], "2026-10-09", False),
        ("us", "momentum"): (["MRNA", "CIEN", "PTC", "HPE", "ACN"], "2026-10-09", False),
        ("us", "resonance"): (["COIN", "STX", "WDC", "DAL", "DXCM"], "2026-10-09", False),
        ("us", "value"): (["ADBE", "ADI", "ADP", "ADSK", "AEP"], "2026-10-08", True),
    }
    research = {
        "snapshot_id": "research-current",
        "generated_at": "2026-10-11T08:45:57+08:00",
        "sources": [
            {
                "market": market_name,
                "strategy": strategy_name,
                "status": "可用",
                "scan_state": "complete",
                "scan_completeness": "historical" if historical else "complete",
                "historical_fallback": historical,
                "strategy_version_state": "historical" if historical else "current",
                "scan_trading_date": trading_date,
                "candidates": len(tickers),
                "visible_candidates": len(tickers),
                "universe_expected": 1990 if market_name == "taiwan" else 519,
                "universe_completed": 1990 if market_name == "taiwan" else 519,
                "universe_scanned": 1990 if market_name == "taiwan" else 519,
                "universe_failed": 0,
                "failed": 0,
            }
            for (market_name, strategy_name), (tickers, trading_date, historical) in research_groups.items()
        ],
        "candidates": [
            {
                "market": market_name,
                "strategy": strategy_name,
                "rank": rank,
                "ticker": ticker,
                "name": ticker,
                "score": 80 + rank,
                "close": 100 + rank,
                "change_percent": 0.5,
                "research_version_state": "historical" if historical else "current",
                **({"list_type": "formal"} if strategy_name == "value" else {}),
            }
            for (market_name, strategy_name), (tickers, _trading_date, historical) in research_groups.items()
            for rank, ticker in enumerate(tickers, start=1)
        ],
    }
    research_text = json.dumps(research, ensure_ascii=False, separators=(",", ":"))
    manifest = {
        "release_id": current_release,
        "status": "ready",
        "created_at": "2026-09-04T08:00:00+00:00",
        "market_snapshot_id": "market-current",
        "bootstrap_artifacts": ["bootstrap.json"],
        "research_snapshot_id": "research-current",
        "event_snapshot_id": "events-current",
        "news_snapshot_id": "news-current",
        "artifact_hashes": {
            "market.json": hashlib.sha256(market_text.encode()).hexdigest(),
            # Deliberately corrupt a non-news background artifact: the news
            # panel must still independently verify and display its own file.
            "event-ledger.json": "0" * 64,
            "bootstrap.json": hashlib.sha256(bootstrap_text.encode()).hexdigest(),
            "news.json": hashlib.sha256(news_text.encode()).hexdigest(),
            "research-report.json": hashlib.sha256(research_text.encode()).hexdigest(),
            "alert-index.json": hashlib.sha256(index_text.encode()).hexdigest(),
            "alert-lookup-root.json": hashlib.sha256(lookup_descriptor_text.encode()).hexdigest(),
            lookup_node_path: lookup_node_hash,
        },
        "artifact_paths": {
            "market.json": "data/market.json",
            "event-ledger.json": "data/event-ledger.json",
            "bootstrap.json": "data/bootstrap.json",
            "news.json": "data/news.json",
            "research-report.json": "data/research-report.json",
            "alert-index.json": "data/alert-index.json",
            "alert-lookup-root.json": "data/alert-lookup-root.json",
            lookup_node_path: f"data/{lookup_node_path}",
        },
        "alert_lookup": lookup_descriptor,
    }
    manifest_text = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))

    handler = functools.partial(_QuietHandler, directory=str(SITE_ROOT))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            news_fetches = 0
            news_failures_remaining = 3
            archive_fetches = []
            archive_fallback_fetches = 0

            def fulfill_release(route) -> None:  # type: ignore[no-untyped-def]
                nonlocal news_fetches, news_failures_remaining, archive_fallback_fetches
                url = route.request.url
                if f"raw.githubusercontent.com/hanjhou2000716/prstklab-stk-detector/{archive_commit}/site/data/alerts/old.json" in url:
                    archive_fetches.append({"url": url, "headers": route.request.all_headers()})
                    route.fulfill(status=200, content_type="application/json", body=old_text)
                elif "/data/release-manifest.json" in url:
                    route.fulfill(status=200, content_type="application/json", body=manifest_text)
                elif "/data/market.json" in url:
                    route.fulfill(status=200, content_type="application/json", body=market_text)
                elif "/data/bootstrap.json" in url:
                    route.fulfill(status=200, content_type="application/json", body=bootstrap_text)
                elif "/data/news.json" in url:
                    news_fetches += 1
                    if news_failures_remaining:
                        news_failures_remaining -= 1
                        route.fulfill(status=503, content_type="application/json", body="temporary fixture outage")
                    else:
                        route.fulfill(status=200, content_type="application/json", body=news_text)
                elif "/data/event-ledger.json" in url:
                    route.fulfill(status=200, content_type="application/json", body=event_ledger_text)
                elif "/data/research-report.json" in url:
                    route.fulfill(status=200, content_type="application/json", body=research_text)
                elif "/data/alert-index.json" in url:
                    route.fulfill(status=200, content_type="application/json", body=index_text)
                elif "/data/alert-lookup-root.json" in url:
                    route.fulfill(status=200, content_type="application/json", body=lookup_descriptor_text)
                elif "/data/alerts/index/node-root.json" in url:
                    route.fulfill(status=200, content_type="application/json", body=lookup_node_text)
                elif "/data/alerts/old.json" in url:
                    archive_fallback_fetches += 1
                    route.fulfill(status=200, content_type="application/json", body=old_text)
                elif "/data/alerts/current.json" in url:
                    route.fulfill(status=200, content_type="application/json", body=current_text)
                else:
                    route.continue_()

            page.route("**/data/**", fulfill_release)
            page.goto(
                f"http://127.0.0.1:{server.server_port}/index.html?alert=fj-notification-1&release={old_release}&snapshot={old_snapshot}&observation={observation}&view=event",
                wait_until="domcontentloaded",
            )
            page.wait_for_function("document.querySelector('#alert-headline')?.textContent.includes('FJ 10/10')")
            page.wait_for_function("window.marketSnapshot?.release_id === 'release-old' && window.marketSnapshot?.risk?.us?.sentiment?.score === 47.3")
            assert page.locator("#release-health").is_hidden()
            assert page.locator("#market-focus").text_content() == public_message
            assert "notification" not in (page.locator("#market-focus").text_content() or "")
            assert page.locator("#alert-headline").text_content() == public_message
            assert len(archive_fetches) == 1
            assert archive_fetches[0]["url"].endswith(f"/{archive_commit}/site/data/alerts/old.json")
            assert "cookie" not in archive_fetches[0]["headers"]
            assert archive_fallback_fetches == 0
            assert page.evaluate("window.marketSnapshot.briefing.report_summary.text") == "原版總結：標普500最近收盤上漲0.58%。"
            assert page.evaluate("window.marketSnapshot.indices[0].price") == 6000
            assert "通知原版" in (page.locator("#data-status").text_content() or "")
            assert "2026-09-03" not in (page.locator("#index-list").text_content() or "")
            assert "S&P Dow Jones Indices" in (page.locator("#index-evidence").text_content() or "")
            assert "2026-09-03" in (page.locator("#index-evidence").text_content() or "")
            assert page.locator("#index-evidence a").get_attribute("href").startswith("https://")
            assert page.locator("#index-system-analysis").get_attribute("open") is None
            assert "不應取代通知的目前事件" not in (page.locator("#alert-card").text_content() or "")
            page.wait_for_function("document.querySelector('#taiwan-news')?.textContent.includes('新聞驗證失敗')")
            assert page.locator("#taiwan-news-retry").is_visible()
            assert "沒有符合條件的公開新聞" not in (page.locator("#taiwan-news").text_content() or "")
            news_failures_remaining = 0
            page.locator("#taiwan-news-retry").click()
            page.wait_for_function("document.querySelector('#taiwan-news')?.textContent.includes('台股最新已核實焦點')")
            assert page.locator("#taiwan-news a").get_attribute("href") == "https://news.cnyes.com/news/id/6628856"
            assert page.locator("#taiwan-news-source-status").text_content().find(current_release) >= 0
            assert news_fetches == 4
            page.wait_for_function("document.querySelector('#research-list')?.textContent.includes('2359')")
            assert page.evaluate("window.marketSnapshot.briefing.report_summary.text") == "原版總結：標普500最近收盤上漲0.58%。"
            assert page.evaluate("window.marketSnapshot.research_report === undefined")
            assert "已核實研究版本 research-current" in (page.locator("#research-notice").text_content() or "")
            research_details = page.locator("#research-system-analysis")
            assert research_details.get_attribute("open") is None
            assert page.locator("#research-version-note").is_hidden()
            assert page.locator("#research-notice").is_hidden()
            research_details.locator("summary").click()
            assert page.locator("#research-version-note").is_visible()
            assert page.locator("#research-notice").is_visible()
            assert "通知原版" in (page.locator("#data-status").text_content() or "")
            assert "候選 40 檔" in (page.locator("#research-system-analysis").text_content() or "")
            for strategy_list in ("#research-list", "#momentum-list", "#resonance-list", "#value-list"):
                assert page.locator(f"{strategy_list} li.research-item").count() == 5
            for strategy in ("price_action", "momentum", "resonance", "value"):
                meta = page.locator(f'[data-research-meta="{strategy}"]').text_content() or ""
                assert "2026-10-08" in meta
                assert "歷史" in meta
            page.locator('.research-tab[data-market="us"]').click()
            assert page.locator("#research-list li.research-item").count() == 5
            assert page.locator("#momentum-list").text_content().find("MRNA") >= 0
            assert "資料日 2026-10-09" in (page.locator('[data-research-meta="price_action"]').text_content() or "")
            assert page.locator("#value-list li.research-item").count() == 5
            assert page.locator("#value-list").text_content().find("ADBE") >= 0
            page.locator('.news-tab[data-market="us"]').click()
            assert page.locator("#us-news").is_visible()
            assert "美股近期已核實參考" in (page.locator("#us-news").text_content() or "")
            assert "近期參考" in (page.locator("#us-news").text_content() or "")
            assert "2026-10-12" in (page.locator("#us-news").text_content() or "")
            assert page.evaluate("window.marketSnapshot.briefing.report_summary.text") == "原版總結：標普500最近收盤上漲0.58%。"
            assert page.evaluate("window.marketSnapshot.risk.us.sentiment.score") == 47.3
            assert news_fetches == 4

            def republish_research(snapshot_id: str) -> None:
                nonlocal research_text, manifest_text
                research["snapshot_id"] = snapshot_id
                manifest["research_snapshot_id"] = snapshot_id
                research_text = json.dumps(research, ensure_ascii=False, separators=(",", ":"))
                manifest["artifact_hashes"]["research-report.json"] = hashlib.sha256(research_text.encode()).hexdigest()
                manifest_text = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))

            price_source = next(
                item for item in research["sources"]
                if item["market"] == "taiwan" and item["strategy"] == "price_action"
            )
            research["candidates"] = [
                item for item in research["candidates"]
                if not (item["market"] == "taiwan" and item["strategy"] == "price_action")
            ]
            price_source.update({
                "scan_state": "complete", "scan_completeness": "complete",
                "historical_fallback": False, "strategy_version_state": "current",
                "candidates": 0, "visible_candidates": 0, "universe_scanned": 1990,
            })
            republish_research("research-zero-complete")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("document.querySelector('#research-list .empty')?.textContent.includes('本輪完整掃描完成')")
            assert "沒有符合裸 K 結構的候選標的" in (page.locator("#research-list").text_content() or "")

            price_source.update({
                "scan_state": "partial", "scan_completeness": "partial",
                "universe_scanned": 500, "universe_completed": 500,
            })
            republish_research("research-partial")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("document.querySelector('#research-list .empty')?.textContent.includes('部分掃描')")
            assert "目前不能判定全市場沒有符合標的" in (page.locator("#research-list").text_content() or "")

            research["sources"] = [
                item for item in research["sources"]
                if not (item["market"] == "taiwan" and item["strategy"] == "price_action")
            ]
            republish_research("research-source-missing")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_function("document.querySelector('#research-list .empty')?.textContent.includes('來源紀錄')")
            assert "掃描結果無法核實" in (page.locator("#research-list").text_content() or "")
            browser.close()
    except Exception as exc:
        if "Executable doesn't exist" in str(exc) or "executable doesn't exist" in str(exc):
            pytest.skip("Playwright Chromium is not installed")
        raise
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

@pytest.mark.skipif(sync_playwright is None, reason="Playwright is not installed")
def test_mini_app_taiwan_pair_uses_verified_projection_for_quote_direction() -> None:
    """The visible icon and color must follow the projection, not raw evidence."""

    briefing = build_briefing_snapshot({
        "snapshot_id": "market-tw-quote-display-20260928",
        "generated_at": "2026-09-28T07:00:00+08:00",
        "news": {"intelligence": {"taiwan": {"editorial_candidates": [{
            "title": "台股收盤焦點：指數震盪",
            "summary": "市場收盤報導指出指數震盪整理。",
            "canonical_url": "https://news.example/taiwan-close",
            "published_at": "2026-09-24T06:00:00+00:00",
            "market": "taiwan",
            "public_news_eligible": True,
            "event_cluster_key": "taiwan-close-story",
            "provider": "測試來源",
        }]}}},
        "indices": [
            {"ticker": "TAIEX", "price": 48024.60, "change": -187.00, "change_percent": -0.39, "quote_date": "2026-09-25", "freshness": "recent_close"},
            {"ticker": "TXF", "price": 48123.00, "change": -189.00, "change_percent": -0.51, "quote_date": "2026-09-25", "freshness": "recent_close", "contract_month": "202610", "quote_basis": "TAIFEX_TXF_DAY|contract=202610|session=regular"},
        ],
        "quotes": [],
        "macro_quotes": [],
        "events": {"items": []},
    }, "post_close")
    pair = briefing["morning_analysis"]["market_card_projection"]["cards"][0]
    facts = pair["facts_structured"]
    # Deliberately make the raw evidence disagree with the immutable display
    # projection. The renderer must use the latter for symbol and color.
    facts[0]["quote"]["change_percent"] = 0.51
    facts[1]["display_state"] = "unavailable"
    facts[1]["display_change_percent"] = None
    legacy_card = {
        "title": "舊版台股行情卡",
        "layout": "taiwan_pair_v2",
        "facts_structured": [
            {
                "ticker": "TAIEX",
                "text": "舊版未核實現貨列",
                "quote": {
                    "price": 48000.0,
                    "change_percent": -1.25,
                    "quote_date": "2026-09-25",
                    "freshness": "unknown",
                },
            },
            {
                "ticker": "TXF",
                "text": "舊版已核實期貨列",
                "quote": {
                    "price": 48100.0,
                    "change_percent": -0.80,
                    "quote_date": "2026-09-25",
                    "freshness": "recent_close",
                    "contract_month": "202610",
                },
            },
        ],
        "status_notes": [],
        "evidence": [],
    }
    briefing["morning_analysis"]["market_card_projection"]["cards"].append(legacy_card)

    market = {
        "snapshot_id": "market-tw-quote-display-20260928",
        "generated_at": "2026-09-28T07:00:00+08:00",
        "data_status": "資料可用",
        "markets": {},
        "indices": [],
        "quotes": [],
        "events": {"items": []},
        "briefing": briefing,
        "source_health": {"sources": []},
    }
    market_text = json.dumps(market, ensure_ascii=False, separators=(",", ":"))
    manifest = {
        "release_id": "release-tw-quote-display-20260928",
        "status": "ready",
        "created_at": market["generated_at"],
        "market_snapshot_id": market["snapshot_id"],
        "artifact_hashes": {"market.json": hashlib.sha256(market_text.encode()).hexdigest()},
        "artifact_paths": {"market.json": "data/market.json"},
    }
    manifest_text = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
    handler = functools.partial(_QuietHandler, directory=str(SITE_ROOT))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            page.route("**/telegram.org/**", lambda route: route.abort())

            def fulfill_release(route) -> None:  # type: ignore[no-untyped-def]
                url = route.request.url
                if "/data/release-manifest.json" in url:
                    route.fulfill(status=200, content_type="application/json", body=manifest_text)
                elif "/data/market.json" in url:
                    route.fulfill(status=200, content_type="application/json", body=market_text)
                else:
                    route.continue_()

            page.route("**/data/**", fulfill_release)
            page.goto(
                f"http://127.0.0.1:{server.server_port}/index.html?e2e=verified-taiwan-quote",
                wait_until="domcontentloaded",
            )
            page.wait_for_selector("#briefing-observations .taiwan-market-pair", state="attached")
            rows = page.locator("#briefing-observations .taiwan-market-pair .taiwan-market-card-facts p")
            taiex_row = rows.filter(has_text="加權現貨")
            txf_row = rows.filter(has_text="台指期近月日盤")
            assert taiex_row.count() == 1
            assert txf_row.count() == 1
            first_class = taiex_row.get_attribute("class") or ""
            first_text = taiex_row.text_content() or ""
            assert "market-down" in first_class
            assert "🍂" in first_text
            second_class = txf_row.get_attribute("class") or ""
            second_text = txf_row.text_content() or ""
            assert "market-down" not in second_class
            assert "🍂" not in second_text

            legacy_rows = page.locator("#briefing-observations .taiwan-market-pair").nth(1).locator(
                ".taiwan-market-card-facts p",
            )
            assert legacy_rows.count() == 2
            legacy_unverified = legacy_rows.nth(0)
            assert "market-down" not in (legacy_unverified.get_attribute("class") or "")
            assert "🍂" not in (legacy_unverified.text_content() or "")
            legacy_verified = legacy_rows.nth(1)
            assert "market-down" in (legacy_verified.get_attribute("class") or "")
            assert "🍂" in (legacy_verified.text_content() or "")
            focus = page.locator("#briefing-overview")
            assert focus.is_visible()
            assert focus.locator(".briefing-report-summary").count() == 1
            assert "加權指數最近收盤下跌0.39%" in (focus.text_content() or "")
            assert "有效因子不足" not in (focus.text_content() or "")
            assert focus.locator(".briefing-overview-news-sentence").count() == 0
            assert page.locator("#briefing-observations .briefing-news-evidence").count() == 0
            news_evidence = page.locator("#briefing-system-analysis .briefing-news-evidence")
            assert news_evidence.count() == 1
            assert news_evidence.locator('a[href="https://news.example/taiwan-close"]').count() == 1
            assert news_evidence.locator("summary").text_content() == "新聞依據"
            assert news_evidence.is_hidden()
            page.locator("#briefing-system-analysis > summary").click()
            assert news_evidence.is_visible()
            # Fixture quotes are 2026-09-25 in a 2026-09-28 snapshot (non-today),
            # so the stale-date footer must render exactly once.
            date_footer = page.locator("#briefing-observations .taiwan-market-date-footer")
            assert date_footer.count() == 1
            assert "非今日" in (date_footer.text_content() or "")
            assert page.locator("#alert-card .alert-brief-list").is_hidden()

            sentiment = {"label": "美股情緒", "score": 30.8, "sentiment": "偏恐慌", "observed_date": "2026-09-30"}
            market["briefing"]["slot"] = "morning"
            market["briefing"]["market_sentiments"] = [sentiment]
            market["briefing"]["morning_analysis"]["market_card_projection"]["sentiments"] = [sentiment]
            market["risk"] = {"us": {
                "label": "美股",
                "sentiment": {"score": 30.8, "label": "偏恐慌", "source_label": "CNN Fear & Greed"},
            }}
            market_text = json.dumps(market, ensure_ascii=False, separators=(",", ":"))
            manifest["artifact_hashes"]["market.json"] = hashlib.sha256(market_text.encode()).hexdigest()
            manifest_text = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#risk-list .risk-metric-card", state="attached")
            assert page.locator("#briefing-observations .briefing-market-sentiment").count() == 0
            assert page.locator("#risk-list .risk-market-group").count() == 1
            assert page.locator("#risk-list .risk-metric-card").count() == 2
            assert page.locator("#risk-list .risk-market-group").filter(has_text="CNN Fear & Greed").count() == 1

            market["events"] = {"items": [{
                "notification_id": "verified-major-event",
                "kind": "official_event",
                "source_key": "official_events",
                "notification_status": "eligible",
                "risk_level": "高風險",
                "public_short_message": "優先顯示的重大警報",
                "title": "優先顯示的重大警報",
                "event": "重大事件正文。",
            }]}
            market_text = json.dumps(market, ensure_ascii=False, separators=(",", ":"))
            manifest["artifact_hashes"]["market.json"] = hashlib.sha256(market_text.encode()).hexdigest()
            manifest_text = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
            page.reload(wait_until="domcontentloaded")
            page.wait_for_selector("#briefing-overview .briefing-report-summary", state="visible")
            assert "優先顯示的重大警報" in (page.locator("#alert-headline").text_content() or "")
            assert "加權指數最近收盤下跌0.39%" in (page.locator("#briefing-overview").text_content() or "")
            assert page.locator("#alert-card .alert-brief-list").is_visible()
            assert page.locator("#briefing-observations .briefing-evidence").count() == 0
            assert page.locator("#briefing-observations .briefing-source").count() == 0
            assert page.locator("#briefing-reference-evidence .briefing-evidence").count() > 0
            assert page.locator("#briefing-system-analysis").get_attribute("open") is None
            assert page.locator("#briefing-reference-evidence").evaluate("(node) => node.hidden") is False
            browser.close()
    except Exception as exc:
        if "Executable doesn't exist" in str(exc) or "executable doesn't exist" in str(exc):
            pytest.skip("Playwright Chromium is not installed")
        raise
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

