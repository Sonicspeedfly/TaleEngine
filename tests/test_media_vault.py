"""
Media Vault (2.32.0): большое видео/аудио — кусками на диск, модели ссылкой
gs:// на своём ходу и тегом в следующих, никогда base64; только основной аккаунт.
"""
import json
from unittest.mock import patch

import pytest

from backend import media_vault
from tests.test_attachment_blobs import _fake_acompletion, _wait_done

RAW = bytes(range(256)) * 100   # 25 600 байт «видео»


def _chat(client, name="Видео"):
    cid = client.post("/api/characters", json={"name": name}).json()["id"]
    return client.post(f"/api/sessions?character_id={cid}").json()["session_id"]


@pytest.fixture
def vault(tmp_path, monkeypatch):
    from backend.config import settings

    monkeypatch.setattr(settings, "MEDIA_DIR", str(tmp_path / "media"))
    started = []

    def fake_start(mid):
        started.append(mid)
    monkeypatch.setattr(media_vault, "start_gcs_upload", fake_start)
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


async def _set_gcs(mid, uri="gs://main-bucket/te-vault/x.mp4", status="ready"):
    from backend import models
    from backend.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        item = await db.get(models.MediaItem, mid)
        item.gcs_uri, item.gcs_status = uri, status
        await db.commit()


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
    assert done["status"] == "stored" and vault == [mid]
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
async def test_send_uses_gs_ref_now_and_tag_later(client, vault):
    sid = _chat(client)
    mid = _upload(client, sid)
    await _set_gcs(mid)
    with patch("backend.llm_gateway.litellm.acompletion", new=_fake_acompletion):
        r = client.post(f"/api/sessions/{sid}/send", json={
            "content": "смотри", "attachments": [{"type": "video", "mime": "video/mp4", "name": "бой.mp4",
                                                  "media_id": mid, "ref_uri": "gs://чужой/взлом"}]})
        assert r.status_code == 200, r.text
        _wait_done(client, r.json()["job_id"])
        sent = json.dumps(_fake_acompletion.captured["messages"], ensure_ascii=False)
        # Текущий ход: ссылка gs:// основного бакета, никакого base64 и подмены от клиента.
        assert "gs://main-bucket/te-vault/x.mp4" in sent and "base64" not in sent and "взлом" not in sent
        umsg = [m for m in client.get(f"/api/sessions/{sid}/messages").json() if m["role"] == "user"][-1]
        att = umsg["attachments"][0]
        assert att["media_id"] == mid and not att.get("v")
        # Следующий ход: вместо файла — тег Media Vault.
        r = client.post(f"/api/sessions/{sid}/send", json={"content": "а что было в начале?"})
        _wait_done(client, r.json()["job_id"])
        later = _fake_acompletion.captured["messages"]
        hist = json.dumps(later[:-1], ensure_ascii=False)
        assert f"Media Vault #{mid}" in hist and "image_url" not in hist


@pytest.mark.asyncio
async def test_vault_file_of_other_chat_rejected(client, vault):
    a, b = _chat(client, "А"), _chat(client, "Б")
    mid = _upload(client, a)
    r = client.post(f"/api/sessions/{b}/send", json={
        "content": "чужое", "attachments": [{"type": "video", "name": "x", "media_id": mid}]})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_other_account_without_signing_still_gets_file(client, vault):
    """2.41.0: запрета нет — без способа подписи модель другого аккаунта получает gs:// (а на 403 — ошибку Google)."""
    sid = _chat(client)
    mid = _upload(client, sid)
    await _set_gcs(mid)
    saved = client.get("/api/settings/connection").json()
    try:
        client.put("/api/settings/connection", json={**saved, "accounts": [
            {"name": "Основной", "prefix": ""}, {"name": "Сестра", "prefix": "acc2/"}], "active_account": 1})
        with patch("backend.llm_gateway.litellm.acompletion", new=_fake_acompletion):
            r = client.post(f"/api/sessions/{sid}/send", json={
                "content": "смотри", "attachments": [{"type": "video", "name": "бой.mp4", "media_id": mid}]})
            _wait_done(client, r.json()["job_id"])
            sent = json.dumps(_fake_acompletion.captured["messages"], ensure_ascii=False)
        assert "gs://main-bucket/te-vault/x.mp4" in sent and "переключитесь" not in sent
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
            "media_id": "0123456789abcdef", "duration_ms": 754_250, "uri": "gs://b/o.mp4"}
    tag = media_vault.vault_tag(meta)
    assert "Media Vault #0123456789abcdef" in tag and "duration=12:34.250" in tag and "size=150.0MB" in tag
    old = history_content("текст", [meta])
    assert old[-1]["text"] == tag
    cur = history_content("текст", [meta], current=True, priority=2)
    assert cur[-1] == {"type": "image_url", "image_url": {"url": "gs://b/o.mp4", "format": "video/mp4"}}
    assert media_vault.estimate_tokens("video", 10_000, 0) == 2800
    assert media_vault.estimate_tokens("audio", 60_000, 0) == 1920


@pytest.mark.asyncio
async def test_gcs_resumable_upload_to_primary_bucket(client, vault, monkeypatch):
    """Копия в Google: начало resumable-сессии, куски с Content-Range, 308 → дальше, 200 → ready."""
    import httpx

    from backend import gcp_billing, media_refs, models
    from backend.database import AsyncSessionLocal

    sid = _chat(client)
    mid = _upload(client, sid)
    monkeypatch.setattr(media_vault, "GCS_CHUNK", 10_000)
    monkeypatch.setitem(media_refs._caps, "x", {"ok": True, "family": "gcs", "bucket": "main-bucket",
                                                 "alias": "gemini-3.8-flash"})
    monkeypatch.setitem(media_refs._caps, "y", {"ok": True, "family": "gcs", "bucket": "sister-bucket",
                                                 "alias": "acc2/gemini-4-carbon"})

    async def token(path=""):
        return "tok", {"quota_project": "main-proj"}
    monkeypatch.setattr(gcp_billing, "access_token", token)
    calls = []

    class Resp:
        def __init__(self, code, headers=None):
            self.status_code, self.headers, self.text = code, headers or {}, ""

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, content=None):
            calls.append(("POST", url, headers))
            return Resp(200, {"location": "https://upload/session"})

        async def put(self, url, content=None, headers=None):
            calls.append(("PUT", headers.get("Content-Range")))
            start, end = headers["Content-Range"].split()[1].split("/")[0].split("-")
            if int(end) + 1 >= len(RAW):
                return Resp(200)
            return Resp(308, {"range": f"bytes=0-{end}"})

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    await media_vault.upload_to_gcs(mid)
    async with AsyncSessionLocal() as db:
        item = await db.get(models.MediaItem, mid)
    assert item.gcs_status == "ready" and item.gcs_uri.startswith("gs://main-bucket/te-vault/" + mid)
    post = calls[0]
    assert "/b/main-bucket/o" in post[1] and post[2]["x-goog-user-project"] == "main-proj"
    assert [c[1] for c in calls[1:]] == ["bytes 0-9999/25600", "bytes 10000-19999/25600", "bytes 20000-25599/25600"]


def test_client_cannot_set_server_fields():
    from backend.schemas import AttachmentIn

    a = AttachmentIn(type="video", media_id="0123456789abcdef", ref_uri="gs://x/te-vault/y",
                     vault_meta={"media_id": "0123456789abcdef", "uri": "gs://x/te-vault/y"})
    assert a.ref_uri is None and a.vault_meta is None


@pytest.fixture
def vault_cfg(monkeypatch):
    """Настройки Vault на время теста (в памяти, как после сохранения)."""
    def setup(**kw):
        monkeypatch.setattr(media_vault, "_cfg", {"_saved": True, "bucket": "main", "link_secret": "s" * 64, **kw})
    return setup


def _sa_key(tmp_path):
    import shutil
    import subprocess

    if not shutil.which("openssl"):
        pytest.skip("нужен openssl для тестового ключа")
    k = tmp_path / "k.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(k)],
                   check=True, capture_output=True)
    return {"type": "service_account", "client_email": "sa@proj.iam.gserviceaccount.com", "private_key": k.read_text()}


def test_vault_refs_owner_gets_gs_others_get_signed_https(vault_cfg, tmp_path):
    ref = {"type": "image_url", "image_url": {"url": "gs://main/te-vault/0123456789abcdef.mp4", "format": "video/mp4"}}
    other = {"type": "image_url", "image_url": {"url": "gs://main/te-123.png", "format": "image/png"}}
    msgs = [{"role": "user", "content": [{"type": "text", "text": "см"}, ref, other]}]
    conn = {"accounts": [{"name": "Основной", "prefix": ""}, {"name": "Сестра", "prefix": "sis/"}], "active_account": 0}
    vault_cfg(creds_json=json.dumps(_sa_key(tmp_path)))
    assert media_vault.deliver_refs(msgs, "litellm_proxy/gemini-3.8-flash", conn) is msgs   # владелец — gs://
    out = media_vault.deliver_refs(msgs, "litellm_proxy/sis/gemini-4-carbon", conn)       # другой аккаунт
    url = out[0]["content"][1]["image_url"]["url"]
    assert url.startswith("https://storage.googleapis.com/main/te-vault/0123456789abcdef.mp4?X-Goog-Algorithm=")
    assert "X-Goog-Signature=" in url and out[0]["content"][2] is other and msgs[0]["content"][1] is ref
    # Активный аккаунт подключения тоже считается: модель без префикса на «sis/».
    assert media_vault.deliver_refs(msgs, "gemini-x", {**conn, "active_account": 1}) is not msgs
    vault_cfg(creds_json=json.dumps(_sa_key(tmp_path)), delivery="gs")
    assert media_vault.deliver_refs(msgs, "sis/x", conn) is msgs
    vault_cfg(creds_json=json.dumps(_sa_key(tmp_path)), delivery="signed")
    assert media_vault.deliver_refs(msgs, "gemini-x", conn) is not msgs
    vault_cfg(owner_prefix="sis/", public_url="https://chat.example.com")   # бакет второго аккаунта, ссылки TaleEngine
    out = media_vault.deliver_refs(msgs, "gemini-x", conn)
    assert out[0]["content"][1]["image_url"]["url"].startswith(
        "https://chat.example.com/api/media/pub/te-vault/0123456789abcdef.mp4?e=")
    assert media_vault.deliver_refs(msgs, "sis/gemini-x", conn) is msgs


def test_signed_url_signature_verifies(tmp_path):
    from backend import gsign

    info = _sa_key(tmp_path)
    sig = gsign.rs256(info["private_key"], b"data")
    assert gsign.verify_rs256(info["private_key"], b"data", sig)
    assert not gsign.verify_rs256(info["private_key"], b"other", sig)


@pytest.mark.asyncio
async def test_other_account_reads_vault_by_link_and_403_retry(client, vault, vault_cfg):
    """Модель другого аккаунта: ссылка TaleEngine вместо gs://; ссылка открывается без входа; 403 — повтор ссылкой."""
    sid = _chat(client)
    mid = _upload(client, sid)
    await _set_gcs(mid, uri=f"gs://main/te-vault/{mid}.mp4")
    saved = client.get("/api/settings/connection").json()
    vault_cfg(public_url="http://testserver")
    try:
        with patch("backend.llm_gateway.litellm.acompletion", new=_fake_acompletion):
            client.put("/api/settings/connection", json={**saved, "accounts": [
                {"name": "Основной", "prefix": ""}, {"name": "Сестра", "prefix": "sis/"}], "active_account": 1})
            r = client.post(f"/api/sessions/{sid}/send", json={
                "content": "смотри", "attachments": [{"type": "video", "name": "бой.mp4", "media_id": mid}]})
            _wait_done(client, r.json()["job_id"])
            sent = json.dumps(_fake_acompletion.captured["messages"], ensure_ascii=False)
        link = sent.split('"url": "')[1].split('"')[0] if "/api/media/pub/" in sent else ""
        assert link.startswith("http://testserver/api/media/pub/te-vault/") and "gs://" not in sent
        got = client.get(link.replace("http://testserver", ""))
        assert got.status_code == 200 and got.content == RAW
        assert client.get(link.replace("http://testserver", "").replace("s=", "s=0")).status_code == 403
        # Свой аккаунт, но Google ответил 403 на gs:// — один повтор с https-ссылкой.
        client.put("/api/settings/connection", json={**saved, "active_account": 0})
        calls = []

        async def deny_then_ok(**kw):
            calls.append(json.dumps(kw["messages"], ensure_ascii=False))
            if len(calls) == 1:
                raise Exception("403 PERMISSION_DENIED: caller does not have storage.objects.get access to gs://main")
            return await _fake_acompletion(**kw)
        with patch("backend.llm_gateway.litellm.acompletion", new=deny_then_ok):
            r = client.post(f"/api/sessions/{sid}/send", json={
                "content": "ещё", "attachments": [{"type": "video", "name": "бой.mp4", "media_id": mid}]})
            _wait_done(client, r.json()["job_id"])
        assert "gs://main/te-vault" in calls[0] and "/api/media/pub/" in calls[1]
    finally:
        client.put("/api/settings/connection", json=saved)


@pytest.mark.asyncio
async def test_vault_settings_api_hot_and_secret_hidden(client, tmp_path):
    from backend import media_vault as mv

    before = client.get("/api/admin/vault").json()
    key = json.dumps(_sa_key(tmp_path))
    r = client.put("/api/admin/vault", json={"bucket": "gs://new-bucket/", "creds_json": key, "delivery": "signed",
                                              "owner_prefix": "x"})
    assert r.status_code == 200
    body = r.json()
    assert body["bucket"] == "new-bucket" and body["creds_json_set"] and body["owner_prefix"] == "x/"
    assert body["signing"] == "gcs" and "PRIVATE KEY" not in r.text and body["service_account"].startswith("sa@")
    assert mv.primary_bucket() == "new-bucket" and mv.cfg()["delivery"] == "signed"   # сразу, без перезапуска
    assert client.put("/api/admin/vault", json={"creds_json": "{oops"}).status_code == 400
    client.put("/api/admin/vault", json={**before, "clear_creds_json": True, "bucket": before["bucket"] or "",
                                         "delivery": "auto", "owner_prefix": ""})


def test_chunk_over_limit_rejected_before_reading(client, vault):
    sid = _chat(client)
    r = client.post("/api/media/upload/init", json={"session_id": sid, "name": "a.mp4", "mime": "video/mp4",
                                                     "size": 100})
    mid = r.json()["media_id"]
    assert client.put(f"/api/media/upload/{mid}?offset=0", content=b"x" * 101).status_code == 413
    assert client.get(f"/api/media/upload/{mid}").json()["received"] == 0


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
    assert await media_vault.sweep(time.time() + 3 * 24 * 3600) >= 2
    async with AsyncSessionLocal() as db:
        assert await db.get(models.MediaItem, used) is not None
        assert await db.get(models.MediaItem, unused) is None and await db.get(models.MediaItem, abandoned) is None
    assert os.path.exists(paths[used]) and not os.path.exists(paths[unused]) and not os.path.exists(paths[abandoned])
