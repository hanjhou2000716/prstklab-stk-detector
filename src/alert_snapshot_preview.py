"""Serve the Detector site and snapshot routes on one local preview origin."""

import argparse
import hashlib
import hmac
import json
import os
import re
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from src.alert_archive import AlertArchiveError
from src.alert_snapshot import AlertSnapshotIdentity, render_snapshot_html
from src.alert_snapshot_http import snapshot_response
from src.alert_snapshot_publication import legacy_snapshot_key
from src.alert_snapshot_store import AlertSnapshotStore


def preview_server(
    site: Path, store: AlertSnapshotStore, *, port: int = 0, clock=time.time, write_token: str = "",
    base_path: str = "",
) -> ThreadingHTTPServer:
    if not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)*", base_path):
        raise ValueError("invalid snapshot preview base path")
    if store.path.resolve().is_relative_to(site.resolve()):
        raise ValueError("snapshot database must be outside the static site")

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(site), **kwargs)

        def do_GET(self) -> None:
            self._respond(include_body=True)

        def do_HEAD(self) -> None:
            self._respond(include_body=False)

        def translate_path(self, path: str) -> str:
            return super().translate_path(path.removeprefix(base_path))

        def do_PUT(self) -> None:
            route = re.fullmatch(r"/internal/snapshots/([0-9a-f]{64})/(stage|confirm)", self.path)
            if route is None:
                self.send_error(404)
                return
            authorization = self.headers.get("Authorization", "").encode()
            if not write_token or not hmac.compare_digest(authorization, f"Bearer {write_token}".encode()):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 2_000_000:
                    raise ValueError
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict):
                    raise ValueError
                key, operation = route.groups()
                now = int(clock())
                if operation == "stage":
                    html, deadline = payload.get("html"), payload.get("deadline")
                    if not isinstance(html, str) or type(deadline) is not int or not now < deadline <= now + 3600:
                        raise ValueError
                    store.stage(key, html.encode(), deadline=deadline, now=now)
                else:
                    sent_at = payload.get("sent_at")
                    if type(sent_at) is not int or not 0 < sent_at <= now:
                        raise ValueError
                    store.confirm_sent(key, sent_at=sent_at)
            except AlertArchiveError:
                self.send_error(409)
                return
            except ValueError:
                self.send_error(400)
                return
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def _respond(self, *, include_body: bool) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            if base_path and not path.startswith(f"{base_path}/"):
                self.send_error(404)
                return
            path = path.removeprefix(base_path)
            legacy_fields = ("alert", "release", "snapshot", "observation")
            query = parse_qs(parsed.query, keep_blank_values=True)
            legacy = path == "/" and "alert" in query
            if not path.startswith("/notification/") and not legacy:
                if include_body:
                    super().do_GET()
                else:
                    super().do_HEAD()
                return
            match = re.fullmatch(r"/notification/([A-Za-z0-9_-]{1,160})", path)
            key = match.group(1) if match else ""
            if legacy and all(len(query.get(name, [])) == 1 and query[name][0] for name in legacy_fields):
                key = legacy_snapshot_key( AlertSnapshotIdentity(
                    *(query[name][0] for name in legacy_fields),
                ))
            status, headers, body = snapshot_response(store, key, now=int(clock()), live_url=f"{base_path}/")
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if include_body:
                self.wfile.write(body)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--base-path", default="")
    parser.add_argument("--sample", action="store_true", help="Serve a synthetic post-close snapshot")
    args = parser.parse_args()
    store = AlertSnapshotStore(args.database)
    stop = threading.Event()

    def clean() -> None:
        while not stop.is_set():
            store.purge(now=int(time.time()))
            stop.wait(15)

    with preview_server(
        args.site, store, port=args.port, write_token=os.getenv("DETECTOR_SNAPSHOT_TOKEN", ""),
        base_path=args.base_path,
    ) as server:
        origin = f"http://127.0.0.1:{server.server_port}{args.base_path}"
        if args.sample:
            now = int(time.time())
            key = f"sample-post-close-{now}"
            identity = AlertSnapshotIdentity(key, "sample-release", "sample-market", "sample-observation")
            alert = {
                **identity.fields(),
                "canonical_content_hash": "a" * 64,
                "title": "台股盤後｜合成預覽",
                "event": "此為離線驗收資料，不是即時報價。",
                "created_at": "2026-12-09T14:42:00+08:00",
                "market_evidence": [{"ticker": "TAIEX", "price": 41000}],
                "source_evidence": [{"title": "即時 Detector 預覽", "url": "./?from=snapshot#market"}],
            }
            raw = json.dumps(alert).encode()
            row = {**alert, "sha256": hashlib.sha256(raw).hexdigest()}
            html = render_snapshot_html(raw, row, identity, live_url=f"{origin}/")
            store.stage(key, html.encode(), deadline=now + 60, now=now)
            store.confirm_sent(key, sent_at=now)
            print(f"紅框 {origin}/notification/{key}", flush=True)
        cleaner = threading.Thread(target=clean, daemon=True)
        cleaner.start()
        try:
            print(f"藍框 {origin}/", flush=True)
            server.serve_forever()
        finally:
            stop.set()
            cleaner.join()


if __name__ == "__main__":
    main()
