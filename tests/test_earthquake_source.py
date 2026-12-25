"""earthquake_source.py のテスト(ネットワークはスタブに置き換える)。"""
import asyncio
import json

import pytest
import requests
import websockets.exceptions

import earthquake_source
from earthquake_source import (
    EarthquakeStream,
    NormalizationError,
    fetch_seed_earthquakes,
    format_max_scale,
    next_backoff_seconds,
    normalize_p2pquake_message,
    parse_jma_coordinate,
    parse_jma_depth,
)


@pytest.mark.parametrize(
    ("cod", "coord", "depth"),
    [
        ("+37.3+139.1-10000/", (37.3, 139.1), 10),
        ("+37.3+139.1+0/", (37.3, 139.1), 0),
        ("-5.5-120.0-600000/", (-5.5, -120.0), 600),
        ("+37.3+139.1/", (37.3, 139.1), None),
        ("", None, None),
    ],
)
def test_parse_jma_cod(cod, coord, depth):
    assert parse_jma_coordinate(cod) == coord
    assert parse_jma_depth(cod) == depth


class _JmaResponse:
    def __init__(self, data, error=None):
        self.data = data
        self.error = error

    def raise_for_status(self):
        if self.error:
            raise self.error

    def json(self):
        return self.data


def test_fetch_seed_earthquakes_returns_newest_rows(monkeypatch):
    items = [
        {"at": "2026-07-01T02:03:00+09:00", "anm": "浦河沖", "mag": "5.2",
         "maxi": "5+", "cod": "+42.1+142.8-10000/"},
        {"at": "2026-06-30T23:59:00+09:00"},
        {"at": "2026-06-29T00:00:00+09:00"},
    ]
    calls = []

    def fake_get(url, timeout):
        calls.append((url, timeout))
        return _JmaResponse(items)

    monkeypatch.setattr(earthquake_source.requests, "get", fake_get)

    assert fetch_seed_earthquakes(2) == [
        {"time": "07/01 02:03", "anm": "浦河沖", "mag": "5.2", "maxi": "5+",
         "coord": (42.1, 142.8), "depth": "10"},
        {"time": "06/30 23:59", "anm": "不明", "mag": "-", "maxi": "-",
         "coord": None, "depth": "-"},
    ]
    assert calls == [(earthquake_source.JMA_LIST_URL, 10)]


def test_fetch_seed_earthquakes_propagates_http_error(monkeypatch):
    monkeypatch.setattr(
        earthquake_source.requests,
        "get",
        lambda url, timeout: _JmaResponse([], requests.HTTPError("503")),
    )

    with pytest.raises(requests.HTTPError):
        fetch_seed_earthquakes(3)


@pytest.mark.parametrize(
    ("max_scale", "expected"),
    [
        (10, "1"), (20, "2"), (30, "3"), (40, "4"), (45, "5-"), (50, "5+"),
        (55, "6-"), (60, "6+"), (70, "7"), (-1, "-"), (999, "-"),
    ],
)
def test_format_max_scale(max_scale, expected):
    assert format_max_scale(max_scale) == expected


def _message(max_scale=50, **hypocenter):
    base = {"name": "浦河沖", "latitude": 42.1, "longitude": 142.8,
            "magnitude": 5.2, "depth": 10}
    base.update(hypocenter)
    earthquake = {"time": "2026/07/11 12:34:00", "hypocenter": base}
    if max_scale is not None:
        earthquake["maxScale"] = max_scale
    return {"code": 551, "earthquake": earthquake}


ROW = {"time": "07/11 12:34", "anm": "浦河沖", "mag": "5.2", "maxi": "5+",
       "coord": (42.1, 142.8), "depth": "10"}


@pytest.mark.parametrize(
    ("message", "changed"),
    [
        (_message(), {}),
        (_message(depth=0), {"depth": "0"}),
        (_message(depth=-1), {"depth": "-"}),
        (_message(depth=None), {"depth": "-"}),
        (_message(magnitude=-1), {"mag": "-"}),
        (_message(magnitude=None), {"mag": "-"}),
        (_message(latitude=-200), {"coord": None}),
        (_message(longitude=-200), {"coord": None}),
        (_message(latitude=None), {"coord": None}),
        (_message(max_scale=None), {"maxi": "-"}),
    ],
)
def test_normalize_p2pquake_message(message, changed):
    assert normalize_p2pquake_message(message) == {**ROW, **changed}


@pytest.mark.parametrize(
    ("key", "changed"),
    [("depth", {"depth": "-"}), ("magnitude", {"mag": "-"}), ("latitude", {"coord": None})],
)
def test_normalize_p2pquake_message_treats_absent_key_as_unknown(key, changed):
    message = _message()
    del message["earthquake"]["hypocenter"][key]

    assert normalize_p2pquake_message(message) == {**ROW, **changed}


@pytest.mark.parametrize(
    ("message", "error_message"),
    [
        ({}, "earthquake フィールドがありません。"),
        ({"earthquake": {"time": "2026/07/11 12:34:00"}}, "震源名または発生時刻がありません。"),
        ({"earthquake": {"hypocenter": {"name": "浦河沖"}}}, "震源名または発生時刻がありません。"),
    ],
)
def test_normalize_p2pquake_message_requires_fields(message, error_message):
    with pytest.raises(NormalizationError) as error:
        normalize_p2pquake_message(message)

    assert str(error.value) == error_message


def test_next_backoff_seconds_doubles_up_to_cap():
    delays = [0.0]
    for _ in range(7):
        delays.append(next_backoff_seconds(delays[-1]))

    assert delays[1:] == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


class _FakeWebSocket:
    def __init__(self, messages):
        self.messages = messages

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def __aiter__(self):
        for message in self.messages:
            yield message


def _first_row(monkeypatch, connections):
    """connections を接続順に返し、最初の行と再接続の待機秒数を返す。"""
    pending = iter(connections)
    delays = []

    def connect(url):
        connection = next(pending)
        if isinstance(connection, Exception):
            raise connection
        return _FakeWebSocket(connection)

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(earthquake_source.websockets, "connect", connect)
    monkeypatch.setattr(earthquake_source.asyncio, "sleep", fake_sleep)

    async def consume():
        stream = EarthquakeStream().listen()
        try:
            return await anext(stream)
        finally:
            await stream.aclose()

    return asyncio.run(consume()), delays


@pytest.mark.parametrize(
    "ignored",
    [
        "not-json",
        json.dumps([1, 2, 3]),
        json.dumps({"code": 552}),
        json.dumps({"code": 551, "earthquake": ["x"]}),
        json.dumps({"code": 551, "earthquake": {
            "time": "not-a-time", "hypocenter": {"name": "浦河沖"}}}),
        json.dumps({"code": 551, "earthquake": {
            "time": 123, "hypocenter": {"name": "浦河沖"}}}),
    ],
)
def test_listen_skips_unusable_message_and_continues(monkeypatch, ignored):
    row, delays = _first_row(monkeypatch, [[ignored, json.dumps(_message())]])

    assert row == ROW
    assert delays == []


def test_listen_reconnects_with_backoff_and_resets_after_connecting(monkeypatch):
    row, delays = _first_row(monkeypatch, [
        OSError("refused"),
        websockets.exceptions.ConnectionClosedError(None, None),
        [],  # 正常終了
        OSError("refused"),
        [json.dumps(_message())],
    ])

    assert row == ROW
    assert delays == [1.0, 2.0, 1.0, 2.0]
