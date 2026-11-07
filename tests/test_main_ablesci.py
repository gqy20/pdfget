#!/usr/bin/env python3
"""测试科研通 CLI 模式的端到端分派（--ablesci-login/logout/submit/collect）。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from pdfget import main as main_module
from pdfget.ablesci import (
    STATE_SCHEMA,
    AbleSciClient,
    delete_cookie,
    get_credentials_path,
    load_state,
    save_cookie,
    save_state,
)


class _Logger:
    def info(self, message: str) -> None: ...

    def error(self, message: str, **kwargs) -> None: ...

    def warning(self, message: str) -> None: ...

    def debug(self, message: str) -> None: ...


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PDFGET_CONFIG_DIR", str(tmp_path / "config"))
    return tmp_path / "config"


@pytest.fixture(autouse=True)
def _no_real_sign_in(monkeypatch):
    """屏蔽真实签到网络调用：CLI 集成测试只关心工作流本身。"""
    monkeypatch.setattr(
        AbleSciClient,
        "sign_in",
        lambda self: {"success": False, "already": True, "message": "", "points": ""},
    )


@pytest.fixture
def patched_logger(monkeypatch):
    monkeypatch.setattr(main_module, "get_main_logger", lambda: _Logger())
    monkeypatch.setattr(main_module, "PaperFetcher", Mock())


def _patch_verify(monkeypatch, ok: bool = True):
    monkeypatch.setattr(AbleSciClient, "verify_session", lambda self: ok)


class TestAbleSciLogin:
    def test_browser_login_success_saves_cookie(
        self, monkeypatch, tmp_path, config_dir
    ):
        monkeypatch.setattr("sys.argv", ["pdfget", "--ablesci-login"])
        monkeypatch.setattr(
            "pdfget.cli_workflows.browser_login",
            lambda **kwargs: "ABLESCI_SESSION=good",
        )
        _patch_verify(monkeypatch, True)

        main_module.main()

        assert get_credentials_path().exists()
        payload = json.loads(get_credentials_path().read_text(encoding="utf-8"))
        assert payload["cookie"] == "ABLESCI_SESSION=good"

    def test_browser_login_failure_falls_back_to_paste(
        self, monkeypatch, tmp_path, config_dir
    ):
        monkeypatch.setattr("sys.argv", ["pdfget", "--ablesci-login"])
        monkeypatch.setattr(
            "pdfget.cli_workflows.browser_login",
            lambda **kwargs: None,  # playwright 未安装
        )
        monkeypatch.setattr(
            "pdfget.cli_workflows.webbrowser.open", Mock(return_value=True)
        )
        monkeypatch.setattr(
            "builtins.input", lambda prompt="": "ABLESCI_SESSION=pasted"
        )
        _patch_verify(monkeypatch, True)

        main_module.main()

        assert load_cookie_text() == "ABLESCI_SESSION=pasted"

    def test_browser_login_invalid_cookie_not_saved(
        self, monkeypatch, tmp_path, config_dir
    ):
        monkeypatch.setattr("sys.argv", ["pdfget", "--ablesci-login"])
        monkeypatch.setattr(
            "pdfget.cli_workflows.browser_login", lambda **kwargs: "bad=cookie"
        )
        _patch_verify(monkeypatch, False)

        main_module.main()

        assert not get_credentials_path().exists()

    def test_login_timeout_graceful_no_save(self, monkeypatch, config_dir):
        from pdfget.ablesci_browser import AbleSciLoginError

        monkeypatch.setattr("sys.argv", ["pdfget", "--ablesci-login"])

        def _raise(**kwargs):
            raise AbleSciLoginError("等待登录超时")

        monkeypatch.setattr("pdfget.cli_workflows.browser_login", _raise)

        main_module.main()  # 超时：记录错误并优雅返回，不保存凭据
        assert not get_credentials_path().exists()


def load_cookie_text() -> str:
    payload = json.loads(get_credentials_path().read_text(encoding="utf-8"))
    return str(payload["cookie"])


class TestAbleSciLogout:
    def test_logout_deletes_credentials(self, monkeypatch, config_dir, patched_logger):
        save_cookie("k=v")
        monkeypatch.setattr("sys.argv", ["pdfget", "--ablesci-logout"])

        main_module.main()

        assert not get_credentials_path().exists()

    def test_logout_without_credentials(self, monkeypatch, config_dir, patched_logger):
        monkeypatch.setattr("sys.argv", ["pdfget", "--ablesci-logout"])
        main_module.main()  # 不应抛错


class TestAbleSciSubmit:
    def _patch_client(self, monkeypatch, tmp_path: Path):
        monkeypatch.setattr(AbleSciClient, "verify_session", lambda self: True)
        monkeypatch.setattr(
            AbleSciClient,
            "smart_lookup",
            lambda self, identifier: {"title": "A Paper", "doi": identifier},
        )
        monkeypatch.setattr(
            AbleSciClient,
            "create_assist",
            lambda self, doi, title, **kwargs: {
                "success": True,
                "assist_id": "Ab1",
                "detail_url": "https://www.ablesci.com/assist/detail?id=Ab1",
                "message": "",
            },
        )

    def test_submit_via_main(self, monkeypatch, tmp_path, config_dir):
        save_cookie("k=v")
        monkeypatch.setattr(
            "sys.argv",
            ["pdfget", "-m", "10.1000/aaa", "--ablesci-submit", "-o", str(tmp_path)],
        )
        self._patch_client(monkeypatch, tmp_path)

        main_module.main()

        state = load_state(tmp_path)
        assert state["assists"]["10.1000/aaa"]["status"] == "submitted"

    def test_submit_without_credentials_skips(
        self, monkeypatch, tmp_path, config_dir, patched_logger
    ):
        monkeypatch.setattr(
            "sys.argv",
            ["pdfget", "-m", "10.1000/aaa", "--ablesci-submit", "-o", str(tmp_path)],
        )
        main_module.main()  # 未配置凭据：静默跳过，不写状态文件
        assert not (tmp_path / "ablesci_state.json").exists()


class TestAbleSciCollect:
    def test_collect_via_main(self, monkeypatch, tmp_path, config_dir):
        save_cookie("k=v")
        save_state(
            tmp_path,
            {
                "schema": STATE_SCHEMA,
                "assists": {"10.1000/aaa": {"assist_id": "Ab1", "status": "submitted"}},
            },
        )
        monkeypatch.setattr(
            "sys.argv", ["pdfget", "--ablesci-collect", "-o", str(tmp_path)]
        )
        monkeypatch.setattr(AbleSciClient, "verify_session", lambda self: True)
        monkeypatch.setattr(
            AbleSciClient,
            "get_assist_status",
            lambda self, assist_id: {
                "state": "completed",
                "file_ready": True,
                "file_deleted": False,
                "awaiting_confirm": False,
                "download_url": "/assist/download?id=Ab1",
                "assist_file_id": "",
                "doi": "10.1000/aaa",
                "detail_url": "u",
                "message": "",
            },
        )

        def _fake_download(self, href, save_path):
            Path(save_path).write_bytes(b"%PDF-1.4 x")
            return {"success": True, "path": str(save_path), "message": ""}

        monkeypatch.setattr(AbleSciClient, "download_file", _fake_download)

        main_module.main()

        entry = load_state(tmp_path)["assists"]["10.1000/aaa"]
        assert entry["status"] == "collected"
        assert Path(entry["file_path"]).exists()

    def test_collect_without_state_is_noop(
        self, monkeypatch, tmp_path, config_dir, patched_logger
    ):
        monkeypatch.setattr(
            "sys.argv", ["pdfget", "--ablesci-collect", "-o", str(tmp_path)]
        )
        monkeypatch.setenv("PDFGET_ABLESCI_COOKIE", "env=cookie")
        monkeypatch.setattr(AbleSciClient, "verify_session", lambda self: True)
        main_module.main()  # 无状态文件：不报错直接结束
        assert delete_cookie is not None  # 占位断言：无异常即通过
