"""
本地 Zotero 文库索引（通过 ``zot`` CLI）

不依赖 Zotero 桌面端运行：``zot item find --has-pdf --full --json --all``
一次性导出带 PDF 的条目（实测 1500+ 条约 1 秒），从中建立 DOI → 本地
PDF 路径的映射并缓存，供下载跳过/科研通提交跳过/应助上传复用。

仅做**本地文件定位**：不上传、不修改文库。
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import time
from pathlib import Path

from .config import ZOT_CLI, ZOT_INDEX_TTL, get_cache_dir
from .logger import get_logger

_INDEX_FILENAME = "zot_index.json"


def _cache_path() -> Path:
    return get_cache_dir() / _INDEX_FILENAME


class ZotIndex:
    """DOI → 本地 PDF 路径索引。

    Public API:

    - ``build(force=False)`` — 建立/刷新索引
    - ``path_for(doi)`` — 返回本地 PDF 路径（无则 None）
    - ``has(doi)`` — 是否存在
    """

    def __init__(self, cli: str | None = None, ttl: int | None = None):
        self.cli = cli or ZOT_CLI
        self.ttl = ZOT_INDEX_TTL if ttl is None else ttl
        self.logger = get_logger(__name__)
        self._mapping: dict[str, str] | None = None
        self._built_at = 0.0

    # ------------------------------------------------------------------
    # 公开 API
    # ------------------------------------------------------------------

    def available(self) -> bool:
        """zot CLI 是否可用。"""
        return shutil.which(self.cli) is not None

    def build(self, force: bool = False) -> int:
        """建立索引并返回条目数；zot 不可用时返回 0。"""
        if not self.available():
            self.logger.debug(f"未找到 zot CLI（{self.cli}），跳过本地文库索引")
            return 0
        if not force and self._load_cache():
            return len(self._mapping or {})

        started = time.time()
        try:
            completed = subprocess.run(
                [self.cli, "item", "find", "--has-pdf", "--full", "--json", "--all"],
                capture_output=True,
                text=True,
                timeout=120,
                encoding="utf-8",
                errors="replace",
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self.logger.debug(f"zot 索引构建失败: {exc}")
            return 0
        if completed.returncode != 0:
            self.logger.debug(
                f"zot 返回非零退出码: {completed.returncode} "
                f"{(completed.stderr or '')[:120]}"
            )
            return 0

        mapping = self._parse_items(completed.stdout)
        self._mapping = mapping
        self._built_at = time.time()
        self._save_cache(mapping)
        self.logger.info(
            f"本地文库索引: {len(mapping)} 篇带 PDF（{time.time() - started:.1f}s）"
        )
        return len(mapping)

    def path_for(self, doi: str) -> Path | None:
        """返回该 DOI 对应的本地 PDF 路径（不存在则 None）。"""
        if self._mapping is None:
            self.build()
        key = (doi or "").strip().lower()
        if not key or not self._mapping:
            return None
        raw = self._mapping.get(key)
        if not raw:
            return None
        path = Path(raw)
        return path if path.exists() else None

    def has(self, doi: str) -> bool:
        """本地是否已有该 DOI 的 PDF。"""
        return self.path_for(doi) is not None

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _parse_items(self, stdout: str) -> dict[str, str]:
        try:
            payload = json.loads(stdout or "{}")
        except ValueError:
            return {}
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return {}
        mapping: dict[str, str] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            doi = str(item.get("doi") or "").strip().lower()
            if not doi:
                continue
            path = self._pick_pdf_path(item.get("attachments"))
            if path:
                mapping.setdefault(doi, path)
        return mapping

    @staticmethod
    def _pick_pdf_path(attachments: object) -> str:
        if not isinstance(attachments, list):
            return ""
        for attachment in attachments:
            if not isinstance(attachment, dict):
                continue
            content_type = str(attachment.get("content_type") or "").lower()
            path = str(attachment.get("resolved_path") or "")
            if not path or not Path(path).exists():
                continue
            if content_type == "application/pdf" or path.lower().endswith(".pdf"):
                return path
        return ""

    def _load_cache(self) -> bool:
        path = _cache_path()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(payload, dict):
            return False
        built_at = float(payload.get("built_at") or 0)
        if self.ttl and time.time() - built_at > self.ttl:
            return False
        mapping = payload.get("mapping")
        if not isinstance(mapping, dict):
            return False
        self._mapping = {str(k): str(v) for k, v in mapping.items()}
        self._built_at = built_at
        return True

    def _save_cache(self, mapping: dict[str, str]) -> None:
        with contextlib.suppress(OSError):
            path = _cache_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {"built_at": self._built_at, "mapping": mapping},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )


_shared: ZotIndex | None = None


def get_index() -> ZotIndex:
    """返回进程级共享索引（首次调用自动建索引）。"""
    global _shared
    if _shared is None:
        _shared = ZotIndex()
        _shared.build()
    return _shared
