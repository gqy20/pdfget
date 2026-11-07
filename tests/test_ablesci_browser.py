#!/usr/bin/env python3
"""测试浏览器登录流程（playwright 懒加载、渠道降级、Cookie 提取验证）。"""

from __future__ import annotations

from pathlib import Path

import pytest

import pdfget.ablesci_browser as ab

pytestmark = pytest.mark.usefixtures("fast_sleep")


class FakePage:
    def __init__(self):
        self.gotos: list[str] = []

    def goto(self, url: str, wait_until: str | None = None):
        self.gotos.append(url)


class FakeContext:
    def __init__(self, cookie_schedule: list[list[dict]]):
        self.pages: list[FakePage] = [FakePage()]
        self._schedule = list(cookie_schedule)
        self._cursor = 0
        self.closed = False

    def cookies(self, url: str) -> list[dict]:
        if self._cursor < len(self._schedule):
            value = self._schedule[self._cursor]
            self._cursor += 1
            return value
        return self._schedule[-1] if self._schedule else []

    def new_page(self) -> FakePage:
        page = FakePage()
        self.pages.append(page)
        return page

    def close(self):
        self.closed = True


class FakeChromium:
    def __init__(self, contexts: list[FakeContext | Exception]):
        self._contexts = list(contexts)
        self.launched: list[tuple[str, dict]] = []

    def launch_persistent_context(self, user_data_dir: str, **kwargs):
        item = self._contexts.pop(0)
        if isinstance(item, Exception):
            raise item
        self.launched.append((user_data_dir, kwargs))
        return item


class FakePlaywright:
    def __init__(self, contexts: list[FakeContext | Exception]):
        self.chromium = FakeChromium(contexts)


class FakeFactory:
    def __init__(self, contexts: list[FakeContext | Exception]):
        self._playwright = FakePlaywright(contexts)

    def __call__(self):
        return self

    def __enter__(self):
        return self._playwright

    def __exit__(self, *args):
        return False


def _install(monkeypatch, contexts: list[FakeContext | Exception]):
    factory = FakeFactory(contexts)
    monkeypatch.setattr(ab, "_load_sync_playwright", lambda: factory)
    return factory


def test_not_installed_returns_none(monkeypatch):
    monkeypatch.setattr(ab, "_load_sync_playwright", lambda: None)
    assert ab.browser_login(verify=lambda c: True) is None


def test_login_success_on_first_poll(monkeypatch, tmp_path):
    context = FakeContext([[{"name": "ABLESCI_SESSION", "value": "abc"}]])
    factory = _install(monkeypatch, [context])
    seen: list[str] = []

    cookie = ab.browser_login(
        timeout=5, verify=lambda c: seen.append(c) is None or True
    )

    assert cookie == "ABLESCI_SESSION=abc"
    assert seen == ["ABLESCI_SESSION=abc"]
    assert context.closed is True
    # 临时 profile 被清理
    user_data_dir = factory._playwright.chromium.launched[0][0]
    assert not Path(user_data_dir).exists()


def test_login_waits_until_cookie_valid(monkeypatch):
    schedule = [
        [],
        [{"name": "OTHER", "value": "x"}],  # 验证不通过
        [{"name": "ABLESCI_SESSION", "value": "good"}],
    ]
    context = FakeContext(schedule)
    _install(monkeypatch, [context])

    cookie = ab.browser_login(
        timeout=30,
        verify=lambda c: "ABLESCI_SESSION" in c,
    )

    assert cookie == "ABLESCI_SESSION=good"


def test_login_timeout_raises(monkeypatch):
    context = FakeContext([[]])
    _install(monkeypatch, [context])

    with pytest.raises(ab.AbleSciLoginError, match="超时"):
        ab.browser_login(timeout=0, verify=lambda c: False)


def test_channel_fallback(monkeypatch):
    edge_context = FakeContext([[{"name": "S", "value": "1"}]])
    _install(monkeypatch, [RuntimeError("chrome missing"), edge_context])

    cookie = ab.browser_login(timeout=5, verify=lambda c: True)

    assert cookie == "S=1"


def test_all_channels_fail(monkeypatch):
    _install(
        monkeypatch,
        [
            RuntimeError("no chrome"),
            RuntimeError("no edge"),
            RuntimeError("no chromium"),
        ],
    )

    with pytest.raises(ab.AbleSciLoginError, match="无法启动浏览器"):
        ab.browser_login(timeout=5, verify=lambda c: True)


def test_login_page_navigation(monkeypatch):
    context = FakeContext([[{"name": "S", "value": "1"}]])
    _install(monkeypatch, [context])

    ab.browser_login(timeout=5, verify=lambda c: True)

    assert context.pages[0].gotos == ["https://www.ablesci.com/site/login"]
