"""Discover explicit supplementary links on DOI publisher landing pages.

HTML sections, citation metadata, JSON-LD and JATS are supported. Known file
paths cover Springer Nature, ScienceDirect, Wiley and ACS. No file URLs are
guessed, and an unrecognized page is never treated as proof of no supplements.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import (
    parse_qs,
    quote,
    unquote,
    urldefrag,
    urljoin,
    urlsplit,
    urlunsplit,
)

import requests

from .browser_fetch import BrowserFetcher, BrowserUnavailable
from .config import BROWSER_DOWNLOAD_ENABLED
from .retry import retry_with_backoff
from .supplements import SupplementDownloader, SupplementEntry, SupplementManifest

_SUPPLEMENT = re.compile(
    r"supplement(?:ary|al)?|supporting[\s_-]*(?:information|material|data)|additional[\s_-]*files?|\bESM\b",
    re.I,
)
_FILE = re.compile(
    r"\.(?:pdf|docx?|xlsx?|csv|tsv|txt|zip|gz|tar|rar|7z|mp4|mov|avi|mp3|wav|tiff?|png|jpe?g|xml|json|pptx?|r|py|mat|fasta|fa|pdb|cif)(?:$|[?#])",
    re.I,
)
_KNOWN_FILE = re.compile(
    r"/suppl_file/|/esm/[^?#]*/MediaObjects/|/suppinfo/|(?:[._-]mmc\d+|MOESM\d+)[._-]",
    re.I,
)
_VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_NO_FILES = re.compile(
    r"\bno (?:electronic )?(?:supplementary|supporting|additional) (?:material|information|data|files)\b",
    re.I,
)


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    parent: _Node | None = None
    content: list[Any] = field(default_factory=list)

    def text(self) -> str:
        return " ".join(c.text() if isinstance(c, _Node) else c for c in self.content)

    def visible_text(self) -> str:
        if self.tag in {"script", "style", "nav", "header", "footer"}:
            return ""
        return " ".join(
            c.visible_text() if isinstance(c, _Node) else c for c in self.content
        )


class _Page(HTMLParser):
    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self.stack = [self.root]
        self.nodes: list[_Node] = []
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag, {k: v or "" for k, v in attrs}, self.stack[-1])
        self.stack[-1].content.append(node)
        self.nodes.append(node)
        if tag not in _VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data: str) -> None:
        self.stack[-1].content.append(data)


def _stable_url(url: str) -> str:
    """Ignore expiring signing parameters in identity, retain them for requests."""
    parts = urlsplit(urldefrag(url)[0])
    query = "&".join(
        item
        for item in parts.query.split("&")
        if item
        and not re.match(r"(?:x-amz-[^=]*|token|signature|expires)=", item, re.I)
    )
    if not query and not _FILE.search(parts.path):
        # At /download?token=... the token may be the only file identifier.
        # Retain it rather than collapsing distinct attachments into one entry.
        query = parts.query
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _entry(
    url: str, label: str, caption: str, referer: str, *, direct: bool
) -> SupplementEntry:
    filename = unquote(urlsplit(url).path).rsplit("/", 1)[-1]
    query = parse_qs(urlsplit(url).query)
    for key in ("filename", "file", "name"):
        if query.get(key):
            filename = query[key][0].replace("\\", "/").rsplit("/", 1)[-1]
            break
    return {
        "id": _stable_url(url),
        "key": "",
        "source_url": url,
        "filename": filename or "supplement",
        "label": label,
        "caption": caption,
        "md5": "",
        "sha256": "",
        "status": "pending" if direct else "external",
        "path": "",
        "size": 0,
        "error": "",
        "retryable": False,
        "attempts": 0,
        "referer": referer,
    }


def _parse_html(
    html: str, landing: str, doi: str
) -> tuple[list[SupplementEntry], list[str], bool]:
    page = _Page(html)
    entries: dict[str, SupplementEntry] = {}
    related: list[str] = []
    section = 0
    base = landing

    def add(
        href: str,
        label: str,
        caption: str = "",
        *,
        force_file: bool = False,
        filename: str = "",
    ) -> None:
        if not href.strip() or href.startswith("#"):
            return
        url = urldefrag(urljoin(base, href))[0]
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"}:
            return
        if _stable_url(url) == _stable_url(landing):
            return
        if re.search(
            r"/full/.*?/MediaObjects/.*(?:Fig|Tab)\d+", parsed.path, re.I
        ) and not _KNOWN_FILE.search(parsed.path):
            return
        direct = force_file or bool(
            _FILE.search(url) or _KNOWN_FILE.search(parsed.path)
        )
        # Supplement captions also link to ordinary figures and citations. Only
        # follow a non-file publisher page when the link itself identifies it
        # as supplementary content, rather than inheriting the section context.
        if (
            not direct
            and parsed.netloc == urlsplit(landing).netloc
            and not (
                _SUPPLEMENT.search(label)
                or _SUPPLEMENT.search(parsed.path)
                or re.search(r"/doi/suppl/|/suppl/", parsed.path, re.I)
            )
        ):
            return
        entry = _entry(url, label, caption, landing, direct=direct)
        if filename:
            entry["filename"] = filename
        entries.setdefault(entry["id"], entry)
        if not direct and parsed.netloc == urlsplit(landing).netloc:
            related.append(url)
            entry.update(
                {
                    "status": "unavailable",
                    "error": "Supplementary page requires further discovery",
                }
            )

    for node in page.nodes:
        attrs = node.attrs
        if node.tag == "base" and attrs.get("href"):
            # Cross-origin base tags must not silently change link ownership.
            candidate = urljoin(landing, attrs["href"])
            if urlsplit(candidate).netloc == urlsplit(landing).netloc:
                base = candidate
        if node.tag == "meta":
            name = (attrs.get("name") or attrs.get("property", "")).lower()
            if name in {"citation_doi", "dc.identifier", "dc.identifier.doi"}:
                declared = attrs.get("content", "").strip().lower()
                declared = re.sub(
                    r"^(?:https?://(?:dx\.)?doi.org/|doi:\s*)", "", declared
                )
                if declared.startswith("10.") and declared != doi.lower():
                    raise ValueError(
                        "Publisher page DOI does not match the requested DOI"
                    )
            if name in {
                "citation_supplementary_material",
                "citation_supplementary_material_url",
            }:
                add(attrs.get("content", ""), "Supplementary material", force_file=True)
        if node.tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            level = int(node.tag[1])
            if _SUPPLEMENT.search(node.text()):
                section = level
            elif section and level <= section:
                section = 0
        if node.tag in {"script", "style"}:
            if node.tag == "script" and attrs.get("type") == "application/ld+json":
                try:
                    data = json.loads(node.text())
                    _json_links(data, add)
                except (ValueError, TypeError):
                    pass
            continue
        if node.tag not in {"a", "link"} or not attrs.get("href"):
            continue
        if (
            node.tag == "link"
            and "alternate" in attrs.get("rel", "").split()
            and attrs.get("type")
            in {"application/xml", "text/xml", "application/jats+xml"}
            and urlsplit(urljoin(base, attrs["href"])).netloc
            == urlsplit(landing).netloc
        ):
            xml_url = urljoin(base, attrs["href"])
            xml_entry = _entry(xml_url, "Article XML", "", landing, direct=False)
            xml_entry.update(
                {
                    "status": "unavailable",
                    "error": "Article XML requires supplementary discovery",
                }
            )
            entries.setdefault(xml_entry["id"], xml_entry)
            related.append(xml_url)
            continue
        ancestor: _Node | None = node
        scoped = False
        excluded = False
        while ancestor is not None:
            if ancestor.tag in {"nav", "footer", "header", "aside"}:
                excluded = True
            if ancestor.tag not in {"html", "body", "main", "article", "root"}:
                scoped |= bool(
                    _SUPPLEMENT.search(
                        " ".join(
                            ancestor.attrs.get(a, "")
                            for a in ("id", "class", "aria-label", "data-title")
                        )
                    )
                )
            ancestor = ancestor.parent
        href = attrs["href"]
        label = " ".join(node.text().split()) or attrs.get("title", "")
        if not excluded and (
            scoped
            or section
            or _SUPPLEMENT.search(label)
            or _KNOWN_FILE.search(urlsplit(href).path)
        ):
            add(
                href,
                label,
                attrs.get("title", ""),
                force_file="download" in attrs,
                filename=attrs.get("download", ""),
            )
    return (
        list(entries.values()),
        list(dict.fromkeys(related)),
        bool(_NO_FILES.search(page.root.visible_text())),
    )


def _json_links(data: Any, add: Any) -> None:
    if isinstance(data, list):
        for item in data:
            _json_links(item, add)
    elif isinstance(data, dict):
        for key, value in data.items():
            if key in {"supplementaryMaterial", "associatedMedia", "hasPart"}:
                for item in value if isinstance(value, list) else [value]:
                    if isinstance(item, str) and key == "supplementaryMaterial":
                        add(item, "Supplementary material")
                    elif isinstance(item, dict):
                        name = str(item.get("name") or item.get("description") or "")
                        url = str(item.get("contentUrl") or item.get("url") or "")
                        if url and (
                            key == "supplementaryMaterial"
                            or _SUPPLEMENT.search(name)
                            or _KNOWN_FILE.search(url)
                        ):
                            add(url, name, str(item.get("description") or ""))
            _json_links(value, add)


class PublisherSupplementDownloader(SupplementDownloader):
    """DOI landing-page provider using the common durable download engine."""

    def __init__(
        self,
        output_dir: str | Path,
        session: requests.Session,
        *,
        landing_url: str = "",
    ):
        super().__init__(output_dir, session)
        self.landing_url = landing_url
        self.browser = BrowserFetcher() if BROWSER_DOWNLOAD_ENABLED else None

    def _identity(self, identifier: str) -> tuple[str, str]:
        doi = re.sub(
            r"^(?:https?://(?:dx\.)?doi.org/|doi:\s*)",
            "",
            identifier.strip(),
            flags=re.I,
        ).lower()
        if not re.fullmatch(r"10\.\d+/\S+", doi):
            raise ValueError(f"Invalid DOI: {identifier}")
        return "doi", doi

    @retry_with_backoff()
    def _read_page(self, url: str) -> tuple[str, str]:
        self.rate_limiter.wait_for_rate_limit()
        with self.session.get(
            url,
            timeout=30,
            headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9"},
        ) as response:
            response.raise_for_status()
            return response.text, response.url

    @retry_with_backoff(max_retries=1, use_config=False)
    def _crossref_landing(self, doi: str) -> str:
        """Recover the publisher's registered URL when DOI redirects fail."""
        self.rate_limiter.wait_for_rate_limit()
        with self.session.get(
            f"https://api.crossref.org/works/{quote(doi, safe='')}", timeout=30
        ) as response:
            response.raise_for_status()
            message = response.json().get("message", {})
            url = str(
                (message.get("resource") or {}).get("primary", {}).get("URL")
                or message.get("URL")
                or ""
            )
            if urlsplit(url).scheme in {"http", "https"} and urlsplit(
                url
            ).hostname not in {"doi.org", "dx.doi.org"}:
                return url
        return ""

    def _landing(self, doi: str, url: str) -> tuple[str, str]:
        try:
            return self._read_page(url)
        except requests.RequestException as original:
            if not self.landing_url:
                try:
                    fallback = self._crossref_landing(doi)
                    if fallback:
                        return self._read_page(fallback)
                except (requests.RequestException, ValueError, AttributeError):
                    pass
            if (
                isinstance(original, requests.HTTPError)
                and original.response is not None
                and original.response.status_code in {401, 403}
            ):
                return "", str(original.response.url or url)
            raise

    def _discover(self, manifest: SupplementManifest) -> None:
        url = self.landing_url or f"https://doi.org/{quote(manifest['doi'], safe='/')}"
        if urlsplit(url).scheme not in {"https", "http"}:
            raise ValueError("Publisher landing URL must be HTTP(S)")
        html, landing = self._landing(manifest["doi"], url)
        entries, related, empty = self._parse(html, landing, manifest["doi"])
        if not entries and not empty and self.browser is not None:
            try:
                rendered = self.browser.read_page(url)
            except BrowserUnavailable as exc:
                raise requests.ConnectionError(str(exc)) from exc
            html, landing = rendered["html"], rendered["url"]
            entries, related, empty = self._parse(html, landing, manifest["doi"])
        manifest["landing_url"] = landing
        host = urlsplit(landing).hostname or ""
        for domain, provider in (
            ("nature.com", "springer_nature"),
            ("springer.com", "springer_nature"),
            ("sciencedirect.com", "elsevier"),
            ("wiley.com", "wiley"),
            ("acs.org", "acs"),
        ):
            if host == domain or host.endswith("." + domain):
                manifest["source"] = provider
                break
        for page_url in related[:3]:
            # Follow only explicitly linked supplementary pages on this publisher.
            try:
                page_html, page_landing = self._read_page(page_url)
                found, _, _ = self._parse(page_html, page_landing, manifest["doi"])
                if found:
                    entries = [
                        e for e in entries if e["id"] != _stable_url(page_url)
                    ] + found
            except requests.RequestException:
                # Keep the unresolved page visible and eligible for later retry.
                for entry in entries:
                    if entry["id"] == _stable_url(page_url):
                        entry.update(
                            {
                                "status": "failed",
                                "retryable": True,
                                "error": "Supplementary page could not be read",
                            }
                        )
        if entries or empty:
            manifest.update(
                {
                    "discovery_status": "success",
                    "retryable": False,
                    "error": "",
                    "entries": list({e["id"]: e for e in entries}.values()),
                }
            )
        else:
            blocked = not html or bool(
                re.search(
                    r"cf-chl-|cf-turnstile|just a moment|sign in to continue|verify you are human|access denied",
                    html,
                    re.I,
                )
            )
            manifest.update(
                {
                    "discovery_status": "needs_login" if blocked else "unrecognized",
                    "retryable": blocked,
                    "error": (
                        "Publisher requires login or browser verification"
                        if blocked
                        else "No explicit supplementary links recognized; absence of supplements is not confirmed"
                    ),
                    "entries": [],
                }
            )

    @staticmethod
    def _parse(
        text: str, landing: str, doi: str
    ) -> tuple[list[SupplementEntry], list[str], bool]:
        if re.match(
            r"\s*(?:<\?xml|<!DOCTYPE article|<article[\s>])", text
        ) and re.search(r"<(?:\w+:)?(?:inline-)?supplementary-material\b", text):
            root = ET.fromstring(text)
            for element in root.iter():
                if (
                    element.tag.rsplit("}", 1)[-1] == "article-id"
                    and element.get("pub-id-type") == "doi"
                    and (element.text or "").strip().lower() != doi.lower()
                ):
                    raise ValueError(
                        "Publisher JATS DOI does not match the requested DOI"
                    )
            entries: dict[str, SupplementEntry] = {}
            for element in root.iter():
                if element.tag.rsplit("}", 1)[-1] in {
                    "supplementary-material",
                    "inline-supplementary-material",
                }:
                    for child in element.iter():
                        href = child.get("{http://www.w3.org/1999/xlink}href")
                        if href:
                            url = urljoin(landing, href)
                            if urlsplit(url).scheme in {"http", "https"}:
                                entry = _entry(
                                    url,
                                    element.get("id", ""),
                                    " ".join(element.itertext()),
                                    landing,
                                    direct=bool(_FILE.search(url)),
                                )
                                entries.setdefault(entry["id"], entry)
            return list(entries.values()), [], False
        return _parse_html(text, landing, doi)

    def _can_retry(self, exc: Exception) -> bool:
        if isinstance(exc, ValueError) and "DOI does not match" in str(exc):
            return False
        if (
            isinstance(exc, requests.HTTPError)
            and exc.response is not None
            and exc.response.status_code in {401, 403}
        ):
            return True  # User may restore publisher/browser login before resuming.
        return super()._can_retry(exc)

    def _open_response(self, entry: SupplementEntry) -> Any:
        """Use the same browser session for restricted attachment responses."""
        response = super()._open_response(entry)
        if response.status_code in {401, 403} and self.browser is not None:
            response.close()
            try:
                return self.browser.read_resource(
                    entry["source_url"], entry.get("referer", "")
                )
            except BrowserUnavailable as exc:
                raise requests.ConnectionError(str(exc)) from exc
        return response
