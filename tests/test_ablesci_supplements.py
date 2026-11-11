"""Attachment request scopes, candidate selection, delivery validation and recovery."""

import io
import json
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from pdfget import cli_workflows as cw
from pdfget import main
from pdfget.ablesci import AbleSciClient, load_state, save_state
from pdfget.ablesci_files import AbleSciSupplementDownloader, parse_delivery_files
from pdfget.ablesci_supplements import collect_supplements, submit_supplements
from pdfget.publisher_supplements import PublisherSupplementDownloader
from pdfget.supplement_requests import (
    export_failed_supplements,
    read_requests,
    request_key,
    write_requests,
)
from pdfget.supplements import SupplementDownloader, save_manifest

DOI = "10.1000/example"
BASE = "https://www.ablesci.com"


@pytest.fixture(autouse=True)
def fast(monkeypatch, fast_sleep):
    monkeypatch.setattr("pdfget.retry.MAX_RETRIES", 1)


class Client:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers["Cookie"] = "fake-session=private"
        self.accept_file = Mock(return_value={"success": True})
        self.create_assist = Mock(
            return_value={
                "success": True,
                "assist_id": "A1",
                "detail_url": BASE + "/assist/detail?id=A1",
            }
        )
        self.get_assist_status = Mock()

    def _resolve_download_url(self, href):
        return "https://files.example/" + href.rsplit("=", 1)[-1], ""

    def list_my_pending_confirmations(self):
        return []

    def list_my_waiting_requests(self):
        return []


def candidate(file_id="F1", filename="SI.pdf"):
    return {
        "id": file_id,
        "assist_file_id": file_id,
        "filename": filename,
        "download_url": f"{BASE}/assist/download?id={file_id}",
        "accepted": False,
    }


def metadata(files=None):
    return {
        "doi": DOI,
        "title": "Paper",
        "kind": "supplements",
        "assist_id": "A1",
        "status": "submitted",
        "official_url": "https://publisher.example/paper",
        "missing_files": (
            files if files is not None else [{"id": "SI", "filename": "SI.pdf"}]
        ),
    }


def status(files=None):
    return {
        "doi": DOI,
        "request_kind": "supplements",
        "file_ready": True,
        "state": "completed",
        "awaiting_confirm": True,
        "files": files if files is not None else [candidate()],
    }


def bundle(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return out.getvalue()


def original_manifest(tmp_path, filenames):
    directory = tmp_path / "supplements" / "doi_original"
    path = directory / "manifest.json"
    manifest = {
        "schema": "supplement_manifest.v1",
        "pmcid": "",
        "doi": DOI,
        "version": "",
        "source": "publisher",
        "landing_url": "https://publisher.example/paper",
        "manifest_path": str(path),
        "timestamp": 1,
        "discovery_status": "success",
        "success": False,
        "retryable": True,
        "error": "",
        "stats": {},
        "entries": [
            {
                "id": name,
                "filename": name,
                "label": name,
                "caption": "",
                "key": "",
                "source_url": "https://publisher.example/" + name,
                "status": "failed",
                "path": "",
                "md5": "",
                "sha256": "",
                "size": 0,
                "error": "403",
                "retryable": True,
                "attempts": 1,
            }
            for name in filenames
        ],
    }
    save_manifest(manifest)
    return manifest


def test_export_attachment_queue_is_separate_and_clears_stale_items(tmp_path):
    manifest = original_manifest(tmp_path, ["SI.pdf", "table.xlsx"])
    queue = export_failed_supplements(
        [{"doi": DOI, "success": True, "supplements": manifest}], str(tmp_path)
    )
    request = read_requests(queue)[0]
    assert request["official_url"] == "https://publisher.example/paper"
    assert [f["filename"] for f in request["missing_files"]] == ["SI.pdf", "table.xlsx"]
    assert not request["needs_review"] and not (tmp_path / "failed_dois.csv").exists()
    export_failed_supplements([], str(tmp_path))
    assert read_requests(queue) == []


def test_unknown_attachment_scope_requires_review(tmp_path):
    manifest = original_manifest(tmp_path, [])
    manifest.update(success=False, discovery_status="unrecognized")
    queue = export_failed_supplements(
        [{"doi": DOI, "supplements": manifest}], str(tmp_path)
    )
    assert read_requests(queue)[0]["needs_review"]
    client = Client()
    submit_supplements(client, read_requests(queue), str(tmp_path), Mock(), Mock())
    client.create_assist.assert_not_called()


def test_submit_attachment_ignores_existing_body_and_tracks_scopes(tmp_path):
    (tmp_path / "body.pdf").write_bytes(b"%PDF-main")
    state = {"assists": {DOI: {"assist_id": "BODY", "status": "collected"}}}
    save_state(tmp_path, state)
    client = Client()
    submit_supplements(client, [metadata()], str(tmp_path), Mock(), Mock())
    client.create_assist.assert_called_once()
    kwargs = client.create_assist.call_args.kwargs
    assert kwargs["request_kind"] == "supplements" and "SI.pdf" in kwargs["note"]
    loaded = load_state(tmp_path)
    assert loaded["assists"][DOI]["assist_id"] == "BODY"
    assert loaded["assists"][request_key(DOI, "supplements")]["assist_id"] == "A1"
    submit_supplements(client, [metadata()], str(tmp_path), Mock(), Mock())
    assert client.create_assist.call_count == 1


def test_uncertain_submission_is_not_resubmitted(tmp_path):
    client = Client()
    client.create_assist.return_value = {
        "success": False,
        "submission_uncertain": True,
        "message": "timeout",
    }
    submit_supplements(client, [metadata()], str(tmp_path), Mock(), Mock())
    submit_supplements(client, [metadata()], str(tmp_path), Mock(), Mock())
    assert client.create_assist.call_count == 1
    assert (
        load_state(tmp_path)["assists"][request_key(DOI, "supplements")]["status"]
        == "submission_unknown"
    )


def test_actual_client_posts_verified_supplement_form_fields(requests_mock):
    requests_mock.get(
        BASE + "/assist/create", text='<meta name="csrf-token" content="test-token">'
    )
    post = requests_mock.post(
        BASE + "/assist/create",
        status_code=302,
        headers={"Location": "/assist/detail?id=A1"},
    )
    result = AbleSciClient("fake=value").create_assist(
        DOI,
        "Paper",
        request_kind="supplements",
        url="https://publisher.example/paper",
        note="需要 SI.pdf，不需要正文",
    )
    assert result["success"]
    fields = post.last_request.text
    from urllib.parse import parse_qs

    data = parse_qs(fields)
    assert data["Assist[suppl]"] == ["1"] and data["Assist[note]"] == [
        "需要 SI.pdf，不需要正文"
    ]
    assert data["Assist[title]"] == ["Paper"]


def test_attachment_client_requires_scope_before_posting(requests_mock):
    result = AbleSciClient("fake=value").create_assist(
        DOI, "Paper", request_kind="supplements"
    )
    assert not result["success"] and not requests_mock.request_history


def test_candidates_are_grouped_and_deduplicated():
    html = """<table><tr><td><input class="assist-file-id" value="F1"></td>
    <td><a href="/assist/download?id=a">SI.pdf</a><a href="/assist/download?id=a">下载</a></td></tr>
    <tr><td><input value="F2" class="assist-file-id"></td>
    <td><a href="/assist/download?id=b">bundle.zip</a><span>已采纳</span></td></tr></table>"""
    files = parse_delivery_files(html)
    assert len(files) == 2 and [f["assist_file_id"] for f in files] == ["F1", "F2"]
    assert files[1]["accepted"] and not files[0]["accepted"]


def test_multiple_unselected_alternatives_are_not_downloaded_or_accepted(
    tmp_path, requests_mock
):
    client = Client()
    meta = metadata()
    assert not collect_supplements(
        client, DOI, status([candidate(), candidate("F2")]), meta, str(tmp_path), Mock()
    )
    assert meta["status"] == "needs_review" and len(meta["candidates"]) == 2
    assert not requests_mock.request_history
    client.accept_file.assert_not_called()


def test_explicit_candidate_selection_and_body_preservation(tmp_path, requests_mock):
    (tmp_path / "body.pdf").write_bytes(b"%PDF-main")
    client = Client()
    requests_mock.get(
        "https://files.example/F2",
        content=b"%PDF-correct",
        headers={"Content-Type": "application/pdf"},
    )
    meta = metadata()
    assert collect_supplements(
        client,
        DOI,
        status([candidate(), candidate("F2")]),
        meta,
        str(tmp_path),
        Mock(),
        ["F2"],
    )
    assert (
        meta["status"] == "collected"
        and (tmp_path / "body.pdf").read_bytes() == b"%PDF-main"
    )
    client.accept_file.assert_called_once_with("F2")


def test_mismatched_doi_does_not_download(tmp_path, requests_mock):
    client = Client()
    wrong = status()
    wrong["doi"] = "10.1000/wrong"
    meta = metadata()
    assert not collect_supplements(client, DOI, wrong, meta, str(tmp_path), Mock())
    assert not requests_mock.request_history
    client.accept_file.assert_not_called()


def test_multifile_partial_retry_and_no_early_acceptance(tmp_path, requests_mock):
    client = Client()
    files = [candidate("F1", "SI.pdf"), candidate("F2", "data.csv")]
    expected = [
        {"id": "SI", "filename": "SI.pdf"},
        {"id": "data", "filename": "data.csv"},
    ]
    meta = metadata(expected)
    good = requests_mock.get(
        "https://files.example/F1",
        content=b"%PDF-data",
        headers={"Content-Type": "application/pdf"},
    )
    requests_mock.get("https://files.example/F2", status_code=503)
    assert not collect_supplements(
        client, DOI, status(files), meta, str(tmp_path), Mock(), ["F1", "F2"]
    )
    assert meta["status"] == "partial"
    client.accept_file.assert_not_called()
    fixed = requests_mock.get(
        "https://files.example/F2",
        content=b"a,b\n1,2",
        headers={"Content-Type": "text/csv"},
    )
    assert collect_supplements(
        client, DOI, status(files), meta, str(tmp_path), Mock(), ["F1", "F2"]
    )
    assert good.call_count == 1 and fixed.call_count == 1
    assert client.accept_file.call_count == 2
    assert all("Cookie" not in r.headers for r in requests_mock.request_history)


def test_zip_delivery_inventory_links_original_and_cache_reuses_fulfillment(
    tmp_path, requests_mock
):
    original = original_manifest(tmp_path, ["SI.pdf", "data.csv"])
    client = Client()
    meta = metadata([{"id": name, "filename": name} for name in ["SI.pdf", "data.csv"]])
    meta["manifest_path"] = original["manifest_path"]
    requests_mock.get(
        "https://files.example/F1",
        content=bundle({"SI.pdf": b"%PDF-data", "data.csv": b"a,b\n1,2"}),
        headers={"Content-Type": "application/zip"},
    )
    assert collect_supplements(
        client,
        DOI,
        status([candidate("F1", "bundle.zip")]),
        meta,
        str(tmp_path),
        Mock(),
    )
    updated = json.loads(Path(original["manifest_path"]).read_text(encoding="utf-8"))
    assert updated["success"] and meta["linked_files"] == 2
    assert {e["fulfillment"]["archive_member"] for e in updated["entries"]} == {
        "SI.pdf",
        "data.csv",
    }
    engine = PublisherSupplementDownloader(tmp_path, requests.Session())
    for entry in updated["entries"]:
        new_entry = {**entry, "status": "pending", "fulfillment": {}}
        assert engine._reuse_fulfillment(new_entry, entry)
    assert not list(tmp_path.glob("SI.pdf"))  # ZIP is inspected, never extracted.


@pytest.mark.parametrize(
    "name,data",
    [
        ("bundle.zip", b"not-a-zip"),
        ("bundle.zip", bundle({"../escape.pdf": b"%PDF-data"})),
        ("bundle.zip", bundle({"paper.epub": b"forbidden"})),
        ("bundle.zip", bundle({"SI.pdf": b""})),
        ("SI.pdf", b"<html>login</html>"),
    ],
)
def test_bad_or_unsafe_deliveries_are_not_accepted(tmp_path, requests_mock, name, data):
    client = Client()
    requests_mock.get(
        "https://files.example/F1",
        content=data,
        headers={"Content-Type": "application/octet-stream"},
    )
    meta = metadata()
    assert not collect_supplements(
        client, DOI, status([candidate("F1", name)]), meta, str(tmp_path), Mock()
    )
    client.accept_file.assert_not_called()
    assert not list(tmp_path.rglob("*.part"))


def test_content_disposition_filename_and_cached_zip_inventory(tmp_path, requests_mock):
    client = Client()
    handle = requests_mock.get(
        "https://files.example/F1",
        content=bundle({"SI.pdf": b"%PDF"}),
        headers={
            "Content-Type": "application/zip",
            "Content-Disposition": "attachment; filename*=UTF-8''Supplementary%20Data.zip",
        },
    )
    downloader = AbleSciSupplementDownloader(
        str(tmp_path), client, "A1", [candidate("F1", "")]
    )
    first = downloader.download(DOI)
    second = downloader.download(DOI)
    assert first["entries"][0]["filename"] == "Supplementary Data.zip"
    assert second["entries"][0]["archive_members"][0]["filename"] == "SI.pdf"
    assert handle.call_count == 1


def test_workflow_revisits_review_with_explicit_file_selection(tmp_path, requests_mock):
    client = Client()
    client.get_assist_status.return_value = status([candidate(), candidate("F2")])
    save_state(tmp_path, {"assists": {request_key(DOI, "supplements"): metadata()}})
    cw._collect_pass(client, str(tmp_path), Mock())
    assert (
        load_state(tmp_path)["assists"][request_key(DOI, "supplements")]["status"]
        == "needs_review"
    )
    requests_mock.get(
        "https://files.example/F2",
        content=b"%PDF-chosen",
        headers={"Content-Type": "application/pdf"},
    )
    collected, *_ = cw._collect_pass(client, str(tmp_path), Mock(), selected_ids=["F2"])
    assert collected == 1


def test_expired_attachment_never_enters_body_resubmit_csv(tmp_path):
    meta = {**metadata(), "status": "expired"}
    state = {"assists": {request_key(DOI, "supplements"): meta}}
    cw._emit_resubmit_list(state, str(tmp_path), Mock())
    assert not (tmp_path / "resubmit_dois.csv").exists()
    assert read_requests(tmp_path / "resubmit_supplements.json")[0]["doi"] == DOI


def test_cli_attachment_submit_dry_run_does_not_authenticate(
    monkeypatch, tmp_path, capsys
):
    queue = write_requests(tmp_path / "requests.json", [metadata()])
    monkeypatch.setattr(
        cw,
        "_ablesci_client_or_none",
        Mock(side_effect=AssertionError("No authentication during preview")),
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "pdfget",
            "--ablesci-submit",
            "--request-kind",
            "supplements",
            "-m",
            str(queue),
            "--dry-run",
            "--format",
            "json",
            "-o",
            str(tmp_path),
        ],
    )
    main.main()
    assert json.loads(capsys.readouterr().out)["schema"] == "supplement_requests.v1"
    assert not (tmp_path / "ablesci_state.json").exists()


def test_one_delivery_group_can_contain_multiple_files(tmp_path, requests_mock):
    files = parse_delivery_files(
        """<tr><input class="assist-file-id" value="F1">
    <a href="/assist/download?id=a">SI.pdf</a><a href="/assist/download?id=b">data.csv</a></tr>"""
    )
    assert len({f["id"] for f in files}) == 2
    client = Client()
    requests_mock.get(
        "https://files.example/a",
        content=b"%PDF",
        headers={"Content-Type": "application/pdf"},
    )
    requests_mock.get(
        "https://files.example/b", content=b"a,b", headers={"Content-Type": "text/csv"}
    )
    meta = metadata([{"id": name, "filename": name} for name in ["SI.pdf", "data.csv"]])
    assert collect_supplements(client, DOI, status(files), meta, str(tmp_path), Mock())
    client.accept_file.assert_called_once_with("F1")


@pytest.mark.parametrize(
    "name,data",
    [
        ("bundle.zip", bundle({"SI.pdf": b"not-a-pdf"})),
        ("table.xlsx", bundle({"not-office.txt": b"data"})),
    ],
)
def test_container_contents_must_match_the_advertised_format(
    tmp_path, requests_mock, name, data
):
    client = Client()
    requests_mock.get("https://files.example/F1", content=data)
    manifest = AbleSciSupplementDownloader(
        str(tmp_path), client, "A1", [candidate("F1", name)]
    ).download(DOI)
    assert not manifest["success"] and manifest["entries"][0]["status"] == "failed"


def test_excel_delivery_is_supported(tmp_path, requests_mock):
    client = Client()
    data = bundle(
        {"[Content_Types].xml": b"<Types/>", "xl/workbook.xml": b"<workbook/>"}
    )
    requests_mock.get("https://files.example/F1", content=data)
    manifest = AbleSciSupplementDownloader(
        str(tmp_path), client, "A1", [candidate("F1", "table.xlsx")]
    ).download(DOI)
    assert (
        manifest["success"] and Path(manifest["entries"][0]["path"]).suffix == ".xlsx"
    )


def test_delivered_file_remains_reusable_when_original_source_is_unavailable(
    tmp_path, requests_mock
):
    original = original_manifest(tmp_path, ["SI.pdf"])
    client = Client()
    meta = {
        **metadata(),
        "manifest_path": original["manifest_path"],
        "missing_files": [{"id": "SI.pdf", "filename": "SI.pdf"}],
    }
    requests_mock.get(
        "https://files.example/F1",
        content=b"%PDF",
        headers={"Content-Type": "application/pdf"},
    )
    assert collect_supplements(client, DOI, status(), meta, str(tmp_path), Mock())

    class Unavailable(SupplementDownloader):
        def _identity(self, identifier):
            return "doi", identifier

        def _directory(self, kind, identifier):
            return Path(original["manifest_path"]).parent

        def _discover(self, manifest):
            manifest.update(
                discovery_status="success",
                retryable=False,
                entries=[{**e, "status": "unavailable"} for e in original["entries"]],
            )

    recovered = Unavailable(tmp_path, requests.Session()).download(DOI)
    assert (
        recovered["success"]
        and recovered["entries"][0]["fulfillment"]["source"] == "ablesci"
    )


def test_generic_help_text_does_not_reclassify_body_requests(requests_mock):
    requests_mock.get(
        BASE + "/assist/detail?id=A1",
        text="""<h1>Paper</h1>
    <script>const note="仅求助补充材料";</script><footer>附件求助使用帮助</footer>""",
    )
    client = AbleSciClient("fake=value")
    assert client.get_assist_status("A1")["request_kind"] == "paper"
    requests_mock.get(
        BASE + "/assist/detail?id=A1",
        text="<h1>Paper</h1><div>仅求助补充材料，不需要正文。</div>",
    )
    assert client.get_assist_status("A1")["request_kind"] == "supplements"


def test_interrupted_post_leaves_durable_intent_to_prevent_duplicate(tmp_path):
    client = Client()
    client.create_assist.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        submit_supplements(client, [metadata()], str(tmp_path), Mock(), Mock())
    assert (
        load_state(tmp_path)["assists"][request_key(DOI, "supplements")]["status"]
        == "submission_unknown"
    )
    client.create_assist.reset_mock()
    submit_supplements(client, [metadata()], str(tmp_path), Mock(), Mock())
    client.create_assist.assert_not_called()


def test_unknown_submission_can_be_reassociated_without_losing_requirements(
    tmp_path, requests_mock
):
    client = Client()
    client.list_my_pending_confirmations = lambda: ["A1"]
    client.get_assist_status.return_value = status()
    pending = {**metadata(), "status": "submission_unknown", "assist_id": ""}
    save_state(tmp_path, {"assists": {request_key(DOI, "supplements"): pending}})
    requests_mock.get(
        "https://files.example/F1",
        content=b"%PDF",
        headers={"Content-Type": "application/pdf"},
    )
    assert cw._collect_pass(client, str(tmp_path), Mock())[0] == 1
    recovered = load_state(tmp_path)["assists"][request_key(DOI, "supplements")]
    assert (
        recovered["missing_files"] == pending["missing_files"]
        and recovered["status"] == "collected"
    )


def test_already_confirmed_platform_delivery_finishes_a_review_record(
    tmp_path, requests_mock
):
    client = Client()
    meta = metadata([])
    requests_mock.get(
        "https://files.example/F1",
        content=b"%PDF",
        headers={"Content-Type": "application/pdf"},
    )
    reviewed = {**status(), "awaiting_confirm": False}
    assert collect_supplements(client, DOI, reviewed, meta, str(tmp_path), Mock())
    client.accept_file.assert_not_called()


def test_response_filename_overrides_download_link_label_and_is_cached(
    tmp_path, requests_mock
):
    client = Client()
    handle = requests_mock.get(
        "https://files.example/F1",
        content=b"%PDF",
        headers={
            "Content-Type": "application/pdf",
            "Content-Disposition": 'attachment; filename="SI.pdf"',
        },
    )
    downloader = AbleSciSupplementDownloader(
        str(tmp_path), client, "A1", [candidate("F1", "download-SI.pdf")]
    )
    first = downloader.download(DOI)
    second = downloader.download(DOI)
    assert first["entries"][0]["filename"] == "SI.pdf"
    assert second["success"] and handle.call_count == 1


def test_absolute_download_links_and_selected_native_scope_are_supported(requests_mock):
    requests_mock.get(
        BASE + "/assist/detail?id=A1",
        text=f"""<input name="Assist[suppl]" value="1" type="radio" checked>
    <input class="assist-file-id" value="F1"><a href="{BASE}/assist/download?id=f">SI.pdf</a>""",
    )
    result = AbleSciClient("fake=value").get_assist_status("A1")
    assert result["file_ready"] and result["request_kind"] == "supplements"
    assert result["files"][0]["assist_file_id"] == "F1"
