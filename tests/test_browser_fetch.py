"""浏览器取件通道测试（不启动真实浏览器）。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

import pdfget.downloader as downloader_mod
from pdfget.browser_fetch import (
    BrowserFetcher,
    BrowserUnavailable,
    _elsevier_pdf,
    _join_pdf,
    _wiley_pdf,
)
from pdfget.download_plan import build_download_plan, choose_download_strategy
from pdfget.paper_schema import normalize_paper_record


class TestPublisherRules:
    def test_wiley_pdfdirect(self):
        url = "https://onlinelibrary.wiley.com/doi/10.1113/JP284768"
        assert _wiley_pdf(url) == (
            "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1113/JP284768"
        )

    def test_nature_pdf(self):
        url = "https://www.nature.com/articles/s41586-020-2661-9"
        assert _join_pdf(url, r"/articles/([^/?#]+)", "/articles/{}.pdf") == (
            "https://www.nature.com/articles/s41586-020-2661-9.pdf"
        )

    def test_elsevier_pdfft(self):
        url = "https://www.sciencedirect.com/science/article/pii/S0021979720306093"
        derived = _elsevier_pdf(url)
        assert derived is not None and "pdfft" in derived

    def test_unknown_host_returns_none(self):
        assert _wiley_pdf("https://example.org/x") is None
        assert _elsevier_pdf("https://example.org/x") is None


class TestBrowserFetcher:
    def test_missing_playwright_raises(self, monkeypatch, tmp_path):
        monkeypatch.setattr("pdfget.browser_fetch._load_sync_playwright", lambda: None)
        with pytest.raises(BrowserUnavailable, match="playwright"):
            BrowserFetcher().fetch("10.1000/x", tmp_path / "a.pdf")

    def test_empty_doi(self, tmp_path):
        result = BrowserFetcher().fetch("", tmp_path / "a.pdf")
        assert result["success"] is False

    def test_download_via_context_accepts_pdf(self, tmp_path):
        context = Mock()
        response = Mock()
        response.ok = True
        response.body.return_value = b"%PDF-1.7 content"
        context.request.get.return_value = response

        target = tmp_path / "out.pdf"
        ok = BrowserFetcher()._download_via_context(context, "https://x/y.pdf", target)

        assert ok is True
        assert target.read_bytes() == b"%PDF-1.7 content"

    def test_download_via_context_rejects_html(self, tmp_path):
        context = Mock()
        response = Mock()
        response.ok = True
        response.body.return_value = b"<html>paywall</html>"
        context.request.get.return_value = response

        target = tmp_path / "out.pdf"
        assert (
            BrowserFetcher()._download_via_context(context, "https://x/y.pdf", target)
            is False
        )
        assert not target.exists()

    def test_candidate_urls_prefers_meta_tag(self):
        page = Mock()
        page.url = "https://www.nature.com/articles/abc"
        page.content.return_value = '<meta name="citation_pdf_url" content="https://www.nature.com/articles/abc.pdf">'
        context = Mock()
        urls = BrowserFetcher()._candidate_pdf_urls(context, page, "10.1038/abc")
        # 出版社规则推导的直链排在 meta 之前
        assert urls[0] == "https://www.nature.com/articles/abc.pdf"
        assert "https://doi.org/10.1038/abc" in urls


class TestPlanStrategy:
    def test_browser_strategy_requires_flag(self):
        record = normalize_paper_record({"doi": "10.1000/x"}, "t")
        assert choose_download_strategy(record) is None
        assert choose_download_strategy(record, browser_fallback=True) == "browser"

    def test_doi_only_becomes_ready_with_browser_fallback(self):
        plan = build_download_plan(
            [{"doi": "10.1000/x"}], source="t", browser_fallback=True
        )
        assert plan["ready"] == 1
        assert plan["entries"][0]["strategy"] == "browser"

    def test_pmcid_still_wins_over_browser(self):
        plan = build_download_plan(
            [{"pmcid": "PMC1", "doi": "10.1000/x"}],
            source="t",
            browser_fallback=True,
        )
        assert plan["entries"][0]["strategy"] == "pmc"

    def test_oa_hit_still_preferred_over_browser(self):
        class _OA:
            def resolve_oa_pdfs(self, dois):
                return dict.fromkeys(dois, ("https://x/oa.pdf", "unpaywall"))

        plan = build_download_plan(
            [{"doi": "10.1000/x"}],
            source="t",
            oa_resolver=_OA(),
            browser_fallback=True,
        )
        assert plan["entries"][0]["strategy"] == "direct_pdf"


class TestDownloaderBrowserRoute:
    def _downloader(self, tmp_path, monkeypatch):
        from pdfget.downloader import PDFDownloader

        monkeypatch.setattr(downloader_mod, "BROWSER_DOWNLOAD_ENABLED", True)
        return PDFDownloader(str(tmp_path), Mock())

    def test_via_browser_success(self, tmp_path, monkeypatch):
        downloader = self._downloader(tmp_path, monkeypatch)

        def _fetch(self, doi, save_path):
            Path(save_path).write_bytes(b"%PDF-1.4 from browser")
            return {
                "success": True,
                "path": str(save_path),
                "source_url": "https://publisher/x.pdf",
                "message": "",
            }

        monkeypatch.setattr("pdfget.downloader.BrowserFetcher.fetch", _fetch)

        result = downloader._via_browser({"doi": "10.1000/x"})

        assert result["success"] is True
        assert result["source"] == "browser"
        assert result["source_url"] == "https://publisher/x.pdf"
        assert result["content_length"] == len(b"%PDF-1.4 from browser")

    def test_via_browser_failure_reports_attempt(self, tmp_path, monkeypatch):
        downloader = self._downloader(tmp_path, monkeypatch)
        monkeypatch.setattr(
            "pdfget.downloader.BrowserFetcher.fetch",
            lambda self, doi, save_path: {
                "success": False,
                "path": str(save_path),
                "source_url": "",
                "message": "落地页未找到可下载的 PDF 链接",
            },
        )

        result = downloader._via_browser({"doi": "10.1000/x"})

        assert result["success"] is False
        assert result["attempts"][0]["source"] == "browser"

    def test_browser_appended_to_priority_when_enabled(self, tmp_path, monkeypatch):
        downloader = self._downloader(tmp_path, monkeypatch)
        assert downloader.source_priority[-1] == "browser"

    def test_browser_not_in_priority_when_disabled(self, tmp_path, monkeypatch):
        from pdfget.downloader import PDFDownloader

        monkeypatch.setattr(downloader_mod, "BROWSER_DOWNLOAD_ENABLED", False)
        downloader = PDFDownloader(str(tmp_path), Mock())
        assert "browser" not in downloader.source_priority


class TestDirectFallsThroughToBrowser:
    def test_direct_failure_then_browser_success(self, tmp_path, monkeypatch):
        from pdfget.downloader import PDFDownloader

        monkeypatch.setattr(downloader_mod, "BROWSER_DOWNLOAD_ENABLED", True)
        downloader = PDFDownloader(str(tmp_path), Mock())
        monkeypatch.setattr(
            downloader,
            "_via_direct",
            Mock(
                return_value={
                    "success": False,
                    "stage": "download_pdf",
                    "source": "direct",
                    "error": "403 Forbidden",
                    "attempts": [
                        {
                            "source": "direct",
                            "success": False,
                            "stage": "download_pdf",
                            "error": "403",
                        }
                    ],
                }
            ),
        )

        def _fetch(self, doi, save_path):
            from pathlib import Path as _P

            _P(save_path).write_bytes(b"%PDF-1.4 ok")
            return {
                "success": True,
                "path": str(save_path),
                "source_url": "u",
                "message": "",
            }

        monkeypatch.setattr("pdfget.downloader.BrowserFetcher.fetch", _fetch)

        result = downloader.download_paper(
            {"doi": "10.1000/x", "pdf_url": "https://x/a.pdf"}
        )

        assert result["success"] is True
        assert result["source"] == "browser"
        # 失败尝试被保留在聚合明细里
        assert any(a["source"] == "direct" for a in result.get("attempts", []))


class TestChallengeWait:
    def test_challenge_title_detection(self):
        assert BrowserFetcher._challenge_title("请稍候…") is True
        assert BrowserFetcher._challenge_title("Just a moment...") is True
        assert (
            BrowserFetcher._challenge_title("Attention Required! | Cloudflare") is True
        )
        assert BrowserFetcher._challenge_title("") is True
        assert BrowserFetcher._challenge_title("A Paper Title - Wiley") is False

    def test_waits_until_challenge_clears(self):
        page = Mock()
        page.title.side_effect = ["Just a moment...", "请稍候…", "Real Paper Title"]
        assert BrowserFetcher()._wait_for_challenge(page, wait_seconds=10) is True

    def test_returns_false_when_challenge_persists(self):
        page = Mock()
        page.title.return_value = "Just a moment..."
        page.query_selector.return_value = None  # 无 Turnstile 验证框
        assert BrowserFetcher()._wait_for_challenge(page, wait_seconds=2) is False

    def test_waits_for_human_verification_when_turnstile_present(self, monkeypatch):
        """有 Turnstile 时提示用户点击，并在其通过后继续"""
        import pdfget.browser_fetch as bf

        monkeypatch.setattr(bf, "BROWSER_USER_VERIFY_TIMEOUT", 2)
        state = {"cleared": False}
        page = Mock()
        page.title.side_effect = lambda: (
            "Real Title" if state["cleared"] else "Just a moment..."
        )
        page.query_selector.return_value = Mock()  # 存在验证框
        # 模拟用户点击后挑战消失
        page.bring_to_front.side_effect = lambda: state.update(cleared=True)
        fetcher = BrowserFetcher()
        fetcher.logger = Mock()

        assert fetcher._wait_for_challenge(page, wait_seconds=0) is True
        page.bring_to_front.assert_called_once()
        assert any(
            "人机验证" in str(c.args[0]) for c in fetcher.logger.warning.call_args_list
        )
