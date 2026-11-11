"""
PMC Open Access PDF 客户端（PMC Open Data Cloud Service）

通过 NCBI 官方 PMC Open Data（AWS Open Data）HTTPS 端点下载 PDF 文件。
旧版 PMC OA Web Service（oa.fcgi）与 legacy FTP 已于 2026 年 8 月停用，
本模块使用官方替代渠道：按 {PMCID}. 前缀列出对象，下载最新版本的 PDF。
"""

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from pathlib import Path

import requests

from .config import RATE_LIMIT
from .filename import make_pdf_filename
from .logger import get_logger
from .retry import retry_with_backoff
from .utils import RateLimiter

# 从 S3 key 提取文章版本号: "PMC7446157.2/PMC7446157.2.pdf" -> 2
_VERSION_PATTERN = re.compile(r"^PMC\d+\.(\d+)/")


class PMCOAService:
    """PMC Open Data Cloud Service 客户端"""

    def __init__(self, output_dir: str, session: requests.Session):
        """
        初始化 PMC Open Data 客户端

        Args:
            output_dir: 输出目录
            session: requests.Session 实例
        """
        self.logger = get_logger(__name__)
        self.output_dir = Path(output_dir)
        self.session = session

        # 确保输出目录存在
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # PMC Open Data（AWS Open Data）bucket 基地址
        self.open_data_base_url = "https://pmc-oa-opendata.s3.amazonaws.com"
        self.rate_limiter = RateLimiter(rate_limit=RATE_LIMIT)

    # ------------------------------------------------------------------
    # S3 对象列表查询
    # ------------------------------------------------------------------

    def _request_headers(self) -> dict[str, str]:
        """统一请求头，标识自动化工具身份"""
        return {"User-Agent": "PDFGet/1.0"}

    @retry_with_backoff()
    def _fetch_listing(self, params: dict[str, str]) -> requests.Response:
        """带重试地请求 S3 ListObjectsV2"""
        response = self.session.get(
            self.open_data_base_url,
            params=params,
            timeout=30,
            headers=self._request_headers(),
        )
        response.raise_for_status()
        return response

    def _list_article_files(self, pmcid: str, *, strict: bool = False) -> list[str]:
        """
        列出文章在 PMC Open Data 上的全部文件 key

        使用 {pmcid}. 作为前缀（尾点锚定，避免误匹配更长的 PMCID），
        返回所有版本下的 key，例如 PMC7446157.1/PMC7446157.1.pdf。

        Args:
            pmcid: PMCID（例如: PMC7446157）

        Returns:
            S3 key 列表，失败返回空列表
        """
        keys: list[str] = []
        continuation_token: str | None = None

        while True:
            params: dict[str, str] = {
                "list-type": "2",
                "prefix": f"{pmcid}.",
                "max-keys": "1000",
            }
            if continuation_token:
                params["continuation-token"] = continuation_token

            self.rate_limiter.wait_for_rate_limit()
            try:
                response = self._fetch_listing(params)
                root = ET.fromstring(response.text)
                if strict and root.tag.rsplit("}", 1)[-1] != "ListBucketResult":
                    raise ValueError("Invalid PMC S3 listing response")
            except requests.RequestException as e:
                if strict:
                    raise
                self.logger.error(f"Error listing files for {pmcid}: {e}")
                return []
            except ET.ParseError as e:
                if strict:
                    raise
                self.logger.error(f"Error parsing listing XML for {pmcid}: {e}")
                return []

            keys.extend(elem.text for elem in _iter_local(root, "Key") if elem.text)

            if _find_local_text(root, "IsTruncated") != "true":
                return keys

            continuation_token = _find_local_text(root, "NextContinuationToken")
            if not continuation_token:
                if strict:
                    raise ValueError("PMC listing truncated without continuation token")
                self.logger.warning(f"Listing for {pmcid} truncated without token")
                return keys

    @staticmethod
    def _select_pdf_key(keys: list[str]) -> str | None:
        """
        从 key 列表中选出最新版本的 PDF key

        S3 按字典序返回，".10" 会排在 ".2" 之前，
        因此解析版本号数字后取最大。

        Args:
            keys: S3 key 列表

        Returns:
            最新版本的 PDF key，无 PDF 返回 None
        """
        # Supplementary PDFs share the article prefix. Only the canonical
        # {PMCID}.{version}.pdf is the article itself.
        pdf_keys = [
            key
            for key in keys
            if key.lower().endswith(".pdf")
            and (
                not _VERSION_PATTERN.match(key)
                or key.rsplit("/", 1)[-1] == key.split("/", 1)[0] + ".pdf"
            )
        ]
        if not pdf_keys:
            return None

        def version(key: str) -> int:
            match = _VERSION_PATTERN.match(key)
            return int(match.group(1)) if match else 0

        return max(pdf_keys, key=version)

    # ------------------------------------------------------------------
    # 文件下载
    # ------------------------------------------------------------------

    @retry_with_backoff()
    def _fetch_file(self, url: str) -> requests.Response:
        """带重试地请求文件内容"""
        response = self.session.get(
            url, stream=True, timeout=30, headers=self._request_headers()
        )
        response.raise_for_status()
        return response

    def _download_file(
        self, url: str, output_path: str, description: str = "file"
    ) -> bool:
        """
        下载文件

        Args:
            url: 下载 URL
            output_path: 输出文件路径
            description: 文件描述

        Returns:
            下载成功返回 True，失败返回 False
        """
        self.logger.info(f"Downloading {description} from {url}")
        self.rate_limiter.wait_for_rate_limit()

        try:
            response = self._fetch_file(url)

            # 确保父目录存在
            Path(output_path).parent.mkdir(parents=True, exist_ok=True)

            with open(output_path, "wb") as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)

            self.logger.info(f"Successfully downloaded {description} to {output_path}")
            return True

        except requests.RequestException as e:
            self.logger.error(f"Failed to download {description}: {e}")
            return False
        except OSError as e:
            self.logger.error(f"Failed to save {description}: {e}")
            return False

    # ------------------------------------------------------------------
    # 入口
    # ------------------------------------------------------------------

    def process_pmcid(self, pmcid: str, doi: str | None = None) -> bool:
        """
        处理单个 PMCID，从 PMC Open Data 下载最新版本的 PDF

        文章不在 OA 子集或出版社未授权 PDF 分发时，S3 上没有 PDF key，
        语义等价于旧版 OA Web Service 的 idIsNotOpenAccess 错误。

        Args:
            pmcid: PMCID
            doi: DOI（可选，用于命名）

        Returns:
            成功返回 True，失败返回 False
        """
        self.logger.debug(f"Processing {pmcid}")

        keys = self._list_article_files(pmcid)
        if not keys:
            self.logger.warning(f"No files found for {pmcid}")
            return False

        pdf_key = self._select_pdf_key(keys)
        if pdf_key is None:
            self.logger.warning(f"No PDF available for {pmcid} in PMC Open Data")
            return False

        pdf_url = f"{self.open_data_base_url}/{pdf_key}"
        pdf_name = make_pdf_filename(pmcid, doi)
        pdf_path = self.output_dir / pdf_name

        return self._download_file(pdf_url, str(pdf_path), f"PDF for {pmcid}")


def _iter_local(root: ET.Element, name: str) -> Iterator[ET.Element]:
    """迭代指定局部标签名的元素（忽略 XML 命名空间）"""
    for elem in root.iter():
        if isinstance(elem.tag, str) and elem.tag.rsplit("}", 1)[-1] == name:
            yield elem


def _find_local_text(root: ET.Element, name: str) -> str | None:
    """返回第一个指定局部标签名元素的文本（忽略 XML 命名空间）"""
    for elem in _iter_local(root, name):
        return elem.text
    return None
