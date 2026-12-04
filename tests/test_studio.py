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

    async def fake_put(path, obj, mime, name="", progress_key=""):
        puts.append(obj)
        return "gs://main/" + obj

    async def no_delete(uri, delay=3600):
        return None
    monkeypatch.setattr(media_vault, "put_file", fake_put)
    monkeypatch.setattr(media_vault, "delete_later", no_delete)
    monkeypatch.setattr(media_vault, "start_gcs_upload", lambda mid: None)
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
    assert res["segment"].startswith("gs://main/te-vault/seg/qc-") and r["media_id"] in tc.media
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
    assert r["media_id"] in tc.media and res["segment"].startswith("gs://main/te-vault/")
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
