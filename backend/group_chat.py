"""
Логика групповых чатов (несколько персонажей в одном чате).

Гибридная очередь ответов (выбор пользователя):
  * если в реплике УПОМЯНУТО имя персонажа — отвечает он;
  * иначе, если включён «режиссёр» — модель решает, кто уместно ответит;
  * иначе — по кругу (round-robin) следующий после последнего говорившего.

Контекст для каждого персонажа собирается так, чтобы он отвечал ТОЛЬКО за себя,
видя реплики остальных как обычный диалог с подписями имён.
"""
import re

from sqlalchemy import select

from backend.horae_memory import (
    _load_horae_records,
    _load_persona_and_note,
    _render_character_block,
    _render_horae_block,
    _render_persona_block,
    _scan_text_for_triggers,
)
from backend.llm_gateway import complete
from backend.models import Character, GroupMember, Message


def _lev(a: str, b: str) -> int:
    """Расстояние Левенштейна (для устойчивости к опечаткам в именах)."""
    if a == b:
        return 0
    if not a or not b:
        return len(a) or len(b)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _tokens(text: str) -> list[str]:
    """Слова текста в нижнем регистре (юникод — кириллица тоже)."""
    return re.findall(r"[^\W\d_]+", (text or "").lower(), re.UNICODE)


def _word_in_tokens(word: str, toks: list[str]) -> bool:
    """Одно имя-слово встретилось среди токенов (точно/склонение/опечатка)."""
    word = word.lower().strip()
    if not word:
        return False
    if word in toks:
        return True
    stem = word[:-1] if len(word) >= 5 else word  # окончание в склонении меняется
    for t in toks:
        if len(t) >= len(word) and t.startswith(word):   # «хорхе» ⊂ «хорхе»/«хорхето»
            return True
        if len(word) >= 5 and t.startswith(stem) and abs(len(t) - len(word)) <= 3:
            return True
        if len(word) >= 5 and _lev(t, word) <= 1:        # опечатка
            return True
    return False


def name_in_text(name: str, text: str) -> bool:
    """
    Упомянут ли персонаж в тексте — УМНО, а не побуквенно:
      * полное имя целиком — как подстрока (напр. «Хорхе Диас»);
      * ЛЮБАЯ значимая часть составного имени (≥3 букв): «Хорхе» или «Диас»
        вызывают «Хорхе Диас» — не нужно писать имя полностью;
      * склонения (Джеми → Джемику): токен начинается с основы имени;
      * опечатки: расстояние Левенштейна ≤1 для слов от 5 букв.
    """
    name = (name or "").lower().strip()
    if not name:
        return False
    low = (text or "").lower()
    toks = _tokens(text)
    if " " in name:
        if name in low:  # полное составное имя целиком
            return True
        # Иначе — по значимым частям (имя/фамилия), короткие «служебные» слова пропускаем.
        for part in name.split():
            if len(part) >= 3 and _word_in_tokens(part, toks):
                return True
        return False
    return _word_in_tokens(name, toks)


async def load_members(db, session_id: int) -> list:
    """
    Список персонажей группового чата — БЕЗ дублей и в стабильном порядке добавления
    (по GroupMember.id). Дедуп на чтении лечит уже испорченные данные (повторные
    строки group_members), чтобы участники не двоились в шапке и в очереди ответов.
    """
    rows = (
        await db.execute(
            select(Character)
            .join(GroupMember, GroupMember.character_id == Character.id)
            .where(GroupMember.session_id == session_id)
            .order_by(GroupMember.id)
        )
    ).scalars().all()
    seen: set[int] = set()
    members: list = []
    for c in rows:
        if c.id not in seen:
            seen.add(c.id)
            members.append(c)
    return members


async def dedupe_members(db, session_id: int) -> int:
    """
    Самолечение данных: удалить повторяющиеся строки group_members (оставить по одной
    на персонажа, самую раннюю). Возвращает число удалённых. Вызывается при показе
    списка групп, поэтому испорченные группы чинятся при первом открытии приложения.
    """
    rows = (
        await db.execute(
            select(GroupMember)
            .where(GroupMember.session_id == session_id)
            .order_by(GroupMember.id)
        )
    ).scalars().all()
    seen: set[int] = set()
    removed = 0
    for gm in rows:
        if gm.character_id in seen:
            await db.delete(gm)
            removed += 1
        else:
            seen.add(gm.character_id)
    if removed:
        await db.commit()
    return removed


def mentioned_responders(user_text: str, members: list) -> list:
    """Персонажи, чьё имя УМНО встретилось в реплике (склонения, опечатки)."""
    return [m for m in members if m.name and name_in_text(m.name, user_text)]


# Режиссёрские команды в реплике: +Имя (вызвать, порядок = порядок ответа),
# -Имя (исключить). Имя — часть/склонение (Хорхе → «Хорхе Диас»). Знак должен
# стоять у границы слова, за ним буква (чтобы «+1», «5-7» не считались командой).
_DIRECTIVE_RE = __import__("re").compile(
    r"(?<![^\s\[(«\"'])([+\-])([А-Яа-яЁёA-Za-z][\wА-Яа-яЁё'’-]{1,})"
)


def _resolve_member(word: str, members: list):
    """Найти персонажа по слову-команде (частичное/склонение), длинные имена — первыми."""
    for m in sorted(members, key=lambda x: -len(x.name or "")):
        if m.name and name_in_text(m.name, word):
            return m
    return None


def parse_director_directives(text: str, members: list):
    """
    Разбирает режиссёрские команды в реплике пользователя.

    Возвращает (forced, excluded, cleaned):
      * forced   — персонажи из +Имя В ПОРЯДКЕ упоминания (кто отвечает и в какой
                   очерёдности); дубли убраны;
      * excluded — персонажи из -Имя (не дают отвечать в этом ходу);
      * cleaned  — текст БЕЗ команд (то, что увидит модель как реплику).
    Команды, не сопоставленные ни с одним персонажем, НЕ трогаем (это обычный текст,
    например реплика с тире).
    """
    forced: list = []
    excluded: list = []

    def _repl(mm):
        sign, word = mm.group(1), mm.group(2)
        m = _resolve_member(word, members)
        if not m:
            return mm.group(0)  # не персонаж — оставляем как есть (обычный текст)
        if sign == "+":
            if m not in forced:
                forced.append(m)
        else:
            if m not in excluded:
                excluded.append(m)
        return ""  # команду вырезаем из текста для модели

    cleaned = _DIRECTIVE_RE.sub(_repl, text or "")
    # Подчищаем осевшие пустые скобки/лишние пробелы от вырезанных команд.
    import re as _re
    cleaned = _re.sub(r"\[\s*[,;]*\s*\]", "", cleaned)
    cleaned = _re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return forced, excluded, cleaned


def round_robin_next(members: list, last_speaker_name: str | None) -> list:
    """Следующий персонаж по кругу после последнего говорившего."""
    if not members:
        return []
    names = [m.name for m in members]
    if last_speaker_name in names:
        idx = (names.index(last_speaker_name) + 1) % len(members)
        return [members[idx]]
    return [members[0]]


def _match_names(members: list, text: str) -> list:
    """Найти персонажей, чьи имена встретились в тексте (ответе режиссёра).

    Длинные имена проверяем раньше, чтобы «Bot редактор» не перекрывался «Bot»;
    результат упорядочиваем по позиции имени в тексте (кого режиссёр назвал первым).
    Распознавание умное (склонения/опечатки — как в name_in_text).
    """
    low = (text or "").lower()
    picked: list = []
    for m in sorted(members, key=lambda x: -len(x.name or "")):
        if m.name and name_in_text(m.name, text) and m not in picked:
            picked.append(m)
    picked.sort(key=lambda m: low.find((m.name or "").lower()) if (m.name or "").lower() in low else 9999)
    return picked


async def director_pick(
    members: list, transcript: str, connection: dict, params=None, last_user: str = ""
) -> list:
    """
    ИИ-режиссёр решает, кто ответит следующим (1-2 персонажа). Возвращает [] если
    выбрать не удалось (модель промолчала/ошиблась/заблокирована) — тогда вызывающий
    делает round-robin, чтобы КТО-ТО всегда ответил (без этого чат «зависал»).

    Важно: раньше был `complete(..., None, ...)` без params — служебный вызов шёл
    БЕЗ снятия фильтров, и на «остром» контексте Gemini возвращал пустоту, а режиссёр
    молча выбирал первого. Теперь передаём params (фильтры сняты) + низкую температуру.

    ЭКОНОМИЯ: раньше режиссёру уходил ВЕСЬ транскрипт чата — то есть на каждый ход
    группы шёл второй полноразмерный запрос ради одного слова («кто следующий»).
    В длинном чате это удваивало расход. Для выбора отвечающего нужен только хвост
    диалога, поэтому транскрипт обрезаем (DIRECTOR_TRANSCRIPT_CHARS).
    """
    if not members:
        return []
    numbered = "\n".join(f"{i + 1}. {m.name}" for i, m in enumerate(members))
    system = (
        "Ты — РЕЖИССЁР групповой ролевой сцены. Реши, кто из персонажей заговорит "
        "СЛЕДУЮЩИМ, чтобы сцена шла живо и естественно.\n"
        "Персонажи:\n" + numbered + "\n\n"
        "Правила:\n"
        "— Отвечает тот, к кому обратились/кого назвали, или кому логичнее реагировать "
        "на последнюю реплику.\n"
        "— Обычно ОДИН персонаж; двоих (через запятую) — только если реплика явно к обоим.\n"
        "— Не выбирай того, кто только что говорил, если в этом нет смысла.\n"
        "— Ответь ТОЛЬКО именем персонажа из списка. Без пояснений, кавычек и лишних слов."
    )
    # Берём только ХВОСТ диалога — по нему и решается, кто заговорит следующим.
    from backend.config import settings

    limit = settings.DIRECTOR_TRANSCRIPT_CHARS
    user = transcript
    if limit and limit > 0 and len(user) > limit:
        user = "[…начало диалога опущено…]\n" + user[-limit:]
    if last_user:
        user += f"\n\n[Последняя реплика пользователя]: {last_user}\nКто ответит следующим?"
    # Низкая температура и умеренный лимит — решение должно быть коротким и стабильным.
    dparams = params.model_copy(update={"temperature": 0.2, "max_tokens": 256}) if params else None
    try:
        out = await complete(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            dparams,
            connection,
            kind="director",
        )
    except Exception:  # noqa: BLE001 — пустой/ошибочный ответ режиссёра не должен ронять ход
        return []
    if "никто" in out.lower() or "none" in out.lower():
        return []
    return _match_names(members, out)[:2]


async def build_group_messages(
    db, session, target_character, token_budget: int, send_avatars: bool = False,
    knowledge_chars: int | None = None, params=None, **_legacy,
) -> list[dict]:
    """Собирает messages, чтобы target_character ответил как он сам, видя весь диалог.

    ВАЖНО (экономия): token_budget здесь раньше ПРИНИМАЛСЯ, но не применялся —
    в групповой чат уходил ВЕСЬ транскрипт целиком, сколько бы он ни весил, и
    настройка «Окно контекста» на группы просто не действовала. А платится это
    умножением: за один ход отвечают несколько персонажей, и каждому уходит
    полный контекст отдельным запросом. Теперь бюджет соблюдается.
    """
    members = await load_members(db, session.id)
    member_names = [c.name for c in members] or [target_character.name]

    msgs = (
        await db.execute(
            select(Message).where(Message.session_id == session.id).order_by(Message.id)
        )
    ).scalars().all()

    records = await _load_horae_records(db, session.id, target_character.id)
    persona, author_note = await _load_persona_and_note(db, session)
    persona_name = persona["name"] if persona and persona.get("name") else "Пользователь"

    recent_text = " ".join(m.content for m in msgs[-6:] if m.content)
    activated = _scan_text_for_triggers(recent_text, records)

    char_dict = {
        "name": target_character.name,
        "description": target_character.description,
        "personality": target_character.personality,
        "scenario": target_character.scenario,
        "system_prompt": target_character.system_prompt,
        "mes_example": getattr(target_character, "mes_example", "") or "",
    }
    char_block = _render_character_block(char_dict)
    others = [n for n in member_names if n != target_character.name]
    # Только техническая часть очерёдности: чей сейчас ход и что нельзя говорить за
    # других. Указания «в характере» здесь намеренно НЕТ — как себя вести, задаёт
    # карточка персонажа, а не приложение (см. BEHAVIOR_GUIDE).
    group_instr = (
        "[Групповой чат] Участники: " + ", ".join(member_names) + ". Ты — "
        + target_character.name + ". Отвечай ТОЛЬКО как " + target_character.name
        + ", одной репликой. Не пиши реплики за других персонажей ("
        + ", ".join(others) + ")."
    )
    # Общая «сцена» группы (сеттинг ролевой) — влияет на всех участников.
    scene = (session.scenario or "").strip()
    scene_block = f"[Сцена] {scene}" if scene else ""
    from backend.horae_memory import BEHAVIOR_GUIDE
    horae_parts = await _group_horae(db, session, target_character, msgs)
    horae_rules = horae_parts.rules if horae_parts is not None and not horae_parts.rules_in_tail else ""
    from backend import user_memory

    about_user = await user_memory.prompt_block(db, session)
    system = "\n\n".join(
        p for p in [char_block, _render_persona_block(persona), about_user, scene_block, group_instr,
                    _render_horae_block(activated), BEHAVIOR_GUIDE, horae_rules] if p
    )

    # Общий чат (2.27.0): у каждой реплики человека — свой автор.
    from backend import messenger
    authors = await messenger.author_labels(db, session)
    lines = []
    for m in msgs:
        if m.role == "file":
            continue   # плашка экспорта документа — не реплика
        if m.role == "user":
            # Реплики пользователя очищаем от режиссёрских команд (+Имя/-Имя) —
            # модель их не должна видеть как часть роль-плея (в чате они остаются).
            _, _, ctext = parse_director_directives(m.content or "", members)
            lines.append(f"{authors.get(m.author_id) or persona_name}: {ctext}")
        else:
            lines.append(f"{m.speaker_name or target_character.name}: {m.content}")
    # Файлы реплик весят для модели по-настоящему (голосовое на минуту ≈ 2 тыс.
    # токенов, видео — десятки тысяч): их вес входит в бюджет транскрипта, а
    # модель получает файлы только тех реплик, что в него вошли.
    from backend.media_refs import block_tokens, placeholder

    # Файлам — не больше половины бюджета (от свежих к старым), как в личном
    # чате: иначе одно тяжёлое видео вытеснило бы из транскрипта десятки реплик.
    # Файлы ПОСЛЕДНЕЙ реплики пользователя идут всегда (как файлы реплики в
    # личном чате): в долю не входят.
    newest_user = next((m.id for m in reversed(msgs) if m.role == "user"), None)
    file_costs = [0] * len(msgs)
    media_left = token_budget // 2 if token_budget and token_budget > 0 else None
    skip_files: set[int] = set()
    old_files: set[int] = set()
    # Окно файлов (настройка «Файлы из последних сообщений»): файлы только у
    # window сообщений перед последней репликой пользователя, у старших — пометка.
    from backend.horae_memory import resolve_files_window

    window = resolve_files_window(params)
    newest_idx = next((i for i in range(len(msgs) - 1, -1, -1) if msgs[i].id == newest_user), len(msgs))
    for idx in range(len(msgs) - 1, -1, -1):
        m = msgs[idx]
        if m.role != "user" or m.id == newest_user:
            continue
        if window >= 0 and idx < newest_idx - window:
            if m.attachments:
                old_files.add(m.id)
            continue
        cost = sum(block_tokens(ph) or 0 for ph in (placeholder(a) for a in (m.attachments or []))
                   if ph is not None)
        if media_left is not None and cost > media_left:
            skip_files.add(m.id)
            continue
        if media_left is not None:
            media_left -= cost
        file_costs[idx] = cost
    start = _transcript_start(lines, system, token_budget, file_costs)
    transcript = _fit_transcript(lines, system, token_budget, start=start)

    messages: list[dict] = [{"role": "system", "content": system}]
    if send_avatars:
        from backend.horae_memory import _avatar_messages
        messages.extend(
            _avatar_messages(
                {"name": target_character.name}, target_character.avatar_path, (persona or {}).get("avatar")
            )
        )
    # База знаний чата — справочник, ДО диалога и явно отделён (не вытесняет чат).
    from backend.horae_memory import knowledge_block
    from backend.knowledge import build_knowledge
    kb_text, kb_media = await build_knowledge(db, session.id, knowledge_chars)
    messages.extend(knowledge_block(kb_text, kb_media))
    if author_note and author_note.strip():
        messages.append({"role": "system", "content": f"[Author's Note]\n{author_note.strip()}"})
    # Факты из давней части группы (слой 3 памяти Horae). Фоновая сводка
    # извлекает их и из групп, и без этого места группа их копила, но не вспоминала.
    recalled_block = await _group_recalled(db, session, msgs)
    if recalled_block:
        messages.append({"role": "system", "content": recalled_block})
    # Horae State Engine: состояние сюжета (и правила, если они в хвосте).
    if horae_parts is not None:
        if horae_parts.state_block.strip():
            messages.append({"role": "system", "content": horae_parts.state_block.strip()})
        if horae_parts.rules and horae_parts.rules_in_tail:
            messages.append({"role": "system", "content": horae_parts.rules})
    # Якорь характера + post-history перед ответом (личность не «плывёт»).
    from backend.horae_memory import _render_char_anchor
    messages.append({"role": "system", "content": _render_char_anchor(char_dict)})
    phi = (getattr(target_character, "post_history_instructions", "") or "").strip()
    if phi:
        messages.append({"role": "system", "content": phi})
    # Глобальные инструкции обхода — общие для всех персонажей, поверх карточки.
    from backend.safety_policy import load_global_instructions

    gi = await load_global_instructions(db)
    if gi:
        messages.append({"role": "system", "content": gi})
    if horae_parts is not None and horae_parts.reminder:
        messages.append({"role": "system", "content": horae_parts.reminder})

    # ВЛОЖЕНИЯ пользователя (аудио/фото/видео/документы). Раньше в групповом чате
    # транскрипт был ЧИСТО ТЕКСТОВЫМ — файлы в модель не уходили вовсе, и персонаж
    # не мог «услышать» голосовое / «увидеть» фото (отвечал по кругу, игнорируя их).
    # Теперь свежие вложения прикладываем к финальной реплике как мультимодал.
    user_content: list = [{"type": "text", "text": transcript + f"\n\n{target_character.name}:"}]
    from backend.horae_memory import files_window_note

    att_blocks = _collect_user_attachments(msgs[start:], skip=skip_files, old=old_files,
                                           old_note=files_window_note(window))
    # Хранилище файлов для модели не работает — файлы сверх лимита «целиком»
    # заранее становятся пометкой (их вес не нужен транскрипту).
    try:
        from backend import media_refs
        from backend.settings_service import get_connection

        route = media_refs.route_for(params, await get_connection(db))
        att_blocks = media_refs.prune_unsendable(
            [{"role": "user", "content": att_blocks}], route)[0]["content"]
    except Exception:  # noqa: BLE001 — отбор файлов не роняет ход
        import logging

        logging.getLogger("aichat.media").exception("Отбор файлов группы не удался")
    if att_blocks:
        user_content = [{"type": "text", "text": transcript}] + att_blocks + [
            {"type": "text", "text": (
                "[⬆ Выше — файлы, приложенные пользователем к его сообщениям в этом чате "
                "(аудио — прослушай, фото/видео — рассмотри). Учитывай их содержимое, "
                "отвечая по последней просьбе.]"
            )},
            {"type": "text", "text": f"{target_character.name}:"},
        ]
    messages.append({"role": "user", "content": user_content})
    return messages


async def _group_horae(db, session, target_character, msgs):
    """
    Блоки Horae для реплики персонажа группы. Вспоминание событий здесь не
    ищет по своим сообщениям: транскрипт группы идёт целиком (режется только
    бюджетом), и почти всё, что нашлось бы, модель и так видит, — остаются
    перенесённые из прошлого чата воспоминания. Сбой — ход без Horae.
    """
    try:
        from backend import horae_engine
        from backend.settings_service import get_connection

        last_user = next((m.content for m in reversed(msgs) if m.role == "user"), "") or ""
        return await horae_engine.context_parts(
            db, session, target_character, user_message=last_user,
            connection=await get_connection(db), history_ids=[m.id for m in msgs],
            snapshot_upto=await horae_engine.snapshot_pointer(db, session.id),
        )
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger("aichat.horae").exception("Horae группы %s не собрался", session.id)
        return None


async def _group_recalled(db, session, msgs) -> str:
    """
    Блок фактов памяти, похожих на последние реплики группы. Пусто — нет блока.

    Активного окна у группы нет (транскрипт режется бюджетом, см. _fit_transcript),
    поэтому факты последних DEFAULT_WINDOW сообщений не берём — они и так в
    транскрипте дословно. Любой сбой памяти ход группы не роняет.
    """
    try:
        from backend import horae_recall
        from backend.models import AppSetting
        from backend.settings_service import get_connection

        ui_row = await db.get(AppSetting, "ui")
        ui = ui_row.value if ui_row and isinstance(ui_row.value, dict) else {}
        if ui.get("horae_facts") is False or not msgs:
            return ""
        # Запрос — свежая реплика; две перед ней — только хвост для понимания.
        # Слитые в один текст, они вспоминали факты по одним именам героев,
        # которые в групповой сцене звучат в каждой реплике (см.
        # horae_recall.lexical_similarities).
        context = "\n".join((m.content or "") for m in reversed(msgs[-3:-1]))
        window = msgs[-horae_recall.DEFAULT_WINDOW:]
        facts = await horae_recall.recall(
            db, session.id, msgs[-1].content or "", await get_connection(db),
            newest_id=msgs[-1].id, exclude_from_id=window[0].id, context=context,
        )
        return horae_recall.render_recalled(facts)
    except Exception:  # noqa: BLE001 — память не должна ронять ход группы
        import logging

        logging.getLogger("aichat.horae").exception("Память группы %s не собралась", session.id)
        return ""


def _transcript_start(lines: list[str], system: str, token_budget: int,
                      extra: list[int] | None = None) -> int:
    """
    С какой строки транскрипт группы влезает в бюджет (0 — целиком).
    :param extra: добавочный вес строк (файлы реплик), по индексам lines.
    """
    from backend.horae_memory import estimate_tokens, stable_trim_start

    if not token_budget or token_budget <= 0:
        return 0
    costs = [estimate_tokens(ln) + ((extra[i] if extra and i < len(extra) else 0))
             for i, ln in enumerate(lines)]
    return stable_trim_start(costs, token_budget, reserved=estimate_tokens(system))


def _fit_transcript(lines: list[str], system: str, token_budget: int, start: int | None = None) -> str:
    """
    Обрезает транскрипт группы под бюджет контекста — с конца (свежее важнее).

    Граница обрезки квантуется по ступеням (stable_trim_start), как и в личном
    чате: тогда начало запроса не сдвигается от хода к ходу и попадает в кэш
    промпта провайдера (скидка 75–90% на вход). Что выпало — не теряется: суть
    старых событий держит авто-сводка сюжета.
    """
    if start is None:
        start = _transcript_start(lines, system, token_budget)
    if start <= 0:
        return "\n".join(lines)
    return "\n".join(
        ["[…начало диалога опущено, его суть — в блоке памяти выше…]"] + lines[start:]
    )


def _collect_user_attachments(msgs, skip: set | None = None, old: set | None = None,
                              old_note: str = "") -> list[dict]:
    """
    Файлы из реплик ПОЛЬЗОВАТЕЛЯ группового чата, вошедших в транскрипт
    (хронологически), — подписи с именем и заготовки (media_refs.placeholder).
    Ссылкой, целиком или пометкой их сделает stream_completion; данные здесь
    не читаются.

    В группе эти блоки уходят КАЖДОМУ отвечающему персонажу отдельным запросом —
    со ссылками это дёшево для сети, а целиком их ограничивает INLINE_FILES_MB.
    """
    from backend.media_refs import MARK, placeholder

    user_msgs = [m for m in msgs if m.role == "user"]
    if not user_msgs:
        return []
    skip = skip or set()
    old = old or set()
    kinds = {"image": "изображение", "video": "видео", "audio": "аудио", "pdf": "документ"}
    from backend.horae_memory import NOTE_MEDIA_WINDOW

    blocks: list[dict] = []
    newest_id = user_msgs[-1].id
    from backend import media_vault
    from backend.media_refs import ref_block

    for m in user_msgs:  # хронологический порядок
        for a in (m.attachments or []):
            if media_vault.is_vault(a):
                # Media Vault (2.32.0): последняя реплика — ссылкой, старые — тегом.
                if m.id == newest_id and a.get("uri"):
                    blocks.append({"type": "text", "text": f"[Файл в ПОСЛЕДНЕМ сообщении: «{a.get('name') or 'файл'}» — "
                                                           f"{kinds.get(a.get('type'), 'файл')}]"})
                    blocks.append(ref_block(a["uri"], a.get("mime") or "video/mp4"))
                else:
                    blocks.append({"type": "text", "text": media_vault.vault_tag(a)})
                continue
            # Файлы последней реплики — «отвечаемые» (priority 2): идут всегда.
            ph = placeholder(a, priority=2 if m.id == newest_id else 0)
            if ph is None:
                continue
            te = ph[MARK]
            where = "в ПОСЛЕДНЕМ сообщении" if m.id == newest_id else "ранее"
            label = f"[Файл {where}"
            if te["name"]:
                label += f": «{te['name']}»"
            label += f" — {kinds.get(te['kind'], 'файл')}]"
            blocks.append({"type": "text", "text": label})
            # Старше окна файлов или не вошёл в долю окна под файлы — подпись
            # остаётся, данных нет.
            if m.id in old:
                blocks.append({"type": "text", "text": old_note})
            elif m.id in skip:
                blocks.append({"type": "text", "text": NOTE_MEDIA_WINDOW})
            else:
                blocks.append(ph)
    return blocks
