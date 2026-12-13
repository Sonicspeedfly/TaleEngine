"""
Pydantic-схемы (DTO) для валидации входящих/исходящих данных API.

Отделяем их от ORM-моделей (backend/models.py), чтобы менять формат API
независимо от схемы БД.
"""
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class GenerationParams(BaseModel):
    """
    Параметры генерации, которыми управляет UI.

    ВАЖНО (см. Шаг 5 в README): чтобы добавить новый параметр генерации, достаточно
    дописать поле сюда — и оно автоматически прокинется в LiteLLM (backend/llm_gateway.py),
    без правок самой логики вызова.
    """
    model: Optional[str] = None
    temperature: Optional[float] = Field(default=None, ge=0, le=2)
    top_p: Optional[float] = Field(default=None, ge=0, le=1)
    top_k: Optional[int] = Field(default=None, ge=0)
    # Лимит длины ОДНОГО ОТВЕТА (вывода). НЕ память и не вход: рассуждения
    # «думающих» моделей тратят этот же лимит.
    max_tokens: Optional[int] = Field(default=None, ge=1)
    repetition_penalty: Optional[float] = Field(default=None, ge=0)
    # Окно контекста: сколько токенов ИСТОРИИ диалога видит модель на каждый ход
    # («память»). Не передаётся провайдеру — управляет обрезкой истории у нас.
    context_tokens: Optional[int] = Field(default=None, ge=1000, le=2_000_000)
    # Окно файлов: из скольких последних сообщений истории модель получает
    # файлы (фото, голосовые, видео, документы). Старше — пометка с именем
    # файла: даже ссылкой файл стоит токенов на КАЖДОМ ходу (видео — десятки
    # тысяч). Файлы сообщения, на которое идёт ответ, уходят всегда. 0 — только
    # они, -1 — файлы всего чата, который видит модель. None — FILES_WINDOW из
    # .env. Провайдеру не передаётся. (Прежние history_files_mb /
    # history_files_turns в старых пресетах pydantic игнорирует.)
    files_window: Optional[int] = Field(default=None, ge=-1, le=10_000)
    # Потолок текста базы знаний В КОНТЕКСТЕ (символы; 0 — без ограничения).
    # База уходит в каждый запрос, поэтому её объём — постоянный расход на ход.
    # None — дефолт из .env (KNOWLEDGE_TEXT_CHARS).
    knowledge_chars: Optional[int] = Field(default=None, ge=0, le=1_000_000)
    frequency_penalty: Optional[float] = None
    presence_penalty: Optional[float] = None
    # Главный тумблер "Zero-Censorship": снимает настраиваемые фильтры провайдера.
    #
    # По умолчанию ВЫКЛючен. Раньше стояло True, и каждый новый пользователь
    # получал снятые фильтры, при этом сам интерфейс красил этот переключатель в
    # цвет опасности: два сигнала противоречили друг другу. Снятие фильтров это
    # осознанное решение владельца установки, а не то, что достаётся молча.
    # На уже сохранённые настройки существующих пользователей это не влияет:
    # их параметры грузятся поверх умолчаний.
    disable_safety: bool = False
    # Общий порог для ВСЕХ настраиваемых категорий Gemini (см. safety_policy.PRESETS):
    # "off" — фильтр выключен полностью (самый свободный, по умолчанию),
    # "none" — не блокировать, но оценивать, "high_only" — только явные нарушения,
    # "provider" — не передавать порог, решает провайдер. Действует, только если
    # disable_safety=True. НЕотключаемые фильтры Google (PROHIBITED_CONTENT, SPII,
    # BLOCKLIST, RECITATION) не снимаются ни одним из порогов.
    safety_preset: Optional[str] = None
    # Точечные пороги по категориям {HARM_CATEGORY_*: порог} — важнее пресета.
    # Нужны, когда душит одна конкретная категория, а остальные трогать не хочется.
    safety_overrides: Optional[dict[str, str]] = None
    # Показывать нейросети аватары (внешность персонажа и ролевика) как картинки.
    send_avatars: bool = False
    # Доступ в интернет: подключает инструмент веб-поиска (Google Search grounding
    # у Gemini) на КАЖДЫЙ запрос — модель сможет искать актуальную информацию.
    web_access: bool = False
    # Режим ассистента: весь чат идёт БЕЗ отыгрыша — снимается требование держать
    # образ и якорь роли из конца контекста. Для прикладных задач («напиши пост»,
    # «разбери код»), которые иначе проигрывают ролевой инструкции. Разовый аналог —
    # пометка ((…)) или /ooc в самом сообщении (см. horae_memory.detect_ooc).
    assistant_mode: bool = False
    # Рассуждения (thinking) модели: "" / "auto" — решает провайдер,
    # "disable" — выключить, "low"/"medium"/"high" — бюджет размышлений.
    # LiteLLM транслирует reasoning_effort в thinkingBudget у Gemini.
    reasoning_effort: Optional[str] = None
    # Включать рассуждения при работе с ФАЙЛАМИ: если reasoning_effort = авто,
    # а в запросе есть вложения (видео/фото/аудио/документ) — форсируем "medium".
    # Gemini местами «ленится» думать над файлами без явного бюджета.
    file_reasoning: bool = True
    # 2.34.0: модель может сама нарисовать или поправить картинку по ходу
    # разговора (инструмент chat_generate_or_edit_image, основной аккаунт).
    image_tool: bool = True
    # 2.36.0: Veo Studio — модель снимает ролики Veo, пишет музыку Lyria,
    # размечает речь и монтирует ffmpeg (только основной аккаунт).
    studio: bool = False
    # Сколько секунд Veo можно снять за один ответ (дорого).
    studio_veo_seconds: int = Field(default=24, ge=0, le=600)
    # 2.40.0: Canvas Studio. canvas_id — документ, открытый рядом с чатом (модель
    # видит его снимок и правки пользователя); doc_tools — инструменты документов:
    # auto (документ открыт или просят отчёт/статью/документ), on, off.
    canvas_id: Optional[int] = None
    doc_tools: Literal["auto", "on", "off"] = "auto"

    @field_validator("studio_veo_seconds", mode="before")
    @classmethod
    def _clamp_veo(cls, v):
        """Пустое/дробное/большое из поля ввода не должно ломать отправку во всех чатах."""
        try:
            return max(0, min(600, round(float(v))))
        except (TypeError, ValueError, OverflowError):
            return 24


class AttachmentIn(BaseModel):
    """Вложение к сообщению (картинка, аудио, видео или документ Word/PDF/текст)."""
    type: Literal["image", "audio", "video", "document"]
    # base64 (можно с префиксом data URI) или внешний URL.
    data: str = ""
    mime: Optional[str] = None
    # Имя файла (для документов: по нему определяем формат и показываем в чипе).
    name: Optional[str] = None
    # Файл уже лежит в черновике этого чата на сервере (2.20.0): вместо данных —
    # его id. Сервер берёт байты из черновика — второй загрузки нет.
    draft_fid: Optional[int] = None
    # Файл Media Vault (2.32.0): большое видео/аудио уже на сервере и в
    # хранилище Google — вместо данных его id. Сервер проверяет, что файл
    # принадлежит этому чату, и подставляет ссылку gs:// сам.
    media_id: Optional[str] = None
    # Заполняет только сервер (после проверки media_id): присланное клиентом
    # затирается в _resolve_draft_refs.
    ref_uri: Optional[str] = None
    vault_meta: Optional[dict] = None

    @model_validator(mode="before")
    @classmethod
    def _no_server_fields(cls, data):
        # ref_uri и vault_meta ставит ТОЛЬКО сервер (после проверки media_id):
        # из присланного клиентом они выкидываются в любом пути — канвас, арт,
        # будущие эндпоинты, даже если там забыли _resolve_vault.
        if isinstance(data, dict) and ("ref_uri" in data or "vault_meta" in data):
            data = {k: v for k, v in data.items() if k not in ("ref_uri", "vault_meta")}
        return data


class CharacterBase(BaseModel):
    name: str
    description: str = ""
    personality: str = ""
    scenario: str = ""
    first_message: str = ""
    system_prompt: str = ""
    mes_example: str = ""
    post_history_instructions: str = ""
    model: Optional[str] = None
    generation_params: dict[str, Any] = Field(default_factory=dict)


class CharacterCreate(CharacterBase):
    pass


class CharacterRead(CharacterBase):
    # from_attributes=True позволяет создавать схему прямо из ORM-объекта.
    model_config = ConfigDict(from_attributes=True)

    id: int
    # Аватар персонажа. Раньше поля здесь НЕ было, и API молча вырезал его из
    # ответов — аватарки «не были видны нигде», хотя в БД сохранялись.
    avatar_path: Optional[str] = None
    # Закреплён ли наверху списка. В модели хранится дата, наружу отдаём флаг:
    # схема читается из ORM (from_attributes), поэтому вычисляем его свойством.
    pinned: bool = False
    # Голос персонажа (2.39.0) — нормализованный backend/speech.char_voice.
    voice: Optional[dict[str, Any]] = None


class HoraeEntryBase(BaseModel):
    category: str = "lore"
    title: str = ""
    content: str = ""
    keywords: list[str] = Field(default_factory=list)
    always_on: bool = False
    enabled: bool = True
    priority: int = 0
    session_id: Optional[int] = None
    character_id: Optional[int] = None


class HoraeEntryCreate(HoraeEntryBase):
    pass


class HoraeEntryRead(HoraeEntryBase):
    model_config = ConfigDict(from_attributes=True)

    id: int


class HoraeEntryListed(HoraeEntryRead):
    can_write: bool = True


class CharacterUpdate(BaseModel):
    """Частичное обновление персонажа (все поля опциональны)."""
    # Закрепить наверху списка. Внутри это дата (pinned_at), снаружи — флаг.
    pinned: Optional[bool] = None
    name: Optional[str] = None
    description: Optional[str] = None
    personality: Optional[str] = None
    scenario: Optional[str] = None
    first_message: Optional[str] = None
    system_prompt: Optional[str] = None
    mes_example: Optional[str] = None
    post_history_instructions: Optional[str] = None
    model: Optional[str] = None
    avatar_path: Optional[str] = None
    generation_params: Optional[dict[str, Any]] = None
    voice: Optional[dict[str, Any]] = None   # голос персонажа (2.39.0)


class HoraeEntryUpdate(BaseModel):
    category: Optional[str] = None
    title: Optional[str] = None
    content: Optional[str] = None
    keywords: Optional[list[str]] = None
    always_on: Optional[bool] = None
    enabled: Optional[bool] = None
    priority: Optional[int] = None
    # Перенос записи: "global" — во все чаты, "session" — только в чат session_id.
    scope: Optional[Literal["global", "session"]] = None
    session_id: Optional[int] = None


# ----- Настройки подключения к LiteLLM (редактируются в UI) -----
class GcpBillingSettings(BaseModel):
    """
    Карточка «Google Cloud» (backend/gcp_billing.py). Числа без ограничений
    здесь: Infinity/NaN в ответе 422 сами роняют сериализацию (500) — их
    отбрасывает gcp_billing.clean_settings (только конечные, не меньше нуля).
    """
    credit_amount: Optional[float] = None
    credit_since: str = Field(default="", pattern=r"^(\d{4}-\d{2}-\d{2})?$")
    credit_expires: str = Field(default="", pattern=r"^(\d{4}-\d{2}-\d{2})?$")
    warn_below: Optional[float] = None
    project_id: str = Field(default="", max_length=100, pattern=r"^[a-z0-9:.\-]*$")
    bigquery: bool = True
    bq_table: str = Field(default="", max_length=300)
    # Файл входа Google аккаунта (2.31.2); пусто — по умолчанию.
    adc_path: str = Field(default="", max_length=500)
    # {модель: {"in": $, "out": $, "cache": $}} — цена за 1 млн токенов
    prices: dict[str, dict[str, Optional[float]]] = Field(default_factory=dict)


class ConnectionSettings(BaseModel):
    use_proxy: bool = True
    base_url: str = "http://localhost:4000"
    api_key: str = ""
    default_model: str = "gpt-4o"
    image_model: str = ""  # модель генерации артов в прокси (необязательно)
    # image_via_chat=True -> генерируем картинку через чат (nano-banana/*-image),
    # передавая модели РЕФЕРЕНС-картинки (аватары, фото из чата). Иначе — image_generation.
    image_via_chat: bool = False
    # Запасная модель: если основная не ответила (ошибка провайдера, пустой ответ),
    # генерация повторяется ею — автоматически (auto_fallback) или вручную из баннера.
    fallback_model: str = ""
    auto_fallback: bool = True
    # Память Horae (см. horae_recall): быстрая модель фоновой сводки и фактов
    # (пусто = модель чата) и модель эмбеддингов (пусто = поиск фактов по словам).
    # Без этих полей здесь PUT молча отбрасывал их, и включить их из интерфейса
    # было невозможно, хотя сервер их читал.
    summary_model: str = ""
    embedding_model: str = ""
    # Сколько ждать ответа модели, секунды (2.29.1): 0 — без своего ограничения.
    model_wait: int = Field(default=0, ge=0, le=86400)
    # Аккаунты Google на прокси и активный (2.25.0). None — не менять.
    accounts: Optional[list[dict[str, Any]]] = None
    active_account: Optional[int] = None
    # 2.42.0: аккаунт каждой задачи (чат, Veo, картинки, Lyria, режиссёр
    # озвучки) и Chrome для PDF. None — не менять.
    task_accounts: Optional[dict[str, Any]] = None
    pdf_chrome: Optional[str] = None


# ----- Персоны пользователя -----
class PersonaBase(BaseModel):
    name: str
    description: str = ""
    avatar_path: Optional[str] = None


class PersonaRead(PersonaBase):
    model_config = ConfigDict(from_attributes=True)
    id: int


# ----- Пресеты параметров генерации -----
class PresetBase(BaseModel):
    name: str
    params: dict[str, Any] = Field(default_factory=dict)
    # Общий пресет (видят все) — только у админа; остальные сохраняют личные.
    shared: Optional[bool] = None


class PresetRead(BaseModel):
    id: int
    name: str
    params: dict[str, Any] = Field(default_factory=dict)
    # Общий по умолчанию: применяется у тех, кто не выбрал свой.
    is_default: bool = False
    # Личный по умолчанию этого пользователя — главнее общего.
    my_default: bool = False
    shared: bool = True       # виден всем (owner_id пуст)
    can_edit: bool = True     # можно перезаписать/удалить


# ----- Обновление сессии / сообщения -----
class SessionUpdate(BaseModel):
    title: Optional[str] = None
    # Закрепить чат наверху списка. В модели это ВРЕМЯ (pinned_at), здесь —
    # простой флаг: обработчик сам переводит True/False в дату/NULL.
    pinned: Optional[bool] = None
    author_note: Optional[str] = None
    persona_id: Optional[int] = None
    # Пресет чата (2.24.0); 0 — снять.
    preset_id: Optional[int] = None
    background: Optional[str] = None
    director: Optional[bool] = None
    scenario: Optional[str] = None
    # Часовой пояс пользователя ДЛЯ ЭТОГО чата (IANA-имя вида Europe/Moscow или
    # смещение "+03:00"): нейросеть видит текущее время пользователя.
    timezone: Optional[str] = None
    # Общий чат (2.27.0): "auto" — персонаж отвечает на обращения к нему,
    # "always" — на каждую реплику. Меняет только владелец.
    reply_mode: Optional[Literal["auto", "always"]] = None


class SessionFork(BaseModel):
    """Ветка чата: копия истории до указанной реплики включительно."""
    message_id: int


class MemoryRebuildIn(BaseModel):
    """
    Задание мастер-памяти чата (вкладка «Память»): rebuild — собрать снимок с
    нуля (resume — продолжить прерванную пересборку), catchup — свернуть бэклог
    в текущий снимок. batch_size/delay_ms не заданы — берутся из настроек «ui».
    """
    mode: Literal["rebuild", "catchup"] = "rebuild"
    resume: bool = False
    batch_size: Optional[int] = Field(None, ge=1, le=200)
    delay_ms: Optional[int] = Field(None, ge=0, le=60000)


class GroupCreate(BaseModel):
    """Создание группового чата из нескольких персонажей."""
    name: str = "Групповой чат"
    character_ids: list[int] = Field(default_factory=list)
    director: bool = False
    # Общая «сцена»/сеттинг ролевой, влияет на всех персонажей.
    scenario: str = ""


class MessageEdit(BaseModel):
    content: Optional[str] = None
    # Переключение активного свайпа (варианта ответа) у ассистента.
    active_swipe: Optional[int] = None


class ImagePrompt(BaseModel):
    """Запрос на генерацию арта (умная генерация из чата)."""
    prompt: str = ""
    # prompt — по описанию; scene — последняя сцена; overview — общая картина по контексту.
    mode: Literal["prompt", "scene", "overview"] = "prompt"
    # Сгенерировать по КОНКРЕТНОМУ сообщению чата (кнопка 🎨 на сообщении).
    from_message_id: Optional[int] = None
    # Прикреплённые к описанию фото/файлы (референсы для генерации).
    attachments: list[AttachmentIn] = Field(default_factory=list)
    size: str = "1024x1024"


# ----- Протокол WebSocket -----
class DraftIn(BaseModel):
    """Черновик сообщения чата (backend/drafts.py)."""
    text: str = Field(default="", max_length=200_000)
    reply_to_id: Optional[int] = None
    files: list[int] = Field(default_factory=list, max_length=200)   # id файлов черновика по порядку
    base_version: Optional[int] = None
    origin: str = Field(default="", max_length=64)   # метка вкладки: своё событие она пропустит


class WSUserMessage(BaseModel):
    """Сообщение, которое клиент шлёт серверу по WebSocket."""
    type: Literal["user_message"] = "user_message"
    content: str = ""
    attachments: list[AttachmentIn] = Field(default_factory=list)
    params: Optional[GenerationParams] = None
    # Ответ на конкретное сообщение (его id) — модель поймёт, к чему обращаются.
    reply_to_message_id: Optional[int] = None
    # Черновик, из которого ушло сообщение (2.14.0): версия на момент отправки и
    # его файлы. Сервер очищает черновик только от отправленного — то, что
    # человек успел набрать или прикрепить после «Отправить», остаётся.
    draft_version: Optional[int] = None
    draft_fids: list[int] = Field(default_factory=list, max_length=200)
    # Общий чат (2.27.0): кому реплика — "ai" (персонажу), "people" (только
    # людям); None — решает сервер (backend/messenger.py).
    address: Optional[Literal["ai", "people"]] = None


class WSRegenerate(BaseModel):
    """Просьба перегенерировать последний ответ ассистента (создать новый свайп)."""
    type: Literal["regenerate"] = "regenerate"
    params: Optional[GenerationParams] = None


class WSContinue(BaseModel):
    """Просьба продолжить последний ответ ассистента (дописать текст)."""
    type: Literal["continue"] = "continue"
    params: Optional[GenerationParams] = None
