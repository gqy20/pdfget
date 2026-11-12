"""Resumable CNKI body and enhanced-publication downloads."""

from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, cast

from .browser_fetch import BrowserUnavailable
from .cnki import is_cnki_url, locator_hash
from .cnki_browser import CNKIBrowser, CNKIError, page_error
from .logger import get_logger
from .supplements import (
    SupplementDownloader,
    SupplementEntry,
    SupplementManifest,
    save_manifest,
)

_LOCK = threading.Lock()
_PAUSE = {"waiting_permission", "waiting_download", "needs_login", "needs_verification"}


def _save_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2)
        temporary.replace(path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def validate_cnki_file(path: Path, filename: str) -> str:
    """Check content before atomic publication; HTTP success is insufficient."""
    size = path.stat().st_size
    with path.open("rb") as stream:
        head = stream.read(8192)
        stream.seek(max(0, size - 4096))
        tail = stream.read()
    if not head:
        raise CNKIError("invalid_file", "知网返回了空文件")
    low = head.lstrip().lower()
    if low.startswith((b"<!doctype html", b"<html", b"<head", b"<script")):
        raise page_error(head.decode("utf-8", "replace")) or CNKIError(
            "invalid_file", "知网返回 HTML 而非文件"
        )
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        if not head.startswith(b"%PDF-") or b"%%EOF" not in tail:
            raise CNKIError("invalid_file", "知网 PDF 文件不完整或格式错误")
        return "pdf"
    if suffix in {".caj", ".nh", ".kdh"}:
        if not head.startswith((b"CAJ\x00", b"HN", b"KDH")) or size < 32:
            raise CNKIError("invalid_file", "知网 CAJ 文件格式错误")
        return "caj"
    if suffix in {".zip", ".docx", ".xlsx", ".pptx"}:
        if not zipfile.is_zipfile(path):
            raise CNKIError("invalid_file", "知网附件压缩容器损坏")
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            required = {".docx": "word/", ".xlsx": "xl/", ".pptx": "ppt/"}.get(suffix)
            if required and not any(name.startswith(required) for name in names):
                raise CNKIError("invalid_file", "附件类型与 Office 容器不符")
    # Other enhanced materials retain their original format; never execute or extract.
    return suffix.lstrip(".") or "binary"


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class CNKIDownloader:
    def __init__(self, output_dir: str | Path, browser: Any = None):
        self.output_dir = Path(output_dir).resolve()
        self.browser = browser if browser is not None else CNKIBrowser()
        self.logger = get_logger(__name__)
        self.manifest: dict[str, Any] = {}
        self.path = self.output_dir / "cnki" / "manifest.json"
        self.detail: dict[str, Any] = {}
        self.browser.on_state = self._wait_discovery

    def _wait_discovery(self, status: str) -> None:
        self.manifest.update(
            discovery_status=status,
            error="请在知网窗口完成登录或人工验证，程序正在等待",
            retryable=True,
        )
        self._save()
        self.logger.warning(self.manifest["error"])

    def _discover(self, url: str, *, refresh: bool = False) -> dict[str, Any]:
        try:
            detail: dict[str, Any] = self.browser.discover(url, refresh=refresh)
        except (CNKIError, BrowserUnavailable):
            raise
        except Exception as exc:
            raise CNKIError(
                "discovery_failed", "知网页面读取失败，请检查网络后续跑"
            ) from exc
        native_id = f"{detail['dbcode']}:{detail['filename']}".lower()
        expected = self.manifest.get("native_id")
        if expected and expected != native_id:
            raise CNKIError(
                "identity_mismatch", "刷新后的知网文献身份不一致，已停止", False
            )
        self.detail = detail
        return detail

    def _save(self) -> None:
        self.manifest["timestamp"] = time.time()
        _save_json(self.path, self.manifest)

    def _verified(self, entry: dict[str, Any], directory: Path) -> bool:
        if entry.get("status") != "success" or not entry.get("sha256"):
            return False
        path = Path(str(entry.get("path") or ""))
        try:
            return (
                path.resolve().is_relative_to(directory.resolve())
                and path.is_file()
                and path.stat().st_size == entry.get("size")
                and _sha256(path) == entry["sha256"]
                and bool(validate_cnki_file(path, entry["filename"]))
            )
        except (OSError, CNKIError):
            return False

    def _entry(
        self, candidate: dict[str, Any], old: dict[str, Any], directory: Path
    ) -> dict[str, Any]:
        if old.get("id") == candidate["id"] and self._verified(old, directory):
            return {**old, "error": "", "retryable": False}
        return {
            "id": candidate["id"],
            "key": candidate["id"],
            "filename": candidate["filename"],
            "label": candidate["filename"],
            "caption": "",
            "source_url": self.manifest["cnki_url"],
            "md5": "",
            "sha256": "",
            "status": "pending",
            "path": "",
            "size": 0,
            "error": "",
            "retryable": True,
            "attempts": int(old.get("attempts") or 0),
        }

    def _transfer(self, entry: dict[str, Any], directory: Path) -> bool:
        if entry["status"] == "success":
            return True

        def on_wait(status: str) -> None:
            entry.update(
                status=status,
                error=(
                    "浏览器尚未开始保存，请检查下载多个文件权限、保存对话框或网络；当前入口只点击一次"
                    if status in {"waiting_permission", "waiting_download"}
                    else "请在知网窗口完成登录或人工验证，当前文件正在等待"
                ),
                retryable=True,
            )
            self._save()
            self.logger.warning(entry["error"])

        directory.mkdir(parents=True, exist_ok=True)
        for attempt in range(2):
            entry.update(status="downloading", error="", attempts=entry["attempts"] + 1)
            self._save()
            temporary: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    dir=directory, suffix=".part", delete=False
                ) as stream:
                    temporary = Path(stream.name)
                self.browser.transfer(entry["id"], temporary, on_wait)
                file_format = validate_cnki_file(temporary, entry["filename"])
                checksum = _sha256(temporary)
                size = temporary.stat().st_size
                target = SupplementDownloader._file_path(  # noqa: SLF001
                    directory, "", cast(SupplementEntry, entry)
                )
                temporary.replace(target)
                entry.update(
                    status="success",
                    path=str(target),
                    sha256=checksum,
                    size=size,
                    format=file_format,
                    retryable=False,
                    error="",
                )
                self._save()
                return True
            except CNKIError as exc:
                entry.update(status=exc.status, error=str(exc), retryable=exc.retryable)
                self._save()
                if exc.status == "link_expired" and attempt == 0:
                    self.logger.info("知网链接失效，返回文章页刷新入口")
                    try:
                        self._discover(self.manifest["cnki_url"], refresh=True)
                        if entry["id"].startswith("attachment:") and self.detail.get(
                            "attachment_error"
                        ):
                            raise CNKIError(
                                "discovery_failed", self.detail["attachment_error"]
                            )
                    except CNKIError as refresh_error:
                        entry.update(
                            status=refresh_error.status,
                            error=str(refresh_error),
                            retryable=refresh_error.retryable,
                        )
                        self._save()
                        return False
                    continue
                return False
            except Exception as exc:
                # Never persist signed tickets, cookies or raw browser exceptions.
                self.logger.debug("知网传输异常类型: " + type(exc).__name__)
                entry.update(
                    status="failed",
                    error="浏览器传输或文件保存失败，可续跑",
                    retryable=True,
                )
                self._save()
                return False
            finally:
                if temporary:
                    temporary.unlink(missing_ok=True)
        return False

    def download(self, record: dict[str, Any]) -> dict[str, Any]:
        """Use native identities, atomic files, per-file hashes and durable state."""
        with _LOCK:
            try:
                return self._download(record)
            finally:
                self.browser.close()

    def _download(self, record: dict[str, Any]) -> dict[str, Any]:
        url = str(record.get("cnki_url") or "")
        if not is_cnki_url(url):
            raise ValueError("需要知网文章详情或 URLID 链接")
        only = bool(record.get("supplements_only"))
        want_attachments = bool(record.get("with_supplements") or only)
        alias_path = (
            self.output_dir / "cnki" / "locators" / (locator_hash(url) + ".json")
        )
        native_hash = str(_load_json(alias_path).get("native_hash") or "")
        if len(native_hash) != 24 or any(
            c not in "0123456789abcdef" for c in native_hash
        ):
            native_hash = locator_hash(url)
        self.path = self.output_dir / "cnki" / native_hash / "manifest.json"
        old = _load_json(self.path)
        self.manifest = {
            "schema": "cnki_download.v1",
            "cnki_url": url,
            "native_id": str(old.get("native_id") or record.get("cnki_id") or ""),
            "body": old.get("body", {}),
            "entries": old.get("entries", []),
            "discovery_status": "pending",
            "attachment_discovery_status": "pending",
            "error": "",
            "retryable": True,
            "title": record.get("title", ""),
            "doi": record.get("doi", ""),
            "format": record.get("cnki_format", "auto"),
        }
        self._save()
        try:
            detail = self._discover(url)
            native_id = f"{detail['dbcode']}:{detail['filename']}".lower()
            native_hash = hashlib.sha256(native_id.encode()).hexdigest()[:24]
            canonical = self.output_dir / "cnki" / native_hash / "manifest.json"
            if canonical != self.path:
                old = _load_json(canonical)
            self.path = canonical
            self.manifest.update(
                native_id=native_id,
                title=detail["title"],
                observed_doi=detail.get("doi", ""),
                dbname=detail.get("dbname", ""),
                discovery_status="success",
                error="",
                attachment_discovery_status=(
                    "failed" if detail.get("attachment_error") else "success"
                ),
            )
            _save_json(alias_path, {"native_hash": native_hash})
            formats = detail["body_formats"]
            requested = str(record.get("cnki_format") or "auto")
            if requested not in {"auto", "pdf", "caj"}:
                raise CNKIError("unavailable", "知网正文格式必须为 auto/pdf/caj", False)
            selected = (
                ("pdf" if "pdf" in formats else "caj")
                if requested == "auto"
                else requested
            )
            body_id = "body:" + selected
            body_old = old.get("body", {})
            directory = canonical.parent
            self.manifest["body"] = self._entry(
                {"id": body_id, "filename": "正文." + selected}, body_old, directory
            )
            if selected not in formats:
                self.manifest["body"].update(
                    status="unavailable",
                    error="页面未提供所选正文格式",
                    retryable=False,
                )
            attachments_dir = self.output_dir / "supplements" / ("cnki_" + native_hash)
            old_entries = {
                e["id"]: e
                for e in old.get("entries", [])
                if isinstance(e, dict) and "id" in e
            }
            if not detail.get("attachment_error"):
                self.manifest["entries"] = [
                    self._entry(a, old_entries.get(a["id"], {}), attachments_dir)
                    for a in detail["attachments"]
                ]
                # A previously known file must not disappear from a resume queue.
                current_ids = {e["id"] for e in self.manifest["entries"]}
                for key, entry in old_entries.items():
                    if key not in current_ids:
                        if not self._verified(entry, attachments_dir):
                            entry.update(
                                status="unavailable",
                                error="本轮清单未再提供该附件",
                                retryable=False,
                            )
                        self.manifest["entries"].append(entry)
            else:
                self.manifest["entries"] = list(old_entries.values())
                self.manifest["error"] = detail["attachment_error"]
            self._save()
            body = self.manifest["body"]
            paused = False
            if not only and body["status"] not in {"success", "unavailable"}:
                self._transfer(body, directory)
                paused = body["status"] in _PAUSE
            if (
                want_attachments
                and not paused
                and self.manifest["attachment_discovery_status"] == "success"
            ):
                for entry in self.manifest["entries"]:
                    if entry["status"] == "unavailable":
                        continue
                    self._transfer(entry, attachments_dir)
                    if entry["status"] in _PAUSE:
                        break
        except (CNKIError, BrowserUnavailable, OSError) as exc:
            status = exc.status if isinstance(exc, CNKIError) else "discovery_failed"
            self.manifest.update(
                discovery_status=status,
                error=(
                    str(exc)
                    if isinstance(exc, CNKIError)
                    else "知网浏览器不可用或清单保存失败"
                ),
                retryable=(exc.retryable if isinstance(exc, CNKIError) else True),
            )
        self._save()
        return self._result(record, want_attachments, only, native_hash)

    def _result(
        self,
        record: dict[str, Any],
        want_attachments: bool,
        only: bool,
        native_hash: str,
    ) -> dict[str, Any]:
        manifest = self.manifest
        body = manifest.get("body", {})
        requested_entries = ([] if only else [body]) + (
            manifest["entries"] if want_attachments else []
        )
        incomplete = [e for e in requested_entries if e.get("status") != "success"]
        stage = manifest["discovery_status"]
        if stage == "success":
            stage = next(
                (e["status"] for e in incomplete if e.get("status") in _PAUSE),
                incomplete[0].get("status", "download_cnki")
                if incomplete
                else "complete",
            )
            if (
                want_attachments
                and manifest["attachment_discovery_status"] != "success"
            ):
                stage = "discovery_failed"
        result: dict[str, Any] = {
            "source": "cnki",
            "title": manifest["title"],
            "cnki_url": manifest["cnki_url"],
            "cnki_id": manifest["native_id"],
            "cnki_format": manifest["format"],
            "doi": record.get("doi") or manifest.get("observed_doi", ""),
            "cnki_manifest_path": str(self.path),
            "cnki_status": stage,
            "cnki_retryable": (
                manifest["retryable"]
                if manifest["discovery_status"] != "success"
                else any(e.get("retryable", True) for e in incomplete)
                or (
                    want_attachments
                    and manifest["attachment_discovery_status"] != "success"
                )
            ),
            "success": not only
            and body.get("status") == "success"
            and manifest["discovery_status"] == "success",
            "stage": stage,
            "error": manifest["error"]
            or next((e.get("error", "") for e in incomplete if e.get("error")), ""),
            "path": body.get("path", "")
            if not only and manifest["discovery_status"] == "success"
            else "",
            "content_length": body.get("size", 0) if not only else 0,
            "body_format": body.get("format", ""),
            "pdf_requested": not only,
            "pdf_success": not only
            and body.get("status") == "success"
            and body.get("format") == "pdf"
            and manifest["discovery_status"] == "success",
            "supplements_only": only,
            "attempts": [],
        }
        if want_attachments:
            discovery = manifest["attachment_discovery_status"]
            if manifest["discovery_status"] != "success":
                discovery = "failed"
            supplements = cast(
                SupplementManifest,
                {
                    "schema": "supplement_manifest.v1",
                    "pmcid": "",
                    "doi": result["doi"],
                    "source": "cnki",
                    "landing_url": manifest["cnki_url"],
                    "version": "",
                    "manifest_path": str(
                        self.output_dir
                        / "supplements"
                        / ("cnki_" + native_hash)
                        / "manifest.json"
                    ),
                    "timestamp": time.time(),
                    "discovery_status": discovery,
                    "entries": manifest["entries"],
                    "error": manifest["error"],
                    "retryable": result["cnki_retryable"],
                    "success": False,
                    "stats": {},
                },
            )
            save_manifest(supplements)
            result["supplements"] = supplements
            if only:
                result["success"] = supplements["success"]
        manifest.update(
            status=stage,
            retryable=result["cnki_retryable"],
            success=result["success"]
            and (not want_attachments or result["supplements"]["success"]),
            body_requested=not only,
            supplements_requested=want_attachments,
        )
        self._save()
        return result
