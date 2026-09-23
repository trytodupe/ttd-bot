from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import nonebot
import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = PROJECT_ROOT / "src" / "plugins"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

try:
    nonebot.get_driver()
except ValueError:
    nonebot.init(superusers={"12345"})

from scorev2_query.client import (  # noqa: E402
    ScoreV2QueryError,
    fetch_scorev2,
    format_scorev2,
    normalize_username,
)


def _payload() -> dict:
    return {
        "user": {"id": 7562902, "username": "mrekk", "globalRank": 1},
        "months": {"allTime": 251062, "sinceNov2022": 106064},
        "playcount": {"std": 243250, "taiko": 335, "ctb": 65, "mania": 1831, "sum": 245481},
        "scorev2": {"playcountSinceNov2022": 5581, "percentOfPlaysSinceNov2022": 5.261917332931061},
    }


class FakeResponse:
    def __init__(self, status_code: int, payload: dict | None) -> None:
        self.status_code = status_code
        self.payload = payload

    def json(self) -> dict | None:
        if self.payload is None:
            raise ValueError("invalid json")
        return self.payload


class FakeAsyncClient:
    response: FakeResponse
    requested: dict[str, object] = {}

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def get(self, url, **kwargs):
        type(self).requested = {"url": url, **kwargs}
        return self.response


def test_normalize_username() -> None:
    assert normalize_username("  The Kush Van Man  ") == "The Kush Van Man"
    assert normalize_username("user_name-[x]") == "user_name-[x]"
    assert normalize_username("") is None
    assert normalize_username("bad\nname") is None
    assert normalize_username("x" * 81) is None


def test_format_scorev2() -> None:
    assert format_scorev2(_payload()) == (
        "mrekk - #1\n"
        "ScoreV2（2022-11 起）：5,581\n"
        "占总 playcount：5.26%\n"
        "总 playcount：251,062\n"
        "2022-11 起 playcount：106,064\n"
        "非 V2 playcount：245,481\n"
        "模式：std 243,250 / taiko 335 / ctb 65 / mania 1,831"
    )


def test_format_scorev2_preserves_negative_values() -> None:
    payload = _payload()
    payload["scorev2"] = {
        "playcountSinceNov2022": -2008,
        "percentOfPlaysSinceNov2022": -717.142857,
    }

    text = format_scorev2(payload)

    assert "ScoreV2（2022-11 起）：-2,008" in text
    assert "占总 playcount：-717.14%" in text


@pytest.mark.asyncio
async def test_fetch_scorev2_success(monkeypatch) -> None:
    FakeAsyncClient.response = FakeResponse(200, _payload())
    FakeAsyncClient.requested = {}
    monkeypatch.setattr("scorev2_query.client.httpx.AsyncClient", FakeAsyncClient)

    payload = await fetch_scorev2("mrekk")

    assert payload["user"]["username"] == "mrekk"
    assert FakeAsyncClient.requested["params"] == {"username": "mrekk"}
    assert FakeAsyncClient.requested["url"].endswith("/api/scorev2")


@pytest.mark.asyncio
async def test_fetch_scorev2_maps_unknown_user_service_error(monkeypatch) -> None:
    FakeAsyncClient.response = FakeResponse(500, {"error": '{"error":null}'})
    monkeypatch.setattr("scorev2_query.client.httpx.AsyncClient", FakeAsyncClient)

    with pytest.raises(ScoreV2QueryError) as raised:
        await fetch_scorev2("unknown")

    assert raised.value.kind == "service_error"
    assert raised.value.reason


@pytest.mark.asyncio
async def test_fetch_scorev2_rejects_invalid_response(monkeypatch) -> None:
    FakeAsyncClient.response = FakeResponse(200, None)
    monkeypatch.setattr("scorev2_query.client.httpx.AsyncClient", FakeAsyncClient)

    with pytest.raises(ScoreV2QueryError) as raised:
        await fetch_scorev2("mrekk")

    assert raised.value.kind == "invalid_response"


@pytest.mark.asyncio
async def test_run_scorev2_query_formats_result(monkeypatch) -> None:
    from scorev2_query import __main__ as module

    captured = {}

    async def fake_fetch(username):
        assert username == "mrekk"
        return _payload()

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    monkeypatch.setattr(module, "fetch_scorev2", fake_fetch)
    matcher = SimpleNamespace(finish=fake_finish)

    await module.run_scorev2_query("mrekk", matcher)

    assert captured["message"].startswith("mrekk - #1\n")


@pytest.mark.asyncio
async def test_run_scorev2_query_requires_username() -> None:
    from scorev2_query import __main__ as module

    captured = {}

    async def fake_finish(message=None, **kwargs):
        captured["message"] = message

    await module.run_scorev2_query(None, SimpleNamespace(finish=fake_finish))

    assert captured == {"message": module.USAGE}
