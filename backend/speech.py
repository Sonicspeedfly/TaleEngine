"""
Голос персонажа (2.39.0): озвучка реплик чата через ElevenLabs.

Разделение настроек:
  * ключи и аккаунты ElevenLabs — вкладка «Подключение» (backend/voice.py);
  * голос персонажа (voice_id, описание манеры, ползунки, режиссура) — карточка
    персонажа (Character.voice), вкладка «Персонаж».

Озвучка сообщения (POST /api/voice/speak-message):
  1. кэш: у сообщения уже есть озвучка того же текста тем же голосом — отдаём
     её сразу, без запроса в ElevenLabs и без LLM;
  2. режиссура (если включена): быстрая модель ОСНОВНОГО аккаунта расставляет
     аудио-теги ([sighs], [whispers], паузы…) под характер и настроение,
     не меняя слов;
  3. ElevenLabs TTS (модель — из «Подключения», голос и ползунки — персонажа);
  4. mp3 → media/speech/<message_id>-<id>.mp3 + запись Media Vault (kind
     «speech», только локально — в Google не выгружается);
  5. ответ: {audio_url, duration_sec, directed_script, …}.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re

log = logging.getLogger("taleengine.speech")

DEFAULT_SETTINGS = {"stability": 0.38, "similarity_boost": 0.80, "style": 0.30, "use_speaker_boost": True}
CHUNK_CHARS = 4000          # ElevenLabs принимает до ~5000 символов за запрос
MAX_TEXT_CHARS = 20000      # больше — не озвучиваем (дорого и долго)
_locks: dict[int, asyncio.Lock] = {}


class SpeechError(Exception):
    """Понятная человеку причина, почему озвучка не получилась."""


# ================================ голос персонажа ================================

def _num(v, default: float) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return default if f != f else max(0.0, min(1.0, f))   # NaN → по умолчанию


def char_voice(raw) -> dict:
    """Нормализованный профиль голоса персонажа (с умолчаниями)."""
    raw = raw if isinstance(raw, dict) else {}
    st = raw.get("voice_settings") if isinstance(raw.get("voice_settings"), dict) else {}
    vid = str(raw.get("voice_id") or "").strip()
    return {
        "voice_id": vid if re.fullmatch(r"[A-Za-z0-9]{8,64}", vid) else "",
        "voice_name": str(raw.get("voice_name") or "").strip()[:80],
        "voice_description": str(raw.get("voice_description") or "").strip()[:1500],
        "voice_settings": {
            "stability": _num(st.get("stability"), DEFAULT_SETTINGS["stability"]),
            "similarity_boost": _num(st.get("similarity_boost"), DEFAULT_SETTINGS["similarity_boost"]),
            "style": _num(st.get("style"), DEFAULT_SETTINGS["style"]),
            "use_speaker_boost": bool(st.get("use_speaker_boost", True)),
        },
        "directing_enabled": bool(raw.get("directing_enabled", True)),
    }


def api_settings(model: str, s: dict) -> dict:
    """
    Ползунки → voice_settings для конкретной модели. Eleven v4 знает только
    Stability и Similarity (Style и Speaker Boost у неё нет); v3 принимает
    стабильность ступенями 0 / 0.5 / 1 (Creative / Natural / Robust).
    """
    stab = s.get("stability", DEFAULT_SETTINGS["stability"])
    if model.startswith("eleven_v4"):
        return {"stability": stab, "similarity_boost": s.get("similarity_boost", 0.8)}
    if model == "eleven_v3":
        stab = min((0.0, 0.5, 1.0), key=lambda x: abs(x - stab))
    return {"stability": stab, "similarity_boost": s.get("similarity_boost", 0.8),
            "style": s.get("style", 0.3), "use_speaker_boost": bool(s.get("use_speaker_boost", True))}


# ================================ текст ================================

_CODE_RE = re.compile(r"```.*?```", re.S)
_HORAE_RE = re.compile(r"<horae[^>]*>.*?</horae[^>]*>", re.S | re.I)


def clean_text(text: str, keep_marks: bool = False) -> str:
    """
    Что читать вслух: без кода, разметки Markdown, служебных тегов и ссылок.
    keep_marks — оставить *звёздочки*/_подчёркивания_: по ним режиссёр
    отличает действия персонажа от прямой речи.
    """
    t = _HORAE_RE.sub("", text or "")
    t = _CODE_RE.sub("", t)
    t = re.sub(r"<[^>]{1,200}>", "", t)                      # HTML
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)               # картинки
    t = re.sub(r"\[([^\]]+)\]\((?:https?://|/)[^)]*\)", r"\1", t)   # ссылки → текст
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)      # заголовки
    t = re.sub(r"^\s*[-*+]\s+", "", t, flags=re.M)           # маркеры списков
    if not keep_marks:
        t = re.sub(r"[*_~`]+", "", t)                        # выделение
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def text_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def chunks(text: str, limit: int = CHUNK_CHARS) -> list[str]:
    """Режем по абзацам/предложениям, чтобы каждый кусок влез в запрос."""
    if len(text) <= limit:
        return [text]
    out, cur = [], ""
    for part in re.split(r"(?<=[.!?…\n])\s+", text):
        while len(part) > limit:   # одно гигантское «предложение» — режем по пробелу
            cut = part.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            if cur:
                out.append(cur)
                cur = ""
            out.append(part[:cut].strip())
            part = part[cut:].strip()
        if cur and len(cur) + 1 + len(part) > limit:
            out.append(cur)
            cur = part
        else:
            cur = (cur + " " + part).strip() if cur else part
    if cur:
        out.append(cur)
    return [c for c in out if c.strip()]


# ================================ режиссура ================================

DIRECT_PROMPT = """Ты — режиссёр озвучки. Тебе дают реплику персонажа ролевого чата. Подготовь её для
синтеза речи ElevenLabs ({model}): расставь аудио-теги в квадратных скобках (по-английски) там, где меняется
подача, — эмоции и подача: [sighs] [whispers] [softly] [laughs] [chuckles] [smirks] [sarcastic] [curious]
[excited] [nervous] [sad] [angry] [shouts] [exhales]; паузы — многоточием «…»{extra}.

Правила:
- Слова прямой речи НЕ меняй, не переводи, не добавляй и не выкидывай.
- Повествование и действия от третьего лица (обычно в *звёздочках* или курсивом: «*улыбается*»)
  преврати в подходящий тег подачи ([smiles], [leans closer, softly]) или убери, если озвучивать нечего.
  Если вся реплика — повествование, оставь её как текст рассказчика.
- 1–3 тега на фразу, не перегружай. Без Markdown, без кавычек вокруг ответа, без пояснений.
- Ответь ТОЛЬКО готовым текстом для озвучки.

Персонаж: {name}
Характер: {personality}
Манера речи и голос: {voice_description}"""


def _primary_connection(connection: dict) -> tuple[dict, str]:
    """Подключение и модель режиссуры строго на ОСНОВНОМ аккаунте."""
    from backend import media_vault

    conn = dict(connection or {})
    accounts = [a for a in conn.get("accounts") or [] if isinstance(a, dict)]
    main = next((i for i, a in enumerate(accounts) if not str(a.get("prefix") or "").strip()), None)
    if main is None:
        conn["accounts"], conn["active_account"] = [], 0
    else:
        conn["active_account"] = main
    model = (conn.get("summary_model") or conn.get("default_model") or "").strip()
    prefixes = [str(a.get("prefix") or "").strip() for a in accounts]
    for p in prefixes:
        if p and model.startswith(p):
            model = model[len(p):]
    model = re.sub(r"^acc\d+/", "", model)
    return conn, media_vault.assert_primary(model)


async def direct(raw: str, character, cv: dict, connection: dict, model_tts: str) -> str:
    """
    Расставить аудио-теги быстрой моделью основного аккаунта. Длинную реплику —
    кусками (ответ не обрежется лимитом вывода). Сбой куска — его чистый текст.
    """
    conn, model = _primary_connection(connection)
    soft = clean_text(raw, keep_marks=True)
    if not model:
        return clean_text(raw)
    parts = chunks(soft, 3000)
    done = await asyncio.gather(*(_direct_one(p, character, cv, conn, model, model_tts) for p in parts))
    return "\n\n".join(d for d in done if d)


async def _direct_one(text: str, character, cv: dict, conn: dict, model: str, model_tts: str) -> str:
    from backend import llm_gateway
    from backend.schemas import GenerationParams

    plain_src = re.sub(r"[*_~`]+", "", text).strip()
    extra = ("; звуки окружения тоже можно тегом: [door creaks], [rain]"
             if model_tts.startswith("eleven_v4") else "")
    system = DIRECT_PROMPT.format(
        model=model_tts, extra=extra, name=getattr(character, "name", "") or "персонаж",
        personality=(getattr(character, "personality", "") or "")[:800] or "—",
        voice_description=cv.get("voice_description") or "—")
    try:
        with llm_gateway.finish_reason_probe() as probe:
            out = await asyncio.wait_for(llm_gateway.complete(
                [{"role": "system", "content": system}, {"role": "user", "content": text}],
                GenerationParams(model=model, temperature=0.4, max_tokens=8000), conn, kind="tts_direct"), 90)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — режиссура необязательна
        log.info("Режиссура озвучки не удалась: %s", exc)
        return plain_src
    if llm_gateway.is_length_finish(probe.get("finish_reason")):
        return plain_src   # ответ оборван лимитом — хвост реплики потерялся бы
    out = re.sub(r"[*_~`]+", "", (out or "").strip().strip("«»\"")).strip()
    # Защита от «пересказа»: ответ сильно короче/длиннее исходника — берём исходник.
    plain = re.sub(r"\[[^\]]{1,60}\]", "", out)
    if not out or len(plain) < len(plain_src) * 0.5 or len(plain) > len(plain_src) * 1.6 + 200:
        return plain_src
    return out


# ================================ ElevenLabs ================================

async def synth(key: str, voice_id: str, text: str, model: str, settings: dict) -> bytes:
    """Один или несколько запросов TTS (длинный текст — кусками), mp3 одним файлом."""
    import httpx

    from backend import voice

    parts = chunks(text)
    audio: list[bytes] = []
    async with httpx.AsyncClient(timeout=180) as client:
        for part in parts:
            r = await client.post(f"{voice.API}/text-to-speech/{voice_id}?output_format=mp3_44100_128",
                                  json={"text": part, "model_id": model, "voice_settings": api_settings(model, settings)},
                                  headers={"xi-api-key": key, "accept": "audio/mpeg"})
            if r.status_code >= 300:
                detail = r.text[:300].replace(key, "…")
                raise SpeechError(f"ElevenLabs ({r.status_code}): {detail}")
            audio.append(r.content)
    # mp3 одного формата склеивается кадрами; громкость — ffmpeg loudnorm (тихий ElevenLabs).
    return await voice.louder(b"".join(audio))


def _speech_dir() -> str:
    from backend import media_vault

    d = os.path.join(media_vault.media_dir(), "speech")
    os.makedirs(d, exist_ok=True)
    return d


async def message_character(db, msg, sess):
    """Чей голос у реплики: персонаж чата или (в группе) участник с этим именем."""
    from sqlalchemy import select

    from backend import models

    if sess is not None and sess.is_group:
        rows = (await db.execute(select(models.Character).join(
            models.GroupMember, models.GroupMember.character_id == models.Character.id).where(
            models.GroupMember.session_id == sess.id).order_by(models.GroupMember.id))).scalars().all()
        name = (msg.speaker_name or "").strip().lower()
        return next((c for c in rows if (c.name or "").strip().lower() == name), rows[0] if rows else None)
    return await db.get(models.Character, sess.character_id) if sess and sess.character_id else None


def brief(msg) -> dict | None:
    """Озвучка сообщения для списка сообщений — только если она про текущий текст."""
    t = msg.tts if isinstance(getattr(msg, "tts", None), dict) else None
    if not t or not t.get("media_id"):
        return None
    if (t.get("base_hash") or t.get("text_hash")) != text_hash(clean_text(msg.content or "")):
        return None   # текст реплики сменился (свайп, правка) — эта озвучка не про него
    return {"audio_url": f"/api/media/v/{t['media_id']}", "media_id": t["media_id"],
            "duration_sec": t.get("duration_sec"), "directed_script": t.get("script") or "",
            "voice_name": t.get("voice_name") or "", "model": t.get("model") or ""}


async def speak_message(db, msg, sess, user, connection: dict, *, custom_text: str | None = None,
                        force: bool = False) -> dict:
    """Озвучить сообщение (или отдать готовую озвучку из кэша)."""
    from backend import drafts, media_vault, models, voice

    lock = _locks.setdefault(msg.id, asyncio.Lock())
    try:
        async with lock:   # двойной клик не платит дважды: второй дождётся первого и возьмёт кэш
            return await _speak_locked(db, msg, sess, user, connection, custom_text, force)
    finally:
        if not lock.locked() and not getattr(lock, "_waiters", None):
            _locks.pop(msg.id, None)


async def _speak_locked(db, msg, sess, user, connection, custom_text, force) -> dict:
    from backend import drafts, media_vault, models, voice

    await db.refresh(msg)
    character = await message_character(db, msg, sess)
    cv = char_voice(getattr(character, "voice", None))
    if not cv["voice_id"]:
        raise SpeechError("У персонажа не выбран голос — вкладка «Персонаж» → «🎙 Голос персонажа».")
    raw = custom_text if custom_text is not None else msg.content
    source = clean_text(raw)
    base_hash = text_hash(clean_text(msg.content or ""))
    if not source:
        raise SpeechError("Озвучивать нечего: в сообщении нет текста.")
    if len(source) > MAX_TEXT_CHARS:
        raise SpeechError(f"Слишком длинное сообщение для озвучки (больше {MAX_TEXT_CHARS} символов).")
    h = text_hash(source)
    old = msg.tts if isinstance(msg.tts, dict) else {}
    if (not force and old.get("media_id") and old.get("text_hash") == h
            and (old.get("base_hash") or old.get("text_hash")) == base_hash
            and old.get("voice_id") == cv["voice_id"]):
        item = await db.get(models.MediaItem, old["media_id"])
        if item is not None and item.path and os.path.exists(item.path):
            return {**brief_from(old), "cached": True}

    cfg = await voice.load(db)
    key = voice.active_key(cfg)
    if not key:
        raise SpeechError("Нет ключа ElevenLabs — добавьте его во вкладке «Подключение».")
    model = cfg.get("model") or voice.DEFAULT_MODEL
    if custom_text is not None:
        script = source                                   # свой текст — как есть, без режиссуры
    elif cv["directing_enabled"] and model in voice.TAG_MODELS:
        script = await direct(raw, character, cv, connection, model)
    else:
        script = source
    if model not in voice.TAG_MODELS:
        script = re.sub(r"\[[a-zA-Z][^\]]{0,60}\]\s*", "", script).strip() or source
    audio = await synth(key, cv["voice_id"], script, model, cv["voice_settings"])
    if not audio:
        raise SpeechError("ElevenLabs вернул пустой звук.")

    mid = media_vault.new_id()
    path = os.path.join(_speech_dir(), f"{msg.id}-{mid}.mp3")
    try:
        await asyncio.to_thread(lambda: open(path, "wb").write(audio))
        dur = await media_vault.probe_duration_ms(path)
        name = f"{(getattr(character, 'name', '') or 'Озвучка')[:60]} — сообщение {msg.id}.mp3"
        db.add(models.MediaItem(id=mid, session_id=msg.session_id, owner_id=drafts.owner_of(user), kind="speech",
                                mime="audio/mpeg", name=name, size=len(audio), received=len(audio), path=path,
                                status="stored", duration_ms=dur, gcs_status="local"))
        old_mid = old.get("media_id")
        msg.tts = {"media_id": mid, "voice_id": cv["voice_id"], "voice_name": cv["voice_name"],
                   "text_hash": h, "base_hash": base_hash, "custom": custom_text is not None, "script": script,
                   "model": model, "duration_sec": round((dur or 0) / 1000, 2) or None}
        await db.commit()
    except BaseException:
        # Сообщение удалили посреди озвучки, сбой записи… — файл-сироту не оставляем.
        try:
            os.remove(path)
        except OSError:
            pass
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise
    if old_mid and old_mid != mid:
        await _drop_item(db, old_mid)
    return {**brief_from(msg.tts), "cached": False}


def brief_from(t: dict) -> dict:
    return {"audio_url": f"/api/media/v/{t['media_id']}", "media_id": t["media_id"],
            "duration_sec": t.get("duration_sec"), "directed_script": t.get("script") or "",
            "voice_name": t.get("voice_name") or "", "model": t.get("model") or ""}


async def _drop_item(db, media_id: str) -> None:
    """Прежняя озвучка сообщения (переозвучили) — файл и запись больше не нужны."""
    from backend import models

    item = await db.get(models.MediaItem, media_id)
    if item is None or item.kind != "speech":
        return
    try:
        if item.path and os.path.exists(item.path):
            os.remove(item.path)
    except OSError:
        pass
    await db.delete(item)
    await db.commit()


# ================================ проба голоса ================================

GREETING_PROMPT = """Напиши ОДНУ короткую реплику-приветствие (5–12 слов) от лица персонажа — так, как он
поздоровался бы с собеседником, в его манере. {tags}Ответь только репликой, без кавычек и пояснений.

Персонаж: {name}
Характер: {personality}
Манера речи и голос: {voice_description}"""


async def sample(db, character, cv: dict, connection: dict) -> dict:
    """Тестовая фраза в характере (несколько секунд). Не сохраняется — отдаём data URI."""
    import base64

    from backend import llm_gateway, voice
    from backend.schemas import GenerationParams

    if not cv["voice_id"]:
        raise SpeechError("Сначала выберите голос.")
    cfg = await voice.load(db)
    key = voice.active_key(cfg)
    if not key:
        raise SpeechError("Нет ключа ElevenLabs — добавьте его во вкладке «Подключение».")
    model = cfg.get("model") or voice.DEFAULT_MODEL
    tagged = cv["directing_enabled"] and model in voice.TAG_MODELS
    script = ""
    try:
        conn, llm = _primary_connection(connection)
        if llm:
            script = await asyncio.wait_for(llm_gateway.complete([{"role": "user", "content": GREETING_PROMPT.format(
                tags="Добавь 1 аудио-тег ElevenLabs по-английски в квадратных скобках ([warmly], [chuckles]…). "
                     if tagged else "",
                name=getattr(character, "name", "") or "персонаж",
                personality=(getattr(character, "personality", "") or "")[:600] or "—",
                voice_description=cv.get("voice_description") or "—")}],
                GenerationParams(model=llm, temperature=0.8, max_tokens=200), conn, kind="tts_direct"), 45)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.info("Проба голоса: фраза не сочинилась: %s", exc)
    lines = [ln for ln in clean_text(script or "").splitlines() if ln.strip()]
    script = lines[0][:200] if lines else ""
    if not script:
        script = ("[warmly] " if tagged else "") + "Привет! Вот так звучит мой голос."
    if not tagged:
        script = re.sub(r"\[[a-zA-Z][^\]]{0,60}\]\s*", "", script).strip()
    audio = await synth(key, cv["voice_id"], script, model, cv["voice_settings"])
    return {"audio": "data:audio/mpeg;base64," + base64.b64encode(audio).decode(), "script": script, "model": model}
