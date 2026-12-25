"""Озвучка ElevenLabs (2.37.0): ключи в настройках, маскировка, голоса, tts_speak."""
import httpx
import pytest

from backend import media_vault, studio, voice
from tests.test_studio import tc  # noqa: F401 — фикстура чата со студией


class _Resp:
    def __init__(self, code, js=None, content=b""):
        self.status_code, self._js, self.content, self.text = code, js, content, "err"

    def json(self):
        return self._js


@pytest.mark.asyncio
async def test_keys_saved_masked_and_kept(tmp_path):
    from backend.database import AsyncSessionLocal, init_db

    await init_db()
    async with AsyncSessionLocal() as db:
        cfg = await voice.save(db, {"keys": [{"name": "Основной", "key": "sk_aaaa1111"},
                                             {"name": "Запас", "key": "sk_bbbb2222"}],
                                    "active": 1, "model": "eleven_v3",
                                    "voices": [{"name": "Джеми", "voice_id": "abcDEF123456", "description": "хрип"},
                                               {"name": "пусто", "voice_id": ""}]})
        pub = voice.public(cfg)
        assert [k["hint"] for k in pub["keys"]] == ["…1111", "…2222"]
        assert "sk_aaaa1111" not in str(pub) and len(pub["voices"]) == 1
        assert voice.active_key(cfg) == "sk_bbbb2222"
        # браузер ключей не знает: пустое поле + index — прежний ключ; удалённый — пропал
        cfg = await voice.save(db, {"keys": [{"name": "Запас", "key": "", "index": 1}], "active": 5})
        assert cfg["keys"] == [{"name": "Запас", "key": "sk_bbbb2222"}] and cfg["active"] == 0
        assert (await voice.load(db))["keys"][0]["key"] == "sk_bbbb2222"
        await voice.save(db, {"keys": []})


def test_api_masks_and_requires_admin(client):
    r = client.put("/api/admin/studio/voice", json={"keys": [{"name": "A", "key": "sk_secret9999"}]})
    assert r.status_code == 200 and "sk_secret" not in r.text and r.json()["keys"][0]["hint"] == "…9999"
    r = client.get("/api/admin/studio/voice")
    assert "sk_secret" not in r.text and r.json()["keys"][0]["name"] == "A"
    client.put("/api/admin/studio/voice", json={"keys": []})


@pytest.mark.asyncio
async def test_tts_speak_tool(tc, monkeypatch):  # noqa: F811
    seen = {}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            seen.update(url=url, body=json, headers=headers)
            return _Resp(200, content=b"ID3fake-mp3")

    async def no_probe(path):
        return 1500
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(media_vault, "probe_duration_ms", no_probe)
    names = {t["function"]["name"] for t in tc.specs()}
    assert "tts_speak" not in names  # нет ключа — нет инструмента
    res = await studio.run(tc, "tts_speak", {"text": "x", "voice": "Джеми"})
    assert res["result"]["ok"] is False and "Подключение" in res["result"]["error"]

    tc.voice = {"keys": [{"name": "A", "key": "sk_k1"}, {"name": "B", "key": "sk_k2"}], "active": 1,
                "model": "eleven_v3", "voices": [{"name": "Джеми", "voice_id": "abcDEF123456", "description": "хрип"}]}
    spec = next(t for t in tc.specs() if t["function"]["name"] == "tts_speak")
    assert "Джеми" in spec["function"]["description"] and "[whispers]" in spec["function"]["description"]
    res = await studio.run(tc, "tts_speak", {"text": "[sighs] Опять ты…", "voice": "джеми", "name": "Реплика 1"})
    r = res["result"]
    assert r["ok"], r
    assert seen["url"].endswith("/text-to-speech/abcDEF123456/stream?output_format=mp3_44100_128")
    assert seen["headers"]["xi-api-key"] == "sk_k2" and seen["body"]["text"].startswith("[sighs]")
    assert r["media_id"] in tc.media and res["mime"] == "audio/mpeg" and "sk_" not in str(res)

    # не-v3 модель: теги вырезаются; плохой voice_id не уходит в URL
    tc.voice["model"] = "eleven_multilingual_v2"
    await studio.run(tc, "tts_speak", {"text": "[whispers] Тише", "voice": "Джеми"})
    assert seen["body"]["text"] == "Тише"
    bad = await studio.run(tc, "tts_speak", {"text": "a", "voice": "../../v1/user"})
    assert bad["result"]["ok"] is False


@pytest.mark.asyncio
async def test_delete_first_key_keeps_right_secrets_and_active():
    """Браузер шлёт slot — место ключа на сервере; активный — по строке до выпадения пустых."""
    from backend.database import AsyncSessionLocal, init_db

    await init_db()
    async with AsyncSessionLocal() as db:
        await voice.save(db, {"keys": [{"name": "A", "key": "sk_A1111"}, {"name": "B", "key": "sk_B2222"},
                                       {"name": "C", "key": "sk_C3333"}], "active": 1})
        # удалили A: строки B (slot 1) и C (slot 2), активна B — теперь строка 0; плюс пустая строка
        cfg = await voice.save(db, {"keys": [{"name": "B", "key": "", "index": 1}, {"name": "", "key": ""},
                                             {"name": "C", "key": "", "index": 2}], "active": 0})
        assert cfg["keys"] == [{"name": "B", "key": "sk_B2222"}, {"name": "C", "key": "sk_C3333"}]
        assert voice.active_key(cfg) == "sk_B2222"
        cfg = await voice.save(db, {"keys": [{"name": "B", "key": "", "index": 0}, {"name": "", "key": ""},
                                             {"name": "C", "key": "", "index": 1}], "active": 2})
        assert voice.active_key(cfg) == "sk_C3333"
        await voice.save(db, {"keys": []})


@pytest.mark.asyncio
async def test_eleven_v4_default_and_tags(tc, monkeypatch):  # noqa: F811
    """Eleven v4 — по умолчанию; теги (и звуковые) уходят как есть, подсказка — про v4."""
    from backend.database import AsyncSessionLocal, init_db

    await init_db()
    async with AsyncSessionLocal() as db:
        cfg = await voice.save(db, {"keys": [{"name": "A", "key": "sk_v4"}], "model": "неизвестная"})
        assert cfg["model"] == "eleven_v4" and "eleven_v4_turbo" in voice.public(cfg)["models"]
        await voice.save(db, {"keys": []})
    seen = {}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            seen.update(body=json)
            return _Resp(200, content=b"ID3")

    async def no_probe(path):
        return 900
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(media_vault, "probe_duration_ms", no_probe)
    for model in ("eleven_v4", "eleven_v4_turbo"):
        tc.voice = {"keys": [{"name": "A", "key": "sk_v4"}], "active": 0, "model": model,
                    "voices": [{"name": "Сия", "voice_id": "s3TPKV1kjDlVtZbl4Ksh", "description": "британка"}]}
        desc = next(t for t in tc.specs() if t["function"]["name"] == "tts_speak")["function"]["description"]
        assert "Eleven v4" in desc and "[door slams]" in desc
        res = await studio.run(tc, "tts_speak", {"text": "[whispered in a British accent] Бетховен. [door slams]",
                                                 "voice": "Сия"})
        assert res["result"]["ok"] and seen["body"]["model_id"] == model
        assert seen["body"]["text"].startswith("[whispered in a British accent]") and "[door slams]" in seen["body"]["text"]
