from __future__ import annotations

import functools
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - minimal environments
    sync_playwright = None


SITE_ROOT = Path(__file__).resolve().parents[1] / "site"


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, _format: str, *_args: object) -> None:
        pass


@pytest.mark.skipif(sync_playwright is None, reason="Playwright is not installed")
def test_consensus_entry_is_neutral_equal_and_keyboard_accessible() -> None:
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        functools.partial(QuietHandler, directory=str(SITE_ROOT)),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 320, "height": 900})
            page.route("**/telegram.org/**", lambda route: route.abort())
            page.goto(
                f"http://127.0.0.1:{server.server_port}/index.html?e2e=consensus-entry",
                wait_until="domcontentloaded",
            )
            links = page.locator(".quick-nav a")
            assert links.count() == 5
            assert [links.nth(i).inner_text() for i in range(5)] == ["風險", "市場", "研究", "新聞", "共識"]
            assert links.nth(4).get_attribute("class") is None
            assert links.nth(4).get_attribute("aria-label") == "開啟 CR Consensus Radar 共識雷達"
            assert links.nth(4).get_attribute("href") == "https://hanjhou2000716.github.io/consensus-radar/"

            for width in (320, 360, 375, 390, 412, 430, 768):
                page.set_viewport_size({"width": width, "height": 900})
                metrics = links.evaluate_all(
                    """items => items.map(item => {
                      const style = getComputedStyle(item);
                      const rect = item.getBoundingClientRect();
                      return {
                        background: style.backgroundColor,
                        color: style.color,
                        border: style.borderColor,
                        radius: style.borderRadius,
                        weight: style.fontWeight,
                        height: rect.height,
                        width: rect.width,
                        left: rect.left,
                        right: rect.right,
                        scrollWidth: item.scrollWidth,
                        clientWidth: item.clientWidth
                      };
                    })"""
                )
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert len({(m["background"], m["color"], m["border"], m["radius"], m["weight"]) for m in metrics}) == 1
                assert all(m["height"] >= 44 for m in metrics)
                assert all(m["scrollWidth"] <= m["clientWidth"] for m in metrics)
                assert all(m["left"] >= 0 and m["right"] <= width for m in metrics)

            links.nth(4).focus()
            page.keyboard.press("Shift+Tab")
            focus_style = links.nth(3).evaluate(
                "item => ({visible: item.matches(':focus-visible'), outline: getComputedStyle(item).outlineStyle, width: getComputedStyle(item).outlineWidth})"
            )
            assert focus_style["visible"]
            assert focus_style["outline"] != "none"
            assert focus_style["width"] == "2px"
            browser.close()
    except Exception as exc:
        if "Executable doesn't exist" in str(exc) or "executable doesn't exist" in str(exc):
            pytest.skip("Playwright Chromium is not installed")
        raise
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
