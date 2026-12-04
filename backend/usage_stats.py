"""
Учёт расхода токенов.

Зачем: без цифр «экономия» — гадание. Провайдер в конце стрима присылает usage
(сколько токенов реально ушло во ВХОД, сколько из них взято из КЭША и сколько
сгенерировано в ВЫВОД). Мы это складываем по дням/моделям/видам запроса, и в
интерфейсе видно, что именно жжёт квоту: длинный контекст, пересылка файлов,
размышления или фоновые служебные вызовы (сводка сюжета, режиссёр группы).

Почему это важно для цены:
  * вход из кэша дешевле обычного входа в 4–10 раз (у Gemini — 75–90% скидки);
  * вывод дороже входа в разы, а «размышления» тарифицируются как вывод;
  * у Gemini вход СВЫШЕ ~200 тыс. токенов идёт по удвоенному тарифу целиком.

Запись идёт ФОНОМ и никогда не роняет генерацию: не смогли посчитать — молчим.
"""
import asyncio
import logging
import time

logger = logging.getLogger("aichat.usage")

# Порог тарифа Gemini «вход свыше 200 тыс. токенов»: такой запрос целиком (и
# вход, и ответ) идёт по повышенной цене — копим его отдельно (long_*), чтобы
# оценка в долларах (backend/gcp_billing.py) это учла.
LONG_PROMPT = 200_000

# Последние N запросов с разбивкой по токенам — для панели 🐞 (в памяти процесса).
_recent: list[dict] = []
_RECENT_MAX = 100


def extract_usage(response_or_chunk) -> dict:
    """
    Достаёт usage из ответа/чанка LiteLLM в единый вид. Формат полей у провайдеров
    разный (и меняется от версии к версии), поэтому читаем максимально терпимо и
    любое расхождение трактуем как «данных нет».
    """
    u = getattr(response_or_chunk, "usage", None)
    if u is None and isinstance(response_or_chunk, dict):
        u = response_or_chunk.get("usage")
    if not u:
        return {}

    def _get(obj, *names):
        for n in names:
            v = getattr(obj, n, None)
            if v is None and isinstance(obj, dict):
                v = obj.get(n)
            if isinstance(v, (int, float)):
                return int(v)
        return 0

    prompt = _get(u, "prompt_tokens", "input_tokens")
    completion = _get(u, "completion_tokens", "output_tokens")
    # Кэшированный вход: OpenAI кладёт его в prompt_tokens_details.cached_tokens,
    # Gemini/Vertex — в cache_read_input_tokens, Anthropic — в cache_read_input_tokens.
    details = getattr(u, "prompt_tokens_details", None)
    if details is None and isinstance(u, dict):
        details = u.get("prompt_tokens_details")
    cached = _get(details, "cached_tokens") if details else 0
    if not cached:
        cached = _get(u, "cache_read_input_tokens", "cached_tokens")
    # Размышления: completion_tokens_details.reasoning_tokens (тратятся как вывод).
    cdet = getattr(u, "completion_tokens_details", None)
    if cdet is None and isinstance(u, dict):
        cdet = u.get("completion_tokens_details")
    reasoning = _get(cdet, "reasoning_tokens") if cdet else 0
    # Аудио во входе (Gemini берёт за него дороже текста) — для оценки в долларах.
    audio = _get(details, "audio_tokens") if details else 0

    if not (prompt or completion):
        return {}
    out = {
        "prompt": prompt,
        "cached": min(cached, prompt),  # кэш — часть входа, не сверх него
        "completion": completion,
        "reasoning": reasoning,
    }
    if audio:
        out["audio"] = min(audio, prompt)
    return out


# ============ Живые окна лимитов (2.33.0): 60 с и 5 часов, по моделям ============
# Каждая попытка запроса к модели — событие с временем (а не HH:MM:SS) и
# аккаунтом в имени модели («acc2/…»). Неудачи и 429 тоже считаются: Google
# считает и их. Вход известен точно только после ответа, до этого — оценка.
import collections as _collections

_live: "_collections.deque[dict]" = _collections.deque(maxlen=20000)
_headers: dict[str, dict] = {}
WINDOW_S = 60
LONG_WINDOW_S = 5 * 3600
_RATE_KEYS = ("x-ratelimit-remaining-tokens", "x-ratelimit-remaining-requests", "x-ratelimit-limit-tokens",
              "x-ratelimit-limit-requests", "x-ratelimit-reset-tokens", "x-ratelimit-reset-requests")


def _clean_model(model: str) -> str:
    model = model or ""
    return model.split("/", 1)[1] if model.startswith("litellm_proxy/") else model


def live_begin(kind: str, model: str, est_prompt: int = 0) -> dict:
    """Начало запроса к модели: событие в окне (вход — пока оценкой)."""
    ev = {"t": time.time(), "kind": kind, "model": _clean_model(model), "est": int(est_prompt or 0),
          "prompt": 0, "completion": 0, "status": "pending"}
    _live.append(ev)
    return ev


def live_end(ev: dict | None, usage: dict | None = None, status: str = "ok") -> None:
    if not ev:
        return
    ev["status"] = status
    if usage:
        ev["prompt"] = int(usage.get("prompt") or 0)
        ev["completion"] = int(usage.get("completion") or 0)


def live_headers(model: str, headers) -> None:
    """Заголовки лимитов от прокси (x-ratelimit-*), если он их шлёт."""
    if not headers:
        return
    try:
        got = {k: str(headers.get(k) or headers.get("llm_provider-" + k) or "") for k in _RATE_KEYS}
    except Exception:  # noqa: BLE001
        return
    got = {k: v for k, v in got.items() if v}
    if got:
        _headers[_clean_model(model)] = {**got, "at": time.time()}


def live_summary(now: float | None = None) -> dict:
    """Окна по моделям: вход/выход/запросы за 60 с, запросы за 5 ч, когда освободится."""
    now = now or time.time()
    by: dict[str, dict] = {}
    for ev in list(_live):
        age = now - ev["t"]
        if age > LONG_WINDOW_S:
            continue
        m = by.setdefault(ev["model"], {"model": ev["model"], "itpm": 0, "otpm": 0, "rpm": 0, "r429": 0,
                                        "req_5h": 0, "oldest_60": None, "oldest_5h": None, "pending": 0})
        m["req_5h"] += 1
        m["oldest_5h"] = ev["t"] if m["oldest_5h"] is None else min(m["oldest_5h"], ev["t"])
        if age <= WINDOW_S:
            m["rpm"] += 1
            m["itpm"] += ev["prompt"] or ev["est"]
            m["otpm"] += ev["completion"]
            m["r429"] += ev["status"] == "429"
            m["pending"] += ev["status"] == "pending"
            m["oldest_60"] = ev["t"] if m["oldest_60"] is None else min(m["oldest_60"], ev["t"])
    out = []
    for m in by.values():
        m["decay_in"] = round(m["oldest_60"] + WINDOW_S - now, 1) if m["oldest_60"] else 0
        m["free_5h_in"] = round(m["oldest_5h"] + LONG_WINDOW_S - now) if m["oldest_5h"] else 0
        m.pop("oldest_60"), m.pop("oldest_5h")
        m["headers"] = _headers.get(m["model"]) or {}
        out.append(m)
    out.sort(key=lambda m: -m["itpm"])
    return {"now": now, "window_s": WINDOW_S, "long_window_s": LONG_WINDOW_S, "models": out}


def recent() -> list[dict]:
    """Последние запросы с токенами (новые сверху) — для отладочной панели."""
    return list(reversed(_recent))


def record(kind: str, model: str, usage: dict) -> None:
    """
    Зафиксировать расход. Синхронная и НЕблокирующая: складывает в память сразу,
    запись в БД уходит фоновой задачей. Вызывается из стрима генерации, поэтому
    обязана быть дешёвой и не бросать исключений.
    """
    if not usage:
        return
    _recent.append({
        "ts": time.strftime("%H:%M:%S"),
        "kind": kind,
        "model": model,
        **usage,
    })
    del _recent[:-_RECENT_MAX]
    try:
        asyncio.get_running_loop().create_task(_persist(kind, model, usage))
    except RuntimeError:
        pass  # нет активного цикла (тесты/синхронный контекст) — хватит памяти


async def _persist(kind: str, model: str, usage: dict) -> None:
    """Прибавляет расход к дневному агрегату (день, модель, вид)."""
    try:
        from sqlalchemy import select

        from backend import models
        from backend.database import AsyncSessionLocal

        day = time.strftime("%Y-%m-%d")
        # Имя модели чистим от служебного префикса маршрутизации litellm_proxy/.
        model = (model or "").split("/", 1)[-1] if (model or "").startswith("litellm_proxy/") else model
        async with AsyncSessionLocal() as db:
            row = (await db.execute(
                select(models.UsageDay).where(
                    models.UsageDay.day == day,
                    models.UsageDay.model == (model or ""),
                    models.UsageDay.kind == kind,
                )
            )).scalars().first()
            if row is None:
                row = models.UsageDay(day=day, model=model or "", kind=kind)
                db.add(row)
            row.requests = (row.requests or 0) + 1
            row.prompt_tokens = (row.prompt_tokens or 0) + usage.get("prompt", 0)
            row.cached_tokens = (row.cached_tokens or 0) + usage.get("cached", 0)
            row.completion_tokens = (row.completion_tokens or 0) + usage.get("completion", 0)
            row.reasoning_tokens = (row.reasoning_tokens or 0) + usage.get("reasoning", 0)
            row.audio_tokens = (row.audio_tokens or 0) + usage.get("audio", 0)
            if usage.get("prompt", 0) > LONG_PROMPT:
                # Длинный запрос у Gemini целиком по повышенной цене — копим отдельно.
                row.long_requests = (row.long_requests or 0) + 1
                row.long_prompt_tokens = (row.long_prompt_tokens or 0) + usage.get("prompt", 0)
                row.long_cached_tokens = (row.long_cached_tokens or 0) + usage.get("cached", 0)
                row.long_completion_tokens = (row.long_completion_tokens or 0) + usage.get("completion", 0)
            await db.commit()
    except Exception:  # noqa: BLE001 — статистика не имеет права ломать чат
        logger.debug("Не удалось записать расход токенов", exc_info=True)


async def summary(db, days: int = 7) -> dict:
    """
    Сводка расхода за последние `days` дней: итоги + разбивка по дням, моделям и
    видам запроса. Отдаётся в UI (кнопка 📊 «Расход»).
    """
    from sqlalchemy import select

    from backend import models

    since = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
    rows = (await db.execute(
        select(models.UsageDay).where(models.UsageDay.day >= since)
    )).scalars().all()

    def _blank() -> dict:
        return {"requests": 0, "prompt": 0, "cached": 0, "completion": 0, "reasoning": 0}

    def _add(acc: dict, r) -> None:
        acc["requests"] += r.requests or 0
        acc["prompt"] += r.prompt_tokens or 0
        acc["cached"] += r.cached_tokens or 0
        acc["completion"] += r.completion_tokens or 0
        acc["reasoning"] += r.reasoning_tokens or 0

    total, by_day, by_model, by_kind = _blank(), {}, {}, {}
    for r in rows:
        _add(total, r)
        for bucket, key in ((by_day, r.day), (by_model, r.model or "?"), (by_kind, r.kind or "?")):
            _add(bucket.setdefault(key, _blank()), r)

    today = time.strftime("%Y-%m-%d")
    return {
        "days": days,
        "total": total,
        "today": by_day.get(today, _blank()),
        "by_day": [{"day": d, **v} for d, v in sorted(by_day.items(), reverse=True)],
        "by_model": [{"model": m, **v} for m, v in sorted(
            by_model.items(), key=lambda kv: -(kv[1]["prompt"] + kv[1]["completion"])
        )],
        "by_kind": [{"kind": k, **v} for k, v in sorted(
            by_kind.items(), key=lambda kv: -(kv[1]["prompt"] + kv[1]["completion"])
        )],
        "recent": recent()[:25],
    }
