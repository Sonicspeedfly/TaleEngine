"""
Media Vault (2.32.0): большие видео и аудио — без base64.

Раньше видео на 150 МБ шло так: браузер → один multipart-запрос → base64 в
памяти сервера (×1,33) → TEXT-строка в SQLite → base64 в JSON запроса к
модели. На текущем ходу файл всегда уходил ЦЕЛИКОМ base64 — сотни мегабайт
JSON, которые Vertex не принимает, а память сервера (3,7 ГБ) не выдерживает.

Теперь для видео и длинного аудио:

  1. браузер режет файл на куски по CHUNK_MB и шлёт их по одному
     (/api/media/upload/init → PUT …/chunk?offset= → …/complete); оборвалась
     связь — докачка с того же места, а не с нуля;
  2. сервер пишет куски прямо в файл на диске (data/media/), без base64 и без
     чтения целиком в память;
  3. после сборки — длительность (ffprobe, если есть) и загрузка в Google
     Cloud Storage ОСНОВНОГО аккаунта (resumable upload кусками по 16 МБ);
  4. модель получает файл ссылкой gs://… на ходу, где он прислан, а в
     следующих ходах — коротким текстовым тегом «Media Vault» (имя, длина,
     размер), а не тем же файлом снова и снова.

Хранилище — всегда ОСНОВНОГО аккаунта (проект с пустым префиксом): медиа
Vault никогда не уходит в проект второго аккаунта («acc2/…», см.
assert_primary). Бакет — MEDIA_GCS_BUCKET из .env или бакет, который нашла
проверка «Файлы для модели» у модели основного аккаунта.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
import uuid
from urllib.parse import quote

from backend.config import settings

log = logging.getLogger("taleengine.media_vault")

CHUNK_MB = 8                      # кусок от браузера; ниже лимитов типовых прокси
GCS_CHUNK = 16 * 1024 * 1024      # кусок resumable upload (кратен 256 КиБ)
VIDEO_VAULT_MB = 5                # видео крупнее — через Vault
AUDIO_VAULT_MB = 15               # аудио крупнее — через Vault
_ID_RE = re.compile(r"^[a-f0-9]{16}$")

_tasks: dict[str, asyncio.Task] = {}
_progress: dict[str, float] = {}  # доля загрузки в Google, 0..1
_gcs_sem = asyncio.Semaphore(1)   # по одному большому файлу: память и канал сервера


class VaultError(Exception):
    """Ошибка, которую можно показать человеку как есть."""


# ================================ где лежит ================================

def media_dir() -> str:
    base = settings.MEDIA_DIR or os.path.join(os.path.dirname(_db_path()) or ".", "media")
    os.makedirs(os.path.join(base, "tmp"), exist_ok=True)
    return base


def _db_path() -> str:
    url = settings.DATABASE_URL or ""
    return url.split(":///", 1)[1] if ":///" in url else "./data/aichat.db"


def valid_id(media_id: str) -> bool:
    return bool(_ID_RE.match(media_id or ""))


def new_id() -> str:
    return uuid.uuid4().hex[:16]


def part_path(media_id: str) -> str:
    return os.path.join(media_dir(), "tmp", media_id + ".part")


def final_path(media_id: str, name: str) -> str:
    ext = os.path.splitext(name or "")[1].lower()
    ext = ext if re.fullmatch(r"\.[a-z0-9]{1,6}", ext) else ""
    return os.path.join(media_dir(), media_id + ext)


def kind_of(mime: str) -> str:
    mime = (mime or "").lower()
    for k in ("video", "audio", "image"):
        if mime.startswith(k + "/"):
            return k
    return "document"


def max_bytes() -> int:
    return int(settings.MEDIA_VAULT_MAX_MB) * 1024 * 1024


# ================================ основной аккаунт ================================

def assert_primary(name: str) -> str:
    """
    Жёсткая защита: Vault, хранилище и инструменты ходят только в ОСНОВНОЙ
    аккаунт. Имя модели или бакета со знаком второго аккаунта — ошибка.
    """
    n = (name or "").strip()
    banned = [b.strip() for b in (settings.VAULT_FORBIDDEN or "").split(",") if b.strip()]
    if re.match(r"^acc\d+/", n) or ".gcloud-acc" in n or any(b in n for b in banned):
        raise VaultError(f"Запрещено: «{n}» относится ко второму аккаунту, а Vault работает только "
                         "с основным.")
    return n


def primary_bucket() -> str:
    """Бакет основного аккаунта: .env или найденный проверкой «Файлы для модели»."""
    if settings.MEDIA_GCS_BUCKET:
        return assert_primary(settings.MEDIA_GCS_BUCKET.strip())
    from backend import media_refs

    for cap in media_refs._caps.values():
        alias = str(cap.get("alias") or "")
        if cap.get("ok") and cap.get("family") == "gcs" and cap.get("bucket") and "/" not in alias:
            return assert_primary(cap["bucket"])
    return ""


# ================================ длительность ================================

async def probe_duration_ms(path: str) -> int | None:
    """Длительность медиа через ffprobe (если установлен), иначе None."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            ffprobe, "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, _ = await asyncio.wait_for(proc.communicate(), 60)
        return int(float(out.decode().strip()) * 1000)
    except Exception:  # noqa: BLE001 — длительность не обязательна
        return None


def fmt_duration(ms: int | None) -> str:
    if not ms:
        return "?"
    s = ms / 1000
    h, rem = divmod(int(s), 3600)
    m, sec = divmod(rem, 60)
    frac = int(round((s - int(s)) * 1000))
    return (f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}") + f".{frac:03d}"


def estimate_tokens(kind: str, duration_ms: int | None, size: int) -> int:
    """Примерный вес в токенах: видео ≈ 280 т/с, аудио ≈ 32 т/с (по длительности или размеру)."""
    if kind == "video":
        sec = (duration_ms or 0) / 1000 or size / 400_000
        return int(sec * 280)
    if kind == "audio":
        sec = (duration_ms or 0) / 1000 or size / 16_000
        return int(sec * 32)
    return 0


# ================================ тег для истории ================================

def vault_tag(meta: dict) -> str:
    """Короткая замена большого файла в следующих ходах (вместо самого файла)."""
    kind = "video" if meta.get("type") == "video" else "audio"
    icon = "🎞" if kind == "video" else "🎧"
    size_mb = (meta.get("size") or 0) / 1024 / 1024
    tag = (f"[{icon} Media Vault #{meta.get('media_id')} | type={kind} | \"{meta.get('name') or 'файл'}\" | "
           f"duration={fmt_duration(meta.get('duration_ms'))} | size={size_mb:.1f}MB")
    if meta.get("uri"):
        tag += f" | gcs={meta['uri']}"
        return tag + " — файл был показан тебе целиком в том сообщении, где его прислали; содержимое " \
                     "помни по своему разбору. Нужна точность — вызови media_inspect_segment(media_id, " \
                     "start_offset, end_offset) и пересмотри/переслушай нужный отрезок. Не выдумывай того, " \
                     "чего не разобрал]"
    return tag + " — этот файл тебе НЕ передавался (копии в хранилище не было): ты его не видел и " \
                 "не слышал. Не описывай его содержимое; если нужно — попроси прислать снова]"


def is_vault(meta) -> bool:
    return isinstance(meta, dict) and bool(meta.get("media_id")) and valid_id(str(meta.get("media_id")))


# ================================ Google Cloud Storage ================================

async def _gcs_token() -> tuple[str, str]:
    from backend import gcp_billing

    token, info = await gcp_billing.access_token("")
    return token, info.get("quota_project") or ""


async def upload_to_gcs(media_id: str) -> None:
    """Загрузка файла Vault в бакет основного аккаунта (resumable, кусками)."""
    from backend import models
    from backend.database import AsyncSessionLocal

    async with _gcs_sem:
        async with AsyncSessionLocal() as db:
            item = await db.get(models.MediaItem, media_id)
            if item is None or item.status != "stored":
                return
            path, mime, size, name = item.path, item.mime, item.size, item.name
            item.gcs_status, item.gcs_error = "uploading", ""
            await db.commit()
        _progress[media_id] = 0.0
        uri, error = "", ""
        try:
            uri = await put_file(path, f"te-vault/{media_id}{os.path.splitext(path)[1]}", mime, name,
                                 progress_key=media_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            error = str(exc)[:500] or type(exc).__name__
            log.warning("Vault %s: загрузка в Google не удалась: %s", media_id, error)
        finally:
            _progress.pop(media_id, None)
        async with AsyncSessionLocal() as db:
            item = await db.get(models.MediaItem, media_id)
            if item is not None:
                item.gcs_uri, item.gcs_status, item.gcs_error = uri, ("ready" if uri else "failed"), error
                await db.commit()


async def put_file(path: str, obj: str, mime: str, name: str = "", progress_key: str = "") -> str:
    """Файл с диска — в бакет ОСНОВНОГО аккаунта (resumable, кусками). Ответ — gs://…"""
    import httpx

    bucket = primary_bucket()
    if not bucket:
        raise VaultError("Не знаю бакет основного аккаунта: проверьте «Файлы для модели» "
                         "или задайте MEDIA_GCS_BUCKET в .env.")
    size = os.path.getsize(path)
    token, quota = await _gcs_token()
    headers = {"Authorization": f"Bearer {token}", "X-Upload-Content-Type": mime,
               "X-Upload-Content-Length": str(size), "Content-Type": "application/json"}
    if quota:
        headers["x-goog-user-project"] = assert_primary(quota)
    async with httpx.AsyncClient(timeout=httpx.Timeout(120, read=300)) as client:
        r = await client.post(
            f"https://storage.googleapis.com/upload/storage/v1/b/{quote(bucket)}/o"
            f"?uploadType=resumable&name={quote(obj, safe='')}",
            headers=headers, content=json.dumps({"name": obj, "contentType": mime,
                                                 "metadata": {"te_name": (name or "")[:200]}}))
        if r.status_code >= 300 or not r.headers.get("location"):
            raise VaultError(f"Google не начал загрузку ({r.status_code}): {r.text[:300]}")
        await _send_chunks(client, r.headers["location"], path, size, mime, progress_key or obj)
    return f"gs://{bucket}/{obj}"


async def _send_chunks(client, session_url: str, path: str, size: int, mime: str, media_id: str) -> None:
    offset, tries = 0, 0
    with open(path, "rb") as fh:
        while offset < size:
            fh.seek(offset)
            data = fh.read(GCS_CHUNK)
            end = offset + len(data) - 1
            try:
                r = await client.put(session_url, content=data, headers={
                    "Content-Length": str(len(data)), "Content-Range": f"bytes {offset}-{end}/{size}"})
            except Exception:  # noqa: BLE001 — сеть: спрашиваем Google, что дошло
                r = None
            if r is not None and r.status_code in (200, 201):
                _progress[media_id] = 1.0
                return
            if r is not None and r.status_code == 308:
                rng = r.headers.get("range", "")
                offset = int(rng.rsplit("-", 1)[1]) + 1 if rng else 0
                tries = 0
                _progress[media_id] = offset / size
                continue
            tries += 1
            if tries > 5:
                raise VaultError(f"Google обрывает загрузку ({r.status_code if r is not None else 'сеть'}): "
                                 f"{(r.text[:200] if r is not None else '')}")
            await asyncio.sleep(min(30, 2 ** tries))
            try:
                q = await client.put(session_url, headers={"Content-Range": f"bytes */{size}"})
            except Exception:  # noqa: BLE001 — сеть ещё мигает: следующий круг
                continue
            if q.status_code in (200, 201):
                return
            if q.status_code == 308:
                rng = q.headers.get("range", "")
                offset = int(rng.rsplit("-", 1)[1]) + 1 if rng else 0


def start_gcs_upload(media_id: str) -> None:
    t = _tasks.get(media_id)
    if t and not t.done() and t.get_loop() is asyncio.get_running_loop():
        return
    _tasks[media_id] = asyncio.get_running_loop().create_task(upload_to_gcs(media_id))


async def wait_ready(media_id: str, timeout: float) -> None:
    t = _tasks.get(media_id)
    if t and not t.done() and t.get_loop() is asyncio.get_running_loop():
        try:
            await asyncio.wait_for(asyncio.shield(t), timeout)
        except asyncio.TimeoutError:
            pass


def serialize(item) -> dict:
    return {
        "media_id": item.id, "type": item.kind, "mime": item.mime, "name": item.name,
        "size": item.size, "received": item.received, "status": item.status,
        "duration_ms": item.duration_ms, "gcs_status": item.gcs_status,
        "gcs_progress": _progress.get(item.id), "gcs_error": item.gcs_error,
        "tokens": estimate_tokens(item.kind, item.duration_ms, item.size),
    }


def meta_of(item) -> dict:
    """Мета вложения сообщения для файла Vault (вместо blob_id)."""
    meta = {"type": item.kind if item.kind in ("video", "audio", "image") else "document",
            "mime": item.mime, "name": item.name, "size": item.size, "media_id": item.id,
            "duration_ms": item.duration_ms}
    if item.gcs_status == "ready" and item.gcs_uri:
        meta["uri"] = item.gcs_uri
    return meta


def now() -> float:
    return time.time()


# ================================ только основной аккаунт ================================

def _secondary_model(model: str, connection: dict | None) -> bool:
    name = (model or "").strip()
    if name.startswith("litellm_proxy/"):
        name = name[len("litellm_proxy/"):]
    prefixes = [str(a.get("prefix") or "").strip() for a in (connection or {}).get("accounts") or []
                if isinstance(a, dict)]
    if re.match(r"^acc\d+/", name) or any(p and name.startswith(p) for p in prefixes):
        return True
    try:
        assert_primary(name)
    except VaultError:
        return True
    return False


def _is_vault_ref(block) -> bool:
    if not isinstance(block, dict) or block.get("type") != "image_url":
        return False
    url = str((block.get("image_url") or {}).get("url") or "")
    return url.startswith("gs://") and "/te-vault/" in url


NOTE_SECONDARY = ("[Файл Media Vault модели не передан: он лежит в хранилище ОСНОВНОГО аккаунта, а ответ идёт "
                  "через другой. Скажи пользователю переключиться на «Основной» и не описывай файл по догадке.]")


def guard_messages(messages, model: str, connection: dict | None):
    """
    Ссылки на файлы Vault (gs://…/te-vault/…) — только в модели основного
    аккаунта. Для второго аккаунта (и запасной «acc2/…») ссылка заменяется
    пометкой. Исходный список не меняется.
    """
    if not _secondary_model(model, connection):
        return messages
    out, changed = [], False
    for m in messages or []:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list) and any(_is_vault_ref(b) for b in c):
            m = {**m, "content": [{"type": "text", "text": NOTE_SECONDARY} if _is_vault_ref(b) else b for b in c]}
            changed = True
        out.append(m)
    return out if changed else messages


# ================================ после перезапуска и уборка ================================

SWEEP_EVERY = 6 * 3600
RECEIVING_TTL = 24 * 3600        # брошенная загрузка кусками
UNUSED_TTL = 2 * 24 * 3600       # файл, который так и не ушёл с сообщением (или сообщение удалено)


_bg: asyncio.Task | None = None


def start_background() -> None:
    """Фоновая задача Vault (возобновление копий и уборка) — до остановки сервера."""
    global _bg
    if _bg is None or _bg.done() or _bg.get_loop() is not asyncio.get_running_loop():
        _bg = asyncio.get_running_loop().create_task(startup())


async def stop_background() -> None:
    global _bg
    loop = asyncio.get_running_loop()
    # Задачи другого цикла событий (сервер перезапускали в том же процессе) —
    # их цикл уже закрыт: только забываем.
    tasks = [t for t in [_bg, *_tasks.values()] if t and not t.done() and t.get_loop() is loop]
    for t in tasks:
        t.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _bg = None
    _tasks.clear()


async def startup() -> None:
    """Возобновить копии в Google, прерванные перезапуском, затем периодическая уборка."""
    from sqlalchemy import select

    from backend import models
    from backend.database import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as db:
            ids = (await db.execute(select(models.MediaItem.id).where(
                models.MediaItem.status == "stored",
                models.MediaItem.gcs_status.in_(["", "uploading"])))).scalars().all()
            for item in (await db.execute(select(models.MediaItem).where(
                    models.MediaItem.id.in_(ids)))).scalars().all():
                item.gcs_status = ""
            await db.commit()
        for mid in ids:
            start_gcs_upload(mid)
    except Exception:  # noqa: BLE001
        log.exception("Vault: не удалось возобновить копии в Google")
    while True:
        try:
            await sweep()
        except Exception:  # noqa: BLE001
            log.exception("Vault: уборка не удалась")
        await asyncio.sleep(SWEEP_EVERY)


async def sweep(now_ts: float | None = None) -> int:
    """Удалить брошенные загрузки и файлы, на которые не ссылается ни одно сообщение."""
    from datetime import datetime

    from sqlalchemy import String, cast, select

    from backend import models
    from backend.database import AsyncSessionLocal

    now_dt = datetime.utcfromtimestamp(now_ts) if now_ts else datetime.utcnow()
    removed = 0
    async with AsyncSessionLocal() as db:
        items = (await db.execute(select(models.MediaItem))).scalars().all()
        for item in items:
            age = (now_dt - item.created_at).total_seconds() if item.created_at else 0
            stale = (item.status == "receiving" and age > RECEIVING_TTL)
            if item.kind == "speech":
                # Озвучка реплики (2.39.0): живёт, пока на неё ссылается сообщение
                # (Message.tts), а не вложения. Удалили сообщение или переозвучили — убираем.
                if age > 3600:
                    used = (await db.execute(select(models.Message.id).where(
                        cast(models.Message.tts, String).like(f"%{item.id}%")).limit(1))).first()
                    stale = used is None
            elif item.kind == "canvas_image":
                # Иллюстрация документа Canvas (2.40.0): нужна, пока на неё ссылается
                # документ или его история (откат ↩ вернёт картинку на место).
                if age > UNUSED_TTL:
                    used = (await db.execute(select(models.Canvas.id).where(
                        cast(models.Canvas.content, String).like(f"%{item.id}%")
                        | cast(models.Canvas.history, String).like(f"%{item.id}%")).limit(1))).first()
                    stale = used is None
            elif not stale and item.status == "stored" and age > UNUSED_TTL:
                used = (await db.execute(select(models.Message.id).where(
                    cast(models.Message.attachments, String).like(f"%{item.id}%")).limit(1))).first()
                stale = used is None
            if not stale or (_tasks.get(item.id) and not _tasks[item.id].done()):
                continue
            if item.gcs_uri:
                await _delete_gcs(item.gcs_uri)
            for path in (item.path, part_path(item.id)):
                try:
                    if path and os.path.exists(path):
                        os.remove(path)
                except OSError:
                    pass
            await db.delete(item)
            removed += 1
        await db.commit()
    if removed:
        log.info("Vault: убрано файлов: %s", removed)
    return removed


async def _delete_gcs(uri: str) -> None:
    import httpx

    m = re.match(r"^gs://([^/]+)/(.+)$", uri or "")
    if not m:
        return
    try:
        assert_primary(m.group(1))
        token, quota = await _gcs_token()
        headers = {"Authorization": f"Bearer {token}"}
        if quota:
            headers["x-goog-user-project"] = quota
        async with httpx.AsyncClient(timeout=60) as client:
            await client.delete(f"https://storage.googleapis.com/storage/v1/b/{quote(m.group(1))}/o/"
                                f"{quote(m.group(2), safe='')}", headers=headers)
    except Exception:  # noqa: BLE001 — не удалилось сейчас — останется в бакете
        log.info("Vault: копию %s удалить не удалось", uri)


# ================================ фрагмент (media_inspect_segment) ================================

MAX_SEGMENT_S = 15 * 60
_TIME_RE = re.compile(r"^(?:(\d+):)?(?:(\d+):)?(\d+(?:[.,]\d+)?)$")


def parse_offset(v) -> float:
    """«14:20», «1:02:03.5», «45», 45.5 → секунды."""
    if isinstance(v, (int, float)):
        return max(0.0, float(v))
    m = _TIME_RE.match(str(v or "").strip())
    if not m:
        raise VaultError(f"Не понял время «{v}» (нужно ММ:СС, ЧЧ:ММ:СС или секунды)")
    a, b, c = m.groups()
    parts = [x for x in (a, b) if x is not None]
    sec = float(c.replace(",", "."))
    if len(parts) == 2:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + sec
    if len(parts) == 1:
        return int(parts[0]) * 60 + sec
    return sec


async def cut_segment(path: str, kind: str, start: float, end: float, detail: str = "low",
                      fps: float = 2.0) -> tuple[str, str]:
    """Вырезать фрагмент ffmpeg'ом во временный файл: видео — сжатый mp4, аудио — mp3."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise VaultError("На сервере нет ffmpeg — фрагмент не вырезать. Установите: apt-get install -y ffmpeg")
    out = os.path.join(media_dir(), "tmp", f"seg-{uuid.uuid4().hex[:12]}" + (".mp4" if kind == "video" else ".mp3"))
    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", path]
    if kind == "video":
        height = 720 if detail == "high" else 480
        fps = max(0.5, min(float(fps or 2), 30.0))
        args += ["-vf", f"scale=-2:{height},fps={fps}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
                 "-c:a", "aac", "-b:a", "64k", out]
        mime = "video/mp4"
    else:
        args += ["-vn", "-c:a", "libmp3lame", "-b:a", "96k", out]
        mime = "audio/mpeg"
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), 600)
    except asyncio.TimeoutError:
        proc.kill()
        raise VaultError("ffmpeg резал фрагмент дольше 10 минут — возьмите отрезок короче")
    if proc.returncode != 0 or not os.path.exists(out):
        raise VaultError("ffmpeg не вырезал фрагмент: " + err.decode(errors="replace")[-300:])
    return out, mime


async def delete_later(uri: str, delay: float = 3600) -> None:
    """Временную копию фрагмента — из бакета через час (модель её уже посмотрела)."""
    await asyncio.sleep(delay)
    await _delete_gcs(uri)
