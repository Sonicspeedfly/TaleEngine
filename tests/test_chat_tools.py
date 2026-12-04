"""Картинка инструментом в чате (2.34.0): вызов модели, генерация, результат модели и в ответе."""
import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend import chat_tools
from tests.test_attachment_blobs import _wait_done


def _png(w=32, h=18) -> str:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 30, 30)).save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


def _chunk(text=None, tool=None):
    delta = SimpleNamespace(content=text, reasoning_content=None, tool_calls=[tool] if tool else None)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)])


class FakeLLM:
    """1-й запрос — вызов инструмента (аргументы двумя кусками), 2-й — текст."""

    def __init__(self, args):
        self.calls, self.args = [], args

    async def __call__(self, **kw):
        self.calls.append(kw)
        first = len(self.calls) == 1
        a = json.dumps(self.args, ensure_ascii=False)

        async def gen():
            if first:
                yield _chunk(tool={"index": 0, "id": "call_1", "function": {"name": "chat_generate_or_edit_image",
                                                                         "arguments": a[:10]},
                                   "provider_specific_fields": {"thought_signature": "sig"}})
                yield _chunk(tool={"index": 0, "function": {"arguments": a[10:]}})
            else:
                yield _chunk("Вот закат 16:9 — красный.")
        return gen()


def _chat(client, name="Худ"):
    cid = client.post("/api/characters", json={"name": name}).json()["id"]
    return client.post(f"/api/sessions?character_id={cid}").json()["session_id"]


def test_model_draws_image_sees_it_and_it_is_saved(client):
    sid = _chat(client)
    llm = FakeLLM({"prompt": "red sunset", "aspect_ratio": "16:9", "image_size": "2K"})
    seen = {}

    async def fake_img(**kw):
        seen.update(kw)
        return SimpleNamespace(data=[{"b64_json": _png()}])

    saved = client.get("/api/settings/connection").json()
    try:
        # Активен второй аккаунт — картинка всё равно рисуется основным.
        client.put("/api/settings/connection", json={**saved, "image_model": "gemini-3-pro-image", "accounts": [
            {"name": "Основной", "prefix": ""}, {"name": "Сестра", "prefix": "acc2/"}], "active_account": 1})
        with patch("backend.llm_gateway.litellm.acompletion", new=llm), \
                patch("backend.llm_gateway.litellm.aimage_generation", new=fake_img):
            r = client.post(f"/api/sessions/{sid}/send", json={"content": "нарисуй закат"})
            _wait_done(client, r.json()["job_id"])
    finally:
        client.put("/api/settings/connection", json=saved)
    assert llm.calls[0]["tools"][0]["function"]["name"] == "chat_generate_or_edit_image"
    # 2.42.0: «Генерация картинок» по умолчанию — активный аккаунт чата («Сестра»)
    assert seen["model"] == "litellm_proxy/acc2/gemini-3-pro-image"
    assert seen["extra_body"] == {"aspect_ratio": "16:9", "image_size": "2K"}
    second = llm.calls[1]["messages"]
    tc = [m for m in second if m.get("tool_calls")][0]["tool_calls"][0]
    assert tc["id"] == "call_1" and tc["provider_specific_fields"] == {"thought_signature": "sig"}
    assert json.loads(tc["function"]["arguments"])["prompt"] == "red sunset"
    tool_msg = [m for m in second if m.get("role") == "tool"][0]
    assert json.loads(tool_msg["content"])["ok"] is True and json.loads(tool_msg["content"])["size"] == "32x18"
    assert any(b.get("type") == "image_url" for b in second[-1]["content"])   # модель видит картинку
    msgs = client.get(f"/api/sessions/{sid}/messages").json()
    bot = [m for m in msgs if m["role"] == "assistant"][-1]
    assert bot["content"] == "Вот закат 16:9 — красный."
    assert bot["attachments"][0]["type"] == "image"
    raw = client.get(f"/api/messages/{bot['id']}/att/0").content
    assert raw[:4] == b"\x89PNG"


def test_image_tool_off_or_web_search_means_no_tools(client):
    sid = _chat(client)
    llm = FakeLLM({"prompt": "x"})
    with patch("backend.llm_gateway.litellm.acompletion", new=llm):
        r = client.post(f"/api/sessions/{sid}/send", json={"content": "привет", "params": {"image_tool": False}})
        _wait_done(client, r.json()["job_id"])
    assert "tools" not in llm.calls[0]


@pytest.mark.asyncio
async def test_refs_resolve_and_errors():
    tc = chat_tools.ToolContext(session_id=1, connection={}, current_images=["data:image/png;base64,AAA"])
    tc.images.append({"data": "data:image/png;base64,BBB"})
    assert await tc._refs(["u0", "#g1"]) == ["data:image/png;base64,AAA", "data:image/png;base64,BBB"]
    with pytest.raises(ValueError):
        await tc._refs(["что-то"])
    with pytest.raises(ValueError):
        await tc._refs(["g5"])


def test_pick_model_any_account_by_task_accounts():
    """2.42.0: аккаунт — из «Распределения задач по аккаунтам», запретов по именам нет."""
    assert chat_tools.pick_model("other/gemini-3-pro-image", {"image_model": "nano"}) == "other/gemini-3-pro-image"
    assert chat_tools.pick_model("gemini-2.5-flash-image", {}) == "gemini-2.5-flash-image"
    assert chat_tools.pick_model("", {}) == chat_tools.DEFAULT_IMAGE_MODEL
    assert chat_tools.pick_model("", {"image_model": "other/x-image"}) == "other/x-image"
    routed = {"image_model": "gemini-3-pro-image", "task_accounts": {"image": "work/"},
              "accounts": [{"name": "Основной", "prefix": ""}, {"name": "Работа", "prefix": "work/"}]}
    assert chat_tools.pick_model("", routed) == "work/gemini-3-pro-image"


class FailSecond(FakeLLM):
    """1-й запрос — вызов инструмента, 2-й — падает (429 на тяжёлом запросе)."""

    async def __call__(self, **kw):
        if self.calls:
            self.calls.append(kw)
            raise Exception("RateLimitError: 429 Resource exhausted. Please try again later.")
        return await super().__call__(**kw)


def test_paid_image_is_not_redrawn_by_retries(client):
    sid = _chat(client, "Повтор")
    llm = FailSecond({"prompt": "cat"})
    drawn = []

    async def fake_img(**kw):
        drawn.append(kw)
        return SimpleNamespace(data=[{"b64_json": _png()}])

    with patch("backend.llm_gateway.litellm.acompletion", new=llm), \
            patch("backend.llm_gateway.litellm.aimage_generation", new=fake_img), \
            patch("backend.llm_gateway.LIGHT_RETRY_MIN_TOKENS", 0), patch("backend.llm_gateway.LIGHT_RETRY_PAUSE", 0):
        r = client.post(f"/api/sessions/{sid}/send", json={"content": "нарисуй кота"})
        _wait_done(client, r.json()["job_id"])
    assert len(drawn) == 1 and len(llm.calls) == 2   # ни облегчённого повтора, ни второй картинки
    bot = [m for m in client.get(f"/api/sessions/{sid}/messages").json() if m["role"] == "assistant"][-1]
    assert bot["attachments"][0]["type"] == "image" and "комментарий модели не дошёл" in bot["content"]


class SilentAfter(FakeLLM):
    async def __call__(self, **kw):
        if self.calls:
            self.calls.append(kw)

            async def gen():
                yield _chunk("")
            return gen()
        return await super().__call__(**kw)


def test_silence_after_image_still_saves_it(client):
    sid = _chat(client, "Молчун")
    llm = SilentAfter({"prompt": "dog"})

    async def fake_img(**kw):
        return SimpleNamespace(data=[{"b64_json": _png()}])

    with patch("backend.llm_gateway.litellm.acompletion", new=llm), \
            patch("backend.llm_gateway.litellm.aimage_generation", new=fake_img):
        r = client.post(f"/api/sessions/{sid}/send", json={"content": "нарисуй собаку"})
        _wait_done(client, r.json()["job_id"])
    bot = [m for m in client.get(f"/api/sessions/{sid}/messages").json() if m["role"] == "assistant"][-1]
    assert bot["content"] == "🎨" and bot["attachments"][0]["type"] == "image"


@pytest.mark.asyncio
async def test_new_attempt_reuses_paid_image():
    tc = chat_tools.ToolContext(session_id=1, connection={})
    calls = []

    async def fake_tool(prompt, refs, aspect, size, model, conn):
        calls.append(prompt)
        return "data:image/png;base64," + _png()
    with patch("backend.llm_gateway.generate_image_tool", new=fake_tool):
        call = {"id": "c", "name": "chat_generate_or_edit_image", "arguments": '{"prompt": "x"}'}
        await tc.run([call])
        tc.new_attempt()
        assert tc.images == [] and not tc.ran
        await tc.run([call])
    assert len(calls) == 1 and len(tc.images) == 1


def test_image_route_uses_model_name_as_is():
    """Имя модели уходит в прокси ровно таким: префикс — свой аккаунт, без префикса — основной."""
    from backend import llm_gateway

    conn = {"use_proxy": True, "base_url": "http://p:4000", "accounts": [{"name": "Основной", "prefix": ""},
            {"name": "Работа", "prefix": "work/"}], "active_account": 1}
    assert llm_gateway._route_kwargs(llm_gateway.explicit_route(conn, "x"), "gemini-image")["model"] == \
        "litellm_proxy/gemini-image"
    assert llm_gateway._route_kwargs(llm_gateway.explicit_route(conn, "x"), "work/gemini-image")["model"] == \
        "litellm_proxy/work/gemini-image"
