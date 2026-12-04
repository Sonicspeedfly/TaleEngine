"""Живые окна лимитов (2.33.0): 60 с и 5 часов по моделям, 429, оценка входа."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend import llm_gateway, usage_stats


@pytest.fixture(autouse=True)
def clean():
    usage_stats._live.clear()
    usage_stats._headers.clear()
    yield
    usage_stats._live.clear()


def test_windows_by_model():
    now = 100_000.0
    for t, model, prompt, status in [(now - 10, "litellm_proxy/gemini-4-carbon", 200_000, "ok"),
                                     (now - 30, "litellm_proxy/gemini-4-carbon", 0, "429"),
                                     (now - 120, "litellm_proxy/gemini-4-carbon", 50_000, "ok"),
                                     (now - 6 * 3600, "litellm_proxy/gemini-4-carbon", 1, "ok"),
                                     (now - 5, "litellm_proxy/acc2/gemini-4-carbon", 9, "ok")]:
        ev = usage_stats.live_begin("chat", model, 777)
        ev["t"] = t
        usage_stats.live_end(ev, {"prompt": prompt, "completion": 10} if prompt else None, status)
    s = {m["model"]: m for m in usage_stats.live_summary(now)["models"]}
    c = s["gemini-4-carbon"]
    # 429 без usage — вход по оценке; запрос старше минуты — только в 5 ч; старше 5 ч — нигде.
    assert c["rpm"] == 2 and c["itpm"] == 200_000 + 777 and c["r429"] == 1 and c["req_5h"] == 3
    assert c["decay_in"] == 30.0 and c["free_5h_in"] == 5 * 3600 - 120
    assert s["acc2/gemini-4-carbon"]["rpm"] == 1   # аккаунты не смешиваются


def _chunk(text=None, usage=None):
    ch = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=text, reasoning_content=None),
                                                  finish_reason=None)] if text else [])
    if usage:
        ch.usage = SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1], prompt_tokens_details=None)
    return ch


@pytest.mark.asyncio
async def test_gateway_records_attempts_and_429(monkeypatch):
    class Stream:
        _hidden_params = {"additional_headers": {"x-ratelimit-remaining-tokens": "4000"}}

        def __init__(self):
            self._items = [_chunk("Привет"), _chunk(usage=(1234, 56))]

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._items:
                raise StopAsyncIteration
            return self._items.pop(0)

    async def ok(**kw):
        return Stream()

    with patch("backend.llm_gateway.litellm.acompletion", new=ok):
        assert [t async for t in llm_gateway._stream_once([{"role": "user", "content": "привет"}])] == ["Привет"]
    ev = usage_stats._live[-1]
    assert ev["status"] == "ok" and ev["prompt"] == 1234 and ev["completion"] == 56 and ev["est"] > 0
    assert usage_stats._headers[ev["model"]]["x-ratelimit-remaining-tokens"] == "4000"

    async def limited(**kw):
        raise Exception("RateLimitError: 429 Resource exhausted. Please try again later.")

    with patch("backend.llm_gateway.litellm.acompletion", new=limited):
        with pytest.raises(Exception):
            _ = [t async for t in llm_gateway._stream_once([{"role": "user", "content": "привет"}])]
    assert usage_stats._live[-1]["status"] == "429"


def test_live_endpoint(client):
    usage_stats.live_end(usage_stats.live_begin("chat", "litellm_proxy/gemini-3.8-flash", 10), {"prompt": 5}, "ok")
    body = client.get("/api/usage/live").json()
    assert body["window_s"] == 60 and body["models"][0]["model"] == "gemini-3.8-flash"
