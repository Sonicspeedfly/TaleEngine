"""
Голос персонажа (2.39.0): озвучка реплик чата через ElevenLabs.

Разделение настроек:
  * ключи и аккаунты ElevenLabs — вкладка «Подключение» (backend/voice.py);
  * голос персонажа (voice_id, описание манеры, ползунки, режиссура) — карточка
    персонажа (Character.voice), вкладка «Персонаж».

Озвучка сообщения (POST /api/voice/speak-message):
  1. кэш: у сообщения уже есть озвучка того же текста тем же голосом — отдаём
     её сразу, без запроса в ElevenLabs и без LLM;
  2. режиссура (если включена): быстрая модель на аккаунте «Режиссуры озвучки» расставляет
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
import json
import logging
import os
import re

log = logging.getLogger("taleengine.speech")

# Умолчания (2.41.0) — как у ElevenLabs: Stability 0.5, Similarity 0.75; Style
# и Speaker Boost — только у моделей v2/v2.5; Clone Strength — только у v4.
DEFAULT_SETTINGS = {"stability": 0.50, "similarity_boost": 0.75, "style": 0.0, "use_speaker_boost": True,
                    "clone_strength": 0.0}
CHUNK_CHARS = 4000          # старое разбиение (для режиссуры); ElevenLabs — voice.char_limit()
MAX_TEXT_CHARS = 20000      # больше — не озвучиваем (дорого и долго)
NORMALIZATION = ("auto", "on", "off")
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
    lang = str(raw.get("language_code") or "ru").strip().lower()
    norm = str(raw.get("apply_text_normalization") or "auto").strip().lower()
    return {
        "voice_id": vid if re.fullmatch(r"[A-Za-z0-9]{8,64}", vid) else "",
        "voice_name": str(raw.get("voice_name") or "").strip()[:80],
        # Своя актёрская задача персонажа (по-русски) — импорт голоса её не трогает;
        # метки голоса из библиотеки ElevenLabs — отдельно, только для справки.
        "voice_description": str(raw.get("voice_description") or "").strip()[:1500],
        "library_labels": str(raw.get("library_labels") or "").strip()[:300],
        "voice_settings": {
            "stability": _num(st.get("stability"), DEFAULT_SETTINGS["stability"]),
            "similarity_boost": _num(st.get("similarity_boost"), DEFAULT_SETTINGS["similarity_boost"]),
            "style": _num(st.get("style"), DEFAULT_SETTINGS["style"]),
            "use_speaker_boost": bool(st.get("use_speaker_boost", True)),
            "clone_strength": _num(st.get("clone_strength"), DEFAULT_SETTINGS["clone_strength"]),
        },
        "language_code": lang if re.fullmatch(r"auto|[a-z]{2,3}", lang) else "ru",
        "apply_text_normalization": norm if norm in NORMALIZATION else "auto",
        "directing_enabled": bool(raw.get("directing_enabled", True)),
        # Озвучивать описания действий в *звёздочках*: да — весь текст действий
        # остаётся (снимаются только звёздочки), нет — действия не читаются.
        "voice_actions": bool(raw.get("voice_actions", True)),
    }


def api_settings(model: str, s: dict) -> dict:
    """
    Ползунки → voice_settings ровно под модель (лишнее поле — 400 у ElevenLabs):
      * v4 / v4 Turbo — stability, similarity_boost и clone_strength (только
        если > 0: он для профессиональных клонов, обучённых под v4);
      * v3 — stability ступенями 0 / 0.5 / 1 (Creative / Natural / Robust) и
        similarity_boost;
      * v2 / v2.5 — плюс style и use_speaker_boost.
    """
    from backend.voice import family

    f = family(model)
    stab = s.get("stability", DEFAULT_SETTINGS["stability"])
    sim = s.get("similarity_boost", DEFAULT_SETTINGS["similarity_boost"])
    if f == "v4":
        out = {"stability": stab, "similarity_boost": sim}
        if (s.get("clone_strength") or 0) > 0:
            out["clone_strength"] = s["clone_strength"]
        return out
    if f == "v3":
        return {"stability": min((0.0, 0.5, 1.0), key=lambda x: abs(x - stab)), "similarity_boost": sim}
    return {"stability": stab, "similarity_boost": sim, "style": s.get("style", 0.0),
            "use_speaker_boost": bool(s.get("use_speaker_boost", True))}


def request_body(model: str, cv: dict, text: str) -> dict:
    """Тело запроса TTS под модель: language_code (не у multilingual_v2) и нормализация текста."""
    body = {"text": text, "model_id": model, "voice_settings": api_settings(model, cv.get("voice_settings") or {})}
    lang = cv.get("language_code") or "auto"
    if lang != "auto" and _LANG_MODELS.match(model or ""):
        body["language_code"] = lang
    norm = cv.get("apply_text_normalization") or "auto"
    if norm == "off" or (norm == "on" and not _FAST_V25.match(model or "")):
        body["apply_text_normalization"] = norm   # «on» у Flash/Turbo v2.5 — только по Enterprise
    return body


# language_code принимают v4, v3 и Flash/Turbo v2.5 (multilingual_v2 и старые — нет).
_LANG_MODELS = re.compile(r"^eleven_(v4|v3|flash_v2_5|turbo_v2_5)")
_FAST_V25 = re.compile(r"^eleven_(flash|turbo)_v2_5")
# Склейка соседним текстом (previous_text/next_text): v3 её не поддерживает.
def _stitching(model: str) -> bool:
    from backend.voice import family

    return family(model) != "v3"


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


_ACTION_RE = re.compile(r"(?<![*\w])\*(?!\s)([^*\n]{1,600}?)(?<!\s)\*(?![*\w])")


def _is_action(m, text: str) -> bool:
    """
    Действие — фраза в *звёздочках* (2+ слова) или отдельный кусок в начале
    строки / после конца предложения. Одно *выделенное* слово внутри речи
    («Я *правда* не знаю») — ударение, а не действие.
    """
    if " " in m.group(1).strip():
        return True
    before = text[:m.start()].rstrip(" \t")
    return not before or before[-1] in "\n.!?…»\"-—:"


def apply_actions(raw: str, voice_actions: bool) -> str:
    """
    Описания действий в *звёздочках*: озвучивать — оставить текст целиком (снять
    только звёздочки), нет — убрать их из озвучки (из реплики они не пропадают).
    """
    if voice_actions:
        return raw
    text = raw or ""
    out = _ACTION_RE.sub(lambda m: "" if _is_action(m, text) else m.group(0), text)
    return re.sub(r"[ \t]{2,}", " ", out).strip() or raw


_UNITS = {"ч": "час", "час": "час", "с": "секунду", "сек": "секунду", "мин": "минуту", "мес": "месяц",
          "год": "год", "г": "год", "день": "день", "сут": "сутки", "нед": "неделю", "шт": "штуку", "кг": "килограмм",
          "м": "метр", "км": "километр", "л": "литр", "чел": "человека"}


def _plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def _dollars(m) -> str:
    n = m.group("n") or ""
    dec = re.search(r"[.,](\d{1,2})$", n)
    intpart = n[:dec.start()] if dec else n
    intpart = re.sub(r"[\s,\u00a0]", "", intpart)              # тысячи: «1,500», «1 500»
    raw = intpart + ("." + dec.group(1) if dec else "")
    mult = (m.group("mult") or "").lower().rstrip(".")
    try:
        val = float(raw)
    except ValueError:
        return m.group(0)
    whole = int(val)
    num = (intpart + "," + dec.group(1)) if dec else str(whole)   # по-русски — десятичная запятая
    if mult:
        forms = {"тыс": ("тысяча", "тысячи", "тысяч"), "k": ("тысяча", "тысячи", "тысяч"),
                 "млн": ("миллион", "миллиона", "миллионов"), "m": ("миллион", "миллиона", "миллионов"),
                 "млрд": ("миллиард", "миллиарда", "миллиардов")}.get(mult)
        word = _plural(whole, *forms) if forms and "." not in raw else (forms[1] if forms else mult)
        return f"{num} {word} долларов"
    return f"{num} {_plural(whole, 'доллар', 'доллара', 'долларов') if '.' not in raw else 'доллара'}"


def normalize_for_tts(text: str, lang: str = "ru") -> str:
    """
    Сырой синтаксис → то, что голос прочитает по-человечески (2.41.0):
    ссылки — доменом, длинные идентификаторы — коротко, «$» — словами,
    дроби и «км/ч» — предлогами (для русского).
    """
    t = text or ""
    t = re.sub(r"https?://(?:www\.)?([^/\s]+)\S*", lambda m: m.group(1), t)          # ссылка → домен
    t = re.sub(r"\b(?=[A-Za-z0-9_-]{20,}\b)(?=[A-Za-z_-]*\d)(?=\d*[A-Za-z])[A-Za-z0-9_-]{20,}\b",
               lambda m: "идентификатор " + m.group(0)[-4:], t)                         # хеши и id
    russian = lang in ("ru", "auto") and bool(re.search(r"[а-яё]", t, re.I))
    if not russian:
        return t
    # Число: группы тысяч по три цифры («1,500», «1 500 000»), десятичная часть —
    # запятая или точка и 1–2 цифры («1,5»), иначе просто цифры.
    num = r"(?P<n>\d{1,3}(?:[,\u00a0 ]\d{3})+(?:[.,]\d{1,2})?(?!\d)|\d+(?:[.,]\d{1,2})?(?!\d))"
    t = re.sub(r"\$\s?" + num + r"(?:\s?(?P<mult>тыс\.?|млн|млрд|[kKmM]\b))?", _dollars, t)
    t = re.sub(num + r"(?:\s?(?P<mult>тыс\.?|млн|млрд))?\s?\$", _dollars, t)
    t = re.sub(r"(?<![\d/])(\d{4})\s*/\s*(\d{4})(?![\d/])", r"\1–\2", t)               # 2024/2025 → годы
    # 3/5 → 3 из 5; даты и цепочки (12/05/2024) не трогаем — их прочтёт нормализация ElevenLabs.
    t = re.sub(r"(?<![\d/])(\d{1,3})\s*/\s*(\d{1,3})(?![\d/])", r"\1 из \2", t)
    t = re.sub(r"\b([а-яё]{1,4})/([а-яё]{1,4})\b",
               lambda m: f"{m.group(1)} в {_UNITS[m.group(2).lower()]}" if m.group(2).lower() in _UNITS
               else f"{m.group(1)} или {m.group(2)}", t, flags=re.I)                   # км/ч, он/она
    t = re.sub(r"(?<=[а-яё])\s*/\s*(?=[а-яё])", " или ", t, flags=re.I)                # слово/слово
    return t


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
синтеза речи ElevenLabs ({model}): добавь естественные подсказки подачи в квадратных скобках (по-английски)
там, где меняется интонация{cues}; паузы — многоточием «…»{extra}.

Правила:
- ВЕСЬ текст остаётся: ни одного предложения не удаляй, не пересказывай и не сокращай — ни реплики, ни
  описания действий и повествования (они читаются как текст рассказчика). Слова не меняй, не переводи и
  не добавляй — только вставляй подсказки в скобках.
- Не больше 1–2 мягких подсказок на абзац. Без SSML и без разметки, без кавычек вокруг ответа, без пояснений.
- Никаких резких перепадов громкости: [shouting] и [whisper] — только если в тексте и правда крик или
  шёпот; обычно хватает [warmly], [softly], [playful chuckle], [soft, quiet tone], [thoughtful].
- Ответь ТОЛЬКО готовым текстом для озвучки.

Персонаж: {name}
Характер: {personality}
Манера речи и голос: {voice_description}"""


def director_route(connection: dict) -> tuple[dict, str]:
    """Модель режиссуры: быстрая модель на аккаунте «Режиссуры озвучки» («Распределение задач по аккаунтам»)."""
    from backend import llm_gateway

    return llm_gateway.route_role(connection, "voice_director_model", fast_default=True)


async def direct(raw: str, character, cv: dict, connection: dict, model_tts: str) -> str:
    """
    Расставить аудио-теги быстрой моделью основного аккаунта. Длинную реплику —
    кусками (ответ не обрежется лимитом вывода). Сбой куска — его чистый текст.
    """
    conn, model = director_route(connection)
    soft = clean_text(apply_actions(raw, cv.get("voice_actions", True)), keep_marks=True)
    if not model:
        return clean_text(apply_actions(raw, cv.get("voice_actions", True)))
    parts = chunks(soft, 3000)
    done = await asyncio.gather(*(_direct_one(p, character, cv, conn, model, model_tts) for p in parts))
    return "\n\n".join(d for d in done if d)


async def _direct_one(text: str, character, cv: dict, conn: dict, model: str, model_tts: str) -> str:
    from backend import llm_gateway
    from backend.schemas import GenerationParams

    from backend.voice import family

    plain_src = re.sub(r"[*_~`]+", "", text).strip()
    v4 = family(model_tts) == "v4"
    cues = (" (Eleven v4 понимает свободные подсказки: [warmly], [playful chuckle], [soft, quiet tone], "
            "[tired sigh])" if v4 else " ([sighs], [softly], [laughs], [curious], [sarcastic])")
    extra = "; редкий звук окружения тоже можно подсказкой: [door creaks]" if v4 else ""
    system = DIRECT_PROMPT.format(
        model=model_tts, cues=cues, extra=extra, name=getattr(character, "name", "") or "персонаж",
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
    # Защита от «пересказа» и выброшенных действий: без подсказок текст должен
    # остаться почти тем же (±10 %) — иначе берём исходник целиком.
    plain = re.sub(r"\s+", " ", re.sub(r"\[[^\]]{1,60}\]", "", out)).strip()
    src = re.sub(r"\s+", " ", re.sub(r"\[[^\]]{1,60}\]", "", plain_src)).strip()
    if not out or len(plain) < len(src) * 0.9 or len(plain) > len(src) * 1.15 + 40:
        return plain_src
    return out


# ================================ ElevenLabs ================================

def paragraph_chunks(text: str, limit: int) -> list[str]:
    """
    Текст в лимит модели — одним куском; длиннее — строго по абзацам (абзац
    длиннее лимита — по предложениям), чтобы стыки приходились на паузы.
    """
    if len(text) <= limit:
        return [text]
    out, cur = [], ""
    for para in [p for p in re.split(r"\n\s*\n", text) if p.strip()]:
        pieces = [para] if len(para) <= limit else chunks(para, limit)
        for piece in pieces:
            if cur and len(cur) + 2 + len(piece) > limit:
                out.append(cur)
                cur = piece
            else:
                cur = (cur + "\n\n" + piece) if cur else piece
    if cur:
        out.append(cur)
    return out


async def synth(key: str, voice_id: str, text: str, model: str, cv: dict) -> bytes:
    """
    Озвучка: до лимита модели (v4 — 10 000 символов) — одним запросом; длиннее —
    по абзацам с previous_text/next_text (ровный тон и громкость на стыках).
    Итог — один mp3 через мастеринг ffmpeg (voice.master).
    """
    import httpx

    from backend import voice

    if "voice_settings" not in (cv or {}):          # совместимость: передали голые ползунки
        cv = {**char_voice({}), "voice_settings": {**char_voice({})["voice_settings"], **(cv or {})}}
    parts = paragraph_chunks(text, voice.char_limit(model))
    audio: list[bytes] = []
    async with httpx.AsyncClient(timeout=300) as client:
        for i, part in enumerate(parts):
            body = request_body(model, cv, part)
            if len(parts) > 1 and _stitching(model):
                if i > 0:
                    body["previous_text"] = parts[i - 1][-1000:]
                if i + 1 < len(parts):
                    body["next_text"] = parts[i + 1][:1000]
            url = f"{voice.API}/text-to-speech/{voice_id}?output_format=mp3_44100_128"
            hdrs = {"xi-api-key": key, "accept": "audio/mpeg"}
            r = await client.post(url, json=body, headers=hdrs)
            if r.status_code == 400 and ("previous_text" in body or "next_text" in body) \
                    and re.search(r"previous_text|next_text|stitch", r.text or "", re.I):
                # Модель не умеет склейку — тот же кусок без соседнего текста.
                body.pop("previous_text", None)
                body.pop("next_text", None)
                r = await client.post(url, json=body, headers=hdrs)
            if r.status_code >= 300:
                detail = r.text[:300].replace(key, "…")
                raise SpeechError(f"ElevenLabs ({r.status_code}): {detail}")
            audio.append(r.content)
    # mp3 одного формата склеивается кадрами; мастеринг выравнивает громкость целиком.
    return await voice.master(b"".join(audio))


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
    cfg_now = await voice.load(db)
    # Отпечаток настроек: сменили модель, ползунки, язык, «действия» — озвучка новая.
    sig = text_hash(json.dumps({"m": cfg_now.get("model"), "s": cv["voice_settings"], "a": cv["voice_actions"],
                                "l": cv["language_code"], "n": cv["apply_text_normalization"],
                                "d": cv["directing_enabled"]}, sort_keys=True))
    if (not force and old.get("media_id") and old.get("text_hash") == h
            and (old.get("base_hash") or old.get("text_hash")) == base_hash
            and old.get("voice_id") == cv["voice_id"] and old.get("sig", sig) == sig):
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
    elif cv["directing_enabled"] and voice.tags_ok(model):
        script = await direct(raw, character, cv, connection, model)
    else:
        script = clean_text(apply_actions(raw, cv["voice_actions"])) or source
    if not voice.tags_ok(model):
        script = re.sub(r"\[[a-zA-Z][^\]]{0,60}\]\s*", "", script).strip() or source
    script = normalize_for_tts(script, cv["language_code"])
    audio = await synth(key, cv["voice_id"], script, model, cv)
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
        msg.tts = {"media_id": mid, "voice_id": cv["voice_id"], "voice_name": cv["voice_name"], "sig": sig,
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
    tagged = cv["directing_enabled"] and voice.tags_ok(model)
    script = ""
    try:
        conn, llm = director_route(connection)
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
    audio = await synth(key, cv["voice_id"], normalize_for_tts(script, cv["language_code"]), model, cv)
    return {"audio": "data:audio/mpeg;base64," + base64.b64encode(audio).decode(), "script": script, "model": model}
