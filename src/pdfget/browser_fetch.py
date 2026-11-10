"""
浏览器取件通道（机构订阅 / 校园网 IP）

用真实浏览器打开 ``https://doi.org/{doi}``，在落地页里定位 PDF 直链
（meta 标签 / link 标签 / 已知出版社规则），再带着浏览器会话取回文件。
适用于出版社反爬（Cloudflare）与订阅校验场景——访问权来自用户的
机构 IP 或已登录会话，本模块只负责自动化取件。

playwright 是可选依赖（``pip install "pdfget[browser]"``）；未安装时
:class:`BrowserFetcher` 抛 :class:`BrowserUnavailable`，由下载器降级。
"""

from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import (
    BROWSER_CHALLENGE_WAIT,
    BROWSER_DOWNLOAD_CDP,
    BROWSER_DOWNLOAD_TIMEOUT,
)
from .logger import get_logger

_CHANNELS: tuple[str | None, ...] = ("chrome", "msedge", None)

# 落地页里可直接取用的 PDF 链接来源（按优先级）
_PDF_LINK_PATTERNS = (
    re.compile(
        r'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)["\']',
        re.IGNORECASE,
    ),
    re.compile(
        r'<link[^>]+type=["\']application/pdf["\'][^>]+href=["\']([^"\']+)["\']',
        re.IGNORECASE,
    ),
    re.compile(r'<a[^>]+href=["\']([^"\']+\.pdf[^"\']*)["\']', re.IGNORECASE),
)

# 出版社 URL 规则：由 DOI/落地页推导 PDF 直链
_PUBLISHER_RULES: tuple[tuple[str, Callable[[str], str | None]], ...] = (
    (
        "nature.com",
        lambda url: _join_pdf(url, r"/articles/([^/?#]+)", "/articles/{}.pdf"),
    ),
    (
        "onlinelibrary.wiley.com",
        lambda url: _wiley_pdf(url),
    ),
    (
        "link.springer.com",
        lambda url: _join_pdf(url, r"/article/(10\.[^?#]+)", "/content/pdf/{}.pdf"),
    ),
    (
        "sciencedirect.com",
        lambda url: _elsevier_pdf(url),
    ),
)


class BrowserUnavailable(RuntimeError):
    """playwright 未安装或浏览器启动失败。"""


def _join_pdf(url: str, pattern: str, template: str) -> str | None:
    match = re.search(pattern, url)
    if not match:
        return None
    return f"https://{url.split('/')[2]}{template.format(match.group(1))}"


def _wiley_pdf(url: str) -> str | None:
    match = re.search(r"/doi/(?:abs/|full/|epdf/)?(10\.[^?#]+)", url)
    if not match:
        return None
    return f"https://onlinelibrary.wiley.com/doi/pdfdirect/{match.group(1)}"


def _elsevier_pdf(url: str) -> str | None:
    match = re.search(r"/science/article/pii/([A-Z0-9]+)", url)
    if not match:
        return None
    return (
        f"https://www.sciencedirect.com/science/article/pii/{match.group(1)}"
        "/pdfft?isDTMRedir=true&download=true"
    )


class BrowserFetcher:
    """用真实浏览器按 DOI 取 PDF。

    Public API:

    - ``fetch(doi, save_path)`` — 取回 PDF 并落盘；失败抛异常或返回 False。

    每次调用独立启动/关闭浏览器：playwright 的同步 API 有线程亲和性，
    而下载器按线程创建实例，这样最稳妥。
    """

    def __init__(self, timeout: int | None = None):
        self.timeout = timeout or BROWSER_DOWNLOAD_TIMEOUT
        self.logger = get_logger(__name__)

    def fetch(self, doi: str, save_path: str | Path) -> dict[str, Any]:
        """打开 DOI 落地页并尝试下载 PDF，返回结果字典。"""
        result: dict[str, Any] = {
            "success": False,
            "path": str(save_path),
            "source_url": "",
            "message": "",
        }
        doi = (doi or "").strip()
        if not doi:
            result["message"] = "缺少 DOI"
            return result

        factory = _load_sync_playwright()
        if factory is None:
            raise BrowserUnavailable(
                '未安装 playwright，执行 pip install "pdfget[browser]" 后重试'
            )

        path = Path(save_path)
        with factory() as playwright:
            browser = None
            context = None
            owns_browser = True
            cdp_url = (BROWSER_DOWNLOAD_CDP or "").strip()
            if cdp_url:
                # 连接用户自己的 Chrome（真实浏览器指纹，可过出版社风控）
                if cdp_url in {"1", "true", "True"}:
                    cdp_url = "http://127.0.0.1:9222"
                try:
                    browser = playwright.chromium.connect_over_cdp(cdp_url)
                except Exception as exc:  # noqa: BLE001
                    raise BrowserUnavailable(
                        f"无法连接 CDP（{cdp_url}）: {exc}"
                    ) from exc
                owns_browser = False
                context = (
                    browser.contexts[0] if browser.contexts else browser.new_context()
                )
            else:
                last_error: Exception | None = None
                for channel in _CHANNELS:
                    try:
                        browser, context = _launch(playwright, channel)
                        break
                    except Exception as exc:  # noqa: BLE001 - 渠道逐个降级
                        last_error = exc
                        self.logger.debug(
                            f"浏览器渠道失败（{channel or 'chromium'}）: {exc}"
                        )
                if context is None:
                    raise BrowserUnavailable(f"无法启动浏览器: {last_error}")

            page = None
            try:
                # 始终新开标签页：避免复用旧页面残留状态
                page = context.new_page()
                landing = f"https://doi.org/{doi}"
                try:
                    page.goto(
                        landing,
                        wait_until="domcontentloaded",
                        timeout=self.timeout * 1000,
                    )
                except Exception as exc:  # noqa: BLE001 - 落地页慢时继续尝试取链接
                    self.logger.debug(f"落地页加载异常（{doi}）: {exc}")

                # 等 Cloudflare/人机校验自然通过（实测约 20 秒）
                if not self._wait_for_challenge(page):
                    self.logger.debug("人机校验未在等待窗口内通过，仍尝试提取链接")
                candidates = self._candidate_pdf_urls(context, page, doi)
                if not candidates:
                    result["message"] = "落地页未找到可下载的 PDF 链接"
                    return result

                for url in candidates:
                    if self._download_via_context(context, url, path):
                        result.update(success=True, source_url=url)
                        return result
                    # 可能是该路径的独立风控挑战：导航过去过挑战后重试一次
                    if self._navigate_and_clear_challenge(page, url) and (
                        self._download_via_context(context, url, path)
                    ):
                        result.update(success=True, source_url=url)
                        return result

                if self._redirected_to_abstract(page):
                    result["message"] = (
                        "无订阅权限：PDF 地址被重定向回摘要页"
                        "（需校园网/VPN 或 CARSI 登录后重试）"
                    )
                else:
                    result["message"] = "落地页未找到可下载的 PDF 链接"
                return result
            finally:
                if page is not None:
                    with contextlib.suppress(Exception):
                        page.close()
                if owns_browser:
                    with contextlib.suppress(Exception):  # 清理失败不影响结果
                        if context is not None:
                            context.close()
                    with contextlib.suppress(Exception):
                        if browser is not None:
                            browser.close()

    # ------------------------------------------------------------------
    # 候选链接与下载（private）
    # ------------------------------------------------------------------

    @staticmethod
    def _challenge_title(title: str) -> bool:
        """标题是否仍是风控挑战页。"""
        low = (title or "").lower()
        return (
            not title.strip()
            or "just a moment" in low
            or "请稍候" in title
            or "attention required" in low
        )

    def _navigate_and_clear_challenge(self, page: Any, url: str) -> bool:
        """导航到 URL 并等待该路径的风控挑战通过（cf_clearance 按路径单独下发）。"""
        with contextlib.suppress(Exception):  # PDF 响应可能触发下载/导航中断
            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
        return self._wait_for_challenge(page, BROWSER_CHALLENGE_WAIT // 2)

    @staticmethod
    def _redirected_to_abstract(page: Any) -> bool:
        """PDF 地址被重定向回摘要页 = 无访问权限。"""
        with contextlib.suppress(Exception):
            url = page.url or ""
            return "/doi/abs/" in url or ("/article/" in url and "/pdf" not in url)
        return False

    def _wait_for_challenge(self, page: Any, wait_seconds: int | None = None) -> bool:
        """等待挑战页消失；超时返回 False（仍继续尝试取链接）。"""
        deadline = time.time() + (wait_seconds or BROWSER_CHALLENGE_WAIT)
        while time.time() < deadline:
            try:
                title = page.title()
            except Exception:  # noqa: BLE001 - 页面导航中读取可能失败
                title = ""
            if not self._challenge_title(title):
                return True
            page.wait_for_timeout(2000)
        return False

    def _candidate_pdf_urls(self, context: Any, page: Any, doi: str) -> list[str]:
        """汇总候选 PDF 直链：页面标记 → 出版社规则 → DOI 直连。"""
        urls: list[str] = []
        try:
            html = page.content()
        except Exception:  # noqa: BLE001
            html = ""
        for pattern in _PDF_LINK_PATTERNS:
            for match in pattern.finditer(html):
                candidate = match.group(1)
                if candidate and candidate not in urls:
                    urls.append(candidate)

        current = ""
        with contextlib.suppress(Exception):
            current = page.url
        for host, rule in _PUBLISHER_RULES:
            if host in current:
                derived = rule(current)
                if derived and derived not in urls:
                    urls.insert(0, derived)
                break
        # 兜底：直接用 DOI（部分出版社的内容协商会返回 PDF）
        urls.append(f"https://doi.org/{doi}")
        return urls

    def _download_via_context(self, context: Any, url: str, path: Path) -> bool:
        """用浏览器会话（含 cookie/UA/指纹）请求候选 URL 并校验 PDF。"""
        try:
            response = context.request.get(url, timeout=self.timeout * 1000)
        except Exception as exc:  # noqa: BLE001
            self.logger.debug(f"取件失败 {url[:60]}: {exc}")
            return False
        if not response.ok:
            return False
        try:
            body = response.body()
        except Exception:  # noqa: BLE001
            return False
        if not body or not body.lstrip().startswith(b"%PDF"):
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return True


def _load_sync_playwright() -> Callable[[], Any] | None:
    """懒加载 playwright；未安装返回 None（便于测试替换）。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    return sync_playwright


def _launch(playwright: Any, channel: str | None) -> tuple[Any, Any]:
    """启动可见浏览器并创建上下文，返回 (browser, context)。"""
    launch_args: dict[str, Any] = {"headless": False}
    if channel:
        launch_args["channel"] = channel
    browser = playwright.chromium.launch(**launch_args)
    return browser, browser.new_context()
