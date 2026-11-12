"""CNKI state-machine tests; no institutional credentials or network needed."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from pdfget.cnki import article_key, is_cnki_url
from pdfget.cnki_browser import CNKIError, attachment_candidates, page_error
from pdfget.cnki_download import CNKIDownloader, validate_cnki_file
from pdfget.download_plan import build_download_plan
from pdfget.downloader import PDFDownloader
from pdfget.input_parser import build_papers_from_identifiers
from pdfget.input_planner import build_download_plan_from_unified_input
from pdfget.main import build_parser
from pdfget.manager import UnifiedDownloadManager
from pdfget.run_report import build_run_summary, load_failed_papers, save_run_summary

URL = "https://link.cnki.net/urlid/11.3495.R.20250226.1720.003"
PDF = b"%PDF-1.7\nTest file\n%%EOF\n"


def detail(count=4):
    return {
        "dbcode": "CJFQ",
        "dbname": "CJFDLAST2025",
        "filename": "ZSFX202508016",
        "title": "测试文献",
        "doi": "10.1000/cnki",
        "url": URL,
        "body_formats": ["pdf", "caj"],
        "attachment_error": "",
        "attachments": [
            {
                "id": f"attachment:CAPJZQFUJIAN:F{i}",
                "filename": "重复名.pdf",
                "url": f"https://bar.cnki.net/bar/download/order?id={i}",
            }
            for i in range(count)
        ],
    }


class Browser:
    def __init__(self, actions=None, metadata=None):
        self.actions = actions or {}
        self.metadata = metadata or detail()
        self.calls = []
        self.refreshes = []
        self.closed = False

    def discover(self, url, *, refresh=False):
        self.refreshes.append(refresh)
        if isinstance(self.metadata, Exception):
            raise self.metadata
        if callable(self.metadata):
            return self.metadata(self.on_state)
        return copy.deepcopy(self.metadata)

    def transfer(self, key, path, on_wait):
        self.calls.append(key)
        actions = self.actions.get(key, [])
        action = actions.pop(0) if actions else PDF
        if callable(action):
            action = action(on_wait)
        if isinstance(action, Exception):
            raise action
        path.write_bytes(action)
        return {"filename": "浏览器自动重命名 (1).pdf"}

    def close(self):
        self.closed = True


def run(tmp_path, browser=None, **options):
    return CNKIDownloader(tmp_path, browser or Browser()).download(
        {"cnki_url": URL, **options}
    )


def test_input_and_plan_accept_cnki_without_doi_and_dedupe_native_url():
    url = (
        "https://kns.cnki.net/kcms/detail/detail.aspx?dbcode=CJFQ&filename=ABC&dbname=X"
    )
    other = "https://kns.cnki.net/kcms/detail/detail.aspx?filename=ABC&language=CHS&dbcode=CJFQ"
    plan = build_download_plan_from_unified_input(url + ",PMC123456," + other)
    assert plan["ready"] == 2
    assert plan["entries"][0]["strategy"] == "cnki"
    assert plan["entries"][0]["paper"]["doi"] == ""
    assert plan["entries"][2]["skip_reason"] == "duplicate"
    assert article_key(url) == article_key(other)
    assert not is_cnki_url("https://cnki.net.evil.example/kcms/detail/x")
    assert not is_cnki_url("https://bar.cnki.net/bar/download/order?id=secret")


def test_cli_options():
    args = build_parser().parse_args(
        ["-m", URL, "--cnki-format", "caj", "--supplements-only"]
    )
    assert args.cnki_format == "caj" and args.supplements_only


def test_dispatch_does_not_fall_through_to_pmc_or_http(monkeypatch, tmp_path):
    download = Mock(return_value={"source": "cnki", "success": True})
    monkeypatch.setattr(CNKIDownloader, "download", download)
    result = PDFDownloader(str(tmp_path), Mock()).download_paper({"cnki_url": URL})
    assert result["source"] == "cnki"
    download.assert_called_once()


def test_complete_body_and_four_attachments_with_duplicate_names(tmp_path):
    browser = Browser()
    result = run(tmp_path, browser, with_supplements=True)
    assert result["success"] and result["pdf_success"]
    manifest = result["supplements"]
    assert manifest["stats"]["success"] == 4
    assert len({e["path"] for e in manifest["entries"]}) == 4
    assert len(browser.calls) == 5
    assert all(Path(e["path"]).read_bytes() == PDF for e in manifest["entries"])
    assert browser.closed
    saved_state = json.loads(
        Path(result["cnki_manifest_path"]).read_text(encoding="utf-8")
    )
    assert saved_state["success"] and not saved_state["retryable"]
    persisted = Path(result["cnki_manifest_path"]).read_text(encoding="utf-8")
    assert "order?id=" not in persisted


def test_supplements_only_never_requests_body(tmp_path):
    browser = Browser()
    result = run(tmp_path, browser, supplements_only=True)
    assert result["success"] and not result["pdf_requested"]
    assert not result["path"] and not result["pdf_success"]
    assert all(key.startswith("attachment:") for key in browser.calls)


def test_resume_only_failed_missing_or_corrupt_files(tmp_path):
    failed_id = "attachment:CAPJZQFUJIAN:F1"
    first = run(
        tmp_path,
        Browser({failed_id: [CNKIError("failed", "network timeout")]}),
        with_supplements=True,
    )
    assert first["success"] and not first["supplements"]["success"]
    assert first["supplements"]["stats"]["success"] == 3
    entries = first["supplements"]["entries"]
    Path(entries[0]["path"]).write_bytes(PDF.replace(b"Test", b"Fake"))
    Path(entries[2]["path"]).unlink()
    second_browser = Browser()
    second = run(tmp_path, second_browser, with_supplements=True)
    assert second["supplements"]["success"]
    assert set(second_browser.calls) == {e["id"] for e in entries[:3]}
    assert "body:pdf" not in second_browser.calls
    assert second["supplements"]["entries"][1]["attempts"] == 2


def test_resume_across_different_locators_uses_native_identity(tmp_path):
    first = run(tmp_path, with_supplements=True)
    browser = Browser()
    second = CNKIDownloader(tmp_path, browser).download(
        {
            "cnki_url": "https://kns.cnki.net/kcms2/article/abstract?v=another-locator",
            "with_supplements": True,
        }
    )
    assert first["cnki_manifest_path"] == second["cnki_manifest_path"]
    assert browser.calls == []


def test_html_expired_refreshes_once_before_retry(tmp_path):
    browser = Browser(
        {"body:pdf": ["<!DOCTYPE html><html>下载链接已失效</html>".encode(), PDF]}
    )
    result = run(tmp_path, browser)
    assert result["success"]
    assert browser.refreshes == [False, True]
    assert browser.calls == ["body:pdf", "body:pdf"]
    assert not list(tmp_path.rglob("*.part"))


def test_repeated_expiry_is_bounded_and_resumable(tmp_path):
    browser = Browser({"body:pdf": [CNKIError("link_expired", "expired")] * 2})
    result = run(tmp_path, browser)
    assert not result["success"] and result["cnki_retryable"]
    assert len(browser.calls) == 2
    assert not result["path"]


def test_refresh_cannot_switch_to_another_article(tmp_path):
    browser = Browser()

    def expire(on_wait):
        browser.metadata["filename"] = "DIFFERENT"
        return CNKIError("link_expired", "expired")

    browser.actions = {"body:pdf": [expire]}
    result = run(tmp_path, browser)
    assert not result["success"] and not result["cnki_retryable"]
    manifest = json.loads(
        Path(result["cnki_manifest_path"]).read_text(encoding="utf-8")
    )
    assert manifest["body"]["status"] == "identity_mismatch"
    assert len(browser.calls) == 1


def test_permission_wait_checkpoints_and_stops_later_files_then_resumes(tmp_path):
    states = []

    def wait(on_wait):
        on_wait("waiting_permission")
        paths = [
            p
            for p in (tmp_path / "cnki").rglob("manifest.json")
            if json.loads(p.read_text(encoding="utf-8")).get("native_id")
        ]
        states.append(
            json.loads(paths[0].read_text(encoding="utf-8"))["entries"][1]["status"]
        )
        return CNKIError("waiting_permission", "等待允许下载多个文件")

    key = "attachment:CAPJZQFUJIAN:F1"
    browser = Browser({key: [wait]})
    result = run(tmp_path, browser, with_supplements=True)
    assert states == ["waiting_permission"]
    assert result["cnki_status"] == "waiting_permission"
    assert browser.calls == ["body:pdf", "attachment:CAPJZQFUJIAN:F0", key]
    summary = build_run_summary([result], source="cnki", output_dir=str(tmp_path))
    saved = save_run_summary(str(tmp_path), summary)
    papers = load_failed_papers(saved)
    assert len(papers) == 1 and papers[0]["cnki_url"] == URL
    assert papers[0]["with_supplements"]
    later = Browser()
    resumed = CNKIDownloader(tmp_path, later).download(dict(papers[0]))
    assert resumed["supplements"]["success"]
    assert later.calls == [
        key,
        "attachment:CAPJZQFUJIAN:F2",
        "attachment:CAPJZQFUJIAN:F3",
    ]


def test_wait_then_success_in_same_call_clears_error(tmp_path):
    def allow(on_wait):
        on_wait("waiting_permission")
        return PDF

    result = run(tmp_path, Browser({"body:pdf": [allow]}))
    assert result["success"] and not result["error"]


def test_discovery_manual_wait_can_complete_in_same_call(tmp_path):
    def authorize(on_state):
        on_state("needs_login")
        return detail()

    result = run(tmp_path, Browser(metadata=authorize))
    assert result["success"] and not result["error"]


def test_pdf_success_false_when_discovery_fails_on_resume(tmp_path):
    run(tmp_path)
    result = run(tmp_path, Browser(metadata=CNKIError("needs_login", "请登录")))
    assert not result["pdf_success"]


def test_body_failure_does_not_prevent_attachments(tmp_path):
    browser = Browser({"body:pdf": [CNKIError("access_denied", "无权限", False)]})
    result = run(tmp_path, browser, with_supplements=True)
    assert not result["success"] and result["supplements"]["success"]
    assert not result["cnki_retryable"]


def test_failed_full_attachment_discovery_is_not_empty_success(tmp_path):
    metadata = detail()
    metadata.update(attachment_error="清单未加载", attachments=[])
    result = run(tmp_path, Browser(metadata=metadata), with_supplements=True)
    assert result["success"] and not result["supplements"]["success"]
    assert result["cnki_retryable"]


def test_no_attachments_is_valid_only_after_successful_discovery(tmp_path):
    result = run(tmp_path, Browser(metadata=detail(0)), supplements_only=True)
    assert result["success"] and result["supplements"]["stats"]["total"] == 0


def test_discovery_failure_does_not_reuse_unverified_previous_success(tmp_path):
    run(tmp_path)
    result = run(tmp_path, Browser(metadata=CNKIError("needs_login", "请登录")))
    assert not result["success"] and result["cnki_status"] == "needs_login"
    assert not result["path"]


def test_caj_keeps_its_format_and_can_resume(tmp_path):
    caj = b"CAJ\x00" + bytes(128)
    result = run(tmp_path, Browser({"body:caj": [caj]}), cnki_format="caj")
    assert result["success"] and not result["pdf_success"]
    assert Path(result["path"]).suffix == ".caj"
    assert result["body_format"] == "caj"
    browser = Browser()
    assert run(tmp_path, browser, cnki_format="caj")["success"]
    assert browser.calls == []


@pytest.mark.parametrize(
    "data,filename",
    [
        (b"%PDF-truncated", "paper.pdf"),
        ("<html>中国知网-登录</html>".encode(), "paper.pdf"),
        (PDF, "paper.caj"),
        (b"", "file.zip"),
    ],
)
def test_invalid_files_never_become_success(tmp_path, data, filename):
    path = tmp_path / "bad.part"
    path.write_bytes(data)
    with pytest.raises(CNKIError):
        validate_cnki_file(path, filename)


def test_attachment_parser_keeps_all_native_ids_and_rejects_unsafe_links():
    items = [
        {
            "metadata": [
                {"name": "FN", "value": f"F{i}"},
                {"name": "TI", "value": "same.pdf"},
            ],
            "relations": [{"url": f"https://bar.cnki.net/bar/download/order?id={i}"}],
        }
        for i in range(4)
    ]
    assert len(attachment_candidates(items)) == 4
    items[0]["relations"][0]["url"] = "https://evil.example/file.pdf"
    with pytest.raises(CNKIError):
        attachment_candidates(items)


def test_error_pages_are_distinguished():
    assert page_error("下载链接已失效").status == "link_expired"
    assert page_error("中国知网-登录").status == "needs_login"
    assert page_error("拖动拼图完成安全验证").status == "needs_verification"
    assert not page_error("无下载权限").retryable


def test_manager_pauses_only_cnki_and_preserves_other_sources(tmp_path, monkeypatch):
    context = Mock(output_dir=tmp_path)
    manager = UnifiedDownloadManager(
        context, max_workers=2, base_delay=0, random_delay_range=0
    )
    calls = []

    def task(paper, timeout=30):
        calls.append(paper["identifier_type"])
        if paper.get("cnki_url"):
            return {
                "source": "cnki",
                "success": False,
                "cnki_url": paper["cnki_url"],
                "cnki_status": "waiting_permission",
                "cnki_retryable": True,
            }
        return {"source": "pmc", "success": True}

    monkeypatch.setattr(manager, "_download_single_task", task)
    papers = build_papers_from_identifiers([URL, "PMC123456", URL + "?language=ENG"])
    result = manager.download_batch(papers)
    assert calls == ["cnki", "pmcid"]
    assert result[1]["success"]
    assert result[2]["cnki_status"] == "waiting_permission"


def test_plan_skips_oa_resolution_for_explicit_cnki_route():
    resolver = Mock()
    resolver.resolve_pmids.return_value = {}
    resolver.resolve_dois.return_value = {}
    oa = Mock()
    plan = build_download_plan(
        [{"cnki_url": URL, "doi": "10.1000/cnki"}],
        resolver=resolver,
        oa_resolver=oa,
        with_supplements=True,
    )
    assert plan["ready"] == 1 and plan["entries"][0]["strategy"] == "cnki"
    resolver.resolve_dois.assert_called_once_with([])
    oa.resolve_oa_pdfs.assert_not_called()
