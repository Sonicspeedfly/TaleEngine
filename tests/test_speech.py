"""Голос персонажа (2.39.0): озвучка реплик ElevenLabs с режиссурой и кэшем."""
import os

import httpx
import pytest

from backend import llm_gateway, media_vault, speech


class _Resp:
    def __init__(self, code=200, content=b"ID3mp3-frames", js=None):
        self.status_code, self.content, self._js, self.text = code, content, js, "err"

    def json(self):
        return self._js


@pytest.fixture
def eleven(monkeypatch, tmp_path):
    """Подменённый ElevenLabs и режиссёр: считаем вызовы, запоминаем запросы."""
    from backend.config import settings

    monkeypatch.setattr(settings, "MEDIA_DIR", str(tmp_path / "media"))
    calls = {"tts": [], "llm": []}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            calls["tts"].append({"url": url, "body": json, "key": (headers or {}).get("xi-api-key")})
            return _Resp()

        async def get(self, url, headers=None):
            return _Resp(js={"voices": [{"voice_id": "VoiceAAA1111", "name": "Джеми", "labels": {"age": "young"},
                                         "preview_url": "https://example/p.mp3"}]})

    async def fake_complete(messages, params=None, connection=None, kind="service"):
        calls["llm"].append({"model": params.model, "conn": connection, "messages": messages, "kind": kind})
        return "[sighs] " + messages[-1]["content"]

    async def no_probe(path):
        return 2500
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(llm_gateway, "complete", fake_complete)
    monkeypatch.setattr(media_vault, "probe_duration_ms", no_probe)
    return calls


def _setup(client, voice_id="VoiceAAA1111", directing=True):
    """Ключ — в «Подключении», голос — в карточке персонажа, реплика ассистента — в чате."""
    client.put("/api/admin/studio/voice", json={"keys": [{"name": "A", "key": "sk_test_key"}], "model": "eleven_v4"})
    conn = client.get("/api/settings/connection").json()
    conn.update(summary_model="gemini-flash", default_model="gemini-pro",
                accounts=[{"name": "Основной", "prefix": ""}, {"name": "Сестра", "prefix": "acc2/"}],
                active_account=1)
    client.put("/api/settings/connection", json=conn)
    ch = client.post("/api/characters", json={"name": "Джеми", "personality": "язвительная",
                                             "first_message": "*усмехается* Опять ты? Ну, садись."}).json()
    client.patch(f"/api/characters/{ch['id']}", json={"voice": {
        "voice_id": voice_id, "voice_name": "Джеми", "voice_description": "хрипловатая, ленивая усмешка",
        "voice_settings": {"stability": 0.4, "similarity_boost": 0.9, "style": 0.5},
        "directing_enabled": directing}})
    sid = client.post(f"/api/sessions?character_id={ch['id']}").json()["session_id"]
    msgs = client.get(f"/api/sessions/{sid}/messages").json()
    mid = next(m["id"] for m in msgs if m["role"] == "assistant")
    return ch, sid, mid


def _cleanup(client):
    client.put("/api/admin/studio/voice", json={"keys": []})
    conn = client.get("/api/settings/connection").json()
    conn.update(accounts=[{"name": "Основной", "prefix": ""}], active_account=0)
    client.put("/api/settings/connection", json=conn)


def test_voice_message_end_to_end_and_cache(client, eleven):
    ch, sid, mid = _setup(client)
    try:
        assert client.get("/api/characters").json()[-1]["voice"]["voice_settings"]["stability"] == 0.4
        r = client.post("/api/voice/speak-message", json={"message_id": str(mid)})
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["cached"] is False and out["duration_sec"] == 2.5
        # Режиссура: теги расставлены, Markdown-звёздочки ушли, слова на месте.
        assert out["directed_script"].startswith("[sighs]") and "Опять ты? Ну, садись." in out["directed_script"]
        assert "*" not in out["directed_script"]
        tts = eleven["tts"][0]
        assert tts["url"].endswith("/text-to-speech/VoiceAAA1111/stream?output_format=mp3_44100_128")
        assert tts["key"] == "sk_test_key" and tts["body"]["model_id"] == "eleven_v4"
        # Eleven v4: только стабильность и сходство.
        assert tts["body"]["voice_settings"] == {"stability": 0.4, "similarity_boost": 0.9}
        # Режиссёр по умолчанию — быстрая модель на активном аккаунте (как память).
        llm = eleven["llm"][0]
        assert llm["model"] == "gemini-flash" and llm_gateway.account_prefix(llm["conn"]) == "acc2/"   # 2.41.0: как у памяти — активный аккаунт
        assert "хрипловатая" in llm["messages"][0]["content"]
        # Файл — в media/speech и отдаётся по ссылке.
        audio = client.get(out["audio_url"])
        assert audio.status_code == 200 and audio.content == b"ID3mp3-frames"
        # Кэш: повтор — мгновенно, ни ElevenLabs, ни LLM.
        again = client.post("/api/voice/speak-message", json={"message_id": mid}).json()
        assert again["cached"] is True and again["media_id"] == out["media_id"]
        assert len(eleven["tts"]) == 1 and len(eleven["llm"]) == 1
        # В списке сообщений озвучка уже есть — плеер без запроса.
        m = next(x for x in client.get(f"/api/sessions/{sid}/messages").json() if x["id"] == mid)
        assert m["tts"]["media_id"] == out["media_id"]
        # Переозвучить принудительно — новый файл, старый удалён.
        forced = client.post("/api/voice/speak-message", json={"message_id": mid, "force_regenerate": True}).json()
        assert forced["cached"] is False and forced["media_id"] != out["media_id"] and len(eleven["tts"]) == 2
        assert client.get(out["audio_url"]).status_code == 404
        # Свой текст (поправленные теги) — как есть, без режиссуры.
        own = client.post("/api/voice/speak-message",
                          json={"message_id": mid, "custom_text": "[whispers] Опять ты…"}).json()
        assert own["directed_script"] == "[whispers] Опять ты…" and len(eleven["llm"]) == 2
    finally:
        _cleanup(client)


def test_changing_character_voice_applies_without_connection_tab(client, eleven):
    ch, sid, mid = _setup(client)
    try:
        client.post("/api/voice/speak-message", json={"message_id": mid})
        before = client.get("/api/settings/connection").json()
        client.patch(f"/api/characters/{ch['id']}", json={"voice": {"voice_id": "VoiceBBB2222", "voice_name": "Новый"}})
        r = client.post("/api/voice/speak-message", json={"message_id": mid}).json()
        assert r["cached"] is False and eleven["tts"][-1]["url"].split("/text-to-speech/")[1].startswith("VoiceBBB2222")
        assert r["voice_name"] == "Новый"
        assert client.get("/api/settings/connection").json() == before
    finally:
        _cleanup(client)


def test_errors_are_human(client, eleven):
    ch, sid, mid = _setup(client, voice_id="")
    try:
        r = client.post("/api/voice/speak-message", json={"message_id": mid})
        assert r.status_code == 400 and "Голос персонажа" in r.json()["detail"]
        client.patch(f"/api/characters/{ch['id']}", json={"voice": {"voice_id": "VoiceAAA1111"}})
        client.put("/api/admin/studio/voice", json={"keys": []})
        r = client.post("/api/voice/speak-message", json={"message_id": mid})
        assert r.status_code == 400 and "Подключение" in r.json()["detail"]
        user_msg = client.post("/api/voice/speak-message", json={"message_id": "abc"})
        assert user_msg.status_code == 422
    finally:
        _cleanup(client)


def test_voices_list_and_sample(client, eleven):
    ch, sid, mid = _setup(client, directing=False)
    try:
        vs = client.get("/api/voice/voices?force=true").json()
        assert vs["voices"][0]["preview_url"] and "sk_" not in str(vs)
        r = client.post("/api/voice/test", json={"character_id": ch["id"],
                                                 "voice": {"voice_id": "VoiceCCC3333", "directing_enabled": False}})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["audio"].startswith("data:audio/mpeg;base64,") and "[" not in body["script"]
        assert "/text-to-speech/VoiceCCC3333" in eleven["tts"][-1]["url"]   # голос из формы, ещё не сохранённый
    finally:
        _cleanup(client)


@pytest.mark.asyncio
async def test_sweep_removes_orphan_speech(tmp_path, monkeypatch):
    from datetime import datetime, timedelta

    from backend import models
    from backend.config import settings
    from backend.database import AsyncSessionLocal, init_db

    await init_db()
    monkeypatch.setattr(settings, "MEDIA_DIR", str(tmp_path / "m"))
    path = tmp_path / "s.mp3"
    path.write_bytes(b"x")
    old = datetime.utcnow() - timedelta(hours=3)
    async with AsyncSessionLocal() as db:
        db.add(models.MediaItem(id="speechorphan0001", session_id=1, owner_id=0, kind="speech", mime="audio/mpeg",
                                name="s.mp3", size=1, received=1, path=str(path), status="stored",
                                gcs_status="local", created_at=old))
        await db.commit()
    await media_vault.sweep()
    async with AsyncSessionLocal() as db:
        assert await db.get(models.MediaItem, "speechorphan0001") is None
    assert not os.path.exists(path)


def test_settings_per_model_and_text_cleanup():
    s = speech.char_voice({"voice_settings": {"stability": 0.7, "similarity_boost": "x", "style": 2}})["voice_settings"]
    assert s == {"stability": 0.7, "similarity_boost": 0.75, "style": 1.0, "use_speaker_boost": True,
                 "clone_strength": 0.0}
    assert speech.api_settings("eleven_v3", s)["stability"] == 0.5          # v3 — ступени 0 / 0.5 / 1
    assert set(speech.api_settings("eleven_multilingual_v2", s)) == {"stability", "similarity_boost", "style",
                                                                      "use_speaker_boost"}
    assert speech.char_voice({"voice_id": "../../x"})["voice_id"] == ""
    t = speech.clean_text("# Глава\n*улыбается* **Привет**, [сайт](https://x.y)! ```py\ncode\n``` <horae>t</horae>")
    assert t == "Глава\nулыбается Привет, сайт!"
    parts = speech.chunks("Фраза. " * 2000, 4000)
    assert len(parts) > 1 and all(len(p) <= 4000 for p in parts)


def test_director_sees_actions_truncation_falls_back_custom_follows_text(client, eleven, monkeypatch):
    ch, sid, mid = _setup(client)
    try:
        client.post("/api/voice/speak-message", json={"message_id": mid})
        # Режиссёр получает «*усмехается*» со звёздочками — понимает, что это действие.
        assert "*усмехается*" in eleven["llm"][0]["messages"][-1]["content"]

        # Ответ режиссёра оборван лимитом вывода — озвучиваем чистый текст, а не обрубок.
        async def cut(messages, params=None, connection=None, kind="service"):
            box = llm_gateway._FINISH_PROBE.get()
            if box is not None:
                box["finish_reason"] = "length"
            return "[sighs] Опять"
        monkeypatch.setattr(llm_gateway, "complete", cut)
        r = client.post("/api/voice/speak-message", json={"message_id": mid, "force_regenerate": True}).json()
        assert r["directed_script"] == "усмехается Опять ты? Ну, садись."

        # Своя озвучка — только для того текста реплики, под который её делали.
        client.post("/api/voice/speak-message", json={"message_id": mid, "custom_text": "[whispers] Тише."})
        m = next(x for x in client.get(f"/api/sessions/{sid}/messages").json() if x["id"] == mid)
        assert m["tts"]["directed_script"] == "[whispers] Тише."
        client.patch(f"/api/messages/{mid}", json={"content": "Совсем другой текст."})
        m = next(x for x in client.get(f"/api/sessions/{sid}/messages").json() if x["id"] == mid)
        assert m["content"] == "Совсем другой текст." and m["tts"] is None
    finally:
        _cleanup(client)


# ================================ длинные реплики (2.43.2) ================================

LONG = "\n\n".join(f"Абзац {i}. " + "Дождь шёл стеной, и город молчал. " * 26 for i in range(60))   # ~54 тыс. символов


def _spoken(calls) -> str:
    """Всё, что ушло в озвучку, — без тегов режиссёра и разбивки."""
    import re

    text = " ".join(c["body"]["text"] for c in calls)
    return re.sub(r"\s+", " ", re.sub(r"\[[a-z ]+\]", "", text)).strip()


def _wait(client, r, tries=200):
    """Как браузер: пока озвучка идёт фоном — спрашивать о ней."""
    import time

    for _ in range(tries):
        out = r.json()
        if not out.get("pending"):
            return out
        time.sleep(0.02)
        r = client.get(f"/api/voice/speak-message/{out['job_id']}")
        assert r.status_code == 200, r.text
    raise AssertionError("озвучка не закончилась")


def test_long_message_is_spoken_whole(client, eleven):
    """Раньше реплика длиннее 20 000 символов не озвучивалась вовсе."""
    ch, sid, mid = _setup(client)
    try:
        assert len(LONG) > 50_000
        client.patch(f"/api/messages/{mid}", json={"content": LONG})
        r = client.post("/api/voice/speak-message", json={"message_id": mid})
        assert r.status_code in (200, 202), r.text
        out = _wait(client, r)
        assert out["media_id"] and len(eleven["tts"]) >= 6
        assert all(len(c["body"]["text"]) <= 10_000 for c in eleven["tts"])
        assert _spoken(eleven["tts"]) == " ".join(LONG.split())      # ни слова не потеряно
        # Режиссёр видит абзацы, а не сплошной текст.
        assert "\n\n" in eleven["llm"][0]["messages"][-1]["content"]
        assert not os.path.exists(speech._parts_dir(mid))            # черновые части убраны
        assert client.post("/api/voice/speak-message", json={"message_id": mid}).json()["cached"] is True
    finally:
        _cleanup(client)


def test_long_speech_runs_in_background_with_progress(client, eleven, monkeypatch):
    """Прокси рвёт запрос на ~100-й секунде: длинная озвучка отвечает сразу, итог браузер спрашивает сам."""
    import asyncio

    ch, sid, mid = _setup(client, directing=False)
    gate = {"open": False}
    real = httpx.AsyncClient.post

    async def slow(self, url, json=None, headers=None):
        while len(eleven["tts"]) >= 2 and not gate["open"]:
            await asyncio.sleep(0.01)
        return await real(self, url, json=json, headers=headers)
    monkeypatch.setattr(httpx.AsyncClient, "post", slow)
    monkeypatch.setattr(speech, "START_WAIT", 0.3)
    try:
        client.patch(f"/api/messages/{mid}", json={"content": LONG})
        r = client.post("/api/voice/speak-message", json={"message_id": mid})
        assert r.status_code == 202
        st = r.json()
        assert st["pending"] and st["progress"]["stage"] == "voice" and st["progress"]["done"] == 2
        assert st["progress"]["total"] >= 6
        # Второе нажатие (страницу перезагрузили) ждёт ту же озвучку, а не платит заново.
        twin = client.post("/api/voice/speak-message", json={"message_id": mid})
        assert twin.status_code == 202
        gate["open"] = True
        out, again = _wait(client, r), _wait(client, twin)
        assert again["cached"] is True and again["media_id"] == out["media_id"]
        assert len(eleven["tts"]) == st["progress"]["total"]
        assert client.get("/api/voice/speak-message/нет-такой").status_code == 404
    finally:
        gate["open"] = True
        _cleanup(client)


def test_lost_start_answer_does_not_order_twice(client, eleven):
    """Прокси ответил 504 на запуск: браузер находит озвучку по своему номеру, повтор не платит заново."""
    ch, sid, mid = _setup(client, directing=False)
    try:
        body = {"message_id": mid, "job_id": "ab" * 16, "force_regenerate": True}
        first = client.post("/api/voice/speak-message", json=body).json()
        assert client.get(f"/api/voice/speak-message/{body['job_id']}").json()["media_id"] == first["media_id"]
        again = client.post("/api/voice/speak-message", json=body).json()
        assert again["media_id"] == first["media_id"] and len(eleven["tts"]) == 1
        # Номер занят озвучкой другого сообщения или это не номер — своя, новая задача.
        assert speech.get_job(body["job_id"])["message_id"] == mid
        client.post("/api/voice/speak-message", json={**body, "job_id": "../x"})
        assert len(eleven["tts"]) == 2 and speech.get_job("../x") is None
    finally:
        _cleanup(client)


def test_failure_midway_keeps_paid_parts(client, eleven, monkeypatch):
    ch, sid, mid = _setup(client)
    quota = {"left": 3}
    real = httpx.AsyncClient.post

    async def post(self, url, json=None, headers=None):
        if quota["left"] <= 0:
            r = _Resp(401)
            r.text = '{"detail":{"status":"quota_exceeded","message":"This request exceeds your quota"}}'
            return r
        quota["left"] -= 1
        return await real(self, url, json=json, headers=headers)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    try:
        client.patch(f"/api/messages/{mid}", json={"content": LONG})
        r = client.post("/api/voice/speak-message", json={"message_id": mid})
        assert r.status_code == 400
        assert "не хватает символов" in r.json()["detail"] and "Готово частей: 3 из" in r.json()["detail"]
        assert "exceeds your quota" in r.json()["detail"] and "{" not in r.json()["detail"]
        directed = len(eleven["llm"])
        quota["left"] = 100
        out = _wait(client, client.post("/api/voice/speak-message", json={"message_id": mid}))
        assert out["media_id"] and len(eleven["llm"]) == directed        # режиссура — та же, без новых запросов
        assert _spoken(eleven["tts"]) == " ".join(LONG.split())          # каждая часть заказана ровно один раз

        # Реплику изменили после сбоя — старые части не подмешиваются.
        eleven["tts"].clear()
        quota["left"] = 2
        client.post("/api/voice/speak-message", json={"message_id": mid, "force_regenerate": True})
        eleven["tts"].clear()
        quota["left"] = 100
        client.patch(f"/api/messages/{mid}", json={"content": LONG.replace("город", "лес")})
        _wait(client, client.post("/api/voice/speak-message", json={"message_id": mid}))
        assert _spoken(eleven["tts"]) == " ".join(LONG.replace("город", "лес").split())
    finally:
        _cleanup(client)


def test_temporary_failures_are_retried(client, eleven, monkeypatch):
    ch, sid, mid = _setup(client, directing=False)
    real, fails = httpx.AsyncClient.post, [429, 503, httpx.ConnectError("обрыв")]

    async def post(self, url, json=None, headers=None):
        if fails:
            f = fails.pop(0)
            if isinstance(f, Exception):
                raise f
            return _Resp(f)
        return await real(self, url, json=json, headers=headers)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(speech, "RETRY_DELAY", 0)
    try:
        assert client.post("/api/voice/speak-message", json={"message_id": mid}).status_code == 200
        assert not fails and len(eleven["tts"]) == 1
    finally:
        _cleanup(client)


@pytest.mark.asyncio
async def test_director_limits_parallel_requests(monkeypatch):
    import asyncio

    now = {"n": 0, "max": 0}

    async def one(text, *a):
        now["n"] += 1
        now["max"] = max(now["max"], now["n"])
        await asyncio.sleep(0.005)
        now["n"] -= 1
        return text
    monkeypatch.setattr(speech, "_direct_one", one)
    monkeypatch.setattr(speech, "director_route", lambda c: (c, "m"))
    seen = []
    out = await speech.direct(LONG, None, speech.char_voice({}), {}, "eleven_v4", on_progress=lambda *a: seen.append(a))
    assert out.split() == LONG.split()
    assert now["max"] == speech.DIRECT_PARALLEL and seen[-1] == ("direct", len(seen), len(seen))


def test_unfinished_parts_are_swept_after_a_day(tmp_path, monkeypatch):
    import time

    from backend.config import settings

    monkeypatch.setattr(settings, "MEDIA_DIR", str(tmp_path / "m"))
    speech._save_script(speech._parts_dir(7), "m", "текст")
    assert speech.sweep_parts() == 0 and speech._load_script(speech._parts_dir(7), "m") == "текст"
    assert speech.sweep_parts(time.time() + speech.PARTS_TTL + 60) == 1
    assert not os.path.exists(speech._parts_dir(7))
