"""
Озвучка ElevenLabs для Veo Studio (2.37.0).

Ключи API — во вкладке «Подключение» (не в .env, без перезапуска): можно
держать несколько и переключать активный, когда на одном кончились
символы. Ключ уходит только на api.elevenlabs.io и обратно в браузер не
отдаётся (только «…ab12»).

Голоса: список «кто — voice_id — описание» (персонажи, рассказчик). Модель
студии знает этот список и аудио-теги ElevenLabs v4/v3 ([whispers], [laughs],
[sighs], [excited]…), размечает ими реплики и озвучивает инструментом
tts_speak. Готовая реплика — mp3 в Media Vault чата, в ответе и в монтаже.
"""
from __future__ import annotations

import logging
import os
import re
import uuid

log = logging.getLogger("taleengine.voice")

SETTINGS_KEY = "studio_voice"
API = "https://api.elevenlabs.io/v1"
# Eleven v4 (сентябрь 2026) — новая архитектура: точнее следует тегам, держит
# голос персонажа, звуковые эффекты прямо в тексте; turbo — то же с ~100 мс.
MODELS = ("eleven_v4", "eleven_v4_turbo", "eleven_v3", "eleven_flash_v2_5", "eleven_multilingual_v2")
TAG_MODELS = {"eleven_v4", "eleven_v4_turbo", "eleven_v3"}   # понимают аудио-теги
DEFAULT_MODEL = "eleven_v4"
_MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,60}$")


def valid_model(m) -> bool:
    """Модель из списка или своя (ID новой модели ElevenLabs, 2.41.0)."""
    return isinstance(m, str) and bool(_MODEL_RE.fullmatch(m.strip()))


def family(model: str) -> str:
    """v4 (eleven_v4*), v3 или v2 (multilingual_v2, flash/turbo v2.5 и прочие)."""
    m = (model or "").strip()
    if m.startswith("eleven_v4"):
        return "v4"
    if m.startswith("eleven_v3"):
        return "v3"
    return "v2"


def tags_ok(model: str) -> bool:
    """Понимает ли модель аудио-теги в квадратных скобках (v4 и v3)."""
    return family(model) in ("v4", "v3")


def char_limit(model: str) -> int:
    """Символов на один запрос: v4 — 10 000 (одним вызовом), v3 — до 5 000, v2 — до 10 000."""
    f = family(model)
    if f == "v4":
        return 10000
    if f == "v3":
        return 4800
    return 9500
DEFAULT = {"keys": [], "active": 0, "voices": [], "model": DEFAULT_MODEL}

TAGS_HELP_V4 = (
    "Аудио-теги Eleven v4 — в квадратных скобках прямо в тексте перед фразой, по-английски (текст — на языке "
    "реплики). Подача и эмоции: [whispers] [shouts] [laughs] [sighs] [exhales] [sarcastic] [curious] [excited] "
    "[crying] [nervous laugh] [mischievously] [warm] [uncertain]; можно свободной режиссурой: "
    "[said angrily in a French accent], [low, gravelly voice], [building]. Звуковые эффекты тоже тегами: "
    "[door slams] [light rain] [phone buzzing] [applause] [gunshot]. Паузы — [pause], [long pause], многоточие. "
    "Тег голоса пиши так, чтобы его не приняли за звук (\"[low, gravelly voice]\", а не \"[gravel]\"). "
    "SSML не работает. Не перегружай: 1–3 тега на фразу.")

TAGS_HELP = (
    "Аудио-теги ElevenLabs v3 ставь в квадратных скобках прямо в тексте перед фразой: эмоции и подача — "
    "[whispers] [laughs] [chuckles] [sighs] [exhales] [sarcastic] [curious] [excited] [crying] [angry] "
    "[shouts] [nervous] [tired] [mischievously]; звуки — [clears throat] [gasps] [snorts]; темп — "
    "многоточие «…» и тире для пауз, [pause]. Теги — по-английски, текст — на языке реплики. Не перегружай: "
    "1–3 тега на фразу.")


async def load(db) -> dict:
    from backend.models import AppSetting

    row = await db.get(AppSetting, SETTINGS_KEY)
    raw = row.value if row and isinstance(row.value, dict) else {}
    out = {**DEFAULT, **{k: raw[k] for k in DEFAULT if k in raw}}
    out["keys"] = [k for k in out["keys"] if isinstance(k, dict) and k.get("key")]
    out["voices"] = [v for v in out["voices"] if isinstance(v, dict) and v.get("voice_id")]
    if not valid_model(out["model"]):
        out["model"] = DEFAULT_MODEL
    return out


def public(cfg: dict) -> dict:
    """Для браузера: ключи — только имя и последние 4 символа."""
    return {"keys": [{"name": k.get("name") or f"Ключ {i + 1}", "hint": "…" + str(k["key"])[-4:]}
                     for i, k in enumerate(cfg["keys"])],
            "active": cfg["active"], "voices": cfg["voices"], "model": cfg["model"], "models": list(MODELS)}


async def save(db, data: dict) -> dict:
    """Ключ пустой — оставить прежний на этом месте (браузер старых ключей не знает)."""
    from backend.models import AppSetting

    old = await load(db)
    try:
        want_active = int(data.get("active") or 0)
    except (TypeError, ValueError):
        want_active = 0
    keys, active = [], 0
    for i, k in enumerate(data.get("keys") or []):
        if not isinstance(k, dict):
            continue
        key = str(k.get("key") or "").strip()
        # index — место ключа на сервере, каким его отдали браузеру (не позиция строки сейчас)
        if not key and isinstance(k.get("index"), int) and 0 <= k["index"] < len(old["keys"]):
            key = old["keys"][k["index"]]["key"]
        if key:
            if i == want_active:   # активный — по строке браузера, до выпадения пустых строк
                active = len(keys)
            keys.append({"name": str(k.get("name") or f"Ключ {len(keys) + 1}")[:60], "key": key[:200]})
    voices = []
    for v in data.get("voices") or []:
        if isinstance(v, dict) and str(v.get("voice_id") or "").strip():
            voices.append({"name": str(v.get("name") or "")[:80], "voice_id": str(v["voice_id"]).strip()[:80],
                           "description": str(v.get("description") or "")[:400]})
    cfg = {"keys": keys, "active": active if 0 <= active < len(keys) else 0, "voices": voices[:50],
           "model": data.get("model").strip() if valid_model(data.get("model")) else DEFAULT_MODEL}
    row = await db.get(AppSetting, SETTINGS_KEY)
    if row is None:
        db.add(AppSetting(key=SETTINGS_KEY, value=cfg))
    else:
        row.value = cfg
    await db.commit()
    return cfg


def active_key(cfg: dict) -> str:
    keys = cfg.get("keys") or []
    if not keys:
        return ""
    i = cfg.get("active") or 0
    return keys[i if 0 <= i < len(keys) else 0]["key"]


async def list_remote(cfg: dict) -> list[dict]:
    import httpx

    key = active_key(cfg)
    if not key:
        raise ValueError("Нет ключа ElevenLabs — добавьте во вкладке «Подключение»")
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(API + "/voices", headers={"xi-api-key": key})
    if r.status_code >= 300:
        raise ValueError(f"ElevenLabs ({r.status_code}): {r.text[:200]}")
    return [{"voice_id": v.get("voice_id"), "name": v.get("name"),
             "description": ", ".join(f"{k}: {val}" for k, val in (v.get("labels") or {}).items())[:200],
             "preview_url": v.get("preview_url") or ""}
            for v in r.json().get("voices") or []]


# Мастеринг голоса (2.41.0): ElevenLabs отдаёт тихий и «скачущий» звук — всё,
# что он озвучил, проходит цепочку ffmpeg: срез гула ниже 75 Гц, мягкая
# компрессия пиков, выравнивание громкости по фразам (dynaudnorm) и итоговая
# громкость EBU R128 −16 LUFS, пики не выше −1.5 dBTP. Нет ffmpeg — исходник.
MASTER_CHAIN = ("highpass=f=75,"
                "acompressor=threshold=-20dB:ratio=3.5:attack=12:release=200:makeup=3,"
                "dynaudnorm=f=150:g=13:p=0.92,"
                "loudnorm=I=-16:TP=-1.5:LRA=7")


async def master(mp3: bytes) -> bytes:
    import asyncio
    import shutil

    ff = shutil.which("ffmpeg")
    if not ff or not mp3:
        return mp3
    proc = await asyncio.create_subprocess_exec(
        ff, "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
        "-af", MASTER_CHAIN, "-ar", "44100",
        "-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp3", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        # 128 кбит/с — 16 КБ на секунду звука: часовой озвучке двух минут мало.
        out, err = await asyncio.wait_for(proc.communicate(mp3), max(120, len(mp3) / 16000 / 5))
    except asyncio.TimeoutError:
        proc.kill()
        log.info("Громкость озвучки: ffmpeg не уложился — отдаю исходный звук")
        return mp3   # оплаченная озвучка не теряется
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        raise
    if proc.returncode != 0 or not out:
        log.info("Мастеринг озвучки не удался: %s", (err or b"").decode(errors="replace")[-300:])
        return mp3
    return out


louder = master   # прежнее имя (2.40.0)


def tool_spec(voices: list[dict], model: str = DEFAULT_MODEL) -> dict:
    roster = "; ".join(f"«{v.get('name') or v['voice_id']}» — {v.get('description') or 'без описания'}"
                       for v in voices[:30]) or "голоса не настроены — передай voice_id"
    return {"type": "function", "function": {
        "name": "tts_speak",
        "description": ("Озвучить реплику голосом ElevenLabs (лучшая выразительность). Голоса: " + roster + ". "
                        + (TAGS_HELP_V4 if family(model) == "v4" else TAGS_HELP if tags_ok(model) else
                           f"Модель {model} аудио-тегов не понимает — эмоцию передавай словами и пунктуацией.")
                        + " Результат — mp3 в Vault для монтажа (media_id) и в ответе."),
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "Текст реплики с аудио-тегами."},
            "voice": {"type": "string", "description": "Имя голоса из списка или voice_id."},
            "name": {"type": "string", "description": "Имя файла (например, «Джеми — реплика 3»)."},
            "stability": {"type": "number", "description": "0 — живее и разнообразнее, 1 — ровнее (по умолчанию 0.5)."}},
            "required": ["text", "voice"]}}}


async def speak(tc, args: dict, cfg: dict) -> dict:
    """Реплика → mp3 в Vault чата (через studio.save_output)."""
    from backend import media_vault, studio

    key = active_key(cfg)
    if not key:
        raise media_vault.VaultError("Нет ключа ElevenLabs — пользователь добавит его во вкладке «Подключение».")
    want = str(args.get("voice") or "").strip()
    voice = next((v for v in cfg["voices"] if v.get("name") and v["name"].lower() == want.lower()), None)
    voice_id = voice["voice_id"] if voice else want
    if not re.fullmatch(r"[A-Za-z0-9]{8,64}", voice_id or ""):
        raise media_vault.VaultError(f"Нет голоса «{want}» — выбери из списка или передай voice_id")
    text = str(args.get("text") or "").strip()
    if not text:
        raise media_vault.VaultError("Пустой текст")
    from backend import speech

    model = cfg.get("model") or DEFAULT_MODEL
    if not tags_ok(model):   # теги старые модели прочитали бы вслух
        text = re.sub(r"\[[a-zA-Z][^\]\n]{0,60}\]\s*", "", text).strip() or text
    cv = speech.char_voice({"voice_id": voice_id, "language_code": "auto"})   # язык реплики — любой
    if args.get("stability") is not None:
        cv["voice_settings"]["stability"] = speech._num(args["stability"], cv["voice_settings"]["stability"])
    try:   # тот же запрос, что у озвучки реплик: поля под модель, мастеринг ffmpeg
        audio = await speech.synth(key, voice_id, speech.normalize_for_tts(text, cv["language_code"]), model, cv)
    except speech.SpeechError as exc:
        raise media_vault.VaultError(str(exc))
    tmp = os.path.join(media_vault.media_dir(), "tmp", f"tts-{uuid.uuid4().hex[:10]}.mp3")
    with open(tmp, "wb") as fh:
        fh.write(audio)
    body = {"model_id": model}
    name = studio._safe(args.get("name") or (voice.get("name") if voice else "Озвучка"), ".mp3")
    out = await studio.save_output(tc, tmp, name, "audio", "audio/mpeg")
    return {"result": {"ok": True, "voice": voice.get("name") if voice else voice_id, "model": body["model_id"],
                       **{k: v for k, v in out.items() if k != "uri"}},
            "segment": out["uri"], "mime": "audio/mpeg", "label": f"Озвучка «{name}» #{out['media_id']}"}
