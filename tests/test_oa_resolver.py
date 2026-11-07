#!/usr/bin/env python3
"""测试 OA 解析器（Unpaywall / OpenAlex）的功能"""

from unittest.mock import Mock

import pytest
import requests

from pdfget.oa_resolver import OAResolver

pytestmark = pytest.mark.usefixtures("fast_sleep")


def _unpaywall_payload(
    is_oa: bool = True,
    best_url: str | None = "https://example.org/best.pdf",
    locations: list[dict] | None = None,
) -> dict:
    return {
        "is_oa": is_oa,
        "best_oa_location": {"url_for_pdf": best_url},
        "oa_locations": locations or [{"url_for_pdf": best_url}],
    }


def _openalex_payload(
    best_url: str | None = "https://example.org/openalex.pdf",
    locations: list[dict] | None = None,
) -> dict:
    return {
        "best_oa_location": {"pdf_url": best_url},
        "locations": locations or [{"pdf_url": best_url}],
    }


@pytest.fixture
def session():
    return Mock(spec=requests.Session)


@pytest.fixture
def resolver(session):
    # s2_api_key 显式置空：保证未配置 key 时该源不参与，隔离环境变量
    return OAResolver(session=session, email="test@example.com", s2_api_key="")


class TestOAResolver:
    """测试 OAResolver 类"""

    def test_unpaywall_hit(self, resolver, session):
        """Unpaywall 命中时返回直链与 unpaywall 来源"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = _unpaywall_payload(
            best_url="https://example.org/oa.pdf"
        )
        session.get.return_value = mock_response

        results = resolver.resolve_oa_pdfs(["10.1000/oa"])

        assert results == {"10.1000/oa": ("https://example.org/oa.pdf", "unpaywall")}
        call = session.get.call_args
        assert call.kwargs["url"] == "https://api.unpaywall.org/v2/10.1000/oa"
        assert call.kwargs["params"] == {"email": "test@example.com"}

    def test_openalex_fallback_after_unpaywall_miss(self, resolver, session):
        """Unpaywall 404 时降级 OpenAlex，来源记为 openalex"""
        unpaywall_resp = Mock()
        unpaywall_resp.status_code = 404
        openalex_resp = Mock()
        openalex_resp.status_code = 200
        openalex_resp.json.return_value = _openalex_payload(
            best_url="https://example.org/openalex.pdf"
        )
        session.get.side_effect = [unpaywall_resp, openalex_resp]

        results = resolver.resolve_oa_pdfs(["10.1000/fallback"])

        assert results == {
            "10.1000/fallback": ("https://example.org/openalex.pdf", "openalex")
        }
        assert session.get.call_count == 2
        second_call = session.get.call_args_list[1]
        assert (
            second_call.kwargs["url"]
            == "https://api.openalex.org/works/doi:10.1000/fallback"
        )

    def test_both_providers_miss_returns_empty(self, resolver, session):
        """两个源都未命中时 DOI 不进结果"""
        miss_resp = Mock()
        miss_resp.status_code = 404
        session.get.return_value = miss_resp

        results = resolver.resolve_oa_pdfs(["10.1000/paywalled"])

        assert results == {}

    def test_unpaywall_not_oa_falls_through_to_openalex(self, resolver, session):
        """Unpaywall 标记非 OA 时继续查 OpenAlex"""
        not_oa_resp = Mock()
        not_oa_resp.status_code = 200
        not_oa_resp.json.return_value = _unpaywall_payload(is_oa=False)
        openalex_resp = Mock()
        openalex_resp.status_code = 200
        openalex_resp.json.return_value = _openalex_payload(
            best_url="https://example.org/openalex.pdf"
        )
        session.get.side_effect = [not_oa_resp, openalex_resp]

        results = resolver.resolve_oa_pdfs(["10.1000/not-oa"])

        assert ("https://example.org/openalex.pdf", "openalex") in results.values()

    def test_scans_oa_locations_when_best_is_empty(self, resolver, session):
        """best_oa_location 直链为空时扫描 oa_locations 候选列表"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = _unpaywall_payload(
            best_url=None,
            locations=[
                {"url_for_pdf": None},
                {"url_for_pdf": "https://repo.example.org/copy.pdf"},
            ],
        )
        session.get.return_value = mock_response

        results = resolver.resolve_oa_pdfs(["10.1000/repo"])

        assert results == {
            "10.1000/repo": ("https://repo.example.org/copy.pdf", "unpaywall")
        }

    def test_rejects_landing_page_urls(self, resolver, session):
        """只接受 http(s) 开头的直链，落地页 URL 被拒绝"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = _unpaywall_payload(
            best_url="not-a-url", locations=[{"url_for_pdf": ""}]
        )
        openalex_resp = Mock()
        openalex_resp.status_code = 200
        openalex_resp.json.return_value = _openalex_payload(best_url=None, locations=[])
        session.get.side_effect = [mock_response, openalex_resp]

        results = resolver.resolve_oa_pdfs(["10.1000/landing"])

        assert results == {}

    def test_missing_email_skips_unpaywall(self, session):
        """无邮箱时跳过 Unpaywall，只查 OpenAlex"""
        resolver = OAResolver(session=session, email="")
        openalex_resp = Mock()
        openalex_resp.status_code = 200
        openalex_resp.json.return_value = _openalex_payload(
            best_url="https://example.org/openalex.pdf"
        )
        session.get.return_value = openalex_resp

        results = resolver.resolve_oa_pdfs(["10.1000/noemail"])

        assert results == {
            "10.1000/noemail": ("https://example.org/openalex.pdf", "openalex")
        }
        assert session.get.call_count == 1
        call = session.get.call_args
        assert "unpaywall" not in call.kwargs["url"]
        assert call.kwargs["params"] == {"mailto": ""} or call.kwargs["params"] is None

    def test_no_email_and_openalex_miss(self, session):
        """无邮箱且 OpenAlex 未命中时不抛异常"""
        resolver = OAResolver(session=session, email="")
        miss_resp = Mock()
        miss_resp.status_code = 404
        session.get.return_value = miss_resp

        assert resolver.resolve_oa_pdfs(["10.1000/paywalled"]) == {}

    def test_cache_prevents_second_query(self, resolver, session):
        """同一 DOI 二次查询走内存缓存，不发新请求"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = _unpaywall_payload()
        session.get.return_value = mock_response

        first = resolver.resolve_oa_pdfs(["10.1000/cached"])
        session.get.reset_mock()
        second = resolver.resolve_oa_pdfs(["10.1000/cached"])

        assert first == second
        session.get.assert_not_called()

    def test_cache_keeps_negative_results(self, resolver, session):
        """未命中的结果同样缓存，避免重复请求"""
        miss_resp = Mock()
        miss_resp.status_code = 404
        session.get.return_value = miss_resp

        resolver.resolve_oa_pdfs(["10.1000/missing"])
        session.get.reset_mock()
        again = resolver.resolve_oa_pdfs(["10.1000/missing"])

        assert again == {}
        session.get.assert_not_called()

    def test_malformed_json_does_not_raise(self, resolver, session):
        """JSON 损坏时降级而不是抛异常"""
        bad_json = Mock()
        bad_json.status_code = 200
        bad_json.json.side_effect = ValueError("bad json")
        openalex_resp = Mock()
        openalex_resp.status_code = 200
        openalex_resp.json.side_effect = ValueError("bad json")
        session.get.side_effect = [bad_json, openalex_resp]

        assert resolver.resolve_oa_pdfs(["10.1000/broken"]) == {}

    def test_request_exception_does_not_raise(self, resolver, session):
        """网络异常被吞掉，返回空结果"""
        session.get.side_effect = requests.ConnectionError("boom")

        assert resolver.resolve_oa_pdfs(["10.1000/netfail"]) == {}

    def test_rate_limiter_called_before_each_request(self, resolver):
        """每次请求前都应用对应源的限速"""
        resolver._unpaywall_limiter = Mock()
        resolver._openalex_limiter = Mock()
        resolver._s2_limiter = Mock()

        def _get(**kwargs):
            response = Mock()
            response.status_code = 404
            return response

        resolver.session = Mock()
        resolver.session.get.side_effect = _get

        resolver.resolve_oa_pdfs(["10.1000/a", "10.1000/b"])

        # 每个 DOI 依次查 Unpaywall + OpenAlex（无 key 不查 S2），各限速一次
        assert resolver._unpaywall_limiter.wait_for_rate_limit.call_count == 2
        assert resolver._openalex_limiter.wait_for_rate_limit.call_count == 2
        assert resolver._s2_limiter.wait_for_rate_limit.call_count == 0

    def test_doi_prefixes_are_normalized(self, resolver, session):
        """常见 DOI 前缀被归一化后查询"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = _unpaywall_payload()
        session.get.return_value = mock_response

        resolver.resolve_oa_pdfs(["https://doi.org/10.1000/prefixed"])

        call = session.get.call_args
        assert call.kwargs["url"] == "https://api.unpaywall.org/v2/10.1000/prefixed"

    def test_invalid_doi_is_skipped(self, resolver, session):
        """无法归一化的 DOI 不发起请求"""
        results = resolver.resolve_oa_pdfs(["", "   ", "https://doi.org/"])

        assert results == {}
        session.get.assert_not_called()

    def test_result_keys_match_input_strings(self, resolver, session):
        """结果键与传入字符串一致（含大小写变体共享缓存）"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = _unpaywall_payload()
        session.get.return_value = mock_response

        results = resolver.resolve_oa_pdfs(["10.1000/UPPER", "10.1000/upper"])

        assert set(results) == {"10.1000/UPPER", "10.1000/upper"}
        # 大小写不敏感：第二个变体走缓存，只发一次请求
        assert session.get.call_count == 1

    def test_empty_input_returns_empty(self, resolver, session):
        """空输入直接返回空映射"""
        assert resolver.resolve_oa_pdfs([]) == {}
        session.get.assert_not_called()


class TestSemanticScholar:
    """Semantic Scholar 第三源（需 API key，x-api-key 头）"""

    def _s2_payload(self, url: str | None) -> dict:
        return {"paperId": "abc", "openAccessPdf": {"url": url, "status": "Green"}}

    def test_s2_hit_as_third_fallback(self):
        """Unpaywall/OpenAlex 双未命中后 S2 命中，来源记为 semantic_scholar"""
        session = Mock(spec=requests.Session)
        unpaywall_miss = Mock(spec=requests.Response)
        unpaywall_miss.status_code = 404
        openalex_miss = Mock(spec=requests.Response)
        openalex_miss.status_code = 404
        s2_hit = Mock(spec=requests.Response)
        s2_hit.status_code = 200
        s2_hit.json.return_value = self._s2_payload("https://example.org/s2.pdf")
        session.get.side_effect = [unpaywall_miss, openalex_miss, s2_hit]

        resolver = OAResolver(
            session=session, email="test@example.com", s2_api_key="KEY123"
        )
        results = resolver.resolve_oa_pdfs(["10.1000/s2only"])

        assert results == {
            "10.1000/s2only": ("https://example.org/s2.pdf", "semantic_scholar")
        }
        s2_call = session.get.call_args_list[2]
        assert "semanticscholar.org" in s2_call.kwargs["url"]
        assert s2_call.kwargs["headers"] == {"x-api-key": "KEY123"}
        assert s2_call.kwargs["params"] == {"fields": "openAccessPdf"}

    def test_s2_skipped_without_key(self):
        """未配置 key 时 S2 完全不参与（不发请求）"""
        session = Mock(spec=requests.Session)
        miss = Mock(spec=requests.Response)
        miss.status_code = 404
        session.get.return_value = miss

        resolver = OAResolver(session=session, email="test@example.com", s2_api_key="")
        results = resolver.resolve_oa_pdfs(["10.1000/x"])

        assert results == {}
        assert all(
            "semanticscholar" not in c.kwargs.get("url", "")
            for c in session.get.call_args_list
        )

    def test_s2_empty_openaccess_url_is_miss(self):
        """openAccessPdf.url 为空串（付费墙）视为未命中"""
        session = Mock(spec=requests.Session)
        responses = [
            Mock(spec=requests.Response),
            Mock(spec=requests.Response),
            Mock(spec=requests.Response),
        ]
        for r in responses:
            r.status_code = 200
        responses[0].json.return_value = {"is_oa": False}
        responses[1].json.return_value = {
            "best_oa_location": {"pdf_url": None},
            "locations": [],
        }
        responses[2].json.return_value = self._s2_payload("")
        session.get.side_effect = responses

        resolver = OAResolver(
            session=session, email="test@example.com", s2_api_key="KEY123"
        )
        assert resolver.resolve_oa_pdfs(["10.1000/paywalled"]) == {}

    def test_s2_rate_limited_is_graceful_miss(self):
        """S2 429 时不抛异常、不阻塞计划期"""
        session = Mock(spec=requests.Session)
        rate_limited = Mock(spec=requests.Response)
        rate_limited.status_code = 429
        session.get.return_value = rate_limited

        resolver = OAResolver(
            session=session, email="test@example.com", s2_api_key="KEY123"
        )
        # 前两源直接 200-无OA，S2 429
        assert resolver.resolve_oa_pdfs(["10.1000/rate"]) == {}


class TestPreprint:
    """bioRxiv/medRxiv 预印本源（仅 10.1101 前缀 DOI）"""

    def _details(self, server: str, version: str = "2"):
        resp = Mock(spec=requests.Response)
        resp.status_code = 200
        resp.json.return_value = {
            "messages": [{"status": "ok"}],
            "collection": [
                {"version": "1", "doi": "10.1101/x"},
                {"version": version, "doi": "10.1101/x"},
            ],
        }
        return resp

    def test_non_preprint_doi_skips_preprint_queries(self):
        """非 10.1101 前缀完全不触发预印本查询"""
        session = Mock(spec=requests.Session)
        miss = Mock(spec=requests.Response)
        miss.status_code = 404
        session.get.return_value = miss

        resolver = OAResolver(session=session, email="t@e.com", s2_api_key="")
        resolver._preprint_limiter = Mock()
        resolver.resolve_oa_pdfs(["10.1000/normal"])

        assert resolver._preprint_limiter.wait_for_rate_limit.call_count == 0

    def test_new_biorxiv_prefix_triggers(self):
        """bioRxiv 2026 新 DOI 前缀 10.64898 同样触发预印本查询"""
        session = Mock(spec=requests.Session)
        details = Mock(spec=requests.Response)
        details.status_code = 200
        details.json.return_value = {
            "collection": [{"version": "2", "doi": "10.64898/x"}]
        }
        session.get.return_value = details

        resolver = OAResolver(session=session, email="t@e.com", s2_api_key="")
        results = resolver.resolve_oa_pdfs(["10.64898/2026.10.25.761658"])

        entry = results["10.64898/2026.10.25.761658"]
        assert entry[1] == "biorxiv"
        assert "10.64898/2026.10.25.761658v2.full.pdf" in entry[0]

    def test_biorxiv_hit_uses_latest_version(self):
        session = Mock(spec=requests.Session)
        session.get.return_value = self._details("biorxiv", version="3")

        resolver = OAResolver(session=session, email="t@e.com", s2_api_key="")
        results = resolver.resolve_oa_pdfs(["10.1101/2025.08.18.670855"])

        assert results == {
            "10.1101/2025.08.18.670855": (
                "https://www.biorxiv.org/content/10.1101/2025.08.18.670855v3.full.pdf",
                "biorxiv",
            )
        }

    def test_medrxiv_fallback(self):
        """bioRxiv 404 时降级 medRxiv"""
        session = Mock(spec=requests.Session)
        miss = Mock(spec=requests.Response)
        miss.status_code = 404
        hit = self._details("medrxiv", version="2")
        # 调用序列：Unpaywall → OpenAlex → biorxiv → medrxiv
        session.get.side_effect = [miss, miss, miss, hit]

        resolver = OAResolver(session=session, email="t@e.com", s2_api_key="")
        results = resolver.resolve_oa_pdfs(["10.1101/2025.01.01.111111"])

        assert results == {
            "10.1101/2025.01.01.111111": (
                "https://www.medrxiv.org/content/10.1101/2025.01.01.111111v2.full.pdf",
                "medrxiv",
            )
        }

    def test_both_servers_miss(self):
        session = Mock(spec=requests.Session)
        miss = Mock(spec=requests.Response)
        miss.status_code = 404
        session.get.return_value = miss

        resolver = OAResolver(session=session, email="t@e.com", s2_api_key="")
        assert resolver.resolve_oa_pdfs(["10.1101/2025.01.01.222222"]) == {}
