"""
Canvas Studio (2.40.0): документы рядом с чатом — шаблоны, точечная правка
разделов, иллюстрации, экспорт в HTML / PDF / DOCX.

Формат документа — Markdown (его видит и правит модель, его правит человек в
«Коде»; «Редактор» — визуальная правка поверх него). Особые элементы:
  * иллюстрация — отдельной строкой
        ![Подпись](/api/media/v/<id> "canvas-visual 16:9 infographic")
    в предпросмотре и экспорте это <figure class="canvas-visual"> с подписью;
  * разрыв страницы — строка «<!-- pagebreak -->».

Экспорт не тянет новых зависимостей: Markdown разбирается здесь же, PDF
печатает headless Chromium (Chrome/Chromium из системы или Playwright) с
CSS для печати (A4, колонтитулы, номера страниц), запасные пути — WeasyPrint,
если установлен, и прежний docx→PDF (LibreOffice / fpdf2).
"""
from __future__ import annotations

import base64
import difflib
import glob
import html
import io
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
from datetime import date

DOC_TYPES = ("markdown", "html_styled", "report")
TEMPLATES = ("academic_report", "gdd", "clean_article", "minimal")
ASPECTS = ("16:9", "4:3", "1:1")
STYLES = ("infographic", "academic_illustration", "dark_aesthetic")
CSS_PATH = pathlib.Path(__file__).resolve().parent.parent / "frontend" / "canvas-doc.css"
CONTEXT_LIMIT = 24000          # столько символов документа модель видит целиком в ходе
_VAULT_SRC = re.compile(r"^/api/media/v/([A-Za-z0-9]{8,32})(?:\?.*)?$")


def norm_doc_type(v) -> str:
    return v if v in DOC_TYPES else "markdown"


def norm_template(v, doc_type: str = "markdown") -> str:
    if v in TEMPLATES:
        return v
    return "academic_report" if doc_type == "report" else "minimal"


# ================================ шаблоны ================================

def boilerplate(title: str, template: str) -> str:
    """Каркас нового документа по шаблону: титул и разделы, которые модель заполнит."""
    t = (title or "Без названия").strip()
    today = date.today().strftime("%d.%m.%Y")
    if template == "academic_report":
        return (f"# {t}\n\n*Отчёт · {today}*\n\n## Аннотация\n\n## Введение\n\n## Методы\n\n"
                "## Результаты\n\n## Обсуждение\n\n## Заключение\n\n## Список литературы\n")
    if template == "gdd":
        return (f"# {t}\n\n*Дизайн-документ игры · версия 0.1 · {today}*\n\n## Концепция\n\n## Целевая аудитория\n\n"
                "## Основной игровой цикл\n\n## Механики\n\n## Мир и сюжет\n\n## Персонажи\n\n## Уровни\n\n"
                "## Арт и звук\n\n## Монетизация\n\n## Техническая часть\n")
    if template == "clean_article":
        return f"# {t}\n\n> Коротко: о чём статья и зачем её читать.\n\n## \n"
    return f"# {t}\n\n"


# ================================ разделы ================================

HEAD_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def _fence(line: str) -> str:
    """Ограждение блока кода: ``` или ~~~ (возвращает его вид)."""
    st = line.strip()
    return st[:3] if st.startswith(("```", "~~~")) else ""


def _heading_lines(lines: list[str]) -> list[tuple[int, int, str]]:
    """(номер строки, уровень, текст) всех заголовков вне блоков кода."""
    out, fence = [], ""
    for i, ln in enumerate(lines):
        mark = _fence(ln)
        if mark and (not fence or mark == fence):
            fence = "" if fence else mark
            continue
        if fence:
            continue
        m = HEAD_RE.match(ln.strip())
        if m:
            out.append((i, len(m.group(1)), m.group(2).strip()))
    return out


def slug(text: str) -> str:
    s = re.sub(r"[^\w\s-]", "", (text or "").lower()).strip()
    return re.sub(r"[\s_]+", "-", s)[:80] or "section"


def _norm(text: str) -> str:
    t = (text or "").strip().lower().lstrip("#").strip()
    t = re.sub(r"^(\d+(\.\d+)*[.)]?\s+|глава\s+\d+[.:]?\s*|chapter\s+\d+[.:]?\s*)", "", t)
    return re.sub(r"\s+", " ", re.sub(r"[*_`«»\"']", "", t)).strip()


def outline(content: str) -> list[dict]:
    lines = (content or "").split("\n")
    hs = _heading_lines(lines)
    out = []
    for n, (i, lvl, txt) in enumerate(hs):
        end = next((j for j, l2, _ in hs[n + 1:] if l2 <= lvl), len(lines))
        body = "\n".join(lines[i + 1:end]).strip()
        out.append({"level": lvl, "heading": txt, "id": slug(txt), "line": i, "end": end, "chars": len(body)})
    return out


def find_section(content: str, target: str) -> dict | None:
    """Раздел по заголовку: точное совпадение, «#slug», начало, вхождение."""
    secs = outline(content)
    tgt = (target or "").strip()
    if tgt.startswith("#") and not tgt.startswith("# "):
        s = slug(tgt.lstrip("#"))
        hit = next((x for x in secs if x["id"] == s), None)
        if hit:
            return hit
    n = _norm(tgt)
    if not n:
        return None
    exact = [x for x in secs if _norm(x["heading"]) == n]
    if exact:
        return exact[0]
    # Запасной путь — только однозначное начало заголовка (≥ 4 символов) и не
    # титул документа: «Результаты» не должен попадать в «# Результаты исследования»
    # (замена стёрла бы весь документ), а «Персонажи второго плана» — в «Персонажи».
    if len(n) >= 4:
        pre = [x for x in secs if x["level"] > 1 and _norm(x["heading"]).startswith(n)]
        if len(pre) == 1:
            return pre[0]
    return None


_START = {"start", "__start__", "начало", "top", "begin", "beginning"}
_END = {"end", "__end__", "конец", "bottom"}


def _block(text: str) -> list[str]:
    return (text or "").strip("\n").split("\n")


def _join(parts: list[list[str]]) -> str:
    """Склеить куски строк, гарантируя пустую строку между блоками."""
    out: list[str] = []
    for p in parts:
        while p and not p[0].strip():
            p = p[1:]
        if not p:
            continue
        while out and not out[-1].strip():
            out.pop()
        if out:
            out.append("")
        out.extend(p)
    return "\n".join(out).rstrip() + "\n"


def patch_section(content: str, target: str, new_content: str, action: str = "replace") -> tuple[str, dict]:
    """
    Точечная правка: replace / append / prepend раздела по заголовку. Новый
    текст с собственным заголовком при replace заменяет раздел целиком, без —
    только его тело. Раздела нет — создаём его в конце документа.
    """
    action = action if action in ("replace", "append", "prepend") else "replace"
    lines = (content or "").split("\n")
    new = _block(new_content)
    key = (target or "").strip().lower()
    if key in _START:
        hs = _heading_lines(lines)
        at = 0
        if hs and hs[0][1] == 1:   # после титула: заголовок H1 и подзаголовок-абзац под ним
            at = hs[0][0] + 1
            nxt = next((i for i, _, _ in hs[1:]), len(lines))
            para = at
            while para < nxt and not lines[para].strip():
                para += 1
            while para < nxt and lines[para].strip():
                para += 1
            at = para if para > at and para < nxt else at
        return _join([lines[:at], new, lines[at:]]), {"where": "start"}
    if key in _END or not key:
        return _join([lines, new]), {"where": "end"}
    sec = find_section(content, target)
    if sec is None:
        if not (new and HEAD_RE.match(new[0].strip())):
            new = [f"## {target.strip().lstrip('#').strip()}", ""] + new
        return _join([lines, new]), {"where": "end", "created": True, "heading": target}
    i, end = sec["line"], sec["end"]
    if action == "replace":
        if new and HEAD_RE.match(new[0].strip()):
            out = _join([lines[:i], new, lines[end:]])
        else:
            out = _join([lines[:i + 1], new, lines[end:]])
    elif action == "append":
        out = _join([lines[:end], new, lines[end:]])
    else:
        out = _join([lines[:i + 1], new, lines[i + 1:]])
    return out, {"where": sec["heading"], "action": action}


def read_section(content: str, target: str) -> str | None:
    sec = find_section(content, target)
    if sec is None:
        return None
    lines = (content or "").split("\n")
    return "\n".join(lines[sec["line"]:sec["end"]]).strip()


# ================================ иллюстрации ================================

def figure_md(media_id: str, caption: str, aspect: str, style: str) -> str:
    cap = re.sub(r"[\[\]\n]+", " ", caption or "").strip() or "Иллюстрация"
    aspect = aspect if aspect in ASPECTS else "16:9"
    style = style if style in STYLES else "infographic"
    return f'![{cap}](/api/media/v/{media_id} "canvas-visual {aspect} {style}")'


def media_ids(content: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"/api/media/v/([A-Za-z0-9]{8,32})", content or "")))


# ================================ Markdown → блоки ================================

_PB = ("<!-- pagebreak -->", "\\pagebreak", "<!--pagebreak-->")
_IMG_LINE = re.compile(r'^!\[([^\]]*)\]\((\S+?)(?:\s+"([^"]*)")?\)\s*$')
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_LIST = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")


def _cells(row: str) -> list[str]:
    r = row.strip()
    if r.startswith("|"):
        r = r[1:]
    if r.endswith("|"):
        r = r[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", r)]


def parse(content: str) -> list[dict]:
    """Блоки документа: h, p, code, quote, list, table, fig, hr, pb."""
    lines = (content or "").replace("\r\n", "\n").split("\n")
    blocks: list[dict] = []
    i, n = 0, len(lines)
    while i < n:
        ln = lines[i]
        st = ln.strip()
        if not st:
            i += 1
            continue
        if _fence(st):
            mark = _fence(st)
            lang = st[3:].strip()
            code = []
            i += 1
            while i < n and _fence(lines[i]) != mark:
                code.append(lines[i])
                i += 1
            blocks.append({"t": "code", "lang": lang, "text": "\n".join(code)})
            i += 1
            continue
        if st in _PB:
            blocks.append({"t": "pb"})
            i += 1
            continue
        m = HEAD_RE.match(st)
        if m:
            blocks.append({"t": "h", "level": len(m.group(1)), "text": m.group(2).strip()})
            i += 1
            continue
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", st):
            blocks.append({"t": "hr"})
            i += 1
            continue
        im = _IMG_LINE.match(st)
        if im:
            title = (im.group(3) or "").split()
            fig = {"t": "fig", "alt": im.group(1), "src": im.group(2), "visual": bool(title and title[0] == "canvas-visual"),
                   "aspect": next((x for x in title if x in ASPECTS), "16:9"),
                   "style": next((x for x in title if x in STYLES), "")}
            blocks.append(fig)
            i += 1
            continue
        if st.startswith(">"):
            quote = []
            while i < n and lines[i].strip().startswith(">"):
                quote.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            blocks.append({"t": "quote", "blocks": parse("\n".join(quote))})
            continue
        if "|" in st and i + 1 < n and _TABLE_SEP.match(lines[i + 1]):
            head = _cells(st)
            seps = _cells(lines[i + 1])
            align = ["center" if s.startswith(":") and s.endswith(":") else "right" if s.endswith(":") else "left"
                     for s in seps]
            rows = []
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                rows.append(_cells(lines[i]))
                i += 1
            blocks.append({"t": "table", "head": head, "align": align, "rows": rows})
            continue
        if _LIST.match(ln):
            items: list[dict] = []
            ordered = bool(re.match(r"\d", _LIST.match(ln).group(2)))
            base = len(_LIST.match(ln).group(1).expandtabs(4))
            while i < n:
                lm = _LIST.match(lines[i])
                if not lines[i].strip():
                    # пустая строка внутри списка — список продолжается, если дальше пункт
                    # того же вида (маркированный ↔ нумерованный — уже новый список)
                    nx = _LIST.match(lines[i + 1]) if i + 1 < n else None
                    if nx and bool(re.match(r"\d", nx.group(2))) == ordered:
                        i += 1
                        continue
                    break
                if lm and len(lm.group(1).expandtabs(4)) <= base + 1:
                    if items and bool(re.match(r"\d", lm.group(2))) != ordered:
                        break   # сменился вид списка — начинается новый
                    items.append({"text": lm.group(3), "children": []})
                elif lm and items:
                    items[-1]["children"].append({"text": lm.group(3),
                                                  "ordered": bool(re.match(r"\d", lm.group(2)))})
                elif items and lines[i].startswith((" ", "\t")):
                    items[-1]["text"] += " " + lines[i].strip()
                else:
                    break
                i += 1
            blocks.append({"t": "list", "ordered": ordered, "items": items})
            continue
        para = [st]
        i += 1
        while i < n:
            nx = lines[i].strip()
            if (not nx or nx.startswith(("```", "~~~", ">")) or HEAD_RE.match(nx) or _IMG_LINE.match(nx)
                    or _LIST.match(lines[i]) or nx in _PB or re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", nx)
                    or ("|" in nx and i + 1 < n and _TABLE_SEP.match(lines[i + 1]))):
                break
            para.append(nx)
            i += 1
        blocks.append({"t": "p", "text": "\n".join(para)})
    return blocks


_INLINE = re.compile(
    r"(?P<code>`[^`]+`)|(?P<img>!\[[^\]]*\]\([^)\s]+\))|(?P<link>\[[^\]]+\]\([^)\s]+\))"
    r"|(?P<b>\*\*.+?\*\*|__.+?__)|(?P<s>~~.+?~~)|(?P<i>\*[^*\s][^*]*?\*|(?<![\w])_[^_\s][^_]*?_(?![\w]))")


def inline(text: str, flags: frozenset = frozenset()) -> list[tuple[str, frozenset, str]]:
    """Инлайн-разметка → [(текст, флаги {b,i,s,code,img}, ссылка)]."""
    out: list[tuple[str, frozenset, str]] = []
    pos = 0
    for m in _INLINE.finditer(text or ""):
        if m.start() > pos:
            out.append((text[pos:m.start()], flags, ""))
        tok = m.group(0)
        kind = m.lastgroup
        if kind == "code":
            out.append((tok[1:-1], flags | {"code"}, ""))
        elif kind == "img":
            mm = re.match(r"!\[([^\]]*)\]\(([^)\s]+)\)", tok)
            out.append((mm.group(1), flags | {"img"}, mm.group(2)))
        elif kind == "link":
            mm = re.match(r"\[([^\]]+)\]\(([^)\s]+)\)", tok)
            for t, f, _ in inline(mm.group(1), flags):
                out.append((t, f, mm.group(2)))
        elif kind == "b":
            out.extend(inline(tok[2:-2], flags | {"b"}))
        elif kind == "s":
            out.extend(inline(tok[2:-2], flags | {"s"}))
        else:
            out.extend(inline(tok[1:-1], flags | {"i"}))
        pos = m.end()
    if pos < len(text or ""):
        out.append((text[pos:], flags, ""))
    return out


# ================================ HTML ================================

def _safe_url(u: str) -> str:
    """Ссылка в экспорте: только http(s), mailto и якоря. Локальные пути — нет."""
    u = (u or "").strip()
    return u if re.match(r"^(https?://|#|mailto:)", u, re.I) else "#"


def _img_html(src: str, alt: str) -> str:
    """
    Картинка в экспорте — только встроенная (data:image). Любой другой адрес
    (локальный путь, http) Chromium при печати PDF пошёл бы читать с сервера —
    вместо него подпись-заглушка.
    """
    if re.match(r"^data:image/(png|jpe?g|webp|gif);base64,[A-Za-z0-9+/=]+$", src or ""):
        return f'<img src="{src}" alt="{html.escape(alt)}">'
    return f'<span class="img-missing">[изображение: {html.escape(alt or "")}]</span>'


def _inline_html(text: str, resolve=None) -> str:
    parts = []
    for t, f, link in inline(text):
        if "img" in f:
            parts.append(_img_html(resolve(link) if resolve else link, t))
            continue
        s = html.escape(t).replace("\n", "<br>")
        if "code" in f:
            s = f"<code>{s}</code>"
        if "b" in f:
            s = f"<strong>{s}</strong>"
        if "i" in f:
            s = f"<em>{s}</em>"
        if "s" in f:
            s = f"<del>{s}</del>"
        if link:
            s = f'<a href="{html.escape(_safe_url(link))}">{s}</a>'
        parts.append(s)
    return "".join(parts)


def blocks_html(blocks: list[dict], resolve=None) -> str:
    out = []
    used: dict[str, int] = {}
    for b in blocks:
        t = b["t"]
        if t == "h":
            sid = slug(b["text"])
            used[sid] = used.get(sid, 0) + 1
            if used[sid] > 1:
                sid = f"{sid}-{used[sid]}"
            out.append(f'<h{b["level"]} id="{sid}">{_inline_html(b["text"], resolve)}</h{b["level"]}>')
        elif t == "p":
            out.append(f"<p>{_inline_html(b['text'], resolve)}</p>")
        elif t == "code":
            out.append(f'<pre><code>{html.escape(b["text"])}</code></pre>')
        elif t == "quote":
            out.append(f"<blockquote>{blocks_html(b['blocks'], resolve)}</blockquote>")
        elif t == "list":
            tag = "ol" if b["ordered"] else "ul"
            items = []
            for it in b["items"]:
                sub = ""
                if it["children"]:
                    st = "ol" if it["children"][0].get("ordered") else "ul"
                    sub = f"<{st}>" + "".join(f"<li>{_inline_html(c['text'], resolve)}</li>"
                                              for c in it["children"]) + f"</{st}>"
                items.append(f"<li>{_inline_html(it['text'], resolve)}{sub}</li>")
            out.append(f"<{tag}>{''.join(items)}</{tag}>")
        elif t == "table":
            al = b["align"]

            def cell(tag, v, k):
                a = al[k] if k < len(al) else "left"
                style = f' style="text-align:{a}"' if a != "left" else ""
                return f"<{tag}{style}>{_inline_html(v, resolve)}</{tag}>"
            head = "".join(cell("th", v, k) for k, v in enumerate(b["head"]))
            rows = "".join("<tr>" + "".join(cell("td", v, k) for k, v in enumerate(r)) + "</tr>" for r in b["rows"])
            out.append(f"<table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>")
        elif t == "fig":
            src = resolve(b["src"]) if resolve else b["src"]
            cls = "canvas-visual" + (f" ar-{b['aspect'].replace(':', '-')}" if b["visual"] else "") + \
                  (f" st-{b['style']}" if b.get("style") else "")
            cap = f"<figcaption>{_inline_html(b['alt'], resolve)}</figcaption>" if b["alt"] else ""
            out.append(f'<figure class="{cls}">{_img_html(src, b["alt"])}{cap}</figure>')
        elif t == "hr":
            out.append("<hr>")
        elif t == "pb":
            out.append('<div class="page-break"></div>')
    return "\n".join(out)


def css_string(text: str, limit: int = 90) -> str:
    """Текст для content: "…" в CSS: всё, кроме букв, цифр и безопасной пунктуации, — \\HEX."""
    out = []
    for ch in (text or "")[:limit]:
        out.append(ch if (ch.isalnum() or ch in " .,:;!?()«»—–-_№%+=") else "\\%06X" % ord(ch))
    return "".join(out)


def print_css(title: str) -> str:
    t = css_string(title)
    return f"""
@page {{ size: A4; margin: 20mm 18mm 22mm 18mm;
  @top-center {{ content: "{t}"; font: 8.5pt "Inter", Arial, "DejaVu Sans", sans-serif; color: #8a909c; }}
  @bottom-center {{ content: counter(page) " / " counter(pages); font: 8.5pt "Inter", Arial, "DejaVu Sans", sans-serif;
    color: #8a909c; }} }}
@page :first {{ @top-center {{ content: none; }} }}
@media print {{
  html, body {{ background: #fff; }}
  .doc-page {{ max-width: none; padding: 0; margin: 0; box-shadow: none; background: transparent; }}
  .doc-page h1, .doc-page h2, .doc-page h3 {{ break-after: avoid; page-break-after: avoid; }}
  .doc-page table, .doc-page pre, .doc-page blockquote {{ break-inside: avoid; }}
  .doc-page .page-break {{ break-after: page; page-break-after: always; }}
  .doc-page.tpl-gdd > h1:first-child {{ -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
  .doc-page figure.canvas-visual.st-dark_aesthetic {{ -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
}}
body {{ margin: 0; }}
@media screen {{ body {{ background: #eef0f4; }} .doc-page {{ margin: 24px auto; box-shadow: 0 2px 18px rgba(0,0,0,.12); }} }}
"""


def render_html(content: str, title: str, template: str, images: dict | None = None) -> str:
    """Самодостаточный HTML документа: стили шаблона + печать, картинки — data URI."""
    images = images or {}

    def resolve(src: str) -> str:
        m = _VAULT_SRC.match(src or "")
        return images.get(m.group(1), src) if m else src
    css = CSS_PATH.read_text(encoding="utf-8") if CSS_PATH.exists() else ""
    body = blocks_html(parse(content), resolve)
    tpl = norm_template(template)
    return (f'<!doctype html>\n<html lang="ru"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            # Ничего извне: ни файлов сервера, ни сети — только встроенные картинки и стили.
            f'<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src data:; '
            f'style-src \'unsafe-inline\'; font-src data:">'
            f"<title>{html.escape(title or 'Документ')}</title><style>{css}{print_css(title)}</style></head>"
            f'<body><article class="doc-page tpl-{tpl}">\n{body}\n</article></body></html>\n')


# ================================ PDF ================================

def find_chrome(preferred: str = "") -> str | None:
    """Chromium/Chrome для печати PDF: путь из «Подключения», системный, Playwright."""
    preferred = (preferred or "").strip()
    if preferred and os.path.exists(preferred):
        return preferred
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome"):
        p = shutil.which(name)
        if p:
            return p
    pats = [os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome"),
            "/opt/pw-browsers/chromium-*/chrome-linux*/chrome",
            os.path.expanduser("~/.cache/ms-playwright/chromium_headless_shell-*/chrome-linux*/headless_shell")]
    for pat in pats:
        hits = sorted(glob.glob(pat))
        if hits:
            return hits[-1]
    return None


def html_to_pdf(doc_html: str, timeout: int = 120, chrome_path: str = "") -> tuple[bytes | None, str]:
    """HTML → PDF: Chromium (лучшее), WeasyPrint. (None, причина) — путей нет."""
    chrome = find_chrome(chrome_path)
    if chrome:
        # Короткий путь: Chromium держит unix-сокеты в TMPDIR, а у них предел ~108
        # символов — с длинным TMPDIR он падает, не напечатав ничего.
        short = "/tmp" if os.path.isdir("/tmp") and os.access("/tmp", os.W_OK) else None
        with tempfile.TemporaryDirectory(prefix="te-pdf-", dir=short) as tmp:
            src = os.path.join(tmp, "doc.html")
            out = os.path.join(tmp, "doc.pdf")
            pathlib.Path(src).write_text(doc_html, encoding="utf-8")
            args = [chrome, "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                    "--host-resolver-rules=MAP * ~NOTFOUND", "--disable-background-networking",
                    "--no-first-run", "--no-default-browser-check", "--hide-scrollbars", "--no-pdf-header-footer",
                    "--run-all-compositor-stages-before-draw", "--virtual-time-budget=8000",
                    f"--user-data-dir={os.path.join(tmp, 'profile')}", f"--print-to-pdf={out}",
                    pathlib.Path(src).as_uri()]
            try:
                subprocess.run(args, capture_output=True, timeout=timeout, check=False,
                               env={**os.environ, "TMPDIR": tmp})
            except (OSError, subprocess.TimeoutExpired):
                pass
            if os.path.exists(out) and os.path.getsize(out) > 0:
                return pathlib.Path(out).read_bytes(), "chromium"
    try:
        from weasyprint import HTML  # type: ignore

        return HTML(string=doc_html).write_pdf(), "weasyprint"
    except Exception:  # noqa: BLE001 — не установлен или не справился
        pass
    return None, "Нет Chromium/Chrome для печати PDF"


# ================================ DOCX ================================

_XML_BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def _xml(text: str) -> str:
    return _XML_BAD.sub("", text or "")


def _docx_runs(par, text: str, images: dict | None = None) -> None:
    from docx.shared import Pt, RGBColor

    for t, f, link in inline(_xml(text)):
        if "img" in f:
            continue
        run = par.add_run(t)
        run.bold = "b" in f or None
        run.italic = "i" in f or None
        if "s" in f:
            run.font.strike = True
        if "code" in f:
            run.font.name = "Consolas"
            run.font.size = Pt(9.5)
        if link:
            run.font.color.rgb = RGBColor(0x3A, 0x55, 0xC4)
            run.underline = True


def render_docx(content: str, title: str, images: dict | None = None) -> bytes:
    """Markdown → .docx со стилями Word: заголовки, списки, таблицы, рисунки, код, цитаты."""
    import docx
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt

    images = images or {}
    doc = docx.Document()
    for s in doc.sections:   # A4, поля 2 см
        s.page_height, s.page_width = Cm(29.7), Cm(21.0)
        s.left_margin = s.right_margin = s.top_margin = s.bottom_margin = Cm(2)
    doc.styles["Normal"].font.size = Pt(11)
    blocks = parse(content)
    if title and not (blocks and blocks[0]["t"] == "h" and blocks[0]["level"] == 1):
        doc.add_heading(_xml(title), level=0)

    def add_blocks(bl: list[dict], quote: bool = False) -> None:
        for b in bl:
            t = b["t"]
            if t == "h":
                doc.add_heading(_xml(re.sub(r"[*_`]", "", b["text"])), level=0 if b["level"] == 1 else min(b["level"] - 1, 4))
            elif t == "p":
                par = doc.add_paragraph(style="Quote" if quote and "Quote" in doc.styles else None)
                _docx_runs(par, b["text"])
            elif t == "code":
                par = doc.add_paragraph()
                run = par.add_run(_xml(b["text"]))
                run.font.name = "Consolas"
                run.font.size = Pt(9)
            elif t == "quote":
                add_blocks(b["blocks"], quote=True)
            elif t == "list":
                style = "List Number" if b["ordered"] else "List Bullet"
                for it in b["items"]:
                    _docx_runs(doc.add_paragraph(style=style), it["text"])
                    for c in it["children"]:
                        sub = ("List Number 2" if c.get("ordered") else "List Bullet 2")
                        _docx_runs(doc.add_paragraph(style=sub if sub in doc.styles else style), c["text"])
            elif t == "table":
                cols = max([len(b["head"])] + [len(r) for r in b["rows"]])
                table = doc.add_table(rows=1 + len(b["rows"]), cols=cols)
                table.style = "Table Grid"
                for k in range(cols):
                    cell = table.rows[0].cells[k]
                    cell.text = ""
                    _docx_runs(cell.paragraphs[0], b["head"][k] if k < len(b["head"]) else "")
                    for run in cell.paragraphs[0].runs:
                        run.bold = True
                for r, row in enumerate(b["rows"], start=1):
                    for k in range(cols):
                        cell = table.rows[r].cells[k]
                        cell.text = ""
                        _docx_runs(cell.paragraphs[0], row[k] if k < len(row) else "")
                doc.add_paragraph()
            elif t == "fig":
                m = _VAULT_SRC.match(b["src"] or "")
                data = images.get(m.group(1)) if m else None
                if data and data.startswith("data:"):
                    raw = base64.b64decode(data.split(",", 1)[1])
                    try:
                        doc.add_picture(io.BytesIO(raw), width=Cm(15 if b.get("aspect") != "1:1" else 10))
                        doc.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
                    except Exception:  # noqa: BLE001 — формат картинки Word не понял
                        doc.add_paragraph(f"[Рисунок: {b['alt']}]")
                if b["alt"]:
                    cap = doc.add_paragraph(style="Caption" if "Caption" in doc.styles else None)
                    _docx_runs(cap, b["alt"])
                    cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
            elif t == "hr":
                doc.add_paragraph("―" * 20).alignment = WD_ALIGN_PARAGRAPH.CENTER
            elif t == "pb":
                doc.add_page_break()

    add_blocks(blocks)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ================================ картинки документа ================================

async def load_images(db, content: str, session_id: int | None) -> dict:
    """Иллюстрации Vault этого чата → data URI (для HTML/PDF/DOCX)."""
    from backend import models

    out = {}
    for mid in media_ids(content):
        item = await db.get(models.MediaItem, mid)
        if item is None or not session_id or item.session_id != session_id or not item.path \
                or not os.path.exists(item.path) or not (item.mime or "").startswith("image/"):
            continue
        raw = pathlib.Path(item.path).read_bytes()
        out[mid] = f"data:{item.mime};base64," + base64.b64encode(raw).decode()
    return out


# ================================ контекст для модели ================================

def outline_text(content: str) -> str:
    return "\n".join("  " * (s["level"] - 1) + f"- {s['heading']} ({s['chars']} симв.)" for s in outline(content)) \
        or "(заголовков нет)"


SEEN_LIMIT = 200000


def text_hash(text: str) -> str:
    import hashlib

    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:20]


def mark_seen(meta: dict | None, content: str) -> dict:
    """Запомнить текст, который модель видит (или сама написала): следующий ход покажет только чужие правки."""
    m = dict(meta or {})
    m["seen"] = content if len(content or "") <= SEEN_LIMIT else None
    m["seen_hash"] = text_hash(content)
    return m


def context_note(canvas, meta_or_seen=None, tools: bool = True) -> str:
    """
    Что модель знает об открытом документе в этом ходе: id, тип, оглавление,
    правки пользователя с прошлого показа (diff) и сам текст (или его начало).
    """
    content = canvas.content or ""
    meta = canvas.meta if isinstance(getattr(canvas, "meta", None), dict) else {}
    if isinstance(meta_or_seen, dict):
        seen, seen_hash = meta_or_seen.get("seen"), meta_or_seen.get("seen_hash")
    else:
        seen, seen_hash = meta_or_seen, None
    how = ("Меняй документ инструментами canvas_* (точечно, по разделам), а не переписывай его в чат; в чат — "
           "коротко, что сделано." if tools else
           "Инструменты документа в этом ходе выключены — если нужно изменить документ, предложи текст в чате.")
    parts = [f"[Canvas Studio] Рядом с чатом открыт документ #{canvas.id} «{canvas.title}» "
             f"(тип {getattr(canvas, 'doc_type', None) or 'markdown'}, шаблон {meta.get('template') or 'minimal'}, "
             f"версия {getattr(canvas, 'version', 1) or 1}, {len(content)} симв.). Пользователь видит его справа и "
             "может править сам. " + how,
             "Оглавление:\n" + outline_text(content)]
    if seen is None and seen_hash and seen_hash != text_hash(content):
        parts.append("Пользователь изменил документ с прошлого хода (документ большой — diff не показан).")
    if seen is not None and seen != content:
        diff = "\n".join(difflib.unified_diff(seen.split("\n"), content.split("\n"), "было", "стало", n=1, lineterm=""))
        if diff:
            parts.append("Пользователь изменил документ с прошлого хода (diff):\n" + diff[:4000]
                         + ("\n…(diff обрезан)" if len(diff) > 4000 else ""))
    if len(content) <= CONTEXT_LIMIT:
        parts.append("Текущий текст документа:\n<<<DOC\n" + content + "\nDOC>>>")
    else:
        parts.append(f"Документ большой — ниже начало ({CONTEXT_LIMIT} симв.); нужный раздел читай "
                     "инструментом canvas_read.\n<<<DOC\n" + content[:CONTEXT_LIMIT] + "\n…DOC>>>")
    return "\n\n".join(parts)
