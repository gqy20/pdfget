"""Supplement discovery, durable downloads and CLI/report resume regression tests."""

import hashlib
import json
from pathlib import Path
from unittest.mock import Mock
from xml.sax.saxutils import escape

import pytest
import requests

from pdfget import cli_workflows, main
from pdfget.download_plan import build_download_plan, ready_papers
from pdfget.download_service import execute_download_plan
from pdfget.downloader import PDFDownloader
from pdfget.pmc_oa_service import PMCOAService
from pdfget.pmc_supplements import PMCSupplementDownloader
from pdfget.run_report import build_run_summary, load_failed_papers, save_run_summary

BASE = "https://pmc-oa-opendata.s3.amazonaws.com"


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch, fast_sleep):
    monkeypatch.setattr("pdfget.retry.MAX_RETRIES", 1)
    monkeypatch.setattr("pdfget.downloader.ZOT_INDEX_ENABLED", False)
    monkeypatch.setattr(cli_workflows, "ZOT_INDEX_ENABLED", False)
    monkeypatch.setattr("pdfget.downloader.BROWSER_DOWNLOAD_ENABLED", False)


@pytest.fixture
def article(requests_mock, tmp_path):
    def setup(files=None, body=None, *, version=1, extra_keys=(), checksums=True):
        files = (
            files
            if files is not None
            else {"table.xlsx": b"table", "appendix.pdf": b"%PDF-appendix"}
        )
        prefix = f"PMC1.{version}"
        keys = [f"{prefix}/{prefix}.{ext}" for ext in ("xml", "json", "pdf")]
        keys += [f"{prefix}/{name}" for name in files]
        keys += list(extra_keys)
        listing = (
            "<ListBucketResult><IsTruncated>false</IsTruncated>"
            + "".join(f"<Contents><Key>{escape(key)}</Key></Contents>" for key in keys)
            + "</ListBucketResult>"
        )
        requests_mock.get(BASE, text=listing)
        metadata = {
            "media_urls": (
                [
                    f"s3://pmc-oa-opendata/{prefix}/{name}?md5={hashlib.md5(data).hexdigest()}"
                    for name, data in files.items()
                ]
                if checksums
                else []
            )
        }
        requests_mock.get(f"{BASE}/{prefix}/{prefix}.json", json=metadata)
        if body is None:
            body = "".join(
                f'<supplementary-material id="S{i}"><label>File {i}</label>'
                f'<caption><p>Data <bold>{i}</bold></p></caption><media xlink:href="{escape(name)}"/>'
                "</supplementary-material>"
                for i, name in enumerate(files, 1)
            )
        xml = f'<article xmlns:xlink="http://www.w3.org/1999/xlink"><body>{body}</body></article>'
        requests_mock.get(f"{BASE}/{prefix}/{prefix}.xml", text=xml)
        for name, data in files.items():
            requests_mock.get(f"{BASE}/{prefix}/{name}", content=data)
        service = PMCOAService(str(tmp_path), requests.Session())
        return PMCSupplementDownloader(service)

    return setup


def test_multiple_files_manifest_and_figure_filtering(article, tmp_path, requests_mock):
    body = """<fig><graphic xlink:href="figure.jpg"/></fig>
    <supplementary-material id="S1"><label>Table S1</label>
    <caption><p>Supporting <bold>data</bold></p></caption>
    <media xlink:href="table.xlsx"/><media xlink:href="appendix.pdf"/>
    <media xlink:href="table.xlsx"/></supplementary-material>"""
    downloader = article(body=body, extra_keys=["PMC1.1/figure.jpg"])
    manifest = downloader.download("PMC1")
    assert manifest["success"] and not manifest["retryable"]
    assert manifest["stats"]["success"] == 2
    assert manifest["version"] == "PMC1.1"
    assert [e["filename"] for e in manifest["entries"]] == [
        "table.xlsx",
        "appendix.pdf",
    ]
    assert manifest["entries"][0]["caption"] == "Supporting data"
    for entry in manifest["entries"]:
        assert Path(entry["path"]).is_relative_to(
            tmp_path.resolve() / "supplements" / "PMC1" / "PMC1.1"
        )
        assert hashlib.md5(Path(entry["path"]).read_bytes()).hexdigest() == entry["md5"]
    assert (
        json.loads(Path(manifest["manifest_path"]).read_text(encoding="utf-8"))
        == manifest
    )
    assert not any(r.path.endswith("figure.jpg") for r in requests_mock.request_history)


def test_retry_only_failed_file_keeps_completed_file(article, requests_mock):
    downloader = article()
    good = requests_mock.get(f"{BASE}/PMC1.1/table.xlsx", content=b"table")
    bad = requests_mock.get(f"{BASE}/PMC1.1/appendix.pdf", status_code=503)
    first = downloader.download("PMC1")
    assert first["stats"]["success"] == 1 and first["stats"]["failed"] == 1
    assert first["retryable"] and bad.call_count == 2
    assert first["entries"][1]["attempts"] == 2
    fixed = requests_mock.get(f"{BASE}/PMC1.1/appendix.pdf", content=b"%PDF-appendix")
    second = downloader.download("PMC1")
    assert second["success"] and not second["retryable"]
    assert good.call_count == 1 and fixed.call_count == 1
    assert second["entries"][1]["attempts"] == 3


@pytest.mark.parametrize("damage", ["deleted", "corrupt", "empty"])
def test_existing_files_are_verified_before_skipping(article, requests_mock, damage):
    downloader = article(files={"data.zip": b"zip-data"})
    handle = requests_mock.get(f"{BASE}/PMC1.1/data.zip", content=b"zip-data")
    manifest = downloader.download("PMC1")
    downloader.download("PMC1")
    assert handle.call_count == 1
    target = Path(manifest["entries"][0]["path"])
    if damage == "deleted":
        target.unlink()
    else:
        target.write_bytes(b"wrong" if damage == "corrupt" else b"")
    assert downloader.download("PMC1")["success"]
    assert handle.call_count == 2 and target.read_bytes() == b"zip-data"


def test_checksum_fallback_without_remote_md5(article, requests_mock):
    downloader = article(files={"data.csv": b"data"}, checksums=False)
    handle = requests_mock.get(f"{BASE}/PMC1.1/data.csv", content=b"data")
    first = downloader.download("PMC1")
    assert downloader.download("PMC1")["success"] and handle.call_count == 1
    Path(first["entries"][0]["path"]).write_bytes(b"bad!")
    assert downloader.download("PMC1")["success"] and handle.call_count == 2


@pytest.mark.parametrize("fault", ["checksum", "length", "empty", "html"])
def test_invalid_transfers_do_not_leave_final_files(
    article, requests_mock, tmp_path, fault
):
    downloader = article(files={"data.zip": b"correct"})
    kwargs = {
        "checksum": {"content": b"corrupt"},
        "length": {"content": b"correct", "headers": {"Content-Length": "100"}},
        "empty": {"content": b""},
        "html": {
            "text": "<html>denied</html>",
            "headers": {"Content-Type": "text/html"},
        },
    }[fault]
    handle = requests_mock.get(f"{BASE}/PMC1.1/data.zip", **kwargs)
    manifest = downloader.download("PMC1")
    entry = manifest["entries"][0]
    assert entry["status"] == "failed" and entry["retryable"]
    assert not Path(entry["path"]).exists()
    assert not list(tmp_path.rglob("*.part"))
    assert handle.call_count == (1 if fault == "html" else 2)


def test_stream_interruption_is_retried_from_start(article, monkeypatch, tmp_path):
    downloader = article(files={"data.zip": b"correct"})
    original_get = downloader.session.get
    interrupted = Mock()
    interrupted.__enter__ = Mock(return_value=interrupted)
    interrupted.__exit__ = Mock(return_value=False)
    interrupted.headers = {}

    def chunks(**kwargs):
        yield b"partial"
        raise requests.exceptions.ChunkedEncodingError("lost connection")

    interrupted.iter_content = chunks
    calls = []

    def get(url, **kwargs):
        if url.endswith("data.zip"):
            calls.append(url)
            if len(calls) == 1:
                return interrupted
        return original_get(url, **kwargs)

    monkeypatch.setattr(downloader.session, "get", get)
    manifest = downloader.download("PMC1")
    assert manifest["success"] and manifest["entries"][0]["attempts"] == 2
    assert Path(manifest["entries"][0]["path"]).read_bytes() == b"correct"
    assert not list(tmp_path.rglob("*.part"))


def test_external_and_unavailable_are_explicit_and_never_requested(
    article, requests_mock
):
    body = """<supplementary-material><ext-link xlink:href="https://data.example.org/files.zip"/>
    <media xlink:href="missing.zip"/></supplementary-material>"""
    downloader = article(files={}, body=body)
    manifest = downloader.download("PMC1")
    assert [e["status"] for e in manifest["entries"]] == ["external", "unavailable"]
    assert not manifest["success"] and not manifest["retryable"]
    assert len(requests_mock.request_history) == 3


def test_no_supplementary_elements_is_successful_empty_manifest(article):
    manifest = article(files={}, body="<p>No supplements</p>").download("PMC1")
    assert manifest["success"] and manifest["stats"]["total"] == 0


def test_empty_oa_listing_is_unavailable(article, requests_mock):
    downloader = article()
    requests_mock.get(
        BASE,
        text="<ListBucketResult><IsTruncated>false</IsTruncated></ListBucketResult>",
    )
    manifest = downloader.download("PMC1")
    assert manifest["discovery_status"] == "unavailable" and not manifest["retryable"]


@pytest.mark.parametrize("endpoint", ["listing", "metadata", "xml"])
def test_discovery_failures_are_persisted_and_retryable(
    article, requests_mock, endpoint
):
    downloader = article()
    url = {
        "listing": BASE,
        "metadata": f"{BASE}/PMC1.1/PMC1.1.json",
        "xml": f"{BASE}/PMC1.1/PMC1.1.xml",
    }[endpoint]
    requests_mock.get(url, exc=requests.Timeout("temporarily unavailable"))
    manifest = downloader.download("PMC1")
    assert manifest["discovery_status"] == "failed" and manifest["retryable"]
    assert "temporarily unavailable" in manifest["error"]
    assert Path(manifest["manifest_path"]).exists()


def test_missing_file_404_is_failed_without_automatic_retry(article, requests_mock):
    downloader = article(files={"data.zip": b"data"})
    handle = requests_mock.get(f"{BASE}/PMC1.1/data.zip", status_code=404)
    manifest = downloader.download("PMC1")
    assert not manifest["success"] and not manifest["retryable"]
    assert manifest["entries"][0]["status"] == "failed" and handle.call_count == 1


@pytest.mark.parametrize(
    "listing",
    [
        "<html>Temporarily unavailable</html>",
        "<ListBucketResult><IsTruncated>true</IsTruncated></ListBucketResult>",
    ],
)
def test_invalid_listing_is_not_reported_as_no_attachments(
    article, requests_mock, listing
):
    downloader = article()
    requests_mock.get(BASE, text=listing)
    manifest = downloader.download("PMC1")
    assert manifest["discovery_status"] == "failed" and manifest["retryable"]


def test_namespaced_xml_and_colliding_basenames(article, requests_mock):
    files = {"a/data.zip": b"first", "b/data.zip": b"second"}
    downloader = article(files=files)
    requests_mock.get(
        f"{BASE}/PMC1.1/PMC1.1.xml",
        text="""<article xmlns="urn:jats" xmlns:xlink="http://www.w3.org/1999/xlink">
        <supplementary-material><media xlink:href="a/data.zip"/>
        <media xlink:href="b/data.zip"/></supplementary-material></article>""",
    )
    manifest = downloader.download("PMC1")
    assert manifest["success"] and manifest["stats"]["success"] == 2
    assert len({entry["path"] for entry in manifest["entries"]}) == 2
    assert {Path(entry["path"]).read_bytes() for entry in manifest["entries"]} == {
        b"first",
        b"second",
    }


def test_path_traversal_reference_does_not_escape_or_fetch(
    article, requests_mock, tmp_path
):
    downloader = article(
        files={}, body="""<supplementary-material xlink:href="../escape.zip"/>"""
    )
    manifest = downloader.download("PMC1")
    assert manifest["entries"][0]["status"] == "unavailable"
    assert len(requests_mock.request_history) == 3
    assert not (tmp_path / "escape.zip").exists()


def test_interrupt_preserves_verified_files_without_remote_md5(
    article, requests_mock, monkeypatch
):
    downloader = article(checksums=False)
    requests_mock.get(f"{BASE}/PMC1.1/appendix.pdf", status_code=503)
    first = downloader.download("PMC1")
    good = requests_mock.get(f"{BASE}/PMC1.1/table.xlsx", content=b"table")

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(downloader, "_transfer", interrupt)
    with pytest.raises(KeyboardInterrupt):
        downloader.download("PMC1")
    persisted = json.loads(Path(first["manifest_path"]).read_text(encoding="utf-8"))
    assert persisted["entries"][0]["status"] == "success"
    assert persisted["entries"][0]["sha256"]
    assert good.call_count == 0


def test_supplement_pdf_cannot_be_mistaken_for_article_pdf():
    keys = [
        "PMC1.1/a-supplement.pdf",
        "PMC1.1/PMC1.1.pdf",
        "PMC1.2/only-supplement.pdf",
    ]
    assert PMCOAService._select_pdf_key(keys) == "PMC1.1/PMC1.1.pdf"
    assert PMCOAService._select_pdf_key([keys[-1]]) is None


def test_version_pinning_and_namespaced_inline_supplements(article):
    body = """<inline-supplementary-material xlink:href="data.zip"/>"""
    downloader = article(
        files={"data.zip": b"current"},
        version=10,
        body=body,
        extra_keys=["PMC1.2/PMC1.2.pdf", "PMC1.2/old.zip"],
    )
    manifest = downloader.download("PMC1")
    assert manifest["version"] == "PMC1.10"
    assert [e["key"] for e in manifest["entries"]] == ["PMC1.10/data.zip"]


def test_pdf_success_with_failed_supplement_can_resume(
    article, requests_mock, tmp_path
):
    article(files={"data.zip": b"data"})
    requests_mock.get(f"{BASE}/PMC1.1/data.zip", status_code=503)
    downloader = PDFDownloader(str(tmp_path), requests.Session())
    downloader.store.path_for({"pmcid": "PMC1"}).write_bytes(b"%PDF-main")
    downloader._download_pdf = Mock(
        side_effect=AssertionError("cached PDF must not be downloaded")
    )
    result = downloader.download_paper({"pmcid": "PMC1", "with_supplements": True})
    assert result["success"] and not result["supplements"]["success"]
    summary = build_run_summary([result], source="test", output_dir=str(tmp_path))
    assert summary["failed"] == 1 and summary["results"][0]["retryable"]
    assert summary["results"][0]["stage"] == "download_supplements"
    assert summary["stats"]["supplements"]["failed"] == 1
    report = save_run_summary(str(tmp_path), summary)
    papers = load_failed_papers(report)
    assert papers[0]["with_supplements"]
    requests_mock.get(f"{BASE}/PMC1.1/data.zip", content=b"data")
    assert downloader.download_paper(papers[0])["supplements"]["success"]
    assert cli_workflows.emit_failed_dois(Mock(), [result], str(tmp_path)) is None


def test_attachments_still_download_if_pdf_fails(article, tmp_path):
    article(files={"data.zip": b"data"})
    downloader = PDFDownloader(str(tmp_path), requests.Session())
    downloader._download_pdf = Mock(
        return_value={"success": False, "stage": "download_pdf", "error": "404"}
    )
    result = downloader.download_paper({"pmcid": "PMC1", "with_supplements": True})
    assert not result["success"] and result["supplements"]["success"]


def test_pmc_supplements_only_does_not_request_article_pdf(
    article, requests_mock, tmp_path
):
    article(files={"data.zip": b"data"})
    downloader = PDFDownloader(str(tmp_path), requests.Session())
    result = downloader.download_paper({"pmcid": "PMC1", "supplements_only": True})
    assert (
        result["success"]
        and result["pdf_requested"] is False
        and not result.get("path")
    )
    assert not any(r.path.endswith("PMC1.1.pdf") for r in requests_mock.request_history)


def test_python_plan_execution_can_opt_in(tmp_path):
    plan = build_download_plan([{"pmcid": "PMC1"}])
    manager = Mock()
    manager.download_batch.return_value = []
    execute_download_plan(
        plan,
        fetcher=Mock(),
        download_manager_cls=Mock(return_value=manager),
        with_supplements=True,
    )
    assert manager.download_batch.call_args.args[0][0]["with_supplements"]
    assert "with_supplements" not in ready_papers(plan)[0]


def test_cli_download_then_report_resume_preserves_opt_in(
    article, requests_mock, tmp_path, monkeypatch, capsys
):
    article()
    good = requests_mock.get(f"{BASE}/PMC1.1/table.xlsx", content=b"table")
    requests_mock.get(f"{BASE}/PMC1.1/appendix.pdf", status_code=503)
    (tmp_path / "PMC1.pdf").write_bytes(b"%PDF-main")
    monkeypatch.setattr(
        "sys.argv",
        [
            "pdfget",
            "-m",
            "PMC1",
            "--with-supplements",
            "--format",
            "json",
            "-o",
            str(tmp_path),
            "--delay",
            "0",
            "-t",
            "1",
        ],
    )
    main.main()
    payload = json.loads(capsys.readouterr().out)
    assert payload["results"][0]["success"]
    report = tmp_path / "run_summary.json"
    assert json.loads(report.read_text())["failed"] == 1
    plan = json.loads((tmp_path / "download_plan.json").read_text())
    assert plan["entries"][0]["paper"]["with_supplements"]
    fixed = requests_mock.get(f"{BASE}/PMC1.1/appendix.pdf", content=b"%PDF-appendix")
    monkeypatch.setattr(
        "sys.argv",
        ["pdfget", "--resume", str(report), "--format", "json", "-o", str(tmp_path)],
    )
    main.main()
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["results"][0]["supplements"]["success"]
    assert json.loads(report.read_text())["failed"] == 0
    assert good.call_count == 1 and fixed.call_count == 1
