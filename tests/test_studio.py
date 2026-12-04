"""Veo Studio (2.36.0): Veo, разметка речи, монтаж ffmpeg, список Vault, бюджет."""
import json
import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from backend import chat_tools, media_vault, studio

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нужен ffmpeg")


def _ff(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def _dur(path):
    return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                 "default=nw=1:nk=1", path], capture_output=True, text=True).stdout)


def _streams(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height", "-of", "json",
                          path], capture_output=True, text=True).stdout
    return json.loads(out)["streams"]


@pytest.fixture
async def tc(tmp_path, monkeypatch):
    from backend import models
    from backend.config import settings
    from backend.database import AsyncSessionLocal, init_db

    await init_db()
    monkeypatch.setattr(settings, "MEDIA_DIR", str(tmp_path / "media"))
    puts = []

    async def fake_put(path, mime, name, prefix, connection=None, progress_key=""):
        puts.append(name)
        return {"uri": "gs://main/" + name, "file_id": "f-" + name, "alias": prefix + "gemini"}
    monkeypatch.setattr(media_vault, "put_file", fake_put)
    async with AsyncSessionLocal() as db:
        ch = models.Character(name="Студия")
        db.add(ch)
        await db.flush()
        sess = models.ChatSession(character_id=ch.id, title="s", user_key="web")
        db.add(sess)
        await db.commit()
        sid = sess.id
    t = chat_tools.ToolContext(session_id=sid, connection={"use_proxy": True, "base_url": "http://proxy:4000"},
                               studio=True)
    t.puts = puts
    return t


async def _add(tc, tmp_path, name, ff_args, kind="video", mime="video/mp4"):
    src = str(tmp_path / name)
    _ff(*ff_args, src)
    out = await studio.save_output(tc, src, name, kind, mime, show=False, upload=False)
    return out["media_id"]


@pytest.mark.asyncio
async def test_timeline_and_assemble_real_ffmpeg(tc, tmp_path):
    v1 = await _add(tc, tmp_path, "a.mp4", ["-f", "lavfi", "-i", "testsrc=size=640x360:rate=25:duration=4"])
    v2 = await _add(tc, tmp_path, "b.mp4", ["-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=30:duration=4"])
    voice = await _add(tc, tmp_path, "voice.wav", [
        "-f", "lavfi", "-i", "sine=frequency=300:duration=1", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
        "-f", "lavfi", "-i", "sine=frequency=300:duration=1",
        "-filter_complex", "[1]atrim=0:1[s];[0][s][2]concat=n=3:v=0:a=1"], "audio", "audio/wav")
    music = await _add(tc, tmp_path, "music.wav", ["-f", "lavfi", "-i", "sine=frequency=600:duration=6"],
                       "audio", "audio/wav")
    res = await studio.run(tc, "media_analyze_audio_timeline", {"media_id": voice})
    sp = res["result"]["speech_ms"]
    assert len(sp) == 2 and abs(sp[0][1] - 1000) < 120 and abs(sp[1][0] - 2000) < 120
    res = await studio.run(tc, "ffmpeg_assemble_timeline", {
        "output_name": "Трейлер", "global_filter": "crt",
        "video_tracks": [{"media_id": v1, "in_sec": 0, "out_sec": 2.5}, {"media_id": v2, "in_sec": 1, "out_sec": 3}],
        "audio_tracks": [{"media_id": voice, "in_sec": 0, "out_sec": 3, "at_sec": 0.5, "role": "voice"},
                         {"media_id": music, "in_sec": 0, "out_sec": 6, "volume": 0.6, "role": "music"}],
        "target_duration_sec": 4.5})
    r = res["result"]
    assert r["ok"], r
    item_path = media_vault.final_path(r["media_id"], r["name"])
    assert 4.3 < _dur(item_path) < 4.8
    kinds = {s["codec_type"]: s for s in _streams(item_path)}
    assert kinds["video"]["width"] == 1920 and kinds["video"]["height"] == 1080 and "audio" in kinds
    # Копия для проверки — временный файл Vault (vault://), загруженный через прокси.
    assert res["segment"].startswith("vault://") and r["media_id"] in tc.media
    assert any(p.startswith("qc-" + r["media_id"]) for p in tc.puts)
    lst = (await studio.run(tc, "media_list_vault", {}))["result"]["items"]
    assert {i["name"] for i in lst} >= {"a.mp4", "voice.wav", "Трейлер.mp4"}


@pytest.mark.asyncio
async def test_veo_through_proxy_and_budget(tc, tmp_path, monkeypatch):
    import httpx

    clip = tmp_path / "veo.mp4"
    _ff("-f", "lavfi", "-i", "testsrc=size=1280x720:rate=24:duration=2", str(clip))
    seen = {}

    class Resp:
        def __init__(self, code, js=None, content=b""):
            self.status_code, self._js, self.content, self.text = code, js, content, ""

        def json(self):
            return self._js

    class Client:
        def __init__(self, *a, **k):
            self.n = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, data=None, files=None, headers=None):
            seen.update(url=url, data=data, files=files)
            return Resp(200, {"id": "vid1", "status": "queued"})

        async def get(self, url, headers=None):
            if url.endswith("/content"):
                return Resp(200, content=clip.read_bytes())
            self.n += 1
            return Resp(200, {"id": "vid1", "status": "completed" if self.n > 1 else "in_progress"})

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(studio, "VEO_POLL_S", 0)
    tc.images.append({"data": "data:image/png;base64,iVBORw0KGgo="})
    res = await studio.run(tc, "veo_generate_video", {"shot_name": "Пролёт", "prompt": "drone over sea",
                                                      "duration_sec": 8, "source_image_id": "g1",
                                                      "model": "acc2/veo-x"})
    r = res["result"]
    assert r["ok"], r
    assert seen["url"] == "http://proxy:4000/v1/videos"
    assert seen["data"]["model"] == studio.DEFAULT_VEO and seen["data"]["seconds"] == "8"
    assert seen["files"]["input_reference"][2] == "image/png"
    assert r["media_id"] in tc.media and res["segment"] == "vault://" + r["media_id"]
    tc.veo_budget = 12
    over = await studio.run(tc, "veo_generate_video", {"shot_name": "x", "prompt": "y", "duration_sec": 8})
    assert over["result"]["ok"] is False and "Бюджет" in over["result"]["error"]


@pytest.mark.asyncio
async def test_studio_tools_only_when_on(tc):
    assert "veo_generate_video" in {t["function"]["name"] for t in tc.specs()}
    tc.studio = False
    assert "veo_generate_video" not in {t["function"]["name"] for t in tc.specs()}
    res = await tc._exec({"name": "veo_generate_video", "arguments": '{"shot_name":"a","prompt":"b"}'})
    assert res["result"]["ok"] is False and "Studio" in res["result"]["error"]


@pytest.mark.asyncio
async def test_upload_failure_keeps_paid_file(tc, tmp_path, monkeypatch):
    """Сбой выгрузки в Google: оплаченный файл остаётся в Vault и в ответе, модель не переснимает."""
    from backend import models
    from backend.database import AsyncSessionLocal

    async def broken_put(*a, **k):
        raise media_vault.VaultError("Прокси не принял файл")
    monkeypatch.setattr(media_vault, "put_file", broken_put)
    src = tmp_path / "clip.mp4"
    _ff("-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=1", str(src))
    out = await studio.save_output(tc, str(src), "clip.mp4", "video", "video/mp4")
    # Ссылка vault:// остаётся: при запросе — новая попытка копии или сжатая выжимка.
    assert out["uri"] == "vault://" + out["media_id"] and "Не создавай заново" in out["warning"]
    assert out["media_id"] in tc.media
    async with AsyncSessionLocal() as db:
        row = await db.get(models.MediaItem, out["media_id"])
    assert row.status == "stored" and row.gcs_status == "failed" and os.path.exists(row.path)


@pytest.mark.asyncio
async def test_ffmpeg_killed_on_cancel(tmp_path):
    import asyncio

    out = tmp_path / "long.mp4"
    task = asyncio.ensure_future(studio._run(["ffmpeg", "-loglevel", "error", "-y", "-re", "-f", "lavfi", "-i",
                                              "testsrc=duration=60", str(out)]))
    await asyncio.sleep(1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    size = out.stat().st_size if out.exists() else 0
    await asyncio.sleep(1.0)
    assert (out.stat().st_size if out.exists() else 0) == size  # ffmpeg больше не пишет


def test_assembly_length_follows_picture_and_music_survives_voice(tmp_path):
    v, m, vo, o = (str(tmp_path / n) for n in ("v.mp4", "m.wav", "vo.wav", "o.mp4"))
    _ff("-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=6", v)
    _ff("-f", "lavfi", "-i", "sine=frequency=600:duration=30", m)
    _ff("-f", "lavfi", "-i", "sine=frequency=300:duration=3", "-ac", "2", vo)
    subprocess.run(studio.build_assembly([(v, 0, 6)], [(vo, 0, 3, 2, 1.0, "voice"), (m, 0, 30, 0, 0.6, "music")],
                                         o, None, False, 180), check=True, timeout=120)
    durs = {s["codec_type"]: s for s in _streams(o)}
    assert set(durs) == {"video", "audio"} and 5.8 < _dur(o) < 6.3
    tail = subprocess.run(["ffmpeg", "-hide_banner", "-ss", "5.2", "-i", o, "-t", "0.6", "-af", "volumedetect",
                           "-f", "null", "-"], capture_output=True, text=True).stderr
    mean = float(tail.split("mean_volume:")[1].split("dB")[0])
    assert mean > -60  # музыка играет и после последней реплики


@pytest.mark.asyncio
async def test_stopped_turn_still_saves_studio_output(monkeypatch):
    from backend import generation

    tc = chat_tools.ToolContext(session_id=1, connection={}, studio=True)
    tc.media.append("abc")
    saved = {}

    async def on_complete(sid, content, model=None):
        saved["content"] = content
        return 7
    job = SimpleNamespace(buffer="", discard=False, session_id=1, model_used=None, job_id="j", stage="",
                          save_error=None, message_id=None)
    tok = chat_tools.bind(tc)
    try:
        mgr = generation.generation_manager
        monkeypatch.setattr(mgr, "set_stage", lambda j, s: None, raising=False)
        await mgr._save(job, on_complete)
    finally:
        chat_tools.unbind(tok)
    assert saved.get("content") == "🎬"


def test_assembly_unknown_duration_does_not_pad_for_hours(tmp_path):
    v, o = str(tmp_path / "v.mp4"), str(tmp_path / "o.mp4")
    m = str(tmp_path / "m.wav")
    _ff("-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=3", v)
    _ff("-f", "lavfi", "-i", "sine=frequency=600:duration=2", m)
    # out_sec 3600 при неизвестной длине файла (duration_ms пуст) — ролик всё равно ~3 с
    subprocess.run(studio.build_assembly([(v, 0, 3600)], [(m, 0, 2, 0, 1.0, "music")], o, None, False, 180),
                   check=True, timeout=120)
    assert _dur(o) < 5  # не часы тишины (-shortest может пережать на долю секунды)
