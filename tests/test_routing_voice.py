"""2.41.0: маршрутизация задач по моделям/аккаунтам без .env и ElevenLabs по модели + мастеринг."""
import json
import shutil
import subprocess

import httpx
import pytest

from backend import llm_gateway, speech, voice
from tests.test_attachment_blobs import _wait_done

CONN = {"use_proxy": True, "base_url": "http://p:4000", "default_model": "gemini-pro", "summary_model": "gemini-flash",
        "accounts": [{"name": "Основной", "prefix": ""}, {"name": "Сестра", "prefix": "sis/"}], "active_account": 1}


# ================================ маршрутизация ================================

def test_route_role_semantics():
    # пусто у «быстрой» роли — summary_model на активном аккаунте (как у памяти)
    conn, model = llm_gateway.route_role(CONN, "voice_director_model", fast_default=True)
    assert model == "gemini-flash" and llm_gateway._route_kwargs(conn, model)["model"] == "litellm_proxy/sis/gemini-flash"
    # явная модель без префикса — основной аккаунт
    conn, model = llm_gateway.route_role({**CONN, "routing": {"draft_model": "gemini-z"}}, "draft_model")
    assert llm_gateway._route_kwargs(conn, model)["model"] == "litellm_proxy/gemini-z"
    # @chat — модель чата на АКТИВНОМ аккаунте
    conn, model = llm_gateway.route_role({**CONN, "routing": {"draft_model": "@chat"}}, "draft_model", "gemini-x",
                                         fast_default=True)
    assert model == "gemini-x" and llm_gateway._route_kwargs(conn, model)["model"] == "litellm_proxy/sis/gemini-x"
    # явная модель с префиксом — тот аккаунт
    conn, model = llm_gateway.route_role({**CONN, "routing": {"draft_model": "sis/gemini-y"}}, "draft_model")
    assert llm_gateway._route_kwargs(conn, model)["model"] == "litellm_proxy/sis/gemini-y"
    assert llm_gateway.role_value({}, "veo_model") == "veo-3.1-fast-generate-001"


def test_routing_saved_hot_and_cleaned(client):
    saved = client.get("/api/settings/connection").json()
    try:
        r = client.put("/api/settings/connection", json={**saved, "routing": {
            "veo_model": " sis/veo-3.1-generate-001 ", "image_model": "sis/gemini-3-pro-image", "bogus": "x"},
            "pdf_chrome": "/opt/chrome"}).json()
        assert r["routing"] == {"veo_model": "sis/veo-3.1-generate-001", "image_model": "sis/gemini-3-pro-image"}
        assert r["pdf_chrome"] == "/opt/chrome"
        r2 = client.put("/api/settings/connection", json={**saved, "routing": {"veo_model": "@chat",
                                                                               "draft_model": "@chat"}}).json()
        assert r2["routing"] == {"draft_model": "@chat"}   # «модель чата» для Veo не бывает
        client.put("/api/settings/connection", json={**saved, "routing": {
            "veo_model": "sis/veo-3.1-generate-001", "image_model": "sis/gemini-3-pro-image"}})
        # поле не прислали — маршрутизация не стирается
        again = client.put("/api/settings/connection", json={**{k: v for k, v in saved.items() if k != "routing"}}).json()
        assert again["routing"]["veo_model"] == "sis/veo-3.1-generate-001"
    finally:
        client.put("/api/settings/connection", json={**saved, "routing": {}, "pdf_chrome": ""})


def test_veo_model_follows_routing_account():
    from types import SimpleNamespace

    from backend import studio

    tc = SimpleNamespace(connection={**CONN, "routing": {"veo_model": "sis/veo-3.1-fast-generate-001"}})
    assert studio._veo_model(tc, None) == "sis/veo-3.1-fast-generate-001"
    assert studio._veo_model(tc, "veo-3.1-generate-001") == "sis/veo-3.1-generate-001"   # вариант — на том же аккаунте
    assert studio._veo_model(tc, "other/veo-x") == "sis/veo-3.1-fast-generate-001"
    assert studio._veo_model(SimpleNamespace(connection=CONN), None) == "veo-3.1-fast-generate-001"


@pytest.mark.asyncio
async def test_lyria_uses_account_login(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from backend import gcp_billing, studio

    adc = tmp_path / "adc.json"
    adc.write_text("{}")
    seen = {}

    async def fake_token(path=""):
        seen["path"] = path
        return "tok", {"quota_project": "proj-sis"}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            seen["url"] = url
            return SimpleNamespace(status_code=500, text="stop")
    monkeypatch.setattr(gcp_billing, "account_adc", lambda prefix: str(adc))
    monkeypatch.setattr(gcp_billing, "access_token", fake_token)
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    tc = SimpleNamespace(connection={**CONN, "routing": {"music_model": "sis/lyria-003"}}, music_count=0)
    res = await studio.run(tc, "studio_generate_music", {"prompt": "x"})
    assert res["result"]["ok"] is False and seen["path"] == str(adc)
    assert "/projects/proj-sis/" in seen["url"] and seen["url"].endswith("/models/lyria-003:predict")


def test_studio_brain_overrides_turn_model(client, monkeypatch):
    from backend import generation

    seen = {}
    real = generation.generation_manager.start

    async def spy(job_id, session_id, messages, params, on_complete=None, connection=None, kind=""):
        seen.update(model=params.model, conn=connection)
        return await real(job_id, session_id, messages, params, on_complete=on_complete, connection=connection,
                          kind=kind)
    monkeypatch.setattr(generation.generation_manager, "start", spy)
    saved = client.get("/api/settings/connection").json()
    ch = client.post("/api/characters", json={"name": "Режиссёр"}).json()
    sid = client.post(f"/api/sessions?character_id={ch['id']}").json()["session_id"]
    try:
        client.put("/api/settings/connection", json={**saved, "routing": {"studio_model": "sis/gemini-brain"},
                                                      "accounts": CONN["accounts"], "active_account": 0})
        r = client.post(f"/api/sessions/{sid}/send", json={"content": "снимем ролик", "params": {"studio": True}})
        assert seen["model"] == "sis/gemini-brain"
        assert llm_gateway._route_kwargs(seen["conn"], seen["model"])["model"].endswith("sis/gemini-brain")
        _wait_done(client, r.json()["job_id"])
        client.post(f"/api/sessions/{sid}/send", json={"content": "просто чат", "params": {"studio": False}})
        assert seen["model"] in (None, "")   # без Студии — обычная модель чата
    finally:
        client.put("/api/settings/connection", json={**saved, "routing": {}})


def test_pdf_chrome_from_settings(tmp_path):
    from backend import canvas_docs

    fake = tmp_path / "chrome"
    fake.write_text("#!/bin/sh\n")
    assert canvas_docs.find_chrome(str(fake)) == str(fake)


# ================================ ElevenLabs по модели ================================

def test_request_body_matches_model():
    cv = speech.char_voice({"voice_settings": {"clone_strength": 0.4, "style": 0.6}, "apply_text_normalization": "on"})
    v4 = speech.request_body("eleven_v4", cv, "т")
    assert v4["voice_settings"] == {"stability": 0.5, "similarity_boost": 0.75, "clone_strength": 0.4}
    assert v4["language_code"] == "ru" and v4["apply_text_normalization"] == "on"
    cv0 = speech.char_voice({})
    assert "clone_strength" not in speech.request_body("eleven_v4_turbo", cv0, "т")["voice_settings"]
    v3 = speech.request_body("eleven_v3", cv, "т")["voice_settings"]
    assert set(v3) == {"stability", "similarity_boost"}            # ни style, ни clone_strength
    v2 = speech.request_body("eleven_multilingual_v2", cv, "т")
    assert set(v2["voice_settings"]) == {"stability", "similarity_boost", "style", "use_speaker_boost"}
    assert "language_code" not in v2                               # multilingual_v2 его не принимает
    assert speech.request_body("eleven_flash_v2_5", cv, "т")["language_code"] == "ru"
    assert "language_code" not in speech.request_body("eleven_v4", speech.char_voice({"language_code": "auto"}), "т")
    assert voice.valid_model("eleven_v4_preview") and not voice.valid_model("../x")
    assert voice.char_limit("eleven_v4") == 10000 and voice.char_limit("eleven_v3") < 5000


@pytest.mark.asyncio
async def test_synth_single_call_under_limit_and_paragraph_split_with_context(monkeypatch):
    bodies = []

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            bodies.append(json)
            return type("R", (), {"status_code": 200, "content": b"ID3", "text": ""})()

    async def no_master(b):
        return b
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(voice, "master", no_master)
    cv = speech.char_voice({})
    text9k = ("Абзац о драконах. " * 50 + "\n\n") * 9          # ~8.1 тыс. символов
    await speech.synth("k", "VoiceAAA1111", text9k.strip(), "eleven_v4", cv)
    assert len(bodies) == 1 and "previous_text" not in bodies[0]
    bodies.clear()
    long = ("Абзац о драконах. " * 50 + "\n\n") * 14         # ~12.6 тыс. символов — два запроса по абзацам
    await speech.synth("k", "VoiceAAA1111", long.strip(), "eleven_v4", cv)
    assert len(bodies) == 2 and all(len(b["text"]) <= 10000 for b in bodies)
    assert bodies[0]["text"].rstrip().endswith("драконах.") and bodies[1]["text"].startswith("Абзац")   # стык — на абзаце
    assert "\n\n" not in bodies[0]["text"][-3:]
    assert bodies[0]["next_text"] == bodies[1]["text"][:1000] and bodies[1]["previous_text"] == bodies[0]["text"][-1000:]


def test_actions_kept_or_dropped_and_normalization():
    raw = "*улыбается и отводит взгляд* Ну ладно. *машет рукой*"
    assert speech.clean_text(speech.apply_actions(raw, True)) == "улыбается и отводит взгляд Ну ладно. машет рукой"
    assert speech.apply_actions(raw, False) == "Ну ладно."
    n = speech.normalize_for_tts("Скорость 90 км/ч, он/она отдал $1,500 и 3 млн $ за 2024/2025, "
                                 "3/5 мест, см. https://www.example.com/x/y, id a1b2c3d4e5f6g7h8i9j0k1l2")
    assert "90 км в час" in n and "он или она" in n and "1500 долларов и 3 миллиона долларов" in n
    assert "2024–2025" in n and "3 из 5" in n and "example.com" in n and "https" not in n
    assert "идентификатор k1l2" in n
    assert speech.normalize_for_tts("cost $5 and/or more", "en") == "cost $5 and/or more"


@pytest.mark.asyncio
async def test_director_cannot_drop_actions(monkeypatch):
    async def summarizer(messages, params=None, connection=None, kind="service"):
        return "[warmly] Ну ладно."      # выкинул действие — так нельзя
    monkeypatch.setattr(llm_gateway, "complete", summarizer)
    cv = speech.char_voice({})
    out = await speech.direct("*улыбается и отводит взгляд* Ну ладно.", None, cv, CONN, "eleven_v4")
    assert "улыбается и отводит взгляд" in out

    async def good(messages, params=None, connection=None, kind="service"):
        return "[soft, quiet tone] улыбается и отводит взгляд [warmly] Ну ладно."
    monkeypatch.setattr(llm_gateway, "complete", good)
    out = await speech.direct("*улыбается и отводит взгляд* Ну ладно.", None, cv, CONN, "eleven_v4")
    assert out.startswith("[soft, quiet tone]") and "Ну ладно." in out


@pytest.mark.asyncio
async def test_master_chain_levels_quiet_and_loud(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("нужен ffmpeg")
    src = tmp_path / "q.mp3"
    # тихо, потом громко — как скачущая громкость ElevenLabs
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=300:duration=3",
                    "-f", "lavfi", "-i", "sine=frequency=300:duration=3", "-filter_complex",
                    "[0]volume=0.1[a];[1]volume=0.8[b];[a][b]concat=n=2:v=0:a=1", str(src)], check=True)
    out = await voice.master(src.read_bytes())
    p = tmp_path / "m.mp3"
    p.write_bytes(out)

    def stat(path, ss):
        e = subprocess.run(["ffmpeg", "-hide_banner", "-ss", str(ss), "-t", "2", "-i", str(path), "-af",
                            "volumedetect", "-f", "null", "-"], capture_output=True, text=True).stderr
        return float(e.split("mean_volume:")[1].split("dB")[0]), float(e.split("max_volume:")[1].split("dB")[0])
    q_in, l_in = stat(src, 0.5)[0], stat(src, 3.5)[0]
    q_out, l_out = stat(p, 0.5)[0], stat(p, 3.5)[0]
    assert (l_in - q_in) > 15 and abs(l_out - q_out) < 5        # перепад ~18 dB сглажен до нескольких dB
    assert q_out > q_in + 15                                    # тихий кусок заметно громче
    assert max(stat(p, 0.5)[1], stat(p, 3.5)[1]) <= -0.5        # без клиппинга
    assert await voice.master(b"not audio") == b"not audio"


def test_library_labels_do_not_overwrite_acting_prompt():
    cv = speech.char_voice({"voice_description": "хрипловатый, ленивая усмешка",
                            "library_labels": "gender: female, descriptive: pleasant"})
    assert cv["voice_description"] == "хрипловатый, ленивая усмешка" and cv["library_labels"].startswith("gender")


# ================================ исправления по ревью ================================

def test_public_link_needs_secret_and_vault_prefix(client, monkeypatch):
    import hashlib
    import hmac
    import time

    from backend import media_vault

    e = int(time.time()) + 600
    forged = hmac.new(b"", f"te-vault/x.mp4|{e}".encode(), hashlib.sha256).hexdigest()[:40]
    monkeypatch.setattr(media_vault, "_cfg", {"_saved": True, "bucket": "b", "link_secret": ""})
    assert media_vault.link_sig("te-vault/x.mp4", e) == ""
    assert client.get(f"/api/media/pub/te-vault/x.mp4?e={e}&s={forged}").status_code == 403
    monkeypatch.setattr(media_vault, "_cfg", {"_saved": True, "bucket": "b", "link_secret": "k" * 64})
    good = media_vault.link_sig("other/secret.txt", e)
    assert client.get(f"/api/media/pub/other/secret.txt?e={e}&s={good}").status_code == 403   # только te-vault/
    assert client.get(f"/api/media/pub/te-vault/x.mp4?e={e}&s=%D0%B6").status_code == 403    # не hex — 403, не 500
    assert media_vault.https_for("gs://b/other/secret.txt") == ""


@pytest.mark.asyncio
async def test_link_secret_created_on_first_load():
    from backend import media_vault
    from backend.database import init_db

    await init_db()
    c = await media_vault.load_settings()
    assert len(c["link_secret"]) >= 32
    again = await media_vault.load_settings()
    assert again["link_secret"] == c["link_secret"]   # хранится, а не новый при каждом старте


def test_image_model_keeps_routing_account():
    from backend import chat_tools

    conn = {**CONN, "routing": {"image_model": "sis/gemini-3-pro-image"}}
    assert chat_tools.pick_model("gemini-2.5-flash-image", conn) == "sis/gemini-2.5-flash-image"
    assert chat_tools.pick_model("other/x-image", conn) == "other/x-image"
    assert chat_tools.pick_model("", conn) == "sis/gemini-3-pro-image"


def test_review_fixes_voice_text():
    n = speech.normalize_for_tts
    assert n("Стоит $1,5 млн.") == "Стоит 1,5 миллиона долларов."
    assert n("Получил 1,5$ сдачи") == "Получил 1,5 доллара сдачи"
    assert n("Отдал $1,500 и $2 500 000") == "Отдал 1500 долларов и 2500000 долларов"
    assert n("Встреча 12/05/2024 в 3/5 зала") == "Встреча 12/05/2024 в 3 из 5 зала"
    assert speech.apply_actions("Я *правда* не знаю. *пожимает плечами*", False) == "Я *правда* не знаю."
    assert speech.apply_actions("*смотрит* Ну да.", False) == "Ну да."
    cv = speech.char_voice({})
    assert "language_code" not in speech.request_body("eleven_turbo_v2", cv, "т")
    assert "language_code" not in speech.request_body("eleven_monolingual_v1", cv, "т")
    assert speech.request_body("eleven_flash_v2_5", cv, "т")["language_code"] == "ru"
    on = speech.char_voice({"apply_text_normalization": "on"})
    assert "apply_text_normalization" not in speech.request_body("eleven_flash_v2_5", on, "т")
    assert speech.request_body("eleven_v4", on, "т")["apply_text_normalization"] == "on"


@pytest.mark.asyncio
async def test_v3_long_text_without_stitching_and_retry_on_400(monkeypatch):
    bodies = []
    reject = {"on": False}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            bodies.append(dict(json))
            if reject["on"] and ("previous_text" in json or "next_text" in json):
                return type("R", (), {"status_code": 400, "content": b"", "text": "next_text is not supported"})()
            return type("R", (), {"status_code": 200, "content": b"ID3", "text": ""})()

    async def no_master(b):
        return b
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(voice, "master", no_master)
    long = ("Абзац о драконах. " * 50 + "\n\n") * 8
    await speech.synth("k", "VoiceAAA1111", long.strip(), "eleven_v3", speech.char_voice({}))
    assert len(bodies) >= 2 and not any("previous_text" in b or "next_text" in b for b in bodies)
    bodies.clear()
    reject["on"] = True
    await speech.synth("k", "VoiceAAA1111", (("Абзац. " * 300 + "\n\n") * 6).strip(), "eleven_custom_x",
                       speech.char_voice({}))
    assert any("next_text" in b for b in bodies) and "next_text" not in bodies[1]   # повтор без склейки
