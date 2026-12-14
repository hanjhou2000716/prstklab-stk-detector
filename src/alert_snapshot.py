"""Verify the exact published alert before copying it into snapshot storage."""

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from html import escape
from typing import Any
from urllib.parse import urljoin, urlsplit

from src.alert_archive import AlertArchiveError, validate_alert_path, validate_alert_sha256


@dataclass(frozen=True)
class AlertSnapshotIdentity:
    notification_id: str
    release_id: str
    snapshot_id: str
    observation_id: str
    routine_slot: str = ""

    def fields(self) -> dict[str, str]:
        return {
            "notification_id": self.notification_id,
            "release_id": self.release_id,
            "snapshot_id": self.snapshot_id,
            "observation_id": self.observation_id,
        }


def load_snapshot_source(
    index_body: bytes, *, index_sha256: str, identity: AlertSnapshotIdentity,
    read_alert: Callable[[str], bytes],
) -> tuple[bytes, dict[str, Any]]:
    """Select one alert from the exact release index accepted by the public gate."""
    if hashlib.sha256(index_body).hexdigest() != validate_alert_sha256(index_sha256):
        raise AlertArchiveError("snapshot_index_digest_mismatch")
    try:
        index = json.loads(index_body)
    except ValueError as exc:
        raise AlertArchiveError("snapshot_index_invalid") from exc
    rows = index.get("alerts") if isinstance(index, dict) else None
    if not isinstance(rows, list):
        raise AlertArchiveError("snapshot_index_invalid")
    matches = [
        row for row in rows if isinstance(row, dict)
        and row.get("notification_id") == identity.notification_id
        and row.get("release_id") == identity.release_id
    ]
    if len(matches) != 1:
        raise AlertArchiveError("snapshot_index_match_count_invalid")
    row = matches[0]
    path = validate_alert_path(str(row.get("path") or "").removeprefix("data/"))
    try:
        body = read_alert(path)
    except FileNotFoundError as exc:
        raise AlertArchiveError("snapshot_source_missing") from exc
    verify_snapshot_source(body, row, identity)
    return body, row


def verify_snapshot_source(
    body: bytes, index_row: Mapping[str, object], identity: AlertSnapshotIdentity,
) -> dict[str, Any]:
    """Bind published bytes to both the release index and the notification."""
    fields = identity.fields()
    allow_empty_observation = identity.observation_id == "" and identity.routine_slot in {"morning", "pre_open", "post_close"}
    if any(
        (not value and not (key == "observation_id" and allow_empty_observation))
        or index_row.get(key) != value
        for key, value in fields.items()
    ):
        raise AlertArchiveError("snapshot_index_identity_mismatch")
    if hashlib.sha256(body).hexdigest() != validate_alert_sha256(index_row.get("sha256")):
        raise AlertArchiveError("snapshot_source_digest_mismatch")
    try:
        alert = json.loads(body)
    except (ValueError, UnicodeError) as exc:
        raise AlertArchiveError("snapshot_source_invalid_json") from exc
    if not isinstance(alert, dict) or any(alert.get(key) != value for key, value in fields.items()):
        raise AlertArchiveError("snapshot_source_identity_mismatch")
    if allow_empty_observation:
        briefing = alert.get("briefing")
        if alert.get("kind") != "market_briefing" or not isinstance(briefing, dict) or briefing.get("slot") != identity.routine_slot:
            raise AlertArchiveError("snapshot_source_routine_slot_mismatch")
    if alert.get("canonical_content_hash") != validate_alert_sha256(index_row.get("canonical_content_hash")):
        raise AlertArchiveError("snapshot_source_content_hash_mismatch")
    return alert


def _source_href(base_url: str, value: object) -> str:
    if not isinstance(value, str) or not value or any(ord(char) < 32 for char in value):
        return ""
    try:
        absolute = urljoin(base_url, value)
        parts = urlsplit(absolute)
        if parts.scheme in {"http", "https"} and parts.hostname and not parts.username and not parts.password:
            return absolute
    except ValueError:
        pass
    return ""


def render_snapshot_html(
    body: bytes, index_row: Mapping[str, object], identity: AlertSnapshotIdentity,
    *, live_url: str,
) -> str:
    """Render the verified notification without browser-side data dependencies."""
    alert = verify_snapshot_source(body, index_row, identity)
    if not _source_href("", live_url):
        raise AlertArchiveError("snapshot_live_url_invalid")
    title = escape(str(alert.get("title") or "Detector 通知快照"))
    sections = []
    report = alert.get("report_summary")
    briefing = alert.get("briefing")
    session = briefing.get("session_news_summary") if isinstance(briefing, dict) else None
    narrative = [alert.get(key) for key in (
        "public_short_message", "event", "why_important", "possible_linkage", "stock_observation",
    )]
    if isinstance(report, dict):
        narrative.append(report.get("text"))
    if isinstance(session, dict):
        narrative.extend((session.get("headline"), session.get("summary")))
    for value in dict.fromkeys(
        value.strip() for value in narrative if isinstance(value, str)
    ):
        if value and escape(value) != title:
            sections.append(f"<p>{escape(value)}</p>")
    quotes = []
    market_evidence = alert.get("market_evidence") or []
    for quote in market_evidence:
        if isinstance(quote, dict):
            values = (
                quote.get("ticker"), quote.get("price"),
                quote.get("change_percent", quote.get("change_pct")),
                quote.get("as_of"),
            )
            quotes.append("<li>" + " · ".join(escape(str(value)) for value in values if value is not None) + "</li>")
    links = []
    seen = set()
    for source in [alert, session, *(alert.get("source_evidence") or []), *market_evidence]:
        if not isinstance(source, dict):
            continue
        href = _source_href(live_url, source.get("source_url") or source.get("url"))
        if href and href not in seen:
            seen.add(href)
            label = escape(str(source.get("title") or source.get("source") or href))
            links.append(f'<li><a href="{escape(href)}">{label}</a></li>')
    market = "<h2>原始行情</h2><ul>" + "".join(quotes) + "</ul>" if quotes else ""
    sources = "<h2>來源</h2><ul>" + "".join(links) + "</ul>" if links else ""
    return (
        '<!doctype html><html lang="zh-Hant"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light">'
        "<style>html{color-scheme:light;background:#fff;color:#161616}body{font:1rem/1.6 system-ui,sans-serif;margin:0;padding:1rem;overflow-wrap:anywhere}main{max-width:48rem;margin:auto}a{color:#004ba8}</style>"
        f"<title>{title}</title><main><article><h1>{title}</h1>"
        f'<p>產生時間 <time>{escape(str(alert.get("created_at") or ""))}</time></p>'
        + "".join(sections) + market + sources
        + f'</article><a href="{escape(live_url)}">查看即時 Detector</a></main></html>'
    )
