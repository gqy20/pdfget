"""Shared supplementary-file manifests, integrity checks, storage and retries."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from email.message import Message
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict

import requests

from .logger import get_logger
from .retry import retry_with_backoff
from .utils import RateLimiter


class SupplementEntry(TypedDict):
    """One independently downloadable supplementary file or external link."""

    id: str
    label: str
    caption: str
    filename: str
    key: str
    source_url: str
    md5: str
    sha256: str
    status: Literal[
        "pending",
        "success",
        "failed",
        "unavailable",
        "external",
        "downloading",
        "waiting_permission",
        "waiting_download",
        "needs_login",
        "needs_verification",
        "link_expired",
        "invalid_file",
        "download_failed",
        "identity_mismatch",
        "discovery_failed",
        "access_denied",
    ]
    path: str
    size: int
    error: str
    retryable: bool
    attempts: int
    referer: NotRequired[str]
    archive_members: NotRequired[list[dict[str, Any]]]
    fulfillment: NotRequired[dict[str, Any]]


class SupplementManifest(TypedDict):
    """Persisted per-article state, also embedded in download results."""

    schema: Literal["pmc_supplements.v1", "supplement_manifest.v1"]
    pmcid: str
    doi: NotRequired[str]
    landing_url: NotRequired[str]
    assist_id: NotRequired[str]
    version: str
    source: str
    manifest_path: str
    timestamp: float
    discovery_status: Literal[
        "success", "failed", "unavailable", "unrecognized", "needs_login"
    ]
    success: bool
    retryable: bool
    error: str
    entries: list[SupplementEntry]
    stats: dict[str, int]


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _retryable(exc: Exception) -> bool:
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return exc.response.status_code not in {400, 401, 403, 404, 410}
    return True


def _digest(path: Path, algorithm: str) -> str:
    checksum = hashlib.new(algorithm)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


class SupplementDownloader:
    """Common file execution; providers implement identity and discovery."""

    source = "publisher"

    def __init__(self, output_dir: str | Path, session: requests.Session):
        self.output_dir = Path(output_dir)
        self.session = session
        self.logger = get_logger(__name__)
        self.rate_limiter = RateLimiter()

    def _identity(self, identifier: str) -> tuple[str, str]:
        raise NotImplementedError

    def _discover(self, manifest: SupplementManifest) -> None:
        raise NotImplementedError

    def _can_retry(self, exc: Exception) -> bool:
        return _retryable(exc)

    def _directory(self, kind: str, identifier: str) -> Path:
        folder = (
            identifier
            if kind == "pmcid"
            else "doi_" + hashlib.sha256(identifier.encode()).hexdigest()[:24]
        )
        return self.output_dir.resolve() / "supplements" / folder

    def download(self, identifier: str) -> SupplementManifest:
        """Refresh discovery; reuse verified files and retry failed/missing ones."""
        kind, identifier = self._identity(identifier)
        directory = self._directory(kind, identifier)
        path = directory / "manifest.json"
        previous = self._load_manifest(path)
        manifest: SupplementManifest = {
            "schema": (
                "pmc_supplements.v1" if kind == "pmcid" else "supplement_manifest.v1"
            ),
            "pmcid": identifier if kind == "pmcid" else "",
            "doi": identifier if kind == "doi" else "",
            "version": "",
            "source": self.source,
            "manifest_path": str(path),
            "timestamp": time.time(),
            "discovery_status": "failed",
            "success": False,
            "retryable": True,
            "error": "",
            "entries": previous.get("entries", []),
            "stats": {},
        }
        try:
            self._discover(manifest)
            old_entries = {
                entry.get("id"): entry for entry in previous.get("entries", [])
            }
            # Preserve verified successes before replacing the previous manifest.
            # An interruption must not discard the SHA-256 fallback for old files.
            for entry in manifest["entries"]:
                old = old_entries.get(entry["id"], {})
                entry["attempts"] = int(old.get("attempts") or 0)
                try:
                    if entry["status"] in {
                        "pending",
                        "unavailable",
                    } and self._reuse_fulfillment(entry, old):
                        continue
                    if entry["status"] != "pending":
                        continue
                    if not Path(entry["filename"]).suffix and old.get("filename"):
                        entry["filename"] = old["filename"]
                    target = self._file_path(directory, manifest["version"], entry)
                    entry["path"] = str(target)
                    if self._verified(target, entry, old):
                        if "archive_members" in old:
                            entry["archive_members"] = old["archive_members"]
                        entry.update(
                            {
                                "status": "success",
                                "size": target.stat().st_size,
                                "sha256": _digest(target, "sha256"),
                            }
                        )
                except (OSError, ValueError) as exc:
                    entry.update(
                        {"status": "failed", "error": str(exc), "retryable": True}
                    )
            self._save_manifest(manifest)
            for entry in manifest["entries"]:
                if entry["status"] != "pending":
                    continue
                self.logger.info(f"附件下载: {identifier} / {entry['filename']}")
                try:
                    size, checksum = self._transfer(entry, Path(entry["path"]))
                    entry.update(
                        {"status": "success", "size": size, "sha256": checksum}
                    )
                except (requests.RequestException, OSError, ValueError) as exc:
                    entry.update(
                        {
                            "status": "failed",
                            "error": str(exc),
                            "retryable": self._can_retry(exc),
                        }
                    )
                self._save_manifest(manifest)
        except (requests.RequestException, OSError, ValueError, ET.ParseError) as exc:
            manifest.update(
                {
                    "discovery_status": "failed",
                    "error": str(exc),
                    "retryable": self._can_retry(exc),
                }
            )
            # A disk error must still be visible in the in-memory result/report.
            with contextlib.suppress(OSError):
                self._save_manifest(manifest)
        self._summarize(manifest)
        return manifest

    @staticmethod
    def _load_manifest(path: Path) -> dict[str, Any]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (
                isinstance(data, dict)
                and data.get("schema")
                in {"pmc_supplements.v1", "supplement_manifest.v1"}
                and isinstance(data.get("entries"), list)
                and all(isinstance(entry, dict) for entry in data["entries"])
            ):
                return data
        except (OSError, ValueError):
            pass
        return {}

    @staticmethod
    def _file_path(directory: Path, version: str, entry: SupplementEntry) -> Path:
        # A stable key hash handles duplicate basenames, Windows case folding and
        # reserved names. Never use remote directory components as local paths.
        filename = re.sub(r"[^\w.\-]", "_", entry["filename"]).strip(". ") or "file"
        suffix = Path(filename).suffix[:16]
        stem = Path(filename).stem[:100]
        key_hash = hashlib.sha256((entry["key"] or entry["id"]).encode()).hexdigest()[
            :12
        ]
        target = directory / version / f"{stem}-{key_hash}{suffix}"
        if not target.resolve().is_relative_to(directory.resolve()):
            raise ValueError("Supplement path escapes the article directory")
        return target

    @staticmethod
    def _verified(target: Path, entry: SupplementEntry, old: dict[str, Any]) -> bool:
        if not target.is_file() or target.stat().st_size == 0:
            return False
        if entry["md5"]:
            return _digest(target, "md5") == entry["md5"]
        return bool(
            old.get("status") == "success"
            and old.get("sha256")
            and _digest(target, "sha256") == old["sha256"]
        )

    def _open_response(self, entry: SupplementEntry) -> Any:
        return self.session.get(
            entry["source_url"],
            stream=True,
            timeout=30,
            headers={"Referer": entry["referer"]} if entry.get("referer") else None,
        )

    def _reuse_fulfillment(self, entry: SupplementEntry, old: dict[str, Any]) -> bool:
        fulfillment = old.get("fulfillment")
        if not isinstance(fulfillment, dict) or old.get("md5", "") != entry["md5"]:
            return False
        path = Path(str(old.get("path") or ""))
        if not path.resolve().is_relative_to(
            (self.output_dir / "supplements").resolve()
        ):
            return False
        if (
            not path.is_file()
            or not old.get("sha256")
            or _digest(path, "sha256") != old["sha256"]
        ):
            return False
        entry.update(
            {
                "status": "success",
                "path": str(path),
                "size": path.stat().st_size,
                "sha256": old["sha256"],
                "fulfillment": fulfillment,
                "error": "",
                "retryable": False,
            }
        )
        return True

    def _response_filename(self, entry: SupplementEntry, response: Any) -> str:
        if Path(entry["filename"]).suffix:
            return entry["filename"]
        header = Message()
        header["Content-Disposition"] = response.headers.get("Content-Disposition", "")
        filename = header.get_filename()
        return (
            str(filename).replace("\\", "/").rsplit("/", 1)[-1]
            if filename
            else entry["filename"]
        )

    def _validate_file(self, entry: SupplementEntry, path: Path) -> None:
        """Provider-specific validation after complete transfer, before rename."""

    @retry_with_backoff()
    def _transfer(self, entry: SupplementEntry, target: Path) -> tuple[int, str]:
        entry["attempts"] += 1
        self.rate_limiter.wait_for_rate_limit()
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with self._open_response(entry) as response:
                response.raise_for_status()
                entry["filename"] = self._response_filename(entry, response)
                target = self._file_path(target.parent, "", entry)
                entry["path"] = str(target)
                content_type = response.headers.get("Content-Type", "").lower()
                if "text/html" in content_type and not entry[
                    "filename"
                ].lower().endswith((".html", ".htm")):
                    raise ValueError("Received HTML instead of a supplementary file")
                md5 = hashlib.md5()
                sha256 = hashlib.sha256()
                size = 0
                with tempfile.NamedTemporaryFile(
                    dir=target.parent, suffix=".part", delete=False
                ) as stream:
                    temporary = Path(stream.name)
                    try:
                        for chunk in response.iter_content(chunk_size=64 * 1024):
                            if chunk:
                                stream.write(chunk)
                                md5.update(chunk)
                                sha256.update(chunk)
                                size += len(chunk)
                    except requests.RequestException as exc:
                        raise requests.ConnectionError(
                            f"Interrupted supplementary transfer: {exc}"
                        ) from exc
                length = response.headers.get("Content-Length")
                if size == 0 or (
                    length
                    and not response.headers.get("Content-Encoding")
                    and size != int(length)
                ):
                    raise requests.ConnectionError("Incomplete supplementary file")
                if entry["md5"] and md5.hexdigest() != entry["md5"]:
                    raise requests.ConnectionError("Supplementary file MD5 mismatch")
                self._validate_file(entry, temporary)
            temporary.replace(target)
            return size, sha256.hexdigest()
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _summarize(manifest: SupplementManifest) -> None:
        entries = manifest["entries"]
        manifest["stats"] = {
            "total": len(entries),
            **{
                status: sum(e["status"] == status for e in entries)
                for status in (
                    "pending",
                    "success",
                    "failed",
                    "unavailable",
                    "external",
                    "downloading",
                    "waiting_permission",
                    "waiting_download",
                    "needs_login",
                    "needs_verification",
                    "link_expired",
                    "invalid_file",
                    "download_failed",
                    "identity_mismatch",
                    "discovery_failed",
                    "access_denied",
                )
            },
        }
        manifest["success"] = manifest["discovery_status"] == "success" and all(
            e["status"] in {"success", "external"} for e in entries
        )
        manifest["retryable"] = (
            (
                manifest["discovery_status"] in {"failed", "needs_login"}
                and manifest["retryable"]
            )
            or any(e["retryable"] for e in entries)
            or any(e["status"] == "pending" for e in entries)
        )

    def _save_manifest(self, manifest: SupplementManifest) -> None:
        save_manifest(manifest)


def save_manifest(manifest: SupplementManifest) -> None:
    """Atomically save a manifest after recomputing file statistics."""
    SupplementDownloader._summarize(manifest)  # noqa: SLF001
    path = Path(manifest["manifest_path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(manifest, stream, ensure_ascii=False, indent=2)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
