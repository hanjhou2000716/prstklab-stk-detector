"""HTTP rendering for the immutable notification route."""

from html import escape

from src.alert_archive import AlertArchiveError
from src.alert_snapshot_store import AlertSnapshotStore

SNAPSHOT_HEADERS = (
    ("Content-Type", "text/html; charset=utf-8"),
    ("Cache-Control", "private, no-store, max-age=0"),
    ("CDN-Cache-Control", "no-store"),
    ("Content-Security-Policy", "default-src 'none'; style-src 'sha256-xRGtdzLQqZ4cjMMeGFZJb3idS9Q7kjHu7B5S6poLR3Y='; base-uri 'none'; form-action 'none'"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
)


def snapshot_response(
    store: AlertSnapshotStore, key: str, *, now: int, live_url: str,
) -> tuple[int, tuple[tuple[str, str], ...], bytes]:
    try:
        status, body = store.read(key, now=now)
    except AlertArchiveError:
        status, body = 409, None
    if body is None:
        message = "此通知快照已逾期" if status == 410 else "此通知無法驗證"
        body = (
            '<!doctype html><html lang="zh-Hant"><meta charset="utf-8">'
            f'<title>{message}</title><main><h1>{message}</h1>'
            f'<a href="{escape(live_url)}">查看即時 Detector</a></main></html>'
        ).encode()
    return status, SNAPSHOT_HEADERS, body
