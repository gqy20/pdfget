"""测试本地文库索引（zot CLI）与相关联动。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

import pdfget.zot_local as zot_local
from pdfget.download_plan import build_download_plan
from pdfget.zot_local import ZotIndex


def _payload(items: list[dict]) -> str:
    return json.dumps({"ok": True, "data": items}, ensure_ascii=False)


def _item(doi: str, path: str | None, *, content_type="application/pdf") -> dict:
    attachments = []
    if path:
        attachments.append(
            {
                "content_type": content_type,
                "resolved_path": path,
                "link_mode": "linked_file",
            }
        )
    return {"doi": doi, "title": "T", "attachments": attachments}


@pytest.fixture
def pdf_file(tmp_path: Path) -> Path:
    path = tmp_path / "local.pdf"
    path.write_bytes(b"%PDF-1.4 local")
    return path


class TestZotIndex:
    def test_parses_doi_to_path(self, pdf_file, monkeypatch, tmp_path):
        index = ZotIndex(ttl=3600)
        payload = _payload([_item("10.1000/ABC", str(pdf_file))])
        monkeypatch.setattr(
            "subprocess.run",
            Mock(return_value=Mock(returncode=0, stdout=payload, stderr="")),
        )
        monkeypatch.setattr(zot_local, "_cache_path", lambda: tmp_path / "index.json")

        assert index.build(force=True) == 1
        # DOI 大小写不敏感
        assert index.path_for("10.1000/abc") == pdf_file
        assert index.has("10.1000/ABC") is True

    def test_missing_file_not_indexed(self, monkeypatch, tmp_path):
        index = ZotIndex(ttl=3600)
        payload = _payload([_item("10.1000/x", str(tmp_path / "ghost.pdf"))])
        monkeypatch.setattr(
            "subprocess.run",
            Mock(return_value=Mock(returncode=0, stdout=payload, stderr="")),
        )
        monkeypatch.setattr(zot_local, "_cache_path", lambda: tmp_path / "index.json")

        assert index.build(force=True) == 0
        assert index.path_for("10.1000/x") is None

    def test_non_pdf_attachment_skipped(self, tmp_path, monkeypatch):
        index = ZotIndex(ttl=3600)
        payload = _payload(
            [_item("10.1000/x", str(tmp_path / "note.txt"), content_type="text/plain")]
        )
        monkeypatch.setattr(
            "subprocess.run",
            Mock(return_value=Mock(returncode=0, stdout=payload, stderr="")),
        )
        monkeypatch.setattr(zot_local, "_cache_path", lambda: tmp_path / "index.json")
        assert index.build(force=True) == 0

    def test_zot_missing_returns_zero(self, monkeypatch):
        index = ZotIndex(cli="definitely-not-a-cli")
        assert index.available() is False
        assert index.build(force=True) == 0
        assert index.path_for("10.1/x") is None

    def test_nonzero_exit_returns_zero(self, monkeypatch):
        index = ZotIndex(ttl=3600)
        monkeypatch.setattr(
            "subprocess.run",
            Mock(return_value=Mock(returncode=2, stdout="", stderr="boom")),
        )
        assert index.build(force=True) == 0

    def test_cache_roundtrip(self, pdf_file, monkeypatch, tmp_path):
        cache = tmp_path / "index.json"
        monkeypatch.setattr(zot_local, "_cache_path", lambda: cache)
        first = ZotIndex(ttl=3600)
        monkeypatch.setattr(
            "subprocess.run",
            Mock(
                return_value=Mock(
                    returncode=0,
                    stdout=_payload([_item("10.1000/c", str(pdf_file))]),
                    stderr="",
                )
            ),
        )
        first.build(force=True)

        calls = {"n": 0}

        def counting_run(*args, **kwargs):
            calls["n"] += 1
            return Mock(returncode=0, stdout=_payload([]), stderr="")

        monkeypatch.setattr("subprocess.run", counting_run)
        second = ZotIndex(ttl=3600)
        assert second.build() == 1  # 命中缓存，不再调用 zot
        assert calls["n"] == 0
        assert second.path_for("10.1000/c") == pdf_file


class TestLocalStrategyInPlan:
    class _Index:
        def __init__(self, known: set[str]):
            self.known = known

        def has(self, doi: str) -> bool:
            return doi.lower() in self.known

    def test_local_copy_becomes_ready_first(self):
        plan = build_download_plan(
            [{"doi": "10.1000/known"}],
            source="t",
            local_index=self._Index({"10.1000/known"}),
        )
        assert plan["ready"] == 1
        assert plan["entries"][0]["strategy"] == "local"

    def test_local_index_miss_keeps_skip(self):
        plan = build_download_plan(
            [{"doi": "10.1000/other"}],
            source="t",
            local_index=self._Index({"10.1000/known"}),
        )
        assert plan["entries"][0]["status"] == "skipped"

    def test_local_beats_pmcid(self):
        plan = build_download_plan(
            [{"doi": "10.1000/known", "pmcid": "PMC1"}],
            source="t",
            local_index=self._Index({"10.1000/known"}),
        )
        assert plan["entries"][0]["strategy"] == "local"


class TestDownloaderLocalCopy:
    def test_copies_local_pdf(self, pdf_file, tmp_path, monkeypatch):
        from pdfget.downloader import PDFDownloader

        class _Index:
            def path_for(self, doi):
                return pdf_file

        monkeypatch.setattr("pdfget.zot_local.get_index", lambda: _Index())
        downloader = PDFDownloader(str(tmp_path / "out"), Mock())
        result = downloader._via_local({"doi": "10.1000/x"})

        assert result["success"] is True
        assert result["source"] == "local"
        assert Path(result["path"]).read_bytes() == b"%PDF-1.4 local"

    def test_local_miss_is_not_applicable(self, tmp_path, monkeypatch):
        from pdfget.downloader import PDFDownloader

        class _Index:
            def path_for(self, doi):
                return None

        monkeypatch.setattr("pdfget.zot_local.get_index", lambda: _Index())
        downloader = PDFDownloader(str(tmp_path / "out"), Mock())
        result = downloader._via_local({"doi": "10.1000/x"})

        assert result["success"] is False
        assert result["not_applicable"] is True
        assert result["attempts"] == []
