"""
Media Vault: большое видео/аудио — кусками на диск, копии в хранилище КАЖДОГО
аккаунта через его LiteLLM-прокси (2.42.0), модели — ссылкой своего аккаунта
на своём ходу и тегом в следующих, никогда base64 целиком.
"""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend import media_refs, media_vault
from tests.test_attachment_blobs import _fake_acompletion, _wait_done

RAW = bytes(range(256)) * 100   # 25 600 байт «видео»
ACCOUNTS = [{"name": "Основной", "prefix": ""}, {"name": "Сестра", "prefix": "sis/"}]


def _chat(client, name="Видео"):
    cid = client.post("/api/characters", json={"name": name}).json()["id"]
    return client.post(f"/api/sessions?character_id={cid}").json()["session_id"]


@pytest.fixture
def vault(tmp_path, monkeypatch):
    """Загрузка копий подменена: только запоминаем, что и куда начали грузить."""
    from backend.config import settings

    monkeypatch.setattr(settings, "MEDIA_DIR", str(tmp_path / "media"))
    started = []

    def fake_start(mid, prefix, first=False):
        started.append((mid, prefix))
        return SimpleNamespace(done=lambda: True)
    monkeypatch.setattr(media_vault, "start_copy", fake_start)
    return started


def _upload(client, sid, raw=RAW, name="бой.mp4", mime="video/mp4", chunk=10_000):
    r = client.post("/api/media/upload/init", json={"session_id": sid, "name": name, "mime": mime, "size": len(raw)})
    assert r.status_code == 200, r.text
    mid = r.json()["media_id"]
    for off in range(0, len(raw), chunk):
        r = client.put(f"/api/media/upload/{mid}?offset={off}", content=raw[off:off + chunk])
        assert r.status_code == 200, r.text
    r = client.post(f"/api/media/upload/{mid}/complete")
    assert r.status_code == 200 and r.json()["status"] == "stored", r.text
    return mid


async def _set_copy(mid, prefix="", uri="gs://main-files/upload/x.mp4"):
    from backend import models
    from backend.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        item = await db.get(models.MediaItem, mid)
        item.gcs_uris = {**(item.gcs_uris or {}), prefix: {"uri": uri, "file_id": "f-" + prefix, "alias": prefix + "m",
                                                           "status": "ready"}}
        item.gcs_status, item.gcs_uri = "ready", uri
        await db.commit()


async def _until_copied(mid, timeout=15):
    """Копия грузится в цикле событий сервера (TestClient) — ждём по базе."""
    import asyncio

    from backend import models
    from backend.database import AsyncSessionLocal

    for _ in range(int(timeout * 10)):
        async with AsyncSessionLocal() as db:
            item = await db.get(models.MediaItem, mid)
            if item.gcs_status in ("ready", "failed"):
                return item
        await asyncio.sleep(0.1)
    return item


def _fake_proxy(calls, fail=False):
    """/v1/files прокси: у каждого аккаунта свой бакет, id — как у LiteLLM (litellm:<uri>;model,<alias>)."""
    async def create(route, file, timeout):
        name, fh, mime = file
        data = b"".join(iter(lambda: fh.read(4096), b""))
        calls.append({"alias": route.alias, "base": route.base_url, "bytes": len(data), "mime": mime, "name": name})
        if fail:
            raise RuntimeError("403 PERMISSION_DENIED на бакете")
        bucket = "files-" + (route.alias.split("/")[0] if "/" in route.alias else "main")
        return SimpleNamespace(id=media_refs.encode_file_id(f"gs://{bucket}/litellm/{name}", route.alias))
    return create


def test_chunked_upload_resume_and_range(client, vault):
    sid = _chat(client)
    r = client.post("/api/media/upload/init", json={"session_id": sid, "name": "a.mp4", "mime": "video/mp4",
                                                     "size": len(RAW)})
    mid = r.json()["media_id"]
    assert r.json()["chunk_size"] == media_vault.CHUNK_MB * 1024 * 1024
    assert client.put(f"/api/media/upload/{mid}?offset=0", content=RAW[:10_000]).json()["received"] == 10_000
    # Кусок не с того места — 409 и сколько уже принято (докачка после обрыва).
    bad = client.put(f"/api/media/upload/{mid}?offset=0", content=RAW[:10_000])
    assert bad.status_code == 409 and bad.json()["detail"]["received"] == 10_000
    # Не всё принято — собрать нельзя.
    assert client.post(f"/api/media/upload/{mid}/complete").status_code == 409
    assert client.get(f"/api/media/upload/{mid}").json()["received"] == 10_000
    client.put(f"/api/media/upload/{mid}?offset=10000", content=RAW[10_000:])
    done = client.post(f"/api/media/upload/{mid}/complete").json()
    assert done["status"] == "stored" and vault == [(mid, "")]   # копия — в хранилище аккаунта «Чата»
    # Файл целиком и кусок по Range.
    assert client.get(f"/api/media/v/{mid}").content == RAW
    part = client.get(f"/api/media/v/{mid}", headers={"Range": "bytes=100-199"})
    assert part.status_code == 206 and part.content == RAW[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(RAW)}"
    # Больше объявленного размера — нельзя.
    r = client.post("/api/media/upload/init", json={"session_id": sid, "name": "b.mp4", "mime": "video/mp4", "size": 10})
    assert client.put(f"/api/media/upload/{r.json()['media_id']}?offset=0", content=b"x" * 11).status_code == 413


def test_only_video_and_audio(client, vault):
    sid = _chat(client)
    r = client.post("/api/media/upload/init", json={"session_id": sid, "name": "a.png", "mime": "image/png", "size": 5})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_send_uses_account_copy_now_and_tag_later(client, vault):
    sid = _chat(client)
    mid = _upload(client, sid)
    await _set_copy(mid)
    with patch("backend.llm_gateway.litellm.acompletion", new=_fake_acompletion):
        r = client.post(f"/api/sessions/{sid}/send", json={
            "content": "смотри", "attachments": [{"type": "video", "mime": "video/mp4", "name": "бой.mp4",
                                                  "media_id": mid, "ref_uri": "gs://чужой/взлом"}]})
        assert r.status_code == 200, r.text
        _wait_done(client, r.json()["job_id"])
        sent = json.dumps(_fake_acompletion.captured["messages"], ensure_ascii=False)
        # Текущий ход: gs:// копии своего аккаунта, никакого base64, vault:// и подмены от клиента.
        assert "gs://main-files/upload/x.mp4" in sent and "base64" not in sent and "взлом" not in sent
        assert "vault://" not in sent
        umsg = [m for m in client.get(f"/api/sessions/{sid}/messages").json() if m["role"] == "user"][-1]
        att = umsg["attachments"][0]
        assert att["media_id"] == mid and not att.get("v")
        # Следующий ход: вместо файла — тег Media Vault.
        r = client.post(f"/api/sessions/{sid}/send", json={"content": "а что было в начале?"})
        _wait_done(client, r.json()["job_id"])
        later = _fake_acompletion.captured["messages"]
        hist = json.dumps(later[:-1], ensure_ascii=False)
        assert f"Media Vault #{mid}" in hist and "image_url" not in hist and "gs://" not in hist


@pytest.mark.asyncio
async def test_vault_file_of_other_chat_rejected(client, vault):
    a, b = _chat(client, "А"), _chat(client, "Б")
    mid = _upload(client, a)
    r = client.post(f"/api/sessions/{b}/send", json={
        "content": "чужое", "attachments": [{"type": "video", "name": "x", "media_id": mid}]})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_other_account_gets_its_own_copy_never_foreign(client, vault):
    """Модель второго аккаунта получает копию из ЕГО хранилища — gs:// основного ей не уходит (нет 403)."""
    sid = _chat(client)
    mid = _upload(client, sid)
    await _set_copy(mid, "", "gs://main-files/upload/x.mp4")
    await _set_copy(mid, "sis/", "gs://sis-files/upload/x.mp4")
    saved = client.get("/api/settings/connection").json()
    try:
        client.put("/api/settings/connection", json={**saved, "accounts": ACCOUNTS, "active_account": 1})
        with patch("backend.llm_gateway.litellm.acompletion", new=_fake_acompletion):
            r = client.post(f"/api/sessions/{sid}/send", json={
                "content": "смотри", "attachments": [{"type": "video", "name": "бой.mp4", "media_id": mid}]})
            _wait_done(client, r.json()["job_id"])
            sent = json.dumps(_fake_acompletion.captured["messages"], ensure_ascii=False)
        assert "gs://sis-files/upload/x.mp4" in sent and "main-files" not in sent
    finally:
        client.put("/api/settings/connection", json=saved)


@pytest.mark.asyncio
async def test_lazy_mirror_through_target_account_proxy(client, tmp_path, monkeypatch):
    """Копии для аккаунта нет — при запросе файл догружается через прокси ЭТОГО аккаунта, с диска потоком."""
    from backend import models
    from backend.config import settings
    from backend.database import AsyncSessionLocal

    monkeypatch.setattr(settings, "MEDIA_DIR", str(tmp_path / "media"))
    calls = []
    monkeypatch.setattr(media_refs, "_create_file", _fake_proxy(calls))
    saved = client.get("/api/settings/connection").json()
    try:
        client.put("/api/settings/connection", json={**saved, "use_proxy": True, "base_url": "http://proxy:4000",
                                                      "default_model": "gemini-pro", "accounts": ACCOUNTS,
                                                      "active_account": 0})
        sid = _chat(client)
        mid = _upload(client, sid)
        item = await _until_copied(mid)
        if True:
            assert item.gcs_status == "ready" and media_vault.copy_uri(item, "").startswith("gs://files-main/")
        # (в общем прогоне фоном могут докачиваться копии файлов прошлых тестов — смотрим по псевдониму)
        assert any(c["alias"] == "gemini-pro" and c["bytes"] == len(RAW) for c in calls)
        # Модель второго аккаунта: копии нет — догрузка через «sis/gemini-pro», и ссылка её же бакета.
        msgs = [{"role": "user", "content": [{"type": "text", "text": "см"},
                                             {"type": "image_url", "image_url": {"url": "vault://" + mid}}]}]
        conn = client.get("/api/settings/connection").json()
        out = await media_vault.resolve_refs(msgs, "litellm_proxy/sis/gemini-pro", conn, wait=10)
        assert out[0]["content"][1]["image_url"]["url"].startswith("gs://files-sis/")
        sis = [c for c in calls if c["alias"] == "sis/gemini-pro"]
        assert len(sis) == 1 and sis[0]["bytes"] == len(RAW)
        assert msgs[0]["content"][1]["image_url"]["url"] == "vault://" + mid     # исходный список не тронут
        # Повтор — уже без загрузки.
        again = await media_vault.resolve_refs(msgs, "litellm_proxy/sis/gemini-pro", conn, wait=10)
        assert again[0]["content"][1]["image_url"]["url"].startswith("gs://files-sis/")
        assert len([c for c in calls if c["alias"] == "sis/gemini-pro"]) == 1
        async with AsyncSessionLocal() as db:
            item = await db.get(models.MediaItem, mid)
        assert set(media_vault.copies(item)) == {"", "sis/"}
        assert media_vault.serialize(item)["copies"] == {"": "ready", "sis/": "ready"}
        # Старая ссылка 2.32–2.41 (gs://…/te-vault/<id>.mp4) — тоже на копию своего аккаунта.
        legacy = [{"role": "user", "content": [{"type": "image_url", "image_url": {
            "url": f"gs://old-bucket/te-vault/{mid}.mp4", "format": "video/mp4"}}]}]
        got = await media_vault.resolve_refs(legacy, "gemini-pro", conn, wait=10)
        assert got[0]["content"][0]["image_url"]["url"].startswith("gs://files-main/")
    finally:
        client.put("/api/settings/connection", json=saved)


@pytest.mark.asyncio
async def test_fallback_compressed_extract_when_storage_fails(client, tmp_path, monkeypatch):
    """Хранилище аккаунта не принимает файл — ход не стоит: сжатая выжимка данными (или пометка)."""
    import shutil
    import subprocess

    from backend import models
    from backend.config import settings
    from backend.database import AsyncSessionLocal

    if not shutil.which("ffmpeg"):
        pytest.skip("нужен ffmpeg")
    monkeypatch.setattr(settings, "MEDIA_DIR", str(tmp_path / "media"))
    calls = []
    monkeypatch.setattr(media_refs, "_create_file", _fake_proxy(calls, fail=True))
    clip = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "3", "-c:v", "libx264", "-c:a", "aac",
                    "-shortest", str(clip)], check=True)
    saved = client.get("/api/settings/connection").json()
    try:
        client.put("/api/settings/connection", json={**saved, "use_proxy": True, "base_url": "http://proxy:4000",
                                                      "default_model": "gemini-pro", "accounts": ACCOUNTS,
                                                      "active_account": 0})
        sid = _chat(client)
        mid = _upload(client, sid, raw=clip.read_bytes(), chunk=200_000)
        item = await _until_copied(mid)
        assert item.gcs_status == "failed" and "403" in item.gcs_error
        conn = client.get("/api/settings/connection").json()
        msgs = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "vault://" + mid}}]}]
        out = await media_vault.resolve_refs(msgs, "gemini-pro", conn, wait=5)
        blocks = out[0]["content"]
        assert "сжатой выжимкой" in blocks[0]["text"]
        assert blocks[1]["image_url"]["url"].startswith("data:video/mp4;base64,")
        assert blocks[1]["image_url"]["format"] == "video/mp4"
        # Неудача недавно — файл не гонится через прокси снова на каждый запрос.
        size = clip.stat().st_size
        n = len([c for c in calls if c["bytes"] == size])
        await media_vault.resolve_refs(msgs, "gemini-pro", conn, wait=5)
        assert len([c for c in calls if c["bytes"] == size]) == n
        # Выжимка не влезает — пометка, а не ошибка хода.
        monkeypatch.setattr(media_vault, "INLINE_FALLBACK_MB", 0.0001)
        monkeypatch.setattr(media_vault.compressed_extract, "__defaults__", (0.0001,))
        out = await media_vault.resolve_refs(msgs, "gemini-pro", conn, wait=1)
        assert out[0]["content"][0]["type"] == "text" and "не передан" in out[0]["content"][0]["text"]
        assert "403" in out[0]["content"][0]["text"]
    finally:
        client.put("/api/settings/connection", json=saved)


def test_import_cannot_smuggle_media_id():
    import asyncio

    from backend.attachments import store_attachments

    metas = asyncio.run(store_attachments(None, 1, [{"type": "video", "name": "x", "media_id": "a" * 16,
                                                     "uri": "gs://b/o"}]))
    assert metas == [{"type": "video", "name": "x"}]


def test_no_hardcoded_account_names_in_code():
    """2.41.0: ни имён аккаунтов, ни проектов, ни бакетов в коде — только настройки."""
    import pathlib
    import re as _re

    root = pathlib.Path(__file__).resolve().parent.parent
    bad = _re.compile(r"acc\\d|VAULT_FORBIDDEN|assert_primary|project-[0-9a-f]{4}|taleengine-files-")
    hits = []
    for f in list((root / "backend").glob("*.py")) + [root / "frontend" / "app.js"]:
        if f.name == "telegram_runtime.py":
            continue
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0] if f.suffix == ".py" else line
            if bad.search(code):
                hits.append(f"{f.name}:{n}: {line.strip()[:80]}")
    assert not hits, hits


def test_vault_tag_and_history():
    from backend.media_refs import history_content

    meta = {"type": "video", "name": "бой.mp4", "mime": "video/mp4", "size": 150 * 1024 * 1024,
            "media_id": "0123456789abcdef", "duration_ms": 754_250, "uri": "vault://0123456789abcdef"}
    tag = media_vault.vault_tag(meta)
    assert "Media Vault #0123456789abcdef" in tag and "duration=12:34.250" in tag and "size=150.0MB" in tag
    old = history_content("текст", [meta])
    assert old[-1]["text"] == tag
    cur = history_content("текст", [meta], current=True, priority=2)
    assert cur[-1] == {"type": "image_url", "image_url": {"url": "vault://0123456789abcdef", "format": "video/mp4"}}
    assert "gs://" not in tag
    assert media_vault.estimate_tokens("video", 10_000, 0) == 2800
    assert media_vault.estimate_tokens("audio", 60_000, 0) == 1920


def test_client_cannot_set_server_fields():
    from backend.schemas import AttachmentIn

    a = AttachmentIn(type="video", media_id="0123456789abcdef", ref_uri="gs://x/te-vault/y",
                     vault_meta={"media_id": "0123456789abcdef", "uri": "gs://x/te-vault/y"})
    assert a.ref_uri is None and a.vault_meta is None


def test_chunk_over_limit_rejected_before_reading(client, vault):
    sid = _chat(client)
    r = client.post("/api/media/upload/init", json={"session_id": sid, "name": "a.mp4", "mime": "video/mp4",
                                                     "size": 100})
    mid = r.json()["media_id"]
    assert client.put(f"/api/media/upload/{mid}?offset=0", content=b"x" * 101).status_code == 413
    assert client.get(f"/api/media/upload/{mid}").json()["received"] == 0


@pytest.mark.asyncio
async def test_non_storage_id_is_deleted_not_orphaned(tmp_path, monkeypatch):
    calls = []

    async def create(route, file, timeout):
        file[1].read()
        return SimpleNamespace(id="file-abc", bytes=3)

    async def delete(route, fid):
        calls.append(("delete", route.alias, fid))
        return True
    monkeypatch.setattr(media_refs, "_create_file", create)
    monkeypatch.setattr(media_refs, "_delete_remote", delete)
    f = tmp_path / "a.mp4"
    f.write_bytes(b"abc")
    conn = {"use_proxy": True, "base_url": "http://p:4000", "default_model": "gpt-x", "accounts": ACCOUNTS}
    with pytest.raises(media_vault.StorageUnavailable):
        await media_vault.put_file(str(f), "video/mp4", "a.mp4", "sis/", conn)
    assert calls == [("delete", "sis/gpt-x", "file-abc")]

    async def short(route, file, timeout):
        file[1].read()
        return SimpleNamespace(id=media_refs.encode_file_id("gs://b/a.mp4", route.alias), bytes=2)
    monkeypatch.setattr(media_refs, "_create_file", short)
    with pytest.raises(media_vault.VaultError, match="неполная"):
        await media_vault.put_file(str(f), "video/mp4", "a.mp4", "", conn)


def test_tag_reports_how_file_was_delivered():
    meta = {"type": "video", "name": "a", "media_id": "0123456789abcdef", "size": 1, "uri": "vault://0123456789abcdef"}
    assert "показан тебе целиком" in media_vault.vault_tag(meta)
    assert "сжатой выжимкой" in media_vault.vault_tag({**meta, "delivered": "extract"})
    assert "НЕ передавался" in media_vault.vault_tag({**meta, "delivered": "none"})


def test_files_api_copy_expires():
    import time

    item = SimpleNamespace(gcs_uris={"": {"status": "ready", "uri": "https://x/v1beta/files/a", "family": "files_api",
                                          "at": time.time() - 47 * 3600},
                                     "sis/": {"status": "failed", "at": time.time(), "permanent": True}})
    assert media_vault.copy_uri(item, "") == "" and not media_vault.retry_due(item, "sis/")


def test_tag_without_uri_says_not_seen():
    tag = media_vault.vault_tag({"type": "audio", "name": "z.mp3", "media_id": "0123456789abcdef", "size": 1})
    assert "НЕ передавался" in tag and "показан тебе целиком" not in tag


@pytest.mark.asyncio
async def test_sweep_removes_abandoned_and_unused(client, vault):
    import os
    import time

    from backend import models
    from backend.database import AsyncSessionLocal

    sid = _chat(client)
    used = _upload(client, sid)
    unused = _upload(client, sid)
    r = client.post("/api/media/upload/init", json={"session_id": sid, "name": "c.mp4", "mime": "video/mp4", "size": 50})
    abandoned = r.json()["media_id"]
    with patch("backend.llm_gateway.litellm.acompletion", new=_fake_acompletion):
        r = client.post(f"/api/sessions/{sid}/send", json={
            "content": "x", "attachments": [{"type": "video", "name": "a", "media_id": used}]})
        _wait_done(client, r.json()["job_id"])
    async with AsyncSessionLocal() as db:
        paths = {m: (await db.get(models.MediaItem, m)).path for m in (used, unused, abandoned)}
    await _set_copy(unused, "", "gs://main-files/u.mp4")
    await _set_copy(unused, "sis/", "gs://sis-files/u.mp4")
    deleted = []

    async def fake_delete(copy):
        deleted.append(copy["uri"])
        return copy["uri"] != "gs://keep/u.mp4"
    with patch.object(media_vault, "_delete_copy", new=fake_delete):
        assert await media_vault.sweep(time.time() + 3 * 24 * 3600) >= 2
    # Копии удалённого файла — из хранилищ ВСЕХ аккаунтов, через их прокси.
    assert {"gs://main-files/u.mp4", "gs://sis-files/u.mp4"} <= set(deleted)
    # Копию удалить не вышло — строка и файл остаются до следующей уборки (не сиротим копию).
    keep = _upload(client, sid)
    await _set_copy(keep, "", "gs://keep/u.mp4")
    with patch.object(media_vault, "_delete_copy", new=fake_delete):
        await media_vault.sweep(time.time() + 3 * 24 * 3600)
    async with AsyncSessionLocal() as db:
        assert await db.get(models.MediaItem, keep) is not None
    async with AsyncSessionLocal() as db:
        assert await db.get(models.MediaItem, used) is not None
        assert await db.get(models.MediaItem, unused) is None and await db.get(models.MediaItem, abandoned) is None
    assert os.path.exists(paths[used]) and not os.path.exists(paths[unused]) and not os.path.exists(paths[abandoned])
