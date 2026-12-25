"""quote0_client.py の API クライアントと CLI のテスト。"""
import json

import pytest
import requests

import quote0_client
from quote0_client import Quote0Client


def test_get_api_key_reads_env_var(monkeypatch):
    """DOT_APP_API_TOKEN が設定されていればその値を返す。"""
    monkeypatch.setenv("DOT_APP_API_TOKEN", "dummy-token")
    assert quote0_client.get_api_key() == "dummy-token"


def test_get_api_key_exits_when_missing(monkeypatch):
    """DOT_APP_API_TOKEN が未設定なら SystemExit する。"""
    monkeypatch.delenv("DOT_APP_API_TOKEN", raising=False)
    with pytest.raises(SystemExit) as error:
        quote0_client.get_api_key()
    assert error.value.code == "DOT_APP_API_TOKEN が .env にも環境変数にも見つかりません。"


class _FakeResponse:
    """requests の Response を模した簡易スタブ。"""

    def __init__(self, status_code=200, json_data=None, content=b"", raise_json=False):
        self.status_code = status_code
        self._json_data = json_data
        self.content = content
        self.text = "" if not raise_json else "not-json"
        self._raise_json = raise_json

    def json(self):
        if self._raise_json:
            raise ValueError("invalid json")
        return self._json_data


def test_get_current_image_returns_bytes_on_success(monkeypatch):
    """device_status とダウンロードが両方成功した場合、画像バイト列を返す。"""
    client = Quote0Client("dummy-token")

    status_resp = _FakeResponse(
        status_code=200,
        json_data={"renderInfo": {"current": {"image": "https://example.com/current.png"}}},
    )
    monkeypatch.setattr(client, "device_status", lambda device_id: status_resp)

    download_resp = _FakeResponse(status_code=200, content=b"png-bytes")
    monkeypatch.setattr(
        quote0_client.requests, "get", lambda url, timeout=10: download_resp
    )

    assert client.get_current_image("device-1") == b"png-bytes"


@pytest.mark.parametrize(
    "status_resp",
    [
        _FakeResponse(status_code=404),
        _FakeResponse(raise_json=True),
        _FakeResponse(json_data=None),
        _FakeResponse(json_data=["unexpected", "list"]),
        _FakeResponse(json_data={"renderInfo": None}),
        _FakeResponse(json_data={"renderInfo": {"current": {}}}),
        _FakeResponse(json_data={"renderInfo": {"current": {"image": []}}}),
    ],
)
def test_get_current_image_returns_none_for_unusable_status(monkeypatch, status_resp):
    client = Quote0Client("dummy-token")
    monkeypatch.setattr(client, "device_status", lambda device_id: status_resp)

    assert client.get_current_image("device-1") is None


def test_get_current_image_supports_image_as_list(monkeypatch):
    """renderInfo.current.image が配列で返された場合、先頭要素を URL として使う。"""
    client = Quote0Client("dummy-token")

    status_resp = _FakeResponse(
        status_code=200,
        json_data={
            "renderInfo": {"current": {"image": ["https://example.com/current.png"]}}
        },
    )
    monkeypatch.setattr(client, "device_status", lambda device_id: status_resp)

    download_resp = _FakeResponse(status_code=200, content=b"png-bytes")
    monkeypatch.setattr(
        quote0_client.requests, "get", lambda url, timeout=10: download_resp
    )

    assert client.get_current_image("device-1") == b"png-bytes"


def test_get_current_image_returns_none_when_device_status_raises(monkeypatch):
    """device_status がネットワークエラーで例外を送出した場合も None を返す
    (fail-open。呼び出し側で例外を伝播させて落とさない)。
    """
    client = Quote0Client("dummy-token")

    def _raise_connection_error(device_id):
        raise requests.ConnectionError("connection refused")

    monkeypatch.setattr(client, "device_status", _raise_connection_error)

    assert client.get_current_image("device-1") is None


def test_get_current_image_returns_none_when_download_fails(monkeypatch):
    """画像ダウンロードが失敗した場合は None を返す。"""
    client = Quote0Client("dummy-token")

    status_resp = _FakeResponse(
        status_code=200,
        json_data={"renderInfo": {"current": {"image": "https://example.com/current.png"}}},
    )
    monkeypatch.setattr(client, "device_status", lambda device_id: status_resp)

    download_resp = _FakeResponse(status_code=404)
    monkeypatch.setattr(
        quote0_client.requests, "get", lambda url, timeout=10: download_resp
    )

    assert client.get_current_image("device-1") is None


def test_get_current_image_returns_none_when_download_raises(monkeypatch):
    client = Quote0Client("dummy-token")
    status_resp = _FakeResponse(
        json_data={"renderInfo": {"current": {"image": "https://example.com/a.png"}}}
    )
    monkeypatch.setattr(client, "device_status", lambda device_id: status_resp)

    def fail(url, timeout):
        raise requests.Timeout("timed out")

    monkeypatch.setattr(quote0_client.requests, "get", fail)

    assert client.get_current_image("device-1") is None


@pytest.fixture
def requests_sent(monkeypatch):
    sent = []

    def fake_request(session, method, url, **kwargs):
        sent.append((method, url, session.headers["Authorization"], kwargs))
        return _FakeResponse(json_data={})

    monkeypatch.setattr(quote0_client.requests.Session, "request", fake_request)
    monkeypatch.setenv("DOT_APP_API_TOKEN", "dummy-token")
    return sent


def test_push_image_posts_json_with_auth_and_timeout(requests_sent):
    Quote0Client("dummy-token").push_image("device-1", ditherType="NONE")

    assert requests_sent == [(
        "POST",
        "https://dot.mindreset.tech/api/authV2/open/device/device-1/image",
        "Bearer dummy-token",
        {"data": json.dumps({"ditherType": "NONE"}), "timeout": 10},
    )]


@pytest.mark.parametrize(
    ("argv", "path", "body"),
    [
        (
            ["push-text", "d1", "--title", "t", "--no-refresh-now"],
            "text",
            {"refreshNow": False, "title": "t"},
        ),
        (
            ["push-canvas", "d1", "--window-data-file", "FILE", "--border", "0"],
            "canvas",
            {"refreshNow": True, "windowData": {"a": 1}, "border": 0},
        ),
    ],
)
def test_cli_sends_only_given_options(
    requests_sent, monkeypatch, tmp_path, argv, path, body
):
    window = tmp_path / "window.json"
    window.write_text('{"a": 1}')
    argv = [str(window) if a == "FILE" else a for a in argv]
    monkeypatch.setattr("sys.argv", ["quote0_client.py", *argv])

    quote0_client.main()

    [(method, url, _, kwargs)] = requests_sent
    assert (method, url.rsplit("/", 2)[1:]) == ("POST", ["d1", path])
    assert json.loads(kwargs["data"]) == body
