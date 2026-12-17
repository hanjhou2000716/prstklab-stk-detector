from pathlib import Path


def test_mini_app_deploys_both_brand_assets():
    root = Path(__file__).resolve().parents[1]
    page = (root / "site" / "index.html").read_text(encoding="utf-8")

    for filename in ("PRStK-Remove.png", "D.inv-removebg-preview.png"):
        assert (root / "site" / "assets" / filename).is_file()
        assert f"assets/{filename}" in page


def test_mini_app_keeps_market_session_and_last_updated_time_without_quote_metadata():
    root = Path(__file__).resolve().parents[1]
    page = (root / "site" / "index.html").read_text(encoding="utf-8")
    app = (root / "site" / "app.js").read_text(encoding="utf-8")

    assert 'id="quote-as-of"' not in page
    assert 'id="market-status"' in page
    assert "session-grid" not in page
    assert "renderQuoteFreshness" not in app


def test_mini_app_has_visible_index_and_strategy_sections():
    root = Path(__file__).resolve().parents[1]
    page = (root / "site" / "index.html").read_text(encoding="utf-8")
    app = (root / "site" / "app.js").read_text(encoding="utf-8")

    assert 'id="index-list"' in page
    assert 'id="research-list"' in page
    assert "renderQuoteList" in app


def test_mini_app_exposes_release_bound_external_intelligence():
    root = Path(__file__).resolve().parents[1]
    page = (root / "site" / "index.html").read_text(encoding="utf-8")
    app = (root / "site" / "app.js").read_text(encoding="utf-8")
    assert 'id="briefing-system-analysis"' in page
    assert 'id="external-intelligence-content"' in page
    assert "renderExternalIntelligence(snapshot)" in app
    assert "等待官方核對／市場同步" in app
    assert "qualifying_item_count" in app
    assert "pending_cluster_count" in app
    assert "last_importance_gte_9_at" in app
    assert "last_importance_ge9_at" in app
    assert "最近解析" in app
    assert "financialjuice_priority_decisions" in app
    assert "供應商優先：未達 8/10" in app
    assert "供應商優先：同事件已通知" in app
    assert "供應商優先：可通知" in app
    assert "item.event || item.chinese_translation" in app
    assert "item.why_important || item.ai_commentary" in app
    assert "item.possible_linkage || item.possible_impact" in app
    assert "item.stock_observation || item.watch" in app


def test_mini_app_renders_event_text_without_injecting_untrusted_links():
    root = Path(__file__).resolve().parents[1]
    app = (root / "site" / "app.js").read_text(encoding="utf-8")

    assert "renderEvents" in app
    assert "event.title" in app
    assert "同步市場訊號" in app
    assert "同步市場訊號（最多三則）" not in app
    assert "signal-card" in app


def test_mini_app_can_show_a_verified_external_alert_from_the_public_snapshot():
    root = Path(__file__).resolve().parents[1]
    app = (root / "site" / "app.js").read_text(encoding="utf-8")

    assert "activeExternalAlert" in app
    assert "external_alert" in app
    assert "externalAlertProfile" in app
    assert "已核對外部快訊" in app
    assert "href=\"${event.url}" not in app


def test_mini_app_has_a_detailed_alert_card_and_compact_brief_title():
    root = Path(__file__).resolve().parents[1]
    page = (root / "site" / "index.html").read_text(encoding="utf-8")
    app = (root / "site" / "app.js").read_text(encoding="utf-8")

    assert 'id="alert-card"' in page
    assert 'id="alert-quote-grid"' in page
    assert 'id="alert-stock-observation"' in page
    assert 'class="alert-brief-list"' in page
    assert 'role="list"' in page
    assert "renderAlertCard" in app
    assert "renderAlertTrace" in app
    assert "renderSourceHealth" in app
    assert "safeHttpsUrl" in app
    assert "event.brief_title" in app
    assert 'event.title || event.event || `${event.short_label || "公開事件"}｜市場事件`' in app
    assert "event.stock_observation" in app


def test_mini_app_alert_card_consumes_fj_semantics_and_market_evidence():
    root = Path(__file__).resolve().parents[1]
    app = (root / "site" / "app.js").read_text(encoding="utf-8")

    assert "event.possible_linkage || event.possible_impact" in app
    assert "event.market_evidence" in app
    assert "alertLinkedMarketNames" in app
    assert "compactQuoteMeta(item)" in app
    assert "已連動市場：${escapeHtml(linkedMarkets)}；報價待取得" in app


def test_mini_app_strategy_cards_render_price_change_and_strategy_emphasis():
    root = Path(__file__).resolve().parents[1]
    app = (root / "site" / "app.js").read_text(encoding="utf-8")
    styles = (root / "site" / "styles.css").read_text(encoding="utf-8")

    assert "research-price" in app
    assert "researchStrategyLabel" in app
    assert "researchStrategyTags" in app
    assert "research-strategies" in app
    assert ".strategy-chip" in styles
    assert ".research-price.market-up" in styles
    assert "報價待完整掃描" in app
    assert "本益比 ${Number(item.pe).toFixed(1)}" in app


def test_value_cards_keep_a_compact_public_label_instead_of_rule_chips():
    root = Path(__file__).resolve().parents[1]
    app = (root / "site" / "app.js").read_text(encoding="utf-8")

    assert 'if (item.strategy === "value") {\n    // Keep the six-condition evidence' in app
    assert 'return ["璞玉價值"];' in app


def test_mini_app_integrates_the_alert_into_risk_and_splits_research_by_market():
    root = Path(__file__).resolve().parents[1]
    page = (root / "site" / "index.html").read_text(encoding="utf-8")
    app = (root / "site" / "app.js").read_text(encoding="utf-8")

    assert 'href="#risk">風險' in page
    assert 'href="#market">市場' in page
    assert 'data-market="taiwan"' in page
    assert 'data-market="us"' in page
    assert "activeResearchMarket = \"taiwan\"" in app
    assert 'id="briefing-report"' in page
    assert "renderBriefing(snapshot.briefing, snapshot.generated_at)" in app


def test_mini_app_numbers_taiwan_and_us_news_independently():
    root = Path(__file__).resolve().parents[1]
    page = (root / "site" / "index.html").read_text(encoding="utf-8")

    assert 'id="taiwan-news" class="news-list numbered-list"' in page
    assert 'id="us-news" class="news-list numbered-list"' in page


def test_mini_app_binds_news_artifact_to_release_before_rendering():
    root = Path(__file__).resolve().parents[1]
    app = (root / "site" / "app.js").read_text(encoding="utf-8")
    assert 'artifactTexts["news.json"]' in app
    assert "news.market_snapshot_id" in app
    assert "manifest.news_snapshot_id" in app
    assert "snapshot.news = news" in app
    assert "news?.markets || news?.intelligence || news || null" in app
    assert "snapshot.news = news" in app
    assert "stories.slice(0, 5)" in app
    assert "collection_state" in app
    assert "source_failure_count" in app


def test_mini_app_orders_sections_and_uses_strategy_match_scores():
    root = Path(__file__).resolve().parents[1]
    page = (root / "site" / "index.html").read_text(encoding="utf-8")
    app = (root / "site" / "app.js").read_text(encoding="utf-8")

    assert page.index('id="risk"') < page.index('id="market"') < page.index('id="research"') < page.index('id="news"')
    assert "璞玉價值" in page
    assert "strategyScore" in app
    assert "共振相符度" in app
    assert "items.slice(0, 5)" in app


def test_mini_app_hides_quote_metadata_from_the_dashboard():
    root = Path(__file__).resolve().parents[1]
    app = (root / "site" / "app.js").read_text(encoding="utf-8")

    assert "quoteFreshness" not in app
    assert "market-up" in app
    assert "market-down" in app


def test_mini_app_loads_only_a_hash_verified_release():
    root = Path(__file__).resolve().parents[1]
    app = (root / "site" / "app.js").read_text(encoding="utf-8")

    assert 'data/release-manifest.json' in app
    assert 'PUBLISHABLE_RELEASE_STATUSES.has(manifest.status)' in app
    assert "artifact_hashes" in app
    assert "crypto.subtle.digest" in app
    assert "research snapshot does not match release" in app
    assert "event snapshot does not match release" in app
    assert "發布資料不完整" in app


def test_mini_app_bootstraps_first_paint_and_defers_large_artifacts():
    root = Path(__file__).resolve().parents[1]
    app = (root / "site" / "app.js").read_text(encoding="utf-8")
    assert "bootstrap_artifacts" in app
    assert "LAST_GOOD_BOOTSTRAP_KEY" in app
    assert "loadFullRelease(manifest)" in app
    assert "full-release-verified" in app
    assert "cache: revalidate ? \"no-cache\" : \"default\"" in app
    assert "cacheBust" not in app


def test_verified_artifacts_are_content_addressed_against_cache_skew():
    root = Path(__file__).resolve().parents[1]
    app = (root / "site" / "app.js").read_text(encoding="utf-8")

    # New manifest + stale cached artifact (Pages publish / Telegram WebView)
    # must not fail hash verification: URLs carry the expected hash and a
    # mismatch revalidates before failing closed.
    assert "?sha=${expectedHash}" in app
    assert "revalidate: true" in app
    assert "?sha=${String(row.sha256)}" in app
