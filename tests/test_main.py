"""main.py の push・実行ループ・Sentry 設定のテスト。"""
import asyncio
import base64
from types import SimpleNamespace

import pytest
import requests
from sentry_sdk.transport import Transport

import main
from config import Config

ROWS = [{"time": "01/01 00:00", "anm": "テスト", "mag": "3", "maxi": "1",
         "coord": None, "depth": "10"}]


def _config(**overrides):
    values = dict(api_token="dummy-token", device_id="device-1",
                  min_push_interval_sec=30, entry_count=3)
    return Config(**{**values, **overrides})


class _Client:
    """push_image の結果を順に返す Quote0Client の代役。"""

    def __init__(self, *results, current=None):
        self.results = list(results)
        self.current = current
        self.pushes = []

    def get_current_image(self, device_id):
        return self.current

    def push_image(self, device_id, **options):
        self.pushes.append((device_id, options))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(status_code=result, text="")


@pytest.fixture
def sleeps(monkeypatch):
    calls = []
    monkeypatch.setattr(main.time, "sleep", calls.append)
    monkeypatch.setattr(main.time, "monotonic", lambda: 123.0)
    return calls


@pytest.fixture
def reports(monkeypatch):
    sent = []
    monkeypatch.setattr(main.sentry_sdk, "capture_exception", sent.append)
    monkeypatch.setattr(
        main.sentry_sdk, "capture_message",
        lambda message, level=None: sent.append((message, level)),
    )
    return sent


def _png(rows):
    return base64.b64decode(main.image_to_base64_png(main.render_image(rows)))


def test_push_sends_undithered_image(sleeps):
    client = _Client(200)

    assert main.push_rows(client, _config(), ROWS, None) == 123.0

    image = main.image_to_base64_png(main.render_image(ROWS))
    assert client.pushes == [("device-1", {
        "refreshNow": True,
        "image": f"data:image/png;base64,{image}",
        "border": 0,
        "ditherType": "NONE",
    })]


def test_push_skips_when_device_already_shows_same_image():
    client = _Client(current=_png(ROWS))

    assert main.push_rows(client, _config(), ROWS, 99.0) == 99.0
    assert client.pushes == []


def test_push_replaces_different_image(sleeps):
    client = _Client(200, current=_png([{**ROWS[0], "anm": "別の場所"}]))

    assert main.push_rows(client, _config(), ROWS, None) == 123.0
    assert len(client.pushes) == 1


def test_push_retries_transport_errors(sleeps, reports):
    timeout = requests.exceptions.ReadTimeout("timed out")
    client = _Client(timeout, timeout, 200)

    assert main.push_rows(client, _config(), ROWS, None) == 123.0
    assert sleeps == [1, 2]
    assert reports == []


def test_push_gives_up_after_three_attempts_and_reports(sleeps, reports):
    error = requests.exceptions.ConnectTimeout("connect timed out")
    client = _Client(error, error, error)

    assert main.push_rows(client, _config(), ROWS, 99.0) == 99.0
    assert len(client.pushes) == 3
    assert sleeps == [1, 2]
    assert reports == [error]


def test_push_reports_http_error_without_retry(sleeps, reports):
    client = _Client(404)

    assert main.push_rows(client, _config(), ROWS, 42.0) == 42.0
    assert len(client.pushes) == 1
    assert reports == [("push-image に失敗しました: HTTP 404", "warning")]


async def _settle(original_sleep):
    for _ in range(10):
        await original_sleep(0)


def _run_until_idle(monkeypatch, seed, new_rows, config):
    """run() を新着が尽きるまで動かし、to_thread 経由の push 内容を返す。"""
    pushed = []

    class Stream:
        async def listen(self):
            for row in new_rows:
                yield row
            await asyncio.Event().wait()

    def fetch(count):
        if isinstance(seed, Exception):
            raise seed
        return list(seed)

    async def fake_to_thread(function, client, config, rows, last_push_at):
        assert function is main.push_rows
        pushed.append(list(rows))
        return None

    monkeypatch.setattr(main, "fetch_seed_earthquakes", fetch)
    monkeypatch.setattr(main, "Quote0Client", lambda token: object())
    monkeypatch.setattr(main, "EarthquakeStream", Stream)
    monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)

    async def scenario():
        task = asyncio.create_task(main.run(config))
        await _settle(asyncio.sleep)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    return pushed


def test_run_pushes_seed_then_truncates_to_entry_count(monkeypatch):
    seed = [{"id": 2}, {"id": 1}]

    pushed = _run_until_idle(monkeypatch, seed, [{"id": 3}], _config(entry_count=2))

    assert pushed == [seed, [{"id": 3}, {"id": 2}]]


def test_run_continues_without_seed_when_fetch_fails(monkeypatch):
    pushed = _run_until_idle(monkeypatch, RuntimeError("down"), [{"id": 1}], _config())

    assert pushed == [[{"id": 1}]]


def test_run_returns_when_stream_ends(monkeypatch):
    class Stream:
        async def listen(self):
            return
            yield

    monkeypatch.setattr(main, "fetch_seed_earthquakes", lambda count: [])
    monkeypatch.setattr(main, "Quote0Client", lambda token: object())
    monkeypatch.setattr(main, "EarthquakeStream", Stream)

    asyncio.run(asyncio.wait_for(main.run(_config()), timeout=1))


@pytest.mark.parametrize("additional_row", [False, True])
def test_pending_rows_are_pushed_at_deadline_without_another_event(
    monkeypatch, additional_row
):
    async def scenario():
        clock = SimpleNamespace(now=100.0)
        queue = asyncio.Queue()
        pushed = []
        deadline = asyncio.Event()
        delays = []
        original_sleep = asyncio.sleep

        class FakeStream:
            async def listen(self):
                while True:
                    yield await queue.get()

        async def fake_sleep(delay):
            if delay <= 0:
                await original_sleep(0)
            else:
                delays.append(delay)
                await deadline.wait()

        async def fake_to_thread(function, client, config, rows, last_push_at):
            pushed.append((clock.now, list(rows)))
            return clock.now

        monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: clock.now))
        monkeypatch.setattr(main, "fetch_seed_earthquakes", lambda count: [])
        monkeypatch.setattr(main, "Quote0Client", lambda token: object())
        monkeypatch.setattr(main, "EarthquakeStream", FakeStream)
        monkeypatch.setattr(main.asyncio, "to_thread", fake_to_thread)
        monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
        task = asyncio.create_task(main.run(_config()))
        try:
            await queue.put({"id": 1})
            await _settle(original_sleep)
            clock.now = 110.0
            await queue.put({"id": 2})
            await _settle(original_sleep)
            assert pushed == [(100.0, [{"id": 1}])]
            assert delays == [20.0]
            expected_rows = [{"id": 2}, {"id": 1}]
            if additional_row:
                clock.now = 120.0
                await queue.put({"id": 3})
                await _settle(original_sleep)
                assert delays == [20.0]
                expected_rows.insert(0, {"id": 3})
            clock.now = 130.0
            deadline.set()
            await _settle(original_sleep)
            assert pushed == [(100.0, [{"id": 1}]), (130.0, expected_rows)]
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    monkeypatch.setenv("DOT_APP_API_TOKEN", "dummy-token")
    monkeypatch.setenv("DOT_DEVICE_ID", "dummy-device-id")


def test_main_skips_sentry_without_dsn(env, monkeypatch):
    initialized = []
    monkeypatch.setattr(main.sentry_sdk, "init", lambda **kw: initialized.append(kw))
    monkeypatch.setattr(main.asyncio, "run", lambda coro: coro.close())

    main.main()

    assert initialized == []


def test_main_exits_with_1_on_config_error(env, monkeypatch):
    monkeypatch.delenv("DOT_DEVICE_ID")
    monkeypatch.setattr(main.asyncio, "run", lambda coro: coro.close())

    with pytest.raises(SystemExit) as error:
        main.main()

    assert error.value.code == 1


def test_main_reports_and_reraises_unhandled_exception(env, reports, monkeypatch):
    boom = RuntimeError("boom")

    def fail(coro):
        coro.close()
        raise boom

    monkeypatch.setattr(main.asyncio, "run", fail)

    with pytest.raises(RuntimeError) as error:
        main.main()

    assert error.value is boom
    assert reports == [boom]


def test_sentry_events_omit_device_id_and_local_variables(env, monkeypatch):
    """実 SDK で送信直前のイベントを捕捉して確認する。"""
    events = []

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            event = envelope.get_event()
            if event:
                events.append(event)

    real_init = main.sentry_sdk.init
    monkeypatch.setattr(
        main.sentry_sdk, "init",
        lambda **kw: real_init(transport=MemoryTransport(), **kw),
    )
    monkeypatch.setenv("SENTRY_DSN", "https://example@glitchtip.example/1")
    path = "/authV2/open/device/synthetic-secret-device/image"

    def fail(coro):
        coro.close()
        main.logger.warning("Request failed for %s", path)
        raise RuntimeError(f"Max retries exceeded with url: {path}")

    monkeypatch.setattr(main.asyncio, "run", fail)
    main.sentry_sdk.get_isolation_scope().clear_breadcrumbs()

    try:
        with pytest.raises(RuntimeError):
            main.main()
    finally:
        main.sentry_sdk.get_client().close()
        main.sentry_sdk.get_global_scope().set_client(None)

    [event] = events
    [exception] = event["exception"]["values"]
    masked = "/authV2/open/device/<redacted>/image"
    assert exception["value"] == f"Max retries exceeded with url: {masked}"
    assert [c["message"] for c in event["breadcrumbs"]["values"]] == [
        f"Request failed for {masked}"
    ]
    assert all("vars" not in f for f in exception["stacktrace"]["frames"])


def test_scrub_event_masks_device_id_in_logentry():
    event = {"logentry": {"message": "failed /device/secret/image"}}

    assert main._scrub_event(event, {}) == {
        "logentry": {"message": "failed /device/<redacted>/image"}
    }


def test_scrub_breadcrumb_masks_url_and_truncates_message():
    crumb = {"message": "x" * 1000, "data": {"url": "https://a.example/device/secret/image"}}

    assert main._scrub_breadcrumb(crumb, {}) == {
        "message": "x" * 200,
        "data": {"url": "https://a.example/device/<redacted>/image"},
    }
