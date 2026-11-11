"""
科研通（AbleSci.com）文献求助客户端

仅作为全通道失败后的用户 opt-in 兜底：对 DOI 发布文献求助，
AI 机器人自动应助后收货下载。凭据为用户自己的会话 Cookie。

平台硬规则（实现必须遵守）：
- 求助完结后文件仅保留 24 小时，超时自动删除
- 高频/大批量发布属于破坏秩序，客户端内置提交间隔与单次上限
- 本模块不存储密码，只保存用户浏览器的会话 Cookie
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import time
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from typing import Any

import requests

from .config import (
    ABLESCI_BASE_URL,
    ABLESCI_FILE_VALID_HOURS,
    ABLESCI_TIMEOUT,
    get_config_dir,
)
from .logger import get_logger

MANUAL_CREATE_URL = f"{ABLESCI_BASE_URL}/assist/create"

STATE_SCHEMA = "ablesci_state.v1"
CREDENTIALS_FILENAME = "ablesci.json"

# 求助进行中的状态集合（这些单子还需要继续跟踪）
ACTIVE_STATUSES = (
    "submitted",
    "file_uploaded",
    "completed",
    "partial",
    "awaiting_acceptance",
)

# 登录页路径片段：详情/列表请求被重定向到它即会话过期
_LOGIN_MARK = "/site/login"

_CSRF_META_PATTERNS = (
    re.compile(r'<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\']([^"\']+)["\']'),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']csrf-token["\']'),
)
_DETAIL_ID_PATTERN = re.compile(r"[?&]id=([\w-]+)")
_DOWNLOAD_HREF_PATTERN = re.compile(r'href=["\'](/assist/download[^"\']*)["\']')
# 真实文件 ID 存于隐藏输入 <input class="assist-file-id" value="...">
# 注意不要匹配 JS 代码里的字面量 'assist_file_id':assist_file_id
_ASSIST_FILE_ID_PATTERNS = (
    re.compile(
        r'class=["\'][^"\']*assist-file-id[^"\']*["\'][^>]*value=["\']([\w-]+)["\']'
    ),
    re.compile(r'value=["\']([\w-]+)["\'][^>]*class=["\'][^"\']*assist-file-id'),
)
_PAGE_DOI_PATTERN = re.compile(r"\b(10\.\d{4,9}/[^\s<>\"']+)")


# ---------------------------------------------------------------------------
# Cookie 凭据存取
# ---------------------------------------------------------------------------


def get_credentials_path() -> Path:
    """返回凭据文件路径：~/.config/pdfget/ablesci.json。"""
    return get_config_dir() / CREDENTIALS_FILENAME


def save_cookie(cookie: str) -> Path:
    """把会话 Cookie 写入凭据文件（POSIX 上 0600 权限）。"""
    path = get_credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "cookie": cookie.strip(),
        "verified_at": datetime.now().isoformat(timespec="seconds"),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    # Windows 文件权限模型不同，主目录 ACL 默认即用户级
    with contextlib.suppress(OSError):
        path.chmod(0o600)
    return path


def load_cookie() -> str:
    """从凭据文件读取 Cookie；文件缺失或损坏返回空串。"""
    path = get_credentials_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(payload.get("cookie") or "")


def delete_cookie() -> bool:
    """删除凭据文件；返回是否存在过。"""
    path = get_credentials_path()
    if path.exists():
        path.unlink()
        return True
    return False


def resolve_ablesci_cookie() -> str:
    """解析会话 Cookie：环境变量优先（实时读取），其次凭据文件；都没有返回空串。"""
    env_cookie = os.environ.get("PDFGET_ABLESCI_COOKIE", "")
    return (env_cookie or load_cookie()).strip()


# ---------------------------------------------------------------------------
# 求助状态文件（<output_dir>/ablesci_state.json）
# ---------------------------------------------------------------------------


def _state_path(output_dir: str | Path) -> Path:
    return Path(output_dir) / "ablesci_state.json"


def load_state(output_dir: str | Path) -> dict[str, Any]:
    """读取求助状态文件；缺失或损坏时返回空骨架。"""
    try:
        payload = json.loads(_state_path(output_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = None
    if not isinstance(payload, dict) or payload.get("schema") != STATE_SCHEMA:
        payload = {}
    return {
        "schema": STATE_SCHEMA,
        "updated_at": payload.get("updated_at") or "",
        "assists": dict(payload.get("assists") or {}),
        "assists_given": dict(payload.get("assists_given") or {}),
        "point_log": list(payload.get("point_log") or []),
    }


def save_state(output_dir: str | Path, state: dict[str, Any]) -> Path:
    """写出求助状态文件；只包含 DOI/求助单号/状态，无任何凭据。"""
    state["schema"] = STATE_SCHEMA
    state.setdefault("assists", {})
    state.setdefault("assists_given", {})
    state.setdefault("point_log", [])
    state["updated_at"] = datetime.now().isoformat(timespec="seconds")
    path = _state_path(output_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(state, stream, ensure_ascii=False, indent=2)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path


def entry_is_active(entry: dict[str, Any] | None) -> bool:
    """该求助是否仍在跟踪期内（已提交、未收货/未过期）。"""
    if not entry:
        return False
    return entry.get("status") in ACTIVE_STATUSES


def entry_expired(entry: dict[str, Any]) -> bool:
    """按 24 小时窗口判断已完成的求助是否已过收货期。"""
    completed_at = entry.get("completed_at") or ""
    if not completed_at:
        return False
    try:
        completed = datetime.fromisoformat(completed_at)
    except ValueError:
        return False
    return datetime.now() - completed > timedelta(hours=ABLESCI_FILE_VALID_HOURS)


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


class AbleSciClient:
    """科研通会话客户端 —— 以用户 Cookie 驱动的薄封装。

    Public API:

    - ``verify_session()``
    - ``get_points()``
    - ``sign_in()``
    - ``smart_lookup(identifier)``
    - ``create_assist(doi, title, *, url="")``
    - ``get_assist_status(assist_id)``
    - ``accept_file(assist_file_id)``
    - ``download_file(href, save_path)``
    """

    def __init__(
        self,
        cookie: str,
        session: requests.Session | None = None,
    ):
        self.cookie = (cookie or "").strip()
        self.session = session if session is not None else requests.Session()
        if self.cookie:
            self.session.headers["Cookie"] = self.cookie
        self.logger = get_logger(__name__)
        self._csrf = ""

    # -- 会话 ----------------------------------------------------------------

    def verify_session(self) -> bool:
        """GET 我的求助页，被重定向到登录页即会话过期。"""
        try:
            response = self.session.get(
                f"{ABLESCI_BASE_URL}/my/assist-my",
                timeout=ABLESCI_TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            self.logger.debug(f"科研通会话验证请求失败: {exc}")
            return False
        if response.status_code in (301, 302, 303, 307, 308):
            return _LOGIN_MARK not in str(response.headers.get("Location", ""))
        return response.status_code == 200

    def get_points(self) -> int | None:
        """读取当前账号余额；读取失败或无法唯一识别时返回 None，不猜测积分。"""
        try:
            response = self.session.get(
                f"{ABLESCI_BASE_URL}/my/point", timeout=ABLESCI_TIMEOUT
            )
        except requests.RequestException:
            return None
        if response.status_code != 200 or _LOGIN_MARK in str(response.url):
            return None
        visible = re.sub(
            r"<!--.*?-->|<(script|style)\b[^>]*>.*?</\1\s*>",
            " ",
            response.text,
            flags=re.S | re.I,
        )
        visible = unescape(re.sub(r"<[^>]+>", " ", visible))
        matches = re.findall(
            r"您当前的总积分为\s*[：:]\s*(\d+(?:,\d{3})*)(?![\d.,])", visible
        )
        if len(matches) != 1:
            return None
        return int(matches[0].replace(",", ""))

    # -- 每日签到（幂等，顺手收益） ------------------------------------------

    def sign_in(self) -> dict[str, Any]:
        """每日签到；已签到时返回 already=True，网络/格式异常不抛错。"""
        result: dict[str, Any] = {
            "success": False,
            "already": False,
            "message": "",
            "points": "",
        }
        try:
            response = self.session.get(
                f"{ABLESCI_BASE_URL}/user/sign", timeout=ABLESCI_TIMEOUT
            )
        except requests.RequestException as exc:
            result["message"] = f"网络错误: {exc}"
            return result
        # 真实接口 content-type 为 text/html 但 body 是 JSON，先试解析
        try:
            payload = response.json()
        except ValueError:
            result["message"] = f"签到响应异常: HTTP {response.status_code}"
            return result
        if not isinstance(payload, dict):
            result["message"] = "签到响应格式异常"
            return result
        message = str(payload.get("msg") or payload.get("message") or "")
        if payload.get("code") == 0:
            result["success"] = True
            result["message"] = message
            points_match = re.search(r"(\d+)\s*积分", message)
            if points_match:
                result["points"] = points_match.group(1)
            return result
        if "签到" in message and "已" in message:
            result["already"] = True
            result["message"] = message
            return result
        result["message"] = message or f"签到返回 code={payload.get('code')}"
        return result

    # -- 智能提取（官方元数据补全） ------------------------------------------

    def smart_lookup(self, identifier: str) -> dict[str, Any] | None:
        """官方"智能提取文献信息"：onekey-query 异步任务 → 轮询状态。"""
        csrf = self._ensure_csrf()
        if not csrf:
            return None
        queued = self._post_json(
            f"{ABLESCI_BASE_URL}/assist/onekey-query", {"onekey": identifier}
        )
        if queued and queued.get("code") == 0:
            data = queued.get("data")
            if isinstance(data, dict) and data.get("title"):
                return data
        if not queued or queued.get("code") != 0 or not queued.get("job_uuid"):
            self.logger.debug(f"智能提取任务创建失败: {identifier}")
            return None

        job_uuid = str(queued["job_uuid"])
        deadline = time.time() + 45
        while time.time() < deadline:
            status = self._post_json(
                f"{ABLESCI_BASE_URL}/assist/paper-lookup-status", {"job_uuid": job_uuid}
            )
            if not status:
                return None
            if status.get("status") in ("queued", "running"):
                time.sleep(1.5)
                continue
            data = status.get("data")
            if status.get("status") == "succeeded" and isinstance(data, dict):
                return data
            return None
        self.logger.debug(f"智能提取轮询超时: {identifier}")
        return None

    # -- 发布求助 ------------------------------------------------------------

    def create_assist(
        self,
        doi: str,
        title: str,
        *,
        url: str = "",
        point: int = 10,
        request_kind: str = "paper",
        note: str = "",
    ) -> dict[str, Any]:
        """发布一条文献求助；防御式解析 JSON 与 302 两种响应形态。"""
        result: dict[str, Any] = {
            "success": False,
            "assist_id": "",
            "detail_url": "",
            "message": "",
        }
        if request_kind not in {"paper", "supplements"}:
            raise ValueError("request_kind must be paper or supplements")
        if request_kind == "supplements" and (not url.strip() or not note.strip()):
            result["message"] = "附件求助需要官网链接和具体附件说明"
            return result
        csrf = self._ensure_csrf()
        if not csrf:
            result["message"] = "无法获取表单令牌（页面结构可能已变化）"
            return result

        data = {
            "_csrf": csrf,
            "onekey": "",
            "Assist[doi]": doi,
            "Assist[title]": title,
            "Assist[url]": url,
            "Assist[type]": "1",  # 期刊论文
            "Assist[point]": str(point),
            "Assist[note]": note,
            "Assist[remark]": "",
            "Assist[suppl]": "1" if request_kind == "supplements" else "0",
            "Assist[close_at]": (datetime.now() + timedelta(days=5)).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
        }
        try:
            response = self.session.post(
                MANUAL_CREATE_URL,
                data=data,
                timeout=ABLESCI_TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            result["message"] = f"网络错误: {exc}"
            result["submission_uncertain"] = True
            return result

        # 形态一：302 重定向到详情页
        if response.status_code in (301, 302, 303, 307, 308):
            location = str(response.headers.get("Location", ""))
            match = _DETAIL_ID_PATTERN.search(location)
            if match:
                result.update(
                    success=True,
                    assist_id=match.group(1),
                    detail_url=f"{ABLESCI_BASE_URL}/assist/detail?id={match.group(1)}",
                )
                return result
            if _LOGIN_MARK in location:
                result["message"] = "登录已过期，请重新运行 pdfget --ablesci-login"
                return result
            result["message"] = f"提交后被重定向到: {location or '未知位置'}"
            return result

        # 形态二：JSON 响应（code==0 视为成功）
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            if payload.get("code") == 0:
                assist_id = self._extract_id_from_payload(payload)
                if not assist_id and request_kind == "paper":
                    # 真实响应可能不带单号：从“我的求助”列表按标题兜底匹配
                    assist_id = self._lookup_assist_id_by_title(title)
                result.update(
                    success=True,
                    assist_id=assist_id,
                    detail_url=(
                        f"{ABLESCI_BASE_URL}/assist/detail?id={assist_id}"
                        if assist_id
                        else ""
                    ),
                    message=str(payload.get("msg") or payload.get("message") or ""),
                )
                return result
            result["message"] = str(
                payload.get("msg")
                or payload.get("message")
                or f"站方返回 code={payload.get('code')}"
            )
            return result

        # 形态三：HTML 响应
        if response.status_code == 200 and _LOGIN_MARK in response.url:
            result["message"] = "登录已过期，请重新运行 pdfget --ablesci-login"
            return result
        if response.status_code == 200:
            result["submission_uncertain"] = True
            result["message"] = (
                "提交返回了未知页面结构（站点可能已改版）。"
                f"请手动发布: {MANUAL_CREATE_URL}"
            )
            return result
        result["message"] = f"提交失败: HTTP {response.status_code}"
        return result

    # -- 收货 ----------------------------------------------------------------

    def get_assist_status(self, assist_id: str) -> dict[str, Any]:
        """解析求助详情页：状态、文件就绪/已删、下载链接、文件 ID。"""
        detail_url = f"{ABLESCI_BASE_URL}/assist/detail?id={assist_id}"
        status: dict[str, Any] = {
            "assist_id": assist_id,
            "detail_url": detail_url,
            "state": "unknown",
            "file_ready": False,
            "file_deleted": False,
            "awaiting_confirm": False,
            "download_url": "",
            "assist_file_id": "",
            "doi": "",
            "message": "",
        }
        try:
            response = self.session.get(detail_url, timeout=ABLESCI_TIMEOUT)
        except requests.RequestException as exc:
            status["message"] = f"网络错误: {exc}"
            return status
        if response.status_code != 200:
            status["message"] = f"详情页请求失败: HTTP {response.status_code}"
            return status

        html = response.text
        text = re.sub(r"<[^>]+>", " ", html)
        from .ablesci_files import parse_delivery_files, parse_request_kind

        status["files"] = parse_delivery_files(html)
        status["request_kind"] = parse_request_kind(html)

        if _LOGIN_MARK in str(response.url) or "请先登录" in text:
            status["message"] = "登录已过期，请重新运行 pdfget --ablesci-login"
            return status

        status["file_deleted"] = (
            "文件已从服务器自动删除" in text or "文件已删除" in text
        )
        href_match = _DOWNLOAD_HREF_PATTERN.search(html)
        if href_match:
            status["file_ready"] = True
            status["download_url"] = href_match.group(1)
        elif status["files"]:
            status["file_ready"] = True
            status["download_url"] = status["files"][0]["download_url"]
        for file_id_pattern in _ASSIST_FILE_ID_PATTERNS:
            file_id_match = file_id_pattern.search(html)
            if file_id_match:
                status["assist_file_id"] = file_id_match.group(1)
                break

        doi_match = _PAGE_DOI_PATTERN.search(html)
        if doi_match:
            status["doi"] = doi_match.group(1).rstrip(".,;)")

        # 状态判定顺序：文件已删 > 有文件 > 页面状态文案
        if status["file_deleted"]:
            status["state"] = "expired"
        elif status["file_ready"]:
            status["state"] = "completed"
            status["awaiting_confirm"] = "待确认" in text
        elif "已完结" in text:
            status["state"] = "completed"
        elif "待确认" in text:
            status["state"] = "awaiting_confirm"
        else:
            status["state"] = "pending"
        return status

    def accept_file(self, assist_file_id: str) -> dict[str, Any]:
        """采纳应助文件（仅在 DOI 匹配验证通过后由工作流调用）。"""
        result = {"success": False, "message": ""}
        csrf = self._ensure_csrf()
        if not csrf:
            result["message"] = "无法获取表单令牌"
            return result
        try:
            response = self.session.post(
                f"{ABLESCI_BASE_URL}/assist/file-handle",
                data={
                    "_csrf": csrf,
                    "assist_file_id": assist_file_id,
                    "note": "",
                    "type": "accept",
                },
                timeout=ABLESCI_TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            result["message"] = f"网络错误: {exc}"
            return result
        try:
            payload = response.json()
        except ValueError:
            if response.status_code == 200:
                result["success"] = True
                return result
            result["message"] = f"采纳请求失败: HTTP {response.status_code}"
            return result
        if isinstance(payload, dict) and payload.get("code") == 0:
            result["success"] = True
            return result
        result["message"] = str(
            (payload or {}).get("msg") if isinstance(payload, dict) else "采纳被拒绝"
        )
        return result

    def download_file(self, href: str, save_path: str | Path) -> dict[str, Any]:
        """解析下载令牌并流式保存应助文件，校验 PDF 魔数。"""
        result: dict[str, Any] = {
            "success": False,
            "path": str(save_path),
            "message": "",
        }
        url, error = self._resolve_download_url(href)
        if error:
            result["message"] = error
            return result
        assert url is not None
        try:
            response = self.session.get(url, timeout=ABLESCI_TIMEOUT, stream=True)
            response.raise_for_status()
        except requests.RequestException as exc:
            result["message"] = f"下载失败: {exc}"
            return result
        path = Path(save_path)
        try:
            first_chunk = True
            with open(path, "wb") as fp:
                for chunk in response.iter_content(chunk_size=8192):
                    if not chunk:
                        continue
                    if first_chunk:
                        if not chunk.lstrip().startswith(b"%PDF"):
                            result["message"] = "响应不是 PDF 文件（可能是错误页）"
                            fp.close()
                            path.unlink(missing_ok=True)
                            return result
                        first_chunk = False
                    fp.write(chunk)
        except OSError as exc:
            result["message"] = f"写入失败: {exc}"
            path.unlink(missing_ok=True)
            return result
        if first_chunk:
            result["message"] = "下载内容为空"
            path.unlink(missing_ok=True)
            return result
        result["success"] = True
        return result

    # -- 应助（帮他人找文献） --------------------------------------------------

    def list_my_pending_confirmations(self) -> list[str]:
        """列出「我的求助」中待确认（应助者已交件）的单号。"""
        try:
            response = self.session.get(
                f"{ABLESCI_BASE_URL}/my/assist-my",
                params={"status": "uploaded"},
                timeout=ABLESCI_TIMEOUT,
            )
        except requests.RequestException as exc:
            self.logger.debug(f"读取待确认列表失败: {exc}")
            return []
        if response.status_code != 200:
            return []
        ids = []
        for row in re.findall(r"<tr[^>]*list-item[\s\S]*?</tr>", response.text):
            match = re.search(r"/assist/detail\?id=([\w-]+)", row)
            if match and match.group(1) not in ids:
                ids.append(match.group(1))
        return ids

    def _list_my_assist_ids(self, status: str) -> list[str]:
        """读取「我的求助」指定标签页的单号列表。"""
        try:
            response = self.session.get(
                f"{ABLESCI_BASE_URL}/my/assist-my",
                params={"status": status},
                timeout=ABLESCI_TIMEOUT,
            )
        except requests.RequestException as exc:
            self.logger.debug(f"读取我的求助({status})失败: {exc}")
            return []
        if response.status_code != 200:
            return []
        ids = []
        for row in re.findall(r"<tr[^>]*list-item[\s\S]*?</tr>", response.text):
            match = re.search(r"/assist/detail\?id=([\w-]+)", row)
            if match and match.group(1) not in ids:
                ids.append(match.group(1))
        return ids

    def list_my_waiting_requests(self) -> list[str]:
        """列出「我的求助」中求助中（尚无人应助）的单号。"""
        return self._list_my_assist_ids("waiting")

    def list_my_given_assists(self) -> dict[str, dict[str, Any]]:
        """读取「我的应助」列表：单号 → 状态信息（用于积分对账）。

        页面为卡片式布局，状态标签为 assistfile-badge。
        积分不在此页面显示，由调用方从本地状态补齐。
        """
        try:
            response = self.session.get(
                f"{ABLESCI_BASE_URL}/my/assist-give", timeout=ABLESCI_TIMEOUT
            )
        except requests.RequestException as exc:
            self.logger.debug(f"读取我的应助列表失败: {exc}")
            return {}
        if response.status_code != 200:
            return {}
        html = response.text
        result: dict[str, dict[str, Any]] = {}
        for match in re.finditer(r"assistfile-badge[^>\"]*\">([^<]+)", html):
            status_text = match.group(1).strip()
            # 向前搜最近 2000 字符内的 detail 链接（卡片标题所在）
            before = html[max(0, match.start() - 2000) : match.start()]
            ids = re.findall(r"/assist/detail\?id=([\w-]+)", before)
            assist_id = ids[-1] if ids else ""
            if not assist_id:
                continue
            status = "unknown"
            if "已采纳" in status_text:
                status = "credited"
            elif "待审核" in status_text or "待确认" in status_text:
                status = "pending"
            elif "求助中" in status_text:
                status = "waiting"
            elif "驳回" in status_text or "退回" in status_text:
                status = "rejected"
            result[assist_id] = {"status": status, "raw": status_text}
        return result

    def list_waiting_assists(
        self, max_items: int = 25, max_pages: int = 2
    ) -> list[str]:
        """扫描求助大厅（待应助），返回挂单详情 id 列表（去重保序）。"""
        ids: list[str] = []
        for page in range(1, max_pages + 1):
            try:
                response = self.session.get(
                    f"{ABLESCI_BASE_URL}/assist/index",
                    params={"status": "waiting", "page": page},
                    timeout=ABLESCI_TIMEOUT,
                )
            except requests.RequestException as exc:
                self.logger.debug(f"大厅第 {page} 页请求失败: {exc}")
                break
            if response.status_code != 200:
                break
            for match in re.finditer(r"/assist/detail\?id=([\w-]+)", response.text):
                assist_id = match.group(1)
                if assist_id not in ids:
                    ids.append(assist_id)
            if len(ids) >= max_items:
                break
        return ids[:max_items]

    def get_assist_brief(self, assist_id: str) -> dict[str, Any]:
        """解析挂单详情页关键字段（应助前守门判断用）。"""
        detail_url = f"{ABLESCI_BASE_URL}/assist/detail?id={assist_id}"
        brief: dict[str, Any] = {
            "assist_id": assist_id,
            "detail_url": detail_url,
            "doi": "",
            "title": "",
            "point": 0,
            "is_own": False,
            "waiting": False,
            "already_assisted": False,
            "message": "",
        }
        try:
            response = self.session.get(detail_url, timeout=ABLESCI_TIMEOUT)
        except requests.RequestException as exc:
            brief["message"] = f"网络错误: {exc}"
            return brief
        if response.status_code != 200:
            brief["message"] = f"详情页请求失败: HTTP {response.status_code}"
            return brief

        html = response.text
        text = re.sub(r"<[^>]+>", " ", html)
        if _LOGIN_MARK in str(response.url) or "请先登录" in text:
            brief["message"] = "登录已过期，请重新运行 pdfget --ablesci-login"
            return brief

        doi_match = _PAGE_DOI_PATTERN.search(html)
        if doi_match:
            brief["doi"] = doi_match.group(1).rstrip(".,;)")
        title_match = re.search(r"标题\s*(.*?)\s*网址", text)
        if title_match:
            brief["title"] = " ".join(title_match.group(1).split())
        point_match = re.search(r"悬赏\s*(\d+)\s*积分", text)
        if point_match:
            brief["point"] = int(point_match.group(1))
        # 自己发的单：页面出现应助文件的采纳/驳回控件
        brief["is_own"] = "采纳文件" in text and "驳回文件" in text
        brief["waiting"] = "求助中" in text
        # 已有人上传（等待求助者确认）：此时上传入口隐藏，服务端返回 404
        brief["already_assisted"] = "已经有人上传" in text
        return brief

    def upload_assist_file(
        self, assist_id: str, file_path: str | Path
    ) -> dict[str, Any]:
        """向挂单上传应助文件（multipart，2026-11 现场校准协议）。"""
        result: dict[str, Any] = {"success": False, "message": ""}
        path = Path(file_path)
        if not path.exists() or path.stat().st_size == 0:
            result["message"] = "文件不存在或为空"
            return result
        csrf = self._ensure_csrf()
        if not csrf:
            result["message"] = "无法获取表单令牌"
            return result

        try:
            with open(path, "rb") as fp:
                response = self.session.post(
                    f"{ABLESCI_BASE_URL}/assist/upload-request",
                    params={"t": int(time.time() * 1000)},
                    data={
                        "_csrf": csrf,
                        "assist_id": assist_id,
                        "filename": path.name,
                        "file_md5": self._file_md5(path),
                        "filesize": str(path.stat().st_size),
                    },
                    files={"file": (path.name, fp, "application/pdf")},
                    timeout=ABLESCI_TIMEOUT * 4,
                )
        except requests.RequestException as exc:
            result["message"] = f"上传失败: {exc}"
            return result

        try:
            payload = response.json()
        except ValueError:
            if response.status_code == 200:
                result["success"] = True
                return result
            result["message"] = f"上传请求失败: HTTP {response.status_code}"
            return result
        if isinstance(payload, dict) and payload.get("code") == 0:
            result["success"] = True
            result["message"] = str(payload.get("msg") or payload.get("message") or "")
            return result
        result["message"] = str(
            (payload or {}).get("msg")
            if isinstance(payload, dict)
            else f"HTTP {response.status_code}"
        )
        return result

    @staticmethod
    def _file_md5(path: Path) -> str:
        """分块计算文件 MD5（对齐站方 spark-md5 行为）。"""
        import hashlib

        digest = hashlib.md5()
        with open(path, "rb") as fp:
            for chunk in iter(lambda: fp.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    # -- 内部 ----------------------------------------------------------------

    def _resolve_download_url(self, href: str) -> tuple[str | None, str]:
        """把 /assist/download 链接解析为带令牌的真实下载地址。

        真实链路（2026-11 现场校准）：中转页内嵌 ``const config = {...}``
        （含 hashid 与 tokenUrl）→ POST tokenUrl 换取一次性 token →
        ``GET {host}?token=...``。若中转页直接返回文件流（未来可能的
        站点改版），则原样返回链接。
        """
        page_url = href if href.startswith("http") else f"{ABLESCI_BASE_URL}{href}"
        try:
            page = self.session.get(page_url, timeout=ABLESCI_TIMEOUT)
            page.raise_for_status()
        except requests.RequestException as exc:
            return None, f"下载中转页请求失败: {exc}"

        content_type = str(page.headers.get("content-type") or "").lower()
        if "text/html" not in content_type:
            return page_url, ""  # 直接就是文件流

        config_match = re.search(r"const\s+config\s*=\s*(\{.*?\});", page.text, re.S)
        if not config_match:
            return None, "下载页缺少配置（站点可能已改版），请到浏览器手动下载"
        try:
            config = json.loads(config_match.group(1))
        except ValueError:
            return None, "下载页配置解析失败（站点可能已改版）"
        if not isinstance(config, dict):
            return None, "下载页配置格式异常"
        hashid = str(config.get("hashid") or "")
        token_url = str(config.get("tokenUrl") or "/file/request-download-token")
        default_server = str(config.get("defaultServerId") or "0")
        requested_server = os.environ.get("PDFGET_ABLESCI_FILE_SERVER", "").strip()
        if requested_server:
            available = {
                str(server.get("id"))
                for server in config.get("normalServers", [])
                if isinstance(server, dict)
            }
            if requested_server not in available:
                return None, "指定的科研通普通下载线路不在当前页面可用列表中"
            default_server = requested_server
        if not hashid:
            return None, "下载页缺少文件标识（站点可能已改版）"

        csrf = self._ensure_csrf()
        if not csrf:
            return None, "无法获取表单令牌"
        points = self.get_points()
        channel = "highspeed" if points is not None and points >= 500 else "normal"
        if channel == "highspeed":
            self.logger.info(f"科研通当前积分 {points}，优先使用免积分高速通道")
        elif points is None:
            self.logger.info("无法确认科研通当前积分，使用免积分普通通道")
        else:
            self.logger.info(f"科研通当前积分 {points}，使用免积分普通通道")
        url, error = self._request_download_url(
            hashid, token_url, channel, default_server
        )
        if error and channel == "highspeed":
            self.logger.warning("免费高速入口暂不可用，改用普通通道")
            return self._request_download_url(
                hashid, token_url, "normal", default_server
            )
        return url, error

    def _request_download_url(
        self, hashid: str, token_url: str, channel: str, normal_server: str
    ) -> tuple[str | None, str]:
        """沿用网站令牌参数；高速只由已确认 >=500 分的分支调用。"""
        try:
            response = self.session.post(
                f"{ABLESCI_BASE_URL}{token_url}",
                data={
                    "_csrf": self._csrf,
                    "type": "assistFile",
                    "id": hashid,
                    "channel": channel,
                    "highspeed": "0" if channel == "normal" else "1",
                    "fallback": "0",
                    "file_server": normal_server if channel == "normal" else "0",
                    "remove_sensitive": "1",
                },
                timeout=ABLESCI_TIMEOUT,
            )
        except requests.RequestException as exc:
            return None, f"下载令牌请求失败: {exc}"
        try:
            payload = response.json()
        except ValueError:
            return None, f"下载令牌响应异常: HTTP {response.status_code}"
        if not isinstance(payload, dict) or payload.get("code") != 0:
            message = (
                str(payload.get("msg") or payload.get("message") or "")
                if isinstance(payload, dict)
                else f"HTTP {response.status_code}"
            )
            return None, f"获取下载令牌失败: {message}"
        data = payload.get("data")
        if not isinstance(data, dict):
            return None, "下载令牌响应缺少下载地址"
        host = str(data.get("host") or "")
        token = str(data.get("token") or "")
        if not host or not token:
            return None, "下载令牌响应缺少下载地址"
        resolved = host if host.startswith("http") else f"{ABLESCI_BASE_URL}{host}"
        separator = "&" if "?" in resolved else "?"
        return f"{resolved}{separator}token={token}", ""

    def _ensure_csrf(self) -> str:
        """惰性获取并缓存表单令牌（登录页 meta 标签）。"""
        if self._csrf:
            return self._csrf
        try:
            response = self.session.get(MANUAL_CREATE_URL, timeout=ABLESCI_TIMEOUT)
        except requests.RequestException as exc:
            self.logger.debug(f"获取 CSRF 失败: {exc}")
            return ""
        if response.status_code != 200:
            return ""
        for pattern in _CSRF_META_PATTERNS:
            match = pattern.search(response.text)
            if match:
                self._csrf = match.group(1)
                return self._csrf
        self.logger.debug("未在页面中找到 csrf-token meta 标签")
        return ""

    def _post_json(self, url: str, data: dict[str, Any]) -> dict[str, Any] | None:
        """带 CSRF 的表单 POST，返回 JSON 或 None（异常全部吞掉）。"""
        payload = {"_csrf": self._csrf, **data}
        try:
            response = self.session.post(url, data=payload, timeout=ABLESCI_TIMEOUT)
        except requests.RequestException as exc:
            self.logger.debug(f"POST 失败 {url}: {exc}")
            return None
        try:
            result = response.json()
        except ValueError:
            self.logger.debug(f"POST 响应不是 JSON {url}: HTTP {response.status_code}")
            return None
        return result if isinstance(result, dict) else None

    def _lookup_assist_id_by_title(self, title: str) -> str:
        """发布成功但响应未含单号时，从“我的求助”列表按标题兜底匹配最新一单。"""
        try:
            response = self.session.get(
                f"{ABLESCI_BASE_URL}/my/assist-my", timeout=ABLESCI_TIMEOUT
            )
        except requests.RequestException as exc:
            self.logger.debug(f"兜底匹配求助单号失败: {exc}")
            return ""
        if response.status_code != 200:
            return ""
        fragment = " ".join(title.split()).lower()[:40]
        if not fragment:
            return ""
        for match in re.finditer(r"/assist/detail\?id=([\w-]+)", response.text):
            context = response.text[match.start() : match.start() + 1500].lower()
            if fragment in context:
                return match.group(1)
        return ""

    @staticmethod
    def _extract_id_from_payload(payload: dict[str, Any]) -> str:
        """从 JSON 成功响应里尽力提取求助单 ID。"""
        for key in ("id", "assist_id"):
            value = payload.get(key)
            if value:
                return str(value)
        data = payload.get("data")
        if isinstance(data, dict):
            for key in ("id", "assist_id"):
                if data.get(key):
                    return str(data[key])
        for value in (payload.get("url"), payload.get("msg"), payload.get("message")):
            match = _DETAIL_ID_PATTERN.search(str(value or ""))
            if match:
                return match.group(1)
        return ""


def log_point(
    state: dict[str, Any],
    entry_type: str,
    delta: int,
    *,
    doi: str = "",
    note: str = "",
) -> None:
    """记录一笔积分变动到状态文件的 point_log。"""
    state.setdefault("point_log", []).append(
        {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "type": entry_type,
            "delta": delta,
            "doi": doi,
            "note": note,
        }
    )


def point_balance(state: dict[str, Any]) -> dict[str, int]:
    """汇总积分账本：返回总支出/总收入/净额。"""
    spent = earned = 0
    for entry in state.get("point_log") or []:
        delta = int(entry.get("delta") or 0)
        if delta < 0:
            spent += abs(delta)
        else:
            earned += delta
    return {"spent": spent, "earned": earned, "net": earned - spent}
