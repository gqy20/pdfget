#!/usr/bin/env python3
"""
测试 PMC Open Data Cloud Service 功能

PMC OA Web Service（oa.fcgi）已于 2026 年 8 月停用，
本文件针对迁移后的 AWS Open Data HTTPS 渠道。
"""

from unittest.mock import Mock, patch

import pytest
import requests

from pdfget.filename import make_pdf_filename
from pdfget.pmc_oa_service import PMCOAService

# 真实 S3 ListObjectsV2 响应结构（参照 PMC7446157 的实际返回构造）
LISTING_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <Name>pmc-oa-opendata</Name>
  <Prefix>PMC7446157.</Prefix>
  <KeyCount>5</KeyCount>
  <MaxKeys>1000</MaxKeys>
  <IsTruncated>false</IsTruncated>
  <Contents>
    <Key>PMC7446157.1/12916_2020_1690_MOESM1_ESM.docx</Key>
  </Contents>
  <Contents>
    <Key>PMC7446157.1/PMC7446157.1.json</Key>
  </Contents>
  <Contents>
    <Key>PMC7446157.1/PMC7446157.1.pdf</Key>
  </Contents>
  <Contents>
    <Key>PMC7446157.1/PMC7446157.1.txt</Key>
  </Contents>
  <Contents>
    <Key>PMC7446157.1/PMC7446157.1.xml</Key>
  </Contents>
</ListBucketResult>
"""

TRUNCATED_LISTING_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <Name>pmc-oa-opendata</Name>
  <Prefix>PMC7446157.</Prefix>
  <IsTruncated>true</IsTruncated>
  <NextContinuationToken>token-abc</NextContinuationToken>
  <Contents>
    <Key>PMC7446157.1/PMC7446157.1.json</Key>
  </Contents>
</ListBucketResult>
"""

SECOND_PAGE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <Name>pmc-oa-opendata</Name>
  <Prefix>PMC7446157.</Prefix>
  <IsTruncated>false</IsTruncated>
  <Contents>
    <Key>PMC7446157.2/PMC7446157.2.pdf</Key>
  </Contents>
</ListBucketResult>
"""


def _mock_listing_response(xml_text: str) -> Mock:
    """构造 200 的 S3 列表响应 mock"""
    response = Mock(spec=requests.Response)
    response.status_code = 200
    response.text = xml_text
    return response


class TestPMCOAService:
    """测试 PMCOAService 类（PMC Open Data 后端）"""

    @pytest.fixture
    def session(self):
        """创建模拟的 session"""
        return Mock(spec=requests.Session)

    @pytest.fixture
    def tmp_dir(self, tmp_path):
        """创建临时目录"""
        return tmp_path / "pdfs"

    # ------------------------------------------------------------------
    # 初始化
    # ------------------------------------------------------------------

    def test_init(self, session, tmp_dir):
        """初始化：创建实例、确保输出目录存在、记录 Open Data 基地址"""
        assert not tmp_dir.exists()

        service = PMCOAService(str(tmp_dir), session)

        assert service.output_dir == tmp_dir
        assert service.session == session
        assert service.open_data_base_url == "https://pmc-oa-opendata.s3.amazonaws.com"
        assert tmp_dir.exists()

    # ------------------------------------------------------------------
    # _list_article_files
    # ------------------------------------------------------------------

    def test_list_article_files_success(self, session, tmp_dir):
        """成功列出文章文件 key，请求带尾点锚定前缀"""
        service = PMCOAService(str(tmp_dir), session)
        session.get.return_value = _mock_listing_response(LISTING_XML)

        keys = service._list_article_files("PMC7446157")

        assert keys == [
            "PMC7446157.1/12916_2020_1690_MOESM1_ESM.docx",
            "PMC7446157.1/PMC7446157.1.json",
            "PMC7446157.1/PMC7446157.1.pdf",
            "PMC7446157.1/PMC7446157.1.txt",
            "PMC7446157.1/PMC7446157.1.xml",
        ]

        session.get.assert_called_once()
        params = session.get.call_args.kwargs["params"]
        assert params["list-type"] == "2"
        # 尾点锚定：避免 PMC7446157 误匹配 PMC74461570
        assert params["prefix"] == "PMC7446157."
        assert params["max-keys"] == "1000"

    def test_list_article_files_http_error(self, session, tmp_dir):
        """HTTP 错误（不可重试状态码）返回空列表"""
        service = PMCOAService(str(tmp_dir), session)

        error = requests.HTTPError("500 Server Error")
        error.response = Mock(spec=requests.Response)
        error.response.status_code = 500

        response = _mock_listing_response(LISTING_XML)
        response.raise_for_status = Mock(side_effect=error)
        session.get.return_value = response

        assert service._list_article_files("PMC7446157") == []

    @pytest.mark.usefixtures("fast_sleep")
    def test_list_article_files_network_error(self, session, tmp_dir):
        """网络异常经重试后仍失败，返回空列表"""
        service = PMCOAService(str(tmp_dir), session)
        session.get.side_effect = requests.ConnectionError("connection refused")

        assert service._list_article_files("PMC7446157") == []
        assert session.get.call_count >= 2

    def test_list_article_files_parse_error(self, session, tmp_dir):
        """XML 解析失败返回空列表"""
        service = PMCOAService(str(tmp_dir), session)
        session.get.return_value = _mock_listing_response("<not-xml")

        assert service._list_article_files("PMC7446157") == []

    def test_list_article_files_empty_listing(self, session, tmp_dir):
        """无匹配 key（文章不在 OA 子集）返回空列表"""
        empty_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
          <Name>pmc-oa-opendata</Name>
          <KeyCount>0</KeyCount>
          <IsTruncated>false</IsTruncated>
        </ListBucketResult>
        """
        service = PMCOAService(str(tmp_dir), session)
        session.get.return_value = _mock_listing_response(empty_xml)

        assert service._list_article_files("PMC9999999") == []

    @pytest.mark.usefixtures("fast_sleep")
    def test_list_article_files_pagination(self, session, tmp_dir):
        """IsTruncated 时跟随 continuation token 翻页并合并结果"""
        service = PMCOAService(str(tmp_dir), session)
        session.get.side_effect = [
            _mock_listing_response(TRUNCATED_LISTING_XML),
            _mock_listing_response(SECOND_PAGE_XML),
        ]

        keys = service._list_article_files("PMC7446157")

        assert keys == [
            "PMC7446157.1/PMC7446157.1.json",
            "PMC7446157.2/PMC7446157.2.pdf",
        ]
        assert session.get.call_count == 2
        second_params = session.get.call_args_list[1].kwargs["params"]
        assert second_params["continuation-token"] == "token-abc"

    # ------------------------------------------------------------------
    # _select_pdf_key
    # ------------------------------------------------------------------

    def test_select_pdf_key_prefers_highest_version(self):
        """多版本时按版本号数字取最大（.10 > .9 > .2 > .1，非字典序）"""
        keys = [
            "PMC10009416.1/PMC10009416.1.pdf",
            "PMC10009416.10/PMC10009416.10.pdf",
            "PMC10009416.2/PMC10009416.2.pdf",
            "PMC10009416.9/PMC10009416.9.pdf",
        ]
        assert PMCOAService._select_pdf_key(keys) == "PMC10009416.10/PMC10009416.10.pdf"

    def test_select_pdf_key_ignores_non_pdf(self):
        """只考虑 .pdf 结尾的 key"""
        keys = [
            "PMC7446157.1/PMC7446157.1.json",
            "PMC7446157.1/PMC7446157.1.txt",
            "PMC7446157.1/PMC7446157.1.xml",
        ]
        assert PMCOAService._select_pdf_key(keys) is None

    def test_select_pdf_key_falls_back_to_version_zero(self):
        """无法解析版本号的 key 视为版本 0，仍可被选中"""
        keys = ["unknown-prefix/article.pdf"]
        assert PMCOAService._select_pdf_key(keys) == "unknown-prefix/article.pdf"

    # ------------------------------------------------------------------
    # _download_file
    # ------------------------------------------------------------------

    def test_download_file_success(self, session, tmp_dir):
        """流式写入文件内容"""
        service = PMCOAService(str(tmp_dir), session)

        response = Mock(spec=requests.Response)
        response.iter_content.return_value = [b"%PDF-1.4 ", b"body"]
        with patch.object(service, "_fetch_file", return_value=response):
            output_path = tmp_dir / "out.pdf"
            result = service._download_file(
                "https://pmc-oa-opendata.s3.amazonaws.com/x.pdf",
                str(output_path),
                "PDF for test",
            )

        assert result is True
        assert output_path.read_bytes() == b"%PDF-1.4 body"

    def test_download_file_http_error(self, session, tmp_dir):
        """下载请求 HTTP 错误返回 False"""
        service = PMCOAService(str(tmp_dir), session)

        error = requests.HTTPError("404 Client Error")
        error.response = Mock(spec=requests.Response)
        error.response.status_code = 404

        with patch.object(service, "_fetch_file", side_effect=error):
            result = service._download_file(
                "https://example.com/x.pdf", str(tmp_dir / "x.pdf")
            )

        assert result is False

    def test_download_file_os_error(self, session, tmp_dir):
        """写盘失败返回 False"""
        service = PMCOAService(str(tmp_dir), session)

        response = Mock(spec=requests.Response)
        response.iter_content.return_value = [b"%PDF-1.4"]
        with (
            patch.object(service, "_fetch_file", return_value=response),
            patch("builtins.open", side_effect=OSError("disk full")),
        ):
            result = service._download_file(
                "https://example.com/x.pdf", str(tmp_dir / "x.pdf")
            )

        assert result is False

    # ------------------------------------------------------------------
    # process_pmcid
    # ------------------------------------------------------------------

    def test_process_pmcid_success(self, session, tmp_dir):
        """正常路径：选最新版 PDF，下载到规范命名路径"""
        service = PMCOAService(str(tmp_dir), session)
        keys = [
            "PMC7446157.1/PMC7446157.1.json",
            "PMC7446157.1/PMC7446157.1.pdf",
            "PMC7446157.1/PMC7446157.1.xml",
            "PMC7446157.2/PMC7446157.2.pdf",
        ]

        with (
            patch.object(
                service, "_list_article_files", return_value=keys
            ) as mock_list,
            patch.object(service, "_download_file", return_value=True) as mock_download,
        ):
            result = service.process_pmcid("PMC7446157", "10.1186/s12916-020-01690-4")

        assert result is True
        mock_list.assert_called_once_with("PMC7446157")

        url, output_path, description = mock_download.call_args.args
        assert url == (
            "https://pmc-oa-opendata.s3.amazonaws.com/PMC7446157.2/PMC7446157.2.pdf"
        )
        assert output_path == str(
            tmp_dir / make_pdf_filename("PMC7446157", "10.1186/s12916-020-01690-4")
        )
        assert description == "PDF for PMC7446157"

    def test_process_pmcid_no_files(self, session, tmp_dir):
        """列目录为空（文章不存在/不在 OA 子集）返回 False"""
        service = PMCOAService(str(tmp_dir), session)

        with (
            patch.object(service, "_list_article_files", return_value=[]),
            patch.object(service, "_download_file") as mock_download,
        ):
            assert service.process_pmcid("PMC9999999") is False
        mock_download.assert_not_called()

    def test_process_pmcid_no_pdf(self, session, tmp_dir):
        """有文件但无 PDF key 返回 False（等价旧 idIsNotOpenAccess）"""
        service = PMCOAService(str(tmp_dir), session)
        keys = ["PMC7446157.1/PMC7446157.1.xml", "PMC7446157.1/PMC7446157.1.txt"]

        with (
            patch.object(service, "_list_article_files", return_value=keys),
            patch.object(service, "_download_file") as mock_download,
        ):
            assert service.process_pmcid("PMC7446157") is False
        mock_download.assert_not_called()

    def test_process_pmcid_download_failure(self, session, tmp_dir):
        """下载失败返回 False"""
        service = PMCOAService(str(tmp_dir), session)
        keys = ["PMC7446157.1/PMC7446157.1.pdf"]

        with (
            patch.object(service, "_list_article_files", return_value=keys),
            patch.object(service, "_download_file", return_value=False),
        ):
            assert service.process_pmcid("PMC7446157") is False

    # ------------------------------------------------------------------
    # 真实接口（集成）
    # ------------------------------------------------------------------

    @pytest.mark.integration
    def test_real_open_data_listing(self, tmp_dir):
        """真实调用 S3 列目录：已知 OA 文章应含 PDF key"""
        session = requests.Session()
        service = PMCOAService(str(tmp_dir), session)

        keys = service._list_article_files("PMC7446157")

        assert keys, "真实 S3 列目录应返回非空 key 列表"
        assert any(key.endswith(".pdf") for key in keys)
