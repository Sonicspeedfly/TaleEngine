/*
 * TaleEngine — фронтенд одной страницей (без сборки).
 *
 * Тонкий клиент: всё тяжёлое (LLM, память Horae, файлы) делает сервер. Здесь только
 * отображение и тонкая логика: WebSocket-стриминг токенов, рендер markdown, вызовы REST.
 *
 * Связь с сервером — с того же origin: REST по /api/..., стрим по /ws/chat/<id>.
 * Браузер НИКОГДА не ходит в LiteLLM напрямую — только сервер.
 */

// markdown-рендер с экранированием (защита от XSS через DOMPurify).
const md = window.markdownit({ breaks: true, linkify: true });

const { createApp } = Vue;

// Порядок единого списка чатов — тот же ключ, что у сервера (_sort_by_activity):
//   1. закреп — абсолютный приоритет: закреплённый чат никогда не опускается
//      ниже незакреплённого, как бы давно в нём ни писали;
//   2. внутри обеих групп — последняя активность, свежие выше. Активность
//      (activity_at) — последняя реплика либо создание чата, что позже: новый
//      пустой чат стоит наверху, а не под брошенными полгода назад;
//   3. ничья по секундам — id последней реплики (sortKey), затем id чата.
// Раньше клиент сливал личные чаты с группами и пересортировывал всё по одному
// last_id без закрепа вовсе: активный незакреплённый чат перепрыгивал пины.
//
// Это ЕДИНСТВЕННЫЙ компаратор чатов на клиенте: им упорядочены и сайдбар, и
// «Недавние диалоги» первого экрана, и чаты в палитре. Два порядка в двух местах
// рано или поздно разъезжаются, и тогда один и тот же чат стоит первым в одном
// списке и пятым в другом.
//
// Сортируем КОПИЮ: sort() меняет массив на месте, и вызов на реактивном
// источнике (allSessions, groups) из computed переставлял бы сами данные,
// заново будя все зависящие от них вычисления.
function sortChats(rows) {
  const ts = (v) => { const t = v ? Date.parse(v) : NaN; return Number.isFinite(t) ? t : 0; };
  return rows.slice().sort((a, b) =>
    (b.pinned ? 1 : 0) - (a.pinned ? 1 : 0)
    || ts(b.activity_at) - ts(a.activity_at)
    || (b.sortKey || 0) - (a.sortKey || 0)
    || (b.id || 0) - (a.id || 0));
}

// Локальная копия библиотеки вместо CDN. Сервер перечисляет файлы из
// frontend/vendor/ в <meta name="tale-vendor"> (см. serve_index в main.py) и сам
// подменяет адреса в index.html; здесь то же для того, что app.js грузит по
// надобности (KaTeX, lamejs). Раньше ради этого app.js правили прямо на
// сервере, и каждый git pull упирался в правку. Список читается один раз.
let vendorFiles = null;
function vendorUrl(url) {
  if (vendorFiles === null) {
    const meta = document.querySelector('meta[name="tale-vendor"]');
    vendorFiles = new Set(((meta && meta.content) || "").split(",").filter(Boolean));
  }
  const name = url.split("/").pop();
  return vendorFiles.has(name) ? "/vendor/" + name : url;
}

// Событие «список чатов изменился». Шлют его все мутации (создание, удаление,
// переименование, закреп, новая реплика), слушает одно место в mounted, которое
// перечитывает список — сайдбар больше не ждёт F5.
const CHATLIST_EVENT = "taleengine:chatlist-updated";
// Тот же сигнал между вкладками. Без него чат, созданный или закреплённый в
// одной вкладке, в соседней появлялся только после F5 — ровно та болезнь, от
// которой лечит CHATLIST_EVENT, только на уровень выше.
const CHATLIST_CHANNEL = "taleengine";
// Метка своей вкладки: сообщения канала, отправленные нами же, пропускаем.
// BroadcastChannel и так не доставляет их отправителю, но второй экземпляр
// канала в той же вкладке (горячая перезагрузка, расширение) получил бы эхо.
const TAB_ID = Math.random().toString(36).slice(2) + Date.now().toString(36);

// Параметры мастер-памяти, у которых есть умолчание сервера (MEMORY_* в .env):
// [ключ «ui», поле data(), ключ status().settings]. Такой ключ пишется в «ui»,
// только когда человек сам поменял поле (см. setMemPref): иначе первое же
// сохранение интерфейса записало бы умолчание клиента, и .env перестал бы
// действовать навсегда — «ui» на сервере важнее .env.
const MEM_UI_FIELDS = [
  ["memory_batch", "memoryBatch", "batch_size"],
  ["memory_delay_ms", "memoryDelayMs", "delay_ms"],
  ["memory_snapshot_tokens", "memorySnapshotTokens", "snapshot_tokens"],
];

// ---------- Плеер озвучки реплики (2.39.0) ----------
// Компактная полоса под сообщением: ▶/⏸, перемотка, время, скорость 1.0/1.2/1.5,
// «📝 Режиссёрский текст» (с тегами — можно поправить и переозвучить), скачать.
// Одновременно играет одна озвучка: запуск другой ставит эту на паузу.
const TTS_RATES = [1, 1.2, 1.5];
const TtsPlayer = {
  props: { tts: Object, src: String, busy: Boolean, play: Number, fileName: String },
  emits: ["regenerate", "speak-text"],
  data() {
    return { playing: false, cur: 0, dur: 0, rate: 1, showScript: false, editing: false, draft: "" };
  },
  computed: {
    total() { return this.dur || (this.tts && this.tts.duration_sec) || 0; },
    scriptHtml() {
      const esc = (t) => String(t || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      return esc(this.tts && this.tts.directed_script).replace(/\[([^\]\n]{1,60})\]/g, '<span class="tts-tag">[$1]</span>');
    },
  },
  watch: {
    play() { this.$nextTick(() => this.start()); },
    src() { this.playing = false; this.cur = 0; this.dur = 0; },
  },
  mounted() {
    this._other = (e) => { if (e.detail !== this && this.$refs.a && !this.$refs.a.paused) this.$refs.a.pause(); };
    window.addEventListener("tts-play", this._other);
    // Жетон «нажали 🔊» одноразовый: при перемонтировании (смена чата, свайп
    // туда-обратно) старый жетон не должен запускать звук сам.
    if (this.play && Date.now() - this.play < 3000) this.$nextTick(() => this.start());
  },
  beforeUnmount() { window.removeEventListener("tts-play", this._other); },
  methods: {
    fmt(s) {
      s = Math.max(0, Math.floor(s || 0));
      return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
    },
    start() {
      const a = this.$refs.a;
      if (!a) return;
      a.playbackRate = this.rate;
      a.play().catch(() => {});
    },
    toggle() {
      const a = this.$refs.a;
      if (!a) return;
      if (a.paused) this.start(); else a.pause();
    },
    onPlay() { this.playing = true; window.dispatchEvent(new CustomEvent("tts-play", { detail: this })); },
    seek(e) {
      const a = this.$refs.a;
      if (a && isFinite(+e.target.value)) a.currentTime = +e.target.value;
    },
    cycleRate() {
      this.rate = TTS_RATES[(TTS_RATES.indexOf(this.rate) + 1) % TTS_RATES.length];
      if (this.$refs.a) this.$refs.a.playbackRate = this.rate;
    },
    editScript() { this.draft = (this.tts && this.tts.directed_script) || ""; this.editing = true; },
    speakDraft() {
      const t = this.draft.trim();
      if (!t) return;
      this.editing = false;
      this.$emit("speak-text", t);
    },
  },
  template: `
    <div class="tts-bar" role="group" aria-label="Озвучка сообщения">
      <audio ref="a" :src="src" preload="metadata" @play="onPlay" @pause="playing = false" @ended="playing = false; cur = 0"
             @timeupdate="cur = $event.target.currentTime" @loadedmetadata="dur = isFinite($event.target.duration) ? $event.target.duration : 0"></audio>
      <div class="tts-row">
        <button class="tts-play" @click="toggle" :aria-label="playing ? 'Пауза' : 'Слушать озвучку'" :title="playing ? 'Пауза' : 'Слушать'">{{ playing ? '⏸' : '▶' }}</button>
        <input class="tts-seek" type="range" min="0" :max="total || 0" step="0.1" :value="cur" @input="seek"
               :style="{ '--p': total ? (cur / total * 100) + '%' : '0%' }" aria-label="Перемотка озвучки" />
        <span class="tts-time">{{ fmt(cur) }} / {{ fmt(total) }}</span>
        <button class="tts-rate" @click="cycleRate" :aria-label="'Скорость ' + rate + 'x'" title="Скорость воспроизведения">{{ rate.toFixed(1) }}x</button>
        <button class="tts-btn" @click="showScript = !showScript" :aria-expanded="showScript ? 'true' : 'false'"
                title="Текст, который ушёл в озвучку — с тегами эмоций">📝<span class="tts-lbl"> Режиссёрский текст</span></button>
        <a class="tts-btn" :href="src" :download="fileName || 'озвучка.mp3'" title="Скачать mp3" aria-label="Скачать озвучку">⬇</a>
        <button class="tts-btn" @click="$emit('regenerate')" :disabled="busy" title="Переозвучить заново (ElevenLabs, платно)"
                aria-label="Переозвучить">↻</button>
      </div>
      <div v-if="showScript" class="tts-script">
        <template v-if="!editing">
          <div class="tts-script-text" v-html="scriptHtml"></div>
          <div class="tts-script-meta">
            <span v-if="tts.voice_name">🎙 {{ tts.voice_name }}</span><span v-if="tts.model"> · {{ tts.model }}</span>
            <button class="tts-btn" @click="editScript" title="Поправить теги и озвучить этот текст">✎ Поправить</button>
          </div>
        </template>
        <template v-else>
          <textarea v-model="draft" rows="4" aria-label="Текст для озвучки с тегами"></textarea>
          <div class="tts-script-meta">
            <button class="btn-primary" @click="speakDraft" :disabled="busy">🔊 Озвучить этот текст</button>
            <button @click="editing = false">Отмена</button>
          </div>
        </template>
      </div>
    </div>`,
};

createApp({
  data() {
    return {
      // --- Персонажи и чаты ---
      characters: [],
      selectedCharacterId: null,
      sessions: [],
      sessionId: null,
      messages: [],
      loadingOlder: false,      // идёт подгрузка старых сообщений (скролл вверх)
      noMoreMessages: false,    // старых сообщений больше нет (дошли до начала чата)
      messagePreload: 40,       // сколько сообщений грузить на открытии/за одну подгрузку (настройка админа)
      headerMenu: false,        // мобильное меню шапки (⋯)

      // --- Ввод и стриминг ---
      input: "",
      // Тач-устройство? На нём Enter переносит строку, а не отправляет (отправка — кнопкой).
      isTouch: (typeof window !== "undefined" && window.matchMedia)
        ? window.matchMedia("(pointer: coarse)").matches : false,
      // Какая панель видна на мобильном, когда открыт Канвас: 'chat' | 'canvas'.
      mobilePane: "chat",
      pendingAttachments: [],
      waitingFiles: false,      // отправка ждёт дочитывания вложений
      // Прогресс загрузки сообщения с файлами на сервер: null или
      // { percent (0..100 | null), loaded, total } — полоса над композером.
      uploadProgress: null,
      // Файл уже НА СЕРВЕРЕ, нейросеть получает/обрабатывает его (до первого токена).
      processingNote: false,
      plusMenu: false,          // выпадашка [+]: голос/арт (второстепенные действия)
      dragOver: false,          // подсветка зоны при перетаскивании файла
      lightbox: null,           // data:URI картинки для полноэкранного предпросмотра
      // --- Канвас (как в Gemini): документ/код рядом с чатом ---
      canvasOpen: false,
      canvas: null,             // { id, title, kind, language, content, can_undo }
      canvasInstruction: "",
      canvasBusy: false,
      canvasSel: { start: 0, end: 0 },  // выделение в редакторе (для точечной правки)
      toolbarPos: null,                 // позиция плавающего тулбара ({top,left}) или null
      // Режим композера. РОВНО ОДНО значение: text | art | canvasCmd | canvasGen.
      // Раньше это были три независимых булевых флага, которые включались
      // одновременно, показывали три одинаковые плашки и позволяли надписи на
      // кнопке отправки разойтись с реальным действием.
      composerMode: "text",
      canvasGenerating: false,          // идёт генерация документа в Канвас
      canvasView: "edit",               // 'edit' (исходник) | 'rich' (визуальный редактор) | 'preview' (просмотр)
      // Canvas Studio (2.40.0)
      canvasDocs: [],                   // документы этого чата (переключатель в шапке)
      canvasWidth: (() => { try { return +localStorage.getItem("te.canvasWidth") || 0; } catch (_) { return 0; } })(),
      canvasFull: false,                // во весь экран
      canvasStale: false,               // модель обновила документ, пока человек правил
      canvasExporting: "",              // формат, который сейчас готовится
      copied: false,                    // флаг «код скопирован» для кнопки тулбара
      streaming: false,
      currentReply: "",
      currentThought: "",   // live-«размышления» модели (reasoning_content), в ответ не входят
      currentJobId: null,
      // Идущий ход открытого чата — ОДИН объект, разложенный по полям рядом со
      // streaming/currentJobId/streamKind. Раньше хода как сущности не было:
      // любое «done» из любого источника (WS, SSE сторожа, фоновый SSE) гасило
      // то, что сейчас на экране, даже если это был уже другой, следующий ответ.
      turnSid: null,          // чат, в котором идёт ход
      turnKind: "",           // вид хода с сервера: send | regenerate | continue | retry | group
      turnStage: "",          // preparing | waiting | thinking | streaming | saving
      turnStartedAt: 0,       // Date.now() начала хода (с поправкой на elapsed сервера)
      turnClientId: "",       // client_id отправки: им сервер подтверждает приём (accepted)
      turnNow: 0,             // тикает раз в секунду, пока идёт ход: из него время в индикаторе
      connected: false,
      ws: null,
      chatError: "", // последняя ошибка генерации (показываем, не прячем)

      // --- Запись аудио прямо в браузере ---
      recording: false,
      mediaRecorder: null,
      recChunks: [],
      // 2.31.0: писать вместе с микрофоном звук компьютера (Discord, видео…).
      recSystem: (() => { try { return localStorage.getItem("recSystem") === "1"; } catch (e) { return false; } })(),
      recWithSystem: false,   // идущая запись реально захватила звук компьютера

      // --- Редактирование сообщений ---
      editingId: null,
      editingText: "",
      // Правка вложений сообщения (2.15.0): убираемые (индексы) и добавляемые файлы.
      editRemove: [],
      editAdd: [],

      // --- Правая панель ---
      drawerTab: null,         // generation | connection | character | memory | persona | null (по умолчанию СКРЫТ)
      // Счётчик для вкладки «Память» (панель Хроники, frontend/horae.js): растёт,
      // когда ход закончился или правили данные Horae под сообщением, — открытая
      // панель по нему перечитывает состояние. Сама панель про ход ничего не знает.
      horaeTick: 0,
      // Вкладка «Память» — панель Хроники из horae.js; свои разделы (сжатие
      // истории, лорбук) app.js рисует в её слотах. memoryTabReq — переход на
      // раздел извне ({ tab, n }, см. openMemory).
      memoryExtraTabs: [["compress", "Сжатие истории"], ["lore", "Лорбук"], ["about", "Обо мне"], ["diary", "Дневник"]],
      memoryTabReq: null,
      // Глобальный summary_enabled Хроники (GET /horae/settings): вместе с
      // autoSummary он задаёт, чем по умолчанию сжимается история (memoryEngine).
      // null — ещё не загружен.
      horaeGlobalSummary: null,
      // Грубый указатель (палец). Раскрытие действий строки по наведению на
      // таком устройстве не срабатывает НИКОГДА, поэтому там нужна не та же
      // разметка с другим оформлением, а другое раскрытие: одна кнопка вместо
      // пяти. Читается один раз при старте: тип указателя за сеанс не меняется.
      coarse: false,
      // Узкое окно (та же граница 768px, что у мобильной вёрстки в CSS). Решение
      // «прятать вторичные действия под ⋯» зависит и от пальца, и от ширины:
      // тип указателя сам по себе не знает, что десктопное окно сужено до
      // телефонного, и тогда девять кнопок уезжали бы в прокрутку мышью.
      narrow: false,
      rowMenu: null,           // ключ строки списка с раскрытыми действиями
      msgMenu: null,           // id сообщения с раскрытой строкой действий

      // --- Параметры генерации (вкладка Generation) ---
      params: {
        model: "",
        temperature: 0.9,
        top_p: 0.95,
        top_k: 40,
        max_tokens: 8192,       // длина ОДНОГО ОТВЕТА (вывод); рассуждения тратят его же
        repetition_penalty: 1.1,
        // Окно контекста («память»). 200к — под границей, за которой Gemini
        // тарифицирует ВЕСЬ вход вдвое дороже. Раньше здесь стоял 1 млн.
        context_tokens: 200000,
        knowledge_chars: 60000,    // потолок текста базы знаний в контексте (0 = без лимита)
        // Окно файлов: из скольких последних сообщений модель получает файлы
        // (0 — только файлы текущего сообщения, -1 — весь чат).
        files_window: 10,
        // Стандартная фильтрация по умолчанию. Существующие профили не
        // затрагиваются: loadUiPrefs кладёт сохранённые параметры поверх.
        disable_safety: false,
        safety_preset: null,      // общий порог настраиваемых фильтров провайдера
        safety_overrides: {},     // точечные пороги по категориям (важнее пресета)
        send_avatars: false,
        web_access: false,
        image_tool: true,       // 2.34.0: модель сама рисует/правит картинки по ходу чата
        doc_tools: "auto",      // 2.40.0: инструменты документов Canvas (auto | on | off)
        studio: false,          // 2.36.0: Veo Studio — ролики Veo, музыка Lyria, монтаж ffmpeg
        studio_veo_seconds: 24, // бюджет секунд Veo на один ответ
        assistant_mode: false,  // весь чат без отыгрыша (разовый аналог — ((…)) или /ooc)
        reasoning_effort: "",   // "" авто | disable | low | medium | high
        file_reasoning: true,   // авто-включать рассуждения при файлах
      },
      presets: [],
      presetName: "",
      presetShared: false,   // админ: сохранить пресет общим (видят все)

      // --- Подключение к LiteLLM (вкладка Connection) ---
      connection: { use_proxy: true, base_url: "http://localhost:4000", api_key: "", default_model: "gpt-4o", image_model: "", image_via_chat: false, fallback_model: "", auto_fallback: true, summary_model: "", embedding_model: "", model_wait: 0, accounts: [{ name: "Основной", prefix: "" }], active_account: 0 },
      models: [],
      connStatus: "",
      connOk: null,

      // --- Редактор персонажа (вкладка Character) ---
      charEdit: null,

      // --- Память: лорбук и сжатие истории (вкладка Memory) ---
      horae: [],
      // «Обо мне» — память о пользователе для всех его чатов (GET /api/user-memory):
      // { settings, categories, items, block } или null, пока не загружена.
      userMem: null,
      userMemError: "",
      userMemNew: { category: "style", content: "" },
      userMemEdit: { id: null, content: "" },
      // Чей профиль открыт: "" — свой; админ может открыть "local" и "tg:<id>"
      // (Telegram без аккаунтов) — ими больше некому управлять.
      userMemProfile: "",
      userMemProfiles: [],
      // «Дневник» (2.28.0): записи персонажа о днях с вами и ваши дела с датами.
      diary: null,
      diaryError: "",
      diaryChar: null,          // чей дневник открыт (id персонажа)
      diaryEdit: { id: null, text: "", mood: "", digest: "" },
      diaryPlanEdit: { id: null, due: "", time: "", text: "" },
      diaryNewPlan: { due: "", time: "", text: "" },
      diaryShowDone: false,
      diaryRunning: false,
      diaryAuditing: false,
      diaryViewEdit: null,      // правка мнения персонажа (текст) или null
      // Мастер-снимок: каждые summaryEvery сообщений ИИ дописывает в него то,
      // что вышло из окна. Ложь — снимок не обновляется (см. memoryEngine).
      autoSummary: true,
      summaryEvery: 10,         // каждые сколько сообщений обновлять сводку (это платный запрос)
      // Активное окно: столько последних сообщений идут в модель как есть
      // (0 — вся история). Значение совпадает с DEFAULT_WINDOW сервера (50).
      // Прежние 20 одним разом поднимает миграция в loadUiPrefs (флаг
      // memory_defaults_v), выбранное вручную потом не перетирается.
      memoryWindow: 50,
      horaeFacts: true,         // извлекать атомарные факты и подмешивать релевантные
      // Мастер-память чата (иерархическая пакетная): параметры ручной пересборки.
      // Глобальные, как остальные ключи памяти. Здесь — умолчания MEMORY_*
      // сервера до первого ответа статуса: пока человек поле не менял, оно
      // показывает status().settings, то есть то, с чем сервер работает
      // (значение из .env), и в «ui» не пишется (см. MEM_UI_FIELDS).
      memoryBatch: 20,          // сообщений в одном пакете сжатия (1–200)
      memoryDelayMs: 1500,      // пауза между запросами к модели сводки, мс (0–60000)
      memorySnapshotTokens: 12000, // бюджет мастер-снимка, токенов (1000–40000 в поле)
      // Статус памяти ОТКРЫТОГО чата (GET /sessions/{id}/memory) или null: ещё
      // не загружен, старый сервер без эндпоинта, нет доступа. Шаблон на null
      // показывает пустое состояние, а не падает на memStatus.snapshot.
      memStatus: null,
      memBusy: false,           // идёт запрос панели: первая загрузка, запуск, сброс
      // Сбои опроса статуса подряд во время задания (сеть, 5xx). С третьего
      // панель пишет «Нет связи с сервером» и реже опрашивает (_memPollDelay).
      memPollFails: 0,
      // Чат, чью память сейчас сбрасывают (DELETE в полёте), или null. Сброс
      // ждёт конца текущего пакета на сервере — это бывают минуты. Хранится
      // id, а не флаг: ушли в другой чат — там «Сбрасываю…» не к месту.
      memPurgingId: null,
      groupReplyDelay: 3,       // пауза (сек) между ответами персонажей в группе
      groupWaiting: 0,          // идёт пауза перед следующим ответом группы (сек)

      // --- Обход цензуры ---
      // Настраиваемые категории Gemini (совпадают с censorship.SAFETY_CATEGORIES).
      safetyCategories: [
        ["HARM_CATEGORY_HARASSMENT", "Домогательства и травля"],
        ["HARM_CATEGORY_HATE_SPEECH", "Ненависть и вражда"],
        ["HARM_CATEGORY_SEXUALLY_EXPLICIT", "Откровенный контент"],
        ["HARM_CATEGORY_DANGEROUS_CONTENT", "Опасный контент"],
        ["HARM_CATEGORY_CIVIC_INTEGRITY", "Гражданская добропорядочность"],
      ],
      // Общие инструкции перед ответом — один текст на все чаты + библиотека своих
      // пресетов. Сам текст пишет пользователь, готовых промптов тут нет.
      jailbreak: { enabled: false, text: "", presets: [] },
      jailbreakPresetName: "",

      // --- Расход токенов (кнопка 📊) ---
      usageOpen: false,
      usage: null,
      // --- Счёт Google Cloud (2.12.0): оплата, расход, остаток кредита ---
      gcp: null,
      gcpLoading: false,
      gcpError: "",
      gcpLoadedAt: 0,
      gcpSettingsOpen: false,
      gcpDetailsOpen: false,
      gcpForm: { credit_amount: "", credit_since: "", credit_expires: "", warn_below: "",
                 project_id: "", bigquery: true, bq_table: "", prices: {} },
      // Готовые наборы «сколько платим за ход». Меняют три настройки разом:
      // окно контекста, объём базы знаний и окно файлов.
      economyModes: [
        { id: "eco", label: "🪙 Экономия", hint: "Минимум токенов на ход: короткая память, короткий справочник, файлы 3 последних сообщений",
          v: { context_tokens: 64000, knowledge_chars: 20000, files_window: 3 } },
        { id: "balance", label: "⚖️ Баланс", hint: "Рекомендуется: почти полная память без удвоенного тарифа Gemini, файлы 10 последних сообщений",
          v: { context_tokens: 200000, knowledge_chars: 60000, files_window: 10 } },
        { id: "max", label: "🔥 Максимум", hint: "Помнит всё (1 млн токенов), весь справочник и все файлы чата. Дорого!",
          v: { context_tokens: 1000000, knowledge_chars: 0, files_window: -1 } },
      ],
      // Окно файлов: готовые значения (своё число — в поле рядом).
      filesWindowPresets: [[0, "Только текущее"], [3, "3"], [5, "5"], [10, "10"], [20, "20"], [50, "50"], [-1, "Весь чат"]],
      // «Файлы для модели»: хранилище файлов у прокси для текущей модели
      // (GET /api/media/status). null — ещё не загружено.
      mediaStatus: null,
      mediaStatusError: "",
      mediaProbing: false,
      // Пустая форма записи памяти (тот же объект возвращает метод blankHorae()).
      // Без открытого чата — «во всех чатах» (как blankHorae); открыли чат — «только этот».
      horaeEdit: { id: null, category: "lore", title: "", content: "", keywords: "", always_on: false, enabled: true, priority: 0, scope: "global", origScope: "global" },

      // --- Персоны и заметка автора (вкладка Persona) ---
      personas: [],
      personaNew: { name: "", description: "", avatar_path: null },
      authorNote: "",
      sessionPersonaId: null,
      sessionPresetId: null,   // пресет этого чата (2.24.0), null — обычный 👤/⭐
      // Сам пресет чата {id, name, params} — приходит с чатом (2.26.2): у того,
      // с кем чатом поделились, личного пресета владельца в списке нет.
      sessionPreset: null,
      // Часовой пояс ТЕКУЩЕГО чата (IANA-имя): нейросеть видит время пользователя,
      // а метки времени сообщений показываются в этом поясе.
      sessionTimezone: "",

      // --- Адаптив / мобильный режим ---
      // Сайдбар: на десктопе показан по умолчанию, на мобильном скрыт; ☰ слайдит.
      sidebarOpen: (typeof window !== "undefined" && window.matchMedia)
        ? window.matchMedia("(min-width: 761px)").matches : true,

      // --- Фон чата ---
      sessionBg: "",
      bgPicker: false,
      bgPresets: [
        { name: "Нет", value: "" },
        { name: "Ночь", value: "linear-gradient(160deg,#0f1020,#1a1530)" },
        { name: "Закат", value: "linear-gradient(160deg,#3a1c2b,#7a3b2e)" },
        { name: "Лес", value: "linear-gradient(160deg,#0e2018,#1d3b2a)" },
        { name: "Море", value: "linear-gradient(160deg,#0b2030,#15455c)" },
        { name: "Туман", value: "linear-gradient(160deg,#1c1f26,#2b313d)" },
      ],

      // --- Меню генерации арта ---
      artMenu: false,

      // --- Доступ / администрирование ---
      accessCode: "",
      adminPassword: "",
      authStatus: { access_required: false, admin_set: false },
      needAccess: false, // показывать экран ввода кода
      accessInput: "",
      accessError: "",
      adminOpen: false,
      adminAuthed: false,
      adminPassInput: "",
      adminSec: { access_code: "", admin_password: "", basic_auth: { enabled: false, username: "", password: "" } },
      adminTg: { token: "", enabled: false, open_to_all: false, model: "", default_character_id: null, whitelist: [], requests: [], bot_state: { running: false, error: "" } },
      adminUsers: [],
      newWlId: "",

      // --- Ответ на конкретное сообщение ---
      replyToId: null,
      switchingChat: false,   // идёт переключение чата — отправка ждёт (openSession)

      // --- Звуковое уведомление ---
      soundOn: true,
      // Прокручивать ленту за ответом, пока он пишется. По умолчанию нет: экран
      // стоит, где вы читаете, а о конце ответа скажут звук и плашка. Включённое —
      // едет за текстом, только пока вы у нижнего края (см. _followStream).
      streamFollow: false,
      // Прокручивать ленту вниз, когда вы отправляете сообщение или файлы. По
      // умолчанию нет: отправили — лента стоит, где вы читаете (вниз — ⤓ / End).
      sendScroll: false,
      // Плавающий плеер (player.js). dock — что в нём открыто: очередь медиа
      // чата, с какого файла и секунды начать; seq растёт при каждом открытии.
      // dockTrack — какой файл играет сейчас (метка «в плеере» у вложения).
      dock: null,
      dockTrack: null,
      dockPlaying: false,
      // player.js не загрузился — кнопок «поверх» и переноса нет, файлы играют в ленте.
      hasDock: !!(window.TalePlayer && window.TalePlayer.MediaDock),
      // Играющее в ленте аудио/видео само уходит в плеер при прокрутке и смене чата.
      mediaAutoFloat: true,
      // Как начался идущий ответ: "send" — обычная отправка, "retry" — ответ на
      // повисшую реплику, "" — прочее (перегенерация, «Продолжить», группа,
      // канвас). «Дописать» (appendToRequest) умеет только первые два: там
      // остановленный ответ — отдельное новое сообщение, его можно убрать.
      streamKind: "",

      // --- Групповые чаты ---
      groups: [],
      groupModal: false,
      groupName: "Групповой чат",
      groupScenario: "",
      groupSelectedIds: [],
      groupInviteSelected: [],  // друзья, приглашаемые в группу при создании
      membersOpen: false,       // модалка «участники группы» (добавить/убрать)
      memberAddSelected: [],    // выбранные для добавления персонажи
      kbOpen: false,            // модалка «база знаний» чата
      kbFiles: [],              // список файлов базы знаний текущего чата
      kbUploading: false,       // идёт загрузка файла в базу знаний
      directorBar: false,       // показывать режиссёрскую панель (группа)
      // Аккордеон сайдбара: какие разделы раскрыты (по умолчанию — персонажи и чаты).
      openSections: { characters: true, chats: true, groups: false, shared: false },
      // Вежливый регион объявлений: скринридер узнаёт о ходе генерации. Объявляем
      // ЗАВЕРШЁННЫЙ ответ, а не каждый токен, иначе речь перезапускается десятки
      // раз в секунду и слушать её невозможно.
      liveStatus: "",
      // Недавние чаты первого экрана — теперь computed (см. recentChats): копия
      // среза allSessions, которую надо было не забыть обновить, отставала от
      // сайдбара и не знала ни о группах, ни о закрепе.

      // --- Приборы: телеметрия хода ---
      // Замеры делаются на КЛИЕНТЕ: токенизатор провайдера браузеру недоступен,
      // поэтому скорость считается по приросту символов и честно подписана оценкой.
      ctxStats: null,          // отчёт инспектора: веса блоков, обрезка, память
      liveUsage: null,
      ttsBusy: {},             // 2.39.0: id сообщения → озвучивается
      voiceLangs: [["ru", "русский"], ["auto", "авто"], ["en", "английский"], ["uk", "украинский"], ["de", "немецкий"],
        ["fr", "французский"], ["es", "испанский"], ["it", "итальянский"], ["pl", "польский"], ["ja", "японский"],
        ["zh", "китайский"], ["ko", "корейский"], ["kk", "казахский"], ["be", "белорусский"]],
      ttsPlay: {},             // id сообщения → «нажали 🔊» (плеер стартует)
      elVoices: null,          // голоса аккаунта ElevenLabs для вкладки «Персонаж»
      elVoicesErr: "",
      elModel: "",
      voiceSearch: "",
      voiceTest: { busy: false, audio: "", script: "" },         // 2.33.0: живые окна лимитов (60 с / 5 ч) по моделям
      voiceCfg: null,          // 2.37.0: озвучка ElevenLabs (ключи — только «…ab12»)
      vaultCfg: null,          // 2.41.0: хранилище Media Vault (ключ сервисного аккаунта не приходит)
      voiceCustom: false,      // выбрана «Своя модель (ID)»: поле не исчезает, пока ID совпадает с готовым
      vaultJson: "",
      vaultClearJson: false,
      modelsLoading: false,
      routingRoles: [
        { key: "studio_model", label: "🧠 Мозг и аналитика Studio (чтение медиа, таймкоды, планирование; без префикса — на активном аккаунте, как модель чата)", ph: "@chat — текущая модель чата" },
        { key: "veo_model", label: "🎬 Генерация видео (Veo)", ph: "veo-3.1-fast-generate-001" },
        { key: "image_model", label: "🎨 Картинки и правка (чат + Canvas)", ph: "модель артов из настроек выше" },
        { key: "music_model", label: "🎵 Музыка (Lyria)", ph: "lyria-002" },
        { key: "voice_director_model", label: "🎙 Режиссура озвучки (разметка перед ElevenLabs)", ph: "быстрая модель (или @chat)" },
        { key: "draft_model", label: "📄 Черновики разделов документов", ph: "быстрая модель (или @chat)" },
      ],
      remoteVoices: [],
      ctxBusy: false,
      inspectorOpen: false,
      genStartAt: 0,           // момент отправки
      genFirstAt: 0,           // момент первого токена
      genElapsed: 0,           // секунд идёт ход
      genTps: 0,               // символов в секунду -> оценка токенов
      // Цена за миллион входных токенов. Ноль означает «не показывать»: выдумывать
      // тарифы за пользователя нельзя, у каждого прокси они свои.
      pricePerMTok: Number(localStorage.getItem("pricePerMTok") || 0),

      // --- Режим ленты ---
      // Одно поле, как composerMode: normal | scene | work.
      // Режим «Работа с документом» намеренно НЕ восстанавливается из хранилища:
      // канвас живёт на сервере, а canvasOpen и canvas на старте всегда false и
      // null. Восстановленный «work» включал бы ровно ту ложь, ради которой
      // переписан setViewMode: режим подсвечен, а экран неотличим от обычного.
      viewMode: localStorage.getItem("viewMode") === "scene" ? "scene" : "normal",
      // Три режима одной комнаты — списком в data, а не таблицей внутри строкового
      // шаблона: по нему идёт v-for сегмента в шапке, и рядом с самим viewMode
      // видно, из каких ровно трёх значений это поле состоит.
      viewModes: [
        { id: "normal", icon: "💬", label: "Обычный", hint: "реплики как переписка" },
        { id: "scene", icon: "🎭", label: "Сцена", hint: "фон истории, имена янтарём" },
        { id: "work", icon: "📄", label: "Работа с документом", hint: "лента 42%, канвас 58%" },
      ],

      // ---------- Раскладка оболочки ----------
      // ВТОРАЯ ось, не путать с viewMode. viewMode это свойство ЛЕНТЫ: как
      // выглядят реплики. shellLayout — свойство ОБОЛОЧКИ: как расставлено
      // вокруг ленты всё остальное.
      //
      // Держим их раздельно намеренно. Продукт задуман как студия, которую
      // ролевик обустраивает под себя, и обустраивать он должен комнату, а не
      // выбирать между девятью безымянными сочетаниями. Поэтому раскладка —
      // редкая настройка «как у меня стоит мебель», а режим ленты остаётся
      // частым переключением по ходу истории.
      shellLayout: localStorage.getItem("shellLayout") || "modes",
      shellLayouts: [
        {
          id: "modes",
          icon: "🎛",
          label: "Комнаты",
          hint: "режим ленты поднят в первичную навигацию: сегмент сверху виден всегда",
        },
        {
          id: "document",
          icon: "📖",
          label: "Страница",
          hint: "контролы уходят на поля во время чтения и возвращаются по намерению",
        },
        {
          id: "name",
          icon: "⌘",
          label: "По имени",
          hint: "постоянного списка нет, всё вызывается строкой поиска и команд",
        },
      ],

      // --- Единый список чатов ---
      // Все чаты пользователя, а не только выбранного персонажа. Раньше раздел
      // «Чаты» существовал лишь при выбранном персонаже, и чтобы найти чат, надо
      // было сначала вспомнить персонажа — то есть вспомнить ответ до вопроса.
      allSessions: [],
      chatFilterChar: null,   // чип фильтра: id персонажа либо null («все»)

      // --- Командная палитра ---
      paletteOpen: false,
      paletteQuery: "",
      paletteIndex: 0,
      searchResults: [],
      searchBusy: false,
      // Команды палитры. Статический список: хранить здесь функции нельзя,
      // Vue обернул бы их в Proxy — диспетчеризация идёт по id в paletteRun.
      paletteCommands: [
        { id: "new", label: "Новый диалог", sub: "создать чат" },
        { id: "model", label: "/model — сменить модель", sub: "настройки генерации" },
        { id: "branch", label: "/branch — ветка от последней реплики", sub: "форк чата" },
        { id: "export", label: "/export — выгрузить чат", sub: "нативный формат" },
        { id: "settings", label: "/settings — настройки", sub: "панель параметров" },
        { id: "clear", label: "/clear — очистить поле ввода", sub: "сбросить режим композера" },
        // Режимы ленты. Палитра объявлена единым входом ко всему, но три главных
        // состояния приложения в неё не входили: добраться до них можно было
        // только мышью и только через безымянное «⋯».
        { id: "view-normal", label: "Режим: обычный", sub: "реплики как переписка" },
        { id: "view-scene", label: "Режим: сцена", sub: "фон истории, имена янтарём" },
        { id: "view-work", label: "Режим: работа с документом", sub: "лента 42%, канвас 58%" },
        // Раскладка — редкая настройка, и в «⋯» она лежала бы мёртвым грузом
        // рядом с двенадцатью другими пунктами. В палитре её находят по имени.
        { id: "shell-modes", label: "Раскладка: комнаты", sub: "сегмент режимов сверху" },
        { id: "shell-document", label: "Раскладка: страница", sub: "контролы на полях, лента как текст" },
        { id: "shell-name", label: "Раскладка: по имени", sub: "без постоянного списка" },
      ],
      groupDirector: false,
      liveBubbles: [], // живые пузыри разных персонажей при стриминге группы

      // --- Аккаунты ---
      userToken: "",
      currentUserObj: null,
      // Кому следующая реплика в общем чате (2.27.0): auto — решает сервер,
      // ai — персонажу, people — только людям. Держится до смены чата.
      sendAddress: "auto",
      needAuth: false,        // показывать экран входа/регистрации (режим аккаунтов)
      authTab: "login",       // login | register
      authForm: { username: "", password: "" },
      // Подтверждение пароля держим ОТДЕЛЬНО от authForm: authForm уходит на
      // сервер целиком (JSON.stringify), и подтверждению там делать нечего.
      authPassword2: "",
      authPassShown: false,   // показать пароль текстом — обе строки разом
      friends: [],
      // «Люди» (2.29.0): личная переписка с друзьями и пересылка реплик.
      peopleOpen: false,
      dmThreads: [],
      dmUnread: 0,
      dmWith: null,             // {id, name, avatar} — с кем открыта переписка
      dmMessages: [],
      dmMore: false,
      dmInput: "",
      dmSending: false,
      dmLoading: false,
      forwardMsg: null,         // реплика, которую пересылаем
      forwardTo: null,          // id друга
      forwardNote: "",
      friendsIncoming: [],
      newFriendName: "",
      inviteOpen: false,    // модалка приглашения друзей в чат
      inviteSessionId: null,
      inviteSelected: [],   // логины выбранных друзей
      sharedSessions: [],   // чаты, которыми со мной поделились
      sharedView: null,     // открытый сейчас «чужой» чат (из раздела «Доступные мне»)
      notifOpen: false,     // выпадашка уведомлений
      pendingChats: [],     // id чатов, куда пришёл ответ, пока вы были в другом чате (переживает F5)
      // Чаты, где сейчас идёт ответ: { [session_id]: { job_id, kind, stage } }.
      // Источник — шина /sse/events (snapshot/turn_started/turn_done), а без неё
      // (старый сервер) — свои ходы, уведённые в фон при смене чата.
      processingChats: {},
      busyMsg: {},          // { [message_id]: "del" | "edit" } — запрос по сообщению ещё идёт
      // Системные уведомления браузера (Notification API), когда вкладка в фоне.
      // Разрешение спрашиваем только из клика по галочке: браузеры молча
      // отклоняют запрос, сделанный без жеста пользователя.
      notifySystem: false,
      notifyHint: "",       // почему галочка не включилась (запрещено/не поддерживается)
      titleUnread: 0,       // ответы, пришедшие, пока вкладка была скрыта: «(N)» в заголовке
      activeJobChecking: false, // открыли чат и ещё не знаем, идёт ли в нём ответ
      toasts: [],           // всплывающие уведомления (тосты) в правом нижнем углу
      katexReady: false,    // KaTeX догрузился лениво -> перерисовать формулы
      chatFilter: "",       // строка поиска по чатам (появляется, когда их много)
      charFilter: "",       // то же по персонажам
      awayFromBottom: false, // отъехали от низа -> показать навигацию по чату
      jumpBusy: false,      // идёт дозагрузка истории для прыжка в начало
      composerH: 90,        // высота поля ввода: над ним висит панель навигации
      dialog: null,         // модальный диалог (подтверждение/ввод) вместо браузерных alert/prompt/confirm

      // --- Отладочный лог LLM ---
      debugOpen: false,
      debugEntries: [],
      envLocked: {},          // какие секреты приходят из переменных окружения
      // Панель отладки показывает ТОЛЬКО свои ходы. Раньше буфер был общим на
      // всё приложение, и в режиме аккаунтов туда попадала чужая переписка.
      debugAll: false,        // админ может посмотреть общий системный лог
      debugCanSeeAll: false,  // роль приходит с сервера, клиент её не решает

      // --- Профиль (привязка Telegram) ---
      profileOpen: false,
      linkCode: "",
    };
  },

  computed: {
    // Подпись того, что синхронизирует черновик: текст, «ответить на», состав файлов.
    draftSig() {
      return JSON.stringify([this.input, this.replyToId, this.pendingAttachments.map((a) => a.id)]);
    },
    // Окно файлов словами: «10 сообщений», «только текущее», «весь чат».
    filesWindowLabel() {
      const n = this.params.files_window;
      if (n == null || n === "") return "по умолчанию сервера";
      if (Number(n) < 0) return "весь чат";
      if (Number(n) === 0) return "только текущее сообщение";
      return n + " " + this.plural(Number(n), "сообщение", "сообщения", "сообщений");
    },
    // «Дневник»: персонаж открытого чата (в общем и групповом дневника нет).
    diaryChatChar() {
      if (this.sharedView || this.currentIsGroup) return null;
      const r = this.chatRow;
      return (r && r.character_id) || (this.selectedCharacter && this.selectedCharacter.id) || null;
    },
    diaryCharOptions() {
      const out = [...((this.diary && this.diary.characters) || [])];
      const cur = this.diaryChatChar;
      if (cur && !out.some((c) => c.id === cur)) {
        const ch = this.characters.find((c) => c.id === cur);
        out.unshift({ id: cur, name: (ch && ch.name) || (this.chatRow && this.chatRow.character_name) || "Персонаж", days: 0 });
      }
      return out;
    },
    diaryPlansOpen() {
      return ((this.diary && this.diary.plans) || []).filter((p) => p.status === "planned");
    },
    diaryPlansClosed() {
      return ((this.diary && this.diary.plans) || []).filter((p) => p.status !== "planned");
    },
    // «Обо мне»: действующие сведения и кандидаты, ждущие подтверждения.
    userMemActive() {
      return ((this.userMem && this.userMem.items) || []).filter((i) => i.status === "active");
    },
    userMemCandidates() {
      return ((this.userMem && this.userMem.items) || []).filter((i) => i.status !== "active");
    },
    // Записи лорбука «во всех чатах»: их стоит проверить, если чат «вспоминает»
    // то, чего в нём не было.
    horaeGlobalCount() {
      return (this.horae || []).filter((h) => !h.session_id && !h.character_id).length;
    },
    selectedCharacter() {
      return this.characters.find((c) => c.id === this.selectedCharacterId) || null;
    },
    // Поиск по списку: ищем и в названии, и в последней реплике — по чату
    // «Новый чат #7» вспомнить нечего, а по обрывку разговора вспоминается сразу.
    filteredSessions() {
      const q = this.chatFilter.trim().toLowerCase();
      if (!q) return this.sessions;
      return this.sessions.filter((s) =>
        (s.title || "").toLowerCase().includes(q) ||
        (s.preview || "").toLowerCase().includes(q));
    },
    filteredCharacters() {
      const q = this.charFilter.trim().toLowerCase();
      if (!q) return this.characters;
      return this.characters.filter((c) => (c.name || "").toLowerCase().includes(q));
    },
    // Ловушка, которую пользователь сам не свяжет: у Gemini режим размышлений
    // включает СВОЮ модерацию поверх safety_settings и душит контент даже при
    // пороге OFF. Авто-включение мы блокируем, но ручной выбор уважаем — значит
    // про конфликт надо предупредить прямо в настройках (см. backend/censorship.py).
    reasoningConflict() {
      const r = (this.params.reasoning_effort || "").toLowerCase();
      return this.params.disable_safety && r !== "" && r !== "auto" && r !== "disable";
    },
    // Открытая сейчас сессия из списка чатов (для заголовка «имя чата · #номер»).
    currentSession() {
      return this.sessions.find((s) => s.id === this.sessionId) || null;
    },
    // Полное имя открытого чата (обычный / группа / расшаренный).
    currentSessionTitle() {
      if (this.sharedView) return this.sharedView.title || "";
      if (this.currentIsGroup) return this.currentGroup.title || "";
      return this.currentSession ? (this.currentSession.title || "") : "";
    },
    // Запасная модель из настроек подключения (для баннера ошибки и ретрая).
    fallbackModel() {
      return ((this.connection && this.connection.fallback_model) || "").trim();
    },
    // Аватар в шапке чата: персонаж; для группы — первый участник с аватаркой.
    headerAvatar() {
      if (this.sharedView) return this.imgSrc(this.sharedView.character_avatar || "");
      if (this.currentIsGroup) {
        const withAva = (this.currentGroup.members || []).find((m) => m.avatar_path);
        return withAva ? this.imgSrc(withAva.avatar_path) : "";
      }
      return this.imgSrc((this.selectedCharacter && this.selectedCharacter.avatar_path) || "");
    },
    // Список часовых поясов для настройки чата (браузер знает полный список IANA).
    tzOptions() {
      try {
        if (Intl.supportedValuesOf) return Intl.supportedValuesOf("timeZone");
      } catch (e) {}
      return ["UTC", "Europe/Moscow", "Europe/Kaliningrad", "Europe/Samara",
              "Asia/Yekaterinburg", "Asia/Omsk", "Asia/Krasnoyarsk", "Asia/Irkutsk",
              "Asia/Yakutsk", "Asia/Vladivostok", "Asia/Magadan", "Asia/Kamchatka",
              "Europe/Kyiv", "Europe/Minsk", "Asia/Almaty", "Asia/Tashkent"];
    },
    lastAssistantId() {
      const a = [...this.messages].reverse().find((m) => m.role === "assistant" && m.address !== "file");
      return a ? a.id : null;
    },
    chatBgStyle() {
      const bg = this.sessionBg;
      if (!bg) return {};
      if (bg.startsWith("data:") || bg.startsWith("http") || bg.startsWith("/")) {
        return { backgroundImage: 'url("' + this.imgSrc(bg) + '")', backgroundSize: "cover", backgroundPosition: "center" };
      }
      return { background: bg }; // CSS-градиент/цвет
    },
    chatImages() {
      // Картинки, уже сгенерированные в этом чате (для установки на фон).
      const re = /!\[[^\]]*\]\(([^)]+)\)/g;
      const urls = [];
      for (const m of this.messages) {
        let match;
        while ((match = re.exec(m.content || "")) !== null) urls.push(match[1]);
      }
      return urls;
    },
    currentGroup() {
      return this.groups.find((g) => g.id === this.sessionId) || null;
    },
    currentIsGroup() {
      return !!this.currentGroup;
    },
    // Строка открытого чата (свой, группа или открытый мне другом).
    chatRow() {
      return this.sharedView || this.currentGroup || this.currentSession
        || this.allSessions.find((s) => s.id === this.sessionId) || null;
    },
    // Общий чат: людей больше одного (2.27.0).
    isSharedChat() {
      const r = this.chatRow;
      return !!(this.sharedView || (r && r.shares > 0));
    },
    // Общий чат-мессенджер: персонаж отвечает, только когда обращаются к нему.
    isMessengerChat() {
      return this.isSharedChat && ((this.chatRow && this.chatRow.reply_mode) || "auto") !== "always";
    },
    // Кому отвечает персонаж — для подписей «→ Джеми» (дательный падеж — по
    // имени не сделать, поэтому имя как есть, а без имени — «персонажу»).
    chatCharName() {
      const r = this.chatRow;
      if ((r && r.is_group) || this.currentIsGroup) return "персонажам";
      return (r && r.character_name) || (this.selectedCharacter && this.selectedCharacter.name) || "персонажу";
    },
    myUserId() {
      return (this.currentUserObj && this.currentUserObj.id) || null;
    },
    sendAddressLabel() {
      return { auto: "🤖 Авто", ai: "🎭 " + this.chatCharName, people: "👥 Людям" }[this.sendAddress] || "🤖 Авто";
    },
    isAdmin() {
      // В режиме аккаунтов админ определяется ролью; в режиме кода доступа админка
      // открыта (гейт по паролю администратора при открытии).
      if (this.authStatus.accounts_enabled) {
        return !!(this.currentUserObj && this.currentUserObj.role === "admin");
      }
      return true;
    },
    replyToMsg() {
      return this.messages.find((m) => m.id === this.replyToId) || null;
    },
    // Карточка «Google Cloud» — администратору. В режиме кода доступа путь
    // /api/admin/ требует ещё пароль администратора, если он задан.
    gcpVisible() {
      if (!this.isAdmin) return false;
      return this.authStatus.accounts_enabled || !this.authStatus.admin_set || !!this.adminPassword;
    },
    // Карточка «Google Cloud»: доля оставшегося кредита и откуда цифры.
    gcpCreditPct() {
      const c = this.gcp && this.gcp.credit;
      if (!c || !c.amount) return 0;
      return Math.max(0, Math.min(100, Math.round((c.remaining / c.amount) * 100)));
    },
    gcpSourceLine() {
      const g = this.gcp;
      if (!g) return "";
      const bq = g.bigquery || {};
      const est = "оценка по токенам TaleEngine (генерация картинок, хранение файлов и другие сервисы Google в неё не входят)";
      if (bq.state === "ok") {
        return bq.exported_at
          ? `Точно по Google — до ${this.fmtDay(g.month.exact_until)} (экспорт от ${this.fmtDay(bq.exported_at)} ${String(bq.exported_at).slice(11, 16)} UTC), позже — ${est}.`
          : `Экспорт BigQuery подключён, данных за период пока нет. Сейчас — ${est}.`;
      }
      if (bq.state === "no_table") return `Экспорт BigQuery: таблица ещё не появилась (Google создаёт её в течение нескольких часов после включения). Пока — ${est}.`;
      if (bq.state === "error") return `Экспорт BigQuery: ${bq.error} Пока — ${est}.`;
      return est.charAt(0).toUpperCase() + est.slice(1) + ".";
    },
    canvasSelText() {
      if (!this.canvas || this.canvasSel.end <= this.canvasSel.start) return "";
      return (this.canvas.content || "").slice(this.canvasSel.start, this.canvasSel.end);
    },
    // Хоть одно вложение ещё читается (спиннер) — отправку задерживаем до готовности.
    attachmentsLoading() {
      return this.pendingAttachments.some((a) => a.loading);
    },
    // Размер порции сообщений (предзагрузка) — из настройки, в разумных пределах.
    msgPageSize() {
      return Math.min(400, Math.max(10, Math.round(Number(this.messagePreload) || 40)));
    },
    // Последний ход остался без ответа (ошибка/обрыв/ручная остановка) — можно повторить.
    // Можно ли дописать к идущему запросу: обычный ответ личного чата, есть текст.
    canAppend() {
      return this.streaming && !!this.streamKind && !this.currentIsGroup && this.composerMode === "text";
    },
    canRetry() {
      if (this.streaming || !this.messages.length) return false;
      // Общий чат: реплика людям (или ждущая очереди) — ответа и не ждали.
      const tail = this.messages[this.messages.length - 1];
      if (tail && tail.role === "user" && (tail.address === "people" || tail.address_queued)) return false;
      // Пока у чата есть живой ход на сервере (ответ досчитывается после F5,
      // идёт из другой вкладки или Telegram), «не получен» — ложь, а кнопка
      // «Повторить» запустила бы второй, параллельный ответ на ту же реплику.
      // Пока не спросили сервер (только открыли чат) — тоже молчим.
      if (this.processingChats[this.sessionId] || this.activeJobChecking) return false;
      const last = this.messages[this.messages.length - 1];
      return last.role === "user" && last.id !== "tmp";
    },
    // Строка индикатора хода. На стадии streaming её нет: там индикатор —
    // обычный курсор в пузыре ответа. Пустая строка — индикатор не показываем.
    turnStageLabel() {
      if (!this.streaming) return "";
      const sec = Math.max(0, Math.floor(((this.turnNow || Date.now()) - (this.turnStartedAt || Date.now())) / 1000));
      const t = Math.floor(sec / 60) + ":" + String(sec % 60).padStart(2, "0");
      switch (this.turnStage) {
        case "preparing": return "Готовлю запрос… · " + t;
        case "waiting": return "Жду ответ модели · " + t;
        case "thinking": return "Модель думает · " + t;
        case "saving": return "Сохраняю ответ…";
        default: return "";
      }
    },
    // Веб-приложение (HTML/CSS/JS/React) — для него доступен live-предпросмотр в iframe.
    canvasIsWeb() {
      if (!this.canvas || this.canvas.kind !== "code") return false;
      const c = this.canvas.content || "";
      const low = c.toLowerCase();
      return low.includes("<!doctype html") || low.includes("<html") || low.includes("<body")
        || (low.includes("<div") && (low.includes("<script") || low.includes("<style")))
        || /\b(import\s+react|from\s+['"]react['"]|reactdom|react\.)/i.test(c)
        || (/export\s+default/.test(c) && /<[A-Z][A-Za-z0-9]*[\s/>]/.test(c)); // JSX-компонент
    },
    // HTML для iframe-предпросмотра: полный HTML — как есть; React/JSX — оборачиваем в
    // React+Babel (CDN) и рендерим компонент App; фрагмент/CSS/JS — оборачиваем в страницу.
    previewSrcdoc() {
      const code = this.canvas ? (this.canvas.content || "") : "";
      const low = code.toLowerCase();
      if (low.includes("<!doctype") || low.includes("<html")) return code;
      const isReact = /\b(import\s+react|from\s+['"]react['"]|reactdom|react\.)/i.test(code)
        || (/export\s+default/.test(code) && /<[A-Z][A-Za-z0-9]*[\s/>]/.test(code));
      if (isReact) {
        const cleaned = code
          .replace(/^\s*import[^\n]*\n/gm, "")
          .replace(/export\s+default\s+function/g, "function")
          .replace(/export\s+default\s+/g, "const __default = ");
        return '<!DOCTYPE html><html><head><meta charset="utf-8">'
          + '<script src="https://unpkg.com/react@18/umd/react.production.min.js"></scr' + 'ipt>'
          + '<script src="https://unpkg.com/react-dom@18/umd/react-dom.production.min.js"></scr' + 'ipt>'
          + '<script src="https://unpkg.com/@babel/standalone/babel.min.js"></scr' + 'ipt>'
          + '<style>body{font-family:system-ui;margin:0;padding:14px;color:#111}</style></head>'
          + '<body><div id="root"></div><script type="text/babel">\n' + cleaned
          + '\n;(function(){try{var C=(typeof App!=="undefined"&&App)||(typeof __default!=="undefined"&&__default);'
          + 'if(C){ReactDOM.createRoot(document.getElementById("root")).render(React.createElement(C));}'
          + 'else{document.getElementById("root").innerHTML="<i>Нет компонента App для предпросмотра</i>";}}'
          + 'catch(e){document.body.innerHTML="<pre style=\\"color:#c00;white-space:pre-wrap\\">"+e+"</pre>";}})();'
          + '\n</scr' + 'ipt></body></html>';
      }
      // HTML-фрагмент / CSS / JS — простая страница.
      return '<!DOCTYPE html><html><head><meta charset="utf-8">'
        + '<style>body{font-family:system-ui;margin:0;padding:14px;color:#111}</style></head>'
        + '<body>' + code + '</body></html>';
    },
    composerPlaceholder() {
      if (this.composerMode === "canvasCmd") return "Что сделать с Canvas… (Esc — обычное сообщение)";
      if (this.composerMode === "canvasGen") return "Опишите документ или код… (Esc — обычное сообщение)";
      if (this.composerMode === "art") return "Опишите картинку… (Esc — обычное сообщение)";
      if (this.isMessengerChat) {
        const who = { "персонажам": "персонажи", "персонажу": "персонаж" }[this.chatCharName] || this.chatCharName;
        if (this.streaming) return "Пишите — реплика уйдёт сразу, не дожидаясь ответа";
        if (this.sendAddress === "people") return "Сообщение людям — персонаж промолчит";
        if (this.sendAddress === "ai") return "Сообщение — ответит " + who;
        return "Сообщение… " + who + " ответит, если обратиться по имени или по смыслу";
      }
      if (this.currentIsGroup) return "Сообщение… Режиссура: +Имя вызвать, -Имя исключить (🎬)";
      if (this.canAppend) return "Дописать к запросу — ответ начнётся заново с учётом дописанного"
        + (this.isTouch ? "" : " (Enter)");
      return this.isTouch
        ? "Сообщение… (Enter — перенос строки)"
        : "Сообщение… (Enter — отправить, Shift+Enter — перенос)";
    },
    // Открыт ли хоть какой-то модальный слой. Один признак на все окна:
    // по нему работают и удержание фокуса, и его возврат.
    overlayOpen() {
      return !!(this.dialog || this.lightbox || this.adminOpen || this.kbOpen
        || this.membersOpen || this.groupModal || this.inviteOpen || this.profileOpen
        || this.debugOpen || this.usageOpen || this.drawerTab || this.paletteOpen
        || this.inspectorOpen);
    },

    // ---------- Шапка ----------
    headerTitle() {
      if (this.sharedView) return "🔗 " + this.sharedView.title;
      if (!this.sessionId) return "TaleEngine";
      return this.currentSessionTitle || "Чат";
    },
    // Вторая строка: кто в чате и его номер. Раньше это были три отдельные
    // пилюли, две из которых повторяли заголовок.
    headerSubtitle() {
      if (!this.sessionId) return "";
      const who = this.currentIsGroup
        ? (this.currentGroup ? this.currentGroup.members.map((m) => m.name).join(", ") : "группа")
        : (this.selectedCharacter ? this.selectedCharacter.name : "");
      return (who ? who + " · " : "") + "#" + this.sessionId;
    },

    // ---------- Единый список чатов ----------
    // Личные, групповые и расшаренные в одной ленте с признаком вида. Порядок —
    // sortChats: закреп выше всего, затем последняя активность (activity_at
    // приходит с сервера у всех трёх видов). Закреп расшаренного чата — дело его
    // владельца, у меня такой чат всегда среди незакреплённых.
    unifiedChats() {
      const rows = [];
      for (const s of this.allSessions) {
        rows.push({ ...s, kind: "chat", sortKey: s.last_id || 0 });
      }
      for (const g of this.groups) {
        rows.push({
          ...g, kind: "group", sortKey: g.last_id || 0,
          character_name: (g.members || []).map((m) => m.name).join(", "),
        });
      }
      for (const s of this.sharedSessions) {
        rows.push({ ...s, kind: "shared", pinned: false, sortKey: s.last_id || 0 });
      }
      return sortChats(rows);
    },
    // «Недавние диалоги» первого экрана — голова того же единого списка, а не
    // отдельный срез личных чатов: порядок и закреп здесь ровно как в сайдбаре.
    recentChats() {
      return this.unifiedChats.slice(0, 5);
    },
    // Сокращать строку действий под сообщением до четырёх главных и «⋯»: на
    // пальце (наведения нет, каждая цель 44px) и в узком окне (места нет).
    // Широкий планшет — палец, значит сокращаем; узкое окно с мышью — места нет,
    // значит тоже. Остаётся только широкий экран с мышью: там строка видна
    // целиком и проявляется по наведению (см. @media (hover: hover) в CSS).
    compactActions() {
      return this.coarse || this.narrow;
    },
    // Чипы фильтра: только персонажи, у которых чаты реально есть.
    chatFilterChips() {
      const seen = new Map();
      for (const s of this.allSessions) {
        if (!s.character_id) continue;
        if (!seen.has(s.character_id)) {
          seen.set(s.character_id, { id: s.character_id, name: s.character_name || "Без имени", n: 0 });
        }
        seen.get(s.character_id).n += 1;
      }
      return Array.from(seen.values()).sort((a, b) => b.n - a.n);
    },
    visibleChats() {
      const q = (this.chatFilter || "").trim().toLowerCase();
      return this.unifiedChats.filter((s) => {
        if (this.chatFilterChar !== null && s.character_id !== this.chatFilterChar) return false;
        if (!q) return true;
        return (s.title || "").toLowerCase().includes(q)
          || (s.preview || "").toLowerCase().includes(q)
          || (s.character_name || "").toLowerCase().includes(q);
      });
    },

    // ---------- Живые лимиты (2.33.0) ----------
    // Модель этого чата с префиксом активного аккаунта — так её считает прокси.
    hudModel() {
      const conn = this.connection || {};
      const m = (this.params && this.params.model) || conn.default_model || "";
      const accs = conn.accounts || [];
      const a = accs[Number(conn.active_account) || 0] || {};
      const p = (a.prefix || "").trim();
      return p && m && !accs.some((x) => x.prefix && m.startsWith(x.prefix)) ? p + m : m;
    },
    hud() {
      const rows = (this.liveUsage && this.liveUsage.models) || [];
      return rows.find((r) => r.model === this.hudModel) || null;
    },
    // Минутный лимит входа: из заголовков прокси, иначе ориентир Tier 1 Google
    // (Pro/Carbon/Argon/Neon — 500 тыс., Flash/Hydrogen/Lite — 2 млн).
    hudLimit() {
      const h = (this.hud && this.hud.headers) || {};
      if (Number(h["x-ratelimit-limit-tokens"])) return Number(h["x-ratelimit-limit-tokens"]);
      const m = (this.hudModel || "").toLowerCase();
      if (/flash|hydrogen|lite/.test(m)) return 2000000;
      if (/carbon|argon|neon|pro/.test(m)) return 500000;
      return 0;
    },
    // Оценка того, что добавит отправка: текст поля и файлы в нём.
    composerEstimate() {
      let t = Math.round((this.input || "").length / 3.5);
      for (const a of this.pendingAttachments || []) {
        if (a.vaultTokens) t += a.vaultTokens;
        else if (a.type === "image") t += 1100;
        else if (a.type === "audio") t += Math.round((a.size || 0) / 16000 * 32);
        else if (a.type === "video") t += Math.round((a.size || 0) / 400000 * 280);
      }
      return t;
    },
    // Ход целиком: окно контекста + новое. Если вместе с уже потраченным за
    // минуту выходит за лимит — предупреждаем до 429.
    hudSendTokens() {
      return ((this.ctxStats && this.ctxStats.total_tokens) || 0) + this.composerEstimate;
    },
    hudWarn() {
      const lim = this.hudLimit;
      if (!lim) return "";
      const used = (this.hud && this.hud.itpm) || 0;
      if (used + this.hudSendTokens > lim) {
        const wait = this.hud && this.hud.decay_in ? " — подождите ~" + Math.ceil(this.hud.decay_in) + " с" : "";
        return "ход ≈" + this.fmtTokens(this.hudSendTokens) + " + за минуту " + this.fmtTokens(used)
          + " > лимита " + this.fmtTokens(lim) + wait;
      }
      return "";
    },

    // ---------- Приборы ----------
    // Доля занятого окна контекста. Считается по отчёту инспектора, то есть по
    // тем же числам, что уйдут в модель, а не по отдельной оценке рядом.
    ctxFill() {
      if (!this.ctxStats || !this.ctxStats.budget) return 0;
      return Math.min(100, Math.round((this.ctxStats.total_tokens / this.ctxStats.budget) * 100));
    },
    ctxLevel() {
      const p = this.ctxFill;
      return p >= 90 ? "crit" : p >= 70 ? "warn" : "ok";
    },
    // Монитор токенов: три яруса хода из отчёта инспектора (ctxStats.tiers).
    // Старый сервер их не присылает — тогда null, и монитор просто не рисуется.
    memTiers() {
      const t = this.ctxStats && this.ctxStats.tiers;
      return t && typeof t === "object" ? t : null;
    },
    // Группа: сервер ярусы не считает (tiers: null, tiers_unavailable: "group")
    // — групповой ход собирается иначе, и окна у него нет. Без этого признака
    // монитор просто пропадал бы, и пустое место читалось бы как сбой.
    memTiersGroup() {
      return !!this.ctxStats && this.ctxStats.tiers_unavailable === "group";
    },
    // Сегменты полосы и подписи к ним одним списком: вкладка «Память» и
    // инспектор рисуют по нему одну и ту же разбивку, и подписи не разъедутся.
    memTierRows() {
      const t = this.memTiers;
      if (!t) return [];
      const k = t.window_messages;
      const win = typeof k === "number"
        ? "Окно (" + this.fmtNum(k) + " " + this.plural(k, "сообщение", "сообщения", "сообщений") + ")"
        : "Окно";
      return [
        { cls: "seg-guides", label: "Системный промпт и якоря", tokens: t.system },
        { cls: "seg-horae", label: "Память: снимок, Хроника, факты", tokens: t.memory },
        { cls: "seg-history", label: win, tokens: t.window },
      ].map((r) => ({ ...r, pct: this.sharePct(r.tokens, t.total) }));
    },
    // Задание памяти идёт или ждёт очереди: показываем прогресс, опрашиваем
    // статус и не даём запустить второе.
    memJobActive() {
      const job = this.memStatus && this.memStatus.job;
      return !!job && (job.status === "running" || job.status === "queued");
    },
    // Строка прогресса: строка сервера «[Обработано 140/800 …]» и рядом — с
    // какого времени задание идёт. У задания в очереди строки сервера ещё нет,
    // и время его постановки ничего не говорит: вместо них — «В очереди».
    memJobLine() {
      const job = this.memStatus && this.memStatus.job;
      if (!job) return "";
      let since = "";
      if (job.status === "queued") since = "в очереди";
      else if (this.fmtClock(job.started_at)) since = "идёт с " + this.fmtClock(job.started_at);
      const s = [job.line, since].filter(Boolean).join(" · ");
      if (s) return s.charAt(0).toUpperCase() + s.slice(1);
      // Ни строки, ни времени (сервер их не прислал): пустая строка под
      // полосой выглядела бы как зависание.
      return job.status === "running" ? "Идёт…" : "";
    },
    // Под строкой прогресса (спека §9): «Пакет 8 · сбой API — повтор через 3 с».
    // batches — сколько пакетов уже ЗАПИСАНО. Пока модель сворачивает пакет
    // (merge, его повтор retry, сжатие хроники compact внутри того же
    // пакета), записано на один меньше: раньше строка всё это время называла
    // предыдущий пакет, а у первого номера не было вовсе. Поэтому в работе —
    // batches + 1. Пауза wait стоит МЕЖДУ запросами — там честно «после
    // пакета N» (записанного); после пауз и в прочих фазах — просто «Пакет N»,
    // но без «Пакета 0»: он читается как сбой. Без фазы и номера строки нет
    // вовсе — лишняя пустая строка в живом регионе ни к чему.
    memJobPhase() {
      const job = this.memStatus && this.memStatus.job;
      if (!job || job.status !== "running") return "";
      const parts = [];
      const n = Number(job.batches) || 0;
      const working = job.phase === "merge" || job.phase === "retry" || job.phase === "compact";
      if (working) parts.push("Пакет " + this.fmtNum(n + 1));
      else if (job.phase === "wait") { if (n > 0) parts.push("после пакета " + this.fmtNum(n)); }
      else if (n > 0) parts.push("Пакет " + this.fmtNum(n));
      if (job.phase === "wait") parts.push("пауза между запросами");
      else if (job.phase === "compact") parts.push("сжатие хроники");
      else if (job.phase === "retry") {
        // retry_in_s — float (2.4817 с): вверх до целых, чтобы не обещать
        // повтор раньше, чем он будет. Числа нет — просто «повторяю».
        const s = Number(job.retry_in_s);
        parts.push(job.retry_in_s != null && s > 0
          ? "сбой API — повтор через " + Math.ceil(s) + " с"
          : "сбой API — повторяю…");
      }
      const s = parts.join(" · ");
      return s ? s.charAt(0).toUpperCase() + s.slice(1) : "";
    },
    // Сброс памяти ОТКРЫТОГО чата ещё ждёт ответа сервера.
    memPurging() {
      return this.memPurgingId != null && this.memPurgingId === this.sessionId;
    },
    // Чем по умолчанию сжимается старая история (выбор в «Память» → «Сжатие
    // истории»): свёртки Хроники, мастер-снимок или ничто. Работает ровно один
    // механизм — сервер решает это для каждого чата (horae_engine.compression_engine).
    memoryEngine() {
      if (this.horaeGlobalSummary) return "horae";
      return this.autoSummary ? "snapshot" : "off";
    },
    // Выбор меняет глобальные настройки Хроники, а их пишет только
    // администратор: не-администратору свёртки Хроники недоступны, а если они
    // уже включены — сменить выбор он не может вовсе.
    memoryEngineLocked() { return !this.isAdmin && !!this.horaeGlobalSummary; },
    // Кто сжимает историю ОТКРЫТОГО чата (статус памяти → compression) или null.
    chatEngine() {
      const c = this.memStatus && this.memStatus.compression;
      return c ? c.engine : null;
    },
    // Чат живёт не по общему выбору (свои настройки Хроники у чата или
    // персонажа, Хроника в чате выключена) — говорим прямо, иначе выбор выше
    // выглядел бы несработавшим.
    chatEngineNote() {
      const c = this.memStatus && this.memStatus.compression;
      if (!c || this.horaeGlobalSummary === null || c.engine === this.memoryEngine) return "";
      const name = { snapshot: "мастер-снимок", horae: "свёртки Хроники", off: "ничто — сжатие выключено" }[c.engine] || c.engine;
      const why = c.summary_layer === "chat" ? " — так выбрано в настройках Хроники этого чата"
        : c.summary_layer === "character" ? " — так выбрано в профиле Хроники персонажа" : "";
      return "В этом чате историю сжимает " + name + why + ".";
    },
    // Предупреждения памяти под строкой статуса: снимка (snapshot.warnings —
    // «превышает бюджет», «лимит вывода модели меньше бюджета») и
    // завершённого задания (job.warnings — «пересборка не нашла сообщений
    // старше окна — прежний снимок оставлен», «модель потеряла N записей»).
    // Раньше панель их выбрасывала, и пустая пересборка выглядела как
    // стёртая память. У идущего задания список ещё растёт — показываем по
    // завершении. Не больше 5 строк: длинный список вытеснил бы кнопки.
    memWarnings() {
      const st = this.memStatus;
      if (!st) return [];
      const list = (x) => (Array.isArray(x) ? x : [])
        .filter((w) => typeof w === "string" && w.trim()).map((w) => w.trim());
      const job = st.job;
      const finished = !!job && job.status !== "running" && job.status !== "queued";
      const all = [...new Set([...list(st.snapshot && st.snapshot.warnings),
        ...(finished ? list(job.warnings) : [])])]
        .map((w) => "⚠ " + w.charAt(0).toUpperCase() + w.slice(1));
      if (all.length <= 5) return all;
      const rest = all.length - 4;
      return [...all.slice(0, 4),
        "…и ещё " + rest + " " + this.plural(rest, "предупреждение", "предупреждения", "предупреждений")];
    },
    // Сбой ежеходного обновления памяти (snapshot.last_error). Сервер после
    // него пропускает проходы до retry_after, чтобы не жечь запросы на каждом
    // ходу, — и без этой строки память молча замерзала бы. Пока идёт ручное
    // задание, строка не к месту: оно само и есть следующая попытка.
    memLastError() {
      const st = this.memStatus;
      const err = st && st.snapshot && st.snapshot.last_error;
      if (!err || typeof err !== "object" || this.memJobActive) return "";
      const msg = typeof err.message === "string" ? err.message.trim().replace(/[.\s]+$/, "") : "";
      // Проход запускает ход чата, а не таймер: после retry_after попытка будет
      // с первым ходом, поэтому «после HH:MM». Время прошло или его нет — пауза
      // кончилась, повторит ближайший ход.
      const at = st.snapshot.retry_after ? new Date(st.snapshot.retry_after) : null;
      const when = at && !isNaN(at) && at.getTime() > Date.now()
        ? "после " + this.fmtClock(st.snapshot.retry_after) : "со следующим ходом";
      return "⚠ Память не обновилась" + (msg ? ": " + msg : "") + ". Следующая попытка — "
        + when + " или кнопкой «Догнать».";
    },
    // Бюджет снимка больше, чем модель памяти может выдать за один ответ
    // (settings.max_snapshot_tokens считает сервер по лимиту вывода модели;
    // null — лимит неизвестен). Снимок переписывается целиком, и такой бюджет
    // обрывал бы каждое обновление посреди текста.
    memSnapCap() {
      const s = this.memStatus && this.memStatus.settings;
      const cap = s ? Number(s.max_snapshot_tokens) : NaN;
      if (!s || s.max_snapshot_tokens == null || !(cap > 0)) return "";
      if (cap >= Number(this.memorySnapshotTokens)) return "";
      return "⚠ Модель памяти выдаёт не больше ≈" + this.fmtNum(cap) + " токенов снимка — уменьшите бюджет";
    },
    // Стоимость показываем ТОЛЬКО если пользователь задал свой тариф: у каждого
    // прокси он свой, и выдуманное число здесь хуже отсутствующего.
    ctxCost() {
      if (!this.pricePerMTok || !this.ctxStats) return "";
      const usd = (this.ctxStats.total_tokens / 1e6) * this.pricePerMTok;
      return usd < 0.01 ? "<0.01" : usd.toFixed(2);
    },
    fmtCtx() {
      if (!this.ctxStats) return "";
      const t = this.ctxStats.total_tokens;
      return t >= 1000 ? Math.round(t / 1000) + "к" : String(t);
    },

    // ---------- Командная палитра ----------
    paletteItems() {
      const raw = this.paletteQuery.trim();
      const q = raw.replace(/^\//, "");
      const out = [];
      const add = (kind, item, hay) => {
        const score = this._fuzzy(hay, q);
        if (score >= 0) out.push({ ...item, kind, score });
      };
      for (const c of this.paletteCommands) {
        add("cmd", { id: c.id, label: c.label, sub: c.sub }, c.label + " " + c.id);
      }
      // Слэш означает «только команды»: иначе выдача тонет в чатах.
      if (!raw.startsWith("/")) {
        for (const s of this.unifiedChats.slice(0, 300)) {
          add("chat", { id: s.id, label: s.title || "Чат", sub: s.character_name || "чат", row: s },
            (s.title || "") + " " + (s.character_name || ""));
        }
        for (const c of this.characters) {
          add("char", { id: c.id, label: c.name, sub: "персонаж" }, c.name);
        }
      }
      out.sort((a, b) => a.score - b.score);
      const head = out.slice(0, 10);
      // Найденные реплики идут отдельным блоком после команд и чатов: они
      // приходят с сервера асинхронно и не участвуют в нечётком ранжировании.
      for (const r of this.searchResults.slice(0, 10)) {
        head.push({
          kind: "msg", id: r.message_id, sid: r.session_id,
          label: r.session_title || "Чат", sub: r.snippet, score: 0,
        });
      }
      return head;
    },
  },

  methods: {
    // ---------- Общий REST-помощник ----------
    async api(path, opts = {}) {
      const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
      if (this.accessCode) headers["X-Access-Code"] = this.accessCode;
      if (this.adminPassword) headers["X-Admin-Password"] = this.adminPassword;
      if (this.userToken) headers["X-User-Token"] = this.userToken;
      const res = await fetch("/api" + path, { ...opts, headers });
      if (res.status === 401) this.needAccess = true; // код доступа изменился
      if (!res.ok) {
        // Достаём реальный текст ошибки сервера (а не просто код).
        let detail = "HTTP " + res.status;
        let jobId = null;
        try {
          const j = await res.json();
          // 422 FastAPI — список ошибок полей: «поле: что не так», а не [object Object].
          if (j && Array.isArray(j.detail)) detail = j.detail.map((d) => ((d.loc || []).slice(-1)[0] || "") + ": " + (d.msg || "")).join("; ");
          else if (j && j.detail && typeof j.detail === "object") detail = j.detail.detail || j.detail.message || detail;
          else if (j && j.detail) detail = j.detail;
          jobId = (j && (j.job_id || (j.detail && j.detail.job_id))) || null;
        } catch (e) {}
        // Код ответа — рядом с текстом: вызывающему иногда важно отличить
        // «чата больше нет» (403/404) от сбоя сети, а по тексту это ненадёжно.
        // 409 «в чате уже идёт ответ» несёт job_id того хода — к нему подписываемся.
        const err = new Error(detail);
        err.status = res.status;
        err.jobId = jobId;
        throw err;
      }
      return res.status === 204 ? null : res.json();
    },

    // ---------- Ленивая подгрузка тяжёлых библиотек ----------
    // KaTeX и lamejs вместе весят больше всего остального фронтенда, а нужны
    // редко: формулы встречаются не в каждом чате, запись голоса — тем более.
    // Раньше они висели в <head> и их ждал КАЖДЫЙ заход, включая мобильный.
    _loadOnce(key, urls) {
      this._loading = this._loading || {};
      if (this._loading[key]) return this._loading[key];
      this._loading[key] = Promise.all(urls.map((cdn) => new Promise((resolve, reject) => {
        const url = vendorUrl(cdn);
        let el;
        if (url.endsWith(".css")) {
          el = document.createElement("link");
          el.rel = "stylesheet";
          el.href = url;
        } else {
          el = document.createElement("script");
          el.src = url;
        }
        el.onload = resolve;
        el.onerror = reject;
        document.head.appendChild(el);
      })));
      return this._loading[key];
    },
    ensureKatex() {
      if (window.katex) return Promise.resolve();
      return this._loadOnce("katex", [
        "https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css",
        "https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.js",
      ]).then(() => {
        // Флаг реактивный: renderMd на него подписан, поэтому уже показанные
        // сообщения перерисуются сами, и формула проявится без перезагрузки.
        this.katexReady = true;
      }).catch(() => {});
    },
    ensureLame() {
      if (window.lamejs) return Promise.resolve();
      return this._loadOnce("lame", [
        "https://cdn.jsdelivr.net/npm/lamejs@1.2.1/lame.min.js",
      ]).catch(() => {});
    },

    renderMd(text) {
      // Подписка на флаг: когда KaTeX догрузится, Vue перерисует сообщения.
      void this.katexReady;
      // Формула в тексте есть, а библиотеки ещё нет — тянем её сейчас.
      if (!window.katex && /\$\$|\\\[|\\\(|\$[^$\n]+\$/.test(text || "")) {
        this.ensureKatex();
      }
      // LaTeX: формулы вырезаются ДО markdown-it (иначе он «съедает» \( \[ и **),
      // рендерятся KaTeX'ом и подставляются обратно уже готовым HTML.
      const math = [];
      const protectedText = this._extractMath(text || "", math);
      let html = md.render(protectedText);
      if (math.length) {
        html = html.replace(/%%MATH-(\d+)%%/g, (_, i) => math[+i] || "");
      }
      // ADD_DATA_URI_TAGS: разрешаем <img src="data:..."> (сгенерированные арты).
      // Панель с кнопкой копирования навешиваем ПОСЛЕ санитайза — иначе DOMPurify
      // вырезал бы нашу же кнопку.
      return this._withCodeToolbar(DOMPurify.sanitize(html, { ADD_DATA_URI_TAGS: ["img"] }));
    },

    // ---------- Horae: теги в тексте и строка под ответом ----------
    // Выражения шаблона не видят window, поэтому HoraeUI зовём через методы.
    // Нет horae.js (не загрузился) — текст как есть: теги видны, но ответ цел.
    // partial=true — режим стрима: отрезается и незакрытый хвостовой блок.
    horaeStrip(text, partial = false) {
      const H = window.HoraeUI;
      return H ? H.stripTags(text || "", partial) : (text || "");
    },
    // Модель прямо сейчас пишет служебный блок — под пузырём пометка вместо него.
    horaeWriting(text) {
      const H = window.HoraeUI;
      return !!(H && text && H.hasOpenTag(text));
    },
    // Модель забыла теги — сервер доизвлекает данные ответа фоновым ИИ-анализом
    // (настройка auto_analyze). Чтобы строка под ответом и открытая «Хроника»
    // не стояли пустыми до следующего хода, через несколько секунд
    // перепроверяем мету именно этого сообщения — без перечитки всего списка.
    _horaeRecheck() {
      const sid = this.sessionId;
      const last = [...this.messages].reverse().find((m) => m.role === "assistant");
      if (!last || typeof last.id !== "number" || last.horae_brief || last.horae_side) return;
      const mid = last.id;
      [6000, 20000].forEach((delay) => setTimeout(async () => {
        if (this.sessionId !== sid) return;
        const m = this.messages.find((x) => x.id === mid);
        if (!m || m.horae_brief) return;
        try {
          const view = await this.api("/messages/" + mid + "/horae");
          if (view && view.brief && this.sessionId === sid) {
            m.horae_brief = view.brief;
            this.horaeTick += 1;
          }
        } catch (e) { /* сообщение удалили или нет доступа — строка останется как есть */ }
      }, delay));
    },
    // Правка данных Horae под сообщением: сводка в строке берётся из списка
    // сообщений (horae_brief), а открытая «Хроника» пересчитывает состояние.
    onHoraeMsgChanged() {
      this.horaeTick += 1;
      this.loadMessages().catch(() => {});
    },

    // Оборачивает каждый <pre> в блок с шапкой: язык слева, «Копировать» справа.
    // Работает на готовом HTML через DOM, а не регулярками, чтобы не разбирать
    // разметку строками и не сломаться на вложенных тегах.
    _withCodeToolbar(html) {
      if (!html || html.indexOf("<pre") === -1) return html;
      const holder = document.createElement("div");
      holder.innerHTML = html;
      holder.querySelectorAll("pre").forEach((pre) => {
        const code = pre.querySelector("code");
        const cls = (code && code.className) || "";
        const m = cls.match(/language-([\w+#-]+)/);
        const wrap = document.createElement("div");
        wrap.className = "code-block";
        const bar = document.createElement("div");
        bar.className = "code-bar";
        const lang = document.createElement("span");
        lang.className = "code-lang";
        lang.textContent = m ? m[1] : "код";   // textContent: язык приходит из ответа модели
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "code-copy";
        btn.title = "Скопировать код";
        btn.textContent = "Копировать";
        bar.appendChild(lang);
        bar.appendChild(btn);
        pre.parentNode.insertBefore(wrap, pre);
        wrap.appendChild(bar);
        wrap.appendChild(pre);
      });
      return holder.innerHTML;
    },

    async copyText(text) {
      // Clipboard API работает ТОЛЬКО в защищённом контексте (https или localhost).
      // Приложение раздаётся по http, поэтому на сервере этот путь недоступен —
      // без запасного варианта кнопка молча не срабатывала бы именно на проде.
      try {
        if (navigator.clipboard && window.isSecureContext) {
          await navigator.clipboard.writeText(text);
          return true;
        }
      } catch (e) { /* пробуем запасной путь ниже */ }
      try {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.cssText = "position:fixed;top:-1000px;left:0;opacity:0";
        document.body.appendChild(ta);
        ta.select();
        ta.setSelectionRange(0, ta.value.length);   // iOS иначе не выделяет
        const ok = document.execCommand("copy");
        document.body.removeChild(ta);
        return ok;
      } catch (e) { return false; }
    },

    // Один делегированный обработчик на документ вместо слушателя в каждом
    // сообщении: разметка приходит из v-html и постоянно перерисовывается.
    async _onDocClick(ev) {
      const btn = ev.target && ev.target.closest && ev.target.closest(".code-copy");
      if (!btn) return;
      const block = btn.closest(".code-block");
      const pre = block && block.querySelector("pre");
      if (!pre) return;
      const ok = await this.copyText(pre.innerText);
      btn.textContent = ok ? "✓ Скопировано" : "✕ Не вышло";
      btn.classList.toggle("done", ok);
      clearTimeout(btn._t);
      btn._t = setTimeout(() => {
        btn.textContent = "Копировать";
        btn.classList.remove("done");
      }, 1600);
    },
    // Вырезает LaTeX-фрагменты ($$..$$, \[..\], \(..\), $..$) вне код-блоков,
    // складывает готовый HTML KaTeX в out и возвращает текст с плейсхолдерами
    // %%MATH-n%% (markdown-it отдаёт их как обычный текст, потом подставляем HTML).
    _extractMath(text, out) {
      if (!window.katex) return text;
      const token = (tex, display) => {
        try {
          out.push(katex.renderToString(tex, { displayMode: display, throwOnError: false, output: "html" }));
          return "%%MATH-" + (out.length - 1) + "%%";
        } catch (e) { return tex; }
      };
      // Код (``` и `…`) не трогаем: внутри него $ и \( — обычные символы.
      const parts = text.split(/(```[\s\S]*?(?:```|$)|`[^`\n]*`)/);
      return parts.map((seg, idx) => {
        if (idx % 2 === 1) return seg;
        return seg
          .replace(/\$\$([\s\S]+?)\$\$/g, (m, tex) => token(tex, true))
          .replace(/\\\[([\s\S]+?)\\\]/g, (m, tex) => token(tex, true))
          .replace(/\\\((.+?)\\\)/g, (m, tex) => token(tex, false))
          // Одинарные $…$: без пробела после открывающего и перед закрывающим,
          // в одну строку — чтобы не срабатывать на цены («$5 и $10»).
          .replace(/\$(\S(?:[^$\n]*\S)?)\$/g, (m, tex) => token(tex, false));
      }).join("");
    },

    // ---------- Метки времени сообщений ----------
    // Короткая метка: сегодня — «14:32», иначе «07.10 14:32» (в часовом поясе чата).
    fmtWhen(iso) {
      if (!iso) return "";
      const d = new Date(iso);
      if (isNaN(d)) return "";
      const tz = this.sessionTimezone || undefined;
      try {
        const time = d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", timeZone: tz });
        const today = new Date().toLocaleDateString("ru-RU", { timeZone: tz });
        const day = d.toLocaleDateString("ru-RU", { timeZone: tz });
        return day === today ? time : day.slice(0, 5) + " " + time;
      } catch (e) { // неизвестный пояс — показываем локальное время браузера
        return d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
      }
    },
    // Полная метка для title-подсказки.
    fmtWhenFull(iso) {
      if (!iso) return "";
      const d = new Date(iso);
      if (isNaN(d)) return "";
      try {
        return d.toLocaleString("ru-RU", { timeZone: this.sessionTimezone || undefined })
          + (this.sessionTimezone ? " (" + this.sessionTimezone + ")" : "");
      } catch (e) { return d.toLocaleString("ru-RU"); }
    },
    // POST с прогрессом загрузки (XMLHttpRequest — fetch не умеет upload.onprogress).
    // Используется для отправки сообщений с файлами: видно, сколько уже ушло на
    // сервер, а сторож стриминга не считает долгую загрузку «зависанием».
    _postWithProgress(path, body) {
      return new Promise((resolve, reject) => {
        const isForm = (typeof FormData !== "undefined") && body instanceof FormData;
        const xhr = new XMLHttpRequest();
        // Хэндл — для «Стоп» во время загрузки (stop прерывает её). Поле с «_»:
        // Vue не оборачивает его в Proxy.
        this._uploadXhr = xhr;
        const done = () => { if (this._uploadXhr === xhr) this._uploadXhr = null; };
        xhr.addEventListener("loadend", done);
        xhr.open("POST", "/api" + path);
        // Для FormData Content-Type ставит браузер (multipart с boundary).
        if (!isForm) xhr.setRequestHeader("Content-Type", "application/json");
        const h = this.authHeaders();
        for (const k in h) xhr.setRequestHeader(k, h[k]);
        xhr.upload.onprogress = (e) => {
          this._lastEvtAt = Date.now(); // загрузка идёт — это не зависший стриминг
          this.uploadProgress = e.lengthComputable
            ? { percent: Math.min(100, Math.round((e.loaded / e.total) * 100)), loaded: e.loaded, total: e.total }
            : { percent: null, loaded: e.loaded || 0, total: 0 };
        };
        // Тело догрузилось на сервер — полосу прячем (дальше отвечает нейросеть).
        xhr.upload.onload = () => { this.uploadProgress = null; };
        xhr.onload = () => {
          this.uploadProgress = null;
          if (xhr.status >= 200 && xhr.status < 300) {
            try { resolve(JSON.parse(xhr.responseText || "null")); }
            catch (e) { resolve(null); }
          } else {
            if (xhr.status === 401) this.needAccess = true;
            let detail = "HTTP " + xhr.status;
            let jobId = null;
            let code = "", missing = [];
            try {
              const j = JSON.parse(xhr.responseText);
              if (j && j.detail && typeof j.detail === "object") {
                detail = j.detail.detail || j.detail.message || detail;
                code = j.detail.code || "";
                missing = Array.isArray(j.detail.missing) ? j.detail.missing : [];
              } else if (j && j.detail) detail = j.detail;
              jobId = (j && (j.job_id || (j.detail && j.detail.job_id))) || null;
            } catch (e) {}
            // Статус и job_id — как у api(): на 409 send() подпишется на идущий ход.
            const err = new Error(detail);
            err.status = xhr.status;
            err.jobId = jobId;
            err.code = code;          // draft_file_missing — каких файлов черновика нет
            err.missing = missing;
            reject(err);
          }
        };
        xhr.onerror = () => { this.uploadProgress = null; reject(new Error("сеть: не удалось загрузить файл на сервер")); };
        xhr.onabort = () => { this.uploadProgress = null; reject(new Error("загрузка отменена")); };
        xhr.send(isForm ? body : JSON.stringify(body));
      });
    },
    // Заголовки авторизации БЕЗ Content-Type — для загрузки файлов (multipart).
    authHeaders() {
      const h = {};
      if (this.accessCode) h["X-Access-Code"] = this.accessCode;
      if (this.adminPassword) h["X-Admin-Password"] = this.adminPassword;
      if (this.userToken) h["X-User-Token"] = this.userToken;
      return h;
    },

    scrollDown() {
      this.$nextTick(() => {
        const el = this.$refs.messages;
        if (el) el.scrollTop = el.scrollHeight;
      });
    },

    // ---------- Персонажи ----------
    async loadCharacters() {
      this.characters = await this.api("/characters");
    },
    // Создать персонажа И ДОВЕСТИ НАМЕРЕНИЕ ДО КОНЦА.
    //
    // Раньше метод заканчивался на loadCharacters(): запись в базе появлялась,
    // а на экране не менялось НИЧЕГО. Для нового пользователя это был первый
    // осмысленный клик в продукте — «Новый диалог», ввёл имя, вернулся на тот
    // же самый экран. Хуже всего, что путь при этом отработал успешно, и
    // понять, что произошло, было неоткуда.
    //
    // Теперь клик доводится до места, ради которого он делался: персонаж
    // выбран, чат создан и открыт, карточка показана с фокусом в «Описании» —
    // единственном поле, без которого персонаж отвечает обобщённо.
    async createCharacter() {
      const name = await this.askPrompt("Имя нового персонажа", { placeholder: "Например: Алиса" });
      if (!name) return;
      const created = await this.api("/characters", {
        method: "POST",
        body: JSON.stringify({ name, first_message: "", system_prompt: "" }),
      });
      await this.loadCharacters();
      const ch = (created && this.characters.find((c) => c.id === created.id)) || null;
      if (!ch) return;
      await this.selectCharacter(ch);
      await this.newChat();
      this.drawerTab = "character";
      this.$nextTick(() => {
        const el = document.querySelector("[data-first-field]");
        if (el) el.focus();
      });
    },
    async importCharacter(e) {
      const file = e.target.files[0];
      if (!file) return;
      const form = new FormData();
      form.append("file", file);
      const res = await fetch("/api/characters/import", { method: "POST", body: form, headers: this.authHeaders() });
      e.target.value = "";
      if (!res.ok) { this.showToast("Не удалось импортировать персонажа (код " + res.status + ")"); return; }
      await this.loadCharacters();
      // Импорт карточки может принести и чаты (нативный формат), и лор Horae —
      // список перечитываем, а не угадываем, что именно пришло.
      this.notifyChatListChanged();
    },
    // Выбор персонажа теперь ТОЛЬКО меняет контекст: показывает карточку в
    // редакторе и ставит фильтр списка чатов. Раньше он же открывал первый чат
    // персонажа, а если чатов не было — создавал новый, то есть просмотр имел
    // разрушительный побочный эффект и плодил пустые чаты. Открытие чата
    // осталось за строкой списка, где ему и место.
    async selectCharacter(c) {
      this.selectedCharacterId = c.id;
      this.charEdit = { ...c, generation_params: c.generation_params || {}, voice: c.voice ? JSON.parse(JSON.stringify(c.voice)) : null };
      this.chatFilterChar = c.id;
      await this.loadSessions();
    },
    async saveCharacter() {
      const c = this.charEdit;
      await this.api("/characters/" + c.id, {
        method: "PATCH",
        body: JSON.stringify({
          name: c.name, description: c.description, personality: c.personality,
          scenario: c.scenario, first_message: c.first_message,
          system_prompt: c.system_prompt, mes_example: c.mes_example || "",
          post_history_instructions: c.post_history_instructions || "",
          model: c.model, avatar_path: c.avatar_path,
          ...(c.voice ? { voice: c.voice } : {}),
        }),
      });
      await this.loadCharacters();
      // Имя персонажа стоит подписью в каждой строке его чатов.
      this.notifyChatListChanged();
    },
    async deleteCharacter(c) {
      if (!(await this.askConfirm("Удалить персонажа «" + c.name + "»?", { okText: "Удалить" }))) return;
      await this.api("/characters/" + c.id, { method: "DELETE" });
      if (this.selectedCharacterId === c.id) { this.selectedCharacterId = null; this.sessionId = null; this.messages = []; }
      await this.loadCharacters();
      this.notifyChatListChanged(); // чаты удалённого персонажа уходят из сайдбара
    },
    async exportCharacter(c) {
      // Экспорт в карточку SillyTavern V2 (вместе с лорбуком из памяти Horae).
      const data = await this.api("/characters/" + c.id + "/export");
      this.downloadJson(data, (c.name || "character") + ".json");
    },
    // Нативный экспорт чата AiChat (полный: персонаж, персона, сообщения, память).
    async exportSession(s) {
      const data = await this.api("/sessions/" + s.id + "/export");
      const base = (data.session && data.session.title) || s.title || "chat";
      this.downloadJson(data, base.replace(/[^\wа-яёА-ЯЁ\-]+/gi, "_") + ".aichat.json");
    },
    downloadJson(data, filename) {
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
      this.downloadBlob(blob, filename);
    },
    downloadBlob(blob, filename) {
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      a.style.display = "none";
      document.body.appendChild(a);
      a.click();
      // Сразу отозванная ссылка теряет имя файла (Chrome сохранял «download») — отзываем позже.
      setTimeout(() => { URL.revokeObjectURL(url); a.remove(); }, 4000);
    },

    // ---------- Канвас (просмотрщик/редактор сгенерированных документов и кода) ----------
    // Сгенерировать документ/код: запрос уходит в чат, ответ становится Канвасом, а
    // в чате появляется «плашка документа» (по клику открывается Канвас).
    async canvasGenerate(prompt, attachments) {
      if (!this.sessionId) return;
      // Оптимистично показываем своё сообщение в чате.
      this.messages.push({ id: "tmp", role: "user", content: prompt, swipes: [prompt], active_swipe: 0 });
      this.canvasGenerating = true;
      if (this.sendScroll) this.scrollDown();
      try {
        const r = await this._postWithProgress("/sessions/" + this.sessionId + "/canvas_generate",
          { prompt, attachments, params: this.params });
        await this.loadMessages();
        await this.openCanvas(r.canvas_id);   // сразу открываем сгенерированное
      } catch (e) {
        this.chatError = "Не удалось сгенерировать документ: " + e.message;
        await this.loadMessages();
      } finally {
        this.canvasGenerating = false;
        // И при успехе, и при ошибке запрос пользователя уже лёг в чат репликой.
        this.notifyChatListChanged(this.sessionId);
      }
    },
    // ПРАВКА открытого канваса на месте (мутация activeDocument, без нового файла).
    async editOpenCanvas(prompt) {
      if (!this.canvas || !this.canvas.id) return;
      this.messages.push({ id: "tmp", role: "user", content: prompt, swipes: [prompt], active_swipe: 0 });
      this.canvasBusy = true;            // оверлей «ИИ дорабатывает…» поверх канваса
      if (this.sendScroll) this.scrollDown();
      try {
        const r = await this.api("/sessions/" + this.sessionId + "/canvas_edit", {
          method: "POST",
          body: JSON.stringify({ canvas_id: this.canvas.id, prompt, params: this.params }),
        });
        this.canvas.content = r.canvas.content;
        this.canvas.kind = r.canvas.kind;
        this.canvas.language = r.canvas.language;
        this.canvas.can_undo = r.canvas.can_undo;
        this.clearSel();
        // Автоматически показываем результат правки (превью веб-кода / рендер документа).
        if (this.canvasIsWeb || this.canvas.kind === "document") this.canvasView = "preview";
        await this.loadMessages();       // в чате: запрос + «✏️ Обновил …», БЕЗ новой плашки
      } catch (e) {
        this.chatError = "Не удалось изменить документ: " + e.message;
        await this.loadMessages();
      } finally {
        this.canvasBusy = false;
        this.notifyChatListChanged(this.sessionId);
      }
    },
    // Интент: «создать НОВЫЙ файл с нуля» (тогда — генерация нового канваса).
    _isNewCanvasIntent(t) {
      return /(нов(ый|ую|ое|ого)|с нуля|заново|ещё один|еще один|другой документ|другой файл|создай (новый|документ|файл|код)|напиши новую|сделай новый|next file|new (doc|document|file|article))/i.test(t || "");
    },
    // Интент: «исправь/измени/допиши …» — правка ОТКРЫТОГО канваса.
    _isEditIntent(t) {
      t = (t || "").trim().toLowerCase();
      return /^(исправь|поправь|почини|измени|поменяй|добавь|вставь|убери|удали|замени|сделай|перепиши|сократи|расшир|укороти|допиши|дополни|доработай|обнови|улучши|оформи|переведи|отформатируй|fix|edit|change|add|remove|refactor|rewrite|update|improve|translate|make)/.test(t)
        || /(в документ|в код|этот документ|этот код|в тексте|в файле|в канвас|в статье|здесь|тут|выше|этот баг|эту функци)/.test(t);
    },
    // Тулбар: обернуть выделение (или вставить шаблон) Markdown-разметкой.
    wrapSelection(before, after) {
      const el = this.$refs.canvasEditor;
      if (!el || !this.canvas) return;
      const s = el.selectionStart, e = el.selectionEnd;
      const text = this.canvas.content || "";
      const sel = text.slice(s, e) || "текст";
      this.canvas.content = text.slice(0, s) + before + sel + after + text.slice(e);
      this.$nextTick(() => {
        el.focus();
        el.selectionStart = s + before.length;
        el.selectionEnd = s + before.length + sel.length;
      });
      this.saveCanvas();
    },
    // Тулбар: скопировать код канваса в буфер обмена.
    async copyCanvas() {
      try {
        await navigator.clipboard.writeText(this.canvas ? (this.canvas.content || "") : "");
        this.copied = true;
        setTimeout(() => { this.copied = false; }, 1500);
      } catch (e) { /* буфер недоступен (нет https) — молча игнорируем */ }
    },
    // Открыть существующий Канвас по id (клик по плашке документа в чате).
    async openCanvas(canvasId, opts = {}) {
      if (!canvasId) return;
      try {
        this.canvas = await this.api("/canvas/" + canvasId);
        this.canvasInstruction = "";
        this.canvasStale = false;
        this.clearSel();
        // Автоматически показываем РЕЗУЛЬТАТ: предпросмотр для веб-кода и документов,
        // редактор — для прочего кода.
        this.canvasView = (this.canvasIsWeb || this.canvas.kind === "document") ? "preview" : "edit";
        this.canvasOpen = true;
        // Документ, открытый моделью по ходу ответа, не уводит телефон из чата:
        // там он ждёт за кнопкой 📋 в шапке.
        if (opts.focus !== false) this.mobilePane = "canvas";
        this.loadCanvasDocs();
      } catch (e) { this.showToast("Не удалось открыть канвас: " + e.message); }
    },
    async saveCanvas(force = false) {
      if (!this.canvas || !this.canvas.id) return;
      try {
        const body = { title: this.canvas.title, kind: this.canvas.kind, content: this.canvas.content };
        if (this.canvas.template) body.template = this.canvas.template;
        // base_version: сервер не даст затереть версию, которую эта вкладка не видела (правку модели).
        if (!force && this.canvas.version) body.base_version = this.canvas.version;
        if (force) body.keep_previous = true;
        const r = await this.api("/canvas/" + this.canvas.id, { method: "PATCH", body: JSON.stringify(body) });
        if (r && this.canvas && r.id === this.canvas.id) {
          this.canvas.version = r.version;
          this.canvas.can_undo = r.can_undo;
        }
      } catch (e) {
        if (e && e.status === 409) this.canvasStale = true;   // модель успела поменять документ
      }
    },
    // Баннер «модель обновила документ»: взять новую версию (свои несохранённые
    // правки — в историю нельзя, поэтому спрашиваем) или оставить свою поверх.
    async takeModelCanvas() {
      this._richDirty = false;
      await this.refreshCanvas();
    },
    async keepMyCanvas() {
      this.flushRich();
      await this.saveCanvas(true);   // поверх: прежняя версия уходит в историю (↩)
      this.canvasStale = false;
    },
    // ---------- Canvas Studio (2.40.0) ----------
    // «Плашка документа» (ответ-Канвас, плашка экспорта) — без свайпов и правки;
    // обычный ответ модели, который правил документ (address "doc"), — как все ответы.
    isCardMsg(m) {
      return !!(m && m.canvas_id) && m.address !== "doc";
    },
    // Параметры хода: открытый документ уходит модели снимком (с правками человека).
    turnParams() {
      const doc = this.canvasOpen && this.canvas && this.canvas.kind === "document" ? this.canvas.id : null;
      return { ...this.params, canvas_id: doc };
    },
    async loadCanvasDocs() {
      if (!this.sessionId) { this.canvasDocs = []; return; }
      try {
        const rows = await this.api("/canvas?session_id=" + this.sessionId);
        this.canvasDocs = rows.map((d) => ({ id: d.id, title: d.title, kind: d.kind }));
      } catch (_) { /* список — удобство, не повод для ошибки */ }
    },
    async switchCanvasDoc(v) {
      if (v === "new") {
        const title = await this.askPrompt("Название нового документа", { placeholder: "Например: Отчёт о походе" });
        if (!title || !title.trim()) { this.$forceUpdate(); return; }
        try {
          this.flushRich(); await this.saveCanvas();
          const c = await this.api("/canvas", { method: "POST", body: JSON.stringify({
            session_id: this.sessionId, title: title.trim(), kind: "document", doc_type: "html_styled", template: "minimal" }) });
          await this.openCanvas(c.id);
        } catch (e) { this.showToast("Не удалось создать документ: " + e.message); }
        return;
      }
      if (+v && (!this.canvas || +v !== this.canvas.id)) {
        this.flushRich(); await this.saveCanvas();
        await this.openCanvas(+v);
      }
    },
    _canvasEditing() {
      const a = document.activeElement;
      return !!a && (a === this.$refs.canvasEditor || a === this._richEl);
    },
    async refreshCanvas() {
      if (!this.canvas || !this.canvas.id) return;
      try {
        const c = await this.api("/canvas/" + this.canvas.id);
        this.canvas = c;
        this.canvasStale = false;
        if (this.canvasView === "rich") this.$nextTick(() => this.fillRich());
      } catch (_) {}
    },
    async _onCanvasEvent(ev) {
      if (ev.session_id !== this.sessionId) return;
      if (ev.action === "export") { await this.loadMessages(); return; }   // плашка «📥 файл» в ленте
      this.loadCanvasDocs();
      if (this.canvasOpen && this.canvas && this.canvas.id === ev.canvas_id) {
        if ((ev.version || 0) <= (this.canvas.version || 0)) return;
        if (this._canvasEditing()) { this.canvasStale = true; return; }   // не рвём правку человека
        await this.refreshCanvas();
      } else if (ev.action === "open" || !this.canvasOpen) {
        if (this.canvasOpen && this._canvasEditing()) {
          this.showToast("Модель открыла документ «" + (ev.title || "") + "» — он в списке документов");
          return;
        }
        if (this.canvasOpen && this.canvas) { this.flushRich(); await this.saveCanvas(); }
        await this.openCanvas(ev.canvas_id, { focus: false });
      }
    },
    canvasPaneStyle() {
      if (this.canvasFull || !this.canvasWidth || window.innerWidth < 768) return null;
      const w = Math.max(340, Math.min(this.canvasWidth, window.innerWidth - 360));
      return { flex: "0 0 " + w + "px" };
    },
    startCanvasResize(e) {
      const grid = e.currentTarget.parentElement;
      if (!grid) return;
      e.preventDefault();
      const rect = grid.getBoundingClientRect();
      const move = (ev) => {
        this.canvasWidth = Math.round(Math.max(340, Math.min(rect.right - ev.clientX, rect.width - 360)));
      };
      const up = () => {
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", up);
        document.body.classList.remove("canvas-resizing");
        try { localStorage.setItem("te.canvasWidth", String(this.canvasWidth)); } catch (_) {}
      };
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
      document.body.classList.add("canvas-resizing");
    },
    nudgeCanvas(delta) {
      const pane = document.querySelector(".canvas-pane");
      const cur = this.canvasWidth || (pane ? pane.getBoundingClientRect().width : 600);
      this.canvasWidth = Math.round(Math.max(340, Math.min(cur + delta, window.innerWidth - 360)));
      try { localStorage.setItem("te.canvasWidth", String(this.canvasWidth)); } catch (_) {}
    },
    // Документ → HTML предпросмотра: Markdown, затем фигуры-иллюстрации
    // (![подпись](/api/media/v/<id> "canvas-visual 16:9 стиль")) и разрывы страниц.
    renderDoc(content) {
      // Кэш: шаблон перерисовывается часто (стрим ответа), а документ — тот же.
      const key = (content || "") + "\u0000" + this._authQuery();
      if (this._docCache && this._docCache.key === key) return this._docCache.html;
      const html = this._renderDoc(content);
      this._docCache = { key, html };
      return html;
    },
    _renderDoc(content) {
      const PB = "\u2063PB\u2063";
      // [ \t]*, не \s*: \s съедал пустые строки вокруг и склеивал разрыв с абзацем.
      const src = (content || "").replace(/^[ \t]*<!--\s*pagebreak\s*-->[ \t]*$/gm, "\n" + PB + "\n");
      const box = document.createElement("div");
      box.innerHTML = DOMPurify.sanitize(md.render(src), { ADD_DATA_URI_TAGS: ["img"] });
      box.querySelectorAll("p").forEach((p) => {
        if (p.textContent.trim() !== PB) return;
        const d = document.createElement("div");
        d.className = "page-break";
        d.title = "Разрыв страницы";
        p.replaceWith(d);
      });
      box.querySelectorAll("img").forEach((img) => {
        const raw = img.getAttribute("src") || "";
        const m = raw.match(/^\/api\/media\/v\/([A-Za-z0-9]{8,32})/);
        if (m) { img.setAttribute("data-src", "/api/media/v/" + m[1]); img.setAttribute("src", this.vaultMediaUrl(m[1])); }
        img.setAttribute("loading", "lazy");
        const t = (img.getAttribute("title") || "").split(/\s+/);
        if (t[0] !== "canvas-visual") return;
        const ar = t.find((x) => /^\d+:\d+$/.test(x)) || "16:9";
        const st = t.find((x) => /^[a-z_]+$/.test(x) && x !== "canvas-visual") || "";
        const fig = document.createElement("figure");
        fig.className = "canvas-visual ar-" + ar.replace(":", "-") + (st ? " st-" + st : "");
        fig.setAttribute("data-ar", ar);
        fig.setAttribute("data-st", st);
        img.removeAttribute("title");
        const parent = img.parentElement;
        const alone = parent && parent.tagName === "P" && parent.childNodes.length === 1;
        const clone = img.cloneNode();
        fig.appendChild(clone);
        if (img.alt) { const cap = document.createElement("figcaption"); cap.textContent = img.alt; fig.appendChild(cap); }
        if (alone) parent.replaceWith(fig); else img.replaceWith(fig);
      });
      return box.innerHTML;
    },
    // Визуальный редактор → Markdown (обратный путь renderDoc).
    htmlToMd(root) {
      const inl = (node) => {
        let out = "";
        node.childNodes.forEach((n) => {
          if (n.nodeType === 3) { out += n.nodeValue.replace(/\s+/g, " "); return; }
          if (n.nodeType !== 1) return;
          const t = n.tagName;
          const inner = inl(n);
          if (t === "STRONG" || t === "B") out += inner.trim() ? "**" + inner.trim() + "**" : inner;
          else if (t === "EM" || t === "I") out += inner.trim() ? "*" + inner.trim() + "*" : inner;
          else if (t === "DEL" || t === "S" || t === "STRIKE") out += inner.trim() ? "~~" + inner.trim() + "~~" : inner;
          else if (t === "CODE") out += "`" + n.textContent + "`";
          else if (t === "A") out += "[" + inner + "](" + (n.getAttribute("href") || "") + ")";
          else if (t === "BR") out += "\n";
          else if (t === "IMG") out += "![" + (n.alt || "") + "](" + (n.getAttribute("data-src") || n.getAttribute("src") || "") + ")";
          else out += inner;
        });
        return out;
      };
      const list = (el, depth) => {
        const lines = [];
        let k = 1;
        for (const li of el.children) {
          if (li.tagName !== "LI") continue;
          const subs = [];
          const own = document.createElement("div");
          li.childNodes.forEach((c) => {
            if (c.nodeType === 1 && (c.tagName === "UL" || c.tagName === "OL")) subs.push(c);
            else own.appendChild(c.cloneNode(true));
          });
          lines.push("  ".repeat(depth) + (el.tagName === "OL" ? (k++) + "." : "-") + " " + inl(own).trim());
          subs.forEach((sub) => lines.push(list(sub, depth + 1)));
        }
        return lines.join("\n");
      };
      const cells = (tr) => [...tr.children].map((c) => inl(c).trim().replace(/\|/g, "\\|"));
      const blocks = [];
      const walk = (el) => {
        el.childNodes.forEach((n) => {
          if (n.nodeType === 3) { if (n.nodeValue.trim()) blocks.push(n.nodeValue.trim()); return; }
          if (n.nodeType !== 1) return;
          const t = n.tagName;
          if (/^H[1-6]$/.test(t)) { const h = inl(n).trim(); if (h) blocks.push("#".repeat(+t[1]) + " " + h); }
          else if (t === "P") { const p = inl(n).trim(); if (p) blocks.push(p); }
          else if (t === "UL" || t === "OL") blocks.push(list(n, 0));
          else if (t === "BLOCKQUOTE") blocks.push(this.htmlToMd(n).trim().split("\n").map((l) => "> " + l).join("\n"));
          else if (t === "PRE") {
            const code = n.querySelector("code");
            const lang = code && (code.className.match(/language-([\w+-]+)/) || [])[1];
            blocks.push("```" + (lang || "") + "\n" + n.textContent.replace(/\n$/, "") + "\n```");
          }
          else if (t === "HR") blocks.push("---");
          else if (t === "FIGURE") {
            const img = n.querySelector("img");
            if (!img) return;
            const cap = n.querySelector("figcaption");
            const srcU = img.getAttribute("data-src") || img.getAttribute("src") || "";
            const text = ((cap ? cap.textContent : img.alt) || "").trim().replace(/[\[\]]/g, "");
            const ar = n.getAttribute("data-ar");
            blocks.push(ar ? "![" + text + "](" + srcU + ' "canvas-visual ' + ar + " " + (n.getAttribute("data-st") || "infographic") + '")'
              : "![" + text + "](" + srcU + ")");
          } else if (t === "TABLE") {
            const rows = [...n.querySelectorAll("tr")];
            if (!rows.length) return;
            const head = cells(rows[0]);
            // Выравнивание колонок — из стиля ячеек заголовка (иначе «---:» терялось при правке).
            const sep = [...rows[0].children].map((c) => {
              const a = (c.style && c.style.textAlign) || c.getAttribute("align") || "";
              return a === "right" ? "---:" : a === "center" ? ":---:" : "---";
            });
            const lines = ["| " + head.join(" | ") + " |", "|" + sep.join("|") + "|"];
            rows.slice(1).forEach((r) => lines.push("| " + cells(r).join(" | ") + " |"));
            blocks.push(lines.join("\n"));
          } else if (n.classList && n.classList.contains("page-break")) blocks.push("<!-- pagebreak -->");
          else if (t === "DIV" || t === "SECTION" || t === "ARTICLE") walk(n);
          else { const x = inl(n).trim(); if (x) blocks.push(x); }
        });
      };
      walk(root);
      // Служебный знак разрыва не должен попасть в документ ни при каком раскладе.
      return blocks.join("\n\n").replace(/[ \t]*\u2063PB\u2063[ \t]*/g, "\n\n<!-- pagebreak -->\n\n")
        .replace(/\n{3,}/g, "\n\n") + "\n";
    },
    // Ссылка-функция на визуальный редактор: новый элемент (панель смонтирована
    // заново — другой документ, телефон, повторное открытие) сразу получает текст.
    // Иначе редактор открывался пустым, и первое нажатие стирало документ.
    richRef(el) {
      if (el === this._richEl) return;
      this._richEl = el || null;
      if (el) this.fillRich();
    },
    fillRich() {
      const el = this._richEl;
      if (el && this.canvas) el.innerHTML = this.renderDoc(this.canvas.content);
      this._richDirty = false;
    },
    onRichInput() {
      if (!this._richEl || !this.canvas) return;
      this._richDirty = true;
      clearTimeout(this._richTimer);
      this._richTimer = setTimeout(() => this.flushRich(), 500);
    },
    flushRich() {
      clearTimeout(this._richTimer);
      const el = this._richEl;
      if (!this._richDirty || !el || !this.canvas) return;
      this.canvas.content = this.htmlToMd(el);
      this._richDirty = false;
    },
    onRichBlur() { this.flushRich(); this.saveCanvas(); },
    onRichPaste(e) {
      // Вставка — простым текстом: чужие стили из Word/сайтов не ломают документ.
      const text = e.clipboardData && e.clipboardData.getData("text/plain");
      if (text == null) return;
      e.preventDefault();
      document.execCommand("insertText", false, text);
    },
    richCmd(cmd, arg) {
      const el = this._richEl;
      if (!el) return;
      el.focus();
      document.execCommand(cmd, false, arg);
      this.onRichInput();
    },
    setCanvasView(v) {
      if (this.canvasView === "rich" && v !== "rich") { this.flushRich(); this.saveCanvas(); }
      this.canvasView = v;
      if (v === "rich") this.$nextTick(() => {
        this.fillRich();
        try { document.execCommand("defaultParagraphSeparator", false, "p"); } catch (_) {}
      });
    },
    async copyCanvasDoc() {
      if (!this.canvas) return;
      this.flushRich();
      const mdText = this.canvas.content || "";
      try {
        if (window.ClipboardItem && this.canvas.kind === "document") {
          // Картинки — без токена входа в адресе (буфер обмена уходит в чужие программы).
          const htmlText = '<article class="doc-page">' + this.renderDoc(mdText)
            .replace(/src="[^"]*" data-src="([^"]*)"/g, 'src="$1"').replace(/data-src="([^"]*)"\s*/g, "") + "</article>";
          await navigator.clipboard.write([new ClipboardItem({
            "text/html": new Blob([htmlText], { type: "text/html" }),
            "text/plain": new Blob([mdText], { type: "text/plain" }) })]);
        } else {
          await navigator.clipboard.writeText(mdText);
        }
        this.copied = true;
        setTimeout(() => { this.copied = false; }, 1500);
      } catch (_) { this.showToast("Буфер обмена недоступен"); }
    },
    // Запоминаем выделение в редакторе — для точечной правки фрагмента.
    captureSel(e) {
      const t = e.target;
      this.canvasSel = { start: t.selectionStart || 0, end: t.selectionEnd || 0 };
    },
    clearSel() { this.canvasSel = { start: 0, end: 0 }; this.toolbarPos = null; },
    hideToolbar() { this.toolbarPos = null; },
    // Мышь/тап отпущены: если есть выделение — показываем плавающий тулбар над курсором.
    onEditorPointerUp(e) {
      this.captureSel(e);
      if (!this.canvasSelText) { this.toolbarPos = null; return; }
      const p = e.changedTouches ? e.changedTouches[0] : e;
      const x = Math.max(80, Math.min(p.clientX, window.innerWidth - 80));
      this.toolbarPos = { top: Math.max(8, p.clientY - 52), left: x };
    },
    // Клавиатурное выделение (Shift+стрелки): тулбар ставим над редактором по центру.
    onEditorKeyUp(e) {
      this.captureSel(e);
      if (!this.canvasSelText) { this.toolbarPos = null; return; }
      if (!this.toolbarPos && this.$refs.canvasEditor) {
        const r = this.$refs.canvasEditor.getBoundingClientRect();
        this.toolbarPos = { top: Math.max(8, r.top + 10), left: r.left + r.width / 2 };
      }
    },
    // «Своя команда» из плавающего тулбара: единый нижний инпут переходит в режим
    // команды Канвасу (выделение сохраняется), фокус — на него.
    focusCanvasAi() {
      this.toolbarPos = null;
      this.composerMode = "canvasCmd";
      this.mobilePane = "chat";  // на мобильном единый инпут живёт в панели чата
      this.$nextTick(() => { if (this.$refs.composer) this.$refs.composer.focus(); });
    },
    // Доработка ИИ. Если передана строка-инструкция (быстрое действие) — берём её;
    // иначе из поля ввода. Если есть выделение — правим ТОЛЬКО его, иначе весь документ.
    async reviseCanvas(instructionOverride) {
      const fromButton = typeof instructionOverride === "string";
      const instruction = (fromButton ? instructionOverride : this.canvasInstruction).trim();
      if (!this.canvas || !instruction || this.canvasBusy) return;
      this.canvasBusy = true;
      try {
        await this.saveCanvas();
        const body = { instruction };
        if (this.canvasSel.end > this.canvasSel.start) {
          body.selection_start = this.canvasSel.start;
          body.selection_end = this.canvasSel.end;
        }
        const updated = await this.api("/canvas/" + this.canvas.id + "/revise", {
          method: "POST", body: JSON.stringify(body),
        });
        this.canvas.content = updated.content;
        this.canvas.can_undo = updated.can_undo;
        if (!fromButton) this.canvasInstruction = "";
        this.clearSel();
      } catch (e) { this.showToast("ИИ не смог доработать канвас: " + e.message); }
      finally { this.canvasBusy = false; }
    },
    quickAction(instruction) { return this.reviseCanvas(instruction); },
    async translateCode() {
      const lang = await this.askPrompt("На какой язык перевести код?", { placeholder: "Например: Python, Go, Rust" });
      if (lang && lang.trim()) {
        this.reviseCanvas("Переведи этот код на " + lang.trim() + ". Сохрани логику и поведение. Верни только код.");
      }
    },
    async undoCanvas() {
      if (!this.canvas || !this.canvas.can_undo || this.canvasBusy) return;
      try {
        const updated = await this.api("/canvas/" + this.canvas.id + "/undo", { method: "POST" });
        this.canvas.content = updated.content;
        this.canvas.can_undo = updated.can_undo;
        this.clearSel();
      } catch (e) {}
    },
    async exportCanvas(fmt) {
      if (!this.canvas || this.canvasExporting) return;
      this.canvasExporting = fmt;
      this.flushRich();
      await this.saveCanvas();
      try {
        // badge=true — файл ещё и плашкой в ленте чата (2.40.0).
        const res = await fetch("/api/canvas/" + this.canvas.id + "/export/" + fmt + "?badge=true",
          { headers: this.authHeaders() });
        if (!res.ok) { this.showToast("Экспорт не удался (код " + res.status + ")"); return; }
        const blob = await res.blob();
        const name = (this.canvas.title || "document").replace(/[^\wа-яёА-ЯЁ\-. ]+/gi, "_").trim() || "document";
        this.downloadBlob(blob, name + "." + fmt);
      } catch (e) {
        this.showToast("Экспорт не удался: " + e.message);
      } finally {
        this.canvasExporting = "";
      }
    },
    closeCanvas() {
      this.flushRich();
      this.saveCanvas(); this.canvasOpen = false; this.mobilePane = "chat"; this.canvasFull = false;
      // Закрыли документ, оставшись в режиме «Работа», — и режим тут же снова
      // становился ложью: подсвечен, а раскладки 42/58 нет, потому что нет
      // .with-canvas. Из режима выходим вместе с документом.
      if (this.viewMode === "work") this.setViewMode("normal");
      // Канваса больше нет — команда для него бессмысленна.
      if (this.composerMode === "canvasCmd") this.composerMode = "text";
    },

    // ---------- Сессии (чаты) ----------
    async loadSessions() {
      this.sessions = await this.api("/sessions?character_id=" + this.selectedCharacterId);
    },
    async newChat() {
      const r = await this.api("/sessions?character_id=" + this.selectedCharacterId, { method: "POST" });
      await this.syncChatList(r.session_id);
      this.openSession(this._sessionCard(r.session_id) || { id: r.session_id });
    },
    // Найти полную карточку чата по id в уже загруженных списках.
    // openSession зовут из восьми мест, и половина передаёт голый {id}
    // (импорт, шаринг, превращение чата в группу, восстановление после F5).
    // Без этого дровер показывал бы пустые метаданные вместо настоящих.
    _sessionCard(id) {
      // allSessions тоже: новый чат попадает туда на том же refreshChatList, а
      // sessions перечитывается только при выбранном персонаже — без этой строки
      // только что созданный чат открывался бы как голый {id}.
      return this.sessions.find((x) => x.id === id)
        || this.allSessions.find((x) => x.id === id)
        || this.groups.find((x) => x.id === id)
        || this.sharedSessions.find((x) => x.id === id)
        || null;
    },

    // ---------- Доступность: удержание и возврат фокуса ----------
    // Верхний открытый слой. Порядок слоёв уже задан порядком в шаблоне
    // (дровер -> модалки -> диалог -> лайтбокс), поэтому последний найденный
    // узел и есть верхний. Так не нужен ref на каждом из десяти оверлеев.
    _topOverlay() {
      const nodes = document.querySelectorAll(".drawer, .modal, .lightbox");
      return nodes.length ? nodes[nodes.length - 1] : null;
    },
    // Фокусируемое внутри оверлея. Поля выбора файла скрыты визуально, но
    // остаются в табуляции намеренно (см. .file-input), поэтому их пропускать нельзя.
    _focusables(el) {
      const sel = "a[href], button:not([disabled]), input:not([disabled]), "
        + "select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex='-1'])";
      return Array.from(el.querySelectorAll(sel))
        .filter((n) => n.getClientRects().length > 0 || n.classList.contains("file-input"));
    },

    // Одноразовая подсказка про режим фильтрации. Показывается ровно один раз:
    // навязчивое напоминание о настройке, которую человек уже видел, раздражает
    // сильнее, чем отсутствие подсказки.
    _safetyHint() {
      try {
        if (localStorage.getItem("safetyHintSeen")) return;
        localStorage.setItem("safetyHintSeen", "1");
      } catch (e) { return; }
      if (this.params.disable_safety) return;   // человек уже снял фильтры сам
      this.showToast(
        "Включён стандартный режим фильтрации. Zero-Censorship переключается в настройках, вкладка «Генерация»",
        () => { this.drawerTab = "generation"; }
      );
    },

    // ---------- Приборы и инспектор хода ----------
    // Каждый запрос помечен номером, как у loadMemStatus: отчёт перечитывают
    // конец хода, вкладка «Память», сохранение окна и конец задания памяти, и
    // запросы обгоняют друг друга. Поздний ответ старого запроса (или прежнего
    // чата) вернул бы монитору устаревшие числа — пишем только последний.
    async loadLiveUsage() {
      try { this.liveUsage = await this.api("/usage/live"); } catch (e) {}
    },
    async loadCtxStats() {
      const sid = this.sessionId;
      const seq = (this._ctxSeq = (this._ctxSeq || 0) + 1);
      if (!sid) { this.ctxStats = null; this.ctxBusy = false; return; }
      this.ctxBusy = true;
      let stats = null;
      try {
        stats = await this.api("/sessions/" + sid + "/context");
      } catch (e) {
        stats = null;   // у группы без участников контекст не собирается
      }
      if (seq !== this._ctxSeq) return;
      this.ctxStats = this.sessionId === sid ? stats : null;
      this.ctxBusy = false;
    },
    openInspector() {
      this.inspectorOpen = true;
      this.loadCtxStats();
    },
    closeInspector() { this.inspectorOpen = false; },
    // Как на этом ходу искались факты. facts_mode присылает новый сервер;
    // старый знает только facts_enabled, и тогда честно говорим «включены»,
    // не выдумывая способ поиска.
    memFactsLabel(mem) {
      // Сбой памяти сервер отдаёт как facts_mode "off" — без этой проверки
      // человек с включёнными фактами читал бы «выключены» и шёл искать
      // галочку в настройках, а не причину в логе.
      if (mem && mem.error) return "ошибка";
      if (!mem || mem.facts_enabled === false || mem.facts_mode === "off") return "выключены";
      if (mem.facts_mode === "vector") return "по смыслу (эмбеддинги)";
      if (mem.facts_mode === "lexical") return "по совпадению слов";
      return "включены";
    },
    // Сводка памяти хода для инспектора — несколько строк вместо таблицы.
    // Главное в ней — сколько реплик идёт дословно и почему. Окно — это
    // МИНИМУМ дословных реплик: старше него уходит только уже сжатое (снимком
    // или свёртками Хроники). Не догнало сжатие — остальное идёт дословно до
    // потолка бюджета, и тогда здесь строка-предупреждение с тем, что нажать,
    // а не молчаливые «1 040к из 1 049к».
    insMemoryRows(stats) {
      const mem = stats && stats.memory;
      const h = (stats && stats.history) || {};
      if (!mem) return [];
      if (mem.error) return [{ text: "Память не собралась на этом ходу — история идёт целиком", warn: true }];
      const n = (x) => this.fmtNum(x || 0);
      const all = (mem.dropped || 0) + (h.total || 0);
      const rows = [{
        text: "Дословно " + n(h.included) + " из " + n(all) + " " + this.plural(all, "реплики", "реплик", "реплик")
          + (mem.window ? " · окно " + mem.window : " · окно выключено"),
      }];
      const who = { snapshot: "мастер-снимок", horae: "свёртки Хроники", off: "никто — сжатие выключено" }[mem.engine];
      if (mem.covered_upto) {
        const parts = mem.snapshot_upto && mem.covered_upto > mem.snapshot_upto
          ? " (снимок до #" + mem.snapshot_upto + ", дальше свёртки)" : "";
        rows.push({ text: "Сжато до #" + mem.covered_upto + parts + (who ? " · обновляет " + who : "") });
      } else if (who) {
        rows.push({ text: "Сжатого ещё нет · обновляет " + who });
      }
      // Сверх окна идёт дословно то, что сжатие ещё не учло. Несколько реплик —
      // норма (окно шагает по 4, снимок обновляется раз в N сообщений);
      // десятки — сжатие отстало, и ход оплачивается дословной перепиской.
      const backlog = mem.window ? (h.total || 0) - mem.window : 0;
      if (backlog > 20) {
        const fix = mem.engine === "horae" ? "«Хронология» → «Свернуть сейчас»"
          : mem.engine === "snapshot" ? "«Сжатие истории» → «Догнать»"
          : "включите сжатие в «Сжатие истории»";
        rows.push({ text: "Не сжато " + n(backlog) + " " + this.plural(backlog, "реплика", "реплики", "реплик")
          + " сверх окна — идут дословно. " + fix + ".", warn: true });
      }
      if (h.trimmed) {
        rows.push({ text: "Обрезано бюджетом: " + n(h.trimmed) + " " + this.plural(h.trimmed, "реплика", "реплики", "реплик")
          + " (−" + n(h.tokens_trimmed) + " ток.)", warn: true });
      }
      // Файлы хода (2.8.0): ссылкой на хранилище, целиком или ждут загрузки.
      const f = stats.files;
      const old = stats.files_windowed || 0;
      if ((f && f.total) || old) {
        const bits = [];
        if (f.refs) bits.push(n(f.refs) + " ссылкой");
        if (f.inline) bits.push(n(f.inline) + " целиком (" + f.inline_mb + " МБ)");
        if (f.pending) bits.push(n(f.pending) + " ждут загрузки");
        if (f && f.notes) bits.push(n(f.notes) + " пометкой");
        // Старше окна файлов (⚙ → Генерация → «Файлы из последних сообщений»).
        if (old) {
          const w = stats.files_window;
          bits.push(n(old) + " старше окна (" + (w > 0 ? w + " " + this.plural(w, "сообщение", "сообщения", "сообщений")
            : "только текущее") + ")");
        }
        const st = f ? f.storage : "";
        const why = st === "off" ? " · хранилище у прокси не работает (⚙ → Генерация)"
          : st === "unchecked" ? " · хранилище ещё не проверено"
          : st === "disabled" ? " · ссылки выключены на сервере" : "";
        rows.push({ text: "Файлы: " + bits.join(" · ") + why, warn: !!(f && f.notes) && st !== "ok" });
      }
      const found = (stats.recalled || []).length;
      const factsOff = mem.facts_enabled === false || mem.facts_mode === "off";
      const extra = ["Факты: " + (factsOff ? "выключены"
        : found ? found + " (" + this.memFactsLabel(mem) + ")" : "не нашлось")];
      if (stats.horae_recall && stats.horae_recall.length) extra.push("воспоминаний Хроники: " + stats.horae_recall.length);
      rows.push({ text: extra.join(" · "), muted: true });
      return rows;
    },
    // «⋯» под сообщением. На телефоне лента действий уже экрана, а её полоса
    // прокрутки спрятана, и раскрытые вторичные кнопки уходили за правый край
    // без единого намёка, что туда можно пролистать. После переключения
    // держим сам переключатель в поле зрения и заново решаем, нужен ли намёк.
    // Кнопку и ленту берём ДО $nextTick: currentTarget события к тому моменту
    // уже обнулён.
    toggleMsgMenu(m, ev) {
      const btn = ev && ev.currentTarget;
      const strip = btn && btn.closest ? btn.closest(".msg-actions") : null;
      this.msgMenu = this.msgMenu === m.id ? null : m.id;
      this.$nextTick(() => {
        if (!strip || !document.contains(strip)) return;
        if (document.contains(btn)) btn.scrollIntoView({ block: "nearest", inline: "nearest" });
        this.msgStripEdge(strip);
      });
    },
    // Намёк «лента длиннее видимого»: атрибут data-more включает затухание
    // правого края (см. .msg-actions[data-more] в CSS). Одним CSS переполнение
    // не распознать, а затухание на коротком ряду гасило бы последнюю кнопку
    // зря. Долистали до конца — намёк снимаем: показывать там больше нечего.
    msgStripEdge(strip) {
      if (!strip) return;
      const more = strip.scrollWidth - strip.clientWidth - strip.scrollLeft > 2;
      if (more) strip.setAttribute("data-more", "");
      else strip.removeAttribute("data-more");
    },
    // Русское множественное число: 1 факт, 2 факта, 5 фактов, 11 фактов, 21 факт.
    plural(n, one, few, many) {
      const m10 = n % 10, m100 = n % 100;
      if (m10 === 1 && m100 !== 11) return one;
      if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) return few;
      return many;
    },
    // Число с разделителем тысяч, как в строке прогресса сервера («4 200»).
    // Нет числа — прочерк, а не «NaN» или ложный «0»: поле мог не прислать
    // старый сервер.
    fmtNum(n) {
      const v = Number(n);
      return n == null || n === "" || !Number.isFinite(v) ? "—" : v.toLocaleString("ru-RU");
    },
    // «14:05» из ISO-времени сервера (UTC с «Z») — в поясе браузера, а не чата:
    // fmtWhen берёт пояс, сохранённый за чатом (у общего чата — пояс владельца),
    // а «идёт с …» сверяют с часами того, кто смотрит на экран. Нет даты или
    // она битая — "", а не «Invalid Date».
    fmtClock(iso) {
      if (!iso) return "";
      const d = new Date(iso);
      return isNaN(d) ? "" : d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
    },
    // Сколько строк в тексте — подпись свёрнутого снимка в списке записей
    // («Показать снимок (42 строки)»). Хвостовые пустые строки не считаем:
    // их не видно. Пусто — 0.
    textLines(s) {
      const t = String(s == null ? "" : s).replace(/\s+$/, "");
      return t ? t.split(/\r?\n/).length : 0;
    },
    // Доля части в процентах — ширина сегмента полосы и строки монитора токенов.
    // Пустой знаменатель (пустой чат, старый сервер) даёт 0, а не «NaN%» в подписи.
    sharePct(part, whole) {
      const w = Number(whole);
      return w > 0 ? ((Number(part) || 0) / w) * 100 : 0;
    },

    // Телеметрия хода. Тикер живёт в обычном поле с префиксом _: реактивный
    // дескриптор таймера Vue обернул бы в Proxy (см. заметку про _bgJobs).
    _startTelemetry() {
      this.genStartAt = performance.now();
      this.genFirstAt = 0;
      this.genElapsed = 0;
      this.genTps = 0;
      clearInterval(this._genTimer);
      this._genTimer = setInterval(() => {
        this.genElapsed = (performance.now() - this.genStartAt) / 1000;
        const chars = (this.currentReply || "").length
          + this.liveBubbles.reduce((n, b) => n + (b.content || "").length, 0);
        if (chars > 0 && !this.genFirstAt) this.genFirstAt = performance.now();
        if (this.genFirstAt) {
          const sec = (performance.now() - this.genFirstAt) / 1000;
          // Делим на 4: грубый перевод символов в токены. Точнее браузер не может,
          // токенизатор провайдера ему недоступен, поэтому подпись говорит «≈».
          if (sec > 0.4) this.genTps = Math.round(chars / 4 / sec);
        }
      }, 250);
    },
    _stopTelemetry() {
      clearInterval(this._genTimer);
      this._genTimer = null;
      // Контекст после хода вырос — пересчитываем полосу заполнения.
      this.loadCtxStats();
    },
    // Задержка до первого токена: главный признак «модель думает или зависла».
    // Обычный метод, а не геттер: Vue перебирает methods и ждёт там функции,
    // геттер вычислился бы один раз при инициализации.
    ttft() { return this.genFirstAt ? (this.genFirstAt - this.genStartAt) / 1000 : 0; },

    // ---------- Раскладка оболочки ----------
    // Смена раскладки обязана быть мгновенной и без перезагрузки: человек
    // выбирает мебель, глядя на свою настоящую переписку, а не на пустой экран.
    // Поэтому всё держится на классе корня и CSS, а не на пересборке дерева.
    setShellLayout(id) {
      if (!this.shellLayouts.some((s) => s.id === id)) return;
      this.shellLayout = id;
      localStorage.setItem("shellLayout", id);
      // Раскладка «по имени» не держит постоянного списка. Если сайдбар остался
      // открытым от прежней раскладки, он повис бы поверх ленты без причины.
      if (id === "name") this.sidebarOpen = false;
      // Смена раскладки переставляет весь экран, а без объявления слепой
      // пользователь узнаёт об этом только наткнувшись на переехавший контрол.
      const s = this.shellLayouts.find((x) => x.id === id);
      if (s) this.liveStatus = "Раскладка: " + s.label;
    },

    // ---------- Режим ленты ----------
    async setViewMode(m) {
      // Прежнее условие открывало канвас только при уже загруженном документе
      // (m === "work" && !this.canvasOpen && this.canvas), а до первой генерации
      // документа не существует ни у кого. Поэтому пункт «Работа с документом»
      // отрисовывался включённым и не делал РОВНО НИЧЕГО: раскладка 42/58 висит
      // на классе .with-canvas, а его без канваса неоткуда взять.
      if (m === "work") {
        // Режим обязан либо открыть документ, либо сказать, почему не может.
        // Переключиться молча и оставить экран прежним — это и есть ложь.
        if (!this.sessionId) {
          this.showToast("Документ живёт внутри чата: сначала откройте или создайте диалог");
          return;
        }
        this.viewMode = m;
        localStorage.setItem("viewMode", m);
        // Зовём БЕЗУСЛОВНО. С проверкой `if (!this.canvasOpen)` защита от чужого
        // документа была мёртвой: она живёт внутри ensureWorkCanvas, а в
        // единственном сценарии, ради которого написана, до неё не доходило
        // управление. Воспроизводилось так: открыть документ в чате A, перейти
        // в чат B (openSession поля canvas и canvasOpen не обнуляет), нажать 📄 —
        // и канвас чата A показывался как документ чата B. Метод сам
        // короткозамыкает, когда документ уже открыт и принадлежит этому чату.
        await this.ensureWorkCanvas();
        return;
      }
      this.viewMode = m;
      localStorage.setItem("viewMode", m);
    },
    // Документ для режима «Работа». Сначала ищем уже существующий в этом чате:
    // иначе каждый вход в режим плодил бы в базе пустой канвас. Если чат ещё
    // ничего не сгенерировал, заводим пустой черновик — пустой редактор честнее
    // экрана, неотличимого от обычного режима.
    async ensureWorkCanvas() {
      // Канвас ДРУГОГО чата переиспользовать нельзя: openSession поле canvas не
      // обнуляет, и документ соседнего диалога открылся бы здесь как свой.
      if (this.canvas && this.canvas.session_id === this.sessionId) {
        this.canvasOpen = true; this.mobilePane = "canvas"; return;
      }
      try {
        const rows = await this.api("/canvas?session_id=" + this.sessionId);
        if (rows && rows.length) return this.openCanvas(rows[0].id);
        this.canvas = await this.api("/canvas", {
          method: "POST",
          body: JSON.stringify({ session_id: this.sessionId, title: "Черновик", kind: "document", content: "" }),
        });
        this.canvasInstruction = "";
        this.clearSel();
        // Пустой документ показываем редактором, а не предпросмотром: рендер
        // пустой строки — это пустой экран, из которого не видно, куда печатать.
        this.canvasView = "edit";
        this.canvasOpen = true;
        this.mobilePane = "canvas";
      } catch (e) {
        // Не вышло — откатываем режим: нажатая кнопка без документа это та же ложь.
        this.viewMode = "normal";
        localStorage.setItem("viewMode", "normal");
        this.showToast("Не удалось открыть документ: " + (e && e.message ? e.message : e));
      }
    },

    // ---------- Нечёткий поиск ----------
    // Совпадение по подпоследовательности символов: «нвчт» находит «Новый чат».
    // Возвращает РАНГ (меньше — лучше) или -1, если совпадения нет. Ранг растёт
    // от позиции первого совпадения и от разрывов между буквами, поэтому точное
    // начало слова всегда обходит совпадение в середине.
    _fuzzy(hay, needle) {
      if (!needle) return 0;
      const h = (hay || "").toLowerCase();
      const n = needle.toLowerCase();
      let from = 0, first = -1, last = -1, gaps = 0;
      for (const ch of n) {
        const idx = h.indexOf(ch, from);
        if (idx < 0) return -1;
        if (first < 0) first = idx;
        if (last >= 0) gaps += idx - last - 1;
        last = idx;
        from = idx + 1;
      }
      return first * 2 + gaps;
    },

    // ---------- Командная палитра ----------
    openPalette(prefill) {
      this.paletteQuery = prefill || "";
      this.paletteIndex = 0;
      this.searchResults = [];
      this.paletteOpen = true;
      this.$nextTick(() => { if (this.$refs.paletteInput) this.$refs.paletteInput.focus(); });
    },
    closePalette() {
      this.paletteOpen = false;
      this.paletteQuery = "";
      this.searchResults = [];
    },
    paletteMove(step) {
      const n = this.paletteItems.length;
      if (!n) return;
      this.paletteIndex = (this.paletteIndex + step + n) % n;
    },
    async paletteRun(item) {
      const it = item || this.paletteItems[this.paletteIndex];
      if (!it) return;
      this.closePalette();
      // Через openChatRow, как в сайдбаре и «Недавних»: строка может быть чужим
      // расшаренным чатом, а openRecent открыл бы его как свой — с активными
      // настройками чата и автоподстановкой пояса прямо в сессию владельца.
      if (it.kind === "chat") return this.openChatRow(it.row);
      if (it.kind === "char") {
        const c = this.characters.find((x) => x.id === it.id);
        if (c) { this.selectCharacter(c); this.sidebarOpen = true; }
        return;
      }
      if (it.kind === "msg") return this.jumpToMessage(it.sid, it.id);
      // Команды.
      // Диспетчеризация режимов: id вида view-<режим>, само значение — хвост
      // после дефиса, чтобы список команд и список viewModes не разъезжались.
      if (it.id === "view-normal" || it.id === "view-scene" || it.id === "view-work") {
        return this.setViewMode(it.id.slice(5));
      }
      if (it.id.indexOf("shell-") === 0) return this.setShellLayout(it.id.slice(6));
      if (it.id === "new") return this.startNewChat();
      if (it.id === "model" || it.id === "settings") { this.drawerTab = "generation"; return; }
      if (it.id === "export") {
        const s = this._sessionCard(this.sessionId);
        if (s) this.exportSession(s);
        return;
      }
      if (it.id === "branch") {
        const last = this.messages[this.messages.length - 1];
        if (last) return this.forkFrom(last);
        this.showToast("Ветвить нечего: в чате нет сообщений");
        return;
      }
      if (it.id === "clear") {
        this.input = "";
        this.composerMode = "text";
        this.resetComposerHeight();
      }
    },

    // ---------- Поиск по репликам ----------
    // Дебаунс держим в обычном поле с префиксом _, а не в data: Vue обернул бы
    // дескриптор таймера в Proxy (см. заметку про _bgJobs).
    scheduleSearch() {
      clearTimeout(this._searchTimer);
      const q = this.paletteQuery.trim();
      if (q.startsWith("/") || q.length < 2) { this.searchResults = []; return; }
      this._searchTimer = setTimeout(() => this.runSearch(q), 220);
    },
    async runSearch(q) {
      this.searchBusy = true;
      try {
        const r = await this.api("/search?q=" + encodeURIComponent(q));
        // Пока ждали ответ, запрос мог смениться — старую выдачу не показываем.
        if (this.paletteQuery.trim() === q) this.searchResults = r.results || [];
      } catch (e) {
        this.searchResults = [];
      } finally {
        this.searchBusy = false;
      }
    },
    // Открыть чат и доехать до конкретной реплики. История грузится окнами,
    // поэтому нужное сообщение может быть ещё не загружено: догружаем порциями,
    // как это делает scrollToChatStart, с тем же предохранителем.
    // ---------- Ссылка на сообщение и «Люди» (2.29.0) ----------
    messageLink(m) {
      return location.origin + location.pathname + "#msg=" + this.sessionId + "-" + m.id;
    },
    async copyMessageLink(m) {
      const url = this.messageLink(m);
      try {
        await navigator.clipboard.writeText(url);
        this.showToast("🔗 Ссылка на сообщение скопирована");
      } catch (e) {
        // Без доступа к буферу (http, старый браузер) — показываем, чтобы скопировать руками.
        window.prompt("Ссылка на сообщение:", url);
      }
    },
    _parseMsgLink(hash) {
      const mm = /^#msg=(\d+)-(\d+)$/.exec(hash || location.hash || "");
      return mm ? { sid: Number(mm[1]), mid: Number(mm[2]) } : null;
    },
    // Открыть чат по ссылке и доехать до сообщения: свой, групповой или общий
    // (открытый мне другом). Нет доступа — сервер скажет, покажем тост.
    async openMessageLink(sid, mid) {
      if (!sid || !mid) return;
      if (location.hash.startsWith("#msg=")) history.replaceState(null, "", location.pathname + location.search);
      // Чат должен быть в моих списках: свой, группа или открытый мне. Не нашли —
      // перечитываем списки (чат могли открыть мне только что); всё равно нет —
      // доступа нет, и чат не открываем: иначе экран остался бы на пустом чужом
      // чате, а «последний чат» и пояс записались бы ему.
      const known = () => this.sessions.some((x) => x.id === sid) || this.allSessions.some((x) => x.id === sid)
        || this.groups.some((x) => x.id === sid) || this.sharedSessions.some((x) => x.id === sid);
      if (!known()) {
        await Promise.all([this.loadAllSessions(), this.loadSharedSessions(), this.loadGroups().catch(() => {})]);
      }
      if (!known() && !this.isAdmin) { this.showToast("Нет доступа к этому чату"); return; }
      this.peopleOpen = false;
      try {
        if (sid !== this.sessionId) await this._openById(sid);
        if (this.sessionId !== sid) return;
        await this.jumpToMessage(sid, mid);
        if (!this.messages.some((m) => m.id === mid)) this.showToast("Сообщение не найдено — возможно, его удалили");
      } catch (e) {
        this.showToast("Не удалось открыть сообщение: " + (e.message || e));
      }
    },
    async loadDmThreads() {
      if (!this.currentUserObj) return;
      try {
        const r = await this.api("/dm");
        this.dmThreads = r.threads || [];
        this.dmUnread = r.unread || 0;
      } catch (e) { /* нет аккаунтов или связи — раздел просто пуст */ }
    },
    async openPeople(user) {
      this.peopleOpen = true;
      await this.loadDmThreads();
      if (user) await this.openDm(user);
    },
    closePeople() { this.peopleOpen = false; this.dmWith = null; },
    async openDm(user) {
      this.dmWith = user;
      this.dmMessages = [];
      this.dmInput = "";
      await this.loadDm(false);
      this.loadDmThreads();
    },
    async loadDm(older) {
      const u = this.dmWith;
      if (!u || (older && this.dmLoading)) return;
      this.dmLoading = true;
      const first = this.dmMessages[0];
      const q = older && first ? "?before=" + first.id : "";
      try {
        const r = await this.api("/dm/" + u.id + q);
        if (!this.dmWith || this.dmWith.id !== u.id) return;
        const have = new Set(this.dmMessages.map((x) => x.id));
        this.dmMessages = older ? [...(r.messages || []).filter((x) => !have.has(x.id)), ...this.dmMessages]
          : (r.messages || []);
        this.dmMore = !!r.more;
        if (!older) this.$nextTick(() => { const b = this.$refs.dmBox; if (b) b.scrollTop = b.scrollHeight; });
      } catch (e) {
        this.showToast("Переписка: " + (e.message || e));
      } finally {
        this.dmLoading = false;
      }
    },
    async sendDm() {
      const text = this.dmInput.trim();
      if (!text || !this.dmWith || this.dmSending) return;
      this.dmSending = true;
      try {
        const d = await this.api("/dm/" + this.dmWith.id, { method: "POST", body: JSON.stringify({ content: text }) });
        this.dmInput = "";
        if (!this.dmMessages.some((x) => x.id === d.id)) this.dmMessages.push(d);
        this.$nextTick(() => { const b = this.$refs.dmBox; if (b) b.scrollTop = b.scrollHeight; });
      } catch (e) {
        this.showToast("Не отправилось: " + (e.message || e));
      } finally {
        this.dmSending = false;
      }
    },
    startForward(m) {
      this.forwardMsg = m;
      this.forwardTo = this.friends.length === 1 ? this.friends[0].id : null;
      this.forwardNote = "";
    },
    async submitForward() {
      const m = this.forwardMsg;
      if (!m || !this.forwardTo || this.dmSending) return;
      this.dmSending = true;
      try {
        await this.api("/dm/" + this.forwardTo, { method: "POST",
          body: JSON.stringify({ content: this.forwardNote.trim(), forward_message_id: m.id }) });
        const f = this.friends.find((x) => x.id === this.forwardTo);
        this.forwardMsg = null;
        this.showToast("↪ Переслано" + (f ? ": " + f.username : ""),
          () => this.openPeople(f ? { id: f.id, name: f.username } : null));
      } catch (e) {
        this.showToast("Не удалось переслать: " + (e.message || e));
      } finally {
        this.dmSending = false;
      }
    },
    _onDmEvent(ev) {
      const d = ev.message;
      if (!d) return;
      const other = d.sender_id === this.myUserId ? d.recipient_id : d.sender_id;
      const open = this.peopleOpen && this.dmWith && this.dmWith.id === other;
      if (open) {
        if (!this.dmMessages.some((x) => x.id === d.id)) this.dmMessages.push(d);
        this.$nextTick(() => { const b = this.$refs.dmBox; if (b) b.scrollTop = b.scrollHeight; });
        if (d.sender_id !== this.myUserId) this.api("/dm/" + other + "/read", { method: "POST" }).catch(() => {});
      } else if (d.sender_id !== this.myUserId) {
        const text = d.content || (d.forward ? "↪ " + (d.forward.content || "").slice(0, 60) : "");
        this.showToast("💬 " + (ev.sender_name || "Сообщение") + ": " + text.slice(0, 80),
          () => this.openPeople({ id: d.sender_id, name: ev.sender_name || "" }));
        if (this.soundOn) this.playChime();
      }
      this.loadDmThreads();
    },
    async jumpToMessage(sessionId, messageId) {
      if (sessionId !== this.sessionId) {
        await this.openSession(this._sessionCard(sessionId) || { id: sessionId });
      }
      this.jumpBusy = true;
      try {
        let guard = 40;
        while (guard-- > 0) {
          if (this.messages.some((m) => m.id === messageId)) break;
          if (this.noMoreMessages) break;
          const before = this.messages.length;
          await this.loadOlder();
          if (this.messages.length === before) break;  // ничего не пришло
        }
        await this.$nextTick();
        this.scrollMessageStart(messageId);
      } finally {
        this.jumpBusy = false;
      }
    },

    // ---------- Ветвление ----------
    async forkFrom(m) {
      if (!this.sessionId || !m) return;
      const ok = await this.askConfirm(
        "Создать ветку от этой реплики? В новый чат скопируется вся история до неё включительно, исходный чат не изменится.",
        { title: "Ветка чата", okText: "Создать ветку", danger: false }
      );
      if (!ok) return;
      try {
        const r = await this.api("/sessions/" + this.sessionId + "/fork", {
          method: "POST",
          body: JSON.stringify({ message_id: m.id }),
        });
        await this.syncChatList(r.session_id);
        await this.openSession(this._sessionCard(r.session_id) || { id: r.session_id });
        this.showToast("Ветка создана: " + r.messages + " реплик");
      } catch (e) {
        this.showToast("Не удалось создать ветку: " + (e && e.message ? e.message : e));
      }
    },

    // ---------- Первый экран ----------
    // Все чаты пользователя одним списком. Это основной источник сайдбара;
    // loadSessions (чаты одного персонажа) остаётся для мест, где нужен
    // именно контекст персонажа.
    //
    // Ошибка НЕ обнуляет список. Раньше здесь стояло allSessions = [], и теперь,
    // когда список перечитывается фоном после каждой реплики, один моргнувший
    // запрос стирал бы весь сайдбар до следующего успешного. Старые строки
    // честнее пустоты: они устарели на один ход, а не исчезли.
    async loadAllSessions() {
      try { this.allSessions = await this.api("/sessions"); } catch (e) { /* оставляем прежние */ }
    },
    // Чаты, которыми со мной поделились. Раньше их перечитывал только таймер
    // друзей раз в 20 секунд, и общий чат после приглашения появлялся с
    // задержкой, а в режиме без аккаунтов запрос и вовсе незачем слать.
    async loadSharedSessions() {
      if (!this.authStatus.accounts_enabled || !this.userToken) return;
      try { this.sharedSessions = await this.api("/sessions/shared"); } catch (e) { /* оставляем прежние */ }
    },
    // Перечитать всё, из чего собран сайдбар. Сайдбар строится из allSessions,
    // groups и sharedSessions, а мутации раньше обновляли только sessions (чаты
    // выбранного персонажа) — новый, переименованный или закреплённый чат
    // появлялся в списке лишь после F5. Параллельные вызовы склеиваются: пока
    // идёт чтение, новый вызов только ставит флаг «ещё раз» и получает тот же
    // промис, поэтому пачка мутаций даёт не больше двух проходов, а не десяток.
    refreshChatList() {
      if (this._chatListLoading) { this._chatListAgain = true; return this._chatListLoading; }
      // Фокус внутри сайдбара. Строки с устойчивым ключом (вид + id) Vue
      // переиспользует, но фокус это не спасает: закреп переставляет строку, и
      // keyed-diff двигает её узел через insertBefore — перенос подключённого
      // узла снимает с него фокус, хотя сам узел остаётся в документе. А если
      // строку убрали (чат удалён в другой вкладке), фокус и вовсе падает на
      // <body>. В обоих случаях клавиатурный путь начинался бы с начала
      // страницы — возвращаем фокус туда, где он был, или хотя бы в список.
      const focused = document.activeElement;
      const inSidebar = !!(focused && focused.closest && focused.closest(".sidebar"));
      const run = async () => {
        try {
          do {
            this._chatListAgain = false;
            // Каждый источник ловит свою ошибку сам: иначе сбой одного запроса
            // ронял бы весь Promise.all необработанным отказом из слушателя
            // события, а два других, уже успевших прийти, всё равно применились бы.
            await Promise.all([
              this.selectedCharacterId ? this.loadSessions().catch(() => {}) : null,
              this.loadAllSessions(),
              this.loadGroups().catch(() => {}),
              this.loadSharedSessions(),
            ]);
          } while (this._chatListAgain);
        } finally { this._chatListLoading = null; }
        if (inSidebar) {
          this.$nextTick(() => {
            // Фокус никуда не делся (строка осталась на месте) — не трогаем.
            if (document.activeElement === focused) return;
            // Фокус ушёл сам (человек за это время кликнул или протабал дальше) —
            // не отбираем. Возвращаем, только если он упал на <body>.
            const act = document.activeElement;
            if (act && act !== document.body) return;
            if (document.contains(focused)) { focused.focus({ preventScroll: true }); return; }
            // Строка чата (row2), а не первая строка сайдбара: та — персонаж.
            const next = document.querySelector(".sidebar .list-item.row2 .row-main")
              || document.querySelector(".sidebar .list-item .row-main");
            if (next) next.focus();
          });
        }
      };
      this._chatListLoading = run();
      return this._chatListLoading;
    },
    // Сообщить всем, что список чатов устарел. Слушатель в mounted перечитывает
    // его с небольшой задержкой, поэтому серия мутаций даёт один запрос.
    // sid — чат, в котором что-то поменялось (если известен): соседняя вкладка,
    // где открыт тот же чат, перечитает и его ленту, а не только список.
    notifyChatListChanged(sid) {
      window.dispatchEvent(new CustomEvent(CHATLIST_EVENT, { detail: { sid: sid || null } }));
      this._broadcastChatList(sid);
    },
    // Для мутаций, которым обновлённые строки нужны СРАЗУ (открыть только что
    // созданный чат, найти его карточку): перечитываем без дебаунса и сообщаем
    // соседним вкладкам. Местное событие здесь не шлём — оно дало бы второй,
    // лишний запрос следом за этим.
    syncChatList(sid) {
      this._broadcastChatList(sid);
      return this.refreshChatList();
    },
    _broadcastChatList(sid) {
      if (!this._chatChannel) return;
      try { this._chatChannel.postMessage({ type: "chatlist", from: TAB_ID, sid: sid || null }); } catch (e) {}
    },
    // Сигнал пришёл из соседней вкладки. Наружу его НЕ пересылаем: иначе две
    // вкладки гоняли бы одно сообщение друг другу бесконечно.
    _onChatChannel(ev) {
      const d = ev && ev.data;
      if (!d || d.type !== "chatlist" || d.from === TAB_ID) return;
      window.dispatchEvent(new CustomEvent(CHATLIST_EVENT, { detail: { sid: d.sid || null, remote: true } }));
    },
    // Единый приёмник CHATLIST_EVENT. Дебаунс склеивает пачку событий (закреп +
    // новая реплика, или «job» и «done» короткого ответа) в один запрос.
    _onChatListEvent(e) {
      // До входа не трогаем API: 401 от фонового запроса взводит needAccess, и
      // человек, вошедший по логину, упирался бы следом в экран кода доступа.
      // Сигнал из соседней вкладки или возвращение к окну приходят и на воротах.
      if (!this._appReady) return;
      const d = (e && e.detail) || {};
      clearTimeout(this._chatListTimer);
      this._chatListTimer = setTimeout(async () => {
        await this.refreshChatList();
        this._checkOpenChatAlive();
      }, 120);
      // Реплика пришла в чат, который открыт и здесь: иначе соседняя вкладка
      // показывала бы новый ответ в превью сайдбара, а в самой ленте — нет.
      // Ошибку глотаем: чат могли удалить в той вкладке, что прислала сигнал,
      // и тогда перечитка падает 403 — такой чат закрывает _checkOpenChatAlive
      // после обновления списка, а не необработанный отказ в консоли.
      if (d.remote && d.sid && d.sid === this.sessionId && this._feedIdle()) {
        this.loadMessages().catch(() => {});
      }
    },
    // Можно ли сейчас перечитать ленту открытого чата фоном. Перечитка ЗАМЕНЯЕТ
    // messages последним окном, поэтому нельзя: во время своей генерации (стёрла
    // бы живой пузырь стрима), правки (правку чинит своё сохранение), генерации
    // и доработки в Канвасе (у них временный пузырь id "tmp" без streaming),
    // подгрузки старых сообщений и прыжка в начало (порция истории пропала бы
    // из-под читателя вместе с позицией прокрутки).
    _feedIdle() {
      return !this.streaming && !this.editingId && !this.canvasGenerating
        && !this.canvasBusy && !this.loadingOlder && !this.jumpBusy;
    },
    // Открытый чат пропал из списка — например, его удалили в соседней вкладке.
    // Раньше он оставался открытым: лента, сокет и поле ввода смотрели в
    // удалённый чат, а каждое возвращение к вкладке снова дёргало его ленту и
    // получало ошибку. Одного отсутствия в списке мало (список мог не
    // дочитаться, чат мог появиться между запросами), поэтому спрашиваем
    // сервер и закрываем только на честный отказ 403/404, а не на сбой сети.
    async _checkOpenChatAlive() {
      const sid = this.sessionId;
      if (!sid || this.sharedView || this.streaming) return;
      if (this.unifiedChats.some((r) => r.id === sid)) return;
      try {
        await this.api("/sessions/" + sid + "/messages?limit=1");
        return;
      } catch (e) {
        if (e.status !== 403 && e.status !== 404) return;
      }
      if (this.sessionId !== sid) return;   // пока спрашивали, человек ушёл в другой чат
      // Поколение сокета сдвигаем ДО закрытия: onclose старого сокета тогда
      // видит чужое поколение и не планирует переподключение к удалённому чату.
      this._wsGen = (this._wsGen || 0) + 1;
      if (this.ws) { try { this.ws.close(); } catch (e) {} }
      this._stopHeartbeat();
      if (this._wsReconnectTimer) { clearTimeout(this._wsReconnectTimer); this._wsReconnectTimer = null; }
      this.connected = false;
      this.sessionId = null;
      this.messages = [];
      if (this._draftMem) delete this._draftMem[sid];
      this.showToast("Этот чат удалён в другой вкладке или на другом устройстве");
    },
    // Минутный опрос, пока вкладка на виду. Ленту открытого чата перечитываем
    // только если в списке у него появилась реплика новее последней показанной:
    // перечитывать её каждую минуту вслепую — лишний запрос почти всегда.
    async _pollChatList() {
      if (!this._appReady || document.visibilityState !== "visible") return;
      await this.refreshChatList();
      await this._checkOpenChatAlive();
      if (!this.sessionId || !this._feedIdle()) return;
      const row = this.unifiedChats.find((r) => r.id === this.sessionId);
      const shown = this.messages.reduce((mx, m) => (typeof m.id === "number" && m.id > mx ? m.id : mx), 0);
      if (row && row.last_id && row.last_id > shown) this.loadMessages().catch(() => {});
    },
    // Возвращение к вкладке. Реплики, пришедшие через Telegram-бота, сервер
    // никому не объявляет, поэтому единственный честный момент их подобрать —
    // когда человек снова смотрит на приложение. Не чаще раза в 10 секунд:
    // focus и visibilitychange приходят парой на одно и то же возвращение.
    //
    // Идём тем же путём, что и минутный опрос, а не «удалённым» сигналом с sid
    // открытого чата: тот перечитывал ленту на КАЖДОЕ возвращение вслепую. В
    // длинном чате это срезало подгруженную историю до последних 400 реплик
    // прямо под читателем (alt-tab, клик в превью Канваса и обратно), а заодно
    // стирало временный пузырь Канваса. Опрос перечитывает ленту, только если
    // в списке у чата есть реплика новее показанной.
    _onChatListWake() {
      if (document.visibilityState !== "visible") return;
      const now = Date.now();
      if (now - (this._chatListWokeAt || 0) < 10000) return;
      this._chatListWokeAt = now;
      this._pollChatList();
    },
    async startNewChat() {
      if (this.selectedCharacter) { await this.newChat(); return; }
      if (this.characters.length) {
        await this.selectCharacter(this.characters[0]);
        await this.newChat();
        return;
      }
      await this.createCharacter();
    },
    // Открыть чат из блока быстрого старта или из палитры: подтягиваем контекст
    // персонажа (карточка, список его чатов) и открываем именно тот чат, по
    // которому кликнули, а не первый попавшийся.
    // Строка единого списка: личный чат, группа и общий чат открываются
    // по-разному, но для пользователя это одна и та же строка.
    async openChatRow(s) {
      this.rowMenu = null;   // открыли чат — раскрытые действия соседней строки больше не нужны
      if (s.kind === "shared") return this.openSharedSession(s);
      return this.openRecent(s);
    },
    async openRecent(s) {
      if (s.character_id && s.character_id !== this.selectedCharacterId) {
        const c = this.characters.find((x) => x.id === s.character_id);
        if (c) {
          this.selectedCharacterId = c.id;
          this.charEdit = { ...c, generation_params: c.generation_params || {}, voice: c.voice ? JSON.parse(JSON.stringify(c.voice)) : null };
          await this.loadSessions();
        }
      }
      await this.openSession(s);
    },
    async openSession(s) {
      if (s.id === this.sessionId && !this.sharedView) return; // уже открыт
      this._floatPlayingInline();   // музыка из прежнего чата доигрывает в плеере
      this._handoffStreaming();  // текущую генерацию (если есть) доигрываем в фоне
      this.sharedView = null;   // это мой собственный чат, а не «чужой»
      // «Ответить на сообщение», текст и файлы — черновик ЭТОГО чата: при смене
      // sessionId их уносит в черновик прежнего чата _draftSwitch. Иначе
      // недописанное (и цитата из старого чата) переезжало в новый.
      // Пока чат переключается, сокет ещё смотрит в прежний чат — отправка
      // ждёт (send() проверяет флаг), иначе реплика ушла бы не туда.
      this.switchingChat = true;
      this.sendAddress = "auto";
      const seq = (this._openSeq = (this._openSeq || 0) + 1);
      this.sessionId = s.id;
      this._clearPending(s.id); // открыли чат — снимаем метку «пришёл ответ»
      // Метаданные берём из переданного объекта, а недостающее дотягиваем из
      // списков: переданный {id} не должен выглядеть как «у чата всё пусто».
      const card = ("author_note" in s) ? s : (this._sessionCard(s.id) || s);
      this.authorNote = card.author_note || "";
      this.sessionPersonaId = card.persona_id || null;
      this.sessionPresetId = card.preset_id || null;
      this.sessionPreset = card.preset || null;
      this.sessionBg = card.background || "";
      this.sessionTimezone = card.timezone || "";
      // Пояс ещё не задан — определяем по браузеру и сохраняем за этим чатом.
      // Пользователь может сменить его во вкладке «Персона» (настройка на чат).
      if (!this.sessionTimezone) this._autoTimezone();
      this.closeSidebarOnMobile(); // на мобильном прячем сайдбар после выбора
      // Запоминаем последний открытый чат — восстановим при перезагрузке страницы.
      this._rememberLastChat();
      this.titleUnread = 0;     // человек пришёл читать — «(N)» в заголовке больше не нужен
      try {
        await this._loadWithActiveJob(s.id);
      } finally {
        // Быстро открыли ещё один чат — сокет и флаг за ним, не за этим.
        if (seq === this._openSeq) {
          this.connectWs();
          this.switchingChat = false;
        }
      }
    },
    // Свежая лента чата и его идущий ход (F5 посреди генерации, возврат из
    // другого чата, ход из соседней вкладки). Спрашиваем параллельно, а ход
    // применяем ПОСЛЕ ленты: подпись «последний ответ до хода» (_replySig) и
    // граница «Дописать» считаются по уже загруженным сообщениям. Пока ответа
    // нет, плашка «Ответ не получен» не показывается (activeJobChecking).
    async _loadWithActiveJob(sid) {
      this.activeJobChecking = true;
      this._ajOpenAt = { sid, at: Date.now() };
      const aj = this._fetchActiveJob(sid);
      try {
        await this.loadMessages(true);   // свежее открытие — грузим последнюю порцию
      } finally {
        const r = await aj;
        if (sid === this.sessionId) {
          this.activeJobChecking = false;
          if (r && r.job) this._adoptJob(sid, r.job);
          else if (r && !this.streaming) delete this.processingChats[sid];
        }
      }
    },
    // Сохранить/восстановить последний открытый чат (чтобы после F5 сразу писать).
    _rememberLastChat() {
      try {
        localStorage.setItem("lastChat", JSON.stringify({
          sessionId: this.sessionId,
          characterId: this.selectedCharacterId,
          isGroup: this.currentIsGroup,
        }));
      } catch (e) {}
    },
    // Быстрое восстановление (2.18.0): карточка одного чата — и он открыт, пока
    // списки ещё грузятся. Группы и всё необычное — прежним путём после списков.
    async _restoreLastChatFast() {
      let saved;
      try { saved = JSON.parse(localStorage.getItem("lastChat") || "null"); } catch (e) {}
      if (!saved || !saved.sessionId || saved.isGroup) return false;
      let card;
      try { card = await this.api("/sessions/" + saved.sessionId + "/card"); } catch (e) { return false; }
      if (!card || card.is_group || !card.character_id) return false;
      if (this.sessionId === card.id) { this._applyFreshCard(card); return true; }   // открыт по памяти
      if (this.sessionId) return false;   // человек уже открыл другой чат сам
      this.selectedCharacterId = card.character_id;
      await this.openSession(card);
      return this.sessionId === card.id;
    },
    // Списки догрузились после быстрого открытия: то, что раньше делал
    // _restoreLastChat до открытия, — редактор персонажа и его чаты.
    _afterFastRestore() {
      const c = this.characters.find((x) => x.id === this.selectedCharacterId);
      if (c && (!this.charEdit || this.charEdit.id !== c.id)) {
        this.charEdit = { ...c, generation_params: c.generation_params || {}, voice: c.voice ? JSON.parse(JSON.stringify(c.voice)) : null };
      }
      if (this.selectedCharacterId) this.loadSessions().catch(() => {});
    },
    async _restoreLastChat() {
      let saved;
      try { saved = JSON.parse(localStorage.getItem("lastChat") || "null"); } catch (e) {}
      if (!saved || !saved.sessionId) return false;
      // Группа: открываем по id из списка групп.
      if (saved.isGroup) {
        const g = this.groups.find((x) => x.id === saved.sessionId);
        if (g) { await this.openSession(g); return true; }
      }
      // Обычный чат: выбираем персонажа и открываем именно этот чат.
      if (saved.characterId) {
        const c = this.characters.find((x) => x.id === saved.characterId);
        if (c) {
          this.selectedCharacterId = c.id;
          this.charEdit = { ...c, generation_params: c.generation_params || {}, voice: c.voice ? JSON.parse(JSON.stringify(c.voice)) : null };
          await this.loadSessions();
          const s = this.sessions.find((x) => x.id === saved.sessionId);
          if (s) { await this.openSession(s); return true; }
        }
      }
      return false;
    },
    // Определить часовой пояс по браузеру и тихо сохранить его за текущим чатом.
    _autoTimezone() {
      let tz = "";
      try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) {}
      if (!tz || !this.sessionId) return;
      this.sessionTimezone = tz;
      const sid = this.sessionId;
      this.api("/sessions/" + sid, {
        method: "PATCH", body: JSON.stringify({ timezone: tz }),
      }).then(() => this._patchSessionRow(sid, { timezone: tz })).catch(() => {});
    },
    // Открыть чат, которым со мной поделился друг (только из раздела «Доступные мне»).
    async openSharedSession(s) {
      this._floatPlayingInline();
      this._handoffStreaming();
      this.sharedView = s;
      this.switchingChat = true;   // отправка ждёт новый сокет (см. openSession)
      this.sendAddress = "auto";
      const seq = (this._openSeq = (this._openSeq || 0) + 1);
      this.sessionId = s.id;
      this._clearPending(s.id);
      this.authorNote = "";
      this.sessionPersonaId = null;
      // Пресет чата — для всех, кто в нём пишет (2.26.2): владелец выбрал модель
      // для этого чата, и у меня в нём она же, даже если пресет его личный.
      this.sessionPresetId = s.preset_id || null;
      this.sessionPreset = s.preset || null;
      this.sessionBg = s.background || "";
      this.sessionTimezone = s.timezone || ""; // чужой чат: пояс владельца, не перезаписываем
      this.closeSidebarOnMobile();
      this.notifOpen = false;
      this.titleUnread = 0;
      try {
        await this._loadWithActiveJob(s.id);   // см. openSession
      } finally {
        if (seq === this._openSeq) {
          this.connectWs();
          this.switchingChat = false;
        }
      }
    },
    // Перевести идущую генерацию текущего чата в фон: она досчитается на сервере,
    // мы поймаем «готово» и подсветим тот чат (а не свежеоткрытый). С шиной
    // /sse/events «готово» придёт по ней (turn_done) — отдельный EventSource на
    // ход не нужен и дал бы второе уведомление; без шины (старый сервер) —
    // прежний фоновый SSE по job_id.
    _handoffStreaming() {
      const sid = this.turnSid || this.sessionId;
      if (this.streaming && sid) {
        // Метку «идёт ответ» ставим, только если её есть кому снять: шина
        // (turn_done) или фоновый SSE по известному id. Иначе (старый сервер,
        // id ещё нет) она висела бы у чата вечно.
        const tracked = this._busAlive || !!this.currentJobId;
        if (tracked && !this.processingChats[sid]) {
          this.processingChats[sid] = { job_id: this.currentJobId, kind: this.turnKind, stage: this.turnStage };
        }
        if (this.currentJobId && !this._busAlive) this._trackBackgroundJob(sid, this.currentJobId);
      }
      // SSE открытого хода тоже закрываем: иначе его «done» пришёл бы в уже
      // другой, свежеоткрытый чат и погасил бы там чужой ход.
      if (this._sse) { try { this._sse.close(); } catch (e) {} this._sse = null; }
      this._clearTurnTimers();
      this.streaming = false;
      this.streamKind = "";
      this._appendText = null;
      this._userStopped = false;
      this.currentJobId = null;
      this.turnSid = null;
      this.turnStage = "";
      this.turnClientId = "";
      this.processingNote = false;
      this.currentReply = "";
      this.currentThought = "";
      this.liveBubbles = [];
    },
    _trackBackgroundJob(sid, jobId) {
      // Хэндлы EventSource держим вне реактивных данных, чтобы Vue не оборачивал их в Proxy.
      this._bgJobs = this._bgJobs || {};
      if (this._bgJobs[sid]) { try { this._bgJobs[sid].close(); } catch (e) {} }
      const q = this._sseQuery();
      const es = new EventSource("/sse/job/" + jobId + (q ? "?" + q : ""));
      this._bgJobs[sid] = es;
      const finish = (ev) => {
        try { es.close(); } catch (_) {}
        if (this._bgJobs[sid] === es) delete this._bgJobs[sid];
        delete this.processingChats[sid];
        this.notifyChatListChanged(sid);
        if (this.sessionId === sid && !document.hidden) {
          if (this._feedIdle()) this.loadMessages().catch(() => {});   // уже вернулись сюда
          return;
        }
        // Поток оборвался без итога — чем кончился ход, мы не знаем, и «Ответ
        // готов» был бы враньём. Список перечитан, превью скажет само.
        if (!ev) return;
        this._notifyReply(sid, {
          job_id: jobId, ok: !ev || ev.type !== "error",
          error: ev && ev.type === "error" ? ev.content : null,
        });
      };
      es.onmessage = (e) => {
        let ev; try { ev = JSON.parse(e.data); } catch (_) { return; }
        // Ошибку запоминаем, а ход закрываем по «done»: новый сервер после error
        // ещё сохраняет частичный ответ. Старый «done» после error не шлёт —
        // для него ошибка без job_id и есть конец хода.
        if (ev.type === "error") { es._err = ev; if (!ev.job_id) finish(ev); return; }
        if (ev.type === "done") finish(es._err || ev);
      };
      // Задача уже очищена (404) или сервер перезапустился: ответ, если родился,
      // лежит в базе. Раньше обработчика не было вовсе — EventSource закрывался,
      // запись в _bgJobs текла, а уведомление не приходило никогда.
      es.onerror = () => {
        if (es.readyState === 2 || !this._bgJobs[sid]) finish(null);
      };
    },
    // Идёт ли в чате ответ: по шине или свой ход открытого чата.
    chatBusy(id) {
      return !!this.processingChats[id] || (this.streaming && this.turnSid === id);
    },
    _clearPending(sid) {
      const i = this.pendingChats.indexOf(sid);
      if (i >= 0) this.pendingChats.splice(i, 1);
    },
    // Открыть чат по id, найдя его среди обычных/групповых/расшаренных.
    _openById(sid) {
      const s = this.sessions.find((x) => x.id === sid) || this.allSessions.find((x) => x.id === sid);
      if (s) return this.openRecent(s);   // openRecent подтянет и контекст персонажа
      const g = this.groups.find((x) => x.id === sid);
      if (g) return this.openSession(g);
      const sh = this.sharedSessions.find((x) => x.id === sid);
      if (sh) return this.openSharedSession(sh);
      return this.openSession({ id: sid }); // запасной вариант: хотя бы покажем сообщения
    },
    // ---------- Шина событий ходов (/sse/events) ----------
    // Авторизация для EventSource: заголовков он не шлёт. У API код доступа
    // в access_code, у сокета — в code; кладём оба, лишний сервер не читает.
    _sseQuery() {
      const qs = [];
      if (this.userToken) qs.push("token=" + encodeURIComponent(this.userToken));
      if (this.accessCode) {
        qs.push("access_code=" + encodeURIComponent(this.accessCode));
        qs.push("code=" + encodeURIComponent(this.accessCode));
      }
      return qs.join("&");
    },
    // Одна подписка на всё приложение: начало и конец ходов во ВСЕХ доступных
    // чатах. Раньше о готовом ответе в другом чате знала только вкладка,
    // запустившая ход, и только до F5.
    _connectEvents() {
      if (this._busUnsupported || typeof EventSource === "undefined") return;
      if (this._evES) { try { this._evES.close(); } catch (e) {} this._evES = null; }
      clearTimeout(this._evTimer);
      const q = this._sseQuery();
      let opened = false;
      const es = (this._evES = new EventSource("/sse/events" + (q ? "?" + q : "")));
      es.onopen = () => {
        if (this._evES !== es) return;
        opened = true;
        this._evRetry = 0;
        this._busAlive = true;
      };
      es.onmessage = (e) => {
        if (this._evES !== es) return;
        let ev; try { ev = JSON.parse(e.data); } catch (_) { return; }
        this._onBusEvent(ev);
      };
      es.onerror = () => {
        try { es.close(); } catch (_) {}
        if (this._evES !== es) return;
        this._evES = null;
        this._busAlive = false;
        // Ни разу не открылся — возможно, сервер старый и маршрута нет:
        // проверяем обычным запросом, чтобы не долбить 404 вечно.
        if (!opened) this._probeEvents();
        else this._scheduleEvents();
      };
    },
    async _probeEvents() {
      let status = 0;
      try {
        const ac = typeof AbortController !== "undefined" ? new AbortController() : null;
        const q = this._sseQuery();
        const res = await fetch("/sse/events" + (q ? "?" + q : ""), ac ? { signal: ac.signal } : {});
        status = res.status;
        if (ac) ac.abort();   // поток не нужен — хватило статуса
      } catch (e) {}
      if (status === 404) { this._busUnsupported = true; return; }
      this._scheduleEvents();
    },
    _scheduleEvents() {
      clearTimeout(this._evTimer);
      const delay = Math.min(60000, 2000 * Math.pow(2, this._evRetry || 0));
      this._evRetry = (this._evRetry || 0) + 1;
      this._evTimer = setTimeout(() => this._connectEvents(), delay);
    },
    _stopEvents() {
      clearTimeout(this._evTimer);
      if (this._evES) { try { this._evES.close(); } catch (e) {} this._evES = null; }
      this._busAlive = false;
    },
    // Только список чатов здесь, без сигнала соседним вкладкам: у каждой
    // вкладки своя подписка на шину, им пересылать нечего.
    _bumpChatList(sid) {
      window.dispatchEvent(new CustomEvent(CHATLIST_EVENT, { detail: { sid: sid || null } }));
    },
    _onBusEvent(ev) {
      if (!ev || !ev.type) return;
      if (ev.type === "snapshot") {
        // Снимок при (пере)подключении — истина о том, где идёт ответ сейчас.
        const next = {};
        for (const j of ev.jobs || []) {
          if (j && j.session_id != null) next[j.session_id] = { job_id: j.job_id, kind: j.kind || "", stage: j.stage || "" };
        }
        if (this.streaming && this.turnSid && !next[this.turnSid]) {
          next[this.turnSid] = { job_id: this.currentJobId, kind: this.turnKind, stage: this.turnStage };
        }
        // Чаты, где ответ шёл до обрыва шины, а в снимке его уже нет, — ответ
        // закончился, пока связи не было (телефон заморозил фоновую вкладку).
        // Их «готово» не пришло — объявляем сами (один раз на job_id).
        const gone = Object.entries(this.processingChats || {})
          .filter(([sid, j]) => !next[sid] && j && j.job_id && !this._isDone(j.job_id));
        this.processingChats = next;
        for (const [sid, j] of gone) {
          this._onTurnDone({ session_id: Number(sid), job_id: j.job_id, kind: j.kind, ok: true });
        }
        const mine = (ev.jobs || []).find((j) => j && j.session_id === this.sessionId);
        if (mine) this._followForeignJob(this.sessionId, mine);
        // Пока шины не было, черновик могли поменять на другом устройстве.
        if (this._draft && this._draft.sid) { this._draft.missed = true; this._draftCatchUp(); }
        return;
      }
      if (ev.type === "turn_started") {
        if (ev.session_id == null) return;
        this.processingChats[ev.session_id] = { job_id: ev.job_id, kind: ev.kind || "", stage: "waiting" };
        if (ev.session_id === this.sessionId) this._followForeignJob(ev.session_id, ev);
        // Реплика уже сохранена — чат поднимается в списке.
        this._bumpChatList(ev.session_id);
        return;
      }
      if (ev.type === "turn_done") this._onTurnDone(ev);
      if (ev.type === "canvas") this._onCanvasEvent(ev);
      if (ev.type === "draft") this._onDraftEvent(ev);
      if (ev.type === "dm") this._onDmEvent(ev);
      if (ev.type === "dm_read") {
        if (this.dmWith && ev.reader_id === this.dmWith.id) {
          for (const d of this.dmMessages) if (d.sender_id === this.myUserId && d.id <= ev.upto) d.read = true;
        }
        if (ev.reader_id === this.myUserId) this.loadDmThreads();   // счётчик в других вкладках
      }
      // Общий чат (2.27.0): реплика человека видна сразу — даже без хода ИИ.
      if (ev.type === "message_new" && ev.session_id != null) {
        if (ev.session_id === this.sessionId && !this.switchingChat) this._pullNewMessages(ev.session_id).catch(() => {});
        this._bumpChatList(ev.session_id);
      }
      if (ev.type === "message_address" && ev.session_id === this.sessionId) {
        // Сообщение может ещё не дойти (его тянет message_new): пометку держим
        // до его прихода — «в очереди» в списке сообщений сервера нет.
        (this._addrNotes || (this._addrNotes = {}))[ev.message_id] = { address: ev.address, queued: !!ev.queued };
        const m = this.messages.find((x) => x.id === ev.message_id);
        if (m) { m.address = ev.address; m.address_queued = !!ev.queued; }
        else this._pullNewMessages(ev.session_id).catch(() => {});
      }
    },
    // Ход открытого чата, о котором страница не знает (соседняя вкладка,
    // Telegram, снимок после реконнекта шины): показываем его и слушаем по SSE.
    // Свой ход (streaming) не трогаем — у него свой канал.
    _followForeignJob(sid, j) {
      if (this.streaming || this.switchingChat || sid !== this.sessionId || !j.job_id) return;
      if (this._isDone(j.job_id)) return;
      this._adoptJob(sid, { job_id: j.job_id, kind: j.kind, stage: j.stage || "waiting", elapsed: j.elapsed || 0 });
      if (this.streaming && this.currentJobId === j.job_id) this.resumeSSE(j.job_id);
      // Реплику того, кто начал ход (собеседник в общем чате, другая вкладка,
      // Telegram), показываем сразу, а не после ответа модели (2.26.3): она уже
      // сохранена до старта хода. Раньше было видно только «обработку».
      this._pullNewMessages(sid).catch(() => {});
    },
    // Новые сохранённые сообщения чата — к концу ленты, перед временными
    // (идущий ответ). Только сообщения новее показанных: свои неотправленные
    // (временные id) и правки старых не трогаем.
    async _pullNewMessages(sid) {
      const rows = await this.api("/sessions/" + sid + "/messages?limit=20");
      if (sid !== this.sessionId || !Array.isArray(rows)) return;
      const saved = this.messages.filter((m) => typeof m.id === "number");
      const have = new Set(saved.map((m) => m.id));
      const lastId = saved.reduce((a, m) => Math.max(a, m.id), 0);
      const fresh = rows.filter((m) => typeof m.id === "number" && !have.has(m.id) && m.id > lastId);
      for (const m of fresh) {
        const note = this._addrNotes && this._addrNotes[m.id];
        if (note) { m.address = note.address; m.address_queued = note.queued; }
      }
      if (!fresh.length) return;
      const el = this.$refs.messages;
      const nearBottom = !el || (el.scrollHeight - el.scrollTop - el.clientHeight < 160);
      // Своя же реплика пришла сохранённой — временная копия больше не нужна
      // (в общем чате сообщение публикуется до ответа персонажа).
      const mine = fresh.filter((m) => m.role === "user" && (!m.author || m.author.id === this.myUserId));
      for (const f of mine) {
        const i = this.messages.findIndex((x) => typeof x.id === "string" && x.id.startsWith("tmp")
          && x.role === "user" && (x.content || "") === (f.content || ""));
        if (i >= 0) this.messages.splice(i, 1);
      }
      let at = this.messages.length;
      while (at > 0 && typeof this.messages[at - 1].id !== "number") at--;
      this.messages.splice(at, 0, ...fresh);
      if (nearBottom) this.$nextTick(() => this.scrollDown());
      this._saveChatSoon();
    },
    _onTurnDone(ev) {
      const sid = ev.session_id;
      if (sid == null) return;
      delete this.processingChats[sid];
      this._bumpChatList(sid);
      const notify = !ev.stopped;
      if (sid === this.sessionId) {
        if (this.streaming) {
          // На экране другой ход — этот конец не про него.
          if (this.currentJobId && ev.job_id && this.currentJobId !== ev.job_id) return;
          // Обычно «done» приносит свой канал. Не принёс за 2 с — канал потерял
          // ход (сокет моргнул, «job» не дошёл): завершаем сами, по job_id
          // без дублей со своим «done».
          clearTimeout(this._finishGrace);
          const jid = ev.job_id;
          this._finishGrace = setTimeout(() => {
            this._finishGrace = null;
            if (this.streaming && this.sessionId === sid && (!this.currentJobId || this.currentJobId === jid)) this.finishStream(jid);
          }, 2000);
        } else if (!this._isDone(ev.job_id) && this._feedIdle()) {
          this.loadMessages().catch(() => {});   // ход не наш (Telegram, другая вкладка)
        }
        // Открытый и видимый чат покажет ответ сам; уведомление — только в фоне.
        if (notify && document.hidden) this._notifyReply(sid, ev);
        return;
      }
      if (notify) this._notifyReply(sid, ev);
    },
    _chatName(sid) {
      const r = this.unifiedChats.find((x) => x.id === sid);
      return r && r.title ? "«" + r.title + "»" : "#" + sid;
    },
    // Уведомить о готовом ответе. Один раз на job_id: одно и то же «готово»
    // приходит и по шине, и по своему потоку, и по фоновому SSE старого пути.
    _notifyReply(sid, ev) {
      ev = ev || {};
      if (ev.job_id && !this._jobMark("_notifiedJobs", ev.job_id)) return;
      const ok = ev.ok !== false && !ev.error;
      const name = this._chatName(sid);
      const open = sid === this.sessionId;
      // Метка «новый ответ» у чата в списке (сохраняется, переживает F5).
      if ((!open || document.hidden) && !this.pendingChats.includes(sid)) this.pendingChats.push(sid);
      if (document.hidden) this.titleUnread += 1;
      if (this.soundOn) this.playChime();
      this.showToast(ok ? "💬 Ответ готов: " + name : "⚠ Ошибка в чате " + name,
        () => (open ? this._scrollToLastReply() : this._openById(sid)));
      if (!document.hidden || !this.notifySystem) return;
      if (typeof Notification === "undefined" || Notification.permission !== "granted") return;
      try {
        const detail = ok ? (ev.preview || "") : (ev.error || "ошибка генерации");
        // tag — один системный баннер на чат: следующий ответ заменяет прежний.
        const n = new Notification(ok ? "Ответ готов" : "Ошибка генерации", {
          body: name + (detail ? ": " + detail : ""), tag: "chat-" + sid,
        });
        n.onclick = () => {
          try { window.focus(); } catch (e) {}
          try { n.close(); } catch (e) {}
          if (sid !== this.sessionId) this._openById(sid);
          else this._scrollToLastReply();
        };
      } catch (e) { /* Android Chrome: конструктор без service worker бросает */ }
    },
    // Галочка «Системные уведомления». Разрешение спрашиваем ПРЯМО из клика:
    // без жеста пользователя браузеры отклоняют запрос молча.
    async toggleNotifySystem(ev) {
      const box = ev && ev.target;
      const want = !!(box && box.checked);
      this.notifyHint = "";
      if (!want) { this.notifySystem = false; return; }
      const refuse = (hint) => {
        this.notifySystem = false;
        if (box) box.checked = false;   // v-model тут нет: false→false Vue не перерисует
        this.notifyHint = hint;
      };
      if (typeof Notification === "undefined") {
        refuse("Этот браузер не умеет системные уведомления. На iPhone они есть только у сайта, добавленного на экран «Домой».");
        return;
      }
      let perm = Notification.permission;
      if (perm === "default") {
        try {
          // Старый Safari: requestPermission с колбэком и без промиса.
          perm = await new Promise((resolve) => {
            const p = Notification.requestPermission(resolve);
            if (p && p.then) p.then(resolve, () => resolve("denied"));
          });
        } catch (e) { perm = "denied"; }
      }
      if (perm === "granted") { this.notifySystem = true; return; }
      refuse(perm === "denied"
        ? "Браузер запретил уведомления для этого сайта. Разрешите их в настройках сайта (значок замка или «ⓘ» слева от адреса → Уведомления → Разрешить) и включите галочку снова."
        : "Разрешение не выдано — уведомлений не будет. Включите галочку снова, чтобы браузер спросил ещё раз.");
    },
    // Метки «пришёл ответ» живут в localStorage — отдельно для каждого
    // пользователя: в режиме аккаунтов один браузер делят несколько человек.
    // ---------- Боковая панель из памяти браузера (2.19.0) ----------
    // Списки (персонажи, чаты, группы, персоны, «поделились со мной») после
    // каждой загрузки запоминаются в localStorage; при следующем заходе панель
    // рисуется из них сразу, а свежие данные с сервера тихо их заменяют. На
    // мобильном интернете панель видна мгновенно, а не через секунды. Ключ — свой
    // у каждого аккаунта; выход из аккаунта память очищает. Картинки — только
    // ссылками на сжатые копии (их кэширует сам браузер), исходники data:URI не
    // храним (лимит localStorage ~5 МБ).
    _listsKey() {
      const u = this.currentUserObj;
      return "taleLists:v1:" + (u ? (u.id || u.username || "u") : "anon");
    },
    _slimImg(v) {
      return typeof v === "string" && v.startsWith("data:") ? null : v;
    },
    _snapshotLists() {
      const img = (v) => this._slimImg(v);
      return {
        at: Date.now(),
        characters: (this.characters || []).map((c) => ({ ...c, avatar_path: img(c.avatar_path) })),
        allSessions: (this.allSessions || []).map((s) => ({ ...s, background: img(s.background) || "" })),
        groups: (this.groups || []).map((g) => ({
          ...g, background: img(g.background) || "",
          members: (g.members || []).map((m) => ({ ...m, avatar_path: img(m.avatar_path) })),
        })),
        personas: (this.personas || []).map((p) => ({ ...p, avatar_path: img(p.avatar_path) })),
        sharedSessions: (this.sharedSessions || []).map((s) => ({ ...s, character_avatar: img(s.character_avatar) })),
      };
    },
    _saveListsSoon() {
      if (!this._listsFresh) return;   // пока на экране память — писать её же обратно незачем
      clearTimeout(this._listsSaveTimer);
      this._listsSaveTimer = setTimeout(() => {
        try {
          const json = JSON.stringify(this._snapshotLists());
          if (json.length > 2_500_000) { localStorage.removeItem(this._listsKey()); return; }
          localStorage.setItem(this._listsKey(), json);
          localStorage.setItem("taleLists:last", this._listsKey());
        } catch (e) {}   // переполнено / приватный режим — просто без памяти
      }, 800);
    },
    // Показать списки из памяти (до ответа сервера). true — было что показать.
    // key — чью память брать; по умолчанию — текущего аккаунта.
    _applyCachedLists(key) {
      let snap = null;
      try { snap = JSON.parse(localStorage.getItem(key || this._listsKey()) || "null"); } catch (e) {}
      if (!snap || typeof snap !== "object") return false;
      // Подставляем только в пустые списки: если сервер успел ответить раньше
      // памяти (быстрая сеть), свежее не затираем.
      const put = (key) => {
        if (Array.isArray(snap[key]) && !(this[key] || []).length) this[key] = snap[key];
      };
      ["characters", "allSessions", "groups", "personas", "sharedSessions"].forEach(put);
      // Чем был персонаж в памяти — чтобы, открыв редактор до свежих данных, не
      // сохранить потом устаревшую карточку (см. _onFreshLists).
      this._cachedChars = {};
      for (const c of snap.characters || []) this._cachedChars[c.id] = c;
      return true;
    },
    // Свежие списки пришли: дальше память можно обновлять, а редактор персонажа,
    // открытый по данным из памяти и не тронутый человеком, — подменить свежим.
    _onFreshLists() {
      this._listsFresh = true;
      const ce = this.charEdit;
      const was = ce && this._cachedChars && this._cachedChars[ce.id];
      if (was) {
        const fresh = this.characters.find((x) => x.id === ce.id);
        const untouched = Object.keys(was).every((k) => k === "generation_params"
          || JSON.stringify(was[k]) === JSON.stringify(ce[k]));
        if (fresh && untouched) this.charEdit = { ...fresh, generation_params: fresh.generation_params || {}, voice: fresh.voice ? JSON.parse(JSON.stringify(fresh.voice)) : null };
      }
      this._cachedChars = null;
      this._saveListsSoon();
    },
    // ---------- Последний чат из памяти браузера (2.21.0) ----------
    // Последние сообщения открытого чата и его карточка запоминаются; при
    // следующем заходе чат открывается сразу из памяти, свежие сообщения с
    // сервера тихо заменяют показанное. Файлы — только мета (по ссылке).
    _chatKey() {
      return this._listsKey().replace("taleLists:", "taleChat:");
    },
    _saveChatSoon() {
      if (this._chatPreviewSid || !this.sessionId || this.sharedView || this.currentIsGroup) return;
      clearTimeout(this._chatSaveTimer);
      this._chatSaveTimer = setTimeout(() => {
        const sid = this.sessionId;
        if (!sid || this.sharedView || this.currentIsGroup) return;
        const strip = (m) => ({
          ...m, attachments: (m.attachments || []).map((a) => {
            const out = { ...a };
            delete out.data; delete out.preview;
            return out;
          }),
        });
        let msgs = this.messages.filter((m) => typeof m.id === "number").slice(-40).map(strip);
        const row = this._sessionCard(sid) || {};
        const card = {
          ...row, id: sid, character_id: row.character_id || this.selectedCharacterId,
          author_note: this.authorNote || "", persona_id: this.sessionPersonaId || null,
          preset_id: this.sessionPresetId || null,
          preset: this.sessionPreset || null,
          background: this._slimImg(this.sessionBg) || "", timezone: this.sessionTimezone || "",
          is_group: false,
        };
        try {
          let json = JSON.stringify({ sid, card, messages: msgs, at: Date.now() });
          while (json.length > 1_500_000 && msgs.length > 4) {
            msgs = msgs.slice(Math.ceil(msgs.length / 4));
            json = JSON.stringify({ sid, card, messages: msgs, at: Date.now() });
          }
          if (json.length > 1_500_000) { localStorage.removeItem(this._chatKey()); return; }
          localStorage.setItem(this._chatKey(), json);
        } catch (e) {}
      }, 1000);
    },
    // Открыть последний чат по памяти — сразу, ещё до ответа сервера.
    _openChatFromCache() {
      let saved = null, snap = null;
      try {
        saved = JSON.parse(localStorage.getItem("lastChat") || "null");
        snap = JSON.parse(localStorage.getItem(this._chatKey()) || "null");
      } catch (e) {}
      if (!saved || saved.isGroup || !snap || snap.sid !== saved.sessionId || !snap.card
          || !Array.isArray(snap.messages) || this.sessionId) return false;
      const sid = snap.sid;
      this._chatPreviewSid = sid;
      this._chatPreviewCard = snap.card;
      this.selectedCharacterId = snap.card.character_id || saved.characterId || null;
      this.messages = snap.messages;
      // Свежая карточка — сразу, параллельно с сообщениями: заметка автора из
      // памяти не должна жить дольше, чем нужно (её сохранение по blur затёрло
      // бы правку с другого устройства).
      this.api("/sessions/" + sid + "/card").then((card) => this._applyFreshCard(card)).catch(() => {});
      // Свежая лента не пришла (нет сети, сервер перезапускается) — пробуем ещё,
      // пока чат открыт по памяти: иначе правка и свайпы остались бы закрыты.
      const retry = (delay) => setTimeout(() => {
        if (this._chatPreviewSid !== sid || this.sessionId !== sid) return;
        this.loadMessages(true).catch(() => retry(Math.min(delay * 2, 30000)));
      }, delay);
      this.openSession(snap.card).catch((e) => {
        // Чата больше нет (удалили на другом устройстве) или нет доступа — не
        // держим его на экране по памяти. Сбой сети — держим: это и есть смысл памяти.
        if (!e || (e.status !== 403 && e.status !== 404)) { retry(3000); return; }
        if (this.sessionId === sid && this._chatPreviewSid === sid) {
          this._chatPreviewSid = null;
          this.sessionId = null;
          this.messages = [];
        }
        try { localStorage.removeItem(this._chatKey()); } catch (e) {}
      });
      this.$nextTick(() => this.scrollDown());
      return true;
    },
    // Свежая карточка открытого по памяти чата: поля, которые человек ещё не
    // трогал, берём с сервера (заметку автора могли поменять на другом устройстве).
    _applyFreshCard(card) {
      const was = this._chatPreviewCard;
      this._chatPreviewCard = null;
      if (!was || !card || card.id !== this.sessionId) return;
      // Персонаж чата — с сервера (в памяти мог оказаться выбранный в панели).
      if (card.character_id && card.character_id !== this.selectedCharacterId) {
        this.selectedCharacterId = card.character_id;
        this._rememberLastChat();
      }
      if (this.authorNote === (was.author_note || "")) this.authorNote = card.author_note || "";
      if (this.sessionPersonaId === (was.persona_id || null)) this.sessionPersonaId = card.persona_id || null;
      if (this.sessionPresetId === (was.preset_id || null)) {
        this.sessionPresetId = card.preset_id || null;
        this.sessionPreset = card.preset || null;
      }
      if (this.sessionBg === (was.background || "")) this.sessionBg = card.background || "";
      if (this.sessionTimezone === (was.timezone || "") && card.timezone) this.sessionTimezone = card.timezone;
    },
    // Запуск оборвался (нет связи с сервером): раньше это было необработанное
    // исключение и пустая страница; теперь на экране — то, что в памяти
    // браузера (панель, последний чат), и понятное сообщение.
    _startFailed(e) {
      console.warn("Запуск не завершился:", e);
      this.showToast("⚠ Нет связи с сервером — показываю сохранённое на устройстве. Обновите страницу, когда связь появится");
    },
    // Вход не прошёл — показанная заранее память не остаётся в странице.
    _dropEarlyLists() {
      if (!this._earlyListsKey) return;
      for (const k of ["characters", "allSessions", "groups", "personas", "sharedSessions"]) this[k] = [];
      this._earlyListsKey = null;
    },
    _clearListsCache() {
      try {
        for (let i = localStorage.length - 1; i >= 0; i--) {
          const k = localStorage.key(i);
          if (k && (k.startsWith("taleLists:") || k.startsWith("taleChat:"))) localStorage.removeItem(k);
        }
      } catch (e) {}
    },
    _pendingKey() {
      const u = this.currentUserObj;
      return "pendingChats" + (u ? ":" + (u.id || u.username || "") : "");
    },
    _loadPendingChats() {
      let ids = [];
      try { ids = JSON.parse(localStorage.getItem(this._pendingKey()) || "[]"); } catch (e) {}
      this._pendingLoaded = true;
      this.pendingChats = Array.isArray(ids) ? ids.filter((x) => Number.isFinite(x)).slice(-200) : [];
    },
    // Вернулись к вкладке: «(N)» в заголовке прочитан, метка у открытого чата
    // тоже; шину, умершую в фоне (телефон усыпил вкладку), поднимаем сразу.
    _onTabVisible() {
      if (document.visibilityState !== "visible") return;
      this.titleUnread = 0;
      if (this.sessionId) this._clearPending(this.sessionId);
      if (this._appReady && !this._evES && !this._busUnsupported) {
        this._evRetry = 0;
        this._connectEvents();
      }
    },
    // Сторож зависшего хода. Новый сервер шлёт status раз в 10 с, поэтому 35 с
    // тишины — уже не «модель долго думает», а потерянный канал. Сначала
    // спрашиваем сервер, жив ли ход, и только потом решаем: завершить или
    // пересобрать канал. SSE параллельно живому сокету не открываем — раньше
    // так каждый токен приходил дважды.
    async _watchdogTick() {
      if (!this.streaming || this._watchdogBusy) return;
      const legacy = this._activeJobApi === false;
      if (Date.now() - (this._lastEvtAt || 0) < (legacy ? 45000 : 35000)) return;
      this._lastEvtAt = Date.now();
      if (legacy) {
        // Старый сервер: пульса нет, active_job нет — прежний путь, но без
        // задвоения: старый сокет закрываем, ход дослушиваем одним SSE.
        if (this.currentJobId) { this.connectWs(); this.resumeSSE(this.currentJobId); }
        else this.finishStream();
        return;
      }
      this._watchdogBusy = true;
      try {
        const sid = this.sessionId;
        const gen = this._genSeq || 0;
        const r = await this._fetchActiveJob(sid);
        if (!this.streaming || (this._genSeq || 0) !== gen || sid !== this.sessionId) return;
        if (!r) return;   // спросить не вышло (сеть) — следующий круг через 10 с
        if (!r.job) {
          // Хода нет. Без id он мог ещё не стартовать: сервер готовит запрос
          // (память, поиск по истории) — даём на это до 2 минут.
          if (!this.currentJobId && this.turnStage === "preparing" && Date.now() - this.turnStartedAt < 120000) return;
          this.finishStream();
          return;
        }
        if (this.currentJobId && r.job.job_id !== this.currentJobId) { this.finishStream(); return; }
        if (!this.currentJobId) this.currentJobId = r.job.job_id;
        this._applyStatus(r.job);
        // Ход жив, а события до нас не доходят — пересобираем канал. Сокет при
        // подключении сам подпишется на ход чата.
        if (this._sse) this.resumeSSE(this.currentJobId);
        else this.connectWs();
      } finally {
        this._watchdogBusy = false;
      }
    },
    showToast(text, onClick) {
      const id = (this._toastSeq = (this._toastSeq || 0) + 1);
      this.toasts.push({ id, text, onClick });
      setTimeout(() => this.dismissToast(id), 8000);
    },
    // Внутренние диалоги вместо браузерных confirm()/prompt() — часть приложения.
    // Возвращают Promise: askConfirm → true/false, askPrompt → строка или null.
    askConfirm(message, opts = {}) {
      return new Promise((resolve) => {
        this.dialog = {
          mode: "confirm", message,
          title: opts.title || "Подтвердите действие",
          okText: opts.okText || "OK", cancelText: opts.cancelText || "Отмена",
          danger: opts.danger !== false, value: "", placeholder: "",
        };
        this._dialogResolve = resolve;
      });
    },
    askPrompt(message, opts = {}) {
      return new Promise((resolve) => {
        this.dialog = {
          mode: "prompt", message: opts.message || "",
          title: message || "Введите значение",
          okText: opts.okText || "OK", cancelText: opts.cancelText || "Отмена",
          danger: false, value: opts.value || "", placeholder: opts.placeholder || "",
        };
        this._dialogResolve = resolve;
        this.$nextTick(() => {
          const el = this.$refs.dialogInput;
          if (el) { el.focus(); el.select(); }
        });
      });
    },
    dialogOk() {
      const d = this.dialog;
      if (!d) return;
      this.dialog = null;
      const r = this._dialogResolve; this._dialogResolve = null;
      if (r) r(d.mode === "prompt" ? d.value : true);
    },
    dialogCancel() {
      const d = this.dialog;
      if (!d) return;
      this.dialog = null;
      const r = this._dialogResolve; this._dialogResolve = null;
      if (r) r(d.mode === "prompt" ? null : false);
    },
    dismissToast(id) {
      const i = this.toasts.findIndex((t) => t.id === id);
      if (i >= 0) this.toasts.splice(i, 1);
    },
    toastClick(t) {
      if (t.onClick) t.onClick();
      this.dismissToast(t.id);
    },
    async deleteSession(s) {
      // Удаление этого чата уже идёт: второе нажатие не шлёт второй запрос
      // (2.24.0). Два удаления одного большого чата ждали друг друга в базе,
      // и второе падало с «database is locked».
      this._deletingChats = this._deletingChats || new Set();
      if (this._deletingChats.has(s.id)) { this.showToast("Чат уже удаляется…"); return; }
      if (!(await this.askConfirm("Удалить этот чат?", { okText: "Удалить" }))) return;
      if (this._deletingChats.has(s.id)) return;
      this._deletingChats.add(s.id);
      try {
        await this.api("/sessions/" + s.id, { method: "DELETE" });
      } catch (e) {
        this.showToast("⚠ Не удалось удалить чат: " + e.message);
        return;
      } finally {
        this._deletingChats.delete(s.id);
      }
      // Сервер отменил ход удалённого чата — его «идёт ответ» на экране тоже снимаем.
      if (this.sessionId === s.id) {
        if (this.streaming) this._handoffStreaming();
        this.sessionId = null; this.messages = [];
      }
      delete this.processingChats[s.id];
      this._clearPending(s.id);
      if (this._draftMem) delete this._draftMem[s.id];   // черновик ушёл вместе с чатом
      await this.syncChatList(s.id);
    },
    async renameSession(s) {
      const title = await this.askPrompt("Новое название чата", { value: s.title, placeholder: "Название чата" });
      if (!title) return;
      await this.api("/sessions/" + s.id, { method: "PATCH", body: JSON.stringify({ title }) });
      await this.syncChatList(s.id);
    },

    // ---------- Групповые чаты ----------
    async loadGroups() { this.groups = await this.api("/groups"); },
    async openGroupModal() {
      this.groupName = "Групповой чат";
      this.groupScenario = "";
      this.groupSelectedIds = [];
      this.groupInviteSelected = [];
      this.groupDirector = false;
      if (this.authStatus.accounts_enabled) await this.loadFriends();
      this.groupModal = true;
    },
    toggleGroupChar(id) {
      const i = this.groupSelectedIds.indexOf(id);
      if (i >= 0) this.groupSelectedIds.splice(i, 1);
      else this.groupSelectedIds.push(id);
    },
    // Аккордеон сайдбара: раскрыть/свернуть раздел.
    toggleSection(name) { this.openSections[name] = !this.openSections[name]; },
    // На мобильном после выбора чата прячем сайдбар; на десктопе оставляем.
    closeSidebarOnMobile() {
      if (window.matchMedia && window.matchMedia("(max-width: 760px)").matches) this.sidebarOpen = false;
    },
    toggleGroupInvite(username) {
      const i = this.groupInviteSelected.indexOf(username);
      if (i >= 0) this.groupInviteSelected.splice(i, 1);
      else this.groupInviteSelected.push(username);
    },
    async createGroup() {
      if (this.groupSelectedIds.length < 1) { this.showToast("Выберите хотя бы одного персонажа"); return; }
      const r = await this.api("/groups", {
        method: "POST",
        body: JSON.stringify({
          name: this.groupName, character_ids: this.groupSelectedIds,
          director: this.groupDirector, scenario: this.groupScenario,
        }),
      });
      // Приглашаем выбранных друзей в созданную комнату.
      for (const username of this.groupInviteSelected) {
        try {
          await this.api("/sessions/" + r.session_id + "/share", {
            method: "POST", body: JSON.stringify({ username }),
          });
        } catch (e) { /* пропускаем */ }
      }
      this.groupModal = false;
      await this.syncChatList(r.session_id);
      this.openSession(this._sessionCard(r.session_id) || { id: r.session_id });
    },
    async toggleDirector() {
      if (!this.currentGroup) return;
      const val = !this.currentGroup.director;
      await this.api("/sessions/" + this.sessionId, { method: "PATCH", body: JSON.stringify({ director: val }) });
      await this.syncChatList(this.sessionId);
    },
    // ---------- Управление участниками (добавить/убрать, чат→группа) ----------
    openMembers() {
      // Кандидаты — персонажи, которых ещё нет в этом чате.
      const inChat = new Set((this.currentGroup ? this.currentGroup.members : []).map((m) => m.id));
      if (!this.currentIsGroup && this.selectedCharacterId) inChat.add(this.selectedCharacterId);
      this.memberAddSelected = [];
      this.membersOpen = true;
    },
    toggleMemberAdd(id) {
      const i = this.memberAddSelected.indexOf(id);
      if (i >= 0) this.memberAddSelected.splice(i, 1);
      else this.memberAddSelected.push(id);
    },
    // Персонажи, доступные для добавления (кого ещё нет в этом чате).
    availableToAdd() {
      const ids = new Set((this.currentGroup ? this.currentGroup.members : []).map((m) => m.id));
      if (!this.currentIsGroup && this.selectedCharacterId) ids.add(this.selectedCharacterId);
      return this.characters.filter((c) => !ids.has(c.id));
    },
    async addMembers() {
      if (!this.sessionId || !this.memberAddSelected.length) { this.membersOpen = false; return; }
      const wasGroup = this.currentIsGroup;
      try {
        await this.api("/sessions/" + this.sessionId + "/members", {
          method: "POST", body: JSON.stringify({ character_ids: this.memberAddSelected }),
        });
        this.membersOpen = false;
        this.memberAddSelected = [];
        // Чат мог стать группой: из личных он уходит, в группах появляется.
        await this.syncChatList(this.sessionId);
        // Чат стал групповым — переоткрываем как группу, чтобы подхватить участников.
        if (!wasGroup) { this.selectedCharacterId = null; await this.openSession({ id: this.sessionId }); }
        await this.loadMessages();
        this.showToast("Участники добавлены");
      } catch (e) { this.showToast("Не удалось добавить: " + e.message); }
    },
    async removeMember(m) {
      if (!(await this.askConfirm("Убрать «" + m.name + "» из группы? Его прошлые реплики останутся.", { okText: "Убрать" }))) return;
      try {
        await this.api("/sessions/" + this.sessionId + "/members/" + m.id, { method: "DELETE" });
        await this.syncChatList(this.sessionId);
        this.showToast("Персонаж убран из группы");
      } catch (e) { this.showToast(e.message); }
    },

    // ---------- База знаний чата (постоянные справочные файлы) ----------
    async openKnowledge() {
      if (!this.sessionId) return;
      this.kbOpen = true;
      await this.loadKnowledge();
    },
    async loadKnowledge() {
      if (!this.sessionId) { this.kbFiles = []; return; }
      try { this.kbFiles = await this.api("/sessions/" + this.sessionId + "/knowledge"); }
      catch (e) { this.kbFiles = []; }
    },
    // Загрузка файлов в базу знаний (читаем в data:URI и шлём на сервер).
    onKnowledgeFiles(e) {
      const files = [...(e.target.files || [])];
      e.target.value = "";
      for (const file of files) this._uploadKnowledge(file);
    },
    _uploadKnowledge(file) {
      const reader = new FileReader();
      this.kbUploading = true;
      reader.onload = async () => {
        try {
          let type = "document";
          const mime = file.type || "application/octet-stream";
          if (mime.startsWith("image")) type = "image";
          else if (mime.startsWith("audio")) type = "audio";
          else if (mime.startsWith("video")) type = "video";
          await this.api("/sessions/" + this.sessionId + "/knowledge", {
            method: "POST",
            body: JSON.stringify({ type, data: reader.result, mime, name: file.name || "файл" }),
          });
          await this.loadKnowledge();
        } catch (err) { this.showToast("Не удалось добавить в базу знаний: " + err.message); }
        finally { this.kbUploading = false; }
      };
      reader.onerror = () => { this.kbUploading = false; this.showToast("Не удалось прочитать файл: " + (file.name || "")); };
      reader.readAsDataURL(file);
    },
    async deleteKnowledge(f) {
      if (!(await this.askConfirm("Удалить «" + f.name + "» из базы знаний?", { okText: "Удалить" }))) return;
      try {
        await this.api("/knowledge/" + f.id, { method: "DELETE" });
        await this.loadKnowledge();
      } catch (e) { this.showToast(e.message); }
    },
    kbIcon(f) {
      if (f.kind === "image") return "🖼";
      if (f.kind === "audio") return "🎵";
      if (f.kind === "video") return "🎬";
      return "📄";
    },
    // ---------- Режиссёрские команды (группа): вставка +Имя / -Имя ----------
    // sign «+» — вызвать (порядок кликов = порядок ответов), «-» — исключить.
    dirInsert(sign, name) {
      const token = sign + name;
      const cur = this.input;
      // Не дублируем уже добавленную команду.
      const re = new RegExp("(^|\\s)" + sign.replace("-", "\\-") + name + "(?=\\s|$)");
      if (re.test(cur)) return;
      this.input = (cur ? cur.replace(/\s+$/, "") + " " : "") + token + " ";
      this.$nextTick(() => { if (this.$refs.composer) { this.$refs.composer.focus(); this.autoGrow({ target: this.$refs.composer }); } });
    },
    // Загрузка окна сообщений (не всей истории). fresh=true — свежее открытие чата
    // (последние 40 + скролл вниз); иначе обновление текущего окна (после хода/правки).
    async loadMessages(fresh = false) {
      if (!this.sessionId) return;
      // Если пользователь прокрутил вверх и читает историю — НЕ дёргаем его вниз
      // при обновлении (после хода/правки). Прыгаем вниз только у нижней кромки/на открытии.
      const el = this.$refs.messages;
      const wasNearBottom = fresh || !el || (el.scrollHeight - el.scrollTop - el.clientHeight < 160);
      // Открыт по памяти (последний чат после F5) — показанное из памяти держим,
      // пока не пришло свежее: экран не мигает пустотой.
      // Превью — только для того чата, что открыт по памяти: ушли в другой —
      // флаг больше не действует (иначе при возврате осталась бы чужая лента).
      if (fresh && this._chatPreviewSid && this._chatPreviewSid !== this.sessionId) {
        this._chatPreviewSid = null;
        this._chatPreviewCard = null;
      }
      const preview = fresh && this._chatPreviewSid === this.sessionId;
      if (fresh && !preview) { this.messages = []; this.noMoreMessages = false; }
      // Окно = столько же, сколько уже показано (сохраняем прокрутку вверх), но не всё:
      // на открытии — msgPageSize (настройка), максимум 400.
      const limit = Math.min(400, Math.max(this.msgPageSize, this.messages.length + 2));
      const sid = this.sessionId;
      const rows = await this.api("/sessions/" + sid + "/messages?limit=" + limit);
      // Пока ждали, открыли другой чат — эти сообщения уже не его.
      if (sid !== this.sessionId) return;
      this.messages = rows;
      this.noMoreMessages = rows.length < limit; // получили меньше лимита → старых нет
      if (this._chatPreviewSid === sid) this._chatPreviewSid = null;
      if (wasNearBottom) this.scrollDown();
      this._saveChatSoon();
    },
    // Подгрузка порции более старых сообщений при скролле вверх (сохраняем позицию).
    async loadOlder() {
      if (!this.sessionId || this.loadingOlder || this.noMoreMessages || !this.messages.length) return;
      if (this._chatPreviewSid === this.sessionId) return;   // лента из памяти — ждём свежую
      const oldest = this.messages[0];
      if (!oldest || oldest.id === "tmp") return;
      this.loadingOlder = true;
      const el = this.$refs.messages;
      const prevH = el ? el.scrollHeight : 0;
      const page = this.msgPageSize;
      const sid = this.sessionId;
      try {
        const older = await this.api(
          "/sessions/" + sid + "/messages?before=" + oldest.id + "&limit=" + page
        );
        if (sid !== this.sessionId) return;   // открыли другой чат, пока ждали
        // Пока ждали, ленту заменили целиком (свежая загрузка) — эта порция к ней не относится.
        if (this.messages[0] !== oldest) return;
        if (older.length < page) this.noMoreMessages = true;
        const have = new Set(this.messages.map((m) => m.id));
        const add = older.filter((m) => !have.has(m.id));
        if (add.length) {
          this.messages = add.concat(this.messages);
          // Держим кадр на месте: добавили сверху -> компенсируем прирост высоты.
          this.$nextTick(() => { if (el) el.scrollTop += el.scrollHeight - prevH; });
        }
      } catch (e) { /* тихо: подгрузка не критична */ }
      finally { this.loadingOlder = false; }
    },
    onMessagesScroll(e) {
      if (e.target.scrollTop < 120 && !this.loadingOlder && !this.noMoreMessages) {
        this.loadOlder();
      }
      // Показываем навигацию только когда от низа реально отъехали: у самого низа
      // (обычное чтение свежих реплик) она была бы лишним элементом на экране.
      const el = e.target;
      this.awayFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight > 300;
      this._syncComposerH();
    },
    // Высота поля ввода для отступа панели навигации. Обновляем при прокрутке и
    // при росте textarea (autoGrow) — этого достаточно: панель видна только при
    // прокрутке, а растёт композер только во время набора.
    _syncComposerH() {
      const c = document.querySelector(".composer");
      if (c && c.offsetHeight && c.offsetHeight !== this.composerH) this.composerH = c.offsetHeight;
    },

    // ---------- Перемещение по чату ----------
    // Список сообщений с их положением внутри прокручиваемого контейнера.
    _msgTops() {
      const box = this.$refs.messages;
      if (!box) return [];
      return [...box.querySelectorAll(".msg")].map((el) => ({
        el,
        top: el.offsetTop - box.offsetTop,
      }));
    },
    scrollToBottom(smooth = true) {
      const box = this.$refs.messages;
      if (!box) return;
      box.scrollTo({ top: box.scrollHeight, behavior: smooth ? "smooth" : "auto" });
    },
    // К самому началу чата. История подгружается порциями по мере прокрутки вверх,
    // поэтому сначала дотягиваем недостающее, и только потом прыгаем — иначе
    // «начало» оказалось бы началом загруженного куска, а не разговора.
    async scrollToChatStart() {
      const box = this.$refs.messages;
      if (!box) return;
      this.jumpBusy = true;
      try {
        let guard = 40;   // предохранитель от бесконечного цикла на огромном чате
        while (!this.noMoreMessages && guard-- > 0) {
          const before = this.messages.length;
          await this.loadOlder();
          if (this.messages.length === before) break;   // ничего не пришло — выходим
        }
        await this.$nextTick();
        box.scrollTo({ top: 0, behavior: "smooth" });
      } finally {
        this.jumpBusy = false;
      }
    },
    // Шаг по сообщениям. Ориентируемся на верхнюю кромку экрана: следующим
    // считается ближайшее сообщение, начало которого ниже текущего положения.
    jumpMessage(dir) {
      const box = this.$refs.messages;
      if (!box) return;
      const tops = this._msgTops();
      if (!tops.length) return;
      const cur = box.scrollTop;
      const eps = 8;   // допуск, иначе «вверх» упирается в текущее же сообщение
      const target = dir > 0
        ? tops.find((m) => m.top > cur + eps)
        : [...tops].reverse().find((m) => m.top < cur - eps);
      if (!target) {
        if (dir > 0) this.scrollToBottom();
        else if (!this.noMoreMessages) this.scrollToChatStart();
        else box.scrollTo({ top: 0, behavior: "smooth" });
        return;
      }
      box.scrollTo({ top: target.top, behavior: "smooth" });
      this._flashMessage(target.el);
    },
    // К началу ЭТОГО сообщения: у длинного ответа его верх легко уехал за экран,
    // и вернуться к нему прокруткой на глаз неудобно.
    scrollMessageStart(id) {
      const box = this.$refs.messages;
      const el = box && box.querySelector('[data-mid="' + id + '"]');
      if (!box || !el) return;
      box.scrollTo({ top: el.offsetTop - box.offsetTop, behavior: "smooth" });
      this._flashMessage(el);
    },
    // Короткая подсветка: после прыжка видно, куда именно попал.
    _flashMessage(el) {
      el.classList.remove("jump-flash");
      void el.offsetWidth;              // перезапуск анимации
      el.classList.add("jump-flash");
      setTimeout(() => el.classList.remove("jump-flash"), 900);
    },
    // Клавиши работают, только когда не печатаешь: иначе Home/End в поле ввода
    // прыгали бы по чату вместо перемещения курсора в тексте.
    _onNavKey(ev) {
      const t = ev.target;
      const typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable);
      if (typing || !this.sessionId) return;
      if (ev.altKey && ev.key === "ArrowUp") { ev.preventDefault(); this.jumpMessage(-1); }
      else if (ev.altKey && ev.key === "ArrowDown") { ev.preventDefault(); this.jumpMessage(1); }
      else if (ev.key === "Home" && !ev.ctrlKey) { ev.preventDefault(); this.scrollToChatStart(); }
      else if (ev.key === "End" && !ev.ctrlKey) { ev.preventDefault(); this.scrollToBottom(); }
    },

    // ---------- WebSocket стриминг ----------
    // Отправить по WS. Сокет только что пересоздан (открыли чат) и ещё
    // подключается — сообщение ждёт открытия, а не падает в InvalidStateError:
    // раньше ход после этого «готовил запрос» две минуты и терял реплику.
    _wsSend(payload) {
      const ws = this.ws;
      if (ws && ws.readyState === 1) {
        try { ws.send(JSON.stringify(payload)); return; } catch (e) { /* ниже — в очередь */ }
      }
      (this._wsQueue = this._wsQueue || []).push({ sid: this.sessionId, payload });
    },
    _flushWsQueue(sid) {
      const q = this._wsQueue || [];
      this._wsQueue = [];
      for (const item of q) {
        // Чат успели сменить — реплика ушла бы не туда (её вернёт сторож хода).
        if (item.sid !== sid) continue;
        try { this.ws.send(JSON.stringify(item.payload)); } catch (e) { this._wsQueue.push(item); }
      }
    },
    connectWs() {
      // Поколение сокета. Обработчики старого сокета могут сработать уже ПОСЛЕ
      // того, как открыт новый (закрытие приходит асинхронно), и без этой метки
      // они бы гасили connected у живого соединения.
      const gen = (this._wsGen = (this._wsGen || 0) + 1);
      if (this.ws) {
        // Мы сами закрываем сокет (смена чата) — это не обрыв сети, не надо
        // дослушивать старую генерацию в активный (уже другой) чат.
        try { this.ws.close(); } catch (e) {}
      }
      this._stopHeartbeat();
      if (this._wsReconnectTimer) { clearTimeout(this._wsReconnectTimer); this._wsReconnectTimer = null; }
      const sid = this.sessionId; // для реконнекта: переподключаемся только к ЭТОМУ чату
      const proto = location.protocol === "https:" ? "wss" : "ws";
      const qs = [];
      if (this.accessCode) qs.push("code=" + encodeURIComponent(this.accessCode));
      if (this.userToken) qs.push("token=" + encodeURIComponent(this.userToken));
      const q = qs.length ? "?" + qs.join("&") : "";
      this.ws = new WebSocket(proto + "://" + location.host + "/ws/chat/" + this.sessionId + q);
      this.ws.onopen = () => {
        if (gen !== this._wsGen) return;  // открылся уже неактуальный сокет
        this.connected = true;
        this._wsRetry = 0;
        this._startHeartbeat();
        this._flushWsQueue(sid);
        // Сверка с сервером после (пере)подключения: ход мог закончиться, пока
        // связи не было, или идти, хотя страница о нём не знает.
        this._onWsOpen(sid);
      };
      this.ws.onclose = () => {
        // Закрылся СТАРЫЙ сокет, пока новый уже работает — не наше дело.
        //
        // Раньше здесь стоял общий флаг _intentionalClose, и он давал баг,
        // из-за которого связь не восстанавливалась без перезагрузки страницы:
        // при вызове connectWs на УЖЕ закрытом сокете close() не порождает
        // события, флаг оставался true, и следующий НАСТОЯЩИЙ обрыв считался
        // намеренным — реконнект не планировался вообще никогда.
        if (gen !== this._wsGen) return;
        this.connected = false;
        this._stopHeartbeat();
        // Непреднамеренный обрыв. Новый сервер при переподключении сам подпишет
        // сокет на ход чата (job resumed) — SSE рядом дал бы каждый токен дважды.
        // Старый (нет active_job) так не умеет: дослушиваем ход через SSE.
        if (this._activeJobApi === false && this.streaming && this.currentJobId) this.resumeSSE(this.currentJobId);
        // Автопереподключение с бэкоффом: сеть моргнула или сервер перезапустился.
        // Потолок 8 с, а не 15: дольше человек воспринимает как «зависло».
        const delay = Math.min(8000, 1000 * Math.pow(2, this._wsRetry || 0));
        this._wsRetry = (this._wsRetry || 0) + 1;
        this._wsReconnectTimer = setTimeout(() => {
          this._wsReconnectTimer = null;
          if (this.sessionId === sid) this.connectWs();
        }, delay);
      };
      // Без этого неудачная попытка подключения иногда висит без onclose, и
      // реконнект не планируется: закрываем сами, дальше отработает onclose.
      this.ws.onerror = () => { try { this.ws && this.ws.close(); } catch (e) {} };
      this.ws.onmessage = (e) => {
        // Сообщение, успевшее прийти в уже замещённый сокет (смена чата), —
        // про прежний чат: в открытый ход его пускать нельзя.
        if (gen !== this._wsGen) return;
        this._hbPending = false;   // любое сообщение — признак живого соединения
        const data = JSON.parse(e.data);
        if (data && data.type === "pong") return;  // служебный ответ, в ленту не идёт
        this.onWsEvent(data, "ws");
      };
    },

    // ---------- Живучесть соединения ----------
    // Пауза в переписке — норма: люди читают ответ по несколько минут. Но
    // молчащий сокет закрывают промежуточные прокси, мобильные операторы и
    // энергосбережение телефона через 30-60 секунд тишины, и выглядело это как
    // «постоянный реконнект на ровном месте». Пинг раз в 25 секунд держит канал.
    _startHeartbeat() {
      this._stopHeartbeat();
      this._hbPending = false;
      this._hbTimer = setInterval(() => {
        const ws = this.ws;
        if (!ws || ws.readyState !== 1) return;
        // На прошлый пинг не ответили — канал мёртв, хотя браузер этого ещё не
        // заметил (полуоткрытый TCP). Закрываем сами, чтобы сработал реконнект.
        if (this._hbPending) {
          this._hbPending = false;
          try { ws.close(); } catch (e) {}
          return;
        }
        this._hbPending = true;
        try { ws.send(JSON.stringify({ type: "ping" })); } catch (e) {}
      }, 25000);
    },
    _stopHeartbeat() {
      if (this._hbTimer) { clearInterval(this._hbTimer); this._hbTimer = null; }
      this._hbPending = false;
    },
    // Возвращение к вкладке, восстановление сети, фокус окна — это момент, когда
    // человек СМОТРИТ на приложение и ждёт, что оно работает. Ждать бэкофф здесь
    // нельзя: на телефоне таймеры в фоне заморожены, поэтому запланированный
    // реконнект мог не сработать вовсе, и связь не поднималась до перезагрузки.
    _bindWake() {
      if (this._wakeBound) return;
      this._wakeBound = true;
      const wake = () => {
        if (document.visibilityState !== "visible") return;
        if (!this.sessionId) return;
        if (this.ws && this.ws.readyState === 1) return;   // уже живы
        if (this.ws && this.ws.readyState === 0) return;   // подключаемся прямо сейчас
        this._wsRetry = 0;                                  // человек вернулся — не томим
        if (this._wsReconnectTimer) {
          clearTimeout(this._wsReconnectTimer);
          this._wsReconnectTimer = null;
        }
        this.connectWs();
      };
      document.addEventListener("visibilitychange", wake);
      window.addEventListener("online", wake);
      window.addEventListener("focus", wake);
    },
    // ---------- Ход: начало, сверка с сервером, конец ----------
    _newClientId() {
      return Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
    },
    // Таймеры хода: ожидание accepted, проверка после «Стоп», пауза перед
    // завершением по шине. Все живут, только пока жив ход, — снимаем разом.
    _clearTurnTimers() {
      for (const k of ["_acceptTimer", "_stopTimer", "_finishGrace"]) {
        if (this[k]) { clearTimeout(this[k]); this[k] = null; }
      }
    },
    // Множества обработанных job_id. Обычные поля с «_» — не реактивные; держим
    // последние 300 id, старейшие выбрасываем (Set хранит порядок вставки).
    _jobSet(name) {
      if (!this[name]) this[name] = new Set();
      return this[name];
    },
    _jobMark(name, jid) {
      const s = this._jobSet(name);
      if (s.has(jid)) return false;
      s.add(jid);
      if (s.size > 300) s.delete(s.values().next().value);
      return true;
    },
    _isDone(jid) { return !!jid && this._jobSet("_doneJobs").has(jid); },
    // Начать ход в открытом чате. Возвращает client_id: им сервер подтвердит приём.
    _beginTurn(streamKind) {
      this._clearTurnTimers();
      this._turnRestoreAtts = null;
      this.chatError = "";
      this.currentReply = "";
      this.currentThought = "";
      this.liveBubbles = [];
      this.currentJobId = null;
      this.turnSid = this.sessionId;
      this.turnKind = "";
      this.turnStage = "preparing";
      this.turnStartedAt = Date.now();
      this.turnNow = Date.now();
      this.turnClientId = this._newClientId();
      this._turnAccepted = false;
      this._turnFailed = false;
      this._userStopped = false;
      this._lastTokSeq = 0;
      this._turnSendText = "";
      this._turnHttp = false;
      this._turnSig = this._replySig();
      this.streamKind = streamKind || "";
      this.streaming = true;
      this._lastEvtAt = Date.now();
      return this.turnClientId;
    },
    // Подпись последнего ответа ассистента: id, число свайпов, длина текста.
    // По ней finishStream понимает, что ответ правда появился (новое сообщение,
    // новый свайп перегенерации, дописанный «Продолжить»), а не просто пришёл
    // «done»: раньше «✅ Ответ получен» звучал и тогда, когда ответа не было.
    _replySig() {
      for (let i = this.messages.length - 1; i >= 0; i--) {
        const m = this.messages[i];
        if (m.role === "assistant" && typeof m.id === "number") {
          return m.id + ":" + (m.swipes || []).length + ":" + (m.content || "").length;
        }
      }
      return "";
    },
    // Активный ход чата на сервере. Возвращает { job } (job = null — хода нет)
    // либо undefined: сервер старый (маршрута нет — 404 «Not Found») или
    // спросить не вышло. На undefined вызывающий ведёт себя по-старому.
    async _fetchActiveJob(sid) {
      if (!sid || this._activeJobApi === false) return undefined;
      try {
        const r = await this.api("/sessions/" + sid + "/active_job");
        this._activeJobApi = true;
        return { job: (r && r.job) || null };
      } catch (e) {
        // «Чата нет» на новом сервере — тоже 404, но с другим текстом: старым
        // сервер считаем, только если маршрут не ответил ни разу.
        if (e.status === 404 && e.message === "Not Found" && this._activeJobApi !== true) this._activeJobApi = false;
        return undefined;
      }
    },
    // Стадия и время хода из status / active_job. Время берём раннее из двух:
    // своё (с момента нажатия) включает подготовку запроса, серверное — нужно
    // после F5, когда своего начала у страницы нет.
    _applyStatus(ev) {
      if (ev.stage && ev.stage !== "done") this.turnStage = ev.stage;
      const el = Number(ev.elapsed);
      if (ev.elapsed != null && Number.isFinite(el)) {
        const at = Date.now() - Math.max(0, el) * 1000;
        this.turnStartedAt = this.turnStartedAt ? Math.min(this.turnStartedAt, at) : at;
      }
    },
    // Показать в открытом чате ход, который уже идёт на сервере (F5 посреди
    // ответа, возврат в чат, ход из соседней вкладки или Telegram).
    _adoptJob(sid, job) {
      if (!job || !job.job_id || sid !== this.sessionId || this._isDone(job.job_id)) return;
      if (this.streaming) {
        // Свой ход уже на экране — дополняем то, чего не знали.
        if (!this.currentJobId) this.currentJobId = job.job_id;
        if (this.currentJobId === job.job_id) this._applyStatus(job);
        return;
      }
      this._clearTurnTimers();
      this.currentReply = "";
      this.currentThought = "";
      this.liveBubbles = [];
      this.chatError = "";
      this.currentJobId = job.job_id;
      this.turnSid = sid;
      this.turnKind = job.kind || "";
      this.turnStage = job.stage && job.stage !== "done" ? job.stage : "waiting";
      this.turnStartedAt = Date.now() - Math.max(0, Number(job.elapsed) || 0) * 1000;
      this.turnNow = Date.now();
      this.turnClientId = "";
      this._turnAccepted = true;
      this._turnFailed = false;
      this._userStopped = false;
      this._lastTokSeq = 0;
      this._turnSendText = "";
      this._turnHttp = false;
      this._turnSig = this._replySig();
      // «Дописать» умеет только ответ на реплику пользователя (send/retry):
      // граница хода — эта реплика, как в retryGeneration.
      const last = this.messages[this.messages.length - 1];
      const hanging = (job.kind === "send" || job.kind === "retry") && !this.currentIsGroup
        && last && last.role === "user" && typeof last.id === "number";
      this.streamKind = hanging ? job.kind : "";
      if (hanging) { this._turnFloor = last.id - 1; this._turnText = last.content || ""; }
      this.processingChats[sid] = { job_id: job.job_id, kind: job.kind || "", stage: this.turnStage };
      this.streaming = true;
      this._lastEvtAt = Date.now();
    },
    // Спросить сервер про ход чата и привести экран к ответу.
    async _syncActiveJob(sid) {
      const r = await this._fetchActiveJob(sid);
      if (!r || sid !== this.sessionId) return r;
      if (r.job) this._adoptJob(sid, r.job);
      else if (!this.streaming) delete this.processingChats[sid];
      return r;
    },
    // Сокет (пере)подключился. Новый сервер сам пришлёт job resumed, если ход
    // идёт, — здесь ловим обратный случай: ход закончился, пока связи не было,
    // и его «done» ушёл в мёртвый сокет.
    async _onWsOpen(sid) {
      if (sid !== this.sessionId) return;
      // openSession только что спросил сам — второй запрос подряд не нужен.
      if (this._ajOpenAt && this._ajOpenAt.sid === sid && Date.now() - this._ajOpenAt.at < 3000) return;
      const jid = this.currentJobId;
      const r = await this._syncActiveJob(sid);
      if (!r || r.job || sid !== this.sessionId || !this.streaming) return;
      // Хода нет. Если id был известен — он завершился без нас: перечитываем
      // ленту. Без id ход мог ещё не стартовать (сервер готовит запрос) — это
      // решит сторож.
      if (jid && this.currentJobId === jid) this.finishStream(jid);
    },
    // Ждём подтверждения приёма (accepted). Молчание 10 с при живом сокете —
    // реплика, скорее всего, не дошла: раньше «печатает…» висело до сторожа,
    // а потом звучал ложный «Ответ получен», и текст пропадал.
    _armAccept(clientId) {
      if (this._acceptTimer) clearTimeout(this._acceptTimer);
      this._acceptTimer = setTimeout(() => this._acceptTimeout(clientId), 10000);
    },
    async _acceptTimeout(clientId) {
      this._acceptTimer = null;
      const pending = () => this.streaming && this.turnClientId === clientId
        && !this._turnAccepted && !this.currentJobId;
      if (!pending()) return;
      // Старый сервер accepted не шлёт — для него молчание ничего не значит.
      if (this._activeJobApi !== true) return;
      // Сокет умер — это забота реконнекта: onopen сверится с сервером.
      if (!this.ws || this.ws.readyState !== 1) return;
      const sid = this.sessionId;
      const r = await this._fetchActiveJob(sid);
      if (!pending() || sid !== this.sessionId) return;
      if (r && r.job) {
        // Подтверждение потерялось, а ход идёт — переподключаемся: сокет при
        // подключении сам подпишется на ход чата.
        this.currentJobId = r.job.job_id;
        this._turnAccepted = true;
        this._applyStatus(r.job);
        this.connectWs();
        return;
      }
      this.showToast("⚠ Сервер не подтвердил отправку. Если реплика не сохранилась, её текст вернётся в поле ввода");
      this._turnFailed = true;
      this.finishStream();
    },
    onWsEvent(ev, src) {
      if (!ev || !ev.type) return;
      this._lastEvtAt = Date.now(); // метка для сторожа зависшего стриминга
      const t = ev.type;
      if (t === "accepted") {
        if (ev.client_id && ev.client_id === this.turnClientId) {
          this._turnAccepted = true;
          if (this._acceptTimer) { clearTimeout(this._acceptTimer); this._acceptTimer = null; }
        }
        return;
      }
      if (t === "busy") return this._onBusy(ev);
      if (t === "job") return this._onJob(ev, src);
      if (t === "posted") return this._onPosted(ev);
      // Реплика, отправленная во время ответа (sendSide): у неё свой client_id,
      // ход на экране она не трогает. Сбой — возвращаем текст в поле.
      if (ev.client_id && this._sideSends && this._sideSends[ev.client_id]) {
        const side = this._sideSends[ev.client_id];
        if (t === "error" || t === "done") {
          delete this._sideSends[ev.client_id];
          const i = this.messages.findIndex((x) => x.id === "tmp:" + ev.client_id);
          if (i >= 0) this.messages.splice(i, 1);
          if (!this.input.trim()) this.input = side.content;
          this.showToast("Не удалось отправить: " + (ev.content || "ошибка сервера"));
        }
        return;
      }
      // Чужие события не трогают ход на экране. Раньше любое «done» (из WS, из
      // SSE сторожа, запоздалое от прошлого хода) гасило то, что идёт сейчас, —
      // например, новый ответ после «Дописать».
      if (ev.job_id) {
        if (this._isDone(ev.job_id)) return;          // этот ход уже закрыт
        if (!this.streaming) return;                   // хода на экране нет
        if (this.currentJobId && ev.job_id !== this.currentJobId) return;
        if (!this.currentJobId) this.currentJobId = ev.job_id;
      } else if (ev.client_id && ev.client_id !== this.turnClientId) {
        return;                                        // ответ на чужую отправку
      }
      // Нейросеть подала признаки жизни — плашка «обрабатывает файл» больше не нужна.
      if (t === "token" || t === "thought" || t === "done" || t === "error") {
        this.processingNote = false;
      }
      if (t === "status") {
        this._applyStatus(ev);
      } else if (t === "waiting") {
        // Пауза между ответами персонажей в группе (защита от 429).
        this.groupWaiting = Math.round(ev.seconds || 0);
      } else if (t === "speaker") {
        // Групповой чат: начинается реплика нового персонажа.
        this.groupWaiting = 0;
        this.turnStage = "streaming";
        this.liveBubbles.push({ name: ev.name, content: "" });
        this._followStream();
      } else if (t === "token") {
        if (ev.seq) this._lastTokSeq = ev.seq;
        if (this.turnStage !== "saving") this.turnStage = "streaming";
        if (this.liveBubbles.length) this.liveBubbles[this.liveBubbles.length - 1].content += ev.content;
        else this.currentReply += ev.content;
        this._followStream();
      } else if (t === "thought") {
        // Размышления модели: копятся отдельно от ответа, показываются свёрнуто.
        if (this.turnStage === "preparing" || this.turnStage === "waiting") this.turnStage = "thinking";
        this.currentThought += ev.content;
      } else if (t === "speaker_done") {
        // ничего: пузырь остаётся на экране до перечитки истории
      } else if (t === "fallback") {
        if (!this._firstSeen(ev)) return;
        // Основная модель не ответила — сервер повторяет ход запасной.
        // Частичный текст основной сбрасываем: ответ придёт с чистого листа.
        // Но повтор подписчику (F5, реконнект) шлёт накопленный текст запасной
        // РАНЬШЕ этого события: если fallback старше уже пришедшего текста, он
        // про прошлое — текст не трогаем.
        const stale = ev.seq && this._lastTokSeq && ev.seq < this._lastTokSeq;
        if (!stale) {
          this.currentReply = "";
          this.currentThought = "";
          this.liveBubbles = [];
        }
        this.showToast(ev.retry
          ? "⚠ Провайдер оборвал ответ (сервис перегружен) — повторяю ещё раз"
          : "⚠ Основная модель не ответила — пробую запасную: " + (ev.model || ""));
      } else if (t === "notice") {
        if (!this._firstSeen(ev)) return;
        // Сервер облегчил запрос (например, повторил без файлов истории) — говорим, что и почему.
        this.showToast("⚠ " + (ev.content || ""));
      } else if (t === "done") {
        this.finishStream(ev.job_id || this.currentJobId);
      } else if (t === "error") {
        // Ошибку НЕ прячем — показываем баннером, чтобы было видно причину.
        this.chatError = ev.content || "неизвестная ошибка";
        // Новый сервер после error ещё сохраняет частичный ответ и досылает
        // done — ход закроет он. Старый (событие без job_id и client_id) done
        // после ошибки не шлёт: для него ошибка и есть конец хода.
        if (!ev.job_id && !ev.client_id) this.finishStream();
      }
    },
    // Служебные события, которые сервер повторяет позднему подписчику (notice,
    // fallback): показываем один раз на job_id+seq, иначе каждый реконнект
    // заново выбрасывал бы тот же тост.
    _firstSeen(ev) {
      if (!ev.job_id || !ev.seq) return true;
      return this._jobMark("_seenEvents", ev.job_id + ":" + ev.seq);
    },
    // Общий чат: реплика опубликована (2.27.0). Ответ персонажа — отдельным
    // «job» следом, в очереди или не нужен вовсе (реплика людям).
    _onPosted(ev) {
      const sid = this.sessionId;
      if (ev.client_id && ev.client_id === this.turnClientId && (!ev.job_id || ev.queued)) this._turnPosted = true;
      if (ev.client_id && this._sideSends) delete this._sideSends[ev.client_id];
      this._pullNewMessages(sid).catch(() => {});
      if (ev.queued) this.showToast("🕒 Ответ на реплику — следом за текущим");
    },
    _onJob(ev, src) {
      // Сокет подхватил ход, за которым шёл SSE (реконнект во время HTTP-хода):
      // дальше события идут по сокету, SSE закрываем — иначе токены задвоятся.
      if (src !== "sse" && this._sse) { try { this._sse.close(); } catch (e) {} this._sse = null; }
      if (!ev.job_id || this._isDone(ev.job_id)) return;
      if (ev.resumed) {
        // Сервер подписал сокет на уже идущий ход и сейчас повторит накопленное
        // одним куском — то, что уже на экране, сбрасываем (иначе задвоится).
        if (!this.streaming) this._adoptJob(this.sessionId, { job_id: ev.job_id, kind: ev.kind, stage: "waiting", elapsed: 0 });
        else this.currentJobId = ev.job_id;
        if (ev.kind) this.turnKind = ev.kind;
        this.currentReply = "";
        this.currentThought = "";
        this.liveBubbles = [];
        return;
      }
      // Ход, который человек уже остановил, пока сервер готовил запрос (WS-стоп
      // пришёл раньше, чем ход появился): отменяем его по id, как только он есть.
      if (ev.client_id && ev.client_id === this._stoppedClientId && ev.client_id !== this.turnClientId) {
        this.api("/jobs/" + ev.job_id + "/cancel", { method: "POST" }).catch(() => {});
        return;
      }
      if (ev.client_id && this.turnClientId && ev.client_id !== this.turnClientId) return;
      if (!this.streaming) return;
      this.currentJobId = ev.job_id;
      if (ev.kind) this.turnKind = ev.kind;
      this._turnAccepted = true;
      if (this._acceptTimer) { clearTimeout(this._acceptTimer); this._acceptTimer = null; }
      // Ход запущен — запрос собран, дальше ждём модель (старый сервер status не шлёт).
      if (this.turnStage === "preparing") this.turnStage = "waiting";
      // «job» сервер шлёт ПОСЛЕ того, как сохранил реплику пользователя (или
      // начал перегенерацию). Это первый момент, когда чат честно поднимается
      // в списке: ждать «done» значило бы держать его на старом месте всю
      // генерацию, а длинный ответ идёт минуту.
      this.notifyChatListChanged(this.sessionId);
    },
    // Сервер не стал запускать второй ход: в чате уже идёт ответ (соседняя
    // вкладка, Telegram, ответ после F5). На тот ход он уже подписал сокет —
    // показываем его. Своя реплика не сохранена: возвращаем текст в поле ввода.
    _onBusy(ev) {
      if (ev.client_id && this.turnClientId && ev.client_id !== this.turnClientId) return;
      this._clearTurnTimers();
      const text = this._turnSendText;
      this._turnSendText = "";
      this.messages = this.messages.filter((m) => m.id !== "tmp");
      if (text && !this.input.trim()) this.input = text;
      this.currentReply = "";
      this.currentThought = "";
      this.liveBubbles = [];
      this.currentJobId = ev.job_id || null;
      this.turnKind = ev.kind || "";
      this.turnStage = "waiting";
      this.turnSid = this.sessionId;
      this.streamKind = "";
      this._turnAccepted = true;
      this._turnSig = this._replySig();
      if (!this.streaming) this.streaming = true;
      this.showToast(text
        ? "В этом чате уже идёт ответ — показываю его. Ваш текст вернулся в поле ввода"
        : "В этом чате уже идёт ответ — показываю его");
    },
    // Конец хода. Идемпотентен: второй «done» того же хода (сокет и SSE, шина,
    // сторож, проверка после «Стоп») ничего не делает — раньше каждый вызов
    // заново перечитывал ленту и выбрасывал второй тост.
    async finishStream(jobId) {
      if (!this.streaming) return;
      const jid = (typeof jobId === "string" && jobId) || this.currentJobId;
      if (jid) this._jobMark("_doneJobs", jid);
      this._clearTurnTimers();
      if (this._sse) { try { this._sse.close(); } catch (e) {} this._sse = null; }
      const stopped = this._userStopped;
      const failed = this._turnFailed;
      this._userStopped = false;
      this._turnFailed = false;
      const append = this._appendText;
      this._appendText = null;
      const sig = this._turnSig;
      const restore = this._turnSendText;
      this._turnSendText = "";
      const backAtts = this._turnRestoreAtts;   // файлы реплики после отказа 5xx (см. _onHttpTurnFailed)
      this._turnRestoreAtts = null;
      const floor = this._turnFloor || 0;
      this._genSeq = (this._genSeq || 0) + 1;   // ответ закончился (см. stop)
      this.streamKind = "";
      this.streaming = false;
      this.currentJobId = null;
      this.turnSid = null;
      this.turnStage = "";
      this.turnClientId = "";
      this.processingNote = false;
      this.groupWaiting = 0;
      // Сервер — источник истины: перечитываем сообщения (там уже новый ответ/свайп).
      const sid = this.sessionId;
      // Только свой ход: в общем чате следом мог начаться чужой (или ответ из
      // очереди) — о нём шина уже сказала, и его покажем ниже (2.27.0).
      const pc = sid ? this.processingChats[sid] : null;
      if (pc && (!pc.job_id || !jid || pc.job_id === jid || this._isDone(pc.job_id))) delete this.processingChats[sid];
      const posted = this._turnPosted;
      this._turnPosted = false;
      // Сбой перечитки не должен обрывать конец хода: раньше исключение здесь
      // пропускало обновление списка, звук и тост.
      try { await this.loadMessages(); } catch (e) {}
      // Ответ разобран на сервере — открытая «Хроника» перечитает состояние.
      this.horaeTick += 1;
      this._horaeRecheck();
      // Новая реплика двигает чат вверх (среди своих: пины не перепрыгивает)
      // и меняет превью в сайдбаре. Ошибка и остановка приходят сюда же, и
      // список нужен и им: реплика пользователя уже сохранена.
      this.notifyChatListChanged(this.sessionId);
      this.currentReply = "";
      this.currentThought = "";
      this.liveBubbles = [];
      // «Дописать»: остановленный ответ убираем, текст дописываем к реплике и
      // запускаем ответ заново — без звука и плашки, ответа ещё нет. Пока
      // перечитывали, открыли другой чат — правка ушла бы в него: текст
      // возвращаем в поле ввода.
      if (append && this.sessionId !== sid) { this._draftAppendAway(sid, append); return; }
      if (append) return this._applyAppend(append);
      if (this.sessionId !== sid) return;
      // Реплика так и не сохранилась (ход не стартовал, сервер не подтвердил,
      // остановили до сохранения) — текст возвращаем в поле ввода, а не теряем.
      const unsaved = !this.messages.some((m) => m.role === "user" && typeof m.id === "number" && m.id > floor);
      if (restore && !this.input.trim() && unsaved) {
        this.input = restore;
      }
      // Файлы реплики, отказ по которой мог прийти и после сохранения (5xx):
      // возвращаем, только если реплики в чате правда нет.
      if (backAtts && unsaved) this._restoreTurnAtts(backAtts.pend, backAtts.bigFiles);
      // «Ответ получен» — только если ответ правда появился: новый последний
      // ответ ассистента, ход не остановлен и без ошибки.
      const last = this.messages[this.messages.length - 1];
      const fresh = !!last && last.role === "assistant" && this._replySig() !== sig;
      const answered = fresh && !this.chatError && !stopped && !failed;
      this.liveStatus = answered ? "Ответ получен"
        : this.chatError ? "Ошибка генерации: " + this.chatError
        : posted ? "Сообщение отправлено"
        : stopped ? "Ответ остановлен" : "Ответ не получен";
      // В чате уже идёт другой ход (собеседник, ответ из очереди) — показываем его.
      const next = this.processingChats[sid];
      if (next && next.job_id && !this._isDone(next.job_id)) this._followForeignJob(sid, next);
      if (!answered) return;
      // Вкладка в фоне: тост никто не увидит — нужен заголовок и системное
      // уведомление (то же, что для других чатов; по job_id без дублей с шиной).
      if (document.hidden) { this._notifyReply(sid, { job_id: jid, ok: true }); return; }
      if (this.soundOn) this.playChime();
      this.showToast("✅ Ответ получен", () => this._scrollToLastReply());
    },
    // Дописать к запросу, пока модель отвечает: Enter во время генерации.
    // Идущий ответ останавливается (дальше токены не тратятся), а когда
    // остановка дойдёт (finishStream), _applyAppend прибавит текст к вашей
    // реплике и запустит ответ заново. Файлы так не дописать — только текст.
    appendToRequest() {
      const text = this.input.trim();
      if (!text || !this.canAppend) return;
      if (this.pendingAttachments.length) {
        this.showToast("Файлы к идущему запросу не дописать — дождитесь ответа или остановите его");
        return;
      }
      this.input = "";
      this.resetComposerHeight();
      // Второй Enter до остановки — дописываем оба куска.
      this._appendText = this._appendText ? this._appendText + "\n\n" + text : text;
      if (!this._userStopped) this.stop();
    },
    async _applyAppend(text) {
      const floor = this._turnFloor || 0;
      const own = this.messages.filter((m) => typeof m.id === "number" && m.id > floor);
      const user = own.filter((m) => m.role === "user").pop();
      try {
        if (!user) {
          // Реплика не успела сохраниться до остановки — отправляем всё заново.
          this.input = ((this._turnText || "") + "\n\n" + text).trim();
          return await this.send();
        }
        // Недописанный ответ отвечал на неполный запрос — убираем его.
        for (const m of own.filter((x) => x.role === "assistant" && x.id > user.id)) {
          await this.api("/messages/" + m.id, { method: "DELETE" });
        }
        const merged = (user.content || "").replace(/\s+$/, "") + "\n\n" + text;
        await this.api("/messages/" + user.id, { method: "PATCH", body: JSON.stringify({ content: merged }) });
        await this.loadMessages();
        this.retryGeneration();
      } catch (e) {
        this.chatError = "Не удалось дописать запрос: " + e.message;
        this.input = text;
        await this.loadMessages();
      }
    },
    // За ответом во время генерации — только если «Следовать за ответом»
    // включено И вы у нижнего края. Отмотали вверх читать — экран не дёргается.
    _followStream() {
      if (!this.streamFollow) return;
      const el = this.$refs.messages;
      if (el && el.scrollHeight - el.scrollTop - el.clientHeight < 160) this.scrollDown();
    },
    // Клик по «Ответ получен»: к началу последнего ответа, а не в самый низ —
    // длинный ответ читают сверху.
    _scrollToLastReply() {
      this.$nextTick(() => {
        const box = this.$refs.messages;
        if (!box) return;
        const all = box.querySelectorAll(".msg.assistant");
        const el = all[all.length - 1];
        if (el) box.scrollTo({ top: el.offsetTop - box.offsetTop - 8, behavior: "smooth" });
        else this.scrollToBottom();
      });
    },
    playChime() {
      try {
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const o = ctx.createOscillator();
        const g = ctx.createGain();
        o.connect(g); g.connect(ctx.destination);
        o.type = "sine"; o.frequency.value = 660;
        g.gain.setValueAtTime(0.0001, ctx.currentTime);
        g.gain.exponentialRampToValueAtTime(0.18, ctx.currentTime + 0.02);
        g.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.4);
        o.start(); o.stop(ctx.currentTime + 0.4);
        o.onended = () => ctx.close();
      } catch (e) {}
    },
    // Следить за ходом по SSE: HTTP-отправка с файлами (сокет на неё не
    // подписан), чужой ход открытого чата, старый сервер после обрыва сокета.
    resumeSSE(jobId) {
      if (this._sse) { try { this._sse.close(); } catch (e) {} this._sse = null; }
      // SSE отдаёт НАКОПЛЕННЫЙ буфер целиком — сбрасываем live-текст,
      // иначе уже полученные по WS токены задвоятся на экране.
      this.currentReply = "";
      this.currentThought = "";
      this.liveBubbles = [];
      const q = this._sseQuery();
      const es = (this._sse = new EventSource("/sse/job/" + jobId + (q ? "?" + q : "")));
      es.onmessage = (e) => {
        if (this._sse !== es) { try { es.close(); } catch (_) {} return; }
        let ev; try { ev = JSON.parse(e.data); } catch (_) { return; }
        this.onWsEvent(ev, "sse");
        // Новый сервер после error досылает done — закрываемся по done (или по
        // error старого сервера: у него done после ошибки нет).
        if (ev.type === "done" || (ev.type === "error" && !ev.job_id)) {
          try { es.close(); } catch (_) {}
          if (this._sse === es) this._sse = null;
        }
      };
      es.onerror = async () => {
        try { es.close(); } catch (e) {}
        if (this._sse !== es) return;
        this._sse = null;
        if (!this.streaming || this.currentJobId !== jobId) return;
        // Раньше любой сбой потока гасил ход, хотя сервер мог ещё отвечать.
        // Теперь спрашиваем: ход жив — переподписываемся, нет — ответ уже в базе.
        const sid = this.sessionId;
        const r = await this._fetchActiveJob(sid);
        if (!this.streaming || this.currentJobId !== jobId || sid !== this.sessionId) return;
        if (r && r.job && r.job.job_id === jobId) {
          // Живой сокет при переподключении сам подпишется на ход чата.
          if (this.ws && this.ws.readyState === 1) { this.connectWs(); return; }
          setTimeout(() => {
            if (this.streaming && this.currentJobId === jobId && !this._sse) this.resumeSSE(jobId);
          }, 3000);
          return;
        }
        this.finishStream(jobId);
      };
    },
    // Авторесайз поля ввода под содержимое (до max-height из CSS, дальше — скролл).
    autoGrow(e) {
      const el = (e && e.target) || this.$refs.composer;
      if (!el) return;
      el.style.height = "auto";
      el.style.height = Math.min(el.scrollHeight, 200) + "px";
      this._syncComposerH();   // панель навигации висит над композером
    },
    resetComposerHeight() {
      this.$nextTick(() => { if (this.$refs.composer) this.$refs.composer.style.height = "auto"; });
    },
    // Жёсткий обработчик Enter: десктоп — отправка, Shift+Enter — перенос;
    // тач-устройства — Enter ВСЕГДА перенос (отправка только кнопкой).
    onComposerKeydown(e) {
      if (e.key !== "Enter" || e.isComposing) return;  // не мешаем IME
      if (e.shiftKey || this.isTouch) return;          // перенос строки
      e.preventDefault();
      this.submitComposer();
    },
    // Единственная точка отправки: и кнопка, и Enter зовут её. Пока действие
    // выбиралось в двух местах (цепочка v-else-if в шаблоне и if-цепочка в
    // обработчике Enter), они могли разойтись между собой.
    submitComposer() {
      if (this.streaming && this.isMessengerChat && this.composerMode === "text") return this.sendSide();
      if (this.streaming) return this.appendToRequest();
      if (this.composerMode === "canvasCmd") return this.applyCanvasCmd();
      if (this.composerMode === "art") return this.sendArt();
      return this.send();
    },
    // Надпись на кнопке отправки берётся из того же режима, что и действие.
    submitLabel() {
      if (this.waitingFiles) return "⏳ файлы…";
      if (this.composerMode === "canvasCmd") return "✨ Применить";
      if (this.composerMode === "canvasGen") return this.canvasGenerating ? "⏳…" : "📄 Создать";
      if (this.composerMode === "art") return "🎨 Сгенерировать";
      return "Отправить";
    },
    // Единый инпут в режиме команды Канвасу: применяем введённое как инструкцию ИИ
    // (к выделенному фрагменту, если он есть, иначе ко всему документу).
    async applyCanvasCmd() {
      const cmd = this.input.trim();
      if (!cmd || !this.canvas) return;
      this.input = "";
      this.resetComposerHeight();
      this.composerMode = "text";
      await this.reviseCanvas(cmd);
    },
    // Общий чат, а персонаж сейчас отвечает (себе или другому): реплика не ждёт —
    // уходит сразу, как в мессенджере (2.27.0). Персонажу — он ответит следом.
    sendSide() {
      const content = this.input.trim();
      if (!content || !this.connected || this.switchingChat) return;
      if (this.pendingAttachments.length) {
        this.showToast("Файлы отправятся, когда закончится ответ — пока можно написать текстом");
        return;
      }
      const clientId = this._newClientId();
      (this._sideSends || (this._sideSends = {}))[clientId] = { content };
      this.messages.push({ id: "tmp:" + clientId, role: "user", content, attachments: [], swipes: [content],
        active_swipe: 0, created_at: new Date().toISOString(),
        author: this.currentUserObj ? { id: this.currentUserObj.id, name: this.currentUserObj.username } : null });
      this._wsSend({ type: "user_message", content, params: this.turnParams(), client_id: clientId, side: true,
        reply_to_message_id: this.replyToId || null,
        address: this.sendAddress === "auto" ? null : this.sendAddress });
      this.input = "";
      this.replyToId = null;
      this.resetComposerHeight();
      this.$nextTick(() => this.scrollDown());
    },
    async setReplyMode(mode) {
      const row = this.chatRow;
      if (!row || this.sharedView) return;
      try {
        await this.api("/sessions/" + this.sessionId, { method: "PATCH", body: JSON.stringify({ reply_mode: mode }) });
        row.reply_mode = mode;
        this.showToast(mode === "always" ? "Персонаж отвечает на каждую реплику" : "Персонаж отвечает на обращения к нему");
      } catch (e) {
        this.showToast("Не удалось сменить режим: " + (e.message || e));
      }
    },
    cycleSendAddress() {
      const order = ["auto", "ai", "people"];
      this.sendAddress = order[(order.indexOf(this.sendAddress) + 1) % order.length];
    },
    // «Позвать персонажа» на реплику, которую отнесли людям.
    callCharacter(m) {
      if (!this.connected || this.streaming || !m || typeof m.id !== "number") return;
      const clientId = this._beginTurn("send");
      m.address = "ai";
      this._wsSend({ type: "answer", message_id: m.id, params: this.params, client_id: clientId });
      this._armAccept(clientId);
    },
    async send() {
      let content = this.input.trim();
      if ((!content && this.pendingAttachments.length === 0) || !this.connected || this.streaming) return;
      if (this.switchingChat) return;   // сокет ещё от прежнего чата (см. openSession)
      // Чат, в котором нажали «Отправить»: пока дочитываются файлы, человек мог
      // перейти в другой — тогда не отправляем (текст и файлы остаются в поле).
      const sid = this.sessionId;
      // Канвасу нужны сами данные файлов; обычному сообщению — нет: файлы,
      // уже лежащие в черновике (и с другого устройства тоже), уходят ссылкой.
      const canvasPath = this.composerMode === "canvasGen" || !!(this.canvasOpen && this.canvas && content);
      if (canvasPath) this._hydrateDraftFiles();
      // Дожидаемся дочитывания ВСЕХ файлов сообщения, прежде чем отправлять — иначе
      // сообщение могло уйти без ещё не загруженного вложения (гонка с FileReader).
      if (this.attachmentsLoading) {
        this.waitingFiles = true;
        await this._awaitAttachments();
        this.waitingFiles = false;
        if (!this.connected || this.streaming) return; // состояние изменилось, пока ждали
        if (this.switchingChat || this.sessionId !== sid) return;
      }
      // Файл ещё грузится в черновик — ждём (на плашке видно сколько осталось):
      // догрузится и уйдёт ссылкой, а не второй загрузкой с телефона.
      if (this.pendingAttachments.some((a) => (!canvasPath && a.uploading)
          || (a.vault && (a.uploading || a.vaultStage === "gcs")))) {
        this.waitingFiles = true;
        await this._awaitDraftUploads();
        this.waitingFiles = false;
        if (!this.connected || this.streaming) return;
        if (this.switchingChat || this.sessionId !== sid) return;
      }
      // Пока ждали файлы, человек мог дописать текст — уходит то, что в поле сейчас.
      content = this.input.trim();
      this._dropBadAttachments(); // выкидываем не прочитавшиеся вложения
      if (!content && this.pendingAttachments.length === 0) return; // всё отвалилось
      // ===== Умная маршрутизация интентов для Canvas =====
      // Явный триггер «📄 Документ»: новый файл, ИЛИ правка открытого (если не «с нуля»).
      if (this.composerMode === "canvasGen") {
        const atts = this._cleanAtts(this.pendingAttachments);
        this.input = ""; this.pendingAttachments = []; this.composerMode = "text"; this.resetComposerHeight();
        if (this.canvasOpen && this.canvas && !this._isNewCanvasIntent(content)) this.editOpenCanvas(content);
        else this.canvasGenerate(content, atts);
        return;
      }
      // Канвас ОТКРЫТ и запрос контекстный: «новый …» → новый файл; правка → мутируем открытый.
      if (this.canvasOpen && this.canvas && content) {
        if (this._isNewCanvasIntent(content)) {
          const atts = this._cleanAtts(this.pendingAttachments);
          this.input = ""; this.pendingAttachments = []; this.resetComposerHeight();
          this.canvasGenerate(content, atts);
          return;
        }
        // Документ (2.40.0) правит модель чата инструментами canvas_* — точечно
        // по разделам, с иллюстрациями; правка целиком (canvas_edit) — для кода
        // и когда инструменты документов выключены.
        const viaTools = this.canvas.kind === "document" && (this.params.doc_tools || "auto") !== "off"
          && !this.currentIsGroup && !this.params.web_access;
        if (this._isEditIntent(content) && !viaTools) {
          this.input = ""; this.resetComposerHeight();
          this.editOpenCanvas(content);
          return;
        }
      }
      if (this.canvasOpen && this.canvas && this.canvas.id) {
        this.flushRich();
        await this.saveCanvas();   // модель видит документ таким, каким его видит человек
        // Пока сохраняли, человек мог уйти в другой чат или ход уже пошёл (двойная отправка).
        if (!this.connected || this.streaming || this.switchingChat || this.sessionId !== sid) return;
      }
      this.chatError = "";
      // Граница хода для «дописать»: всё, что сервер сохранит после неё, —
      // реплика этого хода и ответ на неё (см. _applyAppend).
      const known = this.messages.filter((m) => typeof m.id === "number");
      this._turnFloor = known.length ? known[known.length - 1].id : 0;
      this._turnText = content;
      const pend = this.pendingAttachments.slice();
      const attFiles = this._attFiles || {};
      const byRef = (a) => this._attByRef(a);
      // Файлы для multipart — только те, которых нет в черновике (больше лимита
      // черновика или его загрузка не удалась): их байты придётся слать сейчас.
      const bigList = pend.filter((a) => !byRef(a) && !a.data && attFiles[a.id]);
      // JSON-вложения по порядку: из черновика — ссылкой, остальные — data:URI.
      const attachments = pend.filter((a) => a.media_id || byRef(a) || a.data).map((a) => (a.media_id
        ? { type: a.type, mime: a.mime, name: a.name, media_id: a.media_id }
        : byRef(a)
        ? { type: a.type, mime: a.mime, name: a.name, draft_fid: a.draftFid }
        : { type: a.type, data: a.data, mime: a.mime, name: a.name }));
      // Ответ — только на сообщение ЭТОГО чата (выбор из другого чата не уходит).
      const replyTo = this.messages.some((m) => m.id === this.replyToId) ? this.replyToId : null;
      // Оптимистично показываем своё сообщение сразу; для больших файлов
      // в пузыре работает лёгкое превью (objectURL), а не base64.
      const displayAtts = pend.map((a) => ({
        type: a.type, mime: a.mime, name: a.name, size: a.size, data: a.data, preview: a.preview,
        media_id: a.media_id, duration_ms: a.duration_ms,
      }));
      this.messages.push({ id: "tmp", role: "user", content, attachments: displayAtts, swipes: [content], active_swipe: 0, created_at: new Date().toISOString(),
        author: this.currentUserObj ? { id: this.currentUserObj.id, name: this.currentUserObj.username } : null });
      const clientId = this._beginTurn(this.currentIsGroup ? "" : "send");
      // HTTP-ход (файлы): до ответа сервера job_id нет, а WS-стоп отменил бы
      // ход ЧАТА — возможно, чужой (соседняя вкладка). См. stop().
      this._turnHttp = bigList.length > 0 || attachments.length > 0;
      // Текст реплики — на случай, если она не сохранится (сервер не подтвердил,
      // ход не стартовал, «в чате уже идёт ответ»): finishStream вернёт его в поле.
      this._turnSendText = content;
      const sentRaw = this.input;
      this.input = "";
      this.pendingAttachments = [];
      this.replyToId = null;
      // Из какой версии черновика ушла реплика: сервер, приняв её, уберёт из
      // черновика ровно отправленное.
      const draftInfo = this._draftSent(pend, sentRaw);
      // Общий чат: кому реплика (null — решит сервер).
      const addr = this.isMessengerChat && this.sendAddress !== "auto" ? this.sendAddress : null;
      this.resetComposerHeight();
      if (this.sendScroll) this.scrollDown();
      if (bigList.length) {
        // БОЛЬШИЕ файлы: multipart — браузер шлёт байты прямо с диска (без
        // base64 в памяти), сервер сам кодирует. Прогресс загрузки — тот же XHR.
        const metas = [];
        let fi = 0;
        for (const a of pend) {
          if (a.media_id) metas.push({ type: a.type, mime: a.mime, name: a.name, media_id: a.media_id });
          else if (byRef(a)) metas.push({ type: a.type, mime: a.mime, name: a.name, draft_fid: a.draftFid });
          else if (a.data) metas.push({ type: a.type, data: a.data, mime: a.mime, name: a.name });
          else metas.push({ type: a.type, mime: a.mime, name: a.name, file_index: fi++ });
        }
        const fd = new FormData();
        fd.append("payload", JSON.stringify({
          content, attachments: metas, params: this.turnParams(), reply_to_message_id: replyTo, ...draftInfo,
          address: addr,
        }));
        // Файлы из очереди убираем, но держим под рукой: на 409 («в чате уже
        // идёт ответ») реплика не сохранена, и вложения возвращаются в поле.
        const bigFiles = {};
        for (const a of bigList) { fd.append("files", attFiles[a.id], a.name || "file"); bigFiles[a.id] = attFiles[a.id]; }
        for (const a of bigList) delete attFiles[a.id];
        this._postWithProgress("/sessions/" + sid + "/send_form", fd)
          .then((r) => { this._draftSendSettled(pend, !!(r && (r.job_id || r.posted)), sid); this._onHttpTurnStarted(sid, clientId, r); })
          .catch((e) => { this._draftSendSettled(pend, false, sid); this._onHttpTurnFailed(sid, clientId, e, "Не удалось отправить файл: ", { content, pend, bigFiles }); });
      } else if (attachments.length) {
        // Вложения (особенно аудио/видео) не влезают в WebSocket-кадр (~16 МБ) —
        // отправляем ход по HTTP с ПРОГРЕССОМ загрузки, ответ слушаем по SSE.
        this._postWithProgress("/sessions/" + sid + "/send", {
          content, attachments, params: this.turnParams(), reply_to_message_id: replyTo, ...draftInfo,
          address: addr,
        })
          .then((r) => { this._draftSendSettled(pend, !!(r && (r.job_id || r.posted)), sid); this._onHttpTurnStarted(sid, clientId, r); })
          .catch((e) => { this._draftSendSettled(pend, false, sid); this._onHttpTurnFailed(sid, clientId, e, "Не удалось отправить вложение: ", { content, pend, bigFiles: {} }); });
      } else {
        this._wsSend({
          type: "user_message", content,
          attachments, params: this.turnParams(),
          reply_to_message_id: replyTo,
          client_id: clientId, ...draftInfo,
          address: addr,
        });
        this._armAccept(clientId);
      }
    },
    // HTTP-ход (файлы) принят: сервер вернул job_id. Загрузка могла идти
    // минутами — за это время человек мог уйти в другой чат или остановить
    // ход. Раньше ответ сервера вешался на тот чат, что открыт СЕЙЧАС.
    _onHttpTurnStarted(sid, clientId, r) {
      const jobId = r && r.job_id;
      if (r && r.posted && sid === this.sessionId) this._onPosted(r);
      const current = this.streaming && sid === this.sessionId && clientId === this.turnClientId;
      if (!current) {
        if (jobId) {
          // Остановили, пока файл грузился: id появился только сейчас — отменяем.
          if (clientId === this._stoppedClientId) {
            this.api("/jobs/" + jobId + "/cancel", { method: "POST" }).catch(() => {});
          } else {
            this._noteBackgroundJob(sid, jobId);   // ушли в другой чат — ответ отследим в фоне
          }
        }
        this.notifyChatListChanged(sid);
        return;
      }
      if (!jobId) { this.finishStream(); return; }
      this.currentJobId = jobId;
      this._turnAccepted = true;
      if (this.turnStage === "preparing") this.turnStage = "waiting";
      this.processingNote = true; // файл на сервере — дальше работает нейросеть
      // HTTP-ход не получает события «job» по сокету: реплика сохранена,
      // когда сервер вернул job_id, — здесь чат и поднимается в списке.
      this.notifyChatListChanged(this.sessionId);
      this.resumeSSE(jobId);
      // «Стоп» нажали во время загрузки, когда id ещё не было: отменяем сейчас.
      if (this._userStopped) this.api("/jobs/" + jobId + "/cancel", { method: "POST" }).catch(() => {});
    },
    _onHttpTurnFailed(sid, clientId, e, prefix, back) {
      const current = this.streaming && sid === this.sessionId && clientId === this.turnClientId;
      if (e && e.status === 409) {
        // В чате уже идёт ответ: реплика не сохранена. Возвращаем текст и файлы
        // в поле ввода, а сами показываем идущий ход.
        if (!current) { this.showToast("⚠ В чате " + this._chatName(sid) + " уже шёл ответ — сообщение не отправлено"); return; }
        this.messages = this.messages.filter((m) => m.id !== "tmp");
        if (!this.input.trim()) this.input = back.content || "";
        if (!this.pendingAttachments.length && back.pend && back.pend.length) {
          this._attFiles = Object.assign(this._attFiles || {}, back.bigFiles || {});
          this.pendingAttachments = back.pend;
        }
        this._turnSendText = "";
        this.showToast("В этом чате уже идёт ответ — показываю его. Ваше сообщение вернулось в поле ввода");
        if (e.jobId) {
          this.currentJobId = e.jobId;
          this.streamKind = "";
          this.turnStage = "waiting";
          this._turnAccepted = true;
          this._turnSig = this._replySig();
          this.resumeSSE(e.jobId);
        } else {
          this._turnFailed = true;
          this.finishStream();
        }
        return;
      }
      // Загрузку прервал сам человек кнопкой «Стоп» — это не ошибка.
      if (current && this._userStopped) { this.finishStream(); return; }
      const msg = prefix + ((e && e.message) || "ошибка");
      if (!current) { this.showToast("⚠ " + msg + " (чат " + this._chatName(sid) + ")", () => this._openById(sid)); return; }
      // Сервер отказал ДО сохранения реплики (проверка, нет доступа, файл велик,
      // файла черновика нет) — файлы возвращаем в поле сразу, а не теряем. На
      // прочие ошибки (5xx, прокси) реплика могла и сохраниться — решит
      // finishStream, перечитав чат (как с текстом).
      if (back && back.pend && back.pend.length) {
        let pend = back.pend;
        if (e && e.code === "draft_file_missing") {
          // Этих файлов черновика уже нет (убрали на другом устройстве): свои —
          // в следующий раз байтами, чужие — прикрепить заново. Остальные — как были.
          const gone = new Set(e.missing || []);
          const files = Object.assign({}, this._attFiles || {}, back.bigFiles || {});
          pend = pend.filter((a) => !gone.has(a.draftFid) || a.data || files[a.id]);
          for (const a of pend) if (gone.has(a.draftFid)) { a.draftFid = null; a.localOnly = true; }
          const lost = back.pend.length - pend.length;
          if (lost) this.showToast("Файл с другого устройства убрали из черновика — прикрепите его заново");
        }
        if (e && [400, 403, 404, 413, 422].includes(e.status)) this._restoreTurnAtts(pend, back.bigFiles);
        else this._turnRestoreAtts = { pend, bigFiles: back.bigFiles };
      }
      this.chatError = msg;
      this._turnFailed = true;
      this.finishStream();
    },
    // Свой ход ушёл в фон (сменили чат до ответа сервера). С шиной о конце
    // скажет turn_done; без неё — отдельный SSE по job_id, как раньше.
    _noteBackgroundJob(sid, jobId) {
      if (!this.processingChats[sid]) this.processingChats[sid] = { job_id: jobId, kind: "send", stage: "waiting" };
      if (!this._busAlive) this._trackBackgroundJob(sid, jobId);
    },
    regenerate() {
      if (!this.connected || this.streaming) return;
      const clientId = this._beginTurn("");
      this._wsSend({ type: "regenerate", params: this.params, client_id: clientId });
      this._armAccept(clientId);
    },
    // Повторить последний ход: если ответ так и не родился (ошибка/обрыв/остановка) —
    // сервер сгенерирует его заново БЕЗ дублирования реплики пользователя;
    // если ответ есть — добавит новый свайп (как обычная перегенерация).
    // useFallback=true — повторить ход ЗАПАСНОЙ моделью (кнопка в баннере ошибки).
    retryGeneration(useFallback = false) {
      if (!this.connected || this.streaming) return;
      // Ответ на повисшую реплику — новое сообщение, его «дописать» может убрать;
      // новый свайп к уже данному ответу — нет (удалился бы весь ответ со свайпами).
      const last = this.messages[this.messages.length - 1];
      const hanging = !this.currentIsGroup && last && last.role === "user" && typeof last.id === "number";
      if (hanging) { this._turnFloor = last.id - 1; this._turnText = last.content || ""; }
      const clientId = this._beginTurn(hanging ? "retry" : "");
      // Строгое сравнение: из шаблона метод зовут как обработчик клика,
      // и первым аргументом прилетает MouseEvent (он truthy).
      const params = (useFallback === true && this.fallbackModel)
        ? { ...this.params, model: this.fallbackModel }
        : this.params;
      this._wsSend({ type: "retry", params, client_id: clientId });
      this._armAccept(clientId);
      if (this.sendScroll) this.scrollDown();
    },
    stop() {
      if (!this.streaming) return;
      // Одна отмена на одно нажатие. Раньше уходили две (HTTP и WS): вторая
      // прилетала, когда сервер уже сохранял ответ, рвала сохранение — ход
      // висел до перезапуска сервера, а с ним и запертая на запись база.
      if (this._userStopped) return;
      this._userStopped = true;
      this._stoppedClientId = this.turnClientId;
      const jid = this.currentJobId;
      if (jid) {
        // Отмена по id работает и для WS-, и для HTTP-хода (SSE). Не дошла
        // (сеть моргнула) — «Стоп» снова доступен, иначе он молчал бы до конца хода.
        this.api("/jobs/" + jid + "/cancel", { method: "POST" }).catch(() => {
          if (this.currentJobId !== jid) return;
          this._userStopped = false;
          this.showToast("Не удалось остановить ответ — нажмите «Стоп» ещё раз");
        });
      } else if (this._turnHttp) {
        // HTTP-ход без id: файл ещё грузится — прерываем загрузку (реплика не
        // дойдёт до сервера); уже загружен — отменим по id, как только сервер
        // его вернёт (_onHttpTurnStarted).
        if (this.uploadProgress && this._uploadXhr) { try { this._uploadXhr.abort(); } catch (e) {} return; }
      } else if (this.ws && this.connected) {
        // id ещё нет (сервер готовит запрос) — WS-стоп отменит ход ЧАТА.
        try { this.ws.send(JSON.stringify({ type: "stop" })); } catch (e) {}
      } else if (!this.uploadProgress) {
        // Ни id, ни соединения: снимаем блокировку и перечитываем БД
        // (частичный ответ, если был, сервер уже сохранил).
        this.finishStream();
        return;
      }
      // Раньше через 4 с ход гасился вслепую — даже если сервер в это время
      // сохранял ответ. Теперь через 6 с спрашиваем сервер: хода нет — конец,
      // есть (стадия saving) — ждём его done.
      const gen = this._genSeq || 0;
      if (this._stopTimer) clearTimeout(this._stopTimer);
      this._stopTimer = setTimeout(() => this._afterStop(gen), 6000);
    },
    async _afterStop(gen) {
      this._stopTimer = null;
      const same = () => this.streaming && (this._genSeq || 0) === gen;
      if (!same()) return;
      const sid = this.sessionId;
      const r = await this._fetchActiveJob(sid);
      if (!same() || sid !== this.sessionId) return;
      // Хода нет — или сервер старый и спросить нельзя (там прежнее поведение).
      if (!r || !r.job) { this.finishStream(); return; }
      if (!this.currentJobId || r.job.stage !== "saving") {
        // WS-стоп пришёл раньше, чем ход стартовал, или отмена потерялась по
        // дороге — отменяем по id ещё раз. На новом сервере отмена
        // идемпотентна, повтор ничего не порвёт.
        this.currentJobId = r.job.job_id;
        this.api("/jobs/" + r.job.job_id + "/cancel", { method: "POST" }).catch(() => {});
      }
      this._applyStatus(r.job);
      this._stopTimer = setTimeout(() => this._afterStop(gen), 6000);
    },

    // ---------- Действия над сообщениями ----------
    // Лента пока из памяти браузера (свежая ещё грузится): правка, свайп и
    // удаление по ней могли бы затереть изменения с другого устройства.
    _previewBlocked() {
      if (this._chatPreviewSid && this._chatPreviewSid === this.sessionId) {
        this.showToast("Загружаю свежие сообщения — секунду");
        return true;
      }
      return false;
    },
    async swipe(msg, dir) {
      if (this._previewBlocked()) return;
      const total = (msg.swipes || []).length;
      const next = msg.active_swipe + dir;
      if (next < 0) return;
      if (next >= total) {
        // Свайп вправо за последний вариант = сгенерировать новый (как в SillyTavern).
        if (msg.id === this.lastAssistantId) this.regenerate();
        return;
      }
      await this.api("/messages/" + msg.id, { method: "PATCH", body: JSON.stringify({ active_swipe: next }) });
      this.loadMessages();
      // Другой вариант ответа — другое превью последней реплики в сайдбаре.
      this.notifyChatListChanged(this.sessionId);
    },
    startEdit(msg) {
      if (this._previewBlocked()) return;
      this.editingId = msg.id;
      this.editingText = msg.content;
      this.editRemove = [];
      this.editAdd = [];
      // Авто-фокус + высота под содержимое: правка начинается сразу, без лишних кликов.
      this.$nextTick(() => {
        let el = this.$refs.editArea;
        if (Array.isArray(el)) el = el[0];
        if (el) {
          el.focus();
          el.style.height = "auto";
          el.style.height = Math.min(el.scrollHeight + 2, 340) + "px";
        }
      });
    },
    autoGrowEdit(e) {
      const el = e.target;
      el.style.height = "auto";
      el.style.height = Math.min(el.scrollHeight + 2, 340) + "px";
    },
    onEditKeydown(e) {
      if (e.key === "Escape") { e.preventDefault(); this.editingId = null; return; }
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); this.saveEdit(); }
    },
    // Правка и удаление: пока запрос идёт, кнопка показывает «…» и не жмётся
    // повторно; сбой — тостом. Раньше ошибок не ловили вовсе, и на занятом
    // сервере нажатие выглядело как «ничего не происходит, всё зависло».
    async saveEdit() {
      const id = this.editingId;
      if (id == null || this.busyMsg[id]) return;
      this.busyMsg[id] = "edit";
      try {
        const msg = this.messages.find((x) => x.id === id);
        if (!msg || msg.content !== this.editingText) {
          await this.api("/messages/" + id, { method: "PATCH", body: JSON.stringify({ content: this.editingText }) });
        }
        if (this.editRemove.length || this.editAdd.length) await this._saveEditAttachments(id, msg);
        if (this.editingId === id) { this.editingId = null; this.editRemove = []; this.editAdd = []; }
        this.loadMessages().catch(() => {});
        this.notifyChatListChanged(this.sessionId);   // правка последней реплики меняет превью
      } catch (e) {
        // Правка остаётся открытой: текст не теряется, можно нажать ещё раз.
        this.showToast("⚠ Не удалось сохранить правку: " + e.message);
      } finally {
        delete this.busyMsg[id];
      }
    },
    // ---------- Вложения при правке сообщения (2.15.0) ----------
    // Забыли файл — докидываем в готовое сообщение, лишний — убираем; заново
    // сообщение собирать не нужно. Сохраняется вместе с текстом («Сохранить»).
    onEditAttach(e) {
      this._editAddFiles(e.target.files);
      e.target.value = "";
    },
    onEditPaste(e) {
      const files = [...((e.clipboardData && e.clipboardData.items) || [])]
        .filter((it) => it.kind === "file").map((it) => it.getAsFile()).filter(Boolean);
      if (!files.length) return;   // обычный текст вставляется как всегда
      e.preventDefault();
      this._editAddFiles(files);
    },
    _editAddFiles(files) {
      for (const file of [...(files || [])]) {
        const mime = file.type || "application/octet-stream";
        const type = mime.startsWith("image") ? "image" : mime.startsWith("audio") ? "audio"
          : mime.startsWith("video") ? "video" : "document";
        this.editAdd.push({ id: (this._attSeq = (this._attSeq || 0) + 1), file, type, mime, name: file.name || "файл", size: file.size || 0 });
      }
    },
    toggleEditRemove(ai) {
      const i = this.editRemove.indexOf(ai);
      if (i >= 0) this.editRemove.splice(i, 1);
      else this.editRemove.push(ai);
    },
    async _saveEditAttachments(id, msg) {
      const atts = (msg && msg.attachments) || [];
      const fd = new FormData();
      fd.append("remove", JSON.stringify(this.editRemove.map((idx) => ({ idx, v: (atts[idx] && atts[idx].v) || null }))));
      for (const f of this.editAdd) fd.append("files", f.file, f.name);
      const res = await fetch("/api/messages/" + id + "/attachments", {
        method: "POST", headers: this.authHeaders(), body: fd,
      });
      if (!res.ok) {
        let detail = "HTTP " + res.status;
        try { const j = await res.json(); if (j && j.detail) detail = j.detail; } catch (e) {}
        if (res.status === 401) this.needAccess = true;
        throw new Error(detail);
      }
      const data = await res.json();
      if (msg && data && Array.isArray(data.attachments)) msg.attachments = data.attachments;
    },
    async deleteMessage(msg) {
      if (this._previewBlocked()) return;
      if (this.busyMsg[msg.id]) return;
      if (!(await this.askConfirm("Удалить сообщение?", { okText: "Удалить" }))) return;
      this.busyMsg[msg.id] = "del";
      try {
        await this.api("/messages/" + msg.id, { method: "DELETE" });
        this.loadMessages().catch(() => {});
        // Удалили последнюю реплику — у чата сменились превью, время и место в списке.
        this.notifyChatListChanged(this.sessionId);
      } catch (e) {
        this.showToast("⚠ Не удалось удалить сообщение: " + e.message);
      } finally {
        delete this.busyMsg[msg.id];
      }
    },
    // Скопировать текст сообщения в буфер обмена одной кнопкой.
    async copyMessage(m) {
      const text = m.content || "";
      try {
        await navigator.clipboard.writeText(text);
      } catch (e) {
        // Резерв для http/старых браузеров, где clipboard API недоступен.
        const ta = document.createElement("textarea");
        ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
        document.body.appendChild(ta); ta.select();
        try { document.execCommand("copy"); } catch (e2) {}
        document.body.removeChild(ta);
      }
      this.showToast("Скопировано");
    },

    // ---------- Вложения (мультимодальность) ----------
    attachLabel(a) {
      if (a.type === "document") return "📄 " + (a.name || "файл");
      if (a.type === "audio") return "🎤 аудио";
      if (a.type === "video") return "🎬 " + (a.name || "видео");
      return "🖼 фото";
    },
    // Иконка по типу вложения (для подписи с именем файла).
    attIcon(a) {
      const t = a.type, mime = a.mime || "";
      if (t === "image" || mime.startsWith("image")) return "🖼";
      if (t === "audio" || mime.startsWith("audio")) return "🎵";
      if (t === "video" || mime.startsWith("video")) return "🎬";
      return "📄";
    },
    // Добавить файлы во вложения текущего сообщения (общий код для 📎, вставки и DnD).
    // Плашка появляется СРАЗУ со спиннером, а data дочитывается асинхронно — так видно,
    // что файл грузится, а send() дожидается готовности всех вложений (см. attachmentsLoading).
    addFiles(files) {
      // Размер НЕ ограничиваем: сколько реально пройдёт — зависит от провайдера.
      // Маленькие файлы читаем в data:URI (нужны для превью и истории «как раньше»),
      // а БОЛЬШИЕ не читаем вовсе: браузер отправит их с диска multipart'ом
      // (см. send) — без base64 в памяти (на телефоне 64-МБ видео в base64 —
      // это ~350 МБ RAM и зависший интерфейс) и на треть меньше трафика.
      const INLINE_MAX = 6 * 1024 * 1024;
      this._attFiles = this._attFiles || {}; // File-объекты вне реактивности Vue
      for (const file of [...files]) {
        const mime = file.type || "application/octet-stream";
        let type = "image";
        if (mime.startsWith("audio")) type = "audio";
        else if (mime.startsWith("video")) type = "video";
        else if (!mime.startsWith("image")) type = "document"; // pdf/docx/txt/...
        const raw = {
          id: (this._attSeq = (this._attSeq || 0) + 1),
          type, mime, name: file.name || "файл", size: file.size || 0,
          data: null, preview: null, loading: true, error: false,
        };
        this.pendingAttachments.push(raw);
        // Берём РЕАКТИВНУЮ ссылку из массива (Vue оборачивает элемент) — иначе
        // мутация полей не вызовет перерисовку спиннера/превью.
        const att = this.pendingAttachments[this.pendingAttachments.length - 1];
        if (this._isVaultFile(type, file.size)) {
          // Media Vault (2.32.0): видео и длинное аудио — кусками на сервер и в
          // хранилище Google, модели — ссылкой. Без base64 и без черновика.
          try { att.preview = URL.createObjectURL(file); } catch (e) {}
          this._vaultUpload(att, file);
          continue;
        }
        this._draftUpload(att, file, raw.name);   // в черновик чата — видно и с других устройств
        if (file.size > INLINE_MAX) {
          // Большой файл: оставляем на диске, превью — лёгкий objectURL.
          this._attFiles[raw.id] = file;
          if (type === "image" || type === "video") {
            try { att.preview = URL.createObjectURL(file); } catch (e) {}
          }
          att.loading = false;
          continue;
        }
        const reader = new FileReader();
        reader.onload = () => { att.data = reader.result; att.loading = false; };
        reader.onerror = () => {
          att.error = true; att.loading = false;
          this.showToast("Не удалось прочитать файл: " + att.name);
        };
        reader.readAsDataURL(file);
      }
    },
    // ---------- Плавающий плеер ----------
    isMediaAtt(a) {
      return !!a && (a.type === "audio" || a.type === "video" || (a.mime || "").startsWith("video"));
    },
    _mediaItem(m, ai) {
      const a = (m.attachments || [])[ai] || {};
      // Имя — персонажа ЭТОГО чата (выбранный в сайдбаре мог уже смениться).
      const card = this._sessionCard(this.sessionId);
      const ch = card && this.characters.find((x) => x.id === card.character_id);
      return {
        src: a.data || a.preview || this.attUrl(m, ai),
        kind: a.type === "audio" ? "audio" : "video",
        name: a.name || "",
        msgId: m.id, idx: ai, sessionId: this.sessionId,
        who: m.role === "user" ? "Вы" : (m.speaker_name || (this.sharedView && this.sharedView.character_name)
          || (ch && ch.name) || (card && card.character_name) || "Ответ"),
      };
    },
    // Все аудио и видео открытого чата по порядку — очередь плеера (⏮ ⏭, «подряд»).
    mediaQueue() {
      const out = [];
      for (const m of this.messages) {
        (m.attachments || []).forEach((a, ai) => { if (this.isMediaAtt(a)) out.push(this._mediaItem(m, ai)); });
      }
      return out;
    },
    // Открыть файл сообщения в плавающем плеере; el — элемент в ленте, если файл
    // уже играл там: плеер продолжит с того же места, а лента замолчит.
    popOutMedia(m, ai, el) {
      if (!this.hasDock) return;
      const queue = this.mediaQueue();
      let pos = queue.findIndex((q) => q.msgId === m.id && q.idx === ai);
      if (pos < 0) { queue.push(this._mediaItem(m, ai)); pos = queue.length - 1; }
      // Доигранный до конца файл открываем с начала, а не с последней секунды.
      const startAt = el && !el.ended && isFinite(el.currentTime) ? el.currentTime : 0;
      if (el && !el.paused) el.pause();
      const card = this._sessionCard(this.sessionId);
      const ch = this.selectedCharacter;
      this.dock = {
        queue, pos, startAt,
        seq: ((this.dock && this.dock.seq) || 0) + 1,
        chatTitle: (card && card.title) || (ch && ch.name) || "",
        bottom: this._dockBottom(),
      };
    },
    // Место плеера по умолчанию — над полем ввода, а не на нём (на телефоне
    // поле в две строки, и постоянный отступ его перекрывал).
    _dockBottom() {
      const c = document.querySelector(".composer");
      if (!c) return 0;
      const top = c.getBoundingClientRect().top;
      return top > 0 ? Math.max(16, Math.round(window.innerHeight - top + 8)) : 0;
    },
    popOutFromButton(ev, m, ai) {
      const item = ev.target.closest(".att-item");
      this.popOutMedia(m, ai, item ? item.querySelector("audio, video") : null);
    },
    closeDock() {
      this.dock = null;
      this.dockTrack = null;
      this.dockPlaying = false;
    },
    inDock(m, ai) {
      const t = this.dockTrack;
      return !!t && t.msgId === m.id && t.idx === ai && t.sessionId === this.sessionId;
    },
    // «↩ к сообщению»: чат открываем как из списка — свой через openRecent (с его
    // персонажем), открытый другом — через openSharedSession (не как свой).
    async dockGoto(item) {
      if (!item || typeof item.msgId !== "number") return;
      if (item.sessionId !== this.sessionId) {
        const row = this.unifiedChats.find((r) => r.id === item.sessionId);
        if (!row) { this.showToast("Этот чат удалён или больше недоступен"); return; }
        await this.openChatRow(row);
      }
      await this.jumpToMessage(item.sessionId, item.msgId);
    },
    // Звук один: заиграло в ленте — плеер и прочие файлы ленты на паузу;
    // заиграл плеер — замолкает лента. Играющее в ленте файл провожаем
    // взглядом: ушло за край — переносим в плеер (если включено).
    _onMediaPlay(e) {
      const t = e.target;
      if (!t || !(t instanceof HTMLMediaElement)) return;
      const inline = document.querySelectorAll(".att-item audio, .att-item video");
      if (t.closest(".media-dock")) {
        inline.forEach((x) => { if (!x.paused) x.pause(); });
        return;
      }
      if (!t.closest(".att-item")) return;   // предпросмотр в поле ввода и т.п.
      // Плеер уступает и звук, и кнопки системы (экран блокировки) файлу ленты.
      const dock = this.$refs.dock;
      if (dock && typeof dock.release === "function") dock.release();
      inline.forEach((x) => { if (x !== t && !x.paused) x.pause(); });
      this._watchInline(t);
    },
    _watchInline(el) {
      if (this._mediaIO) this._mediaIO.disconnect();
      this._mediaIO = null;
      if (!this.hasDock || !this.mediaAutoFloat || typeof IntersectionObserver === "undefined") return;
      this._mediaIO = new IntersectionObserver((entries) => {
        for (const en of entries) {
          // Видео в системном окне (своя «картинка в картинке» браузера) листать
          // и должно — его не трогаем.
          if (document.pictureInPictureElement === el) continue;
          if (!en.isIntersecting && !el.paused && !el.ended) this._floatInline(el);
        }
      }, { threshold: 0 });
      this._mediaIO.observe(el);
    },
    _floatInline(el) {
      if (this._mediaIO) { this._mediaIO.disconnect(); this._mediaIO = null; }
      const m = this.messages.find((x) => String(x.id) === el.dataset.mid);
      if (m) this.popOutMedia(m, Number(el.dataset.ai), el);
    },
    // Перед уходом из чата: играющий в ленте файл не обрывается, а переезжает в плеер.
    _floatPlayingInline() {
      if (!this.hasDock || !this.mediaAutoFloat) return;
      const el = [...document.querySelectorAll(".att-item audio, .att-item video")].find(
        (x) => !x.paused && !x.ended && document.pictureInPictureElement !== x);
      if (el) this._floatInline(el);
    },

    // Картинка интерфейса (аватар, фон): сервер отдаёт ссылку на сжатую копию
    // (/api/img/…, 2.17.0) — к ней, как к вложениям, добавляем авторизацию.
    // Исходники (data:URI только что выбранного файла) и чужие URL — как есть.
    imgSrc(u) {
      if (!u || typeof u !== "string" || !u.startsWith("/api/img/")) return u || "";
      const q = this._authQuery();
      return q ? u + (u.includes("?") ? "&" : "?") + q : u;
    },
    // Скачать исходник аватара (копия в списках сжата; оригинал хранится как был).
    origImgUrl(u, name) {
      if (!u || !u.startsWith("/api/img/")) return "";
      const base = u.split("?")[0].replace(/\/(thumb|view)$/, "/orig");
      return this.imgSrc(base + "?name=" + encodeURIComponent(name || "аватар"));
    },
    // Авторизация в query — для <img>/<audio>, которые не умеют слать заголовки.
    // Все удостоверения, что есть: режим доступа мог смениться, а в браузере
    // остался токен прежнего — с ним одним ссылки ловили 401 в режиме кода.
    _authQuery() {
      const qs = [];
      if (this.userToken) qs.push("token=" + encodeURIComponent(this.userToken));
      if (this.accessCode) qs.push("access_code=" + encodeURIComponent(this.accessCode));
      return qs.join("&");
    },
    // URL вложения сохранённого сообщения (данные грузятся лениво, не в списке чата).
    attUrl(m, i) {
      const q = this._authQuery();
      // v — версия файла: после правки вложений под тем же индексом может быть
      // другой файл, а браузер держит ссылку в кэше неделю.
      const a = (m.attachments || [])[i];
      if (a && a.media_id) return this.vaultMediaUrl(a.media_id);   // Media Vault (2.32.0)
      const v = a && a.v ? "v=" + a.v : "";
      const qs = [q, v].filter(Boolean).join("&");
      return "/api/messages/" + m.id + "/att/" + i + (qs ? "?" + qs : "");
    },
    fmtSize(bytes) {
      if (!bytes) return "";
      if (bytes < 1024) return bytes + " Б";
      if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(0) + " КБ";
      return (bytes / 1024 / 1024).toFixed(1) + " МБ";
    },
    removeAttachment(i) {
      const a = this.pendingAttachments[i];
      if (a) {
        this._releaseAtt(a);
        // Ещё грузится — прерываем: незачем гнать мегабайты убранного файла.
        if (a.uploading && a._xhr && !a._bodySent) { try { a._xhr.abort(); } catch (e) {} }
        a._gone = true;   // ещё грузится в черновик — уберём, когда догрузится
        if (a.draftFid) this._draftState().removed.add(a.draftFid);
      }
      this.pendingAttachments.splice(i, 1);
    },
    // ---------- Черновик сообщения (2.14.0) ----------
    // Поле ввода — черновик ОТКРЫТОГО ЧАТА, а не общая заготовка для отправки:
    // текст, «ответить на» и файлы лежат на сервере (свои у каждого пользователя
    // в каждом чате). Переключился в другой чат — там свой черновик; начал на
    // телефоне — продолжил на компьютере. Конфликт двух устройств решает версия
    // (409 + свежий черновик → сливаем и пишем поверх), об изменениях с других
    // устройств сообщает шина (событие "draft").
    _draftState() {
      if (!this._draft) {
        this._draft = {
          sid: null, version: 0, dirty: false, timer: null, again: false,
          savingSid: null,   // чат, чьё сохранение сейчас в полёте (одно на вкладку)
          baseText: "",      // текст сервера, от которого идут здешние правки (для слияния)
          edits: 0, lastSig: "", removed: new Set(), uploads: 0, off: false, fileMax: 25,
          // Файлы черновика, ушедшие с сообщением или убранные здесь: пока сервер
          // их не вычистил, перечитанный черновик ещё содержит их — в поле они
          // возвращаться не должны (иначе «отправленное» голосовое висит в поле
          // и уйдёт повторно со следующим сообщением). id файлов не переиспользуются.
          goneFids: new Set(),
          // Файлы черновика, на которые ссылается сообщение в полёте: пока сервер
          // его не принял, сохранение черновика (человек уже печатает следующее)
          // не должно их удалить — иначе отправка упала бы «файла нет».
          inflight: new Set(),
          missed: false,
          away: {},   // sid → промис сохранения, ушедшего вместе с прежним чатом
        };
        this._draftMem = {};   // sid → то, что было в поле (мгновенно при возврате)
      }
      return this._draft;
    },
    _authHeaders() {
      const h = {};
      if (this.accessCode) h["X-Access-Code"] = this.accessCode;
      if (this.adminPassword) h["X-Admin-Password"] = this.adminPassword;
      if (this.userToken) h["X-User-Token"] = this.userToken;
      return h;
    },
    // Сервер без черновиков (старая версия): маршрута нет — 404 «Not Found» или 405.
    // 404 «Чат удалён» — это не то: черновики работают, просто чата больше нет.
    _draftUnsupported(status, data) {
      return status === 405 || (status === 404 && !!data && data.detail === "Not Found");
    },
    // Запрос к черновику без api(): тому 409 — ошибка, а нам нужен свежий черновик из тела.
    async _draftReq(method, sid, body) {
      const opts = { method, headers: this._authHeaders() };
      if (body !== undefined) {
        opts.headers["Content-Type"] = "application/json";
        opts.body = JSON.stringify(body);
      }
      const res = await fetch("/api/sessions/" + sid + "/draft", opts);
      let data = null;
      try { data = await res.json(); } catch (e) {}
      return { status: res.status, ok: res.ok, data };
    },
    // То, что уходит на сервер: текст, ответ и файлы, уже лежащие в черновике.
    _draftBody() {
      return {
        text: this.input || "",
        reply_to_id: typeof this.replyToId === "number" ? this.replyToId : null,
        files: [...new Set([...this.pendingAttachments.filter((a) => a.draftFid).map((a) => a.draftFid),
          ...this._draftState().inflight])],
      };
    },
    // Слияние текста при конфликте (правили и здесь, и на другом устройстве).
    // base — текст сервера, от которого шли здешние правки. Изменилась только
    // одна сторона — берём её; дописывали в конец — приклеиваем дописанное к
    // серверному тексту; иначе оставляем оба куска, ничего не теряя.
    _mergeText(base, mine, theirs) {
      base = base || ""; mine = mine || ""; theirs = theirs || "";
      if (theirs === base || theirs === mine) return mine;
      if (mine === base) return theirs;
      if (base && mine.startsWith(base)) return theirs + mine.slice(base.length);
      if (base && theirs.startsWith(base)) return mine + theirs.slice(base.length);
      return theirs + (theirs && mine ? "\n\n" : "") + mine;
    },
    // Смена открытого чата (sync-наблюдатель sessionId — ловит любой способ
    // переключения): недописанное прежнего чата уходит в ЕГО черновик, поле
    // показывает черновик нового.
    _draftSwitch(oldSid, newSid) {
      const d = this._draftState();
      clearTimeout(d.timer); d.timer = null;
      if (oldSid && d.sid === oldSid) {
        this._draftMem[oldSid] = {
          text: this.input || "", reply: this.replyToId, atts: this.pendingAttachments.slice(),
          version: d.version, baseText: d.dirty ? d.baseText : (this.input || ""),
        };
        if (d.dirty && !d.off) this._sendAway(oldSid, this._draftBody(), d.version, new Set(d.removed), d.baseText);
      }
      const mem = (newSid && this._draftMem[newSid]) || null;
      this.input = mem ? mem.text : "";
      this.replyToId = mem ? mem.reply : null;
      this.pendingAttachments = mem ? mem.atts : [];
      d.sid = newSid || null;
      d.version = mem ? mem.version : 0;
      d.baseText = mem ? (mem.baseText != null ? mem.baseText : mem.text) : "";
      d.dirty = false;
      d.again = false;
      d.missed = false;
      d.removed = new Set();
      d.edits++;
      d.lastSig = this.draftSig;
      this.resetComposerHeight();
      if (newSid) this.$nextTick(() => { this.autoGrow(); this._loadDraft(newSid); });
    },
    // Сохранение черновика другого (не открытого) чата: после уже идущего.
    _sendAway(sid, body, base, removed, baseText) {
      const d = this._draftState();
      const prev = d.away[sid] || Promise.resolve();
      const p = prev.catch(() => {}).then(() => this._putDraftAway(sid, body, base, removed, baseText));
      d.away[sid] = p;
      p.finally(() => { if (d.away[sid] === p) delete d.away[sid]; });
      return p;
    },
    // Черновик прежнего чата дописываем «в фоне»: поле уже показывает другой чат.
    async _putDraftAway(sid, body, base, removed, baseText) {
      const mem0 = this._draftMem[sid];
      if (mem0 && mem0.version > base) base = mem0.version;   // предыдущее сохранение уже прошло
      for (let attempt = 0; attempt < 3; attempt++) {
        let r;
        try { r = await this._draftReq("PUT", sid, { ...body, base_version: base, origin: TAB_ID }); } catch (e) { return; }
        if (r.ok) {
          const mem = this._draftMem[sid];
          if (mem && r.data) { mem.version = r.data.version; mem.baseText = body.text; }
          return;
        }
        if (r.status !== 409 || !r.data || !r.data.draft) return;
        // Пока писали здесь, черновик поменяли на другом устройстве: текст
        // сливаем, файлы объединяем (кроме тех, что здесь убрали).
        const srv = r.data.draft;
        const files = body.files.slice();
        const gone = this._draftState().goneFids;
        for (const f of srv.files || []) if (!files.includes(f.fid) && !removed.has(f.fid) && !gone.has(f.fid)) files.push(f.fid);
        body = { ...body, files, text: this._mergeText(baseText, body.text, srv.text) };
        baseText = srv.text || "";
        base = srv.version;
        const mem = this._draftMem[sid];
        if (mem) mem.text = body.text;
      }
    },
    // Подпись поля поменялась (наблюдатель draftSig) — правка человека: сохраняем с задержкой.
    _onComposerChanged(sig) {
      const d = this._draftState();
      if (!this.sessionId || d.sid !== this.sessionId || sig === d.lastSig) return;
      d.lastSig = sig;
      d.dirty = true;
      d.edits++;
      clearTimeout(d.timer);
      d.timer = setTimeout(() => this._saveDraft(), 700);
    },
    async _saveDraft() {
      const d = this._draftState();
      clearTimeout(d.timer); d.timer = null;
      if (!d.dirty || !d.sid || d.off) return;
      if (d.savingSid === d.sid) { d.again = true; return; }
      // Сохранение прежнего чата ещё в полёте — подождём его, а не будем ждать «again».
      if (d.savingSid != null) { d.timer = setTimeout(() => this._saveDraft(), 200); return; }
      // Файл ещё грузится в черновик: его id пока неизвестен, а сохранение без
      // него удалило бы файл на сервере. Подождём.
      if (d.uploads > 0) { d.timer = setTimeout(() => this._saveDraft(), 500); return; }
      const sid = d.sid;
      const edits = d.edits;
      const removed = new Set(d.removed);
      const body = this._draftBody();
      d.savingSid = sid;
      let r = null;
      try {
        r = await this._draftReq("PUT", sid, { ...body, base_version: d.version, origin: TAB_ID });
      } catch (e) {
        r = null;
      } finally {
        d.savingSid = null;
      }
      if (d.sid !== sid) {
        // Ушли в другой чат — недописанное прежнего дописал _draftSwitch. У
        // нового чата могли отложиться сохранение или загрузка — запускаем.
        if (d.dirty) d.timer = setTimeout(() => this._saveDraft(), 50);
        this._draftCatchUp();
        return;
      }
      if (!r) {   // нет сети — повторим, правка не потеряется
        d.timer = setTimeout(() => this._saveDraft(), 3000);
        return;
      }
      if (r.ok && r.data) {
        d.version = r.data.version;
        d.baseText = body.text;
        for (const fid of removed) d.removed.delete(fid);
        if (d.edits === edits && !d.again) { d.dirty = false; this._draftCatchUp(); return; }
      } else if (r.status === 409 && r.data && r.data.draft) {
        this._mergeDraft(sid, r.data.draft);
      } else if (this._draftUnsupported(r.status, r.data)) {
        d.off = true;   // сервер без черновиков — поле живёт как раньше
        return;
      } else if (r.status === 403 || r.status === 404) {
        return;   // чата больше нет или доступ закрыт — сохранять некуда
      } else {
        d.timer = setTimeout(() => this._saveDraft(), 5000);
        return;
      }
      d.again = false;
      d.timer = setTimeout(() => this._saveDraft(), 50);
    },
    // Черновик правили на другом устройстве, а здесь есть несохранённая правка:
    // текст сливаем (_mergeText), файлы объединяем — чужие добавленные видны и здесь.
    _mergeDraft(sid, srv) {
      const d = this._draftState();
      d.version = srv.version || 0;
      const merged = this._mergeText(d.baseText, this.input, srv.text);
      d.baseText = srv.text || "";
      if (merged !== this.input) {
        this.input = merged;
        this.$nextTick(() => this.autoGrow());
      }
      const have = new Set(this.pendingAttachments.filter((a) => a.draftFid).map((a) => a.draftFid));
      const extra = (srv.files || []).filter((f) => !have.has(f.fid) && !d.removed.has(f.fid) && !d.goneFids.has(f.fid));
      if (extra.length) this.pendingAttachments = [...this.pendingAttachments, ...extra.map((f) => this._remoteAtt(sid, f))];
      d.lastSig = this.draftSig;
    },
    // Прочитать черновик с сервера и показать. Если человек тем временем начал
    // печатать — не затираем, а сливаем с его правкой.
    async _loadDraft(sid) {
      const d = this._draftState();
      if (d.off || !sid) return;
      if (d.away[sid]) { try { await d.away[sid]; } catch (e) {} }
      const edits = d.edits;
      let r;
      try { r = await this._draftReq("GET", sid); } catch (e) { r = null; }
      if (d.sid !== sid) return;
      if (!r) { d.missed = true; setTimeout(() => this._draftCatchUp(), 5000); return; }
      if (this._draftUnsupported(r.status, r.data)) { d.off = true; return; }
      if (!r.ok || !r.data) return;
      if (r.data.file_max_mb) d.fileMax = r.data.file_max_mb;
      if (d.savingSid === sid || d.uploads) { d.missed = true; return; }   // перечитаем, когда освободимся
      if (d.edits !== edits || d.dirty) {
        // Пока читали, человек начал печатать (например, поверх старой копии
        // из памяти вкладки): свежее с сервера сливаем с его правкой.
        if ((r.data.version || 0) > d.version) this._mergeDraft(sid, r.data);
        return;
      }
      this._applyDraft(sid, r.data);
    },
    _applyDraft(sid, draft) {
      const d = this._draftState();
      d.version = draft.version || 0;
      const cur = this.pendingAttachments;
      const byFid = new Map(cur.filter((a) => a.draftFid).map((a) => [a.draftFid, a]));
      const next = (draft.files || []).filter((f) => !d.goneFids.has(f.fid))
        .map((f) => byFid.get(f.fid) || this._remoteAtt(sid, f));
      // Файлы, ещё не попавшие в черновик (грузятся или только на этом устройстве), остаются.
      for (const a of cur) if (!a.draftFid) next.push(a);
      for (const a of cur) if (a.draftFid && !next.includes(a)) this._releaseAtt(a);
      const text = draft.text || "";
      if (this.input !== text) this.input = text;
      this.replyToId = typeof draft.reply_to_id === "number" ? draft.reply_to_id : null;
      this.pendingAttachments = next;
      d.baseText = text;
      d.dirty = false;
      d.removed = new Set();
      d.lastSig = this.draftSig;
      this.$nextTick(() => this.autoGrow());
    },
    // Файл черновика, лежащий на сервере: данные скачаются при отправке (_hydrateDraftFiles).
    _remoteAtt(sid, f) {
      const q = this._authQuery();
      const url = "/api/sessions/" + sid + "/draft/files/" + f.fid + (q ? "?" + q : "");
      const visual = f.type === "image" || f.type === "audio" || f.type === "video";
      return {
        id: (this._attSeq = (this._attSeq || 0) + 1),
        type: f.type, mime: f.mime, name: f.name, size: f.size,
        data: null, preview: visual ? url : null, loading: false, error: false,
        draftFid: f.fid, remote: true, remoteUrl: url,
      };
    },
    _releaseAtt(a) {
      if (this._attFiles) delete this._attFiles[a.id];
      if (a.preview && !a.remote) { try { URL.revokeObjectURL(a.preview); } catch (e) {} }
    },
    // Положить файл в черновик чата sid (по умолчанию — открытого). Слишком
    // большой — остаётся только на этом устройстве (как раньше), о чём и говорим.
    async _draftUpload(att, blob, name, sid = this.sessionId) {
      const d = this._draftState();
      // Чат успели сменить (запись голоса ещё кодировалась) — файл остаётся в
      // поле своего чата только на этом устройстве, но не уезжает в чужой.
      if (!sid || d.off || d.sid !== sid || sid !== this.sessionId) return;
      if (blob.size > d.fileMax * 1024 * 1024) {
        att.localOnly = true;
        this.showToast("«" + name + "» больше " + d.fileMax + " МБ — в черновике он только на этом устройстве");
        return;
      }
      d.uploads++;
      // Прогресс на плашке файла (кольцо и «3,2 / 12,5 МБ»): файл грузится на
      // сервер сразу при прикреплении, а «Отправить» потом уходит мгновенно —
      // сообщение ссылается на уже загруженный файл (2.20.0).
      att.uploading = true;
      att.upLoaded = 0;
      att.upTotal = blob.size || 0;
      try {
        const fd = new FormData();
        fd.append("file", blob, name);
        fd.append("kind", att.type || "document");
        fd.append("origin", TAB_ID);
        const res = await this._xhrUpload("/api/sessions/" + sid + "/draft/files", fd, (loaded, total) => {
          att.upLoaded = loaded;
          if (total) att.upTotal = total;
        }, att);
        const meta = res.data;
        if (!res.ok || !meta || !meta.fid) {
          att.localOnly = true;
          if (res.status === 413) this.showToast("«" + name + "»: " + ((meta && meta.detail) || "файл велик для черновика") + " — он только на этом устройстве");
          if (this._draftUnsupported(res.status, meta)) d.off = true;
          return;
        }
        att.draftFid = meta.fid;
        if (d.sid === sid && meta.version === d.version + 1) d.version = meta.version;
        else if (d.sid !== sid) {
          const mem = this._draftMem[sid];
          if (mem && meta.version === mem.version + 1) mem.version = meta.version;
        }
        // Файл убрали, пока он грузился, — в черновике он лишний. Ушёл с
        // сообщением — тоже, но решаем это, когда ясен исход отправки (409
        // «в чате уже идёт ответ» вернёт его в поле).
        if (att._gone) this._draftDropFile(sid, meta.fid);
        else if (att._sending === "accepted") { att._gone = true; this._draftDropFile(sid, meta.fid); }
        else if (att._sending) d.goneFids.add(meta.fid);   // уходит с сообщением прямо сейчас
      } catch (e) {
        att.localOnly = true;
      } finally {
        att.uploading = false;
        att._xhr = null;
        d.uploads--;
        this._draftCatchUp();
      }
    },
    // POST FormData с прогрессом отправки (fetch его не даёт). {ok, status, data}.
    _xhrUpload(url, body, onProgress, owner) {
      return new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        if (owner) { owner._xhr = xhr; owner._bodySent = false; }   // убрали файл — загрузку можно прервать
        xhr.open("POST", url);
        const h = this._authHeaders();
        for (const k in h) xhr.setRequestHeader(k, h[k]);
        // Сторож: связь на телефоне «подвисла» без ошибки — загрузка стояла бы
        // вечно, а «Отправить» ждало бы её. Нет прогресса 45 с (или ответа 3 мин
        // после отправки тела) — прерываем: файл уйдёт с сообщением байтами.
        let last = Date.now(), bodyAt = 0;
        const guard = setInterval(() => {
          const idle = Date.now() - (bodyAt || last);
          if (idle > (bodyAt ? 180000 : 45000)) { try { xhr.abort(); } catch (e) {} }
        }, 5000);
        xhr.addEventListener("loadend", () => clearInterval(guard));
        xhr.upload.onprogress = (e) => {
          last = Date.now();
          if (onProgress) onProgress(e.loaded, e.lengthComputable ? e.total : 0);
        };
        // Тело целиком ушло: дальше сервер сохраняет файл — отменять поздно
        // (файл всё равно появится), убранный файл удалит путь _gone.
        xhr.upload.onload = () => { bodyAt = Date.now(); if (owner) owner._bodySent = true; };
        xhr.onload = () => {
          let data = null;
          try { data = JSON.parse(xhr.responseText || "null"); } catch (e) {}
          if (xhr.status === 401) this.needAccess = true;
          resolve({ ok: xhr.status >= 200 && xhr.status < 300, status: xhr.status, data });
        };
        xhr.onerror = () => reject(new Error("сеть"));
        xhr.onabort = () => reject(new Error("прервано"));
        xhr.send(body);
      });
    },
    // ---------- Media Vault (2.32.0): большие видео и аудио ----------
    _isVaultFile(type, size) {
      return (type === "video" && size > 5 * 1048576) || (type === "audio" && size > 15 * 1048576);
    },
    // Кусок файла — PUT с прогрессом. 409 несёт received: сколько сервер уже принял.
    _vaultPut(mid, offset, blob, onProgress) {
      return new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open("PUT", "/api/media/upload/" + mid + "?offset=" + offset);
        const h = this.authHeaders();
        for (const k of Object.keys(h)) xhr.setRequestHeader(k, h[k]);
        xhr.setRequestHeader("Content-Type", "application/octet-stream");
        xhr.timeout = 180000;
        xhr.upload.onprogress = (e) => onProgress && onProgress(e.loaded || 0);
        xhr.onload = () => {
          let data = null;
          try { data = JSON.parse(xhr.responseText); } catch (e) {}
          if (xhr.status >= 200 && xhr.status < 300) return resolve(data || {});
          const err = new Error((data && (data.detail && (data.detail.detail || data.detail))) || ("HTTP " + xhr.status));
          err.status = xhr.status;
          if (xhr.status === 409 && data && data.detail && data.detail.received != null) err.received = data.detail.received;
          reject(err);
        };
        xhr.onerror = () => reject(new Error("сеть"));
        xhr.ontimeout = () => reject(new Error("таймаут"));
        xhr.send(blob);
      });
    },
    async _vaultUpload(att, file) {
      const sid = this.sessionId;
      att.loading = false; att.vault = true; att.uploading = true; att.upLoaded = 0; att.upTotal = file.size;
      att.vaultStage = "upload";
      try {
        const init = await this.api("/media/upload/init", { method: "POST", body: JSON.stringify({
          session_id: sid, name: att.name, mime: att.mime, size: file.size }) });
        const mid = init.media_id, step = init.chunk_size || 8 * 1048576;
        let off = 0, fails = 0;
        while (off < file.size) {
          if (att._gone) { att.uploading = false; att.vaultStage = ""; return; }   // убрали из поля — бросаем
          try {
            const base = off;
            const r = await this._vaultPut(mid, off, file.slice(off, off + step), (n) => { att.upLoaded = base + n; });
            off = r.received; fails = 0; att.upLoaded = off;
          } catch (e) {
            if (e.received != null) { off = e.received; continue; }
            if (e.status && e.status < 500 && e.status !== 408) throw e;
            if (++fails > 6) throw e;
            await new Promise((ok) => setTimeout(ok, Math.min(30000, 1000 * 2 ** fails)));
            // Обрыв: спрашиваем, сколько дошло, и докачиваем с этого места.
            try { off = (await this.api("/media/upload/" + mid)).received || 0; } catch (er) {}
          }
        }
        const done = await this.api("/media/upload/" + mid + "/complete", { method: "POST" });
        att.media_id = mid; att.duration_ms = done.duration_ms; att.vaultTokens = done.tokens;
        att.uploading = false; att.vaultStage = "gcs"; att.gcsPct = 0;
        await this._vaultWaitGcs(att);
      } catch (e) {
        att.uploading = false; att.error = true; att.vaultStage = "";
        this.showToast("Не удалось загрузить «" + att.name + "»: " + (e.message || e));
      }
    },
    // Копия в хранилище Google: «Отправить» ждёт её — модель получит файл ссылкой.
    async _vaultWaitGcs(att) {
      const until = Date.now() + 60 * 60 * 1000;
      while (!att._gone) {
        if (Date.now() > until) {
          // Час без готовой копии — дальше не ждём: «Отправить» не должна висеть.
          att.vaultStage = "failed";
          this.showToast("Копия «" + att.name + "» в хранилище Google так и не готова — модель файл не увидит.");
          return;
        }
        let st = null;
        try { st = await this.api("/media/v/" + att.media_id + "/info"); } catch (e) {}
        if (st) {
          att.gcsPct = Math.round((st.gcs_progress || 0) * 100);
          if (st.gcs_status === "ready") { att.vaultStage = "ready"; return; }
          if (st.gcs_status === "failed") {
            att.vaultStage = "failed";
            this.showToast("Копия «" + att.name + "» в хранилище Google не удалась — модель файл не увидит. "
              + (st.gcs_error || ""));
            return;
          }
        }
        await new Promise((ok) => setTimeout(ok, 2500));
      }
    },
    vaultMediaUrl(mid) {
      const q = this._authQuery();
      return "/api/media/v/" + mid + (q ? "?" + q : "");
    },
    fmtDur(ms) {
      if (!ms) return "";
      const s = Math.round(ms / 1000), h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
      const p = (n) => String(n).padStart(2, "0");
      return (h ? h + ":" + p(m) : m) + ":" + p(sec);
    },
    // Кольцо загрузки: доля (0..1) и подпись «3,2 / 12,5 МБ».
    upFrac(a) {
      return a && a.upTotal ? Math.min(1, (a.upLoaded || 0) / a.upTotal) : 0;
    },
    upLabel(a) {
      const mb = (x) => (x / 1048576).toFixed(x >= 10 * 1048576 ? 0 : 1).replace(".", ",");
      return a && a.upTotal ? mb(a.upLoaded || 0) + " / " + mb(a.upTotal) + " МБ" : "";
    },
    // Файлы ещё грузятся в черновик — «Отправить» подождёт их (они уйдут ссылкой).
    _awaitDraftUploads() {
      return new Promise((resolve) => {
        const check = () => (this.pendingAttachments.some((a) => a.uploading || a.vaultStage === "gcs")
          ? setTimeout(check, 100) : resolve());
        check();
      });
    },
    // Убрать один файл из черновика чата — только на сервере, не трогая поле
    // ввода: оно могло уже очиститься отправкой (тогда его сохранение стёрло бы
    // черновик, который ещё может вернуться — 409 «идёт ответ»).
    async _draftDropFile(sid, fid) {
      const d = this._draftState();
      d.goneFids.add(fid);
      if (d.sid === sid) d.removed.add(fid);
      for (let attempt = 0; attempt < 3; attempt++) {
        let r;
        try { r = await this._draftReq("GET", sid); } catch (e) { return; }
        if (!r.ok || !r.data) return;
        const files = (r.data.files || []).map((f) => f.fid).filter((x) => x !== fid);
        if (files.length === (r.data.files || []).length) return;
        let w;
        try {
          w = await this._draftReq("PUT", sid, {
            text: r.data.text || "", reply_to_id: r.data.reply_to_id, files,
            base_version: r.data.version, origin: TAB_ID,
          });
        } catch (e) { return; }
        if (w.status !== 409) {
          if (w.ok && w.data && d.sid === sid && d.version === r.data.version) d.version = w.data.version;
          return;
        }
      }
    },
    // «Отправить»: возвращает, из какой версии черновика и с какими его
    // файлами ушло сообщение. Сервер, приняв реплику, уберёт из черновика
    // ровно это (то, что успели набрать после, останется). Здесь «пустое поле»
    // не сохраняем — иначе при отказе («в чате уже идёт ответ») вернувшиеся в
    // поле файлы черновика были бы уже удалены.
    _draftSent(atts, sentText) {
      const d = this._draftState();
      clearTimeout(d.timer); d.timer = null;
      const info = {
        draft_version: d.version,
        draft_fids: (atts || []).filter((a) => a.draftFid).map((a) => a.draftFid),
      };
      for (const a of atts || []) {
        if (a.draftFid) { d.goneFids.add(a.draftFid); d.inflight.add(a.draftFid); }
        else if (!a.localOnly) a._sending = true;
      }
      d.dirty = false;
      d.again = false;
      d.removed = new Set();
      // Сервер ещё держит отправленный текст (до очистки): при слиянии он —
      // «исходник», и не воскреснет поверх следующего сообщения.
      d.baseText = sentText || "";
      d.edits++;
      d.lastSig = this.draftSig;
      return d.off ? {} : info;
    },
    // Исход отправки известен: файлы, догружавшиеся в черновик, пока сообщение
    // уходило, либо убираем из него (принято), либо оставляем (вернулись в поле).
    _draftSendSettled(atts, accepted, sid) {
      const d = this._draftState();
      // Сервер ответил: принятые файлы он сам уберёт из черновика, отказанные
      // вернулись в поле — держать их «в полёте» больше незачем.
      for (const a of atts || []) if (a.draftFid) d.inflight.delete(a.draftFid);
      for (const a of atts || []) {
        // Не отправилось («в чате уже идёт ответ», сбой) — файлы снова в черновике.
        if (!accepted && a.draftFid && !a._gone) d.goneFids.delete(a.draftFid);
        if (!a._sending) continue;
        if (accepted) {
          a._sending = "accepted";
          if (a.draftFid) { a._gone = true; this._draftDropFile(sid, a.draftFid); }
        } else {
          a._sending = false;
        }
      }
    },
    // Файлы черновика с другого устройства — перед отправкой скачиваем.
    // Небольшие — в data:URI (как прочитанные с диска), большие — File для multipart.
    _hydrateDraftFiles() {
      const INLINE_MAX = 6 * 1024 * 1024;
      this._attFiles = this._attFiles || {};
      for (const att of this.pendingAttachments) {
        if (!att.remote || att.data || this._attFiles[att.id] || att.loading || att.error) continue;
        att.loading = true;
        fetch(att.remoteUrl, { headers: this._authHeaders() })
          .then((res) => { if (!res.ok) throw new Error("HTTP " + res.status); return res.blob(); })
          .then((blob) => {
            // Данные теперь здесь: превью — локальное (ссылка на файл черновика
            // перестанет работать, когда сервер очистит черновик после отправки).
            att.remote = false;
            if (blob.size > INLINE_MAX) {
              this._attFiles[att.id] = new File([blob], att.name || "файл", { type: att.mime || blob.type });
              if (att.preview) { try { att.preview = URL.createObjectURL(blob); } catch (e) { att.preview = null; } }
              att.loading = false;
              return;
            }
            const reader = new FileReader();
            reader.onload = () => { att.data = reader.result; att.preview = null; att.loading = false; };
            reader.onerror = () => { att.error = true; att.loading = false; };
            reader.readAsDataURL(blob);
          })
          .catch(() => {
            att.error = true; att.loading = false;
            this.showToast("Не удалось скачать файл черновика: " + att.name);
          });
      }
    },
    // Текст, вернувшийся из хода чата sid, когда открыт уже другой чат («Дописать»
    // не успел): кладём его в черновик ТОГО чата, а не в поле открытого.
    _draftAppendAway(sid, text) {
      const d = this._draftState();
      const mem = this._draftMem[sid] || (this._draftMem[sid] = { text: "", reply: null, atts: [], version: 0, baseText: "" });
      const base = (mem.text || "").replace(/\s+$/, "");
      const prevText = mem.text;
      mem.text = base ? base + "\n\n" + text : text;
      if (d.off) return;
      this._sendAway(sid, {
        text: mem.text, reply_to_id: typeof mem.reply === "number" ? mem.reply : null,
        files: mem.atts.filter((a) => a.draftFid).map((a) => a.draftFid),
      }, mem.version, new Set(), mem.baseText != null ? mem.baseText : prevText);
    },
    // Событие шины: черновик этого чата поменяли на другом устройстве (или сервер
    // убрал отправленное). Свою несохранённую правку не затираем — она
    // сольётся через 409 при сохранении.
    _onDraftEvent(ev) {
      const d = this._draftState();
      if (ev.origin && ev.origin === TAB_ID) return;
      if (ev.session_id !== d.sid || !(ev.version > d.version)) return;
      if (d.dirty || d.savingSid === d.sid || d.uploads) { d.missed = true; return; }
      this._loadDraft(d.sid);
    },
    // Пропущенное (пока сохраняли/грузили) событие черновика — перечитываем, когда освободились.
    _draftCatchUp() {
      const d = this._draftState();
      if (!d.missed || d.dirty || d.savingSid === d.sid || d.uploads || !d.sid) return;
      d.missed = false;
      this._loadDraft(d.sid);
    },
    // Промис, который завершается, когда ВСЕ вложения дочитаны (data готова или ошибка).
    _awaitAttachments() {
      return new Promise((resolve) => {
        const check = () => (this.attachmentsLoading ? setTimeout(check, 60) : resolve());
        check();
      });
    },
    // Убрать неудавшиеся/пустые вложения перед отправкой.
    // Валидное вложение: либо дочитанный data:URI, либо File на диске (multipart).
    _dropBadAttachments() {
      const files = this._attFiles || {};
      this.pendingAttachments = this.pendingAttachments.filter(
        (a) => (a.data || files[a.id] || this._attByRef(a) || a.media_id) && !a.error
      );
    },
    // Подписи блоков хвоста запроса для инспектора контекста.
    tailLabel(key) {
      return ({
        snapshot: "Снимок памяти чата", horae_state: "Хроника: состояние (сцена, NPC, предметы, таблицы)",
        horae_rules: "Хроника: правила тегов", horae_reminder: "Хроника: напоминание формата",
        recalled: "Вспомнившиеся факты", horae_recall: "Вспомнившиеся события",
        manifest: "Список файлов", appearance: "Внешность", web: "Интернет", time: "Время",
        diary: "Дневник и дела", author_note: "Заметка автора", anchor: "Якорь характера",
        post_history: "Инструкции после истории", global: "Общие инструкции", focus: "Фокус ответа",
      })[key] || key;
    },
    debugPurpose(p) {
      const names = { chat: "ход", canvas: "Канвас", summary: "фон: память чата", horae: "фон: Хроника",
        profile: "фон: память о пользователе", director: "режиссёр группы", address: "кому реплика (общий чат)", service: "служебный" };
      return names[p] || p || "";
    },
    // Вернуть в поле файлы неотправленной реплики: к тому, что человек успел
    // прикрепить заново, а не вместо (иначе пропали бы и те, и другие).
    _restoreTurnAtts(pend, bigFiles) {
      this._attFiles = Object.assign(this._attFiles || {}, bigFiles || {});
      const have = new Set(this.pendingAttachments.map((a) => a.id));
      this.pendingAttachments = [...(pend || []).filter((a) => !have.has(a.id)), ...this.pendingAttachments];
    },
    // Вложение уйдёт ссылкой на файл черновика (уже на сервере), а не байтами.
    _attByRef(a) {
      return !!(a && a.draftFid && !a.uploading && !a.localOnly && !this._draftState().off);
    },
    // Чистый payload для бэкенда: только поля AttachmentIn (без служебных id/size/loading).
    // Файловые (без data) вложения сюда не попадают — их шлёт multipart-путь send().
    _cleanAtts(list) {
      return list.filter((a) => a.data || a.media_id)
        .map((a) => (a.media_id ? { type: a.type, mime: a.mime, name: a.name, media_id: a.media_id }
          : { type: a.type, data: a.data, mime: a.mime, name: a.name }));
    },
    onAttach(e) {
      this.addFiles(e.target.files);   // несколько файлов сразу
      e.target.value = "";
    },
    // Вставка из буфера обмена (Ctrl+V): скриншоты и скопированные картинки/файлы
    // прикрепляются как вложения; обычный текст вставляется как всегда.
    onPaste(e) {
      const items = (e.clipboardData && e.clipboardData.items) || [];
      const files = [];
      for (const it of items) {
        if (it.kind === "file") {
          const f = it.getAsFile();
          if (f) files.push(f);
        }
      }
      if (files.length) {
        e.preventDefault(); // не вставляем «мусорный» текст рядом с картинкой
        this.addFiles(files);
      }
    },
    // Drag&drop файла в окно чата — прикрепляем к текущему сообщению (как стейт).
    onDrop(e) {
      this.dragOver = false;
      if (!this.sessionId) return;
      const files = e.dataTransfer && e.dataTransfer.files;
      if (files && files.length) this.addFiles(files);
    },

    // ---------- Запись голоса: конвертация в MP3 (webm нейросеть не понимает) ----------
    // MediaRecorder в Chrome/Edge пишет audio/webm (Opus), а Gemini принимает
    // wav/mp3/ogg/flac/aac. Поэтому запись перекодируем: декодируем в PCM
    // (decodeAudioData умеет webm/ogg) и кодируем в MP3 через lamejs (моно, 128 кбит/с).
    async _decodeToPcm(blob) {
      const AC = window.AudioContext || window.webkitAudioContext;
      const ctx = new AC();
      try {
        return await ctx.decodeAudioData(await blob.arrayBuffer());
      } finally {
        if (ctx.close) try { ctx.close(); } catch (e) {}
      }
    },
    _bufferToInt16Mono(buf) {
      const n = buf.length;
      const c0 = buf.getChannelData(0);
      const c1 = buf.numberOfChannels > 1 ? buf.getChannelData(1) : null;
      const out = new Int16Array(n);
      for (let i = 0; i < n; i++) {
        let s = c1 ? (c0[i] + c1[i]) * 0.5 : c0[i];
        s = Math.max(-1, Math.min(1, s));
        out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
      }
      return out;
    },
    _encodeMp3(int16, sampleRate) {
      const enc = new lamejs.Mp3Encoder(1, sampleRate, 128);
      const parts = [];
      for (let i = 0; i < int16.length; i += 1152) {
        const b = enc.encodeBuffer(int16.subarray(i, i + 1152));
        if (b.length) parts.push(new Uint8Array(b)); // lamejs отдаёт Int8Array
      }
      const end = enc.flush();
      if (end.length) parts.push(new Uint8Array(end));
      return new Blob(parts, { type: "audio/mp3" });
    },
    _encodeWav(buf) {
      // Запасной вариант, если lamejs недоступен: PCM16 моно WAV (тоже понятен модели).
      const int16 = this._bufferToInt16Mono(buf);
      const sr = buf.sampleRate;
      const dv = new DataView(new ArrayBuffer(44 + int16.length * 2));
      const wr = (o, s) => { for (let i = 0; i < s.length; i++) dv.setUint8(o + i, s.charCodeAt(i)); };
      wr(0, "RIFF"); dv.setUint32(4, 36 + int16.length * 2, true); wr(8, "WAVE");
      wr(12, "fmt "); dv.setUint32(16, 16, true); dv.setUint16(20, 1, true); dv.setUint16(22, 1, true);
      dv.setUint32(24, sr, true); dv.setUint32(28, sr * 2, true); dv.setUint16(32, 2, true); dv.setUint16(34, 16, true);
      wr(36, "data"); dv.setUint32(40, int16.length * 2, true);
      for (let i = 0; i < int16.length; i++) dv.setInt16(44 + i * 2, int16[i], true);
      return new Blob([dv], { type: "audio/wav" });
    },
    async _voiceToCompatible(blob) {
      // webm/ogg -> mp3 (lamejs) -> wav (fallback) -> исходник (крайний случай).
      const buf = await this._decodeToPcm(blob);
      await this.ensureLame();   // библиотека подгружается лениво, дождёмся её
      if (window.lamejs && lamejs.Mp3Encoder) {
        return { blob: this._encodeMp3(this._bufferToInt16Mono(buf), buf.sampleRate), ext: "mp3", mime: "audio/mp3" };
      }
      return { blob: this._encodeWav(buf), ext: "wav", mime: "audio/wav" };
    },
    // Можно ли писать звук компьютера: нужен показ экрана со звуком
    // (Chrome/Edge на компьютере). На телефоне такого нет.
    canRecSystem() {
      return !!(navigator.mediaDevices && navigator.mediaDevices.getDisplayMedia) && !this.coarse;
    },
    toggleRecSystem() {
      this.recSystem = !this.recSystem;
      try { localStorage.setItem("recSystem", this.recSystem ? "1" : "0"); } catch (e) {}
      if (this.recSystem) {
        this.showToast("Звук компьютера: при записи браузер спросит, что показать. Выберите «Весь экран» "
          + "и включите «Поделиться системным звуком» (или вкладку со звуком). Лучше в наушниках.");
      }
    },
    // Звук компьютера — дорожка показа экрана. Видео сразу останавливаем:
    // нужен только звук. null — человек отказался или звука не дали.
    async _systemAudioStream() {
      let disp;
      try {
        disp = await navigator.mediaDevices.getDisplayMedia({
          video: true,
          audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false },
          systemAudio: "include", selfBrowserSurface: "exclude", surfaceSwitching: "exclude",
        });
      } catch (e) {
        this.showToast("Звук компьютера не подключён (" + (e.message || e.name) + ") — пишу только микрофон.");
        return null;
      }
      disp.getVideoTracks().forEach((t) => t.stop());
      if (!disp.getAudioTracks().length) {
        disp.getTracks().forEach((t) => t.stop());
        this.showToast("Браузер не дал звук: выберите «Весь экран» и включите «Поделиться системным звуком» "
          + "(звук отдельного окна Windows не отдаёт). Пишу только микрофон.");
        return null;
      }
      return disp;
    },
    async toggleRecord() {
      if (this.recording) {
        // Остановка: onstop соберёт чанки, перекодирует и добавит аудио во вложения.
        this.mediaRecorder && this.mediaRecorder.stop();
        return;
      }
      // Кодировщик тянем ПАРАЛЛЕЛЬНО с записью, а не ждём его здесь: пока
      // пользователь говорит, библиотека успевает догрузиться незаметно.
      this.ensureLame();
      // Показ экрана просим ПЕРВЫМ, пока жив жест нажатия: после ожидания
      // разрешения на микрофон браузер мог бы отказать без клика.
      const disp = this.recSystem && this.canRecSystem() ? await this._systemAudioStream() : null;
      let mic = null, mix = null;
      try {
        mic = await navigator.mediaDevices.getUserMedia({ audio: true });
        let stream = mic;
        if (disp) {
          // Микрофон и звук компьютера — в одну дорожку.
          const AC = window.AudioContext || window.webkitAudioContext;
          mix = new AC();
          const dest = mix.createMediaStreamDestination();
          mix.createMediaStreamSource(mic).connect(dest);
          mix.createMediaStreamSource(new MediaStream(disp.getAudioTracks())).connect(dest);
          stream = dest.stream;
        }
        const releaseAll = () => {
          [mic, disp].forEach((s) => s && s.getTracks().forEach((t) => t.stop()));
          if (mix && mix.close) try { mix.close(); } catch (e) {}
        };
        this.recChunks = [];
        this.mediaRecorder = new MediaRecorder(stream);
        this.mediaRecorder.ondataavailable = (ev) => {
          if (ev.data.size > 0) this.recChunks.push(ev.data);
        };
        this.mediaRecorder.onstop = async () => {
          releaseAll(); // отпускаем микрофон и показ экрана
          const withSystem = this.recWithSystem;
          this.recording = false;
          this.recWithSystem = false;
          const src = new Blob(this.recChunks, { type: this.mediaRecorder.mimeType || "audio/webm" });
          const recSid = this.sessionId;   // запись — в черновик ЭТОГО чата, даже если пока кодируем, откроют другой
          // Плашка со спиннером сразу — конвертация в MP3 занимает мгновение.
          const raw = {
            id: (this._attSeq = (this._attSeq || 0) + 1),
            type: "audio", mime: "audio/mp3",
            name: withSystem ? "Запись разговора.mp3" : "Голосовое сообщение.mp3",
            size: 0, data: null, loading: true, error: false,
          };
          this.pendingAttachments.push(raw);
          const att = this.pendingAttachments[this.pendingAttachments.length - 1];
          try {
            const { blob, ext, mime } = await this._voiceToCompatible(src);
            if (blob.size > 15 * 1048576) {
              // Длинная запись (разговор на час) — через Media Vault: кусками и
              // ссылкой, а не base64 в памяти браузера и в запросе (2.32.0).
              const i = this.pendingAttachments.indexOf(att);
              if (i >= 0) this.pendingAttachments.splice(i, 1);
              const fname = (withSystem ? "Запись разговора." : "Голосовое сообщение.") + ext;
              if (this.sessionId === recSid) this.addFiles([new File([blob], fname, { type: mime })]);
              return;
            }
            att.mime = mime;
            att.name = (withSystem ? "Запись разговора." : "Голосовое сообщение.") + ext;
            att.size = blob.size;
            this._draftUpload(att, blob, att.name, recSid);
            const reader = new FileReader();
            reader.onload = () => { att.data = reader.result; att.loading = false; };
            reader.onerror = () => { att.error = true; att.loading = false; };
            reader.readAsDataURL(blob);
          } catch (e) {
            att.error = true; att.loading = false;
            this.showToast("Не удалось обработать запись: " + e.message);
          }
        };
        this.mediaRecorder.start();
        this.recording = true;
        this.recWithSystem = !!disp;
      } catch (e) {
        [mic, disp].forEach((st) => st && st.getTracks().forEach((t) => t.stop()));
        if (mix && mix.close) try { mix.close(); } catch (er) {}
        this.showToast("Не удалось получить доступ к микрофону: " + e.message);
      }
    },

    // ---------- Аватар персонажа: загрузка файла -> data URI ----------
    onAvatarFile(e) {
      const file = e.target.files[0];
      if (!file || !this.charEdit) return;
      const reader = new FileReader();
      reader.onload = () => { this.charEdit.avatar_path = reader.result; };
      reader.readAsDataURL(file);
      e.target.value = "";
    },

    // ---------- Генерация арта (по описанию / последней сцене / общей картине) ----------
    // 2.34.0: арт идёт ВНУТРИ разговора — модель сама рисует инструментом, видит
    // весь контекст, картинка остаётся в её ответе и её можно обсуждать и править.
    // Старый отдельный запрос — только для группы или когда инструмент выключен.
    chatArtOn() {
      return !!(this.params && this.params.image_tool !== false && !this.params.web_access && !this.currentIsGroup
        && !this.isMessengerChat);
    },
    async generateArt(mode) {
      this.artMenu = false;
      if (!this.sessionId) return;
      // «По описанию» — не алерт, а режим: вы пишете описание (+ фото) сообщением.
      if (mode === "prompt") {
        this.composerMode = "art";
        this.chatError = "";
        return;
      }
      if (this.chatArtOn() && !this.streaming) {
        const ask = mode === "scene"
          ? "🎨 Нарисуй кадр по последней сцене: сам составь подробный промпт из разговора (кто, где, свет, ракурс), 16:9."
          : "🎨 Нарисуй общую картину нашей истории: главные герои и место, сам составь подробный промпт, 16:9.";
        this.input = this.input.trim() ? this.input.trim() + "\n\n" + ask : ask;
        this.send();
        return;
      }
      this.chatError = "";
      try {
        await this.api("/sessions/" + this.sessionId + "/image", {
          method: "POST",
          body: JSON.stringify({ prompt: "", mode }),
        });
        await this.loadMessages();
        this.notifyChatListChanged(this.sessionId);   // картинка — новая реплика чата
      } catch (e) {
        // Показываем РЕАЛЬНУЮ ошибку сервера/прокси (а не общую фразу).
        this.chatError = "Арт не удался: " + e.message;
      }
    },
    // Отправка описания арта: текст из поля ввода + прикреплённые фото идут в генерацию.
    async sendArt() {
      const desc = this.input.trim();
      if (!desc && this.pendingAttachments.length === 0) return;
      if (this.chatArtOn()) {
        // Описание уходит обычной репликой — модель нарисует инструментом, фото
        // из поля станут референсами (u0, u1…).
        this.composerMode = "text";
        this.input = "🎨 Нарисуй: " + (desc || "по приложенным фото");
        return this.send();
      }
      // Чат, где нажали: пока дочитываются файлы, могли открыть другой — тогда
      // не отправляем (описание и файлы остаются в черновике своего чата).
      const sid = this.sessionId;
      this._hydrateDraftFiles();
      if (this.attachmentsLoading) {  // ждём дочитывания прикреплённых фото-референсов
        this.waitingFiles = true;
        await this._awaitAttachments();
        this.waitingFiles = false;
        if (this.switchingChat || this.sessionId !== sid) return;
      }
      this._dropBadAttachments();
      this.chatError = "";
      const attachments = this._cleanAtts(this.pendingAttachments);
      this.input = "";
      this.pendingAttachments = [];
      this.composerMode = "text";
      this.resetComposerHeight();
      try {
        // Фото-референсы могут быть тяжёлыми — грузим с прогрессом.
        await this._postWithProgress("/sessions/" + sid + "/image",
          { prompt: desc, mode: "prompt", attachments });
        if (this.sessionId === sid) await this.loadMessages();
        this.notifyChatListChanged(sid);
      } catch (e) {
        this.chatError = "Арт не удался: " + e.message;
      }
    },

    // ---------- Арт по конкретному сообщению чата ----------
    async artFromMessage(m) {
      if (!this.sessionId) return;
      this.chatError = "";
      try {
        await this.api("/sessions/" + this.sessionId + "/image", {
          method: "POST",
          body: JSON.stringify({ mode: "scene", from_message_id: m.id }),
        });
        await this.loadMessages();
        this.notifyChatListChanged(this.sessionId);
      } catch (e) {
        this.chatError = "Арт не удался: " + e.message;
      }
    },

    // ---------- Аватарки в чате ----------
    // Аватар участника группового чата по имени (реплики группы несут speaker_name).
    memberAvatar(name) {
      const g = this.currentGroup;
      const mem = g && (g.members || []).find((x) => x.name === name);
      return this.imgSrc((mem && mem.avatar_path) || "");
    },
    // Аватар для пузыря сообщения: ассистент — персонаж/участник группы,
    // пользователь — персона этого чата или аватар профиля.
    // Реплика другого человека в общем чате (2.27.0).
    isOtherHuman(m) {
      return !!(m && m.role === "user" && m.author && m.author.id && m.author.id !== this.myUserId && this.isSharedChat);
    },
    msgAvatar(m) {
      if (this.isOtherHuman(m)) return this.imgSrc(m.author.avatar || "");
      if (m.role === "assistant") {
        return (m.speaker_name && this.memberAvatar(m.speaker_name))
          || this.imgSrc((this.sharedView && this.sharedView.character_avatar)
            || (this.selectedCharacter && this.selectedCharacter.avatar_path) || "");
      }
      const p = this.personas.find((x) => x.id === this.sessionPersonaId);
      return this.imgSrc((p && p.avatar_path) || (this.currentUserObj && this.currentUserObj.avatar_path) || "");
    },
    // Буква-заглушка, когда аватарки нет (первая буква имени).
    msgAvatarLetter(m) {
      let name;
      if (this.isOtherHuman(m)) {
        name = m.author.name;
      } else if (m.role === "assistant") {
        name = m.speaker_name
          || (this.sharedView && this.sharedView.character_name)
          || (this.selectedCharacter && this.selectedCharacter.name) || "ИИ";
      } else {
        const p = this.personas.find((x) => x.id === this.sessionPersonaId);
        name = (p && p.name) || (this.currentUserObj && this.currentUserObj.username) || "Вы";
      }
      return (name || "?").charAt(0).toUpperCase();
    },

    // ---------- Ответ на конкретное сообщение ----------
    replyTo(m) { this.replyToId = m.id; },
    cancelReply() { this.replyToId = null; },
    quoteOf(id) {
      const m = this.messages.find((x) => x.id === id);
      return m ? (m.content || "").slice(0, 90) : "";
    },

    // ---------- Функция «Продолжить» ----------
    continueReply() {
      if (!this.connected || this.streaming) return;
      const clientId = this._beginTurn("");
      this._wsSend({ type: "continue", params: this.params, client_id: clientId });
      this._armAccept(clientId);
    },

    // ---------- Фон чата ----------
    async setBackground(value) {
      this.sessionBg = value;
      this.bgPicker = false;
      const sid = this.sessionId;
      if (sid) {
        await this.api("/sessions/" + sid, {
          method: "PATCH",
          body: JSON.stringify({ background: value }),
        });
        this._patchSessionRow(sid, { background: value });
      }
    },
    uploadBackground(e) {
      const file = e.target.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => this.setBackground(reader.result);
      reader.readAsDataURL(file);
      e.target.value = "";
    },

    // ---------- Импорт чата из SillyTavern (.jsonl) ----------
    async importChat(e) {
      const file = e.target.files[0];
      if (!file) return;
      const form = new FormData();
      form.append("file", file);
      const res = await fetch("/api/sessions/import", { method: "POST", body: form, headers: this.authHeaders() });
      e.target.value = "";
      if (!res.ok) {
        let detail = "код " + res.status;
        try { const j = await res.json(); if (j && j.detail) detail = j.detail; } catch (e) {}
        this.showToast("Не удалось импортировать чат: " + detail);
        return;
      }
      const data = await res.json();
      await this.loadCharacters();
      this.selectedCharacterId = data.character_id;
      const ce = this.characters.find((c) => c.id === data.character_id);
      this.charEdit = ce ? { ...ce, generation_params: ce.generation_params || {}, voice: ce.voice ? JSON.parse(JSON.stringify(ce.voice)) : null } : null;
      await this.syncChatList(data.session_id);
      await this.openSession({ id: data.session_id });
      await this.loadHorae();
      // Явно сообщаем, что импортировалось, в т.ч. подхватилась ли память Horae.
      let msg = (data.native ? "Чат AiChat импортирован. " : "") + "Сообщений: " + data.count + ".";
      if (data.native) {
        if (data.horae_saved) {
          msg += "\n🧠 Записи памяти восстановлены (записей: " + data.horae_saved + ") — «Память» → «Лорбук».";
          this.openMemory("lore");
        }
      } else if (data.horae_structured > 0) {
        // Разобранные данные Horae (время, место, персонажи…) легли в сами
        // сообщения, и снимок-запись сервер тогда не пишет (horae_saved = false):
        // без этой ветки тост ниже соврал бы «данных Horae не найдено».
        const n = data.horae_structured;
        msg += "\n🕰 Horae: перенесены данные " + n + " " + this.plural(n, "ответа", "ответов", "ответов")
          + " (время, место, персонажи, предметы, события) — вкладка «Память».";
        this.openMemory("state");
      } else if (data.horae_saved) {
        msg += "\n🧠 Память Horae подхвачена: снимок состояния сохранён как always_on-запись этого чата («Память» → «Лорбук»).";
        this.openMemory("lore"); // сразу показываем, что сохранилось
      } else {
        msg += "\nДанных Horae в файле не найдено — снимок состояния не сохранён.";
      }
      this.showToast(msg);
    },

    // ---------- Сохранение настроек интерфейса в системе (БД) ----------
    async loadUiPrefs(applyParams = true, prefetched) {
      const ui = prefetched !== undefined ? prefetched : await this.api("/settings/ui");
      // Сработала ли разовая миграция: тогда её флаг надо записать сразу, а не
      // ждать, пока человек сам что-нибудь поменяет (флаги пишет saveUiPrefs).
      let migrated = false;
      if (applyParams && ui && ui.params) this.params = this._stripLegacyParams({ ...this.params, ...ui.params });
      // Мягкая миграция старых сохранённых настроек.
      if (applyParams) {
        // Прежний дефолт max_tokens=1024 резал ответы (особенно с рассуждениями).
        if (!this.params.max_tokens || this.params.max_tokens <= 1024) this.params.max_tokens = 8192;
        // Пустое окно — не выбор человека, а поломка профиля: чиним всегда.
        if (!this.params.context_tokens) this.params.context_tokens = 200000;
        // Сохранённое окно в 1 млн — прошлый дефолт «максимум Gemini». Он незаметно
        // уводил КАЖДЫЙ ход в удвоенный тариф (у Gemini вход свыше ~200 тыс. стоит
        // вдвое), поэтому один раз опускаем до 200к. «Один раз» раньше было только
        // в комментарии: проверка шла на каждой загрузке и сбрасывала и 1 млн,
        // выставленный вручную. Теперь её закрывает флаг ctx_budget_v.
        if (ui && ui.ctx_budget_v !== 2) {
          if (this.params.context_tokens === 1000000) this.params.context_tokens = 200000;
          migrated = true;
        }
        // Новые настройки экономии могли не сохраниться в старых профилях.
        if (this.params.knowledge_chars == null) this.params.knowledge_chars = 60000;
        // Окно файлов (2.11.0): в профилях до него ключа нет. Выбранный режим
        // расхода даёт своё значение («Максимум» — как раньше, все файлы),
        // иначе 10. Только когда ключа нет: null — осознанное «как на сервере».
        if (ui && ui.params && !("files_window" in ui.params)) {
          const m = this.economyModes.find((x) => Number(this.params.context_tokens) === x.v.context_tokens
            && Number(this.params.knowledge_chars) === x.v.knowledge_chars);
          this.params.files_window = m ? m.v.files_window : 10;
        }
        // Настройки обхода цензуры (появились в 1.13.0). Порог доставляем только
        // тем, у кого Zero-Censorship РЕАЛЬНО включён: иначе эта строка молча
        // возвращала бы «off» и новым профилям, у которых фильтры стандартные.
        if (this.params.disable_safety && !this.params.safety_preset) {
          this.params.safety_preset = "off";
        }
        if (!this.params.safety_overrides) this.params.safety_overrides = {};
      }
      // Что saveUiPrefs запишет в ctx_budget_v. «2» — только если миграцию
      // бюджета выше и правда проверили. С пресетом по умолчанию (applyParams =
      // false) params задаёт пресет, сохранённые ui.params не читаются, и флаг
      // «сделано» закрыл бы миграцию, так её и не проверив: снимут пресет —
      // сохранённый 1 млн останется. Тогда флаг уходит в PUT таким, каким
      // лежал (не было — не будет и в PUT). Поле с _: Vue его не проксирует.
      this._ctxBudgetV = applyParams ? 2 : ui ? ui.ctx_budget_v : undefined;
      if (ui && ui.jailbreak) {
        this.jailbreak = {
          enabled: !!ui.jailbreak.enabled,
          text: ui.jailbreak.text || "",
          presets: Array.isArray(ui.jailbreak.presets) ? ui.jailbreak.presets : [],
        };
      }
      if (ui && Number(ui.message_preload) > 0) this.messagePreload = Number(ui.message_preload);
      if (ui && "auto_summary" in ui) this.autoSummary = ui.auto_summary !== false;
      if (ui && ui.group_reply_delay != null) this.groupReplyDelay = Number(ui.group_reply_delay);
      if (ui && ui.summary_every != null) this.summaryEvery = Number(ui.summary_every);
      if (ui && ui.memory_window != null) this.memoryWindow = Number(ui.memory_window);
      // Окно по умолчанию выросло с 20 до 50 (мастер-память, 2.5.0). Сохранённое
      // 20 почти всегда — прежний дефолт, а не выбор, поэтому один раз поднимаем
      // его до 50. После флага memory_defaults_v 20 снова можно выставить руками.
      if (ui && ui.memory_defaults_v !== 2) {
        if (ui.memory_window == null || Number(ui.memory_window) === 20) this.memoryWindow = 50;
        migrated = true;
      }
      if (ui && "horae_facts" in ui) this.horaeFacts = ui.horae_facts !== false;
      // Параметры пакетов: ключ есть — его выбрал человек, он и главный. Нет —
      // поле ждёт status().settings (умолчание сервера из .env, _applyMemSettings)
      // и в «ui» не пишется. Какие ключи выбраны — в поле с _: Vue его не
      // проксирует, а в шаблоне признак не нужен.
      const mine = {};
      for (const [key, field] of MEM_UI_FIELDS) {
        if (ui && ui[key] != null) { this[field] = Number(ui[key]); mine[key] = true; }
      }
      this._memUiSet = mine;
      if (migrated) this.saveUiPrefs();
    },
    // ---------- Закрепление чатов и персонажей ----------
    // После переключения перечитываем список, а не правим флаг у строки на месте:
    // pinned_at назначает сервер («сейчас» в момент закрепления), и порядок
    // среди закреплённых без него не восстановить. Сам порядок единого списка
    // считает sortChats по тем же правилам, что и сервер для каждого вида.
    async togglePinSession(s) {
      const next = !s.pinned;
      try {
        await this.api("/sessions/" + s.id, {
          method: "PATCH",
          body: JSON.stringify({ pinned: next }),
        });
        await this.syncChatList(s.id);
        this.showToast(next ? "📌 Чат закреплён наверху" : "Чат откреплён");
      } catch (e) {
        this.showToast("Не удалось закрепить: " + e.message);
      }
    },
    async togglePinCharacter(c) {
      const next = !c.pinned;
      try {
        await this.api("/characters/" + c.id, {
          method: "PATCH",
          body: JSON.stringify({ pinned: next }),
        });
        await this.loadCharacters();
        this.showToast(next ? "📌 Персонаж закреплён наверху" : "Персонаж откреплён");
      } catch (e) {
        this.showToast("Не удалось закрепить: " + e.message);
      }
    },
    // Компактная отметка времени для списка: сегодня — часы, эта неделя — день,
    // раньше — дата. Длинные строки в узком сайдбаре не помещаются.
    shortWhen(iso) {
      if (!iso) return "";
      const d = new Date(iso);
      if (isNaN(d)) return "";
      const now = new Date();
      const sameDay = d.toDateString() === now.toDateString();
      if (sameDay) return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      const days = Math.floor((now - d) / 86400000);
      if (days < 7) return d.toLocaleDateString([], { weekday: "short" });
      return d.toLocaleDateString([], { day: "2-digit", month: "2-digit" });
    },

    toggleAssistantMode() {
      this.params.assistant_mode = !this.params.assistant_mode;
      this.saveUiPrefs();
      this.showToast(this.params.assistant_mode
        ? "🎓 Режим ассистента: персонаж не отыгрывает, а выполняет задачу"
        : "🎭 Отыгрыш вернулся");
    },
    saveUiPrefs() {
      // Дебаунс, чтобы не дёргать сервер на каждое движение ползунка.
      clearTimeout(this._uiSaveTimer);
      this._uiSaveTimer = setTimeout(() => {
        // Параметры пакетов — только выбранные человеком (MEM_UI_FIELDS);
        // undefined JSON.stringify опускает, и сервер берёт умолчание из .env.
        const mine = this._memUiSet || {};
        // Монитор токенов ждёт именно ответа PUT: окно и бюджет снимка сервер
        // читает из «ui», и пересчёт до сохранения показал бы старые числа.
        const refreshCtx = this._ctxAfterSave;
        this._ctxAfterSave = false;
        const refreshMem = this._memAfterSave;
        this._memAfterSave = false;
        this.api("/settings/ui", {
          method: "PUT",
          body: JSON.stringify({
            // В чате со своим пресетом сохраняем обычные параметры, а не его:
            // пресет чата не должен стать умолчанием для остальных чатов.
            params: this._chatPresetOn != null && this._baseParams ? this._baseParams : this.params,
            message_preload: this.msgPageSize,
            auto_summary: this.autoSummary,
            group_reply_delay: this.groupReplyDelay,
            summary_every: this.summaryEvery,
            memory_window: this.memoryWindow,
            horae_facts: this.horaeFacts,
            memory_batch: mine.memory_batch ? this.memoryBatch : undefined,
            memory_delay_ms: mine.memory_delay_ms ? this.memoryDelayMs : undefined,
            memory_snapshot_tokens: mine.memory_snapshot_tokens ? this.memorySnapshotTokens : undefined,
            // Флаги разовых миграций (см. loadUiPrefs). PUT заменяет значение
            // целиком: не допиши их сюда — следующее же сохранение стёрло бы
            // флаги, и миграции снова перетёрли бы окно 20 и бюджет 1 млн.
            // ctx_budget_v — из loadUiPrefs: миграцию бюджета проверяют не на
            // каждом пути загрузки. undefined JSON.stringify просто опускает.
            memory_defaults_v: 2,
            ctx_budget_v: this._ctxBudgetV,
            jailbreak: this.jailbreak,
          }),
        }).then(() => {
          if (refreshCtx) this.loadCtxStats();
          if (refreshMem) this.loadMemStatus();
        }).catch(() => {});
      }, 600);
    },
    // Поле «Размер пакета», «Пауза» или «Бюджет снимка» изменил человек: с
    // этого момента ключ его, пишется в «ui» и главнее умолчания сервера.
    // То же значение, что уже стоит (мусор в поле numFromInput возвращает
    // прежним), изменением не считаем — иначе случайный Enter в поле навсегда
    // закрепил бы умолчание и отрезал .env.
    setMemPref(key, value) {
      const f = MEM_UI_FIELDS.find((x) => x[0] === key);
      if (!f || value === this[f[1]]) return;
      this[f[1]] = value;
      this._memUiSet = { ...(this._memUiSet || {}), [key]: true };
      // Бюджет снимка меняет разбивку хода — монитор перечитываем после PUT.
      if (key === "memory_snapshot_tokens") this._ctxAfterSave = true;
      this.saveUiPrefs();
    },
    // Активное окно: поле и пресеты. После сохранения монитор токенов
    // перечитывается — иначе он до следующего хода показывал бы прежнее окно.
    setMemoryWindow(value) {
      if (value === this.memoryWindow) return;
      this.memoryWindow = value;
      this._ctxAfterSave = true;
      this.saveUiPrefs();
    },
    // Поля параметров пакетов, которые человек не трогал, показывают то, с чем
    // сервер работает на самом деле: status().settings — это «ui», а без ключа
    // — MEMORY_* из .env. Раньше поле показывало умолчание клиента, и после
    // MEMORY_SNAPSHOT_TOKENS=6000 в .env панель уверяла, что бюджет 12 000.
    _applyMemSettings(s) {
      if (!s || typeof s !== "object") return;
      const mine = this._memUiSet || {};
      for (const [key, field, skey] of MEM_UI_FIELDS) {
        const v = Number(s[skey]);
        if (!mine[key] && s[skey] != null && Number.isFinite(v)) this[field] = v;
      }
    },

    // ---------- Пресеты параметров ----------
    async loadPresets(prefetched) {
      this.presets = (prefetched !== undefined ? prefetched : await this.api("/presets")) || [];
      if (this._presetsReady) this._syncChatPreset();
    },
    // Пресет чата (2.24.0). Открыли чат со своим пресетом — параметры берутся из
    // него поверх обычных (запомненных); ушли в чат без пресета — обычные
    // возвращаются. Правки параметров в таком чате — временные, на этот заход.
    _syncChatPreset() {
      if (!this._presetsReady) return;
      const id = this.sessionId ? this.sessionPresetId : null;
      // Свой список — первым (там свежие правки пресета); нет в нём — пресет,
      // пришедший с чатом (чужой личный в общем чате, 2.26.2).
      let p = id ? this.presets.find((x) => x.id === id) : null;
      if (!p && id && this.sessionPreset && this.sessionPreset.id === id) p = this.sessionPreset;
      const key = p ? p.id : null;
      if (key === (this._chatPresetOn ?? null)) return;
      if (p) {
        if (this._chatPresetOn == null) this._baseParams = JSON.parse(JSON.stringify(this.params));
        this._chatPresetOn = p.id;
        this.params = this._stripLegacyParams({ ...JSON.parse(JSON.stringify(this._baseParams)), ...JSON.parse(JSON.stringify(p.params || {})) });
      } else {
        if (this._chatPresetOn != null && this._baseParams) this.params = this._baseParams;
        this._chatPresetOn = null;
        this._baseParams = null;
      }
    },
    async setChatPreset(value) {
      const sid = this.sessionId;
      if (!sid) return;
      const id = Number(value) || null;
      try {
        await this.api("/sessions/" + sid, { method: "PATCH", body: JSON.stringify({ preset_id: id || 0 }) });
      } catch (e) {
        this.showToast("Не вышло: " + e.message);
        return;
      }
      const p = id && this.presets.find((x) => x.id === id);
      const preset = p ? { id: p.id, name: p.name, params: p.params || {} } : null;
      this._patchSessionRow(sid, { preset_id: id, preset });
      if (this.sessionId !== sid) return;
      this.sessionPreset = preset;
      this.sessionPresetId = id;
      this.showToast(p ? "💬 В этом чате теперь «" + p.name + "»" : "Пресет чата снят — здесь обычный");
    },
    async savePreset() {
      const name = this.presetName.trim() || (await this.askPrompt("Название пресета", { placeholder: "Например: Творческий" }));
      if (!name) return;
      const body = { name, params: this.params };
      // Флажок «общий» — только для нового пресета: пересохранение под тем же
      // именем меняет параметры, а вид пресета остаётся (иначе общий ⭐ молча
      // стал бы личным и пропал у остальных). Вид меняет кнопка 🌐/🔒.
      const isNew = !this.presets.some((p) => p.name === name);
      if (isNew && this.isAdmin && this.authStatus.accounts_enabled) body.shared = !!this.presetShared;
      try {
        await this.api("/presets", { method: "POST", body: JSON.stringify(body) });
      } catch (e) {
        this.showToast("Пресет не сохранён: " + e.message);
        return;
      }
      this.presetName = "";
      await this.loadPresets();
    },
    // Пресет, который применяется при запуске (2.23.0): свой, а если его нет —
    // общий (⭐, задаёт админ).
    _startupPreset() {
      return this.presets.find((p) => p.my_default) || this.presets.find((p) => p.is_default);
    },
    // Личные «по умолчанию» есть только в режиме аккаунтов: без него один
    // общий ⭐ на всех.
    presetsPersonal() { return !!this.authStatus.accounts_enabled; },
    // Какой пресет сейчас «действует по умолчанию» (обведён): пресет чата, иначе
    // свой 👤, иначе общий ⭐.
    activePresetId() {
      if (this.sessionId && this.sessionPresetId && this.presets.some((x) => x.id === this.sessionPresetId)) return this.sessionPresetId;
      const p = this._startupPreset();
      return p ? p.id : null;
    },
    async toggleMyDefaultPreset(p) {
      try {
        if (p.my_default) await this.api("/presets/default?scope=mine", { method: "DELETE" });
        else await this.api("/presets/" + p.id + "/default?scope=mine", { method: "POST" });
        this.showToast(p.my_default ? "Свой пресет по умолчанию снят — при запуске будет общий"
          : "«" + p.name + "» — ваш пресет по умолчанию");
      } catch (e) {
        this.showToast("Не вышло: " + e.message);
      }
      await this.loadPresets();
    },
    async togglePresetShared(p) {
      try {
        await this.api("/presets", { method: "POST", body: JSON.stringify({ name: p.name, params: p.params, shared: !p.shared }) });
      } catch (e) {
        this.showToast("Не вышло: " + e.message);
      }
      await this.loadPresets();
    },
    applyPreset(p) { this.params = this._stripLegacyParams({ ...this.params, ...p.params }); },
    // Убранные настройки (2.8.0): «Файлы в памяти диалога» и возрастное окно
    // файлов. В старых профилях и пресетах ключи остались — выбрасываем их,
    // чтобы не сохранялись снова (сервер их и так игнорирует).
    _stripLegacyParams(params) {
      delete params.history_files_mb;
      delete params.history_files_turns;
      return params;
    },
    async deletePreset(p) {
      try {
        await this.api("/presets/" + p.id, { method: "DELETE" });
        // Сервер снял пресет с чатов — снимаем и здесь: его номер может
        // достаться новому пресету, и тот сам применился бы в этих чатах.
        for (const list of [this.sessions, this.allSessions, this.groups, this.sharedSessions]) {
          for (const row of list || []) if (row.preset_id === p.id) { row.preset_id = null; row.preset = null; }
        }
        if (this.sessionPresetId === p.id) { this.sessionPresetId = null; this.sessionPreset = null; }
        if (this._chatPreviewCard && this._chatPreviewCard.preset_id === p.id) this._chatPreviewCard.preset_id = null;
        this._saveChatSoon();
      } catch (e) {
        this.showToast("Не удалён: " + e.message);
      }
      await this.loadPresets();
    },
    async setDefaultPreset(p) {
      try {
        if (p.is_default) await this.api("/presets/default?scope=global", { method: "DELETE" });
        else await this.api("/presets/" + p.id + "/default?scope=global", { method: "POST" });
      } catch (e) {
        this.showToast("Не вышло: " + e.message);
      }
      await this.loadPresets();
    },

    // ---------- Подключение к LiteLLM ----------
    async loadConnection(prefetched) {
      this.connection = prefetched !== undefined ? prefetched : await this.api("/settings/connection");
      if (!this.params.model) this.params.model = this.connection.default_model || "";
    },
    async saveConnection() {
      const w = Number(this.connection.model_wait);
      this.connection.model_wait = Number.isFinite(w) && w > 0 ? Math.round(w) : 0;
      this.connection = await this.api("/settings/connection", { method: "PUT", body: JSON.stringify(this.connection) });
      this.connStatus = "Сохранено";
      this.connOk = true;
    },
    // ---------- Маршрутизация задач и Media Vault (2.41.0) ----------
    secondPrefix() {
      const a = (this.connection && this.connection.accounts || []).find((x) => x.prefix);
      return a ? a.prefix : "";
    },
    routingModels() {
      const base = [...new Set([...(this.models || []), "veo-3.1-fast-generate-001", "veo-3.1-generate-001",
        "veo-3.1-lite-generate-001", "lyria-002", "gemini-3-pro-image", "gemini-2.5-flash-image"])];
      const out = ["@chat", ...base];
      for (const a of (this.connection && this.connection.accounts) || []) {
        if (a.prefix) base.forEach((m) => { if (!m.includes("/")) out.push(a.prefix + m); });
      }
      return out;
    },
    async refreshModels() {
      this.modelsLoading = true;
      try {
        const r = await this.api("/models");
        if (r.ok) { this.models = r.models; this.showToast("Моделей в прокси: " + r.models.length); }
        else this.showToast("Список моделей не загрузился: " + r.error);
      } catch (e) { this.showToast("Список моделей не загрузился: " + e.message); }
      finally { this.modelsLoading = false; }
    },
    async loadVaultCfg() {
      try { this.vaultCfg = await this.api("/admin/vault"); } catch (e) { this.showToast("Vault: " + e.message); }
    },
    async saveVaultCfg() {
      const c = this.vaultCfg;
      if (!c) return;
      try {
        this.vaultCfg = await this.api("/admin/vault", { method: "PUT", body: JSON.stringify({
          bucket: c.bucket, owner_prefix: c.owner_prefix, creds_path: c.creds_path, delivery: c.delivery,
          public_url: c.public_url, link_ttl: c.link_ttl, creds_json: this.vaultJson || "",
          clear_creds_json: !!this.vaultClearJson }) });
        this.vaultJson = ""; this.vaultClearJson = false;
        this.showToast("Vault сохранён — действует сразу");
      } catch (e) { this.showToast("Vault не сохранён: " + e.message); }
    },
    // ---------- Голос персонажа: озвучка реплик (2.39.0) ----------
    // Озвучка сообщения, если она про текущий текст (после свайпа/правки — нет).
    ttsOf(m) {
      const t = m && m.tts;
      if (!t) return null;
      const map = this._ttsSeen || (this._ttsSeen = new WeakMap());
      const raw = Vue.toRaw(t);
      if (!map.has(raw)) map.set(raw, m.content);
      return map.get(raw) === m.content ? t : null;
    },
    async speakMessage(m, opts = {}) {
      if (!m || typeof m.id !== "number" || this.ttsBusy[m.id]) return;
      if (this.ttsOf(m) && !opts.force && opts.text == null) {   // уже озвучено — играем сразу
        this.ttsPlay = { ...this.ttsPlay, [m.id]: Date.now() };
        return;
      }
      this.ttsBusy = { ...this.ttsBusy, [m.id]: true };
      const sent = m.content;   // озвучка — про ЭТОТ текст; сменили вариант, пока ждали, — не про него
      try {
        const body = { message_id: String(m.id) };
        if (opts.force) body.force_regenerate = true;
        if (opts.text != null) body.custom_text = opts.text;
        const res = await this.api("/voice/speak-message", { method: "POST", body: JSON.stringify(body) });
        const live = this.messages.find((x) => x.id === m.id) || m;
        live.tts = res;
        (this._ttsSeen || (this._ttsSeen = new WeakMap())).set(Vue.toRaw(live.tts), sent);
        if (live.content === sent) this.ttsPlay = { ...this.ttsPlay, [m.id]: Date.now() };
      } catch (e) {
        this.showToast("Озвучка: " + e.message);
      } finally {
        const b = { ...this.ttsBusy };
        delete b[m.id];
        this.ttsBusy = b;
      }
    },
    ttsFileName(m) {
      const who = m.speaker_name || this.chatCharName || "Озвучка";
      return (who + " — сообщение " + m.id + ".mp3").replace(/[\\/:*?"<>|]+/g, "_");
    },
    charVoice() {
      const c = this.charEdit;
      if (!c) return null;
      if (!c.voice) c.voice = { voice_id: "", voice_name: "", voice_description: "", library_labels: "",
        directing_enabled: true, voice_actions: true, language_code: "ru", apply_text_normalization: "auto",
        voice_settings: { stability: 0.5, similarity_boost: 0.75, style: 0, use_speaker_boost: true, clone_strength: 0 } };
      const v = c.voice;
      if (v.voice_settings && v.voice_settings.clone_strength == null) v.voice_settings.clone_strength = 0;
      return v;
    },
    // Модель озвучки из «Подключения» и её семейство: v4 / v3 / v2 (2.41.0).
    elModelNow() {
      return (this.voiceCfg && this.voiceCfg.model) || this.elModel || "eleven_v4";
    },
    elFamily() {
      const m = this.elModelNow();
      return m.startsWith("eleven_v4") ? "v4" : m.startsWith("eleven_v3") ? "v3" : "v2";
    },
    async ensureVoices(force = false) {
      if (this.elVoices && !force) return;
      this.elVoicesErr = "";
      try {
        const r = await this.api("/voice/voices" + (force ? "?force=true" : ""));
        this.elVoices = r.voices || [];
        this.elModel = r.model || "";
      } catch (e) {
        this.elVoices = null;   // следующий фокус попробует снова
        this.elVoicesErr = e.message;
      }
    },
    filteredVoices() {
      const q = (this.voiceSearch || "").trim().toLowerCase();
      const list = this.elVoices || [];
      return q ? list.filter((v) => ((v.name || "") + " " + (v.description || "")).toLowerCase().includes(q)) : list;
    },
    pickCharVoice(id) {
      const v = this.charVoice();
      const found = (this.elVoices || []).find((x) => x.voice_id === id);
      v.voice_id = id;
      v.voice_name = found ? found.name || "" : "";
      // Метки библиотеки («gender: female…») — отдельно, только для справки: свою
      // актёрскую задачу персонажа по-русски импорт голоса не перезаписывает.
      v.library_labels = found ? (found.description || "") : "";
      this.saveCharacter();
    },
    manualVoiceId() {
      const v = this.charVoice();
      const found = (this.elVoices || []).find((x) => x.voice_id === v.voice_id);
      if (found) v.voice_name = found.name || "";
      else if (!v.voice_id) v.voice_name = "";
      this.saveCharacter();
    },
    voicePreviewUrl() {
      const v = this.charEdit && this.charEdit.voice;
      const found = v && (this.elVoices || []).find((x) => x.voice_id === v.voice_id);
      return (found && found.preview_url) || "";
    },
    async testCharVoice() {
      const c = this.charEdit;
      if (!c || this.voiceTest.busy) return;
      this.voiceTest = { busy: true, audio: "", script: "", cid: c.id };
      try {
        const r = await this.api("/voice/test", { method: "POST", body: JSON.stringify({ character_id: c.id, voice: c.voice }) });
        this.voiceTest = { busy: false, audio: r.audio, script: r.script, cid: c.id };
        this.$nextTick(() => { const a = this.$refs.voiceTestAudio; if (a && this.charEdit && this.charEdit.id === c.id) a.play().catch(() => {}); });
      } catch (e) {
        this.voiceTest = { busy: false, audio: "", script: "", cid: c.id };
        this.showToast("Проба голоса: " + e.message);
      }
    },
    // ---------- Озвучка ElevenLabs (2.37.0) ----------
    async loadVoiceCfg(quiet = false) {
      try { this.voiceCfg = this._voiceSlots(await this.api("/admin/studio/voice")); }
      catch (e) { if (!quiet) this.showToast("Озвучка: " + e.message); }
    },
    // slot — место ключа на сервере: после удаления строк позиции сдвигаются,
    // а сохранённый ключ надо узнать именно по месту, откуда он пришёл.
    _voiceSlots(cfg) {
      (cfg.keys || []).forEach((k, i) => { k.slot = i; });
      return cfg;
    },
    voiceModelLabel(m) {
      return ({
        eleven_v4: "Eleven v4 — самая выразительная (теги, звуки, до 10 000 символов за раз)",
        eleven_v4_turbo: "Eleven v4 Turbo — почти как v4, но быстрее",
        eleven_v3: "Eleven v3 — прошлое поколение (теги)",
        eleven_multilingual_v2: "Multilingual v2 — без тегов",
        eleven_flash_v2_5: "Flash v2.5 — быстрая и дешёвая, без тегов",
      })[m] || m;
    },
    removeVoiceKey(i) {
      const c = this.voiceCfg;
      c.keys.splice(i, 1);
      if (i < c.active) c.active -= 1;
      else if (i === c.active) c.active = 0;
      if (c.active >= c.keys.length) c.active = 0;
    },
    async saveVoiceCfg() {
      const c = this.voiceCfg;
      const keys = c.keys.map((k) => ({ name: k.name, key: (k.key || "").trim(), index: k.hint ? k.slot : null }));
      try {
        this.voiceCfg = this._voiceSlots(await this.api("/admin/studio/voice", { method: "PUT", body: JSON.stringify({
          keys, active: c.active, voices: c.voices, model: c.model }) }));
        this.showToast("Озвучка сохранена");
      } catch (e) { this.showToast("Не сохранилось: " + e.message); }
    },
    async loadRemoteVoices() {
      try { this.remoteVoices = (await this.api("/admin/studio/voice/list", { method: "POST" })).voices || []; }
      catch (e) { this.showToast("Голоса не загрузились: " + e.message); }
    },
    // ---------- Аккаунты Google (2.25.0) ----------
    activeAccountIndex() {
      const n = (this.connection.accounts || []).length;
      const i = Number(this.connection.active_account) || 0;
      return i >= 0 && i < n ? i : 0;
    },
    addAccount() {
      const list = this.connection.accounts || (this.connection.accounts = [{ name: "Основной", prefix: "" }]);
      // Свободный префикс: после удаления «acc2/» новый не должен совпасть с «acc3/».
      let n = 2;
      while (list.some((a) => (a.prefix || "").replace(/\/$/, "") === "acc" + n)) n++;
      list.push({ name: "Аккаунт " + n, prefix: "acc" + n + "/" });
    },
    removeAccount(i) {
      const list = this.connection.accounts || [];
      if (i <= 0 || i >= list.length) return;
      list.splice(i, 1);
      const act = this.activeAccountIndex();
      if (act === i) this.connection.active_account = 0;
      else if (act > i) this.connection.active_account = act - 1;
    },
    async switchAccount(i) {
      try {
        // Сначала сохраняем правки списка (имена, префиксы), потом переключаем.
        // Аккаунт — по префиксу: сервер чистит список (пустые, повторы), и номер
        // после сохранения мог бы указать на соседний аккаунт.
        let prefix = ((this.connection.accounts || [])[i] || {}).prefix || "";
        prefix = prefix.replace(/\s+/g, "");
        if (prefix && !prefix.endsWith("/")) prefix += "/";
        await this.saveConnection();
        if (i > 0 && !prefix) { this.showToast("У аккаунта нет префикса — заполните поле префикса"); return; }
        this.connection = await this.api("/settings/account", { method: "POST", body: JSON.stringify({ prefix }) });
        const a = (this.connection.accounts || [])[this.activeAccountIndex()] || {};
        this.showToast("☁ Аккаунт: " + (a.name || "Основной") + (a.prefix ? " (" + a.prefix + ")" : ""));
        // Карточка «Google Cloud» — про активный аккаунт: перечитываем сразу.
        if (this.gcpVisible) { this.gcpSettingsOpen = false; this.gcp = null; this.loadGcp(true); }
      } catch (e) {
        this.showToast("Не переключилось: " + e.message);
      }
    },
    async testConnection() {
      this.connStatus = "Проверяю...";
      this.connOk = null;
      await this.saveConnection();
      const r = await this.api("/models");
      if (r.ok) {
        this.models = r.models;
        this.connStatus = "OK, моделей: " + r.models.length;
        this.connOk = true;
      } else {
        this.connStatus = "Ошибка: " + r.error;
        this.connOk = false;
      }
    },

    // ---------- Лорбук (записи памяти, таблица horae_entries) ----------
    // Новая запись по умолчанию — только для этого чата: «во всех чатах» она
    // всплывала бы в любом другом разговоре, а это пользователь выбирает сам.
    blankHorae() {
      const scope = this.sessionId ? "session" : "global";
      return { id: null, category: "lore", title: "", content: "", keywords: "", always_on: false, enabled: true, priority: 0, scope, origScope: scope };
    },
    // Список — записи, что действуют в открытом чате: его собственные, общие
    // для всех чатов и лорбук его персонажа. Снимки и записи других чатов
    // здесь не показываем — они к этому разговору не относятся.
    async loadHorae() {
      const sid = this.sessionId;
      const rows = await this.api(sid ? "/horae?for_session=" + sid : "/horae");
      if (sid === this.sessionId) this.horae = rows;
    },
    horaeScope(h) { return h.session_id ? "session" : (h.character_id ? "character" : "global"); },
    horaeScopeLabel(h) {
      return { session: "💬 этот чат", character: "🎭 персонаж", global: "🌐 все чаты" }[this.horaeScope(h)];
    },
    editHorae(h) {
      const scope = this.horaeScope(h);
      this.horaeEdit = {
        id: h.id, category: h.category, title: h.title, content: h.content,
        keywords: (h.keywords || []).join(", "), always_on: h.always_on,
        enabled: h.enabled, priority: h.priority, scope, origScope: scope,
      };
    },
    // Запись «во всех чатах» в режиме аккаунтов меняет только админ (её видят все).
    horaeLocked(h) { return h.can_write === false || (!this.isAdmin && this.horaeScope(h) === "global"); },
    async saveHorae() {
      const h = this.horaeEdit;
      if (h.scope === "session" && !this.sessionId) {
        this.showToast("Откройте чат, чтобы добавить запись только для него");
        return;
      }
      const payload = {
        category: h.category, title: h.title, content: h.content,
        keywords: h.keywords.split(",").map((s) => s.trim()).filter(Boolean),
        always_on: h.always_on, enabled: h.enabled, priority: Number(h.priority) || 0,
      };
      try {
        if (h.id) {
          if (h.scope !== h.origScope && h.scope !== "character") {
            payload.scope = h.scope;
            if (h.scope === "session") payload.session_id = this.sessionId;
          }
          await this.api("/horae/" + h.id, { method: "PATCH", body: JSON.stringify(payload) });
        } else {
          payload.session_id = h.scope === "session" ? this.sessionId : null;
          await this.api("/horae", { method: "POST", body: JSON.stringify(payload) });
        }
      } catch (e) {
        this.showToast("Лорбук: " + e.message);   // форму не сбрасываем — текст не теряется
        return;
      }
      this.horaeEdit = this.blankHorae();
      await this.loadHorae();
    },
    async deleteHorae(h) {
      try { await this.api("/horae/" + h.id, { method: "DELETE" }); } catch (e) { this.showToast("Лорбук: " + e.message); }
      await this.loadHorae();
    },

    // ---------- «Обо мне»: память о пользователе (все чаты) ----------
    _umq(path) {
      return "/user-memory" + path + (this.userMemProfile ? "?profile=" + encodeURIComponent(this.userMemProfile) : "");
    },
    async loadUserMemory() {
      const prof = this.userMemProfile;
      try {
        const data = await this.api(this._umq(""));
        if (prof !== this.userMemProfile) return;   // пока ждали, выбрали другой профиль
        this.userMem = data;
        this.userMemError = "";
      } catch (e) {
        if (prof !== this.userMemProfile) return;
        // Прежний список не стираем: сбой перечитывания не должен его прятать.
        this.userMemError = e.message || "нет связи";
      }
      if (this.isAdmin) {
        try { this.userMemProfiles = await this.api("/user-memory/profiles"); } catch (e) { this.userMemProfiles = []; }
      }
    },
    // ---------- «Дневник» (2.28.0) ----------
    async loadDiary() {
      if (this.diaryChar == null) this.diaryChar = this.diaryChatChar;
      const q = [];
      if (this.diaryChar) q.push("character_id=" + this.diaryChar);
      if (this.sessionId) q.push("session_id=" + this.sessionId);
      try {
        const data = await this.api("/diary" + (q.length ? "?" + q.join("&") : ""));
        this.diary = data;
        this.diaryError = "";
        if (!this.diaryChar && data.characters && data.characters.length) {
          this.diaryChar = data.characters[0].id;
          return this.loadDiary();
        }
      } catch (e) {
        this.diaryError = e.message || "нет связи";
      }
    },
    pickDiaryChar(id) {
      this.diaryChar = Number(id) || null;
      this.diaryEdit = { id: null, text: "", mood: "", digest: "" };
      this.diaryViewEdit = null;   // правка мнения прежнего персонажа не уходит новому
      this.loadDiary();
    },
    async _diaryCall(path, opts, okText) {
      let ok = true;
      try {
        await this.api("/diary" + path, opts);
        if (okText) this.showToast(okText);
      } catch (e) {
        ok = false;
        this.showToast("Дневник: " + e.message);
      }
      await this.loadDiary();
      this.loadCtxStats();
      return ok;
    },
    async saveDiarySettings(key, ev) {
      const want = ev.target.checked;
      if (!(await this._diaryCall("/settings", { method: "PUT", body: JSON.stringify({ [key]: want }) }))) {
        ev.target.checked = !want;
      }
    },
    async diaryRunNow() {
      if (!this.sessionId || this.diaryRunning) return;
      this.diaryRunning = true;
      try {
        const r = await this.api("/diary/run?session_id=" + this.sessionId, { method: "POST" });
        const s = (r && r.stats) || {};
        this.showToast((s.days || s.plans || s.done)
          ? "✍️ Записано: дней " + (s.days || 0) + ", новых дел " + (s.plans || 0)
          : "Новых событий для дневника нет");
      } catch (e) {
        this.showToast("Дневник: " + e.message);
      } finally {
        this.diaryRunning = false;
      }
      const next = this.diaryChatChar || this.diaryChar;
      if (next !== this.diaryChar) this.diaryViewEdit = null;
      this.diaryChar = next;
      await this.loadDiary();
    },
    diaryDayTitle(d) {
      const p = (d.day || "").split("-");
      return (p.length === 3 ? p[2] + "." + p[1] + "." + p[0] : d.day) + (d.weekday ? ", " + d.weekday : "");
    },
    diaryPlanWhen(p) {
      const parts = (p.due || "").split("-");
      let s = parts.length === 3 ? parts[2] + "." + parts[1] : p.due;
      const today = new Date();
      const iso = (dt) => dt.getFullYear() + "-" + String(dt.getMonth() + 1).padStart(2, "0") + "-" + String(dt.getDate()).padStart(2, "0");
      const tm = new Date(today.getTime() + 86400000);
      if (p.due === iso(today)) s = "сегодня";
      else if (p.due === iso(tm)) s = "завтра";
      return s + (p.time ? " " + p.time : "");
    },
    diaryCharName(id) {
      const c = this.characters.find((x) => x.id === id) || ((this.diary && this.diary.characters) || []).find((x) => x.id === id);
      return c ? c.name : "";
    },
    startEditDiaryDay(d) { this.diaryEdit = { id: d.id, text: d.text, mood: d.mood || "", digest: d.digest || "", was: d.digest || "", audited: d.audited }; },
    async saveDiaryDay() {
      const e = this.diaryEdit;
      if (!e.id) return;
      const body = { text: e.text, mood: e.mood };
      if (e.digest !== e.was) body.digest = e.digest;
      if (await this._diaryCall("/days/" + e.id, { method: "PATCH", body: JSON.stringify(body) }, "Запись сохранена")) {
        this.diaryEdit = { id: null, text: "", mood: "", digest: "" };
      }
    },
    async reauditDiaryDay(d) {
      await this._diaryCall("/days/" + d.id, { method: "PATCH", body: JSON.stringify({ reaudit: true }) },
        "Итоги дня подведутся заново");
      this.diaryEdit = { id: null, text: "", mood: "", digest: "" };
    },
    async diaryAuditNow() {
      if (!this.sessionId || this.diaryAuditing) return;
      this.diaryAuditing = true;
      try {
        const r = await this.api("/diary/audit?session_id=" + this.sessionId, { method: "POST" });
        this.showToast(r && r.days ? "🧾 Итоги подведены: дней — " + r.days : "Все прошедшие дни уже подведены");
      } catch (e) {
        this.showToast("Дневник: " + e.message);
      } finally {
        this.diaryAuditing = false;
      }
      await this.loadDiary();
    },
    async saveDiaryView() {
      if (this.diaryViewEdit == null || !this.diaryChar) return;
      if (await this._diaryCall("/view", { method: "PUT",
        body: JSON.stringify({ character_id: this.diaryChar, text: this.diaryViewEdit }) }, "Мнение сохранено")) {
        this.diaryViewEdit = null;
      }
    },
    // «Сегодня» — по серверу (пояс чата), а не по часам браузера.
    diaryIsToday(d) {
      return !!d.is_today;
    },
    async deleteDiaryDay(d) {
      const ok = await this.askConfirm("Удалить запись дневника за " + this.diaryDayTitle(d) + "?", { title: "Дневник", okText: "Удалить" });
      if (ok) await this._diaryCall("/days/" + d.id, { method: "DELETE" });
    },
    async addDiaryPlan() {
      const n = this.diaryNewPlan;
      if (!n.due || !n.text.trim()) { this.showToast("Укажите дату и что сделать"); return; }
      const body = { due: n.due, time: n.time || "", text: n.text.trim(), character_id: this.diaryChatChar || undefined };
      if (await this._diaryCall("/plans", { method: "POST", body: JSON.stringify(body) }, "Дело добавлено")) {
        this.diaryNewPlan = { due: "", time: "", text: "" };
      }
    },
    setDiaryPlan(p, status) {
      return this._diaryCall("/plans/" + p.id, { method: "PATCH", body: JSON.stringify({ status }) },
        status === "done" ? "✓ Сделано" : status === "cancelled" ? "Дело отменено" : "Дело снова в планах");
    },
    startEditDiaryPlan(p) { this.diaryPlanEdit = { id: p.id, due: p.due, time: p.time || "", text: p.text }; },
    async saveDiaryPlan() {
      const e = this.diaryPlanEdit;
      if (!e.id) return;
      if (await this._diaryCall("/plans/" + e.id, { method: "PATCH", body: JSON.stringify({ due: e.due, time: e.time, text: e.text }) }, "Дело сохранено")) {
        this.diaryPlanEdit = { id: null, due: "", time: "", text: "" };
      }
    },
    async deleteDiaryPlan(p) {
      await this._diaryCall("/plans/" + p.id, { method: "DELETE" });
    },
    async switchUserMemProfile(key) {
      this.userMemProfile = key;
      // Список прежнего профиля не показываем под новым: действия ушли бы не туда.
      this.userMem = null;
      this.userMemError = "";
      this.userMemEdit = { id: null, content: "" };
      await this.loadUserMemory();
    },
    userMemLabel(cat) {
      const c = ((this.userMem && this.userMem.categories) || []).find((x) => x.key === cat);
      return c ? c.label : cat;
    },
    // Запрос к памяти о пользователе → true при успехе. Ошибку показываем
    // тостом; формы вызывающий сбрасывает только при успехе.
    async _userMemCall(path, opts, okText) {
      let ok = true;
      try {
        await this.api(this._umq(path), opts);
        if (okText) this.showToast(okText);
      } catch (e) {
        ok = false;
        this.showToast("Память о вас: " + e.message);
      }
      await this.loadUserMemory();
      this.loadCtxStats();
      return ok;
    },
    // Флажки шлют то, что видно на экране; не сохранилось — возвращаем как было.
    async saveUserMemSettings(key, ev) {
      const want = ev.target.checked;
      if (!(await this._userMemCall("/settings", { method: "PUT", body: JSON.stringify({ [key]: want }) }))) {
        ev.target.checked = !want;
      }
    },
    async addUserMem() {
      const n = this.userMemNew;
      if (!n.content.trim()) return;
      if (await this._userMemCall("", { method: "POST", body: JSON.stringify(n) })) {
        this.userMemNew = { category: n.category, content: "" };
      }
    },
    async confirmUserMem(it) {
      await this._userMemCall("/" + it.id, { method: "PATCH", body: JSON.stringify({ status: "active" }) });
    },
    async toggleUserMem(it, ev) {
      const want = ev.target.checked;
      if (!(await this._userMemCall("/" + it.id, { method: "PATCH", body: JSON.stringify({ enabled: want }) }))) {
        ev.target.checked = !want;
      }
    },
    startEditUserMem(it) { this.userMemEdit = { id: it.id, content: it.content }; },
    async saveEditUserMem() {
      const e = this.userMemEdit;
      if (!e.id || !e.content.trim()) return;
      if (await this._userMemCall("/" + e.id, { method: "PATCH", body: JSON.stringify({ content: e.content }) })) {
        this.userMemEdit = { id: null, content: "" };
      }
    },
    async deleteUserMem(it) {
      await this._userMemCall("/" + it.id, { method: "DELETE" });
    },
    async clearUserMem() {
      const ok = await this.askConfirm("Стереть всё, что система запомнила о вас? Чаты и их память это не затронет.",
        { title: "Очистить «Обо мне»", okText: "Стереть" });
      if (ok) await this._userMemCall("", { method: "DELETE" }, "Память о вас очищена");
    },

    // ---------- Вкладка «Память»: раздел и чем сжимать историю ----------
    // Открыть «Память» на разделе: импорт чата показывает, что легло в Хронику
    // («state») или в лорбук («lore»). n растёт — тот же раздел дважды тоже.
    openMemory(sub) {
      this.drawerTab = "memory";
      this.memoryTabReq = { tab: sub, n: ((this.memoryTabReq && this.memoryTabReq.n) || 0) + 1 };
    },
    async loadHoraeGlobal() {
      try {
        const r = await this.api("/horae/settings");
        this.horaeGlobalSummary = !!(r && r.effective && r.effective.summary_enabled);
      } catch (e) {
        // Старый сервер без Хроники: выбор сводится к снимку и «не сжимать».
        this.horaeGlobalSummary = false;
      }
    },
    // Выбор по умолчанию для всех чатов (memoryEngine). Свёртки Хроники —
    // summary_enabled в глобальном слое её настроек (пишет только
    // администратор); снимок при этом остаётся включённым как запасной — для
    // чатов, где Хроника выключена. «Не сжимать» — снимок не обновляется.
    async setMemoryEngine(engine) {
      if (engine === this.memoryEngine) return;
      const wantHorae = engine === "horae";
      if (wantHorae !== !!this.horaeGlobalSummary) {
        try {
          const r = await this.api("/horae/settings", {
            method: "PUT", body: JSON.stringify({ summary_enabled: wantHorae ? true : null }),
          });
          this.horaeGlobalSummary = !!(r && r.effective && r.effective.summary_enabled);
        } catch (e) {
          this.showToast("⚠ " + e.message);
          return;
        }
      }
      const auto = engine !== "off";
      if (auto !== this.autoSummary) {
        this.autoSummary = auto;
        // Статус чата («кто сжимает») сервер считает по «ui» — перечитываем
        // после сохранения, а не до него.
        this._memAfterSave = true;
        this.saveUiPrefs();
      } else {
        this.loadMemStatus();
      }
      this.horaeTick += 1;
    },

    // ---------- Мастер-память чата (иерархическая пакетная) ----------
    // Статус открытого чата: снимок, буфер пересборки, бэклог, задание.
    // Каждый запрос помечен номером: ↻, опрос и смена чата обгоняют друг друга,
    // и поздний ответ старого запроса вернул бы «running» уже после «done» —
    // опрос ожил бы, а тост о завершении пришёл бы дважды. Пишем только ответ
    // последнего запроса и только для того чата, который всё ещё открыт.
    async loadMemStatus() {
      const sid = this.sessionId;
      const seq = (this._memSeq = (this._memSeq || 0) + 1);
      if (!sid) {
        // Без чата панели нет, и ждать больше нечего. «Загружаю…» снимаем
        // здесь: обогнанный запрос прежнего чата его уже не снимет (см. ниже).
        this._stopMemPoll();
        this.memStatus = null;
        this.memBusy = false;
        this.memPollFails = 0;
        return;
      }
      // «Загружаю…» — только пока показывать нечего: опрос раз в 1,5 с иначе
      // мигал бы выключенными кнопками всю пересборку.
      const first = !this.memStatus;
      if (first) this.memBusy = true;
      let st = null;
      let failed = null;
      try {
        st = await this.api("/sessions/" + sid + "/memory");
      } catch (e) {
        failed = e;
      }
      // Флаг первой загрузки снимает только ПОСЛЕДНИЙ запрос. Обогнанный ответ
      // (открыли вкладку и сразу ↻) иначе включил бы кнопки и убрал
      // «Загружаю…», пока новый запрос ещё идёт. Проверка чата — уже после:
      // сменили чат, а нового запроса нет (вкладка закрыта) — флаг всё равно
      // надо снять, иначе он висел бы до следующей загрузки.
      if (first && seq === this._memSeq) this.memBusy = false;
      if (seq !== this._memSeq || this.sessionId !== sid) return;
      // Сбой сети или 5xx посреди пересборки не гасит опрос: задание идёт на
      // сервере, следующий запрос его покажет. 4xx — честный отказ (чат удалён,
      // старый сервер без эндпоинта, сменился код доступа): пустое состояние.
      // Сбои считаем подряд: с третьего панель говорит «Нет связи с сервером»
      // и опрашивает всё реже (_memPollDelay), а не молчит с замёрзшей полосой.
      if (failed && (!failed.status || failed.status >= 500) && this.memJobActive) {
        this.memPollFails += 1;
        this._pollMem();
        return;
      }
      this.memPollFails = 0;
      // Ответ не того вида приравниваем к «статуса нет»: шаблон читает snapshot
      // и backlog без проверок и на чужом JSON упал бы при рендере.
      if (!st || typeof st !== "object" || !st.snapshot || !st.backlog) st = null;
      const prev = this.memStatus && this.memStatus.job ? this.memStatus.job.status : null;
      this.memStatus = st;
      if (st) this._applyMemSettings(st.settings);
      if (this.memJobActive) { this._pollMem(); return; }
      this._stopMemPoll();
      const job = st && st.job;
      if (!job || (prev !== "running" && prev !== "queued")) return;
      // Итог — тостом и в вежливый живой регион liveStatus: тост скринридер не
      // читает, а регион прогресса с концом задания пустеет молча.
      const out = this.memJobOutcome(job, st);
      if (out) {
        this.showToast(out.toast);
        this.liveStatus = out.spoken;
      }
      // «Остановить» исчез вместе с заданием; стоял на нём фокус — он упал бы
      // на body.
      this._memFocus();
      // Снимок и факты поменялись: бюджет хода и список записей уже другие.
      this.loadCtxStats();
      this.loadHorae().catch(() => {});
    },
    // Текст итога задания → { toast, spoken } или null. Честно по тому, что
    // случилось: раньше любое «done» было «Память пересобрана: N → M токенов»,
    // и пустая пересборка (весь чат в окне, прежний снимок оставлен)
    // рапортовала «0 сообщений → 0 токенов» — читалось как стёртая память.
    // Токены — принятого снимка (job.snapshot_tokens; нет — снимок из статуса),
    // а не state_tokens: это размер буфера по ходу задания.
    memJobOutcome(job, st) {
      const warns = (Array.isArray(job.warnings) ? job.warnings : [])
        .filter((w) => typeof w === "string" && w.trim()).map((w) => w.trim());
      const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
      const n = Number(job.processed) || 0;
      // processed нет вовсе (старый сервер) — не «ноль», а неизвестно.
      const nothing = job.processed != null && n === 0;
      const hasSnapshot = !!(st && st.snapshot && st.snapshot.exists);
      const seePanel = " (есть предупреждения — см. панель)";
      if (job.status === "done") {
        let text;
        if (nothing) {
          text = warns.length ? cap(warns[0])
            : "Сжимать нечего — весь чат в окне" + (hasSnapshot ? ", прежний снимок оставлен" : "");
          // Первое предупреждение уже и есть текст тоста — «см. панель» только
          // когда там есть что-то ещё.
          if (warns.length > 1) text += seePanel;
        } else {
          const t = job.snapshot_tokens != null ? job.snapshot_tokens : st && st.snapshot && st.snapshot.tokens;
          const head = job.mode === "catchup" ? "Память догнала чат"
            : job.mode === "rebuild" ? "Память пересобрана" : "Память обновлена";
          text = head + ": " + this.fmtNum(n) + " " + this.plural(n, "сообщение", "сообщения", "сообщений")
            + " → " + this.fmtNum(t) + " " + this.plural(Number(t) || 0, "токен", "токена", "токенов");
          if (warns.length) text += seePanel;
        }
        return { toast: "🧠 " + text, spoken: text };
      }
      if (job.status === "error") {
        const err = job.error || "задание прервано";
        return { toast: "⚠ Память: " + err, spoken: "Ошибка памяти: " + err };
      }
      if (job.status === "cancelled") {
        // Остановили в очереди или до первого пакета — сохранять было нечего.
        const text = nothing ? "Задание памяти остановлено до первого пакета — память не менялась"
          : job.mode === "catchup" ? "«Догнать» остановлено, готовое сохранено"
          : "Пересборка остановлена, готовое сохранено";
        return { toast: text, spoken: text };
      }
      return null;
    },
    // Фокус после старта задания, сброса и конца задания. Кнопка, на которую
    // он вернулся после подтверждения, тут же выключается (memBusy), а
    // «Остановить» в конце задания исчезает — браузер роняет фокус на body, и
    // клавиатурный путь начинался бы с начала страницы. Переводим его на
    // «Остановить», пока задание идёт, иначе на заголовок блока (tabindex -1).
    // Фокус, который человек уже унёс в другое место, не трогаем.
    _memFocus() {
      this.$nextTick(() => {
        const head = this.$refs.memHeading;
        if (!head) return;              // вкладка «Память» закрыта
        const sec = this.$refs.memSection;
        const a = document.activeElement;
        const lost = !a || a === document.body
          || (!!sec && sec.contains(a) && (a.disabled || a === head));
        if (!lost) return;
        const stop = this.$refs.memStopBtn;
        (stop && !stop.disabled ? stop : head).focus();
      });
    },
    // Опрос, пока задание queued/running. Таймер живёт в поле с префиксом _
    // (Vue его не проксирует) и всегда один: перед постановкой прежний
    // снимается, иначе ↻ посреди опроса запускал бы вторую цепочку запросов.
    _pollMem() {
      this._stopMemPoll();
      this._memTimer = setTimeout(() => { this._memTimer = null; this.loadMemStatus(); }, this._memPollDelay());
    },
    // Пауза опроса: 1,5 с. После трёх сбоев подряд — 1,5 → 3 → 6 → 10 с и
    // дальше по 10: сервер лежит или сеть пропала, и долбить его раз в 1,5 с
    // минутами незачем, а 10 с — ещё терпимая задержка, когда связь вернётся.
    // Удачный ответ обнуляет счётчик (loadMemStatus) — пауза снова 1,5 с.
    _memPollDelay() {
      const f = this.memPollFails;
      return f < 3 ? 1500 : Math.min(10000, 1500 * 2 ** (f - 3));
    },
    _stopMemPoll() {
      clearTimeout(this._memTimer);
      this._memTimer = null;
    },
    // Запуск задания: «rebuild» — пересборка с нуля (или продолжение
    // прерванной, resume), «catchup» — сжать только то, что ещё не учтено.
    // Каждый пакет — платный запрос к модели сводки, поэтому пересборка с нуля
    // спрашивает подтверждение с оценкой числа пакетов. Считаем от ВСЕЙ истории
    // старше окна, а не от backlog.pending: pending идёт от текущего указателя,
    // а пересборка с нуля начинает с первого сообщения. «Догнать» спрашивает
    // так же, когда пакетов больше трёх: после «Сбросить память», импорта или
    // у старой сводки pending — это вся история, и один клик ставил бы сотню
    // платных запросов, пока соседняя кнопка той же цены спрашивает.
    async startMemJob(mode, resume = false) {
      const sid = this.sessionId;
      if (!sid || this.memBusy || this.memPurging) return;
      const b = (this.memStatus && this.memStatus.backlog) || {};
      const batch = Math.max(1, Number(this.memoryBatch) || 1);
      if (mode === "rebuild" && !resume) {
        const older = Math.max(0, (Number(b.messages_total) || 0) - (Number(b.window) || 0));
        const k = Math.ceil(older / batch);
        const ok = await this.askConfirm(
          "Пересобрать память с нуля? " + this._memCostText(k) + " Старый снимок работает до конца пересборки.",
          { title: "Пересборка памяти", okText: "Пересобрать", danger: false });
        if (!ok || this.sessionId !== sid) return;
      } else if (mode === "catchup") {
        const k = Math.ceil(Math.max(0, Number(b.pending) || 0) / batch);
        if (k > 3) {
          const ok = await this.askConfirm(
            "Догнать память? " + this._memCostText(k) + " Остановить можно в любой момент — готовое сохранится.",
            { title: "Догнать память", okText: "Догнать", danger: false });
          if (!ok || this.sessionId !== sid) return;
        }
      }
      this.memBusy = true;
      // Кнопка запуска сейчас выключится вместе с фокусом на ней.
      this._memFocus();
      try {
        const r = await this.api("/sessions/" + sid + "/memory/rebuild", {
          method: "POST",
          body: JSON.stringify({ mode, resume: !!resume, batch_size: this.memoryBatch, delay_ms: this.memoryDelayMs }),
        });
        // Задание из ответа кладём в статус сразу: короткая догонялка может
        // закончиться раньше, чем мы перечитаем статус, и тогда «предыдущим»
        // оказался бы «done» прошлого задания — тост о новом не пришёл бы.
        if (r && r.job && this.memStatus && this.sessionId === sid) {
          this.memStatus = { ...this.memStatus, job: r.job };
        }
      } catch (e) {
        // 409 — задание этого чата уже идёт (другая вкладка, двойной клик).
        this.showToast(e.status === 409 ? "Уже идёт" : "⚠ Память: " + e.message);
      } finally {
        this.memBusy = false;
      }
      await this.loadMemStatus();
      // Задание пошло — фокус на «Остановить» (с заголовка, куда его увёл
      // вызов выше), не пошло — остаётся на заголовке.
      this._memFocus();
    },
    // Оценка цены задания для подтверждения. Факты запрашиваются только для
    // сообщений новее уже извлечённых фактов, так что у чата с фактами
    // пересборка их не повторяет — «плюс столько же» было бы неправдой.
    _memCostText(k) {
      return "Примерно " + k + " " + this.plural(k, "пакет", "пакета", "пакетов")
        + " = " + k + " " + this.plural(k, "платный запрос", "платных запроса", "платных запросов")
        + " к модели сводки" + (this.horaeFacts ? " (плюс факты — только там, где их ещё нет)" : "") + ".";
    },
    // Остановка между пакетами: сервер доделывает текущий пакет и сохраняет
    // готовое, поэтому статус ещё какое-то время «running» — опрос дождётся
    // «cancelled» и сам покажет тост.
    async cancelMemJob() {
      const sid = this.sessionId;
      if (!sid) return;
      try {
        await this.api("/sessions/" + sid + "/memory/cancel", { method: "POST" });
      } catch (e) {
        this.showToast("⚠ Память: " + e.message);
      }
      await this.loadMemStatus();
    },
    // Сброс: снимок, буфер пересборки и атомарные факты чата. Сообщения
    // остаются, и окно снова отдаёт модели всю историю, пока память не
    // соберётся заново, — поэтому после сброса пересчитываем и бюджет хода.
    async purgeMemory() {
      const sid = this.sessionId;
      if (!sid || this.memBusy || this.memPurging) return;
      if (!(await this.askConfirm("Сбросить память чата? Сотрутся мастер-снимок, буфер пересборки и атомарные факты. Сообщения останутся.", { okText: "Сбросить" }))) return;
      if (this.sessionId !== sid) return;
      this.memBusy = true;
      // Ответа можно ждать минуты: сервер сперва останавливает задание и ждёт
      // конца текущего пакета (и начатого ежеходного прохода), иначе тот
      // воскресил бы стёртую память. Пока ждём — «Сбрасываю…» и кнопки
      // выключены, чтобы долгий запрос не казался зависшим.
      this.memPurgingId = sid;
      // Все кнопки блока выключаются, и «Сбросить память» роняла бы фокус на
      // body — переводим его на заголовок блока.
      this._memFocus();
      let ok = false;
      try {
        const r = await this.api("/sessions/" + sid + "/memory", { method: "DELETE" });
        const n = (r && Number(r.facts_deleted)) || 0;
        this.showToast("🧠 Память чата сброшена" + (n ? " · удалено фактов: " + this.fmtNum(n) : ""));
        ok = true;
      } catch (e) {
        this.showToast("⚠ Память: " + e.message);
      } finally {
        this.memBusy = false;
        if (this.memPurgingId === sid) this.memPurgingId = null;
      }
      await this.loadMemStatus();
      if (!ok) return;
      this.loadCtxStats();
      this.loadHorae().catch(() => {});
    },
    // Экспорт снимка в .md. Сырой fetch, а не api(): ответ — файл, а не JSON.
    // Имя придумывает сервер (в нём название чата), поэтому берём его из
    // Content-Disposition и только без заголовка — своё.
    async exportMemory() {
      const sid = this.sessionId;
      if (!sid) return;
      let res;
      try {
        res = await fetch("/api/sessions/" + sid + "/memory/export?facts=1", { headers: this.authHeaders() });
      } catch (e) {
        this.showToast("⚠ Память: сеть недоступна, снимок не выгружен");
        return;
      }
      if (res.status === 404) { this.showToast("Снимка ещё нет"); return; }
      if (!res.ok) {
        if (res.status === 401) this.needAccess = true;
        this.showToast("Экспорт не удался (код " + res.status + ")");
        return;
      }
      const blob = await res.blob();
      const name = this._dispositionName(res.headers.get("Content-Disposition"));
      this.downloadBlob(blob, name || "memory-" + sid + ".md");
    },
    // Имя файла из Content-Disposition. Сначала filename*=UTF-8''… (RFC 5987):
    // кириллица названия чата приходит только там, процент-кодированной. Затем
    // простой filename=. Битая кодировка или нет ни того ни другого — "".
    _dispositionName(header) {
      if (!header) return "";
      const ext = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(header);
      if (ext) {
        try { return decodeURIComponent(ext[1].trim().replace(/^"|"$/g, "")); } catch (e) { /* ниже — простое имя */ }
      }
      const plain = /filename\s*=\s*(?:"([^"]*)"|([^;]+))/i.exec(header);
      return plain ? (plain[1] || plain[2] || "").trim() : "";
    },

    // ---------- Персоны и заметка автора ----------
    async loadPersonas() { this.personas = await this.api("/personas"); },
    async createPersona() {
      if (!this.personaNew.name.trim()) return;
      await this.api("/personas", { method: "POST", body: JSON.stringify(this.personaNew) });
      this.personaNew = { name: "", description: "", avatar_path: null };
      await this.loadPersonas();
    },
    onPersonaAvatar(e) {
      const file = e.target.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => { this.personaNew.avatar_path = reader.result; };
      reader.readAsDataURL(file);
      e.target.value = "";
    },
    async deletePersona(p) { await this.api("/personas/" + p.id, { method: "DELETE" }); await this.loadPersonas(); },
    // Сохранить метаданные чата — ТОЛЬКО те поля, которые пользователь трогал.
    //
    // Раньше метод слал все три поля разом, и это молча стирало данные: группа
    // открывается как {id}, метаданных в объекте нет, поэтому authorNote получал
    // пустую строку, и первое же изменение часового пояса записывало эту пустоту
    // в базу. Сервер делает model_dump(exclude_none=True), то есть null он
    // отбрасывает, а пустую СТРОКУ записывает — страдали author_note и timezone.
    //
    // fields приходит из шаблона как объектный литерал. Явная проверка нужна
    // потому, что @change="applySessionMeta" передал бы сюда Event, и его поля
    // ушли бы в PATCH.
    async applySessionMeta(fields) {
      if (!this.sessionId) return;
      const ok = fields && typeof fields === "object" && !(fields instanceof Event);
      if (!ok) return;
      const payload = {};
      for (const [k, v] of Object.entries(fields)) {
        if (v !== undefined) payload[k] = v;
      }
      if (!Object.keys(payload).length) return;
      const sid = this.sessionId;
      await this.api("/sessions/" + sid, {
        method: "PATCH",
        body: JSON.stringify(payload),
      });
      this._patchSessionRow(sid, payload);
    },
    // Сохранённые метаданные чата — в его строку списка, и сразу. openSession
    // берёт заметку автора, персону, фон и пояс из строки, по которой кликнули,
    // а строка до следующего перечитывания списка хранила значения ДО правки.
    // Итог был хуже, чем «показывает старое»: вернулся в чат без новой реплики,
    // увидел прежнюю заметку, кликнул в поле и вышел — blur записывал старое
    // значение обратно на сервер поверх только что сохранённого. Строку правим
    // на месте во всех списках, где она есть, а соседним вкладкам сообщаем.
    _patchSessionRow(sid, fields) {
      for (const list of [this.sessions, this.allSessions, this.groups]) {
        const row = list.find((x) => x.id === sid);
        if (row) Object.assign(row, fields);
      }
      this.notifyChatListChanged(sid);
    },

    // ---------- Доступ к приложению ----------
    checkCode(code) {
      return fetch("/api/auth/login", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }),
      }).then((r) => r.json()).then((d) => d.ok).catch(() => false);
    },
    async submitAccess() {
      const ok = await this.checkCode(this.accessInput);
      if (!ok) { this.accessError = "Неверный код"; return; }
      this.accessCode = this.accessInput;
      localStorage.setItem("accessCode", this.accessCode);
      this.needAccess = false;
      this.accessError = "";
      await this.initApp();
    },

    // ---------- Аккаунты ----------
    async fetchMe() {
      try {
        const r = await fetch("/api/auth/me", { headers: { "X-User-Token": this.userToken } });
        if (!r.ok) return null;
        return await r.json();
      } catch (e) { return null; }
    },
    // Переключение вкладок ворот. Ошибка гасится вместе с вкладкой: иначе
    // «Пароли не совпадают», полученное на регистрации, продолжало висеть над
    // формой входа, где такой проверки нет вовсе. Фокус переносится вручную —
    // в tablist фокусируема только выбранная вкладка, и без переноса фокус
    // остался бы на кнопке, только что ушедшей из табуляции.
    setAuthTab(tab, moveFocus) {
      this.authTab = tab;
      this.accessError = "";
      if (!moveFocus) return;
      this.$nextTick(() => {
        const el = this.$refs[tab === "register" ? "gateTabRegister" : "gateTabLogin"];
        if (el) el.focus();
      });
    },
    async submitAuth() {
      // Регистрация проверяется ДО запроса: сервер принимает пароль любой
      // длины и подтверждение не сверяет, а восстановления пароля в продукте
      // нет — сброс делает только администратор. Опечатка в пароле при
      // регистрации отрезает человека от всех его историй, и заметить её
      // после отправки уже негде.
      if (this.authTab === "register") {
        if (this.authForm.password.length < 8) { this.accessError = "Пароль короче 8 символов"; return; }
        if (this.authForm.password !== this.authPassword2) { this.accessError = "Пароли не совпадают"; return; }
      }
      const path = this.authTab === "register" ? "/api/auth/register" : "/api/auth/login_user";
      const r = await fetch(path, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(this.authForm),
      });
      if (!r.ok) {
        this.accessError = r.status === 409 ? "Логин уже занят" : "Неверный логин или пароль";
        return;
      }
      const d = await r.json();
      this.userToken = d.token;
      localStorage.setItem("userToken", this.userToken);
      this.currentUserObj = d.user;
      this.needAuth = false;
      this.accessError = "";
      await this.initApp();
    },
    logout() {
      this._clearListsCache();   // списки чатов и персонажей этого аккаунта — не для следующего
      localStorage.removeItem("userToken");
      this.userToken = "";
      this.currentUserObj = null;
      location.reload();
    },
    async loadFriends() {
      if (!this.authStatus.accounts_enabled || !this.userToken) return;
      const d = await this.api("/friends");
      this.friends = d.friends || [];
      this.friendsIncoming = d.incoming || [];
      try { this.sharedSessions = await this.api("/sessions/shared"); } catch (e) {}
    },
    async addFriend() {
      if (!this.newFriendName.trim()) return;
      try {
        await this.api("/friends/add", { method: "POST", body: JSON.stringify({ username: this.newFriendName }) });
      } catch (e) { this.showToast("Пользователь не найден"); return; }
      this.newFriendName = "";
      await this.loadFriends();
    },
    async acceptFriend(f) {
      await this.api("/friends/" + f.friendship_id + "/accept", { method: "POST" });
      await this.loadFriends();
    },
    async declineFriend(f) {
      await this.api("/friends/" + f.friendship_id + "/decline", { method: "POST" });
      await this.loadFriends();
    },
    async removeFriend(f) {
      // /decline удаляет дружбу в любую сторону — используем его и для «удалить из друзей».
      if (!(await this.askConfirm(
        "Удалить «" + f.username + "» из друзей? Он также потеряет доступ к чатам, которыми вы делились.",
        { okText: "Удалить" }
      ))) return;
      await this.api("/friends/" + f.friendship_id + "/decline", { method: "POST" });
      await this.loadFriends();
    },
    // Поделиться текущим чатом с другом (он сможет читать и участвовать).
    async shareChat() { await this.openInvite({ id: this.sessionId }); },
    // Поделиться конкретным чатом из списка: открываем доступ другу-ролевику.
    // Открыть модалку приглашения друзей в чат s (вместо ввода логина руками).
    async openInvite(s) {
      if (!s || !s.id) return;
      this.inviteSessionId = s.id;
      this.inviteSelected = [];
      await this.loadFriends();   // подтянуть актуальный список друзей
      this.inviteOpen = true;
    },
    toggleInvite(username) {
      const i = this.inviteSelected.indexOf(username);
      if (i >= 0) this.inviteSelected.splice(i, 1);
      else this.inviteSelected.push(username);
    },
    async submitInvite() {
      if (!this.inviteSessionId || !this.inviteSelected.length) return;
      let ok = 0;
      for (const username of this.inviteSelected) {
        try {
          await this.api("/sessions/" + this.inviteSessionId + "/share", {
            method: "POST", body: JSON.stringify({ username }),
          });
          ok++;
        } catch (e) { /* пропускаем тех, кого не вышло */ }
      }
      this.inviteOpen = false;
      if (ok) this.showToast("Приглашено: " + ok);
    },
    // ---------- Отладочный лог LLM ----------
    async openDebug() {
      this.debugOpen = true;
      await this.loadDebug();
      clearInterval(this._debugTimer);
      this._debugTimer = setInterval(() => { if (this.debugOpen) this.loadDebug(); }, 2000);
    },
    closeDebug() { this.debugOpen = false; clearInterval(this._debugTimer); },
    async loadDebug() {
      try {
        const r = await this.api("/debug/log" + (this.debugAll ? "?all=true" : ""));
        this.debugEntries = r.entries || [];
        this.debugCanSeeAll = !!r.can_see_all;
      } catch (e) {}
    },
    async clearDebug() {
      await this.api("/debug/log" + (this.debugAll ? "?all=true" : ""), { method: "DELETE" });
      this.debugEntries = [];
    },
    async toggleDebugScope() { this.debugAll = !this.debugAll; await this.loadDebug(); },

    // ---------- Расход токенов ----------
    // ---------- Файлы для модели (хранилище файлов у прокси) ----------
    async loadMediaStatus() {
      const model = (this.params.model || "").trim();
      try {
        this.mediaStatus = await this.api("/media/status?model=" + encodeURIComponent(model));
        this.mediaStatusError = "";
      } catch (e) { this.mediaStatusError = e.message || "нет ответа сервера"; }
    },
    async probeMediaStorage() {
      this.mediaProbing = true;
      try {
        this.mediaStatus = await this.api("/media/probe", {
          method: "POST", body: JSON.stringify({ model: (this.params.model || "").trim() }),
        });
        this.showToast(this.mediaStatus && this.mediaStatus.ok
          ? "✅ Хранилище файлов работает" : "⚠ Хранилище файлов не работает — причина в «Генерации»");
      } catch (e) {
        this.showToast("Проверка не удалась: " + e.message);
      } finally {
        this.mediaProbing = false;
      }
    },
    mediaStatusClass() {
      const st = this.mediaStatus;
      if (!st) return "";
      if (st.ok) return "ok";
      return st.checked && !st.direct ? "warn" : "";
    },
    async loadUsage() {
      try { this.usage = await this.api("/usage?days=7"); } catch (e) { this.usage = null; }
    },
    // ---------- Счёт Google Cloud ----------
    async loadGcp(force = false) {
      if (!this.gcpVisible || this.gcpLoading) return;
      this.gcpLoading = true;
      this.gcpError = "";
      try {
        this.gcp = await this.api("/admin/billing/gcp" + (force ? "?force=true" : ""));
        this.gcpLoadedAt = Date.now();
        // Фоновая перечитка не стирает то, что админ сейчас вписывает.
        if (!this.gcpSettingsOpen && !this.gcpDetailsOpen) this._gcpFillForm();
        this._gcpAlertOnce();
      } catch (e) {
        this.gcpError = e.message || String(e);
      } finally {
        this.gcpLoading = false;
      }
    },
    _gcpFillForm() {
      const s = (this.gcp && this.gcp.settings) || {};
      const prices = {};
      // Поля цен — для каждой модели из оценки, чтобы можно было задать вручную.
      for (const m of (this.gcp && this.gcp.models) || []) prices[m.model] = { in: "", out: "", cache: "" };
      for (const [m, p] of Object.entries(s.prices || {})) prices[m] = { in: p.in ?? "", out: p.out ?? "", cache: p.cache ?? "" };
      this.gcpForm = {
        credit_amount: s.credit_amount ?? "", credit_since: s.credit_since || "",
        credit_expires: s.credit_expires || "", warn_below: s.warn_below ?? "",
        project_id: s.project_id || "", bigquery: s.bigquery !== false, bq_table: s.bq_table || "",
        adc_path: s.adc_path || "", prices,
      };
    },
    async saveGcp() {
      const f = this.gcpForm;
      const num = (v) => (v === "" || v == null || !isFinite(Number(v)) ? null : Math.max(0, Number(v)));
      const pid = String(f.project_id || "").trim();
      if (!/^[a-z0-9:.\-]*$/.test(pid)) {
        this.showToast("ID проекта — маленькие латинские буквы, цифры и дефисы (например, my-project-123), а не название проекта.");
        return;
      }
      const prices = {};
      for (const [m, p] of Object.entries(f.prices || {})) {
        const row = {};
        for (const k of ["in", "out", "cache"]) if (num(p[k]) != null) row[k] = num(p[k]);
        if (Object.keys(row).length) prices[m] = row;
      }
      try {
        this.gcp = await this.api("/admin/billing/gcp/settings", {
          method: "PUT",
          body: JSON.stringify({
            credit_amount: num(f.credit_amount), credit_since: f.credit_since || "",
            credit_expires: f.credit_expires || "", warn_below: num(f.warn_below),
            project_id: pid, bigquery: !!f.bigquery,
            bq_table: (f.bq_table || "").trim(), adc_path: (f.adc_path || "").trim(), prices,
          }),
        });
        this.gcpLoadedAt = Date.now();
        this._gcpFillForm();
        this.showToast("Сохранено");
      } catch (e) {
        this.showToast("Не удалось сохранить: " + e.message);
      }
    },
    // Срочное (оплата выключена, кредит на исходе) — уведомлением раз в день,
    // а не при каждом открытии; сама карточка показывает это постоянно.
    _gcpAlertOnce() {
      const alerts = (this.gcp && this.gcp.alerts) || [];
      if (!alerts.length) return;
      // Ключ — без чисел: остаток меняется каждый час, а напоминать про то же
      // самое чаще раза в день незачем.
      const key = new Date().toISOString().slice(0, 10) + "|" + alerts.map((a) => a.replace(/[\d.,\s$≈]+/g, "")).join("|");
      try {
        if (localStorage.getItem("gcpAlerted") === key) return;
        localStorage.setItem("gcpAlerted", key);
      } catch (e) { /* без хранилища — просто покажем */ }
      for (const a of alerts) {
        this.showToast("☁️ " + a, () => { this.drawerTab = "generation"; });
      }
    },
    fmtMoney(v) {
      if (v == null || isNaN(Number(v))) return "—";
      const cur = (this.gcp && this.gcp.currency) || "USD";
      const n = Number(v);
      const abs = Math.abs(n);
      const sign = n < 0 ? "−" : "";
      const tiny = abs > 0 && abs < 0.01;
      const body = (tiny ? 0.01 : abs).toLocaleString("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
      return sign + (tiny ? "<" : "") + (cur === "USD" ? "$" + body : body + " " + cur);
    },
    gcpPriceSource(src) {
      return { proxy: "прокси", local: "LiteLLM сервера", manual: "вручную" }[src] || src || "—";
    },
    // Момент из ответа сервера (ISO с поясом) — по часам пользователя: «24.11.2026 15:37».
    fmtLocalTime(iso) {
      const d = iso ? new Date(iso) : null;
      if (!d || isNaN(d)) return this.fmtDay(iso);
      const p = (n) => String(n).padStart(2, "0");
      return `${p(d.getDate())}.${p(d.getMonth() + 1)}.${d.getFullYear()} ${p(d.getHours())}:${p(d.getMinutes())}`;
    },
    fmtDay(iso) {
      return iso ? String(iso).slice(0, 10).split("-").reverse().join(".") : "";
    },
    // Короткое число для полоски лимитов: 312000 -> «312к», 2000000 -> «2М».
    fmtK(n) {
      n = Number(n || 0);
      if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 0 : 1).replace(/\.0$/, "") + "М";
      if (n >= 1e3) return Math.round(n / 1e3) + "к";
      return String(n);
    },
    // Красивое число: 1234567 -> «1.23 млн», 45678 -> «45.7 тыс.»
    fmtTokens(n) {
      n = Number(n || 0);
      if (n >= 1e6) return (n / 1e6).toFixed(2) + " млн";
      if (n >= 1e3) return (n / 1e3).toFixed(1) + " тыс.";
      return String(n);
    },
    // Какая доля входа пришла из кэша провайдера (чем больше, тем дешевле ход).
    cacheHitPct(row) {
      const p = Number((row && row.prompt) || 0);
      if (!p) return 0;
      return Math.round((Number(row.cached || 0) / p) * 100);
    },
    // ---------- Обход цензуры ----------
    setSafetyOverride(category, threshold) {
      const next = { ...(this.params.safety_overrides || {}) };
      if (threshold) next[category] = threshold;
      else delete next[category];   // «как общий порог» = убрать переопределение
      this.params.safety_overrides = next;
      this.saveUiPrefs();
    },
    saveJailbreakPreset() {
      const name = (this.jailbreakPresetName || "").trim();
      const text = (this.jailbreak.text || "").trim();
      if (!name || !text) { this.showToast("Нужны имя пресета и текст"); return; }
      const presets = (this.jailbreak.presets || []).filter((p) => p.name !== name);
      presets.push({ name, text });
      this.jailbreak = { ...this.jailbreak, presets };
      this.jailbreakPresetName = "";
      this.saveUiPrefs();
      this.showToast(`Пресет «${name}» сохранён`);
    },
    applyJailbreakPreset(p) {
      this.jailbreak = { ...this.jailbreak, text: p.text };
      this.saveUiPrefs();
      this.showToast(`Применён пресет «${p.name}»`);
    },
    deleteJailbreakPreset(i) {
      const presets = [...(this.jailbreak.presets || [])];
      presets.splice(i, 1);
      this.jailbreak = { ...this.jailbreak, presets };
      this.saveUiPrefs();
    },

    isEconomyMode(m) {
      return Object.keys(m.v).every((k) => Number(this.params[k]) === Number(m.v[k]));
    },
    applyEconomyMode(m) {
      this.params = { ...this.params, ...m.v };
      this.saveUiPrefs();
      this.showToast(`Режим расхода: ${m.label}`);
    },
    // Число из поля лимита: целое в [min, max] (min по умолчанию 0). Пустое поле
    // или мусор оставляют прежнее значение. Сервер проверяет эти лимиты строго
    // (целое 0..1000), и «2,5» или стёртое поле, уйди они в params, ломали бы
    // ошибкой 422 КАЖДЫЙ следующий ход, а не одну настройку. Поле тут же
    // показывает то, что сохранилось, — иначе при совпадении с прежним значением
    // Vue не перерисовал бы его, и в поле осталось бы непринятое «-5». Нижняя
    // граница нужна полям мастер-памяти: пакет из 0 сообщений или снимок в
    // 0 токенов сервер отвергнет так же, как «-5».
    numFromInput(ev, max, current, min = 0) {
      const raw = String((ev && ev.target && ev.target.value) || "").trim().replace(",", ".");
      const n = raw === "" ? NaN : Number(raw);
      const v = Number.isFinite(n) ? Math.min(max, Math.max(min, Math.round(n))) : current;
      if (ev && ev.target) ev.target.value = v;
      return v;
    },

    // ---------- Профиль / привязка Telegram ----------
    openProfile() { this.profileOpen = true; this.linkCode = ""; },
    async linkTelegram() {
      const r = await this.api("/auth/link/telegram", { method: "POST" });
      this.linkCode = r.code;
    },

    // ---------- Администрирование ----------
    async openAdmin() {
      this.adminOpen = true;
      if (this.authStatus.accounts_enabled) {
        // Режим аккаунтов: доступ к админке — по роли (проверяет сервер по токену).
        this.adminAuthed = true;
      } else if (this.authStatus.admin_set && !this.adminAuthed) {
        // Режим кода доступа: спросим пароль администратора.
        const ok = this.adminPassword && (await this.checkAdmin(this.adminPassword));
        if (!ok) return;
        this.adminAuthed = true;
      } else {
        this.adminAuthed = true;
      }
      await this.loadAdmin();
    },
    checkAdmin(password) {
      return fetch("/api/auth/admin", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ password }),
      }).then((r) => r.json()).then((d) => d.ok).catch(() => false);
    },
    async submitAdminPass() {
      const ok = await this.checkAdmin(this.adminPassInput);
      if (!ok) { this.accessError = "Неверный пароль"; return; }
      this.adminPassword = this.adminPassInput;
      localStorage.setItem("adminPassword", this.adminPassword);
      this.adminAuthed = true;
      this.accessError = "";
      await this.loadAdmin();
    },
    async loadAdmin() {
      this.adminSec = await this.api("/admin/security");
      if (!this.adminSec.basic_auth) this.adminSec.basic_auth = { enabled: false, username: "", password: "" };
      // Что задано снаружи — решает сервер, клиент только показывает.
      this.envLocked = this.adminSec.env_locked || {};
      this.adminTg = await this.api("/admin/telegram");
      try { this.adminUsers = await this.api("/admin/users"); } catch (e) { this.adminUsers = []; }
    },
    async setUserRole(u, role) {
      await this.api("/admin/users/" + u.id + "/role", { method: "POST", body: JSON.stringify({ role }) });
      await this.loadAdmin();
    },
    async deleteUser(u) {
      if (!(await this.askConfirm("Удалить пользователя «" + u.username + "»?", { okText: "Удалить" }))) return;
      try {
        await this.api("/admin/users/" + u.id, { method: "DELETE" });
      } catch (e) { this.showToast(e.message); }
      await this.loadAdmin();
    },
    async saveSecurity() {
      const ba = this.adminSec.basic_auth || {};
      const baOn = ba.enabled && ba.username;
      await this.api("/admin/security", { method: "PUT", body: JSON.stringify(this.adminSec) });
      // Если поменяли пароль админа — запомним его, чтобы не разлогиниться.
      if (this.adminSec.admin_password) {
        this.adminPassword = this.adminSec.admin_password;
        localStorage.setItem("adminPassword", this.adminPassword);
      }
      // Если поменяли код доступа — обновим свой.
      if (this.adminSec.access_code) {
        this.accessCode = this.adminSec.access_code;
        localStorage.setItem("accessCode", this.accessCode);
      }
      this.authStatus = await fetch("/api/auth/status").then((r) => r.json());
      // HTTP Basic Auth вступает в силу на уровне браузера — нужна перезагрузка,
      // чтобы появилось системное окно входа и браузер запомнил учётку.
      if (baOn) {
        await this.askConfirm(
          "HTTP Basic Auth включён. Страница перезагрузится — браузер спросит логин и пароль.",
          { okText: "Перезагрузить", cancelText: "Позже", danger: false }
        );
        location.reload();
        return;
      }
      this.showToast("Сохранено");
    },
    async saveTelegram() {
      await this.api("/admin/telegram", {
        method: "PUT",
        body: JSON.stringify({
          token: this.adminTg.token,
          enabled: this.adminTg.enabled,
          open_to_all: this.adminTg.open_to_all,
          model: this.adminTg.model,
          default_character_id: this.adminTg.default_character_id,
        }),
      });
      this.showToast("Сохранено");
    },
    async startBot() {
      try {
        this.adminTg.bot_state = await this.api("/admin/telegram/start", { method: "POST" });
      } catch (e) { this.showToast("Не удалось запустить бота — проверьте токен."); }
    },
    async stopBot() {
      this.adminTg.bot_state = await this.api("/admin/telegram/stop", { method: "POST" });
    },
    async wlAdd(id) {
      if (!id) return;
      this.adminTg = await this.api("/admin/telegram/whitelist/" + parseInt(id), { method: "POST" });
      this.newWlId = "";
    },
    async wlRemove(id) {
      this.adminTg = await this.api("/admin/telegram/whitelist/" + id, { method: "DELETE" });
    },

    // ---------- Инициализация приложения (после прохождения гейта) ----------
    async initApp() {
      // Ворота пройдены: с этого момента фоновые перечитки списка чатов
      // (сигнал соседней вкладки, возвращение к окну, минутный опрос) законны.
      this._appReady = true;
      // Панель из памяти браузера — сразу, до первого ответа сервера (этап 3).
      // Её уже могли показать ещё до проверки входа (mounted) — по памяти
      // последнего аккаунта; вошёл другой — та память не его, убираем.
      if (this._earlyListsKey && this._earlyListsKey !== this._listsKey()) {
        for (const k of ["characters", "allSessions", "groups", "personas", "sharedSessions"]) this[k] = [];
      }
      this._earlyListsKey = null;
      this._applyCachedLists();
      // Метки «пришёл ответ» из прошлого визита (пользователь уже известен) —
      // до открытия чата: открытие снимает метку своего чата.
      this._loadPendingChats();
      // Последний чат — по памяти, сразу (свежие сообщения догонят, 2.21.0).
      this._openChatFromCache();
      // Всё, что нужно на старте, запрашиваем РАЗОМ (2.18.0). Раньше подключение,
      // пресеты и настройки шли строго друг за другом, а списки — только после
      // них: на мобильном интернете каждый лишний круг — это секунда.
      const ask = (path) => this.api(path).then((v) => ({ v }), (e) => ({ e }));
      const got = (r) => { if (r.e) throw r.e; return r.v; };
      const pConn = ask("/settings/connection");
      const pPresets = ask("/presets");
      const pUi = ask("/settings/ui");
      const lists = Promise.all([this.loadCharacters(), this.loadPersonas(), this.loadHorae(),
        this.loadGroups(), this.loadFriends(), this.loadAllSessions()]);
      // Запуск может оборваться раньше, чем дойдёт до await lists (нет связи):
      // отказ списков тогда не должен стать необработанной ошибкой страницы.
      lists.catch(() => {});
      // Порядок применения — прежний: подключение, пресет по умолчанию, настройки.
      await this.loadConnection(got(await pConn));
      await this.loadPresets(got(await pPresets));
      const def = this._startupPreset();
      // Дефолт-пресет задаёт params; message_preload подтягиваем в любом случае.
      if (def) { this.applyPreset(def); await this.loadUiPrefs(false, got(await pUi)); }
      else await this.loadUiPrefs(true, got(await pUi));
      // Обычные параметры на месте — теперь можно накладывать пресет чата
      // (последний чат мог открыться по памяти ещё до пресетов).
      this._presetsReady = true;
      this._syncChatPreset();
      // Последний открытый чат — по его карточке, не дожидаясь списков
      // персонажей и чатов (после F5 сразу можно читать и писать).
      const fast = this._restoreLastChatFast();
      await lists;
      this._onFreshLists();
      this._safetyHint();
      // Восстанавливаем последний открытый чат (после F5 сразу можно писать);
      // если не вышло — показываем блок быстрого старта, а не открываем первого
      // персонажа молча: раньше это создавало чат как побочный эффект запуска.
      if ((await fast) || this.sessionId) this._afterFastRestore();
      else await this._restoreLastChat();
      // Ссылка на сообщение (#msg=чат-сообщение, 2.29.0) — открываем его.
      const link = this._parseMsgLink();
      if (link) await this.openMessageLink(link.sid, link.mid);
      this.loadDmThreads();
      // Периодически подтягиваем заявки в друзья/общие чаты — чтобы уведомления
      // в колокольчике появлялись без перезагрузки страницы.
      clearInterval(this._friendsTimer);
      if (this.authStatus.accounts_enabled && this.userToken) {
        this._friendsTimer = setInterval(() => this.loadFriends(), 20000);
      }
      // Счёт Google Cloud: администратору — уведомление, если оплата выключена
      // или кредит на исходе. Не тормозим запуск; сервер сам кэширует ответы
      // Google, так что ежечасная перечитка ничего не стоит.
      clearInterval(this._gcpTimer);
      if (this.gcpVisible) {
        setTimeout(() => this.loadGcp(), 4000);
        this._gcpTimer = setInterval(() => this.loadGcp(), 3600 * 1000);
      }
      // Сторож зависшего стриминга. Полуоткрытый TCP (удалённый сервер, NAT) не даёт
      // onclose: сокет «жив», но события не приходят — «печатает…» висит вечно, хотя
      // ответ давно сохранён на сервере. Что делать при тишине — см. _watchdogTick.
      clearInterval(this._streamWatchdog);
      this._streamWatchdog = setInterval(() => this._watchdogTick(), 10000);
      // Шина ходов всех чатов: «идёт ответ» в списке и уведомления о готовых.
      this._connectEvents();
      // Esc закрывает верхний оверлей — как ожидают от десктопного приложения.
      this._bindWake();
      if (!this._escBound) {
        this._escBound = true;
        // Удержание фокуса внутри верхнего оверлея. Без него Tab уходил гулять
        // по интерфейсу под затемнением: при окне в 40 сообщений и 8-11 кнопках
        // под каждым это больше 300 остановок на невидимых элементах.
        window.addEventListener("keydown", (e) => {
          if (e.key !== "Tab" || e.defaultPrevented) return;
          const el = this._topOverlay();
          if (!el) return;
          const items = this._focusables(el);
          if (!items.length) return;
          const first = items[0];
          const last = items[items.length - 1];
          const cur = document.activeElement;
          if (!el.contains(cur)) { e.preventDefault(); first.focus(); return; }
          if (e.shiftKey && cur === first) { e.preventDefault(); last.focus(); }
          else if (!e.shiftKey && cur === last) { e.preventDefault(); first.focus(); }
        });
        // Палитра: Ctrl+K на Windows и Linux, Cmd+K на маке. Перехватываем до
        // браузера, иначе Ctrl+K уедет в его строку поиска.
        window.addEventListener("keydown", (e) => {
          if (e.key !== "k" && e.key !== "K" && e.key !== "л" && e.key !== "Л") return;
          if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
          e.preventDefault();
          if (this.paletteOpen) this.closePalette();
          else this.openPalette();
        });
        window.addEventListener("keydown", (e) => {
          if (e.key !== "Escape" || e.defaultPrevented) return;
          if (this.paletteOpen) { this.closePalette(); return; }
          if (this.inspectorOpen) { this.closeInspector(); return; }
          if (this.dialog) { this.dialogCancel(); return; }
          if (this.lightbox) { this.lightbox = null; return; }
          if (this.headerMenu) { this.headerMenu = false; return; }
          if (this.plusMenu) { this.plusMenu = false; return; }
          if (this.notifOpen) { this.notifOpen = false; return; }
          if (this.inviteOpen) { this.inviteOpen = false; return; }
          if (this.membersOpen) { this.membersOpen = false; return; }
          if (this.kbOpen) { this.kbOpen = false; return; }
          if (this.groupModal) { this.groupModal = false; return; }
          if (this.profileOpen) { this.profileOpen = false; return; }
          if (this.debugOpen) { this.debugOpen = false; return; }
          if (this.usageOpen) { this.usageOpen = false; return; }
          if (this.adminOpen) { this.adminOpen = false; return; }
          if (this.drawerTab) { this.drawerTab = null; return; }
          // Режим композера — тоже слой, и выходить из него надо той же клавишей.
          // Раньше из режима арта можно было выйти только маленькой ссылкой
          // «отмена» внутри плашки, и обычное сообщение легко уходило в
          // генератор картинок.
          if (this.composerMode !== "text") { this.composerMode = "text"; return; }
          if (this.sidebarOpen && this.isTouch) { this.sidebarOpen = false; }
        });
      }
    },
  },

  watch: {
    // Списки сайдбара поменялись (перечитаны, мутация) — обновить их память.
    characters() { this._saveListsSoon(); },
    allSessions() { this._saveListsSoon(); },
    groups() { this._saveListsSoon(); },
    personas() { this._saveListsSoon(); },
    sharedSessions() { this._saveListsSoon(); },
    draftSig(sig) { this._onComposerChanged(sig); },
    // Новые пустые чаты ловим на любом перечитывании списков — откуда бы чат ни
    // взялся: эта вкладка, соседняя, импорт или Telegram-бот.
    // Меню «⋯» закрывают не только его кнопкой: любое вторичное действие,
    // сужение окна, открытие меню у соседней реплики. После каждого такого
    // закрытия намёк data-more у прежней ленты устаревал и гасил её правый край
    // — у реплик пользователя ровно там, где стоит «⋯». Пересчитываем все ленты
    // с намёком, а не только ту, по которой нажали.
    msgMenu() {
      this.$nextTick(() => {
        document.querySelectorAll(".msg-actions[data-more]").forEach((el) => this.msgStripEdge(el));
      });
    },
    // Любое изменение параметров генерации сохраняем в системе (с дебаунсом).
    params: { handler() { this.saveUiPrefs(); }, deep: true },
    sessionId() { this._syncChatPreset(); },
    sessionPresetId() { this._syncChatPreset(); },
    sessionPreset() { this._syncChatPreset(); },
    // Бюджет хода — знаменатель монитора токенов и полосы в шапке: после его
    // сохранения (PUT уходит из наблюдателя выше) отчёт перечитываем, иначе
    // «из бюджета хода» до следующего хода показывал бы прежнее число.
    "params.context_tokens"() { this._ctxAfterSave = true; },
    // Окно файлов: пустое поле — «по умолчанию сервера» (null), а не "" — его
    // сервер не принял бы, и ход упал бы на проверке параметров.
    "params.files_window"(v) {
      this._ctxAfterSave = true;
      if (v === "" || v == null || Number.isNaN(Number(v))) {
        if (v !== null) this.params.files_window = null;
        return;
      }
      const k = Math.max(-1, Math.min(10000, Math.round(Number(v))));
      if (k !== v) this.params.files_window = k;
    },
    soundOn(v) { localStorage.setItem("soundOn", v ? "1" : "0"); },
    notifySystem(v) { try { localStorage.setItem("notifySystem", v ? "1" : "0"); } catch (e) { /* приватный режим */ } },
    pendingChats: {
      handler(v) {
        // До загрузки сохранённых меток не пишем: пустой массив data() затёр бы их.
        if (!this._pendingLoaded) return;
        try { localStorage.setItem(this._pendingKey(), JSON.stringify(v.slice(-200))); } catch (e) {}
      },
      deep: true,
    },
    // «(N) TaleEngine»: сколько ответов пришло, пока вкладка была в фоне.
    titleUnread(n) {
      const base = this._baseTitle || "TaleEngine";
      document.title = n > 0 ? "(" + n + ") " + base : base;
    },
    streamFollow(v) { try { localStorage.setItem("streamFollow", v ? "1" : "0"); } catch (e) { /* приватный режим */ } },
    sendScroll(v) { try { localStorage.setItem("sendScroll", v ? "1" : "0"); } catch (e) { /* приватный режим */ } },
    mediaAutoFloat(v) {
      try { localStorage.setItem("mediaAutoFloat", v ? "1" : "0"); } catch (e) { /* приватный режим */ }
      if (!v && this._mediaIO) { this._mediaIO.disconnect(); this._mediaIO = null; }
    },

    // Фокус при открытии оверлея уходит внутрь, при закрытии ВОЗВРАЩАЕТСЯ на
    // вызвавший элемент. Раньше клавиатурный путь после каждого закрытия
    // начинался заново с начала страницы, а до дровера, стоящего в шаблоне
    // после ленты, надо было протабать весь чат.
    overlayOpen(open) {
      if (open) {
        this._focusReturn = document.activeElement;
        this.$nextTick(() => {
          const el = this._topOverlay();
          if (!el) return;
          const first = this._focusables(el)[0];
          if (first) first.focus();
          else { el.setAttribute("tabindex", "-1"); el.focus(); }
        });
        return;
      }
      const back = this._focusReturn;
      this._focusReturn = null;
      // Элемент мог исчезнуть вместе с закрытым окном — тогда возвращать некуда.
      if (back && document.contains(back)) back.focus();
    },

    // Объявляем этапы хода, а не токены.
    // Итог хода («получен», «остановлен», ошибка) объявляет finishStream: он
    // один знает, появился ли ответ на самом деле.
    streaming(on) {
      if (on) this.liveStatus = "Генерация ответа началась";
      if (on) this._startTelemetry();
      else this._stopTelemetry();
      // Время в индикаторе хода тикает раз в секунду — только пока ход идёт.
      clearInterval(this._turnTicker);
      this._turnTicker = null;
      if (on) {
        this.turnNow = Date.now();
        this._turnTicker = setInterval(() => { this.turnNow = Date.now(); }, 1000);
      }
    },
    // Полоса заполнения окна должна относиться к ОТКРЫТОМУ чату, иначе она
    // показывала бы вес предыдущего.
    // То же со статусом мастер-памяти: опрос прежнего чата снимаем, иначе его
    // ответ (и тост о завершении) пришёл бы в чужой чат. Статус нужен только
    // открытой вкладке «Память» — без неё запрос не шлём. Счёт сбоев связи
    // тоже чужой: в новом чате «Нет связи» не должно всплыть после первого же.
    sessionId() {
      this.ctxStats = null;
      this.loadCtxStats();
      // Лорбук — записи открытого чата; форма правки прежнего чата тут не к месту.
      this.horaeEdit = this.blankHorae();
      this.loadHorae().catch(() => {});
      this._stopMemPoll();
      this.memStatus = null;
      this.memPollFails = 0;
      if (this.drawerTab === "memory") this.loadMemStatus();
    },
    // Вкладку «Память» открывают не только её кнопкой (импорт чата переключает
    // на неё сам), поэтому статус грузим по факту смены вкладки. Монитор
    // токенов — тоже: отчёт снят после прошлого хода, а с тех пор могли
    // смениться окно, бюджет или снимок.
    // Сменили модель в «Генерации» — состояние хранилища файлов у неё своё.
    "params.model"() {
      if (this.drawerTab !== "generation") return;
      clearTimeout(this._mediaTimer);
      this._mediaTimer = setTimeout(() => this.loadMediaStatus(), 600);
    },
    drawerTab(tab) {
      // «Хроники» отдельной вкладкой больше нет — она внутри «Памяти».
      if (tab === "horae") {
        this.openMemory("state");
        return;
      }
      if (tab === "connection" && !this.voiceCfg) this.loadVoiceCfg(true);
      if (tab === "connection" && !this.vaultCfg && this.isAdmin) this.loadVaultCfg();
      if (tab === "connection" && this.connection && !this.connection.routing) this.connection.routing = {};
      if (tab === "character" && !this.elVoices) this.ensureVoices().catch(() => {});
      if (tab === "memory") {
        this.loadMemStatus();
        this.loadCtxStats();
        this.loadHoraeGlobal();
        this.loadUserMemory();
        this.diaryChar = null;   // по умолчанию — дневник персонажа открытого чата
        this.loadDiary();
      }
      if (tab === "generation") {
        this.loadMediaStatus();
        if (this.gcpVisible && Date.now() - this.gcpLoadedAt > 10 * 60 * 1000) this.loadGcp();
      }
    },
    // Ввод в палитре: поиск по репликам идёт на сервер с дебаунсом, чтобы не
    // слать запрос на каждую букву.
    paletteQuery() {
      this.paletteIndex = 0;
      this.scheduleSearch();
    },
    chatError(text) {
      if (text) this.liveStatus = "Ошибка генерации: " + text;
    },
  },

  async mounted() {
    // Живые лимиты: раз в 4 с, пока вкладка на виду и открыт чат (2.33.0).
    this._hudTimer = setInterval(() => {
      if (this.sessionId && document.visibilityState === "visible") this.loadLiveUsage();
    }, 4000);
    // Черновик привязан к чату: смену чата ловим сразу (sync) — пока поле ещё
    // показывает прежний чат, — при любом способе переключения (см. _draftSwitch).
    this.$watch("sessionId", (nv, ov) => this._draftSwitch(ov, nv), { flush: "sync" });
    // Ссылка на сообщение, вставленная в уже открытую вкладку (2.29.0).
    window.addEventListener("hashchange", () => {
      const link = this._parseMsgLink();
      if (link) this.openMessageLink(link.sid, link.mid);
    });
    // Копирование кода: один слушатель на документ (разметка сообщений приходит
    // из v-html и перерисовывается, вешать обработчики на каждый блок бессмысленно).
    document.addEventListener("click", this._onDocClick);
    // Клавиши перемещения по чату: Home/End и Alt+↑/↓ (см. _onNavKey — в полях
    // ввода они не перехватываются).
    document.addEventListener("keydown", this._onNavKey);
    // Плавающий плеер: «play» не всплывает, поэтому ловим на погружении — один
    // слушатель на все аудио и видео ленты (см. _onMediaPlay).
    document.addEventListener("play", this._onMediaPlay, true);
    // Реактивный список чатов: мутации шлют CHATLIST_EVENT, здесь его ловим
    // (см. _onChatListEvent). Vue перерисует только изменившиеся строки
    // (key = вид + id): без моргания, без сброса прокрутки сайдбара и без потери
    // фокуса — список при перечитке не очищается, новые строки просто ложатся
    // на место старых.
    window.addEventListener(CHATLIST_EVENT, this._onChatListEvent);
    // Соседние вкладки. Проверка наличия обязательна: BroadcastChannel нет в
    // старых Safari, а конструктор бросает в песочнице с запрещённым хранилищем.
    try {
      if (typeof BroadcastChannel !== "undefined") {
        this._chatChannel = new BroadcastChannel(CHATLIST_CHANNEL);
        this._chatChannel.onmessage = this._onChatChannel;
      }
    } catch (e) { this._chatChannel = null; }
    // Реплики из Telegram-бота сервер не объявляет: подбираем их, когда человек
    // возвращается к вкладке, и раз в минуту, пока вкладка на виду. Скрытую
    // вкладку не опрашиваем — там список всё равно никто не видит.
    document.addEventListener("visibilitychange", this._onChatListWake);
    window.addEventListener("focus", this._onChatListWake);
    this._chatListPoll = setInterval(this._pollChatList, 60000);
    // Ширина окна для строки действий под сообщением. Слушаем изменение, а не
    // читаем один раз: окно десктопа сужают и расширяют на ходу, и строка
    // должна перестраиваться вместе с вёрсткой, а не после F5.
    try {
      const mq = window.matchMedia && window.matchMedia("(max-width: 767.98px)");
      if (mq) {
        this.narrow = mq.matches;
        const onMq = (ev) => { this.narrow = ev.matches; if (!ev.matches) this.msgMenu = null; };
        if (mq.addEventListener) mq.addEventListener("change", onMq);
        else if (mq.addListener) mq.addListener(onMq);   // Safari до 14
      }
    } catch (e) { this.narrow = false; }
    // Тип указателя. Раскрытие действий по наведению существует только для
    // мыши: правило вынесено в @media (hover: hover), и на телефоне оно не
    // срабатывает никогда — там нужна своя механика раскрытия, а не та же
    // разметка в другом оформлении.
    try {
      this.coarse = !!(window.matchMedia && window.matchMedia("(pointer: coarse)").matches);
    } catch (e) { this.coarse = false; }
    this.accessCode = localStorage.getItem("accessCode") || "";
    this.adminPassword = localStorage.getItem("adminPassword") || "";
    this.userToken = localStorage.getItem("userToken") || "";
    this.soundOn = localStorage.getItem("soundOn") !== "0";
    // Системные уведомления включены, только если разрешение всё ещё есть:
    // его могли отозвать в настройках браузера между визитами.
    try {
      this.notifySystem = localStorage.getItem("notifySystem") === "1"
        && typeof Notification !== "undefined" && Notification.permission === "granted";
    } catch (e) { this.notifySystem = false; }
    this._baseTitle = document.title || "TaleEngine";
    document.addEventListener("visibilitychange", this._onTabVisible);
    this.streamFollow = localStorage.getItem("streamFollow") === "1";
    this.sendScroll = localStorage.getItem("sendScroll") === "1";
    this.mediaAutoFloat = localStorage.getItem("mediaAutoFloat") !== "0";
    // Профиль спрашиваем сразу, вместе со статусом (2.18.0): токен есть —
    // скорее всего, режим аккаунтов, и второй круг по сети не нужен. Запрос без
    // побочных эффектов: в другом режиме ответ просто не используется.
    const meEarly = this.userToken ? this.fetchMe() : null;
    // Панель из памяти — ещё до ответа о входе (этап 3): память последнего
    // аккаунта на этом устройстве. initApp проверит, что вошёл тот же.
    try {
      const last = localStorage.getItem("taleLists:last");
      if (last && (this.userToken || last.endsWith(":anon")) && this._applyCachedLists(last)) {
        this._earlyListsKey = last;
      }
    } catch (e) {}
    try {
      this.authStatus = await fetch("/api/auth/status").then((r) => r.json());
    } catch (e) {}
    // Режим аккаунтов: нужен вход по логину/паролю.
    if (this.authStatus.accounts_enabled) {
      const me = meEarly ? await meEarly : null;
      if (!me) { this._dropEarlyLists(); this.needAuth = true; return; }
      this.currentUserObj = me;
      await this.initApp().catch((e) => this._startFailed(e));
      return;
    }
    // Иначе — код доступа (если задан).
    if (this.authStatus.access_required) {
      const ok = this.accessCode && (await this.checkCode(this.accessCode));
      if (!ok) { this._dropEarlyLists(); this.needAccess = true; return; }
    }
    await this.initApp().catch((e) => this._startFailed(e));
  },

  template: `
  <div v-if="needAuth" class="gate">
    <div class="gate-box">
      <h2>TaleEngine</h2>
      <!-- Вкладки были парой кнопок, у которых состояние несла ОДНА css-заливка:
           в дереве доступности лежали два одинаковых пункта, и какой из них
           открыт — не сообщалось ничем. Теперь это настоящий tablist: роль,
           aria-selected и стрелки влево/вправо. type="button" проставлен явно —
           кнопка без типа внутри формы отправляет её. -->
      <div class="row" style="gap:6px; margin-bottom:8px" role="tablist" aria-label="Вход или регистрация">
        <button type="button" ref="gateTabLogin" id="gate-tab-login" role="tab"
                aria-controls="gate-panel" :aria-selected="authTab==='login' ? 'true' : 'false'"
                :tabindex="authTab==='login' ? 0 : -1"
                :class="authTab==='login'?'btn-primary':''" style="flex:1"
                @click="setAuthTab('login')"
                @keydown.left.prevent="setAuthTab('register', true)"
                @keydown.right.prevent="setAuthTab('register', true)">Вход</button>
        <button type="button" ref="gateTabRegister" id="gate-tab-register" role="tab"
                aria-controls="gate-panel" :aria-selected="authTab==='register' ? 'true' : 'false'"
                :tabindex="authTab==='register' ? 0 : -1"
                :class="authTab==='register'?'btn-primary':''" style="flex:1"
                @click="setAuthTab('register')"
                @keydown.left.prevent="setAuthTab('login', true)"
                @keydown.right.prevent="setAuthTab('login', true)">Регистрация</button>
      </div>
      <div id="gate-panel" role="tabpanel"
           :aria-labelledby="authTab==='register' ? 'gate-tab-register' : 'gate-tab-login'">
        <!-- Постоянный текст, а не подсказка по наведению: восстановления пароля
             в продукте нет, сбросить его может только администратор, и цена
             незнания здесь — все истории, которые человек напишет. О таком
             предупреждают до того, как пароль придуман, а не после. -->
        <p v-if="authTab==='register'" id="gate-pass-warn" class="gate-warn">
          Восстановления пароля нет. Забыли — сбросить сможет только
          администратор, а до этого ваши истории останутся недоступны.
          Сохраните пароль в менеджере паролей.
        </p>
        <!-- Настоящая form: Enter срабатывает из любого поля, а не только из
             пароля, куда он был подвешен вручную. required вернул честную
             реакцию на пустую отправку — раньше пустая форма уходила на сервер
             и возвращалась чужим по смыслу «Неверный логин или пароль». -->
        <form @submit.prevent="submitAuth">
          <!-- Подпись даёт <label>, а не placeholder: placeholder исчезает с
               первым набранным символом, и у поля не остаётся имени ни на
               экране, ни в дереве доступности (WCAG 3.3.2). -->
          <label>Логин
            <input v-model="authForm.username" type="text" required autocomplete="username" />
          </label>
          <!-- autocomplete здесь не украшение: без него менеджер паролей не
               предлагает сохранить учётку, а восстанавливать её потом нечем. -->
          <label>Пароль
            <input v-model="authForm.password" :type="authPassShown ? 'text' : 'password'"
                   required :minlength="authTab==='register' ? 8 : null"
                   :autocomplete="authTab==='register' ? 'new-password' : 'current-password'"
                   :aria-describedby="authTab==='register' ? 'gate-pass-warn' : null" />
            <span v-if="authTab==='register'" class="gate-hint">Не короче 8 символов.</span>
          </label>
          <label v-if="authTab==='register'">Повторите пароль
            <input v-model="authPassword2" :type="authPassShown ? 'text' : 'password'"
                   required autocomplete="new-password" />
          </label>
          <!-- Показ пароля — обычный чекбокс, а не кнопка внутри поля: он
               открывает обе строки разом, и именно так проверяют совпадение. -->
          <label class="check">
            <input type="checkbox" v-model="authPassShown" /> Показать пароль
          </label>
          <p v-if="accessError" class="status-err" role="alert">{{ accessError }}</p>
          <button type="submit" class="btn-primary" style="width:100%; margin-top:8px">
            {{ authTab==='register' ? 'Зарегистрироваться' : 'Войти' }}
          </button>
        </form>
      </div>
    </div>
  </div>

  <div v-else-if="needAccess" class="gate">
    <div class="gate-box">
      <h2>TaleEngine</h2>
      <p class="muted">Приложение защищено кодом доступа.</p>
      <!-- Та же болезнь, что и на входе: поле было подписано только
           placeholder-ом и оставалось безымянным с первого символа, а Enter
           висел на самом поле вместо формы. -->
      <form @submit.prevent="submitAccess">
        <label>Код доступа
          <!-- Код общий на всю установку, а не личный пароль: autocomplete
               выключен, чтобы менеджер паролей не завёл под него учётку. -->
          <input v-model="accessInput" type="password" required autocomplete="off" />
        </label>
        <p v-if="accessError" class="status-err" role="alert">{{ accessError }}</p>
        <button type="submit" class="btn-primary" style="width:100%; margin-top:8px">Войти</button>
      </form>
    </div>
  </div>

  <template v-else>
  <div :class="['app-grid', !sidebarOpen ? 'sb-hidden' : '', canvasOpen ? 'with-canvas' : '', 'pane-' + mobilePane, 'view-' + viewMode, 'shell-' + shellLayout]">

    <!-- Заголовок первого уровня. Во всём приложении не было НИ ОДНОГО h1:
         скринридер открывал страницу без точки входа, а команда «перейти к
         заголовку 1» не находила ничего. Глазами он не нужен — название чата
         и так стоит в шапке, — поэтому .sr-only, а не видимая строка. -->
    <h1 class="sr-only">TaleEngine</h1>

    <!-- Затемнение под мобильным сайдбаром -->
    <div v-if="sidebarOpen" class="backdrop" @click="sidebarOpen=false"></div>

    <!-- ===== Левый сайдбар: разделы-аккордеоны ===== -->
    <!-- Ориентир навигации. В дереве доступности не было ни одного ориентира:
         быстрый переход по регионам (rotor, D в NVDA) приводил в пустоту, и до
         списка чатов приходилось табать через всю шапку. -->
    <div :class="['sidebar', sidebarOpen ? 'open' : '']" role="navigation" aria-label="Персонажи и чаты">

      <!-- Раздел: Персонажи -->
      <div class="acc">
        <button class="acc-head" @click="toggleSection('characters')"
                :aria-expanded="openSections.characters ? 'true' : 'false'">
          <span class="acc-icon">🎭</span><span class="acc-title">Персонажи</span>
          <span class="acc-chevron" :class="{ open: openSections.characters }">▸</span>
        </button>
        <div class="acc-body" :class="{ open: openSections.characters }">
          <div class="row" style="padding: 6px 12px; gap:6px">
            <button class="btn-primary" style="flex:1" @click="createCharacter">+ Новый</button>
            <label class="btn-icon" style="margin:0; cursor:pointer" title="Импорт персонажа PNG/JSON">
              📥<input type="file" accept=".png,.json" class="file-input" @change="importCharacter"
                     aria-label="Импорт персонажа из файла PNG или JSON" />
            </label>
            <label class="btn-icon" style="margin:0; cursor:pointer" title="Импорт чата: нативный AiChat (.aichat.json) или SillyTavern (.jsonl)">
              💬<input type="file" accept=".jsonl,.json" class="file-input" @change="importChat"
                     aria-label="Импорт чата из файла AiChat или SillyTavern" />
            </label>
          </div>
          <div class="list-search" v-if="characters.length > 5">
            <!-- Полю поиска нужно ИМЯ, а не только подсказка: placeholder гаснет
                 на первом же введённом символе и именем поля не считается. -->
            <input v-model="charFilter" placeholder="Поиск по персонажам…" aria-label="Поиск по персонажам" @click.stop />
            <button v-if="charFilter" class="btn-icon" @click.stop="charFilter=''" title="Очистить" aria-label="Очистить">✕</button>
          </div>
          <!-- Строка списка это КНОПКА, а не div с обработчиком: иначе с клавиатуры
               можно удалить чат, но нельзя его открыть. Действия лежат СОСЕДЯМИ
               кнопки, а не внутри неё: интерактивный элемент внутри кнопки
               недопустим и ломает и клавиатуру, и скринридер. -->
          <div v-for="c in filteredCharacters" :key="c.id"
               :class="['list-item', c.id === selectedCharacterId ? 'active' : '', c.pinned ? 'pinned' : '',
                        rowMenu === 'c'+c.id ? 'row-menu-open' : '']">
            <button type="button" class="row-main" @click="rowMenu = null; selectCharacter(c)"
                    :aria-current="c.id === selectedCharacterId ? 'true' : null"
                    :aria-label="'Персонаж ' + c.name + (c.pinned ? ', закреплён' : '')">
              <span class="avatar" aria-hidden="true"><img v-if="c.avatar_path" :src="imgSrc(c.avatar_path)" class="avatar" alt=""
                    fetchpriority="low" decoding="async" />{{ c.avatar_path ? '' : c.name.charAt(0) }}</span>
              <span class="grow row-title">
                <span v-if="c.pinned" class="pin-mark" aria-hidden="true">📌</span>
                <span class="row-name">{{ c.name }}</span>
              </span>
            </button>
            <button v-if="coarse && rowMenu !== 'c'+c.id" class="btn-icon row-more"
                    @click.stop="rowMenu = 'c'+c.id"
                    title="Действия с персонажем" aria-label="Действия с персонажем"
                    aria-expanded="false">⋯</button>
            <span class="row-actions" v-if="!coarse || rowMenu === 'c'+c.id">
              <button class="btn-icon" @click.stop="togglePinCharacter(c)"
                      :title="c.pinned ? 'Открепить' : 'Закрепить наверху'" :aria-label="c.pinned ? 'Открепить' : 'Закрепить наверху'">{{ c.pinned ? '📍' : '📌' }}</button>
              <button class="btn-icon" @click.stop="exportCharacter(c)" title="Экспорт (JSON + лор Horae)" aria-label="Экспорт (JSON + лор Horae)">⬇</button>
              <button class="btn-icon" @click.stop="deleteCharacter(c)" title="Удалить" aria-label="Удалить">🗑</button>
              <button v-if="coarse" class="btn-icon" @click.stop="rowMenu = null"
                      title="Свернуть" aria-label="Свернуть действия">✕</button>
            </span>
          </div>
          <div v-if="charFilter && !filteredCharacters.length" class="list-empty">Ничего не найдено</div>
          <!-- Пустое состояние существовало только для поиска: при нуле
               персонажей раздел показывал две кнопки и пустоту под ними, и
               ничто не говорило, что делать дальше и с чего начинается
               хорошая история. -->
          <div v-else-if="!charFilter && !characters.length" class="list-empty">
            Персонажей пока нет. Создайте своего кнопкой «+ Новый» — или
            импортируйте готовую карточку SillyTavern (PNG или JSON).
          </div>
        </div>
      </div>

      <!-- Раздел: ВСЕ чаты. Раньше он существовал только при выбранном
           персонаже, и чтобы найти чат, надо было сначала вспомнить персонажа,
           то есть вспомнить ответ до того, как задал вопрос. Теперь это одна
           лента личных, групповых и общих чатов, а персонаж — фильтр поверх. -->
      <div class="acc">
        <button class="acc-head" @click="toggleSection('chats')"
                :aria-expanded="openSections.chats ? 'true' : 'false'">
          <span class="acc-icon">💬</span>
          <span class="acc-title">Чаты<template v-if="chatFilterChar !== null && selectedCharacter"> — {{ selectedCharacter.name }}</template></span>
          <span class="acc-chevron" :class="{ open: openSections.chats }">▸</span>
        </button>
        <div class="acc-body" :class="{ open: openSections.chats }">
          <div class="row" style="padding: 6px 12px; gap:6px">
            <button @click="newChat" style="flex:1" :disabled="!selectedCharacter"
                    :title="selectedCharacter ? 'Новый чат с ' + selectedCharacter.name : 'Сначала выберите персонажа'">+ Новый чат</button>
            <button class="btn-icon" @click="openGroupModal" title="Собрать группу персонажей"
                    aria-label="Собрать группу персонажей">👥</button>
            <button class="btn-icon" @click="openPalette()" title="Поиск по сообщениям (Ctrl+K)"
                    aria-label="Поиск по сообщениям, Ctrl+K">🔍</button>
          </div>
          <!-- Чипы фильтра. Клик по чипу меняет ТОЛЬКО фильтр: он не открывает
               чат и не закрывает сайдбар, поэтому по спискам можно ходить. -->
          <div class="chip-row" v-if="chatFilterChips.length > 1">
            <button class="filter-chip" :class="{ on: chatFilterChar === null }"
                    @click="chatFilterChar = null"
                    :aria-pressed="chatFilterChar === null ? 'true' : 'false'">Все · {{ unifiedChats.length }}</button>
            <button v-for="ch in chatFilterChips" :key="'fc'+ch.id" class="filter-chip"
                    :class="{ on: chatFilterChar === ch.id }"
                    @click="chatFilterChar = (chatFilterChar === ch.id ? null : ch.id)"
                    :aria-pressed="chatFilterChar === ch.id ? 'true' : 'false'">{{ ch.name }} · {{ ch.n }}</button>
          </div>
          <div class="list-search" v-if="unifiedChats.length > 5">
            <input v-model="chatFilter" placeholder="Поиск по названиям…" aria-label="Поиск по названиям чатов" @click.stop />
            <button v-if="chatFilter" class="btn-icon" @click.stop="chatFilter=''" title="Очистить" aria-label="Очистить">✕</button>
          </div>
          <div v-for="s in visibleChats" :key="s.kind + s.id"
               :class="['list-item', 'row2', s.id === sessionId ? 'active' : '', s.pinned ? 'pinned' : '',
                        rowMenu === 's'+s.id ? 'row-menu-open' : '']">
            <button type="button" class="row-main" @click="openChatRow(s)"
                    :title="s.title + ' — чат #' + s.id"
                    :aria-current="s.id === sessionId ? 'true' : null"
                    :aria-label="(s.kind === 'group' ? 'Группа ' : s.kind === 'shared' ? 'Общий чат ' : 'Чат ') + s.title + (s.character_name ? ', ' + s.character_name : '') + (s.pinned ? ', закреплён' : '') + (chatBusy(s.id) ? ', идёт ответ' : '') + (pendingChats.includes(s.id) ? ', пришёл новый ответ' : '') + (s.last_at ? ', ' + shortWhen(s.last_at) : '')">
              <!-- «Идёт ответ» — пульсирующее кольцо, «пришёл ответ» — сплошная
                   точка: два состояния различаются формой, а не только цветом. -->
              <span v-if="chatBusy(s.id)" class="proc-dot" aria-hidden="true" title="Идёт ответ"></span>
              <span v-else-if="pendingChats.includes(s.id)" class="reply-dot" aria-hidden="true"></span>
              <span class="grow row-text">
                <span class="row-title">
                  <span v-if="s.pinned" class="pin-mark" aria-hidden="true">📌</span>
                  <span v-if="s.kind !== 'chat'" class="kind-mark" aria-hidden="true">{{ s.kind === 'group' ? '👥' : '🔗' }}</span>
                  <span class="row-name">{{ s.title }}</span>
                </span>
                <span class="row-sub" v-if="s.preview">{{ s.preview }}</span>
                <span class="row-sub muted" v-else-if="s.character_name">{{ s.character_name }}</span>
                <span class="row-sub muted" v-else>пустой чат</span>
              </span>
              <span class="row-time" v-if="s.last_at" aria-hidden="true">{{ shortWhen(s.last_at) }}</span>
            </button>
            <!-- На тач-устройствах пять действий прячутся за одну кнопку.
                 Раньше вынос из потока жил только внутри @media (hover: hover),
                 и на телефоне пять кнопок по 44px занимали 234 из 315 пикселей
                 сайдбара: заголовку и превью оставалось около 58, то есть
                 отличить один чат от другого было нельзя. -->
            <button v-if="coarse && s.kind !== 'shared' && rowMenu !== 's'+s.id"
                    class="btn-icon row-more" @click.stop="rowMenu = 's'+s.id"
                    title="Действия с чатом" aria-label="Действия с чатом"
                    aria-expanded="false">⋯</button>
            <span class="row-actions" v-if="s.kind !== 'shared' && (!coarse || rowMenu === 's'+s.id)">
              <button class="btn-icon" @click.stop="togglePinSession(s)"
                      :title="s.pinned ? 'Открепить' : 'Закрепить наверху'" :aria-label="s.pinned ? 'Открепить' : 'Закрепить наверху'">{{ s.pinned ? '📍' : '📌' }}</button>
              <button class="btn-icon" @click.stop="exportSession(s)" title="Экспорт чата (нативный формат AiChat)" aria-label="Экспорт чата (нативный формат AiChat)">💾</button>
              <button v-if="authStatus.accounts_enabled" class="btn-icon" @click.stop="openInvite(s)" title="Пригласить друга" aria-label="Пригласить друга">🔗</button>
              <button class="btn-icon" @click.stop="renameSession(s)" title="Переименовать" aria-label="Переименовать">✎</button>
              <button class="btn-icon" @click.stop="deleteSession(s)" title="Удалить чат" aria-label="Удалить чат">🗑</button>
              <button v-if="coarse" class="btn-icon" @click.stop="rowMenu = null"
                      title="Свернуть" aria-label="Свернуть действия">✕</button>
            </span>
          </div>
          <div v-if="!visibleChats.length" class="list-empty">
            {{ chatFilter || chatFilterChar !== null ? 'Ничего не найдено' : 'Чатов пока нет' }}
          </div>
        </div>
      </div>

      <!-- Разделы «Группы» и «Доступные мне» слились с общим списком чатов выше:
           три списка одной сущности с тремя разными правилами строки были ровно
           тем, из-за чего пользователь не мог опереться ни на одно из них.
           Кнопка создания группы переехала к кнопке нового чата. -->

    </div>

    <!-- ===== Центр: чат ===== -->
    <!-- Основная область. Без role="main" пропуск к содержимому не работал:
         прыгать было некуда, и каждый вход в приложение начинался с обхода
         сайдбара целиком. -->
    <div class="chat" role="main" @dragover.prevent="dragOver = !!sessionId" @dragleave.prevent="dragOver=false" @drop.prevent="onDrop">
      <div v-if="dragOver" class="drop-overlay">📎 Отпустите файл — он прикрепится к сообщению</div>
      <div class="chat-header">
        <button class="btn-icon hamburger" @click="sidebarOpen=!sidebarOpen" title="Меню" aria-label="Меню">☰</button>
        <button v-if="canvasOpen" class="btn-icon only-mobile" @click="mobilePane='canvas'" title="Открыть Canvas" aria-label="Открыть Canvas">📋</button>
        <!-- Аватарка персонажа (для группы — первого участника с аватаркой) -->
        <span v-if="sessionId" class="header-ava">
          <!-- Пустой alt обязателен: без атрибута скринридер зачитывает вслух
               путь к файлу аватарки, а имя персонажа и так стоит рядом текстом. -->
          <img v-if="headerAvatar" :src="headerAvatar" alt="" />
          <span v-else>{{ currentIsGroup ? '👥' : (currentSessionTitle || 'T').charAt(0).toUpperCase() }}</span>
        </span>
        <!-- Идентичность чата: одна строка вместо заголовка и дублирующей его
             пилюли. Номер чата остаётся, по нему удобно ссылаться. -->
        <span class="header-id">
          <span class="title" :title="headerSubtitle">{{ headerTitle }}</span>
          <span v-if="headerSubtitle" class="header-sub">{{ headerSubtitle }}</span>
        </span>
        <!-- Статус связи виден ТОЛЬКО когда связи нет. Вечно зелёный «online»
             занимал место в самой дорогой по вниманию полосе и не читался. -->
        <!-- Распорника здесь нет намеренно: .header-id уже растягивается, и второй
             flex:1 делил бы полосу пополам, подвешивая плашку обрыва связи ровно
             посередине шапки, вдали и от заголовка, и от кнопок. -->
        <span v-if="!connected" class="pill status-err" title="Связь с сервером потеряна, идёт переподключение">⟳ реконнект</span>
        <!-- Три режима — центральное понятие продукта, но жили они в безымянном
             «⋯» среди двенадцати плоских пунктов: пока меню закрыто, концепции
             на экране не существовало, а «Сцена» стояла в одном ряду со «Звук
             вкл». Здесь они на виду и ровно одной группой, а не тремя лишними
             иконками в общей полосе: у поля viewMode одно значение, и орган
             управления у него обязан быть один. Из «⋯» пункты убраны — дубля нет. -->
        <div class="view-seg" role="group" aria-label="Режим ленты">
          <button v-for="m in viewModes" :key="'vm' + m.id" class="btn-icon"
                  :class="viewMode === m.id ? 'on' : ''"
                  :aria-pressed="viewMode === m.id ? 'true' : 'false'"
                  :title="m.label + ' — ' + m.hint"
                  :aria-label="'Режим ленты: ' + m.label + ', ' + m.hint"
                  @click="setViewMode(m.id)">{{ m.icon }}</button>
        </div>
        <button class="btn-icon" @click="openPalette()"
                title="Поиск по сообщениям и команды (Ctrl+K)"
                aria-label="Поиск по сообщениям и команды, Ctrl+K">🔍</button>
        <!-- «Люди»: личная переписка с друзьями (2.29.0). -->
        <button v-if="currentUserObj" class="btn-icon people-btn" @click="openPeople()"
                :title="'Люди: личные сообщения' + (dmUnread ? ' — непрочитанных: ' + dmUnread : '')"
                :aria-label="'Люди: личные сообщения' + (dmUnread ? ', непрочитанных ' + dmUnread : '')">
          💬<span v-if="dmUnread" class="notif-badge">{{ dmUnread }}</span>
        </button>
        <!-- Колокольчик уведомлений: входящие заявки в друзья -->
        <div v-if="currentUserObj" class="notif-wrap">
          <button class="btn-icon" @click="notifOpen=!notifOpen" title="Уведомления" aria-label="Уведомления">
            🔔<span v-if="friendsIncoming.length" class="notif-badge">{{ friendsIncoming.length }}</span>
          </button>
          <div v-if="notifOpen" class="notif-backdrop" @click="notifOpen=false"></div>
          <div v-if="notifOpen" class="notif-dropdown">
            <div class="notif-head">Уведомления</div>
            <div v-if="!friendsIncoming.length" class="muted" style="padding:10px">Новых заявок нет.</div>
            <div v-for="f in friendsIncoming" :key="f.friendship_id" class="notif-item">
              <div>👤 <b>{{ f.username }}</b> хочет добавить вас в друзья</div>
              <div class="row" style="gap:6px;margin-top:6px">
                <button class="btn-primary" @click="acceptFriend(f)">Принять</button>
                <button class="btn-danger" @click="declineFriend(f)">Отклонить</button>
              </div>
            </div>
          </div>
        </div>
        <button class="btn-icon" @click="drawerTab = drawerTab ? null : 'generation'" title="Настройки" aria-label="Настройки">⚙</button>
        <!-- Редкие действия живут здесь на ВСЕХ экранах, а не только на телефоне.
             Механизм был написан ещё для мобильной шапки, но к десктопу его тогда
             не применили, и девять кнопок продолжали висеть в полосе. -->
        <div class="header-menu-wrap">
          <button class="btn-icon" @click="headerMenu=!headerMenu" title="Ещё" aria-label="Ещё">⋯</button>
          <div v-if="headerMenu" class="plus-backdrop" @click="headerMenu=false"></div>
          <div v-if="headerMenu" class="plus-menu header-menu">
            <!-- Режимы ленты отсюда убраны: они переехали в сегментированный
                 переключатель шапки. Держать их в двух местах нельзя — у одного
                 состояния один орган управления, иначе человек ищет, какой из
                 двух главнее, вместо того чтобы переключать комнату. -->
            <!-- Обустройство комнаты. Раскладка меняется редко — раз выбрал и
                 живёшь, — поэтому её место здесь и в палитре, а не рядом с
                 режимом ленты в шапке: частое и редкое рядом путают. -->
            <div class="menu-group" role="group" aria-label="Раскладка оболочки">
              <span class="menu-group-title">Раскладка</span>
              <button v-for="s in shellLayouts" :key="'sl' + s.id"
                      :class="{ on: shellLayout === s.id }"
                      :aria-pressed="shellLayout === s.id ? 'true' : 'false'"
                      :title="s.hint"
                      @click="setShellLayout(s.id); headerMenu=false">{{ s.icon }} {{ s.label }}</button>
            </div>
            <button v-if="sessionId" @click="openInspector(); headerMenu=false">🔬 Инспектор хода</button>
            <button v-if="sessionId" @click="openKnowledge(); headerMenu=false">📚 База знаний</button>
            <button v-if="sessionId && !sharedView" @click="openMembers(); headerMenu=false">👥➕ {{ currentIsGroup ? 'Участники группы' : 'Добавить персонажа' }}</button>
            <button v-if="currentIsGroup" @click="toggleDirector(); headerMenu=false">🎬 ИИ-режиссёр: {{ currentGroup.director ? 'вкл' : 'выкл' }}</button>
            <button @click="soundOn=!soundOn; headerMenu=false">{{ soundOn ? '🔊 Звук вкл' : '🔇 Звук выкл' }}</button>
            <button v-if="currentUserObj" @click="openProfile(); headerMenu=false">👤 Профиль {{ currentUserObj.username }}</button>
            <button v-if="sessionId && authStatus.accounts_enabled && !sharedView" @click="openInvite({ id: sessionId }); headerMenu=false">👥 Пригласить в чат</button>
            <button v-if="sessionId" @click="bgPicker=!bgPicker; headerMenu=false">🖼 Фон чата</button>
            <button @click="openDebug(); headerMenu=false">🐞 Отладка LLM</button>
            <button v-if="isAdmin" @click="openAdmin(); headerMenu=false">🛡 Администрирование</button>
            <!-- Аккаунт Google одним нажатием (2.25.0): только когда их больше одного. -->
            <template v-if="isAdmin && (connection.accounts || []).length > 1">
              <button v-for="(a, i) in connection.accounts" :key="'acc' + i" @click="switchAccount(i); headerMenu=false"
                :aria-pressed="i === activeAccountIndex()">{{ i === activeAccountIndex() ? '✓' : '☁' }} {{ a.name }}</button>
            </template>
          </div>
        </div>
      </div>

      <!-- Выбор фона чата -->
      <div v-if="bgPicker" class="bg-picker">
        <div class="bg-row">
          <button v-for="b in bgPresets" :key="b.name" class="bg-swatch" :style="b.value ? {background:b.value} : {}"
                  @click="setBackground(b.value)" :title="b.name" :aria-label="b.name">{{ b.value ? '' : '∅' }}</button>
          <label class="btn" style="margin:0;cursor:pointer">Загрузить фото
            <input type="file" accept="image/*" class="file-input" @change="uploadBackground"
                   aria-label="Загрузить фотографию как фон чата" />
          </label>
        </div>
        <div v-if="chatImages.length" class="bg-row">
          <span class="muted" style="align-self:center">Из чата:</span>
          <img v-for="(u,i) in chatImages" :key="i" :src="u" class="bg-thumb" @click="setBackground(u)" :alt="'Кадр из чата ' + (i + 1)" />
        </div>
      </div>

      <!-- Вежливый регион: скринридер узнаёт, что ход начался, закончился или упал.
           Раньше незрячий пользователь отправлял сообщение и не получал НИКАКОГО
           сигнала о том, что вообще происходит. -->
      <div class="sr-only" role="status" aria-live="polite">{{ liveStatus }}</div>

      <div class="messages" ref="messages" :style="chatBgStyle" @scroll="onMessagesScroll"
           role="log" aria-label="Переписка">
        <!-- Первый экран. Раньше здесь была одна бледная строка «выберите слева»,
             которая на телефоне указывала туда, где ничего нет: сайдбар за ☰. -->
        <div v-if="!sessionId" class="start">
          <h2 class="start-title">С чего начнём?</h2>
          <p class="start-lead">Диалог с персонажем, разговор нескольких персонажей сразу
            или помощник без отыгрыша — всё это один и тот же чат.</p>
          <div class="start-actions">
            <button class="btn-primary" @click="startNewChat">Новый диалог</button>
            <button @click="createCharacter">Создать персонажа</button>
            <button v-if="characters.length > 1" @click="openGroupModal">Собрать группу</button>
          </div>
          <div class="start-recent" v-if="recentChats.length">
            <span class="start-recent-head">Недавние диалоги</span>
            <!-- Теперь это голова единого списка: здесь бывают и группы, и общие
                 чаты. Ключ тот же, что у строки сайдбара (вид + id), а открываем
                 через openChatRow — общий чат открывается иначе, чем свой. -->
            <button v-for="s in recentChats" :key="'rc' + s.kind + s.id" class="start-chat"
                    @click="openChatRow(s)" :aria-label="'Открыть чат ' + s.title">
              <span class="grow">{{ s.title }}</span>
              <span class="when" v-if="s.last_at">{{ shortWhen(s.last_at) }}</span>
            </button>
          </div>
          <p class="start-hint only-mobile">Персонажи и все чаты — в меню ☰ вверху.</p>
        </div>
        <!-- Индикатор подгрузки истории при скролле вверх -->
        <div v-if="sessionId && loadingOlder" class="load-older">⏳ Загружаю ранние сообщения…</div>
        <div v-else-if="sessionId && messages.length >= msgPageSize && noMoreMessages" class="load-older muted">— начало чата —</div>

        <div v-for="m in messages" :key="m.id" :class="['msg', m.role === 'file' ? 'assistant msg-file' : m.role, { other: isOtherHuman(m) }]" :data-mid="m.id">
          <!-- Аватарка: персонаж/участник группы у ответа, персона/профиль у пользователя -->
          <div v-if="m.role === 'user' || m.role === 'assistant'" class="msg-ava"
               :title="m.role === 'assistant' ? (m.speaker_name || (selectedCharacter && selectedCharacter.name) || '') : ''">
            <img v-if="msgAvatar(m)" :src="msgAvatar(m)" loading="lazy" alt="" />
            <span v-else>{{ msgAvatarLetter(m) }}</span>
          </div>
          <div class="msg-body">
          <div v-if="m.speaker_name" class="speaker">{{ m.speaker_name }}</div>
          <!-- Общий чат: реплику другого человека подписывает его имя (2.27.0). -->
          <div v-else-if="isOtherHuman(m)" class="speaker human">{{ m.author.name }}</div>
          <!-- В режиме сцены реплику подписывает КАЖДЫЙ говорящий, а не только
               участник группы: это театральная ремарка, по которой читают, кто
               сейчас на сцене. В обычном режиме подпись осталась как была. -->
          <div v-else-if="viewMode === 'scene' && (m.role === 'user' || m.role === 'assistant')"
               class="speaker">{{ m.role === 'user' ? 'Вы' : (selectedCharacter ? selectedCharacter.name : 'Персонаж') }}</div>
          <div v-if="m.reply_to_id" class="reply-quote">↪ {{ quoteOf(m.reply_to_id) }}</div>
          <div class="bubble">
            <!-- режим редактирования: авто-фокус, авто-высота, Ctrl+Enter / Esc -->
            <div v-if="editingId === m.id" class="edit-box">
              <!-- Поле правки не имело имени вообще: ни label, ни placeholder,
                   ни aria-label — вслух это был просто «редактируемый текст», и
                   в ленте на сорок сообщений было не понять, какое правишь. -->
              <textarea ref="editArea" v-model="editingText" class="edit-area"
                        aria-label="Правка сообщения"
                        @input="autoGrowEdit" @keydown="onEditKeydown" @paste="onEditPaste"></textarea>
              <!-- Вложения сообщения в правке: ✕ — убрать (↺ — вернуть), 📎 — докинуть файл. -->
              <div v-if="(m.attachments && m.attachments.length) || editAdd.length" class="chips edit-atts"
                   role="list" aria-label="Вложения сообщения">
                <span v-for="(a, ai) in (m.attachments || [])" :key="'old' + ai" role="listitem"
                      class="chip att-chip" :class="{ 'att-removed': editRemove.includes(ai) }">
                  <span class="att-state">{{ attIcon(a) }}</span>
                  <span class="att-name" :title="a.name || ''">{{ a.name || 'файл' }}<i v-if="a.size"> · {{ fmtSize(a.size) }}</i></span>
                  <a href="#" class="att-x" @click.prevent="toggleEditRemove(ai)"
                     :title="editRemove.includes(ai) ? 'Вернуть' : 'Убрать из сообщения'"
                     :aria-label="(editRemove.includes(ai) ? 'Вернуть вложение ' : 'Убрать вложение ') + (a.name || '')">{{ editRemove.includes(ai) ? '↺' : '✕' }}</a>
                </span>
                <span v-for="(f, fi) in editAdd" :key="'new' + f.id" role="listitem" class="chip att-chip att-new">
                  <span class="att-state" title="Новый файл">{{ attIcon(f) }}</span>
                  <span class="att-name" :title="f.name">{{ f.name }}<i v-if="f.size"> · {{ fmtSize(f.size) }}</i></span>
                  <a href="#" class="att-x" @click.prevent="editAdd.splice(fi, 1)" title="Не добавлять"
                     :aria-label="'Не добавлять ' + f.name">✕</a>
                </span>
              </div>
              <div class="row edit-actions">
                <label class="btn edit-attach" tabindex="0" role="button"
                       @keydown.enter.prevent="$event.currentTarget.querySelector('input').click()"
                       @keydown.space.prevent="$event.currentTarget.querySelector('input').click()"
                       title="Добавить файл в сообщение (фото, аудио, видео, документ)">
                  📎 Файл<input type="file" multiple hidden @change="onEditAttach" />
                </label>
                <span class="muted edit-hint">Ctrl+Enter — сохранить · Esc — отмена</span>
                <div style="flex:1"></div>
                <button @click="editingId = null">Отмена</button>
                <button class="btn-primary" @click="saveEdit" :disabled="!!busyMsg[m.id]"
                        :aria-busy="busyMsg[m.id] === 'edit' ? 'true' : null">{{ busyMsg[m.id] === 'edit' ? 'Сохраняю…' : 'Сохранить' }}</button>
              </div>
            </div>
            <!-- ответ ИИ + плашка документа (ответ-Канвас) -->
            <div v-else-if="m.canvas_id">
              <div v-if="m.content" v-html="renderMd(horaeStrip(m.content))" style="margin-bottom:8px"></div>
              <!-- Карточка документа была обычным div с @click: с клавиатуры на
                   неё нельзя ни встать, ни нажать — ответ-Канвас открывался
                   только мышью. Настоящей кнопкой её не делаем: пришлось бы
                   гасить кнопочный скин и просадку scale(0.94) на всю карточку,
                   поэтому роль и клавиши добавлены атрибутами. -->
              <div class="doc-card" role="button" tabindex="0"
                   @click="openCanvas(m.canvas_id)"
                   @keydown.enter="openCanvas(m.canvas_id)"
                   @keydown.space.prevent="openCanvas(m.canvas_id)"
                   title="Открыть в Canvas">
                <span class="doc-card-icon">{{ m.canvas_kind === 'code' ? '💻' : '📄' }}</span>
                <span class="doc-card-body">
                  <span class="doc-card-title">{{ m.canvas_title || 'Документ' }}</span>
                  <span class="doc-card-hint">Открыть в Canvas →</span>
                </span>
              </div>
            </div>
            <!-- обычный режим: markdown; двойной клик — быстрое редактирование -->
            <div v-else v-html="renderMd(horaeStrip(m.content))" @dblclick="startEdit(m)"></div>
            <!-- Озвучка реплики (2.39.0): пока генерируется — «волна», потом плеер. -->
            <div v-if="ttsBusy[m.id] && !ttsOf(m)" class="tts-loading" role="status" aria-live="polite">
              <span class="tts-wave" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></span> Озвучиваю голосом персонажа…
            </div>
            <tts-player v-if="ttsOf(m)" :tts="ttsOf(m)" :src="vaultMediaUrl(ttsOf(m).media_id)" :busy="!!ttsBusy[m.id]"
                        :play="ttsPlay[m.id] || 0" :file-name="ttsFileName(m)"
                        @regenerate="speakMessage(m, { force: true })" @speak-text="(t) => speakMessage(m, { text: t })"></tts-player>
            <!-- предпросмотр вложений сообщения -->
            <div v-if="m.attachments && m.attachments.length" class="attachments">
              <template v-for="(a, ai) in m.attachments" :key="ai">
                <!-- a.data есть только у своего свежеотправленного (оптимистичного) сообщения;
                     у загруженных из БД — тянем лениво по attUrl (кэшируется браузером). -->
                <div class="att-item">
                  <!-- У вложения alt содержательный, а не пустой: картинка в
                       переписке — это содержимое реплики, и с пустым alt она
                       пропала бы из ответа целиком. -->
                  <img v-if="a.type==='image'" :src="a.data || a.preview || attUrl(m, ai)" loading="lazy" class="att-img" @click="lightbox = a.data || a.preview || attUrl(m, ai)" :alt="a.name ? 'Изображение ' + a.name : 'Изображение в сообщении'" title="Открыть" />
                  <audio v-else-if="a.type==='audio'" :src="a.data || a.preview || attUrl(m, ai)" controls preload="none" class="att-audio"
                         :data-mid="m.id" :data-ai="ai"></audio>
                  <video v-else-if="a.type==='video' || ((a.mime || '').startsWith('video'))" :src="a.data || a.preview || attUrl(m, ai)" controls preload="metadata" class="att-video"
                         :data-mid="m.id" :data-ai="ai"></video>
                  <a v-else class="att-doc" :href="a.data || a.preview || attUrl(m, ai)" :download="a.name || 'файл'" title="Скачать">{{ attIcon(a) }} {{ a.name || 'документ' }}</a>
                  <!-- Подпись с ОРИГИНАЛЬНЫМ именем файла + размер + скачать (для всех типов) -->
                  <div v-if="a.type!=='document'" class="att-caption">
                    <span class="att-fname" :title="a.name || ''">{{ attIcon(a) }} {{ a.name || 'файл' }}</span>
                    <i v-if="a.size"> · {{ fmtSize(a.size) }}</i>
                    <span v-if="inDock(m, ai)" class="att-indock">🎧 {{ dockPlaying ? 'играет' : 'в плеере' }}</span>
                    <button v-else-if="hasDock && isMediaAtt(a)" class="att-pop" @click="popOutFromButton($event, m, ai)"
                            :aria-label="'Открыть «' + (a.name || 'файл') + '» в плавающем плеере'"
                            title="Слушать и смотреть поверх страницы, листая чат">⧉ поверх</button>
                    <a class="att-dl" :href="a.data || a.preview || attUrl(m, ai)" :download="a.name || 'файл'" :title="'Скачать «' + (a.name || 'файл') + '»'">⬇ скачать</a>
                  </div>
                </div>
              </template>
            </div>
          </div>

          <!-- Строка Horae: сводка данных ответа, по нажатию — редактор меты.
               Только у настоящих ответов ИИ: у оптимистичной «tmp» и плашки
               Канваса данных нет и быть не может. -->
          <horae-msg v-if="m.role === 'assistant' && !isCardMsg(m) && typeof m.id === 'number'"
                     :message="m" :session-id="sessionId" @changed="onHoraeMsgChanged"></horae-msg>

          <div class="msg-meta">
            <!-- Две группы: сведения (варианты, время, модель) и действия. На
                 узком экране они встают в две строки: сведения сверху, действия
                 ниже одной лентой с горизонтальной прокруткой. Раньше всё жило в
                 одном flex с переносом и на телефоне рассыпалось в 3-4 неровные
                 строки, где кнопки переезжали между рядами от длины имени модели. -->
            <span class="msg-info">
              <!-- свайпы только у ассистента и если их больше одного / это последний ответ -->
              <span v-if="m.role === 'assistant' && !isCardMsg(m)" class="swipes">
                <button class="btn-icon" @click="swipe(m, -1)" :disabled="m.active_swipe === 0"
                        aria-label="Предыдущий вариант ответа">◀</button>
                {{ m.active_swipe + 1 }}/{{ (m.swipes || [m.content]).length }}
                <button class="btn-icon" @click="swipe(m, 1)" :title="m.id === lastAssistantId ? 'Ещё вариант' : ''"
                        :aria-label="m.id === lastAssistantId ? 'Сгенерировать ещё вариант ответа' : 'Следующий вариант ответа'">▶</button>
              </span>
              <!-- Время: у user — когда отправил, у assistant — когда пришёл ответ (в поясе чата) -->
              <span v-if="m.created_at" class="tag msg-time" :title="fmtWhenFull(m.created_at)">🕒 {{ fmtWhen(m.created_at) }}</span>
              <span v-if="m.model_used" class="tag msg-model" :title="m.model_used">{{ m.model_used }}</span>
              <!-- Общий чат: кому реплика (решил сервер или выбрал автор). -->
              <span v-if="m.role === 'user' && m.address" :class="['tag', 'msg-addr', 'addr-' + m.address]"
                    :title="m.address === 'ai' ? 'Реплика персонажу — он отвечает' : 'Реплика людям — персонаж промолчал'">
                {{ m.address === 'ai' ? '→ ' + chatCharName : '→ участникам' }}<template v-if="m.address === 'ai' && m.address_queued"> · в очереди</template>
              </span>
              <button v-if="m.role === 'user' && m.address === 'people' && !streaming && typeof m.id === 'number'"
                      class="tag msg-call" @click="callCharacter(m)"
                      :title="'Пусть ответит на эту реплику'">🙋 Позвать</button>
            </span>
            <span class="msg-actions" role="group" aria-label="Действия с сообщением"
                  @scroll.passive="msgStripEdge($event.currentTarget)">
              <!-- Четыре главных действия стоят всегда и всегда в одном порядке:
                   копировать, править, перегенерировать, удалить. Вторичные
                   (ответить, к началу, продолжить, арт, ветка) на пальце и в узком
                   окне уходят за «⋯» — одиннадцать кнопок по 44px занимали под
                   КАЖДОЙ репликой больше места, чем короткий ответ, и на телефоне
                   рассыпались в 3-4 неровных ряда. На широком экране с мышью
                   видно всё сразу: там строку и так проявляет наведение.
                   Порядок в обоих режимах общий, меняется только видимость:
                   иначе привычная кнопка переезжала бы при сужении окна.

                   Удалить и «⋯» стоят ПЕРЕД вторичными, а не после них. Раньше
                   раскрытые вторичные вставали перед ними, и на телефоне (лента
                   ~300px) раскрытие выталкивало за край и «Удалить», и сам «✕»,
                   по которому только что нажали. Теперь главные и переключатель
                   не двигаются никогда, а за край уходят только вторичные. -->
              <button v-if="!isCardMsg(m)" class="btn-icon" @click="copyMessage(m)" title="Скопировать текст" aria-label="Скопировать текст">📋</button>
              <button v-if="!isCardMsg(m)" class="btn-icon" @click="startEdit(m)" title="Редактировать" aria-label="Редактировать">✎</button>
              <button v-if="!isCardMsg(m) && m.role === 'assistant' && m.id === lastAssistantId" class="btn-icon"
                      @click="regenerate" title="Перегенерировать" aria-label="Перегенерировать">↻</button>
              <!-- 2.39.0: озвучить реплику голосом персонажа (ElevenLabs). Уже
                   озвученная играет сразу — повторно в ElevenLabs не уходит. -->
              <button v-if="!isCardMsg(m) && m.role === 'assistant' && typeof m.id === 'number'"
                      :class="['btn-icon', 'msg-speak', ttsBusy[m.id] ? 'is-busy' : '']" @click="speakMessage(m)"
                      :aria-busy="ttsBusy[m.id] ? 'true' : null"
                      :title="ttsBusy[m.id] ? 'Озвучиваю…' : (ttsOf(m) ? 'Слушать озвучку' : 'Озвучить голосом персонажа')"
                      :aria-label="ttsBusy[m.id] ? 'Озвучиваю' : (ttsOf(m) ? 'Слушать озвучку' : 'Озвучить голосом персонажа')">🔊</button>
              <button class="btn-icon" @click="deleteMessage(m)" :disabled="!!busyMsg[m.id]"
                      :aria-busy="busyMsg[m.id] === 'del' ? 'true' : null"
                      :title="busyMsg[m.id] === 'del' ? 'Удаляю…' : 'Удалить'" aria-label="Удалить">{{ busyMsg[m.id] === 'del' ? '…' : '🗑' }}</button>
              <!-- Одна кнопка-переключатель, а не пара «⋯»/«✕» с разными
                   элементами: у пары aria-expanded навсегда застывал в «false», и
                   о раскрытом состоянии скринридер не узнавал ничем. Кнопки нет,
                   когда прятать нечего (плашка документа без длинного текста). -->
              <button v-if="compactActions && (!isCardMsg(m) || (m.content || '').length > 800)"
                      class="btn-icon msg-more" :class="msgMenu === m.id ? 'on' : ''"
                      @click="toggleMsgMenu(m, $event)"
                      :aria-expanded="msgMenu === m.id ? 'true' : 'false'"
                      :title="msgMenu === m.id ? 'Свернуть действия' : 'Ещё действия'"
                      :aria-label="msgMenu === m.id ? 'Свернуть действия' : 'Ещё действия с сообщением'">{{ msgMenu === m.id ? '✕' : '⋯' }}</button>
              <!-- Вторичные действия. Раскрытое меню закрывается тем же нажатием,
                   что выполняет действие: открытым оно оставалось бы висеть под
                   репликой, к которой человек уже не вернётся. -->
              <template v-if="!compactActions || msgMenu === m.id">
                <!-- Тонкий разделитель: главные действия | остальные (2.30.8). -->
                <span v-if="!compactActions" class="msg-sep" aria-hidden="true"></span>
                <button v-if="!isCardMsg(m)" class="btn-icon" @click="msgMenu = null; replyTo(m)" title="Ответить на это сообщение" aria-label="Ответить на это сообщение">↩</button>
                <!-- У длинного ответа верх уезжает за экран, и вернуться к нему
                     прокруткой на глаз неудобно — даём точный прыжок. -->
                <button v-if="(m.content || '').length > 800" class="btn-icon"
                        @click="msgMenu = null; scrollMessageStart(m.id)" title="К началу этого сообщения"
                        aria-label="К началу этого сообщения">⇞</button>
                <template v-if="!isCardMsg(m)">
                  <button v-if="m.role === 'assistant' && m.id === lastAssistantId" class="btn-icon" @click="msgMenu = null; continueReply()" title="Продолжить" aria-label="Продолжить">⏩</button>
                  <button class="btn-icon" @click="msgMenu = null; artFromMessage(m)" title="Нарисовать по этому сообщению" aria-label="Нарисовать по этому сообщению">🎨</button>
                  <!-- Ветка от реплики: развилка сюжета перестаёт эмулироваться
                       откруткой свайпа в середине чата, после которой вся дальнейшая
                       переписка отвечала на вариант, которого уже не видно. -->
                  <button class="btn-icon" @click="msgMenu = null; forkFrom(m)"
                          title="Форкнуть отсюда: новый чат с историей до этой реплики"
                          aria-label="Форкнуть отсюда: новый чат с историей до этой реплики">⑂</button>
                  <!-- 2.29.0: ссылка на сообщение и пересылка другу в «Люди». -->
                  <button v-if="typeof m.id === 'number'" class="btn-icon" @click="msgMenu = null; copyMessageLink(m)"
                          title="Скопировать ссылку на это сообщение" aria-label="Скопировать ссылку на это сообщение">🔗</button>
                  <button v-if="typeof m.id === 'number' && currentUserObj && friends.length" class="btn-icon"
                          @click="msgMenu = null; startForward(m)"
                          title="Переслать другу" aria-label="Переслать сообщение другу">↪</button>
                </template>
              </template>
            </span>
          </div>
          </div><!-- /.msg-body -->
        </div>

        <!-- live-размышления модели (thinking): свёрнуты, в ответ не входят -->
        <div v-if="streaming && currentThought" class="msg assistant thought-msg">
          <details class="thought-box">
            <summary>💭 Модель размышляет… <i>{{ (currentThought.length / 1000).toFixed(1) }}к симв.</i></summary>
            <div class="thought-text">{{ currentThought }}</div>
          </details>
        </div>
        <!-- стриминг: группа (несколько персонажей по очереди) -->
        <div v-for="(b, i) in liveBubbles" :key="'live'+i" class="msg assistant">
          <div class="msg-ava">
            <img v-if="memberAvatar(b.name)" :src="memberAvatar(b.name)" alt="" />
            <span v-else>{{ (b.name || '?').charAt(0).toUpperCase() }}</span>
          </div>
          <div class="msg-body">
            <div class="speaker">{{ b.name }}</div>
            <div class="bubble"><div v-html="renderMd(horaeStrip(b.content, true))"></div><span class="typing">▌</span>
              <div v-if="horaeWriting(b.content)" class="horae-writing">🕰 Horae записывает…</div></div>
          </div>
        </div>
        <!-- пауза перед ответом следующего персонажа (защита от лимита провайдера) -->
        <div v-if="streaming && groupWaiting > 0" class="msg assistant">
          <div class="bubble muted">⏳ Пауза {{ groupWaiting }} с перед следующим персонажем (бережём лимит запросов)…</div>
        </div>
        <!-- стриминг: одиночный ответ -->
        <div v-if="streaming && !liveBubbles.length" class="msg assistant">
          <div class="msg-ava">
            <img v-if="msgAvatar({ role: 'assistant' })" :src="msgAvatar({ role: 'assistant' })" alt="" />
            <span v-else>{{ msgAvatarLetter({ role: 'assistant' }) }}</span>
          </div>
          <div class="msg-body">
            <!-- Служебные теги Horae сервер вырезает при сохранении ответа, а
                 в стриме они идут сырыми: их прячем здесь, незакрытый хвост
                 тоже, и вместо «<horae>time:…» показываем тихую пометку. -->
            <div class="bubble">
              <div v-html="renderMd(horaeStrip(currentReply, true))"></div>
              <span class="typing">▌</span>
              <div v-if="horaeWriting(currentReply)" class="horae-writing">🕰 Horae записывает…</div>
            </div>
          </div>
        </div>
        <!-- генерация документа в Canvas (нестриминговая) -->
        <div v-if="canvasGenerating" class="msg assistant">
          <div class="bubble">📄 Генерирую документ для Canvas… <span class="typing">▌</span></div>
        </div>
      </div>

      <!-- Навигация по чату: появляется, когда отъехали от низа. У самого низа
           (обычное чтение свежих реплик) она была бы лишним элементом. -->
      <div class="chat-nav" v-if="sessionId && messages.length > 3 && awayFromBottom"
           :style="{ bottom: (composerH + 12) + 'px' }">
        <button class="btn-icon" @click="scrollToChatStart" :disabled="jumpBusy"
                title="К началу чата (Home). Догрузит раннюю историю, если её ещё нет" aria-label="К началу чата (Home). Догрузит раннюю историю, если её ещё нет">
          {{ jumpBusy ? '⏳' : '⤒' }}</button>
        <button class="btn-icon" @click="jumpMessage(-1)" title="Предыдущее сообщение (Alt+↑)" aria-label="Предыдущее сообщение (Alt+↑)">⌃</button>
        <button class="btn-icon" @click="jumpMessage(1)" title="Следующее сообщение (Alt+↓)" aria-label="Следующее сообщение (Alt+↓)">⌄</button>
        <button class="btn-icon accent" @click="scrollToBottom()" title="К последнему сообщению (End)" aria-label="К последнему сообщению (End)">⤓</button>
      </div>

      <!-- Композер — отдельный ориентир: это единственное место, куда пишут, и
           возвращаться в него из ленты на сорок сообщений надо одним движением,
           а не полусотней нажатий Tab. -->
      <div class="composer" v-if="sessionId" role="region" aria-label="Написать сообщение">
        <!-- Все полосы над полем ввода — в одной прокручиваемой обёртке с потолком
             по высоте экрана. Каждая полоса по отдельности невелика, но в худшем
             случае они встают разом: режим ассистента, режиссёр, ошибка, ответ на
             реплику, десяток вложений, загрузка файлов — и вместе выталкивали
             поле ввода с «Отправить» за нижний край телефона. Теперь сжимается
             и прокручивается только эта стопка, а строка ввода всегда на виду. -->
        <div class="composer-bars">
        <!-- Режим ассистента включён — показываем явно: иначе легко забыть, что
             персонаж сейчас не отыгрывает, и удивиться «сухому» ответу. -->
        <div v-if="params.assistant_mode" class="director-bar">
          <span class="dir-hint">🎓 <b>Режим ассистента</b> — персонаж не отыгрывает, а выполняет задачу.
            <a href="#" @click.prevent="toggleAssistantMode">вернуть отыгрыш</a></span>
        </div>
        <!-- Режиссёрская панель (группа): кнопки вызвать/исключить персонажей -->
        <div v-if="currentIsGroup && directorBar" class="director-bar">
          <span class="dir-hint">🎬 Режиссёр: клик по имени — вызвать (порядок кликов = порядок ответов), «−» — исключить. Можно писать вручную: <code>+Хорхе −Джеми</code></span>
          <div class="dir-chips">
            <span v-for="m in currentGroup.members" :key="'d'+m.id" class="dir-chip">
              <button class="dir-add" @click="dirInsert('+', m.name)" :title="'Вызвать ' + m.name" :aria-label="'Вызвать ' + m.name">+ {{ m.name }}</button>
              <button class="dir-ex" @click="dirInsert('-', m.name)" :title="'Исключить ' + m.name" :aria-label="'Исключить ' + m.name">−</button>
            </span>
          </div>
        </div>
        <!-- Баннер ошибки генерации: НЕ прячем, чтобы было видно причину -->
        <div v-if="chatError" class="error-banner">
          Ошибка генерации: {{ chatError }}
          <a v-if="!streaming" href="#" @click.prevent="retryGeneration">↻ повторить</a>
          <a v-if="!streaming && fallbackModel" href="#" @click.prevent="retryGeneration(true)"
             :title="'Повторить ход запасной моделью ' + fallbackModel">⚡ запасной моделью</a>
          <a href="#" @click.prevent="chatError=''">скрыть</a>
        </div>
        <!-- Ответ не пришёл (ошибка/обрыв/остановка) — предлагаем повторить ход -->
        <div v-else-if="canRetry" class="art-indicator retry-bar">
          ⚠ Ответ на последнее сообщение не получен.
          <a href="#" @click.prevent="retryGeneration">↻ Повторить генерацию</a>
          <a v-if="fallbackModel" href="#" @click.prevent="retryGeneration(true)"
             :title="'Повторить ход запасной моделью ' + fallbackModel">⚡ Запасной моделью</a>
        </div>
        <!-- Индикатор «отвечаю на сообщение» -->
        <div v-if="replyToMsg" class="reply-bar">
          ↪ Ответ на: {{ (replyToMsg.content || '').slice(0, 90) }}
          <a href="#" @click.prevent="cancelReply">✕</a>
        </div>
        <!-- Плашек режима здесь больше нет: режим виден на кнопке отправки и в
             плейсхолдере, а Esc возвращает обычное сообщение. Раньше три режима
             давали три одинаковые синие полосы над полем ввода, и на телефоне
             при нескольких полосах на саму переписку оставалось полторы строки. -->
        <!-- Лента вложений ограничена по высоте и прокручивается сама. Раньше
             десять картинок растягивали её на весь экран: переписку не было
             видно, а поле ввода и «Отправить» уезжали под навигацию телефона. -->
        <div class="chips att-strip" v-if="pendingAttachments.length"
             role="list" :aria-label="'Вложения: ' + pendingAttachments.length">
          <span class="chip att-chip" :class="{ 'att-loading': a.loading, 'att-error': a.error }"
                v-for="(a, i) in pendingAttachments" :key="a.id" role="listitem">
            <span v-if="a.loading" class="att-state">⏳</span>
            <span v-else-if="a.error" class="att-state">⚠</span>
            <template v-else>
              <img v-if="a.type==='image'" :src="a.data || a.preview" class="att-thumb" @click="lightbox=a.data || a.preview" :alt="a.name ? 'Вложение ' + a.name : 'Прикреплённое изображение'" title="Открыть" />
              <audio v-else-if="a.type==='audio'" :src="a.data || a.preview" controls class="att-audio-sm"></audio>
              <span v-else-if="a.type==='video'" class="att-state">🎬</span>
              <span v-else class="att-state">📄</span>
            </template>
            <!-- Загрузка в черновик (2.20.0): кольцо и «3,2 / 12,5 МБ». Догрузился —
                 «Отправить» уйдёт мгновенно, файл уже на сервере. -->
            <span v-if="a.uploading" class="att-ring" role="progressbar" aria-valuemin="0" aria-valuemax="100"
                  :aria-valuenow="Math.round(upFrac(a) * 100)" :aria-label="'Загрузка ' + (a.name || 'файла') + ': ' + upLabel(a)">
              <svg viewBox="0 0 36 36" aria-hidden="true">
                <circle class="att-ring-bg" cx="18" cy="18" r="15.915" />
                <circle class="att-ring-fg" cx="18" cy="18" r="15.915"
                        :stroke-dasharray="(upFrac(a) * 100).toFixed(1) + ' 100'" />
              </svg>
            </span>
            <span class="att-name" :title="a.name || ''">
              {{ a.error ? 'ошибка' : (a.name || (a.type==='audio' ? 'аудио' : 'файл')) }}<i v-if="a.uploading"> · {{ upLabel(a) }}</i><i v-else-if="a.vaultStage==='gcs'"> · в хранилище Google {{ a.gcsPct || 0 }}%</i><i v-else-if="a.size"> · {{ fmtSize(a.size) }}<template v-if="a.duration_ms"> · {{ fmtDur(a.duration_ms) }}</template><template v-if="a.vaultTokens"> · ≈{{ fmtTokens(a.vaultTokens) }} ток.</template></i><i v-if="a.vaultStage==='ready'" title="Модель получит файл ссылкой из хранилища Google"> · ☁</i><i v-if="a.vaultStage==='failed'" title="Копия в хранилище Google не удалась"> · ⚠ без копии</i><i v-if="a.localOnly" title="Только на этом устройстве — в черновик чата не попал"> · 📱</i>
            </span>
            <a href="#" class="att-x" @click.prevent="removeAttachment(i)" title="Убрать" :aria-label="'Убрать вложение ' + (a.name || '')">✕</a>
          </span>
        </div>
        <!-- Пока файлы читаются — предупреждаем, что отправка подождёт их -->
        <div v-if="attachmentsLoading || waitingFiles" class="art-indicator files-bar">
          ⏳ Загрузка вложений… {{ waitingFiles ? 'отправлю, как только дочитаются.' : 'дождитесь готовности перед отправкой.' }}
        </div>
        <!-- Прогресс отправки файлов на сервер (XHR upload.onprogress) -->
        <div v-if="uploadProgress" class="art-indicator files-bar upload-bar">
          ⬆ Отправка на сервер…
          {{ uploadProgress.percent != null ? uploadProgress.percent + '%' : '…' }}
          <i v-if="uploadProgress.total"> ({{ fmtSize(uploadProgress.loaded) }} из {{ fmtSize(uploadProgress.total) }})</i>
          <span class="upload-track"><span class="upload-fill" :style="{ width: (uploadProgress.percent || 0) + '%' }"></span></span>
        </div>
        <!-- Индикатор хода: виден на всех стадиях, кроме самой печати ответа
             (там индикатор — курсор в пузыре). Раньше до первого токена был
             только пустой пузырь, и минута ожидания модели выглядела как
             зависание. Время тикает от начала хода, «Стоп» доступен всегда. -->
        <div v-else-if="turnStageLabel" class="art-indicator turn-stage" :class="'stage-' + turnStage">
          <span class="stage-dot" aria-hidden="true"></span>
          <span class="stage-text">{{ turnStageLabel }}</span>
          <span v-if="processingNote && turnStage !== 'saving'" class="stage-note">Файл на сервере — большие файлы модель обрабатывает до нескольких минут.</span>
        </div>
        </div><!-- /.composer-bars -->
        <div class="row">
          <!-- [+] второстепенные действия: документ, арт -->
          <div class="plus-wrap">
            <!-- Выбранный режим составителя — обычное «включено», а не тревога:
                 красным здесь помечалось нормальное состояние, и цвет аварии
                 обесценивался. aria-pressed сюда не годится: нажатие открывает
                 меню, а не включает режим, — состояние меню несёт aria-expanded,
                 сам режим виден на кнопке отправки и в плейсхолдере. -->
            <button class="btn-icon" :class="composerMode !== 'text' ? 'on' : ''"
                    :aria-expanded="plusMenu ? 'true' : 'false'"
                    @click="plusMenu=!plusMenu" title="Ещё: документ, арт" aria-label="Ещё: документ, арт">➕</button>
            <div v-if="plusMenu" class="plus-backdrop" @click="plusMenu=false"></div>
            <div v-if="plusMenu" class="plus-menu">
              <button @click="composerMode='canvasGen'; plusMenu=false">📄 Создать документ/код (Canvas)</button>
              <button @click="generateArt('prompt'); plusMenu=false">🖼 Сгенерировать фото (арт)</button>
              <button @click="generateArt('scene'); plusMenu=false">🎬 Арт по последней сцене</button>
              <button @click="generateArt('overview'); plusMenu=false">🌅 Арт по общей картине</button>
            </div>
          </div>
          <label class="btn-icon" style="margin:0; cursor:pointer" title="Прикрепить файл: фото, аудио, видео или документ (Word/PDF/текст)">
            📎<input type="file" multiple accept="image/*,audio/*,video/*,.pdf,.doc,.docx,.odt,.rtf,.txt,.md,.csv"
                   class="file-input" @change="onAttach"
                   aria-label="Прикрепить файл к сообщению: фото, аудио, видео или документ" />
          </label>
          <!-- Голос — отдельной кнопкой: запись/стоп в один клик -->
          <button class="btn-icon" :class="recording ? 'rec-active' : ''" @click="toggleRecord"
                  :title="recording ? 'Остановить запись' : (recSystem && canRecSystem() ? 'Записать голос и звук компьютера' : 'Записать голос')"
                  :aria-label="recording ? 'Остановить запись' : (recSystem && canRecSystem() ? 'Записать голос и звук компьютера' : 'Записать голос')">{{ recording ? (recWithSystem ? '⏺ стоп · 🔊' : '⏺ стоп') : '🎤' }}</button>
          <!-- 2.31.0: писать вместе с микрофоном звук компьютера (собеседник в
               Discord, видео). Переключатель запоминается в этом браузере. -->
          <!-- Veo Studio (2.36.0): модель-режиссёр — снимает Veo, пишет музыку, монтирует. -->
          <button class="btn-icon studio-btn" :class="params.studio ? 'on' : ''" @click="params.studio = !params.studio"
                  :aria-pressed="params.studio ? 'true' : 'false'"
                  :title="params.studio ? 'Veo Studio включён: модель снимает ролики Veo (до ' + (params.studio_veo_seconds || 0) + ' с за ответ), пишет музыку Lyria и монтирует. Нажмите, чтобы выключить' : 'Veo Studio: ролики Veo, музыка, разметка речи и монтаж ffmpeg прямо в чате'"
                  aria-label="Veo Studio: ролики, музыка и монтаж">🎬<span v-if="params.studio" class="studio-on">Studio</span></button>
          <button v-if="canRecSystem() && !recording" class="btn-icon rec-sys" :class="recSystem ? 'on' : ''"
                  @click="toggleRecSystem" :aria-pressed="recSystem ? 'true' : 'false'"
                  :title="recSystem ? 'Звук компьютера в записи: включён (нажмите, чтобы выключить)' : 'Добавлять в запись звук компьютера (Discord, видео) — выключено'"
                  aria-label="Добавлять в запись голоса звук компьютера">{{ recSystem ? '🔊' : '🔈' }}</button>
          <!-- Режиссёр (только в группе): панель кнопок «вызвать/исключить».
               Открытая панель — включённый тумблер, а не авария: красная заливка
               уравнивала её с идущей записью голоса. Кнопка раскрывает панель,
               поэтому состояние несёт aria-expanded: подпись у открытого и
               закрытого состояний одна и та же, и раньше о нём говорил только цвет. -->
          <button v-if="currentIsGroup" class="btn-icon" :class="directorBar ? 'on' : ''"
                  :aria-expanded="directorBar ? 'true' : 'false'"
                  @click="directorBar = !directorBar" title="Режиссёр: кто отвечает и в каком порядке" aria-label="Режиссёр: кто отвечает и в каком порядке">🎬</button>
          <!-- Общий чат (2.27.0): кому следующая реплика. Авто — решает сервер
               (имя в тексте или быстрая модель), остальное — явный выбор. -->
          <button v-if="isMessengerChat" class="btn-chip addr-pick" :class="sendAddress !== 'auto' ? 'on' : ''"
                  @click="cycleSendAddress()"
                  :title="'Кому реплика: авто — решит ИИ по смыслу; ' + chatCharName + ' — ответит; людям — промолчит. Клик — сменить'"
                  :aria-label="'Кому реплика: ' + sendAddressLabel">{{ sendAddressLabel }}</button>
          <!-- Режим ассистента: держим у поля ввода, а не только в настройках —
               переключать его нужно ровно тогда, когда пишешь прикладную просьбу.
               Состояние — заливкой выбора: красный обещал сбой, которого нет.
               aria-pressed нужен ради ВЫКЛЮЧЕННОГО состояния: там подпись
               описывает, что кнопка сделает, а не то, что режим снят. -->
          <button class="btn-icon" :class="params.assistant_mode ? 'on' : ''"
                  :aria-pressed="params.assistant_mode ? 'true' : 'false'"
                  @click="toggleAssistantMode"
                  :title="params.assistant_mode
                    ? 'Режим ассистента ВКЛЮЧЁН: персонаж не отыгрывает, а выполняет задачу. Нажмите, чтобы вернуть отыгрыш'
                    : 'Режим ассистента: выполнять задачи без отыгрыша. Для одного сообщения можно просто написать ((текст))'" :aria-label="params.assistant_mode
                    ? 'Режим ассистента ВКЛЮЧЁН: персонаж не отыгрывает, а выполняет задачу. Нажмите, чтобы вернуть отыгрыш'
                    : 'Режим ассистента: выполнять задачи без отыгрыша. Для одного сообщения можно просто написать ((текст))'">🎓</button>
          <!-- Имя главному полю приложения давал только placeholder, а он не
               имя: часть скринридеров его не читает, и поле оставалось безымянным.
               Берём тот же текст — так подпись вслух совпадает с видимой, и
               режим композера (Канвас, арт, группа) слышен наравне с видимым. -->
          <textarea ref="composer" v-model="input" rows="1" class="composer-input"
                    :aria-label="composerPlaceholder"
                    :placeholder="composerPlaceholder"
                    @input="autoGrow" @keydown="onComposerKeydown" @paste="onPaste"></textarea>
          <button v-if="streaming && isMessengerChat && composerMode === 'text' && input.trim()" class="btn-primary"
                  @click="sendSide" title="Реплика уйдёт сразу, не дожидаясь ответа персонажа">Отправить</button>
          <button v-else-if="streaming && canAppend && input.trim()" class="btn-primary" @click="appendToRequest"
                  title="Остановить ответ, дописать текст к запросу и начать ответ заново">➕ Дописать</button>
          <button v-if="streaming" class="btn-danger" @click="stop">■ Стоп</button>
          <!-- ОДНА кнопка на все режимы. Раньше их было четыре в цепочке
               v-else-if, и порядок цепочки решал, что произойдёт: надпись могла
               обещать одно, а нажатие делало другое. Теперь и надпись, и
               действие читают одно и то же поле composerMode. -->
          <button v-else class="btn-primary" @click="submitComposer"
                  :disabled="!connected || waitingFiles || (composerMode === 'canvasCmd' && canvasBusy) || (composerMode === 'canvasGen' && canvasGenerating)">{{ submitLabel() }}</button>
        </div>

        <!-- ПРИБОРЫ. Раньше пользователь платил за вход на каждом ходу и не видел
             стоимости следующего, а о переполнении окна узнавал постфактум, когда
             персонаж «забыл» события: история молча обрезалась на сервере.
             На узком экране полоса схлопывается в строку-бейдж (см. CSS), чтобы
             не отнимать высоту у переписки. -->
        <div class="telemetry" v-if="sessionId && ctxStats">
          <button class="telemetry-main" @click="openInspector"
                  :title="'Окно контекста: ' + ctxStats.total_tokens + ' из ' + ctxStats.budget + ' токенов. Открыть инспектор хода'"
                  :aria-label="'Окно контекста заполнено на ' + ctxFill + ' процентов. Открыть инспектор хода'">
            <span class="tele-gauge" :class="ctxLevel" aria-hidden="true">
              <i :style="{ width: ctxFill + '%' }"></i>
            </span>
            <span class="tele-num">{{ fmtCtx }} / {{ Math.round(ctxStats.budget / 1000) }}к</span>
            <span class="tele-sub hide-narrow">{{ ctxFill }}% окна</span>
            <!-- Знак доллара собираем ВНУТРИ выражения. Шаблон живёт в JS-литерале
                 с обратными кавычками, и последовательность «$» плюс «{» начала бы
                 подстановку самого JavaScript ещё до того, как строку увидит Vue. -->
            <span v-if="ctxCost" class="tele-sub">{{ '≈ $' + ctxCost }}</span>
            <span v-if="ctxStats.history && ctxStats.history.trimmed" class="tele-sub tele-warn">
              обрезано {{ ctxStats.history.trimmed }}</span>
          </button>
          <!-- Скорость и задержка: экран перестаёт выглядеть одинаково на второй
               секунде и на девяностой. Знак «≈» не декоративный: браузеру
               токенизатор провайдера недоступен, считаем по приросту символов. -->
          <!-- Живые лимиты (2.33.0): вход/выход/запросы за 60 с этой модели,
               запросы за 5 ч и сколько ждать освобождения. Красное — был 429
               или следующий ход не влезет в минутный лимит. -->
          <span class="tele-hud" :class="{ warn: hudWarn || (hud && hud.r429) }"
                :title="'Модель ' + hudModel + ' за последнюю минуту: вход ' + ((hud && hud.itpm) || 0) + ', выход ' + ((hud && hud.otpm) || 0) + ', запросов ' + ((hud && hud.rpm) || 0) + '; за 5 часов запросов ' + ((hud && hud.req_5h) || 0) + (hudLimit ? '; лимит входа в минуту ≈ ' + hudLimit : '') + (hudWarn ? '. ' + hudWarn : '')">
            <span>⏱ {{ fmtK((hud && hud.itpm) || 0) }}<template v-if="hudLimit">/{{ fmtK(hudLimit) }}</template> вх/мин</span>
            <span class="hide-narrow">· {{ (hud && hud.rpm) || 0 }} запр/мин</span>
            <span class="hide-narrow">· 5ч: {{ (hud && hud.req_5h) || 0 }}</span>
            <span v-if="hud && hud.r429" class="tele-warn">· 429 ×{{ hud.r429 }}</span>
            <span v-if="hud && hud.decay_in > 0 && (hud.r429 || hudWarn)">· сброс {{ Math.ceil(hud.decay_in) }} с</span>
            <span v-if="composerEstimate" class="tele-sub">· отправка ≈{{ fmtK(composerEstimate) }}</span>
          </span>
          <span v-if="streaming" class="tele-live" aria-hidden="true">
            <span v-if="!genFirstAt">думает {{ genElapsed.toFixed(1) }}с</span>
            <template v-else>
              <span>{{ genElapsed.toFixed(1) }}с</span>
              <span v-if="genTps">· ≈{{ genTps }} т/с</span>
              <span v-if="ttft()">· первый токен {{ ttft().toFixed(1) }}с</span>
            </template>
          </span>
        </div>
      </div>
    </div>

    <!-- ===== Канвас: документ/код рядом с чатом (side-by-side, как в Gemini) ===== -->
    <!-- Разделитель (2.40.0): тянуть мышью/пальцем или ←/→ с клавиатуры; ширина запоминается. -->
    <div v-if="canvasOpen && canvas && !canvasFull" class="canvas-split" role="separator" aria-orientation="vertical"
         tabindex="0" aria-label="Ширина панели документа" title="Потяните, чтобы изменить ширину"
         @pointerdown="startCanvasResize" @keydown.left.prevent="nudgeCanvas(40)" @keydown.right.prevent="nudgeCanvas(-40)"
         @dblclick="canvasWidth = 0"></div>
    <div class="canvas-pane" :class="{ 'canvas-full': canvasFull }" :style="canvasPaneStyle()" v-if="canvasOpen && canvas">
      <div class="canvas-head">
        <!-- На узком экране Канвас занимает весь экран, поэтому возврат должен быть
             явной подписанной кнопкой, а не иконкой: иконка «💬» рядом с полем
             названия читалась как «обсудить документ», а не «выйти отсюда». -->
        <button class="btn canvas-back only-mobile" @click="mobilePane='chat'; canvasFull = false"
                aria-label="Назад к чату">← К чату</button>
        <!-- Документы чата: переключение и новый документ. -->
        <select class="canvas-docsel" :value="canvas.id" @change="switchCanvasDoc($event.target.value)"
                aria-label="Документ этого чата" title="Документы этого чата">
          <option v-for="d in (canvasDocs.length ? canvasDocs : [canvas])" :key="d.id" :value="d.id">{{ d.kind === 'code' ? '💻' : '📄' }} {{ d.title }}</option>
          <option value="new">＋ Новый документ…</option>
        </select>
        <input v-model="canvas.title" class="canvas-title" @blur="saveCanvas" placeholder="Без названия" aria-label="Название документа" />
        <select v-if="canvas.kind==='document'" v-model="canvas.template" @change="saveCanvas" class="canvas-kind"
                title="Оформление документа" aria-label="Оформление документа">
          <option value="academic_report">🎓 Отчёт</option>
          <option value="gdd">🎮 GDD</option>
          <option value="clean_article">📰 Статья</option>
          <option value="minimal">▫ Простой</option>
        </select>
        <select v-model="canvas.kind" @change="saveCanvas" class="canvas-kind" title="Тип канваса" aria-label="Тип канваса">
          <option value="document">📄 документ</option>
          <option value="code">💻 код</option>
        </select>
        <button class="btn-icon" @click="undoCanvas" :disabled="!canvas.can_undo || canvasBusy" title="Откатить к предыдущей версии" aria-label="Откатить к предыдущей версии">↩</button>
        <button class="btn-icon hide-narrow" @click="canvasFull = !canvasFull" :aria-pressed="canvasFull ? 'true' : 'false'"
                :title="canvasFull ? 'Свернуть рядом с чатом' : 'Во весь экран'" :aria-label="canvasFull ? 'Свернуть рядом с чатом' : 'Во весь экран'">{{ canvasFull ? '🗗' : '⛶' }}</button>
        <button class="btn-icon" @click="closeCanvas" title="Закрыть канвас" aria-label="Закрыть канвас">✕</button>
      </div>

      <!-- Тулбар: слева — форматирование (исходник / визуальный редактор), справа —
           режимы и экспорт. Вкладками считаются только кнопки с role="tab". -->
      <div class="canvas-tabs" role="tablist" aria-label="Режим канваса">
        <template v-if="canvas.kind==='document' && canvasView==='edit'">
          <button class="canvas-fmt" @click="wrapSelection('**','**')" title="Жирный" aria-label="Жирный"><b>B</b></button>
          <button class="canvas-fmt" @click="wrapSelection('*','*')" title="Курсив" aria-label="Курсив"><i>I</i></button>
          <button class="canvas-fmt" @click="wrapSelection('## ','')" title="Заголовок" aria-label="Заголовок">H</button>
          <button class="canvas-fmt" @click="wrapSelection('\`','\`')" title="Моноширинный" aria-label="Моноширинный">&lt;/&gt;</button>
        </template>
        <template v-if="canvas.kind==='document' && canvasView==='rich'">
          <button class="canvas-fmt" @mousedown.prevent @click="richCmd('bold')" title="Жирный" aria-label="Жирный"><b>B</b></button>
          <button class="canvas-fmt" @mousedown.prevent @click="richCmd('italic')" title="Курсив" aria-label="Курсив"><i>I</i></button>
          <button class="canvas-fmt" @mousedown.prevent @click="richCmd('formatBlock', 'H2')" title="Заголовок раздела" aria-label="Заголовок раздела">H2</button>
          <button class="canvas-fmt" @mousedown.prevent @click="richCmd('formatBlock', 'H3')" title="Подзаголовок" aria-label="Подзаголовок">H3</button>
          <button class="canvas-fmt" @mousedown.prevent @click="richCmd('insertUnorderedList')" title="Список" aria-label="Маркированный список">•</button>
          <button class="canvas-fmt" @mousedown.prevent @click="richCmd('insertOrderedList')" title="Нумерованный список" aria-label="Нумерованный список">1.</button>
          <button class="canvas-fmt" @mousedown.prevent @click="richCmd('formatBlock', 'BLOCKQUOTE')" title="Цитата" aria-label="Цитата">❝</button>
        </template>
        <button v-if="canvas.kind==='code'" class="canvas-fmt" @click="copyCanvas" :title="copied ? 'Скопировано' : 'Скопировать код'" :aria-label="copied ? 'Скопировано' : 'Скопировать код'">{{ copied ? '✓ Скопировано' : '⧉ Скопировать код' }}</button>
        <div style="flex:1"></div>
        <template v-if="canvas.kind==='document'">
          <button id="canvas-tab-preview" role="tab" aria-controls="canvas-body"
                  :aria-selected="canvasView==='preview' ? 'true' : 'false'"
                  :class="{ active: canvasView==='preview' }" @click="setCanvasView('preview')">👁<span class="hide-narrow"> Предпросмотр</span></button>
          <button id="canvas-tab-rich" role="tab" aria-controls="canvas-body"
                  :aria-selected="canvasView==='rich' ? 'true' : 'false'"
                  :class="{ active: canvasView==='rich' }" @click="setCanvasView('rich')">✏<span class="hide-narrow"> Редактор</span></button>
          <button id="canvas-tab-edit" role="tab" aria-controls="canvas-body"
                  :aria-selected="canvasView==='edit' ? 'true' : 'false'"
                  :class="{ active: canvasView==='edit' }" @click="setCanvasView('edit')">⚙<span class="hide-narrow"> Код</span></button>
        </template>
        <template v-else>
          <button id="canvas-tab-edit" role="tab" aria-controls="canvas-body"
                  :aria-selected="canvasView==='edit' ? 'true' : 'false'"
                  :class="{ active: canvasView==='edit' }" @click="canvasView='edit'">✎ Код</button>
          <button id="canvas-tab-preview" role="tab" aria-controls="canvas-body"
                  :aria-selected="canvasView==='preview' ? 'true' : 'false'"
                  :class="{ active: canvasView==='preview' }" @click="canvasView='preview'">{{ canvasIsWeb ? '▶ Превью' : '👁 Просмотр' }}</button>
        </template>
      </div>
      <!-- Экспорт (2.40.0): файл скачивается и появляется плашкой в ленте чата. -->
      <div class="canvas-export" role="group" aria-label="Экспорт документа">
        <button @click="exportCanvas('pdf')" :disabled="!!canvasExporting" :aria-busy="canvasExporting==='pdf' ? 'true' : null"
                title="PDF A4 с колонтитулами и номерами страниц">{{ canvasExporting==='pdf' ? '⏳' : '📥' }} PDF</button>
        <button @click="exportCanvas('docx')" :disabled="!!canvasExporting" :aria-busy="canvasExporting==='docx' ? 'true' : null"
                title="Word: заголовки, списки, таблицы и рисунки — стилями Word">{{ canvasExporting==='docx' ? '⏳' : '📄' }} DOCX</button>
        <button @click="exportCanvas('html')" :disabled="!!canvasExporting" :aria-busy="canvasExporting==='html' ? 'true' : null"
                title="Одна HTML-страница с картинками и оформлением">{{ canvasExporting==='html' ? '⏳' : '🌐' }} HTML</button>
        <button @click="copyCanvasDoc" :title="canvas.kind === 'document' ? 'Скопировать с оформлением (вставка в Word/Docs) и как Markdown' : 'Скопировать'">{{ copied ? '✓' : '📋' }} Копировать</button>
        <span v-if="canvas.version" class="canvas-ver" :title="'Версия документа ' + canvas.version">v{{ canvas.version }}</span>
      </div>
      <div v-if="canvasStale" class="canvas-stale" role="status">
        Модель обновила документ, пока вы правили.
        <button @click="takeModelCanvas">Показать версию модели</button>
        <button @click="keepMyCanvas">Оставить мою (версия модели — в ↩)</button>
      </div>

      <div class="canvas-body" id="canvas-body" role="tabpanel"
           :aria-labelledby="'canvas-tab-' + canvasView">
        <!-- Исходник (Markdown / код): правят и ИИ, и пользователь -->
        <textarea v-show="canvasView==='edit'" ref="canvasEditor" v-model="canvas.content"
                  :class="['canvas-editor', canvas.kind==='code' ? 'mono' : '', canvas.kind==='document' ? 'mono-doc' : '']"
                  @blur="saveCanvas" @mousedown="hideToolbar" @mouseup="onEditorPointerUp"
                  @touchend="onEditorPointerUp" @keyup="onEditorKeyUp" @scroll="hideToolbar"
                  placeholder="Содержимое канваса…" aria-label="Исходный текст документа"></textarea>
        <!-- Визуальный редактор: правка прямо в оформленном документе, сохраняется в Markdown -->
        <div v-if="canvasView==='rich' && canvas.kind==='document'" class="canvas-doc-scroll">
          <article :ref="richRef" :class="['doc-page', 'canvas-rich', 'tpl-' + (canvas.template || 'minimal')]"
                   contenteditable="true" spellcheck="true" aria-label="Визуальный редактор документа"
                   @input="onRichInput" @blur="onRichBlur" @paste="onRichPaste"></article>
        </div>
        <!-- Предпросмотр: веб-код -> live в iframe; документ -> оформленная страница; прочий код -> как есть -->
        <iframe v-if="canvasView==='preview' && canvasIsWeb" class="canvas-preview-frame"
                :srcdoc="previewSrcdoc" sandbox="allow-scripts allow-modals allow-forms allow-popups"></iframe>
        <div v-else-if="canvasView==='preview' && canvas.kind==='document'" class="canvas-doc-scroll">
          <article :class="['doc-page', 'tpl-' + (canvas.template || 'minimal')]" v-html="renderDoc(canvas.content)"
                   @dblclick="setCanvasView('rich')"></article>
        </div>
        <pre v-else-if="canvasView==='preview'" class="canvas-preview mono">{{ canvas.content }}</pre>
        <div v-if="canvasBusy" class="canvas-overlay">✨ ИИ дорабатывает…</div>
      </div>

      <div v-if="canvasSelText" class="canvas-selinfo">
        Выделено {{ canvasSelText.length }} симв. — действия и команды применятся только к ним.
        <a href="#" @click.prevent="clearSel">снять</a>
      </div>
    </div>

    <!-- ===== Правый drawer: настройки (выезжающий оверлей) ===== -->
    <div v-if="drawerTab" class="drawer-backdrop" @click="drawerTab=null"></div>
    <!-- Хронике нужна ширина: таблицы, карточки персонажей и редактор
         правил в 380px не помещаются. На узком экране ящик и так во всю ширину. -->
    <div class="drawer" :class="{ 'drawer-wide': drawerTab === 'memory' }" v-if="drawerTab" role="dialog" aria-modal="true" aria-label="Настройки">
      <!-- Полоса вкладок объявлена вкладками. Ролей tab/tablist в файле не было
           вообще: скринридер читал пять обычных кнопок и не сообщал ни какая из
           них открыта, ни сколько их всего — состояние несла только заливка. -->
      <div class="tabs" role="tablist" aria-label="Разделы настроек">
        <button id="drawer-tab-generation" role="tab" aria-controls="drawer-panel-generation"
                :aria-selected="drawerTab==='generation' ? 'true' : 'false'"
                :class="['tab-btn', drawerTab==='generation'?'active':'']" @click="drawerTab='generation'">Генерация</button>
        <button v-if="isAdmin" id="drawer-tab-connection" role="tab" aria-controls="drawer-panel-connection"
                :aria-selected="drawerTab==='connection' ? 'true' : 'false'"
                :class="['tab-btn', drawerTab==='connection'?'active':'']" @click="drawerTab='connection'">Подключение</button>
        <button id="drawer-tab-character" role="tab" aria-controls="drawer-panel-character"
                :aria-selected="drawerTab==='character' ? 'true' : 'false'"
                :class="['tab-btn', drawerTab==='character'?'active':'']" @click="drawerTab='character'">Персонаж</button>
        <button id="drawer-tab-memory" role="tab" aria-controls="drawer-panel-memory"
                :aria-selected="drawerTab==='memory' ? 'true' : 'false'"
                :class="['tab-btn', drawerTab==='memory'?'active':'']" @click="drawerTab='memory'">Память</button>
        <button id="drawer-tab-persona" role="tab" aria-controls="drawer-panel-persona"
                :aria-selected="drawerTab==='persona' ? 'true' : 'false'"
                :class="['tab-btn', drawerTab==='persona'?'active':'']" @click="drawerTab='persona'">Персона</button>
        <div style="flex:1"></div>
        <button class="tab-btn" @click="drawerTab=null" title="Закрыть" aria-label="Закрыть">✕</button>
      </div>
      <div class="body">

        <!-- ВКЛАДКА: Генерация -->
        <div v-if="drawerTab==='generation'" id="drawer-panel-generation" role="tabpanel" aria-labelledby="drawer-tab-generation">
          <h3>Лента чата</h3>
          <label class="check"><input type="checkbox" v-model="sendScroll" /> Прокручивать вниз, когда отправляю сообщение или файлы</label>
          <label class="check"><input type="checkbox" v-model="streamFollow" /> Следовать за ответом, пока он пишется (только если я внизу)</label>
          <label class="check"><input type="checkbox" v-model="soundOn" /> Звук, когда ответ готов</label>
          <!-- Не v-model: включение сначала спрашивает разрешение браузера, и
               галочка встаёт, только если его дали (см. toggleNotifySystem). -->
          <label class="check"><input type="checkbox" :checked="notifySystem" @change="toggleNotifySystem($event)" /> Системные уведомления, когда вкладка в фоне</label>
          <p v-if="notifyHint" class="muted notify-hint" role="status">{{ notifyHint }}</p>
          <label v-if="hasDock" class="check"><input type="checkbox" v-model="mediaAutoFloat" /> Аудио и видео доигрывают в плавающем плеере, когда листаю ленту или открываю другой чат</label>
          <p class="muted" style="margin:2px 0 10px">Выключено — лента стоит там, где вы читаете. Когда ответ готов — плашка «Ответ получен» (клик — к началу ответа). Вниз — кнопка ⤓ или клавиша End. Пока ответ пишется, можно дописать запрос: введите текст и нажмите Enter — ответ начнётся заново с учётом дописанного. Ответ в другом чате или в свёрнутой вкладке отмечается точкой в списке чатов, плашкой и числом в заголовке вкладки; системное уведомление — только когда вкладка в фоне.</p>
          <div class="hr"></div>
          <h3>Параметры генерации</h3>
          <label>Модель <input v-model="params.model" list="models-list" placeholder="как в прокси" />
            <datalist id="models-list"><option v-for="m in models" :key="m" :value="m"></option></datalist>
          </label>
          <label>Temperature <span class="range-val">{{ params.temperature }}</span>
            <input type="range" min="0" max="2" step="0.05" v-model.number="params.temperature" /></label>
          <label>Top P <span class="range-val">{{ params.top_p }}</span>
            <input type="range" min="0" max="1" step="0.01" v-model.number="params.top_p" /></label>
          <label>Top K <span class="range-val">{{ params.top_k }}</span>
            <input type="number" v-model.number="params.top_k" /></label>
          <label>Max tokens — длина ОТВЕТА <span class="range-val">{{ params.max_tokens }}</span>
            <input type="number" min="256" step="256" v-model.number="params.max_tokens" /></label>
          <p class="muted" style="margin:2px 0 10px">Это лимит ВЫВОДА (одного ответа), не памяти. Рассуждения 💭 тратят этот же лимит — при «высоких» держите 8000+.</p>
          <div class="hr"></div>
          <h3>💰 Расход квоты</h3>
          <p class="muted" style="margin:2px 0 8px">Две настройки ниже (окно контекста и база знаний) определяют, сколько токенов уходит провайдеру на КАЖДОМ ходу. Готовые режимы:</p>
          <div class="row" style="gap:6px; margin:0 0 6px; flex-wrap:wrap">
            <button v-for="m in economyModes" :key="m.id"
                    :class="isEconomyMode(m) ? 'btn-primary' : ''"
                    :title="m.hint" @click="applyEconomyMode(m)" :aria-label="m.hint">{{ m.label }}</button>
            <button @click="usageOpen = true; loadUsage()" title="Сколько токенов реально потрачено" aria-label="Сколько токенов реально потрачено">📊 Расход</button>
          </div>

          <!-- Счёт Google Cloud (2.12.0): оплата, расход, остаток кредита —
               чтобы заходить в биллинг, только когда кредит на исходе. -->
          <section v-if="gcpVisible" class="gcp-card" :class="{ alert: gcp && gcp.alerts && gcp.alerts.length }" aria-label="Счёт Google Cloud">
            <div class="row-between">
              <b>☁️ Google Cloud<span v-if="gcp && gcp.account && !gcp.account.main" class="muted"> · {{ gcp.account.name }}</span></b>
              <span class="row" style="gap:4px">
                <button class="btn-icon" @click="loadGcp(true)" :disabled="gcpLoading" :aria-label="gcpLoading ? 'Обновляю данные Google Cloud' : 'Обновить данные Google Cloud'" title="Спросить Google сейчас">{{ gcpLoading ? '…' : '🔄' }}</button>
                <button class="btn-icon" @click="gcpSettingsOpen = !gcpSettingsOpen" :aria-expanded="gcpSettingsOpen ? 'true' : 'false'" aria-label="Настройки карточки Google Cloud" title="Кредит, порог, проект">⚙</button>
              </span>
            </div>
            <p v-if="!gcp && gcpError" class="gcp-warn">Не удалось получить данные: {{ gcpError }}</p>
            <p v-else-if="!gcp" class="muted">{{ gcpLoading ? 'Спрашиваю Google…' : 'Данные ещё не загружены.' }} <button v-if="!gcpLoading" @click="loadGcp()">Загрузить</button></p>
            <template v-else>
              <p v-if="gcpError" class="gcp-warn">Не удалось обновить: {{ gcpError }}</p>
              <p v-if="gcp.auth.error" class="gcp-warn">⚠ {{ gcp.auth.error }}</p>
              <div v-if="gcp.status" class="gcp-line">
                <template v-if="gcp.status.ok">
                  <span v-if="gcp.status.account_open === false" class="gcp-bad">❌ Платёжный аккаунт закрыт</span>
                  <span v-else-if="!gcp.status.billing_enabled" class="gcp-bad">❌ У проекта выключена оплата</span>
                  <span v-else>✅ Оплата активна</span>
                  <span class="muted"> · {{ gcp.project }}<span v-if="gcp.status.account_name"> · {{ gcp.status.account_name }}</span></span>
                </template>
                <span v-else class="gcp-warn">⚠ Состояние оплаты: {{ gcp.status.error }}</span>
              </div>
              <div v-if="gcp.credit" class="gcp-credit">
                <div class="row-between"><span>Кредит</span><b>≈ {{ fmtMoney(gcp.credit.remaining) }} <span class="muted">из {{ fmtMoney(gcp.credit.amount) }}</span></b></div>
                <div class="gcp-meter" role="progressbar" aria-label="Остаток кредита" aria-valuemin="0" aria-valuemax="100" :aria-valuenow="gcpCreditPct">
                  <i :style="{ width: gcpCreditPct + '%' }" :class="{ low: gcp.credit.low }"></i>
                </div>
                <div class="muted gcp-small">потрачено {{ fmtMoney(gcp.credit.used) }} с {{ fmtDay(gcp.credit.since) }}<span v-if="gcp.credit.expires"> · действует до {{ fmtDay(gcp.credit.expires) }}<span v-if="gcp.credit.days_left != null"> ({{ gcp.credit.days_left >= 0 ? gcp.credit.days_left + ' дн.' : 'истёк' }})</span></span></div>
              </div>
              <p v-else class="muted gcp-small">Чтобы видеть остаток кредита, впишите его в ⚙ — сумму и дату с экрана Billing → Credits.</p>
              <div class="gcp-line">Сегодня ≈ <b>{{ fmtMoney(gcp.today.spent) }}</b> · за месяц ≈ <b>{{ fmtMoney(gcp.month.spent) }}</b><span v-if="gcp.month.net != null"> · к оплате {{ fmtMoney(gcp.month.net) }}</span></div>
              <div class="muted gcp-small">{{ gcpSourceLine }}<span v-if="gcp.checked_at"> Оплата проверена {{ fmtLocalTime(gcp.checked_at) }}.</span></div>
              <p v-for="(a, i) in gcp.alerts" :key="'a' + i" class="gcp-bad gcp-small">⚠ {{ a }}</p>
              <p v-for="(n, i) in gcp.notes" :key="'n' + i" class="muted gcp-small">ℹ {{ n }}</p>
              <button class="gcp-more" @click="gcpDetailsOpen = !gcpDetailsOpen" :aria-expanded="gcpDetailsOpen ? 'true' : 'false'">{{ gcpDetailsOpen ? 'Скрыть подробности' : 'Подробнее' }}</button>
              <div v-if="gcpDetailsOpen" class="gcp-details">
                <template v-if="gcp.by_service.length">
                  <h4>По сервисам за месяц (Google)</h4>
                  <div v-for="sv in gcp.by_service" :key="sv.service" class="row-between gcp-small">
                    <span>{{ sv.service }}</span><span>{{ fmtMoney(sv.cost) }}<span v-if="sv.credits" class="muted"> (кредиты {{ fmtMoney(sv.credits) }})</span></span>
                  </div>
                </template>
                <h4>По дням</h4>
                <p v-if="!gcp.by_day.length" class="muted gcp-small">Расхода пока нет.</p>
                <div v-for="d in gcp.by_day.slice(0, 14)" :key="d.day" class="row-between gcp-small">
                  <span>{{ fmtDay(d.day) }}</span>
                  <span>{{ fmtMoney(d.spent) }} <span class="muted">{{ d.exact != null ? '· Google ' + fmtMoney(d.exact) : '' }}{{ d.estimate ? ' · оценка ' + fmtMoney(d.estimate) : '' }}</span></span>
                </div>
                <h4>Модели и цены <span class="muted">($ за 1 млн токенов)</span></h4>
                <p class="muted gcp-small">Цены — от вашего LiteLLM-прокси или LiteLLM этого сервера. Если цена неверная или её нет, впишите свою и нажмите «Сохранить».</p>
                <div v-for="m in gcp.models" :key="m.model" class="gcp-model">
                  <div class="row-between gcp-small"><b>{{ m.model }}</b><span>≈ {{ fmtMoney(m.cost) }}</span></div>
                  <div class="muted gcp-small">
                    <template v-if="m.price">вход {{ m.price.in }} · из кэша {{ m.price.cache != null ? m.price.cache : '—' }} · ответ {{ m.price.out }} <span>({{ gcpPriceSource(m.source) }})</span></template>
                    <template v-else>цены нет — расход не считается</template>
                    <span v-if="m.under"> · {{ m.under }}</span>
                  </div>
                  <div v-if="gcpForm.prices[m.model]" class="row gcp-price-row">
                    <input type="number" min="0" step="0.001" v-model="gcpForm.prices[m.model].in" :placeholder="'вход' + (m.price ? ' ' + m.price.in : '')" :aria-label="'Цена входа ' + m.model">
                    <input type="number" min="0" step="0.001" v-model="gcpForm.prices[m.model].cache" :placeholder="'кэш' + (m.price && m.price.cache != null ? ' ' + m.price.cache : '')" :aria-label="'Цена входа из кэша ' + m.model">
                    <input type="number" min="0" step="0.001" v-model="gcpForm.prices[m.model].out" :placeholder="'ответ' + (m.price ? ' ' + m.price.out : '')" :aria-label="'Цена ответа ' + m.model">
                  </div>
                </div>
                <button v-if="gcp.models.length" @click="saveGcp">Сохранить цены</button>
              </div>
            </template>
            <div v-if="gcpSettingsOpen" class="gcp-settings">
              <label>Кредит, {{ (gcp && gcp.currency) || 'USD' }} — сумма с экрана Billing → Credits
                <input type="number" min="0" step="0.01" v-model="gcpForm.credit_amount" placeholder="например, 300"></label>
              <label>На какую дату эта сумма (с этого дня считается расход)
                <input type="date" v-model="gcpForm.credit_since"></label>
              <label>Кредит действует до
                <input type="date" v-model="gcpForm.credit_expires"></label>
              <label>Предупредить, когда останется меньше
                <input type="number" min="0" step="0.01" v-model="gcpForm.warn_below" placeholder="10% от кредита"></label>
              <label v-if="gcp && gcp.account && !gcp.account.main">Файл входа Google этого аккаунта
                <input v-model="gcpForm.adc_path" :placeholder="(gcp.auth && gcp.auth.path) || ''" autocomplete="off" spellcheck="false"></label>
              <p v-if="gcp && gcp.account && !gcp.account.main" class="muted gcp-small">Настройки ниже — только для аккаунта «{{ gcp.account.name }}». У каждого аккаунта свой кредит и проект; переключили аккаунт — карточка показывает его.</p>
              <label>ID проекта Google Cloud
                <input v-model="gcpForm.project_id" :placeholder="(gcp && gcp.project) || 'из входа Google'" autocomplete="off" spellcheck="false"></label>
              <label class="check"><input type="checkbox" v-model="gcpForm.bigquery"> Точный расход из экспорта BigQuery</label>
              <label v-if="gcpForm.bigquery">Таблица экспорта (если не нашлась сама)
                <input v-model="gcpForm.bq_table" placeholder="проект.набор.gcp_billing_export_v1_…" autocomplete="off" spellcheck="false"></label>
              <button class="btn-primary" @click="saveGcp">Сохранить</button>
              <details class="gcp-small" style="margin-top:8px">
                <summary>Что нужно на сервере</summary>
                <div class="muted" style="margin-top:6px">
                  <p>Вход Google — тот же, что у LiteLLM-прокси (<code>gcloud auth application-default login</code>), под тем же пользователем, от которого работает TaleEngine. Включите в проекте Cloud Billing API (состояние оплаты) и BigQuery API (экспорт):</p>
                  <p><code>gcloud services enable cloudbilling.googleapis.com bigquery.googleapis.com</code></p>
                  <p>Экспорт: Billing → Billing export → BigQuery export → Standard usage cost → набор данных в регионе US (multi-region). Данные приходят с задержкой в несколько часов.</p>
                </div>
              </details>
            </div>
          </section>

          <label>🧠 Окно контекста — память диалога (токенов) <span class="range-val">{{ params.context_tokens >= 1000000 ? '1 млн (максимум)' : params.context_tokens }}</span>
            <input type="number" min="4000" max="1000000" step="4000" v-model.number="params.context_tokens" /></label>
          <div class="row" style="gap:6px; margin:-4px 0 6px; flex-wrap:wrap">
            <button v-for="p in [[32000,'32к'],[128000,'128к'],[200000,'200к'],[1000000,'1 млн']]" :key="p[0]"
                    :class="params.context_tokens === p[0] ? 'btn-primary' : ''"
                    @click="params.context_tokens = p[0]">{{ p[1] }}</button>
          </div>
          <p class="muted" style="margin:2px 0 10px">Сколько ИСТОРИИ чата видит модель на каждый ход. <b>Важно про цену:</b> у Gemini вход свыше ~200 тыс. токенов тарифицируется <b>вдвое дороже — целиком</b>, поэтому 200к выгоднее 1 млн почти без потери памяти. Что не влезло — сохранит авто-сводка (вкладка «Память»).</p>

          <label>📎 Файлы из последних сообщений <span class="range-val">{{ filesWindowLabel }}</span>
            <input type="number" min="-1" max="10000" step="1" v-model.number="params.files_window"
                   aria-describedby="files-window-hint" /></label>
          <div class="row" style="gap:6px; margin:-4px 0 6px; flex-wrap:wrap" role="group" aria-label="Готовые значения окна файлов">
            <button v-for="p in filesWindowPresets" :key="p[0]"
                    :class="params.files_window === p[0] ? 'btn-primary' : ''"
                    :aria-pressed="params.files_window === p[0] ? 'true' : 'false'"
                    @click="params.files_window = p[0]">{{ p[1] }}</button>
          </div>
          <p id="files-window-hint" class="muted" style="margin:2px 0 10px">Из скольких последних сообщений модель получает фото, голосовые, видео и документы. Файлы старше — пометкой с именем: модель знает, что файл был, но не тратит на него токены. <b>Даже ссылкой файл стоит токенов на каждом ходу</b> (минута голосового ≈ 2 тыс., видео — десятки тысяч). Считаются все сообщения чата — и ваши, и ответы. Файлы сообщения, на которое модель отвечает, уходят всегда. 0 — только они, −1 — все файлы чата.</p>

          <!-- Файлы для модели (2.8.0): вместо лимитов «Файлы в памяти диалога».
               Файл один раз загружается в хранилище Google через прокси, и
               модель видит ВСЕ файлы чата, который видит, — ссылками. -->
          <h3 style="margin-top:14px">📎 Файлы для модели</h3>
          <p class="muted" style="margin:2px 0 8px">Модель видит все фото, голосовые, видео и PDF той части чата, что входит в окно контекста. Каждый файл один раз загружается в хранилище Google через ваш LiteLLM-прокси, дальше модель получает короткую ссылку, а не мегабайты в каждом запросе. Оригиналы остаются у вас в чате.</p>
          <div class="media-status" :class="mediaStatusClass()" role="status">
            <template v-if="!mediaStatus && mediaStatusError"><b>Не удалось получить состояние:</b> {{ mediaStatusError }}</template>
            <template v-else-if="!mediaStatus"><span class="muted">Проверяю хранилище…</span></template>
            <template v-else-if="mediaStatus.direct"><b>Недоступно:</b> ссылки на файлы работают только через LiteLLM-прокси (вкладка «Подключение»).</template>
            <template v-else-if="!mediaStatus.enabled"><b>Выключено</b> на сервере (MEDIA_REFS=false).</template>
            <template v-else-if="mediaStatus.ok">
              <b>✅ Работает</b> — {{ mediaStatus.family === 'gcs' ? 'Google Cloud Storage' + (mediaStatus.bucket ? ' (' + mediaStatus.bucket + ')' : '') : 'Gemini Files API' }} для модели <code>{{ mediaStatus.model }}</code>.
              <div class="muted" style="margin-top:4px">Загружено: {{ mediaStatus.counts.ready || 0 }}<span v-if="mediaStatus.counts.ready"> ({{ mediaStatus.counts.ready_mb >= 0.1 ? mediaStatus.counts.ready_mb + ' МБ' : 'меньше 0,1 МБ' }})</span><span v-if="mediaStatus.queued"> · в очереди: {{ mediaStatus.queued }}</span><span v-if="mediaStatus.uploading"> · сейчас: «{{ mediaStatus.uploading.name }}» ({{ mediaStatus.uploading.mb }} МБ)</span><span v-if="mediaStatus.waiting"> · ждёт паузы в ответах</span><span v-if="mediaStatus.counts.failed"> · с ошибкой: {{ mediaStatus.counts.failed }} (повторю позже)</span><span v-if="mediaStatus.counts.rejected"> · не подходят для ссылки: {{ mediaStatus.counts.rejected }}</span></div>
            </template>
            <template v-else-if="!mediaStatus.checked"><b>Ещё не проверено</b> для модели <code>{{ mediaStatus.model }}</code> — проверка пройдёт сама при первом ответе с файлами, или нажмите «Проверить».</template>
            <template v-else>
              <b>⚠ Не работает</b> для модели <code>{{ mediaStatus.model }}</code>: {{ mediaStatus.error }}
            </template>
          </div>
          <div class="row" style="gap:6px; margin:6px 0; flex-wrap:wrap">
            <button @click="probeMediaStorage()" :disabled="mediaProbing || (mediaStatus && (mediaStatus.direct || !mediaStatus.enabled)) || (authStatus.accounts_enabled && !isAdmin)"
                    :title="authStatus.accounts_enabled && !isAdmin ? 'Проверку запускает администратор' : ''"
                    aria-label="Проверить хранилище файлов у прокси">{{ mediaProbing ? 'Проверяю…' : '🔄 Проверить' }}</button>
            <button @click="loadMediaStatus()" aria-label="Обновить состояние загрузки файлов">Обновить</button>
          </div>
          <p class="muted" style="margin:2px 0 6px">Пока хранилище не работает (или файл ещё в очереди), файлы истории уходят целиком — но не больше {{ mediaStatus && mediaStatus.inline_mb != null ? mediaStatus.inline_mb : 16 }} МБ за запрос, свежие первыми, остальные пометкой с именем файла. Файлы сообщения, на которое идёт ответ, уходят всегда. Вес файлов в токенах входит в окно контекста (не больше половины окна): минута голосового ≈ 2 тыс. токенов, минута видео ≈ 18 тыс.</p>
          <details style="margin:0 0 10px">
            <summary>Как включить хранилище у прокси</summary>
            <div class="muted" style="margin-top:6px">
              <p><b>Vertex AI</b> (модели <code>vertex_ai/gemini-…</code>):</p>
              <ol style="margin:4px 0 8px 18px; padding:0">
                <li>Создайте бакет в том же проекте Google Cloud: <code>gcloud storage buckets create gs://ИМЯ --location=us-central1</code> (регион — как у моделей).</li>
                <li>Дайте сервисному аккаунту прокси роль <b>Storage Object User</b> на бакет (создание, чтение и удаление объектов): <code>gcloud storage buckets add-iam-policy-binding gs://ИМЯ --member=serviceAccount:АККАУНТ --role=roles/storage.objectUser</code>. Если бакет в другом проекте, чем модели, — ещё роль Storage Object Viewer сервисному агенту Vertex AI.</li>
                <li>Задайте процессу прокси переменную окружения <code>GCS_BUCKET_NAME=ИМЯ</code> и перезапустите прокси.</li>
                <li>Нажмите «Проверить».</li>
              </ol>
              <p><b>Gemini API</b> (модели <code>gemini/…</code>): отдельно ничего не нужно — используется ключ этого развёртывания в конфиге прокси (у модели должно быть одно развёртывание). Файлы там живут 48 часов и загружаются заново, когда нужны.</p>
              <p>Нужен LiteLLM-прокси с загрузкой файлов по модели (версии 2025 года и новее). Проверка загружает картинку 1×1 пиксель и просит модель прочитать её по ссылке.</p>
            </div>
          </details>

          <label>📚 База знаний в контексте
            <select v-model.number="params.knowledge_chars">
              <option :value="0">без ограничения (дорого)</option>
              <option :value="200000">до 200 тыс. символов</option>
              <option :value="60000">до 60 тыс. символов (по умолчанию)</option>
              <option :value="20000">до 20 тыс. символов (экономно)</option>
            </select>
          </label>
          <p class="muted" style="margin:2px 0 10px">Справочные файлы чата уходят модели в каждом запросе. 200 тыс. символов ≈ 50 тыс. токенов входа на каждом ходу — за сотню ходов это 5 млн токенов только на справочник.</p>
          <label>👥 Пауза между ответами в группе (сек) <span class="range-val">{{ groupReplyDelay }}</span>
            <input type="range" min="0" max="15" step="1" v-model.number="groupReplyDelay" @change="saveUiPrefs" /></label>
          <p class="muted" style="margin:2px 0 10px">Когда в групповом чате отвечают несколько персонажей подряд (напр. <code>+A +B +C</code>), запросы быстро выбирают квоту провайдера — и прилетает ошибка «429 Resource exhausted». Пауза разносит ответы во времени. 0 — без паузы.</p>
          <label>Repetition penalty <span class="range-val">{{ params.repetition_penalty }}</span>
            <input type="range" min="0.8" max="2" step="0.05" v-model.number="params.repetition_penalty" /></label>
          <div class="hr"></div>
          <h3>🛡 Обход цензуры</h3>
          <div class="row" style="gap:8px; margin-bottom:6px">
            <span class="safety-badge" :class="params.disable_safety ? 'off' : 'on'">
              {{ params.disable_safety ? '⚠ Фильтры сняты' : '🛡 Стандартная фильтрация' }}
            </span>
          </div>
          <label class="check" :class="params.disable_safety ? 'danger-text' : ''"><input type="checkbox" v-model="params.disable_safety" /> Zero-Censorship — снять настраиваемые фильтры провайдера</label>
          <template v-if="params.disable_safety">
            <label>Порог для всех категорий
              <select v-model="params.safety_preset">
                <option value="off">OFF — фильтр выключен полностью (максимум свободы)</option>
                <option value="none">BLOCK_NONE — не блокировать, но оценивать</option>
                <option value="high_only">BLOCK_ONLY_HIGH — только явные нарушения</option>
                <option value="provider">не передавать порог — решает провайдер</option>
              </select>
            </label>
            <p class="muted" style="margin:2px 0 6px">У Gemini 2.5/3 <code>OFF</code> и так дефолт, но мы ставим его явно на все пять категорий — включая «гражданскую добропорядочность», о которой обычно забывают.</p>
            <details style="margin:0 0 10px">
              <summary class="muted" style="cursor:pointer">Пороги по отдельным категориям</summary>
              <p class="muted" style="margin:6px 0">Нужно, когда душит одна конкретная категория, а остальные трогать не хочется.</p>
              <label v-for="c in safetyCategories" :key="c[0]" style="margin:4px 0">{{ c[1] }}
                <select :value="params.safety_overrides && params.safety_overrides[c[0]] || ''"
                        @change="setSafetyOverride(c[0], $event.target.value)">
                  <option value="">как общий порог выше</option>
                  <option value="OFF">OFF — выключен</option>
                  <option value="BLOCK_NONE">BLOCK_NONE</option>
                  <option value="BLOCK_ONLY_HIGH">BLOCK_ONLY_HIGH</option>
                </select>
              </label>
            </details>
          </template>

          <p v-if="reasoningConflict" class="danger-text" style="margin:2px 0 10px; font-size:var(--fs-100)">
            ⚠ <b>Размышления возвращают цензуру.</b> У вас выбран уровень размышлений «{{ params.reasoning_effort }}» вместе со снятыми фильтрами. У Gemini режим размышлений добавляет СВОЮ модерацию поверх <code>safety_settings</code> — она душит контент даже при пороге OFF. Если ловите пустые ответы — поставьте размышления в «выключены».
          </p>

          <label class="check"><input type="checkbox" v-model="jailbreak.enabled" @change="saveUiPrefs" />
            📌 Общие инструкции перед ответом (для ВСЕХ персонажей)</label>
          <template v-if="jailbreak.enabled">
            <textarea rows="5" v-model="jailbreak.text" @change="saveUiPrefs"
                      placeholder="Ваши инструкции. Уходят в САМЫЙ конец контекста — после Post-History персонажа, прямо перед ответом."></textarea>
            <div class="row" style="gap:6px; margin:4px 0; flex-wrap:wrap">
              <input v-model="jailbreakPresetName" placeholder="имя пресета" style="flex:1; min-width:120px" />
              <button class="btn-primary" @click="saveJailbreakPreset">Сохранить</button>
            </div>
            <!-- Тег пресета несёт действие «применить», но был просто span с
                 @click: с клавиатуры пресет применить было нельзя. Настоящей
                 кнопкой тег стать не может — внутри него живёт ссылка удаления,
                 а интерактивное внутри интерактивного ломает и то и другое. -->
            <div class="row" style="gap:6px; flex-wrap:wrap">
              <span v-for="(p, i) in jailbreak.presets" :key="i" class="tag" style="cursor:pointer"
                    role="button" tabindex="0" :aria-label="'Применить пресет ' + p.name"
                    @click="applyJailbreakPreset(p)"
                    @keydown.enter="applyJailbreakPreset(p)"
                    @keydown.space.prevent="applyJailbreakPreset(p)"
                    :title="p.text.slice(0, 200)">
                {{ p.name }} <a href="#" @click.stop.prevent="deleteJailbreakPreset(i)">✕</a>
              </span>
            </div>
            <p class="muted" style="margin:6px 0 10px">Раньше такой текст приходилось дублировать в карточке КАЖДОГО персонажа («Инструкции перед ответом»). Здесь он общий: пишется один раз и применяется во всех чатах — личных, групповых и в Telegram. Инструкции персонажа при этом никуда не деваются, общие идут после них.</p>
          </template>

          <details style="margin:0 0 10px">
            <summary class="muted" style="cursor:pointer">Что снять фильтрами НЕЛЬЗЯ</summary>
            <p class="muted" style="margin:6px 0">У Google два вида фильтров. Настраиваемые (пять категорий выше) снимаются порогами. А <code>PROHIBITED_CONTENT</code>, <code>SPII</code>, <code>BLOCKLIST</code>, <code>RECITATION</code> — <b>неотключаемые</b>: они срабатывают всегда, никакой порог на них не влияет. Если ответ пуст — приложение теперь пишет, какой именно фильтр сработал и можно ли с ним что-то сделать, вместо общего «попробуйте переформулировать».</p>
          </details>
          <label class="check"><input type="checkbox" v-model="params.send_avatars" /> Показывать нейросети аватары (внешность персонажа и ролевика)</label>
          <label class="check"><input type="checkbox" v-model="params.web_access" /> 🌐 Доступ в интернет (веб-поиск на каждый запрос)</label>
          <label class="check"><input type="checkbox" v-model="params.image_tool" /> 🎨 Картинки по ходу разговора (модель сама рисует и правит)</label>
          <label>📄 Документы Canvas (модель пишет, правит по разделам, иллюстрирует)
            <select v-model="params.doc_tools">
              <option value="auto">авто — когда открыт документ или просят отчёт/статью/документ</option>
              <option value="on">всегда</option>
              <option value="off">выключено</option>
            </select></label>
          <label class="check"><input type="checkbox" v-model="params.studio" /> 🎬 Veo Studio (ролики Veo, музыка Lyria, монтаж ffmpeg)</label>
          <label v-if="params.studio">Бюджет Veo на один ответ, секунд <span class="range-val">{{ params.studio_veo_seconds }}</span>
            <input type="number" min="0" max="600" step="4" v-model.number="params.studio_veo_seconds"
              @change="params.studio_veo_seconds = Math.min(600, Math.max(0, Math.round(+params.studio_veo_seconds || 0)))" /></label>
          <p v-if="params.studio" class="muted" style="margin:2px 0 10px">В режиме студии модель видит все файлы Media Vault чата (записи OBS, диктофон, ролики), снимает планы Veo 3.1 (текст или картинка → видео), пишет музыку Lyria, размечает речь и паузы до миллисекунды и монтирует ffmpeg: точные отрезки, дорожки звука, приглушение музыки под голос, фильтр «CRT». Мастер 1080p — в ответе (скачать), копия 480p — модели на проверку. Всё — только основным аккаунтом. Veo дорогой: модель согласует план, а больше бюджета за ответ не снимет.</p>
          <p class="muted" style="margin:2px 0 10px">Попросите «нарисуй…», «поправь картинку: убери шипы», «тот же персонаж, но ночью» — модель сама составит промпт из разговора, нарисует моделью картинок основного аккаунта (соотношение сторон и размер — какие попросите), увидит результат и прокомментирует. Картинка остаётся в ответе. Генерация платная; с веб-поиском одновременно не работает.</p>
          <label class="check"><input type="checkbox" v-model="params.assistant_mode" /> 🎓 Режим ассистента — без отыгрыша</label>
          <p class="muted" style="margin:2px 0 10px">Персонаж перестаёт «оставаться в образе» и просто выполняет задачу: написать пост, разобрать код, перевести текст. Нужно потому, что в обычном режиме прямо перед вашей репликой стоит напоминание держать роль — и прикладная просьба ему проигрывает, тем сильнее, чем длиннее чат. Для одного сообщения включать тумблер не нужно: напишите <code>((текст))</code> или <code>/ooc текст</code>.</p>

          <div class="hr"></div>
          <h3>Рассуждения (thinking) 💭</h3>
          <label>Бюджет размышлений модели
            <select v-model="params.reasoning_effort">
              <option value="">авто (решает модель)</option>
              <option value="disable">выключены</option>
              <option value="low">низкие</option>
              <option value="medium">средние</option>
              <option value="high">высокие</option>
            </select>
          </label>
          <label class="check"><input type="checkbox" v-model="params.file_reasoning" /> 📎 Включать рассуждения при работе с файлами (если выше «авто» — Gemini местами не думает над файлами сам)</label>
          <p class="muted" style="margin:2px 0">Размышления видны live в чате (блок 💭), в ответ не входят. Учтите: при малом Max tokens длинные размышления могут «съесть» лимит ответа. <b>При включённом Zero-Censorship авто-рассуждения над файлами НЕ применяются</b> — у Gemini режим размышлений добавляет свою цензуру. Нужны рассуждения и свобода вместе — выберите уровень вручную выше (осознанно).</p>

          <template v-if="isAdmin">
            <div class="hr"></div>
            <h3>Загрузка чата</h3>
            <label>Сколько сообщений подгружать (на открытии и за раз при скролле вверх)
              <input type="number" min="10" max="400" step="10" v-model.number="messagePreload" @change="saveUiPrefs" />
            </label>
            <p class="muted" style="margin:2px 0">Меньше — быстрее открываются длинные чаты; больше — сразу видно больше истории. Настройка общая (задаёт админ).</p>
          </template>

          <div class="hr"></div>
          <h3>Пресеты</h3>
          <div class="row"><input v-model="presetName" placeholder="имя пресета" />
            <button class="btn-primary" @click="savePreset">Сохранить</button></div>
          <label v-if="isAdmin && presetsPersonal()" class="check"><input type="checkbox" v-model="presetShared" /> Общий для всех (иначе — только ваш)</label>
          <p v-if="presetsPersonal()" class="muted" style="margin:4px 0">👤 — ваш пресет по умолчанию: применяется при запуске у вас. ⭐ — общий по умолчанию: у тех, кто свой не выбрал{{ isAdmin ? ' (задаёте вы, только из общих)' : '' }}.</p>
          <p v-else class="muted" style="margin:4px 0">⭐ — пресет по умолчанию (применяется при запуске).</p>
          <label v-if="sessionId && !sharedView" class="chat-preset">💬 Пресет этого чата
            <select :value="sessionPresetId || ''" @change="setChatPreset($event.target.value)">
              <option value="">— обычный ({{ presetsPersonal() ? '👤 или ⭐' : '⭐' }}) —</option>
              <option v-for="p in presets" :key="p.id" :value="p.id">{{ p.name }}</option>
              <option v-if="sessionPreset && !presets.some((p) => p.id === sessionPreset.id)" :value="sessionPreset.id">{{ sessionPreset.name }} (прежнего владельца)</option>
            </select>
          </label>
          <p v-if="sessionId && sharedView && sessionPreset" class="muted" style="margin:6px 0">💬 В этом чате — пресет владельца «{{ sessionPreset.name }}»: он применяется и у вас.</p>
          <p v-if="sessionId && !sharedView" class="muted" style="margin:2px 0 6px">Открываете этот чат — применяется выбранный пресет; в других чатах — обычный.</p>
          <!-- Пресет (2.23.1): имя — своей строкой во всю ширину, под ним метки
               слева и кнопки одной полосой справа. Раньше пять кнопок не влезали
               рядом с именем и разъезжались как попало. -->
          <div class="preset-row" v-for="p in presets" :key="p.id"
            :class="{ 'is-start': activePresetId() === p.id }">
            <!-- Имя и метки состояния — одной строкой во всю ширину (2.24.1):
                 внизу слева их было до трёх, и они складывались столбиком
                 рядом с кнопками, растягивая карточку. -->
            <div class="preset-head">
              <span class="preset-name">{{ p.name }}</span>
              <span v-if="sessionId && sessionPresetId === p.id" class="tag tag-on" title="Пресет этого чата">💬 этот чат</span>
              <span v-if="p.my_default" class="tag tag-on" title="Ваш пресет при запуске">👤 мой</span>
              <span v-if="p.is_default" class="tag tag-on" :title="presetsPersonal() ? 'Общий при запуске — у тех, кто свой не выбрал' : 'При запуске'">⭐ {{ presetsPersonal() ? 'для всех' : 'при запуске' }}</span>
            </div>
            <div class="preset-bottom">
            <div class="preset-meta">
              <span v-if="presetsPersonal()" class="preset-kind">{{ p.shared ? 'общий' : 'личный' }}</span>
            </div>
            <div class="preset-actions">
              <button class="pa-apply" @click="applyPreset(p)">Применить</button>
              <button v-if="presetsPersonal()" class="pa-icon" @click="toggleMyDefaultPreset(p)" :class="{ 'btn-primary': p.my_default }"
                :title="p.my_default ? 'Снять: при запуске будет общий' : 'Мой при запуске'" :aria-label="p.my_default ? 'Снять мой пресет по умолчанию' : 'Сделать моим по умолчанию'">👤</button>
              <button v-if="!presetsPersonal() || (isAdmin && p.shared)" class="pa-icon" @click="setDefaultPreset(p)" :class="{ 'btn-primary': p.is_default }"
                :title="p.is_default ? 'Снять общий по умолчанию' : 'Общий при запуске (для всех, кто свой не выбрал)'" :aria-label="p.is_default ? 'Снять общий пресет по умолчанию' : 'Сделать общим по умолчанию'">⭐</button>
              <button v-if="isAdmin && presetsPersonal()" class="pa-icon" @click="togglePresetShared(p)"
                :title="p.shared ? 'Сделать личным (только для вас)' : 'Сделать общим (видят все)'" :aria-label="p.shared ? 'Сделать пресет личным' : 'Сделать пресет общим'">{{ p.shared ? '🔒' : '🌐' }}</button>
              <button v-if="p.can_edit" class="pa-icon btn-danger" @click="deletePreset(p)" :title="'Удалить'" :aria-label="'Удалить пресет ' + p.name">🗑</button>
            </div>
            </div>
          </div>
        </div>

        <!-- ВКЛАДКА: Подключение -->
        <div v-if="drawerTab==='connection'" id="drawer-panel-connection" role="tabpanel" aria-labelledby="drawer-tab-connection">
          <h3>Подключение к LiteLLM</h3>
          <p class="muted">Обработка идёт на сервере. Браузер в прокси не ходит.</p>
          <label class="check"><input type="checkbox" v-model="connection.use_proxy" /> Использовать LiteLLM-прокси</label>
          <label>Адрес прокси (Base URL)<input v-model="connection.base_url" placeholder="http://localhost:4000" /></label>
          <label>API ключ прокси (master key)<input v-model="connection.api_key" type="password" placeholder="sk-..." /></label>
          <label>Модель по умолчанию<input v-model="connection.default_model" placeholder="gpt-4o" /></label>
          <label>Модель для генерации артов (необязательно)<input v-model="connection.image_model" placeholder="например imagen-4 / nano-banana" /></label>
          <label class="check"><input type="checkbox" v-model="connection.image_via_chat" /> Арт через чат (nano-banana: модель «видит» аватары и фото из чата). Иначе — image_generation (imagen).</label>
          <div class="hr"></div>
          <h3>Аккаунты Google</h3>
          <p class="muted">Переключение одним нажатием — здесь или в меню ⋮. Префикс аккаунта (например <code>acc2/</code>) дописывается ко всем запросам; в config.yaml LiteLLM ему соответствует шаблон <code>acc2/*</code> со своим ключом. Псевдонимы, которые не совпадают с именем модели в Vertex (модель артов, эмбеддингов, «…-priority»), нужно добавить и для этого аккаунта отдельной строкой <code>acc2/псевдоним</code>.</p>
          <div v-for="(a, i) in connection.accounts" :key="'acc-edit' + i" class="acc-row" :class="{ 'is-active': i === activeAccountIndex() }">
            <label class="check acc-pick"><input type="radio" name="active-account" :checked="i === activeAccountIndex()" @change="switchAccount(i)" :aria-label="'Активный: ' + a.name" /></label>
            <input v-model="a.name" :placeholder="i === 0 ? 'Основной' : 'Название'" class="acc-name" :aria-label="'Название аккаунта ' + (i + 1)" />
            <input v-model="a.prefix" :disabled="i === 0" :placeholder="i === 0 ? '—' : 'acc2/'" :title="i === 0 ? 'Основной аккаунт — без префикса' : 'Префикс моделей в LiteLLM'" class="acc-prefix" :aria-label="'Префикс аккаунта ' + (i + 1)" />
            <button v-if="i > 0" class="btn-danger" @click="removeAccount(i)" :aria-label="'Удалить аккаунт ' + a.name">🗑</button>
          </div>
          <div class="row"><button @click="addAccount">+ Аккаунт</button></div>
          <div class="hr"></div>
          <!-- Озвучка ElevenLabs для Veo Studio (2.37.0): ключи и голоса — здесь,
               без .env и перезапуска. Ключ после сохранения не показывается. -->
          <h3>🎙 Озвучка ElevenLabs (Veo Studio)</h3>
          <p class="muted">Ключи API ElevenLabs — можно несколько: кончились символы на одном — отметьте другой. Ключ хранится на сервере и в браузер не возвращается (видно только «…ab12»). Голоса — кто чем говорит: модель студии видит этот список и описания, размечает реплики аудио-тегами (<code>[whispers]</code>, <code>[laughs]</code>, <code>[sighs]</code>…; в Eleven v4 — ещё и звуки вроде <code>[door slams]</code> и режиссура <code>[said angrily]</code>) и озвучивает.</p>
          <div v-if="voiceCfg">
            <div v-for="(k, i) in voiceCfg.keys" :key="'vk' + i" class="acc-row" :class="{ 'is-active': i === voiceCfg.active }">
              <label class="check acc-pick"><input type="radio" name="el-key" :checked="i === voiceCfg.active" @change="voiceCfg.active = i" :aria-label="'Активный ключ ' + (k.name || i + 1)" /></label>
              <input v-model="k.name" placeholder="Название" class="acc-name" :aria-label="'Название ключа ' + (i + 1)" />
              <input v-model="k.key" type="password" autocomplete="off" :placeholder="k.hint ? k.hint + ' (сохранён; пусто — оставить)' : 'ключ xi-api-key'" class="acc-prefix" :aria-label="'Ключ ' + (i + 1)" />
              <button class="btn-danger" @click="removeVoiceKey(i)" :aria-label="'Удалить ключ ' + (k.name || i + 1)">🗑</button>
            </div>
            <div class="row"><button @click="voiceCfg.keys.push({ name: 'Ключ ' + (voiceCfg.keys.length + 1), key: '' })">+ Ключ</button></div>
            <label>Модель озвучки
              <select :value="voiceCustom || !voiceCfg.models.includes(voiceCfg.model) ? '__custom' : voiceCfg.model"
                      @change="voiceCustom = $event.target.value === '__custom'; if (!voiceCustom) voiceCfg.model = $event.target.value">
                <option v-for="m in voiceCfg.models" :key="m" :value="m">{{ voiceModelLabel(m) }}</option>
                <option value="__custom">Своя модель (ID)…</option>
              </select></label>
            <input v-if="voiceCustom || !voiceCfg.models.includes(voiceCfg.model)" v-model.trim="voiceCfg.model"
                   placeholder="ID модели ElevenLabs, например eleven_v4_preview" aria-label="Своя модель озвучки" />
            <p class="field-hint">Готовый голос любой модели проходит мастеринг ffmpeg: срез гула, мягкая компрессия,
              выравнивание громкости по фразам, итог −16 LUFS.</p>
            <h4>Голоса</h4>
            <div v-for="(v, i) in voiceCfg.voices" :key="'vv' + i" class="voice-row">
              <input v-model="v.name" placeholder="Кто (Джеми, рассказчик…)" :aria-label="'Кто говорит, голос ' + (i + 1)" />
              <input v-model="v.voice_id" list="el-voices" placeholder="voice_id" :aria-label="'voice_id ' + (i + 1)" />
              <input v-model="v.description" placeholder="Описание: тембр, возраст, манера" class="voice-desc" :aria-label="'Описание голоса ' + (i + 1)" />
              <button class="btn-danger" @click="voiceCfg.voices.splice(i, 1)" :aria-label="'Удалить голос ' + (v.name || i + 1)">🗑</button>
            </div>
            <datalist id="el-voices"><option v-for="rv in remoteVoices" :key="rv.voice_id" :value="rv.voice_id">{{ rv.name }} — {{ rv.description }}</option></datalist>
            <div class="row" style="gap:6px; flex-wrap:wrap">
              <button @click="voiceCfg.voices.push({ name: '', voice_id: '', description: '' })">+ Голос</button>
              <button @click="loadRemoteVoices" :disabled="!voiceCfg.keys.length">Загрузить голоса из ElevenLabs</button>
              <button class="btn-primary" @click="saveVoiceCfg">Сохранить озвучку</button>
            </div>
            <p v-if="remoteVoices.length" class="muted gcp-small">Загружено голосов: {{ remoteVoices.length }} — выбирайте в поле voice_id.</p>
          </div>
          <div v-else class="row"><button @click="loadVoiceCfg">Открыть настройки озвучки</button></div>
          <div class="hr"></div>
          <!-- 2.41.0: какая модель (и аккаунт — префиксом в имени) делает каждую работу.
               Сохраняется в базе и действует со следующего запроса — без перезапуска. -->
          <h3>🧭 Маршрутизация задач</h3>
          <p class="muted">Имя модели — как в прокси. С префиксом аккаунта (например <code>{{ secondPrefix() || 'префикс/' }}veo-3.1-fast-generate-001</code>)
            работа идёт на тот аккаунт, без префикса — на основной (первый). <code>@chat</code> — текущая модель чата
            (на активном аккаунте). Пусто — по умолчанию. Можно вписать любую модель, даже если прокси её не показывает.</p>
          <div class="row" style="gap:6px; flex-wrap:wrap; margin-bottom:6px">
            <button @click="refreshModels" :disabled="modelsLoading">{{ modelsLoading ? '⏳ Загружаю…' : '🔄 Обновить список моделей' }}</button>
            <span v-if="models.length" class="muted gcp-small">моделей в прокси: {{ models.length }}</span>
          </div>
          <datalist id="routing-models"><option v-for="m in routingModels()" :key="m" :value="m"></option></datalist>
          <template v-if="connection.routing">
            <label v-for="r in routingRoles" :key="r.key">{{ r.label }}
              <input v-model.trim="connection.routing[r.key]" list="routing-models" :placeholder="r.ph" @change="saveConnection"
                     :aria-label="r.label" /></label>
          </template>
          <p class="field-hint">Лимит секунд Veo на один ответ — «Генерация» → «Veo Studio».</p>
          <label>Chrome / Chromium для печати PDF (пусто — найти самому)
            <input v-model.trim="connection.pdf_chrome" placeholder="/usr/bin/chromium" @change="saveConnection" /></label>
          <div class="hr"></div>
          <!-- 2.41.0: хранилище Media Vault и как модели получают файлы. -->
          <h3>🗄 Media Vault (видео и длинное аудио)</h3>
          <div v-if="vaultCfg">
            <p class="muted">Файлы Vault загружаются в один бакет. Модели аккаунта-владельца читают их по <code>gs://</code>,
              моделям других аккаунтов в режиме «авто» уходит временная подписанная https-ссылка (и повтор ссылкой,
              если Google ответил 403).</p>
            <label>Бакет <input v-model.trim="vaultCfg.bucket" placeholder="имя бакета (без gs://)" /></label>
            <label>Чей это бакет (аккаунт)
              <select v-model="vaultCfg.owner_prefix">
                <option v-for="a in (connection.accounts || [])" :key="'vo' + a.prefix" :value="a.prefix">{{ a.name }}{{ a.prefix ? ' (' + a.prefix + ')' : '' }}</option>
              </select></label>
            <label>Вход Google для бакета — путь к файлу (вход gcloud или ключ сервисного аккаунта; пусто — вход сервера)
              <input v-model.trim="vaultCfg.creds_path" placeholder="/root/.config/gcloud/application_default_credentials.json" /></label>
            <label>…или вставьте ключ сервисного аккаунта (JSON)
              <textarea v-model="vaultJson" rows="3" spellcheck="false" autocomplete="off"
                        :placeholder="vaultCfg.creds_json_set ? 'Ключ сохранён (' + (vaultCfg.service_account || 'сервисный аккаунт') + '). Пусто — оставить.' : '{ &quot;type&quot;: &quot;service_account&quot;, … }'"></textarea></label>
            <label v-if="vaultCfg.creds_json_set" class="check"><input type="checkbox" v-model="vaultClearJson" /> Удалить сохранённый ключ</label>
            <label>Как модели получают файлы
              <select v-model="vaultCfg.delivery">
                <option value="auto">Авто — gs:// своим, подписанная ссылка — моделям других аккаунтов</option>
                <option value="gs">Всегда gs://</option>
                <option value="signed">Всегда подписанная https-ссылка</option>
              </select></label>
            <label>Публичный адрес TaleEngine (для ссылок без ключа сервисного аккаунта)
              <input v-model.trim="vaultCfg.public_url" placeholder="https://chat.example.com" /></label>
            <label>Срок ссылки, секунд <input type="number" min="300" max="604800" step="300" v-model.number="vaultCfg.link_ttl" /></label>
            <p class="field-hint">Подпись ссылок: {{ vaultCfg.signing === 'gcs' ? 'GCS (ключ сервисного аккаунта ' + vaultCfg.service_account + ')'
              : vaultCfg.signing === 'link' ? 'ссылка TaleEngine через публичный адрес' : 'нечем — модели других аккаунтов получат только gs://' }}</p>
            <div class="row"><button class="btn-primary" @click="saveVaultCfg">Сохранить Vault</button></div>
          </div>
          <div v-else class="row"><button @click="loadVaultCfg">Открыть настройки Vault</button></div>
          <div class="hr"></div>
          <h3>Запасная модель</h3>
          <p class="muted">Если основная модель не ответила (ошибка провайдера, пустой ответ) — ход можно повторить запасной: автоматически или кнопкой «⚡ запасной моделью» в баннере ошибки.</p>
          <label>Запасная модель (пусто = выключено)
            <input v-model="connection.fallback_model" list="models-list" placeholder="например gemini-2.5-flash" />
          </label>
          <label class="check"><input type="checkbox" v-model="connection.auto_fallback" /> Автоматически отвечать запасной моделью при сбое основной</label>
          <div class="hr"></div>
          <h3>Модели памяти Horae</h3>
          <p class="muted">Сводка сюжета и факты считаются фоном после ходов. Быстрая дешёвая модель справляется с этим не хуже основной.</p>
          <!-- У каждого поля — своя однострочная подсказка прямо под ним, а не
               общий абзац сверху: «что будет, если оставить пустым» решается у
               конкретного поля, и искать ответ выше по панели никто не станет. -->
          <label>Сколько ждать ответа модели, секунд
            <input type="number" min="0" step="30" v-model.number="connection.model_wait" aria-describedby="conn-wait-hint" />
            <span id="conn-wait-hint" class="field-hint">0 — не обрывать: думающие модели (Carbon, Pro с рассуждениями) молчат
              и по несколько минут — ждём, пока ответят (не дольше 30 минут на ход; «Стоп» работает всегда).
              Число — сколько можно ждать начала ответа и молчать посреди него.</span>
          </label>
          <label>Быстрая модель для сводки и фактов
            <input v-model="connection.summary_model" list="models-list" placeholder="например gemini-2.5-flash"
                   aria-describedby="conn-summary-hint" />
            <span id="conn-summary-hint" class="field-hint">Пусто — сводку и факты считает модель по умолчанию.</span>
          </label>
          <label>Модель эмбеддингов (необязательно)
            <input v-model="connection.embedding_model" placeholder="например text-embedding-3-small / gemini-embedding-001"
                   aria-describedby="conn-embed-hint" />
            <span id="conn-embed-hint" class="field-hint">Пусто — факты подбираются по совпадению слов; с моделью — по смыслу.</span>
          </label>
          <div class="row">
            <button class="btn-primary" @click="testConnection">Проверить и загрузить модели</button>
            <button @click="saveConnection">Сохранить</button>
          </div>
          <p v-if="connStatus" :class="connOk === true ? 'status-ok' : (connOk === false ? 'status-err' : 'muted')">{{ connStatus }}</p>
          <div v-if="models.length"><div class="hr"></div><b>Доступные модели:</b>
            <div class="card" style="max-height:180px; overflow:auto">
              <div v-for="m in models" :key="m" class="row-between">
                <span>{{ m }}</span><button @click="params.model = m">выбрать</button></div>
            </div>
          </div>
        </div>

        <!-- ВКЛАДКА: Персонаж -->
        <div v-if="drawerTab==='character'" id="drawer-panel-character" role="tabpanel" aria-labelledby="drawer-tab-character">
          <h3>Редактор персонажа</h3>
          <div v-if="charEdit">
            <p class="muted" style="margin:0 0 8px">Изменения сохраняются автоматически при выходе из поля.</p>
            <label>Имя<input v-model="charEdit.name" placeholder="Имя персонажа" @change="saveCharacter" /></label>
            <label>Аватар</label>
            <!-- Аватар крупно, кнопки — одна полоса одинаковых (2.26.1). Раньше
                 картинка 48 px терялась, а «Оригинал» был ссылкой в две строки
                 и «убрать» — красным текстом: три вида на три кнопки. -->
            <div class="avatar-edit">
              <img v-if="charEdit.avatar_path" :src="imgSrc(charEdit.avatar_path)" class="avatar-edit-img" alt="Аватар персонажа" />
              <div v-else class="avatar-edit-img avatar-edit-empty" aria-hidden="true">{{ (charEdit.name || '?').trim().charAt(0).toUpperCase() || '?' }}</div>
              <div class="avatar-edit-actions">
                <label class="btn">{{ charEdit.avatar_path ? '🖼 Заменить' : '🖼 Загрузить' }}
                  <input type="file" accept="image/*" class="file-input" @change="onAvatarFile"
                         aria-label="Загрузить аватар персонажа" />
                </label>
                <!-- В списках аватар — сжатая копия; исходный файл хранится как был
                     и скачивается здесь (2.17.0). -->
                <a v-if="origImgUrl(charEdit.avatar_path)" class="btn"
                   :href="origImgUrl(charEdit.avatar_path, (charEdit.name || 'персонаж') + ' — аватар')"
                   download title="Скачать аватар в исходном качестве">⬇ Оригинал</a>
                <button v-if="charEdit.avatar_path" class="btn avatar-edit-remove" @click="charEdit.avatar_path=''; saveCharacter()"
                        title="Убрать аватар">✕ Убрать</button>
              </div>
            </div>
            <label>Описание
              <textarea rows="4" v-model="charEdit.description" @change="saveCharacter" data-first-field
                        placeholder="Кто это: внешность, происхождение, ключевые факты биографии"></textarea></label>
            <label>Характер (personality)
              <textarea rows="3" v-model="charEdit.personality" @change="saveCharacter"
                        placeholder="Черты характера, манера речи, привычки, страхи и желания"></textarea></label>
            <label>Сценарий
              <textarea rows="3" v-model="charEdit.scenario" @change="saveCharacter"
                        placeholder="Сеттинг и текущая ситуация: где происходит действие, что вокруг"></textarea></label>
            <label>Первое сообщение
              <textarea rows="4" v-model="charEdit.first_message" @change="saveCharacter"
                        placeholder="Реплика, с которой персонаж начинает каждый новый чат"></textarea></label>
            <label>Системный промпт
              <textarea rows="4" v-model="charEdit.system_prompt" @change="saveCharacter"
                        placeholder="Прямые инструкции модели: стиль ответов, ограничения, формат"></textarea></label>
            <label>Примеры реплик (держат «голос» персонажа)
              <textarea rows="3" v-model="charEdit.mes_example" @change="saveCharacter"
                        placeholder="Образцы того, как персонаж говорит (диалоги-примеры). Модель подстроит стиль под них."></textarea></label>
            <label>Инструкции перед ответом (Post-History / «джейлбрейк»)
              <textarea rows="3" v-model="charEdit.post_history_instructions" @change="saveCharacter"
                        placeholder="Переинъектируются в САМЫЙ конец контекста, прямо перед ответом — сильнее всего держат характер и правила в длинных чатах."></textarea></label>
            <p class="muted" style="margin:-4px 0 10px">💡 «Инструкции перед ответом» — самая мощная позиция: то, что персонаж обязан соблюдать всегда. Подхватываются и из карточек SillyTavern.</p>
            <label>Модель персонажа (необязательно)
              <input v-model="charEdit.model" placeholder="пусто — модель из настроек генерации" @change="saveCharacter" /></label>
            <!-- 2.39.0: голос персонажа. Ключи ElevenLabs — во вкладке «Подключение»;
                 здесь — чем и как говорит именно этот персонаж. -->
            <section class="voice-card" v-if="charVoice()" aria-labelledby="char-voice-h">
              <h4 id="char-voice-h">🎙 Голос персонажа (ElevenLabs)</h4>
              <p class="muted">Ключ и аккаунт — во вкладке «Подключение». Здесь — голос, манера и подача этого персонажа:
                кнопка 🔊 у его реплик озвучивает их этим голосом.</p>
              <div class="voice-pick">
                <input v-model="voiceSearch" placeholder="🔎 Поиск голоса аккаунта…" @focus="ensureVoices()"
                       aria-label="Поиск голоса по имени и описанию" />
                <button @click="ensureVoices(true)" title="Обновить список голосов" aria-label="Обновить список голосов">↻</button>
              </div>
              <select :value="charEdit.voice.voice_id" @focus="ensureVoices()" @change="pickCharVoice($event.target.value)"
                      aria-label="Голос из аккаунта ElevenLabs">
                <option value="">— выберите голос —</option>
                <option v-if="charEdit.voice.voice_id && !(elVoices || []).some((v) => v.voice_id === charEdit.voice.voice_id)"
                        :value="charEdit.voice.voice_id">{{ charEdit.voice.voice_name || charEdit.voice.voice_id }} (указан вручную)</option>
                <option v-for="v in filteredVoices()" :key="v.voice_id" :value="v.voice_id">{{ v.name }}{{ v.description ? ' — ' + v.description : '' }}</option>
              </select>
              <p v-if="elVoicesErr" class="field-hint">{{ elVoicesErr }}</p>
              <div class="voice-pick">
                <input v-model.trim="charEdit.voice.voice_id" placeholder="Voice ID вручную" @change="manualVoiceId"
                       aria-label="Voice ID вручную" />
                <input v-model="charEdit.voice.voice_name" placeholder="Название голоса" @change="saveCharacter"
                       aria-label="Название голоса" />
              </div>
              <audio v-if="voicePreviewUrl()" :src="voicePreviewUrl()" controls preload="none" class="voice-preview"
                     aria-label="Образец голоса из ElevenLabs (бесплатно)"></audio>
              <label>Характер и манера речи персонажа
                <textarea rows="3" v-model="charEdit.voice.voice_description" @change="saveCharacter"
                          placeholder="Возраст, тембр, темп, привычки: «хрипловатый, усталый, говорит медленно, с ленивой усмешкой»"></textarea></label>
              <!-- Метки голоса из библиотеки ElevenLabs — только для справки: актёрскую задачу выше они не трогают. -->
              <p v-if="charEdit.voice.library_labels" class="field-hint voice-labels">Метки голоса в ElevenLabs: {{ charEdit.voice.library_labels }}</p>
              <p class="field-hint">Модель озвучки — <b>{{ voiceModelLabel(elModelNow()) }}</b> («Подключение» → «Озвучка ElevenLabs»).
                Ниже — только то, что эта модель понимает.</p>
              <label>Стабильность <span class="range-val">{{ charEdit.voice.voice_settings.stability.toFixed(2) }}</span>
                <input type="range" min="0" max="1" :step="elFamily() === 'v3' ? 0.5 : 0.01" v-model.number="charEdit.voice.voice_settings.stability" @change="saveCharacter" /></label>
              <p class="field-hint">{{ elFamily() === 'v3' ? 'У v3 три ступени: 0 — творчески, 0.5 — естественно, 1 — ровно.' : 'Меньше — живее и эмоциональнее (Creative), больше — ровнее и предсказуемее (Robust).' }}</p>
              <label>Сходство с голосом <span class="range-val">{{ charEdit.voice.voice_settings.similarity_boost.toFixed(2) }}</span>
                <input type="range" min="0" max="1" step="0.01" v-model.number="charEdit.voice.voice_settings.similarity_boost" @change="saveCharacter" /></label>
              <template v-if="elFamily() === 'v4'">
                <label>Clone Strength <span class="range-val">{{ charEdit.voice.voice_settings.clone_strength.toFixed(2) }}</span>
                  <input type="range" min="0" max="1" step="0.01" v-model.number="charEdit.voice.voice_settings.clone_strength" @change="saveCharacter" /></label>
                <p class="field-hint">Только для профессиональных клонов голоса, обученных под v4. Обычно 0 — тогда в запрос не уходит.</p>
              </template>
              <template v-if="elFamily() === 'v2'">
                <label>Преувеличение стиля <span class="range-val">{{ charEdit.voice.voice_settings.style.toFixed(2) }}</span>
                  <input type="range" min="0" max="1" step="0.01" v-model.number="charEdit.voice.voice_settings.style" @change="saveCharacter" /></label>
                <label class="check"><input type="checkbox" v-model="charEdit.voice.voice_settings.use_speaker_boost" @change="saveCharacter" />
                  Усиление сходства (Speaker Boost)</label>
              </template>
              <div class="voice-pick">
                <label class="voice-half">Язык
                  <select v-model="charEdit.voice.language_code" @change="saveCharacter" :disabled="elModelNow().startsWith('eleven_multilingual_v2')">
                    <option v-for="l in voiceLangs" :key="l[0]" :value="l[0]">{{ l[1] }}</option>
                  </select></label>
                <label class="voice-half">Нормализация текста
                  <select v-model="charEdit.voice.apply_text_normalization" @change="saveCharacter">
                    <option value="auto">авто</option><option value="on">всегда (числа, даты словами)</option><option value="off">выключена</option>
                  </select></label>
              </div>
              <label class="check"><input type="checkbox" v-model="charEdit.voice.voice_actions" @change="saveCharacter" />
                <span>Озвучивать описания действий в *звёздочках* (весь текст действий; убираются только звёздочки)</span></label>
              <label class="check"><input type="checkbox" v-model="charEdit.voice.directing_enabled" @change="saveCharacter" />
                <span>Умная эмоциональная режиссура (v3/v4): перед озвучкой модель режиссуры добавит 1–2 мягкие
                подсказки на абзац — <code>[warmly]</code>, <code>[soft, quiet tone]</code>, паузы — не меняя и не выкидывая ни слова</span></label>
              <div class="row voice-test">
                <button @click="testCharVoice" :disabled="(voiceTest.busy && voiceTest.cid === charEdit.id) || !charEdit.voice.voice_id">
                  {{ voiceTest.busy && voiceTest.cid === charEdit.id ? '⏳ Записываю…' : '▶ Прослушать тестовую фразу' }}</button>
              </div>
              <div v-if="voiceTest.audio && voiceTest.cid === charEdit.id" class="voice-test-out">
                <audio ref="voiceTestAudio" :src="voiceTest.audio" controls aria-label="Тестовая фраза"></audio>
                <div class="muted">«{{ voiceTest.script }}»</div>
              </div>
            </section>
            <button class="btn-primary" @click="saveCharacter">💾 Сохранить сейчас</button>
          </div>
          <p v-else class="muted">Выберите персонажа слева.</p>
        </div>

        <!-- ВКЛАДКА: Память — панель Хроники (frontend/horae.js) и два раздела
             app.js в её слотах: «Сжатие истории» (чем сжимать, окно,
             мастер-снимок) и «Лорбук» (записи памяти). Персонаж — только у
             личного чата: у группы и чужого чата профиля персонажа нет, и
             уровень «Персонаж» в настройках Хроники выключен. -->
        <div v-if="drawerTab==='memory'" id="drawer-panel-memory" role="tabpanel" aria-labelledby="drawer-tab-memory">
          <horae-panel :session-id="sessionId" :tick="horaeTick"
                       :extra-tabs="memoryExtraTabs" :request="memoryTabReq"
                       :character-id="currentIsGroup || sharedView ? null : ((currentSession && currentSession.character_id) || selectedCharacterId)">
            <template #compress>
              <fieldset class="mem-engine">
                <legend>Чем сжимать старую историю</legend>
                <label class="check"><input type="radio" name="mem-engine" value="snapshot"
                       :checked="memoryEngine === 'snapshot'" :disabled="memoryEngineLocked"
                       @change="setMemoryEngine('snapshot')" />
                  <span><b>Мастер-снимок</b> — рекомендуется. Подробный пересказ старой части чата:
                    хроника, персонажи, факты и лор, списки.</span></label>
                <label class="check"><input type="radio" name="mem-engine" value="horae"
                       :checked="memoryEngine === 'horae'" :disabled="!isAdmin"
                       @change="setMemoryEngine('horae')" />
                  <span><b>Свёртки Хроники</b> — короткие свёртки событий в ленте Хроники, как в плагине
                    Horae. Пороги — «Настройки» → «Авто-свёртка хронологии».</span></label>
                <label class="check"><input type="radio" name="mem-engine" value="off"
                       :checked="memoryEngine === 'off'" :disabled="memoryEngineLocked"
                       @change="setMemoryEngine('off')" />
                  <span><b>Не сжимать</b> — собранный снимок остаётся, но больше не обновляется.</span></label>
              </fieldset>
              <p class="muted" style="margin:2px 0 10px">Обновляется что-то одно — за одну переписку вы не
                платите дважды. Что уже сжато, остаётся в ходе без повторов: снимок несёт историю до своей
                отметки, свёртки Хроники — после неё. Обновление снимка или свёртка — <b>отдельный платный
                запрос</b> (📊: <code>summary</code>, <code>horae</code>).</p>
              <p v-if="!isAdmin" class="field-hint">Свёртки Хроники для всех чатов включает администратор;
                для своего чата — «Настройки» → уровень «Чат» → «Авто-свёртка хронологии».</p>
              <p v-if="chatEngineNote" class="field-hint mem-engine-note">{{ chatEngineNote }}</p>
              <label v-if="memoryEngine === 'snapshot'">Как часто обновлять снимок
                <select v-model.number="summaryEvery" @change="saveUiPrefs">
                  <option :value="6">каждые 6 сообщений (точнее, дороже)</option>
                  <option :value="10">каждые 10 сообщений (по умолчанию)</option>
                  <option :value="20">каждые 20 сообщений (экономно)</option>
                </select>
              </label>
              <label v-if="memoryEngine === 'snapshot'" class="check"><input type="checkbox" v-model="horaeFacts" @change="saveUiPrefs" />
                🧩 Факты: вместе со снимком ИИ выписывает из переписки отдельные факты (имена, обещания,
                предметы), а на каждом ходу в контекст попадают только те, что связаны с вашей репликой.</label>
              <label>Активное окно (сколько последних сообщений модель видит дословно) <span class="range-val">{{ memoryWindow ? memoryWindow + ' сообщ.' : 'вся история' }}</span>
                <input type="number" min="0" max="1000" step="1" inputmode="numeric"
                       :value="memoryWindow"
                       @change="setMemoryWindow(numFromInput($event, 1000, memoryWindow))" /></label>
              <div class="row" style="gap:6px; margin:-4px 0 6px; flex-wrap:wrap">
                <button v-for="p in [[20,'20'],[50,'50'],[80,'80'],[150,'150'],[0,'вся история']]" :key="'win' + p[0]"
                        :class="memoryWindow === p[0] ? 'btn-primary' : ''"
                        :aria-pressed="memoryWindow === p[0] ? 'true' : 'false'"
                        @click="setMemoryWindow(p[0])">{{ p[1] }}</button>
              </div>
              <p class="muted" style="margin:2px 0 10px">Всё старше окна модель получает сжатым — снимком
                или свёртками Хроники. Из окна уходит только то, что уже сжато: пока сжатие догоняет
                длинный чат, модель видит историю целиком.</p>

              <section v-if="sessionId" ref="memSection" class="card mem-master" aria-labelledby="mem-master-h">
                <!-- Пока сброс ждёт сервера (memPurging), выключены ВСЕ кнопки блока:
                     запуск, остановка, экспорт и перечитка статуса наперегонки со
                     сбросом показали бы память, которой через миг не станет.
                     tabindex -1 у заголовка — чтобы было куда вернуть фокус, когда
                     кнопка под ним выключилась или исчезла (_memFocus). -->
                <div class="row-between"><h4 id="mem-master-h" ref="memHeading" tabindex="-1">🧠 Мастер-снимок этого чата</h4>
                  <button class="btn-icon" :disabled="memPurging" @click="loadMemStatus" aria-label="Обновить статус памяти">↻</button></div>
                <!-- «Старая схема» — только у непустого снимка: пакет из одних пустых
                     сообщений даёт запись с пустым текстом, is_structured("") на
                     сервере ложно, но пересобирать там нечего. Пробел между метками
                     Vue при сборке шаблона убирает — промежуток даёт CSS (.mem-status). -->
                <p v-if="chatEngine === 'horae'" class="field-hint mem-idle-note">Не обновляется: дальше историю этого
                  чата сжимают свёртки Хроники. Собранное снимком остаётся в ходе и несёт историю до своей отметки.</p>
                <p class="muted mem-status" v-if="memStatus && memStatus.snapshot.exists">
                  Снимок {{ fmtNum(memStatus.snapshot.tokens) }} / {{ fmtNum(memStatus.snapshot.budget) }} ток.
                  · учтено до #{{ memStatus.snapshot.covered_upto }}
                  · ждут сжатия {{ memStatus.backlog.pending }}
                  <span v-if="!memStatus.snapshot.structured && memStatus.snapshot.tokens" class="tag">старая схема — пересоберите</span>
                  <span v-if="memStatus.snapshot.over_budget" class="tag">больше бюджета</span></p>
                <p class="muted" v-else-if="memStatus">Снимка нет: окно пропускает историю целиком.
                  Ждут сжатия {{ memStatus.backlog.pending }}.</p>
                <p class="muted" v-else>{{ memBusy ? 'Загружаю статус памяти…' : 'Статус памяти недоступен.' }}</p>
                <!-- Сбой ежеходного обновления и предупреждения снимка/задания.
                     Сбой — цветом предупреждения: память стоит, пока его не
                     исправят; предупреждения — серым, как подсказки полей. -->
                <p v-if="memLastError" class="muted mem-failed">{{ memLastError }}</p>
                <ul v-if="memWarnings.length" class="mem-warnings">
                  <li v-for="(w, i) in memWarnings" :key="'mw' + i" class="field-hint">{{ w }}</li>
                </ul>
                <!-- Буфер пересборки без задания. manual — ручную «Пересобрать»
                     прервали (остановка, ошибка, перезапуск сервера): продолжаем с
                     места. Не manual — старую сводку (до 2.4.0) сервер переводит в
                     новую схему сам, ежеходными проходами: «прервана» тут неправда.
                     И «Продолжить» тут не к месту: буфера может ещё не быть
                     (указатель 0), и кнопка молча начала бы пересборку всего чата.
                     Доделать сразу умеет «Догнать» — сколько это, видно по «ждут
                     сжатия» в строке выше. -->
                <p class="muted" v-if="memStatus && memStatus.staging && !memJobActive">
                  <template v-if="memStatus.staging.manual">Пересборка прервана на #{{ memStatus.staging.last_message_id }}.
                    <button class="btn-primary" :disabled="memBusy || memPurging" @click="startMemJob('rebuild', true)">Продолжить</button></template>
                  <template v-else>Старая сводка переводится в новую схему<template v-if="memStatus.staging.last_message_id">: готово до #{{ memStatus.staging.last_message_id }}</template>.<template v-if="memStatus.backlog.pending"> «Догнать» доделает это сразу.</template></template></p>
                <!-- Прогресс не только цветом: рядом с полосой строка сервера с
                     числами «Обработано 140/800 | Сжато до 4 200 токенов» и время
                     начала, под ней — номер пакета и фаза (спека §9). Живой регион
                     стоит в DOM всегда, а без задания пуст: регион, вставленный уже
                     с текстом, многие скринридеры пропускают, и первое «В очереди»
                     терялось. «Остановить» — вне региона, иначе подпись кнопки
                     зачитывалась бы с каждой строкой прогресса. -->
                <div class="mem-progress" :class="{ 'mem-idle': !memJobActive }">
                  <span v-if="memJobActive" class="upload-track"><span class="upload-fill"
                    :style="{ width: (memStatus.job.total ? Math.round(memStatus.job.processed / memStatus.job.total * 100) : 0) + '%' }"></span></span>
                  <div role="status" aria-live="polite"><template v-if="memJobActive">
                    <div class="muted">{{ memJobLine }}</div>
                    <div class="muted" v-if="memJobPhase">{{ memJobPhase }}</div>
                    <!-- Опрос третий раз подряд не дозвался сервера: полоса стоит не
                         потому, что пакет долгий, — говорим об этом прямо. -->
                    <div class="muted mem-offline" v-if="memPollFails >= 3">Нет связи с сервером, повторяю…</div>
                  </template></div>
                  <button v-if="memJobActive" ref="memStopBtn" class="btn-danger" :disabled="memPurging" @click="cancelMemJob">Остановить</button>
                </div>
                <p v-if="memStatus && memStatus.job && memStatus.job.status === 'error'" class="danger-text">⚠ {{ memStatus.job.error }}</p>
                <div class="row mem-actions">
                  <button class="btn-primary" :disabled="memBusy || memJobActive || !memStatus || memPurging" @click="startMemJob('rebuild')">Пересобрать с нуля</button>
                  <button :disabled="memBusy || memJobActive || !memStatus || !memStatus.backlog.pending || memPurging" @click="startMemJob('catchup')">Догнать</button>
                  <button :disabled="!memStatus || !memStatus.snapshot.exists || memPurging" @click="exportMemory">Экспорт .md</button>
                  <button class="btn-danger" :disabled="memBusy || memJobActive || !memStatus || memPurging" @click="purgeMemory">{{ memPurging ? 'Сбрасываю…' : 'Сбросить снимок и факты' }}</button>
                </div>
                <!-- Поля пишут значение по change, а не по вводу, через numFromInput:
                     стёртое поле или «2,5» не должны улететь на сервер (422).
                     setMemPref помечает ключ выбранным человеком: пока поле не
                     трогали, оно показывает умолчание сервера и в «ui» не пишется. -->
                <label>Размер пакета
                  <input type="number" min="1" max="200" step="1" inputmode="numeric"
                         :value="memoryBatch" aria-describedby="mem-batch-hint"
                         @change="setMemPref('memory_batch', numFromInput($event, 200, memoryBatch, 1))" />
                  <span id="mem-batch-hint" class="field-hint">Сообщений в одном запросе к модели сводки, 1–200. Больше — меньше запросов, но каждый тяжелее.</span></label>
                <label>Пауза между запросами, мс
                  <input type="number" min="0" max="60000" step="100" inputmode="numeric"
                         :value="memoryDelayMs" aria-describedby="mem-delay-hint"
                         @change="setMemPref('memory_delay_ms', numFromInput($event, 60000, memoryDelayMs))" />
                  <span id="mem-delay-hint" class="field-hint">0–60000. Пауза бережёт лимит запросов провайдера при длинной пересборке.</span></label>
                <!-- Потолок поля 40 000, хотя сервер примет и 200 000: снимок модель
                     переписывает ЦЕЛИКОМ в одном ответе, и бюджет выше лимита вывода
                     модели памяти обрывал бы каждое обновление. Какой лимит у
                     выбранной модели, сервер знает сам (max_snapshot_tokens). -->
                <label>Бюджет снимка, токенов
                  <input type="number" min="1000" max="40000" step="1000" inputmode="numeric"
                         :value="memorySnapshotTokens" aria-describedby="mem-snap-hint mem-snap-cap"
                         @change="setMemPref('memory_snapshot_tokens', numFromInput($event, 40000, memorySnapshotTokens, 1000))" />
                  <span id="mem-snap-hint" class="field-hint">1000–40000, не больше лимита вывода модели памяти. Столько снимок занимает в каждом ходе: больше — подробнее память, но дороже ход.</span>
                  <span v-if="memSnapCap" id="mem-snap-cap" class="field-hint">{{ memSnapCap }}</span></label>
                <!-- Монитор токенов: из чего складывается ход — системный промпт с
                     якорями, мастер-снимок с фактами и дословное окно. Числа стоят
                     в подписях, полоса лишь повторяет их цветом. -->
                <template v-if="memTiers">
                  <div class="ins-bar" aria-hidden="true">
                    <i v-for="r in memTierRows" :key="'mt' + r.cls" :class="r.cls" :style="{ width: r.pct + '%' }"></i>
                  </div>
                  <ul class="mem-tiers">
                    <li v-for="r in memTierRows" :key="'ml' + r.cls">
                      <span class="ins-dot" :class="r.cls" aria-hidden="true"></span>
                      <span>{{ r.label }} — {{ fmtNum(r.tokens) }}</span></li>
                  </ul>
                  <p class="muted mem-tier-note">Итого {{ fmtNum(memTiers.total) }} ток.<br>
                    из бюджета хода {{ fmtNum(memTiers.budget) }} ({{ Math.round(sharePct(memTiers.total, memTiers.budget)) }}%)<br>
                    из лимита модели {{ fmtNum(memTiers.model_limit || 1000000) }} ({{ Math.round(sharePct(memTiers.total, memTiers.model_limit || 1000000)) }}%)</p>
                </template>
                <!-- Блок виден только при открытом чате, поэтому «Откройте чат» тут
                     неправда: отчёт ещё считается или сервер его не собрал (группа
                     без участников, чат без персонажа). -->
                <p v-else-if="memTiersGroup" class="muted">В групповых чатах монитор уровней не считается: память собирается иначе, окна нет.</p>
                <p v-else-if="ctxBusy" class="muted">Считаю бюджет хода…</p>
                <p v-else-if="!ctxStats" class="muted">Бюджет хода недоступен: контекст этого чата не собирается.</p>
              </section>

            </template>
            <template #lore>
              <p class="muted">Лорбук — записи, которые вы ведёте сами. <b>always_on</b> — подмешивается в КАЖДЫЙ запрос (состояние, инвентарь, факты); иначе срабатывает по ключевым словам, как World Info. Области:
                <span class="scope-tag session">💬 этот чат</span> — только здесь,
                <span class="scope-tag character">🎭 персонаж</span> — во всех чатах с этим персонажем (из карточки),
                <span class="scope-tag global">🌐 все чаты</span> — в каждом разговоре, с любым персонажем.
                Здесь показаны записи, которые действуют в этом чате. При импорте чата из SillyTavern сюда попадает снимок состояния (💬, always_on).</p>
              <p v-if="horaeGlobalCount" class="field-hint">🌐 {{ horaeGlobalCount }} {{ plural(horaeGlobalCount, 'запись подмешивается', 'записи подмешиваются', 'записей подмешиваются') }}
                во все чаты. Если чат «вспоминает» то, чего в нём не было, — <template v-if="isAdmin">проверьте их и
                перенесите в нужный чат (✎ → «только этот чат»)</template><template v-else>попросите администратора
                проверить их: такие записи меняет только он</template>. Сведения о вас самих лучше хранить в разделе «Обо мне».</p>
              <div class="card">
                <input v-model="horaeEdit.title" placeholder="Заголовок" style="margin-bottom:6px" />
                <textarea v-model="horaeEdit.content" rows="3" placeholder="Содержимое" style="margin-bottom:6px"></textarea>
                <input v-model="horaeEdit.keywords" placeholder="ключевые слова через запятую" style="margin-bottom:2px" />
                <p class="muted" style="margin:0 0 6px; font-size:12px">Срабатывают по слову целиком и его склонениям: <code>меч</code> поймает «мечи», «мечом», «мечами», а <code>король</code> — «короля», «королём». На другие слова с тем же началом (<code>кот</code> → «который», «котёл») <b>не</b> срабатывает. Нужно шире — поставьте звёздочку: <code>замк*</code> поймает «замка», «замком», «замковый». Фраза с пробелом (<code>тёмный лес</code>) ищется как есть.</p>
                <div class="row" style="margin-bottom:6px">
                  <!-- Оба выпадающих списка стояли без подписи: ни label, ни
                       aria-label — вслух они читались как «список, lore» и «список,
                       глобально», без единого слова о том, что именно выбирают. -->
                  <select v-model="horaeEdit.category" aria-label="Категория записи памяти"><option>lore</option><option>state</option><option>inventory</option><option>character</option><option>hidden</option></select>
                  <input type="number" v-model.number="horaeEdit.priority" placeholder="приоритет" style="width:90px" />
                </div>
                <label class="check"><input type="checkbox" v-model="horaeEdit.always_on" /> always_on</label>
                <label class="check"><input type="checkbox" v-model="horaeEdit.enabled" /> включено</label>
                <div class="row" v-if="horaeEdit.scope !== 'character'">
                  <select v-model="horaeEdit.scope" aria-label="Где действует запись">
                    <option value="session" :disabled="!sessionId">💬 только этот чат</option>
                    <option value="global" :disabled="!isAdmin && horaeEdit.origScope !== 'global'">🌐 во всех чатах</option>
                  </select>
                </div>
                <p v-if="horaeEdit.scope === 'global' && horaeEdit.origScope !== 'global'" class="field-hint">Запись попадёт в каждый
                  разговор, с любым персонажем. То, что относится только к этому чату, лучше оставить «только этот чат».</p>
                <p v-else-if="horaeEdit.scope === 'character'" class="field-hint">Запись из карточки персонажа: действует во всех его чатах.</p>
                <div class="row">
                  <button class="btn-primary" @click="saveHorae"
                          :disabled="!horaeEdit.id && horaeEdit.scope === 'global' && !isAdmin">{{ horaeEdit.id ? 'Обновить' : 'Добавить' }}</button>
                  <button v-if="horaeEdit.id" @click="horaeEdit = blankHorae()">Отмена</button>
                </div>
              </div>
              <div class="card" v-for="h in horae" :key="h.id">
                <div class="row-between">
                  <b>{{ h.title || h.category }}</b>
                  <span style="display:inline-flex; align-items:center; gap:4px">
                    <span class="scope-tag" :class="horaeScope(h)">{{ horaeScopeLabel(h) }}</span>
                    <span class="tag">{{ h.always_on ? 'always' : ((h.keywords || []).join(',') || h.category) }}</span>
                    <template v-if="!horaeLocked(h)">
                      <button class="btn-icon" @click="editHorae(h)" :aria-label="'Изменить запись памяти: ' + (h.title || h.category)">✎</button>
                      <button class="btn-danger" @click="deleteHorae(h)" :aria-label="'Удалить запись памяти: ' + (h.title || h.category)">🗑</button>
                    </template>
                  </span>
                </div>
                <!-- Мастер-снимок (категория summary) — до 12 000 токенов с разделами
                     и списками: одним абзацем он растягивал карточку на десяток
                     экранов телефона под настройками, а структура пропадала.
                     Свёрнут, переводы строк сохранены; полный вид — «Экспорт .md». -->
                <p v-if="h.category === 'summary' && h.session_id" class="field-hint">Мастер-снимок чата: обновляется
                  сам, управление — в «Сжатие истории».</p>
                <details v-if="h.category === 'summary'" class="mem-snapshot">
                  <summary>Показать снимок ({{ textLines(h.content) }} {{ plural(textLines(h.content), 'строка', 'строки', 'строк') }})</summary>
                  <div class="muted mem-snapshot-text">{{ h.content }}</div>
                </details>
                <div v-else class="muted">{{ h.content }}</div>
              </div>
            </template>
            <template #about>
              <p class="muted">Здесь то, что система знает о <b>вас</b> — во всех чатах, с любым персонажем: как вас зовут и как
                к вам обращаться, на каком языке писать, чем вы занимаетесь, что умеете и любите, какие ответы вам удобны.
                Темы разговоров, планы («скину файл»), события сюжета и то, что вы отыгрываете, сюда <b>не</b> попадают — они
                остаются в своём чате.</p>
              <div v-if="userMemProfiles.length > 1 || userMemProfile" class="row" style="margin-bottom:8px">
                <label>Чья память
                  <select :value="userMemProfile" @change="switchUserMemProfile($event.target.value)">
                    <option v-for="p in userMemProfiles" :key="p.key" :value="p.own ? '' : p.key">{{ p.label }} ({{ p.count }})</option>
                    <option v-if="userMemProfile && !userMemProfiles.some((p) => p.key === userMemProfile)"
                            :value="userMemProfile">{{ userMemProfile }}</option>
                  </select>
                </label>
              </div>
              <p v-if="userMemProfile" class="field-hint">Открыта память другого профиля
                ({{ userMemProfile === 'local' ? 'веб без аккаунта' : 'Telegram ' + userMemProfile.slice(3) }}) — правки уйдут туда.</p>
              <p v-if="userMemError" class="field-hint danger-text">Не удалось загрузить: {{ userMemError }}
                <button class="btn-icon" @click="loadUserMemory" aria-label="Повторить загрузку">↻</button></p>
              <p v-if="!userMem && !userMemError" class="muted">Загружаю…</p>
              <template v-if="userMem">
                <div class="card">
                  <label class="check"><input type="checkbox" :checked="userMem.settings.enabled"
                    @change="saveUserMemSettings('enabled', $event)" /> Учитывать в чатах</label>
                  <label class="check"><input type="checkbox" :checked="userMem.settings.auto"
                    @change="saveUserMemSettings('auto', $event)" /> Замечать новое в моих репликах</label>
                  <p class="field-hint">Раз в несколько ваших реплик модель памяти (как для сжатия) читает только их — не ответы
                    персонажа — и предлагает сведения с цитатой. Чаты, открытые друзьям, не читаются.</p>
                  <label class="check"><input type="checkbox" :checked="userMem.settings.instant"
                    @change="saveUserMemSettings('instant', $event)" /> Применять сразу, без подтверждения</label>
                  <p class="field-hint">Выключено — новое сначала ждёт ниже. Само включается, если вы скажете это ещё
                    в одном чате другими словами или вне роли — ((…)) или /ooc.</p>
                </div>

                <h4 v-if="userMemCandidates.length">Ждут подтверждения ({{ userMemCandidates.length }})</h4>
                <div class="card" v-for="it in userMemCandidates" :key="'umc' + it.id">
                  <div class="row-between">
                    <span><span class="tag">{{ userMemLabel(it.category) }}</span> {{ it.content }}</span>
                    <span style="display:inline-flex; gap:4px">
                      <button class="btn-icon" @click="confirmUserMem(it)" :aria-label="'Подтвердить: ' + it.content" title="Верно, запомнить">✓</button>
                      <button class="btn-danger" @click="deleteUserMem(it)" :aria-label="'Отклонить: ' + it.content" title="Неверно, забыть">✕</button>
                    </span>
                  </div>
                  <div v-if="it.quote" class="muted" style="font-size:12px">«{{ it.quote }}»</div>
                </div>

                <h4>Что система помнит о вас</h4>
                <p v-if="!userMemActive.length" class="muted">Пока ничего. Добавьте сами или подтвердите предложенное.</p>
                <div class="card" v-for="it in userMemActive" :key="'uma' + it.id" :class="{ 'muted': !it.enabled }">
                  <div v-if="userMemEdit.id === it.id" class="row">
                    <input v-model="userMemEdit.content" @keydown.enter="saveEditUserMem" :aria-label="'Изменить: ' + it.content" />
                    <button class="btn-primary" @click="saveEditUserMem">Сохранить</button>
                    <button @click="userMemEdit = { id: null, content: '' }">Отмена</button>
                  </div>
                  <div v-else class="row-between">
                    <span><span class="tag">{{ userMemLabel(it.category) }}</span> {{ it.content }}</span>
                    <span style="display:inline-flex; gap:4px; align-items:center">
                      <label class="check" style="margin:0" :title="it.enabled ? 'Учитывается' : 'Выключено'">
                        <input type="checkbox" :checked="it.enabled" @change="toggleUserMem(it, $event)" :aria-label="'Учитывать: ' + it.content" /></label>
                      <button class="btn-icon" @click="startEditUserMem(it)" :aria-label="'Изменить: ' + it.content">✎</button>
                      <button class="btn-danger" @click="deleteUserMem(it)" :aria-label="'Удалить: ' + it.content">🗑</button>
                    </span>
                  </div>
                </div>

                <div class="card">
                  <div class="row">
                    <select v-model="userMemNew.category" aria-label="Что это за сведение">
                      <option v-for="c in userMem.categories" :key="c.key" :value="c.key">{{ c.label }}</option>
                    </select>
                    <input v-model="userMemNew.content" @keydown.enter="addUserMem" placeholder="Например: Отвечай коротко, без вступлений"
                           aria-label="Сведение о вас" />
                    <button class="btn-primary" @click="addUserMem">Добавить</button>
                  </div>
                </div>
                <details v-if="userMem.block" class="mem-snapshot">
                  <summary>Как это видит модель</summary>
                  <div class="muted mem-snapshot-text">{{ userMem.block }}</div>
                </details>
                <div class="row" style="margin-top:8px" v-if="userMem.items.length">
                  <button class="btn-danger" @click="clearUserMem">Стереть всё о себе</button>
                </div>
              </template>
            </template>
            <template #diary>
              <p class="muted">Личный дневник персонажа о днях с вами — <b>от его лица</b>, с чувствами: что вы рассказывали
                и делали, как он это увидел. Один на все ваши чаты с этим персонажем. А ещё — <b>ваши дела с датами</b>
                («завтра к врачу»): о них персонаж к месту напомнит, в каком бы чате вы ни были. Всё можно поправить.</p>
              <p v-if="diaryError" class="field-hint danger-text">Не удалось загрузить: {{ diaryError }}
                <button class="btn-icon" @click="loadDiary" aria-label="Повторить загрузку">↻</button></p>
              <p v-if="!diary && !diaryError" class="muted">Загружаю…</p>
              <template v-if="diary">
                <p v-if="!diary.enabled" class="field-hint">Дневник выключен на сервере (DIARY=0).</p>
                <div class="card">
                  <label class="check"><input type="checkbox" :checked="diary.settings.enabled"
                    @change="saveDiarySettings('enabled', $event)" /> Вести дневник и помнить дела</label>
                  <label class="check"><input type="checkbox" :checked="diary.settings.auto"
                    @change="saveDiarySettings('auto', $event)" /> Записывать самому по ходу разговора</label>
                  <label class="check"><input type="checkbox" :checked="diary.settings.plans_shared"
                    @change="saveDiarySettings('plans_shared', $event)" /> Мои дела знают все персонажи</label>
                  <p class="field-hint">Записи дня — у каждого персонажа свои. Дела — общие (или только у того, с кем вы
                    о них говорили). Пишет фоном модель памяти; общие и групповые чаты дневник не ведут.</p>
                  <div class="row" v-if="diary.chat_active">
                    <button @click="diaryRunNow" :disabled="diaryRunning">{{ diaryRunning ? '✍️ Пишу…' : '✍️ Записать сейчас' }}</button>
                    <button @click="diaryAuditNow" :disabled="diaryAuditing">{{ diaryAuditing ? '🧾 Подвожу…' : '🧾 Подвести итоги' }}</button>
                    <span class="field-hint">Записать — разобрать новое в этом чате. Итоги — подвести прошедшие дни сейчас, не дожидаясь.</span>
                  </div>
                </div>

                <h4>📅 Мои дела</h4>
                <p v-if="!diaryPlansOpen.length" class="muted">Пока ничего. Скажите в чате «завтра мне к стоматологу» — или добавьте сами.</p>
                <div class="card diary-plan" v-for="p in diaryPlansOpen" :key="'dp' + p.id">
                  <div v-if="diaryPlanEdit.id === p.id" class="row">
                    <input type="date" v-model="diaryPlanEdit.due" aria-label="Дата" />
                    <input type="time" v-model="diaryPlanEdit.time" aria-label="Время" style="max-width:110px" />
                    <input v-model="diaryPlanEdit.text" @keydown.enter="saveDiaryPlan" aria-label="Что сделать" />
                    <button class="btn-primary" @click="saveDiaryPlan">Сохранить</button>
                    <button @click="diaryPlanEdit = { id: null, due: '', time: '', text: '' }">Отмена</button>
                  </div>
                  <div v-else class="row-between">
                    <span><span class="tag">{{ diaryPlanWhen(p) }}</span> {{ p.text }}
                      <span v-if="p.reminded_on" class="muted" style="font-size:12px" :title="'Напомнил ' + p.reminded_on">· 🔔</span></span>
                    <span style="display:inline-flex; gap:4px">
                      <button class="btn-icon" @click="setDiaryPlan(p, 'done')" :aria-label="'Сделано: ' + p.text" title="Сделано">✓</button>
                      <button class="btn-icon" @click="startEditDiaryPlan(p)" :aria-label="'Изменить: ' + p.text">✎</button>
                      <button class="btn-danger" @click="setDiaryPlan(p, 'cancelled')" :aria-label="'Отменить: ' + p.text" title="Отменить">✕</button>
                    </span>
                  </div>
                  <div v-if="p.quote && diaryPlanEdit.id !== p.id" class="muted" style="font-size:12px">«{{ p.quote }}»<template v-if="diaryCharName(p.character_id)"> — в чате с {{ diaryCharName(p.character_id) }}</template></div>
                </div>
                <div class="card">
                  <div class="row">
                    <input type="date" v-model="diaryNewPlan.due" aria-label="Дата дела" />
                    <input type="time" v-model="diaryNewPlan.time" aria-label="Время (необязательно)" style="max-width:110px" />
                    <input v-model="diaryNewPlan.text" @keydown.enter="addDiaryPlan" placeholder="Например: сходить к врачу" aria-label="Что сделать" />
                    <button class="btn-primary" @click="addDiaryPlan">Добавить</button>
                  </div>
                </div>
                <details v-if="diaryPlansClosed.length" :open="diaryShowDone" @toggle="diaryShowDone = $event.target.open">
                  <summary class="muted">Сделанные и отменённые ({{ diaryPlansClosed.length }})</summary>
                  <div class="card muted" v-for="p in diaryPlansClosed" :key="'dpc' + p.id">
                    <div class="row-between">
                      <span>{{ p.status === 'done' ? '✓' : '✕' }} <span class="tag">{{ diaryPlanWhen(p) }}</span> {{ p.text }}</span>
                      <span style="display:inline-flex; gap:4px">
                        <button class="btn-icon" @click="setDiaryPlan(p, 'planned')" :aria-label="'Вернуть в планы: ' + p.text" title="Вернуть в планы">↺</button>
                        <button class="btn-danger" @click="deleteDiaryPlan(p)" :aria-label="'Удалить: ' + p.text">🗑</button>
                      </span>
                    </div>
                  </div>
                </details>

                <h4>📔 Дневник персонажа</h4>
                <p class="field-hint">Пишется целиком. В разговор уходит не всё: <b>сегодня</b> — запись, <b>💭 мнение</b> — всегда,
                  с прошлых дней — только <b>🔥 что ещё горит</b>. Остальное после итогов дня уходит <b>🗄 в архив</b>:
                  хранится здесь, но персонажу больше не мешает.</p>
                <div class="row" v-if="diaryCharOptions.length">
                  <label>Чей дневник
                    <select :value="diaryChar" @change="pickDiaryChar($event.target.value)">
                      <option v-for="c in diaryCharOptions" :key="'dc' + c.id" :value="c.id">{{ c.name }}<template v-if="c.days"> ({{ c.days }})</template></option>
                    </select>
                  </label>
                </div>
                <div v-if="diaryChar" class="card diary-view">
                  <div class="row-between">
                    <b>💭 Как {{ diaryCharName(diaryChar) || 'персонаж' }} видит тебя</b>
                    <button v-if="diaryViewEdit == null" class="btn-icon" @click="diaryViewEdit = (diary.view && diary.view.text) || ''"
                            aria-label="Изменить мнение">✎</button>
                  </div>
                  <template v-if="diaryViewEdit != null">
                    <textarea v-model="diaryViewEdit" rows="5" aria-label="Мнение персонажа"></textarea>
                    <div class="row">
                      <button class="btn-primary" @click="saveDiaryView">Сохранить</button>
                      <button @click="diaryViewEdit = null">Отмена</button>
                    </div>
                  </template>
                  <div v-else-if="diary.view && diary.view.text" class="diary-text">{{ diary.view.text }}</div>
                  <div v-else class="muted">Сложится после первых итогов дня.</div>
                </div>
                <p v-if="!diary.days.length" class="muted">Записей пока нет — они появятся, когда вы поговорите
                  (или нажмите «✍️ Записать сейчас»).</p>
                <div class="card diary-day" v-for="d in diary.days" :key="'dd' + d.id">
                  <div class="row-between">
                    <b>{{ d.mood }} {{ diaryDayTitle(d) }}</b>
                    <span style="display:inline-flex; gap:4px; align-items:center">
                      <span v-if="d.edited" class="muted" style="font-size:12px" title="Вы правили эту запись — персонаж её дописывает, но не переписывает">✎ поправлено</span>
                      <button v-if="diaryEdit.id !== d.id" class="btn-icon" @click="startEditDiaryDay(d)" :aria-label="'Изменить запись за ' + diaryDayTitle(d)">✎</button>
                      <button class="btn-danger" @click="deleteDiaryDay(d)" :aria-label="'Удалить запись за ' + diaryDayTitle(d)">🗑</button>
                    </span>
                  </div>
                  <template v-if="diaryEdit.id === d.id">
                    <div class="row"><input v-model="diaryEdit.mood" placeholder="😊" aria-label="Настроение (эмодзи)" style="max-width:70px" /></div>
                    <textarea v-model="diaryEdit.text" rows="6" aria-label="Текст записи"></textarea>
                    <label v-if="!diaryIsToday(d)">🔥 Что из этого дня ещё горит (уходит в разговор; пусто — день в архиве)
                      <textarea v-model="diaryEdit.digest" rows="2" aria-label="Что ещё горит"></textarea></label>
                    <div class="row">
                      <button class="btn-primary" @click="saveDiaryDay">Сохранить</button>
                      <button v-if="!diaryIsToday(d) && diaryEdit.audited" @click="reauditDiaryDay(d)" title="Модель подведёт итоги этого дня заново">↻ Переподвести итоги</button>
                      <button @click="diaryEdit = { id: null, text: '', mood: '', digest: '' }">Отмена</button>
                    </div>
                  </template>
                  <template v-else>
                    <div class="diary-text">{{ d.text }}</div>
                    <div v-if="diaryIsToday(d)" class="diary-status">📖 Сегодня — в разговоре целиком</div>
                    <div v-else-if="d.audited && d.digest" class="diary-status hot">🔥 Горит: {{ d.digest }}</div>
                    <div v-else-if="d.audited" class="diary-status muted">🗄 В архиве — в разговор не идёт</div>
                    <div v-else class="diary-status muted">⏳ Итоги дня ещё не подведены — пока в разговоре записью</div>
                  </template>
                </div>
                <details v-if="diary.block" class="mem-snapshot">
                  <summary>Как это видит модель в этом чате</summary>
                  <div class="muted mem-snapshot-text">{{ diary.block }}</div>
                </details>
              </template>
            </template>
          </horae-panel>
        </div>

        <!-- ВКЛАДКА: Персона + Author's Note -->
        <div v-if="drawerTab==='persona'" id="drawer-panel-persona" role="tabpanel" aria-labelledby="drawer-tab-persona">
          <h3>Персона пользователя</h3>
          <p class="field-hint">Персона — кого вы отыгрываете в этом чате. Что система знает о вас самих во всех чатах —
            <a href="#" @click.prevent="openMemory('about')">«Память» → «Обо мне»</a>.</p>
          <label>Активная персона в этом чате
            <select v-model="sessionPersonaId" @change="applySessionMeta({ persona_id: sessionPersonaId })">
              <option :value="null">— нет —</option>
              <option v-for="p in personas" :key="p.id" :value="p.id">{{ p.name }}</option>
            </select>
          </label>
          <div class="card">
            <input v-model="personaNew.name" placeholder="Имя персоны" style="margin-bottom:6px" />
            <textarea v-model="personaNew.description" rows="2" placeholder="Описание (кто я)"></textarea>
            <div class="row" style="margin-top:6px">
              <img v-if="personaNew.avatar_path" :src="personaNew.avatar_path" class="avatar" style="width:40px;height:40px" alt="" />
              <label class="btn" style="margin:0;cursor:pointer">Внешность (фото)
                <input type="file" accept="image/*" class="file-input" @change="onPersonaAvatar"
                       aria-label="Загрузить фотографию персоны" />
              </label>
            </div>
            <button class="btn-primary" @click="createPersona" style="margin-top:6px">Создать персону</button>
          </div>
          <div class="card" v-for="p in personas" :key="p.id">
            <div class="row-between">
              <span class="row" style="gap:8px"><img v-if="p.avatar_path" :src="imgSrc(p.avatar_path)" class="avatar" alt="" /><b>{{ p.name }}</b></span>
              <button class="btn-danger" @click="deletePersona(p)" :aria-label="'Удалить персону ' + p.name">🗑</button>
            </div>
            <div class="muted">{{ p.description }}</div>
          </div>

          <div v-if="authStatus.accounts_enabled">
            <div class="hr"></div>
            <h3>Друзья-ролевики 🤝</h3>
            <div class="row">
              <input v-model="newFriendName" placeholder="Логин ролевика" />
              <button class="btn-primary" @click="addFriend">Добавить</button>
            </div>
            <div v-if="friendsIncoming.length" style="margin-top:8px">
              <p class="muted">Заявки в друзья:</p>
              <div class="card" v-for="f in friendsIncoming" :key="f.friendship_id">
                <div class="row-between"><b>{{ f.username }}</b>
                  <div class="row" style="gap:6px">
                    <button class="btn-primary" @click="acceptFriend(f)">Принять</button>
                    <button class="btn-danger" @click="declineFriend(f)">Отклонить</button>
                  </div>
                </div>
              </div>
            </div>
            <p v-if="friends.length" class="muted" style="margin:8px 0 4px">Ваши друзья:</p>
            <div class="card" v-for="f in friends" :key="'fr'+f.id">
              <div class="row-between">
                <b>👥 {{ f.username }}</b>
                <button class="btn-danger" @click="removeFriend(f)" title="Удалить из друзей" aria-label="Удалить из друзей">Удалить</button>
              </div>
            </div>
            <p class="muted" style="margin-top:8px">Делиться чатом: откройте чат в списке слева и нажмите 🔗 — друг увидит его в разделе «Доступные мне». Так же делятся и групповые чаты.</p>
          </div>

          <template v-if="isSharedChat">
            <div class="hr"></div>
            <h3>Общий чат: когда отвечает {{ chatCharName }} 💬</h3>
            <p class="muted">В чате несколько людей. «На обращения» — как в мессенджере: реплики друг другу просто публикуются, а {{ chatCharName }} отвечает, когда обращаются к нему (по имени или по смыслу — это быстро решает лёгкая модель). Под каждой репликой видно, кому она ушла, и любую можно отдать персонажу кнопкой «🙋 Позвать».</p>
            <div class="row">
              <label class="inline"><input type="radio" value="auto" :checked="(chatRow && chatRow.reply_mode) !== 'always'"
                     :disabled="!!sharedView" @change="setReplyMode('auto')" /> На обращения</label>
              <label class="inline"><input type="radio" value="always" :checked="(chatRow && chatRow.reply_mode) === 'always'"
                     :disabled="!!sharedView" @change="setReplyMode('always')" /> На каждую реплику</label>
            </div>
            <p v-if="sharedView" class="muted">Режим выбирает владелец чата.</p>
          </template>

          <div class="hr"></div>
          <h3>Часовой пояс этого чата 🕒</h3>
          <p class="muted">Нейросеть видит ваше текущее время (утро/ночь, день недели) и метки времени сообщений показываются в этом поясе. Настройка сохраняется для каждого чата отдельно; по умолчанию берётся из браузера.</p>
          <label>Часовой пояс
            <input v-model="sessionTimezone" list="tz-list" placeholder="например Europe/Moscow" @change="applySessionMeta({ timezone: sessionTimezone })" />
            <datalist id="tz-list"><option v-for="tz in tzOptions" :key="tz" :value="tz"></option></datalist>
          </label>
          <div class="row">
            <button @click="_autoTimezone(); applySessionMeta({ timezone: sessionTimezone })">📍 Определить по браузеру</button>
          </div>

          <div class="hr"></div>
          <h3>Заметка автора (Author's Note)</h3>
          <p class="muted">Подмешивается у самого конца контекста — сильно влияет на ответ.</p>
          <textarea v-model="authorNote" rows="3" @blur="applySessionMeta({ author_note: authorNote })" placeholder="например: Пиши от третьего лица, держи мрачный тон."></textarea>
        </div>

      </div>
    </div>
  </div>

  <!-- ===== Админ-модалка ===== -->
  <div v-if="adminOpen" class="modal-backdrop" @click.self="adminOpen=false">
    <div class="modal" role="dialog" aria-modal="true" aria-label="Администрирование">
      <div class="row-between" style="margin-bottom:10px">
        <h3 style="margin:0">Администрирование</h3>
        <button class="btn-icon" @click="adminOpen=false" aria-label="Закрыть администрирование">✕</button>
      </div>

      <!-- Запрос пароля администратора -->
      <div v-if="authStatus.admin_set && !adminAuthed">
        <label>Пароль администратора
          <input v-model="adminPassInput" type="password" @keyup.enter="submitAdminPass" />
        </label>
        <p v-if="accessError" class="status-err">{{ accessError }}</p>
        <button class="btn-primary" @click="submitAdminPass">Войти</button>
      </div>

      <div v-else>
        <h4>Безопасность</h4>
        <!-- Секрет, заданный переменной окружения, ПЕРЕКРЫВАЕТ базу и не
             редактируется отсюда: иначе сохранение «проходило» бы, а работало
             всё равно значение из .env. -->
        <label>Код доступа к приложению (пусто = открыто всем)
          <span v-if="envLocked.access_code" class="env-locked">🔒 задан в .env</span>
          <input v-model="adminSec.access_code" placeholder="код для входа"
                 :disabled="envLocked.access_code"
                 :title="envLocked.access_code ? 'Значение приходит из переменной ACCESS_CODE' : ''" />
        </label>
        <label>Пароль администратора (пусто = без пароля)
          <span v-if="envLocked.admin_password" class="env-locked">🔒 задан в .env</span>
          <input v-model="adminSec.admin_password" type="password" placeholder="пароль админа"
                 :disabled="envLocked.admin_password"
                 :title="envLocked.admin_password ? 'Значение приходит из переменной ADMIN_PASSWORD' : ''" />
        </label>
        <label class="check"><input type="checkbox" v-model="adminSec.accounts_enabled" /> Режим аккаунтов (вход по логину/паролю, у каждого свои приватные данные)</label>
        <p class="muted">В режиме аккаунтов первый зарегистрированный — администратор. Код доступа не используется.</p>

        <div class="hr"></div>
        <h4>HTTP Basic Auth (защита браузером) 🔒</h4>
        <p class="muted">Браузер спросит логин и пароль ещё ДО загрузки приложения — как на «голом» сервере. Это внешний барьер поверх входа выше. Применяется ко всем, включая мобильный и Telegram WebApp. (WebSocket-чат не затрагивается — у него своя авторизация.)</p>
        <label class="check"><input type="checkbox" v-model="adminSec.basic_auth.enabled" /> Включить HTTP Basic Auth</label>
        <div class="row" style="gap:6px">
          <input v-model="adminSec.basic_auth.username" placeholder="логин" autocomplete="off" />
          <input v-model="adminSec.basic_auth.password" type="password" placeholder="пароль" autocomplete="new-password" />
        </div>
        <p v-if="adminSec.basic_auth.enabled && !adminSec.basic_auth.username" class="status-err">Укажите логин — иначе защита не включится.</p>
        <button class="btn-primary" @click="saveSecurity">Сохранить безопасность</button>

        <div class="hr"></div>
        <h4>Telegram-бот</h4>
        <label>Токен бота (от @BotFather)
          <span v-if="envLocked.telegram_token" class="env-locked">🔒 задан в .env</span>
          <input v-model="adminTg.token" type="password" placeholder="123456:ABC..."
                 :disabled="envLocked.telegram_token"
                 :title="envLocked.telegram_token ? 'Значение приходит из переменной TELEGRAM_BOT_TOKEN' : ''" />
        </label>
        <label>Персонаж по умолчанию
          <select v-model="adminTg.default_character_id">
            <option :value="null">— первый из списка —</option>
            <option v-for="c in characters" :key="c.id" :value="c.id">{{ c.name }}</option>
          </select>
        </label>
        <label>Модель бота (нейросеть из прокси; пусто = по умолчанию)
          <input v-model="adminTg.model" list="models-list" placeholder="как в прокси" />
        </label>
        <label class="check"><input type="checkbox" v-model="adminTg.open_to_all" /> Открыть бота для всех (иначе только белый список)</label>
        <label class="check"><input type="checkbox" v-model="adminTg.enabled" /> Запускать бота при старте сервера</label>
        <div class="row">
          <button class="btn-primary" @click="saveTelegram">Сохранить</button>
          <button @click="startBot">▶ Запустить</button>
          <button class="btn-danger" @click="stopBot">■ Остановить</button>
        </div>
        <p :class="adminTg.bot_state && adminTg.bot_state.running ? 'status-ok' : 'muted'">
          Бот: {{ adminTg.bot_state && adminTg.bot_state.running ? 'работает' : 'остановлен' }}
          <span v-if="adminTg.bot_state && adminTg.bot_state.error" class="status-err">— {{ adminTg.bot_state.error }}</span>
        </p>

        <div class="hr"></div>
        <h4>Белый список (доступ к боту по Telegram ID)</h4>
        <p class="muted">Пусто = бот открыт всем. Иначе пускаем только эти ID.</p>
        <div class="row">
          <input v-model="newWlId" placeholder="Telegram ID" />
          <button class="btn-primary" @click="wlAdd(newWlId)">Добавить</button>
        </div>
        <div class="card" v-for="id in adminTg.whitelist" :key="id">
          <div class="row-between"><b>{{ id }}</b><button class="btn-danger" @click="wlRemove(id)">убрать</button></div>
        </div>

        <h4>Заявки на доступ</h4>
        <p v-if="!adminTg.requests || !adminTg.requests.length" class="muted">Заявок нет. В боте — команда /request.</p>
        <div class="card" v-for="r in adminTg.requests" :key="r.id">
          <div class="row-between">
            <span>{{ r.first_name }} <span class="muted">@{{ r.username }} ({{ r.id }})</span></span>
            <button class="btn-primary" @click="wlAdd(r.id)">Одобрить</button>
          </div>
        </div>

        <div v-if="adminUsers.length">
          <div class="hr"></div>
          <h4>Пользователи</h4>
          <div class="card" v-for="u in adminUsers" :key="u.id">
            <div class="row-between">
              <span>{{ u.username }} <span class="tag">{{ u.role }}</span>
                <span v-if="u.telegram_id" class="muted">tg:{{ u.telegram_id }}</span></span>
              <span>
                <button v-if="u.role!=='admin'" @click="setUserRole(u,'admin')" title="Сделать админом" aria-label="Сделать админом">⬆ админ</button>
                <button v-else @click="setUserRole(u,'user')" title="Снять админа" aria-label="Снять админа">⬇ юзер</button>
                <button class="btn-danger" @click="deleteUser(u)" :aria-label="'Удалить пользователя ' + u.username">🗑</button>
              </span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <!-- ===== Модалка «База знаний чата» ===== -->
  <div v-if="kbOpen" class="modal-backdrop" @click.self="kbOpen=false">
    <div class="modal" style="width:460px" role="dialog" aria-modal="true" aria-label="База знаний чата">
      <div class="row-between" style="margin-bottom:10px">
        <h3 style="margin:0">📚 База знаний чата</h3>
        <button class="btn-icon" @click="kbOpen=false" aria-label="Закрыть базу знаний">✕</button>
      </div>
      <p class="muted" style="margin-top:0">Файлы, которые персонажи учитывают в КАЖДОМ ответе (в личном и групповом чате). Документы (PDF, Word, txt) читаются как текст; картинки/аудио/видео прикладываются целиком. Добавляйте при создании чата и в любой момент.</p>
      <div class="row" style="margin:8px 0">
        <label class="btn-primary" style="margin:0; cursor:pointer">
          {{ kbUploading ? '⏳ Загрузка…' : '➕ Добавить файлы' }}
          <input type="file" multiple class="file-input" :disabled="kbUploading"
                 aria-label="Добавить файлы в базу знаний чата"
                 accept="image/*,audio/*,video/*,.pdf,.doc,.docx,.odt,.rtf,.txt,.md,.csv" @change="onKnowledgeFiles" />
        </label>
      </div>
      <div v-if="!kbFiles.length" class="muted" style="font-size:var(--fs-100); padding:6px 0">База знаний пуста. Добавьте справочные файлы — лор, документы, картинки, аудио.</div>
      <div class="card" v-for="f in kbFiles" :key="f.id">
        <div class="row-between">
          <span class="row" style="gap:8px; min-width:0">
            <span class="kb-ico">{{ kbIcon(f) }}</span>
            <span class="grow" style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap" :title="f.name">{{ f.name }}</span>
            <span v-if="f.has_text" class="tag" title="Документ прочитан как текст">текст</span>
          </span>
          <button class="btn-danger" @click="deleteKnowledge(f)" title="Удалить из базы знаний" aria-label="Удалить из базы знаний">🗑</button>
        </div>
      </div>
    </div>
  </div>

  <!-- ===== Модалка участников (добавить/убрать, чат→группа) ===== -->
  <div v-if="membersOpen" class="modal-backdrop" @click.self="membersOpen=false">
    <div class="modal" style="width:440px" role="dialog" aria-modal="true" aria-label="Участники группы">
      <div class="row-between" style="margin-bottom:10px">
        <h3 style="margin:0">{{ currentIsGroup ? 'Участники группы' : 'Добавить персонажа' }}</h3>
        <button class="btn-icon" @click="membersOpen=false" aria-label="Закрыть участников">✕</button>
      </div>
      <p v-if="!currentIsGroup" class="muted" style="margin-top:0">Добавив персонажа, вы превратите этот чат в групповой. Ведущий персонаж останется в группе.</p>

      <!-- Текущие участники (у группы) — с кнопкой убрать -->
      <template v-if="currentIsGroup && currentGroup">
        <p class="muted" style="margin:4px 0">В группе сейчас:</p>
        <div class="card" v-for="m in currentGroup.members" :key="'m'+m.id">
          <div class="row-between">
            <span class="row" style="gap:8px">
              <span class="member-ava"><img v-if="m.avatar_path" :src="imgSrc(m.avatar_path)" alt="" /><span v-else>{{ (m.name||'?').charAt(0) }}</span></span>
              <b>{{ m.name }}</b>
            </span>
            <button class="btn-danger" :disabled="currentGroup.members.length <= 1" @click="removeMember(m)" title="Убрать из группы" aria-label="Убрать из группы">Убрать</button>
          </div>
        </div>
        <div class="hr"></div>
      </template>

      <!-- Кого добавить -->
      <p class="muted" style="margin:4px 0">Добавить в чат:</p>
      <div v-if="!availableToAdd().length" class="muted" style="font-size:var(--fs-100)">Все персонажи уже в чате — создайте нового во вкладке слева.</div>
      <div class="card" v-for="c in availableToAdd()" :key="'add'+c.id">
        <label class="check"><input type="checkbox" :checked="memberAddSelected.includes(c.id)" @change="toggleMemberAdd(c.id)" />
          <span class="row" style="gap:8px"><span class="member-ava"><img v-if="c.avatar_path" :src="imgSrc(c.avatar_path)" alt="" /><span v-else>{{ (c.name||'?').charAt(0) }}</span></span> {{ c.name }}</span>
        </label>
      </div>
      <button class="btn-primary" style="margin-top:12px" :disabled="!memberAddSelected.length" @click="addMembers">
        {{ currentIsGroup ? 'Добавить выбранных' : 'Создать группу с выбранными' }}
      </button>
    </div>
  </div>

  <!-- ===== Модалка создания группового чата ===== -->
  <div v-if="groupModal" class="modal-backdrop" @click.self="groupModal=false">
    <div class="modal" role="dialog" aria-modal="true" aria-label="Создание группы">
      <div class="row-between" style="margin-bottom:10px">
        <h3 style="margin:0">Новый групповой чат</h3>
        <button class="btn-icon" @click="groupModal=false" aria-label="Закрыть создание группы">✕</button>
      </div>
      <label>Название<input v-model="groupName" /></label>
      <label>Сцена / сеттинг (детально влияет на ролевую — общая обстановка для всех)
        <textarea v-model="groupScenario" rows="3" placeholder="Например: тёмное фэнтези, таверна на окраине, ночь, идёт дождь. Отношения между персонажами напряжённые..."></textarea>
      </label>
      <p class="muted">Выберите персонажей (2+):</p>
      <div class="card" v-for="c in characters" :key="c.id">
        <label class="check"><input type="checkbox" :checked="groupSelectedIds.includes(c.id)" @change="toggleGroupChar(c.id)" /> {{ c.name }}</label>
      </div>
      <label class="check"><input type="checkbox" v-model="groupDirector" /> ИИ-режиссёр (решает, кто ответит; иначе по имени / по кругу)</label>

      <!-- Пригласить друзей в комнату (режим аккаунтов) -->
      <template v-if="authStatus.accounts_enabled">
        <div class="hr"></div>
        <p class="muted" style="margin:0 0 6px">Пригласить друзей в комнату (необязательно):</p>
        <div v-if="!friends.length" class="muted" style="font-size:var(--fs-100)">У вас пока нет друзей — добавьте их во вкладке «Персона».</div>
        <div v-else class="invite-list" style="max-height:170px">
          <label v-for="f in friends" :key="'gi'+f.id" :class="['invite-item', groupInviteSelected.includes(f.username) ? 'active' : '']">
            <input type="checkbox" :checked="groupInviteSelected.includes(f.username)" @change="toggleGroupInvite(f.username)" />
            <span class="avatar">{{ (f.username||'?').charAt(0).toUpperCase() }}</span>
            <span class="grow">{{ f.username }}</span>
          </label>
        </div>
      </template>

      <button class="btn-primary" style="margin-top:12px" @click="createGroup">Создать группу</button>
    </div>
  </div>

  <!-- ===== Профиль / привязка Telegram ===== -->
  <!-- ===== Модалка приглашения друзей в чат ===== -->
  <!-- «Люди» (2.29.0): переписка с друзьями без ИИ. -->
  <div v-if="peopleOpen" class="modal-backdrop" @click.self="closePeople">
    <div class="modal people-modal" role="dialog" aria-modal="true" aria-label="Люди: личные сообщения">
      <div class="row-between" style="margin-bottom:10px">
        <h3 style="margin:0">💬 Люди</h3>
        <button class="btn-icon" @click="closePeople" aria-label="Закрыть">✕</button>
      </div>
      <div v-if="!dmThreads.length" class="empty-state">
        <div class="empty-icon">🫂</div>
        <p><b>Здесь пишут друзьям — напрямую, без персонажа</b></p>
        <p class="muted">Добавьте друзей во вкладке «Персона» → «Друзья-ролевики». Сюда же приходят пересланные сообщения (↪ у сообщения в чате).</p>
      </div>
      <div v-else class="people-layout" :class="{ 'has-chat': !!dmWith }">
        <div class="people-list" role="list">
          <button v-for="th in dmThreads" :key="'th' + th.user.id" role="listitem"
                  :class="['people-item', dmWith && dmWith.id === th.user.id ? 'active' : '']" @click="openDm(th.user)">
            <span class="avatar"><img v-if="th.user.avatar" :src="imgSrc(th.user.avatar)" alt="" /><template v-else>{{ (th.user.name || '?').charAt(0).toUpperCase() }}</template></span>
            <span class="grow">
              <b>{{ th.user.name }}</b>
              <span class="muted people-last">{{ th.last ? (th.last.mine ? 'Вы: ' : '') + (th.last.forward && !th.last.content ? '↪ пересланное' : th.last.content) : 'Напишите первым' }}</span>
            </span>
            <span v-if="th.unread" class="notif-badge static">{{ th.unread }}</span>
          </button>
        </div>
        <div v-if="dmWith" class="people-chat">
          <div class="row-between people-chat-head">
            <button class="btn-icon people-back" @click="dmWith = null" aria-label="К списку">←</button>
            <b class="grow">{{ dmWith.name }}</b>
          </div>
          <div class="people-msgs" ref="dmBox">
            <button v-if="dmMore" class="btn-link" :disabled="dmLoading" @click="loadDm(true)">Показать раньше</button>
            <p v-if="!dmMessages.length" class="muted">Сообщений пока нет.</p>
            <div v-for="d in dmMessages" :key="'dm' + d.id" :class="['dm', d.sender_id === myUserId ? 'mine' : 'theirs']">
              <div class="bubble">
                <div v-if="d.forward" class="dm-forward">
                  <div class="muted dm-forward-head">↪ {{ d.forward.speaker || (d.forward.role === 'assistant' ? 'Персонаж' : 'Человек') }}<template v-if="d.forward.chat_title"> · «{{ d.forward.chat_title }}»</template></div>
                  <div class="dm-forward-text">{{ d.forward.content }}<template v-if="d.forward.truncated">…</template></div>
                  <button class="btn-link" @click="openMessageLink(d.forward.session_id, d.forward.message_id)">Открыть в чате</button>
                </div>
                <div v-if="d.content" class="dm-text">{{ d.content }}</div>
              </div>
              <div class="muted dm-meta">{{ fmtWhen(d.created_at) }}<template v-if="d.sender_id === myUserId"> · {{ d.read ? 'прочитано' : 'доставлено' }}</template></div>
            </div>
          </div>
          <div class="row people-compose">
            <textarea v-model="dmInput" rows="1" :placeholder="'Сообщение для ' + dmWith.name"
                      aria-label="Сообщение другу" @keydown.enter.exact.prevent="sendDm"></textarea>
            <button class="btn-primary" :disabled="!dmInput.trim() || dmSending" @click="sendDm">Отправить</button>
          </div>
        </div>
        <div v-else class="people-chat people-pick muted">Выберите, кому написать.</div>
      </div>
    </div>
  </div>

  <!-- Переслать сообщение другу (2.29.0). -->
  <div v-if="forwardMsg" class="modal-backdrop" @click.self="forwardMsg = null">
    <div class="modal" style="width:440px" role="dialog" aria-modal="true" aria-label="Переслать сообщение">
      <div class="row-between" style="margin-bottom:10px">
        <h3 style="margin:0">↪ Переслать</h3>
        <button class="btn-icon" @click="forwardMsg = null" aria-label="Закрыть">✕</button>
      </div>
      <div class="dm-forward" style="margin-bottom:10px">
        <div class="dm-forward-text">{{ (forwardMsg.content || '').slice(0, 400) }}<template v-if="(forwardMsg.content || '').length > 400">…</template></div>
      </div>
      <div class="invite-list">
        <label v-for="f in friends" :key="'fw' + f.id" :class="['invite-item', forwardTo === f.id ? 'active' : '']">
          <input type="radio" name="fwd" :checked="forwardTo === f.id" @change="forwardTo = f.id" />
          <span class="avatar">{{ (f.username || '?').charAt(0).toUpperCase() }}</span>
          <span class="grow">{{ f.username }}</span>
        </label>
      </div>
      <input v-model="forwardNote" placeholder="Комментарий (необязательно)" aria-label="Комментарий к пересылке" style="margin-top:10px; width:100%" />
      <div class="row" style="justify-content:flex-end; margin-top:12px; gap:8px">
        <button @click="forwardMsg = null">Отмена</button>
        <button class="btn-primary" :disabled="!forwardTo || dmSending" @click="submitForward">Переслать</button>
      </div>
    </div>
  </div>

  <div v-if="inviteOpen" class="modal-backdrop" @click.self="inviteOpen=false">
    <div class="modal" style="width:420px" role="dialog" aria-modal="true" aria-label="Приглашение в чат">
      <div class="row-between" style="margin-bottom:12px">
        <h3 style="margin:0">Пригласить в чат</h3>
        <button class="btn-icon" @click="inviteOpen=false" aria-label="Закрыть приглашение">✕</button>
      </div>
      <div v-if="!friends.length" class="empty-state">
        <div class="empty-icon">🫂</div>
        <p><b>У вас пока нет друзей</b></p>
        <p class="muted">Добавьте друзей во вкладке «Персона» → «Друзья-ролевики», и сможете приглашать их в чаты.</p>
      </div>
      <div v-else>
        <p class="muted" style="margin-top:0">Кого пригласить читать и участвовать в этом чате:</p>
        <div class="invite-list">
          <label v-for="f in friends" :key="f.id" :class="['invite-item', inviteSelected.includes(f.username) ? 'active' : '']">
            <input type="checkbox" :checked="inviteSelected.includes(f.username)" @change="toggleInvite(f.username)" />
            <span class="avatar">{{ (f.username || '?').charAt(0).toUpperCase() }}</span>
            <span class="grow">{{ f.username }}</span>
          </label>
        </div>
        <div class="row" style="justify-content:flex-end; margin-top:14px; gap:8px">
          <button @click="inviteOpen=false">Отмена</button>
          <button class="btn-primary" :disabled="!inviteSelected.length" @click="submitInvite">Пригласить{{ inviteSelected.length ? ' (' + inviteSelected.length + ')' : '' }}</button>
        </div>
      </div>
    </div>
  </div>

  <div v-if="profileOpen" class="modal-backdrop" @click.self="profileOpen=false">
    <div class="modal" role="dialog" aria-modal="true" aria-label="Профиль">
      <div class="row-between" style="margin-bottom:10px">
        <h3 style="margin:0">Профиль</h3>
        <button class="btn-icon" @click="profileOpen=false" aria-label="Закрыть профиль">✕</button>
      </div>
      <p>Аккаунт: <b>{{ currentUserObj && currentUserObj.username }}</b>
        <span class="tag">{{ currentUserObj && currentUserObj.role }}</span></p>
      <div class="hr"></div>
      <h4>Привязка Telegram</h4>
      <p class="muted">Привяжите Telegram, чтобы бот работал с ВАШИМИ персонажами и чатами.</p>
      <p v-if="currentUserObj && currentUserObj.telegram_id" class="status-ok">Привязан Telegram ID: {{ currentUserObj.telegram_id }}</p>
      <button class="btn-primary" @click="linkTelegram">Получить код привязки</button>
      <div v-if="linkCode" class="card" style="margin-top:8px">
        <p>Отправьте боту команду:</p>
        <p><b style="font-size:18px">/link {{ linkCode }}</b></p>
        <p class="muted">Код действует 10 минут.</p>
      </div>
      <div class="hr"></div>
      <button class="btn-danger" style="width:100%" @click="logout">⎋ Выйти из аккаунта</button>
    </div>
  </div>

  <!-- ===== Отладочный лог LLM ===== -->
  <div v-if="debugOpen" class="modal-backdrop" @click.self="closeDebug">
    <div class="modal" style="width:640px" role="dialog" aria-modal="true" aria-label="Отладка LLM">
      <div class="row-between" style="margin-bottom:8px">
        <h3 style="margin:0">🐞 Отладка LLM</h3>
        <span>
          <!-- Общий системный лог доступен только администратору, и решает это
               сервер: клиент лишь показывает то, что ему разрешено. -->
          <button v-if="debugCanSeeAll" @click="toggleDebugScope"
                  :class="debugAll ? 'btn-primary' : ''"
                  :title="debugAll ? 'Показаны ходы ВСЕХ пользователей' : 'Показаны только ваши ходы'"
                  :aria-pressed="debugAll ? 'true' : 'false'">{{ debugAll ? '🌐 Все' : '👤 Мои' }}</button>
          <button @click="clearDebug">Очистить</button>
          <button class="btn-icon" @click="closeDebug" aria-label="Закрыть отладку">✕</button>
        </span>
      </div>
      <p class="muted">Последние запросы к прокси: модель, что отправлено и что вернулось. Обновляется автоматически.</p>
      <p v-if="!debugEntries.length" class="muted">Пока пусто — отправьте сообщение или сгенерируйте арт.</p>
      <div class="card" v-for="(e, i) in debugEntries" :key="i">
        <div class="row-between">
          <b>{{ e.kind === 'image' ? '🖼' : '💬' }} {{ e.model }}</b>
          <span :class="e.status==='ok' ? 'status-ok' : (e.status==='error' ? 'status-err' : 'muted')">{{ e.ts }} · {{ e.status }}<template v-if="e.payload_mb"> · {{ e.payload_mb }} МБ</template></span>
        </div>
        <div class="muted" style="font-size:12px">{{ e.api_base }}</div>
        <!-- Чей запрос и сколько шёл (2.22.0): ход человека или фоновая работа
             (память, Хроника, профиль), сколько ждали первого ответа модели и
             сколько длился весь запрос. Долгое ожидание у «чата» рядом с
             фоновыми запросами — признак, что ход ждал свободную модель. -->
        <div v-if="e.purpose || e.dur_s != null" class="muted" style="font-size:12px">
          {{ debugPurpose(e.purpose) }}<template v-if="e.ttft_s != null"> · первый ответ модели через {{ e.ttft_s }} с</template><template v-if="e.dur_s != null"> · весь запрос {{ e.dur_s }} с</template>
        </div>
        <div v-if="e.messages" style="font-size:12px; margin-top:4px; display:flex; gap:4px; flex-wrap:wrap">
          <span v-for="(m, j) in e.messages" :key="j" class="tag">{{ m.role }}: {{ m.content }}</span>
        </div>
        <div v-if="e.prompt" class="muted" style="font-size:12px">prompt: {{ e.prompt }}</div>
        <div v-if="e.error" class="danger-text" style="font-size:12px; white-space:pre-wrap; margin-top:4px">{{ e.error }}</div>
        <div v-else-if="e.preview" class="muted" style="font-size:12px; margin-top:4px">→ {{ e.preview }}</div>
        <div v-if="e.usage" class="muted" style="font-size:12px; margin-top:4px">
          🔢 вход {{ fmtTokens(e.usage.prompt) }}
          <span v-if="e.usage.cached">(из кэша {{ cacheHitPct(e.usage) }}%)</span>
          · ответ {{ fmtTokens(e.usage.completion) }}
          <span v-if="e.usage.reasoning">· размышления {{ fmtTokens(e.usage.reasoning) }}</span>
        </div>
      </div>
    </div>
  </div>

  <!-- ===== Расход токенов ===== -->
  <div v-if="usageOpen" class="modal-backdrop" @click.self="usageOpen=false">
    <div class="modal" style="width:640px" role="dialog" aria-modal="true" aria-label="Расход токенов">
      <div class="row-between" style="margin-bottom:8px">
        <h3 style="margin:0">📊 Расход токенов</h3>
        <span><button @click="loadUsage">Обновить</button> <button class="btn-icon" @click="usageOpen=false" aria-label="Закрыть отчёт о расходе">✕</button></span>
      </div>
      <p class="muted">Сколько токенов реально ушло провайдеру за последние 7 дней. <b>Вход</b> — весь контекст, который мы отправили; <b>из кэша</b> — та его часть, что стоила в разы дешевле; <b>ответ</b> и <b>размышления</b> — вывод, самый дорогой вид токенов.</p>
      <p v-if="!usage" class="muted">Загрузка…</p>
      <template v-else-if="!usage.total.requests">
        <p class="muted">Пока пусто. Учёт начинается с этой версии — отправьте сообщение, и цифры появятся. Если их так и нет, значит ваш прокси не возвращает usage в стриме.</p>
      </template>
      <template v-else>
        <div class="card">
          <div class="row-between"><b>Сегодня</b><span>{{ usage.today.requests }} запр.</span></div>
          <div>вход {{ fmtTokens(usage.today.prompt) }} (из кэша {{ cacheHitPct(usage.today) }}%) · ответ {{ fmtTokens(usage.today.completion) }}<span v-if="usage.today.reasoning"> · размышления {{ fmtTokens(usage.today.reasoning) }}</span></div>
          <div class="hr"></div>
          <div class="row-between"><b>За 7 дней</b><span>{{ usage.total.requests }} запр.</span></div>
          <div>вход {{ fmtTokens(usage.total.prompt) }} (из кэша {{ cacheHitPct(usage.total) }}%) · ответ {{ fmtTokens(usage.total.completion) }}<span v-if="usage.total.reasoning"> · размышления {{ fmtTokens(usage.total.reasoning) }}</span></div>
        </div>

        <h4 style="margin:12px 0 4px">На что уходит</h4>
        <p class="muted" style="margin:0 0 6px; font-size:12px">chat — сам чат; summary — авто-сводка сюжета; director — выбор отвечающего в группе; address — кому реплика в общем чате; canvas / image-prompt — служебные.</p>
        <div class="card" v-for="k in usage.by_kind" :key="k.kind">
          <div class="row-between"><b>{{ k.kind }}</b><span class="muted">{{ k.requests }} запр.</span></div>
          <div style="font-size:12px">вход {{ fmtTokens(k.prompt) }} · ответ {{ fmtTokens(k.completion) }}</div>
        </div>

        <h4 style="margin:12px 0 4px">По моделям</h4>
        <div class="card" v-for="m in usage.by_model" :key="m.model">
          <div class="row-between"><b>{{ m.model || '—' }}</b><span class="muted">{{ m.requests }} запр.</span></div>
          <div style="font-size:12px">вход {{ fmtTokens(m.prompt) }} (из кэша {{ cacheHitPct(m) }}%) · ответ {{ fmtTokens(m.completion) }}</div>
        </div>

        <h4 style="margin:12px 0 4px">По дням</h4>
        <div class="card" v-for="d in usage.by_day" :key="d.day">
          <div class="row-between"><b>{{ d.day }}</b><span class="muted">{{ d.requests }} запр.</span></div>
          <div style="font-size:12px">вход {{ fmtTokens(d.prompt) }} · ответ {{ fmtTokens(d.completion) }}</div>
        </div>
      </template>
    </div>
  </div>

  <!-- ===== Плавающий плеер аудио и видео (player.js) ===== -->
  <media-dock v-if="dock" ref="dock" :queue="dock.queue" :pos="dock.pos" :start-at="dock.startAt"
              :seq="dock.seq" :chat-title="dock.chatTitle" :bottom-gap="dock.bottom" @close="closeDock" @goto="dockGoto"
              @playing="dockPlaying = $event" @track="dockTrack = $event"></media-dock>

  <!-- ===== Всплывающие уведомления (тосты) ===== -->
  <div class="toast-wrap">
    <!-- Тост кликабелен: он переводит в чат, где пришёл ответ. Но это был div
         без роли и без табуляции — с клавиатуры уведомление нельзя было ни
         открыть, ни убрать, оно просто исчезало через восемь секунд. -->
    <div v-for="t in toasts" :key="t.id" class="toast" role="button" tabindex="0"
         @click="toastClick(t)" @keydown.enter="toastClick(t)"
         @keydown.space.prevent="toastClick(t)">{{ t.text }}</div>
  </div>

  <!-- ===== Диалог (подтверждение/ввод) вместо браузерных confirm/prompt ===== -->
  <div v-if="dialog" class="modal-backdrop" @click.self="dialogCancel" @keydown.esc="dialogCancel">
    <div class="modal dialog-modal" role="dialog" aria-modal="true">
      <h3>{{ dialog.title }}</h3>
      <p v-if="dialog.message" class="dialog-msg">{{ dialog.message }}</p>
      <input v-if="dialog.mode==='prompt'" ref="dialogInput" v-model="dialog.value"
             :placeholder="dialog.placeholder" class="dialog-input"
             @keyup.enter="dialogOk" @keyup.esc="dialogCancel" />
      <div class="dialog-actions">
        <button class="btn-ghost" @click="dialogCancel">{{ dialog.cancelText }}</button>
        <button :class="dialog.danger ? 'btn-danger' : 'btn-primary'" @click="dialogOk">{{ dialog.okText }}</button>
      </div>
    </div>
  </div>

  <!-- ===== Инспектор хода =====
       На вопрос «почему персонаж сказал именно это, дошёл ли лорбук, сработала ли
       заметка автора, что срезал бюджет» панель отладки отвечала длинами:
       «system весил 4210 символов». Здесь видно сам ход: блоки, их вес и обрезка.
       Разбор собирает сама сборка контекста, поэтому числа те же, что уйдут в модель.
       На десктопе это правая панель, на узком экране — нижняя шторка. -->
  <div v-if="inspectorOpen" class="modal-backdrop sheet-backdrop" @click.self="closeInspector">
    <div class="modal inspector" role="dialog" aria-modal="true" aria-label="Инспектор хода">
      <span class="sheet-grip" aria-hidden="true"></span>
      <div class="inspector-head">
        <h3>Инспектор хода</h3>
        <button class="btn-icon" @click="loadCtxStats" title="Пересчитать" aria-label="Пересчитать">↻</button>
        <button class="btn-icon" @click="closeInspector" aria-label="Закрыть инспектор хода">✕</button>
      </div>
      <div class="inspector-body">
        <p v-if="ctxBusy" class="muted">Собираю контекст…</p>
        <p v-else-if="!ctxStats" class="muted">Контекст не собирается: у чата нет персонажа.</p>
        <template v-else>
          <div class="ins-total">
            <b>{{ ctxStats.total_tokens.toLocaleString('ru') }}</b> токенов из
            {{ ctxStats.budget.toLocaleString('ru') }} · {{ ctxFill }}% окна
            <span v-if="ctxStats.model" class="tag">{{ ctxStats.model }}</span>
          </div>
          <!-- Три яруса хода — та же разбивка, что в мониторе «Сжатия истории»
               (строки из memTierRows). Старый сервер tiers не присылает: тогда
               блока нет. У группы ярусов нет по сути — говорим об этом. -->
          <template v-if="memTiers">
            <div class="ins-bar" aria-hidden="true">
              <i v-for="r in memTierRows" :key="'it' + r.cls" :class="r.cls" :style="{ width: r.pct + '%' }"></i>
            </div>
            <ul class="mem-tiers">
              <li v-for="r in memTierRows" :key="'il' + r.cls">
                <span class="ins-dot" :class="r.cls" aria-hidden="true"></span>
                <span>{{ r.label }} — {{ fmtNum(r.tokens) }}</span></li>
            </ul>
          </template>
          <p v-else-if="memTiersGroup" class="muted ins-note">В групповых чатах уровни не считаются: память собирается иначе, окна нет.</p>

          <!-- Память хода — несколько строк (insMemoryRows): сколько реплик идёт
               дословно и почему, докуда сжато и кем, что отстало. Подробности —
               ниже, в свёрнутых разделах: раньше всё было раскрыто сразу, и
               главное терялось между фактами и блоками. -->
          <div v-if="insMemoryRows(ctxStats).length" class="ins-mem">
            <h4 class="ins-sub">Память хода</h4>
            <p v-for="(r, i) in insMemoryRows(ctxStats)" :key="'im' + i"
               :class="['ins-mem-row', { 'ins-warn': r.warn, muted: r.muted }]">{{ r.warn ? '⚠ ' : '' }}{{ r.text }}</p>
          </div>

          <details v-if="ctxStats.recalled && ctxStats.recalled.length" class="ins-more">
            <summary>Отобранные факты ({{ ctxStats.recalled.length }})</summary>
            <div v-for="(f, i) in ctxStats.recalled" :key="'rf'+i" class="ins-fact">
              <span class="ins-fact-text">{{ f.content }}</span>
              <span v-if="typeof f.similarity === 'number'" class="tag ins-w"
                    :title="'Сходство с репликой: ' + f.similarity.toFixed(2) + (typeof f.score === 'number' ? ', итоговый вес с учётом свежести: ' + f.score.toFixed(2) : '')">
                {{ f.similarity.toFixed(2) }}</span>
            </div>
          </details>

          <details v-if="ctxStats.horae_total" class="ins-more">
            <summary>Лорбук: сработало {{ ctxStats.horae.length }} из {{ ctxStats.horae_total }}</summary>
            <p v-if="!ctxStats.horae.length" class="muted ins-note">Ни одна запись не сработала на этом ходу.</p>
            <div v-for="(h, i) in ctxStats.horae" :key="'h'+i" class="ins-horae">
              <span class="grow">{{ h.title }}</span>
              <span v-if="h.scope" class="scope-tag" :class="h.scope">{{ { session: '💬 этот чат', character: '🎭 персонаж', global: '🌐 все чаты' }[h.scope] }}</span>
              <span class="tag">{{ h.always_on ? 'always' : (h.keywords.join(', ') || h.category) }}</span>
              <span class="ins-w">{{ h.tokens }}</span>
            </div>
          </details>

          <!-- Из чего собран ход: блоки с текстом, история, обрезка, хвост. -->
          <details class="ins-more">
            <summary>Из чего собран ход</summary>
            <div class="ins-bar" aria-hidden="true">
              <i v-for="b in ctxStats.blocks" :key="'bar'+b.key" :class="'seg-' + b.key"
                 :style="{ width: (b.tokens / ctxStats.total_tokens * 100) + '%' }"></i>
              <i class="seg-history" :style="{ width: (ctxStats.history.tokens / ctxStats.total_tokens * 100) + '%' }"></i>
              <i class="seg-tail" :style="{ width: (ctxStats.tail_tokens / ctxStats.total_tokens * 100) + '%' }"></i>
            </div>
            <details v-for="b in ctxStats.blocks" :key="b.key" class="ins-block">
              <summary>
                <span class="ins-dot" :class="'seg-' + b.key" aria-hidden="true"></span>
                <span class="grow">{{ b.label }}</span>
                <span class="ins-w">{{ b.tokens }}</span>
              </summary>
              <pre class="ins-text">{{ b.text || '— пусто —' }}</pre>
            </details>
            <div class="ins-block ins-static">
              <span class="ins-dot seg-history" aria-hidden="true"></span>
              <span class="grow">История · {{ ctxStats.history.included }} из {{ ctxStats.history.total }}</span>
              <span class="ins-w">{{ ctxStats.history.tokens }}</span>
            </div>
            <div v-if="ctxStats.history.trimmed" class="ins-block ins-cut">
              <span class="ins-dot" aria-hidden="true"></span>
              <span class="grow">Обрезано бюджетом · {{ ctxStats.history.trimmed }} реплик</span>
              <span class="ins-w">−{{ ctxStats.history.tokens_trimmed }}</span>
            </div>
            <div class="ins-block ins-static">
              <span class="ins-dot seg-tail" aria-hidden="true"></span>
              <span class="grow">Хвост: память, дневник, заметка автора, якорь характера</span>
              <span class="ins-w">{{ ctxStats.tail_tokens }}</span>
            </div>
            <!-- Хвост по частям (2.29.3): видно, какой блок раздулся. -->
            <div v-for="(b, i) in (ctxStats.tail || []).filter((x) => x.tokens > 0)" :key="'tl' + i"
                 class="ins-block ins-static ins-sub" :class="{ 'ins-heavy': b.tokens >= 8000 }" :title="(b.text || '').slice(0, 600)">
              <span class="ins-dot" aria-hidden="true"></span>
              <span class="grow">· {{ tailLabel(b.key) }}</span>
              <span class="ins-w">{{ b.tokens }}</span>
            </div>
          </details>
        </template>
      </div>
    </div>
  </div>

  <!-- ===== Командная палитра (Ctrl+K) =====
       Один вход к чатам, персонажам, командам и поиску по репликам. Класс .modal
       нужен не для вида, а чтобы палитра попала в ловушку фокуса из волны 2 без
       отдельного кода: _topOverlay ищет именно .drawer, .modal и .lightbox. -->
  <div v-if="paletteOpen" class="modal-backdrop palette-backdrop" @click.self="closePalette">
    <div class="modal palette" role="dialog" aria-modal="true" aria-label="Поиск и команды">
      <input ref="paletteInput" v-model="paletteQuery" class="palette-input"
             placeholder="Чат, персонаж, команда со /, или фраза из переписки…"
             aria-label="Поиск по чатам, персонажам, командам и репликам"
             role="combobox" aria-autocomplete="list" aria-haspopup="listbox"
             aria-controls="palette-list"
             :aria-expanded="paletteItems.length ? 'true' : 'false'"
             :aria-activedescendant="paletteItems.length ? 'palette-option-' + paletteIndex : null"
             @keydown.down.prevent="paletteMove(1)"
             @keydown.up.prevent="paletteMove(-1)"
             @keydown.enter.prevent="paletteRun()" />
      <div class="palette-hint">
        <span>↑↓ — выбор · Enter — открыть · Esc — закрыть</span>
        <span v-if="searchBusy">ищу по репликам…</span>
      </div>
      <!-- Список результатов объявлен списком выбора, а строки — вариантами.
           Раньше стрелки ↑↓ переставляли подсветку молча: скринридер не
           произносил ни новую строку, ни её номер, и вести палитру с клавиатуры
           было нельзя — при том, что подсказка внизу поля предлагает ровно это. -->
      <div class="palette-list" id="palette-list" role="listbox" aria-label="Результаты поиска" v-if="paletteItems.length">
        <button v-for="(it, i) in paletteItems" :key="it.kind + '-' + it.id + '-' + i"
                class="palette-item" :class="{ on: i === paletteIndex }"
                role="option" tabindex="-1" :id="'palette-option-' + i"
                :aria-selected="i === paletteIndex ? 'true' : 'false'"
                @click="paletteRun(it)" @mousemove="paletteIndex = i">
          <span class="palette-kind" aria-hidden="true">{{ it.kind === 'cmd' ? '⌘' : it.kind === 'char' ? '🎭' : it.kind === 'msg' ? '🔍' : '💬' }}</span>
          <span class="palette-text">
            <span class="palette-label">{{ it.label }}</span>
            <span class="palette-sub">{{ it.sub }}</span>
          </span>
        </button>
      </div>
      <div class="palette-empty" v-else>
        {{ paletteQuery.trim().length < 2 ? 'Введите хотя бы два символа' : 'Ничего не найдено' }}
      </div>
    </div>
  </div>

  <!-- ===== Лайтбокс: полноэкранный предпросмотр картинки ===== -->
  <!-- Гашение по клику было единственным способом закрыть картинку: ни роли,
       ни табуляции у слоя не было, и для скринридера полноэкранного просмотра
       просто не существовало. Esc закрывал его и раньше — узнать об этом было
       неоткуда. -->
  <div v-if="lightbox" class="lightbox" role="button" tabindex="0"
       aria-label="Закрыть изображение"
       @click="lightbox=null" @keydown.enter="lightbox=null"
       @keydown.space.prevent="lightbox=null"><img :src="lightbox" alt="Изображение во весь экран" /></div>

  <!-- ===== Плавающий тулбар Канваса: появляется при выделении (как в Notion) ===== -->
  <div v-if="canvasOpen && canvas && canvasSelText && toolbarPos" class="canvas-toolbar"
       :style="{ top: toolbarPos.top + 'px', left: toolbarPos.left + 'px' }" @mousedown.prevent>
    <template v-if="canvas.kind==='code'">
      <button @click="quickAction('Добавь подробные комментарии, объясняющие, что делает код.')" :disabled="canvasBusy" title="Комментарии" aria-label="Комментарии">💬</button>
      <button @click="quickAction('Найди и исправь баги в этом фрагменте.')" :disabled="canvasBusy" title="Найти баги" aria-label="Найти баги">🐞</button>
      <button @click="quickAction('Сделай ревью: улучши читаемость и структуру, не меняя поведение.')" :disabled="canvasBusy" title="Ревью" aria-label="Ревью">🔍</button>
      <button @click="translateCode" :disabled="canvasBusy" title="Перевести на другой язык" aria-label="Перевести на другой язык">🔁</button>
    </template>
    <template v-else>
      <button @click="quickAction('Сократи примерно вдвое, сохранив суть.')" :disabled="canvasBusy" title="Короче" aria-label="Короче">↧</button>
      <button @click="quickAction('Расширь, добавь деталей и примеров.')" :disabled="canvasBusy" title="Подробнее" aria-label="Подробнее">↥</button>
      <button @click="quickAction('Перепиши в строгом профессиональном тоне.')" :disabled="canvasBusy" title="Строже" aria-label="Строже">🎩</button>
      <button @click="quickAction('Перепиши простым языком, понятно для новичка.')" :disabled="canvasBusy" title="Проще" aria-label="Проще">🙂</button>
      <button @click="quickAction('Исправь грамматику, орфографию и пунктуацию, не меняя стиль.')" :disabled="canvasBusy" title="Грамматика" aria-label="Грамматика">✓</button>
    </template>
    <span class="ct-sep"></span>
    <button @click="focusCanvasAi" :disabled="canvasBusy" title="Своя команда для выделенного" aria-label="Своя команда для выделенного">✨</button>
  </div>
  </template>
  `,
})
  // Компоненты «Хроники» из horae.js (подключён раньше app.js). Файл не
  // загрузился — заглушки: без них Vue отрисовал бы <horae-panel> пустым
  // неизвестным тегом, и вкладка молча пустовала бы.
  .component("horae-panel", (window.HoraeUI && window.HoraeUI.components.HoraePanel)
    || { template: '<div><p class="muted">Хроника не загрузилась — обновите страницу.</p>'
      + '<slot name="compress"></slot><slot name="lore"></slot></div>' })
  .component("horae-msg", (window.HoraeUI && window.HoraeUI.components.HoraeMsg) || { render: () => null })
  // Плавающий плеер из player.js; не загрузился — файлы играют в ленте, как раньше.
  .component("media-dock", (window.TalePlayer && window.TalePlayer.MediaDock) || { render: () => null })
  .component("tts-player", TtsPlayer)
  .mount("#app");
