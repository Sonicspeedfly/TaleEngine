"""
Инструменты модели чата для Canvas Studio (2.40.0).

  canvas_open_or_create     — открыть/создать документ (шаблон, тип), панель справа
  canvas_read               — прочитать документ или раздел (большие документы)
  canvas_update_section     — точечно заменить / дописать / вставить раздел
  canvas_insert_visual      — нарисовать иллюстрацию и вставить её фигурой
  canvas_multi_section_draft — написать много разделов параллельно быстрой моделью

Аккаунты — из «Подключение» → «Распределение задач по аккаунтам»: картинки —
chat_tools.pick_model (задача «Генерация картинок»), черновики разделов —
быстрая модель на аккаунте задачи «Чат». Изменения документа сразу уходят во вкладку
пользователя событием шины {"type": "canvas"} — панель обновляется на глазах.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import re

from backend import canvas_docs

log = logging.getLogger("taleengine.canvas_tools")

MAX_VISUALS_PER_TURN = 6
MAX_DRAFT_SECTIONS = 12
DRAFT_PARALLEL = 3
STYLE_PROMPTS = {
    "infographic": "Clean modern infographic style, flat vector shapes, clear visual hierarchy, legible labels, "
                   "white background, consistent accent colors.",
    "academic_illustration": "Scientific/academic illustration, precise and neutral, textbook figure quality, "
                             "muted colors, no decorative clutter.",
    "dark_aesthetic": "Cinematic dark aesthetic, moody lighting, deep shadows, rich contrast, atmospheric, "
                      "premium editorial look.",
}
_DOC_ID = {"type": "integer", "description": "id документа (из canvas_open_or_create или из заметки [Canvas Studio])."}

SPECS = [
    {"type": "function", "function": {
        "name": "canvas_open_or_create",
        "description": ("Открыть документ в Canvas рядом с чатом (создать, если такого нет) — для отчётов, статей, "
                        "дизайн-документов, длинных текстов. Шаблон задаёт каркас и оформление: academic_report "
                        "(титул, нумерованные разделы), gdd (дизайн-документ игры), clean_article, minimal. "
                        "Документ — Markdown. Возвращает document_id."),
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string"},
            "doc_type": {"type": "string", "enum": list(canvas_docs.DOC_TYPES)},
            "initial_content": {"type": "string", "description": "Markdown; пусто — каркас шаблона."},
            "template": {"type": "string", "enum": list(canvas_docs.TEMPLATES)}},
            "required": ["title"]}}},
    {"type": "function", "function": {
        "name": "canvas_read",
        "description": "Прочитать документ целиком или один раздел (по заголовку) — для больших документов.",
        "parameters": {"type": "object", "properties": {
            "document_id": _DOC_ID, "heading": {"type": "string", "description": "Заголовок раздела; пусто — весь."}},
            "required": ["document_id"]}}},
    {"type": "function", "function": {
        "name": "canvas_update_section",
        "description": ("Точечно изменить документ, не пересылая его целиком: replace — заменить раздел (с новым "
                        "заголовком в new_content — вместе с заголовком, без — только тело), append — дописать в "
                        "конец раздела, prepend — сразу после заголовка. target — текст заголовка раздела, «start» "
                        "или «end». Раздела нет — создастся в конце. new_content — Markdown (таблицы, списки, "
                        "> цитаты, ``` код; разрыв страницы — строка <!-- pagebreak -->)."),
        "parameters": {"type": "object", "properties": {
            "document_id": _DOC_ID,
            "target_selector_or_heading": {"type": "string"},
            "new_content": {"type": "string"},
            "action": {"type": "string", "enum": ["replace", "append", "prepend"]}},
            "required": ["document_id", "target_selector_or_heading", "new_content"]}}},
    {"type": "function", "function": {
        "name": "canvas_insert_visual",
        "description": ("Нарисовать иллюстрацию (модель картинок на аккаунте задачи «Генерация картинок») и вставить её в документ "
                        "оформленной фигурой с подписью — в конец раздела target_location («start»/«end» тоже "
                        "можно). Платно: не больше " + str(MAX_VISUALS_PER_TURN) + " за ответ. prompt — подробное "
                        "описание картинки по-английски."),
        "parameters": {"type": "object", "properties": {
            "document_id": _DOC_ID,
            "target_location": {"type": "string"},
            "prompt": {"type": "string"},
            "aspect_ratio": {"type": "string", "enum": list(canvas_docs.ASPECTS)},
            "caption": {"type": "string"},
            "style_preset": {"type": "string", "enum": list(canvas_docs.STYLES)}},
            "required": ["document_id", "prompt"]}}},
    {"type": "function", "function": {
        "name": "canvas_multi_section_draft",
        "description": ("Для длинных документов: написать сразу несколько разделов (до " + str(MAX_DRAFT_SECTIONS) +
                        ") быстрой моделью параллельно — каждый по своим instructions — и вставить их в документ "
                        "(существующие разделы заменяются, новых — добавляются по порядку). В ответ — только "
                        "сводка, сами тексты читай canvas_read при необходимости."),
        "parameters": {"type": "object", "properties": {
            "document_id": _DOC_ID,
            "sections_outline": {"type": "array", "items": {"type": "object", "properties": {
                "heading": {"type": "string"}, "instructions": {"type": "string"}},
                "required": ["heading", "instructions"]}}},
            "required": ["document_id", "sections_outline"]}}},
]


def names() -> set[str]:
    return {s["function"]["name"] for s in SPECS}


def publish(session_id: int, canvas, action: str) -> None:
    from backend import turn_events

    turn_events.publish({"type": "canvas", "session_id": session_id, "canvas_id": canvas.id,
                         "version": canvas.version or 1, "action": action, "title": canvas.title})


def _touch(tc, canvas, action: str) -> None:
    tc.canvas_id = canvas.id
    if canvas.id not in tc.canvas_touched:
        tc.canvas_touched.append(canvas.id)
    publish(tc.session_id, canvas, action)


async def _get(db, tc, document_id):
    from backend import models
    from backend.media_vault import VaultError

    try:
        cid = int(document_id if document_id is not None else tc.canvas_id or 0)
    except (TypeError, ValueError):
        cid = 0
    canvas = await db.get(models.Canvas, cid) if cid else None
    if canvas is None or canvas.session_id != tc.session_id:
        raise VaultError(f"В этом чате нет документа #{document_id} — открой или создай его canvas_open_or_create.")
    return canvas


def save_change(canvas, new_content: str, history: bool = True) -> None:
    """Новое содержимое: прошлое — в историю (откат ↩), версия +1."""
    if new_content == (canvas.content or ""):
        return
    if history:
        hist = list(canvas.history or [])
        hist.append(canvas.content or "")
        canvas.history = hist[-30:]
    canvas.content = new_content
    canvas.version = (canvas.version or 1) + 1
    # Свою правку модель уже знает — в следующем ходу она не должна прийти «правкой пользователя».
    canvas.meta = canvas_docs.mark_seen(canvas.meta, new_content)


async def run(tc, name: str, args: dict) -> dict:
    from backend.media_vault import VaultError

    try:
        if name == "canvas_open_or_create":
            return await _open(tc, args)
        if name == "canvas_read":
            return await _read(tc, args)
        if name == "canvas_update_section":
            return await _update(tc, args)
        if name == "canvas_insert_visual":
            return await _visual(tc, args)
        if name == "canvas_multi_section_draft":
            return await _draft(tc, args)
    except asyncio.CancelledError:
        raise
    except VaultError as exc:
        return {"result": {"ok": False, "error": str(exc)[:500]}}
    except Exception as exc:  # noqa: BLE001 — модель узнает причину и скажет человеку
        log.info("Canvas %s: %s", name, exc)
        return {"result": {"ok": False, "error": str(exc)[:500]}}
    return {"result": {"ok": False, "error": f"Нет такого инструмента: {name}"}}


async def _open(tc, args: dict) -> dict:
    from sqlalchemy import select

    from backend import models
    from backend.database import AsyncSessionLocal

    title = str(args.get("title") or "Документ").strip()[:300] or "Документ"
    doc_type = canvas_docs.norm_doc_type(args.get("doc_type") or "html_styled")
    template = canvas_docs.norm_template(args.get("template"), doc_type)
    initial = str(args.get("initial_content") or "")
    async with AsyncSessionLocal() as db:
        # Сравнение названий — в Python: lower() SQLite знает только латиницу.
        rows = (await db.execute(select(models.Canvas).where(
            models.Canvas.session_id == tc.session_id, models.Canvas.kind == "document")
            .order_by(models.Canvas.id.desc()))).scalars().all()
        canvas = next((c for c in rows if (c.title or "").strip().casefold() == title.casefold()), None)
        created = canvas is None
        if created:
            content = initial.strip() + "\n" if initial.strip() else canvas_docs.boilerplate(title, template)
            if initial.strip() and not re.match(r"^#\s", initial.lstrip()):
                content = f"# {title}\n\n" + content
            canvas = models.Canvas(owner_id=tc.owner_id or None, session_id=tc.session_id, title=title,
                                   kind="document", content=content, doc_type=doc_type, version=1,
                                   meta={"template": template})
            db.add(canvas)
        elif initial.strip() and not (canvas.content or "").strip():
            save_change(canvas, initial.strip() + "\n")
        await db.commit()
        await db.refresh(canvas)
        _touch(tc, canvas, "open")
        return {"result": {"ok": True, "document_id": canvas.id, "created": created, "title": canvas.title,
                           "doc_type": canvas.doc_type, "template": (canvas.meta or {}).get("template"),
                           "version": canvas.version, "outline": canvas_docs.outline_text(canvas.content)}}


async def _read(tc, args: dict) -> dict:
    from backend.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        canvas = await _get(db, tc, args.get("document_id"))
        head = str(args.get("heading") or "").strip()
        if head:
            text = canvas_docs.read_section(canvas.content, head)
            if text is None:
                return {"result": {"ok": False, "error": f"Нет раздела «{head}». Оглавление:\n"
                                   + canvas_docs.outline_text(canvas.content)}}
        else:
            text = canvas.content or ""
        limit = 30000
        return {"result": {"ok": True, "document_id": canvas.id, "version": canvas.version,
                           "text": text[:limit] + ("\n…(обрезано — читай по разделам)" if len(text) > limit else ""),
                           "outline": canvas_docs.outline_text(canvas.content)}}


async def _update(tc, args: dict) -> dict:
    from backend.database import AsyncSessionLocal

    new = str(args.get("new_content") or "")
    target = str(args.get("target_selector_or_heading") or "end")
    async with AsyncSessionLocal() as db:
        canvas = await _get(db, tc, args.get("document_id"))
        content, info = canvas_docs.patch_section(canvas.content or "", target, new, str(args.get("action") or "replace"))
        save_change(canvas, content)
        await db.commit()
        await db.refresh(canvas)
        _touch(tc, canvas, "update")
        return {"result": {"ok": True, "document_id": canvas.id, "version": canvas.version, **info,
                           "outline": canvas_docs.outline_text(canvas.content)}}


async def _visual(tc, args: dict) -> dict:
    from backend import chat_tools, llm_gateway, media_vault, models
    from backend.database import AsyncSessionLocal
    from backend.media_vault import VaultError

    if tc.canvas_visuals >= MAX_VISUALS_PER_TURN:
        raise VaultError(f"Лимит: не больше {MAX_VISUALS_PER_TURN} иллюстраций за ответ.")
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        raise VaultError("Пустой prompt")
    async with AsyncSessionLocal() as db:
        await _get(db, tc, args.get("document_id"))   # документ есть и он этого чата — до платной картинки
    aspect = args.get("aspect_ratio") if args.get("aspect_ratio") in canvas_docs.ASPECTS else "16:9"
    style = args.get("style_preset") if args.get("style_preset") in canvas_docs.STYLES else "infographic"
    model = chat_tools.pick_model(None, tc.connection)            # только основной аккаунт
    tc.canvas_visuals += 1
    data = await llm_gateway.generate_image_tool(f"{prompt}\n\nStyle: {STYLE_PROMPTS[style]}", [], aspect, "2K",
                                                 model, tc.connection)
    if data.startswith("http"):
        data = await chat_tools._download(data)
    if not data.startswith("data:"):
        raise VaultError("Модель картинок не вернула изображение")
    mime = data.split(";", 1)[0][5:] or "image/png"
    raw = base64.b64decode(data.split(",", 1)[1])
    mid = media_vault.new_id()
    ext = {"image/jpeg": ".jpg", "image/webp": ".webp"}.get(mime, ".png")
    path = os.path.join(media_vault.media_dir(), "canvas", mid + ext)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    await asyncio.to_thread(lambda: open(path, "wb").write(raw))
    caption = str(args.get("caption") or "").strip()
    async with AsyncSessionLocal() as db:
        db.add(models.MediaItem(id=mid, session_id=tc.session_id, owner_id=tc.owner_id or 0, kind="canvas_image",
                                mime=mime, name=(caption or "Иллюстрация")[:120] + ext, size=len(raw),
                                received=len(raw), path=path, status="stored", gcs_status="local"))
        canvas = await _get(db, tc, args.get("document_id"))
        fig = canvas_docs.figure_md(mid, caption, aspect, style)
        content, info = canvas_docs.patch_section(canvas.content or "", str(args.get("target_location") or "end"),
                                                  fig, "append")
        save_change(canvas, content)
        await db.commit()
        await db.refresh(canvas)
        _touch(tc, canvas, "update")
        return {"result": {"ok": True, "document_id": canvas.id, "media_id": mid, "model": model,
                           "aspect_ratio": aspect, "style_preset": style, "inserted": info.get("where"),
                           "version": canvas.version}}


DRAFT_SYSTEM = """Ты пишешь ОДИН раздел большого документа. Пиши полноценно и содержательно, в стиле и на языке
документа, без воды и без повторов соседних разделов. Формат — Markdown: абзацы, при необходимости подзаголовки
### и ниже, списки, таблицы. НЕ пиши заголовок самого раздела (он уже есть), не пиши вступлений вроде «В этом
разделе…» и пояснений для редактора — только готовый текст раздела."""


async def _draft(tc, args: dict) -> dict:
    from backend import llm_gateway
    from backend.database import AsyncSessionLocal
    from backend.media_vault import VaultError
    from backend.schemas import GenerationParams

    outline_in = [s for s in (args.get("sections_outline") or []) if isinstance(s, dict) and str(s.get("heading") or "").strip()]
    if not outline_in:
        raise VaultError("Пустой sections_outline")
    dropped = max(0, len(outline_in) - MAX_DRAFT_SECTIONS)
    outline_in = outline_in[:MAX_DRAFT_SECTIONS]
    conn, model = llm_gateway.route_role(tc.connection, "draft_model", tc.chat_model, fast_default=True)
    if not model:
        raise VaultError("Не настроена модель для черновиков (быстрая модель в «Подключении»)")
    async with AsyncSessionLocal() as db:
        canvas = await _get(db, tc, args.get("document_id"))
        title, doc_id = canvas.title, canvas.id
        context = canvas.content or ""
    plan = "\n".join(f"- {s['heading']}" for s in outline_in)
    sem = asyncio.Semaphore(DRAFT_PARALLEL)
    lock = asyncio.Lock()
    results: list[dict] = []

    async def one(sec: dict) -> None:
        heading = str(sec["heading"]).strip().lstrip("#").strip()
        user = (f"Документ: «{title}».\nПлан разделов, которые пишутся сейчас:\n{plan}\n\n"
                f"Начало документа (для тона и контекста):\n{context[:3000]}\n\n---\n"
                f"Напиши раздел «{heading}».\nЧто в нём должно быть: {sec.get('instructions') or ''}")
        async with sem:
            try:
                with llm_gateway.finish_reason_probe() as probe:
                    text = await asyncio.wait_for(llm_gateway.complete(
                        [{"role": "system", "content": DRAFT_SYSTEM}, {"role": "user", "content": user}],
                        GenerationParams(model=model, temperature=0.7, max_tokens=8000), conn,
                        kind="canvas_draft"), 300)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                results.append({"heading": heading, "ok": False, "error": str(exc)[:200]})
                return
        body = (text or "").strip()
        body = re.sub(r"^```(?:markdown|md)?\n(.*)\n```$", r"\1", body, flags=re.S).strip()
        first = body.split("\n", 1)[0].strip()
        hm = canvas_docs.HEAD_RE.match(first)
        if hm and canvas_docs._norm(hm.group(2)) == canvas_docs._norm(heading):
            body = body.split("\n", 1)[1].strip() if "\n" in body else ""
        if not body:
            results.append({"heading": heading, "ok": False, "error": "пустой ответ"})
            return
        async with lock:   # разделы вставляются по одному: документ не теряет параллельные правки
            async with AsyncSessionLocal() as db:
                c = await _get(db, tc, doc_id)
                if canvas_docs.find_section(c.content or "", heading) is not None:
                    content, _ = canvas_docs.patch_section(c.content or "", heading, body, "replace")
                else:
                    content, _ = canvas_docs.patch_section(c.content or "", "end", f"## {heading}\n\n{body}", "append")
                save_change(c, content)
                await db.commit()
                await db.refresh(c)
                _touch(tc, c, "update")
        results.append({"heading": heading, "ok": True, "chars": len(body),
                        "truncated": llm_gateway.is_length_finish(probe.get("finish_reason"))})

    await asyncio.gather(*(one(s) for s in outline_in))
    order = {str(s["heading"]).strip().lstrip("#").strip(): k for k, s in enumerate(outline_in)}
    results.sort(key=lambda r: order.get(r["heading"], 99))
    async with AsyncSessionLocal() as db:
        c = await _get(db, tc, doc_id)
        out = {"ok": any(r["ok"] for r in results), "document_id": doc_id, "model": model, "sections": results,
               "version": c.version, "outline": canvas_docs.outline_text(c.content)}
    if dropped:
        out["note"] = f"Взято первых {MAX_DRAFT_SECTIONS} разделов, {dropped} не написаны — вызови ещё раз."
    return {"result": out}
