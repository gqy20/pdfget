#!/usr/bin/env python3
"""测试 OpenAlex 搜索源（JSON 解析、dispatch、cursor 翻页、错误容忍）。"""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest
import requests

from pdfget.searcher import PaperSearcher


def _openalex_page(results: list[dict], next_cursor: str | None = None) -> Mock:
    response = Mock(spec=requests.Response)
    response.status_code = 200
    meta = {"count": 100}
    if next_cursor:
        meta["next_cursor"] = next_cursor
    response.json.return_value = {"meta": meta, "results": results}
    return response


def _work(
    doi: str = "10.1000/work",
    *,
    pmcid: str = "",
    pmid: str = "",
    title: str = "A Work",
    year: int | None = 2024,
) -> dict:
    ids: dict = {}
    if pmid:
        ids["pmid"] = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}"
    if pmcid:
        ids["pmcid"] = pmcid
    ids["doi"] = f"https://doi.org/{doi}"
    return {
        "ids": ids,
        "doi": f"https://doi.org/{doi}",
        "display_name": title,
        "publication_year": year,
        "authorships": [
            {"author": {"display_name": "Alice Smith"}},
            {"author": {"display_name": "Bob Lee"}},
            {"author": {"display_name": ""}},
        ],
        "primary_location": {"source": {"display_name": "Some Journal"}},
    }


@pytest.fixture
def session():
    return Mock(spec=requests.Session)


@pytest.fixture
def searcher(session):
    return PaperSearcher(session, email="test@example.com")


class TestOpenAlexSearch:
    def test_parses_works_and_attaches_pmcid(self, searcher, session):
        session.get.return_value = _openalex_page(
            [
                _work("10.1000/with-pmc", pmcid="PMC123", pmid="456"),
                _work("10.1000/doi-only"),
            ]
        )

        papers = searcher._search_openalex_api("crispr", limit=10)

        assert len(papers) == 2
        first = papers[0]
        assert first["source"] == "openalex"
        assert first["pmcid"] == "PMC123"
        assert first["pmid"] == "456"
        assert first["doi"] == "10.1000/with-pmc"
        assert first["title"] == "A Work"
        assert first["authors"] == ["Alice Smith", "Bob Lee"]
        assert first["journal"] == "Some Journal"
        assert first["year"] == "2024"
        # 礼貌池参数
        call = session.get.call_args
        assert call.kwargs["params"]["mailto"] == "test@example.com"
        assert call.kwargs["params"]["cursor"] == "*"

    def test_work_without_identifiers_dropped(self, searcher, session):
        bare = _work("10.1000/bare")
        bare["ids"] = {"doi": ""}
        bare["doi"] = ""
        session.get.return_value = _openalex_page([bare])

        assert searcher._search_openalex_api("q", limit=10) == []

    def test_cursor_pagination(self, searcher, session):
        page1 = _openalex_page([_work("10.1000/a", title="First")], next_cursor="c2")
        page2 = _openalex_page([_work("10.1000/b", title="Second")])
        session.get.side_effect = [page1, page2]

        papers = searcher._search_openalex_api("q", limit=10)

        assert [p["doi"] for p in papers] == ["10.1000/a", "10.1000/b"]
        assert session.get.call_args_list[1].kwargs["params"]["cursor"] == "c2"

    def test_limit_respected_across_pages(self, searcher, session):
        page1 = _openalex_page(
            [_work("10.1000/a"), _work("10.1000/b")], next_cursor="c2"
        )
        page2 = _openalex_page([_work("10.1000/c")])
        session.get.side_effect = [page1, page2]

        papers = searcher._search_openalex_api("q", limit=2)

        assert len(papers) == 2

    def test_http_error_returns_empty(self, searcher, session):
        bad = Mock(spec=requests.Response)
        bad.status_code = 500
        session.get.return_value = bad

        assert searcher._search_openalex_api("q", limit=10) == []

    def test_network_exception_returns_empty(self, searcher, session):
        session.get.side_effect = requests.ConnectionError("boom")

        assert searcher._search_openalex_api("q", limit=10) == []

    def test_search_papers_dispatches_openalex(self, searcher):
        with patch.object(
            searcher,
            "_search_openalex_api",
            return_value=[{"source": "openalex", "doi": "10.1000/x"}],
        ) as mock_search:
            papers = searcher.search_papers("crispr", 5, source="openalex")

        mock_search.assert_called_once_with("crispr", 5)
        assert papers[0]["source"] == "openalex"

    def test_unknown_source_still_falls_back(self, searcher):
        with patch.object(
            searcher, "_search_pubmed_api", return_value=[]
        ) as mock_pubmed:
            searcher.search_papers("q", 5, source="not_a_source")
        mock_pubmed.assert_called_once()
