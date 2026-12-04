"""
Главный модуль веб-сервера (FastAPI).

Отвечает за:
  * REST API (персонажи, сессии, сообщения, память Horae, персоны, пресеты,
    настройки подключения к LiteLLM);
  * импорт карточек персонажей (PNG / JSON в формате SillyTavern);
  * стриминг ответов LLM по WebSocket (основной канал) и SSE (резерв/реконнект);
  * раздачу самого веб-интерфейса (статические файлы из ../frontend).

Архитектура «тонкого клиента»: браузер только отправляет текст и слушает токены.
Все запросы к LLM идут с сервера в LiteLLM-прокси (адрес настраивается в UI).

Запуск:  uvicorn backend.main:app --host 0.0.0.0 --port 8000
"""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
import urllib.parse
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone as _tz
from pathlib import Path

import httpx
from fastapi import (
    Body,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete as sql_delete
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from starlette.middleware.base import BaseHTTPMiddleware

from fastapi import Header, Request

from backend import (
    accounts,
    admin_service,
    debug_log,
    diary,
    direct,
    drafts,
    gcp_billing,
    group_chat,
    horae_api,
    images,
    horae_engine,
    horae_state,
    horae_tasks,
    knowledge,
    llm_gateway,
    media_refs,
    media_vault,
    canvas_docs,
    chat_tools,
    memory_service,
    messenger,
    models,
    native_io,
    speech,
    telegram_runtime,
    turn_events,
    usage_stats,
    user_memory,
)
from backend.attachments import (
    att_cache_clear,
    att_cache_get,
    att_cache_put,
    attachment_data,
    copy_attachments,
    delete_message_blobs,
    hydrate_export_attachments,
    store_attachments,
)
from backend.characters import (
    build_character_book,
    decode_png_card,
    extract_horae_entries,
    parse_character_json,
    parse_character_png,
)
from backend.chat_import import parse_sillytavern_chat
from backend.config import settings
from backend.database import AsyncSessionLocal, get_session, init_db
from backend.generation import generation_manager
from backend.horae_memory import build_context_from_db, messages_to_history_db
from backend.llm_gateway import (
    _attachment_data_uri,
    account_prefix,
    build_user_content,
    complete,
    generate_image,
    generate_image_chat,
    stream_completion,
)
from backend.horae_memory import _is_image
from backend.schemas import (
    AttachmentIn,
    CharacterCreate,
    CharacterRead,
    CharacterUpdate,
    ConnectionSettings,
    DraftIn,
    GcpBillingSettings,
    GenerationParams,
    HoraeEntryCreate,
    HoraeEntryListed,
    HoraeEntryRead,
    GroupCreate,
    HoraeEntryUpdate,
    ImagePrompt,
    MemoryRebuildIn,
    MessageEdit,
    PersonaBase,
    PersonaRead,
    PresetBase,
    PresetRead,
    SessionFork,
    SessionUpdate,
    WSContinue,
    WSRegenerate,
    WSUserMessage,
)
from backend.settings_service import (
    fetch_proxy_models,
    get_connection,
    set_connection,
)


# Фоновые задачи процесса (авто-сводка Horae и т.п.): регистрируем, чтобы при
# остановке приложения корректно их погасить — брошенная на полпути задача
# оставляет незакрытую транзакцию SQLite («database is locked»).
_bg_tasks: set = set()


def _spawn_bg(coro) -> None:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


async def _migrate_kb_pdfs() -> None:
    """
    Одноразово: PDF в базе знаний, загруженные ДО извлечения текста, переводим из
    тяжёлого файла (blob, шлётся каждый ход) в дешёвый текст. Так у уже собранных
    баз знаний перестаёт раздуваться каждый запрос (и уходят ошибки [Errno 5]).
    """
    from backend.attachments import load_blob
    from backend.document_service import _decode, extract_pdf_text

    try:
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(
                select(models.KnowledgeFile).where(
                    models.KnowledgeFile.blob_id.is_not(None),
                    (models.KnowledgeFile.content == "") | (models.KnowledgeFile.content.is_(None)),
                )
            )).scalars().all()
            for kf in rows:
                if not (kf.mime or "").lower().startswith("application/pdf") and \
                   not (kf.name or "").lower().endswith(".pdf"):
                    continue
                data = await load_blob(db, kf.blob_id)
                if not data:
                    continue
                text = extract_pdf_text(_decode(data))
                if not text:
                    continue
                kf.content = f"[Документ «{kf.name}» — содержимое ниже]\n\n{text}"[:200_000]
                await db.execute(sql_delete(models.AttachmentBlob).where(models.AttachmentBlob.id == kf.blob_id))
                kf.blob_id = None
            await db.commit()
    except Exception:  # noqa: BLE001 — миграция не должна мешать старту
        logger.exception("Миграция PDF базы знаний не удалась")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()  # создаём/мигрируем таблицы при старте
    await _migrate_kb_pdfs()  # PDF базы знаний -> текст (разово, чинит раздутые запросы)
    async with AsyncSessionLocal() as db:
        await admin_service.load_caches(db)  # код доступа, пароль админа, настройки TG
        # Файлы для модели ссылкой: результаты проверок хранилища прокси и
        # подключение (для уборки копий удалённых файлов), затем фоновый загрузчик.
        try:
            await media_refs.load_caps(db)
            media_refs.remember_connection(await get_connection(db))
        except Exception:  # noqa: BLE001 — без ссылок всё работает как раньше
            logger.exception("Не удалось загрузить состояние хранилища файлов")
    media_refs.uploader.start()
    # Media Vault: копии в Google, прерванные перезапуском, — заново; брошенные
    # загрузки и файлы удалённых сообщений — с диска и из бакета (2.32.0).
    try:
        await media_vault.load_settings()   # настройки Vault из базы (2.41.0)
    except Exception:  # noqa: BLE001 — без них Vault работает на начальных значениях
        logging.getLogger("aichat").exception("Vault: настройки не прочитались")
    media_vault.start_background()
    # Сжатые копии аватарок и фонов, которых ещё нет (база из прошлых версий) —
    # фоном, по одной: до их готовности списки отдают исходники, как раньше.
    _spawn_bg(images.backfill())
    # Автозапуск Telegram-бота, если он включён в админке, задан токен И не
    # запрещён через TELEGRAM_AUTOSTART (защита от двойного polling — Conflict 409,
    # когда второй/тестовый инстанс делит БД с боевым сервером).
    tg = admin_service.telegram_cache()
    if settings.TELEGRAM_AUTOSTART and tg.get("enabled") and tg.get("token"):
        try:
            await telegram_runtime.start()
        except Exception:  # noqa: BLE001 — не мешаем старту веб-сервера
            pass
    yield
    # Идущие ответы: останавливаем стрим (уже написанное сохранится) и даём
    # сохранению закончиться — иначе asyncio.run отменил бы и саму запись.
    running = generation_manager.active_jobs()
    for job in running:
        generation_manager.cancel(job.job_id)
    if running:
        await asyncio.gather(*(generation_manager.wait_done(j, 8) for j in running),
                             return_exceptions=True)
    await media_refs.uploader.stop()
    await media_vault.stop_background()
    await telegram_runtime.stop()
    # Даём фоновым задачам дозавершиться (обычно это быстрые чтения БД);
    # зависших — отменяем. Резкая отмена посреди SQL-запроса опасна, поэтому
    # сначала мягкое ожидание.
    if _bg_tasks:
        _done, pending = await asyncio.wait(list(_bg_tasks), timeout=8)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


# Журнал приложения (aichat.*): раньше обработчика не было вовсе, и в journalctl
# доходили только предупреждения и ошибки (через «последний шанс» logging).
# Теперь и информационные строки — в первую очередь замер каждого хода
# (generation._log_timing): по ним видно, где ушло время.
_app_log = logging.getLogger("aichat")
if not _app_log.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    _app_log.addHandler(_h)
    _app_log.setLevel(logging.INFO)

app = FastAPI(title=settings.APP_NAME, lifespan=lifespan)


@app.exception_handler(Exception)
async def _unhandled_error(request: Request, exc: Exception):
    """
    Непойманная ошибка: в ответе — её вид и короткий текст (2.24.0). Раньше
    страница показывала голое «500», и причину можно было узнать только из
    журнала сервера. «База занята» — отдельным понятным текстом: это не
    поломка, а долгая запись рядом (повтор через минуту обычно проходит).
    Полный traceback по-прежнему уходит в журнал (Starlette после ответа
    пробрасывает ошибку дальше, и её пишет uvicorn).
    """
    # Ошибка базы — только текст драйвера: str() у SQLAlchemy несёт сам запрос
    # с параметрами (там бывают ключи и пароли). Остальное — без адресов и
    # ключей: текст увидит любой пользователь страницы.
    from sqlalchemy.exc import DBAPIError

    text = str(exc.orig) if isinstance(exc, DBAPIError) and exc.orig is not None else str(exc)
    if "database is locked" in text:
        msg = "База занята другой долгой записью — повторите через минуту"
    else:
        text = re.sub(r"https?://\S+", "[адрес]", text.splitlines()[0] if text else "")
        text = re.sub(r"\b(sk|AIza|ya29)[\w.-]{6,}", "[ключ]", text)
        msg = f"Ошибка сервера: {type(exc).__name__}: {text[:200]}"
    return JSONResponse({"detail": msg}, status_code=500)

# Открытые пути (не требуют авторизации): здоровье, вход, регистрация, статус.
_OPEN_PATHS = {
    "/api/health",
    "/api/auth/status",
    "/api/auth/login",
    "/api/auth/admin",
    "/api/auth/register",
    "/api/auth/login_user",
}


class AccessMiddleware(BaseHTTPMiddleware):
    """
    Два режима доступа:
      * РЕЖИМ АККАУНТОВ (security.accounts_enabled): /api/* требуют X-User-Token
        (валидного пользователя); /api/admin/* — роль admin (или X-Admin-Password).
      * РЕЖИМ КОНТРОЛЯ ДОСТУПА (по умолчанию): /api/* требуют X-Access-Code,
        /api/admin/* — X-Admin-Password (если заданы; пусто = открыто).
    """

    async def dispatch(self, request, call_next):
        path = request.url.path
        # /api/media/pub/… — временные подписанные ссылки на файлы Vault для
        # моделей (2.41.0): доступ проверяет подпись, а не вход.
        if not (path.startswith("/api/") and path not in _OPEN_PATHS) or path.startswith("/api/media/pub/"):
            return await call_next(request)

        sec = admin_service.security_cache()
        is_admin_path = path.startswith("/api/admin/")

        if sec.get("accounts_enabled"):
            # Токен из заголовка ИЛИ из query (?token=) — второе нужно для <img>/<audio>,
            # которые не умеют слать заголовки (лениво подгружаемые вложения).
            token = request.headers.get("X-User-Token", "") or request.query_params.get("token", "")
            async with AsyncSessionLocal() as db:
                user = await accounts.user_from_token(db, token)
            if user is None:
                return JSONResponse({"detail": "Требуется вход"}, status_code=401)
            if is_admin_path and user.role != "admin":
                ap = sec.get("admin_password") or ""
                if not (ap and request.headers.get("X-Admin-Password", "") == ap):
                    return JSONResponse({"detail": "Только администратор"}, status_code=403)
            return await call_next(request)

        # Режим контроля доступа (как раньше).
        if is_admin_path:
            ap = sec.get("admin_password") or ""
            if ap and request.headers.get("X-Admin-Password", "") != ap:
                return JSONResponse({"detail": "Требуется пароль администратора"}, status_code=403)
        else:
            code = sec.get("access_code") or ""
            if code:
                ap = sec.get("admin_password") or ""
                adm = request.headers.get("X-Admin-Password", "")
                # Код из заголовка ИЛИ из query (?access_code=) — для <img>/<audio>.
                given = request.headers.get("X-Access-Code", "") or request.query_params.get("access_code", "")
                if given != code and not (ap and adm == ap):
                    return JSONResponse({"detail": "Требуется код доступа"}, status_code=401)
        return await call_next(request)


async def current_user(
    request: Request,
    x_user_token: str | None = Header(default=None),
    db: AsyncSession = Depends(get_session),
):
    """
    Текущий пользователь (или None, если режим аккаунтов выключен / не вошёл).
    Токен — из заголовка или ?token=, как его принимает AccessMiddleware: иначе
    запрос с токеном в адресе проходил middleware, а здесь становился «никем»
    (None = полный доступ режима без аккаунтов).
    """
    if not admin_service.security_cache().get("accounts_enabled"):
        debug_log.set_owner(None)
        return None
    u = await accounts.user_from_token(db, x_user_token or request.query_params.get("token", ""))
    # Помечаем контекст владельцем ЗДЕСЬ: это единственное место, через которое
    # проходит опознание на всех HTTP-путях. Фоновые задачи генерации создаются
    # уже внутри запроса и наследуют пометку вместе с контекстом, поэтому
    # протаскивать owner_id через llm_gateway не нужно (см. debug_log).
    debug_log.set_owner(getattr(u, "id", None))
    return u


class StaticCacheMiddleware(BaseHTTPMiddleware):
    """
    Кэширование веб-интерфейса.

    БЫЛО: `no-store` на всё подряд — чтобы обновления применялись сразу, без
    хард-рефреша. Цель верная, средство слишком грубое: браузер не кэшировал
    НИЧЕГО, и каждый заход заново тянул ~266 КБ (app.js + styles.css). На мобильном
    интернете это и есть та самая долгая загрузка.

    СТАЛО: адрес файла версионируется хэшем его содержимого (`/app.js?v=abc123`,
    подставляется в index.html, см. serve_index). Тогда:
      * файл не менялся -> адрес прежний -> берётся из кэша мгновенно, сеть не нужна;
      * файл изменился  -> адрес другой  -> браузер обязан скачать новый.
    Хард-рефреш по-прежнему не нужен, потому что сам index.html не кэшируется.
    """

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/api") or path.startswith("/ws"):
            return response
        if request.query_params.get("v"):
            # Версионированный адрес: содержимое по нему уже никогда не изменится.
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            # index.html и всё без версии — перепроверять каждый раз. Это дёшево:
            # при совпадении ETag сервер ответит 304 без тела.
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


class BasicAuthMiddleware(BaseHTTPMiddleware):
    """
    HTTP Basic Auth — самый внешний барьер: браузер показывает системное окно
    «Войдите в систему» ещё ДО загрузки приложения. Включается в админке
    (security.basic_auth.enabled + логин/пароль). Это защита поверх внутреннего
    входа (код доступа / аккаунты), а не вместо него.

    WebSocket (/ws) исключаем: браузерный WebSocket не умеет проходить Basic-Auth
    запрос, а у /ws своя авторизация (?token=/?code=). /api/health тоже открыт
    (его опрашивает start.bat при запуске).
    """

    _EXEMPT_PREFIXES = ("/ws",)
    _EXEMPT_PATHS = {"/api/health"}

    async def dispatch(self, request, call_next):
        ba = admin_service.security_cache().get("basic_auth") or {}
        if ba.get("enabled") and ba.get("username"):
            path = request.url.path
            exempt = path in self._EXEMPT_PATHS or path.startswith(self._EXEMPT_PREFIXES)
            if not exempt and not _check_basic_auth(request, ba):
                return JSONResponse(
                    {"detail": "Требуется авторизация"},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="AiChat SSF"'},
                )
        return await call_next(request)


def _check_basic_auth(request, ba: dict) -> bool:
    """Проверка заголовка Authorization: Basic <base64(user:pass)> (constant-time)."""
    header = request.headers.get("Authorization", "")
    if not header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:]).decode("utf-8")
    except Exception:  # noqa: BLE001 — любой битый заголовок = не авторизован
        return False
    user, _, pwd = decoded.partition(":")
    ok_user = hmac.compare_digest(user, str(ba.get("username", "")))
    ok_pass = hmac.compare_digest(pwd, str(ba.get("password", "")))
    return ok_user and ok_pass


app.add_middleware(StaticCacheMiddleware)
# Сжатие: app.js + styles.css это ~266 КБ текста, gzip ужимает их до ~69 КБ
# (в 3.8 раза). Главный выигрыш при первом заходе и на мобильном интернете.
# minimum_size — мелкие JSON-ответы API жать смысла нет, только тратить CPU.
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(AccessMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Добавляем ПОСЛЕДНИМ -> Starlette делает его самым внешним (срабатывает первым).
app.add_middleware(BasicAuthMiddleware)


def _effective_model(params, connection: dict) -> str:
    """Какая модель реально пойдёт в запрос (для записи в model_used)."""
    if params and params.model:
        return params.model
    return connection.get("default_model") or settings.DEFAULT_MODEL


def _ctx_budget(params) -> int:
    """
    Окно контекста («память» диалога): значение из UI (params.context_tokens)
    важнее дефолта из .env. Управляет тем, сколько истории видит модель.
    """
    if params and params.context_tokens:
        return max(1000, int(params.context_tokens))
    return settings.CONTEXT_TOKEN_BUDGET


def _kb_chars(params) -> int | None:
    """Потолок текста базы знаний в контексте (символы). 0/None — дефолт из .env."""
    if params and params.knowledge_chars is not None:
        return params.knowledge_chars
    return settings.KNOWLEDGE_TEXT_CHARS


# ==================== АВТО-СВОДКА СЮЖЕТА (память Horae) ====================
# Фоновая задача после каждого хода сворачивает вышедшую из окна переписку в
# мастер-снимок — запись Horae «📜 Память чата (авто)» (always_on): даже когда
# старая история выпадает из окна контекста, её суть остаётся видимой модели.
# Это и есть «долгая память» чата. Сам движок — backend/memory_service.py
# (поверх ядра hierarchical_memory); здесь — тонкие обёртки и прежние имена,
# на которые опираются остальной код и тесты.
_AUTO_SUMMARY_MARK = memory_service.AUTO_SUMMARY_MARK
_AUTO_SUMMARY_TITLE = memory_service.AUTO_SUMMARY_TITLE
_summary_last_id = memory_service.summary_last_id
_int_or_zero = memory_service.int_or_zero
_clamp_summary_pointer = memory_service.clamp_summary_pointer
_adopt_summary = memory_service.adopt_summary
_ui_flag = memory_service.ui_flag
_SUMMARY_CHUNK_CHARS = settings.MEMORY_BATCH_CHARS         # потолок пакета в символах
_SUMMARY_MAX_CHUNKS = settings.MEMORY_MAX_BATCHES_PER_TURN  # пакетов за ход: бэклог догоняется за несколько ходов
_summary_running = memory_service._busy  # чаты, где прогон памяти идёт прямо сейчас

logger = logging.getLogger("aichat.summary")


def _memory_deps() -> memory_service.MemoryDeps:
    """
    complete и get_connection для сервиса памяти — с поздним связыванием:
    лямбды берут глобалы main в момент вызова, поэтому
    patch("backend.main.complete") в тестах действует и на сервис.
    """
    return memory_service.MemoryDeps(
        complete=lambda *a, **k: complete(*a, **k),
        get_connection=lambda db: get_connection(db),
    )


async def _maybe_update_summary(session_id: int) -> None:
    """
    Фоновое обновление памяти чата: мастер-снимок + атомарные факты.
    Любая ошибка здесь не роняет ход.

    Бэклог режется на пакеты, и указатель двигается только за тем, что модель
    действительно видела. За ход — не больше _SUMMARY_MAX_CHUNKS пакетов:
    большой бэклог (импорт) догоняется за несколько ходов, а целиком — кнопкой
    «Догнать»/«Пересобрать» во вкладке «Память». Ошибку прохода сервис
    записывает в meta.last_error (её видно во вкладке), и следующие ходы
    ждут паузу, а не повторяют платный провал на каждом ходу.
    """
    if memory_service.is_busy(session_id):
        return  # идёт задание или прошлый проход — второй посчитал бы те же сообщения
    try:
        await memory_service.run_incremental(
            session_id, _memory_deps(), max_batches=_SUMMARY_MAX_CHUNKS)
    except Exception:  # noqa: BLE001 — фоновая задача не должна ничего ронять
        logger.exception("Авто-сводка чата %s не обновилась", session_id)
    try:
        # Отдельно от сводки: векторы нужны и при выключенной авто-сводке, и
        # сбой сводки не должен останавливать их досчёт.
        await _backfill_fact_vectors(session_id)
    except Exception:  # noqa: BLE001
        logger.exception("Векторы фактов чата %s не досчитались", session_id)


async def _summary_pass(session_id: int) -> bool:
    """
    Один пакет памяти. True — пакет записан и в бэклоге ещё что-то осталось.

    Остаток берётся из прогресса ядра (total − processed после пакета — это
    DbBatchSource.pending()), а не из статуса прогона: при max_batches=1 ядро
    ставит «limit» и тогда, когда бэклог уже пуст.
    """
    left: list[int] = []
    result = await memory_service.run_incremental(
        session_id, _memory_deps(), max_batches=1,
        on_progress=lambda p: left.append(p.total - p.processed))
    return bool(result and result.batches and left and left[-1] > 0)


# Чаты, где досчёт векторов фактов идёт прямо сейчас. ПОЧЕМУ отдельно от
# занятости памяти (_summary_running): досчёт идёт ПОСЛЕ прохода памяти, когда
# замок чата уже отпущен, — иначе долгий досчёт держал бы и сжатие. Но тогда
# ничто не мешало следующему ходу запустить второй досчёт тех же фактов: после
# смены модели эмбеддингов это до сотен платных векторов, посчитанных дважды.
_backfill_running: set[int] = set()


async def _backfill_fact_vectors(session_id: int) -> None:
    """
    Досчёт векторов старых фактов после каждого хода, а не раз в проход сводки.

    Эмбеддинги включили или сменили модель — старые факты чата получают векторы
    новой модели. Пока досчёт не кончился, поиск идёт по словам (см.
    horae_recall.recall), поэтому тянуть его на сотни сообщений нельзя.
    Один досчёт на чат за раз (_backfill_running): пока идёт первый, второй
    ход досчёт пропускает — остаток доделает следующий.
    """
    from backend import horae_recall

    # Проверка и отметка — до первого await: иначе два хода оба прошли бы её.
    if session_id in _backfill_running:
        return
    _backfill_running.add(session_id)
    try:
        async with AsyncSessionLocal() as db:
            ui = await db.get(models.AppSetting, "ui")
            if not _ui_flag(ui, "horae_facts"):
                return
            connection = await get_connection(db)
            await horae_recall.backfill_all(db, session_id, connection)
    finally:
        _backfill_running.discard(session_id)


# ---- Колбэки сохранения ответа ассистента (после завершения генерации) ----
# model_override приходит от менеджера генерации, если ответ дала ЗАПАСНАЯ модель.
# Возвращают id сохранённого сообщения (None — сохранять было некуда): менеджер
# кладёт его в 'done' и в уведомление «Ответ готов».
def _make_persist_new(model_used: str):
    """Создаёт НОВОЕ сообщение ассистента (первый свайп = сам ответ)."""

    async def cb(session_id: int, content: str, model_override: str | None = None) -> int | None:
        async with AsyncSessionLocal() as db:
            # Чат удалили, пока шёл ответ: SQLite отдаст его id новому чату, и
            # ответ «сироты» всплыл бы там.
            if await db.get(models.ChatSession, session_id) is None:
                return None
            # Служебные теги Horae — из текста в мету (в чате и истории их нет).
            clean, meta = await horae_engine.split_reply(db, session_id, content)
            msg = models.Message(
                session_id=session_id,
                role="assistant",
                content=clean,
                swipes=[clean],
                active_swipe=0,
                model_used=model_override or model_used,
                horae=horae_engine.with_meta(None, 0, meta) if meta else None,
            )
            db.add(msg)
            # Картинки, нарисованные инструментом в этом ответе (2.34.0), — вложениями ответа.
            tc = chat_tools.current()
            if tc is not None and tc.images:
                await db.flush()
                msg.attachments = await store_attachments(db, msg.id, [
                    AttachmentIn(type="image", data=im["data"], mime=im["mime"], name=im["name"])
                    for im in tc.images if str(im.get("data") or "").startswith("data:")])
            if tc is not None and tc.media:
                # Ролики, музыка и монтаж студии (2.36.0) — файлы Vault в ответе (плеер, скачать).
                vault_metas = [media_vault.meta_of(it) for mid in dict.fromkeys(tc.media)
                               if (it := await db.get(models.MediaItem, mid)) is not None]
                msg.attachments = list(msg.attachments or []) + vault_metas
            if tc is not None and tc.canvas_touched:
                # Документ, который модель открыла/правила в этом ответе (2.40.0), —
                # плашкой под ответом: по клику открывается Canvas.
                msg.canvas_id = tc.canvas_touched[-1]
                msg.address = "doc"   # обычный ответ со ссылкой на документ: свайпы и ↻ остаются
            await db.commit()
            message_id = msg.id
        # Ход завершён — возможно, пора освежить авто-сводку (фоном, не ждём).
        _spawn_bg(_maybe_update_summary(session_id))
        _spawn_bg(horae_tasks.after_turn(session_id, [message_id]))
        if user_memory.schedule(session_id):
            _spawn_bg(user_memory.maybe_update(session_id))
        # Дневник персонажа (2.28.0): напоминание в ответе и разбор дня — фоном.
        if settings.DIARY:
            _spawn_bg(diary.after_turn(session_id))
        return message_id

    return cb


def _make_persist_swipe(message_id: int, model_used: str):
    """Добавляет новый вариант (свайп) к существующему ответу ассистента."""

    async def cb(session_id: int, content: str, model_override: str | None = None) -> int | None:
        async with AsyncSessionLocal() as db:
            msg = await db.get(models.Message, message_id)
            # Ответ удалили, пока шёл новый вариант; id мог уже достаться
            # другому сообщению (SQLite переиспользует id) — чужое не трогаем.
            if not msg or msg.session_id != session_id or msg.role != "assistant":
                return None
            clean, meta = await horae_engine.split_reply(db, session_id, content)
            swipes = list(msg.swipes or [])
            swipes.append(clean)
            msg.swipes = swipes
            msg.active_swipe = len(swipes) - 1
            msg.content = clean
            msg.model_used = model_override or model_used
            # У каждого свайпа своя мета Horae: переключение варианта ответа
            # переключает и состояние сюжета.
            msg.horae = horae_engine.with_appended_meta(msg.horae, len(swipes), meta)
            await db.commit()
        _spawn_bg(horae_tasks.after_turn(session_id, [message_id]))
        return message_id

    return cb


def _make_persist_continue(message_id: int, model_used: str):
    """Дописывает сгенерированный текст В КОНЕЦ существующего ответа (функция «Продолжить»)."""

    async def cb(session_id: int, content: str, model_override: str | None = None) -> int | None:
        async with AsyncSessionLocal() as db:
            msg = await db.get(models.Message, message_id)
            if not msg or msg.session_id != session_id or msg.role != "assistant":
                return None  # см. _make_persist_swipe
            # Теги пишутся в конце ответа — значит, в продолжении. Мета
            # продолжения сливается с прежней мета этого свайпа.
            clean, meta = await horae_engine.split_reply(db, session_id, content)
            new_full = (msg.content or "") + clean
            msg.content = new_full
            swipes = list(msg.swipes or [])
            if swipes:
                swipes[msg.active_swipe] = new_full
            else:
                swipes = [new_full]
            msg.swipes = swipes
            msg.model_used = model_override or model_used
            if meta:
                old = horae_engine.active_meta(msg.horae, msg.active_swipe)
                msg.horae = horae_engine.with_meta(msg.horae, msg.active_swipe or 0,
                                                   horae_state.merge_meta(old, meta))
            await db.commit()
        _spawn_bg(horae_tasks.after_turn(session_id, [message_id]))
        return message_id

    return cb


# ============================ ПЕРСОНАЖИ ============================
# ============================ КАРТИНКИ (аватары, фоны) ============================
async def _image_access(db, kind: str, oid: int, user):
    """Строка-владелец картинки, если пользователю можно её видеть, иначе 404."""
    spec = images.KINDS.get(kind)
    if spec is None:
        raise HTTPException(404, "Нет такой картинки")
    if kind == "session_bg":
        sess = await db.get(models.ChatSession, oid)
        if sess is None or not await _can_access_session(db, sess, user):
            raise HTTPException(404, "Нет такой картинки")
        return sess
    if kind == "user":
        if user is not None and user.id != oid and user.role != "admin":
            raise HTTPException(404, "Нет такой картинки")
        return await db.get(models.User, oid)
    q = accounts.scope_query(select(spec.model.id).where(spec.model.id == oid), spec.model, user)
    if (await db.execute(q)).scalar_one_or_none() is None:
        allowed = False
        if kind == "character" and user is not None:
            # Персонаж чужого чата, которым со мной поделились: его аватар в шапке и репликах.
            allowed = (await db.execute(
                select(models.SessionShare.id)
                .join(models.ChatSession, models.ChatSession.id == models.SessionShare.session_id)
                .where(models.SessionShare.user_id == user.id, models.ChatSession.character_id == oid)
                .limit(1))).scalar_one_or_none() is not None
        if not allowed:
            raise HTTPException(404, "Нет такой картинки")
    return True


@app.get("/api/img/{kind}/{oid}/{variant}")
async def get_image(kind: str, oid: int, variant: str, v: str = "", name: str = "",
                    user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """
    Сжатая копия аватара/фона (variant = thumb | view) или исходник (orig —
    скачать оригинал). Ссылку с ?v= браузер кэширует навсегда: при смене
    картинки сменится и версия.
    """
    if await _image_access(db, kind, oid, user) is None:
        raise HTTPException(404, "Нет такой картинки")
    spec = images.KINDS[kind]
    # Картинку загрузил пользователь — SVG мог бы исполнить скрипт, открой его
    # адрес напрямую; песочница этого не даёт (в <img> SVG и так без скриптов).
    safe = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"}

    async def original(disposition: str):
        value = (await db.execute(select(getattr(spec.model, spec.column))
                                  .where(spec.model.id == oid))).scalar_one_or_none()
        if not images.is_data_image(value):
            raise HTTPException(404, "Исходника нет")
        try:
            raw, mime = await asyncio.to_thread(images.decode_data_uri, value)
        except ValueError:
            raise HTTPException(404, "Исходник не читается") from None
        headers = {"Cache-Control": "private, no-cache", **safe}
        if disposition:
            ext = (mime.split("/", 1)[1] if "/" in mime else "img").split("+", 1)[0].replace("jpeg", "jpg")
            fname = (name or f"{kind}-{oid}").strip()[:120] + "." + ext
            headers["Content-Disposition"] = disposition + "; filename*=UTF-8''" + urllib.parse.quote(fname)
        return Response(content=raw, media_type=mime, headers=headers)

    if variant == "orig":
        return await original("attachment")
    if variant != spec.variant:
        raise HTTPException(404, "Нет такой картинки")
    # Копия должна быть снята с ТЕКУЩЕЙ картинки: id владельцев переиспользуются,
    # а картинку могли сменить в обход API (импорт) — тогда пересоздаём.
    cur = await images.current_version(db, kind, oid)
    if cur is None:
        raise HTTPException(404, "Картинки нет")

    async def load_row():
        return (await db.execute(select(models.ImageVariant).where(
            models.ImageVariant.kind == kind, models.ImageVariant.owner_id == oid,
            models.ImageVariant.variant == variant))).scalar_one_or_none()

    row = await load_row()
    if row is None or row.src_ver != cur:
        await images.ensure(db, kind, oid)
        row = await load_row()
    if row is None or row.src_ver != cur or not row.mime:
        return await original("")   # не сжимается (SVG, HEIC…) — исходник как есть
    fresh = bool(v) and v == row.src_ver
    return Response(content=row.data, media_type=row.mime, headers={
        # Версия совпала — содержимое по этому адресу уже не изменится.
        "Cache-Control": "private, max-age=31536000, immutable" if fresh else "private, no-cache",
        **safe,
    })


async def _characters_out(db, chars) -> list[dict]:
    """
    Персонажи для клиента: вместо аватара-исходника (data:URI фото, мегабайты) —
    ссылка на его сжатую копию (backend/images.py). Сам исходник из базы не
    читается — отсюда defer в запросах.
    """
    pub = await images.public_values(db, "character", [c.id for c in chars])
    out = []
    for c in chars:
        d = {name: getattr(c, name) for name in CharacterRead.model_fields if name != "avatar_path"}
        d["avatar_path"] = pub.get(c.id)
        d["voice"] = speech.char_voice(c.voice)
        out.append(d)
    return out


async def _character_out(db, char) -> dict:
    return (await _characters_out(db, [char]))[0]


@app.get("/api/characters", response_model=list[CharacterRead])
async def list_characters(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    q = accounts.scope_query(
        select(models.Character).options(defer(models.Character.avatar_path)), models.Character, user)
    # Закреплённые наверх (см. list_sessions про порядок NULL в SQLite).
    q = q.order_by(
        models.Character.pinned_at.is_(None),
        models.Character.pinned_at.desc(),
        models.Character.id.asc(),
    )
    return await _characters_out(db, (await db.execute(q)).scalars().all())


@app.post("/api/characters", response_model=CharacterRead)
async def create_character(
    payload: CharacterCreate, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    char = models.Character(**payload.model_dump())
    if user:
        char.owner_id = user.id
    db.add(char)
    await db.commit()
    await db.refresh(char)
    await images.ensure(db, "character", char.id)
    return await _character_out(db, char)


def _can_write_character(char, user) -> bool:
    """
    Менять персонажа (карточку, лорбук) может владелец; общего (owner_id NULL) —
    только админ: его карточка уходит в чаты всех, кто с ним говорит.
    """
    if user is None or user.role == "admin":
        return True
    return char.owner_id is not None and char.owner_id == user.id


@app.patch("/api/characters/{character_id}", response_model=CharacterRead)
async def update_character(
    character_id: int,
    payload: CharacterUpdate,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    char = await db.get(models.Character, character_id)
    if not char:
        raise HTTPException(404, "Персонаж не найден")
    data = payload.model_dump(exclude_none=True)
    if images.is_our_url(data.get("avatar_path")):
        data.pop("avatar_path")   # клиент вернул ссылку на копию — аватар не менялся
    if user is not None and user.role != "admin" and char.owner_id not in (None, user.id):
        raise HTTPException(403, "Нет доступа к этому персонажу")
    # Закрепить в списке можно и общего персонажа; править его — только админ.
    if set(data) - {"pinned"} and not _can_write_character(char, user):
        raise HTTPException(403, "Общего персонажа меняет только администратор")
    if "pinned" in data:  # флаг снаружи -> дата внутри (см. update_session)
        char.pinned_at = _utcnow() if data.pop("pinned") else None
    if "voice" in data:   # голос персонажа — только известные поля, в пределах
        data["voice"] = speech.char_voice(data["voice"])
    for key, value in data.items():
        setattr(char, key, value)
    await db.commit()
    await db.refresh(char)
    if "avatar_path" in data:
        await images.ensure(db, "character", char.id)
    return await _character_out(db, char)


@app.delete("/api/characters/{character_id}")
async def delete_character(character_id: int, user=Depends(current_user),
                           db: AsyncSession = Depends(get_session)):
    char = await db.get(models.Character, character_id)
    if char:
        if not _can_write_character(char, user):
            raise HTTPException(403, "Удалить можно только своего персонажа")
        # Лорбук персонажа — вместе с ним: SQLite отдаёт id удалённой строки
        # следующему новому персонажу, и тот унаследовал бы чужой лорбук.
        await db.execute(sql_delete(models.HoraeEntry).where(models.HoraeEntry.character_id == character_id))
        await db.delete(char)
        await images.drop(db, "character", character_id)
        await db.commit()
    return {"ok": True}


@app.post("/api/characters/import", response_model=CharacterRead)
async def import_character(
    file: UploadFile = File(...),
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    """Импорт карточки: .json или .png (SillyTavern). Лорбук (World Info) → память Horae."""
    raw = await file.read()
    if (file.filename or "").lower().endswith(".png"):
        card = decode_png_card(raw)
    else:
        card = json.loads(raw)
    payload = parse_character_json(card)

    char = models.Character(**payload.model_dump())
    if user:
        char.owner_id = user.id
    db.add(char)
    await db.commit()
    await db.refresh(char)

    # Детали Horae: записи лорбука из карточки привязываем к этому персонажу.
    for e in extract_horae_entries(card):
        db.add(
            models.HoraeEntry(
                character_id=char.id,
                category=e["category"], title=e["title"], content=e["content"],
                keywords=e["keywords"], always_on=e["always_on"],
                enabled=e["enabled"], priority=e["priority"],
            )
        )
    await db.commit()
    await images.ensure(db, "character", char.id)
    return await _character_out(db, char)


@app.get("/api/characters/{character_id}/export")
async def export_character(character_id: int, db: AsyncSession = Depends(get_session)):
    """Экспорт персонажа в формат карточки SillyTavern V2 (с лорбуком из памяти Horae)."""
    char = await db.get(models.Character, character_id)
    if not char:
        raise HTTPException(404, "Персонаж не найден")
    entries = (
        await db.execute(
            select(models.HoraeEntry).where(models.HoraeEntry.character_id == character_id)
        )
    ).scalars().all()
    book_entries = [
        {
            "title": e.title, "content": e.content, "keywords": e.keywords or [],
            "always_on": e.always_on, "enabled": e.enabled, "priority": e.priority,
        }
        for e in entries
    ]
    return {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "data": {
            "name": char.name,
            "description": char.description,
            "personality": char.personality,
            "scenario": char.scenario,
            "first_mes": char.first_message,
            "system_prompt": char.system_prompt,
            "mes_example": char.mes_example or "",
            "post_history_instructions": char.post_history_instructions or "",
            "character_book": build_character_book(book_entries) if book_entries else None,
        },
    }


# ============================ СЕССИИ ============================
@app.get("/api/sessions/shared")
async def list_shared_sessions(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """Чаты, которыми со мной поделились друзья (доступны на чтение/участие)."""
    if not user:
        return []
    ids = await _shared_session_ids(db, user.id)
    if not ids:
        return []
    rows = (
        await db.execute(
            select(models.ChatSession)
            .where(models.ChatSession.id.in_(ids))
            .order_by(models.ChatSession.id.desc())
        )
    ).scalars().all()
    # Активность — тем же ключом, что у своих чатов: без неё клиент не мог
    # поставить расшаренный чат по времени и всегда опускал его под свои.
    # Закреп владельца здесь не в счёт — это его список, а не мой.
    previews = await _session_previews(db, [s.id for s in rows])
    rows = sorted(
        rows, key=lambda s: (_utc_ts(_activity_at(s, previews)), s.id), reverse=True,
    )
    presets = await _chat_presets(db, rows)
    out = []
    for s in rows:
        ch = await db.get(models.Character, s.character_id)
        owner = await db.get(models.User, s.owner_id) if s.owner_id else None
        out.append({
            "id": s.id, "title": s.title, "is_group": s.is_group,
            "character_id": s.character_id,
            # Пресет чата владельца — и мне: модель в общем чате одна (2.26.2).
            "preset_id": s.preset_id,
            "preset": presets.get(s.preset_id),
            "character_name": ch.name if ch else "",
            "character_avatar": await images.public_value(db, "character", ch.id) if ch else None,
            "owner": owner.username if owner else "",
            "timezone": s.timezone or "",
            "reply_mode": s.reply_mode or "auto",
            **_preview_fields(s, previews),
        })
    return out


async def _session_previews(db, ids: list[int]) -> dict[int, dict]:
    """
    Для каждого чата: последняя реплика (коротким куском), её время и число
    сообщений — чтобы в списке было по чему узнать чат, а не только по заголовку
    «Новый чат». Два запроса на весь список, а не по одному на чат.
    """
    if not ids:
        return {}
    agg = (await db.execute(
        select(
            models.Message.session_id,
            func.count(models.Message.id),
            func.max(models.Message.id),
        )
        .where(models.Message.session_id.in_(ids))
        .group_by(models.Message.session_id)
    )).all()
    if not agg:
        return {}
    last_ids = [row[2] for row in agg]
    last_rows = (await db.execute(
        select(models.Message).where(models.Message.id.in_(last_ids))
    )).scalars().all()
    by_id = {m.id: m for m in last_rows}
    out: dict[int, dict] = {}
    for sid, count, last_id in agg:
        msg = by_id.get(last_id)
        text = re.sub(r"\s+", " ", (msg.content if msg else "") or "").strip()
        out[sid] = {
            "preview": text[:120],
            "last_at": _iso_utc(msg.created_at) if msg else None,
            "messages": count,
            # id последнего сообщения — второй ключ сортировки по активности (см.
            # _sort_by_activity) и признак «чат обновился» для клиента без разбора дат.
            "last_id": last_id,
            # Время последней реплики как есть — для ключа активности. Наружу не
            # уходит: строку списка собирает _preview_fields.
            "_last_dt": msg.created_at if msg else None,
        }
    return out


def _utc_ts(dt) -> float:
    """
    Дата из базы -> секунды UTC. SQLite func.now() пишет UTC без tzinfo, и
    .timestamp() у такой даты посчитал бы её в поясе СЕРВЕРА — рядом со
    значением, у которого пояс есть, порядок уехал бы на несколько часов.
    """
    if not dt:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz.utc)
    return dt.timestamp()


def _activity_at(s, previews: dict[int, dict]):
    """
    Последняя активность чата: его последняя реплика либо создание — что позже.

    Раньше активностью считался только id последней реплики, и у пустого чата
    ключ был 0: только что созданный чат падал в самый низ списка, под брошенные
    полгода назад. Время создания ставит его наверх; с первой репликой ключом
    становится она. Форк и импорт тоже честно наверху: копии реплик несут старые
    даты, но сам чат создан сейчас.
    """
    last = (previews.get(s.id) or {}).get("_last_dt")
    created = s.created_at
    if last is None or (created is not None and _utc_ts(created) > _utc_ts(last)):
        return created
    return last


def _preview_fields(s, previews: dict[int, dict]) -> dict:
    """Поля строки списка о последней реплике и активности (без служебных ключей)."""
    p = previews.get(s.id) or {"preview": "", "last_at": None, "messages": 0}
    return {
        **{k: v for k, v in p.items() if not k.startswith("_")},
        # Клиент сливает личные чаты, группы и расшаренные в один список и
        # сортирует его тем же ключом, что и сервер (см. sortChats в app.js).
        "activity_at": _iso_utc(_activity_at(s, previews)),
    }


def _sort_by_activity(rows: list, previews: dict[int, dict]) -> list:
    """
    Порядок списка чатов: закреплённые наверх, внутри обеих групп — по
    ПОСЛЕДНЕЙ АКТИВНОСТИ, свежие выше.

    Закреп — абсолютный приоритет: реплика в обычном чате никогда не поднимает
    его над закреплённым. Среди закреплённых порядок тоже по активности, а не
    по времени закрепа, как было с v1.19.0: закреплённый чат, в котором только
    что писали, стоял под закреплённым позже, но заброшенным.

    Раньше сортировка шла по ChatSession.id (дате создания), а в строке списка
    показывалось время последней реплики. Столбец, по которому пользователь ищет
    глазами, не совпадал с порядком строк: чат, где писали час назад, но который
    создан полгода назад, лежал под десятком пустых брошенных чатов.

    Считаем в Python, а не в SQL: _session_previews уже достал max(Message.id)
    на весь список двумя запросами, и пересобирать основной запрос в join с
    подзапросом (мимо accounts.scope_query) ради того же результата — лишний риск.
    """
    def key(s):
        p = previews.get(s.id) or {}
        # Даты сводим к числу, а не сравниваем как даты: если в базе окажется
        # смещённое значение рядом с наивным, сравнение дат бросит TypeError и
        # список чатов перестанет открываться вовсе. Число не бросает никогда.
        return (
            # 1. Закреплённые выше всех.
            1 if s.pinned_at else 0,
            # 2. Последняя активность: реплика или создание чата (см. _activity_at).
            _utc_ts(_activity_at(s, previews)),
            # 3. Ничья по секундам (func.now() пишет с точностью до секунды):
            #    чат с репликой выше пустого, более свежая реплика выше.
            p.get("last_id") or 0,
            # 4. Совсем ничья — по id, новый выше.
            s.id,
        )
    return sorted(rows, key=key, reverse=True)


@app.get("/api/sessions")
async def list_sessions(
    character_id: int | None = None,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    q = (
        # Фон чата — картинка (data:URI) на каждый чат; в списке — ссылка на его
        # копию (images.public_values), сам фон из базы здесь не читаем.
        select(models.ChatSession).options(defer(models.ChatSession.background))
        .where(models.ChatSession.is_group == False)  # noqa: E712 — группы отдельно
        # Окончательный порядок задаёт _sort_by_activity ниже; этот — лишь
        # стабильная основа. pinned_at IS NULL идёт первым выражением, потому что
        # в SQLite NULL при сортировке DESC оказался бы выше реальных дат.
        .order_by(
            models.ChatSession.pinned_at.is_(None),
            models.ChatSession.pinned_at.desc(),
            models.ChatSession.id.desc(),
        )
    )
    if character_id is not None:
        q = q.where(models.ChatSession.character_id == character_id)
    q = accounts.scope_query(q, models.ChatSession, user)
    rows = (await db.execute(q)).scalars().all()
    return await _session_rows(db, rows)


async def _chat_presets(db, rows) -> dict[int, dict]:
    """
    Пресеты чатов строк: {id: {id, name, params}} (2.26.2). Отдаются каждому,
    у кого есть доступ к чату, — и тем, кому чат расшарили или передали:
    пресет чата — настройка самого чата. Раньше человек видел только номер,
    а личный пресет владельца в его списке не находился, и у него
    включался свой обычный (например, дешёвая модель вместо выбранной).
    """
    ids = {s.preset_id for s in rows if getattr(s, "preset_id", None)}
    if not ids:
        return {}
    found = (await db.execute(
        select(models.SamplingPreset).where(models.SamplingPreset.id.in_(ids)))).scalars().all()
    return {p.id: {"id": p.id, "name": p.name, "params": p.params or {}} for p in found}


async def _share_counts(db, ids) -> dict[int, int]:
    """Сколько людей позвано в чат (кроме владельца): общий чат — от одного."""
    if not ids:
        return {}
    return dict((await db.execute(
        select(models.SessionShare.session_id, func.count(models.SessionShare.id))
        .where(models.SessionShare.session_id.in_(list(ids)))
        .group_by(models.SessionShare.session_id)
    )).all())


async def _session_rows(db, rows) -> list[dict]:
    """Строки списка чатов (тот же вид у списка и у карточки одного чата)."""
    previews = await _session_previews(db, [s.id for s in rows])
    rows = _sort_by_activity(rows, previews)
    # Имена персонажей одним запросом на весь список, а не по одному на строку.
    # Единый список показывает чаты всех персонажей сразу, и без имени пять
    # «Новых чатов» у разных персонажей в нём неразличимы.
    char_ids = {s.character_id for s in rows if s.character_id}
    names = {}
    if char_ids:
        names = dict((await db.execute(
            select(models.Character.id, models.Character.name)
            .where(models.Character.id.in_(char_ids))
        )).all())
    bgs = await images.public_values(db, "session_bg", [s.id for s in rows])
    presets = await _chat_presets(db, rows)
    shares = await _share_counts(db, [s.id for s in rows])
    return [
        {
            "id": s.id,
            "title": s.title,
            "character_id": s.character_id,
            "character_name": names.get(s.character_id, ""),
            "author_note": s.author_note,
            "persona_id": s.persona_id,
            "preset_id": s.preset_id,
            "preset": presets.get(s.preset_id),
            "background": bgs.get(s.id) or "",
            "is_group": s.is_group,
            "director": s.director,
            "timezone": s.timezone or "",
            "reply_mode": s.reply_mode or "auto",
            "shares": shares.get(s.id, 0),
            "pinned": s.pinned_at is not None,
            "pinned_at": s.pinned_at.isoformat() if s.pinned_at else None,
            **_preview_fields(s, previews),
        }
        for s in rows
    ]


@app.get("/api/sessions/{session_id}/card")
async def session_card(session_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """
    Карточка одного своего чата — та же строка, что в /api/sessions (2.18.0).
    По ней страница открывает последний чат сразу после F5, не дожидаясь
    списков персонажей и чатов: на мобильном интернете это секунды.
    """
    q = accounts.scope_query(
        select(models.ChatSession).options(defer(models.ChatSession.background))
        .where(models.ChatSession.id == session_id, models.ChatSession.is_group == False),  # noqa: E712
        models.ChatSession, user)
    rows = (await db.execute(q)).scalars().all()
    if not rows:
        raise HTTPException(404, "Чат не найден")
    return (await _session_rows(db, rows))[0]


async def _accessible_session_ids(db, user) -> list[int]:
    """
    Все чаты, которые пользователю разрешено читать: свои плюс расшаренные.

    Нужен поиску: искать по messages напрямую нельзя, иначе в выдачу попадут
    реплики из чужих чатов. scope_query закрывает владение, SessionShare —
    то, чем поделились явно.
    """
    q = accounts.scope_query(select(models.ChatSession.id), models.ChatSession, user)
    ids = set((await db.execute(q)).scalars().all())
    if user is not None:
        shared = (await db.execute(
            select(models.SessionShare.session_id)
            .where(models.SessionShare.user_id == user.id)
        )).scalars().all()
        ids.update(shared)
    return list(ids)


@app.get("/api/search")
async def search_messages(
    q: str = "",
    session_id: int | None = None,
    limit: int = 40,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    """
    Поиск по тексту реплик.

    До этого единственной опорой памяти в длинном чате была фраза из диалога, и
    ровно её найти было нельзя: фильтр в сайдбаре искал по заголовку и по
    последним 120 символам последней реплики, а браузерный Ctrl+F видит только
    подгруженное окно истории и молчит о том, что искал не везде.
    """
    needle = (q or "").strip()
    # Один символ дал бы выборку почти всей базы и ничего не сказал бы человеку.
    if len(needle) < 2:
        return {"query": needle, "results": []}
    limit = max(1, min(limit, 200))

    allowed = await _accessible_session_ids(db, user)
    if not allowed:
        return {"query": needle, "results": []}
    if session_id is not None:
        if session_id not in allowed:
            raise HTTPException(403, "Нет доступа к этому чату")
        allowed = [session_id]

    stmt = (
        select(models.Message, models.ChatSession.title)
        .join(models.ChatSession, models.ChatSession.id == models.Message.session_id)
        .where(
            models.Message.session_id.in_(allowed),
            models.Message.content.ilike("%" + needle.replace("%", r"\%") + "%"),
        )
        .order_by(models.Message.id.desc())
        .limit(limit)
    )
    rows = (await db.execute(stmt)).all()

    results = []
    low = needle.lower()
    for msg, title in rows:
        text = re.sub(r"\s+", " ", msg.content or "").strip()
        pos = text.lower().find(low)
        # Фрагмент ВОКРУГ совпадения, а не начало сообщения: иначе в выдаче
        # видно первые сто символов, а найденное слово где-то за кадром.
        start = max(0, pos - 60)
        snippet = text[start:start + 200]
        if start > 0:
            snippet = "…" + snippet
        if start + 200 < len(text):
            snippet = snippet + "…"
        results.append({
            "session_id": msg.session_id,
            "session_title": title,
            "message_id": msg.id,
            "role": msg.role,
            "created_at": _iso_utc(msg.created_at),
            "snippet": snippet,
            "match_at": pos - start + (1 if start > 0 else 0),
            "match_len": len(needle),
        })
    return {"query": needle, "results": results}


@app.get("/api/sessions/{session_id}/context")
async def inspect_context(
    session_id: int,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    """
    Инспектор хода: что РЕАЛЬНО уйдёт в модель на следующем ходу и сколько это весит.

    Раньше на этот вопрос отвечала панель отладки, и отвечала длинами:
    «system весил 4210 символов». Понять по ней, дошёл ли лорбук, сработала ли
    Author's Note и что срезал бюджет, было нельзя.

    Отчёт собирает сама assemble_context (параметр report), поэтому здесь нет
    второй реализации той же логики, которая рано или поздно разошлась бы с
    оригиналом. Ход не выполняется: ни записи в базу, ни запроса к модели.
    """
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    character = await db.get(models.Character, sess.character_id) if sess.character_id else None
    if character is None:
        # Группа: паспорт берём у первого участника — контекст собирается на него.
        members = await group_chat.load_members(db, session_id)
        character = members[0] if members else None
    if character is None:
        raise HTTPException(400, "У чата нет персонажа, контекст не собирается")

    # Параметры генерации живут там же, где их сохраняет интерфейс: настройки «ui».
    # Берём именно их, а не умолчания, иначе инспектор считал бы бюджет по одним
    # числам, а настоящий ход шёл бы по другим.
    ui_row = await db.get(models.AppSetting, "ui")
    ui = (ui_row.value if ui_row else {}) or {}
    raw = dict(ui.get("params") or ui or {})
    # Пресет чата (2.24.0): страница кладёт его поверх обычных параметров —
    # так же и здесь, иначе в таком чате отчёт считал бы по чужим числам.
    if sess.preset_id:
        preset = await db.get(models.SamplingPreset, sess.preset_id)
        if preset is not None and _preset_visible(preset, user) and isinstance(preset.params, dict):
            raw.update(preset.params)
    try:
        params = GenerationParams(**raw)
    except Exception:  # noqa: BLE001 — чужие поля в настройках не должны ронять инспектор
        params = GenerationParams()

    report: dict = {}
    built = await build_context_from_db(
        db, sess, character,
        "",            # следующий ход ещё не написан
        None,
        _ctx_budget(params),
        knowledge_chars=_kb_chars(params),
        assistant_mode=bool(params and params.assistant_mode),
        report=report,
        params=params,
    )
    # Файлы хода: сколько пойдёт ссылкой, сколько целиком и сколько ждёт
    # загрузки в хранилище модели — по мете, данные файлов не читаются.
    report["files"] = await media_refs.preview(built, params, await get_connection(db), db=db)
    report["character"] = character.name
    report["model"] = (params.model if params else "") or ""
    if sess.is_group:
        # Монитор уровней считает конвейер ЛИЧНОГО чата (окно, снимок в
        # хвосте), а ход группы собирает group_chat.build_group_messages: окна
        # нет, транскрипт идёт целиком, снимок — в системном промпте, и так на
        # каждого отвечающего. Для группы монитор занижал цену хода в разы и
        # писал «выброшено окном» про сообщения, которые уходят дословно
        # (финальное ревью). Честнее не показывать уровни вовсе.
        report["tiers"] = None
        report["tiers_unavailable"] = "group"
    return report


# ==================== МАСТЕР-ПАМЯТЬ ЧАТА (вкладка «Память») ====================
# Статус, задания «Пересобрать»/«Догнать», сброс и экспорт снимка. Логика —
# в memory_service; здесь только доступ и HTTP-обёртка.
async def _memory_session(db, session_id: int, user):
    """
    Чат для эндпоинтов памяти: нет чата — 404, чужой — 403.

    Существование проверяется ДО доступа: _can_access_session(None) даёт False,
    и удалённый чат иначе выглядел бы для интерфейса как чужой.
    """
    sess = await db.get(models.ChatSession, session_id)
    if sess is None:
        raise HTTPException(404, "Чат не найден")
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    return sess


@app.get("/api/sessions/{session_id}/memory")
async def memory_status(
    session_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """Снимок, буфер пересборки, бэклог, факты и последнее задание памяти чата."""
    await _memory_session(db, session_id, user)
    # Подключение — ради лимита вывода модели памяти (settings.max_snapshot_tokens).
    return await memory_service.status(db, session_id, connection=await get_connection(db))


@app.post("/api/sessions/{session_id}/memory/rebuild", status_code=202)
async def memory_rebuild(
    session_id: int,
    payload: MemoryRebuildIn,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    """
    Запустить задание памяти. Ответ — сразу (202): пересборка большого чата —
    это сотни платных запросов, прогресс интерфейс опрашивает через GET /memory.
    """
    await _memory_session(db, session_id, user)
    try:
        job = await memory_service.start_job(
            session_id, _memory_deps(), mode=payload.mode, resume=payload.resume,
            batch_size=payload.batch_size, delay_ms=payload.delay_ms)
    except memory_service.JobConflict:
        raise HTTPException(409, "Память этого чата уже пересобирается")
    return {"job": job.to_dict()}


@app.post("/api/sessions/{session_id}/memory/cancel")
async def memory_cancel(
    session_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """Остановить задание между пакетами. ok=False — останавливать было нечего."""
    await _memory_session(db, session_id, user)
    job = memory_service.cancel_job(session_id)
    shown = job or memory_service.get_job(session_id)
    return {"ok": job is not None, "job": shown.to_dict() if shown else None}


@app.delete("/api/sessions/{session_id}/memory")
async def memory_purge(
    session_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """Сбросить мастер-снимок и атомарные факты чата; сообщения остаются."""
    await _memory_session(db, session_id, user)
    return await memory_service.purge(db, session_id)


@app.get("/api/sessions/{session_id}/memory/export")
async def memory_export(
    session_id: int,
    facts: bool = False,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    """Мастер-снимок .md-файлом (facts=1 — с приложением атомарных фактов)."""
    await _memory_session(db, session_id, user)
    exported = await memory_service.export_markdown(db, session_id, include_facts=facts)
    if exported is None:
        raise HTTPException(404, "Снимка памяти у этого чата ещё нет")
    filename, text = exported
    # Имя с кириллицей: HTTP-заголовки — только latin-1, поэтому ASCII-запасное
    # имя + RFC 5987 (filename*) с процент-кодированием UTF-8, как в export_canvas.
    disposition = (f'attachment; filename="memory-{session_id}.md"; '
                   f"filename*=UTF-8''{urllib.parse.quote(filename)}")
    return Response(text, media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": disposition})


@app.post("/api/sessions/{session_id}/fork")
async def fork_session(
    session_id: int,
    payload: SessionFork,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    """
    Ветка чата от выбранной реплики: копия истории ДО неё включительно.

    Раньше развилку сюжета приходилось эмулировать откруткой свайпа в середине
    чата, после чего вся дальнейшая переписка отвечала на вариант, которого
    пользователь уже не видит, а модель получала несогласованную историю.
    Исходный чат здесь не меняется вообще.
    """
    src = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, src, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    pivot = await db.get(models.Message, payload.message_id)
    if pivot is None or pivot.session_id != session_id:
        raise HTTPException(404, "Сообщение не найдено в этом чате")

    base = (src.title or "Чат").strip()
    fork = models.ChatSession(
        title=(base + " · ветка")[:200],
        character_id=src.character_id,
        user_key=src.user_key,
        owner_id=src.owner_id,
        author_note=src.author_note,
        persona_id=src.persona_id,
        preset_id=src.preset_id,
        background=src.background,
        timezone=src.timezone,
        is_group=src.is_group,
        director=src.director,
        scenario=src.scenario,
    )
    db.add(fork)
    await db.flush()  # нужен id новой сессии до копирования сообщений

    msgs = (await db.execute(
        select(models.Message)
        .where(models.Message.session_id == session_id, models.Message.id <= pivot.id)
        .order_by(models.Message.id)
    )).scalars().all()
    id_map: dict[int, int] = {}
    # Все копии — одной пачкой INSERT (раньше: запрос на каждую реплику, у чата
    # в тысячи реплик это десятки секунд на медленном диске). Файлы — после,
    # когда id копий известны; данные файлов копирует сама база.
    copies = []
    for m in msgs:
        copy_msg = models.Message(
            session_id=fork.id,
            role=m.role,
            content=m.content,
            attachments=[],     # свои копии файлов — ниже, когда известен id
            swipes=list(m.swipes or []),
            active_swipe=m.active_swipe,
            model_used=m.model_used,
            speaker_name=m.speaker_name,
            author_id=m.author_id,
            address=m.address,
            reply_to_id=None,   # ссылки на реплики исходного чата в ветке не имеют смысла
            canvas_id=None,     # общий канвас связал бы ветку с исходным документом
            created_at=m.created_at,
            horae=m.horae,      # данные Horae — вместе с сообщением
        )
        copies.append(copy_msg)
    db.add_all(copies)
    await db.flush()
    for m, copy_msg in zip(msgs, copies):
        if m.attachments:
            copy_msg.attachments = await copy_attachments(db, copy_msg.id, m)
        id_map[m.id] = copy_msg.id
    # Состояние Horae ветки: правки и свёртки до развилки, с новыми id.
    await horae_engine.copy_to_fork(db, session_id, fork.id, id_map, pivot.id)
    # Реплики ветки — копии уже сказанного: память о пользователе их не разбирает.
    await user_memory.mark_copied(db, fork.id, src)
    # Группа без участников перестала бы быть группой.
    if src.is_group:
        members = (await db.execute(
            select(models.GroupMember).where(models.GroupMember.session_id == session_id)
        )).scalars().all()
        for gm in members:
            db.add(models.GroupMember(session_id=fork.id, character_id=gm.character_id))

    await db.commit()
    return {"session_id": fork.id, "title": fork.title, "messages": len(msgs)}


@app.post("/api/sessions")
async def create_session(
    character_id: int,
    user_key: str = "web:anon",
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    sess = models.ChatSession(character_id=character_id, user_key=user_key)
    if user:
        sess.owner_id = user.id
    db.add(sess)
    await db.commit()
    await db.refresh(sess)
    # Сразу показываем приветствие персонажа (first message), как в SillyTavern.
    character = await db.get(models.Character, character_id)
    if character and character.first_message:
        db.add(
            models.Message(
                session_id=sess.id,
                role="assistant",
                content=character.first_message,
                swipes=[character.first_message],
                active_swipe=0,
            )
        )
        await db.commit()
    return {"session_id": sess.id}


@app.patch("/api/sessions/{session_id}")
async def update_session(
    session_id: int, payload: SessionUpdate, user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    sess = await db.get(models.ChatSession, session_id)
    if not sess:
        raise HTTPException(404, "Сессия не найдена")
    # Чужой чат не правим (раньше проверки не было вовсе: зная id, можно было
    # поменять пояс, заметку или пресет чужого чата).
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    data = payload.model_dump(exclude_none=True)
    if "preset_id" in data:
        # Пресет чата: 0 — снять; иначе — пресет, который этот человек видит
        # (свой личный или общий), иначе чужой личный пресет прилип бы к чату.
        if not data["preset_id"]:
            data["preset_id"] = None
        else:
            preset = await db.get(models.SamplingPreset, data["preset_id"])
            if preset is None or not _preset_visible(preset, user):
                raise HTTPException(404, "Пресет не найден")
    if "reply_mode" in data and user is not None and user.role != "admin" and sess.owner_id != user.id:
        raise HTTPException(403, "Режим ответов в общем чате меняет его владелец")
    if images.is_our_url(data.get("background")):
        data.pop("background")   # ссылка на копию фона пришла обратно — фон не менялся
    # закреплённые упорядочивались между собой, при снятии — NULL.
    if "pinned" in data:
        # Наивный UTC — та же форма, что пишет SQLite func.now() (см. _iso_utc).
        sess.pinned_at = _utcnow() if data.pop("pinned") else None
    for key, value in data.items():
        setattr(sess, key, value)
    await db.commit()
    out = {"ok": True, "pinned": sess.pinned_at is not None}
    if "background" in data:
        await images.ensure(db, "session_bg", session_id)
        out["background"] = await images.public_value(db, "session_bg", session_id) or ""
    return out


@app.delete("/api/sessions/{session_id}")
async def delete_session(
    session_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """
    Удаляет чат СО ВСЕМИ привязанными к нему строками. Раньше чистились только
    сообщения — а group_members/canvases/shares/session-horae оставались «сиротами».
    В SQLite id удалённой строки ПЕРЕИСПОЛЬЗУЕТСЯ, и новый чат наследовал чужих
    осиротевших участников (группа «пухла» с каждым пересозданием). Каскад это чинит.
    """
    # Одно удаление чата за раз (2.24.0): повторное нажатие на большом чате
    # раньше запускало второе удаление, оно ждало первое в базе и падало с
    # «database is locked». Теперь второе ждёт здесь и видит, что чата нет.
    async with horae_engine.loop_lock(_session_delete_locks, session_id):
        blob_ids = await _delete_session_rows(db, session_id, user)
    _session_delete_locks.pop(session_id, None)
    if blob_ids:
        _spawn_bg(_purge_blobs(blob_ids))
    return {"ok": True}


_session_delete_locks: dict = {}
_PURGE_CHUNK = 8


async def _purge_blobs(blob_ids: list[int]) -> None:
    """
    Файлы удалённого чата — фоном, маленькими порциями (2.24.0). Стирание
    сотен мегабайт одним запросом держало базу занятой, и всё, что писало
    рядом (ход, черновик, память), ждало и падало с «database is locked».
    Сообщений этих файлов уже нет — файлы никому не видны.
    """
    from backend.attachments import _att_cache
    from backend.media_refs import uploader

    _att_cache.clear()
    for i in range(0, len(blob_ids), _PURGE_CHUNK):
        part = blob_ids[i:i + _PURGE_CHUNK]
        for attempt in range(3):
            try:
                async with AsyncSessionLocal() as db:
                    await db.execute(sql_delete(models.AttachmentBlob).where(models.AttachmentBlob.id.in_(part)))
                    await db.commit()
                break
            except Exception:  # noqa: BLE001 — база занята: повторим позже
                if attempt == 2:
                    logger.exception("Файлы удалённого чата не стёрлись (%d шт.)", len(part))
                await asyncio.sleep(2)
        await asyncio.sleep(0)
    uploader.sweep_soon()


async def _delete_session_rows(db, session_id: int, user) -> list[int]:
    """Строки чата — одной быстрой транзакцией; id его файлов — для фоновой чистки."""
    sess = await db.get(models.ChatSession, session_id)
    if sess is None:
        return []   # уже удалён (повторный запрос): ответ тот же — «готово»
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    # Идущий ответ этого чата снимается без сохранения и дожидается ДО удаления
    # строк: иначе он сохранился бы в удалённый чат, а его id SQLite отдаст
    # следующему новому — и чужой ответ всплыл бы там.
    # Под замком старта: ход, который ещё собирает контекст (job нет), сначала
    # зарегистрируется — и тогда его можно снять, а не пропустить.
    async with horae_engine.loop_lock(_turn_start_locks, session_id):
        job = generation_manager.active_for(session_id)
        if job is not None:
            generation_manager.cancel(job.job_id, discard=True)
            await generation_manager.wait_done(job, TURN_HANDOFF_WAIT)
    _turn_start_locks.pop(session_id, None)
    _sse_access_epoch[0] += 1   # id чата достанется новому — решения о доступе устарели
    # Задание памяти (пересборка/догонялка) снимается и забывается ДО удаления
    # строк: id этого чата достанется следующему новому, и тот не должен ни
    # видеть чужое задание, ни получать в память его работу (см. forget_job).
    memory_service.forget_job(session_id)
    horae_tasks.forget_job(session_id)
    await horae_engine.on_session_deleted(db, session_id)
    # Данные вложений сообщений этого чата: сами файлы стираются фоном
    # (_purge_blobs), здесь — только их id. Ссылок на них после удаления
    # сообщений не остаётся. Хозяин файла проверяется при каждом чтении
    # (load_blob), так что сообщение с тем же id чужой файл не получит.
    blob_ids = list((await db.execute(
        select(models.AttachmentBlob.id).where(models.AttachmentBlob.message_id.in_(
            select(models.Message.id).where(models.Message.session_id == session_id)))
    )).scalars().all())
    # Blob'ы файлов базы знаний этого чата.
    kb_blob_ids = [
        f.blob_id for f in await knowledge.list_files(db, session_id) if f.blob_id
    ]
    if kb_blob_ids:
        await db.execute(sql_delete(models.AttachmentBlob).where(models.AttachmentBlob.id.in_(kb_blob_ids)))
    # Все дочерние таблицы, ссылающиеся на session_id (глобальные Horae с session_id
    # IS NULL не затрагиваются — они не привязаны к этому чату).
    for model in (
        models.Message, models.GroupMember, models.SessionShare,
        models.Canvas, models.HoraeEntry, models.HoraeFact, models.KnowledgeFile,
    ):
        await db.execute(sql_delete(model).where(model.session_id == session_id))
    await drafts.drop_session(db, session_id)
    await images.drop(db, "session_bg", session_id)
    await db.delete(sess)
    await db.commit()
    return blob_ids


def _att_meta(a: dict) -> dict:
    """Мета вложения для списка сообщений (без тяжёлого base64 `data`)."""
    data = a.get("data") or ""
    size = int(len(data) * 0.75) if data else int(a.get("size") or 0)  # ~сырой размер
    # v — версия файла (его blob): клиент добавляет её к ссылке на вложение.
    # После правки вложений (2.15.0) под тем же индексом может оказаться другой
    # файл, а браузер держит /att/{idx} в кэше неделю.
    out = {"type": a.get("type"), "mime": a.get("mime"), "name": a.get("name"), "size": size,
           "v": a.get("blob_id")}
    if media_vault.is_vault(a):
        # Media Vault (2.32.0): файл отдаётся /api/media/v/{media_id}, с перемоткой.
        out.update(media_id=a["media_id"], duration_ms=a.get("duration_ms"))
    return out


def _utcnow():
    """Текущее время в UTC БЕЗ tzinfo — ровно так его пишет SQLite func.now(),
    и только так сортировка по дате не смешивает наивные значения со смещёнными."""
    return datetime.now(_tz.utc).replace(tzinfo=None)


def _iso_utc(dt) -> str | None:
    """created_at -> ISO-строка. SQLite func.now() пишет UTC без tzinfo — помечаем 'Z',
    чтобы браузер корректно перевёл в часовой пояс пользователя/чата."""
    if not dt:
        return None
    return dt.isoformat() + ("" if dt.tzinfo else "Z")


_RANGE_RE = re.compile(r"^\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*$")


def _media_response(raw: bytes, mime: str, headers: dict, range_header: str | None) -> Response:
    """
    Ответ с поддержкой Range (206 Partial Content). Без неё браузер не умеет
    перематывать аудио и видео: любой прыжок по полосе начинал файл с нуля, а
    длинное голосовое приходилось слушать подряд от начала.
    """
    size = len(raw)
    headers = {**headers, "Accept-Ranges": "bytes"}
    m = _RANGE_RE.match(range_header or "")
    if not m or (not m.group(1) and not m.group(2)):
        return Response(content=raw, media_type=mime, headers=headers)
    if m.group(1):
        start = int(m.group(1))
        end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
    else:   # bytes=-N — последние N байт
        start, end = max(0, size - int(m.group(2))), size - 1
    if start >= size or start > end:
        return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return Response(content=raw[start:end + 1], status_code=206, media_type=mime, headers=headers)


@app.get("/api/messages/{message_id}/att/{idx}")
async def get_attachment(
    message_id: int, idx: int, request: Request,
    token: str = "", x_user_token: str | None = Header(default=None),
    db: AsyncSession = Depends(get_session),
):
    """
    Отдаёт байты одного вложения сообщения (лениво подгружается тегами <img>/<audio>).
    Так список сообщений остаётся лёгким, а картинки/аудио грузятся по мере показа и
    кэшируются браузером. Авторизация — по токену (заголовок или ?token=, т.к. <img>
    не шлёт заголовки); доступ к чату проверяется как обычно.
    """
    msg = await db.get(models.Message, message_id)
    if not msg:
        raise HTTPException(404, "Сообщение не найдено")
    sess = await db.get(models.ChatSession, msg.session_id)
    user = None
    if admin_service.security_cache().get("accounts_enabled"):
        user = await accounts.user_from_token(db, x_user_token or token)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    atts = msg.attachments or []
    if not (0 <= idx < len(atts)) or not isinstance(atts[idx], dict):
        raise HTTPException(404, "Вложение не найдено")
    mime = atts[idx].get("mime") or "application/octet-stream"
    # Ключ кэша: id в SQLite переиспользуются, поэтому — со временем создания
    # сообщения и метой файла (и кэш чистится при удалении вложений).
    a = atts[idx]
    ckey = (message_id, idx, str(msg.created_at), a.get("blob_id"), a.get("size"), a.get("name"),
            len(str(a.get("data") or "")))
    raw = att_cache_get(ckey)
    if raw is None:
        # data: инлайн (легаси) или из blob-таблицы (тяжёлый base64 хранится отдельно).
        data = await attachment_data(db, atts[idx], owner=message_id)
        if not data:
            raise HTTPException(404, "Данные вложения не найдены")
        b64 = data.split(",", 1)[1] if data.startswith("data:") and "," in data else data
        try:
            raw = base64.b64decode(b64)
        except Exception:  # noqa: BLE001
            raise HTTPException(422, "Не удалось декодировать вложение")
        if mime.startswith(("audio/", "video/")):
            att_cache_put(ckey, raw)
    # Content-Disposition с ОРИГИНАЛЬНЫМ именем: при «Сохранить как» браузер даёт
    # файлу то же имя, что было при загрузке (в т.ч. кириллица — filename* / RFC 5987).
    # inline — чтобы фото/видео/аудио всё равно открывались прямо в странице.
    headers = {"Cache-Control": "private, max-age=604800"}  # вложения неизменяемы — кэшируем
    name = (atts[idx].get("name") or "").strip()
    if name:
        ascii_name = name.encode("ascii", "ignore").decode() or "attachment"
        quoted = urllib.parse.quote(name, safe="")
        headers["Content-Disposition"] = f'inline; filename="{ascii_name}"; filename*=UTF-8\'\'{quoted}'
    # Валидатор обязателен: ответ 206 без него Chromium не кэширует, и каждое
    # открытие страницы заново качало бы все голосовые и видео чата.
    etag = '"' + hashlib.sha1(repr(ckey).encode()).hexdigest()[:20] + '"'
    headers["ETag"] = etag
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    rng = request.headers.get("range")
    if_range = request.headers.get("if-range")
    if rng and if_range and if_range != etag:
        rng = None   # файл не тот, что у браузера, — целиком
    return _media_response(raw, mime, headers, rng)


async def _message_authors(db, rows) -> dict[int, dict]:
    """Авторы реплик людей: {user_id: {id, name, avatar}} одним запросом."""
    ids = sorted({m.author_id for m in rows if getattr(m, "author_id", None)})
    if not ids:
        return {}
    users = (await db.execute(
        select(models.User.id, models.User.username).where(models.User.id.in_(ids))
    )).all()
    avatars = await images.public_values(db, "user", [u.id for u in users])
    return {u.id: {"id": u.id, "name": u.username, "avatar": avatars.get(u.id)} for u in users}


@app.get("/api/sessions/{session_id}/messages")
async def get_messages(
    session_id: int, before: int | None = None, limit: int | None = None,
    user=Depends(current_user), db: AsyncSession = Depends(get_session),
):
    """
    Сообщения чата. Пагинация для ленивой подгрузки:
      * `limit=N` (без before) — ПОСЛЕДНИЕ N сообщений;
      * `before=<id>&limit=N` — N сообщений СТАРШЕ указанного id (скролл вверх);
      * без параметров — вся история (совместимость).
    В любом случае возвращаются в хронологическом порядке (по возрастанию id).
    """
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    q = select(models.Message).where(models.Message.session_id == session_id)
    if before is not None:
        q = q.where(models.Message.id < before)
    if limit is not None:
        # Берём последние N (по убыванию) и разворачиваем в хронологический порядок.
        q = q.order_by(models.Message.id.desc()).limit(max(1, min(limit, 500)))
        rows = list(reversed((await db.execute(q)).scalars().all()))
    else:
        rows = (await db.execute(q.order_by(models.Message.id))).scalars().all()
    # Заголовки/типы канвасов для «плашек документов» (одним запросом).
    canvas_ids = [m.canvas_id for m in rows if m.canvas_id]
    canvas_meta: dict = {}
    if canvas_ids:
        cvs = (
            await db.execute(select(models.Canvas).where(models.Canvas.id.in_(canvas_ids)))
        ).scalars().all()
        canvas_meta = {c.id: {"title": c.title, "kind": c.kind} for c in cvs}
    authors = await _message_authors(db, rows)
    return [
        {
            "id": m.id,
            "role": m.role,
            "content": m.content,
            # Кто из людей написал (2.27.0): {id, name, avatar} или None.
            "author": authors.get(m.author_id) if m.author_id else None,
            # Кому реплика в общем чате: "ai" | "people" | None.
            "address": m.address,
            # Только МЕТА вложений (без base64 data) — иначе чат с фото/аудио весит
            # десятки МБ и грузится медленно. Сами данные отдаёт /messages/{id}/att/{i}.
            "attachments": [_att_meta(a) for a in (m.attachments or []) if isinstance(a, dict)],
            "swipes": m.swipes or [m.content],
            "active_swipe": m.active_swipe,
            "model_used": m.model_used,
            "speaker_name": m.speaker_name,
            "reply_to_id": m.reply_to_id,
            "canvas_id": m.canvas_id,
            "canvas_title": canvas_meta.get(m.canvas_id, {}).get("title") if m.canvas_id else None,
            "canvas_kind": canvas_meta.get(m.canvas_id, {}).get("kind") if m.canvas_id else None,
            # Время сообщения: у user — момент отправки, у assistant — момент ответа.
            "created_at": _iso_utc(m.created_at),
            # Строка Horae под ответом («2026/2/4 15:00 · Таверна · …») и пометка
            # «побочная сцена»; полная мета — GET /messages/{id}/horae.
            "horae_brief": horae_state.message_brief(horae_engine.active_meta(m.horae, m.active_swipe)),
            "horae_side": horae_engine.is_side(m.horae),
            # Готовая озвучка этого текста (2.39.0) — плеер сразу, без запроса в ElevenLabs.
            "tts": speech.brief(m) if m.role == "assistant" else None,
        }
        for m in rows
    ]


# ============================ ГРУППОВЫЕ ЧАТЫ ============================
@app.get("/api/groups")
async def list_groups(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """Список групповых чатов с именами участников."""
    q = (
        select(models.ChatSession)
        .where(models.ChatSession.is_group == True)  # noqa: E712
        .order_by(  # закреплённые наверх, как в личных чатах
            models.ChatSession.pinned_at.is_(None),
            models.ChatSession.pinned_at.desc(),
            models.ChatSession.id.desc(),
        )
    )
    q = accounts.scope_query(q.options(defer(models.ChatSession.background)), models.ChatSession, user)
    rows = (await db.execute(q)).scalars().all()
    previews = await _session_previews(db, [s.id for s in rows])
    rows = _sort_by_activity(rows, previews)
    bgs = await images.public_values(db, "session_bg", [s.id for s in rows])
    presets = await _chat_presets(db, rows)
    shares = await _share_counts(db, [s.id for s in rows])
    result = []
    for s in rows:
        members = await group_chat.load_members(db, s.id)
        avas = await images.public_values(db, "character", [c.id for c in members])
        result.append(
            {
                "id": s.id,
                "title": s.title,
                "director": s.director,
                "scenario": s.scenario,
                "timezone": s.timezone or "",
                "reply_mode": s.reply_mode or "auto",
                "shares": shares.get(s.id, 0),
                "pinned": s.pinned_at is not None,
                "pinned_at": s.pinned_at.isoformat() if s.pinned_at else None,
                # Метаданные сессии — те же поля, что у личных чатов. Без них клиент
                # открывал группу как {id} и считал заметку автора пустой, после чего
                # первое же изменение на вкладке «Персона» стирало её в базе.
                "author_note": s.author_note,
                "persona_id": s.persona_id,
                "preset_id": s.preset_id,
                "preset": presets.get(s.preset_id),
                "background": bgs.get(s.id) or "",
                **_preview_fields(s, previews),
                # avatar_path нужен для аватарок реплик в групповом чате.
                "members": [
                    {"id": c.id, "name": c.name, "avatar_path": avas.get(c.id)}
                    for c in members
                ],
            }
        )
    return result


@app.post("/api/groups")
async def create_group(
    payload: GroupCreate, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """Создаёт групповой чат из нескольких персонажей с общей «сценой»."""
    # Убираем дубли, сохраняя порядок — один персонаж = один участник.
    char_ids = list(dict.fromkeys(payload.character_ids))
    if len(char_ids) < 1:
        raise HTTPException(400, "Нужен хотя бы один персонаж")
    sess = models.ChatSession(
        character_id=char_ids[0],  # «ведущий» — первый
        user_key="web:anon",
        title=payload.name or "Групповой чат",
        is_group=True,
        director=payload.director,
        scenario=payload.scenario,
    )
    if user:
        sess.owner_id = user.id
    db.add(sess)
    await db.commit()
    await db.refresh(sess)
    for cid in char_ids:
        db.add(models.GroupMember(session_id=sess.id, character_id=cid))
    # Приветствия участников (first_message) как первые реплики.
    for cid in char_ids:
        ch = await db.get(models.Character, cid)
        if ch and ch.first_message:
            db.add(
                models.Message(
                    session_id=sess.id, role="assistant", content=ch.first_message,
                    swipes=[ch.first_message], active_swipe=0, speaker_name=ch.name,
                )
            )
    await db.commit()
    return {"session_id": sess.id}


async def _add_members(db, session_id: int, char_ids: list[int], greet: bool = True) -> list[int]:
    """Добавить персонажей в группу (без дублей). Возвращает реально добавленные id."""
    existing = {c.id for c in await group_chat.load_members(db, session_id)}
    added: list[int] = []
    for cid in dict.fromkeys(char_ids):
        if cid in existing:
            continue
        ch = await db.get(models.Character, cid)
        if not ch:
            continue
        db.add(models.GroupMember(session_id=session_id, character_id=cid))
        added.append(cid)
        # Приветствие нового участника — как реплика (чтобы он «вошёл» в сцену).
        if greet and ch.first_message:
            db.add(models.Message(
                session_id=session_id, role="assistant", content=ch.first_message,
                swipes=[ch.first_message], active_swipe=0, speaker_name=ch.name,
            ))
    if added:
        await db.commit()
    return added


@app.post("/api/sessions/{session_id}/members")
async def add_group_members(
    session_id: int, payload: dict, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """
    Добавить персонажей в чат. Если чат был 1-на-1 — он ПРЕВРАЩАЕТСЯ в групповой
    (ведущий персонаж становится первым участником). {character_ids:[...]}.
    """
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    char_ids = [int(c) for c in (payload.get("character_ids") or []) if c]
    if not char_ids:
        raise HTTPException(400, "Нужен хотя бы один персонаж")
    # Превращение обычного чата в групповой.
    if not sess.is_group:
        sess.is_group = True
        if not (sess.title or "").strip() or sess.title == "Новый чат":
            sess.title = "Групповой чат"
        await db.commit()
        # Ведущий персонаж чата — первый участник группы.
        await _add_members(db, session_id, [sess.character_id], greet=False)
    added = await _add_members(db, session_id, char_ids)
    return {"ok": True, "added": added, "is_group": True}


@app.delete("/api/sessions/{session_id}/members/{character_id}")
async def remove_group_member(
    session_id: int, character_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """Убрать персонажа из группового чата (его прошлые реплики остаются в истории)."""
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    members = await group_chat.load_members(db, session_id)
    if len(members) <= 1:
        raise HTTPException(400, "Нельзя убрать последнего участника группы")
    await db.execute(sql_delete(models.GroupMember).where(
        models.GroupMember.session_id == session_id,
        models.GroupMember.character_id == character_id,
    ))
    # Ведущий персонаж чата ушёл — назначаем ведущим первого оставшегося.
    if sess.character_id == character_id:
        rest = [c for c in members if c.id != character_id]
        if rest:
            sess.character_id = rest[0].id
    await db.commit()
    return {"ok": True}


# ============================ БАЗА ЗНАНИЙ ЧАТА ============================
def _kb_meta(f) -> dict:
    """Мета файла базы знаний (без тяжёлых данных/текста)."""
    return {
        "id": f.id, "name": f.name, "mime": f.mime, "kind": f.kind,
        "has_text": bool(f.content), "size": len(f.content) if f.content else None,
    }


@app.get("/api/sessions/{session_id}/knowledge")
async def list_knowledge(
    session_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """Файлы базы знаний чата (только мета)."""
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    return [_kb_meta(f) for f in await knowledge.list_files(db, session_id)]


@app.post("/api/sessions/{session_id}/knowledge")
async def add_knowledge(
    session_id: int, payload: AttachmentIn, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """
    Добавить файл в базу знаний чата (доступен модели/персонажам в каждом ходе).
    Тело — как вложение: {type, data, mime, name}. Документы конвертируются в
    текст (кешируется), медиа/PDF хранятся как есть.
    """
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    if not payload.data:
        raise HTTPException(400, "Пустой файл")
    kf = await knowledge.add_file(
        db, session_id, (user.id if user else None),
        payload.name or "файл", payload.mime, payload.data,
    )
    return _kb_meta(kf)


@app.delete("/api/knowledge/{kid}")
async def delete_knowledge(kid: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """Удалить файл из базы знаний (с его данными)."""
    kf = await db.get(models.KnowledgeFile, kid)
    if not kf:
        return {"ok": True}
    sess = await db.get(models.ChatSession, kf.session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    if kf.blob_id:
        await db.execute(sql_delete(models.AttachmentBlob).where(models.AttachmentBlob.id == kf.blob_id))
    await db.delete(kf)
    await db.commit()
    media_refs.uploader.sweep_soon()   # копия файла в хранилище модели — тоже
    return {"ok": True}


# ============================ СООБЩЕНИЯ ============================
@app.patch("/api/messages/{message_id}")
async def edit_message(
    message_id: int, payload: MessageEdit,
    user=Depends(current_user), db: AsyncSession = Depends(get_session),
):
    """
    Редактирование текста или переключение активного свайпа (варианта ответа).
    Идущий в чате ход правку не блокирует: он пишет НОВЫЙ ответ или свайп.
    """
    msg = await db.get(models.Message, message_id)
    if not msg:
        raise HTTPException(404, "Сообщение не найдено")
    if not await _can_access_session(db, await db.get(models.ChatSession, msg.session_id), user):
        raise HTTPException(403, "Нет доступа к этому чату")
    if payload.active_swipe is not None:
        swipes = msg.swipes or [msg.content]
        idx = max(0, min(payload.active_swipe, len(swipes) - 1))
        msg.active_swipe = idx
        msg.content = swipes[idx]
    if payload.content is not None:
        content = payload.content
        if msg.role == "assistant" and horae_state.has_tags(content):
            # В правленый ответ вписали теги Horae руками — разбираем их в мету
            # этого свайпа, как свежий ответ модели.
            content, meta = await horae_engine.split_reply(db, msg.session_id, content)
            if meta:
                msg.horae = horae_engine.with_meta(msg.horae, msg.active_swipe or 0, meta)
        msg.content = content
        # Синхронизируем активный свайп с отредактированным текстом.
        swipes = list(msg.swipes or [])
        if swipes:
            swipes[msg.active_swipe] = content
        else:
            swipes = [content]
        msg.swipes = swipes
    await db.commit()
    if msg.role == "assistant":
        # Свайп переключили или вписали теги — документ поиска Horae догонит.
        _spawn_bg(horae_tasks.after_turn(msg.session_id, None))
    return {"ok": True, "content": msg.content, "active_swipe": msg.active_swipe}


async def _user_content(text: str, attachments):
    """
    Реплика с файлами — в потоке: base64-копии, разбор Word/PDF (а то и запуск
    LibreOffice) иначе шли в единственном цикле событий, и ответы других
    пользователей стояли, пока файл обрабатывался. Без файлов — как раньше.
    """
    if not attachments:
        return build_user_content(text, attachments, current=True)
    return await asyncio.to_thread(build_user_content, text, attachments, True)


async def _data_uri(raw: bytes, mime: str) -> str:
    """data:URI файла — кодирование большого файла в base64 в потоке (см. _user_content)."""
    return await asyncio.to_thread(lambda: f"data:{mime};base64," + base64.b64encode(raw).decode())


def _kind_of(mime: str) -> str:
    """Вид вложения по MIME — как его определяет клиент при прикреплении."""
    mime = (mime or "").lower()
    for kind in ("image", "audio", "video"):
        if mime.startswith(kind + "/"):
            return kind
    return "document"


@app.post("/api/messages/{message_id}/attachments")
async def edit_message_attachments(
    message_id: int,
    remove: str = Form("[]"),
    files: list[UploadFile] = File(default=[]),
    user=Depends(current_user), db: AsyncSession = Depends(get_session),
):
    """
    Правка вложений готового сообщения (2.15.0): докинуть забытый файл или убрать
    лишний, не пересоздавая сообщение. remove — JSON-список
    [{"idx": N, "v": blob_id}] убираемых вложений (v сверяется: индексы
    сдвигаются, и устаревший запрос не должен снести соседний файл); files —
    новые файлы, встают в конец. Ответ — новая мета вложений сообщения.
    """
    msg = await db.get(models.Message, message_id)
    if not msg:
        raise HTTPException(404, "Сообщение не найдено")
    if not await _can_access_session(db, await db.get(models.ChatSession, msg.session_id), user):
        raise HTTPException(403, "Нет доступа к этому чату")
    try:
        drop_req = json.loads(remove or "[]")
        assert isinstance(drop_req, list)
    except Exception:  # noqa: BLE001
        raise HTTPException(422, "Некорректный список удаляемых вложений") from None
    atts = [a for a in (msg.attachments or [])]
    drop_idx: set[int] = set()
    for item in drop_req:
        if not isinstance(item, dict) or not isinstance(item.get("idx"), int):
            continue
        i = item["idx"]
        if not (0 <= i < len(atts)) or not isinstance(atts[i], dict):
            raise HTTPException(409, "Вложения сообщения изменились — обновите чат")
        if (item.get("v") or None) != (atts[i].get("blob_id") or None):
            raise HTTPException(409, "Вложения сообщения изменились — обновите чат")
        drop_idx.add(i)
    new_in: list[AttachmentIn] = []
    for upload in files or []:
        raw = await upload.read()
        mime = upload.content_type or "application/octet-stream"
        new_in.append(AttachmentIn(
            type=_kind_of(mime), mime=mime, name=upload.filename or "файл",
            data=await _data_uri(raw, mime),
        ))
    if not drop_idx and not new_in:
        return {"attachments": [_att_meta(a) if isinstance(a, dict) else a for a in atts]}
    gone_blobs = [atts[i].get("blob_id") for i in drop_idx if atts[i].get("blob_id")]
    kept = [a for i, a in enumerate(atts) if i not in drop_idx]
    added = await store_attachments(db, msg.id, new_in)
    msg.attachments = kept + added   # новый список — JSON-колонка видит изменение
    if gone_blobs:
        await db.execute(sql_delete(models.AttachmentBlob).where(
            models.AttachmentBlob.id.in_(gone_blobs), models.AttachmentBlob.message_id == msg.id))
    await db.commit()
    if gone_blobs:
        att_cache_clear()
        media_refs.uploader.sweep_soon()   # копии убранных файлов в хранилище модели — тоже
    if added:
        media_refs.enqueue_message(added, None, await get_connection(db))
    return {"attachments": [_att_meta(a) if isinstance(a, dict) else a for a in msg.attachments]}


# Ходы, которые отвечают на ПОСЛЕДНЮЮ реплику пользователя (а не дописывают
# готовый ответ): удалив эту реплику, их ответ оставили бы висеть ни на чём.
_ANSWERING_KINDS = ("send", "retry", "group")


async def _drop_turn_for_deleted(db, msg) -> None:
    """Удаляют реплику, на которую сейчас идёт ответ, — ход отменяется без сохранения."""
    # Ход, который ещё собирает контекст, сначала регистрируется (замок старта).
    async with horae_engine.loop_lock(_turn_start_locks, msg.session_id):
        job = generation_manager.active_for(msg.session_id)
    if job is None or msg.role != "user" or job.kind not in _ANSWERING_KINDS:
        return
    last_user = (await db.execute(
        select(func.max(models.Message.id)).where(
            models.Message.session_id == msg.session_id, models.Message.role == "user")
    )).scalar()
    if last_user != msg.id:
        return
    generation_manager.cancel(job.job_id, discard=True)
    # Ждём конца хода ДО своей записи: ход, который уже сохранял ответ, допишет
    # его, и удаление пойдёт после, а не наперегонки за запись SQLite.
    await generation_manager.wait_done(job, TURN_HANDOFF_WAIT)


@app.delete("/api/messages/{message_id}")
async def delete_message(
    message_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    msg = await db.get(models.Message, message_id)
    if msg:
        session_id = msg.session_id
        if not await _can_access_session(db, await db.get(models.ChatSession, session_id), user):
            raise HTTPException(403, "Нет доступа к этому чату")
        await _drop_turn_for_deleted(db, msg)
        # Замок Horae чата берём ДО первой записи в базу. Раньше удаление сначала
        # писало (blob'ы, сообщение — запись SQLite захвачена), а потом ждало этот
        # замок; его держатель (after_turn сразу после ответа) ждал запись SQLite —
        # 30 с «database is locked» у всего приложения.
        async with horae_engine.chat_lock(session_id):
            await delete_message_blobs(db, [message_id])  # данные вложений — тоже
            await db.delete(msg)
            await db.flush()
            # Удалили самые свежие сообщения — их id SQLite выдаст новым. Указатель
            # сводки прижимается к оставшимся СЕЙЧАС, до того как новые сообщения
            # займут эти id и сойдут за уже учтённые (см. memory_service.clamp_summary_pointer).
            await memory_service.clamp_summary_pointer(db, session_id)
            await user_memory.clamp_pointer(db, session_id)
            # Horae: свёртки, доходящие до удалённого, снимаются; якоря правок и
            # таблиц прижимаются; документ поиска удаляется.
            await horae_engine.on_messages_deleted(db, session_id, [message_id], locked=True)
            await db.commit()
    return {"ok": True}


# ============================ ПАМЯТЬ HORAE ============================
@app.get("/api/horae", response_model=list[HoraeEntryListed])
async def list_horae(
    session_id: int | None = None,
    for_session: int | None = None,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    """
    Записи лорбука. session_id — только записи этого чата; for_session — все,
    что действуют в этом чате: глобальные, его собственные и лорбук его
    персонажа (участников группы). Без фильтров — все доступные, в том числе
    снимки и записи других чатов.
    """
    q = select(models.HoraeEntry)
    if session_id is not None:
        q = q.where(models.HoraeEntry.session_id == session_id)
    if for_session is not None:
        sess = await db.get(models.ChatSession, for_session)
        char_ids = ({c.id for c in await group_chat.load_members(db, for_session)}
                    if sess is not None and sess.is_group else set())
        if sess is not None and sess.character_id:
            char_ids.add(sess.character_id)
        conds = [
            models.HoraeEntry.session_id == for_session,
            and_(models.HoraeEntry.session_id.is_(None), models.HoraeEntry.character_id.is_(None)),
        ]
        if char_ids:
            conds.append(and_(models.HoraeEntry.session_id.is_(None),
                              models.HoraeEntry.character_id.in_(char_ids)))
        q = q.where(or_(*conds))
    rows = (await db.execute(q)).scalars().all()
    # В режиме аккаунтов прячем чужую память (см. _can_access_horae). Глобальный
    # лор (без привязки к сессии/персонажу) виден всем; user is None / админ — всё.
    # can_write — можно ли её менять (интерфейс прячет ✎/🗑 у чужого).
    out = []
    for r in rows:
        if await _can_access_horae(db, r, user):
            item = HoraeEntryRead.model_validate(r).model_dump()
            item["can_write"] = await _can_access_horae(db, r, user, write=True)
            out.append(item)
    return out


@app.post("/api/horae", response_model=HoraeEntryRead)
async def create_horae(
    payload: HoraeEntryCreate,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    entry = models.HoraeEntry(**payload.model_dump())
    # Нельзя привязать запись к чужой сессии или чужому персонажу.
    if not await _can_access_horae(db, entry, user, write=True):
        raise HTTPException(403, "Нет доступа к этой сессии или персонажу"
                            if entry.session_id or entry.character_id
                            else "Записи для всех чатов добавляет только администратор")
    db.add(entry)
    await db.commit()
    await db.refresh(entry)
    return entry


@app.patch("/api/horae/{entry_id}", response_model=HoraeEntryRead)
async def update_horae(
    entry_id: int,
    payload: HoraeEntryUpdate,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    entry = await db.get(models.HoraeEntry, entry_id)
    if not entry:
        raise HTTPException(404, "Запись памяти не найдена")
    if not await _can_access_horae(db, entry, user, write=True):
        raise HTTPException(403, "Нет доступа к этой записи памяти")
    data = payload.model_dump(exclude_none=True)
    scope = data.pop("scope", None)
    target = data.pop("session_id", None)
    if scope == "global":
        entry.session_id, entry.character_id = None, None
    elif scope == "session":
        if target is None or await db.get(models.ChatSession, target) is None:
            raise HTTPException(400, "Не указан чат для записи")
        entry.session_id, entry.character_id = target, None
    if scope and not await _can_access_horae(db, entry, user, write=True):
        raise HTTPException(403, "Нет доступа к этому чату"
                            if entry.session_id else "Записи для всех чатов меняет только администратор")
    for key, value in data.items():
        setattr(entry, key, value)
    await db.commit()
    await db.refresh(entry)
    return entry


@app.delete("/api/horae/{entry_id}")
async def delete_horae(
    entry_id: int,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    entry = await db.get(models.HoraeEntry, entry_id)
    if entry:
        if not await _can_access_horae(db, entry, user, write=True):
            raise HTTPException(403, "Нет доступа к этой записи памяти")
        await db.delete(entry)
        await db.commit()
    return {"ok": True}


# ============================ ПЕРСОНЫ ============================
@app.get("/api/personas", response_model=list[PersonaRead])
async def list_personas(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    q = accounts.scope_query(
        select(models.Persona).options(defer(models.Persona.avatar_path)), models.Persona, user)
    rows = (await db.execute(q)).scalars().all()
    pub = await images.public_values(db, "persona", [p.id for p in rows])
    return [{"id": p.id, "name": p.name, "description": p.description, "avatar_path": pub.get(p.id)}
            for p in rows]


@app.post("/api/personas", response_model=PersonaRead)
async def create_persona(
    payload: PersonaBase, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    persona = models.Persona(**payload.model_dump())
    if user:
        persona.owner_id = user.id
    db.add(persona)
    await db.commit()
    await db.refresh(persona)
    await images.ensure(db, "persona", persona.id)
    return {"id": persona.id, "name": persona.name, "description": persona.description,
            "avatar_path": await images.public_value(db, "persona", persona.id)}


@app.delete("/api/personas/{persona_id}")
async def delete_persona(persona_id: int, db: AsyncSession = Depends(get_session)):
    persona = await db.get(models.Persona, persona_id)
    if persona:
        await db.delete(persona)
        await images.drop(db, "persona", persona_id)
        await db.commit()
    return {"ok": True}


# ============================ ПРЕСЕТЫ ГЕНЕРАЦИИ ============================
# Два уровня «по умолчанию» (2.23.0): общий (⭐, is_default — задаёт админ) и
# личный у каждого пользователя (AppSetting "preset_default:<id>"). При запуске
# страница применяет личный, а если его нет — общий. Пресеты бывают общими
# (owner_id пуст: видят все, правит админ) и личными (видит и правит владелец).
def _preset_admin(user) -> bool:
    """Режим без аккаунтов (user None) — полные права, как у админа."""
    return user is None or user.role == "admin"


def _preset_default_key(user) -> str | None:
    return f"preset_default:{user.id}" if user is not None else None


async def _my_default_preset_id(db, user) -> int | None:
    """
    Личный «по умолчанию». В записи — номер и имя пресета: SQLite отдаёт номер
    удалённой строки новой, и по одному номеру чужой новый пресет мог бы сам
    стать чьим-то 👤. Имя не совпало — записи будто нет (стоит общий ⭐).
    """
    key = _preset_default_key(user)
    if key is None:
        return None
    row = await db.get(models.AppSetting, key)
    val = (row.value or {}) if row else {}
    try:
        pid = int(val.get("id"))
    except (TypeError, ValueError):
        return None
    preset = await db.get(models.SamplingPreset, pid)
    if preset is None or preset.name != val.get("name"):
        return None
    return pid


async def _drop_personal_defaults(db, preset_id: int, keep_owner: int | None = None) -> None:
    """Снять пресет из личных «по умолчанию» (удалён или стал чужим личным)."""
    rows = (await db.execute(select(models.AppSetting).where(
        models.AppSetting.key.like("preset_default:%")))).scalars().all()
    for row in rows:
        if keep_owner is not None and row.key == f"preset_default:{keep_owner}":
            continue
        try:
            if int((row.value or {}).get("id")) == preset_id:
                await db.delete(row)
        except (TypeError, ValueError):
            continue


def _preset_visible(p, user) -> bool:
    return user is None or p.owner_id is None or p.owner_id == user.id


def _preset_editable(p, user) -> bool:
    if user is None:
        return True
    return p.owner_id == user.id or (p.owner_id is None and user.role == "admin")


def _preset_view(p, user, my_default: int | None) -> dict:
    return {
        "id": p.id, "name": p.name, "params": p.params or {},
        "is_default": bool(p.is_default), "my_default": p.id == my_default,
        "shared": p.owner_id is None, "can_edit": _preset_editable(p, user),
    }


async def _visible_preset(db, preset_id: int, user):
    preset = await db.get(models.SamplingPreset, preset_id)
    if preset is None or not _preset_visible(preset, user):
        raise HTTPException(404, "Пресет не найден")
    return preset


@app.get("/api/presets", response_model=list[PresetRead])
async def list_presets(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """Общие пресеты и свои личные (чужие личные не видны и админу — у каждого свои)."""
    q = select(models.SamplingPreset).order_by(models.SamplingPreset.id)
    if user is not None:
        q = q.where(or_(models.SamplingPreset.owner_id.is_(None),
                        models.SamplingPreset.owner_id == user.id))
    rows = (await db.execute(q)).scalars().all()
    mine = await _my_default_preset_id(db, user)
    return [_preset_view(p, user, mine) for p in rows]


@app.post("/api/presets", response_model=PresetRead)
async def create_preset(payload: PresetBase, user=Depends(current_user),
                        db: AsyncSession = Depends(get_session)):
    # upsert по имени, чтобы «Сохранить» перезаписывал одноимённый пресет —
    # но только свой (или общий у админа): имя уникально на всю базу.
    existing = (
        await db.execute(
            select(models.SamplingPreset).where(
                models.SamplingPreset.name == payload.name
            )
        )
    ).scalars().first()
    if existing:
        if not _preset_editable(existing, user):
            raise HTTPException(409, "Пресет с таким именем уже есть — выберите другое имя")
        existing.params = payload.params
        if payload.shared is not None and user is not None and user.role == "admin":
            existing.owner_id = None if payload.shared else user.id
            if not payload.shared:
                existing.is_default = False  # общий дефолт не может быть личным
                # Другим он больше не виден — и их 👤 на нём не остаётся.
                await _drop_personal_defaults(db, existing.id, keep_owner=user.id)
        await db.commit()
        await db.refresh(existing)
        return _preset_view(existing, user, await _my_default_preset_id(db, user))
    # Без аккаунтов — общий; у админа — как выбрал (по умолчанию личный: дорогую
    # модель из своего пресета второй пользователь случайно не применит);
    # у остальных — всегда личный.
    if user is None:
        owner = None
    elif user.role == "admin" and payload.shared:
        owner = None
    else:
        owner = user.id
    preset = models.SamplingPreset(name=payload.name, params=payload.params, owner_id=owner)
    db.add(preset)
    await db.commit()
    await db.refresh(preset)
    return _preset_view(preset, user, await _my_default_preset_id(db, user))


@app.delete("/api/presets/{preset_id:int}")
async def delete_preset(preset_id: int, user=Depends(current_user),
                        db: AsyncSession = Depends(get_session)):
    preset = await db.get(models.SamplingPreset, preset_id)
    if preset:
        if not _preset_visible(preset, user):
            raise HTTPException(404, "Пресет не найден")
        if not _preset_editable(preset, user):
            raise HTTPException(403, "Общий пресет удаляет администратор")
        await _drop_personal_defaults(db, preset.id)
        # И с чатов: новый пресет с тем же номером (SQLite) иначе сам стал бы
        # пресетом чужих чатов.
        await db.execute(update(models.ChatSession)
                         .where(models.ChatSession.preset_id == preset.id).values(preset_id=None))
        await db.delete(preset)
        await db.commit()
    return {"ok": True}


@app.post("/api/presets/{preset_id}/default")
async def set_default_preset(preset_id: int, scope: str | None = None, user=Depends(current_user),
                             db: AsyncSession = Depends(get_session)):
    """
    Сделать пресет «по умолчанию» (применяется при загрузке страницы).

    scope=mine — личный по умолчанию (любой пользователь, любой видимый ему
    пресет); scope=global — общий (только админ и только общий пресет).
    Без scope: админ и режим без аккаунтов — общий, остальные — личный.
    """
    preset = await _visible_preset(db, preset_id, user)
    if scope is None:
        scope = "global" if _preset_admin(user) else "mine"
    if scope == "mine":
        key = _preset_default_key(user)
        if key is None:
            scope = "global"  # без аккаунтов «личный» и «общий» — одно и то же
        else:
            row = await db.get(models.AppSetting, key)
            value = {"id": preset.id, "name": preset.name}
            if row is None:
                db.add(models.AppSetting(key=key, value=value))
            else:
                row.value = value
            await db.commit()
            return {"ok": True}
    if scope != "global":
        raise HTTPException(400, "scope: mine или global")
    if not _preset_admin(user):
        raise HTTPException(403, "Общий пресет по умолчанию задаёт администратор")
    if preset.owner_id is not None:
        raise HTTPException(400, "Сначала сделайте пресет общим — личный другим не виден")
    presets = (await db.execute(select(models.SamplingPreset))).scalars().all()
    for p in presets:
        p.is_default = p.id == preset_id
    await db.commit()
    return {"ok": True}


@app.delete("/api/presets/default")
async def clear_default_preset(scope: str = "mine", user=Depends(current_user),
                               db: AsyncSession = Depends(get_session)):
    """Снять «по умолчанию»: личный — вернуться к общему; общий — только админ."""
    if scope == "mine" and _preset_default_key(user) is not None:
        row = await db.get(models.AppSetting, _preset_default_key(user))
        if row is not None:
            await db.delete(row)
            await db.commit()
        return {"ok": True}
    if not _preset_admin(user):
        raise HTTPException(403, "Общий пресет по умолчанию задаёт администратор")
    for p in (await db.execute(select(models.SamplingPreset))).scalars().all():
        p.is_default = False
    await db.commit()
    return {"ok": True}


# ============================ ПОДКЛЮЧЕНИЕ К LITELLM ============================
@app.get("/api/settings/connection")
async def read_connection(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """Текущие настройки подключения. Не-админам прячем API-ключ прокси (защита Gemini)."""
    conn = await get_connection(db)
    if user is not None and user.role != "admin":
        conn = {**conn, "api_key": ("***" if conn.get("api_key") else "")}
    return conn


@app.put("/api/settings/connection")
async def write_connection(
    payload: ConnectionSettings,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    # В режиме аккаунтов менять подключение (доступ к Gemini) может только админ.
    if user is not None and user.role != "admin":
        raise HTTPException(403, "Только администратор")
    conn = await set_connection(db, payload.model_dump())
    media_refs.remember_connection(conn)
    return conn


# ==================== MEDIA VAULT: БОЛЬШИЕ ВИДЕО И АУДИО (2.32.0) ====================
async def _vault_user(db, token: str = "", x_user_token: str | None = None):
    """Пользователь для <video src>/fetch: заголовок или ?token= (как у вложений)."""
    if admin_service.security_cache().get("accounts_enabled"):
        return await accounts.user_from_token(db, x_user_token or token)
    return None


async def _vault_item(db, media_id: str, user, *, write: bool = False):
    """Файл Vault, если он есть и доступен этому пользователю (чат или владелец)."""
    if not media_vault.valid_id(media_id):
        raise HTTPException(404, "Файл не найден")
    item = await db.get(models.MediaItem, media_id)
    if item is None:
        raise HTTPException(404, "Файл не найден")
    own = item.owner_id == drafts.owner_of(user)
    if write and not own:
        raise HTTPException(403, "Это не ваш файл")
    if not own and not await _can_access_session(db, await db.get(models.ChatSession, item.session_id), user):
        raise HTTPException(403, "Нет доступа к этому файлу")
    return item


@app.post("/api/media/upload/init")
async def vault_upload_init(payload: dict, user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """Начать загрузку большого видео/аудио кусками: ответ — media_id и размер куска."""
    try:
        session_id = int(payload.get("session_id") or 0)
        size = int(payload.get("size") or 0)
    except (TypeError, ValueError):
        raise HTTPException(422, "Нужны session_id и size")
    name = str(payload.get("name") or "файл")[:300]
    mime = str(payload.get("mime") or "application/octet-stream")[:200]
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    kind = media_vault.kind_of(mime)
    if kind not in ("video", "audio"):
        raise HTTPException(422, "Через Media Vault загружаются только видео и аудио")
    if size <= 0 or size > media_vault.max_bytes():
        raise HTTPException(413, f"Файл больше {settings.MEDIA_VAULT_MAX_MB} МБ")
    mid = media_vault.new_id()
    item = models.MediaItem(id=mid, session_id=session_id, owner_id=drafts.owner_of(user), kind=kind,
                            mime=mime, name=name, size=size, received=0, path=media_vault.part_path(mid))
    db.add(item)
    await db.commit()
    await asyncio.to_thread(lambda: open(item.path, "wb").close())
    return {**media_vault.serialize(item), "chunk_size": media_vault.CHUNK_MB * 1024 * 1024}


@app.put("/api/media/upload/{media_id}")
async def vault_upload_chunk(media_id: str, offset: int, request: Request, user=Depends(current_user),
                             db: AsyncSession = Depends(get_session)):
    """Очередной кусок файла. offset должен совпасть с уже принятым — иначе 409 с received."""
    item = await _vault_item(db, media_id, user, write=True)
    if item.status != "receiving":
        raise HTTPException(409, detail={"detail": "Загрузка уже завершена", "received": item.received})
    if offset != item.received:
        raise HTTPException(409, detail={"detail": "Не тот кусок", "received": item.received})
    # Кусок не больше CHUNK_MB и не за объявленный размер — проверяем ДО чтения
    # (Content-Length) и по ходу чтения: целиком в память ничего лишнего.
    limit = min(media_vault.CHUNK_MB * 1024 * 1024, item.size - item.received)
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > limit:
        raise HTTPException(413, "Кусок больше допустимого или выходит за размер файла")
    parts, got = [], 0
    async for piece in request.stream():
        got += len(piece)
        if got > limit:
            raise HTTPException(413, "Кусок больше допустимого или выходит за размер файла")
        parts.append(piece)
    body = b"".join(parts)
    if not body:
        return media_vault.serialize(item)

    def _write():
        with open(item.path, "r+b") as fh:
            fh.seek(offset)
            fh.write(body)
            fh.truncate(offset + len(body))
    await asyncio.to_thread(_write)
    item.received = offset + len(body)
    await db.commit()
    return media_vault.serialize(item)


@app.get("/api/media/upload/{media_id}")
async def vault_upload_state(media_id: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """Сколько уже принято (для докачки после обрыва) и что с копией в Google."""
    return media_vault.serialize(await _vault_item(db, media_id, user))


@app.post("/api/media/upload/{media_id}/complete")
async def vault_upload_complete(media_id: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """Файл принят целиком: собрать, узнать длительность, начать копию в Google."""
    item = await _vault_item(db, media_id, user, write=True)
    if item.status == "stored":
        return media_vault.serialize(item)
    if item.received != item.size:
        raise HTTPException(409, detail={"detail": "Файл принят не целиком", "received": item.received})
    final = media_vault.final_path(item.id, item.name)
    await asyncio.to_thread(os.replace, item.path, final)
    item.path, item.status = final, "stored"
    item.duration_ms = await media_vault.probe_duration_ms(final)
    await db.commit()
    media_vault.start_gcs_upload(item.id)
    return media_vault.serialize(item)


@app.get("/api/media/v/{media_id}/info")
async def vault_info(media_id: str, token: str = "", x_user_token: str | None = Header(default=None),
                     db: AsyncSession = Depends(get_session)):
    item = await _vault_item(db, media_id, await _vault_user(db, token, x_user_token))
    return media_vault.serialize(item)


# ---------- Media Vault: хранилище и доставка моделям (2.41.0) ----------

def _vault_admin(user):
    if user is not None and user.role != "admin":
        raise HTTPException(403, "Только администратор")


@app.get("/api/admin/vault")
async def vault_settings_get(user=Depends(current_user)):
    _vault_admin(user)
    return media_vault.public_cfg()


@app.put("/api/admin/vault")
async def vault_settings_put(payload: dict = Body(...), user=Depends(current_user),
                             db: AsyncSession = Depends(get_session)):
    """Бакет, вход, чей бакет и доставка файлов — сохраняются и действуют сразу."""
    _vault_admin(user)
    try:
        cfg = await media_vault.save_settings(db, payload if isinstance(payload, dict) else {})
    except media_vault.VaultError as exc:
        raise HTTPException(400, str(exc))
    return media_vault.public_cfg(cfg)


@app.get("/api/media/pub/{obj:path}")
async def vault_public_link(obj: str, request: Request, e: int = 0, s: str = "",
                            db: AsyncSession = Depends(get_session)):
    """
    Временная подписанная ссылка TaleEngine на файл Vault — для модели, которой
    недоступен gs:// бакета (аккаунт другого проекта), когда нет ключа
    сервисного аккаунта для подписи GCS. Проверяется подпись и срок.
    """
    import hmac
    import time as _t

    sig = media_vault.link_sig(obj, e)
    if (e < int(_t.time()) or not sig or not re.fullmatch(r"[0-9a-f]{40}", s or "")
            or not hmac.compare_digest(s, sig) or not media_vault.PUB_OBJ_RE.match(obj) or ".." in obj):
        raise HTTPException(403, "Ссылка недействительна или истекла")
    m = re.match(r"^te-vault/([a-f0-9]{16})\.[a-z0-9]{1,6}$", obj)
    item = await db.get(models.MediaItem, m.group(1)) if m else None
    if item is not None and item.status == "stored" and item.path and os.path.exists(item.path):
        return await _serve_file(item.path, item.mime, request)
    # Нет файла на диске (отрезок, копия для проверки) — отдаём из бакета.
    import httpx

    token, quota = await media_vault._gcs_token()
    headers = {"Authorization": f"Bearer {token}"}
    if quota:
        headers["x-goog-user-project"] = quota
    url = (f"https://storage.googleapis.com/storage/v1/b/{urllib.parse.quote(media_vault.primary_bucket())}/o/"
           f"{urllib.parse.quote(obj, safe='')}?alt=media")
    client = httpx.AsyncClient(timeout=httpx.Timeout(60, read=600))
    resp = await client.send(client.build_request("GET", url, headers=headers), stream=True)
    if resp.status_code >= 300:
        await resp.aclose()
        await client.aclose()
        raise HTTPException(404, "Файла нет в хранилище")

    async def body():
        try:
            async for chunk in resp.aiter_bytes(1024 * 1024):
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()
    return StreamingResponse(body(), media_type=resp.headers.get("content-type") or "application/octet-stream",
                             headers={k: v for k, v in (("Content-Length", resp.headers.get("content-length")),)
                                      if v})


async def _serve_file(path: str, mime: str, request: Request):
    """Файл с диска с поддержкой Range (перемотка без скачивания целиком)."""
    size = os.path.getsize(path)
    start, end = 0, size - 1
    rng = request.headers.get("range", "")
    m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
    partial = bool(m and (m.group(1) or m.group(2)))
    if partial:
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
        else:
            start = max(0, size - int(m.group(2)))
        if start >= size or start > end:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})

    def chunks():
        with open(path, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                data = fh.read(min(1024 * 1024, left))
                if not data:
                    break
                left -= len(data)
                yield data

    headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1),
               "Cache-Control": "private, max-age=3600"}
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(chunks(), status_code=206 if partial else 200, media_type=mime, headers=headers)


@app.get("/api/media/v/{media_id}")
async def vault_file(media_id: str, request: Request, token: str = "",
                     x_user_token: str | None = Header(default=None), db: AsyncSession = Depends(get_session)):
    """Сам файл для плеера — с Range (перемотка видео без скачивания целиком)."""
    item = await _vault_item(db, media_id, await _vault_user(db, token, x_user_token))
    if item.status != "stored" or not os.path.exists(item.path):
        raise HTTPException(404, "Файл ещё не загружен")
    size = os.path.getsize(item.path)
    start, end = 0, size - 1
    rng = request.headers.get("range", "")
    m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
    partial = bool(m and (m.group(1) or m.group(2)))
    if partial:
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
        else:
            start = max(0, size - int(m.group(2)))
        if start >= size or start > end:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    path = item.path

    def chunks():
        with open(path, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                data = fh.read(min(1024 * 1024, left))
                if not data:
                    break
                left -= len(data)
                yield data

    headers = {"Accept-Ranges": "bytes", "Content-Length": str(end - start + 1),
               "Cache-Control": "private, max-age=604800"}
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(chunks(), status_code=206 if partial else 200, media_type=item.mime,
                             headers=headers)


# ==================== ФАЙЛЫ ДЛЯ МОДЕЛИ (ССЫЛКИ НА ХРАНИЛИЩЕ) ====================
_media_probe_at: dict[str, float] = {}


@app.get("/api/media/status")
async def media_status(model: str = "", user=Depends(current_user),
                       db: AsyncSession = Depends(get_session)):
    """
    Состояние хранилища файлов у прокси для модели: работает ли загрузка
    ссылками, почему нет, сколько файлов уже загружено и сколько в очереди.
    Не-админу в режиме аккаунтов имя загружаемого файла не показываем.
    """
    connection = await get_connection(db)
    params = GenerationParams(model=model.strip() or None)
    return await media_refs.status(db, params, connection,
                                   private=user is not None and user.role != "admin")


@app.post("/api/media/probe")
async def media_probe(payload: dict | None = None, user=Depends(current_user),
                      db: AsyncSession = Depends(get_session)):
    """«Проверить снова»: загрузка тестовой картинки и её чтение моделью по ссылке."""
    # Проверка — загрузка в хранилище и платный запрос к модели: в режиме
    # аккаунтов её запускает только администратор (как и смену подключения).
    if user is not None and user.role != "admin":
        raise HTTPException(403, "Только администратор")
    connection = await get_connection(db)
    model = str((payload or {}).get("model") or "").strip()
    params = GenerationParams(model=model or None)
    if not settings.MEDIA_REFS:
        raise HTTPException(400, "Файлы ссылками выключены на сервере (MEDIA_REFS=false).")
    route = media_refs.route_for(params, connection)
    if route is None:
        raise HTTPException(400, "Ссылки на файлы работают только через LiteLLM-прокси (вкладка «Подключение»).")
    now = time.monotonic()
    if now - _media_probe_at.get("any", 0) < 10:
        raise HTTPException(429, "Проверка уже шла только что — подождите немного.")
    _media_probe_at["any"] = now
    await media_refs.probe(route)
    return await media_refs.status(db, params, connection)


@app.post("/api/settings/account")
async def switch_account(payload: dict = Body(...), user=Depends(current_user),
                         db: AsyncSession = Depends(get_session)):
    """Переключить аккаунт Google одним нажатием (2.25.0) — только админ."""
    if user is not None and user.role != "admin":
        raise HTTPException(403, "Только администратор")
    # По префиксу (надёжно при правке списка); номер — для старых клиентов.
    if "prefix" in payload:
        conn = await set_connection(db, {"active_prefix": payload.get("prefix") or ""})
    else:
        conn = await set_connection(db, {"active_account": payload.get("index")})
    media_refs.remember_connection(conn)
    return conn


@app.get("/api/models")
async def list_models(db: AsyncSession = Depends(get_session)):
    """
    Список моделей у LiteLLM-прокси (для выпадающего списка и проверки связи).
    Запрос делает СЕРВЕР — браузер в прокси не ходит.
    """
    conn = await get_connection(db)
    try:
        return {"ok": True, "models": await fetch_proxy_models(conn)}
    except Exception as exc:  # noqa: BLE001 — показываем ошибку в UI, не роняем сервер
        return {"ok": False, "error": str(exc), "models": []}


# ============================ UI-НАСТРОЙКИ (сохраняются в БД) ============================
@app.get("/api/settings/ui")
async def read_ui_settings(db: AsyncSession = Depends(get_session)):
    """Произвольные настройки интерфейса (параметры генерации и т.п.)."""
    row = await db.get(models.AppSetting, "ui")
    return row.value if row else {}


@app.put("/api/settings/ui")
async def write_ui_settings(payload: dict, db: AsyncSession = Depends(get_session)):
    row = await db.get(models.AppSetting, "ui")
    if row is None:
        db.add(models.AppSetting(key="ui", value=payload))
    else:
        row.value = payload
    await db.commit()
    return {"ok": True}


# ============================ ИМПОРТ/ЭКСПОРТ ЧАТА ============================
@app.get("/api/sessions/{session_id}/export")
async def export_session(
    session_id: int,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    """Нативный экспорт чата AiChat (JSON): персонаж, персона, сообщения, память."""
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    character = await db.get(models.Character, sess.character_id)
    persona = await db.get(models.Persona, sess.persona_id) if sess.persona_id else None
    messages = (
        await db.execute(
            select(models.Message)
            .where(models.Message.session_id == sess.id)
            .order_by(models.Message.id)
        )
    ).scalars().all()
    # Память: записи этого чата + лорбук персонажа.
    horae = (
        await db.execute(
            select(models.HoraeEntry).where(
                or_(
                    models.HoraeEntry.session_id == sess.id,
                    models.HoraeEntry.character_id == sess.character_id,
                )
            )
        )
    ).scalars().all()
    members: list = []
    if sess.is_group:
        gms = (
            await db.execute(
                select(models.GroupMember).where(models.GroupMember.session_id == sess.id)
            )
        ).scalars().all()
        for gm in gms:
            c = await db.get(models.Character, gm.character_id)
            if c:
                members.append(c)
    data = native_io.build_chat_export(
        sess, character, persona, messages, horae, members,
        horae_chat=await horae_engine.load_chat_data(db, sess.id),
    )
    # Полный экспорт: данные вложений подтягиваем из blob-таблицы в файл.
    await hydrate_export_attachments(db, data, messages)
    return data


async def _import_native_chat(db, data: dict, owner_id, user) -> dict:
    """Импорт чата из нативного формата AiChat (полная точность)."""
    ch_data = data.get("character") or {}
    name = (ch_data.get("name") or "Импортированный персонаж").strip()

    def _new_character(d: dict) -> models.Character:
        return models.Character(
            name=(d.get("name") or "Персонаж").strip(),
            description=d.get("description", ""),
            personality=d.get("personality", ""),
            scenario=d.get("scenario", ""),
            first_message=d.get("first_message", ""),
            system_prompt=d.get("system_prompt", ""),
            mes_example=d.get("mes_example", "") or "",
            post_history_instructions=d.get("post_history_instructions", "") or "",
            avatar_path=d.get("avatar_path"),
            generation_params=d.get("generation_params") or {},
            model=d.get("model"),
            owner_id=owner_id,
        )

    # Персонаж: переиспользуем по имени в области пользователя, иначе создаём.
    q = accounts.scope_query(
        select(models.Character).where(models.Character.name == name), models.Character, user
    )
    character = (await db.execute(q)).scalars().first()
    character_created = character is None
    if character is None:
        character = _new_character(ch_data)
        db.add(character)
        await db.commit()
        await db.refresh(character)

    # Персона (опционально).
    persona_id = None
    p_data = data.get("persona")
    if p_data and (p_data.get("name") or "").strip():
        pq = accounts.scope_query(
            select(models.Persona).where(models.Persona.name == p_data["name"].strip()),
            models.Persona, user,
        )
        persona = (await db.execute(pq)).scalars().first()
        if persona is None:
            persona = models.Persona(
                name=p_data["name"].strip(),
                description=p_data.get("description", ""),
                avatar_path=p_data.get("avatar_path"),
                owner_id=owner_id,
            )
            db.add(persona)
            await db.commit()
            await db.refresh(persona)
        persona_id = persona.id

    s_data = data.get("session") or {}
    sess = models.ChatSession(
        character_id=character.id,
        user_key="web:anon",
        title=s_data.get("title") or ("Импорт: " + name),
        scenario=s_data.get("scenario", ""),
        author_note=s_data.get("author_note", ""),
        background=s_data.get("background", ""),
        is_group=bool(s_data.get("is_group")),
        director=bool(s_data.get("director")),
        persona_id=persona_id,
        owner_id=owner_id,
    )
    db.add(sess)
    await db.commit()
    await db.refresh(sess)

    # Участники группы (создаём недостающих персонажей). Дедупим — один раз каждого.
    if sess.is_group:
        added_ids: set[int] = set()
        for cd in data.get("group_members") or []:
            cname = (cd.get("name") or "").strip()
            if not cname:
                continue
            cq = accounts.scope_query(
                select(models.Character).where(models.Character.name == cname),
                models.Character, user,
            )
            member = (await db.execute(cq)).scalars().first()
            if member is None:
                member = _new_character(cd)
                db.add(member)
                await db.commit()
                await db.refresh(member)
            if member.id not in added_ids:
                added_ids.add(member.id)
                db.add(models.GroupMember(session_id=sess.id, character_id=member.id))

    # Сообщения: создаём, запоминаем idx→id, затем проставляем ответы-на-сообщение.
    idx_to_id: dict = {}
    pending_replies: list = []
    for m in data.get("messages") or []:
        msg = models.Message(
            session_id=sess.id,
            role=m.get("role", "assistant"),
            content=m.get("content", ""),
            swipes=m.get("swipes") or [m.get("content", "")],
            active_swipe=m.get("active_swipe") or 0,
            speaker_name=m.get("speaker_name"),
            attachments=[],
            model_used=m.get("model_used"),
            horae=m.get("horae") if isinstance(m.get("horae"), dict) else None,
        )
        db.add(msg)
        await db.flush()  # получаем msg.id, не закрывая транзакцию
        # Данные вложений из файла экспорта — в blob-таблицу, в строке — мета.
        msg.attachments = await store_attachments(db, msg.id, m.get("attachments") or [])
        idx_to_id[m.get("idx")] = msg.id
        if m.get("reply_to_idx") is not None:
            pending_replies.append((msg, m["reply_to_idx"]))
    for msg, ridx in pending_replies:
        msg.reply_to_id = idx_to_id.get(ridx)
    # Состояние Horae чата: в файле id сообщений — idx + 1 (см. native_io).
    if isinstance(data.get("horae_chat"), dict):
        chat_data = horae_engine.blank_chat_data()
        chat_data.update(data["horae_chat"])
        position_to_id = {int(idx) + 1: mid for idx, mid in idx_to_id.items() if idx is not None}
        await horae_engine.save_chat_data(
            db, sess.id, horae_engine.remap_chat_data(chat_data, position_to_id))

    # Память Horae: память чата — всегда; лорбук персонажа — только если персонаж
    # новый (у существующего лорбук уже есть, не плодим дубли).
    horae_count = 0
    for h in data.get("horae") or []:
        scope = h.get("scope")
        if scope == "character" and not character_created:
            continue
        db.add(
            models.HoraeEntry(
                session_id=sess.id if scope != "character" else None,
                character_id=character.id if scope == "character" else None,
                category=h.get("category", "lore"),
                title=h.get("title", ""),
                content=h.get("content", ""),
                keywords=h.get("keywords") or [],
                always_on=bool(h.get("always_on")),
                enabled=bool(h.get("enabled", True)),
                priority=h.get("priority") or 0,
            )
        )
        horae_count += 1
    # Импортированные реплики — копия уже сказанного, а не новые слова.
    await user_memory.mark_copied(db, sess.id)
    await db.commit()

    return {
        "session_id": sess.id,
        "character_id": character.id,
        "count": len(data.get("messages") or []),
        "native": True,
        "horae_saved": horae_count,
    }


@app.post("/api/sessions/import")
async def import_chat(
    file: UploadFile = File(...),
    character_id: int | None = None,
    user=Depends(current_user),
    db: AsyncSession = Depends(get_session),
):
    """
    Импорт чата. Сам определяет формат:
      * нативный AiChat (JSON с "format":"aichat.chat") — полная точность;
      * иначе — SillyTavern (.jsonl): реплики, кто говорил, снимок Horae.
    """
    raw = (await file.read()).decode("utf-8", errors="ignore")
    owner_id = user.id if user else None

    # Нативный формат AiChat?
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        obj = None
    if native_io.is_native_chat(obj):
        return await _import_native_chat(db, obj, owner_id, user)

    parsed = parse_sillytavern_chat(raw)

    character = None
    if character_id:
        character = await db.get(models.Character, character_id)
    if character is None:
        q = select(models.Character).where(models.Character.name == parsed["character_name"])
        q = accounts.scope_query(q, models.Character, user)
        character = (await db.execute(q)).scalars().first()
    if character is None:
        character = models.Character(name=parsed["character_name"], owner_id=owner_id)
        db.add(character)
        await db.commit()
        await db.refresh(character)

    sess = models.ChatSession(
        character_id=character.id,
        user_key="web:anon",
        title="Импорт: " + parsed["character_name"],
        owner_id=owner_id,
    )
    db.add(sess)
    await db.commit()
    await db.refresh(sess)

    # Horae State Engine: структурные данные плагина — мета каждого свайпа
    # (horae_meta активного + встроенные теги всех) и состояние чата из chat[0]
    # (свёртки, память сцен, таблицы, RPG, правки) с переводом индексов файла в id.
    from backend import horae_import

    index_to_mid: dict[int, int] = {}
    summary_texts: dict = {}
    structured_count = 0
    for m in parsed["messages"]:
        horae = None
        if m["role"] == "assistant":
            metas = list(m.get("horae_swipe_metas") or [None] * len(m["swipes"]))
            active = m["active_swipe"]
            if m.get("horae_raw"):
                summary_texts.update(horae_import.summary_card_texts(m["horae_raw"]))
                inline = metas[active] if active < len(metas) else None
                metas[active] = horae_import.convert_message_meta(m["horae_raw"], text_meta=inline)
            if any(metas) or m.get("horae_side"):
                horae = {"metas": metas, "side": bool(m.get("horae_side"))}
                structured_count += 1 if any(metas) else 0
        msg = models.Message(
            session_id=sess.id,
            role=m["role"],
            content=m["content"],
            swipes=m["swipes"],
            active_swipe=m["active_swipe"],
            speaker_name=m.get("speaker"),
            horae=horae,
        )
        db.add(msg)
        await db.flush()
        if m.get("st_index") is not None:
            index_to_mid[m["st_index"]] = msg.id
    horae_chat_saved = False
    if parsed.get("horae_chat0") or summary_texts:
        chat_data = horae_import.convert_chat_meta(parsed.get("horae_chat0") or {}, index_to_mid,
                                                   summary_texts=summary_texts)
        await horae_engine.save_chat_data(db, sess.id, chat_data)
        horae_chat_saved = True

    # Детали Horae текстом: текущее состояние (always_on) и хронология событий —
    # только если структурных данных нет (старый экспорт без horae_meta). Иначе
    # то же самое уже есть в блоке состояния Horae, и текст шёл бы дублем.
    if structured_count:
        parsed["horae_state"] = ""
        parsed["horae_events"] = ""
    horae_saved = bool(parsed.get("horae_state"))
    if horae_saved:
        db.add(
            models.HoraeEntry(
                session_id=sess.id,
                category="state",
                title="Состояние сюжета (импорт SillyTavern)",
                content=parsed["horae_state"],
                always_on=True,
                enabled=True,
                priority=10,
            )
        )
    events_saved = bool(parsed.get("horae_events"))
    if events_saved:
        db.add(
            models.HoraeEntry(
                session_id=sess.id,
                category="lore",
                title="Хронология событий (импорт SillyTavern)",
                content=parsed["horae_events"],
                always_on=False,
                enabled=True,
                priority=5,
            )
        )
    await user_memory.mark_copied(db, sess.id)
    await db.commit()
    return {
        "session_id": sess.id,
        "character_id": character.id,
        "count": len(parsed["messages"]),
        "horae_saved": horae_saved,
        "horae_events_saved": events_saved,
        "horae_preview": (parsed.get("horae_state") or "")[:400],
        # Сколько ответов пришло со структурными данными Horae (время, место,
        # персонажи, предметы, события…) и перенесено ли состояние чата плагина.
        "horae_structured": structured_count,
        "horae_chat_saved": horae_chat_saved,
    }


# ============================ КАНВАС (документ/код рядом с чатом) ============================
def _canvas_dict(c: models.Canvas) -> dict:
    return {
        "id": c.id, "session_id": c.session_id, "source_message_id": c.source_message_id,
        "title": c.title, "kind": c.kind, "language": c.language, "content": c.content,
        "can_undo": bool(c.history),
        # Canvas Studio (2.40.0)
        "doc_type": c.doc_type or "markdown", "version": c.version or 1,
        "template": (c.meta or {}).get("template") or canvas_docs.norm_template(None, c.doc_type or "markdown"),
        "updated_at": _iso_utc(c.updated_at) if c.updated_at else None,
    }


# Инструменты документов «по слову»: просьба (глагол) + вид документа. Одно слово
# «документ» в ролевой сцене («документы на въезд») их не включает — каждый их
# ход стоит ~1.5 тыс. токенов описаний.
_DOC_ASK = re.compile(r"(напиши|напишем|составь|сделай|создай|оформи|подготовь|набросай|сверстай|открой|продолжи"
                      r"|допиши|перепиши|отредактируй|\bwrite\b|\bdraft\b|\bcreate\b|\bprepare\b)", re.I)
_DOC_KIND = re.compile(r"(документ|отч[её]т|доклад|стать[юяиеё]|реферат|курсов|диплом|\bgdd\b|дизайн-док"
                       r"|техзадани|\bтз\b|whitepaper|\breport\b|\barticle\b|\bdocument\b)", re.I)
_DOC_DIRECT = re.compile(r"(канвас|\bcanvas\b|\bpdf\b|\bdocx\b|в\s+ворд|в\s+word)", re.I)


def _doc_request(text: str) -> bool:
    t = text or ""
    return bool(_DOC_DIRECT.search(t) or (_DOC_ASK.search(t) and _DOC_KIND.search(t)))


async def _canvas_for_turn(db, session_id: int, params, content: str, messages: list) -> tuple[bool, object]:
    """
    Открытый документ (params.canvas_id) → снимок в конец контекста, с diff
    правок человека с прошлого хода. Возвращает (инструменты документов вкл.?, документ).
    """
    mode = getattr(params, "doc_tools", "auto") if params is not None else "auto"
    canvas = None
    cid = getattr(params, "canvas_id", None) if params is not None else None
    if cid:
        c = await db.get(models.Canvas, cid)
        if c is not None and c.session_id == session_id and c.kind == "document":
            canvas = c
    on = mode == "on" or (mode == "auto" and (canvas is not None or _doc_request(content)))
    tools = on and not getattr(params, "web_access", False)   # с поиском Google своих инструментов нет
    if canvas is not None and mode != "off":
        messages.append({"role": "system", "content": canvas_docs.context_note(canvas, canvas.meta, tools=tools)})
        canvas.meta = canvas_docs.mark_seen(canvas.meta, canvas.content or "")
        await db.commit()
    return on, canvas


_CANVAS_HISTORY_LIMIT = 30


def _push_history(canvas: models.Canvas) -> None:
    """Сохранить текущее содержимое в историю (для отката), ограничив длину."""
    hist = list(canvas.history or [])
    hist.append(canvas.content)
    canvas.history = hist[-_CANVAS_HISTORY_LIMIT:]


async def _canvas_or_403(db, canvas_id: int, user):
    """Канвас + проверка доступа через его сессию (владелец/админ/соавтор шары)."""
    canvas = await db.get(models.Canvas, canvas_id)
    if canvas is None:
        raise HTTPException(404, "Канвас не найден")
    sess = await db.get(models.ChatSession, canvas.session_id) if canvas.session_id else None
    if canvas.session_id and not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому канвасу")
    return canvas


@app.get("/api/canvas")
async def list_canvases(
    session_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """Канвасы сессии (с проверкой доступа к ней)."""
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    rows = (
        await db.execute(
            select(models.Canvas)
            .where(models.Canvas.session_id == session_id)
            .order_by(models.Canvas.updated_at.desc())
        )
    ).scalars().all()
    return [_canvas_dict(c) for c in rows]


@app.post("/api/canvas")
async def create_canvas(
    payload: dict, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """Создать канвас (обычно из сообщения). Если для сообщения он уже есть — вернуть его."""
    session_id = payload.get("session_id")
    sess = await db.get(models.ChatSession, session_id) if session_id else None
    if session_id and not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    src = payload.get("source_message_id")
    if src:
        existing = (
            await db.execute(
                select(models.Canvas).where(
                    models.Canvas.session_id == session_id,
                    models.Canvas.source_message_id == src,
                )
            )
        ).scalars().first()
        if existing:
            return _canvas_dict(existing)
    doc_type = canvas_docs.norm_doc_type(payload.get("doc_type"))
    template = canvas_docs.norm_template(payload.get("template"), doc_type)
    title = (payload.get("title") or "Без названия")[:300]
    content = payload.get("content") or ""
    if not content and payload.get("template"):
        content = canvas_docs.boilerplate(title, template)
    canvas = models.Canvas(
        owner_id=(user.id if user else None),
        session_id=session_id,
        source_message_id=src,
        title=title,
        kind=payload.get("kind") or "document",
        language=payload.get("language"),
        content=content,
        doc_type=doc_type, version=1, meta={"template": template},
    )
    db.add(canvas)
    await db.commit()
    await db.refresh(canvas)
    return _canvas_dict(canvas)


@app.get("/api/canvas/{canvas_id}")
async def get_canvas(
    canvas_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """Один канвас по id (открытие по клику на плашку документа в чате)."""
    canvas = await _canvas_or_403(db, canvas_id, user)
    return _canvas_dict(canvas)


@app.patch("/api/canvas/{canvas_id}")
async def update_canvas(
    canvas_id: int, payload: dict, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """Ручное редактирование канваса (заголовок/тип/язык/содержимое)."""
    canvas = await _canvas_or_403(db, canvas_id, user)
    old = canvas.content or ""
    # Правка от вкладки, которая не видела свежую версию (модель успела поменять
    # документ), не затирает её: 409 и текущая версия — вкладка спросит человека.
    base = payload.get("base_version")
    if (isinstance(base, int) and "content" in payload and payload["content"] is not None
            and payload["content"] != old and base != (canvas.version or 1)):
        raise HTTPException(409, {"code": "canvas_conflict", "version": canvas.version or 1,
                                  "detail": "Документ изменился, пока вы правили"})
    if payload.get("keep_previous") and payload.get("content") is not None and payload["content"] != old:
        _push_history(canvas)   # «оставить мою» поверх правки модели: её версия — в откат ↩
    for field in ("title", "kind", "language", "content"):
        if field in payload and payload[field] is not None:
            setattr(canvas, field, payload[field])
    if payload.get("doc_type"):
        canvas.doc_type = canvas_docs.norm_doc_type(payload["doc_type"])
    if payload.get("template"):
        canvas.meta = {**(canvas.meta or {}), "template": canvas_docs.norm_template(payload["template"])}
    if (canvas.content or "") != old:
        canvas.version = (canvas.version or 1) + 1
    await db.commit()
    await db.refresh(canvas)
    return _canvas_dict(canvas)


def _strip_fence(text: str) -> str:
    """Снять обрамляющий ```lang ... ``` если модель его добавила."""
    cleaned = text.strip()
    fence = re.match(r"^```[\w-]*\n(.*)\n```$", cleaned, re.DOTALL)
    return fence.group(1) if fence else cleaned


@app.post("/api/canvas/{canvas_id}/revise")
async def revise_canvas(
    canvas_id: int, payload: dict, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """
    Доработка канваса нейросетью. Если переданы selection_start/selection_end —
    модель переписывает ТОЛЬКО выделенный фрагмент (контекстное редактирование, как
    в Gemini Canvas), остальной документ не трогаем. Иначе — весь материал целиком.
    Перед изменением кладём текущую версию в историю (для отката).
    """
    canvas = await _canvas_or_403(db, canvas_id, user)
    instruction = (payload.get("instruction") or "").strip()
    if not instruction:
        raise HTTPException(400, "Пустая инструкция")
    connection = await get_connection(db)
    kind_word = "код" if canvas.kind == "code" else "документ"
    lang = f" (язык: {canvas.language})" if canvas.kind == "code" and canvas.language else ""

    start = payload.get("selection_start")
    end = payload.get("selection_end")
    content = canvas.content or ""
    selection_mode = (
        isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(content)
    )

    if selection_mode:
        fragment = content[start:end]
        system = (
            f"Ты — редактор ({kind_word}{lang}). Пользователь выделил ФРАГМЕНТ и просит его "
            "изменить. Перепиши ТОЛЬКО этот фрагмент и верни ТОЛЬКО его — без остального "
            "текста, без пояснений и без обрамляющих ```. Сохраняй стиль и согласованность "
            "с окружающим текстом."
        )
        user_msg = (
            f"Весь материал (для контекста):\n\n{content}\n\n---\n"
            f"Выделенный фрагмент для правки:\n\n{fragment}\n\n---\nЧто сделать: {instruction}"
        )
        new_fragment = _strip_fence(await complete(
            [{"role": "system", "content": system}, {"role": "user", "content": user_msg}],
            None, connection, kind="canvas",
        ))
        _push_history(canvas)
        canvas.content = content[:start] + new_fragment + content[end:]
    else:
        system = (
            f"Ты — редактор. Пользователь работает над материалом ({kind_word}{lang}) и просит "
            "его изменить. Верни ПОЛНУЮ обновлённую версию целиком, БЕЗ пояснений, без "
            "приветствий и без обрамляющих ``` — только готовое содержимое."
        )
        user_msg = f"Текущее содержимое:\n\n{content}\n\n---\nЧто сделать: {instruction}"
        new_content = _strip_fence(await complete(
            [{"role": "system", "content": system}, {"role": "user", "content": user_msg}],
            None, connection, kind="canvas",
        ))
        _push_history(canvas)
        canvas.content = new_content
    canvas.version = (canvas.version or 1) + 1
    await db.commit()
    await db.refresh(canvas)
    return _canvas_dict(canvas)


@app.post("/api/canvas/{canvas_id}/undo")
async def undo_canvas(
    canvas_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """Откатить канвас к предыдущей версии из истории."""
    canvas = await _canvas_or_403(db, canvas_id, user)
    hist = list(canvas.history or [])
    if hist:
        canvas.content = hist.pop()
        canvas.history = hist
        canvas.version = (canvas.version or 1) + 1
        await db.commit()
        await db.refresh(canvas)
    return _canvas_dict(canvas)


@app.delete("/api/canvas/{canvas_id}")
async def delete_canvas(
    canvas_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    canvas = await _canvas_or_403(db, canvas_id, user)
    await db.delete(canvas)
    await db.commit()
    return {"ok": True}


_EXPORT_MIME = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "html": "text/html; charset=utf-8",
}


async def _canvas_export_bytes(db, canvas, fmt: str) -> bytes:
    """Документ → файл. PDF — Chromium по HTML (печатные стили), запасной — docx→PDF."""
    from backend import document_service

    template = (canvas.meta or {}).get("template") or canvas_docs.norm_template(None, canvas.doc_type or "markdown")
    if canvas.kind != "document":
        # Код — как раньше: файл-документ с блоком кода.
        fenced = f"```{canvas.language or ''}\n{canvas.content or ''}\n```"
        return (document_service.markdown_to_pdf(fenced, canvas.title) if fmt == "pdf"
                else document_service.markdown_to_docx(fenced, canvas.title) if fmt == "docx"
                else canvas_docs.render_html(fenced, canvas.title, "minimal").encode("utf-8"))
    images = await canvas_docs.load_images(db, canvas.content or "", canvas.session_id)
    if fmt == "docx":
        return await asyncio.to_thread(canvas_docs.render_docx, canvas.content or "", canvas.title, images)
    doc_html = canvas_docs.render_html(canvas.content or "", canvas.title, template, images)
    if fmt == "html":
        return doc_html.encode("utf-8")
    conn = await get_connection(db)
    pdf, _how = await asyncio.to_thread(canvas_docs.html_to_pdf, doc_html, 120, conn.get("pdf_chrome") or "")
    if pdf:
        return pdf
    return await asyncio.to_thread(document_service.markdown_to_pdf, canvas.content or "", canvas.title)


def _export_disposition(title: str, ext: str) -> str:
    from urllib.parse import quote

    name = re.sub(r"[^\w\-. а-яёА-ЯЁ]+", "_", title or "document").strip() or "document"
    # Имя файла может быть кириллическим — HTTP-заголовки только latin-1, поэтому даём
    # ASCII-фолбэк + RFC 5987 (filename*) с процент-кодированием UTF-8.
    ascii_name = re.sub(r"[^A-Za-z0-9_.\-]+", "_", name) or "document"
    return f"attachment; filename=\"{ascii_name}.{ext}\"; filename*=UTF-8''{quote(name)}.{ext}"


async def _post_export_badge(db, canvas, fmt: str, data: bytes, user) -> int | None:
    """
    Плашка «📥 файл» в ленте чата (2.40.0): сообщение с вложением из Vault.
    Своя роль «file»: «последний ответ» (↻, продолжить, Хроника) её не находит,
    история модели, сводки, групповой чат и экспорт чата её пропускают.
    """
    if not canvas.session_id:
        return None
    mid = media_vault.new_id()
    name = re.sub(r"[\\/:*?\"<>|]+", "_", (canvas.title or "Документ").strip())[:120] or "Документ"
    path = os.path.join(media_vault.media_dir(), "exports", f"{mid}.{fmt}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    await asyncio.to_thread(lambda: open(path, "wb").write(data))
    mime = _EXPORT_MIME[fmt].split(";")[0]
    db.add(models.MediaItem(id=mid, session_id=canvas.session_id, owner_id=drafts.owner_of(user), kind="export",
                            mime=mime, name=f"{name}.{fmt}", size=len(data), received=len(data), path=path,
                            status="stored", gcs_status="local"))
    msg = models.Message(session_id=canvas.session_id, role="file", canvas_id=canvas.id,
                         content=f"📥 Документ «{canvas.title}» — {fmt.upper()}",
                         attachments=[{"type": "document", "mime": mime, "name": f"{name}.{fmt}", "size": len(data),
                                       "media_id": mid}],
                         author_id=user.id if user is not None else None)
    msg.swipes = [msg.content]
    db.add(msg)
    await db.commit()
    turn_events.publish({"type": "canvas", "session_id": canvas.session_id, "canvas_id": canvas.id,
                         "version": canvas.version or 1, "action": "export", "message_id": msg.id})
    return msg.id


@app.get("/api/canvas/{canvas_id}/export/{fmt}")
async def export_canvas_fmt(canvas_id: int, fmt: str, badge: bool = False, user=Depends(current_user),
                            db: AsyncSession = Depends(get_session)):
    """
    Экспорт документа Canvas: pdf (A4, колонтитулы, номера страниц — Chromium),
    docx (стили Word: заголовки, списки, таблицы, рисунки), html (самодостаточный).
    badge=true — ещё и плашка с файлом в ленте чата.
    """
    canvas = await _canvas_or_403(db, canvas_id, user)
    fmt = fmt.lower()
    if fmt not in _EXPORT_MIME:
        raise HTTPException(400, "Формат: pdf, docx или html")
    data = await _canvas_export_bytes(db, canvas, fmt)
    if badge:
        await _post_export_badge(db, canvas, fmt, data, user)
    return Response(content=data, media_type=_EXPORT_MIME[fmt],
                    headers={"Content-Disposition": _export_disposition(canvas.title, fmt)})


@app.get("/api/canvas/{canvas_id}/export")
async def export_canvas(
    canvas_id: int, fmt: str = "docx", user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """Экспорт канваса (старый адрес): ?fmt=docx|pdf|html."""
    return await export_canvas_fmt(canvas_id, fmt if fmt in _EXPORT_MIME else "docx", False, user, db)


def _detect_canvas(text: str):
    """Определить тип сгенерированной сущности: код-блок -> code, иначе document."""
    body = (text or "").strip()
    m = re.match(r"^```([\w+-]*)\n(.*)\n```$", body, re.DOTALL)
    if m:
        return "code", (m.group(1) or None), m.group(2).strip()
    return "document", None, body


def _looks_web(content: str) -> bool:
    """Похоже ли на веб-приложение (HTML) — тогда в Canvas доступен live-предпросмотр."""
    low = (content or "").lower()
    return (
        "<!doctype html" in low or "<html" in low or "<body" in low
        or ("<div" in low and ("<script" in low or "<style" in low))
    )


def _canvas_title(content: str, kind: str) -> str:
    for line in (content or "").splitlines():
        t = re.sub(r"^#+\s*", "", line.strip())
        if t:
            return t[:80]
    return "Код" if kind == "code" else "Документ"


@app.post("/api/sessions/{session_id}/canvas_generate")
async def canvas_generate(
    session_id: int, payload: dict, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """
    Сгенерировать документ/код в Канвас по запросу. Сообщение пользователя уходит в
    чат как обычно; ОТВЕТ ИИ сохраняется как Канвас, а в чат кладётся «плашка
    документа» (assistant-сообщение с canvas_id) — оно открывает Канвас по клику.
    """
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    prompt = (payload.get("prompt") or "").strip()
    raw_atts = payload.get("attachments") or []
    attachments = await _resolve_vault(session_id, user, [AttachmentIn(**a) for a in raw_atts])
    if not prompt and not attachments:
        raise HTTPException(400, "Пустой запрос")

    character = await db.get(models.Character, sess.character_id)
    connection = await get_connection(db)
    params = GenerationParams(**(payload.get("params") or {}))

    # 1. Сообщение пользователя — в чат как обычно (данные вложений — в blobs).
    user_msg = models.Message(session_id=session_id, role="user", content=prompt, attachments=[],
                              author_id=user.id if user is not None else None)
    db.add(user_msg)
    await db.flush()
    user_msg.attachments = await store_attachments(db, user_msg.id, attachments)
    await db.commit()
    media_refs.enqueue_message(user_msg.attachments, params, connection)

    # 2. Генерация (нестриминговая): просим ПОЛНЫЙ документ/код. История — ДО
    # только что сохранённой реплики: иначе её файлы ушли бы дважды (в истории
    # и текущим сообщением) и дважды съели бы окно.
    prior = (await db.execute(
        select(models.Message)
        .where(models.Message.session_id == session_id, models.Message.id < user_msg.id)
        .order_by(models.Message.id)
    )).scalars().all()
    user_content = await _user_content(prompt, attachments)
    messages = await build_context_from_db(
        db, sess, character, prompt, user_content, _ctx_budget(params),
        history=await messages_to_history_db(db, prior), history_ids=[m.id for m in prior],
        params=params,
        knowledge_chars=_kb_chars(params),
        assistant_mode=bool(params and params.assistant_mode),
        horae_tags=False,   # документ Канваса — не ход сюжета, теги Horae ему не нужны
    )
    messages.append({"role": "system", "content": (
        "Сгенерируй по запросу пользователя ПОЛНЫЙ, законченный материал (документ, "
        "статью, план или код). Верни ТОЛЬКО готовый материал в Markdown — без "
        "приветствий и разговорных вставок. Если это код — оберни его в один блок ```."
    )})
    result = await complete(messages, params, connection, kind="canvas")
    # Модель могла дописать теги Horae по привычке прошлых ходов — в документ их не пускаем.
    result = horae_state.strip_tags_text(result, partial=True)

    kind, language, content = _detect_canvas(result)
    title = _canvas_title(content, kind)

    # 3. Канвас с результатом.
    canvas = models.Canvas(
        owner_id=(user.id if user else None), session_id=session_id,
        title=title, kind=kind, language=language, content=content,
    )
    db.add(canvas)
    await db.commit()
    await db.refresh(canvas)

    # 4. Сообщение от ИИ + «плашка документа» (assistant-сообщение со ссылкой на канвас).
    # content — это нормальный ответ в чат, плашка рендерится из canvas_id отдельно.
    kind_word = "веб-приложение" if (kind == "code" and _looks_web(content)) else ("код" if kind == "code" else "документ")
    intro = (
        f"Готово! Подготовил {kind_word} «{title}» — он открыт в Canvas справа. "
        f"Нажмите карточку ниже, чтобы посмотреть и при необходимости доработать."
    )
    card = models.Message(
        session_id=session_id, role="assistant", content=intro,
        canvas_id=canvas.id, model_used=_effective_model(params, connection),
    )
    db.add(card)
    await db.commit()
    await db.refresh(card)
    canvas.source_message_id = card.id
    await db.commit()

    return {"message_id": card.id, "canvas_id": canvas.id, "title": title, "kind": kind}


@app.post("/api/sessions/{session_id}/canvas_edit")
async def canvas_edit(
    session_id: int, payload: dict, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """
    Правка УЖЕ ОТКРЫТОГО канваса: текущее содержимое + запрос уходят в модель, ответ
    ПАТЧИТ тот же канвас (новый файл/плашка НЕ создаётся). В чат — запрос пользователя
    и короткое подтверждение со ссылкой на тот же документ.
    """
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    canvas = await db.get(models.Canvas, payload.get("canvas_id"))
    if canvas is None or canvas.session_id != session_id:
        raise HTTPException(404, "Канвас не найден")
    prompt = (payload.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, "Пустой запрос")
    connection = await get_connection(db)
    params = GenerationParams(**(payload.get("params") or {}))

    db.add(models.Message(session_id=session_id, role="user", content=prompt,
                          author_id=user.id if user is not None else None))
    await db.commit()

    kind_word = "код" if canvas.kind == "code" else "документ"
    system = (
        f"Ты редактируешь {kind_word}. Внеси правку по запросу пользователя и верни "
        "ПОЛНУЮ обновлённую версию целиком — без пояснений, без приветствий и без "
        "обрамляющих ```."
    )
    user_msg = f"Текущее содержимое:\n\n{canvas.content}\n\n---\nЧто сделать: {prompt}"
    new_content = _strip_fence(await complete(
        [{"role": "system", "content": system}, {"role": "user", "content": user_msg}],
        params, connection, kind="canvas",
    ))
    _push_history(canvas)
    canvas.content = new_content
    # Тип мог уточниться (например стал кодом) — пересчитаем по содержимому.
    new_kind, new_lang, _ = _detect_canvas(new_content)
    if new_kind == "code":
        canvas.kind = "code"
        if new_lang:
            canvas.language = new_lang

    db.add(models.Message(
        session_id=session_id, role="assistant",
        content=f"✏️ Обновил «{canvas.title}» — изменения видны в Canvas справа.",
        model_used=_effective_model(params, connection),
    ))
    await db.commit()
    await db.refresh(canvas)
    return {"canvas": _canvas_dict(canvas)}


# ============================ ГЕНЕРАЦИЯ АРТА ============================
async def _collect_reference_images(db, session_id, character, msgs) -> list[str]:
    """Референс-картинки для генерации: аватар персонажа, аватар персоны, фото из чата."""
    refs: list[str] = []
    if character.avatar_path and _is_image(character.avatar_path):
        refs.append(character.avatar_path)
    sess = await db.get(models.ChatSession, session_id)
    if sess and sess.persona_id:
        p = await db.get(models.Persona, sess.persona_id)
        if p and p.avatar_path and _is_image(p.avatar_path):
            refs.append(p.avatar_path)
    # Свежие картинки из переписки (последние сообщения с вложениями-изображениями).
    # Данные тянем точечно (blob-таблица); тяжёлые не-картинки не читаются вовсе.
    for m in msgs[-8:]:
        for att in (m.attachments or []):
            if isinstance(att, dict) and att.get("type") == "image":
                data = await attachment_data(db, att, owner=m.id)
                if _is_image(data):
                    refs.append(data)
    # Без дублей, не больше 4.
    seen, uniq = set(), []
    for r in refs:
        if r not in seen:
            seen.add(r)
            uniq.append(r)
    return uniq[:4]


async def _build_art_context(db, session_id: int, payload: ImagePrompt, conn: dict):
    """
    Умная сборка данных для арта: возвращает (текст промпта, референс-картинки).
    Учитывает контекст чата, фокус-сообщение и САМУЮ СВЕЖУЮ внешность персонажей.
    """
    sess = await db.get(models.ChatSession, session_id)
    character = await db.get(models.Character, sess.character_id)
    msgs = (
        await db.execute(
            select(models.Message)
            .where(models.Message.session_id == session_id)
            .order_by(models.Message.id)
        )
    ).scalars().all()

    # Фото, прикреплённые к описанию арта — приоритетные референсы.
    attach_refs = [
        a.data for a in payload.attachments if a.type == "image" and _is_image(a.data)
    ]
    chat_refs = await _collect_reference_images(db, session_id, character, msgs)
    seen, refs = set(), []
    for r in attach_refs + chat_refs:
        if r not in seen:
            seen.add(r)
            refs.append(r)
    refs = refs[:4]

    focus_text = ""
    if payload.from_message_id:
        fm = await db.get(models.Message, payload.from_message_id)
        if fm:
            focus_text = fm.content or ""

    # Режим «по описанию»: текст пользователя — основа. Если приложены фото-референсы,
    # просим модель собрать яркий промпт по описанию + фото; иначе берём текст как есть.
    if payload.mode == "prompt" and not focus_text:
        if not attach_refs:
            return (payload.prompt or character.name), refs
        instruction = (
            "Ты пишешь яркий детальный английский промпт для генерации изображения "
            "(одним абзацем, без вступлений). Опиши картинку по описанию пользователя, "
            "опираясь на приложенные фото-референсы (внешность, детали)."
        )
        uc: list = [{"type": "text", "text": "Описание: " + (payload.prompt or "")}]
        for r in refs:
            uc.append({"type": "image_url", "image_url": {"url": r}})
        crafted = (await complete(
            [{"role": "system", "content": instruction}, {"role": "user", "content": uc}],
            None, conn, kind="image-prompt",
        )).strip()
        return (crafted or payload.prompt or character.name), refs

    n = 6 if payload.mode == "scene" else 24
    recent = [m for m in msgs if m.content][-n:]
    transcript = "\n".join(f"{m.speaker_name or m.role}: {m.content}" for m in recent)

    target = "последнюю сцену" if payload.mode == "scene" else "общую картину происходящего"
    instruction = (
        "Ты пишешь яркий детальный промпт для генерации изображения (на английском, "
        "одним абзацем, без вступлений и пояснений). Опиши " + target + ". "
        "КРАЙНЕ ВАЖНО: используй САМУЮ СВЕЖУЮ внешность персонажей — если за время "
        "диалога их вид менялся (одежда, причёска, раны, поза, обстановка), отрази "
        "ПОСЛЕДНЕЕ состояние. Приложенные картинки — базовая внешность персонажа/ролевика "
        "и/или сцены из чата, опирайся на них."
    )
    if payload.prompt:
        instruction += " Пожелание пользователя: " + payload.prompt + "."

    text = ""
    if focus_text:
        text += "Особый акцент на этом моменте: " + focus_text + "\n\n"
    text += f"Персонаж: {character.name}\n\nДиалог:\n{transcript}"

    user_content: list = [{"type": "text", "text": text}]
    for r in refs:
        user_content.append({"type": "image_url", "image_url": {"url": r}})

    crafted = (await complete(
        [{"role": "system", "content": instruction}, {"role": "user", "content": user_content}],
        None,
        conn,
        kind="image-prompt",
    )).strip()
    return (crafted or payload.prompt or character.name), refs


@app.post("/api/sessions/{session_id}/image")
async def make_image(
    session_id: int, payload: ImagePrompt, db: AsyncSession = Depends(get_session)
):
    """
    Умная генерация арта из чата: собирает промпт по контексту/сообщению + референс-
    картинки (аватары и фото из чата, с учётом последней внешности). Генерирует через
    chat-модель (если включено «через чат») или через image_generation.
    """
    conn = await get_connection(db)
    try:
        prompt, refs = await _build_art_context(db, session_id, payload, conn)
        if conn.get("image_via_chat"):
            url = await generate_image_chat(prompt, refs, conn)
        else:
            url = await generate_image(prompt, conn, size=payload.size)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Ошибка генерации изображения: {exc}")
    if not url:
        raise HTTPException(502, "Провайдер не вернул изображение")

    content = f"![{prompt[:80]}]({url})"
    db.add(
        models.Message(
            session_id=session_id,
            role="assistant",
            content=content,
            swipes=[content],
            active_swipe=0,
        )
    )
    await db.commit()
    return {"ok": True}


# ==================== КОНВЕЙЕР ГЕНЕРАЦИИ ====================
async def _start_group_turn(session_id, content, attachments, params, db, reply_to_message_id=None,
                            save_user=True, kind="group", author_id=None) -> str:
    """
    Ход в групповом чате: сохраняем реплику пользователя и запускаем сценарий, где
    последовательно отвечают выбранные персонажи (по упоминанию / режиссёр / по кругу).
    save_user=False — повтор хода (retry): реплика уже в БД, второй раз не сохраняем.
    """
    sess = await db.get(models.ChatSession, session_id)
    reply_to_message_id = await _own_reply_id(db, session_id, reply_to_message_id)
    members = await group_chat.load_members(db, session_id)
    connection = await get_connection(db)
    director = sess.director

    original_content = content  # с командами — сохраним в чат, чтобы их было видно
    # Режиссёрские команды пользователя: +Имя (вызвать, по порядку), -Имя (исключить).
    forced, excluded, cleaned = group_chat.parse_director_directives(content, members)
    forced_ids = [m.id for m in forced]
    excluded_ids = {m.id for m in excluded}
    # В ЧАТЕ команды СОХРАНЯЕМ (пользователь видит, что он задал; работает и retry),
    # а МОДЕЛИ отдаём реплику без команд — их вырезает build_group_messages.
    content = cleaned  # для выбора отвечающих (mention/режиссёр)

    if save_user:
        msg = models.Message(
            session_id=session_id, role="user", content=original_content,
            attachments=[], reply_to_id=reply_to_message_id, author_id=author_id,
        )
        db.add(msg)
        await db.flush()
        msg.attachments = await store_attachments(db, msg.id, attachments)
        await db.commit()
        media_refs.enqueue_message(msg.attachments, params, connection)

    model_used = _effective_model(params, connection)

    async def runner(job):
        # Решаем, кто отвечает (читаем актуальную историю в свежей сессии).
        async with AsyncSessionLocal() as rdb:
            rmembers = await group_chat.load_members(rdb, session_id)
            msgs = (
                await rdb.execute(
                    select(models.Message)
                    .where(models.Message.session_id == session_id)
                    .order_by(models.Message.id)
                )
            ).scalars().all()
            authors = await messenger.author_labels(rdb, await rdb.get(models.ChatSession, session_id))
        last_assistant = next((m for m in reversed(msgs) if m.role == "assistant"), None)
        last_speaker = last_assistant.speaker_name if last_assistant else None
        transcript = "\n".join(
            (f"{m.speaker_name or 'Персонаж'}: {m.content}" if m.role == "assistant"
             else f"{authors.get(m.author_id) or 'Пользователь'}: {m.content}")
            for m in msgs
        )

        if forced_ids:
            # Явный приказ «+Имя»: отвечают ровно эти и в заданном порядке.
            by_id = {m.id: m for m in rmembers}
            chosen = [by_id[i] for i in forced_ids if i in by_id]
        else:
            chosen = group_chat.mentioned_responders(content, rmembers)
            if not chosen and director:
                chosen = await group_chat.director_pick(
                    rmembers, transcript, connection, params=params, last_user=content
                )
            if not chosen:
                # Никто не упомянут и режиссёр выключен/промолчал — отвечает следующий
                # по кругу. Так на реплику пользователя ВСЕГДА кто-то реагирует.
                chosen = group_chat.round_robin_next(rmembers, last_speaker)
        # Исключения «-Имя» убирают персонажей из очереди.
        if excluded_ids:
            chosen = [m for m in chosen if m.id not in excluded_ids]
            if not chosen and not forced_ids:
                allowed = [m for m in rmembers if m.id not in excluded_ids]
                chosen = group_chat.round_robin_next(allowed, last_speaker) if allowed else []

        saved_ids: list[int] = []

        async def _save_reply(character, text: str) -> None:
            # Стадия saving: Stop в это время не рвёт запись (см. generation.cancel),
            # а лишь не даёт ответить следующим персонажам.
            generation_manager.set_stage(job, "saving")
            async with AsyncSessionLocal() as rdb:
                clean, meta = await horae_engine.split_reply(rdb, session_id, text)
                msg = models.Message(
                    session_id=session_id, role="assistant", content=clean,
                    swipes=[clean], active_swipe=0,
                    speaker_name=character.name, model_used=model_used,
                    horae=horae_engine.with_meta(None, 0, meta) if meta else None,
                )
                rdb.add(msg)
                await rdb.commit()
                saved_ids.append(msg.id)
                job.message_id = msg.id
            # Реплика записана, а очередь идёт дальше (пауза, следующий персонаж):
            # это снова ожидание модели — с пульсом, и новый ход видит «занято» сразу.
            generation_manager.set_stage(job, "waiting")

        # Пауза между ответами персонажей: несколько запросов подряд быстро
        # выбирают квоту токенов-в-минуту у Vertex (429). Разносим их во времени.
        reply_delay = settings.GROUP_REPLY_DELAY
        async with AsyncSessionLocal() as rdb:
            ui = await rdb.get(models.AppSetting, "ui")
        if ui and isinstance(ui.value, dict) and ui.value.get("group_reply_delay") is not None:
            try:
                reply_delay = max(0.0, float(ui.value["group_reply_delay"]))
            except (TypeError, ValueError):
                pass

        for i, character in enumerate(chosen):
            if job.stopping:
                break  # Stop или потолок хода: следующие персонажи не отвечают
            # Перед каждым ответом, КРОМЕ первого, — пауза (даёт квоте восстановиться).
            if i > 0 and reply_delay > 0:
                job.broadcast({"type": "waiting", "seconds": reply_delay})
                await asyncio.sleep(reply_delay)
                if job.stopping:
                    break
            job.broadcast({"type": "speaker", "name": character.name, "character_id": character.id})
            async with AsyncSessionLocal() as rdb:
                rsess = await rdb.get(models.ChatSession, session_id)
                messages = await group_chat.build_group_messages(
                    rdb, rsess, character, _ctx_budget(params),
                    send_avatars=bool(params and params.send_avatars),
                    knowledge_chars=_kb_chars(params), params=params,
                )
            # Стрим персонажа — во внутренней задаче job: Stop прерывает только
            # ожидание модели, а написанное сохраняется (раньше терялось).
            text, exc = await generation_manager.stream_part(
                job, lambda on_thought, on_notice: stream_completion(
                    messages, params, connection, on_thought=on_thought, on_notice=on_notice))
            # НЕ теряем уже написанное: сохраняем частичный текст (сбой одного
            # персонажа, в т.ч. [Errno 5], или Stop), затем пробрасываем ошибку
            # выше (клиент увидит баннер, но реплика не «исчезнет»).
            if text.strip() and not job.discard:
                await _save_reply(character, text)
                job.broadcast({"type": "speaker_done", "name": character.name})
            if exc is not None:
                raise exc
        # Ход группы завершён — освежаем авто-сводку сюжета (фоном).
        _spawn_bg(_maybe_update_summary(session_id))
        _spawn_bg(horae_tasks.after_turn(session_id, list(saved_ids)))
        if user_memory.schedule(session_id):
            _spawn_bg(user_memory.maybe_update(session_id))

    job_id = uuid.uuid4().hex
    await generation_manager.start_runner(job_id, session_id, runner, kind=kind)
    return job_id


async def _foreign_turn(session_id: int, user) -> None:
    """
    Реплику написал не владелец чата (друг, админ в чужом чате): у сообщений нет
    автора, и память о пользователе владельца приписала бы её владельцу —
    указатель уходит за неё.
    """
    if user is None:
        return
    async with AsyncSessionLocal() as db:
        sess = await db.get(models.ChatSession, session_id)
        if sess is not None and sess.owner_id != user.id:
            await user_memory.skip_to_end(db, session_id)
            await db.commit()


async def _own_reply_id(db, session_id: int, reply_to_message_id) -> int | None:
    """
    id сообщения, на которое отвечают, — только если оно из ЭТОГО чата.

    Браузер мог прислать id из другого чата: «Ответить» нажали в одном чате,
    перешли в другой, и выбор ответа не сбросился (плашка не видна — сообщения
    в этом чате нет). Тогда цитата чужого чата незаметно уходила модели
    приставкой «(В ответ на …)» и дальше жила в истории — модель «вспоминала»
    то, что обсуждалось совсем в другом чате.
    """
    if not reply_to_message_id:
        return None
    try:
        rid = int(reply_to_message_id)
    except (TypeError, ValueError):
        return None
    rep = await db.get(models.Message, rid)
    return rid if rep is not None and rep.session_id == session_id else None


async def _reply_prefix(db, reply_to_message_id, session_id: int | None = None) -> str:
    """Текст-приставка «(В ответ на …)» — чтобы модель поняла, к чему обращаются."""
    if not reply_to_message_id:
        return ""
    rep = await db.get(models.Message, reply_to_message_id)
    if not rep or not rep.content:
        return ""
    if session_id is not None and rep.session_id != session_id:
        return ""   # сообщение другого чата — не подмешиваем (см. _own_reply_id)
    who = rep.speaker_name or ("твоё сообщение" if rep.role == "assistant" else "сообщение пользователя")
    return f"(В ответ на {who}: «{rep.content[:300]}»)\n"


async def _start_user_turn(session_id, content, attachments, params, db, reply_to_message_id=None,
                           author_id=None) -> str:
    """Сохранить сообщение пользователя -> собрать контекст -> запустить генерацию."""
    sess = await db.get(models.ChatSession, session_id)
    if not sess:
        raise HTTPException(404, "Сессия не найдена")
    reply_to_message_id = await _own_reply_id(db, session_id, reply_to_message_id)
    if sess.is_group:
        return await _start_group_turn(session_id, content, attachments, params, db, reply_to_message_id,
                                       author_id=author_id)
    character = await db.get(models.Character, sess.character_id)
    connection = await get_connection(db)

    # Для модели добавляем ссылку на сообщение, на которое отвечает пользователь.
    # В общем чате реплика подписана автором — как и реплики людей в истории.
    labels = await messenger.author_labels(db, sess)
    model_text = (await _reply_prefix(db, reply_to_message_id, session_id)) \
        + messenger.label(content, labels.get(author_id))
    user_content = await _user_content(model_text, attachments)
    # Контекст строим ДО сохранения нового сообщения (иначе оно задвоится).
    messages = await build_context_from_db(
        db, sess, character, model_text, user_content, _ctx_budget(params),
        send_avatars=bool(params and params.send_avatars),
        knowledge_chars=_kb_chars(params),
        web_access=bool(params and params.web_access),
        assistant_mode=bool(params and params.assistant_mode),
        params=params,
    )
    msg = models.Message(
        session_id=session_id,
        role="user",
        content=content,
        attachments=[],
        reply_to_id=reply_to_message_id,
        author_id=author_id,
    )
    db.add(msg)
    await db.flush()
    # Тяжёлый base64 — в blob-таблицу, в сообщении остаётся лёгкая мета.
    msg.attachments = await store_attachments(db, msg.id, attachments)
    await db.commit()
    # Файлы реплики — первыми в очередь загрузки в хранилище модели: к следующему
    # ходу они, скорее всего, пойдут ссылкой, а не целиком.
    media_refs.enqueue_message(msg.attachments, params, connection)

    job_id = uuid.uuid4().hex
    # Инструменты чата (2.34.0): картинка по ходу ответа. Контекст привязан к
    # задаче хода (она копирует его при создании) и снимается сразу после.
    vault_ids = set((await db.execute(select(models.MediaItem.id).where(
        models.MediaItem.session_id == session_id, models.MediaItem.status == "stored"))).scalars().all())
    voice_cfg = None
    if getattr(params, "studio", False):
        from backend import voice

        voice_cfg = await voice.load(db)
    # Canvas Studio (2.40.0): снимок открытого документа (с правками человека) —
    # в конец контекста; инструменты документов — по настройке doc_tools.
    canvas_on, open_canvas = await _canvas_for_turn(db, session_id, params, content, messages)
    tc_new = chat_tools.ToolContext(
        session_id=session_id, connection=connection, vault_ids=vault_ids, voice=voice_cfg,
        current_images=[_attachment_data_uri(a, a.mime or "image/png") for a in attachments or []
                        if a.type == "image" and not a.media_id and a.data])
    tc_new.canvas = canvas_on
    tc_new.canvas_id = open_canvas.id if open_canvas is not None else None
    tc_new.owner_id = int(sess.owner_id or 0)
    tc_new.chat_model = _effective_model(params, connection)
    # «Мозг» Veo Studio (2.41.0): в ходе со Студией отвечает модель из
    # «Маршрутизации задач» (по умолчанию — модель чата). Как и модель чата, она
    # идёт на активный аккаунт, а с префиксом в имени — на свой. Подключение
    # хода не подменяется: запасная модель и повторы остаются на том же аккаунте.
    gen_params, gen_conn = params, connection
    if getattr(params, "studio", False):
        brain = llm_gateway.role_value(connection, "studio_model")
        if brain and brain != llm_gateway.CHAT:
            gen_params = params.model_copy(update={"model": brain})
    tool_tok = chat_tools.bind(tc_new)
    try:
        await generation_manager.start(
            job_id,
            session_id,
            messages,
            gen_params,
            on_complete=_make_persist_new(_effective_model(gen_params, gen_conn)),
            connection=gen_conn,
            kind="send",
        )
    finally:
        chat_tools.unbind(tool_tok)
    return job_id


async def _start_regenerate(session_id, params, db, kind="regenerate") -> str:
    """
    Перегенерация: создаёт НОВЫЙ свайп для последнего ответа ассистента.
    Контекст собирается БЕЗ этого ответа (модель заново отвечает на ту же реплику).
    """
    sess = await db.get(models.ChatSession, session_id)
    if not sess:
        raise HTTPException(404, "Сессия не найдена")
    character = await db.get(models.Character, sess.character_id)
    connection = await get_connection(db)

    msgs = (
        await db.execute(
            select(models.Message)
            .where(models.Message.session_id == session_id)
            .order_by(models.Message.id)
        )
    ).scalars().all()

    # Последний ответ ассистента — его и будем дополнять новым свайпом.
    target = next((m for m in reversed(msgs) if m.role == "assistant"), None)
    if not target:
        raise HTTPException(400, "Нет ответа ассистента для перегенерации")
    # Последняя реплика пользователя перед этим ответом.
    last_user = next(
        (m for m in reversed(msgs) if m.role == "user" and m.id < target.id), None
    )
    user_text = last_user.content if last_user else ""
    boundary_id = last_user.id if last_user else target.id
    # История сохраняет вложения (модель «видит» прежние файлы); данные — из blobs.
    prior = [m for m in msgs if m.id < boundary_id]
    history = await messages_to_history_db(db, prior)
    # Файлы самой реплики тоже видны модели (раньше при перегенерации они
    # терялись): заготовками, ссылками или целиком — см. backend/media_refs.py.
    user_content = media_refs.history_content(
        user_text, (last_user.attachments if last_user else None), current=True, priority=2)
    messages = await build_context_from_db(
        db,
        sess,
        character,
        user_text,
        user_content,
        _ctx_budget(params),
        history=history,
        # id по элементам истории: без них окно памяти не знает, что уже в
        # сводке, и из переданной истории ничего не выбрасывает.
        history_ids=[m.id for m in prior],
        knowledge_chars=_kb_chars(params),
        web_access=bool(params and params.web_access),
        assistant_mode=bool(params and params.assistant_mode),
        params=params,
    )

    job_id = uuid.uuid4().hex
    await generation_manager.start(
        job_id,
        session_id,
        messages,
        params,
        on_complete=_make_persist_swipe(target.id, _effective_model(params, connection)),
        connection=connection,
        kind=kind,
    )
    return job_id


async def _start_continue(session_id, params, db) -> str:
    """
    «Продолжить»: дописывает последний ответ ассистента дальше. Контекст — диалог
    до этого ответа + сам ответ + просьба продолжить с того места, где оборвалось.
    """
    sess = await db.get(models.ChatSession, session_id)
    if not sess:
        raise HTTPException(404, "Сессия не найдена")
    character = await db.get(models.Character, sess.character_id)
    connection = await get_connection(db)

    msgs = (
        await db.execute(
            select(models.Message)
            .where(models.Message.session_id == session_id)
            .order_by(models.Message.id)
        )
    ).scalars().all()
    target = next((m for m in reversed(msgs) if m.role == "assistant"), None)
    if not target:
        raise HTTPException(400, "Нет ответа ассистента для продолжения")
    last_user = next(
        (m for m in reversed(msgs) if m.role == "user" and m.id < target.id), None
    )
    user_text = last_user.content if last_user else ""
    boundary_id = last_user.id if last_user else target.id
    # История сохраняет вложения (модель «видит» прежние файлы); данные — из blobs.
    prior = [m for m in msgs if m.id < boundary_id]
    history = await messages_to_history_db(db, prior)
    user_content = media_refs.history_content(
        user_text, (last_user.attachments if last_user else None), current=True, priority=2)
    messages = await build_context_from_db(
        db, sess, character, user_text, user_content, _ctx_budget(params),
        history=history, history_ids=[m.id for m in prior],
        knowledge_chars=_kb_chars(params),
        web_access=bool(params and params.web_access),
        assistant_mode=bool(params and params.assistant_mode),
        params=params,
    )
    # Уже написанный ответ + явная просьба продолжить именно его.
    messages.append({"role": "assistant", "content": target.content})
    messages.append({
        "role": "user",
        "content": "Продолжи свой предыдущий ответ ровно с того места, где он оборвался. "
                   "Не повторяй уже написанное и не начинай заново.",
    })

    job_id = uuid.uuid4().hex
    await generation_manager.start(
        job_id,
        session_id,
        messages,
        params,
        on_complete=_make_persist_continue(target.id, _effective_model(params, connection)),
        connection=connection,
        kind="continue",
    )
    return job_id


async def _start_retry(session_id, params, db) -> str:
    """
    Повторная генерация после сбоя/обрыва/ручной остановки. Если диалог кончается
    репликой ПОЛЬЗОВАТЕЛЯ (ответ так и не родился) — отвечаем на неё заново, НЕ
    сохраняя её второй раз; иначе — новый свайп последнего ответа (= regenerate).
    """
    sess = await db.get(models.ChatSession, session_id)
    if not sess:
        raise HTTPException(404, "Сессия не найдена")
    msgs = (
        await db.execute(
            select(models.Message)
            .where(models.Message.session_id == session_id)
            .order_by(models.Message.id)
        )
    ).scalars().all()
    msgs = [m for m in msgs if m.role != "file"]   # плашки экспорта документа — не реплики
    last = msgs[-1] if msgs else None
    if not last or last.role != "user":
        return await _start_regenerate(session_id, params, db, kind="retry")
    return await _start_answer(session_id, params, db, last, msgs=msgs, kind="retry")


async def _start_answer(session_id, params, db, target, msgs=None, kind="send") -> str:
    """
    Ответ персонажа на УЖЕ сохранённую реплику target (retry, общий чат 2.27.0).

    Контекст: вся история, кроме target, + target как текущее сообщение. В
    общем чате после target могли прийти реплики людей друг другу — модель
    видит их до неё, а отвечает на неё.
    """
    sess = await db.get(models.ChatSession, session_id)
    if not sess:
        raise HTTPException(404, "Сессия не найдена")
    if msgs is None:
        msgs = (
            await db.execute(
                select(models.Message)
                .where(models.Message.session_id == session_id)
                .order_by(models.Message.id)
            )
        ).scalars().all()
    if sess.is_group:
        # Реплика уже в БД (runner группы читает историю из неё) — не дублируем.
        return await _start_group_turn(session_id, target.content, [], params, db, save_user=False,
                                       kind=kind if kind == "retry" else "group")

    character = await db.get(models.Character, sess.character_id)
    connection = await get_connection(db)
    labels = await messenger.author_labels(db, sess)
    text = (await _reply_prefix(db, target.reply_to_id, session_id)) \
        + messenger.label(target.content or "", labels.get(target.author_id))
    # Файлы реплики — заготовками: готовая ссылка на хранилище (если сбой был
    # из-за размера, повтор с ней лёгкий), иначе целиком, как в исходном ходе.
    # Данные читает stream_completion.
    user_content = media_refs.history_content(text, target.attachments, current=True, priority=2)
    # Контекст: история без этой реплики + сама реплика как текущее сообщение —
    # ровно то же, что видел бы _start_user_turn, но без повторного сохранения.
    prior = [m for m in msgs if m.id != target.id]
    history = await messages_to_history_db(db, prior)
    messages = await build_context_from_db(
        db, sess, character, text, user_content, _ctx_budget(params),
        history=history, history_ids=[m.id for m in prior],
        send_avatars=bool(params and params.send_avatars),
        knowledge_chars=_kb_chars(params),
        web_access=bool(params and params.web_access),
        assistant_mode=bool(params and params.assistant_mode),
        params=params,
    )
    job_id = uuid.uuid4().hex
    await generation_manager.start(
        job_id,
        session_id,
        messages,
        params,
        on_complete=_make_persist_new(_effective_model(params, connection)),
        connection=connection,
        kind=kind,
    )
    return job_id


# ==================== ОДИН ХОД НА ЧАТ ====================
# Замки старта хода по чатам. Проверка «в чате уже идёт ответ» и регистрация
# нового job должны идти под одним замком: контекст собирается долго (секунды),
# и две отправки подряд (двойной клик, вторая вкладка, retry после F5) иначе
# обе видели «свободно» и запускали два параллельных ответа на одну реплику.
_turn_start_locks: dict = {}
# Сколько ждать, пока остановленный (или уже сохраняющий ответ) ход закончится,
# прежде чем начать новый: «Стоп» и сразу «Дописать».
TURN_HANDOFF_WAIT = 15
_turn_log = logging.getLogger("aichat.turns")


class TurnBusy(Exception):
    """В чате уже идёт ответ — второй ход не запускаем (клиент подписывается на этот)."""

    def __init__(self, job):
        super().__init__("В этом чате уже идёт ответ")
        self.job = job


async def _guarded_turn(session_id: int, start) -> str:
    """
    Запустить ход start() (корутина-фабрика → job_id), если в чате нет другого.
    Остановленный или сохраняющий ход дожидаемся (до TURN_HANDOFF_WAIT с),
    идущий — TurnBusy.
    """
    async with horae_engine.loop_lock(_turn_start_locks, session_id):
        job = generation_manager.active_for(session_id)
        if job is not None and (job.cancel_requested or job.stage == "saving"):
            await generation_manager.wait_done(job, TURN_HANDOFF_WAIT)
            job = generation_manager.active_for(session_id)
        if job is not None:
            raise TurnBusy(job)
        # Человек ждёт ответа: фоновые запросы к модели не начинаются, пока
        # собирается контекст, а идущие проходы памяти останавливаются после
        # текущего запроса (2.22.0, см. llm_gateway._yield_to_users).
        memory_service.yield_to_turns()
        t0 = time.monotonic()
        bg = llm_gateway.background_inflight()
        with llm_gateway.turn_preparing():
            job_id = await start()
        started = generation_manager.get(job_id)
        if started is not None:
            started.prep_s = time.monotonic() - t0
            started.bg_at_start = bg
        return job_id


def _busy_response(job) -> JSONResponse:
    return JSONResponse(
        {"detail": "В этом чате уже идёт ответ", "job_id": job.job_id, "kind": job.kind},
        status_code=409,
    )


# ==================== ОБЩИЙ ЧАТ КАК МЕССЕНДЖЕР (2.27.0) ====================
# Реплики персонажу, пришедшие, пока он отвечает: {чат: (id реплики, params)} —
# после текущего хода он ответит на последнюю из них (видя и остальные).
_answer_queue: dict[int, tuple[int, object]] = {}
_answer_waiters: dict[int, asyncio.Task] = {}
ANSWER_QUEUE_ROUNDS = 20
ANSWER_WAIT = 900


def _publish_address(session_id: int, message_id: int, address: str, queued: bool = False) -> None:
    turn_events.publish({"type": "message_address", "session_id": session_id,
                         "message_id": message_id, "address": address, "queued": queued})


async def _messenger_post(session_id: int, content: str, attachments, params, user,
                          reply_to_message_id=None, address=None) -> dict:
    """
    Реплика в общий чат с несколькими людьми: сохраняем и СРАЗУ показываем всем
    (message_new на шине), потом решаем, кому она (backend/messenger.py).
    Персонажу — ход (или очередь, если он сейчас отвечает другому), людям —
    только публикация. Ответ: {message_id, address, job_id?, queued?}.
    """
    author_id = user.id if user is not None else None
    async with AsyncSessionLocal() as db:
        sess = await db.get(models.ChatSession, session_id)
        reply_to = await _own_reply_id(db, session_id, reply_to_message_id)
        msg = models.Message(session_id=session_id, role="user", content=content or "",
                             attachments=[], reply_to_id=reply_to, author_id=author_id)
        db.add(msg)
        await db.flush()
        msg.attachments = await store_attachments(db, msg.id, attachments)
        await db.commit()
        connection = await get_connection(db)
        media_refs.enqueue_message(msg.attachments, params, connection)
        message_id = msg.id
        turn_events.publish({"type": "message_new", "session_id": session_id,
                             "message_id": message_id, "author_id": author_id})
        # Пока решаем — фон не начинает запросов (как при сборке контекста хода).
        with llm_gateway.turn_preparing():
            where, how = await messenger.decide(db, sess, msg, connection, explicit=address)
        msg.address = where
        await db.commit()
    _turn_log.info("Общий чат %s: реплика %s → %s (%s)", session_id, message_id, where, how)
    out = {"message_id": message_id, "address": where, "decided_by": how}
    if where != messenger.AI:
        _publish_address(session_id, message_id, where)
        return out
    try:
        async with AsyncSessionLocal() as db:
            target = await db.get(models.Message, message_id)
            out["job_id"] = await _guarded_turn(
                session_id, lambda: _start_answer(session_id, params, db, target))
    except TurnBusy as busy:
        _queue_answer(session_id, message_id, params)
        out.update(queued=True, busy_job_id=busy.job.job_id)
    _publish_address(session_id, message_id, where, queued=bool(out.get("queued")))
    return out


def _queue_answer(session_id: int, message_id: int, params) -> None:
    prev = _answer_queue.get(session_id)
    if prev is None or prev[0] <= message_id:
        _answer_queue[session_id] = (message_id, params)
        if prev is not None and prev[0] != message_id:
            # Ответ будет на новую реплику (он увидит и прежнюю) — со старой снимаем «в очереди».
            _publish_address(session_id, prev[0], messenger.AI)
    task = _answer_waiters.get(session_id)
    if task is None or task.done():
        _answer_waiters[session_id] = asyncio.create_task(_answer_waiter(session_id))


def _drop_answer_queue(session_id: int) -> None:
    item = _answer_queue.pop(session_id, None)
    if item is not None:
        _publish_address(session_id, item[0], messenger.AI)


async def _answer_waiter(session_id: int) -> None:
    """Дождаться конца идущего хода и ответить на реплики из очереди."""
    try:
        for _ in range(ANSWER_QUEUE_ROUNDS):
            job = generation_manager.active_for(session_id)
            if job is not None:
                await generation_manager.wait_done(job, ANSWER_WAIT)
            item = _answer_queue.pop(session_id, None)
            if item is None:
                return
            message_id, params = item
            try:
                async with AsyncSessionLocal() as db:
                    target = await db.get(models.Message, message_id)
                    if target is None or target.session_id != session_id:
                        continue
                    await _guarded_turn(session_id, lambda: _start_answer(session_id, params, db, target))
                _publish_address(session_id, message_id, messenger.AI)
            except TurnBusy:
                # Кто-то успел начать ход раньше — ждём и его.
                _answer_queue.setdefault(session_id, item)
            except Exception:  # noqa: BLE001 — сбой одного ответа не роняет очередь
                _turn_log.exception("Очередь ответов чата %s: не удалось ответить на %s",
                                    session_id, message_id)
                _publish_address(session_id, message_id, messenger.AI)
    finally:
        if _answer_waiters.get(session_id) is asyncio.current_task():
            _answer_waiters.pop(session_id, None)


async def _answer_message(session_id: int, message_id: int, params, user) -> dict:
    """«Позвать персонажа»: ответить на реплику, которую отнесли людям."""
    async with AsyncSessionLocal() as db:
        target = await db.get(models.Message, message_id)
        if target is None or target.session_id != session_id or target.role != "user":
            raise HTTPException(404, "Сообщение не найдено")
        target.address = messenger.AI
        await db.commit()
    out = {"message_id": message_id, "address": messenger.AI}
    try:
        async with AsyncSessionLocal() as db:
            target = await db.get(models.Message, message_id)
            out["job_id"] = await _guarded_turn(
                session_id, lambda: _start_answer(session_id, params, db, target))
    except TurnBusy as busy:
        _queue_answer(session_id, message_id, params)
        out.update(queued=True, busy_job_id=busy.job.job_id)
    _publish_address(session_id, message_id, messenger.AI, queued=bool(out.get("queued")))
    return out


async def _is_messenger_chat(session_id: int) -> bool:
    async with AsyncSessionLocal() as db:
        return await messenger.is_messenger(db, await db.get(models.ChatSession, session_id))


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    return str(exc) or exc.__class__.__name__


async def _query_auth(params, headers=None) -> tuple[int | None, object]:
    """
    Опознание для WebSocket и SSE: их пути не под /api/, AccessMiddleware их не
    видит, а EventSource не умеет слать заголовки. Код/токен — из query
    (token, code или access_code), заголовки — запасной путь.
    Возвращает (None, user) при успехе (user=None в режиме без аккаунтов) или
    (401, None).
    """
    headers = headers or {}
    sec = admin_service.security_cache()
    if sec.get("accounts_enabled"):
        token = params.get("token", "") or headers.get("x-user-token", "")
        async with AsyncSessionLocal() as db:
            user = await accounts.user_from_token(db, token)
        return (401, None) if user is None else (None, user)
    code = sec.get("access_code") or ""
    if code:
        given = params.get("code", "") or params.get("access_code", "") or headers.get("x-access-code", "")
        ap = sec.get("admin_password") or ""
        adm = headers.get("x-admin-password", "")
        if given != code and not (ap and (given == ap or adm == ap)):
            return 401, None
    return None, None


# Растёт при удалении чата: кэши «доступен ли чат» в /sse/events сбрасываются.
_sse_access_epoch = [0]


async def _same_user(request: Request, user) -> bool:
    """Токен потока всё ещё даёт того же пользователя с той же ролью."""
    status, now = await _query_auth(request.query_params, request.headers)
    return not status and now is not None and now.id == user.id and now.role == user.role


async def _session_access(session_id: int, user) -> bool:
    """Доступ к чату для путей без Depends(get_session) (WS, SSE): своя короткая сессия БД."""
    async with AsyncSessionLocal() as db:
        return await _can_access_session(db, await db.get(models.ChatSession, session_id), user)


async def _job_access(db, job, user) -> bool:
    """Доступ к ходу = доступ к его чату. Без аккаунтов — всем, кто прошёл код доступа."""
    if user is None:
        return True
    return await _can_access_session(db, await db.get(models.ChatSession, job.session_id), user)


# ==================== WEBSOCKET (основной стриминг) ====================
@app.websocket("/ws/chat/{session_id}")
async def ws_chat(websocket: WebSocket, session_id: int):
    """
    Входящие сообщения от клиента:
      {"type":"user_message","content":"...","attachments":[...],"params":{...},"client_id":"..."}
      {"type":"regenerate","params":{...},"client_id":"..."} — новый вариант последнего ответа
      {"type":"continue","params":{...},"client_id":"..."}   — дописать последний ответ
      {"type":"retry","params":{...},"client_id":"..."}      — повторить ход после сбоя/остановки
      {"type":"stop"}                            — остановить идущий ход ЧАТА
      {"type":"ping"}                            — пульс → {"type":"pong"}

    Исходящие на ход: {"type":"accepted","client_id"} и {"type":"status","stage":"preparing"}
    сразу; затем {"type":"job","job_id","kind","client_id"} и события job до 'done'
    (token, thought, status, notice, fallback, speaker…, error, done — с job_id и seq).
    Если в чате уже идёт ответ: {"type":"busy","job_id","kind","client_id"} и
    пересылка событий того хода. Старт упал: {"type":"error","content","client_id"}
    и {"type":"done","client_id"}. При подключении к чату с идущим ходом —
    {"type":"job","job_id","kind","resumed":true} и его события.

    Ход стартует в отдельной задаче: сборка контекста занимает секунды (память,
    поиск по истории), и всё это время цикл приёма отвечает на ping и stop —
    раньше клиент не получал pong, рвал сокет и терял ход.
    """
    status, ws_user = await _query_auth(websocket.query_params, websocket.headers)
    if status:
        await websocket.close(code=4401)
        return
    # Доступ к чату: владелец, тот, с кем поделились, или админ.
    if ws_user is not None and not await _session_access(session_id, ws_user):
        await websocket.close(code=4403)
        return
    # Владелец хода для панели отладки. Фоновые задачи генерации создаются из
    # этого контекста и наследуют пометку (режим без аккаунтов: владелец один).
    debug_log.set_owner(getattr(ws_user, "id", None))

    await websocket.accept()
    send_lock = asyncio.Lock()
    forward_task: asyncio.Task | None = None
    forward_job_id: str | None = None
    turn_tasks: set = set()
    side_tasks: set = set()   # реплики общего чата во время ответа (2.27.0)
    stop_pending = False

    async def send(event: dict) -> bool:
        # Отправки идут из цикла приёма, задачи хода и пересылки — по очереди.
        try:
            async with send_lock:
                await websocket.send_json(event)
            return True
        except Exception:  # noqa: BLE001 — клиент отключился; ход живёт в фоне
            return False

    async def forward(job):
        """Пересылает события генерации клиенту до 'done' (ошибка — не конец: за ней идёт 'done')."""
        queue = job.subscribe()
        try:
            while True:
                event = await queue.get()
                if not await send(event):
                    break
                if event["type"] == "done":
                    break
        finally:
            job.unsubscribe(queue)

    def follow(job) -> None:
        """Подписать сокет на ход (одна пересылка за раз, без дублей одного job)."""
        nonlocal forward_task, forward_job_id
        if forward_task and not forward_task.done():
            if forward_job_id == job.job_id:
                return
            forward_task.cancel()
        forward_job_id = job.job_id
        forward_task = asyncio.create_task(forward(job))

    async def posted(res: dict, client_id, side: bool = False) -> None:
        """
        Реплика в общем чате опубликована; ход персонажа — если он отвечает сразу.
        side — реплика ушла, пока на экране идёт ответ: ход на экране не трогаем
        (ни «Стоп», ни follow сокета); её ответ страница подхватит по шине.
        """
        nonlocal stop_pending
        await send({"type": "posted", "client_id": client_id, **res})
        job_id = res.get("job_id")
        job = generation_manager.get(job_id) if job_id and not res.get("queued") else None
        if job is None or side:
            if not side:
                stop_pending = False
            await send({"type": "done", "content": "", "client_id": client_id, "posted": True})
            return
        if stop_pending:
            stop_pending = False
            generation_manager.cancel(job_id)
        await send({"type": "job", "job_id": job_id, "kind": job.kind, "client_id": client_id})
        follow(job)

    async def run_messenger(mtype: str, raw: dict, client_id) -> bool:
        """Общий чат (2.27.0): публикация реплики / «позвать персонажа». False — не наш случай."""
        if mtype == "answer":
            rparams = GenerationParams(**(raw.get("params") or {}))
            res = await _answer_message(session_id, int(raw.get("message_id") or 0), rparams, ws_user)
            await posted(res, client_id)
            return True
        side = bool(raw.get("side"))
        if mtype not in ("user_message", None) or not await _is_messenger_chat(session_id):
            return False
        msg = WSUserMessage(**raw)
        atts = await _resolve_draft_refs(session_id, ws_user, msg.attachments)
        res = await _messenger_post(session_id, msg.content, atts, msg.params, ws_user,
                                    reply_to_message_id=msg.reply_to_message_id, address=msg.address)
        try:
            await _foreign_turn(session_id, ws_user)
        except Exception:  # noqa: BLE001
            _turn_log.exception("Не удалось сдвинуть память о пользователе (чат %s)", session_id)
        if not side:   # черновик — у реплики из поля ввода; side тоже из него, но без версии
            await _clear_draft(session_id, ws_user, raw)
        await posted(res, client_id, side=side)
        return True

    async def run_turn(mtype: str, raw: dict, client_id) -> None:
        nonlocal stop_pending
        await send({"type": "accepted", "client_id": client_id})
        await send({"type": "status", "stage": "preparing", "client_id": client_id})
        if mtype not in ("regenerate", "continue", "retry"):
            try:
                if await run_messenger(mtype, raw, client_id):
                    return
            except Exception as exc:  # noqa: BLE001 — как сбой старта хода ниже
                stop_pending = False
                if isinstance(exc, HTTPException):
                    _turn_log.warning("Реплика не отправлена (чат %s): %s", session_id, exc.detail)
                else:
                    _turn_log.exception("Реплика не отправлена (чат %s)", session_id)
                await send({"type": "error", "content": _error_text(exc), "client_id": client_id})
                await send({"type": "done", "content": "", "client_id": client_id})
                return
        try:
            async with AsyncSessionLocal() as db:
                if mtype == "regenerate":
                    msg = WSRegenerate(**raw)
                    start = lambda: _start_regenerate(session_id, msg.params, db)  # noqa: E731
                elif mtype == "continue":
                    msg = WSContinue(**raw)
                    start = lambda: _start_continue(session_id, msg.params, db)  # noqa: E731
                elif mtype == "retry":
                    # Повтор хода: ответ на «повисшую» реплику юзера или новый свайп.
                    rparams = GenerationParams(**(raw.get("params") or {}))
                    start = lambda: _start_retry(session_id, rparams, db)  # noqa: E731
                else:
                    msg = WSUserMessage(**raw)
                    msg.attachments = await _resolve_draft_refs(session_id, ws_user, msg.attachments)
                    start = lambda: _start_user_turn(  # noqa: E731
                        session_id, msg.content, msg.attachments, msg.params, db,
                        reply_to_message_id=msg.reply_to_message_id,
                        author_id=ws_user.id if ws_user is not None else None,
                    )
                job_id = await _guarded_turn(session_id, start)
        except TurnBusy as busy:
            # «Стоп», нажатый во время подготовки, относился к НЕначатому ходу —
            # чужой идущий ход им не останавливаем (и следующий тоже).
            stop_pending = False
            # Второй ход не запускаем, а показываем идущий (retry тоже сюда).
            await send({"type": "busy", "job_id": busy.job.job_id, "kind": busy.job.kind,
                        "client_id": client_id})
            follow(busy.job)
            return
        except Exception as exc:  # noqa: BLE001 — сбой старта не рвёт сокет, а виден клиенту
            stop_pending = False
            if isinstance(exc, HTTPException):
                _turn_log.warning("Ход не начат (чат %s): %s", session_id, exc.detail)
            else:
                _turn_log.exception("Ход не начат (чат %s)", session_id)
            await send({"type": "error", "content": _error_text(exc), "client_id": client_id})
            await send({"type": "done", "content": "", "client_id": client_id})
            return
        if stop_pending:
            # «Стоп» нажали, пока контекст ещё собирался: ход начат и сразу
            # остановлен (реплика пользователя уже сохранена — как у Stop).
            stop_pending = False
            generation_manager.cancel(job_id)
        if mtype not in ("regenerate", "continue", "retry"):
            try:
                await _foreign_turn(session_id, ws_user)
            except Exception:  # noqa: BLE001 — ход уже идёт; указатель памяти догонит
                _turn_log.exception("Не удалось сдвинуть память о пользователе (чат %s)", session_id)
            await _clear_draft(session_id, ws_user, raw)
        job = generation_manager.get(job_id)
        if job is None:
            return
        await send({"type": "job", "job_id": job_id, "kind": job.kind, "client_id": client_id})
        follow(job)

    # Вкладка открылась (F5, смена чата, реконнект), а ход чата уже идёт.
    active = generation_manager.active_for(session_id)
    if active is not None:
        await send({"type": "job", "job_id": active.job_id, "kind": active.kind, "resumed": True})
        follow(active)

    try:
        while True:
            raw = await websocket.receive_json()
            mtype = raw.get("type")

            # Пульс от клиента. Браузерный JS не умеет слать протокольный ping,
            # поэтому держим канал прикладным. Отвечать надо ДО разбора схем ниже:
            # иначе ping провалился бы в ветку обычного сообщения и упал на
            # валидации WSUserMessage.
            if mtype == "ping":
                await send({"type": "pong"})
                continue

            if mtype == "stop":
                # Отозванный доступ — и останавливать чужие ходы нельзя.
                if ws_user is not None and not await _session_access(session_id, ws_user):
                    await websocket.close(code=4403)
                    return
                # Останавливаем ход ЧАТА, а не только начатый этим сокетом:
                # после F5 ход начат другим соединением.
                job = generation_manager.active_for(session_id)
                stopped = job is not None and generation_manager.cancel(job.job_id)
                # «Стоп» останавливает и очередь ответов общего чата: иначе
                # следом сразу начался бы ответ на реплику из очереди (2.27.0).
                _drop_answer_queue(session_id)
                # Прежний ход уже остановлен или сохраняется, а этот сокет готовит
                # новый («Стоп» → «Дописать» → «Стоп»): остановка — для нового.
                if not stopped and any(not t.done() for t in turn_tasks if t not in side_tasks):
                    stop_pending = True
                continue

            # Доступ проверяем на каждом ходе, а не только при подключении:
            # владелец мог закрыть доступ, пока у друга открыта вкладка.
            if ws_user is not None and not await _session_access(session_id, ws_user):
                await websocket.close(code=4403)
                return

            cid = raw.get("client_id")
            client_id = str(cid)[:100] if isinstance(cid, (str, int)) and cid != "" else None
            task = asyncio.create_task(run_turn(mtype, raw, client_id))
            turn_tasks.add(task)
            if raw.get("side"):
                side_tasks.add(task)
                task.add_done_callback(side_tasks.discard)
            task.add_done_callback(turn_tasks.discard)
            # Задача хода переживает сокет (клиент мог отключиться, пока собирался
            # контекст) — держим её в общем реестре, чтобы остановка сервера её дождалась.
            _bg_tasks.add(task)
            task.add_done_callback(_bg_tasks.discard)
    except WebSocketDisconnect:
        # Клиент отвалился — норма: генерация доживёт в фоне и сохранится в БД.
        return
    finally:
        if forward_task and not forward_task.done():
            forward_task.cancel()


# ==================== SSE (резерв / реконнект / уведомления) ====================
# Комментарий-пульс в SSE: прокси и браузер закрывают «молчащее» соединение,
# а модель может думать минутами.
SSE_JOB_KEEPALIVE = 15
SSE_EVENTS_KEEPALIVE = 20
# Сколько секунд помнить решение «есть ли доступ к чату» в /sse/events.
SSE_ACCESS_TTL = 60
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


@app.get("/sse/job/{job_id}")
async def sse_job(job_id: str, request: Request):
    """
    События одного хода (резерв к WebSocket и HTTP-отправке). Доступ — как у API:
    код или токен в query (EventSource не шлёт заголовки), плюс доступ к чату хода.
    Пересылка до 'done' (после 'error' приходит 'done'), пульс `: ping` каждые 15 с.
    """
    status, user = await _query_auth(request.query_params, request.headers)
    if status:
        return JSONResponse({"detail": "Требуется вход или код доступа"}, status_code=401)
    job = generation_manager.get(job_id)
    if not job:
        raise HTTPException(404, "Задача генерации не найдена или уже очищена")
    if user is not None and not await _session_access(job.session_id, user):
        raise HTTPException(403, "Нет доступа к этому чату")

    async def event_stream():
        queue = job.subscribe()
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), SSE_JOB_KEEPALIVE)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield _sse(event)
                if event["type"] == "done":
                    break
        finally:
            job.unsubscribe(queue)

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=_SSE_HEADERS)


@app.get("/sse/events")
async def sse_events(request: Request):
    """
    Поток уведомлений о ходах всех доступных чатов (backend/turn_events.py):
    сначала {"type":"snapshot","jobs":[…идущие…]}, затем turn_started / turn_done.
    Так «Ответ готов» доходит до вкладки, которая сейчас в другом чате, и после F5.
    В режиме аккаунтов — только чаты, доступные пользователю.
    """
    status, user = await _query_auth(request.query_params, request.headers)
    if status:
        return JSONResponse({"detail": "Требуется вход или код доступа"}, status_code=401)
    access: dict[int, tuple[float, bool]] = {}
    epoch = [_sse_access_epoch[0]]

    async def allowed(session_id) -> bool:
        if user is None:
            return True
        # Чат удалили — его id SQLite отдаст новому (возможно, чужому) чату.
        if epoch[0] != _sse_access_epoch[0]:
            access.clear()
            epoch[0] = _sse_access_epoch[0]
        now = time.monotonic()
        hit = access.get(session_id)
        if hit and now - hit[0] < SSE_ACCESS_TTL:
            return hit[1]
        ok = await _session_access(session_id, user)
        access[session_id] = (now, ok)
        return ok

    async def event_stream():
        # Подписка ДО снимка: ход, начатый между ними, не потеряется (в худшем
        # случае придёт и в снимке, и событием — клиент различает по job_id).
        queue = turn_events.subscribe()
        try:
            jobs = [j.info() for j in generation_manager.active_jobs() if await allowed(j.session_id)]
            yield _sse({"type": "snapshot", "jobs": jobs})
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), SSE_EVENTS_KEEPALIVE)
                except asyncio.TimeoutError:
                    # Заодно перепроверяем вход: удалённый пользователь, отозванный
                    # токен или снятая роль админа не должны и дальше читать чужие ходы.
                    if user is not None and not await _same_user(request, user):
                        break
                    yield ": ping\n\n"
                    continue
                # Черновик — личное дело его владельца, даже в общем чате.
                if event.get("type") == "draft" and user is not None \
                        and event.get("owner_id") != drafts.owner_of(user):
                    continue
                # Личная переписка (2.29.0) — только тем двоим, кто в ней.
                dm = direct.visible_to(event, user)
                if dm is not None:
                    if dm:
                        yield _sse(event)
                    continue
                if await allowed(event.get("session_id")):
                    yield _sse(event)
        finally:
            turn_events.unsubscribe(queue)

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=_SSE_HEADERS)


# ============================ ЧЕРНОВИКИ СООБЩЕНИЙ ============================
class DraftFileMissing(HTTPException):
    """422 с перечнем пропавших файлов: клиент чинит только их, остальные вложения не трогает."""
    def __init__(self, missing: list[int]):
        super().__init__(422, {
            "code": "draft_file_missing", "missing": missing,
            "detail": "Файл из черновика не найден (его убрали на другом устройстве?) — прикрепите его заново",
        })


async def _resolve_vault(session_id: int, user, atts) -> list:
    """
    Файлы Media Vault (media_id) — проверить, что файл из ЭТОГО чата и этого
    пользователя, и подставить ссылку gs:// (2.32.0). ref_uri и vault_meta от
    клиента не принимаются никогда: их ставит только сервер.
    """
    atts = list(atts or [])
    for a in atts:
        a.ref_uri, a.vault_meta = None, None
    ids = [a.media_id for a in atts if a.media_id]
    if not ids:
        return atts

    async def _rows():
        async with AsyncSessionLocal() as db:
            rows = {i.id: i for i in (await db.execute(select(models.MediaItem).where(
                models.MediaItem.id.in_(ids), models.MediaItem.session_id == session_id))).scalars().all()}
            return rows, await get_connection(db)

    rows, _conn = await _rows()
    for mid in ids:
        item = rows.get(mid)
        if item is None or item.status != "stored" or item.owner_id != drafts.owner_of(user):
            raise HTTPException(422, "Файл не найден в этом чате — загрузите его заново")
    if any(rows[m].gcs_status == "uploading" for m in ids):
        # Копия в Google почти готова (браузер ждёт её до отправки) — коротко ждём.
        for mid in ids:
            await media_vault.wait_ready(mid, 120)
        rows, _conn = await _rows()
    for a in atts:
        if not a.media_id:
            continue
        item = rows[a.media_id]
        meta = media_vault.meta_of(item)
        a.type, a.mime, a.name, a.data, a.draft_fid = meta["type"], item.mime, item.name, "", None
        # Модели любого аккаунта получают файл: gs:// или подписанной ссылкой —
        # это решает media_vault.deliver_refs при самом запросе (2.41.0).
        if not meta.get("uri"):
            meta["why"] = "копия в хранилище Google не готова" + (f" ({item.gcs_error[:200]})" if item.gcs_error else "")
        a.ref_uri = None if meta.get("why") else meta["uri"]
        a.vault_meta = meta
    return atts


async def _resolve_draft_refs(session_id: int, user, atts) -> list:
    """
    Вложения-ссылки на файлы черновика (draft_fid) — в обычные: байты берём из
    черновика ЭТОГО чата у ЭТОГО пользователя. Файл уже на сервере, поэтому
    сообщение с ним уходит мгновенно, без второй загрузки (2.20.0).
    """
    atts = await _resolve_vault(session_id, user, atts)
    refs = [a.draft_fid for a in atts or [] if getattr(a, "draft_fid", None)]
    if not refs:
        if any(not a.data and not a.media_id for a in atts or []):
            raise HTTPException(422, "Пустое вложение: нет ни данных, ни файла черновика")
        return list(atts or [])
    async with AsyncSessionLocal() as db:
        rows = {f.id: f for f in (await db.execute(select(models.DraftFile).where(
            models.DraftFile.id.in_(refs), models.DraftFile.session_id == session_id,
            models.DraftFile.owner_id == drafts.owner_of(user)))).scalars().all()}
    missing = [a.draft_fid for a in atts if getattr(a, "draft_fid", None)
               and (rows.get(a.draft_fid) is None or not rows[a.draft_fid].data)]
    if missing:
        raise DraftFileMissing(missing)
    out = []
    for a in atts:
        if a.media_id:
            out.append(a)
            continue
        if not getattr(a, "draft_fid", None):
            if not a.data:
                raise HTTPException(422, "Пустое вложение: нет ни данных, ни файла черновика")
            out.append(a)
            continue
        f = rows[a.draft_fid]
        kind = a.type if a.type in ("image", "audio", "video", "document") else (f.type or "document")
        out.append(AttachmentIn(type=kind, data=f.data, mime=a.mime or f.mime, name=a.name or f.name))
    return out

async def _clear_draft(session_id: int, user, msg: dict | None = None) -> None:
    """Реплика сохранена — отправленное уходит из черновика на всех устройствах."""
    msg = msg or {}
    version = msg.get("draft_version")
    try:
        async with AsyncSessionLocal() as db:
            await drafts.clear(
                db, session_id, drafts.owner_of(user), sent_text=msg.get("content") or "",
                version=version if isinstance(version, int) else None, fids=msg.get("draft_fids"),
            )
    except Exception:  # noqa: BLE001 — ход уже идёт; черновик клиент очистит и сам
        _turn_log.exception("Не удалось очистить черновик (чат %s)", session_id)


async def _draft_chat(db, session_id: int, user) -> None:
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")


@app.get("/api/sessions/{session_id}/draft")
async def draft_get(session_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """Черновик сообщения этого чата (свой у каждого пользователя): текст, ответ, файлы (мета)."""
    await _draft_chat(db, session_id, user)
    draft = await drafts.get(db, session_id, drafts.owner_of(user))
    return {**draft, "file_max_mb": settings.DRAFT_FILE_MAX_MB}


@app.put("/api/sessions/{session_id}/draft")
async def draft_put(session_id: int, payload: DraftIn, user=Depends(current_user),
                    db: AsyncSession = Depends(get_session)):
    """
    Сохранить черновик. base_version — версия, на которой основана правка; на
    сервере новее (правили с другого устройства) — 409 и текущий черновик.
    """
    await _draft_chat(db, session_id, user)
    try:
        ok, draft = await drafts.save(
            db, session_id, drafts.owner_of(user), text=payload.text, reply_to_id=payload.reply_to_id,
            files=payload.files, base_version=payload.base_version, origin=payload.origin,
        )
    except drafts.ChatGone:
        raise HTTPException(404, "Чат удалён") from None
    if not ok:
        return JSONResponse({"detail": "Черновик изменён на другом устройстве", "draft": draft},
                            status_code=409)
    return draft


@app.post("/api/sessions/{session_id}/draft/files")
async def draft_file_add(
    session_id: int,
    file: UploadFile = File(...),
    kind: str = Form("document"),
    origin: str = Form(""),
    user=Depends(current_user), db: AsyncSession = Depends(get_session),
):
    """Прикрепить файл к черновику. Слишком большой — 413 (останется только на этом устройстве)."""
    await _draft_chat(db, session_id, user)
    raw = await file.read()
    try:
        return await drafts.add_file(
            db, session_id, drafts.owner_of(user), name=file.filename or "файл",
            mime=file.content_type or "application/octet-stream", kind=kind, raw=raw, origin=origin,
        )
    except drafts.ChatGone:
        raise HTTPException(404, "Чат удалён") from None
    except ValueError as exc:
        raise HTTPException(413, str(exc)) from exc


@app.get("/api/sessions/{session_id}/draft/files/{fid}")
async def draft_file_get(session_id: int, fid: int, user=Depends(current_user),
                         db: AsyncSession = Depends(get_session)):
    await _draft_chat(db, session_id, user)
    got = await drafts.file_data(db, session_id, drafts.owner_of(user), fid)
    if got is None:
        raise HTTPException(404, "Файла в черновике нет")
    raw, mime, name = got
    from urllib.parse import quote

    # Тип файла задал загрузивший: показываем «на месте» только картинки и
    # медиа (не SVG), остальное — скачиванием и без исполнения. Иначе ссылка на
    # HTML-«файл черновика» исполнила бы скрипт от имени приложения.
    low = (mime or "").lower()
    inline = low.split("/")[0] in ("image", "audio", "video") and "svg" not in low
    return Response(content=raw, media_type=mime if inline else "application/octet-stream",
                    headers={"Cache-Control": "private, no-store",
                             "X-Content-Type-Options": "nosniff",
                             "Content-Security-Policy": "sandbox",
                             "Content-Disposition": ("inline" if inline else "attachment")
                             + "; filename*=UTF-8''" + quote(name)})


@app.post("/api/sessions/{session_id}/send")
async def http_send(
    session_id: int, msg: WSUserMessage,
    user=Depends(current_user), db: AsyncSession = Depends(get_session),
):
    """
    Отправить ход по HTTP (а не по WebSocket) и слушать ответ через SSE
    (`/sse/job/{job_id}`). Нужен для сообщений с БОЛЬШИМИ вложениями: в WebSocket
    один кадр ограничен (uvicorn ws_max_size ≈ 16 МБ), а 14-МБ аудио в base64 —
    это ~19 МБ, и такое сообщение молча обрывалось. У HTTP-тела такого лимита нет.
    В чате уже идёт ответ — 409 с его job_id (клиент подписывается на него).
    """
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    atts = await _resolve_draft_refs(session_id, user, msg.attachments)
    draft = msg.model_dump(include={"content", "draft_version", "draft_fids"})
    if await _is_messenger_chat(session_id):
        res = await _messenger_post(session_id, msg.content, atts, msg.params, user,
                                    reply_to_message_id=msg.reply_to_message_id, address=msg.address)
        await _foreign_turn(session_id, user)
        await _clear_draft(session_id, user, draft)
        return {"job_id": None if res.get("queued") else res.get("job_id"), "posted": True, **{
            k: v for k, v in res.items() if k != "job_id"}}
    try:
        job_id = await _guarded_turn(session_id, lambda: _start_user_turn(
            session_id, msg.content, atts, msg.params, db,
            reply_to_message_id=msg.reply_to_message_id,
            author_id=user.id if user is not None else None,
        ))
    except TurnBusy as busy:
        return _busy_response(busy.job)
    await _foreign_turn(session_id, user)
    await _clear_draft(session_id, user, draft)
    return {"job_id": job_id}


@app.post("/api/sessions/{session_id}/send_form")
async def http_send_form(
    session_id: int,
    payload: str = Form(...),
    files: list[UploadFile] = File(default=[]),
    user=Depends(current_user), db: AsyncSession = Depends(get_session),
):
    """
    Отправка хода MULTIPART'ом — для БОЛЬШИХ файлов. Браузер шлёт файл бинарно,
    прямо с диска: без FileReader и base64 на клиенте (то есть без троекратного
    расхода памяти на телефоне) и на треть меньше трафика, чем JSON-путь /send.
    `payload` — JSON {content, params, reply_to_message_id, attachments}, где
    вложение либо инлайновое (есть `data`), либо ссылается на файл формы
    по `file_index`. В base64 файл переводит уже СЕРВЕР.
    """
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    try:
        data = json.loads(payload)
        assert isinstance(data, dict)
    except Exception:  # noqa: BLE001
        raise HTTPException(422, "Некорректный payload")

    attachments: list[AttachmentIn] = []
    for meta in (data.get("attachments") or []):
        if not isinstance(meta, dict):
            continue
        idx = meta.get("file_index")
        if idx is None:
            attachments.append(AttachmentIn(**meta))  # маленькое инлайн-вложение
            continue
        idx = int(idx)
        if not (0 <= idx < len(files)):
            raise HTTPException(422, f"file_index {idx} вне диапазона")
        upload = files[idx]
        raw = await upload.read()
        mime = meta.get("mime") or upload.content_type or "application/octet-stream"
        attachments.append(AttachmentIn(
            type=meta.get("type") or "document",
            data=await _data_uri(raw, mime),
            mime=mime,
            name=meta.get("name") or upload.filename or "файл",
        ))

    params = GenerationParams(**(data.get("params") or {})) if data.get("params") else None
    attachments = await _resolve_draft_refs(session_id, user, attachments)
    if await _is_messenger_chat(session_id):
        address = data.get("address") if data.get("address") in messenger.ADDRESSES else None
        res = await _messenger_post(session_id, data.get("content") or "", attachments, params, user,
                                    reply_to_message_id=data.get("reply_to_message_id"), address=address)
        await _foreign_turn(session_id, user)
        await _clear_draft(session_id, user, data)
        return {"job_id": None if res.get("queued") else res.get("job_id"), "posted": True, **{
            k: v for k, v in res.items() if k != "job_id"}}
    try:
        job_id = await _guarded_turn(session_id, lambda: _start_user_turn(
            session_id, (data.get("content") or ""), attachments, params, db,
            reply_to_message_id=data.get("reply_to_message_id"),
            author_id=user.id if user is not None else None,
        ))
    except TurnBusy as busy:
        return _busy_response(busy.job)
    await _foreign_turn(session_id, user)
    await _clear_draft(session_id, user, data)
    return {"job_id": job_id}


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """
    Остановить генерацию по id задачи (работает и для WS-, и для HTTP-хода).
    Идемпотентно: повторная отмена и отмена закончившегося хода — {"ok": true,
    "cancelled": false}. Сохранение уже написанного отменой не прерывается.
    """
    job = generation_manager.get(job_id)
    if job is None:
        return {"ok": True, "cancelled": False}
    if not await _job_access(db, job, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    _drop_answer_queue(job.session_id)   # «Стоп» — и очереди ответов общего чата
    return {"ok": True, "cancelled": generation_manager.cancel(job_id)}


@app.get("/api/jobs/active")
async def list_active_jobs(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """Идущие ходы во всех доступных чатах (индикатор «идёт ответ» в списке чатов)."""
    jobs = []
    for job in generation_manager.active_jobs():
        if await _job_access(db, job, user):
            jobs.append(job.info())
    return {"jobs": jobs}


@app.get("/api/sessions/{session_id}/active_job")
async def session_active_job(
    session_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)
):
    """
    Идущий ход чата или null. По нему клиент после F5 / смены чата / реконнекта
    узнаёт, что ответ ещё пишется, и подписывается на него вместо «Ответ не
    получен ↻ Повторить» (повтор запускал второй ход параллельно первому).
    """
    sess = await db.get(models.ChatSession, session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    job = generation_manager.active_for(session_id)
    return {"job": job.info() if job is not None else None}


# ============================ АУТЕНТИФИКАЦИЯ / ДОСТУП ============================
@app.get("/api/auth/status")
async def auth_status(db: AsyncSession = Depends(get_session)):
    """Открытый эндпоинт: режим доступа и нужно ли что-то вводить на входе."""
    sec = admin_service.security_cache()
    return {
        "access_required": bool(sec.get("access_code")),
        "admin_set": bool(sec.get("admin_password")),
        "accounts_enabled": bool(sec.get("accounts_enabled")),
        "users_exist": (await accounts.count_users(db)) > 0,
    }


def _user_public(user) -> dict:
    return {"id": user.id, "username": user.username, "role": user.role, "avatar_path": user.avatar_path}


@app.post("/api/auth/register")
async def auth_register(payload: dict, db: AsyncSession = Depends(get_session)):
    """Регистрация. Первый зарегистрированный становится администратором."""
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    if not username or not password:
        raise HTTPException(400, "Нужны логин и пароль")
    if await accounts.username_taken(db, username):
        raise HTTPException(409, "Такой логин уже занят")
    user = await accounts.register(db, username, password)
    token = await accounts.create_token(db, user.id)
    return {"ok": True, "token": token, "user": _user_public(user)}


@app.post("/api/auth/login_user")
async def auth_login_user(payload: dict, db: AsyncSession = Depends(get_session)):
    """Вход по логину/паролю (режим аккаунтов)."""
    user = await accounts.authenticate(db, payload.get("username", ""), payload.get("password", ""))
    if not user:
        raise HTTPException(401, "Неверный логин или пароль")
    token = await accounts.create_token(db, user.id)
    return {"ok": True, "token": token, "user": _user_public(user)}


@app.get("/api/auth/me")
async def auth_me(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    if not user:
        return None
    data = _user_public(user)
    data["avatar_path"] = await images.public_value(db, "user", user.id)
    data["telegram_id"] = user.telegram_id
    return data


@app.post("/api/auth/link/telegram")
async def auth_link_telegram(user=Depends(current_user)):
    """Выдаёт одноразовый код. В боте: /link <код> — привяжет Telegram к аккаунту."""
    if not user:
        raise HTTPException(401, "Требуется вход")
    return {"code": accounts.make_link_code(user.id)}


@app.patch("/api/auth/me")
async def auth_update_me(payload: dict, user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """Обновление профиля (например, внешность ролевика — avatar_path)."""
    if not user:
        raise HTTPException(401, "Требуется вход")
    db_user = await db.get(models.User, user.id)
    changed = "avatar_path" in payload and not images.is_our_url(payload["avatar_path"])
    if changed:
        db_user.avatar_path = payload["avatar_path"]
    await db.commit()
    if changed:
        await images.ensure(db, "user", db_user.id)
    out = _user_public(db_user)
    out["avatar_path"] = await images.public_value(db, "user", db_user.id)
    return out


# ----- Друзья (доступно в режиме аккаунтов) -----
@app.get("/api/friends")
async def list_friends(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    if not user:
        return {"friends": [], "incoming": []}
    # Принятые дружбы (в обе стороны) + входящие заявки.
    rows = (
        await db.execute(
            select(models.Friendship).where(
                (models.Friendship.user_id == user.id) | (models.Friendship.friend_id == user.id)
            )
        )
    ).scalars().all()
    friends, incoming = [], []
    for f in rows:
        other_id = f.friend_id if f.user_id == user.id else f.user_id
        other = await db.get(models.User, other_id)
        if not other:
            continue
        if f.status == "accepted":
            friends.append({"friendship_id": f.id, "id": other.id, "username": other.username})
        elif f.friend_id == user.id and f.status == "pending":
            incoming.append({"friendship_id": f.id, "id": other.id, "username": other.username})
    return {"friends": friends, "incoming": incoming}


async def _existing_friendship(db, a: int, b: int):
    from sqlalchemy import and_, or_

    return (
        await db.execute(
            select(models.Friendship).where(
                or_(
                    and_(models.Friendship.user_id == a, models.Friendship.friend_id == b),
                    and_(models.Friendship.user_id == b, models.Friendship.friend_id == a),
                )
            )
        )
    ).scalars().first()


@app.post("/api/friends/add")
async def add_friend(payload: dict, user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    if not user:
        raise HTTPException(401, "Требуется вход")
    other = (
        await db.execute(select(models.User).where(models.User.username == payload.get("username", "")))
    ).scalars().first()
    if not other or other.id == user.id:
        raise HTTPException(404, "Пользователь не найден")
    # Не плодим повторные заявки — если связь уже есть, ничего не создаём.
    if await _existing_friendship(db, user.id, other.id):
        return {"ok": True, "duplicate": True}
    f = models.Friendship(user_id=user.id, friend_id=other.id, status="pending")
    db.add(f)
    await db.commit()
    await db.refresh(f)
    # Уведомление в Telegram, если у получателя привязан аккаунт.
    if other.telegram_id:
        try:
            await telegram_runtime.notify_friend_request(other.telegram_id, user.username, f.id)
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True}


@app.post("/api/friends/{friendship_id}/accept")
async def accept_friend(friendship_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    if not user:
        raise HTTPException(401, "Требуется вход")
    f = await db.get(models.Friendship, friendship_id)
    if f and f.friend_id == user.id:
        f.status = "accepted"
        await db.commit()
    return {"ok": True}


@app.post("/api/friends/{friendship_id}/decline")
async def decline_friend(friendship_id: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """Отклонить заявку или удалить из друзей (в любую сторону)."""
    if not user:
        raise HTTPException(401, "Требуется вход")
    f = await db.get(models.Friendship, friendship_id)
    if f and (f.friend_id == user.id or f.user_id == user.id):
        await db.delete(f)
        await db.commit()
    return {"ok": True}


# ----- Доступ к чату / шаринг с друзьями -----
async def _are_friends(db, a: int, b: int) -> bool:
    f = await _existing_friendship(db, a, b)
    return bool(f and f.status == "accepted")


async def _shared_session_ids(db, user_id: int) -> list[int]:
    rows = (
        await db.execute(select(models.SessionShare).where(models.SessionShare.user_id == user_id))
    ).scalars().all()
    return [r.session_id for r in rows]


async def _can_access_session(db, sess, user) -> bool:
    if sess is None:
        return False
    if user is None or user.role == "admin" or sess.owner_id == user.id:
        return True
    sh = (
        await db.execute(
            select(models.SessionShare).where(
                models.SessionShare.session_id == sess.id,
                models.SessionShare.user_id == user.id,
            )
        )
    ).scalars().first()
    return bool(sh)


async def _can_access_horae(db, entry, user, write: bool = False) -> bool:
    """
    Доступ к записи памяти Horae в режиме аккаунтов. Владелец у записи не хранится
    напрямую — он определяется по привязке (как и при сборке контекста):
      * user is None (режим выключен) либо админ — полный доступ;
      * глобальная запись (session_id и character_id оба NULL) — общий лор мира,
        видна всем, а менять её (write) может только админ: она уходит в чаты
        ВСЕХ пользователей, и запись одного не должна всплывать у другого;
      * привязка к сессии — доступ, если есть доступ к этой сессии
        (владелец / шара / админ, см. _can_access_session);
      * привязка к персонажу — чтение, если персонаж общий (owner_id NULL) или
        принадлежит пользователю; запись — только своего персонажа: лорбук
        общего уходит в чаты всех, кто с ним говорит (как put_profile).
    Чтение: доступна хотя бы одна привязка. Запись: доступны ВСЕ — иначе запись
    с чужим чатом и своим персонажем попадала бы в чужой чат.
    """
    if user is None or user.role == "admin":
        return True
    if entry.session_id is None and entry.character_id is None:
        return not write
    oks = []
    if entry.session_id is not None:
        sess = await db.get(models.ChatSession, entry.session_id)
        oks.append(await _can_access_session(db, sess, user))
    if entry.character_id is not None:
        char = await db.get(models.Character, entry.character_id)
        owner = getattr(char, "owner_id", None)
        oks.append(char is not None and (owner == user.id or (owner is None and not write)))
    return all(oks) if write else any(oks)


@app.get("/api/sessions/{session_id}/shares")
async def list_shares(session_id: int, db: AsyncSession = Depends(get_session)):
    rows = (
        await db.execute(select(models.SessionShare).where(models.SessionShare.session_id == session_id))
    ).scalars().all()
    out = []
    for r in rows:
        u = await db.get(models.User, r.user_id)
        if u:
            out.append({"user_id": u.id, "username": u.username})
    return out


@app.post("/api/sessions/{session_id}/share")
async def share_session(session_id: int, payload: dict, user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    """Поделиться чатом с другом (он сможет читать и участвовать)."""
    if not user:
        raise HTTPException(401, "Требуется вход")
    sess = await db.get(models.ChatSession, session_id)
    if not sess or (sess.owner_id != user.id and user.role != "admin"):
        raise HTTPException(403, "Это не ваш чат")
    other = (
        await db.execute(select(models.User).where(models.User.username == payload.get("username", "")))
    ).scalars().first()
    if not other:
        raise HTTPException(404, "Пользователь не найден")
    if not await _are_friends(db, user.id, other.id):
        raise HTTPException(400, "Сначала добавьте пользователя в друзья")
    exists = (
        await db.execute(
            select(models.SessionShare).where(
                models.SessionShare.session_id == session_id,
                models.SessionShare.user_id == other.id,
            )
        )
    ).scalars().first()
    if not exists:
        db.add(models.SessionShare(session_id=session_id, user_id=other.id))
        await db.commit()
    return {"ok": True}


@app.delete("/api/sessions/{session_id}/share/{uid}")
async def unshare_session(session_id: int, uid: int, user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    if not user:
        raise HTTPException(401, "Требуется вход")
    sess = await db.get(models.ChatSession, session_id)
    if not sess or (sess.owner_id != user.id and user.role != "admin"):
        raise HTTPException(403, "Это не ваш чат")
    sh = (
        await db.execute(
            select(models.SessionShare).where(
                models.SessionShare.session_id == session_id,
                models.SessionShare.user_id == uid,
            )
        )
    ).scalars().first()
    if sh:
        await db.delete(sh)
        # Реплики времени доступа писал не только владелец (у сообщений нет
        # автора) — память о пользователе их не разберёт и после.
        await user_memory.skip_to_end(db, session_id)
        await db.commit()
    return {"ok": True}


@app.post("/api/auth/login")
async def auth_login(payload: dict):
    """Проверка кода доступа к приложению."""
    code = admin_service.security_cache().get("access_code") or ""
    return {"ok": (not code) or payload.get("code", "") == code}


@app.post("/api/auth/admin")
async def auth_admin(payload: dict):
    """Проверка пароля администратора."""
    ap = admin_service.security_cache().get("admin_password") or ""
    return {"ok": (not ap) or payload.get("password", "") == ap}


# ============================ АДМИНКА (требует X-Admin-Password) ============================
@app.get("/api/admin/security")
async def admin_get_security(db: AsyncSession = Depends(get_session)):
    data = await admin_service.get_security(db)
    # Какие секреты заданы окружением: интерфейс по этому списку блокирует поля,
    # чтобы не предлагать править то, что правится не там.
    data["env_locked"] = admin_service.env_locked()
    return data


@app.put("/api/admin/security")
async def admin_set_security(payload: dict, db: AsyncSession = Depends(get_session)):
    return await admin_service.set_security(db, payload)


@app.get("/api/admin/telegram")
async def admin_get_telegram(db: AsyncSession = Depends(get_session)):
    data = await admin_service.get_telegram(db)
    data["bot_state"] = telegram_runtime.status()
    data["env_locked"] = admin_service.env_locked()
    return data


@app.put("/api/admin/telegram")
async def admin_set_telegram(payload: dict, db: AsyncSession = Depends(get_session)):
    return await admin_service.set_telegram(db, payload)


@app.post("/api/admin/telegram/whitelist/{tg_id}")
async def admin_whitelist_add(tg_id: int, db: AsyncSession = Depends(get_session)):
    return await admin_service.add_whitelist(db, tg_id)


@app.delete("/api/admin/telegram/whitelist/{tg_id}")
async def admin_whitelist_remove(tg_id: int, db: AsyncSession = Depends(get_session)):
    return await admin_service.remove_whitelist(db, tg_id)


@app.post("/api/admin/telegram/start")
async def admin_telegram_start(db: AsyncSession = Depends(get_session)):
    # Перечитываем кэш (вдруг токен только что сохранили) и стартуем бота.
    await admin_service.load_caches(db)
    try:
        await telegram_runtime.start()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc))
    return telegram_runtime.status()


@app.post("/api/admin/telegram/stop")
async def admin_telegram_stop():
    await telegram_runtime.stop()
    return telegram_runtime.status()


# ----- Управление пользователями (только админ) -----
@app.get("/api/admin/users")
async def admin_list_users(db: AsyncSession = Depends(get_session)):
    rows = (await db.execute(select(models.User))).scalars().all()
    return [
        {"id": u.id, "username": u.username, "role": u.role, "telegram_id": u.telegram_id}
        for u in rows
    ]


async def _admin_count(db) -> int:
    rows = (await db.execute(select(models.User).where(models.User.role == "admin"))).scalars().all()
    return len(rows)


@app.post("/api/admin/users/{user_id}/role")
async def admin_set_role(user_id: int, payload: dict, db: AsyncSession = Depends(get_session)):
    role = payload.get("role")
    if role not in ("admin", "user"):
        raise HTTPException(400, "Неверная роль")
    u = await db.get(models.User, user_id)
    if not u:
        raise HTTPException(404, "Пользователь не найден")
    if u.role == "admin" and role == "user" and await _admin_count(db) <= 1:
        raise HTTPException(400, "Нельзя снять роль у последнего администратора")
    u.role = role
    await db.commit()
    return {"ok": True}


@app.delete("/api/admin/users/{user_id}")
async def admin_delete_user(user_id: int, db: AsyncSession = Depends(get_session)):
    u = await db.get(models.User, user_id)
    if u:
        if u.role == "admin" and await _admin_count(db) <= 1:
            raise HTTPException(400, "Нельзя удалить последнего администратора")
        for t in (
            await db.execute(select(models.UserToken).where(models.UserToken.user_id == user_id))
        ).scalars().all():
            await db.delete(t)
        await db.delete(u)
        await images.drop(db, "user", user_id)   # id переиспользуется — копия не должна достаться другому
        await db.commit()
    return {"ok": True}


def _debug_scope(user, want_all: bool) -> tuple:
    """
    Кому какие записи отладки видны.

    Раньше эндпоинты вообще не спрашивали, кто пришёл, а буфер был общим: в
    режиме аккаунтов любой залогиненный видел сводку чужих сообщений. Право
    смотреть всё есть только у администратора, и решается это ЗДЕСЬ, а не в
    модуле лога: роль знает слой доступа.
    """
    is_admin = user is None or getattr(user, "role", "") == "admin"
    owner = getattr(user, "id", None)
    return owner, bool(want_all and is_admin), is_admin


@app.get("/api/debug/log")
async def debug_log_get(all: bool = False, user=Depends(current_user)):
    """Последние обращения к LLM ТЕКУЩЕГО пользователя (или все — для админа)."""
    owner, include_all, is_admin = _debug_scope(user, all)
    return {
        "entries": debug_log.entries(owner, include_all),
        "scope": "all" if include_all else "own",
        "can_see_all": is_admin,
    }


@app.delete("/api/debug/log")
async def debug_log_clear(all: bool = False, user=Depends(current_user)):
    owner, include_all, _ = _debug_scope(user, all)
    removed = debug_log.clear(owner, include_all)
    return {"ok": True, "removed": removed}


@app.get("/api/usage/live")
async def usage_live():
    """
    Живые окна лимитов (2.33.0): по каждой модели (с префиксом аккаунта) — вход
    и выход за последние 60 с, запросы за минуту и за 5 часов, сколько 429,
    через сколько секунд окно освободится, заголовки x-ratelimit от прокси.
    """
    return usage_stats.live_summary()


@app.get("/api/usage")
async def usage_get(days: int = 7, db: AsyncSession = Depends(get_session)):
    """
    Расход токенов за последние `days` дней: итоги, разбивка по дням, моделям и
    видам запроса (чат / сводка сюжета / режиссёр группы / канвас / арт).

    Смотреть так: prompt — вход (весь контекст, что мы отправили), cached — та его
    часть, которую провайдер отдал со скидкой, completion — сгенерированный ответ,
    reasoning — «размышления» (тарифицируются как вывод, самый дорогой вид).
    """
    return await usage_stats.summary(db, max(1, min(90, days)))


# ============================ СЧЁТ GOOGLE CLOUD ============================
@app.get("/api/admin/billing/gcp")
async def gcp_billing_get(force: bool = False, user=Depends(current_user),
                          db: AsyncSession = Depends(get_session)):
    """
    Карточка «Google Cloud»: включена ли оплата, расход (точно — из экспорта
    BigQuery, иначе оценка по токенам) и остаток кредита. Ответы Google
    кэшируются (оплата — час, экспорт — 3 часа); force — обновить сейчас.
    Счёт проекта — дело администратора: путь под /api/admin/, поэтому в
    режиме кода доступа нужен ещё и пароль администратора (если задан).
    """
    if user is not None and user.role != "admin":
        raise HTTPException(403, "Только администратор")
    return await gcp_billing.snapshot(db, await get_connection(db), force=force)


@app.put("/api/admin/billing/gcp/settings")
async def gcp_billing_settings(payload: GcpBillingSettings, user=Depends(current_user),
                               db: AsyncSession = Depends(get_session)):
    if user is not None and user.role != "admin":
        raise HTTPException(403, "Только администратор")
    # Настройки — того аккаунта Google на прокси, что сейчас активен (2.31.2).
    conn = await get_connection(db)
    await gcp_billing.save_settings(db, payload.model_dump(), gcp_billing.active_account(conn)["prefix"])
    return await gcp_billing.snapshot(db, conn)


# ---------- Озвучка ElevenLabs для Veo Studio (2.37.0) ----------
# Ключи — в настройках (вкладка «Подключение»), не в .env: можно несколько и
# переключать активный без перезапуска. Наружу ключ не отдаётся — только «…ab12».

def _voice_admin(user):
    if user is not None and user.role != "admin":
        raise HTTPException(403, "Только администратор")


@app.get("/api/admin/studio/voice")
async def studio_voice_get(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    from backend import voice

    _voice_admin(user)
    return voice.public(await voice.load(db))


@app.put("/api/admin/studio/voice")
async def studio_voice_put(payload: dict = Body(...), user=Depends(current_user),
                           db: AsyncSession = Depends(get_session)):
    from backend import voice

    _voice_admin(user)
    return voice.public(await voice.save(db, payload if isinstance(payload, dict) else {}))


@app.post("/api/admin/studio/voice/list")
async def studio_voice_list(user=Depends(current_user), db: AsyncSession = Depends(get_session)):
    from backend import voice

    _voice_admin(user)
    try:
        return {"voices": await voice.list_remote(await voice.load(db))}
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001 — сеть/таймаут
        raise HTTPException(502, f"ElevenLabs недоступен: {exc}")


# ---------- Голос персонажа: озвучка реплик (2.39.0) ----------
# Ключи ElevenLabs — «Подключение» (backend/voice.py); голос, манера и ползунки —
# карточка персонажа (Character.voice). Озвучка кэшируется на сообщении.

_voices_cache: dict = {"at": 0.0, "key": "", "voices": []}


@app.get("/api/voice/voices")
async def voice_voices(force: bool = False, db: AsyncSession = Depends(get_session)):
    """Голоса аккаунта ElevenLabs (активный ключ) — для выбора голоса персонажа. Ключ не отдаётся."""
    from backend import voice

    cfg = await voice.load(db)
    key = voice.active_key(cfg)
    if not key:
        raise HTTPException(400, "Нет ключа ElevenLabs — добавьте его во вкладке «Подключение»")
    fresh = time.monotonic() - _voices_cache["at"] < 600 and _voices_cache["key"] == key
    if not force and fresh:
        return {"voices": _voices_cache["voices"], "model": cfg.get("model")}
    try:
        voices = await voice.list_remote(cfg)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"ElevenLabs недоступен: {exc}")
    _voices_cache.update(at=time.monotonic(), key=key, voices=voices)
    return {"voices": voices, "model": cfg.get("model")}


@app.post("/api/voice/speak-message")
async def voice_speak_message(payload: dict = Body(...), user=Depends(current_user),
                              db: AsyncSession = Depends(get_session)):
    """
    Озвучить реплику ассистента голосом её персонажа. Кэш: тот же текст тем же
    голосом — готовый файл сразу (ни ElevenLabs, ни LLM). force_regenerate —
    переозвучить; custom_text — свой текст (как есть, без режиссуры).
    """
    try:
        message_id = int(str(payload.get("message_id") or "").strip())
    except ValueError:
        raise HTTPException(422, "Нужен message_id")
    msg = await db.get(models.Message, message_id)
    if msg is None:
        raise HTTPException(404, "Сообщение не найдено")
    sess = await db.get(models.ChatSession, msg.session_id)
    if not await _can_access_session(db, sess, user):
        raise HTTPException(403, "Нет доступа к этому чату")
    if msg.role != "assistant":
        raise HTTPException(400, "Озвучиваются реплики персонажа")
    custom = payload.get("custom_text")
    custom = str(custom) if isinstance(custom, str) and custom.strip() else None
    try:
        return await speech.speak_message(db, msg, sess, user, await get_connection(db), custom_text=custom,
                                          force=bool(payload.get("force_regenerate")))
    except speech.SpeechError as exc:
        raise HTTPException(400, str(exc))
    except media_vault.VaultError as exc:
        raise HTTPException(400, str(exc))
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"ElevenLabs недоступен: {exc}")


@app.post("/api/voice/test")
async def voice_test(payload: dict = Body(...), user=Depends(current_user),
                     db: AsyncSession = Depends(get_session)):
    """Тестовая фраза в характере: голос из формы (можно ещё не сохранённый)."""
    try:
        cid = int(payload.get("character_id") or 0)
    except (TypeError, ValueError):
        cid = 0
    char = await db.get(models.Character, cid) if cid else None
    if char is None:
        raise HTTPException(404, "Персонаж не найден")
    if user is not None and user.role != "admin" and char.owner_id not in (None, user.id):
        raise HTTPException(403, "Нет доступа к этому персонажу")
    cv = speech.char_voice(payload.get("voice") if isinstance(payload.get("voice"), dict) else char.voice)
    try:
        return await speech.sample(db, char, cv, await get_connection(db))
    except speech.SpeechError as exc:
        raise HTTPException(400, str(exc))
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"ElevenLabs недоступен: {exc}")


@app.get("/api/health")
async def health():
    return {"status": "ok", "app": settings.APP_NAME}


# ==================== РАЗДАЧА ВЕБ-ИНТЕРФЕЙСА ====================
# Монтируем ПОСЛЕ всех API/WS-маршрутов, чтобы они имели приоритет.
# html=True -> отдаёт index.html для корня и неизвестных путей (SPA).
_frontend_dir = Path(__file__).resolve().parent.parent / "frontend"

# Кэш «имя файла -> (mtime, короткий хэш)». Пересчитываем только когда файл
# изменился, поэтому на запрос приходится один stat(), а не чтение 236 КБ.
_asset_ver_cache: dict[str, tuple[float, str]] = {}


def _asset_version(name: str) -> str:
    """Короткий хэш содержимого файла — им версионируем его адрес."""
    path = _frontend_dir / name
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return "0"
    cached = _asset_ver_cache.get(name)
    if cached and cached[0] == mtime:
        return cached[1]
    digest = hashlib.md5(path.read_bytes()).hexdigest()[:10]
    _asset_ver_cache[name] = (mtime, digest)
    return digest


# Библиотеки с CDN, которые сервер может отдавать сам: frontend/vendor/<имя
# файла из адреса CDN>. Там, где jsdelivr медленный или недоступен, без этого
# страница открывалась пустой — Vue не загружался. Раньше CDN меняли на /vendor/
# правкой index.html и app.js прямо на сервере, и каждый `git pull` упирался в
# эти правки. Теперь подмену делает сервер, а папки нет — всё идёт с CDN.
_CDN_URL_RE = re.compile(r"https://cdn\.jsdelivr\.net/npm/[^\"'\s<>]+")


def _vendor_files() -> set[str]:
    """Имена файлов в frontend/vendor/ (пусто, если папки нет)."""
    try:
        return {p.name for p in (_frontend_dir / "vendor").iterdir() if p.is_file()}
    except OSError:
        return set()


def _localize_cdn(html: str, vendor: set[str]) -> str:
    """
    CDN-адреса, для которых есть локальная копия, -> /vendor/<имя>. Список копий
    уходит в <meta name="tale-vendor">: по нему app.js подменяет и то, что
    грузит сам по надобности (KaTeX, lamejs).
    """
    if not vendor:
        return html

    def local(m):
        url = m.group(0)
        name = url.rsplit("/", 1)[-1]
        return f"/vendor/{name}" if name in vendor else url

    html = _CDN_URL_RE.sub(local, html)
    names = ",".join(sorted(n for n in vendor if "," not in n and '"' not in n))
    return html.replace("</head>", f'  <meta name="tale-vendor" content="{names}" />\n  </head>', 1)


# Эндпоинты Horae State Engine — ДО раздачи статики: mount на «/» ниже
# перехватил бы их пути.
app.include_router(horae_api.build_router(current_user, _can_access_session))
app.include_router(user_memory.build_router(current_user))
app.include_router(diary.build_router(current_user))
app.include_router(direct.build_router(current_user, are_friends=_are_friends,
                                       can_access_session=_can_access_session))


if _frontend_dir.exists():

    @app.get("/", include_in_schema=False)
    async def serve_index():
        """
        index.html с версионированными адресами ассетов.

        Зачем не отдать файл как есть: тогда либо кэшируем (и обновление не
        доедет до пользователя), либо не кэшируем (и каждый заход тянет сотни
        КБ — та самая медленная загрузка на мобильном). Подстановка хэша
        снимает выбор: адрес меняется РОВНО тогда, когда изменился файл.
        """
        html = (_frontend_dir / "index.html").read_text(encoding="utf-8")
        for asset in ("app.js", "styles.css", "canvas-doc.css", "horae.js", "player.js"):
            html = html.replace(f'"/{asset}"', f'"/{asset}?v={_asset_version(asset)}"')
        html = _localize_cdn(html, _vendor_files())
        return Response(html, media_type="text/html; charset=utf-8")

    app.mount("/", StaticFiles(directory=str(_frontend_dir), html=True), name="frontend")
