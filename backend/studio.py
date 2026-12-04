"""
Veo Studio (2.36.0): режиссёрский режим чата — модель снимает и монтирует.

Включается кнопкой «🎬 Studio» у поля ввода. Тогда к инструментам модели
(картинки, пересмотр отрезка) добавляются:

  * media_list_vault() — всё, что есть в Media Vault этого чата: записи OBS,
    диктофон, озвучка, сгенерированные кадры, ролики Veo, смонтированное;
  * veo_generate_video(shot_name, prompt, …) — ролик Veo 3.1 (текст → видео
    или картинка → видео) через прокси (/v1/videos), с бюджетом секунд на
    ответ; готовый ролик — в Vault, в ответ (плеер) и модели на просмотр;
  * studio_generate_music(prompt, …) — музыка Lyria (Vertex, 30 с);
  * media_analyze_audio_timeline(media_id) — карта речи и пауз (ffmpeg
    silencedetect) с точностью до миллисекунд — для синхронизации монтажа;
  * ffmpeg_assemble_timeline(…) — монтаж: точные отрезки [in, out] роликов и
    записей подряд (без случайных повторов), дорожки звука со сдвигом и
    громкостью, приглушение музыки под голос (ducking), общий фильтр «crt».
    Мастер 1080p — в чат (скачать), копия 480p — модели на проверку.

Всё — только ОСНОВНЫМ аккаунтом: модели без префикса аккаунта, хранилище —
бакет Media Vault из «Подключения».
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import uuid

from backend import media_vault
from backend.media_vault import VaultError

log = logging.getLogger("taleengine.studio")

DEFAULT_VEO = "veo-3.1-fast-generate-001"
VEO_POLL_S = 8
VEO_MAX_WAIT_S = 15 * 60
DEFAULT_VEO_BUDGET_S = 24
MAX_MUSIC_PER_TURN = 3
_BILLED = "Задание, скорее всего, уже оплачено — НЕ повторяй его сама, скажи пользователю и спроси."
LYRIA_MODEL = "lyria-002"

_TOOLS = [
    {"type": "function", "function": {
        "name": "media_list_vault",
        "description": "Список файлов Media Vault этого чата (видео, аудио, ролики Veo, музыка, монтаж): id, тип, "
                       "имя, длительность, размер. Вызывай перед монтажом, чтобы знать id.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "veo_generate_video",
        "description": "Снять ролик моделью Veo 3.1 (основной аккаунт). Промпт — подробный кинематографичный: "
                       "кадр, движение камеры, свет, звук. Можно оживить картинку: source_image_id — id картинки "
                       "(m123.0 / u0 / g1). Дорого: сначала согласуй с пользователем число и длину роликов.",
        "parameters": {"type": "object", "properties": {
            "shot_name": {"type": "string", "description": "Короткое имя плана (для файла и монтажа)."},
            "prompt": {"type": "string"},
            "source_image_id": {"type": "string", "description": "Картинка-первый кадр (необязательно)."},
            "duration_sec": {"type": "integer", "enum": [4, 6, 8]},
            "aspect_ratio": {"type": "string", "enum": ["16:9", "9:16"]},
            "model": {"type": "string", "enum": ["veo-3.1-fast-generate-001", "veo-3.1-generate-001",
                                                 "veo-3.1-lite-generate-001"]}},
            "required": ["shot_name", "prompt"]}}},
    {"type": "function", "function": {
        "name": "studio_generate_music",
        "description": "Музыка моделью Lyria (около 30 с, инструментал) по описанию жанра, настроения, темпа, "
                       "инструментов. Результат — аудио в Vault для монтажа.",
        "parameters": {"type": "object", "properties": {
            "prompt": {"type": "string"}, "negative_prompt": {"type": "string"},
            "name": {"type": "string"}}, "required": ["prompt"]}}},
    {"type": "function", "function": {
        "name": "media_analyze_audio_timeline",
        "description": "Карта речи и тишины аудио/видео из Vault (мс): где говорят, где паузы. Для точной "
                       "синхронизации монтажа с репликами.",
        "parameters": {"type": "object", "properties": {
            "media_id": {"type": "string"},
            "silence_db": {"type": "number", "description": "Порог тишины, дБ (по умолчанию -32)."},
            "min_silence_sec": {"type": "number", "description": "Минимальная пауза, с (по умолчанию 0.35)."}},
            "required": ["media_id"]}}},
    {"type": "function", "function": {
        "name": "ffmpeg_assemble_timeline",
        "description": (
            "Смонтировать ролик из файлов Vault. video_tracks — отрезки по порядку: {media_id, in_sec, out_sec} "
            "(кадр подгоняется под 1920x1080). audio_tracks — дорожки звука поверх: {media_id, in_sec, out_sec, "
            "at_sec — с какой секунды ролика, volume (1.0), role: voice|music|sfx}. Звук самих видео-отрезков "
            "НЕ берётся — нужен звук ролика, добавь его отдельной дорожкой. Музыка приглушается под голос "
            "автоматически. global_filter: none | crt. Результат: мастер 1080p в чат, копия 480p тебе на проверку."),
        "parameters": {"type": "object", "properties": {
            "output_name": {"type": "string"},
            "video_tracks": {"type": "array", "items": {"type": "object", "properties": {
                "media_id": {"type": "string"}, "in_sec": {"type": "number"}, "out_sec": {"type": "number"}},
                "required": ["media_id", "in_sec", "out_sec"]}},
            "audio_tracks": {"type": "array", "items": {"type": "object", "properties": {
                "media_id": {"type": "string"}, "in_sec": {"type": "number"}, "out_sec": {"type": "number"},
                "at_sec": {"type": "number"}, "volume": {"type": "number"},
                "role": {"type": "string", "enum": ["voice", "music", "sfx"]}},
                "required": ["media_id", "in_sec", "out_sec"]}},
            "target_duration_sec": {"type": "number"},
            "global_filter": {"type": "string", "enum": ["none", "crt"]}},
            "required": ["output_name", "video_tracks"]}}},
]


def specs(tc=None) -> list[dict]:
    out = list(_TOOLS)
    cfg = getattr(tc, "voice", None)
    if cfg and cfg.get("keys"):
        from backend import voice

        out.append(voice.tool_spec(cfg.get("voices") or [], cfg.get("model") or voice.DEFAULT_MODEL))
    return out


def names() -> set[str]:
    return {t["function"]["name"] for t in _TOOLS} | {"tts_speak"}


# ================================ общее ================================

def _ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise VaultError("На сервере нет ffmpeg. Установите: apt-get install -y ffmpeg")
    return path


async def _run(args: list[str], timeout: float = 1800) -> str:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException as exc:  # таймаут, Stop, потолок хода — ffmpeg не должен жить дальше
        if proc.returncode is None:
            proc.kill()
            try:
                await asyncio.shield(proc.wait())
            except BaseException:  # noqa: BLE001
                pass
        if isinstance(exc, asyncio.TimeoutError):
            raise VaultError("ffmpeg работал слишком долго") from None
        raise
    if proc.returncode != 0:
        raise VaultError("ffmpeg: " + err.decode(errors="replace")[-400:])
    return err.decode(errors="replace")


def _safe(name: str, ext: str) -> str:
    base = re.sub(r"[^\w\- .()]+", "_", (name or "файл").strip())[:80] or "файл"
    return base if base.lower().endswith(ext) else base + ext


async def _items(tc) -> dict:
    from sqlalchemy import select

    from backend import models
    from backend.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(models.MediaItem).where(
            models.MediaItem.session_id == tc.session_id, models.MediaItem.status == "stored"))).scalars().all()
    return {r.id: r for r in rows}


async def _item(tc, media_id: str):
    item = (await _items(tc)).get(str(media_id or "").strip().lstrip("#"))
    if item is None:
        raise VaultError(f"В Vault этого чата нет файла #{media_id}")
    return item


async def save_output(tc, path: str, name: str, kind: str, mime: str, *, show: bool = True,
                      upload: bool = True) -> dict:
    """Готовый файл студии → MediaItem этого чата (+ копия в Google), в ответ и модели."""
    from backend import models
    from backend.database import AsyncSessionLocal

    mid = media_vault.new_id()
    final = media_vault.final_path(mid, name)
    await asyncio.to_thread(os.replace, path, final)
    size = os.path.getsize(final)
    dur = await media_vault.probe_duration_ms(final)
    # Сначала строка в БД: файл уже оплачен (Veo, Lyria, ElevenLabs) — сбой
    # выгрузки в Google не должен оставить его сиротой на диске.
    async with AsyncSessionLocal() as db:
        db.add(models.MediaItem(id=mid, session_id=tc.session_id, owner_id=0, kind=kind, mime=mime, name=name,
                                size=size, received=size, path=final, status="stored", duration_ms=dur))
        await db.commit()
    tc.vault_ids.add(mid)
    if show:
        tc.media.append(mid)
    uri, warn = "", ""
    if upload:
        try:
            uri = await media_vault.put_file(final, f"te-vault/{mid}{os.path.splitext(final)[1]}", mime, name)
        except asyncio.CancelledError:
            # Stop/потолок хода посреди выгрузки: докачаем фоном (переживает отмену хода).
            media_vault.start_gcs_upload(mid)
            raise
        except Exception as exc:  # noqa: BLE001
            log.info("Студия: выгрузка %s не удалась: %s", mid, exc)
            warn = (f"Файл сохранён у пользователя, но в хранилище Google не выгрузился ({str(exc)[:200]}) — "
                    "посмотреть его сама ты сейчас не можешь. Не создавай заново.")
        async with AsyncSessionLocal() as db:
            row = await db.get(models.MediaItem, mid)
            if row is not None:
                row.gcs_status, row.gcs_uri = ("ready", uri) if uri else ("failed", "")
                row.gcs_error = "" if uri else warn[:500]
                await db.commit()
    out = {"media_id": mid, "name": name, "duration": media_vault.fmt_duration(dur),
           "size_mb": round(size / 1048576, 1), "uri": uri, "mime": mime}
    if warn:
        out["warning"] = warn
    return out


# ================================ инструменты ================================

async def run(tc, name: str, args: dict) -> dict:
    try:
        if name == "media_list_vault":
            return await _list(tc)
        if name == "veo_generate_video":
            return await _veo(tc, args)
        if name == "studio_generate_music":
            return await _music(tc, args)
        if name == "media_analyze_audio_timeline":
            return await _timeline(tc, args)
        if name == "ffmpeg_assemble_timeline":
            return await _assemble(tc, args)
        if name == "tts_speak":
            from backend import voice

            cfg = getattr(tc, "voice", None)
            if not cfg or not cfg.get("keys"):
                raise VaultError("Озвучка ElevenLabs не настроена — ключ добавляется во вкладке «Подключение».")
            return await voice.speak(tc, args, cfg)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — модель узнает причину и скажет человеку
        log.info("Студия %s: %s", name, exc)
        return {"result": {"ok": False, "error": str(exc)[:500]}}
    return {"result": {"ok": False, "error": f"Нет такого инструмента: {name}"}}


async def _list(tc) -> dict:
    rows = sorted((await _items(tc)).values(), key=lambda r: r.created_at or 0)
    return {"result": {"ok": True, "items": [
        {"media_id": r.id, "type": r.kind, "name": r.name, "duration": media_vault.fmt_duration(r.duration_ms),
         "duration_sec": round((r.duration_ms or 0) / 1000, 3), "size_mb": round((r.size or 0) / 1048576, 1)}
        for r in rows][:200]}}


def split_prefix(model: str, connection: dict | None) -> tuple[str, str]:
    """«префикс аккаунта» + «имя модели» по списку аккаунтов подключения."""
    name = (model or "").strip()
    prefixes = [str(a.get("prefix") or "").strip() for a in (connection or {}).get("accounts") or []
                if isinstance(a, dict)]
    hit = next((p for p in sorted(prefixes, key=len, reverse=True) if p and name.startswith(p)), "")
    return hit, name[len(hit):]


def _veo_model(tc, requested) -> str:
    """
    Модель Veo (2.41.0): из «Маршрутизации задач» (аккаунт — префиксом). Модель
    чата может попросить другой вариант Veo (fast/full/lite) — на том же аккаунте.
    """
    from backend import llm_gateway

    prefix, base = split_prefix(llm_gateway.role_value(tc.connection, "veo_model") or DEFAULT_VEO, tc.connection)
    req = str(requested or "").strip()
    if req.startswith("veo-") and "/" not in req:
        base = req
    return prefix + (base or DEFAULT_VEO)


def _proxy(tc) -> tuple[str, dict]:
    conn = tc.connection or {}
    base = (conn.get("base_url") or "").rstrip("/")
    if not (conn.get("use_proxy", True) and base):
        raise VaultError("Veo работает только через LiteLLM-прокси (вкладка «Подключение»)")
    if not base.endswith("/v1"):
        base += "/v1"
    from backend.llm_gateway import DUMMY_PROXY_KEY

    return base, {"Authorization": f"Bearer {conn.get('api_key') or DUMMY_PROXY_KEY}"}


async def _veo(tc, args: dict) -> dict:
    import base64

    import httpx

    dur = int(args.get("duration_sec") or 8)
    dur = dur if dur in (4, 6, 8) else 8
    budget = tc.veo_budget if tc.veo_budget is not None else DEFAULT_VEO_BUDGET_S
    if tc.veo_seconds + dur > budget:
        raise VaultError(f"Бюджет Veo на этот ответ — {budget} с, уже снято {tc.veo_seconds} с. Спроси "
                         "пользователя, продолжать ли (следующим сообщением), или сократи план.")
    model = _veo_model(tc, args.get("model"))
    size = "720x1280" if args.get("aspect_ratio") == "9:16" else "1280x720"
    base, headers = _proxy(tc)
    data = {"model": model, "prompt": str(args.get("prompt") or "")[:4000], "seconds": str(dur), "size": size}
    files = None
    if args.get("source_image_id"):
        uri = (await tc._refs([args["source_image_id"]]))[0]
        mime = uri.split(";", 1)[0][5:] if uri.startswith("data:") else "image/png"
        files = {"input_reference": ("frame." + mime.split("/")[-1], base64.b64decode(uri.split(",", 1)[1]), mime)}
    tc.veo_seconds += dur   # бюджет — сразу: повтор после сбоя тоже стоит денег
    async with httpx.AsyncClient(timeout=httpx.Timeout(120, read=600)) as client:
        r = await client.post(base + "/videos", data=data, files=files, headers=headers)
        if r.status_code >= 300:
            raise VaultError(f"Veo не принял задание ({r.status_code}): {r.text[:300]}")
        try:
            job = r.json()
            vid = job.get("id")
            if not vid:
                raise ValueError("нет id задания")
        except Exception as exc:  # noqa: BLE001
            raise VaultError(f"Veo: непонятный ответ на задание ({exc}). {_BILLED}") from None
        waited, bad = 0, 0
        while job.get("status") not in ("completed", "succeeded", "failed", "error"):
            if waited > VEO_MAX_WAIT_S:
                raise VaultError(f"Veo не закончил ролик за 15 минут (задание {vid}). {_BILLED}")
            await asyncio.sleep(VEO_POLL_S)
            waited += VEO_POLL_S
            try:   # сбой одного опроса (502 прокси, обрыв) — не повод бросать оплаченное задание
                resp = await client.get(f"{base}/videos/{vid}", headers=headers)
                nxt = resp.json() if resp.status_code < 500 else None
            except (httpx.HTTPError, ValueError):
                nxt = None
            if not isinstance(nxt, dict):
                bad += 1
                if bad > 10:
                    raise VaultError(f"Veo: прокси не отвечает о задании {vid}. {_BILLED}")
                continue
            bad, job = 0, nxt
        if job.get("status") in ("failed", "error"):
            raise VaultError("Veo: " + json.dumps(job.get("error") or job, ensure_ascii=False)[:300])
        content = None
        for _ in range(3):
            try:
                content = await client.get(f"{base}/videos/{vid}/content", headers=headers)
                if content.status_code < 300 and content.content:
                    break
            except httpx.HTTPError:
                content = None
            await asyncio.sleep(VEO_POLL_S)
        if content is None or content.status_code >= 300 or not content.content:
            raise VaultError(f"Veo: ролик готов, но не скачался (задание {vid}). {_BILLED}")
    tmp = os.path.join(media_vault.media_dir(), "tmp", f"veo-{uuid.uuid4().hex[:10]}.mp4")
    await asyncio.to_thread(lambda: open(tmp, "wb").write(content.content))
    out = await save_output(tc, tmp, _safe(args.get("shot_name") or "Veo", ".mp4"), "video", "video/mp4")
    return {"result": {"ok": True, "shot_name": args.get("shot_name"), "model": model, "seconds": dur,
                       "veo_seconds_used": tc.veo_seconds, **{k: v for k, v in out.items() if k != "uri"}},
            "segment": out["uri"], "mime": "video/mp4", "label": f"Ролик Veo «{out['name']}» #{out['media_id']}"}


async def _music(tc, args: dict) -> dict:
    import base64

    import httpx

    from backend import gcp_billing

    tc.music_count = getattr(tc, "music_count", 0) + 1
    if tc.music_count > MAX_MUSIC_PER_TURN:
        raise VaultError(f"Лимит: не больше {MAX_MUSIC_PER_TURN} треков Lyria за ответ.")
    from backend import llm_gateway

    # Модель и аккаунт — из «Маршрутизации задач»: «префикс/lyria-002» → вход
    # Google этого аккаунта (~/.gcloud-<имя>), без префикса — вход сервера.
    prefix, lyria = split_prefix(llm_gateway.role_value(tc.connection, "music_model") or LYRIA_MODEL, tc.connection)
    adc = gcp_billing.account_adc(prefix) if prefix else ""
    if adc and not os.path.exists(adc):
        raise VaultError(f"Для аккаунта «{prefix}» нет входа Google ({adc}) — выполните на сервере "
                         f"CLOUDSDK_CONFIG={os.path.dirname(adc)} gcloud auth application-default login")
    token, info = await gcp_billing.access_token(adc)
    project = info.get("quota_project") or ""
    if not project:
        raise VaultError("Не знаю проект Google этого аккаунта (quota project входа Google)")
    url = (f"https://us-central1-aiplatform.googleapis.com/v1/projects/{project}/locations/us-central1/"
           f"publishers/google/models/{lyria or LYRIA_MODEL}:predict")
    body = {"instances": [{"prompt": str(args.get("prompt") or "")[:2000],
                           **({"negative_prompt": str(args["negative_prompt"])[:500]} if args.get("negative_prompt") else {})}],
            "parameters": {"sample_count": 1}}
    async with httpx.AsyncClient(timeout=300) as client:
        r = await client.post(url, json=body, headers={"Authorization": f"Bearer {token}",
                                                       "x-goog-user-project": project})
    if r.status_code >= 300:
        raise VaultError(f"Lyria ({r.status_code}): {r.text[:300]}")
    preds = r.json().get("predictions") or []
    b64 = (preds[0] or {}).get("bytesBase64Encoded") or (preds[0] or {}).get("audioContent") if preds else None
    if not b64:
        raise VaultError("Lyria не вернула аудио")
    tmp = os.path.join(media_vault.media_dir(), "tmp", f"lyria-{uuid.uuid4().hex[:10]}.wav")
    await asyncio.to_thread(lambda: open(tmp, "wb").write(base64.b64decode(b64)))
    out = await save_output(tc, tmp, _safe(args.get("name") or "Музыка", ".wav"), "audio", "audio/wav")
    return {"result": {"ok": True, **{k: v for k, v in out.items() if k != "uri"}},
            "segment": out["uri"], "mime": "audio/wav", "label": f"Музыка Lyria «{out['name']}» #{out['media_id']}"}


async def _timeline(tc, args: dict) -> dict:
    item = await _item(tc, args.get("media_id"))
    db = float(args.get("silence_db") or -32)
    d = float(args.get("min_silence_sec") or 0.35)
    err = await _run([_ffmpeg(), "-hide_banner", "-nostats", "-i", item.path, "-vn", "-af",
                      f"silencedetect=noise={db}dB:d={d}", "-f", "null", "-"], timeout=1200)
    total = (item.duration_ms or 0) / 1000 or _parse_duration(err)
    sil, start = [], None
    for line in err.splitlines():
        m = re.search(r"silence_start: (-?[\d.]+)", line)
        if m:
            start = max(0.0, float(m.group(1)))
        m = re.search(r"silence_end: ([\d.]+)", line)
        if m and start is not None:
            sil.append((start, float(m.group(1))))
            start = None
    if start is not None:
        sil.append((start, total))
    speech, cur = [], 0.0
    for a, b in sil:
        if a - cur > 0.05:
            speech.append([round(cur * 1000), round(a * 1000)])
        cur = b
    if total - cur > 0.05:
        speech.append([round(cur * 1000), round(total * 1000)])
    return {"result": {"ok": True, "media_id": item.id, "duration_ms": round(total * 1000),
                       "speech_ms": speech[:400], "silence_ms": [[round(a * 1000), round(b * 1000)] for a, b in sil][:400],
                       "note": "интервалы [начало, конец] в миллисекундах"}}


def _parse_duration(text: str) -> float:
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", text or "")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.0


def build_assembly(video: list, audio: list, master: str, target: float | None, crt: bool,
                   height: int = 1080) -> list[str]:
    """
    Аргументы ffmpeg для монтажа. video: [(path, in, out)], audio: [(path, in, out, at, volume, role)].
    Каждый отрезок — отдельный вход с -ss/-to (точно, без повторов); видео
    приводится к 16:9 нужной высоты и склеивается concat'ом; звук — сдвиг
    adelay, громкость, музыка приглушается под голос (sidechaincompress).
    """
    w = height * 16 // 9
    args = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y"]
    for path, a, b in video:
        args += ["-ss", f"{a:.3f}", "-to", f"{b:.3f}", "-i", path]
    for path, a, b, *_ in audio:
        args += ["-ss", f"{a:.3f}", "-to", f"{b:.3f}", "-i", path]
    f = []
    for i in range(len(video)):
        f.append(f"[{i}:v]scale={w}:{height}:force_original_aspect_ratio=decrease,pad={w}:{height}:(ow-iw)/2:(oh-ih)/2,"
                 f"setsar=1,fps=25,format=yuv420p,setpts=PTS-STARTPTS[v{i}]")
    vcat = "".join(f"[v{i}]" for i in range(len(video)))
    vout = "vcat"
    f.append(f"{vcat}concat=n={len(video)}:v=1:a=0[{vout}]")
    if crt:
        f.append(f"[{vout}]noise=alls=10:allf=t,vignette=PI/5,eq=saturation=1.12:contrast=1.05[vf]")
        vout = "vf"
    amap = None
    if audio:
        voices, others = [], []
        for j, (_, a, b, at, vol, role) in enumerate(audio):
            idx = len(video) + j
            lab = f"a{j}"
            ms = int(max(0.0, at) * 1000)
            f.append(f"[{idx}:a]asetpts=PTS-STARTPTS,aresample=48000,adelay={ms}:all=1,volume={vol:.3f}[{lab}]")
            (voices if role == "voice" else others).append((lab, role))
        music = [lab for lab, role in others if role == "music"]
        sfx = [lab for lab, role in others if role != "music"]
        if voices and music:
            vmix = "".join(f"[{v}]" for v, _ in voices)
            # Управляющий сигнал тянется тишиной (apad): иначе музыка обрывается с последней репликой.
            f.append(f"{vmix}amix=inputs={len(voices)}:normalize=0:duration=longest,asplit=2[vk][vside0]")
            f.append("[vside0]apad[vside]")
            mmix = "".join(f"[{m}]" for m in music)
            f.append(f"{mmix}amix=inputs={len(music)}:normalize=0:duration=longest[mus]")
            f.append("[mus][vside]sidechaincompress=threshold=0.03:ratio=8:attack=20:release=400[duck]")
            parts = ["[vk]", "[duck]"] + [f"[{s}]" for s in sfx]
        else:
            parts = [f"[{lab}]" for lab, _ in voices + others]
        # Звук короче картинки — добиваем тишиной; длиннее — обрежет -t ниже.
        f.append(f"{''.join(parts)}amix=inputs={len(parts)}:normalize=0:duration=longest,apad[aout]")
        amap = "aout"
    args += ["-filter_complex", ";".join(f), "-map", f"[{vout}]"]
    if amap:
        args += ["-map", f"[{amap}]", "-c:a", "aac", "-b:a", "192k"]
    args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20" if height >= 1080 else "30"]
    # Длина ролика — по картинке (или меньше, если попросили): звук не тянет мастер дальше последнего кадра.
    total = sum(b - a for _, a, b in video)
    try:
        want = float(target) if target else total
    except (TypeError, ValueError):
        want = total
    # -shortest: если длина файла неизвестна (out_sec больше реальной), apad не тянет тишину часами.
    args += ["-t", f"{max(0.1, min(want, total)):.3f}", "-shortest"]
    return args + ["-movflags", "+faststart", master]


async def _assemble(tc, args: dict) -> dict:
    items = await _items(tc)
    vt = args.get("video_tracks") or []
    at = args.get("audio_tracks") or []
    if not vt:
        raise VaultError("Нужен хотя бы один видео-отрезок")
    if len(vt) + len(at) > 60:
        raise VaultError("Слишком много отрезков (больше 60) — смонтируй частями")

    def seg(t):
        item = items.get(str(t.get("media_id") or "").lstrip("#"))
        if item is None:
            raise VaultError(f"В Vault этого чата нет файла #{t.get('media_id')}")
        a, b = float(t.get("in_sec") or 0), float(t.get("out_sec") or 0)
        dur = (item.duration_ms or 0) / 1000
        if dur:
            b = min(b, dur)
        if b <= a:
            raise VaultError(f"Отрезок #{item.id}: out_sec должен быть больше in_sec")
        return item, a, b

    video = []
    for t in vt:
        item, a, b = seg(t)
        if item.kind != "video":
            raise VaultError(f"#{item.id} — не видео")
        video.append((item.path, a, b))
    audio = []
    for t in at:
        item, a, b = seg(t)
        audio.append((item.path, a, b, float(t.get("at_sec") or 0), float(t.get("volume") or 1.0),
                      t.get("role") if t.get("role") in ("voice", "music", "sfx") else "sfx"))
    tmpdir = os.path.join(media_vault.media_dir(), "tmp")
    master = os.path.join(tmpdir, f"cut-{uuid.uuid4().hex[:10]}.mp4")
    qc = os.path.join(tmpdir, f"qc-{uuid.uuid4().hex[:10]}.mp4")
    target = args.get("target_duration_sec")
    crt = args.get("global_filter") == "crt"
    name = _safe(args.get("output_name") or "Монтаж", ".mp4")
    try:
        await _run(build_assembly(video, audio, master, target, crt, 1080))
        await _run([_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", "-i", master, "-vf", "scale=-2:480",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "32", "-c:a", "aac", "-b:a", "64k", qc])
        # Мастер — в Vault и в Google сразу: в следующих ходах модель его видит, а не только тег.
        out = await save_output(tc, master, name, "video", "video/mp4")
        qc_uri = ""
        try:
            qc_uri = await media_vault.put_file(qc, f"te-vault/seg/qc-{out['media_id']}.mp4", "video/mp4", name)
            asyncio.get_running_loop().create_task(media_vault.delete_later(qc_uri))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — монтаж у пользователя есть, проверить не выйдет
            out["warning"] = f"Копия для проверки не выгрузилась ({str(exc)[:200]}) — монтаж сохранён у пользователя."
    finally:
        for p in (master, qc):   # мастер к этому времени уже в Vault (или сборка упала) — хвостов в tmp нет
            try:
                os.remove(p)
            except OSError:
                pass
    return {"result": {"ok": True, **{k: v for k, v in out.items() if k != "uri"}, "segments": len(video),
                       "audio_tracks": len(audio)},
            "segment": qc_uri, "mime": "video/mp4",
            "label": f"Монтаж «{name}» #{out['media_id']} (копия 480p для проверки; мастер 1080p — у пользователя)"}
