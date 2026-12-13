"""
Единый шлюз к LLM через LiteLLM.

По умолчанию запросы идут в УЖЕ ЗАПУЩЕННЫЙ LiteLLM-прокси (например, на :4000):
именно прокси хранит ключи провайдеров и список моделей. Адрес прокси и ключ
настраиваются в интерфейсе (вкладка «Подключение») и передаются сюда как `connection`.

Если proxy выключить (use_proxy=False), LiteLLM маршрутизирует напрямую по имени
модели ('gpt-4o' -> OpenAI, 'gemini/...' -> Google и т.д.) — ключи берутся из .env.

Вся обработка — на сервере: браузер только шлёт текст и слушает токены.
"""
import asyncio
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from typing import AsyncGenerator, Optional

import litellm

from backend import debug_log, media_refs, safety_policy, usage_stats
from backend.config import settings
from backend.schemas import AttachmentIn, GenerationParams

# Не роняем запрос, если провайдер не поддерживает какой-то параметр (например top_k
# у OpenAI). LiteLLM просто отбросит лишнее.
litellm.drop_params = True

# LiteLLM по умолчанию печатает предупреждения/инфо прямо в stdout. На сервере под
# tmux/nohup поток вывода может «отвалиться», и тогда запись лога падает с
# OSError [Errno 5] Input/output error — ПРЯМО во время запроса, обрывая генерацию
# (в чате это «Ошибка генерации: [Errno 5]» и пропавший текст). Глушим болтливость
# LiteLLM, чтобы её логи не могли уронить запрос через сломанный stdout.
litellm.suppress_debug_info = True
try:
    litellm.set_verbose = False  # deprecated в новых версиях — не критично
except Exception:  # noqa: BLE001
    pass
logging.getLogger("LiteLLM").setLevel(logging.ERROR)
logging.getLogger("litellm").setLevel(logging.ERROR)


# Полное снятие настраиваемых фильтров для Gemini / Vertex AI.
# Порог "OFF" (а не "BLOCK_NONE") — САМЫЙ пермиссивный: полностью выключает фильтр,
# тогда как BLOCK_NONE лишь «не блокировать, но оценивать». Для Gemini 2.5/3 "OFF"
# и так дефолт. Ставим явно на ВСЕ настраиваемые категории (в т.ч. CIVIC_INTEGRITY).
# Останутся только неотключаемые фильтры Google (PROHIBITED_CONTENT, SPII,
# BLOCKLIST, RECITATION) — их не снимает никакой порог, см. backend/safety_policy.py.
GEMINI_SAFETY_OFF = safety_policy.safety_settings("off")


def split_base64(data: str | None, default_mime: str = "") -> tuple[str, str]:
    """
    (mime, чистый base64) из data:URI или голого base64.

    Провайдер отвечает «Base64 decoding failed», а конвертер LiteLLM на прокси
    режет data:URI не там, если данные чуть «неровные»:
      * запись из браузера несёт параметры в mime — «video/webm;codecs=vp8,opus»:
        запятая внутри mime, и старый разбор «до первой запятой» отдавал
        провайдеру «opus;base64,AAAA…» вместо данных;
      * переносы строк и пробелы (MIME режет base64 по 76 символов);
      * URL-safe алфавит («-», «_») и срезанное выравнивание «=».
    Здесь всё это приводится к виду «type/subtype» + строгий base64.
    """
    d = (data or "").strip()
    mime = ""
    if d[:5].lower() == "data:":
        head, sep, payload = d.partition(";base64,")
        if not sep:
            head, _, payload = d.partition(",")
        mime = head[5:].split(";")[0].split(",")[0].strip().lower()
        d = payload
    if any(ch in d for ch in " \n\r\t"):
        d = "".join(d.split())
    if "-" in d or "_" in d:
        d = d.replace("-", "+").replace("_", "/")
    if len(d) % 4 in (2, 3):
        d += "=" * (4 - len(d) % 4)
    return (mime or (default_mime or "").split(";")[0].strip().lower()), d


def _attachment_data_uri(att: AttachmentIn, default_mime: str) -> str:
    """Чистый data:URI вложения (данные могут прийти и голым base64, и data:URI)."""
    mime, b64 = split_base64(att.data, default_mime)
    return f"data:{mime or default_mime};base64,{b64}"


def _content_from_attachment(att: AttachmentIn) -> dict:
    """Превращает вложение в content-блок формата OpenAI/LiteLLM."""
    if getattr(att, "media_id", None):
        # Media Vault: большое видео/аудио — ссылкой vault://, которая при
        # запросе станет gs:// копии в хранилище аккаунта модели (2.42.0).
        if att.ref_uri:
            from backend.media_refs import ref_block

            return ref_block(att.ref_uri, att.mime or "video/mp4")
        why = (att.vault_meta or {}).get("why") or "его копии в хранилище Google нет"
        return {"type": "text", "text": f"[Файл «{att.name or 'файл'}» модели не передан: {why}. "
                                        "Скажи об этом пользователю и не описывай файл по догадке.]"}
    kind = att.type
    mime = (att.mime or "").lower().split(";")[0].strip()
    # Старые записи: до появления типа "video" фронтенд помечал видео (и любые
    # не-картинки/не-аудио) как document — тогда бинарник декодировался как текст
    # и в контекст уходили мегабайты мусора. Перенаправляем по mime.
    if kind == "document" and mime.startswith("video/"):
        kind = "video"
    elif kind == "document" and mime.startswith("audio/"):
        kind = "audio"
    if kind == "image":
        img_mime = mime if mime.startswith("image/") else "image/jpeg"
        # format — ЯВНАЯ подсказка mime: старый конвертер LiteLLM на прокси иначе
        # может ошибиться с типом. Для картинок это тоже страховка.
        return {"type": "image_url", "image_url": {"url": _attachment_data_uri(att, img_mime),
                                                   "format": img_mime}}
    if kind == "video":
        # data:URI внутри image_url + ЯВНЫЙ format=video/… — LiteLLM создаёт для
        # Gemini inline_data именно как ВИДЕО (а не один кадр image/jpeg, чем грешит
        # старый конвертер на прокси). Отсюда и «слабый анализ видео».
        vmime = mime if mime.startswith("video/") else "video/mp4"
        return {"type": "image_url", "image_url": {"url": _attachment_data_uri(att, vmime), "format": vmime}}
    if kind == "audio":
        # Gemini 1.5 Pro принимает аудио НАТИВНО — Whisper не нужен. Формат — подтип
        # без параметров: «audio/ogg; codecs=opus» → «ogg», а не «ogg; codecs=opus».
        amime, b64 = split_base64(att.data, mime or "audio/wav")
        fmt = (mime or amime or "audio/wav").split("/")[-1] or "wav"
        return {"type": "input_audio", "input_audio": {"data": b64, "format": fmt}}
    if kind == "document":
        # Word/PDF/текст: конвертируем в PDF или извлекаем текст (см. document_service).
        from backend.document_service import prepare_document

        return prepare_document(att.data, att.mime, att.name)
    raise ValueError(f"Неизвестный тип вложения: {att.type}")


def _is_media_att(att: AttachmentIn) -> bool:
    """Медиа-вложение (фото/видео/аудио), в т.ч. легаси-видео/аудио под типом document."""
    mime = (att.mime or "").lower()
    return att.type in ("image", "audio", "video") or (
        att.type == "document"
        and (mime.startswith("video/") or mime.startswith("audio/") or mime.startswith("image/"))
    )


def _media_kind_ru(att: AttachmentIn) -> str:
    mime = (att.mime or "").lower()
    if att.type == "video" or mime.startswith("video/"):
        return "видео"
    if att.type == "audio" or mime.startswith("audio/"):
        return "аудио"
    if att.type == "image" or mime.startswith("image/"):
        return "изображение"
    return "файл"


def build_user_content(text: str, attachments: list[AttachmentIn], current: bool = False):
    """Собирает контент сообщения: строка без вложений, иначе список блоков.

    Перед каждым медиа-вложением (фото/видео/аудио) добавляем текстовую пометку
    с ИМЕНЕМ файла — иначе модель видит содержимое, но не знает, как файл назван.

    :param current: это файлы ТЕКУЩЕГО (самого свежего) сообщения. Тогда явно их
        выделяем — при «полной памяти» в контексте висят десятки старых файлов, и
        модель путает свежий файл с ранее присланными (узнаёт «не того»).
    """
    if not attachments:
        return text
    blocks: list = []
    if text:
        blocks.append({"type": "text", "text": text})
    media = [a for a in attachments if _is_media_att(a)]
    if current and media:
        kinds = ", ".join(sorted({_media_kind_ru(a) for a in media}))
        blocks.append({"type": "text", "text": (
            f"[⬇ ВНИМАНИЕ: ниже — {kinds} из ЭТОГО, самого свежего сообщения. Речь идёт "
            "именно об этих файлах. Проанализируй КАЖДЫЙ из них напрямую и целиком "
            "(видео — просмотри по кадрам, кто/что в кадре; аудио — прослушай полностью). "
            "НЕ путай их с файлами из более ранних сообщений и не переноси выводы оттуда.]"
        )})
    n_img = 0
    for att in attachments:
        name = (att.name or "").strip()
        if _is_media_att(att):
            where = "в этом сообщении" if current else "ранее присланный"
            label = f"[Файл {where}"
            if name:
                label += f": «{name}»"
            hid = ""
            if current and att.type == "image" and not getattr(att, "media_id", None):
                hid = f" · id=u{n_img}"   # референс для инструмента картинок (2.34.0)
                n_img += 1
            label += f" — {_media_kind_ru(att)}{hid}]"
            blocks.append({"type": "text", "text": label})
        blocks.append(_content_from_attachment(att))
    return blocks


# С какого объёма payload считаем запрос «большим» (base64-видео/аудио и т.п.).
_LARGE_PAYLOAD_BYTES = 8 * 1024 * 1024


def _payload_bytes(messages: list[dict]) -> int:
    """Приблизительный объём запроса в байтах (текст + inline base64-данные)."""
    total = 0
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            total += len(c)
        elif isinstance(c, list):
            for b in c:
                if not isinstance(b, dict):
                    continue
                t = b.get("type")
                if t == "text":
                    total += len(b.get("text") or "")
                elif t == "image_url":
                    total += len(((b.get("image_url") or {}).get("url")) or "")
                elif t == "input_audio":
                    total += len(((b.get("input_audio") or {}).get("data")) or "")
    return total


def _request_timeout(messages: list[dict], ref_mb: float = 0.0) -> int:
    """
    Таймаут под размер запроса: большие мультимодальные payload'ы (видео, аудио)
    добираются до Vertex и обрабатываются моделью значительно дольше 120 секунд —
    иначе крупный файл стабильно падал бы по таймауту, хотя провайдер его принимает.

    ВАЖНО: отсчёт идёт с момента запроса к LLM — файл к этому времени УЖЕ на нашем
    сервере (загрузка с устройства в таймаут не входит), но заливка payload'а
    «сервер → прокси → Vertex» входит. Поэтому даём время пропорционально размеру:
    ~10 секунд на МБ, минимум LARGE_REQUEST_TIMEOUT, потолок — полчаса.
    """
    size = _payload_bytes(messages)
    if size <= _LARGE_PAYLOAD_BYTES and ref_mb < 50:
        return settings.REQUEST_TIMEOUT
    mb = size // (1024 * 1024)
    # Файлы по ссылке через наш канал не идут — секунда на МБ на их чтение моделью.
    return max(settings.LARGE_REQUEST_TIMEOUT, min(1800, int(mb * 10 + ref_mb)))


def model_wait(connection) -> int | None:
    """
    «Сколько ждать ответа модели» из настроек подключения (2.29.1), секунды:
      * None — настройки нет (служебные вызовы без подключения, тесты): как
        раньше, REQUEST_TIMEOUT и STREAM_IDLE_TIMEOUT из .env;
      * 0 — своего ограничения нет: «думающая» модель (Carbon, Pro с высокими
        рассуждениями) молчит и по 3–5 минут — ждём, пока не упрёмся в потолок
        хода GENERATION_MAX_SECONDS; «Стоп» работает всегда;
      * N — ждать первый ответ и тишину посреди ответа не дольше N секунд.
    Настройка интерфейса главнее .env: там у многих осталось REQUEST_TIMEOUT=120
    из примера, и думающая модель падала на второй минуте.
    """
    if not isinstance(connection, dict) or "model_wait" not in connection:
        return None
    try:
        return max(0, int(connection.get("model_wait") or 0))
    except (TypeError, ValueError):
        return 0


def _wait_ceiling() -> int:
    return int(settings.GENERATION_MAX_SECONDS) if settings.GENERATION_MAX_SECONDS else 3600


def first_timeout(messages: list[dict], connection, ref_mb: float = 0.0) -> int:
    """Таймаут запроса к модели: по размеру запроса и по «сколько ждать ответа»."""
    base = _request_timeout(messages, ref_mb)
    wait = model_wait(connection)
    if wait is None:
        return base
    return max(base, wait if wait > 0 else _wait_ceiling())


def idle_limit(connection) -> float:
    """Сколько модель может молчать посреди ответа (0 — без ограничения)."""
    wait = model_wait(connection)
    if wait is None:
        return settings.STREAM_IDLE_TIMEOUT
    return wait


def _has_media_blocks(messages: list[dict], media=None) -> bool:
    """
    Есть ли файлы у ТЕКУЩЕЙ реплики: image_url/input_audio — фото, видео, PDF,
    аудио, данными или ссылкой — в последнем сообщении пользователя.

    Файлы истории не в счёт: модель теперь видит файлы всего окна, и одно фото
    где-то в чате включало бы платные рассуждения на КАЖДОМ ходу.

    :param media: (answered, history) — id() блоков из media_refs.materialize:
        файлы отвечаемой реплики (в «Продолжить» она не последняя) и файлы
        истории (в группе приклеены к последней реплике).
    """
    answered, history = media or (set(), set())
    if answered:
        return True
    last = next((m for m in reversed(messages) if m.get("role") == "user"), None)
    c = (last or {}).get("content")
    return isinstance(c, list) and any(
        isinstance(b, dict) and id(b) not in history
        and (b.get("type") in ("image_url", "input_audio") or "_te" in b)
        for b in c
    )


def effective_reasoning(params: Optional[GenerationParams], messages: list[dict], media=None) -> str:
    """
    Итоговый уровень рассуждений (reasoning_effort для LiteLLM):
      * явный выбор пользователя ("disable"/"low"/"medium"/"high") — как есть;
      * "auto"/пусто + в запросе есть файлы + включён file_reasoning — "medium":
        Gemini местами не думает над файлами без явного бюджета размышлений;
      * иначе "" — параметр не передаём, решает провайдер.

    ВАЖНО: авто-форс thinking НЕ применяем при включённом Zero-Censorship
    (disable_safety). У Gemini режим рассуждений добавляет СОБСТВЕННУЮ модерацию
    во время reasoning, которая душит контент даже при safety_settings=OFF —
    то есть авто-thinking незаметно ломал обход цензуры. Явный выбор уровня
    пользователем уважаем всегда: он сам решает баланс «рассуждения ↔ свобода».
    """
    if params is None:
        return ""
    effort = (params.reasoning_effort or "").strip().lower()
    if effort == "auto":
        effort = ""
    if effort:
        return effort  # явный выбор пользователя — всегда как есть
    # Автовключение — только когда фильтры НЕ сняты (иначе thinking их вернёт).
    if not params.disable_safety and params.file_reasoning and _has_media_blocks(messages, media):
        return "medium"
    return ""


def _merge_params(params: Optional[GenerationParams]) -> dict:
    """Сливает дефолты из .env с тем, что пришло из UI (UI имеет приоритет)."""
    merged = {
        "temperature": settings.DEFAULT_TEMPERATURE,
        "top_p": settings.DEFAULT_TOP_P,
        "top_k": settings.DEFAULT_TOP_K,
        "max_tokens": settings.DEFAULT_MAX_TOKENS,
        "repetition_penalty": settings.DEFAULT_REPETITION_PENALTY,
    }
    if params:
        for key, value in params.model_dump(exclude_none=True).items():
            # model/disable_safety/web_access/send_avatars/reasoning_*/context_tokens/
            # knowledge_chars обрабатываются отдельно — это наши настройки сборки
            # контекста, а не сэмплинг-параметры litellm.
            if key in ("model", "disable_safety", "web_access", "send_avatars",
                       "reasoning_effort", "file_reasoning", "context_tokens",
                       "knowledge_chars", "files_window", "safety_preset", "safety_overrides",
                       "image_tool", "studio", "studio_veo_seconds", "canvas_id", "doc_tools"):
                continue
            merged[key] = value
    return merged


# Переопределение сэмплинга для служебного вызова (память) без протаскивания
# params через complete/stream_completion: params=None у памяти держит фильтры
# безопасности выключенными (см. memory_service.build_manager), а нужны СВОИ
# температура и длинный вывод под снимок. ContextVar, а не аргумент функции —
# так сигнатуры complete/stream_completion не меняются (подмены в тестах на них
# рассчитаны).
_SAMPLING_OVERRIDES: ContextVar[Optional[dict]] = ContextVar("sampling_overrides", default=None)
# Только сэмплинг-параметры litellm — не даём протащить сюда что-то ещё по ошибке.
_OVERRIDABLE = ("max_tokens", "temperature", "top_p")


@contextmanager
def sampling_overrides(**kw):
    """
    Контекстный менеджер: пока активен, stream_completion добавляет переданные
    max_tokens/temperature/top_p ПОВЕРХ обычных дефолтов (_merge_params), не
    трогая ничего вне блока `with`. token/reset — чтобы вложенные и повторные
    вызовы (в т.ч. из разных asyncio-задач) не путали друг друга значениями.
    """
    token = _SAMPLING_OVERRIDES.set({k: v for k, v in kw.items() if k in _OVERRIDABLE and v is not None})
    try:
        yield
    finally:
        _SAMPLING_OVERRIDES.reset(token)


# Почему закончился стрим (finish_reason) — для служебного вызова, которому это
# важно. Непустой ответ, оборванный лимитом вывода, stream_completion отдаёт как
# успех (исключение с finish_reason — только для ПУСТОГО ответа), и сводчик
# памяти принимал обрывок снимка за брак модели: корректирующие ходы с тем же
# лимитом, три полноразмерных платных вызова и отказ — на каждом ходу
# (финальное ревью, I1). ContextVar с изменяемым «ящиком», а не аргумент:
# сигнатуры complete/stream_completion не меняются (на них рассчитаны подмены
# в тестах), и ящик виден стриму даже в дочерней задаче — она наследует копию
# контекста со ссылкой на тот же словарь.
_FINISH_PROBE: ContextVar[Optional[dict]] = ContextVar("finish_reason_probe", default=None)
# finish_reason обрыва по лимиту: OpenAI-совместимый «length», у Anthropic/Gemini
# в сыром виде «max_tokens»/«MAX_TOKENS» (LiteLLM обычно приводит к «length»).
_LENGTH_FINISH = frozenset({"length", "max_tokens"})


@contextmanager
def finish_reason_probe():
    """
    Пока блок активен, stream_completion пишет в отданный словарь
    finish_reason последнего стрима ({"finish_reason": None} — не сообщался).
    """
    box: dict = {"finish_reason": None}
    token = _FINISH_PROBE.set(box)
    try:
        yield box
    finally:
        _FINISH_PROBE.reset(token)


def is_length_finish(reason) -> bool:
    """Стрим оборван лимитом длины вывода (max_tokens)?"""
    return str(reason or "").strip().lower() in _LENGTH_FINISH


def model_max_output_tokens(model: str) -> Optional[int]:
    """
    Лимит вывода модели по карте LiteLLM (max_output_tokens); None — модель
    неизвестна.

    Нужен памяти: снимок переписывается целиком, и её max_tokens считается от
    бюджета снимка (1,4 × бюджет + 1024). LiteLLM значение не прижимает, и
    при модели по умолчанию gpt-4o (лимит 16 384) запрос с 17 824 получал 400
    «max_tokens is too large» на КАЖДОМ проходе — память молча не собиралась
    никогда (финальное ревью). Имя пробуем как есть, без первого префикса
    («litellm_proxy/gpt-4o» → «gpt-4o», «openrouter/openai/gpt-4o» →
    «openai/gpt-4o») и последним сегментом; псевдоним прокси, которого LiteLLM
    не знает, — None, без зажима.
    """
    name = (model or "").strip()
    if not name:
        return None
    candidates = [name]
    if "/" in name:
        candidates += [name.split("/", 1)[1], name.rsplit("/", 1)[1]]
    for candidate in dict.fromkeys(candidates):
        try:
            info = litellm.get_model_info(candidate)
        except Exception:  # noqa: BLE001 — «не знаю такую модель» у LiteLLM — Exception
            continue
        try:
            limit = int((info or {}).get("max_output_tokens") or 0)
        except (TypeError, ValueError, AttributeError):
            limit = 0
        if limit > 0:
            return limit
    return None


# Просить ли у провайдера отчёт о потраченных токенах (usage в конце стрима).
# Без него расход не посчитать: длина текста не учитывает ни файлы, ни кэш, ни
# размышления. Параметр стандартный (OpenAI-совместимый), но если чей-то прокси
# его не переварит — флаг гасится САМ на первом же отказе (см. stream_completion),
# чтобы неизвестный прокси не сломал генерацию целиком.
_ask_usage = True

# Признаки того, что запрос отвергнут ИМЕННО из-за stream_options, а не по сути.
_PARAM_ERROR_HINTS = ("stream_options", "unsupported", "unrecognized", "unexpected",
                      "invalid parameter", "extra fields", "unknown field")


def _is_stream_options_rejection(msg: str) -> bool:
    low = (msg or "").lower()
    return "stream_options" in low or (
        "stream" in low and any(h in low for h in _PARAM_ERROR_HINTS)
    )


# Заглушка-ключ: LiteLLM требует api_key даже если прокси работает БЕЗ авторизации.
# Без него вызов падает ещё до отправки запроса (AuthenticationError).
DUMMY_PROXY_KEY = "sk-no-key-required"


def account_prefix(connection: Optional[dict]) -> str:
    """Префикс активного аккаунта Google на прокси («» — основной), 2.25.0."""
    conn = connection or {}
    accounts = conn.get("accounts") or []
    try:
        idx = int(conn.get("active_account") or 0)
    except (TypeError, ValueError):
        idx = 0
    if 0 <= idx < len(accounts) and isinstance(accounts[idx], dict):
        return "".join(str(accounts[idx].get("prefix") or "").split())
    return ""


def with_account(connection: Optional[dict], model_name: str) -> str:
    """
    Имя модели на прокси с префиксом активного аккаунта. Имя, уже несущее
    префикс какого-то аккаунта, не трогаем: его выбрали явно (например,
    запасная модель «acc2/…» — второй аккаунт как запасной).
    """
    prefix = account_prefix(connection)
    name = (model_name or "").strip()
    if not prefix or not name:
        return name
    known = [str(a.get("prefix") or "").strip() for a in (connection or {}).get("accounts") or []
             if isinstance(a, dict)]
    if any(p and name.startswith(p) for p in known):
        return name
    return prefix + name


def _route_kwargs(connection: Optional[dict], model_name: str) -> dict:
    """
    Готовит ключи маршрутизации (model / api_base / api_key):
      * через LiteLLM-прокси — префикс 'litellm_proxy/' + api_base;
      * напрямую — LiteLLM сам выберет провайдера по имени модели.
    """
    conn = connection or {}
    use_proxy = conn.get("use_proxy", settings.LITELLM_USE_PROXY)
    base_url = (conn.get("base_url", settings.LITELLM_BASE_URL) or "").strip()
    api_key = conn.get("api_key", settings.LITELLM_API_KEY)
    # Чистим имя модели от случайных пробелов/табов/переводов строк (копипаст).
    model_name = (model_name or "").strip()

    if use_proxy and base_url:
        return {
            # Аккаунт Google — префиксом имени: прокси выберет его ключ.
            "model": f"litellm_proxy/{with_account(conn, model_name)}",
            "api_base": base_url,
            # Если ключ не задан — подставляем заглушку, иначе LiteLLM не отправит запрос.
            "api_key": api_key or DUMMY_PROXY_KEY,
        }
    return {"model": model_name}


# Распределение задач по аккаунтам (2.42.0): «Подключение» → карточка
# «Распределение задач по аккаунтам». Для каждой задачи — аккаунт Google
# (префикс на прокси) или «@active» — активный аккаунт чата. Модель задачи —
# её обычная модель (чат, Veo, картинки, Lyria, быстрая модель режиссёра) с
# префиксом выбранного аккаунта: и запрос, и файлы идут в проект и хранилище
# этого аккаунта, поэтому чужих gs:// (403) не бывает.
TASKS = ("chat", "veo", "image", "music", "voice")
ACTIVE = "@active"


def account_prefixes(connection: Optional[dict]) -> list[str]:
    return ["".join(str(a.get("prefix") or "").split()) for a in (connection or {}).get("accounts") or []
            if isinstance(a, dict)]


def task_prefix(connection: Optional[dict], task: str) -> str:
    """Префикс аккаунта задачи: выбранный в карточке или активный аккаунт чата."""
    v = ((connection or {}).get("task_accounts") or {})
    v = v.get(task) if isinstance(v, dict) else None
    if isinstance(v, str) and v != ACTIVE and v in account_prefixes(connection):
        return v
    return account_prefix(connection)


def base_name(connection: Optional[dict], model: str) -> str:
    """Имя модели без префикса аккаунта (и без «litellm_proxy/»)."""
    name = (model or "").strip()
    if name.startswith("litellm_proxy/"):
        name = name[len("litellm_proxy/"):]
    hit = next((p for p in sorted(account_prefixes(connection), key=len, reverse=True)
                if p and name.startswith(p)), "")
    return name[len(hit):]


def task_model(connection: Optional[dict], task: str, model: str) -> str:
    """Полное имя модели на прокси для задачи: префикс её аккаунта + базовое имя."""
    base = base_name(connection, model)
    return (task_prefix(connection, task) + base) if base else ""


def for_task(connection: Optional[dict], task: str) -> dict:
    """
    Подключение задачи: активным становится аккаунт задачи (with_account
    допишет его префикс к любой модели), а выбор остальных задач закрепляется
    как был — «активный аккаунт чата» для них не съезжает вслед за этой задачей.
    """
    conn = dict(connection or {})
    if not conn:
        return conn
    pinned = {t: task_prefix(conn, t) for t in TASKS}
    prefixes = account_prefixes(conn)
    if pinned[task] in prefixes:
        conn["active_account"] = prefixes.index(pinned[task])
    conn["task_accounts"] = pinned
    return conn


def explicit_route(connection: Optional[dict], model: str) -> dict:
    """
    Подключение, при котором имя модели уходит в прокси РОВНО таким, как задано:
    активный аккаунт — первый (основной, без префикса), поэтому with_account
    ничего не дописывает; префикс в самом имени выбирает свой аккаунт.
    """
    conn = dict(connection or {})
    accounts = [a for a in conn.get("accounts") or [] if isinstance(a, dict)]
    main = next((i for i, a in enumerate(accounts) if not str(a.get("prefix") or "").strip()), None)
    if main is None:
        conn["accounts"], conn["active_account"] = [], 0
    else:
        conn["active_account"] = main
    return conn


# Какой задаче принадлежит роль модели (быстрые роли — у своих задач).
ROLE_TASK = {"voice_director_model": "voice", "draft_model": "chat"}


def route_role(connection: Optional[dict], role: str, chat_model: str = "", fast_default: bool = False) -> tuple[dict, str]:
    """
    (подключение, модель) для служебной роли: аккаунт — из «Распределения
    задач», модель — быстрая (summary_model) у быстрых ролей, иначе модель чата.
    """
    conn = connection or {}
    tconn = for_task(conn, ROLE_TASK.get(role, "chat"))
    chat = base_name(conn, chat_model or conn.get("default_model") or settings.DEFAULT_MODEL or "")
    if fast_default:
        fast = base_name(conn, conn.get("summary_model") or "")
        return tconn, (fast or chat)
    return tconn, chat


def effective_model(params: Optional[GenerationParams], connection: Optional[dict]) -> str:
    """Какая модель реально пойдёт в запрос: UI > настройки подключения > .env."""
    if params and params.model:
        return params.model.strip()
    return ((connection or {}).get("default_model") or settings.DEFAULT_MODEL).strip()


def _apply_connection(call_kwargs: dict, params, connection: Optional[dict]) -> None:
    """
    Настраивает, КУДА уйдёт запрос. Имя модели: модель из UI (params.model) >
    модель по умолчанию из настроек подключения > DEFAULT_MODEL из .env.
    """
    conn = connection or {}
    model_name = (
        (params.model if params and params.model else None)
        or conn.get("default_model")
        or settings.DEFAULT_MODEL
    )
    call_kwargs.update(_route_kwargs(connection, model_name))


# Признаки того, что провайдер или прокси не переварили САМ запрос с файлами:
# обрыв связи или таймаут на передаче, лимит размера, битый base64.
_HEAVY_REQUEST_ERRORS = ("connection", "timed out", "timeout", "payload", "too large",
                         "exceeds", "413", "entity", "base64", "inline_data",
                         "invalid image", "image url not in expected format")


def _is_inline_media(b) -> bool:
    """Файл, лежащий в запросе ДАННЫМИ (data:URI, input_audio), — не ссылка на хранилище."""
    if not isinstance(b, dict):
        return False
    if b.get("type") == "input_audio":
        return True
    if b.get("type") == "image_url":
        return (((b.get("image_url") or {}).get("url")) or "")[:5].lower() == "data:"
    return False


# Запрос длиннее лимита модели по токенам.
# Провайдер отказал по нехватке мощности или лимита в минуту (429).
_RATE_LIMIT_SIGNS = ("resource exhausted", "resource_exhausted", "ratelimiterror", "rate limit",
                     "error code: 429", '"code": 429', "status 429", "quota exceeded")
# Облегчённый повтор после 429 (2.29.4): только для тяжёлых запросов — лёгкий
# упирается не в свой вес, и урезать ему нечего.
LIGHT_RETRY_MIN_TOKENS = 60_000
LIGHT_RETRY_PAUSE = 12.0
LIGHT_RETRY_KEEP = 4          # последних сообщений истории остаётся всегда


def _rate_limited(exc) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return any(s in text for s in _RATE_LIMIT_SIGNS)


def lighten_history(messages: list[dict], target_tokens: int, keep: int = LIGHT_RETRY_KEEP) -> tuple[list[dict], int]:
    """
    Копия запроса, где из ИСТОРИИ выброшены самые старые сообщения, пока запрос
    не станет не тяжелее target_tokens. Не трогаем: всё до истории (системный
    промпт, аватары, база знаний, снимок памяти), хвост (system перед текущей
    репликой), саму реплику и последние keep сообщений истории. История после
    обрезки начинается с реплики человека. Возвращает (копия, сколько выброшено).
    """
    from backend.horae_memory import estimate_content_tokens

    n = len(messages)
    last = n - 1
    while last >= 0 and messages[last].get("role") == "system":
        last -= 1
    if last <= 0 or messages[last].get("role") != "user":
        return messages, 0
    tail = last
    while tail > 0 and messages[tail - 1].get("role") == "system":
        tail -= 1
    first_ai = next((i for i in range(tail) if messages[i].get("role") == "assistant"), None)
    if first_ai is None:
        return messages, 0
    start = 0
    for i in range(first_ai):
        if messages[i].get("role") == "system":
            start = i + 1
    hist = messages[start:tail]
    if len(hist) <= keep:
        return messages, 0
    costs = [estimate_content_tokens(m.get("content")) for m in messages]
    total = sum(costs)
    cut = 0
    limit = len(hist) - keep
    while cut < limit and total > target_tokens:
        total -= costs[start + cut]
        cut += 1
    while cut < limit and hist[cut].get("role") != "user":
        total -= costs[start + cut]
        cut += 1
    if not cut:
        return messages, 0
    return messages[:start] + hist[cut:] + messages[tail:], cut


_TOKEN_LIMIT_ERRORS = ("maximum number of tokens", "input token count", "context length",
                       "context_length_exceeded", "too many tokens", "token limit")


def _history_ref_ids(messages: list[dict]) -> set:
    """id() блоков-ссылок на хранилище до последней реплики пользователя."""
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    return {
        id(b) for m in messages[:max(last_user, 0)] if isinstance(m.get("content"), list)
        for b in m["content"] if isinstance(b, dict) and b.get("type") == "image_url"
        and not _is_inline_media(b)
    }


def _history_positions(messages: list[dict], extra_ids=None, refs: bool = False,
                       keep_ids=None) -> list[tuple[int, int]]:
    """
    Где в запросе лежат данными файлы ИСТОРИИ: все файлы сообщений до
    последней реплики пользователя плюс блоки из extra_ids (файлы истории,
    которые группа приклеивает к самой последней реплике). Файлы по ссылке не
    считаются: их вес через наш канал не идёт, снимать их незачем.
    """
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    ids = extra_ids or set()
    keep = keep_ids or set()   # файлы отвечаемой реплики не снимаются никогда
    out = []
    for i, m in enumerate(messages):
        c = m.get("content")
        if not isinstance(c, list):
            continue
        for j, b in enumerate(c):
            media = _is_inline_media(b) or (refs and isinstance(b, dict) and b.get("type") == "image_url")
            if media and id(b) not in keep and (i < last_user or id(b) in ids):
                out.append((i, j))
    return out


def _history_media_count(messages: list[dict], extra_ids=None, keep_ids=None) -> int:
    """Сколько файлов истории лежит в запросе данными (см. _history_positions)."""
    return len(_history_positions(messages, extra_ids, keep_ids=keep_ids))


def _strip_history_media(messages: list[dict], extra_ids=None, refs: bool = False,
                         keep_ids=None) -> list[dict]:
    """
    Копия запроса без файлов истории, лежащих в нём данными: они заменяются
    короткой пометкой. Файлы самой реплики, ради которой ход, остаются; ссылки
    на хранилище, текст и подписи файлов («[Файл ранее присланный: «имя» —
    аудио]») — тоже, так что модель знает, что файлы были.
    """
    drop = set(_history_positions(messages, extra_ids, refs, keep_ids))
    if not drop:
        return messages
    out = []
    for i, m in enumerate(messages):
        c = m.get("content")
        if isinstance(c, list) and any((i, j) in drop for j in range(len(c))):
            c = [
                {"type": "text", "text": "[содержимое файла в этот раз не передано: запрос был слишком большим]"}
                if (i, j) in drop else b
                for j, b in enumerate(c)
            ]
            m = {**m, "content": c}
        out.append(m)
    return out


# Сколько ответов модели пользователю идёт прямо сейчас и когда закончился
# последний. Фоновый загрузчик файлов (backend/media_refs.py) ждёт тишины, чтобы
# не делить канал с ответом, который кто-то читает.
_USER_KINDS = frozenset({"chat", "canvas"})
_user_streams = 0
_last_stream_end = 0.0


def user_streams() -> int:
    """Сколько ответов пользователям стримится сейчас."""
    return _user_streams


def idle_for() -> float:
    """Секунд с конца последнего ответа пользователю (0 — ответ идёт сейчас)."""
    import time

    if _user_streams:
        return 0.0
    return time.monotonic() - _last_stream_end


# ---------------------------------------------------------------------------
# Пользователь — первым (2.22.0)
# ---------------------------------------------------------------------------
# После каждого ответа фоном стартовала служебная работа: сжатие памяти чата
# (до MEMORY_MAX_BATCHES_PER_TURN больших запросов подряд), память о
# пользователе, задачи Хроники. Всё — в ту же модель, если не задана отдельная
# «быстрая» (summary_model). Следующий ход человека попадал в очередь к модели
# вместе с ними: квота провайдера (особенно у preview-моделей Vertex) уходила
# фону, ход получал 429, LiteLLM повторял его с паузами — минуты ожидания.
# Первый ход после перезапуска был быстрым ровно потому, что фон ещё не шёл.
#
# Теперь фоновые запросы к модели (виды ниже) ждут, пока нет ни идущего, ни
# готовящегося хода и прошло BG_QUIET_SECONDS тишины, и идут строго по одному.
# Запросы, которые нужны самому ходу или нажатой кнопке, помечаются
# foreground() и не ждут.
_BACKGROUND_KINDS = frozenset({"summary", "horae", "profile", "diary"})
_preparing = 0                 # ходы, для которых сейчас собирается контекст
_bg_inflight = 0               # фоновых запросов к модели в полёте
_foreground: ContextVar[bool] = ContextVar("llm_foreground", default=False)
_bg_gate: tuple | None = None  # (цикл событий, семафор) — по одному фоновому запросу
# Отмена фоновой работы («Стоп», «Сбросить память»): ожидание очереди её слушает.
_bg_stop: ContextVar = ContextVar("llm_bg_stop", default=None)


class BackgroundCancelled(Exception):
    """Фоновую работу отменили, пока её запрос ждал свободную модель: запроса не было."""


@contextmanager
def stop_when(check):
    """check() → True — фоновый запрос, ещё ждущий очереди, не уходит (BackgroundCancelled)."""
    token = _bg_stop.set(check)
    try:
        yield
    finally:
        _bg_stop.reset(token)


@contextmanager
def foreground():
    """Запрос нужен человеку прямо сейчас (ход, кнопка) — не ставить его в фоновую очередь."""
    token = _foreground.set(True)
    try:
        yield
    finally:
        _foreground.reset(token)


@contextmanager
def turn_preparing():
    """Ход собирает контекст: фоновые запросы к модели пока не начинаются."""
    global _preparing
    _preparing += 1
    try:
        yield
    finally:
        _preparing -= 1


def background_inflight() -> int:
    return _bg_inflight


def users_busy() -> bool:
    """Идёт или готовится ход человека (ответ стримится, сохраняется, собирается контекст)."""
    from backend.generation import generation_manager

    return bool(_preparing or _user_streams or generation_manager.active())


def _bg_semaphore() -> asyncio.Semaphore:
    global _bg_gate
    loop = asyncio.get_running_loop()
    if _bg_gate is None or _bg_gate[0] is not loop:
        _bg_gate = (loop, asyncio.Semaphore(1))
    return _bg_gate[1]


async def _yield_to_users(kind: str) -> None:
    """Подождать, пока люди не ждут ответа (не дольше BG_MAX_WAIT_SECONDS)."""
    import time

    started = time.monotonic()
    quiet = max(0.0, float(settings.BG_QUIET_SECONDS))
    stop = _bg_stop.get()
    while True:
        if stop is not None and stop():
            raise BackgroundCancelled()
        if not users_busy() and idle_for() >= quiet:
            return
        if time.monotonic() - started >= settings.BG_MAX_WAIT_SECONDS:
            logging.getLogger("aichat.llm").info(
                "Фоновый запрос (%s) ждал свободной модели %d с — запускаю", kind, settings.BG_MAX_WAIT_SECONDS)
            return
        await asyncio.sleep(0.5)


def _notify(on_notice, note: str) -> None:
    if on_notice:
        try:
            on_notice(note)
        except Exception:  # noqa: BLE001 — пояснение не роняет ход
            pass


async def stream_completion(
    messages: list[dict],
    params: Optional[GenerationParams] = None,
    connection: Optional[dict] = None,
    on_thought=None,
    kind: str = "chat",
    on_notice=None,
) -> AsyncGenerator[str, None]:
    """
    Стримит ответ модели по токенам (async generator).
    Используется и веб-сервером (WS/SSE), и Telegram-ботом — логика единая.

    :param on_thought: колбэк для «размышлений» модели (reasoning_content) —
        они не входят в ответ, но их можно показать пользователю live.
    :param kind: под каким видом писать расход токенов в статистику
        (chat / summary / director / canvas / image-prompt). Позволяет увидеть,
        сколько квоты съедают ФОНОВЫЕ служебные вызовы, а сколько — сам чат.
    :param on_notice: колбэк для пояснения пользователю (строка), если запрос
        пришлось повторить облегчённым.

    Файлы истории приходят сюда заготовками (backend/media_refs.py): перед
    запросом каждая становится ссылкой на копию в хранилище провайдера, самим
    файлом (пока файлы истории укладываются в INLINE_FILES_MB) или пометкой.

    Если ответ ещё не начался, запрос повторяется один раз облегчённым:
      * модель не прочитала ссылки (файл удалён из хранилища, истёк, нет прав) —
        вместо них файлы целиком в пределах лимита, ссылки загрузятся заново;
      * прокси или провайдер не переварили сам запрос (обрыв, лимит размера,
        «Base64 decoding failed») — без файлов истории: файлы текущей реплики
        уходят, а о старых модель знает по подписям.
    """
    import time

    global _user_streams, _last_stream_end
    user_facing = kind in _USER_KINDS
    if user_facing:
        _user_streams += 1
    try:
        original = messages
        used: list[dict] = []
        ref_mb = 0.0
        hist_ids: set = set()
        hist_refs: set = set()
        answered: set = set()
        if media_refs.has_markers(messages):
            built = await media_refs.materialize(messages, params, connection)
            messages, used, ref_mb = built.messages, built.used, built.ref_mb
            hist_ids, hist_refs, answered = built.history_inline, built.history_refs, built.answered
        started = False
        try:
            async for token in _stream_once(messages, params, connection, on_thought, kind,
                                            ref_mb=ref_mb, media=(answered, hist_ids | hist_refs)):
                started = True
                yield token
            media_refs.note_success(used, params, connection)
            return
        except Exception as exc:  # noqa: BLE001
            if started or _tools_ran():
                raise
            error = exc

        bad = await media_refs.handle_ref_error(used, error, params, connection) if used else None
        if bad:
            built = await media_refs.materialize(original, params, connection, exclude_refs=bad)
            messages, used, ref_mb = built.messages, built.used, built.ref_mb
            hist_ids, hist_refs, answered = built.history_inline, built.history_refs, built.answered
            note = (f"Модель не смогла открыть {len(bad)} файл(ов) по ссылке — повторяю, отправив "
                    "их напрямую.")
            logging.getLogger("aichat.llm").warning("%s Исходная ошибка: %s", note, error)
            _notify(on_notice, note)
            try:
                async for token in _stream_once(messages, params, connection, on_thought, kind,
                                                ref_mb=ref_mb, media=(answered, hist_ids | hist_refs)):
                    started = True
                    yield token
                media_refs.note_success(used, params, connection)
                return
            except Exception as exc:  # noqa: BLE001
                if started or _tools_ran():
                    raise
                error = exc

        text = str(error).lower()
        if used and any(sign in text for sign in _TOKEN_LIMIT_ERRORS):
            # Вес файлов по ссылке оценивается по размеру, и длинная запись
            # низкого битрейта могла не влезть в лимит модели. Повтор — без
            # файлов истории вовсе (и ссылок тоже): иначе ход падал бы, пока
            # это сообщение в окне.
            drop_ids = hist_ids | hist_refs | _history_ref_ids(messages)
            note = "Файлы истории не влезли в лимит модели — повторяю без них."
            logging.getLogger("aichat.llm").warning("%s Исходная ошибка: %s", note, error)
            _notify(on_notice, note)
            async for token in _stream_once(
                    _strip_history_media(messages, drop_ids, refs=True, keep_ids=answered), params,
                    connection, on_thought, kind, ref_mb=ref_mb, media=(answered, drop_ids)):
                yield token
            return
        if _rate_limited(error):
            # 429 «Resource exhausted» на ТЯЖЁЛОМ ходе: у Google не хватило мощности
            # (или минутного лимита) на запрос такого веса, а прокси уже
            # повторил его несколько раз. Пауза — и один повтор вдвое легче: без
            # старой части окна и без файлов истории (2.29.4).
            from backend.horae_memory import estimate_content_tokens

            weight = sum(estimate_content_tokens(m.get("content")) for m in messages)
            if weight < LIGHT_RETRY_MIN_TOKENS:
                raise error
            light, cut = lighten_history(messages, weight // 2)
            light = _strip_history_media(light, hist_ids | hist_refs | _history_ref_ids(light), refs=True,
                                         keep_ids=answered)
            new_weight = sum(estimate_content_tokens(m.get("content")) for m in light)
            if new_weight >= weight * 0.85:
                raise error
            note = (f"Google не принял тяжёлый запрос (~{weight // 1000} тыс. токенов): «Resource "
                    f"exhausted». Повторяю облегчённым (~{new_weight // 1000} тыс.: без {cut} старых "
                    "сообщений окна и без файлов истории). Чтобы не упираться, уменьшите «Окно "
                    "контекста» и «Активное окно».")
            logging.getLogger("aichat.llm").warning("%s Исходная ошибка: %s", note, error)
            _notify(on_notice, note)
            await asyncio.sleep(LIGHT_RETRY_PAUSE)
            async for token in _stream_once(light, params, connection, on_thought, kind,
                                            ref_mb=0.0, media=(answered, hist_ids | hist_refs)):
                yield token
            return
        dropped = _history_media_count(messages, hist_ids, keep_ids=answered)
        if not dropped or not any(sign in text for sign in _HEAVY_REQUEST_ERRORS):
            raise error
        mb = _payload_bytes(messages) / (1024 * 1024)
        note = (f"Запрос с файлами истории (~{mb:.0f} МБ) не прошёл — повторяю без "
                f"{dropped} старых файлов; файлы этого сообщения ушли модели.")
        if not media_refs.usable(media_refs.route_for(params, connection)):
            note += (" Чтобы модель видела все файлы чата без таких сбоев, подключите хранилище "
                     "файлов у прокси: ⚙ → Генерация → «Файлы для модели».")
        logging.getLogger("aichat.llm").warning("%s Исходная ошибка: %s", note, error)
        _notify(on_notice, note)
        async for token in _stream_once(_strip_history_media(messages, hist_ids, keep_ids=answered),
                                        params, connection, on_thought, kind, ref_mb=ref_mb,
                                        media=(answered, hist_ids | hist_refs)):
            yield token
    finally:
        if user_facing:
            _user_streams -= 1
            _last_stream_end = time.monotonic()


class StreamStalled(RuntimeError):
    """Модель замолчала посреди ответа дольше STREAM_IDLE_TIMEOUT."""


async def _idle_guarded(response, limit=None):
    """
    Чанки стрима с ограничением тишины МЕЖДУ ними (settings.STREAM_IDLE_TIMEOUT).

    Таймаут LiteLLM — это таймаут одного чтения сокета; прокси, который держит
    соединение и шлёт пустые keep-alive байты, под него не попадает, и ход висел
    без конца без единого события. Первый чанк ждём без этого ограничения: до
    него модель может долго читать файлы, а его уже ограничивают таймаут
    запроса и повторы LiteLLM. Любой следующий чанк (текст, размышления, usage)
    сбрасывает отсчёт.
    """
    it = response.__aiter__()
    first = True
    if limit is None:
        limit = settings.STREAM_IDLE_TIMEOUT
    while True:
        try:
            if first or not limit or limit <= 0:
                chunk = await it.__anext__()
            else:
                chunk = await asyncio.wait_for(it.__anext__(), limit)
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError:
            raise StreamStalled(f"Модель замолчала на {limit} с — ответ оборван (сколько ждать — "
                                "⚙ → «Подключение» → «Сколько ждать ответа модели», 0 — не обрывать)") from None
        first = False
        yield chunk


async def _close_stream(response) -> None:
    """Закрыть стрим модели явно (освобождает соединение с прокси), не дольше 2 с."""
    close = getattr(response, "aclose", None)
    if close is None:
        return
    try:
        await asyncio.wait_for(close(), 2)
    except Exception:  # noqa: BLE001 — закрытие best-effort, ошибка уже есть выше
        pass


# ---------------------------------------------------------------------------
# Кэш промпта провайдера (2.26.0)
# ---------------------------------------------------------------------------
# LiteLLM для Gemini (и Anthropic) собирает ВСЕ system-сообщения, где бы они ни
# стояли, в одно поле в самом начале запроса. Наш хвост — снимок состояния,
# найденные воспоминания, время, заметка автора — меняется каждый ход, и
# оказывался перед историей: начало запроса не совпадало с прошлым ни разу,
# неявный кэш Google промахивался (из кэша шло ~3% входа). Теперь system после
# начала переписки уходят служебной вставкой от пользователя на своём месте —
# как это делают другие клиенты Gemini; в начале остаётся только неизменное.
CONTEXT_NOTE_HEADER = ("[Служебный контекст движка для этого ответа — не реплика собеседника: "
                       "учитывай его и следуй его указаниям, но не пересказывай его]")


def _tools_ran() -> bool:
    """Инструмент чата уже отработал (картинка оплачена) — ход начат, повторять с нуля нельзя."""
    from backend import chat_tools

    tc = chat_tools.current()
    return bool(tc is not None and tc.ran)


def cache_friendly_messages(messages: list[dict]) -> list[dict]:
    """
    Хвост хода — подряд идущие system прямо перед последней репликой
    пользователя — одной user-вставкой с пометкой на том же месте. Только он
    меняется от хода к ходу; всё до истории (системный промпт, база знаний,
    снимок памяти) остаётся system, как раньше, — оно стабильно и кэшируется.
    System ПОСЛЕ последней реплики (инструкция канваса) не трогаем.
    Выключается PROMPT_CACHING=false.
    """
    if not settings.PROMPT_CACHING or not messages:
        return messages
    last = len(messages) - 1
    while last >= 0 and messages[last].get("role") == "system":
        last -= 1
    if last <= 0 or messages[last].get("role") != "user":
        return messages
    first = last
    while first > 0 and messages[first - 1].get("role") == "system":
        first -= 1
    # Нечего переносить, или перед хвостом нет переписки (одни system —
    # служебный запрос: память, профиль) — оставляем как есть.
    if first == last or first == 0:
        return messages
    texts: list = []
    has_media = False
    for m in messages[first:last]:
        c = m.get("content")
        if isinstance(c, str):
            if c.strip():
                texts.append(c)
        elif isinstance(c, list) and c:
            texts.append(list(c))
            has_media = True
    if not texts:
        return messages
    if not has_media:
        note = {"role": "user", "content": CONTEXT_NOTE_HEADER + "\n\n" + "\n\n".join(texts)}
    else:
        parts: list = [{"type": "text", "text": CONTEXT_NOTE_HEADER}]
        for t in texts:
            parts.extend([{"type": "text", "text": t}] if isinstance(t, str) else t)
        note = {"role": "user", "content": parts}
    return messages[:first] + [note] + messages[last:]


async def _stream_once(
    messages: list[dict],
    params: Optional[GenerationParams] = None,
    connection: Optional[dict] = None,
    on_thought=None,
    kind: str = "chat",
    ref_mb: float = 0.0,
    media=None,
) -> AsyncGenerator[str, None]:
    """
    Одна попытка ответа модели — с раундами инструментов (2.34.0): модель
    вызвала инструмент (картинка в чате) — выполняем, добавляем результат в
    разговор и продолжаем тот же ответ. Без инструментов — один запрос.
    """
    from backend import chat_tools

    tc = chat_tools.current() if kind == "chat" else None
    if tc is not None and params is not None:
        tc.image_tool = bool(params.image_tool)
        tc.studio = bool(params.studio)
        tc.veo_budget = params.studio_veo_seconds
        if params.web_access or not tc.specs():
            tc = None   # поиск Google и свои инструменты вместе Gemini принимает не везде
    # Хвост хода сворачиваем ОДИН раз: раунды с инструментами дописываются
    # после него, и начало запроса (кэш провайдера) у всех раундов одинаковое.
    msgs = cache_friendly_messages(messages)
    said = False      # в ответе уже есть текст
    ran = False       # инструмент уже работал (картинка оплачена)
    max_rounds = tc.max_rounds if tc is not None else chat_tools.MAX_ROUNDS
    for rnd in range(max_rounds + 1):
        captured: list = []
        round_text: list = []
        tools = tc.specs() if tc is not None and rnd < max_rounds else None
        first = True
        try:
            async for token in _stream_attempt(msgs, params, connection, on_thought, kind, ref_mb, media,
                                               tools=tools, captured=captured, round_text=round_text,
                                               allow_empty=ran):
                if first and ran and said:
                    yield "\n\n"   # текст после картинки — новым абзацем
                first = False
                said = True
                yield token
        except Exception as exc:  # noqa: BLE001
            if not ran:
                raise
            # Картинка уже нарисована и оплачена, а комментарий модели не дошёл
            # (429, обрыв): ответ сохраняем с картинкой и честной пометкой.
            logging.getLogger("aichat.llm").warning("После картинки модель не ответила: %s", exc)
            yield ("\n\n" if said else "") + f"🎨 (картинка готова; комментарий модели не дошёл: {str(exc)[:200]})"
            return
        if not captured:
            if ran and not said:
                yield "🎨"   # модель промолчала после картинки — ответ не пустой, картинка сохранится
            return
        if on_thought:
            try:   # пока рисуется картинка (десятки секунд), человек видит, что идёт
                on_thought("\n🎨 Рисую картинку…\n")
            except Exception:  # noqa: BLE001
                pass
        ran = True
        msgs = list(msgs) + await tc.run(captured, "".join(round_text))


async def _stream_attempt(
    messages: list[dict],
    params: Optional[GenerationParams] = None,
    connection: Optional[dict] = None,
    on_thought=None,
    kind: str = "chat",
    ref_mb: float = 0.0,
    media=None,
    tools: list | None = None,
    captured: list | None = None,
    round_text: list | None = None,
    allow_empty: bool = False,
) -> AsyncGenerator[str, None]:
    """Один запрос к модели со стримом (см. stream_completion, _stream_once)."""
    call_kwargs: dict = {
        "messages": cache_friendly_messages(messages),
        "stream": True,
        # Большой мультимодальный запрос (видео/аудио) получает увеличенный таймаут —
        # и файлы, переданные ссылкой, тоже: модель читает их у себя, и на час
        # видео до первого токена уходит заметно больше двух минут.
        "timeout": first_timeout(messages, connection, ref_mb),
        # Сбой/лимит провайдера (429 RESOURCE_EXHAUSTED, обрыв связи) — LiteLLM
        # повторяет с экспоненциальным бэкоффом, прежде чем отдать ошибку наверх.
        "num_retries": settings.LLM_NUM_RETRIES,
        **_merge_params(params),
    }
    # Служебные вызовы (память) кладут свою температуру/max_tokens поверх
    # обычных дефолтов — см. sampling_overrides выше.
    call_kwargs.update(_SAMPLING_OVERRIDES.get() or {})
    _apply_connection(call_kwargs, params, connection)
    # Media Vault (2.42.0): ссылки vault:// — в gs:// копии в хранилище
    # аккаунта ЭТОЙ модели (догрузка через его прокси, иначе выжимка данными):
    # модель не получает чужих gs://, а значит и 403 на файл.
    from backend import media_vault

    call_kwargs["messages"] = await media_vault.resolve_refs(call_kwargs["messages"],
                                                             call_kwargs.get("model", ""), connection)

    # Рассуждения (thinking): уровень пользователя или авто-включение при файлах.
    # LiteLLM транслирует reasoning_effort в thinkingBudget Gemini.
    # ВАЖНО: у нас модель идёт как 'litellm_proxy/…', и внешний LiteLLM с
    # drop_params=True НЕ знает, что прокси-модель поддерживает reasoning_effort —
    # и ТИХО выкидывает его (поэтому «высокие» размышления не доходили до Gemini).
    # allowed_openai_params форсирует проброс параметра в прокси как есть.
    reasoning = effective_reasoning(params, messages, media)
    allowed_params: list[str] = []
    if reasoning:
        call_kwargs["reasoning_effort"] = reasoning
        allowed_params.append("reasoning_effort")

    # Доступ в интернет: инструмент веб-поиска (Google Search grounding у Gemini).
    # Тоже пробрасываем принудительно, иначе drop_params может его выкинуть.
    if params and params.web_access:
        call_kwargs["tools"] = [{"googleSearch": {}}]
        allowed_params.append("tools")
    elif tools:
        # Инструменты чата (2.34.0): модель может сама нарисовать картинку.
        call_kwargs["tools"] = tools
        call_kwargs["tool_choice"] = "auto"
        allowed_params += ["tools", "tool_choice"]

    if allowed_params:
        call_kwargs["allowed_openai_params"] = allowed_params

    # Полная свобода по умолчанию: снимаем настраиваемые фильтры, если пользователь
    # их не включил явно (disable_safety=True — дефолт) ИЛИ это служебный вызов
    # без params (режиссёр, заголовок канваса и т.п.) — их тоже нельзя блокировать.
    # Для не-Gemini провайдеров LiteLLM отбросит safety_settings (drop_params).
    #
    # Порог берётся из настроек обхода цензуры: общий пресет + точечные
    # переопределения по категориям (⚙ → Генерация → «🛡 Обход цензуры»).
    safety_off = params is None or params.disable_safety
    if safety_off:
        preset = (params.safety_preset if params else "") or "off"
        overrides = (params.safety_overrides if params else None) or None
        settings_list = safety_policy.safety_settings(preset, overrides)
        if settings_list:
            call_kwargs["safety_settings"] = settings_list

    # Запись в отладочный лог: что именно уходит в прокси.
    entry = debug_log.log_request(
        "chat", call_kwargs["model"], call_kwargs.get("api_base"),
        {
            # Как реально ушло (после cache_friendly_messages): хвост — вставкой.
            "messages": debug_log.summarize_messages(call_kwargs["messages"]),
            "params": {k: call_kwargs.get(k) for k in ("temperature", "top_p", "max_tokens")},
            "safety_off": safety_off,
            "reasoning": reasoning or "auto",
            # Вес запроса с файлами (base64): видно, какой ход упёрся в лимит
            # прокси или провайдера, а какой прошёл.
            "payload_mb": round(_payload_bytes(messages) / (1024 * 1024), 1),
            # Чей запрос (chat — ход человека; summary/horae/profile — фон) и
            # сколько он шёл: до первого ответа модели и целиком (2.22.0).
            "purpose": kind,
        },
    )
    import time as _time

    _t_start = _time.monotonic()
    global _ask_usage
    if _ask_usage:
        # Просим провайдера прислать usage в последнем чанке стрима. Без этого
        # расход токенов не виден вообще: считать «на глазок» по длине текста
        # бессмысленно (файлы, кэш и размышления так не посчитать).
        call_kwargs["stream_options"] = {"include_usage": True}
    response = None
    # Живые окна лимитов (2.33.0): попытка считается сразу, вход — оценкой до ответа.
    try:
        from backend.horae_memory import estimate_content_tokens

        _est = sum(estimate_content_tokens(m.get("content")) for m in call_kwargs["messages"]
                   if isinstance(m, dict))
    except Exception:  # noqa: BLE001
        _est = 0
    _live = usage_stats.live_begin(kind, call_kwargs.get("model", ""), _est)
    try:
        try:
            response = await litellm.acompletion(**call_kwargs)
        except Exception as first:  # noqa: BLE001
            # Прокси не принял stream_options — гасим учёт токенов НАВСЕГДА (до
            # перезапуска) и повторяем запрос без него. Статистика — не повод
            # ронять генерацию; в 📊 просто не появятся цифры.
            if not (_ask_usage and _is_stream_options_rejection(str(first))):
                raise
            logging.getLogger("aichat.usage").warning(
                "Прокси не принял stream_options — учёт токенов отключён: %s", first
            )
            _ask_usage = False
            call_kwargs.pop("stream_options", None)
            response = await litellm.acompletion(**call_kwargs)
        try:
            usage_stats.live_headers(call_kwargs.get("model", ""),
                                     (getattr(response, "_hidden_params", None) or {}).get("additional_headers"))
        except Exception:  # noqa: BLE001
            pass
        text = ""
        finish_reason = None
        thought_len = 0
        usage: dict = {}
        async for chunk in _idle_guarded(response, idle_limit(connection)):
            if "ttft_s" not in entry:
                entry["ttft_s"] = round(_time.monotonic() - _t_start, 1)
            # usage приходит отдельным служебным чанком в самом конце стрима
            # (иногда — прицепом к последнему содержательному). Забираем и то, и то.
            usage = usage_stats.extract_usage(chunk) or usage
            if not getattr(chunk, "choices", None):
                continue  # служебный чанк без choices (например, usage)
            choice = chunk.choices[0]
            fr = getattr(choice, "finish_reason", None)
            if fr:
                finish_reason = fr
            # «Думающие» модели (Gemini 3.x и т.п.) стримят рассуждения отдельным
            # полем — в ответ они не идут, но их можно показать пользователю live.
            rc = getattr(choice.delta, "reasoning_content", None)
            if rc:
                thought_len += len(rc)
                if on_thought:
                    try:
                        on_thought(rc)
                    except Exception:  # noqa: BLE001 — показ мыслей не роняет стрим
                        pass
            for tcd in (getattr(choice.delta, "tool_calls", None) or []) if captured is not None else []:
                _collect_tool_call(captured, tcd)
            delta = choice.delta.content
            if delta:
                text += delta
                yield delta
        entry["dur_s"] = round(_time.monotonic() - _t_start, 1)
        if finish_reason:
            entry["finish_reason"] = finish_reason
        probe = _FINISH_PROBE.get()
        if probe is not None:
            probe["finish_reason"] = finish_reason
        usage_stats.live_end(_live, usage, "ok")
        if usage:
            # Видно прямо в отладочной панели: сколько ушло во вход, сколько из
            # него взято из кэша провайдера (дешёвая часть) и сколько сгенерировано.
            entry["usage"] = usage
            usage_stats.record(kind, call_kwargs["model"], usage)
        if captured:
            entry["tool_calls"] = [c.get("name") for c in captured]
        if round_text is not None:
            round_text.append(text)
        if not text and not captured and not allow_empty:
            # Стрим завершился «успешно», но контента НЕТ. Молчать нельзя — иначе
            # пользователь видит «ничего» без объяснений. Диагноз ставим по
            # finish_reason: настраиваемый фильтр (лечится порогами), НЕотключаемый
            # фильтр Google (порогами НЕ лечится) или исчерпанный лимит ответа —
            # это принципиально разные случаи с разными действиями.
            msg = safety_policy.explain_block(
                finish_reason,
                thought_len=thought_len,
                safety_off=safety_off,
                reasoning=reasoning,
                max_tokens=call_kwargs.get("max_tokens"),
            )
            entry["blocked"] = True
            debug_log.finish(entry, "error", error=msg)
            raise RuntimeError(msg)
        debug_log.finish(entry, "ok", preview=text[:400])
    except asyncio.CancelledError:
        if _live.get("status") == "pending":
            usage_stats.live_end(_live, None, "cancelled")
        # Stop или потолок хода (backend/generation.py). Запись в отладке иначе
        # висела бы «...» навсегда, а незакрытый стрим держал бы соединение с
        # прокси (и генерацию у провайдера) до сборки мусора.
        if entry.get("status") == "...":
            debug_log.finish(entry, "error", error="Остановлено")
        await _close_stream(response)
        raise
    except Exception as exc:  # noqa: BLE001
        await _close_stream(response)
        msg = str(exc)
        if _live.get("status") == "pending":
            usage_stats.live_end(_live, None, "429" if _rate_limited(exc) else "error")
            try:
                usage_stats.live_headers(call_kwargs.get("model", ""), getattr(exc, "litellm_response_headers", None))
            except Exception:  # noqa: BLE001
                pass
        # Обрыв соединения на БОЛЬШОМ запросе — объясняем по-человечески: голое
        # «Connection error» не говорит, что прокси/провайдер оборвали связь
        # именно во время передачи крупного файла (лимит размера или память).
        size = _payload_bytes(messages)
        if size > _LARGE_PAYLOAD_BYTES and "connection" in msg.lower():
            mb = size // (1024 * 1024)
            friendly = (
                f"Соединение оборвалось на большом запросе (~{mb} МБ с учётом base64): "
                "прокси или провайдер закрыли связь во время передачи файла. Обычно это "
                "лимит размера запроса или нехватка памяти у LiteLLM-прокси (смотрите его "
                f"консоль/лог) либо ограничение провайдера. Исходная ошибка: {msg}"
            )
            if entry.get("status") != "error":
                debug_log.finish(entry, "error", error=friendly)
            raise RuntimeError(friendly) from exc
        # Модель думала дольше, чем мы готовы ждать: говорим, где это поменять.
        if "timed out" in msg.lower() or "timeout" in type(exc).__name__.lower():
            friendly = (
                f"Модель не начала отвечать за {call_kwargs.get('timeout')} с. Думающим моделям "
                "(Carbon, Pro с рассуждениями) бывает нужно больше: ⚙ → «Подключение» → "
                "«Сколько ждать ответа модели» — 0 (не обрывать) или больше секунд. "
                f"Исходная ошибка: {msg}"
            )
            if entry.get("status") != "error":
                debug_log.finish(entry, "error", error=friendly)
            raise RuntimeError(friendly) from exc
        if entry.get("status") != "error":  # не перетираем детальную запись о пустом ответе
            debug_log.finish(entry, "error", error=msg)
        raise


async def complete(
    messages: list[dict],
    params: Optional[GenerationParams] = None,
    connection: Optional[dict] = None,
    kind: str = "service",
) -> str:
    """Разовый (нестриминговый) ответ — собираем целиком из стрима. Удобно для
    служебных задач, например «сочини промпт картинки по контексту чата».

    :param kind: вид запроса для статистики расхода (summary / director / canvas…).
        По умолчанию «service» — так фоновые вызовы не смешиваются с самим чатом.
        Фоновые виды (_BACKGROUND_KINDS) уступают модель ходам людей.
    """
    global _bg_inflight
    if kind in _BACKGROUND_KINDS and not _foreground.get():
        stop = _bg_stop.get()
        sem = _bg_semaphore()
        # Очередь к семафору тоже слушает отмену: за ним может стоять чужой
        # фоновый запрос на минуты.
        # Опрос, а не wait_for(acquire): свободный семафор берётся без
        # переключения задач, а wait_for на гонке с таймаутом терял бы место.
        while True:
            if stop is not None and stop():
                raise BackgroundCancelled()
            if not sem.locked():
                await sem.acquire()
                break
            await asyncio.sleep(0.5)
        try:
            await _yield_to_users(kind)
            _bg_inflight += 1
            try:
                return "".join([
                    chunk async for chunk in stream_completion(messages, params, connection, kind=kind)
                ])
            finally:
                _bg_inflight -= 1
        finally:
            sem.release()
    return "".join([
        chunk async for chunk in stream_completion(messages, params, connection, kind=kind)
    ])


# Эмбеддинги нужны памяти на КАЖДОМ ходу (вектор текущей реплики), поэтому ждать
# их дольше нескольких секунд нельзя: зависший провайдер задерживал бы ответ в
# чате. Не успели — память молча переходит на сравнение по словам.
_EMBED_TIMEOUT = 10


async def embed(texts: list[str], connection: Optional[dict] = None) -> list[list[float]] | None:
    """
    Векторы (эмбеддинги) текстов для поиска фактов памяти Horae (см. horae_recall).

    Модель — connection["embedding_model"], маршрут тот же, что у чата (прокси или
    напрямую). Пустая модель — эмбеддинги выключены, возвращаем None. Любая ошибка
    или таймаут — тоже None, а не исключение: без векторов память работает по
    словам, а вот упавший из-за них ход пользователь не простил бы.
    """
    conn = connection or {}
    model_name = (conn.get("embedding_model") or "").strip()
    texts = [t or " " for t in (texts or [])]  # пустая строка у части провайдеров — 400
    if not model_name or not texts:
        return None
    kwargs: dict = {
        "input": texts,
        "timeout": _EMBED_TIMEOUT,
        **_route_kwargs(connection, model_name),
    }
    entry = debug_log.log_request(
        "embedding", kwargs["model"], kwargs.get("api_base"),
        {"texts": len(texts), "chars": sum(len(t) for t in texts)},
    )
    try:
        # wait_for поверх timeout провайдера: у части маршрутов LiteLLM свой
        # таймаут не соблюдает, а висеть дольше обещанного память не имеет права.
        resp = await asyncio.wait_for(litellm.aembedding(**kwargs), _EMBED_TIMEOUT + 2)
        data = getattr(resp, "data", None)
        if data is None and isinstance(resp, dict):
            data = resp.get("data")
        items = []
        for pos, item in enumerate(data or []):
            vec = getattr(item, "embedding", None)
            idx = getattr(item, "index", None)
            if isinstance(item, dict):
                vec = item.get("embedding", vec)
                idx = item.get("index", idx)
            items.append((idx if isinstance(idx, int) else pos, vec))
        # Порядок — по index из ответа: провайдер не обязан возвращать векторы в
        # порядке входа, а перепутанный вектор тихо привязал бы факт к чужому смыслу.
        items.sort(key=lambda p: p[0])
        vectors = [[float(x) for x in vec] for _, vec in items if vec]
        if len(vectors) != len(texts):
            raise ValueError(f"получено {len(vectors)} векторов на {len(texts)} текстов")
    except Exception as exc:  # noqa: BLE001 — без векторов память работает по словам
        logging.getLogger("aichat.horae").warning("Эмбеддинги (%s) недоступны: %s", model_name, exc)
        debug_log.finish(entry, "error", error=str(exc) or type(exc).__name__)
        return None
    usage_stats.record("embedding", kwargs["model"], usage_stats.extract_usage(resp))
    debug_log.finish(entry, "ok", preview=f"{len(vectors)} × {len(vectors[0]) if vectors else 0}")
    return vectors


async def generate_image(
    prompt: str, connection: Optional[dict] = None, size: str = "1024x1024"
) -> str:
    """
    Генерация изображения (арта) через LiteLLM. Модель берётся из настроек
    подключения (поле image_model) — в вашем прокси должна быть настроена
    модель генерации картинок. Возвращает URL или data:image base64.
    """
    conn = connection or {}
    model_name = conn.get("image_model") or "dall-e-3"

    kwargs: dict = {
        "prompt": prompt,
        "n": 1,
        "size": size,
        "timeout": first_timeout([], connection),
        **_route_kwargs(connection, model_name),
    }
    entry = debug_log.log_request(
        "image", kwargs["model"], kwargs.get("api_base"),
        {"prompt": prompt[:200], "size": size},
    )
    try:
        response = await litellm.aimage_generation(**kwargs)
    except Exception as exc:  # noqa: BLE001
        debug_log.finish(entry, "error", error=str(exc))
        raise
    debug_log.finish(entry, "ok", preview="(картинка получена)")

    item = response.data[0]
    # У разных провайдеров результат приходит как b64_json или как url.
    b64 = getattr(item, "b64_json", None) or (
        item.get("b64_json") if isinstance(item, dict) else None
    )
    if b64:
        return "data:image/png;base64," + b64
    url = getattr(item, "url", None) or (
        item.get("url") if isinstance(item, dict) else None
    )
    return url or ""


def _collect_tool_call(acc: list, tcd) -> None:
    """Склейка вызова инструмента из кусков стрима (id, имя, аргументы по частям)."""
    get = (lambda o, k: o.get(k)) if isinstance(tcd, dict) else (lambda o, k: getattr(o, k, None))
    idx = get(tcd, "index")
    idx = len(acc) if idx is None else int(idx)
    while len(acc) <= idx:
        acc.append({"id": "", "name": "", "arguments": ""})
    c = acc[idx]
    if get(tcd, "id"):
        c["id"] = get(tcd, "id")
    fn = get(tcd, "function")
    if fn is not None:
        fget = (lambda k: fn.get(k)) if isinstance(fn, dict) else (lambda k: getattr(fn, k, None))
        if fget("name"):
            c["name"] = fget("name")
        if fget("arguments"):
            c["arguments"] += fget("arguments")
    psf = get(tcd, "provider_specific_fields")
    if psf:
        c["provider_specific_fields"] = dict(psf) if not isinstance(psf, dict) else psf
    if not c["id"]:
        c["id"] = f"call_{idx}"


async def generate_image_tool(prompt: str, refs: list, aspect: str, size: str, model: str,
                              connection: Optional[dict] = None) -> str:
    """
    Картинка для инструмента чата и Canvas — моделью картинок с префиксом
    аккаунта задачи «Генерация картинок» (chat_tools.pick_model). Без референсов — /images/generations с aspect_ratio и image_size (LiteLLM
    передаёт их Gemini как imageConfig); с референсами (правка, тот же
    персонаж) — через чат-модель картинок, соотношение — в тексте запроса.
    Возвращает data:URI (или URL).
    """
    # Имя модели уже полное (с префиксом аккаунта задачи) — уходит в прокси как есть.
    conn = explicit_route(connection, model)
    if not refs:
        kwargs: dict = {"prompt": prompt, "n": 1, "timeout": max(120, first_timeout([], conn)),
                        "extra_body": {"aspect_ratio": aspect, "image_size": size},
                        **_route_kwargs(conn, model)}
        entry = debug_log.log_request("image-tool", kwargs["model"], kwargs.get("api_base"),
                                      {"prompt": prompt[:200], "aspect": aspect, "size": size})
        try:
            response = await litellm.aimage_generation(**kwargs)
            item = response.data[0]
            b64 = getattr(item, "b64_json", None) or (item.get("b64_json") if isinstance(item, dict) else None)
            url = getattr(item, "url", None) or (item.get("url") if isinstance(item, dict) else None)
            if b64 or url:
                debug_log.finish(entry, "ok", preview="(картинка)")
                return ("data:image/png;base64," + b64) if b64 else url
            debug_log.finish(entry, "error", error="пустой ответ")
        except Exception as exc:  # noqa: BLE001 — модель не умеет /images: пробуем чатом
            debug_log.finish(entry, "error", error=str(exc))
            log = logging.getLogger("aichat.image")
            log.info("images/generations не вышло (%s) — пробую чатом", str(exc)[:200])
    text = (f"{prompt}\n\nAspect ratio: {aspect}. Output resolution: {size}. "
            + ("Use the attached images as references (keep the same character/details; apply the requested "
               "changes)." if refs else ""))
    return await generate_image_chat(text, refs, {**conn, "image_model": model})


def _extract_image_from_message(msg) -> str:
    """Достаёт сгенерированную картинку из ответа chat-модели (nano-banana и т.п.)."""
    # 1) Отдельное поле images (litellm для gemini image output).
    images = getattr(msg, "images", None)
    if images:
        for im in images:
            url = (im.get("image_url") or {}).get("url") if isinstance(im, dict) else None
            if url:
                return url
    # 2) content как список блоков с image_url.
    content = getattr(msg, "content", None)
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                url = (part.get("image_url") or {}).get("url")
                if url:
                    return url
    # 3) content как data:URI строкой.
    if isinstance(content, str) and content.startswith("data:image"):
        return content
    return ""


async def generate_image_chat(
    prompt: str, reference_images: list, connection: Optional[dict] = None
) -> str:
    """
    Генерация картинки через ЧАТ-модель (nano-banana / *-image): модели передаются
    референс-картинки (аватары, фото из чата) — она «видит» внешность и сцену.
    Картинку достаём из ответа. Работает не со всеми моделями (нужен image-вывод).
    """
    conn = connection or {}
    model_name = conn.get("image_model") or "gemini-2.5-flash-image"

    content: list = [{"type": "text", "text": prompt}]
    for ref in (reference_images or [])[:4]:
        if isinstance(ref, str) and (ref.startswith("data:image") or ref.startswith("http")):
            content.append({"type": "image_url", "image_url": {"url": ref}})

    kwargs: dict = {
        "messages": [{"role": "user", "content": content}],
        # Референсы — data:URI картинок; при большом объёме даём больше времени.
        "timeout": _request_timeout([{"role": "user", "content": content}]),
        **_route_kwargs(connection, model_name),
    }
    entry = debug_log.log_request(
        "image-chat", kwargs["model"], kwargs.get("api_base"),
        {"prompt": prompt[:200], "refs": len(content) - 1},
    )
    try:
        response = await litellm.acompletion(**kwargs)
        url = _extract_image_from_message(response.choices[0].message)
        if not url:
            raise RuntimeError(
                "Модель не вернула картинку в ответе. Возможно, выбранная модель "
                "генерит картинки через image_generation — выключите «через чат»."
            )
        debug_log.finish(entry, "ok", preview="(картинка из чата)")
        return url
    except Exception as exc:  # noqa: BLE001
        debug_log.finish(entry, "error", error=str(exc))
        raise
