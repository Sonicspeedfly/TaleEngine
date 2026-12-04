"""media_inspect_segment (2.35.0): модель пересматривает отрезок видео/аудио из Media Vault."""
import json
import os
import shutil
import subprocess
from unittest.mock import patch

import pytest

from backend import chat_tools, media_vault
from tests.test_chat_tools import FakeLLM, _chat
from tests.test_attachment_blobs import _wait_done

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="нужен ffmpeg")


def _video(tmp_path, seconds=12):
    out = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc=size=640x360:rate=25:duration={seconds}", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={seconds}", "-shortest", "-c:v", "libx264", "-c:a", "aac",
                    str(out)], check=True)
    return out.read_bytes()


def _dur(path):
    return float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                 "default=nw=1:nk=1", path], capture_output=True, text=True).stdout)


def test_parse_offset():
    assert media_vault.parse_offset("14:20") == 860
    assert media_vault.parse_offset("1:02:03.5") == 3723.5
    assert media_vault.parse_offset("45,5") == 45.5 and media_vault.parse_offset(7) == 7.0
    with pytest.raises(media_vault.VaultError):
        media_vault.parse_offset("вчера")


@pytest.mark.asyncio
async def test_cut_segment_real_ffmpeg(tmp_path, monkeypatch):
    from backend.config import settings

    monkeypatch.setattr(settings, "MEDIA_DIR", str(tmp_path / "m"))
    src = tmp_path / "v.mp4"
    src.write_bytes(_video(tmp_path))
    out, mime = await media_vault.cut_segment(str(src), "video", 2.0, 6.0)
    assert mime == "video/mp4" and 3.5 < _dur(out) < 4.6
    aout, amime = await media_vault.cut_segment(str(src), "audio", 1, 3)
    assert amime == "audio/mpeg" and 1.5 < _dur(aout) < 2.6


def test_model_inspects_segment_in_chat(client, tmp_path, monkeypatch):
    from backend.config import settings
    from tests.test_media_vault import _upload

    monkeypatch.setattr(settings, "MEDIA_DIR", str(tmp_path / "media"))
    sid = _chat(client, "Видеоразбор")
    mid = _upload(client, sid, raw=_video(tmp_path))
    put = []

    async def fake_put(path, mime, name, prefix, connection=None, progress_key=""):
        put.append((name, mime, round(_dur(path), 1)))
        return {"uri": "gs://main/" + name, "file_id": "f", "alias": prefix + "gemini"}

    monkeypatch.setattr(media_vault, "put_file", fake_put)
    llm = FakeLLM({})
    llm.args = None

    async def fake(**kw):
        llm.calls.append(kw)
        first = len(llm.calls) == 1
        from tests.test_chat_tools import _chunk

        async def gen():
            if first:
                a = json.dumps({"media_id": mid, "start_offset": "0:03", "end_offset": "0:07"})
                yield _chunk(tool={"index": 0, "id": "c1", "function": {"name": "media_inspect_segment",
                                                                        "arguments": a}})
            else:
                yield _chunk("На 0:03–0:07 — тестовая таблица и тон 440 Гц.")
        return gen()

    with patch("backend.llm_gateway.litellm.acompletion", new=fake):
        r = client.post(f"/api/sessions/{sid}/send", json={"content": "что было на 3-7 секундах?"})
        _wait_done(client, r.json()["job_id"])
    names = [t["function"]["name"] for t in llm.calls[0]["tools"]]
    assert "media_inspect_segment" in names
    # Фрагмент — копией через прокси (сначала — сам загруженный файл, затем фрагмент).
    seg = [p for p in put if p[0].startswith(f"{mid}-3-7")]
    assert seg and seg[0][1] == "video/mp4" and 3.5 < seg[0][2] < 4.6
    last = llm.calls[1]["messages"][-1]["content"]
    assert any((b.get("image_url") or {}).get("url", "").startswith(f"gs://main/{mid}-3-7") for b in last)
    assert "vault://" not in json.dumps(llm.calls[1]["messages"])
    bot = [m for m in client.get(f"/api/sessions/{sid}/messages").json() if m["role"] == "assistant"][-1]
    assert "0:03–0:07" in bot["content"]


@pytest.mark.asyncio
async def test_inspect_refuses_foreign_media():
    tc = chat_tools.ToolContext(session_id=1, connection={}, vault_ids={"a" * 16})
    res = await tc._inspect({"media_id": "b" * 16, "start_offset": 0, "end_offset": 5})
    assert res["result"]["ok"] is False and "нет файла" in res["result"]["error"]
    assert [t["function"]["name"] for t in tc.specs()] == ["chat_generate_or_edit_image", "media_inspect_segment"]
    tc.image_tool = False
    assert [t["function"]["name"] for t in tc.specs()] == ["media_inspect_segment"]
