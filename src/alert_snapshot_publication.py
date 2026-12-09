"""Prepare and verify a notification snapshot before attaching its link."""

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests

from src.alert_archive import AlertArchiveError
from src.alert_snapshot import AlertSnapshotIdentity, load_snapshot_source, render_snapshot_html
from src.alert_snapshot_store import LIFETIME_SECONDS, AlertSnapshotStore
from src.release_gate import ReleaseGateResult


@dataclass(frozen=True)
class SnapshotTransport:
    stage: Callable[[str, bytes, int], None]
    read_public: Callable[[str], bytes]
    confirm: Callable[[str, int], None]


def legacy_snapshot_key(identity: AlertSnapshotIdentity) -> str:
    material = json.dumps(identity.fields(), sort_keys=True).encode()
    return "legacy-" + hashlib.sha256(material).hexdigest()


def import_legacy_snapshot(
    store: AlertSnapshotStore, body: bytes, index_row: Mapping[str, object],
    identity: AlertSnapshotIdentity, *, live_url: str, sent_at: int, now: int,
) -> None:
    """Restore only verified original content with a proven send timestamp."""
    expires_at = sent_at + LIFETIME_SECONDS
    if sent_at <= 0 or sent_at > now or expires_at <= now:
        raise AlertArchiveError("snapshot_legacy_time_invalid")
    html = render_snapshot_html(body, index_row, identity, live_url=live_url).encode()
    key = legacy_snapshot_key(identity)
    store.stage(key, html, deadline=expires_at, now=now)
    store.confirm_sent(key, sent_at=sent_at)


def http_snapshot_transport(endpoint: str, token: str) -> SnapshotTransport:
    url = urlsplit(endpoint)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise AlertArchiveError("snapshot_service_url_invalid")
    if not token or any(not 33 <= ord(char) <= 126 for char in token):
        raise AlertArchiveError("snapshot_service_token_invalid")

    def update(key: str, operation: str, payload: dict[str, object]) -> None:
        try:
            response = requests.put(
                f"{endpoint.rstrip('/')}/{key}/{operation}", json=payload,
                headers={"Authorization": f"Bearer {token}"}, timeout=8, allow_redirects=False,
            )
        except requests.RequestException:
            raise AlertArchiveError("snapshot_service_unavailable") from None
        if response.status_code not in {200, 201, 204}:
            raise AlertArchiveError("snapshot_service_write_rejected")

    def read_public(link: str) -> bytes:
        try:
            response = requests.get(link, timeout=8, allow_redirects=False, headers={"Cache-Control": "no-cache"})
        except requests.RequestException:
            raise AlertArchiveError("snapshot_public_read_unavailable") from None
        if response.status_code != 200 or "no-store" not in response.headers.get("Cache-Control", "").lower():
            raise AlertArchiveError("snapshot_public_read_rejected")
        return response.content

    return SnapshotTransport(
        stage=lambda key, html, deadline: update(key, "stage", {"html": html.decode(), "deadline": deadline}),
        read_public=read_public,
        confirm=lambda key, sent_at: update(key, "confirm", {"sent_at": sent_at}),
    )


def load_verified_release_snapshot(
    data_directory: Path, gate: ReleaseGateResult, identity: AlertSnapshotIdentity,
) -> tuple[bytes, Mapping[str, object]]:
    """Load the sender's local copy only if it matches the public release gate."""
    if (
        not gate.allowed or gate.release_id != identity.release_id
        or gate.snapshot_id != identity.snapshot_id
    ):
        raise AlertArchiveError("snapshot_release_gate_identity_mismatch")
    hashes = gate.manifest.get("artifact_hashes")
    if not isinstance(hashes, dict) or not isinstance(hashes.get("alert-index.json"), str):
        raise AlertArchiveError("snapshot_release_index_digest_missing")
    try:
        index = (data_directory / "alert-index.json").read_bytes()
    except FileNotFoundError as exc:
        raise AlertArchiveError("snapshot_release_index_missing") from exc
    return load_snapshot_source(
        index, index_sha256=hashes["alert-index.json"], identity=identity,
        read_alert=lambda path: (data_directory / path).read_bytes(),
    )


def publish_notification_snapshot(
    body: bytes,
    index_row: Mapping[str, object],
    identity: AlertSnapshotIdentity,
    *,
    delivery_key: str,
    live_url: str,
    publish: Callable[[str, bytes], None],
    read_public: Callable[[str], bytes],
) -> tuple[str, str]:
    """Return a stable publication key and URL only after exact public readback."""
    try:
        live = urlsplit(live_url)
        if live.scheme != "https" or not live.hostname or live.username or live.password or not delivery_key:
            raise ValueError
    except ValueError as exc:
        raise AlertArchiveError("snapshot_publication_context_invalid") from exc
    key_material = {**identity.fields(), "delivery_key": delivery_key}
    key = hashlib.sha256(json.dumps(key_material, sort_keys=True).encode()).hexdigest()
    path = f"{live.path.rstrip('/')}/notification/{key}"
    url = urlunsplit((live.scheme, live.netloc, path, "", ""))
    html = render_snapshot_html(body, index_row, identity, live_url=live_url).encode()
    publish(key, html)
    if read_public(url) != html:
        raise AlertArchiveError("snapshot_publication_readback_mismatch")
    return key, url
