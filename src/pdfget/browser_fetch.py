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

import base64
import contextlib
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import requests

from .config import (
    BROWSER_BYPASS_PROXY,
    BROWSER_CHALLENGE_WAIT,
    BROWSER_DOWNLOAD_CDP,
    BROWSER_DOWNLOAD_TIMEOUT,
    BROWSER_HOST_SPACING,
    BROWSER_PROFILE_DIR,
    BROWSER_USER_VERIFY_TIMEOUT,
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


def _same_host_pdf_url(page_url: str, doi: str) -> str | None:
    """由落地页主机推导同主机 PDF 直链（Wiley 期刊子域场景）。

    citation_pdf_url 常指向 Wiley 中央站，而 cf_clearance 只在当前主机
    （如 physoc.onlinelibrary.wiley.com）有效；改用同主机 /doi/pdf/ 可
    复用 clearance，避免再次触发人机校验。
    """
    host = ""
    with contextlib.suppress(Exception):
        host = page_url.split("/")[2]
    if not host:
        return None
    if "wiley.com" in host:
        return f"https://{host}/doi/pdf/{doi}"
    if "springer.com" in host:
        return f"https://{host}/content/pdf/{doi}.pdf"
    return None


# DOI 前缀 → 出版社标识（用于同站限速）
_PUBLISHER_BY_PREFIX = {
    "10.1016": "elsevier",
    "10.1038": "nature",
    "10.1021": "acs",
    "10.1113": "wiley",
    "10.1002": "wiley",
    "10.1093": "oup",
    "10.1128": "asm",
    "10.1039": "rsc",
    "10.1007": "springer",
    "10.1080": "tandf",
    "10.1177": "sage",
    "10.1186": "bmc",
    "10.1001": "jama",
    "10.1056": "nejm",
    "10.1126": "science",
    "10.1103": "aps",
}

_throttle_lock = threading.Lock()
_last_fetch_at: dict[str, float] = {}


def publisher_key(doi: str) -> str:
    """DOI → 出版社标识（未知前缀回落到 DOI 前缀本身）。"""
    prefix = (doi or "").split("/")[0]
    return _PUBLISHER_BY_PREFIX.get(prefix, prefix or "unknown")


def _throttle_publisher(doi: str, logger: Any) -> None:
    """同一出版社的两次取件之间保持最小间隔（默认 20 秒）。"""
    if BROWSER_HOST_SPACING <= 0:
        return
    key = publisher_key(doi)
    with _throttle_lock:
        last = _last_fetch_at.get(key)
        now = time.time()
        wait = BROWSER_HOST_SPACING - (now - last) if last else 0
        if wait > 0:
            logger.info(f"同站限速：{key} 等待 {wait:.0f} 秒")
        _last_fetch_at[key] = now + max(wait, 0)
    if wait > 0:
        time.sleep(wait)


# 线程级浏览器会话（同一线程内复用，避免每篇重新过验证）
_thread_session = threading.local()


class _PdfCapture:
    """通过 CDP Fetch 域拦截浏览器自身请求的响应体。

    为什么需要它：``context.request`` 用的是 Playwright 自带的 HTTP 客户端，
    TLS 指纹不是 Chrome，Cloudflare 照样拦；而浏览器内部导航到 PDF 时，
    响应体可通过 CDP 的 Fetch.getResponseBody 直接拿到。
    """

    _PATTERNS = (
        "*doi/pdf*",
        "*doi/pdfdirect*",
        "*doi/epdf*",
        "*content/pdf*",
        "*pdfft*",
        "*.pdf*",
    )

    def __init__(self, context: Any, page: Any, path: Path, logger: Any):
        self.path = path
        self.page = page
        self.logger = logger
        self.captured: bytes | None = None
        self._cdp = context.new_cdp_session(page)
        self._cdp.send(
            "Fetch.enable",
            {
                "patterns": [
                    {"urlPattern": p, "requestStage": "Response"}
                    for p in self._PATTERNS
                ]
            },
        )
        self._cdp.on("Fetch.requestPaused", self._on_paused)

    def _on_paused(self, event: dict[str, Any]) -> None:
        request_id = event.get("requestId")
        try:
            payload = self._cdp.send("Fetch.getResponseBody", {"requestId": request_id})
            body = payload.get("body") or ""
            data = (
                base64.b64decode(body)
                if payload.get("base64Encoded")
                else body.encode("latin-1")
            )
            if data[:4] == b"%PDF":
                self.captured = data
        except Exception:  # noqa: BLE001 - 挑战页/流式响应可能无 body
            pass
        finally:
            with contextlib.suppress(Exception):
                self._cdp.send("Fetch.continueRequest", {"requestId": request_id})

    def grab(self, url: str, wait_for_challenge: Any) -> bool:
        """导航到 url，等待挑战通过并捕获 PDF 响应体。"""
        with contextlib.suppress(Exception):  # PDF 导航常抛中断异常
            self._cdp_page_goto(url)
        wait_for_challenge(self.page)
        deadline = time.time() + 30
        while time.time() < deadline:
            if self.captured is not None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_bytes(self.captured)
                return True
            self.page.wait_for_timeout(1000)
        return False

    def _cdp_page_goto(self, url: str) -> None:
        with contextlib.suppress(Exception):
            self.page.goto(url, wait_until="domcontentloaded", timeout=45000)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._cdp.send("Fetch.disable")
        with contextlib.suppress(Exception):
            self._cdp.detach()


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
        self._needs_verification = False

    def fetch(self, doi: str, save_path: str | Path) -> dict[str, Any]:
        """打开 DOI 落地页并尝试下载 PDF，返回结果字典。"""
        result: dict[str, Any] = {
            "success": False,
            "path": str(save_path),
            "source_url": "",
            "message": "",
            "needs_verification": False,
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
        self._needs_verification = False
        _throttle_publisher(doi, self.logger)
        context = self._ensure_context(factory)

        page = None
        try:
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

            if not self._wait_for_challenge(page):
                self.logger.debug("人机校验未在等待窗口内通过，仍尝试提取链接")
            result["needs_verification"] = self._needs_verification

            candidates = self._candidate_pdf_urls(context, page, doi)
            if not candidates:
                result["message"] = "落地页未找到可下载的 PDF 链接"
                return result

            capture = _PdfCapture(context, page, path, self.logger)
            try:
                for url in candidates:
                    # 1) 非浏览器 HTTP 客户端快路径（无风控时最快）
                    if self._download_via_context(context, url, path):
                        result.update(success=True, source_url=url)
                        return result
                    # 2) 浏览器真实网络栈 + CDP 拦截响应体
                    if capture.grab(url, self._wait_for_challenge):
                        result.update(success=True, source_url=url)
                        return result
                    result["needs_verification"] = (
                        result["needs_verification"] or self._needs_verification
                    )
            finally:
                capture.close()

            if self._redirected_to_abstract(page):
                result["message"] = (
                    "无订阅权限：PDF 地址被重定向回摘要页"
                    "（需校园网/VPN 或 CARSI 登录后重试）"
                )
            elif result["needs_verification"]:
                result["message"] = "需要人工完成人机验证：证书窗口填写后重试"
            else:
                result["message"] = "落地页未找到可下载的 PDF 链接"
            return result
        finally:
            if page is not None:
                with contextlib.suppress(Exception):
                    page.close()

    # ------------------------------------------------------------------
    # 浏览器会话（线程级复用）
    # ------------------------------------------------------------------

    def read_page(self, url: str) -> dict[str, str]:
        """Render a publisher page using the existing persistent browser session."""
        factory = _load_sync_playwright()
        if factory is None:
            raise BrowserUnavailable("未安装 playwright，请安装 pdfget[browser]")
        context = self._ensure_context(factory)
        page = context.new_page()
        try:
            _throttle_publisher(url, self.logger)
            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
            if not self._wait_for_challenge(page):
                raise BrowserUnavailable("请先在浏览器中完成出版社验证后续跑")
            return {"html": page.content(), "url": page.url}
        except BrowserUnavailable:
            raise
        except Exception as exc:
            raise BrowserUnavailable(f"无法读取出版社页面: {exc}") from exc
        finally:
            page.close()

    def read_resource(self, url: str, referer: str = "") -> Any:
        """Retrieve an attachment with browser cookies; caller closes the response."""
        factory = _load_sync_playwright()
        if factory is None:
            raise BrowserUnavailable("未安装 playwright，请安装 pdfget[browser]")
        context = self._ensure_context(factory)
        try:
            response = context.request.get(
                url,
                headers={"Referer": referer} if referer else {},
                timeout=self.timeout * 1000,
            )
            return _BrowserResource(response)
        except Exception as exc:
            raise BrowserUnavailable(f"浏览器附件取件失败: {exc}") from exc

    def open_context(self) -> Any:
        """Reuse the configured persistent profile/CDP session for providers."""
        factory = _load_sync_playwright()
        if factory is None:
            raise BrowserUnavailable("未安装 playwright，请安装 pdfget[browser]")
        return self._ensure_context(factory)

    def _ensure_context(self, factory: Any) -> Any:
        """返回当前线程复用的浏览器上下文（首次使用时启动）。"""
        state = _thread_session
        mode = "cdp" if (BROWSER_DOWNLOAD_CDP or "").strip() else "local"
        context = getattr(state, "context", None)
        if context is not None and getattr(state, "mode", None) == mode:
            try:
                _ = context.pages  # 健康检查：浏览器被关掉会抛错
                return context
            except Exception:  # noqa: BLE001
                self._reset_session()
        else:
            self._reset_session()
            state.mode = mode

        playwright = getattr(state, "playwright", None)
        if playwright is None:
            playwright = factory().start()
            state.playwright = playwright

        if mode == "cdp":
            cdp_url = (BROWSER_DOWNLOAD_CDP or "").strip()
            if cdp_url in {"1", "true", "True"}:
                cdp_url = "http://127.0.0.1:9222"
            try:
                browser = playwright.chromium.connect_over_cdp(cdp_url)
            except Exception as exc:  # noqa: BLE001
                self._reset_session()
                raise BrowserUnavailable(f"无法连接 CDP（{cdp_url}）: {exc}") from exc
            state.browser = browser
            state.owns_browser = False
            context = browser.contexts[0] if browser.contexts else browser.new_context()
        else:
            last_error: Exception | None = None
            context = None
            for channel in _CHANNELS:
                try:
                    context = _launch(playwright, channel)
                    break
                except Exception as exc:  # noqa: BLE001 - 渠道逐个降级
                    last_error = exc
                    self.logger.debug(
                        f"浏览器渠道失败（{channel or 'chromium'}）: {exc}"
                    )
            if context is None:
                self._reset_session()
                raise BrowserUnavailable(f"无法启动浏览器: {last_error}")
            state.owns_browser = True
        state.context = context
        return context

    def _reset_session(self) -> None:
        """清理当前线程的浏览器会话（失败忽略）。"""
        state = _thread_session
        context = getattr(state, "context", None)
        if context is not None and getattr(state, "owns_browser", True):
            with contextlib.suppress(Exception):
                context.close()
        playwright = getattr(state, "playwright", None)
        if playwright is not None:
            with contextlib.suppress(Exception):
                playwright.stop()
        for attr in ("context", "playwright", "browser", "owns_browser", "mode"):
            with contextlib.suppress(AttributeError):
                delattr(state, attr)

    def close(self) -> None:
        """关闭当前线程的浏览器（批量任务结束后调用）。"""
        self._reset_session()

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

    @staticmethod
    def _has_human_verification(page: Any) -> bool:
        """页面是否呈现需要人工点击的人机验证（Cloudflare Turnstile）。"""
        selectors = (
            "iframe[src*='challenges.cloudflare.com']",
            "#challenge-stage",
            "#challenge-form",
            "div.cf-turnstile",
        )
        for selector in selectors:
            with contextlib.suppress(Exception):
                if page.query_selector(selector):
                    return True
        return False

    def _warn_user_verification(self, page: Any) -> None:
        """把窗口弹到前台并提示用户手动点击验证（只提示一次）。"""
        with contextlib.suppress(Exception):
            page.bring_to_front()
        self.logger.warning(
            "检测到人机验证：请在浏览器窗口中点击验证框（"
            f"{BROWSER_USER_VERIFY_TIMEOUT} 秒内），通过后会自动继续"
        )

    def _wait_for_challenge(self, page: Any, wait_seconds: int | None = None) -> bool:
        """等待挑战页消失。

        先自动等待（Cloudflare 的 JS 挑战通常 10-25 秒自行通过）；若超时后
        页面仍是挑战且存在 Turnstile 验证框，则提示用户手动点击，并延长等待。
        """
        auto_deadline = time.time() + (
            wait_seconds if wait_seconds is not None else BROWSER_CHALLENGE_WAIT
        )
        human_deadline: float | None = None
        warned = False

        while True:
            try:
                title = page.title()
            except Exception:  # noqa: BLE001 - 页面导航中读取可能失败
                title = ""
            if not self._challenge_title(title):
                return True

            now = time.time()
            if human_deadline is not None:
                if now >= human_deadline:
                    return False
            elif now >= auto_deadline:
                if not self._has_human_verification(page):
                    return False
                human_deadline = now + BROWSER_USER_VERIFY_TIMEOUT
                self._needs_verification = True
                if not warned:
                    self._warn_user_verification(page)
                    warned = True
            page.wait_for_timeout(2000)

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

        # 同主机优先：cf_clearance 按主机下发，跨主机会触发新的挑战
        same_host = _same_host_pdf_url(current, doi)
        if same_host:
            urls.insert(0, same_host)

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


class _BrowserResource:
    """Requests-like response adapter for a Playwright API response."""

    def __init__(self, response: Any):
        self.response = response
        self.status_code = response.status
        self.headers = requests.structures.CaseInsensitiveDict(response.headers)

    def __enter__(self) -> _BrowserResource:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def close(self) -> None:
        self.response.dispose()

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            response = requests.Response()
            response.status_code = self.status_code
            raise requests.HTTPError(
                f"Browser attachment HTTP {self.status_code}", response=response
            )

    def iter_content(self, chunk_size: int) -> Any:
        try:
            data = self.response.body()
        except Exception as exc:
            raise requests.ConnectionError(f"浏览器附件传输中断: {exc}") from exc
        for offset in range(0, len(data), chunk_size):
            yield data[offset : offset + chunk_size]


def _load_sync_playwright() -> Callable[[], Any] | None:
    """懒加载 playwright；未安装返回 None（便于测试替换）。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    return sync_playwright


def _launch(playwright: Any, channel: str | None) -> Any:
    """以持久化 profile 启动可见浏览器，返回 context。

    持久 profile 的意义：人机验证（Turnstile）通过后，cf_clearance 会
    保存在 profile 里，同一出版社后续不必重复验证。
    """
    BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    launch_args: dict[str, Any] = {
        "headless": False,
        "ignore_default_args": ["--enable-automation"],
        "args": ["--disable-blink-features=AutomationControlled"],
        "accept_downloads": True,
    }
    if channel:
        launch_args["channel"] = channel
    if BROWSER_BYPASS_PROXY:
        # 机构取件需要真实校园出口：绕过系统代理（Clash 等）直连
        launch_args["args"].append("--no-proxy-server")
    return playwright.chromium.launch_persistent_context(
        str(BROWSER_PROFILE_DIR), **launch_args
    )
