"""PMC JATS supplementary discovery using the shared file download engine."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from typing import Any, Literal
from urllib.parse import parse_qs, quote, unquote, urlsplit

from .pmc_oa_service import PMCOAService
from .retry import retry_with_backoff
from .supplements import SupplementDownloader, SupplementEntry, SupplementManifest


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


class PMCSupplementDownloader(SupplementDownloader):
    """PMC provider retaining the existing manifest schema and file layout."""

    source = "pmc_open_data"

    def __init__(self, service: PMCOAService):
        super().__init__(service.output_dir, service.session)
        self.service = service
        self.rate_limiter = service.rate_limiter
        self.logger = service.logger

    def _identity(self, identifier: str) -> tuple[str, str]:
        if not re.fullmatch(r"PMC\d+", identifier):
            raise ValueError(f"Invalid PMCID: {identifier}")
        return "pmcid", identifier

    @retry_with_backoff()
    def _read(self, key: str) -> bytes:
        self.service.rate_limiter.wait_for_rate_limit()
        with self.session.get(self._url(key), timeout=30) as response:
            response.raise_for_status()
            return response.content

    def _url(self, key: str) -> str:
        return f"{self.service.open_data_base_url}/{quote(key, safe='/')}"

    def _discover(self, manifest: SupplementManifest) -> None:
        pmcid = manifest["pmcid"]
        # Strict mode distinguishes a network/listing failure from an empty OA set.
        keys = self.service._list_article_files(pmcid, strict=True)  # noqa: SLF001
        versions = {
            int(match.group(1))
            for key in keys
            if (match := re.match(rf"^{pmcid}\.(\d+)/", key))
        }
        if not versions:
            manifest.update(
                {
                    "discovery_status": "unavailable",
                    "retryable": False,
                    "error": "Article not available in PMC Open Data",
                    "entries": [],
                }
            )
            return
        # Follow the existing PDF version policy; pin every attachment to one version.
        pdf_key = self.service._select_pdf_key(keys)  # noqa: SLF001
        version = pdf_key.split("/", 1)[0] if pdf_key else f"{pmcid}.{max(versions)}"
        manifest["version"] = version
        metadata = json.loads(self._read(f"{version}/{version}.json"))
        root = ET.fromstring(self._read(f"{version}/{version}.xml"))
        checksums = self._checksums(metadata)
        manifest["doi"] = str(metadata.get("doi") or manifest.get("doi") or "")
        available = {key for key in keys if key.startswith(version + "/")}
        entries: dict[str, SupplementEntry] = {}
        for element in root.iter():
            if _local_name(element.tag) not in {
                "supplementary-material",
                "inline-supplementary-material",
            }:
                continue
            label = self._text(element, "label") or element.get("id", "")
            caption = self._text(element, "caption")
            for child in element.iter():
                if _local_name(child.tag) not in {
                    "supplementary-material",
                    "inline-supplementary-material",
                    "media",
                    "graphic",
                    "ext-link",
                }:
                    continue
                href = child.get("{http://www.w3.org/1999/xlink}href") or child.get(
                    "href"
                )
                if not href:
                    continue
                entry = self._entry(href, version, available, checksums, label, caption)
                entries.setdefault(entry["id"], entry)
        manifest.update(
            {
                "discovery_status": "success",
                "retryable": False,
                "error": "",
                "entries": list(entries.values()),
            }
        )

    @staticmethod
    def _text(element: ET.Element, tag: str) -> str:
        for child in element.iter():
            if _local_name(child.tag) == tag:
                return " ".join("".join(child.itertext()).split())
        return ""

    def _checksums(self, metadata: Any) -> dict[str, str]:
        if not isinstance(metadata, dict) or not isinstance(
            metadata.get("media_urls", []), list
        ):
            raise ValueError("Invalid PMC article metadata")
        checksums: dict[str, str] = {}
        for url in metadata.get("media_urls", []):
            parsed = urlsplit(str(url))
            key = unquote(parsed.path.lstrip("/"))
            md5 = parse_qs(parsed.query).get("md5", [""])[0]
            if re.fullmatch(r"[a-fA-F0-9]{32}", md5):
                checksums[key] = md5.lower()
        return checksums

    def _entry(
        self,
        href: str,
        version: str,
        available: set[str],
        checksums: dict[str, str],
        label: str,
        caption: str,
    ) -> SupplementEntry:
        parsed = urlsplit(href)
        filename = unquote(parsed.path).rsplit("/", 1)[-1]
        key = f"{version}/{unquote(parsed.path).removeprefix('./')}"
        status: Literal["pending", "unavailable", "external"] = "pending"
        error = ""
        if parsed.scheme or parsed.netloc:
            if (parsed.scheme == "s3" and parsed.netloc == "pmc-oa-opendata") or (
                parsed.scheme == "https"
                and parsed.netloc == "pmc-oa-opendata.s3.amazonaws.com"
            ):
                key = unquote(parsed.path.lstrip("/"))
            else:
                status = "external"
                key = ""
        if status != "external" and (
            key not in available or not key.startswith(version + "/")
        ):
            status = "unavailable"
            error = "Referenced supplementary file not distributed in this PMC article version"
        return {
            "id": key or href,
            "label": label,
            "caption": caption,
            "filename": filename,
            "key": key,
            "source_url": href if status == "external" else self._url(key),
            "md5": checksums.get(key, ""),
            "sha256": "",
            "status": status,
            "path": "",
            "size": 0,
            "error": error,
            "retryable": False,
            "attempts": 0,
        }
