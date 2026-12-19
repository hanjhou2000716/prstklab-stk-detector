from pathlib import Path

APP = Path("site/app.js").read_text(encoding="utf-8")


def test_mini_app_resolves_deep_link_only_with_matching_release():
    assert "new URLSearchParams(window.location.search)" in APP
    assert "requestedRelease !== manifestRelease" in APP
    assert "該訊息版本已歸檔或不可用" in APP
    assert "notification_view_context" in APP
    assert "renderResolvedDeepLink(snapshot, archived)" in APP
    assert "最新同事件版本" not in APP


def test_mini_app_does_not_replace_unknown_alert_with_current_event():
    assert "renderDeepLinkUnavailable(snapshot)" in APP
    assert "renderResolvedDeepLink(snapshot, event)" in APP
    assert "applyDeepLink(snapshot)" in APP


def test_mini_app_accepts_canonical_delivery_event_identities():
    assert "item.event_cluster_key" in APP
    assert "item.notification_id" in APP
    assert "item.story_id" in APP


def test_mini_app_verifies_snapshot_and_observation_identity():
    assert 'params.get("snapshot")' in APP
    assert 'params.get("observation")' in APP
    assert "knownSnapshots.includes(requestedSnapshot)" in APP
    assert "event.observation_id" in APP
    assert "canonical_content_hash" in APP
    assert "loadArchivedAlert(snapshot, requestedAlert, requestedRelease, requestedSnapshot, requestedObservation)" in APP
    assert "renderResolvedDeepLink(snapshot, latest)" not in APP


def test_mini_app_artifact_fetch_avoids_cors_preflight_and_has_same_origin_fallback():
    # A Cache-Control request header is not CORS-safelisted; sending it to
    # raw.githubusercontent.com triggers a preflight the raw host rejects,
    # so the Telegram WebView reports "Failed to fetch" for an existing
    # artifact.  Revalidation must rely on the fetch cache mode only.
    assert '"Cache-Control": "no-cache"' not in APP
    assert 'cache: revalidate ? "no-cache" : "default"' in APP
    # The commit-pinned artifact fetch falls back to the same-origin Pages
    # copy, still gated by the sha256 check.
    assert "const candidates = [{ url: alertUrl, options: fetchOptions }]" in APP
    assert "data/${alertPath}?sha=${String(row.sha256)}" in APP
