"""
OA解析器模块

通过 Unpaywall、OpenAlex 和 Semantic Scholar 官方 API 将 DOI 解析为
开放获取（OA）PDF 直链。只接受明确的 PDF 直链字段（url_for_pdf /
pdf_url / openAccessPdf.url），拒绝落地页 URL。
解析结果供 download_plan 注入 ``pdf_url``，走既有 ``direct_pdf`` 策略下载。
"""

from __future__ import annotations

from typing import Any

import requests

from .config import (
    OA_OPENALEX_RATE_LIMIT,
    OA_PREPRINT_RATE_LIMIT,
    OA_QUERY_TIMEOUT,
    OA_S2_RATE_LIMIT,
    OA_UNPAYWALL_RATE_LIMIT,
    S2_API_KEY,
)
from .logger import get_logger
from .retry import retry_with_backoff
from .utils import RateLimiter


class OAResolver:
    """OA解析器 - 将 DOI 解析为开放获取 PDF 直链。

    Public API:

    - ``resolve_oa_pdfs(dois)`` — the only public entry point.

    All other methods are private strategy/internal helpers and may
    change between releases without notice.
    """

    # Unpaywall API 端点（查询需要 email 参数）
    UNPAYWALL_API_URL = "https://api.unpaywall.org/v2/"

    # OpenAlex API 端点（mailto 可选，用于进入礼貌池）
    OPENALEX_API_URL = "https://api.openalex.org/works/"

    # Semantic Scholar API 端点（需要免费 API key，x-api-key 头传递）
    S2_API_URL = "https://api.semanticscholar.org/graph/v1/paper/"

    def __init__(
        self,
        session: requests.Session,
        email: str = "",
        s2_api_key: str = "",
    ):
        """
        初始化OA解析器

        Args:
            session: requests.Session实例
            email: 联系邮箱（Unpaywall 必需；OpenAlex 可选，用于礼貌池）
            s2_api_key: Semantic Scholar API key；未配置时该源不参与解析
        """
        self.session = session
        self.email = (email or "").strip()
        self.s2_api_key = (s2_api_key or S2_API_KEY).strip()
        self.logger = get_logger(__name__)
        # 分源限速：Unpaywall 1/s（礼貌约定）、OpenAlex 5/s（礼貌池）、S2 1/s（免费档）
        self._unpaywall_limiter = RateLimiter(rate_limit=OA_UNPAYWALL_RATE_LIMIT)
        self._openalex_limiter = RateLimiter(rate_limit=OA_OPENALEX_RATE_LIMIT)
        self._s2_limiter = RateLimiter(rate_limit=OA_S2_RATE_LIMIT)
        self._preprint_limiter = RateLimiter(rate_limit=OA_PREPRINT_RATE_LIMIT)
        # 内存缓存：按归一化 DOI 记录命中与未命中，避免同一轮重复查询
        self._cache: dict[str, tuple[str, str] | None] = {}

    def resolve_oa_pdfs(self, dois: list[str]) -> dict[str, tuple[str, str]]:
        """
        批量解析 DOI 到 OA PDF 直链

        Args:
            dois: DOI 字符串列表

        Returns:
            DOI 到 (pdf_url, provider) 的映射；只有解析出直链的 DOI 会出现在结果里，
            键与传入的 DOI 字符串保持一致
        """
        results: dict[str, tuple[str, str]] = {}
        queried = 0

        for key in dois:
            doi = self._normalize_doi(key)
            if not doi:
                continue
            if doi in self._cache:
                cached = self._cache[doi]
                if cached:
                    results[key] = cached
                continue

            queried += 1
            resolution = self._resolve_one(doi)
            self._cache[doi] = resolution
            if resolution:
                results[key] = resolution

        if queried:
            self.logger.info(
                f"OA 解析完成: {len(results)}/{queried} 个 DOI 找到 OA PDF 直链"
            )
        return results

    # ------------------------------------------------------------------
    # Per-DOI resolution strategies (private)
    # ------------------------------------------------------------------

    def _resolve_one(self, doi: str) -> tuple[str, str] | None:
        """单个 DOI 的解析：Unpaywall → OpenAlex → Semantic Scholar（需 key）。"""
        if self.email:
            url = self._query_unpaywall(doi)
            if url:
                self.logger.debug(f"Unpaywall 命中: {doi} -> {url}")
                return url, "unpaywall"

        url = self._query_openalex(doi)
        if url:
            self.logger.debug(f"OpenAlex 命中: {doi} -> {url}")
            return url, "openalex"

        if self.s2_api_key:
            url = self._query_s2(doi)
            if url:
                self.logger.debug(f"Semantic Scholar 命中: {doi} -> {url}")
                return url, "semantic_scholar"

        # bioRxiv 2026 起启用新前缀 10.64898；两个已知预印本前缀之外的 DOI 不触发
        if doi.startswith(("10.1101/", "10.64898/")):
            preprint = self._query_preprint(doi)
            if preprint:
                self.logger.debug(f"预印本命中: {doi} -> {preprint[0]}")
                return preprint

        return None

    def _query_unpaywall(self, doi: str) -> str | None:
        """通过 Unpaywall API 查询 OA PDF 直链。"""
        self._unpaywall_limiter.wait_for_rate_limit()
        try:
            response = self._make_request_with_retry(
                url=f"{self.UNPAYWALL_API_URL}{doi}",
                params={"email": self.email},
                timeout=OA_QUERY_TIMEOUT,
            )
            if not response or response.status_code != 200:
                self.logger.debug(f"Unpaywall 无结果 ({doi})")
                return None

            data = response.json()
            if not data.get("is_oa"):
                return None
            return self._pick_pdf_url(
                data.get("best_oa_location") or {},
                key="url_for_pdf",
                locations=data.get("oa_locations") or [],
            )
        except Exception as e:
            self.logger.debug(f"Unpaywall 查询异常 ({doi}): {e}")
            return None

    def _query_openalex(self, doi: str) -> str | None:
        """通过 OpenAlex API 查询 OA PDF 直链。"""
        self._openalex_limiter.wait_for_rate_limit()
        params = {"mailto": self.email} if self.email else None
        try:
            response = self._make_request_with_retry(
                url=f"{self.OPENALEX_API_URL}doi:{doi}",
                params=params,
                timeout=OA_QUERY_TIMEOUT,
            )
            if not response or response.status_code != 200:
                self.logger.debug(f"OpenAlex 无结果 ({doi})")
                return None

            data = response.json()
            return self._pick_pdf_url(
                data.get("best_oa_location") or {},
                key="pdf_url",
                locations=data.get("locations") or [],
            )
        except Exception as e:
            self.logger.debug(f"OpenAlex 查询异常 ({doi}): {e}")
            return None

    def _query_s2(self, doi: str) -> str | None:
        """通过 Semantic Scholar API 查询 OA PDF 直链（openAccessPdf.url）。"""
        self._s2_limiter.wait_for_rate_limit()
        try:
            # 429 属常见情况（共享池/限额），快速失败避免拖慢计划期
            response = self._make_request_with_retry(
                url=f"{self.S2_API_URL}DOI:{doi}",
                params={"fields": "openAccessPdf"},
                headers={"x-api-key": self.s2_api_key},
                timeout=OA_QUERY_TIMEOUT,
                max_retries=1,
            )
            if not response or response.status_code != 200:
                self.logger.debug(f"Semantic Scholar 无结果 ({doi})")
                return None

            data = response.json()
            if not isinstance(data, dict):
                return None
            open_access = data.get("openAccessPdf") or {}
            candidate = str(open_access.get("url") or "").strip()
            return candidate if candidate.startswith("http") else None
        except Exception as e:
            self.logger.debug(f"Semantic Scholar 查询异常 ({doi}): {e}")
            return None

    def _query_preprint(self, doi: str) -> tuple[str, str] | None:
        """bioRxiv/medRxiv 预印本解析（仅 10.1101 前缀 DOI 到达这里）。

        details 端点返回 ``collection``（含全部版本），取最新版本的
        version 号构造标准 PDF 直链；bioRxiv 未命中时降级 medRxiv。
        """
        for server in ("biorxiv", "medrxiv"):
            url = self._preprint_pdf_url(doi, server)
            if url:
                return url, server
        return None

    def _preprint_pdf_url(self, doi: str, server: str) -> str | None:
        self._preprint_limiter.wait_for_rate_limit()
        try:
            response = self._make_request_with_retry(
                url=f"https://api.biorxiv.org/details/{server}/{doi}",
                timeout=OA_QUERY_TIMEOUT,
                max_retries=1,
            )
            if not response or response.status_code != 200:
                self.logger.debug(f"{server} 无结果 ({doi})")
                return None
            data = response.json()
            collection = data.get("collection") or [] if isinstance(data, dict) else []
            if not collection:
                return None
            version = str(collection[-1].get("version") or "1")
            host = "www.biorxiv.org" if server == "biorxiv" else "www.medrxiv.org"
            return f"https://{host}/content/{doi}v{version}.full.pdf"
        except Exception as e:
            self.logger.debug(f"预印本解析异常 ({doi}/{server}): {e}")
            return None

    # ------------------------------------------------------------------
    # Response parsing / request helpers (private)
    # ------------------------------------------------------------------

    @staticmethod
    def _pick_pdf_url(
        best_location: dict[str, Any],
        *,
        key: str,
        locations: list[dict[str, Any]],
    ) -> str | None:
        """优先取 best_location 的 PDF 直链，为空时扫描候选位置列表。"""
        candidate = str(best_location.get(key) or "").strip()
        if candidate.startswith("http"):
            return candidate
        for location in locations:
            if not isinstance(location, dict):
                continue
            candidate = str(location.get(key) or "").strip()
            if candidate.startswith("http"):
                return candidate
        return None

    def _make_request_with_retry(
        self, max_retries: int = 3, **kwargs: Any
    ) -> requests.Response | None:
        """带重试的 GET 请求；重试耗尽或异常时返回 None。"""
        retry_decorator = retry_with_backoff(max_retries=max_retries)

        @retry_decorator
        def _request() -> requests.Response:
            return self.session.get(**kwargs)

        try:
            response: requests.Response = _request()
            return response
        except Exception as e:
            self.logger.debug(f"OA 解析请求失败（重试后仍失败）: {e}")
            return None

    def _normalize_doi(self, value: str) -> str:
        """去掉常见 DOI 前缀与空白，返回小写形式（DOI 大小写不敏感）。"""
        doi = (value or "").strip()
        lowered = doi.lower()
        for prefix in (
            "https://doi.org/",
            "http://doi.org/",
            "https://dx.doi.org/",
            "http://dx.doi.org/",
            "doi.org/",
            "doi:",
        ):
            if lowered.startswith(prefix):
                doi = doi[len(prefix) :].strip()
                break
        return doi.lower()
