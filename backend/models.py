"""
ORM-модели — единственный источник правды о структуре БД.
Этими же моделями пользуются и веб-сервер, и Telegram-бот.
"""
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.database import Base


class Character(Base):
    """Карточка персонажа. Поля совместимы с форматом карточек SillyTavern."""
    __tablename__ = "characters"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Владелец (для режима аккаунтов). NULL = общий/легаси (виден всем/админу).
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(200), index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    personality: Mapped[str] = mapped_column(Text, default="")
    scenario: Mapped[str] = mapped_column(Text, default="")
    first_message: Mapped[str] = mapped_column(Text, default="")
    system_prompt: Mapped[str] = mapped_column(Text, default="")
    # Примеры реплик персонажа (SillyTavern mes_example) — держат «голос»/стиль.
    mes_example: Mapped[str] = mapped_column(Text, default="")
    # Post-History Instructions (SillyTavern «jailbreak»/UJB): инструкции, которые
    # ПЕРЕинъектируются в самый конец контекста, прямо перед ответом — сильнейшая
    # позиция против «размывания» характера в длинном окне.
    post_history_instructions: Mapped[str] = mapped_column(Text, default="")
    # Аватар: data URI (base64) или путь/URL. Для простоты — строка.
    avatar_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Персональные параметры генерации, переопределяющие дефолты из .env.
    generation_params: Mapped[dict] = mapped_column(JSON, default=dict)
    model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Закрепление персонажа наверху списка (см. ChatSession.pinned_at).
    pinned_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Профиль Horae персонажа: {"settings": {...}, "tables": [шаблоны таблиц]}.
    # Настройки профиля ложатся поверх глобальных во всех чатах с персонажем
    # (как «профиль карточки» плагина, но без ручной подгрузки).
    horae_profile: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Голос персонажа для озвучки (2.39.0, backend/speech.py): voice_id
    # ElevenLabs, описание манеры, ползунки, режиссура. Ключи — не здесь,
    # а во вкладке «Подключение».
    voice: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    sessions = relationship("ChatSession", back_populates="character")

    @property
    def pinned(self) -> bool:
        """Флаг для API: внутри храним дату закрепления, наружу отдаём да/нет."""
        return self.pinned_at is not None


class ChatSession(Base):
    """
    Сессия чата. user_key различает, кто ведёт диалог:
      'web:<uuid>'            — пользователь веб-интерфейса;
      'tg:<telegram_user_id>' — пользователь Telegram.
    """
    __tablename__ = "chat_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    character_id: Mapped[int] = mapped_column(ForeignKey("characters.id"))
    user_key: Mapped[str] = mapped_column(String(200), index=True)
    title: Mapped[str] = mapped_column(String(300), default="Новый чат")
    # «Сцена» группового чата — общая ролевая обстановка для всех персонажей.
    scenario: Mapped[str] = mapped_column(Text, default="")
    # Заметка автора (Author's Note) — подмешивается в конец контекста.
    author_note: Mapped[str] = mapped_column(Text, default="")
    # Фон чата: пусто | CSS-градиент (пресет) | data:URI / URL картинки.
    background: Mapped[str] = mapped_column(Text, default="")
    # Групповой чат (несколько персонажей). character_id тогда — «ведущий»/первый.
    is_group: Mapped[bool] = mapped_column(Boolean, default=False)
    # Режиссёр: ИИ решает, кто из персонажей отвечает (иначе — по упоминанию имени).
    director: Mapped[bool] = mapped_column(Boolean, default=False)
    # Активная персона пользователя для этой сессии (кто такой "я" в ролевой игре).
    persona_id: Mapped[int | None] = mapped_column(
        ForeignKey("personas.id"), nullable=True
    )
    # Пресет этого чата (2.24.0): применяется на странице при открытии чата,
    # в остальных — обычный (👤/⭐). Без внешнего ключа: удаление пресета само
    # снимает его с чатов (delete_preset), а не падает на ограничении.
    preset_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Часовой пояс пользователя ДЛЯ ЭТОГО чата (IANA-имя или смещение "+03:00").
    # Нейросеть видит по нему текущее время собеседника; настраивается в UI на чат.
    timezone: Mapped[str] = mapped_column(String(64), default="")
    # Дневник (2.28.0): id последней реплики, уже разобранной в дневник.
    diary_upto: Mapped[int] = mapped_column(Integer, default=0)
    # Общий чат (2.27.0): "auto" — персонаж отвечает, когда обращаются к нему
    # (решает backend/messenger.py), "always" — на каждую реплику, как раньше.
    reply_mode: Mapped[str] = mapped_column(String(16), default="auto")
    # Закрепление чата наверху списка. Храним ВРЕМЯ, а не флаг: так закреплённые
    # можно упорядочить между собой (последний закреплённый — сверху), а «не
    # закреплён» это просто NULL.
    pinned_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Память о пользователе (backend/user_memory.py): до какого сообщения
    # реплики этого чата уже просмотрены. Ветка и продолжение начинают с копий
    # старых реплик — им указатель ставится сразу на конец копии.
    profile_upto: Mapped[int] = mapped_column(Integer, default=0)
    # Разговор, копией которого чат начался (ветка, продолжение): повтор
    # сведения в нём — тот же разговор, а не «другой чат». 0 — сам себе корень.
    profile_root: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    character = relationship("Character", back_populates="sessions")
    messages = relationship(
        "Message", back_populates="session", order_by="Message.id"
    )


class Message(Base):
    """
    Одно сообщение в чате.

    Для поддержки «свайпов» (как в SillyTavern — несколько вариантов ответа) у
    ответа ассистента хранится список альтернатив `swipes` и индекс активной
    `active_swipe`. Поле `content` всегда зеркалит активный свайп — так старый
    код и история продолжают работать без изменений.
    """
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("chat_sessions.id"), index=True
    )
    role: Mapped[str] = mapped_column(String(20))  # 'user' | 'assistant' | 'system'
    content: Mapped[str] = mapped_column(Text, default="")
    attachments: Mapped[list] = mapped_column(JSON, default=list)
    # Альтернативные варианты ответа (свайпы) и индекс активного.
    swipes: Mapped[list] = mapped_column(JSON, default=list)
    active_swipe: Mapped[int] = mapped_column(Integer, default=0)
    # Какой моделью сгенерирован ответ (для информации в UI).
    model_used: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # В групповом чате — имя персонажа, который это сказал.
    speaker_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Ответ на конкретное сообщение (id) — чтобы модель понимала, к чему обращаются.
    reply_to_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Кто из людей написал реплику (users.id; 2.27.0). Старые сообщения и режим
    # без аккаунтов — NULL. В общем чате по нему подпись и аватар автора.
    author_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Кому реплика в общем чате (backend/messenger.py): "ai" — персонажу,
    # "people" — только людям (модель не отвечала). NULL — личный чат.
    address: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Если задано — это «плашка документа»: ответ ИИ открывается в Канвасе по клику,
    # а не выводится полотном в чат. content тогда — короткий заголовок/превью.
    canvas_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Данные Horae State Engine: {"metas": [мета свайпа 0, …], "side": bool}.
    # Мета — то, что модель записала служебными тегами <horae>/<horaeevent> в
    # конце ответа (время, место, персонажи, предметы, события…); сами теги из
    # content вырезаются при сохранении. Своя мета у каждого свайпа — поэтому
    # переключение варианта ответа переключает и состояние сюжета.
    # side — «побочная сцена»: сообщение не влияет на состояние и хронологию.
    horae: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Озвучка реплики (2.39.0): {media_id, voice_id, text_hash, script, …} —
    # кэш: тот же текст тем же голосом повторно в ElevenLabs не уходит.
    tts: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    session = relationship("ChatSession", back_populates="messages")


class AttachmentBlob(Base):
    """
    ДАННЫЕ (base64) вложения — отдельно от строки сообщения.

    В messages.attachments хранится только лёгкая мета {type, mime, name, size,
    blob_id}. Раньше base64 лежал прямо в JSON-колонке — и каждый ход/открытие
    чата поднимал в память сотни МБ (чат с парой видео = 170+ МБ на КАЖДОЕ
    чтение истории). Теперь тяжёлые данные достаются точечно и только когда
    реально нужны (показ вложения, retry, экспорт, вложения истории в лимите).
    """
    __tablename__ = "attachment_blobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    message_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    data: Mapped[str] = mapped_column(Text, default="")


class ImageVariant(Base):
    """
    Сжатая копия картинки интерфейса (аватар, фон чата) — см. backend/images.py.
    Исходник остаётся в своей колонке; копия знает, с какого он снята (src_ver).
    """
    __tablename__ = "image_variants"
    __table_args__ = (UniqueConstraint("kind", "owner_id", "variant", name="uq_image_variant"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))          # character | persona | user | session_bg
    owner_id: Mapped[int] = mapped_column(Integer, index=True)
    variant: Mapped[str] = mapped_column(String(10))       # thumb | view
    src_ver: Mapped[str] = mapped_column(String(32))
    mime: Mapped[str] = mapped_column(String(100), default="image/webp")
    data: Mapped[bytes] = mapped_column(LargeBinary)
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class ChatDraft(Base):
    """
    Черновик сообщения в чате — у каждого пользователя свой (2.14.0).

    Раньше поле ввода было одно на всё приложение и жило только во вкладке:
    перешёл в другой чат — недописанный текст «переезжал» туда, начал на
    телефоне — на компьютере пусто. Теперь черновик привязан к чату и лежит на
    сервере: текст, ответ на сообщение и прикреплённые файлы (сами файлы — в
    draft_files). owner_id — id пользователя (0 в режиме без аккаунтов).
    """
    __tablename__ = "chat_drafts"
    __table_args__ = (UniqueConstraint("session_id", "owner_id", name="uq_draft_session_owner"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(Integer, index=True)
    owner_id: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text, default="")
    reply_to_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Порядок файлов черновика: [id из draft_files, …].
    files: Mapped[list] = mapped_column(JSON, default=list)
    # Растёт на каждом сохранении: вкладка не затирает более свежую правку с
    # другого устройства своей старой (см. backend/drafts.py).
    version: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class DraftFile(Base):
    """Файл, прикреплённый к черновику (данные — data:URI, как у вложений)."""
    __tablename__ = "draft_files"
    # id не переиспользуются: вкладка, помнящая удалённый файл №N, не должна
    # принять за него новый файл с тем же номером.
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(Integer, index=True)
    owner_id: Mapped[int] = mapped_column(Integer, default=0)
    type: Mapped[str] = mapped_column(String(20), default="document")
    mime: Mapped[str] = mapped_column(String(200), default="application/octet-stream")
    name: Mapped[str] = mapped_column(String(300), default="файл")
    size: Mapped[int] = mapped_column(Integer, default=0)
    data: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class MediaItem(Base):
    """
    Файл Media Vault (2.32.0): большое видео или аудио на диске сервера (не
    base64 в базе) и его копия в Google Cloud Storage основного аккаунта.
    id — случайный, его видят модель (тег «Media Vault #…») и браузер.
    """
    __tablename__ = "media_items"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    session_id: Mapped[int] = mapped_column(Integer, index=True)
    owner_id: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(20), default="video")
    mime: Mapped[str] = mapped_column(String(200), default="application/octet-stream")
    name: Mapped[str] = mapped_column(String(300), default="файл")
    size: Mapped[int] = mapped_column(Integer, default=0)
    received: Mapped[int] = mapped_column(Integer, default=0)
    path: Mapped[str] = mapped_column(Text, default="")
    # receiving — идёт загрузка кусками; stored — файл собран на диске.
    status: Mapped[str] = mapped_column(String(20), default="receiving")
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # "" — ещё не начинали; uploading / ready / failed — копия в хранилище
    # аккаунта, на который файл грузили первым (аккаунт задачи «Чат»).
    gcs_status: Mapped[str] = mapped_column(String(20), default="")
    gcs_uri: Mapped[str] = mapped_column(Text, default="")
    gcs_error: Mapped[str] = mapped_column(Text, default="")
    # Копии по аккаунтам (2.42.0): {префикс: {uri, file_id, alias, status, error}} —
    # каждая загружена через хранилище LiteLLM-прокси своего аккаунта
    # (бакет файлов аккаунта на прокси), поэтому модель любого аккаунта читает свою копию.
    gcs_uris: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class MediaRef(Base):
    """
    Ссылка на копию вложения в хранилище провайдера (см. backend/media_refs.py).

    Файл ОДИН раз загружается через LiteLLM-прокси — в Google Cloud Storage
    (Vertex, ссылка gs://…) или в Files API (Gemini, ссылка …/v1beta/files/…),
    и дальше модель получает его ссылкой, а не мегабайтами base64 в каждом
    запросе. Оригинал остаётся в attachment_blobs нетронутым.

    scope — где ссылка действует: «gcs:<прокси>» (общая для всех моделей
    Vertex этого прокси) или «files_api:<прокси>:<модель>» (ключ Gemini API у
    каждой модели свой). blob_owner — message_id блоба на момент загрузки:
    SQLite переиспользует id удалённых строк, и ссылка чужого файла по нему
    отсеивается.
    """
    __tablename__ = "media_refs"
    __table_args__ = (UniqueConstraint("blob_id", "scope", name="uq_media_ref_blob_scope"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    blob_id: Mapped[int] = mapped_column(Integer, index=True)
    blob_owner: Mapped[int | None] = mapped_column(Integer, nullable=True)
    scope: Mapped[str] = mapped_column(String(300), index=True)
    family: Mapped[str] = mapped_column(String(20), default="")
    uri: Mapped[str] = mapped_column(Text, default="")
    # Закодированный прокси id (file-…): по нему файл удаляют и проверяют.
    file_id: Mapped[str] = mapped_column(Text, default="")
    mime: Mapped[str] = mapped_column(String(100), default="")
    bytes: Mapped[int] = mapped_column(Integer, default=0)
    # ready — ссылка рабочая; failed — загрузка (или чтение моделью) не удалась,
    # следующая попытка не раньше next_try_at; rejected — прокси или модель такой
    # файл не принимают (размер, формат) — ссылкой он не пойдёт.
    status: Mapped[str] = mapped_column(String(20), default="ready")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_try_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Files API обрабатывает загруженное видео/аудио не мгновенно (PROCESSING →
    # ACTIVE): до этого момента ссылку не используем.
    usable_after: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Резерв загрузки (status «uploading»): строка создаётся ДО чтения файла, и
    # результат пишется, только если токен совпал. Удалили файл во время
    # загрузки — триггер снёс резерв, и ссылка не достанется новому файлу с
    # тем же id.
    upload_token: Mapped[str] = mapped_column(String(40), default="")
    # Files API хранит файл 48 часов; у GCS срока нет (NULL).
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class MediaRefTrash(Base):
    """
    Копии удалённых файлов в хранилище провайдера, которые ещё надо стереть.

    Заполняет триггер SQLite media_refs_blob_gone (см. database.init_db): при
    удалении строки attachment_blobs её ссылки уходят из media_refs сразу — любым
    путём удаления и в любом процессе, так что ссылка удалённого файла не
    достанется новому файлу с тем же id. Фоновый загрузчик разбирает корзину.
    """
    __tablename__ = "media_ref_trash"

    id: Mapped[int] = mapped_column(primary_key=True)
    scope: Mapped[str] = mapped_column(String(300), default="")
    uri: Mapped[str] = mapped_column(Text, default="")


class KnowledgeFile(Base):
    """
    Файл «базы знаний» чата — постоянный справочный материал, доступный модели/
    персонажам В КАЖДОМ ходе (в отличие от разовых вложений сообщения). Документы
    хранятся извлечённым ТЕКСТОМ (дёшево пересылать каждый ход), медиа/PDF — как
    данные в attachment_blobs (blob_id).
    """
    __tablename__ = "knowledge_files"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("chat_sessions.id"), index=True)
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(300), default="файл")
    mime: Mapped[str | None] = mapped_column(String(120), nullable=True)
    kind: Mapped[str] = mapped_column(String(20), default="document")  # image|audio|video|document
    # Извлечённый текст документа (для docx/txt/csv/…); у медиа/PDF пусто.
    content: Mapped[str] = mapped_column(Text, default="")
    # Данные медиа/PDF — в attachment_blobs (переиспользуем хранилище вложений).
    blob_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class GroupMember(Base):
    """Участник группового чата (связь сессия ↔ персонаж)."""
    __tablename__ = "group_members"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(
        ForeignKey("chat_sessions.id"), index=True
    )
    character_id: Mapped[int] = mapped_column(ForeignKey("characters.id"))


class HoraeEntry(Base):
    """
    Запись подсистемы памяти Horae.

    Совмещает идеи World Info (срабатывание по ключевым словам) и «снимков
    состояния» (always_on=True — подмешивается всегда: инвентарь, скрытые
    характеристики, текущее положение сюжета).
    """
    __tablename__ = "horae_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    # session_id IS NULL -> глобальная запись (общий лор мира для всех чатов).
    session_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_sessions.id"), nullable=True, index=True
    )
    # Привязка к персонажу (лорбук из карточки SillyTavern) — применяется в чатах
    # с этим персонажем. NULL = не привязано к персонажу.
    character_id: Mapped[int | None] = mapped_column(
        ForeignKey("characters.id"), nullable=True, index=True
    )
    category: Mapped[str] = mapped_column(String(50), default="lore")
    title: Mapped[str] = mapped_column(String(300), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    keywords: Mapped[list] = mapped_column(JSON, default=list)
    always_on: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    # Служебные данные записи, невидимые пользователю. Для авто-сводки сюжета
    # здесь лежит {"last_message_id": N} — до какого сообщения память уже учтена.
    # Раньше этот указатель хранился МЕТКОЙ В KEYWORDS ("last:123"), а keywords
    # пользователь редактирует руками — достаточно было поправить ключевые слова
    # записи «Память чата (авто)», чтобы сводка сломалась.
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class HoraeFact(Base):
    """
    Атомарный факт долговременной памяти чата (слой 3 Horae, см. horae_recall).

    Извлекается фоном из старой части переписки и индексируется эмбеддингом.
    На каждом ходу в контекст попадают только факты, похожие на текущую реплику.
    """
    __tablename__ = "horae_facts"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("chat_sessions.id"), index=True)
    content: Mapped[str] = mapped_column(Text, default="")
    # Вектор эмбеддинга (список float) и модель, которой он посчитан: векторы
    # разных моделей несопоставимы. NULL — эмбеддинги не настроены.
    embedding: Mapped[list | None] = mapped_column(JSON, nullable=True)
    embed_model: Mapped[str] = mapped_column(String(200), default="")
    # Последнее сообщение фрагмента, из которого извлечён факт: по нему считается
    # свежесть и отсекаются факты, чей источник и так лежит в активном окне.
    source_message_id: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class UserMemory(Base):
    """
    Память о пользователе — общие сведения о реальном человеке (имя, обращение,
    язык, род занятий, предпочтения ответа), одна на владельца для ВСЕХ его
    чатов. Темы, планы и события чатов сюда не попадают (см. user_memory.py).

    profile_key — владелец: "u:<id>" (аккаунт), "tg:<id>" (Telegram без
    аккаунтов) или "local" (один пользователь). status: "active" — уходит в
    промпт, "candidate" — ждёт подтверждения (пользователем или повтором в
    другом чате). locked — запись правил человек: авто её не трогает.
    """
    __tablename__ = "user_memory"
    __table_args__ = (UniqueConstraint("profile_key", "norm_key", name="uq_user_memory_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    profile_key: Mapped[str] = mapped_column(String(100), index=True)
    category: Mapped[str] = mapped_column(String(30), default="interests")
    content: Mapped[str] = mapped_column(Text, default="")
    norm_key: Mapped[str] = mapped_column(String(400), default="")
    status: Mapped[str] = mapped_column(String(20), default="candidate")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    source: Mapped[str] = mapped_column(String(20), default="auto")
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    hits: Mapped[int] = mapped_column(Integer, default=1)
    # Чаты, где сведение встречалось, и ключи цитат: повтор засчитывается,
    # только если это другая фраза в другом чате (копия ветки — не повтор).
    sessions_seen: Mapped[list | None] = mapped_column(JSON, nullable=True)
    meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class DiaryDay(Base):
    """
    Дневник персонажа (2.28.0): запись об одном дне с человеком — от первого
    лица персонажа, с его чувствами. Одна на (владелец, персонаж, день) — общая
    для всех чатов человека с этим персонажем. day — местная дата "YYYY-MM-DD"
    (по поясу чата). edited — человек правил запись: модель её дописывает, но
    не переписывает заново (см. backend/diary.py).
    """
    __tablename__ = "diary_days"
    __table_args__ = (UniqueConstraint("profile_key", "character_id", "day", name="uq_diary_day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    profile_key: Mapped[str] = mapped_column(String(100), index=True)
    character_id: Mapped[int] = mapped_column(Integer, index=True)
    day: Mapped[str] = mapped_column(String(10))
    mood: Mapped[str] = mapped_column(String(16), default="")
    text: Mapped[str] = mapped_column(Text, default="")
    edited: Mapped[bool] = mapped_column(Boolean, default=False)
    # Итоги дня (2.30.0): что из дня ещё «горит» и уходит в промпт; пусто после
    # итогов — день в архиве (хранится, в промпт не идёт). audited_at — когда
    # подведены (NULL — ещё нет: тогда в промпт идёт сама запись, урезанной).
    digest: Mapped[str] = mapped_column(Text, default="")
    audited_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class DiaryView(Base):
    """
    Мнение персонажа о человеке (2.30.0): сложившийся портрет — какой он, что
    ценит, что его тревожит, какие у вас отношения. Обновляется на итогах дня
    и всегда уходит в промпт: из дней в «систему» переходит именно оно.
    """
    __tablename__ = "diary_views"
    __table_args__ = (UniqueConstraint("profile_key", "character_id", name="uq_diary_view"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    profile_key: Mapped[str] = mapped_column(String(100), index=True)
    character_id: Mapped[int] = mapped_column(Integer, index=True)
    text: Mapped[str] = mapped_column(Text, default="")
    edited: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class DiaryPlan(Base):
    """
    Дело или план человека с датой (2.28.0): «20.11 — сходить к врачу». Видно
    всем его персонажам (или только тому, с кем говорил, — настройка), чтобы
    напоминание дошло в любом чате. status: planned | done | cancelled.
    reminded_on — местная дата, когда персонаж уже напомнил (не повторяться).
    """
    __tablename__ = "diary_plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    profile_key: Mapped[str] = mapped_column(String(100), index=True)
    character_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    due: Mapped[str] = mapped_column(String(10))
    time: Mapped[str] = mapped_column(String(5), default="")
    text: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="planned")
    source: Mapped[str] = mapped_column(String(16), default="auto")
    quote: Mapped[str] = mapped_column(Text, default="")
    reminded_on: Mapped[str] = mapped_column(String(10), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class HoraeChatState(Base):
    """
    Данные Horae State Engine уровня чата (см. backend/horae_engine.py):
    журнал правок пользователя, свёртки хронологии, таблицы, настройки RPG,
    переопределения настроек, стартовое состояние переноса.

    Само состояние сюжета здесь НЕ хранится: оно каждый раз пересчитывается из
    мет сообщений и журнала правок — так свайп, правка или удаление сообщения
    меняют его без особых путей «пересборки».
    """
    __tablename__ = "horae_chat_state"

    session_id: Mapped[int] = mapped_column(ForeignKey("chat_sessions.id"), primary_key=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class HoraeMemoryDoc(Base):
    """
    Документ сообщения для вспоминания событий Horae (порт vectorManager):
    события, место, персонажи и дата ответа ИИ одним текстом + его вектор.

    message_id NULL — документ перенесён из прошлого чата («Новый чат с
    памятью»): тогда текст исходного сообщения лежит в content, а строка
    воспоминания собирается из brief.
    """
    __tablename__ = "horae_memory_docs"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("chat_sessions.id"), index=True)
    message_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    origin: Mapped[str] = mapped_column(String(80), default="")
    doc_hash: Mapped[str] = mapped_column(String(40), default="")
    document: Mapped[str] = mapped_column(Text, default="")
    content: Mapped[str] = mapped_column(Text, default="")
    brief: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    embedding: Mapped[list | None] = mapped_column(JSON, nullable=True)
    embed_model: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Persona(Base):
    """Персона пользователя — кем он отыгрывает (имя + описание + внешность)."""
    __tablename__ = "personas"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    # Внешность ролевика (data:URI/URL) — можно показать нейросети (галочка в UI).
    avatar_path: Mapped[str | None] = mapped_column(Text, nullable=True)


class User(Base):
    """Аккаунт пользователя (режим аккаунтов). Первый зарегистрированный — админ."""
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(300))
    role: Mapped[str] = mapped_column(String(20), default="user")  # user | admin
    # Привязка Telegram: к аккаунту можно привязать Telegram-ID, и бот будет
    # работать с приватными персонажами/чатами этого пользователя.
    telegram_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # Внешность ролевика по умолчанию (можно показать нейросети).
    avatar_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class UserToken(Base):
    """Токен сессии пользователя (простая авторизация по заголовку X-User-Token)."""
    __tablename__ = "user_tokens"

    token: Mapped[str] = mapped_column(String(100), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Friendship(Base):
    """Дружба между ролевиками. status: pending (заявка) | accepted."""
    __tablename__ = "friendships"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    friend_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class DirectMessage(Base):
    """
    Личное сообщение между двумя людьми, без ИИ (2.29.0, раздел «Люди»).
    pair — «меньший_id:больший_id»: по нему вся переписка двоих одним индексом.
    forward — пересланная реплика чата (снимок): {session_id, message_id,
    chat_title, speaker, role, content}; ссылка на оригинал откроется, если у
    получателя есть доступ к тому чату.
    """
    __tablename__ = "direct_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    pair: Mapped[str] = mapped_column(String(40), index=True)
    sender_id: Mapped[int] = mapped_column(Integer, index=True)
    recipient_id: Mapped[int] = mapped_column(Integer, index=True)
    content: Mapped[str] = mapped_column(Text, default="")
    forward: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class SessionShare(Base):
    """Доступ друга к чату: он видит чат у себя и может в нём участвовать."""
    __tablename__ = "session_shares"

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("chat_sessions.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)


class Canvas(Base):
    """
    Канвас — документ или код, который правится рядом с чатом (как в Gemini).
    Создаётся из сообщения, редактируется вручную и дорабатывается с ИИ, экспортируется
    в Docx/PDF. Привязан к сессии (и опционально к исходному сообщению).
    """
    __tablename__ = "canvases"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    session_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_sessions.id"), nullable=True, index=True
    )
    source_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    title: Mapped[str] = mapped_column(String(300), default="Без названия")
    kind: Mapped[str] = mapped_column(String(20), default="document")  # document | code
    language: Mapped[str | None] = mapped_column(String(50), nullable=True)  # для кода
    content: Mapped[str] = mapped_column(Text, default="")
    # История версий (снимки прошлого содержимого) — для отката (undo).
    history: Mapped[list] = mapped_column(JSON, default=list)
    # Canvas Studio (2.40.0): тип документа (markdown | html_styled | report),
    # версия (растёт с каждой правкой — модель и вкладки видят свежесть) и
    # мета: {"template": …, "seen": текст, который модель видела в прошлом ходу}.
    doc_type: Mapped[str | None] = mapped_column(String(20), nullable=True, default="markdown")
    version: Mapped[int] = mapped_column(Integer, default=1)
    meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class SamplingPreset(Base):
    """Сохранённый набор параметров генерации (Temperature, Top P и т.д.)."""
    __tablename__ = "sampling_presets"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(200), unique=True)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    # Пресет по умолчанию применяется автоматически при загрузке UI.
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)


class AppSetting(Base):
    """
    Универсальное key-value хранилище настроек уровня приложения.
    Сейчас используется для настроек подключения к LiteLLM (ключ 'connection'),
    чтобы их можно было менять прямо из интерфейса, а не только в .env.
    """
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)


class UsageDay(Base):
    """
    Счётчик расхода токенов за день по модели и виду запроса.

    Нужен, чтобы «квота внезапно сгорела» перестало быть загадкой: видно, СКОЛЬКО
    токенов ушло, на что именно (чат / сводка / режиссёр / арт) и какая доля
    попала в кэш провайдера (cached — тарифицируется в разы дешевле).
    Агрегат, а не журнал: одна строка на (день, модель, вид) — база не растёт.
    """
    __tablename__ = "usage_days"

    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[str] = mapped_column(String(10), index=True)   # YYYY-MM-DD
    model: Mapped[str] = mapped_column(String(200), default="")
    kind: Mapped[str] = mapped_column(String(40), default="chat")
    requests: Mapped[int] = mapped_column(Integer, default=0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # Часть prompt_tokens, которую провайдер взял из кэша (дешёвая).
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # Токены «размышлений» — тарифицируются как ВЫВОД, самый дорогой вид.
    reasoning_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # Для оценки в долларах (2.12.0): аудио во входе дороже текста, а запрос
    # со входом свыше 200 тыс. токенов у Gemini целиком идёт по повышенной
    # цене — такие запросы копятся отдельно (long_*, входят и в общие суммы).
    audio_tokens: Mapped[int] = mapped_column(Integer, default=0)
    long_requests: Mapped[int] = mapped_column(Integer, default=0)
    long_prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    long_cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    long_completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
