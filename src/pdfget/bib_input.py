"""
文献库文件解析模块（BibTeX / RIS）

把 Zotero/JabRef 等导出的 ``.bib`` / ``.ris`` 文献库解析为论文记录，
供统一输入链路（``pdfget -m library.bib -d``）直接使用。

只保留带 DOI 的条目：下载链路以 DOI 为驱动（PMCID/OA 解析均基于 DOI），
无 DOI 条目会被跳过并计数。解析目标是容忍式而非完备式——面向常见
导出格式（Zotero / JabRef / Mendeley），不处理 @string 宏展开。
"""

from __future__ import annotations

import re
from pathlib import Path

from .logger import get_logger

# @type{ 或 @type( 条目起始（type 大小写不敏感）
_ENTRY_START = re.compile(r"@(\w+)\s*([{(])", re.IGNORECASE)
# 解析时跳过的非数据条目
_SKIP_ENTRY_TYPES = {"comment", "string", "preamble"}
# RIS 标签行：两个字母数字标签 + 连字符（容忍 1-2 空格或制表符变体）
_RIS_LINE = re.compile(r"^([A-Z][A-Z0-9])\s*-\s?(.*)$")

_BIBTEX_SUFFIXES = (".bib", ".bibtex")


def parse_bibliography_file(path: str | Path) -> list[dict]:
    """解析 .bib / .ris 文献库文件，返回带 DOI 的论文记录列表。

    Returns:
        每条记录形如 ``{doi, title, authors(list), year, journal, source}``；
        无 DOI 的条目被跳过（计数写入日志）。

    Raises:
        ValueError: 文件扩展名不受支持。
    """
    file_path = Path(path)
    suffix = file_path.suffix.lower()
    text = file_path.read_text(encoding="utf-8", errors="replace")

    if suffix in _BIBTEX_SUFFIXES:
        entries = _parse_bibtex(text)
    elif suffix == ".ris":
        entries = _parse_ris(text)
    else:
        raise ValueError(f"不支持的文献库格式: {file_path}（支持 .bib/.bibtex/.ris）")

    with_doi = [entry for entry in entries if entry.get("doi")]
    skipped = len(entries) - len(with_doi)
    logger = get_logger(__name__)
    if entries:
        message = f"文献库解析: {len(with_doi)} 条带 DOI"
        if skipped:
            message += f"，跳过 {skipped} 条无 DOI 条目"
        logger.info(message)
    return with_doi


# ---------------------------------------------------------------------------
# BibTeX（容忍式解析：花括号配对 + 顶层切分）
# ---------------------------------------------------------------------------


def _parse_bibtex(text: str) -> list[dict]:
    """解析 BibTeX 文本，返回全部条目的字段字典（含无 DOI 条目）。"""
    papers: list[dict] = []
    for match in _ENTRY_START.finditer(text):
        entry_type = match.group(1).lower()
        if entry_type in _SKIP_ENTRY_TYPES:
            continue
        try:
            body, _ = _extract_delimited(text, match.end() - 1, match.group(2))
            fields = _split_entry_fields(body)
            paper = _bibtex_fields_to_paper(fields)
        except Exception:  # noqa: BLE001 - 单条目解析失败不影响其余条目
            continue
        if paper:
            papers.append(paper)
    return papers


def _extract_delimited(text: str, open_index: int, open_ch: str) -> tuple[str, int]:
    """从 ``open_index``（定界符位置）做配对扫描，返回 (体内文, 结束后索引)。"""
    close_ch = "}" if open_ch == "{" else ")"
    depth = 1
    index = open_index + 1
    length = len(text)
    while index < length and depth > 0:
        ch = text[index]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
        index += 1
    return text[open_index + 1 : index - 1], index


def _split_top_level(body: str, separator: str) -> list[str]:
    """按顶层分隔符切分（忽略花括号/引号内的分隔符）。"""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    in_quotes = False
    for ch in body:
        if ch == "{" and not in_quotes:
            depth += 1
        elif ch == "}" and not in_quotes:
            depth -= 1
        elif ch == '"':
            in_quotes = not in_quotes
        if ch == separator and depth == 0 and not in_quotes:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return parts


def _split_entry_fields(body: str) -> dict[str, str]:
    """把条目体切成字段字典：首段是引用 key，其余为 ``name = value``。"""
    segments = _split_top_level(body, ",")
    fields: dict[str, str] = {}
    for segment in segments[1:]:
        if "=" not in segment:
            continue
        name, _, value = segment.partition("=")
        fields[name.strip().lower()] = _parse_value(value)
    return fields


def _parse_value(value: str) -> str:
    """解析字段值：剥外层花括号/引号，合并 ``#`` 字符串拼接。"""
    segments = _split_top_level(value.strip(), "#")
    merged: list[str] = []
    for segment in segments:
        segment = segment.strip()
        if (segment.startswith("{") and segment.endswith("}")) or (
            segment.startswith('"') and segment.endswith('"') and len(segment) >= 2
        ):
            segment = segment[1:-1]
        merged.append(segment.strip())
    return "".join(merged)


def _clean_doi(value: str) -> str:
    """清洗 DOI：剥常见前缀，只保留 10. 开头的合法形状。"""
    doi = value.strip()
    lowered = doi.lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if lowered.startswith(prefix):
            doi = doi[len(prefix) :].strip()
            break
    doi = doi.strip(".,; \t")
    return doi if doi.startswith("10.") and "/" in doi else ""


def _bibtex_fields_to_paper(fields: dict[str, str]) -> dict | None:
    """从 BibTeX 字段组装论文记录；无 DOI 返回 None。"""
    doi = _clean_doi(fields.get("doi", ""))
    if not doi:
        return None

    year = fields.get("year") or ""
    if not year:
        date_match = re.search(r"\d{4}", fields.get("date", ""))
        year = date_match.group(0) if date_match else ""
    authors = [
        author.strip()
        for author in re.split(
            r"\s+and\s+", fields.get("author", ""), flags=re.IGNORECASE
        )
        if author.strip()
    ]
    journal = (
        fields.get("journal")
        or fields.get("journaltitle")
        or fields.get("booktitle")
        or ""
    )
    return {
        "doi": doi,
        "title": fields.get("title", "").strip(),
        "authors": authors,
        "year": year,
        "journal": journal.strip(),
        "source": "bibtex",
    }


# ---------------------------------------------------------------------------
# RIS（行式解析）
# ---------------------------------------------------------------------------


def _parse_ris(text: str) -> list[dict]:
    """解析 RIS 文本，返回全部记录的字段字典（含无 DOI 记录）。"""
    papers: list[dict] = []
    tags: dict[str, list[str]] = {}

    def _flush() -> None:
        if tags:
            paper = _ris_tags_to_paper(tags)
            if paper:
                papers.append(paper)

    for line in text.splitlines():
        match = _RIS_LINE.match(line.strip())
        if not match:
            continue
        tag, value = match.group(1), match.group(2).strip()
        if tag == "TY":
            _flush()
            tags = {}
            continue
        if tag == "ER":
            _flush()
            tags = {}
            continue
        tags.setdefault(tag, []).append(value)
    _flush()  # 文件末尾缺 ER 的兜底
    return papers


def _ris_tags_to_paper(tags: dict[str, list[str]]) -> dict | None:
    """从 RIS 标签组装论文记录；无 DOI 返回 None。"""
    doi = _clean_doi((tags.get("DO") or [""])[0])
    if not doi:
        return None
    title = (tags.get("TI") or tags.get("T1") or [""])[0]
    authors = [a.strip() for a in (tags.get("AU") or tags.get("A1") or []) if a.strip()]
    year = (tags.get("PY") or tags.get("Y1") or [""])[0]
    year_match = re.search(r"\d{4}", year)
    year = year_match.group(0) if year_match else ""
    journal = ""
    for tag in ("JO", "JF", "T2", "JA"):
        if tags.get(tag):
            journal = tags[tag][0]
            break
    return {
        "doi": doi,
        "title": title.strip(),
        "authors": authors,
        "year": year,
        "journal": journal.strip(),
        "source": "ris",
    }
