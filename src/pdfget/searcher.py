"""Paper search module.

Public API: ``PaperSearcher.search_papers(query, limit, source, ...)``.
All per-source raw API calls live as ``_search_*_api`` helpers; combined
modes (``both`` / ``all``) are inlined into ``search_papers`` rather than
exposed as a separate public method.
"""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from typing import Any

import requests

from .base.ncbi_base import NCBIBaseModule
from .config import DEFAULT_SOURCE, NCBI_API_KEY, NCBI_EMAIL
from .download_plan import build_dedupe_key
from .paper_schema import PaperRecord, normalize_paper_record

# Re-export so legacy imports keep working during the searcher-3 transition.
__all__ = ["PaperSearcher"]


class PaperSearcher(NCBIBaseModule):
    """Search papers across supported sources.

    The single public entry point is :meth:`search_papers`, which dispatches
    to per-source raw helpers (``_search_pubmed_api`` etc.) and to the
    in-class combined-mode private helper when ``source in {"both", "all"}``.
    """

    def __init__(
        self,
        session: requests.Session,
        email: str = "",
        api_key: str = "",
    ):
        email = email or NCBI_EMAIL
        api_key = api_key or NCBI_API_KEY
        super().__init__(session=session, email=email, api_key=api_key)
        self.europe_pmc_url = "https://www.ebi.ac.uk/europepmc/webservices/rest"
        self.default_source = DEFAULT_SOURCE

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def search_papers(
        self,
        query: str,
        limit: int = 50,
        source: str | None = None,
        *,
        require_pmcid: bool = False,
        include_arxiv: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Search ``query`` against ``source`` (``pubmed`` / ``europe_pmc`` /
        ``arxiv`` / ``both`` / ``all``); ``both`` and ``all`` de-duplicate by
        record identity. ``include_arxiv`` defaults to ``True`` for ``all``,
        ``False`` for ``both``.
        """
        effective_source = source or self.default_source

        if effective_source == "both":
            include = include_arxiv if include_arxiv is not None else False
            return self._combined(query, limit, include_arxiv=include)
        if effective_source == "all":
            include = include_arxiv if include_arxiv is not None else True
            return self._combined(query, limit, include_arxiv=include)
        if effective_source in {"pubmed", "europe_pmc", "arxiv", "openalex"}:
            return self._single_source(query, limit, effective_source, require_pmcid=require_pmcid)

        self.logger.warning(
            f"Unknown data source: {effective_source}, falling back to default"
        )
        return self._single_source(query, limit, self.default_source)

    # ------------------------------------------------------------------
    # Combined-mode aggregation
    # ------------------------------------------------------------------

    def _combined(
        self, query: str, limit: int, include_arxiv: bool
    ) -> list[dict[str, Any]]:
        """Run multiple single-source queries and de-duplicate by paper identity."""
        candidates: list[dict[str, Any]] = []
        candidates.extend(self._single_source(query, limit, "pubmed"))
        candidates.extend(self._single_source(query, limit, "europe_pmc"))
        if include_arxiv:
            candidates.extend(self._single_source(query, limit, "arxiv"))

        seen: dict[str, dict[str, Any]] = {}
        unique: list[dict[str, Any]] = []
        for paper in candidates:
            normalized = normalize_paper_record(
                paper, str(paper.get("source") or "")
            )
            key = build_dedupe_key(normalized)
            if not key:
                unique.append(paper)
                continue
            if key not in seen:
                paper["merged_sources"] = [
                    s for s in [str(paper.get("source") or "")] if s
                ]
                seen[key] = paper
                unique.append(paper)
                continue
            existing = seen[key]
            merged = existing.setdefault("merged_sources", [])
            source = str(paper.get("source") or "")
            if source and source not in merged:
                merged.append(source)
        return unique[:limit]

    def _single_source(
        self,
        query: str,
        limit: int,
        source: str,
        require_pmcid: bool = False,
    ) -> list[dict[str, Any]]:
        if source == "pubmed":
            self.logger.info(f"Searching papers (PubMed): {query}")
            return self._search_pubmed_api(self._parse_query_pubmed(query), limit)
        if source == "europe_pmc":
            self.logger.info(f"Searching papers (Europe PMC): {query}")
            return self._search_europepmc_api(
                self._parse_query_europepmc(query),
                limit,
                require_pmcid=require_pmcid,
            )
        if source == "arxiv":
            self.logger.info(f"Searching papers (arXiv): {query}")
            return self._search_arxiv_api(query, limit)
        if source == "openalex":
            self.logger.info(f"Searching papers (OpenAlex): {query}")
            return self._search_openalex_api(query, limit)
        self.logger.warning(f"single_source fell through: {source}")
        return []

    # ------------------------------------------------------------------
    # Query normalisation
    # ------------------------------------------------------------------

    def _parse_query_pubmed(self, query: str) -> str:
        if "year:" in query:
            year_match = re.search(r"year:(\d{4})", query)
            if year_match:
                year = year_match.group(1)
                query = query.replace(f"year:{year}", f"{year}[pdat]")

        if "journal:" in query:
            journal_match = re.search(r"journal:([^\s]+)", query)
            if journal_match:
                journal = journal_match.group(1)
                query = query.replace(f"journal:{journal}", f'"{journal}"[TA]')

        if "author:" in query:
            author_match = re.search(r"author:([^\s]+)", query)
            if author_match:
                author = journal_match.group(1) if False else author_match.group(1)
                query = query.replace(f"author:{author}", f"{author}[AU]")

        return query

    def _parse_query_europepmc(self, query: str) -> str:
        if "year:" in query:
            year_match = re.search(r"year:(\d{4})", query)
            if year_match:
                year = year_match.group(1)
                query = query.replace(f"year:{year}", f"FIRST_PDATE:{year}")
        return query

    def _normalize_paper_data(
        self, paper: dict[str, Any], source: str
    ) -> PaperRecord:
        return normalize_paper_record(paper, source)

    # ------------------------------------------------------------------
    # Raw API helpers (private)
    # ------------------------------------------------------------------

    def _search_pubmed_api(
        self, query: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        try:
            self._rate_limit()
            search_response = self.session.get(
                f"{self.base_url}esearch.fcgi",
                params={
                    "db": "pubmed",
                    "term": query,
                    "retmode": "json",
                    "retmax": limit,
                    **({"email": self.email} if self.email else {}),
                    **({"api_key": self.api_key} if self.api_key else {}),
                },
                timeout=self.config["timeouts"]["request"],
            )
            search_response.raise_for_status()
            pmids = search_response.json().get("esearchresult", {}).get("idlist", [])
            if not pmids:
                return []

            all_batches = []
            batch_size = 50
            for i in range(0, len(pmids), batch_size):
                batch_pmids = pmids[i : i + batch_size]
                self._rate_limit()
                summary_response = self.session.get(
                    f"{self.base_url}esummary.fcgi",
                    params={
                        "db": "pubmed",
                        "id": ",".join(batch_pmids),
                        "retmode": "json",
                        **({"email": self.email} if self.email else {}),
                        **({"api_key": self.api_key} if self.api_key else {}),
                    },
                    timeout=self.config["timeouts"]["request"],
                )
                summary_response.raise_for_status()
                all_batches.append(summary_response.json())

            papers: list[dict[str, Any]] = []
            for pmid in pmids:
                article_data = None
                for batch_data in all_batches:
                    article_data = batch_data.get("result", {}).get(pmid)
                    if article_data:
                        break

                if not article_data:
                    continue

                authors = [
                    author["name"]
                    for author in article_data.get("authors", [])
                    if "name" in author
                ]
                pubdate = article_data.get("pubdate", "")
                year_match = re.search(r"\d{4}", pubdate)
                year = year_match.group() if year_match else ""
                doi = ""
                for aid in article_data.get("articleids", []):
                    if aid.get("idtype") == "doi":
                        doi = aid.get("value", "")
                        break

                papers.append(
                    self._normalize_paper_data(
                        {
                            "pmid": pmid,
                            "doi": doi,
                            "title": article_data.get("title", ""),
                            "authors": authors,
                            "journal": article_data.get("fulljournalname", ""),
                            "year": year,
                            "abstract": "",
                        },
                        "pubmed",
                    )
                )

            return papers
        except requests.exceptions.Timeout:
            self.logger.error("PubMed search timed out")
            return []
        except requests.exceptions.RequestException as e:
            self.logger.error(f"PubMed search request failed: {str(e)}")
            return []
        except Exception as e:
            self.logger.error(f"PubMed search error: {str(e)}")
            return []

    def _search_europepmc_api(
        self, query: str, limit: int = 50, require_pmcid: bool = False
    ) -> list[dict[str, Any]]:
        try:
            search_url = f"{self.europe_pmc_url}/search"
            all_papers: list[dict[str, Any]] = []
            cursor_mark = "*"
            page_size = min(500, limit)
            total_fetched = 0

            full_query = f"({query}) AND pmcid:*" if require_pmcid and query.strip() else query
            if require_pmcid and not query.strip():
                full_query = "pmcid:*"

            while total_fetched < limit:
                response = self.session.get(
                    search_url,
                    params={
                        "query": full_query,
                        "resulttype": "core",
                        "format": "json",
                        "pageSize": page_size,
                        "cursorMark": cursor_mark,
                        "synonym": "true",
                        "fields": (
                            "pmid,doi,title,authorString,journalTitle,pubYear,"
                            "abstractText,pmcid,inPMC,source"
                        ),
                    },
                    timeout=self.config["timeouts"]["request"],
                )
                response.raise_for_status()
                data = response.json()

                for item in data.get("resultList", {}).get("result", []):
                    authors = [
                        author.strip()
                        for author in item.get("authorString", "").split(";")
                        if author.strip()
                    ]
                    all_papers.append(
                        self._normalize_paper_data(
                            {
                                "pmid": item.get("pmid", ""),
                                "doi": item.get("doi", ""),
                                "title": item.get("title", ""),
                                "authors": authors,
                                "journal": item.get("journalTitle", ""),
                                "year": str(item.get("pubYear", "")),
                                "abstract": item.get("abstractText", ""),
                                "pmcid": item.get("pmcid", ""),
                                "inPMC": item.get("inPMC", ""),
                            },
                            "europe_pmc",
                        )
                    )

                total_fetched = len(all_papers)
                next_cursor_mark = data.get("nextCursorMark", "")
                if not next_cursor_mark or next_cursor_mark == cursor_mark:
                    break
                cursor_mark = next_cursor_mark
                remaining = limit - total_fetched
                if remaining < page_size:
                    page_size = remaining
                time.sleep(0.1)

            return all_papers[:limit]
        except requests.exceptions.Timeout:
            self.logger.error("Europe PMC search timed out")
            return []
        except requests.exceptions.RequestException as e:
            self.logger.error(f"Europe PMC search request failed: {str(e)}")
            return []
        except Exception as e:
            self.logger.error(f"Europe PMC search error: {str(e)}")
            return []

    def _search_openalex_api(
        self, query: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        """OpenAlex works 搜索（官方免费 API）：语义匹配 + cursor 翻页。

        结果里带 PMCID 的记录可直接走 PMC 下载路由；DOI 记录在计划期
        自动进入 PMCID→OA 解析链。
        """
        papers: list[dict[str, Any]] = []
        cursor = "*"
        per_page = min(max(limit, 1), 200)
        try:
            while len(papers) < limit:
                params = {
                    "search": query,
                    "per-page": per_page,
                    "cursor": cursor,
                }
                if self.email:
                    params["mailto"] = self.email
                self._rate_limit()
                response = self.session.get(
                    "https://api.openalex.org/works",
                    params=params,
                    timeout=self.config["timeouts"]["request"],
                )
                if response.status_code != 200:
                    self.logger.warning(
                        f"OpenAlex 搜索失败: HTTP {response.status_code}"
                    )
                    break
                data = response.json()
                results = data.get("results") or []
                for work in results:
                    raw = self._openalex_work_to_raw(work)
                    if raw:
                        papers.append(self._normalize_paper_data(raw, "openalex"))
                next_cursor = (data.get("meta") or {}).get("next_cursor")
                if not next_cursor or not results:
                    break
                cursor = next_cursor
                time.sleep(0.1)
            return papers[:limit]
        except requests.exceptions.Timeout:
            self.logger.error("OpenAlex search timed out")
            return []
        except (requests.exceptions.RequestException, ValueError) as e:
            self.logger.error(f"OpenAlex search failed: {str(e)}")
            return []

    @staticmethod
    def _openalex_work_to_raw(work: dict[str, Any]) -> dict[str, Any] | None:
        """把 OpenAlex work 对象压成内部 raw 记录；无任何标识符时丢弃。"""
        ids = work.get("ids") or {}
        pmid = str(ids.get("pmid") or "")
        if pmid.startswith("https://pubmed.ncbi.nlm.nih.gov/"):
            pmid = pmid.rsplit("/", 1)[-1]
        pmcid = str(ids.get("pmcid") or "")
        doi = str(work.get("doi") or "")
        if doi.lower().startswith("https://doi.org/"):
            doi = doi[len("https://doi.org/") :]
        if not doi and not pmcid and not pmid:
            return None
        authors = [
            str(authorship.get("author", {}).get("display_name") or "")
            for authorship in work.get("authorships") or []
        ]
        primary = work.get("primary_location") or {}
        journal = str((primary.get("source") or {}).get("display_name") or "")
        return {
            "pmid": pmid,
            "doi": doi,
            "title": str(work.get("display_name") or ""),
            "authors": [a for a in authors if a],
            "journal": journal,
            "year": work.get("publication_year") or "",
            "published_at": "",
            "abstract": "",
            "pmcid": pmcid,
            "inPMC": "",
            "source": "openalex",
        }

    def _search_arxiv_api(
        self, query: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        try:
            time.sleep(3.0)
            response = self.session.get(
                "http://export.arxiv.org/api/query",
                params={
                    "search_query": f"all:{query}" if query.strip() else "all:*",
                    "start": 0,
                    "max_results": limit,
                },
                timeout=self.config["timeouts"]["request"],
            )
            response.raise_for_status()

            namespace = {
                "atom": "http://www.w3.org/2005/Atom",
                "arxiv": "http://arxiv.org/schemas/atom",
            }
            root = ET.fromstring(response.text)
            papers: list[dict[str, Any]] = []

            for entry in root.findall("atom:entry", namespace):
                entry_id = entry.findtext(
                    "atom:id", default="", namespaces=namespace
                )
                arxiv_id = entry_id.rsplit("/", 1)[-1] if entry_id else ""
                title = " ".join(
                    entry.findtext(
                        "atom:title", default="", namespaces=namespace
                    ).split()
                )
                abstract = " ".join(
                    entry.findtext(
                        "atom:summary", default="", namespaces=namespace
                    ).split()
                )
                published = entry.findtext(
                    "atom:published", default="", namespaces=namespace
                )
                authors = [
                    author.text.strip()
                    for author in entry.findall("atom:author/atom:name", namespace)
                    if author.text
                ]
                doi = entry.findtext(
                    "arxiv:doi", default="", namespaces=namespace
                )

                pdf_url = ""
                for link in entry.findall("atom:link", namespace):
                    if (
                        link.attrib.get("title") == "pdf"
                        or link.attrib.get("type") == "application/pdf"
                    ):
                        pdf_url = link.attrib.get("href", "")
                        break

                papers.append(
                    self._normalize_paper_data(
                        {
                            "pmid": "",
                            "doi": doi,
                            "title": title,
                            "authors": authors,
                            "journal": "",
                            "year": published[:4] if published else "",
                            "published_at": published,
                            "abstract": abstract,
                            "pmcid": "",
                            "inPMC": "",
                            "arxiv_id": arxiv_id,
                            "pdf_url": pdf_url,
                            "repository": "arxiv",
                            "download_type": "arxiv",
                        },
                        "arxiv",
                    )
                )

            return papers
        except requests.exceptions.Timeout:
            self.logger.error("arXiv search timed out")
            return []
        except (requests.exceptions.RequestException, ET.ParseError) as e:
            self.logger.error(f"arXiv search failed: {str(e)}")
            return []
