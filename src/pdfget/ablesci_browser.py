"""
科研通浏览器登录：弹出可见浏览器，用户手动登录后自动提取会话 Cookie。

playwright 是可选依赖（``pip install "pdfget[ablesci]"``）；未安装时
:func:`browser_login` 返回 ``None``，调用方降级为"打开默认浏览器 + 手动粘贴"。
密码只输入到浏览器窗口，全程不经过 CLI 进程。
"""

from __future__ import annotations

import contextlib
import shutil
import tempfile
import time
from collections.abc import Callable
from typing import Any, cast

from .ablesci import AbleSciClient
from .config import ABLESCI_BASE_URL, ABLESCI_LOGIN_TIMEOUT
from .logger import get_logger

# 渠道降级链：系统 Chrome → 系统 Edge → playwright 自带 chromium
_CHANNELS: tuple[str | None, ...] = ("chrome", "msedge", None)

_POLL_INTERVAL_SECONDS = 2.0


class AbleSciLoginError(RuntimeError):
    """浏览器登录失败（启动失败/超时/被中断）。"""


def _load_sync_playwright() -> Callable[[], Any] | None:
    """懒加载 playwright；未安装返回 None。独立函数便于测试替换。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    return cast(Callable[[], Any], sync_playwright)


def browser_login(
    *,
    timeout: int = ABLESCI_LOGIN_TIMEOUT,
    verify: Callable[[str], bool] | None = None,
) -> str | None:
    """弹出可见浏览器等待用户登录，返回验证通过的 Cookie 串。

    Returns:
        登录成功返回 Cookie 字符串；playwright 未安装返回 ``None``。

    Raises:
        AbleSciLoginError: 浏览器启动失败或等待超时。
    """
    factory = _load_sync_playwright()
    if factory is None:
        return None
    verifier = verify if verify is not None else _default_verify
    logger = get_logger(__name__)

    with factory() as playwright:
        context = None
        user_data_dir = ""
        last_error: Exception | None = None
        for channel in _CHANNELS:
            try:
                context, user_data_dir = _launch(playwright, channel)
                break
            except Exception as exc:  # noqa: BLE001 - 渠道缺失时逐个降级
                last_error = exc
                logger.debug(f"启动浏览器渠道失败（{channel or 'chromium'}）: {exc}")
        if context is None:
            raise AbleSciLoginError(
                f"无法启动浏览器（Chrome/Edge/Chromium 均失败）: {last_error}"
            )

        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(f"{ABLESCI_BASE_URL}/site/login", wait_until="domcontentloaded")
            logger.info(
                "浏览器已打开科研通登录页，请在窗口中完成登录（等待中，Ctrl+C 取消）..."
            )

            deadline = time.time() + timeout
            while time.time() < deadline:
                cookie = _extract_cookie(context, verifier)
                if cookie:
                    logger.info("检测到登录成功，Cookie 已提取并验证通过")
                    return cookie
                time.sleep(_POLL_INTERVAL_SECONDS)
            raise AbleSciLoginError(
                f"等待登录超时（{timeout} 秒），请重试或使用手动粘贴方式"
            )
        except KeyboardInterrupt as exc:
            raise AbleSciLoginError("登录已取消") from exc
        finally:
            with contextlib.suppress(Exception):  # 清理失败不影响主流程
                context.close()
            if user_data_dir:
                shutil.rmtree(user_data_dir, ignore_errors=True)
    return None


def _launch(playwright: Any, channel: str | None) -> tuple[Any, str]:
    """以临时 profile 启动可见浏览器，返回 (context, user_data_dir)。"""
    user_data_dir = tempfile.mkdtemp(prefix="pdfget-ablesci-")
    launch_args: dict[str, Any] = {
        "headless": False,
        "viewport": {"width": 1100, "height": 800},
    }
    if channel:
        launch_args["channel"] = channel
    context = playwright.chromium.launch_persistent_context(
        user_data_dir, **launch_args
    )
    return context, user_data_dir


def _extract_cookie(context: Any, verify: Callable[[str], bool]) -> str:
    """提取 ablesci 域 cookie 并用真实请求验证；未通过返回空串。"""
    try:
        cookies = context.cookies(f"{ABLESCI_BASE_URL}/")
    except Exception:  # noqa: BLE001 - 页面导航中读取可能瞬时失败
        return ""
    if not cookies:
        return ""
    cookie_str = "; ".join(
        f"{c['name']}={c['value']}" for c in cookies if c.get("name")
    )
    if not cookie_str:
        return ""
    try:
        return cookie_str if verify(cookie_str) else ""
    except Exception:  # noqa: BLE001 - 验证网络异常时继续等待
        return ""


def _default_verify(cookie: str) -> bool:
    """用提取到的 Cookie 发起真实会话请求验证登录态。"""
    return AbleSciClient(cookie).verify_session()
