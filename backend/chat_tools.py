"""
Инструменты модели в чате (2.34.0): картинка прямо по ходу разговора.

Раньше «Арт» был отдельной кнопкой: модель его не видела, контекст чата
доходил только до промпта, картинка ложилась отдельным сообщением, и
обсудить или поправить её в разговоре было нельзя.

Теперь у модели чата есть инструмент chat_generate_or_edit_image. Модель
сама решает, когда нарисовать, пишет подробный промпт из контекста, может
взять референсы — фото из чата, прошлую картинку (для правки «убери шипы»,
«тот же персонаж»). Картинка:
  * генерируется моделью картинок на аккаунте задачи «Генерация картинок»
    («Подключение» → «Распределение задач по аккаунтам»);
  * сразу возвращается модели — она видит результат и комментирует его в
    том же ответе;
  * сохраняется вложением ответа ассистента (галерея, скачивание), и в
    следующих ходах модель знает её id для правок.

Ссылки на картинки (reference_media_ids):
  * «m<сообщение>.<номер>» — картинка-вложение сообщения чата (id видны
    модели в подписях файлов истории);
  * «u<номер>» — картинка из текущей реплики пользователя;
  * «g<номер>» — картинка, сгенерированная в этом же ответе.
"""
from __future__ import annotations

import base64
import contextvars
import io
import json
import logging
import re
from dataclasses import dataclass, field

log = logging.getLogger("taleengine.chat_tools")

MAX_ROUNDS = 3              # сколько раз за ответ модель может вызвать инструменты
MAX_IMAGES_PER_TURN = 4     # платная генерация: не больше картинок за один ответ
ASPECTS = ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9")
SIZES = ("1K", "2K", "4K")
DEFAULT_IMAGE_MODEL = "gemini-3-pro-image"
_ID_RE = re.compile(r"^(?:m(\d+)\.(\d+)|u(\d+)|g(\d+))$")

IMAGE_TOOL = {
    "type": "function",
    "function": {
        "name": "chat_generate_or_edit_image",
        "description": (
            "Нарисовать картинку или поправить существующую прямо в разговоре. Вызывай, когда "
            "пользователь просит изображение, арт, кадр, иллюстрацию, правку картинки — или когда "
            "сцена явно просит показать. Промпт пиши сам, подробно, по контексту разговора "
            "(внешность, одежда, место, свет, ракурс, стиль). Для правки или единства персонажа "
            "передай reference_media_ids: id картинок из подписей файлов («m123.0», «u0» — фото "
            "из текущего сообщения, «g1» — картинка, нарисованная в этом ответе). Результат "
            "увидишь сразу — опиши его пользователю коротко и по делу, предложи правку при "
            "необходимости. Не вызывай без нужды: генерация платная."),
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Подробный визуальный промпт (можно по-английски)."},
                "reference_media_ids": {"type": "array", "items": {"type": "string"},
                                        "description": "id картинок-референсов для правки или единства персонажа."},
                "aspect_ratio": {"type": "string", "enum": list(ASPECTS), "description": "Соотношение сторон."},
                "image_size": {"type": "string", "enum": list(SIZES), "description": "Размер: 1K, 2K или 4K."},
                "model": {"type": "string", "description": "Модель картинок (по умолчанию — из настроек)."},
            },
            "required": ["prompt"],
        },
    },
}

INSPECT_TOOL = {
    "type": "function",
    "function": {
        "name": "media_inspect_segment",
        "description": (
            "Пересмотреть или переслушать ФРАГМЕНТ большого видео/аудио из Media Vault этого чата "
            "(в истории оно отмечено тегом «Media Vault #id»). Вызывай, когда нужно точно разобрать, "
            "что было в конкретном месте записи: реплика, кадр, звук. Сервер вырежет отрезок и покажет "
            "его тебе целиком. Отрезок — не длиннее 15 минут; для общего содержания разбирай частями."),
        "parameters": {
            "type": "object",
            "properties": {
                "media_id": {"type": "string", "description": "id из тега Media Vault (16 символов)."},
                "start_offset": {"type": "string", "description": "Начало: «14:20», «1:02:03» или секунды."},
                "end_offset": {"type": "string", "description": "Конец: «18:00» или секунды."},
                "fps": {"type": "number", "description": "Кадров в секунду для видео (по умолчанию 2)."},
                "detail": {"type": "string", "enum": ["low", "high"],
                           "description": "low — 480p (быстро, дёшево), high — 720p (мелкие детали, текст)."},
            },
            "required": ["media_id", "start_offset", "end_offset"],
        },
    },
}

_CTX: contextvars.ContextVar["ToolContext | None"] = contextvars.ContextVar("te_chat_tools", default=None)


def current() -> "ToolContext | None":
    return _CTX.get()


def bind(tc: "ToolContext | None"):
    """Привязать контекст инструментов к ходу: задача хода копирует его при создании."""
    return _CTX.set(tc)


def unbind(token) -> None:
    _CTX.reset(token)


@dataclass
class ToolContext:
    session_id: int
    connection: dict
    current_images: list = field(default_factory=list)   # data URI картинок текущей реплики
    vault_ids: set = field(default_factory=set)          # файлы Media Vault этого чата
    image_tool: bool = True
    studio: bool = False                                 # Veo Studio (2.36.0)
    media: list = field(default_factory=list)            # файлы Vault, созданные в ответе (ролики, монтаж)
    veo_seconds: int = 0                                 # снято Veo в этом ответе
    veo_budget: int | None = None
    voice: dict | None = None                            # ElevenLabs (2.37.0): ключи и голоса, только на сервере
    canvas: bool = False                                 # Canvas Studio (2.40.0): инструменты документов
    canvas_id: int | None = None                         # открытый документ
    canvas_touched: list = field(default_factory=list)   # документы, изменённые в этом ответе
    canvas_visuals: int = 0                              # иллюстраций нарисовано за ответ
    owner_id: int = 0
    chat_model: str = ""                                 # модель хода — для ролей «@chat»
    calls: list = field(default_factory=list)            # вызовы последнего раунда
    images: list = field(default_factory=list)           # нарисованное в этом ответе
    cache: dict = field(default_factory=dict)            # повтор хода не платит дважды
    ran: bool = False                                    # в этой попытке уже работал инструмент

    def new_attempt(self) -> None:
        """Ход начинается заново (запасная модель, повтор): картинки прошлой попытки
        в ответ не идут, но готовую с теми же аргументами возьмём из cache бесплатно."""
        self.images, self.calls, self.ran, self.media = [], [], False, []

    def specs(self) -> list[dict]:
        out = [IMAGE_TOOL] if self.image_tool else []
        if self.vault_ids:
            out.append(INSPECT_TOOL)
        if self.studio:
            from backend import studio

            out += studio.specs(self)
        if self.canvas:
            from backend import canvas_tools

            out += canvas_tools.SPECS
        return out

    @property
    def max_rounds(self) -> int:
        """Документ и студия — многошаговая работа (открыть, написать, проиллюстрировать)."""
        return 8 if (self.canvas or self.studio) else MAX_ROUNDS

    async def run(self, calls: list[dict], text: str = "") -> list[dict]:
        """Выполнить вызовы: сообщения assistant(tool_calls) + tool + user с картинками."""
        self.ran = True
        tool_calls = []
        for c in calls:
            tc = {"id": c["id"], "type": "function",
                  "function": {"name": c["name"], "arguments": c.get("arguments") or "{}"}}
            if c.get("provider_specific_fields"):
                tc["provider_specific_fields"] = c["provider_specific_fields"]
            tool_calls.append(tc)
        # Текст, уже сказанный в этом раунде, — в сообщении ассистента: иначе
        # модель не знает, что уже это сказала, и повторяется.
        out: list[dict] = [{"role": "assistant", "content": text or "", "tool_calls": tool_calls}]
        shown: list = []
        for c in calls:
            res = await self._exec(c)
            out.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(res["result"], ensure_ascii=False)})
            if res.get("segment"):
                r = res["result"]
                label = res.get("label") or (f"Фрагмент Media Vault #{r['media_id']} «{r.get('name')}» "
                                             f"{r['start']}–{r['end']}")
                shown += [{"type": "text", "text": f"[{label} — ниже целиком. Посмотри/послушай именно его.]"},
                    {"type": "image_url", "image_url": {"url": res["segment"], "format": res["mime"]}}]
            if res.get("image"):
                r = res["result"]
                shown += [{"type": "text", "text": (
                    f"[Результат chat_generate_or_edit_image: картинка #{r['image_id']} ({r.get('aspect_ratio')}, "
                    f"{r.get('size') or '?'}), она уже показана пользователю в твоём ответе. Посмотри на неё и "
                    "коротко скажи, что получилось; если не совпало с замыслом — предложи правку.]")},
                    {"type": "image_url", "image_url": {"url": res["image"], "format": res.get("mime") or "image/png"}}]
        if shown:
            out.append({"role": "user", "content": shown})
        return out

    async def _exec(self, call: dict) -> dict:
        name = call.get("name")
        key = f"{name}|{call.get('arguments')}"
        if key in self.cache:
            res = self.cache[key]
            entry = res.get("entry")
            if entry is not None and not any(e is entry for e in self.images):
                self.images.append(entry)
            mid = (res.get("result") or {}).get("media_id")
            if mid and name != "media_inspect_segment" and not str(name).startswith("canvas_") and mid not in self.media:
                self.media.append(mid)   # ролик из кэша после повтора хода — тоже в ответ
            return res
        try:
            args = json.loads(call.get("arguments") or "{}")
            if not isinstance(args, dict):
                raise ValueError("аргументы — не объект")
        except Exception as exc:  # noqa: BLE001
            return {"result": {"ok": False, "error": f"Не разобрал аргументы: {exc}"}}
        from backend import canvas_tools

        if name in canvas_tools.names():
            if not self.canvas:
                return {"result": {"ok": False, "error": "Инструменты документов сейчас выключены."}}
            res = await canvas_tools.run(self, name, args)
            if name == "canvas_insert_visual" and res["result"].get("ok"):
                self.cache[key] = res   # платная картинка: повтор хода не рисует её второй раз
            return res
        if name == "media_inspect_segment":
            res = await self._inspect(args)
            self.cache[key] = res
            return res
        from backend import studio

        if name in studio.names():
            if not self.studio:
                return {"result": {"ok": False, "error": "Режим Veo Studio выключен — попроси пользователя включить «🎬 Studio»."}}
            res = await studio.run(self, name, args)
            if res["result"].get("ok") and res["result"].get("media_id") and name != "media_list_vault":
                self.cache[key] = res
            return res
        if name != "chat_generate_or_edit_image" or not self.image_tool:
            return {"result": {"ok": False, "error": f"Нет такого инструмента: {name}"}}
        if len(self.images) >= MAX_IMAGES_PER_TURN:
            return {"result": {"ok": False, "error": f"Лимит: не больше {MAX_IMAGES_PER_TURN} картинок за ответ."}}
        res = await self._image(args)
        self.cache[key] = res
        return res

    async def _image(self, args: dict) -> dict:
        from backend import llm_gateway

        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return {"result": {"ok": False, "error": "Пустой prompt"}}
        aspect = args.get("aspect_ratio") if args.get("aspect_ratio") in ASPECTS else "1:1"
        size = args.get("image_size") if args.get("image_size") in SIZES else "1K"
        try:
            model = pick_model(args.get("model"), self.connection)
            refs = await self._refs(args.get("reference_media_ids") or [])
            data = await llm_gateway.generate_image_tool(prompt, refs, aspect, size, model, self.connection)
            if data.startswith("http"):
                data = await _download(data)
        except Exception as exc:  # noqa: BLE001 — модель узнает причину и скажет человеку
            log.info("Картинка в чате не вышла: %s", exc)
            return {"result": {"ok": False, "error": str(exc)[:400]}}
        mime = data.split(";", 1)[0][5:] if data.startswith("data:") else "image/png"
        w, h = image_dims(data)
        gid = f"g{len(self.images) + 1}"
        entry = {"data": data, "mime": mime, "name": f"Картинка {len(self.images) + 1}.png",
                 "prompt": prompt, "aspect_ratio": aspect, "model": model, "w": w, "h": h}
        self.images.append(entry)
        return {"result": {"ok": True, "image_id": gid, "model": model, "aspect_ratio": aspect,
                           "size": f"{w}x{h}" if w else "", "references": len(refs)},
                "image": data, "mime": mime, "entry": entry}

    async def _inspect(self, args: dict) -> dict:
        import os

        from backend import media_vault, models
        from backend.database import AsyncSessionLocal

        mid = str(args.get("media_id") or "").strip().lstrip("#")
        try:
            if mid not in self.vault_ids:
                raise media_vault.VaultError(f"В этом чате нет файла Media Vault #{mid}")
            async with AsyncSessionLocal() as db:
                item = await db.get(models.MediaItem, mid)
            if item is None or item.session_id != self.session_id or item.status != "stored":
                raise media_vault.VaultError(f"Файл #{mid} недоступен")
            start = media_vault.parse_offset(args.get("start_offset"))
            end = media_vault.parse_offset(args.get("end_offset"))
            dur = (item.duration_ms or 0) / 1000
            if dur:
                end = min(end, dur)
            if end <= start:
                raise media_vault.VaultError("Конец фрагмента должен быть позже начала")
            if end - start > media_vault.MAX_SEGMENT_S:
                raise media_vault.VaultError("Фрагмент длиннее 15 минут — разбери частями")
            path, mime = await media_vault.cut_segment(item.path, item.kind, start, end,
                                                       str(args.get("detail") or "low"), args.get("fps") or 2)
            # Фрагмент — во временный файл Vault с копией в хранилище аккаунта
            # модели чата (2.42.0): ссылка vault:// станет gs:// этого аккаунта.
            try:
                staged = await media_vault.stage(
                    path, "segment", mime, f"{mid}-{int(start)}-{int(end)}{os.path.splitext(path)[1]}",
                    self.session_id, media_vault.model_account(self.chat_model, self.connection))
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass
            uri = staged["uri"]
        except Exception as exc:  # noqa: BLE001 — модель узнает причину
            return {"result": {"ok": False, "error": str(exc)[:400]}}
        fmt = media_vault.fmt_duration
        return {"result": {"ok": True, "media_id": mid, "name": item.name, "start": fmt(int(start * 1000)),
                           "end": fmt(int(end * 1000))}, "segment": uri, "mime": mime}

    async def _refs(self, ids) -> list[str]:
        from backend import models
        from backend.attachments import attachment_data
        from backend.database import AsyncSessionLocal

        out: list[str] = []
        for rid in [str(i).strip().lstrip("#") for i in ids][:4]:
            m = _ID_RE.match(rid)
            if not m:
                raise ValueError(f"Непонятный id картинки «{rid}» (нужно m123.0, u0 или g1)")
            if m.group(4):
                n = int(m.group(4)) - 1
                if not 0 <= n < len(self.images):
                    raise ValueError(f"В этом ответе нет картинки {rid}")
                out.append(self.images[n]["data"])
            elif m.group(3):
                n = int(m.group(3))
                if not 0 <= n < len(self.current_images):
                    raise ValueError(f"В текущем сообщении нет картинки {rid}")
                out.append(self.current_images[n])
            else:
                mid, idx = int(m.group(1)), int(m.group(2))
                async with AsyncSessionLocal() as db:
                    msg = await db.get(models.Message, mid)
                    if msg is None or msg.session_id != self.session_id:
                        raise ValueError(f"Картинки {rid} в этом чате нет")
                    atts = msg.attachments or []
                    if not (0 <= idx < len(atts)) or (atts[idx] or {}).get("type") != "image":
                        raise ValueError(f"{rid} — не картинка")
                    data = await attachment_data(db, atts[idx], owner=mid)
                if not data:
                    raise ValueError(f"Данные картинки {rid} не найдены")
                if not data.startswith("data:"):
                    data = f"data:{atts[idx].get('mime') or 'image/png'};base64,{data}"
                out.append(data)
        return out


def pick_model(requested, connection: dict | None) -> str:
    """
    Модель картинок (2.42.0): названная моделью чата (если это модель картинок)
    или модель артов подключения (иначе по умолчанию) — на аккаунте задачи
    «Генерация картинок» из «Распределения задач по аккаунтам».
    """
    from backend import llm_gateway

    conf = llm_gateway.task_model(connection, "image", str((connection or {}).get("image_model") or "")
                                  or DEFAULT_IMAGE_MODEL)
    req = str(requested or "").strip()
    if req and ("image" in req or "banana" in req or "imagen" in req):
        if "/" in req:
            return req   # аккаунт или путь провайдера уже в имени
        return llm_gateway.task_model(connection, "image", req)
    return conf


async def _download(url: str) -> str:
    """Картинка пришла ссылкой — сохраняем саму картинку (ссылки протухают)."""
    import httpx

    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        r = await client.get(url)
        r.raise_for_status()
    mime = (r.headers.get("content-type") or "image/png").split(";")[0]
    if not mime.startswith("image/"):
        raise ValueError("По ссылке не картинка")
    return f"data:{mime};base64," + base64.b64encode(r.content).decode()


def image_dims(data: str) -> tuple[int, int]:
    try:
        from PIL import Image

        raw = base64.b64decode(data.split(",", 1)[1] if "," in data else data)
        with Image.open(io.BytesIO(raw)) as im:
            return im.size
    except Exception:  # noqa: BLE001
        return 0, 0


def history_id(message_id, idx: int, kind: str) -> str:
    """Подпись id картинки для истории («· id=m123.0») — по ней модель берёт референс."""
    return f" · id=m{message_id}.{idx}" if kind == "image" and message_id else ""
