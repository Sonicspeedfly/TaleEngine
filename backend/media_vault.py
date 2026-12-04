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
  3. после сборки — длительность (ffprobe, если есть) и копия в хранилище
     аккаунта задачи «Чат» — ТЕМ ЖЕ путём, которым уже ходят обычные
     вложения: /v1/files LiteLLM-прокси по модели этого аккаунта (бакет
     файлов аккаунта из config.yaml прокси); файл читается с диска потоком;
  4. модель получает файл ссылкой gs://… на ходу, где он прислан, а в
     следующих ходах — коротким текстовым тегом «Media Vault» (имя, длина,
     размер), а не тем же файлом снова и снова.

Копии по аккаунтам (2.42.0). В сообщении файл записан ссылкой vault://<id>;
перед самым запросом она становится gs:// копии в хранилище ТОГО аккаунта,
которым идёт запрос (gcs_uris[префикс]). Копии нет — файл догружается через
прокси этого аккаунта (ход ждёт до MIRROR_WAIT_S), не успел — модель
получает сжатую ffmpeg-выжимку данными (до INLINE_FALLBACK_MB) или пометку.
Чужих gs:// модели не получают никогда — отсюда и ни одного 403. Своих
бакетов, ключей и подписанных ссылок Vault больше не держит: хранилище —
только то, что настроено на прокси для каждого аккаунта.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import time
import uuid

from backend.config import settings

log = logging.getLogger("taleengine.media_vault")

CHUNK_MB = 8                      # кусок от браузера; ниже лимитов типовых прокси
VIDEO_VAULT_MB = 5                # видео крупнее — через Vault
AUDIO_VAULT_MB = 15               # аудио крупнее — через Vault
_ID_RE = re.compile(r"^[a-f0-9]{16}$")

_tasks: dict[str, asyncio.Task] = {}
_progress: dict[str, float] = {}  # доля загрузки в Google, 0..1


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
        return tag + " — файл был показан тебе целиком в том сообщении, где его прислали; содержимое " \
                     "помни по своему разбору. Нужна точность — вызови media_inspect_segment(media_id, " \
                     "start_offset, end_offset) и пересмотри/переслушай нужный отрезок. Не выдумывай того, " \
                     "чего не разобрал]"
    return tag + " — этот файл тебе НЕ передавался: ты его не видел и " \
                 "не слышал. Не описывай его содержимое; если нужно — попроси прислать снова]"


def is_vault(meta) -> bool:
    return isinstance(meta, dict) and bool(meta.get("media_id")) and valid_id(str(meta.get("media_id")))


# ================================ хранилище аккаунта (через прокси) ================================

MIRROR_WAIT_S = 90               # сколько ход ждёт копию в хранилище своего аккаунта
INLINE_FALLBACK_MB = 15          # сжатая выжимка данными, если копии нет
_copy_sem = asyncio.Semaphore(2)  # одновременных загрузок через прокси


class _Progress:
    """Файл для загрузки: читается кусками с диска, доля отправленного — в _progress."""

    def __init__(self, fh, size: int, key: str):
        self._fh, self._size, self._key = fh, max(1, size), key

    def read(self, n: int = -1):
        data = self._fh.read(n)
        if self._key:
            _progress[self._key] = min(1.0, self._fh.tell() / self._size)
        return data

    def __getattr__(self, name):
        return getattr(self._fh, name)

    def __iter__(self):
        while True:
            chunk = self.read(1024 * 1024)
            if not chunk:
                return
            yield chunk


async def _connection() -> dict:
    from backend.database import AsyncSessionLocal
    from backend.settings_service import get_connection

    async with AsyncSessionLocal() as db:
        return await get_connection(db)


def route_of(prefix: str, connection: dict | None):
    """
    Маршрут к хранилищу аккаунта: модель чата с префиксом аккаунта на прокси —
    у неё в config.yaml прокси свой gcs_bucket_name. None —
    прокси не задан (прямой режим).
    """
    from backend import llm_gateway, media_refs

    conn = connection or {}
    base = llm_gateway.base_name(conn, conn.get("default_model") or settings.DEFAULT_MODEL or "")
    if not base:
        return None
    return media_refs.route_for(None, conn, model=(prefix or "") + base)


def default_prefix(connection: dict | None) -> str:
    """Куда файл грузится сразу после приёма: аккаунт задачи «Чат»."""
    from backend import llm_gateway

    return llm_gateway.task_prefix(connection, "chat")


async def put_file(path: str, mime: str, name: str, prefix: str, connection: dict | None = None,
                   progress_key: str = "") -> dict:
    """
    Файл с диска — в хранилище аккаунта prefix через /v1/files LiteLLM-прокси
    (тот же путь, что у обычных вложений). Ответ — {uri, file_id, alias}.
    """
    from backend import media_refs

    conn = connection if connection is not None else await _connection()
    route = route_of(prefix, conn)
    if route is None:
        raise VaultError("Нет LiteLLM-прокси («Подключение» → адрес прокси) — копию в хранилище "
                         "аккаунта сделать нечем.")
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        resp = await media_refs._create_file(
            route, (name or os.path.basename(path), _Progress(fh, size, progress_key), mime),
            media_refs._upload_timeout(size))
    file_id = str(getattr(resp, "id", "") or "")
    uri = media_refs.decode_file_id(file_id)
    if not media_refs.family_of(uri):
        raise VaultError(f"Прокси не вернул ссылку на копию (id «{file_id[:80]}»): у модели {route.alias} "
                         "в config.yaml прокси не задано хранилище файлов (gcs_bucket_name).")
    return {"uri": uri, "file_id": file_id, "alias": route.alias}


def copies(item) -> dict:
    return dict(item.gcs_uris or {}) if isinstance(item.gcs_uris, dict) else {}


def copy_uri(item, prefix: str) -> str:
    c = copies(item).get(prefix or "")
    return c.get("uri", "") if isinstance(c, dict) and c.get("status") == "ready" else ""


def _task_key(media_id: str, prefix: str) -> str:
    return f"{media_id}|{prefix}"


async def upload_copy(media_id: str, prefix: str, first: bool = False) -> None:
    """Копия файла Vault в хранилище аккаунта prefix (first — первая, сразу после приёма)."""
    from backend import models
    from backend.database import AsyncSessionLocal

    conn = await _connection()
    async with _copy_sem:
        async with AsyncSessionLocal() as db:
            item = await db.get(models.MediaItem, media_id)
            if item is None or item.status != "stored" or copy_uri(item, prefix):
                return
            path, mime, name = item.path, item.mime, item.name
            item.gcs_uris = {**copies(item), prefix: {"status": "uploading"}}
            if first or not item.gcs_status or item.gcs_status == "failed":
                item.gcs_status, item.gcs_error = "uploading", ""
            await db.commit()
        _progress[media_id] = 0.0
        got, error = {}, ""
        try:
            got = await put_file(path, mime, name, prefix, conn, progress_key=media_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            from backend.media_refs import _error_text, _short_error

            error = _short_error(_error_text(exc))[:500] or type(exc).__name__
            log.warning("Vault %s: копия для аккаунта «%s» не удалась: %s", media_id, prefix or "основной", error)
        finally:
            _progress.pop(media_id, None)
        async with AsyncSessionLocal() as db:
            item = await db.get(models.MediaItem, media_id)
            if item is None:
                if got:
                    await _delete_copy(got)   # файл удалили, пока он грузился
                return
            entry = {**got, "status": "ready"} if got else {"status": "failed", "error": error}
            item.gcs_uris = {**copies(item), prefix: entry}
            if item.gcs_status in ("", "uploading", "failed"):
                item.gcs_status = "ready" if got else "failed"
                item.gcs_uri, item.gcs_error = (got.get("uri", ""), "") if got else ("", error)
            await db.commit()


def start_copy(media_id: str, prefix: str, first: bool = False) -> asyncio.Task:
    """Загрузка копии фоном (одна на файл и аккаунт)."""
    key = _task_key(media_id, prefix or "")
    for k in [k for k, t in _tasks.items() if t.done()]:
        _tasks.pop(k, None)
    t = _tasks.get(key)
    if t and not t.done() and t.get_loop() is asyncio.get_running_loop():
        return t
    t = _tasks[key] = asyncio.get_running_loop().create_task(upload_copy(media_id, prefix or "", first))
    return t


def _pending(media_id: str) -> list[asyncio.Task]:
    loop = asyncio.get_running_loop()
    return [t for k, t in _tasks.items() if k.startswith(media_id + "|") and not t.done() and t.get_loop() is loop]


async def wait_ready(media_id: str, timeout: float) -> None:
    pend = _pending(media_id)
    if pend:
        try:
            await asyncio.wait_for(asyncio.shield(asyncio.gather(*pend, return_exceptions=True)), timeout)
        except asyncio.TimeoutError:
            pass


async def stage(path: str, kind: str, mime: str, name: str, session_id: int, prefix: str, *,
                duration_ms: int | None = None, wait: float = MIRROR_WAIT_S) -> dict:
    """
    Готовый файл сервера (выход Студии, фрагмент для media_inspect_segment) —
    в Vault: переносится в data/media, получает строку MediaItem и копию в
    хранилище аккаунта prefix (ход ждёт её до wait секунд). Ответ — media_id,
    ссылка vault://<id> для модели и ошибка копии, если была. kind="segment" —
    временный файл: уборка удалит его через час.
    """
    from backend import models
    from backend.database import AsyncSessionLocal

    mid = new_id()
    final = final_path(mid, name)
    await asyncio.to_thread(os.replace, path, final)
    size = os.path.getsize(final)
    async with AsyncSessionLocal() as db:
        db.add(models.MediaItem(id=mid, session_id=session_id, owner_id=0, kind=kind, mime=mime, name=name,
                                size=size, received=size, path=final, status="stored", duration_ms=duration_ms))
        await db.commit()
    task = start_copy(mid, prefix, first=True)
    try:
        await asyncio.wait_for(asyncio.shield(task), wait)
    except asyncio.TimeoutError:
        pass   # грузится дальше фоном; модель получит копию или выжимку при запросе
    except Exception:  # noqa: BLE001 — ошибка записана в строке
        pass
    async with AsyncSessionLocal() as db:
        row = await db.get(models.MediaItem, mid)
        err = ((copies(row).get(prefix) or {}).get("error") or "") if row is not None else ""
    return {"media_id": mid, "uri": VAULT_SCHEME + mid, "size": size, "error": err}


def serialize(item) -> dict:
    return {
        "media_id": item.id, "type": item.kind, "mime": item.mime, "name": item.name,
        "size": item.size, "received": item.received, "status": item.status,
        "duration_ms": item.duration_ms, "gcs_status": item.gcs_status,
        "gcs_progress": _progress.get(item.id), "gcs_error": item.gcs_error,
        # Копии по аккаунтам: префикс → статус (без ссылок — они нужны только модели).
        "copies": {k: (v or {}).get("status", "") for k, v in copies(item).items()},
        "tokens": estimate_tokens(item.kind, item.duration_ms, item.size),
    }


VAULT_SCHEME = "vault://"


def meta_of(item) -> dict:
    """
    Мета вложения сообщения для файла Vault (вместо blob_id). uri — ссылка
    vault://<id>: какой копией (какого аккаунта) она станет, решается при
    самом запросе (resolve_refs) — по аккаунту модели, которая его получит.
    """
    meta = {"type": item.kind if item.kind in ("video", "audio", "image") else "document",
            "mime": item.mime, "name": item.name, "size": item.size, "media_id": item.id,
            "duration_ms": item.duration_ms}
    if item.status == "stored":
        meta["uri"] = VAULT_SCHEME + item.id
    return meta


def now() -> float:
    return time.time()


# ================================ доставка модели ================================

def model_account(model: str, connection: dict | None) -> str:
    """Префикс аккаунта модели: явный в имени или активный аккаунт подключения."""
    name = (model or "").strip()
    if name.startswith("litellm_proxy/"):
        name = name[len("litellm_proxy/"):]
    prefixes = [str(a.get("prefix") or "").strip() for a in (connection or {}).get("accounts") or []
                if isinstance(a, dict)]
    hit = next((p for p in sorted(prefixes, key=len, reverse=True) if p and name.startswith(p)), None)
    if hit is not None:
        return hit
    from backend.llm_gateway import account_prefix

    return account_prefix(connection)


_LEGACY_RE = re.compile(r"^gs://[^/]+/te-vault/([a-f0-9]{16})(?:\.[a-z0-9]{1,6})?$")


def vault_ref_id(block) -> str:
    """id файла Vault в блоке запроса: vault://<id> или старая ссылка gs://…/te-vault/<id>.ext."""
    if not isinstance(block, dict) or block.get("type") != "image_url":
        return ""
    url = str((block.get("image_url") or {}).get("url") or "")
    if url.startswith(VAULT_SCHEME):
        mid = url[len(VAULT_SCHEME):]
        return mid if valid_id(mid) else ""
    m = _LEGACY_RE.match(url)
    return m.group(1) if m else ""


def has_vault_refs(messages) -> bool:
    return any(isinstance(m, dict) and isinstance(m.get("content"), list)
               and any(vault_ref_id(b) for b in m["content"]) for m in messages or [])


def _note(name: str, why: str) -> dict:
    return {"type": "text", "text": f"[Файл «{name or 'файл'}» модели не передан: {why}. "
                                    "Скажи об этом пользователю и не описывай файл по догадке.]"}


async def compressed_extract(path: str, kind: str, duration_ms: int | None,
                             limit_mb: float = INLINE_FALLBACK_MB) -> tuple[str, str] | None:
    """
    Сжатая выжимка для запасной передачи данными: видео — 360p, 1 кадр/с,
    битрейт под лимит по длительности; аудио — mp3 моно. Не влезла — None.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not path or not os.path.exists(path):
        return None
    sec = max(1.0, (duration_ms or 0) / 1000 or 60.0)
    budget_kbps = int(limit_mb * 8 * 1024 * 0.92 / sec)   # всё, что влезает в лимит
    out = os.path.join(media_dir(), "tmp", f"fb-{uuid.uuid4().hex[:12]}" + (".mp4" if kind == "video" else ".mp3"))
    if kind == "video":
        audio_k = 24 if budget_kbps < 120 else 48
        video_k = budget_kbps - audio_k
        if video_k < 20:
            return None   # слишком длинное — выжимка всё равно не влезет
        args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", path,
                "-vf", "scale=-2:360,fps=1", "-c:v", "libx264", "-preset", "veryfast",
                "-b:v", f"{video_k}k", "-maxrate", f"{video_k}k", "-bufsize", f"{video_k * 2}k",
                "-c:a", "aac", "-ac", "1", "-b:a", f"{audio_k}k", out]
        mime = "video/mp4"
    else:
        ak = max(16, min(64, budget_kbps))
        if budget_kbps < 16:
            return None
        args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", path, "-vn", "-ac", "1",
                "-c:a", "libmp3lame", "-b:a", f"{ak}k", out]
        mime = "audio/mpeg"
    try:
        proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
        try:
            await asyncio.wait_for(proc.communicate(), 300)
        except asyncio.TimeoutError:
            proc.kill()
            return None
        if proc.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) > limit_mb * 1024 * 1024:
            return None
        with open(out, "rb") as fh:
            data = fh.read()
        import base64

        return mime, base64.b64encode(data).decode()
    finally:
        try:
            os.remove(out)
        except OSError:
            pass


async def _deliver(item, prefix: str, wait: float) -> list[dict]:
    """Блоки запроса для файла Vault модели аккаунта prefix."""
    from backend.media_refs import ref_block

    name = item.name if item is not None else "файл"
    if item is None or item.status != "stored" or not item.path or not os.path.exists(item.path):
        return [_note(name, "файл удалён с сервера")]
    uri = copy_uri(item, prefix)
    if not uri and wait > 0:
        # Копии в хранилище этого аккаунта ещё нет — догружаем через его прокси.
        task = start_copy(item.id, prefix)
        try:
            await asyncio.wait_for(asyncio.shield(task), wait)
        except asyncio.TimeoutError:
            pass
        except Exception:  # noqa: BLE001 — ошибка уже записана в gcs_uris
            pass
        from backend import models
        from backend.database import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            fresh = await db.get(models.MediaItem, item.id)
            uri = copy_uri(fresh, prefix) if fresh is not None else ""
    if uri:
        return [ref_block(uri, item.mime or "video/mp4")]
    # Запасной путь: сжатая выжимка данными — ход не стоит из-за хранилища.
    kind = "video" if (item.kind == "video" or (item.mime or "").startswith("video/")) else "audio"
    got = await compressed_extract(item.path, kind, item.duration_ms)
    if got:
        mime, b64 = got
        log.info("Vault %s: копии для аккаунта «%s» нет — выжимка данными", item.id, prefix or "основной")
        note = {"type": "text", "text": f"[«{item.name or 'файл'}» передан сжатой выжимкой (низкое разрешение, "
                                        "1 кадр/с): мелкие детали могут быть не видны]"}
        if kind == "video":
            return [note, {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}", "format": mime}}]
        return [note, {"type": "input_audio", "input_audio": {"data": b64, "format": "mp3"}}]
    err = ((copies(item).get(prefix) or {}).get("error") or "")[:200]
    return [_note(name, "копия в хранилище аккаунта не готова" + (f" ({err})" if err else ""))]


async def resolve_refs(messages, model: str, connection: dict | None, wait: float | None = None):
    """
    Ссылки vault:// в запросе → gs:// копии в хранилище аккаунта ЭТОЙ модели
    (догрузка, если её нет; иначе выжимка или пометка). Исходный список не
    меняется; без файлов Vault — тот же список.
    """
    if not has_vault_refs(messages):
        return messages
    from backend import models
    from backend.database import AsyncSessionLocal

    prefix = model_account(model, connection)
    ids = {vault_ref_id(b) for m in messages if isinstance(m, dict) and isinstance(m.get("content"), list)
           for b in m["content"]} - {""}
    async with AsyncSessionLocal() as db:
        items = {i: await db.get(models.MediaItem, i) for i in ids}
    wait = MIRROR_WAIT_S if wait is None else wait
    got = dict(zip(ids, await asyncio.gather(*(_deliver(items[i], prefix, wait) for i in ids))))
    out = []
    for m in messages:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list) and any(vault_ref_id(b) for b in c):
            blocks = []
            for b in c:
                mid = vault_ref_id(b)
                blocks.extend(got[mid] if mid else [b])
            m = {**m, "content": blocks}
        out.append(m)
    return out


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
        conn = await _connection()
        prefix = default_prefix(conn)
        async with AsyncSessionLocal() as db:
            ids = (await db.execute(select(models.MediaItem.id).where(
                models.MediaItem.status == "stored",
                models.MediaItem.gcs_status.in_(["", "uploading"])))).scalars().all()
            for item in (await db.execute(select(models.MediaItem).where(
                    models.MediaItem.id.in_(ids)))).scalars().all():
                item.gcs_status = ""
                # Копии, оборванные перезапуском, — заново (по требованию хода).
                item.gcs_uris = {k: v for k, v in copies(item).items() if (v or {}).get("status") == "ready"}
            await db.commit()
        for mid in ids:
            start_copy(mid, prefix, first=True)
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
            elif item.kind == "segment":
                # Временный фрагмент или копия для проверки (2.42.0): модель его
                # уже посмотрела — через час убираем вместе с копиями в хранилищах.
                stale = age > 3600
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
            if not stale or _pending(item.id):
                continue
            for c in copies(item).values():
                if isinstance(c, dict) and c.get("file_id"):
                    await _delete_copy(c)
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


async def _delete_copy(copy: dict) -> None:
    """Удалить копию из хранилища аккаунта — через тот же прокси, что её загрузил."""
    from backend import media_refs

    try:
        conn = await _connection()
        route = media_refs.route_for(None, conn, model=copy.get("alias") or "")
        if route is not None and copy.get("file_id"):
            await media_refs._delete_remote(route, copy["file_id"])
    except Exception:  # noqa: BLE001 — не удалилось сейчас — останется в хранилище
        log.info("Vault: копию %s удалить не удалось", copy.get("uri"))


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


async def delete_later(copy: dict, delay: float = 3600) -> None:
    """Временную копию (фрагмент, проверка) — из хранилища через час: модель её уже посмотрела."""
    await asyncio.sleep(delay)
    await _delete_copy(copy)
