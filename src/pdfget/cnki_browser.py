"""CNKI discovery and native browser downloads in an authorized session."""

from __future__ import annotations

import contextlib
import hashlib
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from .browser_fetch import BrowserFetcher
from .config import (
    BROWSER_USER_VERIFY_TIMEOUT,
    CNKI_DOWNLOAD_WAIT,
    CNKI_PERMISSION_WAIT,
)


class CNKIError(RuntimeError):
    def __init__(self, status: str, message: str, retryable: bool = True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


def page_error(text: str) -> CNKIError | None:
    """HTTP 200 can still be a login, entitlement or expired-ticket page."""
    if re.search(r"链接已失效|链接失效|重放攻击|来源应用不正确", text):
        return CNKIError("link_expired", "知网下载链接失效，需要重新发现")
    if re.search(r"无(?:下载|访问|订阅)权限|未订购|余额不足|购买全文|付费下载", text):
        return CNKIError("access_denied", "知网未提供本篇下载权限", False)
    if re.search(r"验证码|安全验证|人机验证|拖动.*拼图", text):
        return CNKIError("needs_verification", "请在浏览器完成人工验证后续跑")
    if re.search(r"请.*登录|中国知网-登录|用户登录|机构登录", text):
        return CNKIError("needs_login", "请在浏览器完成知网机构登录后续跑")
    return None


def trusted_download_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        return (
            parts.scheme in {"http", "https"}
            and not parts.username
            and not parts.password
            and (host == "cnki.net" or host.endswith(".cnki.net"))
        )
    except ValueError:
        return False


def attachment_candidates(data: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Keep native attachment identity even when tickets or ordering change."""
    candidates: dict[str, dict[str, str]] = {}
    for item in data:
        metadata = {m["name"]: m.get("value") for m in item.get("metadata", [])}
        identity = str(metadata.get("FN") or item.get("ID") or "")
        name = str(metadata.get("TI") or "")
        url = next((r["url"] for r in item.get("relations", []) if r.get("url")), "")
        if not identity or not name or not trusted_download_url(url):
            raise CNKIError(
                "discovery_failed", "知网附件记录缺少身份、名称或有效下载入口"
            )
        key = f"attachment:{metadata.get('TN') or ''}:{identity}"
        if key in candidates:
            raise CNKIError("discovery_failed", "知网附件身份重复，未合并或覆盖文件")
        candidates[key] = {"id": key, "filename": name, "url": url}
    return list(candidates.values())


_DETAIL = r"""() => {
    const val = (...ids) => ids.map(id => document.getElementById(id)?.value).find(Boolean) || '';
    const anchors = [...document.querySelectorAll('a')];
    const title = [...document.querySelectorAll('h1')].map(e => e.innerText.trim())
      .find(t => t && t !== '自动登录') || '';
    const nativeLink = anchors.map(a => a.href).find(u =>
      u.startsWith('https://x.cnki.net/web/page/auth-check?') && /[?&]filename=/i.test(u));
    const q = new URL(nativeLink || location.href).searchParams;
    const text = document.body.innerText;
    const captcha = [...document.querySelectorAll('body *')].some(e => !e.children.length &&
      /^(安全验证|拖动下方拼图完成验证)$/.test(e.textContent.trim()) &&
      e.checkVisibility({checkVisibilityCSS:true, checkOpacity:true}));
    return {
      title, url: location.href, captcha,
      dbcode: val('paramdbcode','param-dbcode') || q.get('dbcode') || '',
      filename: val('paramfilename','param-filename') || q.get('filename') || '',
      dbname: val('paramdbname','param-dbname') || q.get('tablename') || q.get('dbname') || '',
      doi: text.match(/DOI[：:][ \t]*([^\n]+)/)?.[1]?.trim() || '',
      hasAttachments: text.includes('附加材料：') || text.includes('附加材料:'),
      links: anchors.map(a => ({text:a.textContent.trim(), url:a.href,
        kind:a.name === 'pdfDown' || a.id === 'pdfDown' ? 'pdf' :
             a.name === 'cajDown' || a.id === 'cajDown' ? 'caj' : ''})),
      errorText: title && (val('paramfilename','param-filename') || q.get('filename'))
        ? '' : document.title + '\n' + text.slice(0,3000)
    };
}"""


class CNKIBrowser:
    """One article at a time; never change Chrome permission settings."""

    def __init__(self) -> None:
        self.fetcher = BrowserFetcher()
        self.context: Any = None
        self.page: Any = None
        self.pages: list[Any] = []
        self.api: list[dict[str, Any]] | None = None
        self.api_error = False
        self.candidates: dict[str, dict[str, str]] = {}
        self.on_state: Callable[[str], None] = lambda _status: None

    def _navigation(self, frame: Any) -> None:
        if frame == self.page.main_frame:
            self.api, self.api_error = None, False

    def _attachment_response(self, response: Any) -> None:
        if "/literature-api/v1/articles/attachments" not in response.url:
            return
        try:
            if response.request.frame.page != self.page:
                return
            payload = response.json()
            if (
                response.status != 200
                or payload.get("code") != 0
                or not isinstance(payload.get("data"), list)
            ):
                self.api_error = True
                return
            self.api = payload["data"]
        except Exception:
            self.api_error = True

    def discover(self, url: str, *, refresh: bool = False) -> dict[str, Any]:
        if self.context is None:
            self.context = self.fetcher.open_context()
            self.page = self.context.new_page()
            self.pages.append(self.page)
            self.page.on("response", self._attachment_response)
            self.page.on("framenavigated", self._navigation)
        self.api, self.api_error = None, False
        # Always return to the article. Never navigate to a cached final ticket.
        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:
            if not self.page.url.startswith("http"):
                raise CNKIError("discovery_failed", "无法打开知网页面") from exc
        self.page.wait_for_timeout(1500)
        deadline = time.monotonic() + BROWSER_USER_VERIFY_TIMEOUT
        ready_deadline = time.monotonic() + self.fetcher.timeout
        waiting = ""
        while True:
            detail = self.page.evaluate(_DETAIL)
            error = (
                CNKIError("needs_verification", "请在浏览器完成人工验证后续跑")
                if detail["captcha"]
                else page_error(detail["errorText"])
            )
            if error is None or error.status not in {
                "needs_login",
                "needs_verification",
            }:
                if (
                    error is None
                    and time.monotonic() < ready_deadline
                    and (
                        not detail["title"]
                        or not detail["filename"]
                        or (
                            detail["hasAttachments"]
                            and self.api is None
                            and not self.api_error
                        )
                    )
                ):
                    self.page.wait_for_timeout(250)
                    continue
                break
            if waiting != error.status:
                waiting = error.status
                with contextlib.suppress(Exception):
                    self.page.bring_to_front()
                self.on_state(waiting)
            if time.monotonic() >= deadline:
                raise error
            self.page.wait_for_timeout(500)
        if not detail["title"] or not detail["filename"] or not detail["dbcode"]:
            raise page_error(detail["errorText"]) or CNKIError(
                "discovery_failed", "未识别到知网正文详情或原生文献标识"
            )
        if not trusted_download_url(detail["url"]):
            raise CNKIError("discovery_failed", "知网文章跳转到了其他网站", False)
        self.candidates = {}
        for link in detail["links"]:
            if link["kind"] and trusted_download_url(link["url"]):
                key = "body:" + link["kind"]
                self.candidates.setdefault(
                    key,
                    {"id": key, "filename": "正文." + link["kind"], "url": link["url"]},
                )
        # The JSON list includes attachments hidden behind the first three links.
        detail["attachment_error"] = ""
        if self.api_error or (detail["hasAttachments"] and self.api is None):
            detail["attachment_error"] = "知网完整附件清单未加载，未将其当成无附件"
        try:
            attachments = attachment_candidates(self.api or [])
        except CNKIError as exc:
            attachments = []
            detail["attachment_error"] = str(exc)
        self.candidates.update({a["id"]: a for a in attachments})
        detail["attachments"] = attachments
        detail["body_formats"] = [
            k[5:] for k in self.candidates if k.startswith("body:")
        ]
        return cast(dict[str, Any], detail)

    def transfer(
        self, key: str, temporary: Path, on_wait: Callable[[str], None]
    ) -> dict[str, Any]:
        """Click once, then wait for Download; popup downloads share this ticket."""
        candidate = self.candidates.get(key)
        if candidate is None:
            raise CNKIError("unavailable", "刷新后未找到该文件入口", False)
        downloads: list[Any] = []
        observed_pages = [self.page]
        source_url = getattr(self.page, "url", "")
        file_response = False
        completed = False

        def observe_page(page: Any) -> None:
            with contextlib.suppress(Exception):
                if page.opener() in observed_pages:
                    observed_pages.append(page)
                    self.pages.append(page)
                    page.on("download", on_download)

        def on_download(download: Any) -> None:
            downloads.append(download)

        def on_response(response: Any) -> None:
            nonlocal file_response
            with contextlib.suppress(Exception):
                if response.request.frame.page in observed_pages:
                    headers = response.headers
                    if response.status == 200 and (
                        "attachment" in headers.get("content-disposition", "").lower()
                        or "application/pdf" in headers.get("content-type", "").lower()
                    ):
                        file_response = True

        self.page.on("download", on_download)
        self.context.on("page", observe_page)
        self.context.on("response", on_response)
        marker = "pdfget-cnki-" + hashlib.sha256(key.encode()).hexdigest()[:16]
        try:
            # A JSON-discovered attachment may not yet be rendered. The anchor
            # uses only the site's observed URL and retains the article Referer.
            self.page.evaluate(
                """data => {
                const a=document.createElement('a'); a.id=data.id;
                a.href=data.url; a.target='_self'; a.textContent='下载知网文件';
                document.body.appendChild(a);
            }""",
                {"id": marker, "url": candidate["url"]},
            )
            # A document navigation aborted by a download is not failure.
            with contextlib.suppress(Exception):
                self.page.locator("#" + marker).click(timeout=10000, no_wait_after=True)
            started = time.monotonic()
            deadline = started + CNKI_DOWNLOAD_WAIT + CNKI_PERMISSION_WAIT
            waiting = ""
            while True:
                if downloads:
                    download = downloads[0]
                    temporary.parent.mkdir(parents=True, exist_ok=True)
                    download.save_as(str(temporary))
                    failure = download.failure()
                    if failure:
                        raise CNKIError("download_failed", "浏览器文件传输失败")
                    completed = True
                    return {"filename": download.suggested_filename}
                if time.monotonic() >= deadline:
                    break
                for page in observed_pages:
                    if page == self.page and getattr(page, "url", "") == source_url:
                        continue
                    with contextlib.suppress(Exception):
                        text = page.locator("body").inner_text(timeout=500)
                        error = page_error(text)
                        if error:
                            # Raise outside suppress: portal errors are not DOM errors.
                            break
                    error = None
                else:
                    error = None
                if error:
                    if error.status not in {"needs_login", "needs_verification"}:
                        raise error
                    if waiting != error.status:
                        waiting = error.status
                        deadline = time.monotonic() + BROWSER_USER_VERIFY_TIMEOUT
                        with contextlib.suppress(Exception):
                            page.bring_to_front()
                        on_wait(waiting)
                elapsed = time.monotonic() - started
                if elapsed >= CNKI_DOWNLOAD_WAIT and not waiting:
                    # Native Chrome permission prompts are outside the DOM.
                    # Without file-response evidence, keep the cause uncertain.
                    waiting = (
                        "waiting_permission" if file_response else "waiting_download"
                    )
                    with contextlib.suppress(Exception):
                        self.page.bring_to_front()
                    on_wait(waiting)
                self.page.wait_for_timeout(250)
            raise CNKIError(
                waiting or "download_failed",
                "浏览器等待超时；请处理登录、人工验证或下载多个文件权限后续跑",
            )
        finally:
            if not completed:
                for download in downloads:
                    with contextlib.suppress(Exception):
                        download.cancel()
            # No retries or later files while a permission request is pending.
            # Close only pages opened for this ticket so a late allow cannot
            # race a refreshed ticket on the next run.
            self.context.remove_listener("page", observe_page)
            self.context.remove_listener("response", on_response)
            self.page.remove_listener("download", on_download)
            for page in observed_pages[1:]:
                with contextlib.suppress(Exception):
                    page.remove_listener("download", on_download)
                    page.close()
            with contextlib.suppress(Exception):
                self.page.evaluate(
                    "id => document.getElementById(id)?.remove()", marker
                )

    def close(self) -> None:
        for page in reversed(self.pages):
            with contextlib.suppress(Exception):
                page.close()
        self.fetcher.close()
