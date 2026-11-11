"""Export supplementary requests and link delivered files to original manifests."""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from .supplements import SupplementManifest, save_manifest

REQUEST_SCHEMA = "supplement_requests.v1"


def request_key(doi: str, kind: str = "paper") -> str:
    """Keep legacy paper keys; supplementary requests occupy their own namespace."""
    return (
        f"supplements:{doi.strip().lower()}"
        if kind == "supplements"
        else doi.strip().lower()
    )


def write_requests(path: Path, requests: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(
                {"schema": REQUEST_SCHEMA, "requests": requests},
                stream,
                indent=2,
                ensure_ascii=False,
            )
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return path


def export_failed_supplements(results: list[Any], output_dir: str) -> Path:
    """Always refresh the queue, including an empty queue after recovery."""
    requests: list[dict[str, Any]] = []
    for result in results:
        manifest = result.get("supplements")
        if not manifest or manifest.get("success"):
            continue
        doi = str(result.get("doi") or manifest.get("doi") or "").strip().lower()
        if not doi:
            continue
        missing = [
            {
                key: entry.get(key, "")
                for key in ("id", "filename", "label", "source_url", "error")
            }
            for entry in manifest.get("entries", [])
            if entry.get("status") in {"failed", "pending", "unavailable"}
        ]
        requests.append(
            {
                "doi": doi,
                "title": result.get("title", ""),
                "official_url": manifest.get("landing_url")
                or f"https://doi.org/{quote(doi, safe='/')}",
                "manifest_path": manifest.get("manifest_path", ""),
                "discovery_status": manifest.get("discovery_status", ""),
                "error": manifest.get("error", ""),
                "missing_files": missing,
                "needs_review": not bool(missing),
            }
        )
    return write_requests(Path(output_dir) / "failed_supplements.json", requests)


def read_requests(path: str | Path) -> list[dict[str, Any]]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if (
        not isinstance(payload, dict)
        or payload.get("schema") != REQUEST_SCHEMA
        or not isinstance(payload.get("requests"), list)
    ):
        raise ValueError("需要 supplement_requests.v1 附件求助清单")
    if not all(
        isinstance(request, dict) and request.get("doi")
        for request in payload["requests"]
    ):
        raise ValueError("附件求助清单含无效记录")
    for request in payload["requests"]:
        files = request.get("missing_files", [])
        if not isinstance(files, list) or not all(
            isinstance(file, dict) for file in files
        ):
            raise ValueError("missing_files 必须是附件记录数组")
    return cast(list[dict[str, Any]], payload["requests"])


def match_deliveries(
    expected: list[dict[str, Any]], manifest: SupplementManifest
) -> dict[str, dict[str, Any]]:
    """Match exact filenames (or ZIP members), refusing ambiguous basenames."""
    candidates: dict[str, list[dict[str, Any]]] = {}
    for entry in manifest["entries"]:
        if entry["status"] != "success":
            continue
        files = [{"filename": entry["filename"], "md5": ""}] + entry.get(
            "archive_members", []
        )
        for member in files:
            name = (
                str(member["filename"]).replace("\\", "/").rsplit("/", 1)[-1].casefold()
            )
            candidates.setdefault(name, []).append({"entry": entry, "member": member})
    matched = {}
    for item in expected:
        name = (
            str(item.get("filename") or "")
            .replace("\\", "/")
            .rsplit("/", 1)[-1]
            .casefold()
        )
        matches = candidates.get(name, [])
        if name and len(matches) == 1:
            matched[str(item.get("id") or item["filename"])] = matches[0]
    return matched


def fulfill_original(
    request: dict[str, Any], delivery: SupplementManifest, output_dir: str
) -> int:
    """Keep original URLs/provenance, attach verified delivery evidence separately."""
    path = Path(str(request.get("manifest_path") or ""))
    root = (Path(output_dir) / "supplements").resolve()
    if not path.is_file() or not path.resolve().is_relative_to(root):
        return 0
    original = json.loads(path.read_text(encoding="utf-8"))
    if original.get("schema") not in {"pmc_supplements.v1", "supplement_manifest.v1"}:
        return 0
    original_doi = str(original.get("doi") or "").lower()
    if original_doi and original_doi != str(request["doi"]).lower():
        raise ValueError("附件清单 DOI 与求助不一致")
    matched = match_deliveries(request.get("missing_files", []), delivery)
    count = 0
    for entry in original.get("entries", []):
        match = matched.get(str(entry.get("id") or entry.get("filename")))
        if not match:
            continue
        received, member = match["entry"], match["member"]
        expected_md5 = entry.get("md5")
        actual_md5 = member.get("md5")
        if expected_md5:
            if not actual_md5:
                with Path(received["path"]).open("rb") as stream:
                    actual_md5 = hashlib.file_digest(stream, "md5").hexdigest()
            if actual_md5 != expected_md5:
                continue
        evidence = {
            "source": "ablesci",
            "assist_id": delivery.get("assist_id", ""),
            "manifest_path": delivery["manifest_path"],
            "delivery_id": received["id"],
            "archive_member": (
                member.get("filename", "")
                if member in received.get("archive_members", [])
                else ""
            ),
        }
        entry.update(
            status="success",
            path=received["path"],
            size=received["size"],
            sha256=received["sha256"],
            error="",
            retryable=False,
            fulfillment=evidence,
        )
        count += 1
    save_manifest(original)
    return count
