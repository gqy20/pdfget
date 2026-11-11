"""DOI-only planning, publisher discovery, shared storage and resume contracts."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from pdfget import cli_workflows, main
from pdfget.browser_fetch import BrowserFetcher
from pdfget.download_plan import build_download_plan
from pdfget.download_service import execute_download_plan
from pdfget.downloader import PDFDownloader
from pdfget.publisher_supplements import PublisherSupplementDownloader
from pdfget.run_report import build_run_summary, load_failed_papers, save_run_summary

DOI = "10.1234/example"
LANDING = "https://publisher.example/article/example"


@pytest.fixture(autouse=True)
def setup(monkeypatch, fast_sleep):
    monkeypatch.setattr("pdfget.retry.MAX_RETRIES", 1)
    monkeypatch.setattr("pdfget.publisher_supplements.BROWSER_DOWNLOAD_ENABLED", False)
    monkeypatch.setattr("pdfget.downloader.ZOT_INDEX_ENABLED", False)
    monkeypatch.setattr(cli_workflows, "ZOT_INDEX_ENABLED", False)


@pytest.fixture
def publisher(requests_mock, tmp_path):
    def setup(html=None, landing=LANDING):
        requests_mock.get(
            "https://api.crossref.org/works/10.1234%2Fexample", status_code=404
        )
        requests_mock.get(
            f"https://doi.org/{DOI}", status_code=302, headers={"Location": landing}
        )
        requests_mock.get(
            landing,
            text=(
                html
                if html is not None
                else """<html>
        <meta name="citation_doi" content="10.1234/example">
        <a href="/main.pdf">Download PDF</a><img src="/figure.png">
        <section id="supplementary-material"><h2>Supporting Information</h2>
        <a href="/table.xlsx">Table S1</a><a href="/appendix.pdf">Appendix</a>
        </section><h2>References</h2><a href="/reference.pdf">Other paper</a></html>"""
            ),
        )
        requests_mock.get("https://publisher.example/table.xlsx", content=b"table")
        requests_mock.get(
            "https://publisher.example/appendix.pdf", content=b"%PDF-appendix"
        )
        return PublisherSupplementDownloader(tmp_path, requests.Session())

    return setup


def test_multiple_official_files_and_referer(publisher, requests_mock):
    manifest = publisher().download(DOI)
    assert manifest["success"] and manifest["schema"] == "supplement_manifest.v1"
    assert manifest["doi"] == DOI and manifest["landing_url"] == LANDING
    assert {e["filename"] for e in manifest["entries"]} == {
        "table.xlsx",
        "appendix.pdf",
    }
    for request in requests_mock.request_history:
        if request.path in {"/table.xlsx", "/appendix.pdf"}:
            assert request.headers["Referer"] == LANDING
    assert not any(
        r.path in {"/main.pdf", "/reference.pdf", "/figure.png"}
        for r in requests_mock.request_history
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://static-content.springer-cdn.com/esm/art/10.1234/example/MediaObjects/123_MOESM1_ESM.pdf",
        "https://ars.els-cdn.com/content/image/1-s2.0-S12345678-mmc1.xlsx",
        "https://acs.example/doi/suppl/10.1234/example/suppl_file/file.pdf",
        "https://wiley.example/action/downloadSupplement?doi=10.1234%2Fexample&file=data.zip",
    ],
)
def test_publisher_file_patterns_and_sections(publisher, requests_mock, url):
    html = f'<html><section class="supporting-information"><a href="{url.replace("&", "&amp;")}">Data</a></section></html>'
    downloader = publisher(html)
    requests_mock.get(url, content=b"data")
    manifest = downloader.download(DOI)
    assert manifest["success"] and manifest["stats"]["success"] == 1


@pytest.mark.parametrize(
    "html",
    [
        '<meta name="citation_supplementary_material" content="/data.zip">',
        '<h2>Supplementary information</h2><a href="/data.zip">Download</a><h2>References</h2><a href="/bad.pdf">Citation</a>',
        '<script type="application/ld+json">{"@type":"ScholarlyArticle","associatedMedia":{"name":"Supporting data","contentUrl":"/data.zip"}}</script>',
        '<article><supplementary-material id="S1" xmlns:xlink="http://www.w3.org/1999/xlink"><media xlink:href="/data.zip"/></supplementary-material></article>',
    ],
)
def test_metadata_headings_jsonld_and_jats(publisher, requests_mock, html):
    downloader = publisher(html)
    requests_mock.get("https://publisher.example/data.zip", content=b"data")
    manifest = downloader.download(DOI)
    assert manifest["success"] and manifest["stats"]["success"] == 1


def test_same_publisher_supplementary_page_is_followed(publisher, requests_mock):
    downloader = publisher('<a href="/supplementary">Supporting Information</a>')
    requests_mock.get(
        "https://publisher.example/supplementary",
        text='<a href="/data.zip">Supplementary data</a>',
    )
    requests_mock.get("https://publisher.example/data.zip", content=b"data")
    manifest = downloader.download(DOI)
    assert manifest["success"] and manifest["stats"]["total"] == 1
    assert manifest["entries"][0]["filename"] == "data.zip"


def test_external_repository_links_are_recorded_without_crawling(
    publisher, requests_mock
):
    downloader = publisher(
        '<section id="supplements"><a href="https://zenodo.org/records/123">Supporting data</a></section>'
    )
    manifest = downloader.download(DOI)
    assert manifest["entries"][0]["status"] == "external"
    assert len(requests_mock.request_history) == 2


@pytest.mark.parametrize(
    "html,status,success",
    [
        ("<html><h1>Article</h1></html>", "unrecognized", False),
        ("<html>No supplementary material is available.</html>", "success", True),
        ("<html><div>Just a moment</div></html>", "needs_login", False),
    ],
)
def test_absence_unknown_and_login_are_distinguished(publisher, html, status, success):
    manifest = publisher(html).download(DOI)
    assert manifest["discovery_status"] == status and manifest["success"] is success
    assert manifest["retryable"] == (status == "needs_login")


def test_http_403_is_login_failure_with_resume_record(
    publisher, requests_mock, tmp_path
):
    downloader = publisher()
    requests_mock.get(LANDING, status_code=403)
    manifest = downloader.download(DOI)
    assert manifest["discovery_status"] == "needs_login" and manifest["retryable"]
    result = {
        "doi": DOI,
        "success": False,
        "pdf_requested": False,
        "supplements": manifest,
    }
    report = save_run_summary(
        str(tmp_path),
        build_run_summary([result], source="test", output_dir=str(tmp_path)),
    )
    paper = load_failed_papers(report)[0]
    assert (
        paper["doi"] == DOI and paper["supplements_only"] and paper["is_downloadable"]
    )


def test_wrong_article_doi_fails_instead_of_downloading(publisher, requests_mock):
    manifest = publisher(
        '<meta name="citation_doi" content="10.1234/wrong"><a href="/wrong.zip">Supplementary material</a>'
    ).download(DOI)
    assert not manifest["success"] and "does not match" in manifest["error"]
    assert len(requests_mock.request_history) == 2


def test_doi_only_plan_can_run_without_pdf_and_avoids_oa_lookup():
    resolver = Mock()
    resolver.resolve_dois.return_value = {}
    resolver.resolve_pmids.return_value = {}
    oa = Mock()
    plan = build_download_plan(
        [{"doi": DOI}], resolver=resolver, oa_resolver=oa, supplements_only=True
    )
    assert plan["ready"] == 1 and plan["entries"][0]["strategy"] == "supplements"
    assert plan["entries"][0]["paper"]["supplements_only"]
    resolver.resolve_dois.assert_called_once_with([DOI])
    oa.resolve_oa_pdfs.assert_not_called()


def test_pmc_lookup_still_runs_when_pdf_link_already_known():
    resolver = Mock()
    resolver.resolve_dois.return_value = {DOI: "PMC1"}
    resolver.resolve_pmids.return_value = {}
    plan = build_download_plan(
        [{"doi": DOI, "pdf_url": "https://publisher.example/main.pdf"}],
        resolver=resolver,
        with_supplements=True,
    )
    assert plan["entries"][0]["paper"]["pmcid"] == "PMC1"


def test_doi_with_supplements_stays_ready_when_pdf_resolution_fails():
    plan = build_download_plan([{"doi": DOI}], with_supplements=True)
    assert plan["ready"] == 1
    assert plan["entries"][0]["paper"]["is_downloadable"]


def test_only_mode_never_downloads_pdf_and_retries_failed_file(
    publisher, requests_mock, tmp_path
):
    publisher()
    good = requests_mock.get("https://publisher.example/table.xlsx", content=b"table")
    requests_mock.get("https://publisher.example/appendix.pdf", status_code=503)
    downloader = PDFDownloader(str(tmp_path), requests.Session())
    downloader._download_pdf = Mock(
        side_effect=AssertionError("PDF must not be requested")
    )
    result = downloader.download_paper({"doi": DOI, "supplements_only": True})
    assert not result["success"] and result["pdf_requested"] is False
    summary = build_run_summary([result], source="test", output_dir=str(tmp_path))
    assert summary["failed"] == 1 and summary["results"][0]["retryable"]
    report = save_run_summary(str(tmp_path), summary)
    paper = load_failed_papers(report)[0]
    fixed = requests_mock.get(
        "https://publisher.example/appendix.pdf", content=b"%PDF-appendix"
    )
    result = downloader.download_paper(paper)
    assert result["success"] and not result["pdf_success"] and not result.get("path")
    assert good.call_count == 1 and fixed.call_count == 1
    assert cli_workflows.emit_failed_dois(Mock(), [result], str(tmp_path)) is None


def test_shared_sha256_detects_corrupted_download(publisher, requests_mock):
    downloader = publisher()
    handle = requests_mock.get("https://publisher.example/table.xlsx", content=b"table")
    first = downloader.download(DOI)
    assert downloader.download(DOI)["success"] and handle.call_count == 1
    Path(first["entries"][0]["path"]).write_bytes(b"wrong")
    assert downloader.download(DOI)["success"] and handle.call_count == 2


def test_signed_url_rotation_retains_file_identity(publisher, requests_mock):
    downloader = publisher('<a href="/data.zip?token=one">Supplementary data</a>')
    first_handle = requests_mock.get(
        "https://publisher.example/data.zip?token=one", content=b"data"
    )
    first = downloader.download(DOI)
    requests_mock.get(
        LANDING, text='<a href="/data.zip?token=two">Supplementary data</a>'
    )
    second = downloader.download(DOI)
    assert second["success"] and first_handle.call_count == 1
    assert first["entries"][0]["path"] == second["entries"][0]["path"]
    assert second["entries"][0]["source_url"].endswith("token=two")


def test_browser_rendering_and_restricted_attachment_transport(
    publisher, requests_mock
):
    downloader = publisher("<html>Just a moment</html>")
    response = Mock()
    response.status = 200
    response.headers = {"content-length": "4", "content-type": "application/zip"}
    response.body.return_value = b"data"
    from pdfget.browser_fetch import _BrowserResource

    downloader.browser = Mock()
    downloader.browser.read_page.return_value = {
        "url": LANDING,
        "html": '<a href="/data.zip">Supplementary data</a>',
    }
    downloader.browser.read_resource.return_value = _BrowserResource(response)
    requests_mock.get("https://publisher.example/data.zip", status_code=403)
    manifest = downloader.download(DOI)
    assert manifest["success"]
    downloader.browser.read_resource.assert_called_once_with(
        "https://publisher.example/data.zip", LANDING
    )
    response.dispose.assert_called_once()


def test_browser_page_reuses_context_and_closes_tab(monkeypatch):
    fetcher = BrowserFetcher()
    page = Mock()
    page.url = LANDING
    page.content.return_value = "<html>Article</html>"
    context = Mock()
    context.new_page.return_value = page
    monkeypatch.setattr("pdfget.browser_fetch._load_sync_playwright", lambda: Mock())
    monkeypatch.setattr(fetcher, "_ensure_context", lambda factory: context)
    monkeypatch.setattr(fetcher, "_wait_for_challenge", lambda p: True)
    assert fetcher.read_page(LANDING)["url"] == LANDING
    page.close.assert_called_once()


def test_execute_existing_skipped_plan_with_only_option():
    plan = build_download_plan([{"doi": DOI}])
    assert plan["skipped"] == 1
    manager = Mock()
    manager.download_batch.return_value = []
    execute_download_plan(
        plan,
        fetcher=Mock(),
        supplements_only=True,
        download_manager_cls=Mock(return_value=manager),
    )
    assert manager.download_batch.call_args.args[0][0]["supplements_only"]


def test_cli_doi_only_and_report_resume(
    publisher, requests_mock, monkeypatch, tmp_path, capsys
):
    publisher()
    monkeypatch.setattr(main.PaperFetcher, "resolve_dois", lambda self, dois: {})
    requests_mock.get("https://publisher.example/appendix.pdf", status_code=503)
    good = requests_mock.get("https://publisher.example/table.xlsx", content=b"table")
    monkeypatch.setattr(
        "sys.argv",
        [
            "pdfget",
            "-m",
            DOI,
            "--supplements-only",
            "--format",
            "json",
            "-o",
            str(tmp_path),
        ],
    )
    main.main()
    first = json.loads(capsys.readouterr().out)
    assert first["results"][0]["pdf_requested"] is False
    report = tmp_path / "run_summary.json"
    assert json.loads(report.read_text())["failed"] == 1
    requests_mock.get(
        "https://publisher.example/appendix.pdf", content=b"%PDF-appendix"
    )
    monkeypatch.setattr(
        "sys.argv",
        ["pdfget", "--resume", str(report), "--format", "json", "-o", str(tmp_path)],
    )
    main.main()
    second = json.loads(capsys.readouterr().out)
    assert (
        second["results"][0]["success"]
        and second["results"][0]["pdf_requested"] is False
    )
    assert good.call_count == 1 and not list(tmp_path.glob("*.pdf"))


def test_cli_only_dry_run_retains_intent_without_publisher_requests(
    monkeypatch, tmp_path, requests_mock
):
    monkeypatch.setattr(main.PaperFetcher, "resolve_dois", lambda self, dois: {})
    monkeypatch.setattr(
        "sys.argv",
        ["pdfget", "-m", DOI, "--supplements-only", "--dry-run", "-o", str(tmp_path)],
    )
    main.main()
    plan = json.loads((tmp_path / "download_plan.json").read_text())
    assert plan["ready"] == 1 and plan["entries"][0]["paper"]["supplements_only"]
    assert not requests_mock.request_history


def test_main_figures_and_caption_crosslinks_do_not_become_attachments(
    publisher, requests_mock
):
    html = """<h2>Supplementary information</h2>
    <p>Compare <a href="/article/example#Fig1">Fig. 1</a>
    and <a href="/article/example/figures/2">Fig. 2</a>.</p>
    <a href="https://media.springernature.com/full/art/MediaObjects/123_Fig1_HTML.png">Full size image</a>
    <h2>Figures</h2>
    <a href="https://media.springernature.com/full/art/MediaObjects/123_Fig2_HTML.png">Full size image</a>
    <a href="https://static-content.springer.com/esm/art/MediaObjects/123_MOESM1_ESM.zip">Supplementary data</a>"""
    downloader = publisher(html)
    requests_mock.get(
        "https://media.springernature.com/full/art/MediaObjects/123_Fig1_HTML.png",
        content=b"image",
    )
    requests_mock.get(
        "https://static-content.springer.com/esm/art/MediaObjects/123_MOESM1_ESM.zip",
        content=b"data",
    )
    manifest = downloader.download(DOI)
    # The direct figure link within a supplement section is excluded as well.
    assert [e["filename"] for e in manifest["entries"]] == ["123_MOESM1_ESM.zip"]


def test_script_template_no_supplements_message_does_not_confirm_absence(publisher):
    manifest = publisher(
        '<script>const message="No supplementary material";</script><h1>Article</h1>'
    ).download(DOI)
    assert manifest["discovery_status"] == "unrecognized" and not manifest["success"]


def test_explicit_download_name_is_preserved(publisher, requests_mock):
    downloader = publisher(
        '<section id="supplements"><a href="/download?id=1" download="Table_S1.csv">Download</a></section>'
    )
    requests_mock.get("https://publisher.example/download?id=1", content=b"a,b\n1,2")
    manifest = downloader.download(DOI)
    assert manifest["entries"][0]["filename"] == "Table_S1.csv"
    assert Path(manifest["entries"][0]["path"]).suffix == ".csv"


def test_official_alternate_jats_is_used(publisher, requests_mock):
    downloader = publisher(
        '<link rel="alternate" type="application/jats+xml" href="/article.xml">'
    )
    requests_mock.get(
        "https://publisher.example/article.xml",
        text="""<?xml version="1.0"?>
    <article xmlns:xlink="http://www.w3.org/1999/xlink"><article-id pub-id-type="doi">10.1234/example</article-id>
    <supplementary-material><media xlink:href="/data.zip"/></supplementary-material></article>""",
    )
    requests_mock.get("https://publisher.example/data.zip", content=b"data")
    manifest = downloader.download(DOI)
    assert manifest["success"] and [e["filename"] for e in manifest["entries"]] == [
        "data.zip"
    ]


def test_crossref_primary_url_recovers_failed_doi_redirect(publisher, requests_mock):
    downloader = publisher()
    requests_mock.get(
        f"https://doi.org/{DOI}",
        exc=requests.ConnectionError("DOI redirect temporarily down"),
    )
    requests_mock.get(
        "https://api.crossref.org/works/10.1234%2Fexample",
        json={"message": {"resource": {"primary": {"URL": LANDING}}}},
    )
    manifest = downloader.download(DOI)
    assert manifest["success"] and manifest["landing_url"] == LANDING


def test_only_file_login_failure_remains_retryable(publisher, requests_mock):
    downloader = publisher('<a href="/restricted.zip">Supporting data</a>')
    requests_mock.get("https://publisher.example/restricted.zip", status_code=403)
    manifest = downloader.download(DOI)
    assert manifest["retryable"] and manifest["entries"][0]["retryable"]


def test_token_only_download_endpoints_keep_distinct_files(publisher, requests_mock):
    downloader = publisher(
        """<section id="supplements">
    <a href="/download?token=a" download="first.pdf">S1</a>
    <a href="/download?token=b" download="second.pdf">S2</a></section>"""
    )
    requests_mock.get(
        "https://publisher.example/download?token=a", content=b"%PDF-first"
    )
    requests_mock.get(
        "https://publisher.example/download?token=b", content=b"%PDF-second"
    )
    manifest = downloader.download(DOI)
    assert manifest["success"] and manifest["stats"]["success"] == 2
    assert len({e["id"] for e in manifest["entries"]}) == 2
