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
    return OAResolver(session=session, email="test@example.com")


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
        """每次请求前都应用限速"""
        resolver.rate_limiter = Mock()

        def _get(**kwargs):
            response = Mock()
            response.status_code = 404
            return response

        resolver.session = Mock()
        resolver.session.get.side_effect = _get

        resolver.resolve_oa_pdfs(["10.1000/a", "10.1000/b"])

        # 每个 DOI 依次查 Unpaywall + OpenAlex，各限速一次
        assert resolver.rate_limiter.wait_for_rate_limit.call_count == 4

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
