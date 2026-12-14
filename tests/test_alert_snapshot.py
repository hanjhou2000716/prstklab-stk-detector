import hashlib
import json
from http.client import HTTPConnection
from threading import Thread
from urllib.parse import urlencode

import pytest

from src.alert_archive import AlertArchiveError
from src.alert_snapshot import AlertSnapshotIdentity, load_snapshot_source, render_snapshot_html
from src.alert_snapshot_http import snapshot_response
from src.alert_snapshot_preview import preview_server
from src.alert_snapshot_publication import (
    http_snapshot_transport,
    import_legacy_snapshot,
    load_verified_release_snapshot,
    publish_notification_snapshot,
)
from src.alert_snapshot_store import LIFETIME_SECONDS, AlertSnapshotStore
from src.release_gate import ReleaseGateResult


def test_snapshot_transport_keeps_write_token_out_of_public_read(monkeypatch):
    from types import SimpleNamespace

    calls = []

    def put(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=204)

    cached = True

    def get(url, **kwargs):
        calls.append((url, kwargs))
        header = "public, max-age=60" if cached else "private, no-store"
        return SimpleNamespace(status_code=200, headers={"Cache-Control": header}, content=b"snapshot")

    monkeypatch.setattr("src.alert_snapshot_publication.requests.put", put)
    monkeypatch.setattr("src.alert_snapshot_publication.requests.get", get)
    transport = http_snapshot_transport("https://example.test/internal/snapshots", "fixture-token")
    transport.stage("key", b"snapshot", 123)
    transport.confirm("key", 100)
    assert calls[0][0].endswith("/key/stage") and calls[0][1]["json"]["deadline"] == 123
    assert calls[1][0].endswith("/key/confirm") and calls[1][1]["json"]["sent_at"] == 100
    assert all(call[1]["headers"]["Authorization"] == "Bearer fixture-token" for call in calls)
    url = "https://example.test/detector/notification/key"
    with pytest.raises(AlertArchiveError, match="snapshot_public_read_rejected"):
        transport.read_public(url)
    cached = False
    assert transport.read_public(url) == b"snapshot"
    assert all("Authorization" not in kwargs["headers"] for _, kwargs in calls[2:])
    assert all(kwargs["allow_redirects"] is False for _, kwargs in calls)


@pytest.mark.parametrize("slot", ["morning", "pre_open", "post_close"])
def test_verified_snapshot_renders_original_content_and_links(slot):
    identity = AlertSnapshotIdentity(slot, "release", "market", "observation")
    alert = {
        **identity.fields(),
        "canonical_content_hash": "a" * 64,
        "title": "原文 <script>",
        "report_summary": {"text": "原始報告總結"},
        "briefing": {"session_news_summary": {"headline": "原始新聞", "summary": "市場背景"}},
        "created_at": "2026-12-09T14:42:00+08:00",
        "market_evidence": [{
            "ticker": "TAIEX", "price": 41000, "change_percent": -0.25,
            "source_url": "https://exchange.example/close?day=2026-12-09",
        }],
        "source_evidence": [{"url": "source?x=1&y=2"}, {"url": "javascript:alert(1)"}],
    }
    body = json.dumps(alert).encode()
    row = {**alert, "sha256": hashlib.sha256(body).hexdigest()}
    live_url = "https://example.test/detector/"
    html = render_snapshot_html(body, row, identity, live_url=live_url)
    assert "原文 &lt;script&gt;" in html
    assert "原始報告總結" in html and "原始新聞" in html and "市場背景" in html
    assert "TAIEX · 41000 · -0.25" in html
    assert 'href="https://exchange.example/close?day=2026-12-09"' in html
    assert 'href="https://example.test/detector/source?x=1&amp;y=2"' in html
    assert 'href="https://example.test/detector/"' in html
    assert "javascript:" not in html
    assert "<script" not in html
    with pytest.raises(AlertArchiveError, match="snapshot_source_digest_mismatch"):
        render_snapshot_html(body + b" ", row, identity, live_url=live_url)


def test_retention_survives_restart_and_retry(tmp_path):
    path = tmp_path / "snapshots.sqlite"
    store = AlertSnapshotStore(path)
    store.stage("first", b"original", deadline=120, now=100)
    assert store.read("first", now=101) == (200, b"original")
    store.confirm_sent("first", sent_at=110)
    store.stage("second", b"original", deadline=140, now=120)
    store.confirm_sent("second", sent_at=130)
    store.confirm_sent("first", sent_at=140)
    reopened = AlertSnapshotStore(path)
    expires_at = 110 + LIFETIME_SECONDS
    assert reopened.read("first", now=expires_at - 60) == (200, b"original")
    assert reopened.read("first", now=expires_at) == (410, None)
    assert reopened.purge(now=expires_at) == 1
    assert reopened.read("second", now=expires_at) == (200, b"original")
    with pytest.raises(AlertArchiveError, match="snapshot_publication_conflict"):
        reopened.stage("first", b"original", deadline=expires_at + 10, now=expires_at)
    assert reopened.read("first", now=expires_at + 1) == (410, None)


def test_snapshot_http_returns_original_or_expiry_without_live_fetch(tmp_path):
    store = AlertSnapshotStore(tmp_path / "snapshots.sqlite")
    live = "https://example.test/detector/"
    store.stage("first", b"<article>original</article>", deadline=120, now=100)
    store.confirm_sent("first", sent_at=110)
    store.stage("second", b"<article>updated</article>", deadline=140, now=120)
    expires_at = 110 + LIFETIME_SECONDS
    status, headers, body = snapshot_response(store, "first", now=expires_at - 60, live_url=live)
    assert status == 200
    assert body == b"<article>original</article>"
    assert "no-store" in dict(headers)["Cache-Control"]
    assert dict(headers)["CDN-Cache-Control"] == "no-store"
    status, _, body = snapshot_response(store, "first", now=expires_at, live_url=live)
    assert status == 410
    assert "此通知快照已逾期" in body.decode()
    assert b"original" not in body and b"updated" not in body
    assert f'href="{live}"' in body.decode()
    status, _, body = snapshot_response(store, "missing", now=expires_at, live_url=live)
    assert status == 404
    assert "此通知無法驗證" in body.decode()


def test_same_origin_post_close_preview(tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    index = site / "index.html"
    index.write_bytes(b"<h1>old live</h1>")
    store = AlertSnapshotStore(tmp_path / "snapshots.sqlite")
    identity = AlertSnapshotIdentity("post-close", "release", "market", "observation")
    alert = {
        **identity.fields(), "canonical_content_hash": "a" * 64,
        "title": "original close", "market_evidence": [{"ticker": "TAIEX", "price": 41000}],
    }
    raw = json.dumps(alert).encode()
    row = {**alert, "sha256": hashlib.sha256(raw).hexdigest()}
    now = 100
    base_path = "/prstklab-stk-detector"
    with preview_server(
        site, store, clock=lambda: now, write_token="synthetic-token", base_path=base_path,
    ) as server:
        nurse = Thread(target=server.serve_forever)
        nurse.start()
        try:
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)

            def update(key, operation, payload, *, token="synthetic-token"):
                connection.request(
                    "PUT", f"/internal/snapshots/{key}/{operation}",
                    json.dumps(payload), {"Authorization": f"Bearer {token}"},
                )
                response = connection.getresponse()
                response.read()
                return response.status

            def stage(key, html):
                payload = {"html": html.decode(), "deadline": 120}
                assert update(key, "stage", payload, token="wrong") == 403
                assert store.read(key, now=now) == (404, None)
                assert update(key, "stage", payload) == 204

            def read_public(url):
                prefix = "https://preview.example"
                assert url.startswith(prefix + base_path + "/notification/")
                connection.request("GET", url.removeprefix(prefix))
                response = connection.getresponse()
                assert response.status == 200
                return response.read()

            key, url = publish_notification_snapshot(
                raw, row, identity, delivery_key="synthetic-delivery", live_url=f"https://preview.example{base_path}/",
                publish=stage,
                read_public=read_public,
            )
            initial = read_public(url)
            assert b"original close" in initial and b"41000" in initial
            assert b"<script" not in initial
            from base64 import b64encode

            style = initial.split(b"<style>", 1)[1].split(b"</style>", 1)[0]
            assert b"color-scheme:light;background:#fff;color:#161616" in style
            digest = b64encode(hashlib.sha256(style).digest()).decode()
            connection.request("HEAD", url.removeprefix("https://preview.example"))
            head = connection.getresponse()
            assert head.status == 200
            assert f"'sha256-{digest}'" in head.getheader("Content-Security-Policy")
            head.read()
            now = 111
            assert update(key, "confirm", {"sent_at": 110}) == 204
            connection.request("GET", f"{base_path}/")
            assert connection.getresponse().read() == b"<h1>old live</h1>"
            index.write_bytes(b"<h1>new live</h1>")
            connection.request("GET", f"{base_path}/")
            assert connection.getresponse().read() == b"<h1>new live</h1>"
            now = 110 + LIFETIME_SECONDS - 60
            assert read_public(url) == initial
            now = 110 + LIFETIME_SECONDS
            assert store.purge(now=now) == 1
            connection.close()
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            connection.request("GET", f"{base_path}/notification/{key}")
            response = connection.getresponse()
            assert response.status == 410
            assert response.getheader("CDN-Cache-Control") == "no-store"
            assert "此通知快照已逾期" in response.read().decode()
            connection.close()
        finally:
            server.shutdown()
            nurse.join()


def test_publication_checks_same_origin_readback_before_returning_link():
    identity = AlertSnapshotIdentity("post-close", "release", "market", "observation")
    alert = {**identity.fields(), "canonical_content_hash": "a" * 64, "title": "原文"}
    body = json.dumps(alert).encode()
    row = {**alert, "sha256": hashlib.sha256(body).hexdigest()}
    objects = {}
    live_url = "https://example.test/detector/"

    def read_public(url):
        assert url.startswith(live_url + "notification/")
        return objects[url.rsplit("/", 1)[-1]]

    def publish(delivery_key, read=read_public):
        return publish_notification_snapshot(
            body, row, identity, delivery_key=delivery_key, live_url=live_url,
            publish=objects.__setitem__, read_public=read,
        )

    key, url = publish("recipient-a")
    assert publish("recipient-a") == (key, url)
    assert publish("recipient-b")[0] != key
    with pytest.raises(AlertArchiveError, match="snapshot_publication_readback_mismatch"):
        publish("recipient-a", read=lambda _: b"stale release")


@pytest.mark.parametrize("duplicate", [False, True])
def test_selects_exact_release_alert_from_verified_index(duplicate):
    identity = AlertSnapshotIdentity("post-close", "release", "market", "observation")
    alert = {**identity.fields(), "canonical_content_hash": "a" * 64}
    body = json.dumps(alert).encode()
    row = {**alert, "path": "alerts/close.json", "sha256": hashlib.sha256(body).hexdigest()}
    rows = [row, row if duplicate else {**row, "release_id": "old-release"}]
    index = json.dumps({"alerts": rows}).encode()
    calls = []

    def read(path):
        calls.append(path)
        return body

    digest = hashlib.sha256(index).hexdigest()
    if duplicate:
        with pytest.raises(AlertArchiveError, match="snapshot_index_match_count_invalid"):
            load_snapshot_source(index, index_sha256=digest, identity=identity, read_alert=read)
        assert calls == []
    else:
        assert load_snapshot_source(index, index_sha256=digest, identity=identity, read_alert=read) == (body, row)
        assert calls == ["alerts/close.json"]


def test_release_snapshot_uses_public_gate_index_digest(tmp_path):
    identity = AlertSnapshotIdentity("post-close", "release", "market", "observation")
    alert = {**identity.fields(), "canonical_content_hash": "a" * 64}
    body = json.dumps(alert).encode()
    row = {**alert, "path": "alerts/close.json", "sha256": hashlib.sha256(body).hexdigest()}
    index = json.dumps({"alerts": [row]}).encode()
    (tmp_path / "alerts").mkdir()
    (tmp_path / row["path"]).write_bytes(body)
    index_path = tmp_path / "alert-index.json"
    index_path.write_bytes(index)
    gate = ReleaseGateResult(
        allowed=True, release_id="release", snapshot_id="market",
        manifest={"artifact_hashes": {"alert-index.json": hashlib.sha256(index).hexdigest()}},
    )
    assert load_verified_release_snapshot(tmp_path, gate, identity) == (body, row)
    index_path.write_bytes(index + b" ")
    with pytest.raises(AlertArchiveError, match="snapshot_index_digest_mismatch"):
        load_verified_release_snapshot(tmp_path, gate, identity)


def test_legacy_link_only_serves_verified_original_within_retention(tmp_path):
    store = AlertSnapshotStore(tmp_path / "snapshots.sqlite")
    identity = AlertSnapshotIdentity("post-close", "release", "market", "observation")
    alert = {**identity.fields(), "title": "verified original", "canonical_content_hash": "a" * 64}
    body = json.dumps(alert).encode()
    row = {**alert, "sha256": hashlib.sha256(body).hexdigest()}
    now = 200
    base_path = "/prstklab-stk-detector"
    live_url = f"https://example.test{base_path}/"
    params = dict(zip(("alert", "release", "snapshot", "observation"), identity.fields().values(), strict=True))
    route = f"{base_path}/?{urlencode(params)}"
    site = tmp_path / "site"
    site.mkdir()
    with preview_server(site, store, clock=lambda: now, base_path=base_path) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)

        def read(path):
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, response.read()

        try:
            assert read(route)[0] == 404
            with pytest.raises(AlertArchiveError, match="snapshot_source_digest_mismatch"):
                import_legacy_snapshot(store, body + b" ", row, identity, live_url=live_url, sent_at=100, now=now)
            assert read(route)[0] == 404
            import_legacy_snapshot(store, body, row, identity, live_url=live_url, sent_at=100, now=now)
            status, html = read(route)
            assert status == 200 and b"verified original" in html
            assert read(route + "&release=forged")[0] == 404
            assert read(route.replace("observation=observation", "observation=wrong"))[0] == 404
            now = 100 + LIFETIME_SECONDS
            status, html = read(route)
            assert status == 410 and b"verified original" not in html
            assert "此通知快照已逾期" in html.decode()
            with pytest.raises(AlertArchiveError, match="snapshot_legacy_time_invalid"):
                import_legacy_snapshot(store, body, row, identity, live_url=live_url, sent_at=100, now=now)
        finally:
            connection.close()
            server.shutdown()
            thread.join()

@pytest.mark.parametrize("slot", ["morning", "pre_open", "post_close"])
def test_explicit_empty_observation_requires_verified_routine_snapshot(slot):
    from src.alert_snapshot import verify_snapshot_source

    identity = AlertSnapshotIdentity("n1", "r1", "s1", "", routine_slot=slot)
    alert = {
        **identity.fields(), "kind": "market_briefing", "briefing": {"slot": slot},
        "title": "Original report", "canonical_content_hash": "a" * 64,
    }

    def verify(document, row, intended=identity):
        body = json.dumps(document).encode()
        return verify_snapshot_source(body, {**row, "sha256": hashlib.sha256(body).hexdigest()}, intended)

    assert verify(alert, alert)["title"] == "Original report"
    assert "Original report" in render_snapshot_html(
        json.dumps(alert).encode(),
        {**alert, "sha256": hashlib.sha256(json.dumps(alert).encode()).hexdigest()},
        identity, live_url="https://example.test/",
    )
    with pytest.raises(AlertArchiveError, match="snapshot_index_identity_mismatch"):
        verify(alert, alert, AlertSnapshotIdentity("n1", "r1", "s1", ""))
    incomplete = {key: value for key, value in alert.items() if key != "observation_id"}
    with pytest.raises(AlertArchiveError, match="snapshot_index_identity_mismatch"):
        verify(alert, incomplete)
    with pytest.raises(AlertArchiveError, match="snapshot_index_identity_mismatch"):
        verify(alert, {**alert, "observation_id": "different"})
    with pytest.raises(AlertArchiveError, match="snapshot_source_identity_mismatch"):
        verify(incomplete, alert)
    with pytest.raises(AlertArchiveError, match="snapshot_source_identity_mismatch"):
        verify({**alert, "observation_id": "different"}, alert)
    with pytest.raises(AlertArchiveError, match="snapshot_source_routine_slot_mismatch"):
        verify({**alert, "kind": "major_event"}, alert)
    with pytest.raises(AlertArchiveError, match="snapshot_source_routine_slot_mismatch"):
        verify({**alert, "briefing": {"slot": "pre_open" if slot == "post_close" else "post_close"}}, alert)
    with pytest.raises(AlertArchiveError, match="snapshot_source_content_hash_mismatch"):
        verify({**alert, "canonical_content_hash": "b" * 64}, alert)
