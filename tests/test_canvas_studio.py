"""Canvas Studio (2.40.0): разделы, разметка, экспорт, инструменты модели, снимок в контексте."""
import io
import os
import zipfile
from types import SimpleNamespace

import pytest

from backend import canvas_docs as d

PNG = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJR"
       "U5ErkJggg==")


# ================================ разделы ================================

def test_patch_section_replace_append_prepend_create():
    doc = d.boilerplate("Драконы", "academic_report")
    assert doc.startswith("# Драконы") and "## Введение" in doc and "## Список литературы" in doc
    doc, info = d.patch_section(doc, "введение", "Драконы — рептилии.", "replace")
    assert info["where"] == "Введение" and "## Введение\n\nДраконы — рептилии.\n\n## Методы" in doc
    doc, _ = d.patch_section(doc, "Введение", "Второй абзац.", "append")
    doc, _ = d.patch_section(doc, "Введение", "Первый.", "prepend")
    assert "## Введение\n\nПервый.\n\nДраконы — рептилии.\n\nВторой абзац.\n\n## Методы" in doc
    # Новый текст со своим заголовком заменяет раздел целиком (и заголовок тоже).
    doc, _ = d.patch_section(doc, "Методы", "## Методология\n\nНаблюдения.", "replace")
    assert "## Методы" not in doc and "## Методология\n\nНаблюдения." in doc
    # Нет раздела — создаётся в конце; «#slug» и нумерация в заголовке тоже находятся.
    doc, info = d.patch_section(doc, "Приложение А", "Таблицы.", "replace")
    assert info.get("created") and doc.rstrip().endswith("## Приложение А\n\nТаблицы.")
    assert d.find_section("## 2. Введение\n\nx\n", "Введение")["heading"] == "2. Введение"
    assert d.find_section(doc, "#приложение-а")["heading"] == "Приложение А"
    # start — после титула (заголовок + подзаголовок), end — в конец.
    doc, _ = d.patch_section(doc, "start", "**Ключевые слова:** огонь", "prepend")
    lines = doc.split("\n")
    assert lines[0] == "# Драконы" and lines[2].startswith("*Отчёт") and lines[4] == "**Ключевые слова:** огонь"


def test_headings_inside_code_are_not_sections():
    doc = "# T\n\n## A\n\n```md\n## не раздел\n```\n\n## B\n\nb\n"
    assert [s["heading"] for s in d.outline(doc)] == ["T", "A", "B"]
    out, _ = d.patch_section(doc, "A", "новое", "replace")
    assert "## не раздел" not in out and "## B" in out


# ================================ разметка и HTML ================================

def test_parse_render_figures_tables_lists_and_escaping():
    md = ("# Отчёт\n\nТекст **жирный** и *курсив*, [ссылка](https://x.y), [плохая](javascript:alert(1)).\n\n"
          "| A | B |\n|---|--:|\n| 1 | 2 |\n\n- a\n  - a1\n- b\n\n1. раз\n2. два\n\n> цитата\n\n"
          "<!-- pagebreak -->\n\n" + d.figure_md("abcdef1234567890", "Ареал", "4:3", "dark_aesthetic")
          + "\n\n<script>alert(1)</script>\n")
    blocks = d.parse(md)
    kinds = [b["t"] for b in blocks]
    assert kinds == ["h", "p", "table", "list", "list", "quote", "pb", "fig", "p"]
    assert blocks[3]["items"][0]["children"][0]["text"] == "a1" and blocks[4]["ordered"]
    html = d.render_html(md, "Отчёт", "academic_report", {"abcdef1234567890": PNG})
    assert '<article class="doc-page tpl-academic_report">' in html and "@page" in html and "counter(page)" in html
    assert '<figure class="canvas-visual ar-4-3 st-dark_aesthetic"><img src="data:image/png' in html
    assert "<figcaption>Ареал</figcaption>" in html and 'style="text-align:right"' in html
    assert '<div class="page-break"></div>' in html and "<strong>жирный</strong>" in html
    assert 'href="#"' in html and "javascript:" not in html and "<script>" not in html


# ================================ экспорт ================================

def test_docx_has_styles_table_and_picture():
    md = "# Док\n\n## Раздел\n\n- пункт\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n" + d.figure_md("abcdef1234567890", "Рис", "16:9", "infographic")
    data = d.render_docx(md, "Док", {"abcdef1234567890": PNG})
    z = zipfile.ZipFile(io.BytesIO(data))
    xml = z.read("word/document.xml").decode()
    assert "Раздел" in xml and "<w:tbl>" in xml and "Рис" in xml and "ListBullet" in xml.replace(" ", "")
    assert any(n.startswith("word/media/") for n in z.namelist())


@pytest.mark.skipif(not d.find_chrome(), reason="нужен Chromium/Chrome")
def test_pdf_via_chromium():
    pdf, how = d.html_to_pdf(d.render_html("# PDF\n\nТекст.\n\n<!-- pagebreak -->\n\nВторая страница.", "PDF", "minimal"))
    assert how == "chromium" and pdf.startswith(b"%PDF")
    import re
    assert len(re.findall(rb"/Type\s*/Page[^s]", pdf)) == 2   # разрыв страницы сработал


def test_canvas_api_crud_export_and_badge(client):
    from backend import horae_memory

    ch = client.post("/api/characters", json={"name": "Писарь"}).json()
    sid = client.post(f"/api/sessions?character_id={ch['id']}").json()["session_id"]
    c = client.post("/api/canvas", json={"session_id": sid, "title": "GDD «Пламя»", "kind": "document",
                                         "doc_type": "html_styled", "template": "gdd"}).json()
    assert c["template"] == "gdd" and c["version"] == 1 and "## Механики" in c["content"]
    r = client.patch(f"/api/canvas/{c['id']}", json={"content": c["content"] + "\nНовая строка.\n",
                                                     "template": "clean_article"}).json()
    assert r["version"] == 2 and r["template"] == "clean_article"
    same = client.patch(f"/api/canvas/{c['id']}", json={"title": "GDD «Пламя»"}).json()
    assert same["version"] == 2   # версия растёт только от правки текста
    html = client.get(f"/api/canvas/{c['id']}/export/html")
    assert html.status_code == 200 and "tpl-clean_article" in html.text and "filename*=UTF-8''" in html.headers["content-disposition"]
    docx = client.get(f"/api/canvas/{c['id']}/export/docx")
    assert docx.content[:2] == b"PK"
    assert client.get(f"/api/canvas/{c['id']}/export/rtf").status_code == 400
    assert client.get(f"/api/canvas/{c['id']}/export?fmt=docx").content[:2] == b"PK"   # старый адрес
    # badge=true — плашка с файлом в ленте; модель её не видит.
    pdf = client.get(f"/api/canvas/{c['id']}/export/pdf?badge=true")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    msgs = client.get(f"/api/sessions/{sid}/messages").json()
    badge = msgs[-1]
    assert badge["role"] == "file" and badge["canvas_id"] == c["id"] and badge["attachments"][0]["name"].endswith(".pdf")
    f = client.get(f"/api/media/v/{badge['attachments'][0]['media_id']}")
    assert f.status_code == 200 and f.content.startswith(b"%PDF")
    hist = horae_memory.messages_to_history([SimpleNamespace(**{**m, "attachments": m["attachments"]}) for m in msgs])
    assert not any("📥" in (h["content"] if isinstance(h["content"], str) else "") for h in hist)


# ================================ инструменты модели ================================

@pytest.fixture
async def tc(tmp_path, monkeypatch):
    from backend import chat_tools, models, turn_events
    from backend.config import settings
    from backend.database import AsyncSessionLocal, init_db

    await init_db()
    monkeypatch.setattr(settings, "MEDIA_DIR", str(tmp_path / "media"))
    events = []
    monkeypatch.setattr(turn_events, "publish", lambda ev: events.append(ev))
    async with AsyncSessionLocal() as db:
        ch = models.Character(name="Писарь")
        db.add(ch)
        await db.flush()
        sess = models.ChatSession(character_id=ch.id, title="s", user_key="web")
        db.add(sess)
        await db.commit()
        sid = sess.id
    t = chat_tools.ToolContext(session_id=sid, connection={
        "use_proxy": True, "base_url": "http://proxy:4000", "summary_model": "acc2/gemini-flash",
        "default_model": "gemini-pro", "image_model": "gemini-image",
        "accounts": [{"name": "Основной", "prefix": ""}, {"name": "Сестра", "prefix": "acc2/"}], "active_account": 1})
    t.canvas = True
    t.events = events
    return t


async def _call(tc, name, **args):
    import json

    return (await tc._exec({"name": name, "arguments": json.dumps(args, ensure_ascii=False)}))["result"]


@pytest.mark.asyncio
async def test_tools_open_update_read(tc):
    names = {s["function"]["name"] for s in tc.specs()}
    assert {"canvas_open_or_create", "canvas_update_section", "canvas_insert_visual",
            "canvas_multi_section_draft", "canvas_read"} <= names and tc.max_rounds == 8
    r = await _call(tc, "canvas_open_or_create", title="Отчёт о драконах", template="academic_report", doc_type="report")
    assert r["ok"] and r["created"] and "Введение" in r["outline"]
    doc = r["document_id"]
    again = await _call(tc, "canvas_open_or_create", title="отчёт о драконах")
    assert again["document_id"] == doc and not again["created"]   # тот же документ, не дубль
    u = await _call(tc, "canvas_update_section", document_id=doc, target_selector_or_heading="Введение",
                    new_content="Драконы — **крупные** рептилии.", action="replace")
    assert u["ok"] and u["version"] == 2
    sec = await _call(tc, "canvas_read", document_id=doc, heading="Введение")
    assert "крупные" in sec["text"]
    assert tc.canvas_touched == [doc] and tc.events[-1]["type"] == "canvas" and tc.events[-1]["version"] == 2
    bad = await _call(tc, "canvas_update_section", document_id=999, target_selector_or_heading="x", new_content="y")
    assert bad["ok"] is False
    tc.canvas = False
    off = await _call(tc, "canvas_read", document_id=doc)
    assert off["ok"] is False


@pytest.mark.asyncio
async def test_insert_visual_task_account_and_saved(tc, monkeypatch):
    from backend import llm_gateway, models
    from backend.database import AsyncSessionLocal

    seen = {}

    async def fake_img(prompt, refs, aspect, size, model, connection):
        seen.update(prompt=prompt, aspect=aspect, model=model)
        return PNG
    monkeypatch.setattr(llm_gateway, "generate_image_tool", fake_img)
    doc = (await _call(tc, "canvas_open_or_create", title="GDD", template="gdd"))["document_id"]
    r = await _call(tc, "canvas_insert_visual", document_id=doc, target_location="Мир и сюжет",
                    prompt="Volcanic island", aspect_ratio="4:3", caption="Остров", style_preset="dark_aesthetic")
    assert r["ok"] and r["inserted"] == "Мир и сюжет"
    # 2.42.0: аккаунт картинок по умолчанию — активный аккаунт чата (здесь «Сестра»).
    assert seen["model"] == "acc2/gemini-image" and "Cinematic dark" in seen["prompt"]
    async with AsyncSessionLocal() as db:
        c = await db.get(models.Canvas, doc)
        item = await db.get(models.MediaItem, r["media_id"])
    assert f'/api/media/v/{r["media_id"]} "canvas-visual 4:3 dark_aesthetic"' in c.content
    assert item.kind == "canvas_image" and os.path.exists(item.path)
    # Повтор того же вызова (после запасной модели) — из кэша, вторая картинка не рисуется.
    seen.clear()
    await _call(tc, "canvas_insert_visual", document_id=doc, target_location="Мир и сюжет",
                prompt="Volcanic island", aspect_ratio="4:3", caption="Остров", style_preset="dark_aesthetic")
    assert not seen
    # «Генерация картинок» → «Основной» в «Распределении задач» — тот же базовый артовый, без префикса.
    tc.connection["task_accounts"] = {"image": ""}
    await _call(tc, "canvas_insert_visual", document_id=doc, target_location="Мир и сюжет",
                prompt="Dark forest", aspect_ratio="16:9", caption="Лес")
    assert seen["model"] == "gemini-image"


@pytest.mark.asyncio
async def test_multi_section_draft_parallel_on_primary(tc, monkeypatch):
    from backend import llm_gateway, models
    from backend.database import AsyncSessionLocal

    calls = []

    async def fake_complete(messages, params=None, connection=None, kind="service"):
        calls.append({"model": params.model, "prefix": llm_gateway.account_prefix(connection), "kind": kind})
        head = messages[-1]["content"].split("Напиши раздел «")[1].split("»")[0]
        return f"## {head}\n\n" + f"Текст раздела «{head}». " * 3
    monkeypatch.setattr(llm_gateway, "complete", fake_complete)
    doc = (await _call(tc, "canvas_open_or_create", title="Диплом", template="academic_report"))["document_id"]
    r = await _call(tc, "canvas_multi_section_draft", document_id=doc, sections_outline=[
        {"heading": "Введение", "instructions": "актуальность"}, {"heading": "Глава 1. Теория", "instructions": "обзор"},
        {"heading": "Глава 2. Практика", "instructions": "эксперимент"}])
    assert r["ok"] and [s["heading"] for s in r["sections"]] == ["Введение", "Глава 1. Теория", "Глава 2. Практика"]
    # Быстрая модель из подключения — как у памяти (2.41.0): имя с префиксом уходит на свой аккаунт.
    # быстрая модель — на аккаунте задачи «Чат» (по умолчанию — активный, здесь «Сестра»)
    assert all(c["model"] == "gemini-flash" and c["prefix"] == "acc2/" for c in calls) and len(calls) == 3
    async with AsyncSessionLocal() as db:
        c = await db.get(models.Canvas, doc)
    assert c.content.count("## Введение") == 1 and "Текст раздела «Введение»" in c.content
    assert c.content.index("## Глава 1. Теория") < c.content.index("## Глава 2. Практика")


# ================================ снимок документа в ходе ================================

@pytest.mark.asyncio
async def test_turn_snapshot_diff_and_tool_switch():
    from backend import main, models
    from backend.database import AsyncSessionLocal, init_db
    from backend.schemas import GenerationParams

    await init_db()
    async with AsyncSessionLocal() as db:
        ch = models.Character(name="X")
        db.add(ch)
        await db.flush()
        sess = models.ChatSession(character_id=ch.id, title="s", user_key="web")
        db.add(sess)
        await db.flush()
        c = models.Canvas(session_id=sess.id, title="План", kind="document", content="# План\n\n## Шаги\n\nшаг 1\n",
                          doc_type="markdown", version=1, meta={"template": "minimal"})
        db.add(c)
        await db.commit()
        msgs = [{"role": "user", "content": "привет"}]
        on, canvas = await main._canvas_for_turn(db, sess.id, GenerationParams(canvas_id=c.id), "как дела", msgs)
        assert on and canvas.id == c.id and "Рядом с чатом открыт документ" in msgs[-1]["content"]
        assert "шаг 1" in msgs[-1]["content"] and "diff" not in msgs[-1]["content"]
        c.content = "# План\n\n## Шаги\n\nшаг 1\nшаг 2 (человек)\n"
        await db.commit()
        msgs = []
        await main._canvas_for_turn(db, sess.id, GenerationParams(canvas_id=c.id), "дальше", msgs)
        assert "+шаг 2 (человек)" in msgs[-1]["content"]   # правка человека — диффом
        # Без открытого документа: auto — по словам, off — никогда.
        assert (await main._canvas_for_turn(db, sess.id, GenerationParams(), "напиши отчёт о походе", []))[0]
        assert not (await main._canvas_for_turn(db, sess.id, GenerationParams(), "привет, как ты?", []))[0]
        msgs = []
        off = await main._canvas_for_turn(db, sess.id, GenerationParams(canvas_id=c.id, doc_tools="off"), "x", msgs)
        assert off == (False, canvas) and msgs == []


@pytest.mark.asyncio
async def test_sweep_keeps_canvas_images_while_referenced(tmp_path, monkeypatch):
    from datetime import datetime, timedelta

    from backend import media_vault, models
    from backend.config import settings
    from backend.database import AsyncSessionLocal, init_db

    await init_db()
    monkeypatch.setattr(settings, "MEDIA_DIR", str(tmp_path / "m"))
    old = datetime.utcnow() - timedelta(days=5)
    async with AsyncSessionLocal() as db:
        for mid in ("cvimgkeep0000001", "cvimghist0000002", "cvimgdrop0000003"):
            p = tmp_path / f"{mid}.png"
            p.write_bytes(b"x")
            db.add(models.MediaItem(id=mid, session_id=1, owner_id=0, kind="canvas_image", mime="image/png", name="i.png",
                                    size=1, received=1, path=str(p), status="stored", gcs_status="local", created_at=old))
        db.add(models.Canvas(session_id=1, title="t", kind="document",
                             content=f"![a](/api/media/v/cvimgkeep0000001)", history=["![b](/api/media/v/cvimghist0000002)"]))
        await db.commit()
    await media_vault.sweep()
    async with AsyncSessionLocal() as db:
        assert await db.get(models.MediaItem, "cvimgkeep0000001") is not None
        assert await db.get(models.MediaItem, "cvimghist0000002") is not None   # откат ↩ вернёт картинку
        assert await db.get(models.MediaItem, "cvimgdrop0000003") is None


@pytest.mark.asyncio
async def test_voice_louder_raises_quiet_audio(tmp_path):
    import shutil
    import subprocess

    from backend import voice

    if not shutil.which("ffmpeg"):
        pytest.skip("нужен ffmpeg")
    q = tmp_path / "q.mp3"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=300:duration=2",
                    "-af", "volume=0.05", str(q)], check=True)

    def mean(data):
        p = tmp_path / "x.mp3"
        p.write_bytes(data)
        e = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(p), "-af", "volumedetect", "-f", "null", "-"],
                           capture_output=True, text=True).stderr
        return float(e.split("mean_volume:")[1].split("dB")[0])
    loud = await voice.louder(q.read_bytes())
    assert mean(loud) > mean(q.read_bytes()) + 20
    assert await voice.louder(b"not audio") == b"not audio"


# ================================ исправления по ревью ================================

def test_title_cannot_break_out_of_style_and_local_files_are_not_embedded(tmp_path):
    evil = "</style><iframe src=/etc/passwd width=600 height=400></iframe><style>"
    html = d.render_html("# Док\n\n![секрет](/etc/hosts)\n\n![x](http://169.254.169.254/latest)\n\n"
                         "[файл](/etc/passwd) [ок](https://example.com)", evil, "minimal")
    style = html.split("<style>", 1)[1].split("</style>", 1)[0]
    assert "<iframe" not in style and "</style" not in style.lower().replace("</style>", "", 0)
    assert html.count("<iframe") == 0 and "Content-Security-Policy" in html
    assert "/etc/hosts" not in html and "169.254" not in html and 'href="/etc/passwd"' not in html
    assert 'href="https://example.com"' in html and "[изображение: секрет]" in html
    if d.find_chrome():
        pdf, how = d.html_to_pdf(html)
        assert pdf and b"root:" not in pdf


def test_find_section_never_hits_title_or_a_shorter_heading():
    doc = "# Результаты исследования влияния света\n\n## Введение\n\nв\n\n## Результаты\n\nр\n"
    out, info = d.patch_section(doc, "Результаты исследования", "Новый текст", "replace")
    assert "## Введение" in out and "## Результаты\n\nр" in out and info.get("created")
    gdd = "# Игра\n\n## Персонажи\n\nГерой, злодей\n"
    out, info = d.patch_section(gdd, "Персонажи второго плана", "Торговец", "replace")
    assert "Герой, злодей" in out and "## Персонажи второго плана\n\nТорговец" in out
    assert d.find_section(gdd, "И") is None and d.find_section(gdd, "персонажи")["heading"] == "Персонажи"
    assert d.find_section("# T\n\n## Персонажи второго плана\n\nx\n", "Персонажи")["heading"] == "Персонажи второго плана"


def test_tilde_fences_hr_and_docx_control_chars():
    doc = "# T\n\n## A\n\n~~~\n# не раздел\n~~~\n\nтекст\n---\nпосле\n"
    assert [s["heading"] for s in d.outline(doc)] == ["T", "A"]
    kinds = [b["t"] for b in d.parse(doc)]
    assert kinds == ["h", "h", "code", "p", "hr", "p"]
    assert d.render_docx("# Т\n\nплохой\x01символ\x0b", "Т")[:2] == b"PK"


def test_conflicting_save_does_not_overwrite_newer_version(client):
    ch = client.post("/api/characters", json={"name": "Р"}).json()
    sid = client.post(f"/api/sessions?character_id={ch['id']}").json()["session_id"]
    c = client.post("/api/canvas", json={"session_id": sid, "title": "Д", "kind": "document", "content": "# Д\n"}).json()
    newer = client.patch(f"/api/canvas/{c['id']}", json={"content": "# Д\n\nправка модели\n"}).json()   # версия 2
    stale = client.patch(f"/api/canvas/{c['id']}", json={"content": "# Д\n\nстарая вкладка\n", "base_version": 1})
    assert stale.status_code == 409 and stale.json()["detail"]["version"] == newer["version"]
    assert client.get(f"/api/canvas/{c['id']}").json()["content"] == "# Д\n\nправка модели\n"
    ok = client.patch(f"/api/canvas/{c['id']}", json={"content": "# Д\n\nмоя\n", "base_version": newer["version"]})
    assert ok.status_code == 200 and ok.json()["version"] == newer["version"] + 1


@pytest.mark.asyncio
async def test_models_own_edits_are_not_reported_as_user_edits(tc):
    from backend import main, models
    from backend.database import AsyncSessionLocal
    from backend.schemas import GenerationParams

    doc = (await _call(tc, "canvas_open_or_create", title="Заметки"))["document_id"]
    async with AsyncSessionLocal() as db:
        msgs = []
        await main._canvas_for_turn(db, tc.session_id, GenerationParams(canvas_id=doc), "x", msgs)
    await _call(tc, "canvas_update_section", document_id=doc, target_selector_or_heading="end", new_content="Модель дописала.")
    async with AsyncSessionLocal() as db:
        msgs = []
        await main._canvas_for_turn(db, tc.session_id, GenerationParams(canvas_id=doc), "дальше", msgs)
        assert "Модель дописала." in msgs[-1]["content"] and "Пользователь изменил" not in msgs[-1]["content"]
        c = await db.get(models.Canvas, doc)
        c.content += "\nЧеловек дописал.\n"
        await db.commit()
        msgs = []
        await main._canvas_for_turn(db, tc.session_id, GenerationParams(canvas_id=doc, web_access=True), "ещё", msgs)
        note = msgs[-1]["content"]
        assert "Пользователь изменил" in note and "+Человек дописал." in note and "выключены" in note


def test_doc_request_needs_ask_and_kind():
    from backend import main

    assert main._doc_request("напиши отчёт о походе") and main._doc_request("сохрани это в pdf")
    assert not main._doc_request("документы на въезд, пожалуйста") and not main._doc_request("I have a word for you")


def test_export_badge_is_not_last_reply(client):
    """Плашка экспорта — роль file: ↻/продолжить/история её не видят."""
    from sqlalchemy import select

    ch = client.post("/api/characters", json={"name": "Б", "first_message": "Привет."}).json()
    sid = client.post(f"/api/sessions?character_id={ch['id']}").json()["session_id"]
    c = client.post("/api/canvas", json={"session_id": sid, "title": "Д", "kind": "document", "content": "# Д\n"}).json()
    client.get(f"/api/canvas/{c['id']}/export/html?badge=true")
    msgs = client.get(f"/api/sessions/{sid}/messages").json()
    assert [m["role"] for m in msgs] == ["assistant", "file"]
    last_assistant = next(m for m in reversed(msgs) if m["role"] == "assistant")
    assert last_assistant["content"] == "Привет."
