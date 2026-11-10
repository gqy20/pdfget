#!/usr/bin/env python3
"""测试科研通客户端（AbleSciClient）、凭据与状态文件、提交/收货工作流。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import pdfget.cli_workflows as cw
from pdfget.ablesci import (
    STATE_SCHEMA,
    AbleSciClient,
    delete_cookie,
    entry_expired,
    entry_is_active,
    get_credentials_path,
    load_cookie,
    load_state,
    resolve_ablesci_cookie,
    save_cookie,
    save_state,
)

pytestmark = pytest.mark.usefixtures("fast_sleep")

CREATE_URL = "https://www.ablesci.com/assist/create"
CSRF_HTML = (
    '<html><head><meta name="csrf-token" content="TOKEN123"></head>'
    '<body><form id="assist-create-form"></form></body></html>'
)


def _resp(
    status: int = 200,
    json_data=None,
    text: str = "",
    headers: dict | None = None,
    url: str = "https://www.ablesci.com/x",
):
    response = Mock(spec=requests.Response)
    response.status_code = status
    response.headers = headers or {}
    response.url = url
    response.text = text
    if json_data is not None:
        response.json.return_value = json_data
    else:
        response.json.side_effect = ValueError("not json")
    response.raise_for_status.return_value = None
    response.iter_content.return_value = []
    return response


class FakeSession:
    """按方法+URL 子串分派响应的假 requests.Session。

    路由 pattern 可带方法前缀（如 ``"POST assist/create"``）；
    不带前缀则匹配任意方法。响应为 Mock 直接返回，为可调用对象则
    以 kwargs 调用后取返回值（可抛异常模拟网络错误）。
    """

    def __init__(self, routes: list[tuple[str, object]]):
        self.routes = routes
        self.calls: list[tuple[str, str, dict]] = []
        self.headers: dict[str, str] = {}

    def _matches(self, pattern: str, method: str, url: str) -> bool:
        if " " in pattern:
            route_method, substring = pattern.split(" ", 1)
            return method == route_method and substring in url
        return pattern in url

    def _call(self, method: str, url: str, **kwargs):
        self.calls.append((method, url, kwargs))
        for pattern, responder in self.routes:
            if self._matches(pattern, method, url):
                if callable(responder) and not isinstance(responder, Mock):
                    result = responder(kwargs)
                else:
                    result = responder
                if isinstance(result, Exception):
                    raise result
                return result
        raise AssertionError(f"未预期的请求: {method} {url}")

    def get(self, url=None, **kwargs):
        return self._call("GET", url or "", **kwargs)

    def post(self, url=None, **kwargs):
        return self._call("POST", url or "", **kwargs)


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    """把凭据目录指向临时目录。"""
    monkeypatch.setenv("PDFGET_CONFIG_DIR", str(tmp_path / "config"))
    return tmp_path / "config"


class TestCredentials:
    def test_cookie_roundtrip(self, config_dir):
        assert load_cookie() == ""
        path = save_cookie("k=v; s=abc")
        assert path.exists()
        assert load_cookie() == "k=v; s=abc"

    def test_delete_cookie(self, config_dir):
        save_cookie("k=v")
        assert delete_cookie() is True
        assert delete_cookie() is False
        assert load_cookie() == ""

    def test_env_cookie_wins_over_file(self, config_dir, monkeypatch):
        save_cookie("file=cookie")
        monkeypatch.setenv("PDFGET_ABLESCI_COOKIE", "env=cookie")
        assert resolve_ablesci_cookie() == "env=cookie"
        monkeypatch.delenv("PDFGET_ABLESCI_COOKIE")
        assert resolve_ablesci_cookie() == "file=cookie"

    def test_state_roundtrip(self, tmp_path):
        state = load_state(tmp_path)
        assert state["schema"] == STATE_SCHEMA
        state["assists"]["10.1/a"] = {"assist_id": "X", "status": "submitted"}
        save_state(tmp_path, state)
        reloaded = load_state(tmp_path)
        assert reloaded["assists"]["10.1/a"]["assist_id"] == "X"

    def test_state_rejects_foreign_schema(self, tmp_path):
        (tmp_path / "ablesci_state.json").write_text(
            json.dumps({"schema": "other.v9", "assists": {"a": 1}}), encoding="utf-8"
        )
        assert load_state(tmp_path)["assists"] == {}

    def test_entry_helpers(self):
        assert entry_is_active({"status": "submitted"}) is True
        assert entry_is_active({"status": "collected"}) is False
        assert entry_is_active(None) is False

    def test_entry_expired_after_window(self):
        entry = {"completed_at": "2000-01-01T00:00:00"}
        assert entry_expired(entry) is True
        assert entry_expired({}) is False


class TestAbleSciClient:
    def test_verify_session_ok(self):
        session = FakeSession([("my/assist-my", _resp(200))])
        assert AbleSciClient("k=v", session=session).verify_session() is True

    def test_verify_session_expired_redirect(self):
        session = FakeSession(
            [("my/assist-my", _resp(302, headers={"Location": "/site/login"}))]
        )
        assert AbleSciClient("k=v", session=session).verify_session() is False

    def test_verify_session_network_error(self):
        session = FakeSession([("my/assist-my", requests.ConnectionError("boom"))])
        assert AbleSciClient("k=v", session=session).verify_session() is False

    def test_sets_cookie_header(self):
        session = FakeSession([])
        AbleSciClient("k=v", session=session)
        assert session.headers["Cookie"] == "k=v"

    # -- 智能提取 ----------------------------------------------------------

    def _lookup_routes(self):
        return [
            ("onekey-query", _resp(200, json_data={"code": 0, "job_uuid": "JOB1"})),
            (
                "paper-lookup-status",
                _resp(
                    200,
                    json_data={
                        "status": "succeeded",
                        "code": 0,
                        "data": {"title": "A Paper", "doi": "10.1000/test"},
                    },
                ),
            ),
        ]

    def test_smart_lookup_success(self):
        session = FakeSession(
            [("GET assist/create", _resp(200, text=CSRF_HTML))] + self._lookup_routes()
        )
        data = AbleSciClient("k=v", session=session).smart_lookup("10.1000/test")
        assert data == {"title": "A Paper", "doi": "10.1000/test"}
        # onekey POST 携带 CSRF
        post_calls = [c for c in session.calls if c[0] == "POST"]
        assert post_calls[0][2]["data"]["_csrf"] == "TOKEN123"

    def test_smart_lookup_immediate_metadata(self):
        metadata = {"title": "A Paper", "doi": "10.1000/test"}
        session = FakeSession(
            [
                ("GET assist/create", _resp(200, text=CSRF_HTML)),
                ("onekey-query", _resp(200, json_data={"code": 0, "data": metadata})),
            ]
        )
        assert (
            AbleSciClient("k=v", session=session).smart_lookup("10.1000/test")
            == metadata
        )
        assert len([call for call in session.calls if call[0] == "POST"]) == 1

    def test_smart_lookup_polls_until_running(self):
        schedules = [
            _resp(200, json_data={"status": "queued"}),
            _resp(200, json_data={"status": "running"}),
            _resp(
                200,
                json_data={
                    "status": "succeeded",
                    "code": 0,
                    "data": {"title": "T"},
                },
            ),
        ]
        session = FakeSession(
            [("GET assist/create", _resp(200, text=CSRF_HTML))]
            + [("onekey-query", _resp(200, json_data={"code": 0, "job_uuid": "J"}))]
            + [("paper-lookup-status", lambda kw: schedules.pop(0))]
        )
        data = AbleSciClient("k=v", session=session).smart_lookup("10.1000/x")
        assert data == {"title": "T"}

    def test_smart_lookup_no_job(self):
        session = FakeSession(
            [
                ("GET assist/create", _resp(200, text=CSRF_HTML)),
                ("onekey-query", _resp(200, json_data={"code": 1, "msg": "not found"})),
            ]
        )
        assert AbleSciClient("k=v", session=session).smart_lookup("10.1000/x") is None

    # -- 发布求助 ----------------------------------------------------------

    def test_create_assist_302_redirect(self):
        session = FakeSession(
            [
                ("GET assist/create", _resp(200, text=CSRF_HTML)),
                (
                    "POST assist/create",
                    _resp(
                        302,
                        headers={"Location": "/assist/detail?id=AbCd1"},
                        url=CREATE_URL,
                    ),
                ),
            ]
        )
        result = AbleSciClient("k=v", session=session).create_assist(
            "10.1000/test", "A Paper"
        )
        assert result["success"] is True
        assert result["assist_id"] == "AbCd1"
        assert result["detail_url"].endswith("?id=AbCd1")

    def test_create_assist_json_success(self):
        session = FakeSession(
            [
                ("GET assist/create", _resp(200, text=CSRF_HTML)),
                (
                    "POST assist/create",
                    _resp(200, json_data={"code": 0, "id": "XyZ12"}),
                ),
            ]
        )
        result = AbleSciClient("k=v", session=session).create_assist(
            "10.1000/test", "A Paper"
        )
        assert result["success"] is True
        assert result["assist_id"] == "XyZ12"

    def test_create_assist_json_rejected(self):
        session = FakeSession(
            [
                ("GET assist/create", _resp(200, text=CSRF_HTML)),
                (
                    "POST assist/create",
                    _resp(200, json_data={"code": 1, "msg": "积分不足"}),
                ),
            ]
        )
        result = AbleSciClient("k=v", session=session).create_assist(
            "10.1000/test", "A Paper"
        )
        assert result["success"] is False
        assert "积分不足" in result["message"]

    def test_create_assist_unknown_html(self):
        session = FakeSession(
            [
                ("GET assist/create", _resp(200, text=CSRF_HTML)),
                ("POST assist/create", _resp(200, text="<html>error page</html>")),
            ]
        )
        result = AbleSciClient("k=v", session=session).create_assist(
            "10.1000/test", "A Paper"
        )
        assert result["success"] is False
        assert "改版" in result["message"]
        assert "手动发布" in result["message"]

    def test_create_assist_login_expired_redirect(self):
        session = FakeSession(
            [
                ("GET assist/create", _resp(200, text=CSRF_HTML)),
                (
                    "POST assist/create",
                    _resp(302, headers={"Location": "/site/login"}),
                ),
            ]
        )
        result = AbleSciClient("k=v", session=session).create_assist(
            "10.1000/test", "A Paper"
        )
        assert result["success"] is False
        assert "--ablesci-login" in result["message"]

    # -- 状态解析 ----------------------------------------------------------

    def _status_html(
        self,
        *,
        state_word: str = "求助中",
        download_href: str | None = None,
        file_id: str | None = None,
        deleted: bool = False,
        doi: str = "10.1000/test",
    ) -> str:
        parts = [f"<title>求助详情</title><div>{state_word}</div>"]
        if deleted:
            parts.append(
                "<span>该求助完结已超 24 小时，文件已从服务器自动删除，无法下载。</span>"
            )
        if download_href:
            parts.append(f'<a href="{download_href}">下载文件</a>')
        if file_id:
            parts.append(
                f'<button class="btn-handle-file" data-type="accept">采纳</button>'
                f'<input type="hidden" class="assist-file-id" value="{file_id}">'
            )
        parts.append(f"<td>DOI\t {doi} 复制 doi</td>")
        return "<html><body>" + "".join(parts) + "</body></html>"

    def test_status_pending(self):
        session = FakeSession([("assist/detail", _resp(200, text=self._status_html()))])
        status = AbleSciClient("k=v", session=session).get_assist_status("Ab1")
        assert status["state"] == "pending"
        assert status["file_ready"] is False
        assert status["doi"].startswith("10.1000/")

    def test_status_file_ready(self):
        session = FakeSession(
            [
                (
                    "assist/detail",
                    _resp(
                        200,
                        text=self._status_html(
                            state_word="已完结",
                            download_href="/assist/download?id=Ab1&fid=f1",
                            file_id="f1",
                        ),
                    ),
                )
            ]
        )
        status = AbleSciClient("k=v", session=session).get_assist_status("Ab1")
        assert status["state"] == "completed"
        assert status["file_ready"] is True
        assert status["download_url"] == "/assist/download?id=Ab1&fid=f1"
        assert status["assist_file_id"] == "f1"

    def test_status_expired_file_deleted(self):
        session = FakeSession(
            [
                (
                    "assist/detail",
                    _resp(200, text=self._status_html(deleted=True)),
                )
            ]
        )
        status = AbleSciClient("k=v", session=session).get_assist_status("Ab1")
        assert status["state"] == "expired"
        assert status["file_deleted"] is True

    # -- 采纳与下载 ----------------------------------------------------------

    def test_accept_file_success(self):
        session = FakeSession(
            [
                ("GET assist/create", _resp(200, text=CSRF_HTML)),
                ("file-handle", _resp(200, json_data={"code": 0, "msg": "ok"})),
            ]
        )
        result = AbleSciClient("k=v", session=session).accept_file("f1")
        assert result["success"] is True

    def test_download_file_token_flow(self, tmp_path):
        """三段式：中转页 config → 令牌 → 带 token 的文件地址"""
        page = _resp(
            200,
            text=(
                "<script>const config = "
                '{"hashid":"H1","tokenUrl":"\/file\/request-download-token"};'
                "</script>"
            ),
            headers={"content-type": "text/html; charset=UTF-8"},
        )
        token_resp = _resp(
            200,
            json_data={"code": 0, "data": {"host": "/file/download", "token": "TK1"}},
        )
        file_resp = _resp(200)
        file_resp.iter_content.return_value = [b"%PDF-1.4 x"]
        session = FakeSession(
            [
                ("GET assist/create", _resp(200, text=CSRF_HTML)),
                ("GET assist/download", page),
                ("GET my/point", _resp(200)),
                ("POST request-download-token", token_resp),
                ("GET file/download", file_resp),
            ]
        )
        target = tmp_path / "tok.pdf"
        result = AbleSciClient("k=v", session=session).download_file(
            "/assist/download?id=H1", target
        )
        assert result["success"] is True
        assert target.read_bytes() == b"%PDF-1.4 x"
        post_calls = [c for c in session.calls if c[0] == "POST"]
        assert post_calls[0][2]["data"]["id"] == "H1"
        assert post_calls[0][2]["data"]["type"] == "assistFile"
        final_get = session.calls[-1]
        assert final_get[1].endswith("/file/download?token=TK1")

    def test_download_server_override(self, monkeypatch):
        monkeypatch.setenv("PDFGET_ABLESCI_FILE_SERVER", "3")
        page = _resp(
            200,
            text='<script>const config = {"hashid":"H1","defaultServerId":"2","normalServers":[{"id":"2"},{"id":"3"}]};</script>',
            headers={"content-type": "text/html"},
        )
        session = FakeSession(
            [
                ("GET assist/download", page),
                ("GET assist/create", _resp(200, text=CSRF_HTML)),
                ("GET my/point", _resp(200)),
                (
                    "POST request-download-token",
                    _resp(
                        200,
                        json_data={
                            "code": 0,
                            "data": {"host": "/file/download", "token": "TK1"},
                        },
                    ),
                ),
            ]
        )
        url, error = AbleSciClient("k=v", session=session)._resolve_download_url(
            "/assist/download?id=H1"
        )
        assert not error
        assert url.endswith("token=TK1")
        assert session.calls[-1][2]["data"]["file_server"] == "3"

    def test_download_server_override_rejects_unavailable(self, monkeypatch):
        monkeypatch.setenv("PDFGET_ABLESCI_FILE_SERVER", "99")
        page = _resp(
            200,
            text='<script>const config = {"hashid":"H1","normalServers":[{"id":"2"}]};</script>',
            headers={"content-type": "text/html"},
        )
        session = FakeSession([("GET assist/download", page)])
        url, error = AbleSciClient("k=v", session=session)._resolve_download_url(
            "/assist/download?id=H1"
        )
        assert url is None and error
        assert len(session.calls) == 1

    def test_download_file_success(self, tmp_path):
        response = _resp(200)
        response.iter_content.return_value = [b"%PDF-1.4 ", b"data"]
        session = FakeSession([("assist/download", response)])
        target = tmp_path / "out.pdf"
        result = AbleSciClient("k=v", session=session).download_file(
            "/assist/download?id=1", target
        )
        assert result["success"] is True
        assert target.read_bytes() == b"%PDF-1.4 data"

    def test_download_file_rejects_html(self, tmp_path):
        response = _resp(200)
        response.iter_content.return_value = [b"<html>error</html>"]
        session = FakeSession([("assist/download", response)])
        target = tmp_path / "bad.pdf"
        result = AbleSciClient("k=v", session=session).download_file(
            "/assist/download?id=1", target
        )
        assert result["success"] is False
        assert not target.exists()

    def test_download_file_empty(self, tmp_path):
        response = _resp(200)
        response.iter_content.return_value = []
        session = FakeSession([("assist/download", response)])
        result = AbleSciClient("k=v", session=session).download_file(
            "/assist/download?id=1", tmp_path / "empty.pdf"
        )
        assert result["success"] is False


class TestFreeHighspeed:
    @pytest.mark.parametrize(
        "text, expected",
        [
            ("您当前的总积分为：<i></i><span>556</span>", 556),
            ("您当前的总积分为: 500", 500),
            ("您当前的总积分为：1,234", 1234),
            ("您当前的总积分为：0", 0),
            ("用户积分≥500，免积分。历史积分 1000", None),
            ("您当前的总积分为：499.5", None),
            ("您当前的总积分为：-1", None),
            ("您当前的总积分为：500 您当前的总积分为：499", None),
            ("<script>您当前的总积分为：999</script>您当前的总积分为：499", 499),
            ("<!-- 您当前的总积分为：999 -->您当前的总积分为：499", 499),
        ],
    )
    def test_reads_only_current_points(self, text, expected):
        session = FakeSession([("GET my/point", _resp(200, text=text))])
        assert AbleSciClient("k=v", session=session).get_points() == expected

    @pytest.mark.parametrize(
        "response",
        [
            _resp(403, text="您当前的总积分为：999"),
            _resp(
                200,
                text="您当前的总积分为：999",
                url="https://www.ablesci.com/site/login",
            ),
            requests.Timeout("offline"),
        ],
    )
    def test_points_failure_is_unknown(self, response):
        session = FakeSession([("GET my/point", response)])
        assert AbleSciClient("k=v", session=session).get_points() is None

    def _download_routes(self, points_response, token_response):
        page = _resp(
            200,
            text='<script>const config = {"hashid":"H1","defaultServerId":"3"};</script>',
            headers={"content-type": "text/html"},
        )
        return [
            ("GET assist/download", page),
            ("GET assist/create", _resp(200, text=CSRF_HTML)),
            ("GET my/point", points_response),
            ("POST request-download-token", token_response),
        ]

    @pytest.mark.parametrize("points", [0, 499, 500, 501, None])
    def test_auto_channel_at_threshold(self, points):
        text = "" if points is None else f"您当前的总积分为：{points}"
        token = _resp(
            200,
            json_data={"code": 0, "data": {"host": "/file/download", "token": "TK1"}},
        )
        session = FakeSession(self._download_routes(_resp(200, text=text), token))
        url, error = AbleSciClient("k=v", session=session)._resolve_download_url(
            "/assist/download?id=H1"
        )
        assert not error and url.endswith("token=TK1")
        payload = session.calls[-1][2]["data"]
        highspeed = points is not None and points >= 500
        assert payload["channel"] == ("highspeed" if highspeed else "normal")
        assert payload["highspeed"] == ("1" if highspeed else "0")
        assert payload["file_server"] == ("0" if highspeed else "3")
        assert payload["remove_sensitive"] == "1"

    def test_network_failure_does_not_request_paid_highspeed(self):
        token = _resp(
            200,
            json_data={"code": 0, "data": {"host": "/file/download", "token": "TK1"}},
        )
        session = FakeSession(self._download_routes(requests.Timeout("offline"), token))
        url, error = AbleSciClient("k=v", session=session)._resolve_download_url(
            "/assist/download?id=H1"
        )
        assert url and not error
        assert session.calls[-1][2]["data"]["channel"] == "normal"

    def test_refreshes_points_for_each_file(self):
        balances = [
            _resp(200, text="您当前的总积分为：500"),
            _resp(200, text="您当前的总积分为：499"),
        ]
        token = _resp(
            200,
            json_data={"code": 0, "data": {"host": "/file/download", "token": "TK1"}},
        )
        session = FakeSession(
            self._download_routes(lambda kwargs: balances.pop(0), token)
        )
        client = AbleSciClient("k=v", session=session)
        for _ in range(2):
            assert not client._resolve_download_url("/assist/download?id=H1")[1]
        posts = [call[2]["data"] for call in session.calls if call[0] == "POST"]
        assert [post["channel"] for post in posts] == ["highspeed", "normal"]
        assert not balances

    @pytest.mark.parametrize(
        "failure",
        [
            requests.Timeout("offline"),
            _resp(403),
            _resp(200, json_data={"code": 1, "msg": "not available"}),
            _resp(200, json_data={"code": 0, "data": []}),
        ],
    )
    def test_highspeed_token_failure_falls_back_to_normal(self, failure):
        responses = [
            failure,
            _resp(
                200,
                json_data={
                    "code": 0,
                    "data": {"host": "/file/download", "token": "NORMAL"},
                },
            ),
        ]
        session = FakeSession(
            self._download_routes(
                _resp(200, text="您当前的总积分为：500"),
                lambda kwargs: responses.pop(0),
            )
        )
        url, error = AbleSciClient("k=v", session=session)._resolve_download_url(
            "/assist/download?id=H1"
        )
        assert not error and url.endswith("token=NORMAL")
        posts = [call[2]["data"] for call in session.calls if call[0] == "POST"]
        assert [
            (post["channel"], post["highspeed"], post["file_server"]) for post in posts
        ] == [
            ("highspeed", "1", "0"),
            ("normal", "0", "3"),
        ]


class TestSignIn:
    """每日签到（幂等，顺手收益）"""

    def test_sign_in_success_with_points(self):
        session = FakeSession(
            [
                (
                    "user/sign",
                    _resp(
                        200,
                        json_data={"code": 0, "msg": "签到成功，获得10积分"},
                        headers={"content-type": "text/html"},
                    ),
                )
            ]
        )
        result = AbleSciClient("k=v", session=session).sign_in()
        assert result["success"] is True
        assert result["points"] == "10"

    def test_sign_in_already_signed(self):
        session = FakeSession(
            [
                (
                    "user/sign",
                    _resp(
                        200,
                        json_data={
                            "code": 1,
                            "msg": "签到失败，您今天已于 [09:03:33] 签到。",
                        },
                    ),
                )
            ]
        )
        result = AbleSciClient("k=v", session=session).sign_in()
        assert result["success"] is False
        assert result["already"] is True

    def test_sign_in_network_error_does_not_raise(self):
        session = FakeSession([("user/sign", requests.ConnectionError("boom"))])
        result = AbleSciClient("k=v", session=session).sign_in()
        assert result["success"] is False
        assert result["already"] is False

    def test_sign_in_html_response_does_not_raise(self):
        session = FakeSession(
            [("user/sign", _resp(200, text="<html>login page</html>"))]
        )
        result = AbleSciClient("k=v", session=session).sign_in()
        assert result["success"] is False

    def test_submit_workflow_signs_in(self, tmp_path, config_dir):
        """submit/collect 走客户端时顺手触发签到"""
        save_cookie("k=v")
        calls: list[str] = []

        class FakeClient:
            def __init__(self, cookie: str):
                pass

            def verify_session(self) -> bool:
                return True

            def sign_in(self):
                calls.append("sign_in")
                return {
                    "success": True,
                    "already": False,
                    "message": "ok",
                    "points": "10",
                }

            def smart_lookup(self, identifier: str):
                return None

        args = Mock(m="10.1000/aaa", c=None, o=str(tmp_path))
        cw.run_ablesci_submit_workflow(args, logger=Mock(), client_cls=FakeClient)
        assert calls == ["sign_in"]


class TestSubmitWorkflow:
    def _client_cls(self, script: dict):
        """构造脚本化的假客户端类。"""

        class FakeClient:
            instances: list[FakeClient] = []

            def __init__(self, cookie: str):
                self.cookie = cookie
                FakeClient.instances.append(self)

            def verify_session(self) -> bool:
                return script.get("verify", True)

            def sign_in(self):
                return {"success": False, "already": True, "message": "", "points": ""}

            def smart_lookup(self, identifier: str):
                return script.get("lookup", {}).get(identifier)

            def create_assist(
                self, doi: str, title: str, *, url: str = "", point: int = 10
            ):
                return script.get("create", {})

        return FakeClient

    def test_submit_success_and_state(self, tmp_path, config_dir, monkeypatch):
        save_cookie("k=v")
        monkeypatch.setattr(cw, "ABLESCI_MAX_SUBMITS_PER_RUN", 5)
        client_cls = self._client_cls(
            {
                "lookup": {"10.1000/aaa": {"title": "Paper A", "doi": "10.1000/aaa"}},
                "create": {"success": True, "assist_id": "Ab1", "detail_url": "u"},
            }
        )
        args = Mock(m="10.1000/aaa", c=None, o=str(tmp_path))
        cw.run_ablesci_submit_workflow(args, logger=Mock(), client_cls=client_cls)

        state = load_state(tmp_path)
        entry = state["assists"]["10.1000/aaa"]
        assert entry["status"] == "submitted"
        assert entry["assist_id"] == "Ab1"
        assert entry["title"] == "Paper A"

    def test_submit_skips_active_entries(self, tmp_path, config_dir):
        save_cookie("k=v")
        save_state(
            tmp_path,
            {
                "schema": STATE_SCHEMA,
                "assists": {"10.1000/aaa": {"assist_id": "X", "status": "submitted"}},
            },
        )
        client_cls = self._client_cls({"create": {"success": True}})
        args = Mock(m="10.1000/aaa", c=None, o=str(tmp_path))
        cw.run_ablesci_submit_workflow(args, logger=Mock(), client_cls=client_cls)
        # 状态未被改写为新的提交
        assert load_state(tmp_path)["assists"]["10.1000/aaa"]["assist_id"] == "X"

    def test_submit_skips_records_with_existing_pdf(self, tmp_path, config_dir):
        """已下载到的文献不再发求助，保护积分"""
        from pdfget.storage import LocalPDFStore

        save_cookie("k=v")
        store = LocalPDFStore(str(tmp_path))
        store.path_for({"pmcid": "", "doi": "10.1000/aaa"}).write_bytes(b"%PDF-1.4 x")
        client_cls = self._client_cls({})

        args = Mock(m="10.1000/aaa", c=None, o=str(tmp_path))
        cw.run_ablesci_submit_workflow(args, logger=Mock(), client_cls=client_cls)

        assert load_state(tmp_path)["assists"].get("10.1000/aaa") is None

    def test_submit_title_mismatch_skipped(self, tmp_path, config_dir):
        save_cookie("k=v")
        client_cls = self._client_cls(
            {"lookup": {"10.1000/aaa": {"title": "Other", "doi": "10.9999/other"}}}
        )
        args = Mock(m="10.1000/aaa", c=None, o=str(tmp_path))
        cw.run_ablesci_submit_workflow(args, logger=Mock(), client_cls=client_cls)
        assert load_state(tmp_path)["assists"].get("10.1000/aaa") is None

    def test_submit_without_cookie_skips(self, tmp_path, config_dir):
        class FailClient:
            def __init__(self, cookie: str):
                raise AssertionError("不应构造客户端")

        args = Mock(m="10.1000/aaa", c=None, o=str(tmp_path))
        cw.run_ablesci_submit_workflow(args, logger=Mock(), client_cls=FailClient)
        assert not (tmp_path / "ablesci_state.json").exists()

    def test_submit_respects_cap(self, tmp_path, config_dir, monkeypatch):
        save_cookie("k=v")
        monkeypatch.setattr(cw, "ABLESCI_MAX_SUBMITS_PER_RUN", 2)
        dois = [f"10.1000/p{i}" for i in range(4)]
        lookup = {doi: {"title": "T-" + doi, "doi": doi} for doi in dois}
        client_cls = self._client_cls(
            {"lookup": lookup, "create": {"success": True, "assist_id": "X"}}
        )
        args = Mock(m=",".join(dois), c=None, o=str(tmp_path))
        cw.run_ablesci_submit_workflow(args, logger=Mock(), client_cls=client_cls)
        state = load_state(tmp_path)
        submitted = [
            d for d, e in state["assists"].items() if e["status"] == "submitted"
        ]
        assert len(submitted) == 2


class TestCollectWorkflow:
    def test_collect_downloads_ready_file(self, tmp_path, config_dir):
        save_cookie("k=v")
        save_state(
            tmp_path,
            {
                "schema": STATE_SCHEMA,
                "assists": {
                    "10.1000/aaa": {
                        "assist_id": "Ab1",
                        "status": "submitted",
                        "submitted_at": "2026-11-07T10:00:00",
                    }
                },
            },
        )

        class FakeClient:
            def __init__(self, cookie: str):
                pass

            def verify_session(self) -> bool:
                return True

            def sign_in(self):
                return {"success": False, "already": True, "message": "", "points": ""}

            def list_my_pending_confirmations(self):
                return []

            def list_my_waiting_requests(self):
                return []

            def list_my_given_assists(self):
                return {}

            def get_assist_status(self, assist_id: str):
                return {
                    "state": "completed",
                    "file_ready": True,
                    "file_deleted": False,
                    "awaiting_confirm": False,
                    "download_url": "/assist/download?id=Ab1",
                    "assist_file_id": "",
                    "doi": "10.1000/aaa",
                    "detail_url": "u",
                    "message": "",
                }

            def download_file(self, href: str, save_path):
                Path(save_path).write_bytes(b"%PDF-1.4 test")
                return {"success": True, "path": str(save_path), "message": ""}

        args = Mock(o=str(tmp_path))
        cw.run_ablesci_collect_workflow(args, logger=Mock(), client_cls=FakeClient)

        state = load_state(tmp_path)
        entry = state["assists"]["10.1000/aaa"]
        assert entry["status"] == "collected"
        assert entry["file_path"].endswith("101000aaa.pdf")
        assert Path(entry["file_path"]).read_bytes() == b"%PDF-1.4 test"

    def test_collect_marks_expired(self, tmp_path, config_dir):
        save_cookie("k=v")
        save_state(
            tmp_path,
            {
                "schema": STATE_SCHEMA,
                "assists": {"10.1000/aaa": {"assist_id": "Ab1", "status": "submitted"}},
            },
        )

        class FakeClient:
            def __init__(self, cookie: str):
                pass

            def verify_session(self) -> bool:
                return True

            def sign_in(self):
                return {"success": False, "already": True, "message": "", "points": ""}

            def list_my_pending_confirmations(self):
                return []

            def list_my_waiting_requests(self):
                return []

            def list_my_given_assists(self):
                return {}

            def get_assist_status(self, assist_id: str):
                return {
                    "state": "expired",
                    "file_ready": False,
                    "file_deleted": True,
                    "download_url": "",
                    "assist_file_id": "",
                    "doi": "",
                    "detail_url": "u",
                    "message": "",
                }

        args = Mock(o=str(tmp_path))
        cw.run_ablesci_collect_workflow(args, logger=Mock(), client_cls=FakeClient)
        assert load_state(tmp_path)["assists"]["10.1000/aaa"]["status"] == "expired"

    def test_collect_waits_for_pending(self, tmp_path, config_dir):
        save_cookie("k=v")
        save_state(
            tmp_path,
            {
                "schema": STATE_SCHEMA,
                "assists": {"10.1000/aaa": {"assist_id": "Ab1", "status": "submitted"}},
            },
        )

        class FakeClient:
            def __init__(self, cookie: str):
                pass

            def verify_session(self) -> bool:
                return True

            def sign_in(self):
                return {"success": False, "already": True, "message": "", "points": ""}

            def list_my_pending_confirmations(self):
                return []

            def list_my_waiting_requests(self):
                return []

            def list_my_given_assists(self):
                return {}

            def get_assist_status(self, assist_id: str):
                return {
                    "state": "pending",
                    "file_ready": False,
                    "file_deleted": False,
                    "download_url": "",
                    "assist_file_id": "",
                    "doi": "",
                    "detail_url": "u",
                    "message": "",
                }

        args = Mock(o=str(tmp_path))
        cw.run_ablesci_collect_workflow(args, logger=Mock(), client_cls=FakeClient)
        entry = load_state(tmp_path)["assists"]["10.1000/aaa"]
        assert entry["status"] == "submitted"
        assert get_credentials_path().exists() is True


class TestEmitFailedDois:
    """failed_dois.csv 导出（喂给 --ablesci-submit 的流水线件）"""

    def test_exports_failed_and_unresolved_dois(self, tmp_path):
        results = [
            {"success": False, "doi": "10.1000/failed-download"},
            {"success": True, "doi": "10.1000/ok"},  # 成功的不进清单
            {"success": False, "doi": ""},  # 无 DOI 跳过
        ]
        plan_entries = [
            {
                "status": "skipped",
                "skip_reason": "unresolved_identifier",
                "paper": {"doi": "10.1000/never-tried"},
            },
            {
                "status": "skipped",
                "skip_reason": "duplicate",
                "paper": {"doi": "10.1000/dup"},  # 重复项不是失败
            },
            {"status": "ready", "paper": {"doi": "10.1000/ready"}},
        ]

        path = cw.emit_failed_dois(
            Mock(), results, str(tmp_path), plan_entries=plan_entries
        )

        assert path is not None and path.exists()
        lines = path.read_text(encoding="utf-8").splitlines()
        assert lines[0] == "doi"
        assert lines[1:] == ["10.1000/failed-download", "10.1000/never-tried"]

    def test_no_failures_returns_none(self, tmp_path):
        results = [{"success": True, "doi": "10.1000/ok"}]
        assert (
            cw.emit_failed_dois(Mock(), results, str(tmp_path), plan_entries=[]) is None
        )
        assert not (tmp_path / "failed_dois.csv").exists()


class TestAssistClient:
    """应助客户端方法（大厅扫描 / brief / 上传）"""

    HALL_HTML = (
        '<a href="/assist/detail?id=Aaa111">x</a>'
        '<a href="https://www.ablesci.com/assist/detail?id=Bbb222">y</a>'
        '<a href="/assist/detail?id=Aaa111#assist-timeline">dup</a>'
    )

    def test_list_waiting_assists_dedupes(self):
        session = FakeSession([("assist/index", _resp(200, text=self.HALL_HTML))])
        ids = AbleSciClient("k=v", session=session).list_waiting_assists()
        assert ids == ["Aaa111", "Bbb222"]

    def test_list_waiting_stops_on_error(self):
        session = FakeSession([("assist/index", requests.ConnectionError("boom"))])
        assert AbleSciClient("k=v", session=session).list_waiting_assists() == []

    def test_brief_parses_fields(self):
        html = (
            "<html><body>求助中 <td>悬赏 50 积分</td>"
            "标题 CRISPR Review 网址"
            "<div>DOI\t 10.1000/wanted 复制 doi</div></body></html>"
        )
        session = FakeSession([("assist/detail", _resp(200, text=html))])
        brief = AbleSciClient("k=v", session=session).get_assist_brief("Aaa")
        assert brief["doi"] == "10.1000/wanted"
        assert brief["point"] == 50
        assert brief["waiting"] is True
        assert brief["is_own"] is False

    def test_brief_detects_already_assisted(self):
        html = (
            "<html><body>求助中 已经有人上传了文献，正在等待求助者确认"
            "<div>DOI 10.1000/taken 复制 doi</div></body></html>"
        )
        session = FakeSession([("assist/detail", _resp(200, text=html))])
        brief = AbleSciClient("k=v", session=session).get_assist_brief("X")
        assert brief["already_assisted"] is True

    def test_brief_detects_own_request(self):
        html = (
            "<html><body>求助中 采纳文件 驳回文件"
            "<div>DOI 10.1000/mine 复制 doi</div></body></html>"
        )
        session = FakeSession([("assist/detail", _resp(200, text=html))])
        brief = AbleSciClient("k=v", session=session).get_assist_brief("X")
        assert brief["is_own"] is True

    def test_brief_login_expired(self):
        # requests 默认跟随重定向：302 落到登录页后以 200 + 登录 URL 呈现
        session = FakeSession(
            [
                (
                    "assist/detail",
                    _resp(
                        200, text="请先登录", url="https://www.ablesci.com/site/login"
                    ),
                )
            ]
        )
        brief = AbleSciClient("k=v", session=session).get_assist_brief("X")
        assert "登录已过期" in brief["message"]

    def test_upload_json_success(self, tmp_path):
        pdf = tmp_path / "a.pdf"
        pdf.write_bytes(b"%PDF-1.4 test")
        session = FakeSession(
            [
                ("GET assist/create", _resp(200, text=CSRF_HTML)),
                (
                    "POST assist/upload",
                    _resp(200, json_data={"code": 0, "msg": "上传成功"}),
                ),
            ]
        )
        result = AbleSciClient("k=v", session=session).upload_assist_file("Aaa", pdf)
        assert result["success"] is True
        post = [c for c in session.calls if c[0] == "POST"][0]
        # 端点已现场校准：/assist/upload 会 404，真实接口是 upload-request
        assert "/assist/upload-request" in post[1]
        assert "t" in post[2].get("params", {})
        assert post[2]["data"]["assist_id"] == "Aaa"
        assert len(post[2]["data"]["file_md5"]) == 32
        assert post[2]["data"]["filesize"] == str(pdf.stat().st_size)
        assert "file" in post[2]["files"]

    def test_upload_rejected(self, tmp_path):
        pdf = tmp_path / "a.pdf"
        pdf.write_bytes(b"%PDF-1.4 x")
        session = FakeSession(
            [
                ("GET assist/create", _resp(200, text=CSRF_HTML)),
                (
                    "POST assist/upload",
                    _resp(200, json_data={"code": 1, "msg": "文件类型不允许"}),
                ),
            ]
        )
        result = AbleSciClient("k=v", session=session).upload_assist_file("Aaa", pdf)
        assert result["success"] is False
        assert "文件类型" in result["message"]

    def test_upload_missing_file(self, tmp_path):
        session = FakeSession([])
        result = AbleSciClient("k=v", session=session).upload_assist_file(
            "Aaa", tmp_path / "ghost.pdf"
        )
        assert result["success"] is False


class TestAssistWorkflow:
    """--ablesci-assist 守门工作流"""

    class _Resolver:
        def __init__(self, mapping):
            self.mapping = mapping

        def resolve_oa_pdfs(self, dois):
            return {d: self.mapping[d] for d in dois if d in self.mapping}

    def _client_cls(self, script: dict):
        class FakeAssistClient:
            def __init__(self, cookie: str):
                pass

            def verify_session(self) -> bool:
                return True

            def sign_in(self):
                return {
                    "success": False,
                    "already": True,
                    "message": "",
                    "points": "",
                }

            def list_waiting_assists(self, max_items=25, max_pages=2):
                return script.get("ids", [])

            def get_assist_brief(self, assist_id: str):
                return script["briefs"][assist_id]

            def download_file(self, href, save_path):
                from pathlib import Path as _P

                _P(save_path).write_bytes(b"%PDF-1.4 ok")
                return {"success": True, "path": str(save_path), "message": ""}

            def upload_assist_file(self, assist_id, file_path):
                return script.get("upload", {"success": True, "message": ""})

        return FakeAssistClient

    @staticmethod
    def _brief(assist_id, doi, *, point=10, own=False):
        return {
            "assist_id": assist_id,
            "doi": doi,
            "title": "T",
            "point": point,
            "is_own": own,
            "waiting": True,
            "detail_url": "u",
            "message": "",
        }

    def test_full_assist_flow_records_state(self, tmp_path, config_dir):
        save_cookie("k=v")
        client_cls = self._client_cls(
            {
                "ids": ["Aaa", "Bbb"],
                "briefs": {
                    "Aaa": self._brief("Aaa", "10.1000/good"),
                    "Bbb": self._brief("Bbb", "10.1000/mine", own=True),
                },
            }
        )
        resolver = self._Resolver({"10.1000/good": ("https://x/a.pdf", "unpaywall")})
        args = Mock(o=str(tmp_path))
        cw.run_ablesci_assist_workflow(
            args, logger=Mock(), client_cls=client_cls, oa_resolver=resolver
        )
        state = load_state(tmp_path)
        given = state["assists_given"]
        assert "Aaa" in given
        assert given["Aaa"]["status"] == "uploaded"
        assert given["Aaa"]["provider"] == "unpaywall"
        assert "Bbb" not in given  # 自己的单被跳过

    def test_guard_skips_high_point_and_already_given(self, tmp_path, config_dir):
        save_cookie("k=v")
        save_state(
            tmp_path,
            {
                "schema": STATE_SCHEMA,
                "assists_given": {"Aaa": {"doi": "10.1000/good", "status": "uploaded"}},
            },
        )
        client_cls = self._client_cls(
            {
                "ids": ["Aaa", "Trap"],
                "briefs": {
                    "Trap": self._brief("Trap", "10.1000/trap", point=10000),
                    "Aaa": self._brief("Aaa", "10.1000/good"),
                },
            }
        )
        args = Mock(o=str(tmp_path))
        cw.run_ablesci_assist_workflow(
            args, logger=Mock(), client_cls=client_cls, oa_resolver=self._Resolver({})
        )
        state = load_state(tmp_path)
        # Trap（高额）被跳过，Aaa（已应助）不重复
        assert list(state["assists_given"]) == ["Aaa"]

    def test_unresolvable_doi_skipped(self, tmp_path, config_dir):
        save_cookie("k=v")
        client_cls = self._client_cls(
            {
                "ids": ["Aaa"],
                "briefs": {"Aaa": self._brief("Aaa", "10.1000/missing")},
            }
        )
        args = Mock(o=str(tmp_path))
        cw.run_ablesci_assist_workflow(
            args, logger=Mock(), client_cls=client_cls, oa_resolver=self._Resolver({})
        )
        # 未命中记为 no_source（3 天内不再重试），但不算应助
        entry = load_state(tmp_path)["assists_given"]["Aaa"]
        assert entry["status"] == "no_source"
        assert entry["reason"] == "resolver_miss"

    def test_no_source_entries_retried_after_window(self, tmp_path, config_dir):
        """no_source 超过 3 天可以重试；未过期则跳过"""
        assert (
            cw._assist_entry_blocks_retry(
                {"status": "no_source", "assisted_at": "2020-01-01T00:00:00"}
            )
            is False
        )
        assert (
            cw._assist_entry_blocks_retry(
                {"status": "no_source", "assisted_at": cw._now_iso()}
            )
            is True
        )
        assert cw._assist_entry_blocks_retry({"status": "uploaded"}) is True
        assert cw._assist_entry_blocks_retry({}) is False

    def test_undeliverable_file_not_uploaded(self, tmp_path, config_dir):
        save_cookie("k=v")
        client_cls = self._client_cls(
            {
                "ids": ["Aaa"],
                "briefs": {"Aaa": self._brief("Aaa", "10.1000/hit")},
            }
        )
        client_cls.download_file = lambda self, href, save_path: {
            "success": False,
            "message": "不是 PDF",
            "path": str(save_path),
        }
        resolver = self._Resolver({"10.1000/hit": ("https://x/a.pdf", "unpaywall")})
        args = Mock(o=str(tmp_path))
        cw.run_ablesci_assist_workflow(
            args, logger=Mock(), client_cls=client_cls, oa_resolver=resolver
        )
        # 下载失败：记录 no_source 且绝不上传
        entry = load_state(tmp_path)["assists_given"]["Aaa"]
        assert entry["status"] == "no_source"
        assert entry["reason"] == "download_failed"


class TestPendingConfirmationDiscovery:
    """平台侧「待确认」列表与采纳流程"""

    def test_list_my_pending_confirmations_parses_rows(self):
        html = (
            "<table>"
            '<tr class="list-item"><td class="list-time">2026-11-10</td>'
            '<td class="list-subject"><a href="/assist/detail?id=Aaa1">t</a></td></tr>'
            '<tr class="list-item"><td><a href="/assist/detail?id=Bbb2">t</a></td></tr>'
            "</table>"
        )
        session = FakeSession([("my/assist-my", _resp(200, text=html))])
        ids = AbleSciClient("k=v", session=session).list_my_pending_confirmations()
        assert ids == ["Aaa1", "Bbb2"]

    def test_list_pending_empty_on_error(self):
        session = FakeSession([("my/assist-my", requests.ConnectionError("x"))])
        assert (
            AbleSciClient("k=v", session=session).list_my_pending_confirmations() == []
        )

    def test_collect_discovers_platform_pending_and_accepts(self, tmp_path, config_dir):
        """本地没有记录、但平台侧待确认的求助也应被采纳并下载"""
        save_cookie("k=v")

        class FakeClient:
            def __init__(self, cookie: str):
                pass

            def verify_session(self) -> bool:
                return True

            def sign_in(self):
                return {"success": False, "already": True, "message": "", "points": ""}

            def list_my_pending_confirmations(self):
                return ["P1"]

            def list_my_waiting_requests(self):
                return []

            def list_my_given_assists(self):
                return {}

            def get_assist_status(self, assist_id: str):
                return {
                    "assist_id": assist_id,
                    "state": "completed",
                    "file_ready": True,
                    "file_deleted": False,
                    "awaiting_confirm": True,
                    "download_url": f"/assist/download?id={assist_id}",
                    "assist_file_id": "F1",
                    "doi": "10.1000/discovered",
                    "detail_url": "u",
                    "message": "",
                }

            def accept_file(self, file_id: str):
                assert file_id == "F1"
                return {"success": True, "message": ""}

            def download_file(self, href, save_path):
                from pathlib import Path as _P

                _P(save_path).write_bytes(b"%PDF-1.4 accepted")
                return {"success": True, "path": str(save_path), "message": ""}

        cw.run_ablesci_collect_workflow(
            Mock(o=str(tmp_path)), logger=Mock(), client_cls=FakeClient
        )

        state = load_state(tmp_path)
        entry = state["assists"]["10.1000/discovered"]
        assert entry["status"] == "collected"
        collected_files = list((tmp_path).glob("*.pdf"))
        assert collected_files, "应下载出 PDF 文件"
