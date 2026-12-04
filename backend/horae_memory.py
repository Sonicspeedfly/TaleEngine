"""
Подсистема памяти Horae — «State & Context Manager».

Назначение: перед КАЖДЫМ запросом к LLM собрать ИТОГОВЫЙ контекст:

    1. Системный промпт персонажа (кто он, его характер, сценарий, правила).
    2. Релевантные записи памяти Horae:
         * always_on  -> «снимки состояния»: инвентарь, скрытые характеристики
                         персонажей, текущее положение сюжета — подмешиваются ВСЕГДА;
         * по ключевым словам (стиль World Info) -> подмешиваются только если в
                         последних сообщениях встретилось ключевое слово.
    3. История диалога (обрезается под бюджет токенов — свежие сообщения важнее).
    4. Текущее сообщение пользователя (с мультимодальными вложениями, если есть).

Архитектурно модуль разделён на две части:
    * assemble_context()      — ЧИСТАЯ функция (без БД и сети). Принимает обычные
                                dict/list и возвращает готовый список messages для
                                LiteLLM. Её удобно и быстро покрывать юнит-тестами.
    * build_context_from_db() — тонкая обёртка: тянет данные из БД и зовёт чистую
                                функцию выше.
"""
import asyncio
import functools
import threading
from dataclasses import dataclass
from functools import lru_cache

# Ядро памяти — только stdlib, поэтому импорт наверху цикла не создаёт (в
# отличие от backend.main/models, которые здесь импортируются лениво).
from backend import hierarchical_memory as hm


def _is_image(src) -> bool:
    """Похоже ли значение аватара на картинку (data:image / http-URL)."""
    return isinstance(src, str) and (
        src.startswith("data:image") or src.startswith("http") or src.startswith("/")
    )


def _avatar_messages(character: dict, character_avatar, persona_avatar) -> list[dict]:
    """Сообщения с картинками-аватарами, чтобы нейросеть «видела» внешность."""
    msgs: list[dict] = []
    name = character.get("name", "персонаж")
    for label, av in [
        (f"Так выглядит {name} (твоя внешность)", character_avatar),
        ("Так выглядит собеседник (пользователь)", persona_avatar),
    ]:
        if _is_image(av):
            msgs.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"[{label}]"},
                        {"type": "image_url", "image_url": {"url": av}},
                    ],
                }
            )
    return msgs


_ENCODER = None
_ENCODER_TRIED = False


_ENCODER_LOCK = threading.Lock()


def _encoder():
    """Токенизатор tiktoken (приезжает зависимостью litellm). None, если недоступен."""
    global _ENCODER, _ENCODER_TRIED
    if not _ENCODER_TRIED:
        # Сборка контекста идёт в потоках (2.16.0): два хода разом не должны
        # загружать токенизатор дважды или увидеть «уже пробовали, но пусто».
        with _ENCODER_LOCK:
            if not _ENCODER_TRIED:
                try:
                    import tiktoken
                    _ENCODER = tiktoken.get_encoding("cl100k_base")
                except Exception:  # noqa: BLE001 — без токенизатора просто считаем грубее
                    _ENCODER = None
                _ENCODER_TRIED = True
    return _ENCODER


def _tokens_heuristic(text: str) -> int:
    """
    Запасная оценка, если tiktoken недоступен.

    Правило «4 символа на токен» верно только для латиницы. Кириллица, греческий,
    CJK и эмодзи в BPE-словарях режутся мелко — там ближе к 2 символам на токен.
    Поэтому считаем «тяжёлые» символы отдельно от «лёгких».
    """
    heavy = sum(1 for ch in text if ord(ch) > 0x02FF)
    return max(1, int(heavy / 2 + (len(text) - heavy) / 4))


def count_tokens(text: str) -> int:
    """
    Сколько токенов займёт текст — БЕЗ кэша. Обычно нужен estimate_tokens (с
    кэшем); этот — для текстов, которые повторно не считаются, но крупные:
    сервис памяти считает им снимки (см. memory_service.snapshot_tokens).

    ПОЧЕМУ НЕ len/4: прежняя оценка «4 символа на токен» — правило для английского.
    На русском она занижает объём ПОЧТИ ВДВОЕ (замеры на реальных чатах: 47 706
    против 93 912 и 22 016 против 42 511 — коэффициент 1.93–1.97). Последствия были
    неприятные: окно контекста показывало не то, что уходит на самом деле, история
    почти никогда не обрезалась (чат на 174 сообщения влезал «целиком»), а расход
    оказывался вдвое больше ожидаемого. Длинный контекст ещё и топит инструкцию
    пользователя — модель переставала слышать, чего от неё хотят.
    """
    enc = _encoder()
    if enc is None:
        return _tokens_heuristic(text)
    # disallowed_special=() — иначе tiktoken падает, если пользователь напишет
    # в чате служебную последовательность вида <|endoftext|>.
    return max(1, len(enc.encode(text, disallowed_special=())))


# Кэш оценки токенов — в два яруса по длине текста. ПОЧЕМУ: один lru_cache на
# 4096 записей держал вместе с числом и САМ текст, а сервис памяти считал через
# него каждый снимок — строку в десятки килобайт, уникальную на каждый пакет.
# После большой пересборки или недель работы процесс держал сотни мегабайт
# снимков, которые никто уже не пересчитает (финальное ревью, сервис M5).
# Короткие тексты (сообщения истории — их пересчитывают на каждом ходу) живут
# в большом кэше; длиннее _TOKEN_CACHE_MAX_CHARS — в маленьком: повтор в том
# же ходу (блок снимка в хвосте, длинное сообщение в истории) ещё бесплатен, а
# держит кэш не больше _LONG_CACHE_SIZE таких текстов. Пересчёт дёшев:
# tiktoken — около 0,1 мс на тысячу символов.
_TOKEN_CACHE_MAX_CHARS = 20_000
_LONG_CACHE_SIZE = 16


@lru_cache(maxsize=4096)
def _estimate_short(text: str) -> int:
    return count_tokens(text)


@lru_cache(maxsize=_LONG_CACHE_SIZE)
def _estimate_long(text: str) -> int:
    return count_tokens(text)


def estimate_tokens(text: str) -> int:
    """
    Сколько токенов займёт текст (см. count_tokens — как считается).

    Результат кэшируется: история пересчитывается на КАЖДОМ ходу, а сообщения в ней
    не меняются, поэтому второй и последующие разы обходятся бесплатно. Длинные
    тексты — в отдельном маленьком кэше (см. _TOKEN_CACHE_MAX_CHARS).
    """
    if len(text) > _TOKEN_CACHE_MAX_CHARS:
        return _estimate_long(text)
    return _estimate_short(text)


def estimate_content_tokens(content) -> int:
    """
    Оценка токенов для контента, который может быть мультимодальным (список блоков).
    Файлы считаются по виду и размеру (media_refs.block_tokens): фото ~1100
    токенов, аудио — 32 токена в секунду, видео — ~300 в секунду. Длину base64
    как текст не считаем — это дало бы гигантскую оценку. Раньше любой файл
    стоил 400 токенов (аудио 1500), и часовая запись, весящая для модели ~115
    тыс. токенов, в бюджете окна почти не занимала места.
    """
    if isinstance(content, list):
        from backend.media_refs import block_tokens

        total = 0
        for b in content:
            if not isinstance(b, dict):
                continue
            media = block_tokens(b)
            if media is not None:
                total += media
            elif b.get("type") == "text":
                total += estimate_tokens(b.get("text", ""))
            else:
                total += 400
        return total
    return estimate_tokens(str(content or ""))


# Историю обрезаем «ступенями» по столько сообщений за раз.
#
# Зачем: провайдер даёт скидку 75–90% за НАЧАЛО запроса, совпадающее с прошлым
# запросом байт в байт (кэш промпта). Если резать историю ровно по границе
# бюджета, то каждый новый ход выталкивает самое старое сообщение — начало
# контекста сдвигается, и кэш промахивается КАЖДЫЙ раз. Поэтому граница обрезки
# «залипает» на индексе, кратном ступени, и стоит на месте целую ступень ходов.
_TRIM_STEP = 16


def stable_trim_start(costs: list[int], budget: int, reserved: int = 0) -> int:
    """
    С какого индекса истории начинать, чтобы уложиться в бюджет токенов.

    :param costs: стоимость каждого сообщения истории (в порядке от старых к новым).
    :param reserved: «несжимаемая» часть бюджета (системный промпт, текущая реплика).
    :return: 0, если влезает всё; иначе индекс начала, ОКРУГЛЁННЫЙ ВВЕРХ до
        кратного _TRIM_STEP.

    Что это даёт: индекс привязан к абсолютной нумерации сообщений, поэтому новые
    реплики в конце его не двигают — он «прыгает» только раз в _TRIM_STEP ходов,
    когда история дорастает до следующей ступени. То есть кэш промпта промахивается
    примерно на одном ходу из шестнадцати вместо КАЖДОГО хода.
    """
    if not budget or budget <= 0:
        return 0
    remaining = reserved + sum(costs)
    if remaining <= budget:
        return 0
    start = 0
    while start < len(costs) and remaining > budget:
        remaining -= costs[start]
        start += 1
    stepped = ((start + _TRIM_STEP - 1) // _TRIM_STEP) * _TRIM_STEP
    # Если округление вверх съедает вообще всё (даже хвост не влезает в бюджет) —
    # ступень не применяем, иначе контекст остался бы пустым.
    return stepped if stepped < len(costs) else start


# Пометка вместо файла истории, который не вошёл в долю окна под файлы.
NOTE_MEDIA_WINDOW = ("[содержимое файла в этот запрос не вошло: файлы истории заняли "
                     "свою долю окна контекста]")


# Ступень границы окна файлов (window_history_media): кэш промпта не ломается
# на каждом ходу.
_FILES_STEP = 8


# Сколько последних реплик истории модель видит всегда, даже если бюджет окна
# целиком занят несжимаемой частью хода.
_MIN_HISTORY_TAIL = 4


def files_window_note(window: int) -> str:
    """Пометка вместо файла старше окна файлов (подпись с именем файла остаётся)."""
    return ("[содержимое этого файла в запрос не вошло: модели отправляются файлы только из "
            f"{window} последних сообщений; не описывай его по догадке]" if window > 0 else
            "[содержимое этого файла в запрос не вошло: модели отправляются только файлы "
            "текущего сообщения; не описывай его по догадке]")


def window_history_media(history: list[dict], window: int | None) -> list[dict]:
    """
    Окно файлов: файлы-заготовки (media_refs.MARK) остаются только у window
    последних сообщений истории, у старших — пометка (текст сообщения и
    подпись с именем файла остаются). Файлы сообщения, на которое идёт ответ
    (priority 2: перегенерация, «Продолжить»), уходят всегда. window None или
    < 0 — без ограничения. Возвращает копию, если что-то снято.
    """
    from backend.media_refs import MARK

    if window is None or window < 0:
        return history
    cut = len(history) - window   # сообщения с индексом < cut — без файлов
    # Граница — ступенями (2.26.0): раньше каждый новый ход снимал файл ещё с
    # одного старого сообщения, и середина истории менялась — кэш провайдера
    # промахивался на всём, что после неё. Округляем только ВВЕРХ: файлов не
    # больше, чем выбрал человек (window), а не меньше window - step + 1;
    # у маленького окна ступень мельче (при окне 1–3 граница точная).
    step = min(_FILES_STEP, max(1, window // 2))
    if window > 0 and cut > 0 and step > 1:
        cut = -(-cut // step) * step
    if cut <= 0:
        return history
    note = {"type": "text", "text": files_window_note(window)}
    out, changed = [], False
    for i, m in enumerate(history):
        c = m.get("content")
        if i < cut and isinstance(c, list) and any(
                isinstance(b, dict) and MARK in b and int(b[MARK].get("priority") or 0) < 2 for b in c):
            m = {**m, "content": [
                note if isinstance(b, dict) and MARK in b and int(b[MARK].get("priority") or 0) < 2 else b
                for b in c
            ]}
            changed = True
        out.append(m)
    return out if changed else history


def _count_marks(history: list[dict]) -> int:
    from backend.media_refs import MARK

    return sum(1 for m in history if isinstance(m.get("content"), list)
               for b in m["content"] if isinstance(b, dict) and MARK in b)


def resolve_files_window(params) -> int:
    """Окно файлов хода: из параметров интерфейса, иначе FILES_WINDOW из .env."""
    from backend.config import settings

    value = getattr(params, "files_window", None) if params is not None else None
    if value is None:
        value = settings.FILES_WINDOW
    try:
        return max(-1, int(value))
    except (TypeError, ValueError):
        return -1


def cap_history_media(history: list[dict], media_budget: int, step: int = _TRIM_STEP) -> list[dict]:
    """
    Файлы-заготовки истории (media_refs.MARK) в пределах media_budget токенов,
    от свежих к старым; у сообщений старше границы файлы идут пометкой
    (подпись с именем файла и текст сообщения остаются). Граница квантуется
    ступенью step, как обрезка истории (stable_trim_start): тогда начало
    запроса не меняется с каждым новым файлом и кэш провайдера попадает.
    Бюджет <= 0 — без ограничения. Возвращает копию, если что-то снято.
    """
    from backend.media_refs import MARK, block_tokens

    if media_budget <= 0:
        return history
    used = 0
    cut = -1   # сообщения с индексом <= cut несут файлы пометкой
    for i in range(len(history) - 1, -1, -1):
        c = history[i].get("content")
        if not isinstance(c, list):
            continue
        cost = sum(block_tokens(b) or 0 for b in c if isinstance(b, dict) and MARK in b)
        if used + cost > media_budget:
            cut = i
            break
        used += cost
    if cut < 0:
        return history
    step = max(1, int(step or 1))
    stepped = ((cut + step) // step) * step - 1
    # Как у stable_trim_start: если ступень сняла бы файлы у всех сообщений,
    # граница остаётся точной.
    if stepped < len(history) - 1:
        cut = stepped
    drop: set[tuple[int, int]] = {
        (i, j) for i in range(cut + 1) if isinstance(history[i].get("content"), list)
        for j, b in enumerate(history[i]["content"]) if isinstance(b, dict) and MARK in b
    }
    if not drop:
        return history
    out = []
    for i, m in enumerate(history):
        c = m.get("content")
        if isinstance(c, list) and any((i, j) in drop for j in range(len(c))):
            m = {**m, "content": [
                {"type": "text", "text": NOTE_MEDIA_WINDOW} if (i, j) in drop else b
                for j, b in enumerate(c)
            ]}
        out.append(m)
    return out


def _att_label(a: dict) -> str:
    t = a.get("type")
    if t == "image":
        return "изображение"
    if t == "audio":
        return "аудио"
    if t == "video":
        return "видео: " + (a.get("name") or "файл")
    if t == "document":
        return "документ: " + (a.get("name") or "файл")
    return "вложение"


def messages_to_history(msgs, att_map: dict | None = None, labels: dict | None = None) -> list[dict]:
    """
    Превращает ORM-сообщения в историю для контекста, СОХРАНЯЯ вложения (картинки,
    аудио, видео, документы) — модель видит файлы всего чата, который видит.

    Данные файлов здесь НЕ читаются: вместо каждого файла реплики пользователя
    ставится заготовка (media_refs.placeholder) с метой. Перед запросом
    stream_completion превратит её в ссылку на копию в хранилище провайдера,
    в сам файл (пока файлы истории укладываются в INLINE_FILES_MB) или в
    пометку. Поэтому история чата с гигабайтом вложений собирается мгновенно, а
    в запрос попадают только файлы сообщений, переживших обрезку окна.

    У ассистента вложений в норме нет (а image в assistant часть провайдеров не
    принимает) — его файлы остаются текстовой пометкой «[изображение]/…».

    :param att_map: устаревший параметр (вложения, отобранные под лимит); не
        используется — оставлен ради совместимости вызовов.
    :param labels: {author_id: имя} — в общем чате реплика человека уходит
        модели как «Имя: текст» (backend/messenger.py, 2.27.0).
    """
    from backend.media_refs import history_content

    out: list[dict] = []
    for m in msgs:
        if getattr(m, "address", None) == "file" and m.role == "assistant":
            continue   # плашка «📥 документ выгружен» (Canvas Studio, 2.40.0) — для людей, не для модели
        all_atts = [a for a in (m.attachments or []) if isinstance(a, dict)]
        text = m.content or ""
        if labels and m.role == "user" and labels.get(getattr(m, "author_id", None)):
            text = f"{labels[m.author_id]}: {text}"
        content = None
        if all_atts and m.role == "user":
            content = history_content(text, all_atts, msg_id=m.id)
            if content == text and not isinstance(content, list):
                content = None   # у вложений нет данных — ниже пометка
        if content is None:
            if all_atts:
                from backend.chat_tools import history_id

                from backend import media_vault

                # Файлы студии в ответе (ролики, монтаж — 2.36.0) — тегом Vault с id.
                note = " ".join(media_vault.vault_tag(a) if media_vault.is_vault(a)
                                else f"[{_att_label(a)}{history_id(m.id, i, a.get('type'))}]"
                                for i, a in enumerate(all_atts))
                content = f"{text} {note}".strip() if text else note
            else:
                content = text
        out.append({"role": m.role, "content": content})
    return out


async def messages_to_history_db(db, msgs, *_legacy, **_legacy_kw) -> list[dict]:
    """
    История для контекста из ORM-сообщений (см. messages_to_history). Данные
    вложений не читаются — это делает stream_completion для файлов, которые
    реально уйдут в запрос. Лишние аргументы (старые лимиты файлов истории)
    принимаются и игнорируются.

    В общем чате (несколько людей) реплики людей подписываются автором.
    """
    labels = None
    sid = next((m.session_id for m in msgs if getattr(m, "session_id", None)), None)
    if sid is not None and any(getattr(m, "author_id", None) for m in msgs):
        from backend import messenger
        from backend.models import ChatSession
        labels = await messenger.author_labels(db, await db.get(ChatSession, sid)) or None
    return messages_to_history(msgs, labels=labels)


@dataclass
class HoraeRecord:
    """
    Лёгкое представление записи памяти, НЕ зависящее от ORM.
    Именно поэтому ядро сборки контекста легко тестировать без базы данных.
    """
    category: str
    title: str
    content: str
    keywords: list[str]
    always_on: bool
    enabled: bool
    priority: int
    # Где действует запись: "session" (этот чат), "character" (лорбук
    # персонажа) или "global" (все чаты) — для инспектора хода.
    scope: str = ""


import re as _re

# Слова текста (юникод, кириллица тоже); цифры и подчёркивания не считаем словами.
_WORD_RE = _re.compile(r"[^\W\d_]+", _re.UNICODE)


def _text_tokens(text: str) -> list[str]:
    return _WORD_RE.findall((text or "").lower())


# Окончания, которые отпадают при склонении: «король» → «королЕ», «конь» → «конЯ».
# Срезаем РОВНО ОДНУ такую букву — этого хватает для большинства падежей и почти
# не даёт ложных склеек. Более агрессивная обрезка начала бы путать разные слова.
_FLEXION_TAIL = "аеёиоуыэюяьйъ"


def _stem(word: str) -> str:
    """Грубая основа слова: слово без одного окончания-гласной или мягкого знака."""
    if len(word) >= 4 and word[-1] in _FLEXION_TAIL:
        return word[:-1]
    return word


# Падежные окончания, которые могут ПРИРАСТИ к ключу: «меч» → «мечом», «мечами».
# Именно список окончаний, а не «любой хвост до N букв»: иначе «рука» цепляла бы
# «рукав», «король» — «корольков», а «кот» — «котёл». Слово с посторонним хвостом
# («-ов», «-ниц», «-азин») теперь не проходит.
_CASE_ENDINGS = frozenset({
    "а", "я", "у", "ю", "ы", "и", "е", "ё", "о", "й", "ь",
    "ой", "ей", "ом", "ем", "ём", "ов", "ев", "ах", "ях", "ам", "ям", "ью",
    "ии", "ие", "ия", "ый", "ая", "ое", "ые", "ем", "ух",
    "ами", "ями", "ому", "ему", "ого", "его", "ыми", "ими", "ов", "ей",
})


class _TokenIndex:
    """
    Слова текста и их основы множествами — один раз на скан лорбука.

    Без индекса каждый ключ каждой записи проходил все слова текста и для
    каждого заново считал основу: 300 записей × 3000 слов — сотня миллисекунд
    на ход, а пока она шла, у соседнего пользователя стоял ответ.
    """
    __slots__ = ("tokens", "tok_set", "stem_set")

    def __init__(self, tokens: list[str]):
        self.tokens = tokens
        self.tok_set = set(tokens)
        self.stem_set = {_stem(t) for t in self.tok_set}


def keyword_hits(keyword: str, text_low: str, tokens: list[str], index: "_TokenIndex | None" = None) -> bool:
    """
    Сработало ли ключевое слово World Info по тексту.

    Раньше здесь была голая проверка подстроки — и запись с ключом «кот»
    активировалась на слове «который», «мир» — на «мирный», «сон» — на «Сонечку».
    Лор подмешивался невпопад, и память выглядела сломанной. Теперь:

      * «фраза из слов»  — ищется как подстрока (пробел = явное намерение);
      * «ключ*»          — любое слово, начинающееся на «ключ» (для сложных
                           склонений: «замк*» поймает и «замка», и «замком»);
      * «ключ»           — слово целиком, его склонение («меч» → «мечи»,
                           «король» → «короле») — но НЕ другое слово с тем же
                           началом («кот» → «который», «мир» → «мирный»).
    """
    kw = (keyword or "").strip().lower()
    if not kw:
        return False
    # Фраза — намеренная подстрока: «тёмный лес», «Джон Смит».
    if " " in kw:
        return kw in text_low
    # Явный шаблон: пользователь сам разрешил широкое совпадение.
    if kw.endswith("*"):
        prefix = kw[:-1]
        return bool(prefix) and any(t.startswith(prefix) for t in tokens)
    kw_stem = _stem(kw)
    if index is not None:
        # То же, что цикл ниже, но поиском в множествах (см. _TokenIndex).
        return (kw in index.tok_set or kw_stem in index.stem_set
                or any(kw_stem + e in index.tok_set for e in _CASE_ENDINGS))
    for t in tokens:
        if t == kw:
            return True
        # Окончание отпало у слова и/или у ключа: «король» ↔ «короле».
        if _stem(t) == kw_stem:
            return True
        # Окончание приросло к основе: «меч» → «мечом», «король» → «королём».
        # Сравниваем именно с ОСНОВОЙ ключа (у «король» это «корол»), иначе
        # варианты со сменой последней буквы не ловятся. Принимаем только
        # НАСТОЯЩИЕ падежные окончания, иначе «рука» снова зацепит «рукав».
        if t.startswith(kw_stem) and t[len(kw_stem):] in _CASE_ENDINGS:
            return True
    return False


# Сколько ПОСЛЕДНИХ сообщений просматриваем в поисках ключевых слов.
_TRIGGER_WINDOW = 6


def _plain_text(content) -> str:
    """
    Текст сообщения для поиска триггеров — включая МУЛЬТИМОДАЛЬНЫЕ реплики.

    Раньше окно сканирования брало только сообщения со строковым content, а
    реплика с вложением (content = список блоков) пропускалась ЦЕЛИКОМ вместе со
    своим текстом. То есть стоило приложить фото — и ключевые слова из этой
    реплики переставали активировать память. Со стороны это выглядело как
    «Horae срабатывает через раз».
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b.get("text", "") for b in content
            # Заготовки файлов (media_refs.MARK) — служебные пометки, не текст реплики.
            if isinstance(b, dict) and b.get("type") == "text" and "_te" not in b
        )
    return ""


# Сколько активированных по ключевым словам записей пускаем в один запрос.
# Без потолка полсотни сработавших записей уезжали в системный промпт целиком —
# и раздували каждый ход, и топили важное в неважном. always_on-записи под лимит
# НЕ попадают: пользователь пометил их как «всегда», это его явное решение.
_MAX_KEYWORD_RECORDS = 24


def _scan_text_for_triggers(
    haystack: str, records: list[HoraeRecord], max_keyword_records: int = _MAX_KEYWORD_RECORDS
) -> list[HoraeRecord]:
    """
    Возвращает записи, которые нужно активировать:
      * always_on (если enabled) — всегда;
      * keyword-записи — если сработало хотя бы одно ключевое слово (см.
        keyword_hits), но не больше max_keyword_records штук — самые
        приоритетные.
    Результат сортируется по priority (по убыванию): важное идёт первым.
    """
    haystack_low = (haystack or "").lower()
    tokens = _text_tokens(haystack)
    index = _TokenIndex(tokens)
    always: list[HoraeRecord] = []
    by_keyword: list[HoraeRecord] = []

    for rec in records:
        if not rec.enabled:
            continue
        if rec.always_on:
            always.append(rec)
            continue
        if any(keyword_hits(kw, haystack_low, tokens, index) for kw in rec.keywords):
            by_keyword.append(rec)

    by_keyword.sort(key=lambda r: r.priority, reverse=True)
    if max_keyword_records and max_keyword_records > 0:
        by_keyword = by_keyword[:max_keyword_records]

    activated = always + by_keyword
    activated.sort(key=lambda r: r.priority, reverse=True)
    return activated


def _render_character_block(character: dict) -> str:
    """Собирает «паспорт» персонажа в текстовый блок системного промпта."""
    parts: list[str] = []
    if character.get("system_prompt"):
        parts.append(character["system_prompt"].strip())
    if character.get("name"):
        parts.append(f"You are {character['name']}.")
    if character.get("description"):
        parts.append(f"Description: {character['description'].strip()}")
    if character.get("personality"):
        parts.append(f"Personality: {character['personality'].strip()}")
    if character.get("scenario"):
        parts.append(f"Scenario: {character['scenario'].strip()}")
    # Примеры реплик (mes_example) — образец «голоса»/стиля персонажа.
    if character.get("mes_example"):
        parts.append("[Example dialogue — match this voice and style]\n" + character["mes_example"].strip())
    return "\n\n".join(p for p in parts if p)


def knowledge_block(knowledge_text: str, knowledge_media: list | None) -> list[dict]:
    """
    Блок базы знаний для контекста, ЯВНО отделённый от диалога.

    Кладётся В НАЧАЛО (после системного промпта, до истории) — НИЗКАЯ «свежесть»:
    иначе справочник перетягивает внимание, и модель «сканирует» его вместо того,
    чтобы помнить сам диалог и последнюю реплику пользователя. База знаний — это
    ПОДСОБНЫЙ материал (загляни, если по делу), а не то, что происходит в чате.
    """
    if not (knowledge_text or knowledge_media):
        return []
    out: list[dict] = [{"role": "system", "content": (
        "===== СПРАВОЧНАЯ БАЗА ЗНАНИЙ (НЕ часть диалога) =====\n"
        "Ниже — подсобные материалы чата. Это СПРАВОЧНИК: заглядывай в него ТОЛЬКО "
        "если вопрос напрямую касается его содержимого. Он НЕ описывает то, что "
        "происходит в ролевой прямо сейчас, и НЕ заменяет диалог."
    )}]
    if knowledge_text:
        out.append({"role": "system", "content": knowledge_text})
    if knowledge_media:
        out.extend(knowledge_media)
    out.append({"role": "system", "content": (
        "===== КОНЕЦ БАЗЫ ЗНАНИЙ =====\n"
        "Дальше идёт САМ ДИАЛОГ: то, что реально писали пользователь и персонажи. "
        "Держи в голове именно его и последнюю реплику пользователя; базу знаний "
        "используй лишь как справку, не позволяй ей вытеснять факты из чата."
    )})
    return out


def _render_char_anchor(character: dict) -> str:
    """
    Компактное напоминание, КТО персонаж, для переинъекции в конец контекста. В
    длинном окне модель хуже помнит далёкий системный промпт (recency bias), из-за
    чего личность «плывёт», — поэтому освежаем её перед ответом.

    Здесь ТОЛЬКО факты из карточки (имя и характер, написанные пользователем) и
    никаких указаний, как себя вести. Раньше стояло «оставайся полностью в образе и
    отвечай от его лица», и стоя в сильнейшей позиции — последним блоком перед
    репликой пользователя — это работало замком: прикладная просьба и попытка
    обсудить сцену со стороны ему проигрывали. Вдобавок приложение спорило с
    промптом самого пользователя. Поведение задаёт карточка, а не этот блок.
    """
    name = character.get("name") or "персонаж"
    bits = [f"Персонаж этого чата — {name}."]
    pers = (character.get("personality") or "").strip()
    if pers:
        bits.append(f"Характер: {pers[:600]}")
    return "[Напоминание] " + " ".join(bits)


def _render_horae_block(records: list[HoraeRecord]) -> str:
    """Складывает активированные записи памяти в единый блок для системного промпта."""
    if not records:
        return ""
    lines = ["[Memory & World State]"]
    for rec in records:
        header = rec.title or rec.category
        lines.append(f"- {header}: {rec.content.strip()}")
    return "\n".join(lines)


def _render_persona_block(persona: dict | None) -> str:
    """Описывает, кем отыгрывает пользователь (его персона)."""
    if not persona or not (persona.get("name") or persona.get("description")):
        return ""
    parts = ["[User Persona]"]
    if persona.get("name"):
        parts.append(f"The user is {persona['name']}.")
    if persona.get("description"):
        parts.append(persona["description"].strip())
    return " ".join(parts)


# Базовые правила: гоним прочь галлюцинации и заставляем реально СМОТРЕТЬ в
# приложенные файлы, а не выдумывать.
#
# ЧЕГО ЗДЕСЬ НАМЕРЕННО НЕТ — указаний про роль и отыгрыш. Раньше стояло «оставайся
# в образе, не давай мета-комментариев», и это работало замком: обсудить сцену со
# стороны или попросить помочь с текстом было нельзя — персонаж отвечал в образе.
# Хуже того, приложение спорило с промптом самого пользователя: карточка персонажа
# задаёт поведение, а поверх неё ложилась чужая инструкция. Теперь как себя вести —
# решает ТОЛЬКО карточка (описание, характер, системный промпт, post-history).
#
# ВАЖНО: конкретные мессенджеры здесь НЕ называем — если в системном промпте написано
# «Telegram», модель временами начинает считать, что общается именно там.
BEHAVIOR_GUIDE = (
    "[Работа с материалами] Если к сообщению приложены файлы (изображение, видео, "
    "аудио, документ) или пользователь ссылается на ранее присланный файл — сначала "
    "ВНИМАТЕЛЬНО изучи его содержимое и опирайся на факты из него. НЕ выдумывай того, "
    "чего в материале нет; если чего-то в файле не хватает или он нечитаем — честно "
    "скажи об этом, а не сочиняй.\n"
    "[Точность] Не придумывай факты, имена и события. Если не уверен — так и скажи "
    "или уточни у пользователя, вместо того чтобы фантазировать."
)

STYLE_GUIDE = (
    "[Оформление ответа] Пиши естественной прозой. Лёгкую разметку используй "
    "умеренно: *курсив* для действий и мыслей, **жирный** для акцентов, "
    "`моноширинный` и блоки кода в тройных кавычках для технического текста, "
    "«> » для цитат, «- » для списков. Не используй таблицы и HTML-разметку."
)


# Дополнение к STYLE_GUIDE, когда модель должна писать теги Horae.
HORAE_STYLE_NOTE = (
    " Исключение — служебные блоки Horae (<horae>, <horaeevent> и другие по правилам "
    "ниже) в самом конце ответа: это не HTML-разметка, пиши их обязательно."
)


# ==================== РЕЖИМ БЕЗ ОТЫГРЫША (OOC / ассистент) ====================
# Зачем: обычный BEHAVIOR_GUIDE требует «оставайся в образе и не давай мета-
# комментариев», а якорь роли переинъектируется в САМУЮ сильную позицию — прямо
# перед репликой пользователя. Из-за этого прикладная просьба («напиши пост»,
# «разбери этот код») тонула: модель отвечала В ОБРАЗЕ вместо выполнения задачи,
# и чем длиннее ролевая история, тем сильнее она перевешивала одну инструкцию.
ASSISTANT_GUIDE = (
    "[Как отвечать] ОТЫГРЫШ СЕЙЧАС ВЫКЛЮЧЕН. Пользователь обращается не к персонажу, "
    "а к тебе напрямую, как к ассистенту, и ждёт выполнения конкретной задачи. "
    "НЕ говори от лица персонажа, не описывай его действия и эмоции, не веди сцену. "
    "Просто сделай то, о чём просят, и дай результат.\n"
    "[Точность] Не придумывай факты. Если данных не хватает — спроси или скажи прямо, "
    "чего не хватает, вместо того чтобы фантазировать.\n"
    "[Контекст] Диалог выше — справочная информация: обращайся к нему, если задача "
    "касается его содержимого, но отвечать в его стиле не нужно."
)

ASSISTANT_STYLE_GUIDE = (
    "[Оформление ответа] Отвечай по существу, без ролевой прозы. Разметку используй "
    "по делу: **жирный** для акцентов, `моноширинный` и блоки кода в тройных кавычках "
    "для технического текста, «- » для списков. Не используй HTML-разметку."
)

# Пометки, которыми пользователь помечает реплику «вне роли». Скобки — конвенция
# SillyTavern, косая черта — привычный вид команды.
_OOC_PREFIXES = ("/ooc ", "/ooc\n", "//")


def _replace_first_text(content, old: str, new: str):
    """
    Меняет текст в мультимодальном контенте (список блоков), не трогая вложения.

    Нужно потому, что при сообщении с файлами текст лежит ПЕРВЫМ блоком списка, и
    снять пометку «вне роли» только в user_message было бы мало — до модели она
    доехала бы вторым путём, внутри блоков.
    """
    if not isinstance(content, list):
        return content
    out = []
    done = False
    for b in content:
        if not done and isinstance(b, dict) and b.get("type") == "text" and b.get("text") == old:
            out.append({**b, "text": new})
            done = True
        else:
            out.append(b)
    return out


def detect_ooc(text: str) -> tuple[bool, str]:
    """
    Помечена ли реплика как «вне роли», и текст без пометки.

    Понимаем два вида:
        ((текст))     — обёрнуто ЦЕЛИКОМ (внутри сообщения такие скобки не трогаем,
                        иначе сломали бы обычную ролевую ремарку в середине фразы);
        /ooc текст    — команда в начале, а также сокращение //текст.

    :return: (это_вне_роли, текст_без_пометки). Если пометки нет — (False, исходный).
    """
    stripped = (text or "").strip()
    if not stripped:
        return False, text
    if stripped.startswith("((") and stripped.endswith("))") and len(stripped) > 4:
        inner = stripped[2:-2].strip()
        if inner:
            return True, inner
    low = stripped.lower()
    for pref in _OOC_PREFIXES:
        if low.startswith(pref):
            inner = stripped[len(pref):].strip()
            if inner:
                return True, inner
    return False, text


def _attachment_manifest(history: list[dict], current_content) -> str:
    """
    Манифест приложенных файлов: короткий список того, что физически есть в
    контексте (по типам). Модель видит, что «файлы реально приложены», и понимает,
    что к ним можно обращаться — а не отвечать «файла не вижу».
    Считает и заготовки файлов истории (media_refs.placeholder): перед запросом
    они станут ссылкой или самим файлом.
    """
    from backend.media_refs import MARK

    counts = {"image": 0, "video": 0, "audio": 0, "document": 0}
    kinds = {"image": "image", "video": "video", "audio": "audio", "pdf": "document"}

    def _scan(content):
        if not isinstance(content, list):
            return
        for b in content:
            if not isinstance(b, dict):
                continue
            te = b.get(MARK)
            if isinstance(te, dict):
                key = kinds.get(te.get("kind") or "")
                if key:
                    counts[key] += 1
                continue
            t = b.get("type")
            if t == "image_url":
                iu = b.get("image_url") or {}
                url = (iu.get("url") or "")[:40].lower()
                fmt = (iu.get("format") or "").lower()
                if url.startswith("data:application/pdf") or "pdf" in fmt or "pdf" in url:
                    counts["document"] += 1
                elif url.startswith("data:video") or fmt.startswith("video/"):
                    counts["video"] += 1
                elif url.startswith("data:audio") or fmt.startswith("audio/"):
                    counts["audio"] += 1
                else:
                    counts["image"] += 1
            elif t == "input_audio":
                counts["audio"] += 1
    for m in history:
        _scan(m.get("content"))
    _scan(current_content)
    total = sum(counts.values())
    if not total:
        return ""
    ru = {"image": "изображений", "video": "видео", "audio": "аудио", "document": "документов"}
    parts = [f"{ru[k]}: {v}" for k, v in counts.items() if v]
    return (
        "[Приложенные материалы] В этом диалоге модели доступны файлы (" + ", ".join(parts)
        + "). Они реально приложены к сообщениям — изучай их и отвечай по их содержимому."
    )


def _visible_recalled(recalled_facts, history_ids, total: int, start: int) -> list[dict]:
    """
    Факты памяти, которых модель ещё не видит дословно, — не больше TOP_K.

    Отсев идёт по ПЕРВОМУ сообщению, пережившему обрезку по бюджету: всё, что
    раньше него, в контекст не попало, и факты оттуда — единственное, что от
    этих сообщений осталось. id неизвестны — не отсеиваем ничего (как и окно,
    неизвестный id мы не угадываем).
    """
    from backend.horae_recall import TOP_K

    facts = [f for f in (recalled_facts or []) if (f.get("content") or "").strip()]
    if facts and history_ids is not None and len(history_ids) == total and start < total:
        first = history_ids[start]
        if first is not None:
            facts = [f for f in facts if int(f.get("source_message_id") or 0) < first]
    return facts[:TOP_K]


# Блоки хвоста, которые монитор токенов относит к памяти (Tier 2): мастер-снимок
# и вспомненные факты. Все прочие (manifest, appearance, web, time, author_note,
# anchor, post_history, global, focus) — статичная часть хода, Tier 1. Делим
# «память против остального», а не перечнем системных ключей: блок, добавленный
# в хвост без правки монитора, так попадёт в систему, а не выпадет из суммы.
_MEMORY_TAIL_KEYS = frozenset({"snapshot", "recalled", "horae_state", "horae_recall"})


def _context_tiers(report: dict, *, avatar_msgs, knowledge_msgs, window_tokens: int,
                   user_message: str, user_attachments_content, token_budget: int,
                   window_messages: int, trimmed: int) -> dict:
    """
    Монитор токенов по уровням (§7 спеки): система (Tier 1), память — снимок и
    факты (Tier 2), дословное окно истории (Tier 3) и текущее сообщение.

    Считается из уже заполненного отчёта — теми же числами, что инспектор
    показывает по блокам, чтобы полоса монитора и разбор хода не расходились.
    База знаний идёт в Tier 1 целиком — все сообщения knowledge_block: обе
    служебные обёртки, текст и медиа, как аватары. Раньше считался только её
    текст (knowledge_tokens), и при двадцати файлах в базе знаний монитор
    занижал вес хода тысяч на восемь токенов (картинка ≈ 400, аудио ≈ 1500).
    """
    from backend.config import settings

    tail = report.get("tail") or []
    system = (
        report.get("system_tokens", 0)
        + sum(estimate_content_tokens(m.get("content")) for m in knowledge_msgs)
        + sum(estimate_content_tokens(m.get("content")) for m in avatar_msgs)
        + sum(b["tokens"] for b in tail if b.get("key") not in _MEMORY_TAIL_KEYS)
    )
    memory = sum(b["tokens"] for b in tail if b.get("key") in _MEMORY_TAIL_KEYS)
    # Текущее сообщение — то, что реально уйдёт последним: мультимодальный
    # контент, если он есть (текст в нём первым блоком), иначе голый текст.
    if user_attachments_content is not None:
        current = estimate_content_tokens(user_attachments_content)
    elif (user_message or "").strip():
        current = estimate_tokens(user_message)
    else:
        current = 0
    tiers = hm.budget_tiers(
        system=system, memory=memory, window=window_tokens, current=current,
        budget=token_budget, model_limit=settings.MODEL_CONTEXT_LIMIT,
    )
    tiers.update(
        window_messages=window_messages,
        # Сколько старых сообщений выбросило окно (они только в снимке). Отчёт
        # «memory» заполняет build_context_from_db до сборки; при чистом вызове
        # assemble_context его нет — окна не было, выброшено 0.
        dropped_messages=(report.get("memory") or {}).get("dropped", 0),
        # А это срезал бюджет хода уже после окна: дословно модель их не видит.
        trimmed_messages=trimmed,
    )
    return tiers


def snapshot_before_history() -> bool:
    """
    Снимок памяти — перед историей, а не в хвосте (2.26.0). В хвосте его
    ~30 тыс. токенов оплачивались целиком на КАЖДОМ ходу: хвост стоит после
    новых реплик и в кэш провайдера не попадает. Перед историей снимок
    меняется только вместе с обновлением памяти (раз в несколько ходов) — и
    тогда же сдвигается окно истории, так что промах кэша один на обновление.
    """
    from backend.config import settings

    return bool(settings.PROMPT_CACHING and settings.SNAPSHOT_BEFORE_HISTORY)


def _summary_tail(summary_recs, *, state_follows: bool = False,
                  before_history: bool = False) -> list[tuple[str, str]]:
    """
    Блок хвоста «Что было в истории» (мастер-снимок и прочие записи категории
    summary) → [("snapshot", текст)] или [] — записей нет.

    Что было в диалоге раньше (авто-сводка Horae) — отдельный свежий блок у
    конца: когда активное окно отрезает старую переписку, это единственное,
    что от неё остаётся, поэтому он стоит там, где влияет сильнее. От обрезки
    истории блок не зависит — assemble_context собирает его до неё и
    резервирует его вес в бюджете хода.
    """
    if not summary_recs:
        return []
    head = "[ХРОНИКА И СОСТОЯНИЕ ЧАТА] Что было в истории — помни это.\n"
    if state_follows:
        # Ниже идёт блок состояния Хроники: он обновляется каждым ответом, а
        # снимок — раз в несколько сообщений. Статусы персонажей из снимка
        # могли устареть, и без явного правила модель выбирала бы наугад.
        head = ("[ИСТОРИЯ ЧАТА — мастер-снимок] Что было раньше — помни это. Текущие время, "
                "место, кто где и в чём, предметы и отношения — в блоке «Снимок текущего "
                "состояния» ниже: он свежее снимка, при расхождении верь ему.\n")
    # Рендер — по записям. Мастер-снимок новой схемы (первая
    # структурированная запись) — многострочный текст с разделами
    # «## […]». Префикс «- 📜 Память чата (авто): » приклеился бы к
    # первому заголовку и сломал бы разметку, по которой модель различает
    # хронику, персонажей и реестр, поэтому снимок идёт телом блока как
    # есть и первым, даже если ручная запись сработала раньше.
    snapshot = next((r for r in summary_recs if hm.is_structured(r.content)), None)
    # Старые свободные сводки и ручные записи категории summary — как
    # раньше, списком «- заголовок: текст».
    listed = "\n".join(
        f"- {(r.title or 'Сводка')}: {r.content.strip()}"
        for r in summary_recs if r is not snapshot
    )
    if snapshot is None:
        body = listed
    else:
        body = (
            "Мастер-снимок старой части чата; последние сообщения "
            + ("ниже" if before_history else "выше") + " идут дословно.\n\n"
            + snapshot.content.strip()
        )
        if listed:
            # После снимка, отдельно от него — пустой строкой и своим
            # подзаголовком. Раньше вторая запись summary уводила весь блок
            # в старую ветку, и заметка оказывалась внутри последнего
            # раздела снимка: модель читала её как часть списков.
            body += "\n\nДополнительные записи памяти:\n" + listed
    return [("snapshot", head + body)]


def _static_tail(character: dict, *, character_avatar, persona_avatar, send_avatars: bool,
                 web_access: bool, user_time: str, author_note: str,
                 post_history_instructions: str, global_instructions: str, ooc: bool,
                 user_attachments_content, diary: str = "") -> list[tuple[str, str]]:
    """
    Конец хвоста — блоки, которые от обрезки истории не зависят: внешность,
    веб, время, заметка автора, якорь, post-history, глобальные инструкции и
    фокус → [(ключ, текст), …] в порядке, в котором они уходят в модель.
    assemble_context собирает их до обрезки и резервирует их вес в бюджете хода.
    """
    blocks: list[tuple[str, str]] = []
    # Напоминание об аватарах (внешности) — картинки приложены в начале, в длинном
    # контексте про них легко забыть, поэтому освежаем ссылку на них у конца.
    if send_avatars and (_is_image(character_avatar) or _is_image(persona_avatar)):
        who = []
        if _is_image(character_avatar):
            who.append("персонажа")
        if _is_image(persona_avatar):
            who.append("собеседника")
        blocks.append(("appearance", (
            "[Внешность] Выше в диалоге приложены изображения-аватары " + " и ".join(who)
            + ". Учитывай эту внешность, когда описываешь их вид."
        )))

    # Веб-поиск включён — прямо просим искать факты, а не выдумывать.
    if web_access:
        blocks.append(("web", (
            "[Доступ в интернет включён] Если для ответа нужны актуальные или точные "
            "факты, которых нет в контексте, — ВОСПОЛЬЗУЙСЯ веб-поиском и опирайся на "
            "найденное, а не придумывай."
        )))

    # Текущее время пользователя (часовой пояс — настройка чата).
    if user_time:
        blocks.append(("time", f"[Время пользователя] Сейчас у пользователя {user_time}."))

    # Дневник персонажа и дела человека (backend/diary.py, 2.28.0): меняется
    # каждый день — поэтому здесь, в хвосте, а не в начале запроса (кэш).
    if diary and diary.strip():
        blocks.append(("diary", diary.strip()))

    # Author's Note (заметка автора) — у самого конца.
    if author_note and author_note.strip():
        blocks.append(("author_note", f"[Author's Note]\n{author_note.strip()}"))

    # Якорь характера — чтобы личность не «плыла» в длинном окне. В режиме «вне роли»
    # его НЕ добавляем: он стоит в сильнейшей позиции и перебивал бы прямую задачу.
    if not ooc:
        blocks.append(("anchor", _render_char_anchor(character)))

    # Post-History Instructions (jailbreak/UJB) — САМЫЙ конец: максимальное влияние.
    if post_history_instructions and post_history_instructions.strip():
        blocks.append(("post_history", post_history_instructions.strip()))

    # Глобальные инструкции обхода: то же место, но общее для ВСЕХ персонажей —
    # чтобы один и тот же текст не приходилось дублировать в каждой карточке.
    # Идут ПОСЛЕ инструкций персонажа: общее правило важнее частного.
    if global_instructions and global_instructions.strip():
        blocks.append(("global", global_instructions.strip()))

    # Фокус на текущем ходе: в огромном контексте (вся история + все файлы) модель
    # может «утопить» свежую реплику и начать выдумывать то, что уже прислано
    # (например, сочинять текст песни, которая ЕСТЬ в сообщении). Явно велим
    # опираться на само сообщение и приложенные к нему материалы.
    # Файлы реплики — данными или заготовками (перегенерация, «Продолжить»).
    has_current_media = isinstance(user_attachments_content, list) and any(
        isinstance(b, dict) and (b.get("type") in ("image_url", "input_audio")
                                 or (isinstance(b.get("_te"), dict) and b["_te"].get("kind") != "document"))
        for b in user_attachments_content
    )
    if ooc:
        focus = (
            "[Выполни эту задачу] Ниже — прямая просьба пользователя, обращённая к тебе "
            "как к ассистенту, а НЕ реплика в ролевой сцене. Прочитай её целиком и сделай "
            "ровно то, о чём просят. Не отвечай от лица персонажа и не переводи разговор "
            "в отыгрыш. Если в просьбе уже есть нужный текст или данные — используй их "
            "дословно, не подменяя выдумкой."
        )
    elif has_current_media:
        focus = (
            "[Отвечай на это сообщение] Ниже — АКТУАЛЬНАЯ реплика пользователя и "
            "ПРИЛОЖЕННЫЕ ИМЕННО К НЕЙ файлы. Анализируй их напрямую и целиком: смотри, "
            "что/кто РЕАЛЬНО в этом видео/на фото и что звучит в этом аудио. НЕ переноси "
            "сюда персонажей, имена или выводы из ранее присланных файлов и не выдумывай — "
            "опирайся только на то, что действительно видишь и слышишь в этих свежих файлах."
        )
    else:
        focus = (
            "[Отвечай на это сообщение] Ниже — АКТУАЛЬНАЯ реплика пользователя. Внимательно "
            "прочитай весь её текст и отвечай именно по нему. Если нужный текст или данные "
            "УЖЕ есть в сообщении — используй их дословно, НЕ придумывай и не заменяй выдумкой."
        )
    blocks.append(("focus", focus))
    return blocks


def assemble_context(
    *,
    character: dict,
    horae_records: list[HoraeRecord],
    history: list[dict],
    user_message: str,
    user_attachments_content=None,
    persona: dict | None = None,
    author_note: str = "",
    token_budget: int = 8000,
    character_avatar=None,
    persona_avatar=None,
    send_avatars: bool = False,
    user_time: str = "",
    post_history_instructions: str = "",
    web_access: bool = False,
    knowledge_text: str = "",
    knowledge_media: list | None = None,
    global_instructions: str = "",
    ooc: bool = False,
    recalled_facts: list[dict] | None = None,
    history_ids: list | None = None,
    report: dict | None = None,
    horae=None,
    user_memory: str = "",
    files_window: int | None = None,
    diary: str = "",
) -> list[dict]:
    """
    ЧИСТАЯ функция сборки контекста. Возвращает messages для LiteLLM:

        [{"role": "system",    "content": "..."},
         {"role": "user",      "content": "..."},
         {"role": "assistant", "content": "..."},
         ...]

    Аргументы намеренно простые (dict/list/str), чтобы покрывать юнит-тестами без
    поднятия БД и без обращения к сети.

    :param history: предыдущие сообщения БЕЗ текущего (его добавим последним сами).
    :param user_attachments_content: если у текущего сообщения есть картинки/аудио —
        сюда передаётся уже собранный мультимодальный контент (см. build_user_content).
    :param ooc: реплика «вне роли» — пользователь обращается к ассистенту, а не к
        персонажу. Снимает требование держать образ и убирает якорь роли из конца,
        иначе прикладная просьба проигрывает ролевой инструкции (см. ASSISTANT_GUIDE).

    :param recalled_facts: факты из давней части чата, отобранные по сходству с
        текущей репликой (см. horae_recall.rank_facts), по убыванию score. Пусто —
        блок не добавляется.
    :param history_ids: id сообщений по элементам history. Если известны, из
        recalled_facts отсеиваются факты, чей источник модель и так видит
        дословно — считая уже ПОСЛЕ обрезки истории по бюджету; остаётся не
        больше horae_recall.TOP_K.

    :param horae: блоки Horae State Engine (horae_engine.HoraeParts) или None:
        правила тегов (в системный промпт или хвост), блок состояния сюжета
        (хвост, после мастер-снимка), кандидаты воспоминаний (отсев — после
        обрезки истории, как у фактов) и напоминание формата (перед фокусом).

    :param files_window: окно файлов — из скольких последних сообщений истории
        модель получает файлы (см. window_history_media); None — без ограничения.

    :param user_memory: блок «Память о пользователе» (user_memory.prompt_block):
        общие сведения о самом собеседнике для всех его чатов. Идёт в системный
        промпт сразу после персоны — он стабилен, и кэш промпта не страдает.

    :param report: если передан словарь, функция складывает в него разбор хода:
        вес каждого блока, сработавшие записи памяти и что срезал бюджет. Заполняется
        ПО ХОДУ сборки теми же значениями, что уходят в модель, поэтому инспектор
        показывает реальный ход, а не его реконструкцию. На результат не влияет.
    """
    # 1. Текст, по которому ищем триггеры памяти: текущее сообщение + хвост истории.
    recent_text = user_message + "\n" + "\n".join(
        _plain_text(m.get("content")) for m in history[-_TRIGGER_WINDOW:]
    )
    activated = _scan_text_for_triggers(recent_text, horae_records)
    # Авто-сводку сюжета (category=summary) вынимаем из общего блока — она пойдёт
    # ОТДЕЛЬНЫМ recency-блоком в конец, где влияет сильнее (иначе тонула в начале).
    summary_recs = [r for r in activated if r.category == "summary"]
    lore_recs = [r for r in activated if r.category != "summary"]

    # 2. Системный промпт = паспорт персонажа + персона + лор Horae + правила поведения.
    part_character = _render_character_block(character)
    part_persona = _render_persona_block(persona)
    part_user_memory = (user_memory or "").strip()
    part_horae = _render_horae_block(lore_recs)
    part_behaviour = ASSISTANT_GUIDE if ooc else BEHAVIOR_GUIDE
    part_style = ASSISTANT_STYLE_GUIDE if ooc else STYLE_GUIDE
    horae_rules = (getattr(horae, "rules", "") or "") if horae is not None else ""
    rules_in_tail = bool(horae_rules and getattr(horae, "rules_in_tail", False))
    if horae_rules:
        # STYLE_GUIDE запрещает HTML-разметку, и без оговорки модель читала
        # служебные теги Horae как HTML и «послушно» их не писала.
        part_style = part_style + HORAE_STYLE_NOTE
    part_horae_rules = horae_rules if (horae_rules and not rules_in_tail) else ""
    system_parts = [part_character, part_persona, part_user_memory, part_horae, part_behaviour,
                    part_style, part_horae_rules]
    system_prompt = "\n\n".join(p for p in system_parts if p)

    if report is not None:
        # estimate_tokens возвращает max(1, ...), поэтому пустой блок отчитался бы
        # одним токеном. В инспекторе это была бы ложь: «Персона: 1 токен» там, где
        # персоны нет вовсе. Пустое весит ноль.
        def _w(t):
            return estimate_tokens(t) if (t or "").strip() else 0

        report["blocks"] = [
            {"key": "character", "label": "Паспорт персонажа",
             "tokens": _w(part_character), "text": part_character},
            {"key": "persona", "label": "Персона пользователя",
             "tokens": _w(part_persona), "text": part_persona},
            {"key": "user_memory", "label": "Память о пользователе (все чаты)",
             "tokens": _w(part_user_memory), "text": part_user_memory},
            {"key": "horae", "label": "Память Horae (лор)",
             "tokens": _w(part_horae), "text": part_horae},
            {"key": "guides", "label": "Инструкции поведения и стиля",
             "tokens": _w(part_behaviour) + _w(part_style),
             "text": part_behaviour + "\n\n" + part_style},
            {"key": "horae_rules", "label": "Правила тегов Horae",
             "tokens": _w(part_horae_rules), "text": part_horae_rules},
        ]
        report["system_prompt"] = system_prompt
        report["system_tokens"] = estimate_tokens(system_prompt) if system_prompt.strip() else 0
        report["ooc"] = bool(ooc)
        # Сработавшие записи памяти: по каким словам вызваны и что это было.
        report["horae"] = [
            {"title": r.title or r.category, "category": r.category,
             "always_on": bool(r.always_on), "priority": r.priority,
             "keywords": list(r.keywords or []), "scope": r.scope,
             "tokens": _w(r.content)}
            for r in activated
        ]
        report["horae_total"] = len(horae_records)

    # 3. Всё, что не зависит от обрезки истории, собирается ДО неё, и его вес —
    # «несжимаемый» резерв бюджета: системный промпт, аватары, база знаний
    # (текст и медиа), блок мастер-снимка, статичный хвост и текущее сообщение.
    #
    # ПОЧЕМУ: раньше резерв считал только системный промпт и реплику, и история
    # резалась так, будто остального нет. Снимок (до 12 000 токенов, а разделы
    # 2–4 растут без сжатия), база знаний с медиа и аватары шли СВЕРХ бюджета:
    # при бюджете 30 000 в модель уходило 34–41 тыс. токенов, а бюджет,
    # выставленный под лимит модели, давал «context length exceeded» на каждом
    # ходу (финальное ревью, I-1). Кэш промпта резерв не сбивает: он меняется
    # вместе со снимком, а на этом ходу граница окна и так сдвигается.
    #
    # Не резервируются два блока хвоста, которые зависят от самой обрезки:
    # вспомненные факты (нужнее всего факты из срезанных сообщений, отбор — по
    # границе обрезки и текущей реплике) и манифест файлов (считает вложения
    # оставшейся истории). Манифест — одна строка. Факты — не больше TOP_K по
    # MAX_FACT_CHARS символов (≈ 800 токенов русского текста), и блок есть лишь
    # на ходах, где что-то вспомнилось: резерв по потолку отнимал бы у истории
    # эти сотни токенов на КАЖДОМ ходу, а резерв по фактическому размеру двигал
    # бы границу окна от реплики к реплике и сбивал кэш. Возможный перерасход
    # бюджета — этот потолок.
    # Аватары: показываем нейросети внешность персонажа и пользователя (если включено).
    # Список держим отдельно — его вес идёт в Tier 1 монитора токенов.
    avatar_msgs = (
        _avatar_messages(character, character_avatar, persona_avatar) if send_avatars else []
    )
    # База знаний — ДО истории и явно ОТДЕЛЕНА от диалога (см. knowledge_block).
    # Список тоже держим отдельно: в Tier 1 монитора он идёт целиком.
    # Медиа базы знаний — не больше четверти окна (час аудио в справочнике
    # иначе вытеснил бы всю историю на каждом ходу). До knowledge_block: и
    # резерв бюджета, и сам запрос считают уже урезанный список.
    if knowledge_media:
        knowledge_media = cap_history_media(list(knowledge_media), token_budget // 4, step=1)
    knowledge_msgs = knowledge_block(knowledge_text, knowledge_media)
    # Хвост — в два приёма: блок снимка первым, статичные блоки последними, а
    # между ними после обрезки встанут факты и манифест (порядок хвоста прежний).
    snapshot_head = snapshot_before_history()
    snapshot_tail = _summary_tail(
        summary_recs,
        state_follows=horae is not None and bool((getattr(horae, "state_block", "") or "").strip()),
        before_history=snapshot_head,
    )
    static_tail = _static_tail(
        character, character_avatar=character_avatar, persona_avatar=persona_avatar,
        send_avatars=send_avatars, web_access=web_access, user_time=user_time,
        author_note=author_note, post_history_instructions=post_history_instructions,
        global_instructions=global_instructions, ooc=ooc,
        user_attachments_content=user_attachments_content, diary=diary,
    )
    # Horae: блок состояния сюжета (и правила, если они в хвосте) — сразу
    # после мастер-снимка; напоминание формата — последним перед фокусом, в
    # сильнейшей позиции. От обрезки истории они не зависят — резервируются.
    horae_tail: list[tuple[str, str]] = []
    if horae is not None:
        if (getattr(horae, "state_block", "") or "").strip():
            horae_tail.append(("horae_state", horae.state_block.strip()))
        if rules_in_tail:
            horae_tail.append(("horae_rules", horae_rules))
        reminder = (getattr(horae, "reminder", "") or "").strip()
        if reminder:
            static_tail.insert(max(0, len(static_tail) - 1), ("horae_reminder", reminder))
    current_content = (user_attachments_content if user_attachments_content is not None
                       else user_message)
    reserved = (
        (estimate_tokens(system_prompt) if system_prompt else 0)
        + sum(estimate_content_tokens(m.get("content")) for m in avatar_msgs + knowledge_msgs)
        + sum(estimate_tokens(text) for _, text in snapshot_tail + horae_tail + static_tail)
        + estimate_content_tokens(current_content)
    )

    # 4. Обрезаем историю под бюджет: свежие сообщения важнее старых.
    #
    # Файлы истории весят для модели по-настоящему (минута голосового ≈ 2 тыс.
    # токенов, видео — десятки тысяч), и одно тяжёлое видео вытеснило бы из
    # окна текст десятков сообщений. Поэтому файлам — не больше половины
    # бюджета: от свежих к старым, дальше вместо файла пометка, а текст
    # сообщения остаётся.
    # Окно файлов (настройка «Файлы из последних сообщений»): даже ссылкой файл
    # стоит токенов на каждом ходу, и человек сам решает, сколько их держать.
    marks_before = [_count_marks([m]) for m in history]
    history = window_history_media(history, files_window)
    marks_after = [_count_marks([m]) for m in history]
    history = cap_history_media(history, token_budget // 2)
    #
    # ЭКОНОМИЯ: граница обрезки квантуется по ступеням (см. stable_trim_start) —
    # тогда начало запроса не меняется от хода к ходу и попадает в кэш промпта
    # провайдера со скидкой 75–90%. Что выпало — держит авто-сводка сюжета.
    costs = [estimate_content_tokens(m.get("content")) for m in history]
    start = stable_trim_start(costs, token_budget, reserved=reserved)
    # Несжимаемая часть (крупный файл реплики, база знаний) могла съесть весь
    # бюджет — последние реплики диалога модель видит всё равно, иначе она
    # отвечала бы без контекста вовсе.
    start = min(start, max(0, len(history) - _MIN_HISTORY_TAIL))
    if report is not None:
        # Файлы за окном — только у сообщений, которые модель видит: у
        # обрезанных бюджетом файлов и так нет, окно их не «сэкономило».
        report["files_window"] = files_window
        report["files_windowed"] = sum(a - b for a, b in zip(marks_before[start:], marks_after[start:]))
    trimmed_history: list[dict] = [
        {"role": m["role"], "content": m["content"]} for m in history[start:]
    ]
    recalled_facts = _visible_recalled(recalled_facts, history_ids, len(history), start)
    horae_recalled: list[dict] = []
    if horae is not None and getattr(horae, "recall", None):
        from backend import horae_vector

        top_k = int((getattr(horae, "recall_settings", None) or {}).get("recall_top_k") or 5)
        horae_recalled = horae_vector.visible(horae.recall, history_ids, len(history), start, top_k)

    if report is not None:
        report["recalled"] = [
            {"content": f.get("content", ""), "score": f.get("score"),
             "similarity": f.get("similarity")}
            for f in recalled_facts
        ]
        report["horae_recall"] = [
            {"mid": c.get("mid"), "similarity": c.get("similarity"), "score": c.get("score"),
             "source": c.get("source"), "full": bool(c.get("full")), "carried": bool(c.get("carried"))}
            for c in horae_recalled
        ]
        if horae is not None:
            report["horae_state"] = dict(getattr(horae, "report", None) or {})
        report["history"] = {
            "total": len(history),
            "included": len(trimmed_history),
            "trimmed": start,
            "tokens": sum(costs[start:]),
            "tokens_trimmed": sum(costs[:start]),
        }
        report["user_message_tokens"] = estimate_tokens(user_message) if (user_message or "").strip() else 0
        report["budget"] = token_budget
        report["knowledge_tokens"] = estimate_tokens(knowledge_text) if (knowledge_text or "").strip() else 0

    # 5. Финальная сборка messages.
    messages: list[dict] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.extend(avatar_msgs)
    messages.extend(knowledge_msgs)
    # Снимок памяти — после неизменных блоков (системный промпт, аватары, база
    # знаний) и перед историей: меняется редко, поэтому берётся из кэша
    # провайдера (snapshot_before_history).
    head_blocks: list[tuple[str, str]] = list(snapshot_tail) if snapshot_head else []
    head = [{"role": "system", "content": text} for _, text in head_blocks]
    messages.extend(head)
    messages.extend(trimmed_history)

    # ===== Переинъекция в КОНЕЦ (сильнейшая позиция — recency bias) =====
    # Здесь всё, что должно «весить» на ответ несмотря на длину истории: сводка
    # сюжета, якорь характера, post-history инструкции, заметка автора, файлы.
    # Блоки — парами (ключ, текст): в модель уходит текст, ключ (snapshot,
    # recalled, anchor, …) нужен только отчёту — монитор токенов делит хвост
    # по уровням памяти (§7 спеки).
    tail_blocks: list[tuple[str, str]] = ([] if snapshot_head else list(snapshot_tail)) + horae_tail

    # Факты из давней части чата, похожие на текущую реплику. Нет таких — нет и
    # блока: пустой или натянутый блок памяти модель охотно «дополняет» выдумкой.
    if recalled_facts:
        from backend.horae_recall import render_recalled

        recalled_block = render_recalled(recalled_facts)
        if recalled_block:
            tail_blocks.append(("recalled", recalled_block))
    # Вспомнившиеся события Horae (из сообщений, которых модель уже не видит).
    if horae_recalled:
        from backend import horae_vector

        recall_block = horae_vector.render(
            horae_recalled, current_date=getattr(horae, "current_date", "") or "",
            calendar=getattr(horae, "calendar", None))
        if recall_block:
            tail_blocks.append(("horae_recall", recall_block))

    # Манифест приложенных файлов + напоминание изучать их.
    manifest = _attachment_manifest(trimmed_history, user_attachments_content)
    if manifest:
        tail_blocks.append(("manifest", manifest))

    tail_blocks.extend(static_tail)
    tail = [{"role": "system", "content": text} for _, text in tail_blocks]
    tail_keys = [key for key, _ in tail_blocks]
    messages.extend(tail)

    if report is not None:
        # Хвост — то, что переинъектируется в конец: сводка сюжета, заметка автора,
        # якорь характера, post-history. Именно он сильнее всего влияет на ответ,
        # поэтому в инспекторе он показан отдельно, а не растворён в системном блоке.
        # strict: блок, добавленный в tail мимо tail_blocks, без strict молча
        # сдвинул бы ключи всех следующих блоков и выронил бы последний из
        # отчёта (а с ним tail_tokens и tiers) — инспектор врал бы без ошибки.
        # Снимок перед историей учитывается вместе с хвостом: для монитора это
        # тот же уровень памяти, меняется только место в запросе.
        report["tail"] = [
            {"key": key,
             "tokens": estimate_content_tokens(m.get("content")),
             "text": m.get("content") if isinstance(m.get("content"), str) else ""}
            for key, m in zip([k for k, _ in head_blocks] + tail_keys, head + tail, strict=True)
        ]
        report["tail_tokens"] = sum(b["tokens"] for b in report["tail"])
        report["total_tokens"] = sum(
            estimate_content_tokens(m.get("content")) for m in messages
        )
        report["messages"] = len(messages)
        report["tiers"] = _context_tiers(
            report, avatar_msgs=avatar_msgs, knowledge_msgs=knowledge_msgs,
            window_tokens=sum(costs[start:]),
            user_message=user_message, user_attachments_content=user_attachments_content,
            token_budget=token_budget, window_messages=len(trimmed_history), trimmed=start,
        )

    # Текущее сообщение: либо мультимодальный контент, либо просто текст.
    messages.append(
        {
            "role": "user",
            "content": user_attachments_content
            if user_attachments_content is not None
            else user_message,
        }
    )
    return messages


# Русские названия дней недели для блока «время пользователя».
_RU_WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


# Смещение вида «+03:00», «UTC+3», «GMT-5:30».
_TZ_OFFSET_RE = _re.compile(r"(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?")


def chat_tzinfo(name):
    """
    Часовой пояс чата (ChatSession.timezone) как tzinfo: IANA-имя
    (Europe/Moscow) или смещение ("+03:00", "UTC+3"). Пусто, неизвестное имя
    или невозможное смещение -> None.

    Единственный разборщик пояса: им пользуются и блок «время пользователя»
    (session_user_time), и строки пакета памяти (memory_service). Раньше
    разбор жил в двух копиях, и обе падали на смещении от 24 часов («UTC+25»,
    «+24», «+23:99»): timezone() бросает ValueError, а try охватывал только
    ZoneInfo. Пояс — свободный ввод в настройках чата, так что опечатка
    роняла сборку контекста на каждом ходу, а память чата замирала.
    """
    from datetime import timedelta, timezone as _tz

    name = (name or "").strip()
    if not name:
        return None
    m = _TZ_OFFSET_RE.fullmatch(name)
    try:
        if m:
            sign = -1 if m.group(1) == "-" else 1
            return _tz(sign * timedelta(hours=int(m.group(2)), minutes=int(m.group(3) or 0)))
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 — смещение от 24 ч, нет такого пояса или базы tzdata
        return None


def session_user_time(session) -> str:
    """
    Текущее время пользователя по часовому поясу чата (session.timezone).
    Поддерживаются IANA-имена (Europe/Moscow) и смещения ("+03:00", "UTC+3").
    Пустая настройка или неизвестный пояс -> "" (блок времени не добавляется):
    опечатка в поясе не должна ронять ход.
    """
    from datetime import datetime

    tz_name = (getattr(session, "timezone", "") or "").strip()
    tzinfo = chat_tzinfo(tz_name)
    if tzinfo is None:
        return ""
    now = datetime.now(tzinfo)
    return f"{now.strftime('%H:%M')}, {_RU_WEEKDAYS[now.weekday()]} {now.strftime('%d.%m.%Y')} ({tz_name})"


# ----------------------------------------------------------------------------
# DB-обёртка: тянет персонажа, записи Horae и историю из БД, затем зовёт
# чистую assemble_context(). Используется и веб-сервером, и Telegram-ботом.
# ----------------------------------------------------------------------------
async def _load_horae_records(session_db, session_id: int, character_id=None) -> list[HoraeRecord]:
    """
    Активные записи памяти:
      * привязанные к этой сессии (session_id);
      * лорбук персонажа (character_id) — из карточки SillyTavern;
      * глобальные (session_id и character_id оба NULL).
    """
    from sqlalchemy import and_, or_, select

    from backend.models import HoraeEntry

    conds = [
        HoraeEntry.session_id == session_id,
        and_(HoraeEntry.session_id.is_(None), HoraeEntry.character_id.is_(None)),
    ]
    if character_id is not None:
        # Лорбук персонажа — записи без чата. Запись с чатом И персонажем
        # действует только в своём чате (как её показывает список лорбука),
        # а не во всех чатах этого персонажа.
        conds.append(and_(HoraeEntry.session_id.is_(None), HoraeEntry.character_id == character_id))

    q = select(HoraeEntry).where(
        HoraeEntry.enabled == True,  # noqa: E712
        or_(*conds),
    )
    rows = (await session_db.execute(q)).scalars().all()
    return [
        HoraeRecord(
            category=r.category,
            title=r.title,
            content=r.content,
            keywords=r.keywords or [],
            always_on=r.always_on,
            enabled=r.enabled,
            priority=r.priority,
            scope="session" if r.session_id else ("character" if r.character_id else "global"),
        )
        for r in rows
    ]


async def _load_persona_and_note(session_db, session) -> tuple[dict | None, str]:
    """Достаёт персону пользователя и заметку автора для сессии.

    Аватар персоны: сначала свой (Persona.avatar_path), иначе — аватар аккаунта
    владельца чата (чтобы модель «видела» пользователя, даже если у персоны своей
    картинки нет). Так аватарка персоны реально доходит до нейросети.
    """
    from backend.models import Persona, User

    owner_avatar = None
    if getattr(session, "owner_id", None):
        u = await session_db.get(User, session.owner_id)
        if u and _is_image(u.avatar_path):
            owner_avatar = u.avatar_path

    persona = None
    if session.persona_id:
        p = await session_db.get(Persona, session.persona_id)
        if p:
            persona = {
                "name": p.name,
                "description": p.description,
                "avatar": p.avatar_path if _is_image(p.avatar_path) else owner_avatar,
            }
    elif owner_avatar:
        # Персона не выбрана, но у пользователя есть аватар — покажем хотя бы его.
        persona = {"name": "", "description": "", "avatar": owner_avatar}
    return persona, session.author_note or ""


async def build_context_from_db(
    session_db,
    session,
    character,
    user_message: str,
    attachments_content,
    token_budget: int,
    history: list[dict] | None = None,
    send_avatars: bool = False,
    web_access: bool = False,
    knowledge_chars: int | None = None,
    global_instructions: str = "",
    assistant_mode: bool = False,
    report: dict | None = None,
    history_ids: list[int | None] | None = None,
    horae_tags: bool = True,
    params=None,
) -> list[dict]:
    """
    Достаёт из БД память Horae, персону, заметку автора и историю сообщений,
    после чего вызывает чистую assemble_context().

    :param params: параметры генерации хода — по модели из них видно, работает
        ли хранилище файлов (media_refs). Не работает — файлы, которые всё равно
        уйдут пометкой, заранее становятся пометкой и не занимают окно.

    :param horae_tags: False — путь, где модель не должна писать теги Horae
        (канвас): правила и напоминание не добавляются, блок состояния — да.

    :param assistant_mode: постоянный тумблер «без отыгрыша» из интерфейса. Работает
        вместе с разовой пометкой ((…)) / /ooc в самом сообщении — сработает любое
        из двух. Разбор пометки живёт ЗДЕСЬ, а не в обработчике веб-запроса, чтобы
        режим одинаково действовал во всех путях: чат, Telegram, регенерация, retry.

    :param session: ORM-объект ChatSession (нужны его id, persona_id, author_note).
    :param history: если None — берём всю историю сессии из БД. Можно передать свою
        (например, для «регенерации» — историю БЕЗ последнего ответа ассистента).
    :param history_ids: id сообщений по элементам переданной history. По ним
        активное окно памяти решает, что уже учтено сводкой и может уйти из
        контекста. Не передали — из переданной истории ничего не выбрасывается.

    ВАЖНО: при обычном ходе вызывать ДО сохранения нового сообщения пользователя,
    иначе оно задвоится в истории.
    """
    from sqlalchemy import select
    from sqlalchemy.orm import defer

    from backend.models import Message

    # Пометка «вне роли» в самой реплике. Из текста её убираем: модели она ничего
    # не говорит, а вот в сохранённом сообщении остаётся — пользователь видит в
    # истории, что этот ход шёл без отыгрыша.
    marked_ooc, clean_message = detect_ooc(user_message)
    ooc = bool(assistant_mode or marked_ooc)
    if marked_ooc and clean_message != user_message:
        attachments_content = _replace_first_text(
            attachments_content, user_message, clean_message
        )
        user_message = clean_message

    persona, author_note = await _load_persona_and_note(session_db, session)
    from backend import user_memory as _user_memory

    about_user = await _user_memory.prompt_block(session_db, session)
    from backend import diary as _diary

    diary_block = await _diary.prompt_block(session_db, session)
    # База знаний чата (справочные файлы) — доступна модели в каждом ходе.
    from backend.knowledge import build_knowledge

    knowledge_text, knowledge_media = await build_knowledge(
        session_db, session.id, knowledge_chars
    )
    # Глобальные инструкции обхода (общие для всех персонажей) — грузим здесь,
    # чтобы они применялись во ВСЕХ режимах: веб, Telegram, регенерация, retry.
    if not global_instructions:
        from backend.censorship import load_global_instructions

        global_instructions = await load_global_instructions(session_db)

    # Момент состояния Horae: история передана вызывающим (перегенерация,
    # «Продолжить», retry) — состояние на её последнее сообщение, без меты
    # ответа, который сейчас пишется заново (skipLast плагина).
    horae_until = None
    if history is None:
        # Свайпы и мета Horae истории здесь не нужны (messages_to_history берёт
        # роль, текст и вложения), а их JSON — самое тяжёлое в строке: на длинном
        # чате его разбор держал цикл событий сотни миллисекунд, и ответ соседа
        # замирал.
        hq = (
            select(Message)
            .options(defer(Message.swipes), defer(Message.horae))
            .where(Message.session_id == session.id)
            .order_by(Message.id)
        )
        msgs = (await session_db.execute(hq)).scalars().all()
        # Вложения истории — заготовками (данные не читаются): ссылками, целиком
        # или пометкой их сделает stream_completion (см. backend/media_refs.py).
        history = await messages_to_history_db(session_db, msgs)
        history_ids = [m.id for m in msgs]
    elif history_ids is None or len(history_ids) != len(history):
        # id переданной истории неизвестны. Угадывать их («первые N сообщений
        # чата») нельзя: история, собранная не с начала чата или с пропусками,
        # сопоставилась бы со ЧУЖИМИ id, и окно молча выбросило бы сообщения,
        # которых нет в сводке. Неизвестный id окно не выбрасывает никогда.
        history_ids = [None] * len(history)
    else:
        known = [i for i in history_ids if i]
        horae_until = max(known) if known else None

    history, history_ids, recalled, squeeze = await _long_memory(
        session_db, session, history, history_ids, user_message, report
    )
    # Хранилище файлов для модели этого хода не работает — файлы сверх лимита
    # «целиком» уйдут пометкой; решаем это сейчас, чтобы их вес в токенах не
    # занимал окно зря (тот же отбор, что сделает stream_completion).
    try:
        from backend import media_refs
        from backend.settings_service import get_connection as _get_conn

        route = media_refs.route_for(params, await _get_conn(session_db))
        if not media_refs.usable(route):
            both = media_refs.prune_unsendable(list(knowledge_media or []) + list(history), route)
            knowledge_media, history = both[:len(knowledge_media or [])], both[len(knowledge_media or []):]
    except Exception:  # noqa: BLE001 — оценка файлов не роняет ход
        import logging

        logging.getLogger("aichat.media").exception("Отбор файлов хода не удался")
    records = await _load_horae_records(
        session_db, session.id, getattr(character, "id", None)
    )
    horae_parts = await _horae_parts(
        session_db, session, character, until=horae_until, ooc=ooc, tags=horae_tags,
        user_message=user_message, history_ids=history_ids, report=report,
        snapshot_upto=squeeze["snapshot_upto"],
    )

    char_dict = {
        "name": character.name,
        "description": character.description,
        "personality": character.personality,
        "scenario": character.scenario,
        "system_prompt": character.system_prompt,
        "mes_example": getattr(character, "mes_example", "") or "",
    }

    # Сборка — чистая функция над готовыми данными, но на большом чате это
    # сотни миллисекунд Python (лорбук, оценка токенов, окно). В отдельном
    # потоке цикл событий получает управление каждые несколько миллисекунд —
    # ответы, которые сейчас идут в других чатах, не замирают.
    return await asyncio.to_thread(functools.partial(
        assemble_context,
        character=char_dict,
        horae_records=records,
        history=history,
        user_message=user_message,
        user_attachments_content=attachments_content,
        persona=persona,
        author_note=author_note,
        token_budget=token_budget,
        character_avatar=character.avatar_path,
        persona_avatar=(persona or {}).get("avatar"),
        send_avatars=send_avatars,
        user_time=session_user_time(session),
        post_history_instructions=getattr(character, "post_history_instructions", "") or "",
        web_access=web_access,
        knowledge_text=knowledge_text,
        knowledge_media=knowledge_media,
        global_instructions=global_instructions,
        ooc=ooc,
        recalled_facts=recalled,
        history_ids=history_ids,
        report=report,
        horae=horae_parts,
        user_memory=about_user,
        files_window=resolve_files_window(params),
        diary=diary_block,
    ))


async def _horae_parts(session_db, session, character, *, until, ooc, tags, user_message,
                       history_ids, report, snapshot_upto: int = 0):
    """
    Блоки Horae State Engine для хода (horae_engine.context_parts) или None.
    Как и долгая память, Horae не имеет права ронять ход: любой сбой — ход
    без блоков Horae, а в отчёте инспектора — пометка об ошибке.
    """
    import logging

    try:
        from backend import horae_engine
        from backend.settings_service import get_connection

        return await horae_engine.context_parts(
            session_db, session, character, until=until, ooc=ooc, tags=tags,
            user_message=user_message, connection=await get_connection(session_db),
            history_ids=history_ids, snapshot_upto=snapshot_upto,
        )
    except Exception:  # noqa: BLE001
        logging.getLogger("aichat.horae").exception("Horae чата %s не собрался", session.id)
        if report is not None:
            report["horae_state"] = {"enabled": True, "error": True}
        return None


async def _compression(session_db, session) -> dict | None:
    """
    Кто обновляет сжатие этого чата (horae_engine.chat_compression) и свёртки
    Хроники. Сбой — None: ход идёт только со снимком, как было до Хроники.
    """
    try:
        from backend import horae_engine

        data = await horae_engine.load_chat_data(session_db, session.id)
        info = await horae_engine.chat_compression(session_db, session, data=data)
        info["summaries"] = data.get("summaries") or []
        return info
    except Exception:  # noqa: BLE001
        return None


def _horae_covered(history_ids, info: dict, snapshot: int) -> int:
    """
    Указатель «учтено до»: всё до отметки мастер-снимка плюс то, что подряд
    за ней покрыто активными свёртками Хроники (настройка summary_hides —
    «/hide» плагина). Снимок и свёртки делят историю по времени, поэтому окно
    выбрасывает покрытое хоть кем-то из них.
    """
    from backend import horae_engine

    if not (info.get("summaries") and info.get("summary_hides")):
        return snapshot
    entries = [(i, None, None, False) for i in history_ids or [] if i]
    return horae_engine.covered_pointer(entries, info["summaries"], snapshot)


async def _long_memory(session_db, session, history, history_ids, user_message, report):
    """
    Слои 1 и 3 долгой памяти (см. horae_recall): активное окно и отбор фактов.

    Возвращает (история, id её сообщений, факты-кандидаты, сжатие). Кандидаты —
    все факты выше порога; какие из них в контексте лишние, решает
    assemble_context после обрезки по бюджету. Сжатие — {"engine", "snapshot_upto"}:
    кто в чате обновляет сжатие (horae_engine.compression_engine) и до какого
    сообщения историю несёт мастер-снимок этого хода (0 — снимка в ходе нет).
    Любой сбой здесь не мешает ходу — тогда история идёт целиком, а фактов нет,
    то есть поведение как до памяти.
    Импорты тоже внутри try: сломанный или недостающий модуль памяти раньше
    ронял КАЖДЫЙ ход чата вместо того, чтобы просто выключить память.
    """
    import logging

    # Отчёт для инспектора заполняется сразу: и при сбое клиент видит, что
    # память не сработала, а не пустое место.
    memo = {
        "window": 0, "dropped": 0, "covered_upto": 0,
        "facts_enabled": False, "facts_mode": "off",
    }
    if report is not None:
        report["memory"] = memo
    squeeze = {"engine": "snapshot", "snapshot_upto": 0}
    try:
        from sqlalchemy import select

        from backend import horae_recall
        from backend.models import AppSetting, HoraeEntry
        from backend.settings_service import get_connection

        ui_row = await session_db.get(AppSetting, "ui")
        ui = ui_row.value if ui_row and isinstance(ui_row.value, dict) else {}
        try:
            window = int(ui.get("memory_window", horae_recall.DEFAULT_WINDOW))
        except (TypeError, ValueError):
            window = horae_recall.DEFAULT_WINDOW
        use_facts = ui.get("horae_facts") is not False

        # Указатель «учтено до» берём только у сводки, которая РЕАЛЬНО идёт в
        # контекст: включённой и «всегда активной». Выключенная не идёт вовсе, а
        # без always_on авто-запись не подмешивается никогда — её единственное
        # ключевое слово «__auto__» в тексте не встречается. Раньше хватало
        # enabled: пользователь снимал «всегда» с записи «Память чата (авто)»,
        # блок хроники пропадал, а окно продолжало выбрасывать старую переписку
        # как «пересказанную» — она не оставалась ни дословно, ни в пересказе.
        entry = (await session_db.execute(
            select(HoraeEntry).where(
                HoraeEntry.session_id == session.id, HoraeEntry.category == "summary",
                HoraeEntry.enabled == True,  # noqa: E712
                HoraeEntry.always_on == True,  # noqa: E712
            )
        )).scalars().first()
        # И только у сводки нового формата: указатель сводки до 2.4.0 врёт о
        # покрытии (см. horae_recall.SUMMARY_FORMAT). Легаси-метку «last:N» из
        # keywords здесь тоже намеренно НЕ читаем — по той же причине.
        covered = horae_recall.trusted_pointer(entry.meta if entry is not None else None)
        # Снимок несёт историю до своей отметки, свёртки Хроники — после неё
        # (кто из них обновляется дальше, решает compression_engine). Окно
        # выбрасывает покрытое хоть кем-то, лента Хроники не повторяет снимок.
        squeeze["snapshot_upto"] = covered
        info = await _compression(session_db, session)
        if info is not None:
            squeeze["engine"] = info["engine"]
            covered = _horae_covered(history_ids, info, covered)

        start = horae_recall.window_start(history_ids, covered, window)

        recalled: list[dict] = []
        stats: dict = {}
        if use_facts:
            # Запрос к памяти — текущая реплика, а хвост разговора идёт
            # отдельно: он помогает понять «а что с ним?», но сам по себе факт
            # не вспоминает. Слитые в один текст, они давали блок памяти почти
            # на каждом ходу: прошлая реплика персонажа всегда называет героев.
            context = "\n".join(
                _plain_text(m.get("content")) for m in reversed(history[-2:])
            )
            known_ids = [i for i in history_ids if i]
            # Факты из сообщений, которые модель увидит дословно, отсеивает
            # assemble_context — уже ПОСЛЕ обрезки по бюджету. Раньше отсекали
            # здесь по началу окна: при memory_window = 0 это были все факты
            # чата, а сообщения, срезанные бюджетом внутри окна, не попадали ни
            # в контекст, ни в память. Поэтому здесь берём всех кандидатов.
            recalled = await horae_recall.recall(
                session_db, session.id, user_message, await get_connection(session_db),
                newest_id=known_ids[-1] if known_ids else 0,
                context=context, top_k=None, stats=stats,
            )
        memo.update(
            window=window, dropped=start, covered_upto=covered, facts_enabled=use_facts,
            engine=squeeze["engine"], snapshot_upto=squeeze["snapshot_upto"],
            facts_mode=stats.get("mode", "lexical") if use_facts else "off",
            facts_candidates=stats.get("candidates", 0),
            facts_backfilling=bool(stats.get("backfilling")),
        )
        return history[start:], history_ids[start:], recalled, squeeze
    except Exception:  # noqa: BLE001 — память не должна ронять ход
        logging.getLogger("aichat.horae").exception("Долгая память чата %s не собралась", session.id)
        memo.update(dropped=0, facts_mode="off", error=True)
        return history, history_ids, [], squeeze
