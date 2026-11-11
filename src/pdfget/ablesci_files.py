"""Parse delivery candidates and save verified multi-format supplementary files."""

from __future__ import annotations

import hashlib
import mimetypes
import re
import zipfile
from dataclasses import dataclass, field
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urljoin, urlsplit

import requests

from .config import ABLESCI_BASE_URL
from .supplements import SupplementDownloader, SupplementEntry, SupplementManifest

if TYPE_CHECKING:
    from .ablesci import AbleSciClient


@dataclass
class _Element:
    tag: str
    attrs: dict[str, str]
    parent: _Element | None = None
    children: list[_Element] = field(default_factory=list)
    text: str = ""


class _DeliveryPage(HTMLParser):
    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.nodes: list[_Element] = []
        self.root = _Element("root", {})
        self.stack = [self.root]
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Element(tag, {k: v or "" for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)
        self.nodes.append(node)
        if tag not in {"input", "meta", "link", "img", "br", "hr", "source", "wbr"}:
            self.stack.append(node)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        for node in self.stack:
            node.text += data


def _ids(node: _Element) -> list[str]:
    values = []
    for child in node.children:
        if "assist-file-id" in child.attrs.get("class", "") and child.attrs.get(
            "value"
        ):
            values.append(child.attrs["value"])
        values.extend(_ids(child))
    return list(dict.fromkeys(values))


def parse_delivery_files(html: str) -> list[dict[str, Any]]:
    """Keep separate delivery alternatives; never silently select the first."""
    page = _DeliveryPage(html)
    files: dict[str, dict[str, Any]] = {}
    for node in page.nodes:
        href = node.attrs.get("href", "")
        if node.tag != "a" or not href:
            continue
        url = urljoin(ABLESCI_BASE_URL, href)
        parsed = urlsplit(url)
        if (
            parsed.hostname != urlsplit(ABLESCI_BASE_URL).hostname
            or parsed.path != "/assist/download"
        ):
            continue
        file_id = (
            node.attrs.get("data-file-id", "")
            or parse_qs(parsed.query).get("fid", [""])[0]
        )
        container = node.parent
        accepted = False
        while container is not None:
            ids = _ids(container)
            if len(ids) == 1:
                file_id = file_id or ids[0]
                accepted = container.tag not in {
                    "root",
                    "html",
                    "body",
                    "main",
                } and bool(re.search(r"已采纳|已采用", container.text))
                break
            if len(ids) > 1:
                break
            container = container.parent
        filename = node.attrs.get("download", "") or node.attrs.get("data-filename", "")
        if not filename:
            match = re.search(
                r"([^\s<>/\\]+\.(?:pdf|xlsx?|docx?|zip|csv|tsv|txt|rar|7z|gz|mp4|tiff?))\b",
                node.text,
                re.I,
            )
            filename = match.group(1) if match else ""
        files.setdefault(
            url,
            {
                "id": file_id or hashlib.sha256(url.encode()).hexdigest()[:20],
                "assist_file_id": file_id,
                "download_url": url,
                "filename": filename,
                "label": " ".join(node.text.split()),
                "accepted": accepted,
            },
        )
    values = list(files.values())
    duplicates = {
        file["id"]
        for file in values
        if sum(other["id"] == file["id"] for other in values) > 1
    }
    for file in values:
        if file["id"] in duplicates:
            file["id"] = (
                str(file["id"])
                + "-"
                + hashlib.sha256(file["download_url"].encode()).hexdigest()[:10]
            )
    return values


def parse_request_kind(html: str) -> str:
    """Read explicit scope markers; ignore embedded script/template text."""
    visible = re.sub(r"(?is)<(?:script|style)\b[^>]*>.*?</(?:script|style)>", "", html)
    page = _DeliveryPage(visible)
    for node in page.nodes:
        attrs = node.attrs
        if attrs.get("data-suppl") == "1":
            return "supplements"
        if (
            attrs.get("name") == "Assist[suppl]"
            and attrs.get("value") == "1"
            and "checked" in attrs
        ):
            return "supplements"
    return (
        "supplements"
        if re.search(
            r"仅(?:需要|需|求助).{0,8}(?:附件|补充材料)|(?:求助类型|文献类型)[：:\s]*(?:补充材料|附件)|只需要补充材料",
            page.root.text,
        )
        else "paper"
    )


class AbleSciSupplementDownloader(SupplementDownloader):
    source = "ablesci"

    def __init__(
        self,
        output_dir: str,
        client: AbleSciClient,
        assist_id: str,
        files: list[dict[str, Any]],
    ):
        super().__init__(output_dir, client.session)
        if not re.fullmatch(r"[\w-]+", assist_id):
            raise ValueError("无效科研通求助单号")
        self.client = client
        self.assist_id = assist_id
        self.files = files

    def _identity(self, identifier: str) -> tuple[str, str]:
        if not re.fullmatch(r"10\.\d+/\S+", identifier):
            raise ValueError("附件收货需要 DOI")
        return "doi", identifier.lower()

    def _directory(self, kind: str, identifier: str) -> Path:
        return super()._directory(kind, identifier) / "ablesci" / self.assist_id

    def _discover(self, manifest: SupplementManifest) -> None:
        manifest["assist_id"] = self.assist_id
        manifest["landing_url"] = (
            f"{ABLESCI_BASE_URL}/assist/detail?id={self.assist_id}"
        )
        entries: list[SupplementEntry] = []
        previous = self._load_manifest(Path(manifest["manifest_path"]))
        previous_names = {
            entry.get("id"): entry.get("filename")
            for entry in previous.get("entries", [])
        }
        for file in self.files:
            entries.append(
                {
                    "id": str(file["id"]),
                    "key": "",
                    "source_url": file["download_url"],
                    "filename": previous_names.get(str(file["id"]))
                    or file.get("filename")
                    or f"delivery-{file['id']}",
                    "label": file.get("label", ""),
                    "caption": "",
                    "md5": "",
                    "sha256": "",
                    "status": "pending",
                    "path": "",
                    "size": 0,
                    "error": "",
                    "retryable": False,
                    "attempts": 0,
                }
            )
        manifest.update(
            {
                "discovery_status": "success",
                "error": "",
                "retryable": False,
                "entries": entries,
            }
        )

    def _open_response(self, entry: SupplementEntry) -> Any:
        url, error = (
            self.client._resolve_download_url(  # noqa: SLF001 - shared native token/line selection
                entry["source_url"]
            )
        )
        if not url or error:
            raise requests.ConnectionError(error or "无法获取附件下载令牌")
        headers = {}
        if urlsplit(url).hostname != urlsplit(ABLESCI_BASE_URL).hostname:
            headers = {"Cookie": None, "Authorization": None}
        return self.session.get(url, stream=True, timeout=30, headers=headers)

    def _response_filename(self, entry: SupplementEntry, response: Any) -> str:
        # Response metadata is authoritative; link text can contain "下载".
        header = Message()
        header["Content-Disposition"] = response.headers.get("Content-Disposition", "")
        actual_name = header.get_filename()
        filename = (
            str(actual_name).replace("\\", "/").rsplit("/", 1)[-1]
            if actual_name
            else super()._response_filename(entry, response)
        )
        if not Path(filename).suffix:
            mime = (
                response.headers.get("Content-Type", "")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
            extension = (
                {
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
                    "text/csv": ".csv",
                }.get(mime)
                or mimetypes.guess_extension(mime)
                or ""
            )
            filename += extension
        return filename

    def _validate_file(self, entry: SupplementEntry, path: Path) -> None:
        with path.open("rb") as stream:
            head = stream.read(512).lstrip()
        if re.match(rb"(?is)<!doctype\s+html|<html\b|<head\b|<body\b", head):
            raise ValueError("收到 HTML 登录或错误页面，未保存为附件")
        suffix = Path(entry["filename"]).suffix.lower()
        if suffix in {".caj", ".epub", ".exe", ".msi", ".bat", ".cmd", ".ps1"}:
            raise ValueError("不是支持的科研附件格式")
        if suffix == ".pdf" and not head.startswith(b"%PDF"):
            raise ValueError("附件声明为 PDF，但内容不是 PDF")
        if suffix in {".doc", ".xls", ".ppt"} and not head.startswith(
            b"\xd0\xcf\x11\xe0"
        ):
            raise ValueError("Office 附件格式与内容不符")
        if suffix in {".zip", ".xlsx", ".docx", ".pptx"} or head.startswith(
            b"PK\x03\x04"
        ):
            try:
                with zipfile.ZipFile(path) as archive:
                    members = archive.infolist()
                    required = {
                        ".xlsx": "xl/workbook.xml",
                        ".docx": "word/document.xml",
                        ".pptx": "ppt/presentation.xml",
                    }.get(suffix)
                    if required and (
                        required not in archive.namelist()
                        or "[Content_Types].xml" not in archive.namelist()
                    ):
                        raise ValueError("Office 压缩容器缺少必要文件")
                    if (
                        len(members) > 5000
                        or sum(m.file_size for m in members) > 512 * 1024 * 1024
                    ):
                        raise ValueError("压缩包超过自动校验范围，请人工核对")
                    inventory = []
                    for member in members:
                        if member.is_dir():
                            continue
                        if member.file_size == 0 and PurePosixPath(
                            member.filename
                        ).suffix.lower() in {
                            ".pdf",
                            ".xlsx",
                            ".docx",
                            ".pptx",
                            ".xls",
                            ".doc",
                        }:
                            raise ValueError("压缩包含空文献文件")
                        name = member.filename.replace("\\", "/")
                        if (
                            PurePosixPath(name).is_absolute()
                            or ".." in PurePosixPath(name).parts
                            or re.match(r"^[A-Za-z]:", name)
                        ):
                            raise ValueError("压缩包含不安全路径")
                        if PurePosixPath(name).suffix.lower() in {".caj", ".epub"}:
                            raise ValueError("压缩包含平台禁止的文献格式")
                        digest = hashlib.md5()
                        with archive.open(member) as stream:
                            first = True
                            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                                if (
                                    first
                                    and PurePosixPath(name).suffix.lower() == ".pdf"
                                    and not chunk.lstrip().startswith(b"%PDF")
                                ):
                                    raise ValueError("压缩包中的 PDF 内容无效")
                                first = False
                                digest.update(chunk)
                        inventory.append(
                            {
                                "filename": name,
                                "size": member.file_size,
                                "md5": digest.hexdigest(),
                            }
                        )
                    if suffix == ".zip":
                        entry["archive_members"] = inventory
            except (zipfile.BadZipFile, RuntimeError) as exc:
                raise ValueError(f"压缩包损坏或无法验证: {exc}") from exc
