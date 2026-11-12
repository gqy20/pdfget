"""Exercise event ordering, permission waits and real browser file persistence."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import pdfget.cnki_browser as module
from pdfget.cnki_browser import CNKIBrowser, CNKIError
from pdfget.cnki_download import CNKIDownloader

PDF = b"%PDF-1.7\nBrowser file\n%%EOF\n"
URL = "https://kns.cnki.net/kcms2/article/abstract?v=fixture"


class Emitter:
    def __init__(self):
        self.listeners = defaultdict(list)

    def on(self, event, callback):
        self.listeners[event].append(callback)

    def remove_listener(self, event, callback):
        self.listeners[event].remove(callback)

    def emit(self, event, value):
        for callback in list(self.listeners[event]):
            callback(value)


class Page(Emitter):
    def __init__(self, context, clock, after=2):
        super().__init__()
        self.context = context
        self.clock = clock
        self.after = after
        self.clicks = 0
        self.emitted = False
        self.closed = False

    def evaluate(self, *args):
        return None

    def locator(self, *args):
        return SimpleNamespace(click=self.click, evaluate=lambda *args: None)

    def click(self, **kwargs):
        self.clicks += 1
        self.context.emit(
            "response",
            SimpleNamespace(
                status=200,
                headers={
                    "content-type": "application/pdf",
                    "content-disposition": "attachment; filename=file.pdf",
                },
                request=SimpleNamespace(frame=SimpleNamespace(page=self)),
            ),
        )

    def wait_for_timeout(self, milliseconds):
        self.clock[0] += milliseconds / 1000
        if self.after is not None and self.clock[0] >= self.after and not self.emitted:
            self.emitted = True
            self.emit(
                "download",
                SimpleNamespace(
                    suggested_filename="file.pdf",
                    save_as=lambda p: Path(p).write_bytes(PDF),
                    failure=lambda: None,
                ),
            )


def driver(monkeypatch, after=2):
    clock = [0.0]
    context = Emitter()
    page = Page(context, clock, after)
    browser = CNKIBrowser()
    browser.context, browser.page = context, page
    browser.candidates = {
        "body:pdf": {"url": "https://bar.cnki.net/bar/download/order?id=fresh"}
    }
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module, "CNKI_DOWNLOAD_WAIT", 1)
    monkeypatch.setattr(module, "CNKI_PERMISSION_WAIT", 3)
    return browser, page


def test_permission_wait_clicks_once_and_saves_when_download_arrives(
    tmp_path, monkeypatch
):
    browser, page = driver(monkeypatch)
    waits = []
    path = tmp_path / "file.part"
    browser.transfer("body:pdf", path, waits.append)
    assert waits == ["waiting_permission"]
    assert path.read_bytes() == PDF and page.clicks == 1
    assert not browser.context.listeners["page"]
    assert not browser.context.listeners["response"]
    assert not page.listeners["download"]


def test_permission_timeout_is_wait_state_not_repeat_clicks(tmp_path, monkeypatch):
    browser, page = driver(monkeypatch, after=None)
    waits = []
    with pytest.raises(CNKIError) as exc:
        browser.transfer("body:pdf", tmp_path / "file.part", waits.append)
    assert exc.value.status == "waiting_permission"
    assert waits == ["waiting_permission"] and page.clicks == 1


def test_download_arriving_at_wait_deadline_is_saved(tmp_path, monkeypatch):
    browser, page = driver(monkeypatch, after=4)
    path = tmp_path / "file.part"
    browser.transfer("body:pdf", path, Mock())
    assert path.read_bytes() == PDF and page.clicks == 1


def test_popup_html_expiry_is_observed_before_permission_wait(tmp_path, monkeypatch):
    browser, page = driver(monkeypatch, after=None)
    popup = Emitter()
    popup.opener = lambda: page
    popup.close = Mock()
    popup.locator = lambda *args: SimpleNamespace(
        inner_text=lambda **kw: "下载链接已失效"
    )

    def click(**kwargs):
        page.clicks += 1
        browser.context.emit("page", popup)

    page.click = click
    with pytest.raises(CNKIError) as exc:
        browser.transfer("body:pdf", tmp_path / "file.part", Mock())
    assert exc.value.status == "link_expired"
    popup.close.assert_called_once()


def test_unknown_download_start_is_waiting_download_not_false_permission(
    tmp_path, monkeypatch
):
    browser, page = driver(monkeypatch, after=None)
    page.click = lambda **kwargs: None
    waits = []
    with pytest.raises(CNKIError) as exc:
        browser.transfer("body:pdf", tmp_path / "file.part", waits.append)
    assert exc.value.status == "waiting_download"
    assert waits == ["waiting_download"]


def test_popup_captcha_waits_without_second_click_and_then_downloads(
    tmp_path, monkeypatch
):
    browser, page = driver(monkeypatch, after=2)
    popup = Emitter()
    popup.opener = lambda: page
    popup.close = Mock()
    popup.locator = lambda *args: SimpleNamespace(inner_text=lambda **kw: "安全验证")

    def click(**kwargs):
        page.clicks += 1
        browser.context.emit("page", popup)

    page.click = click
    waits = []
    path = tmp_path / "file.part"
    browser.transfer("body:pdf", path, waits.append)
    assert waits == ["needs_verification"]
    assert path.read_bytes() == PDF and page.clicks == 1


@pytest.mark.integration
def test_real_chrome_download_events_four_api_attachments_and_resume(
    tmp_path, monkeypatch
):
    """All network traffic is intercepted; no CNKI service or login is contacted."""
    playwright = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr(module, "CNKI_DOWNLOAD_WAIT", 2)
    monkeypatch.setattr(module, "CNKI_PERMISSION_WAIT", 3)
    with playwright.sync_playwright() as runtime:
        try:
            chrome = runtime.chromium.launch(channel="chrome", headless=True)
        except Exception as exc:
            pytest.skip(f"Local Chrome unavailable: {type(exc).__name__}")
        context = chrome.new_context(accept_downloads=True)
        requested = []

        def route(request_route):
            request = request_route.request
            if "/article/abstract" in request.url:
                request_route.fulfill(
                    content_type="text/html; charset=utf-8",
                    body="""<html><body>
                  <h1>浏览器集成样本</h1><input id='param-filename' value='TEST202501001'>
                  <input id='paramdbcode' value='CJFQ'>附加材料：
                  <a name='pdfDown' href='https://bar.cnki.net/bar/download/order?id=body'>PDF下载</a>
                  <script>fetch('/restapi/literature-api/v1/articles/attachments?v=test')</script>
                  </body></html>""",
                )
            elif "/articles/attachments" in request.url:
                request_route.fulfill(
                    json={
                        "code": 0,
                        "data": [
                            {
                                "metadata": [
                                    {"name": "FN", "value": f"FILE{i}"},
                                    {"name": "TI", "value": "重复名.pdf"},
                                ],
                                "relations": [
                                    {
                                        "url": f"https://bar.cnki.net/bar/download/order?id=att{i}"
                                    }
                                ],
                            }
                            for i in range(4)
                        ],
                    }
                )
            elif "/bar/download/order" in request.url:
                requested.append(request.url)
                assert request.headers.get("referer", "").startswith(
                    "https://kns.cnki.net/"
                )
                if request.url.endswith("id=body") and len(requested) == 1:
                    request_route.fulfill(
                        content_type="text/html; charset=utf-8",
                        body="<html><body>下载链接已失效</body></html>",
                    )
                else:
                    request_route.fulfill(
                        content_type="application/pdf",
                        headers={
                            "content-disposition": 'attachment; filename="file.pdf"'
                        },
                        body=PDF,
                    )
            else:
                request_route.abort()

        context.route("**/*", route)

        def make_browser():
            browser = CNKIBrowser()
            browser.fetcher.open_context = lambda: context
            browser.fetcher.close = lambda: None
            return browser

        try:
            first = CNKIDownloader(tmp_path, make_browser()).download(
                {"cnki_url": URL, "with_supplements": True}
            )
            assert first["success"], (first, requested)
            assert first["supplements"]["stats"]["success"] == 4
            assert len(requested) == 6  # Expired body link is refreshed once.
            assert Path(first["path"]).read_bytes() == PDF
            second = CNKIDownloader(tmp_path, make_browser()).download(
                {"cnki_url": URL, "with_supplements": True}
            )
            assert second["success"] and second["supplements"]["success"]
            assert len(requested) == 6  # No second download on resume.
        finally:
            context.close()
            chrome.close()
