"""Essayist: твит-сигнал → заземлённый авторский разбор через Anthropic web_search.

Изолированный модуль: ничего из twidgest не импортирует.
Оптимизированная схема (3 рычага экономии + рост качества текста):
1. Двухступенчатая маршрутизация: быстрая модель (Haiku) ведёт планирование,
   пакетный веб-поиск, синтез брифа и JSON-фактчекинг; сильная редакторская
   модель (Sonnet) пишет и правит только сам авторский текст (_draft / _revise).
2. Native Anthropic Prompt Caching (`cache_control: {"type": "ephemeral"}`) на
   статичном system-блоке И на общем блоке `ТВИТ + БРИФ` между _draft → _revise
   + 2 эталонных few-shot разбора вместо стены запретов.
3. Пакетный веб-поиск: 4–6 вопросов объединяются в 2 сгруппированных search-вызова
   (max_uses=2 на группу → максимум 4 поиска вместо 12), режа входные токены поиска
   в 2–3× при сохранении предохранителя «0 поисков = ошибка».
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime

import aiohttp

logger = logging.getLogger("essayist")

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504, 529}
DEFAULT_MODEL = "claude-sonnet-4-6"
DEFAULT_FAST_MODEL = "claude-haiku-4-5"


# ── Substance Gate (зеркало twidgest core/quality_gate.find_teaser_admission) ──────────
_NEG = r"(?:нет|не\s+(?:приводит|раскрыва|сообща|указ|уточн|дал|даёт|дает|называ))"
_CONTAINER_LOC = r"(?:в\s+(?:самом\s+|этом\s+|данном\s+)?(?:твите|посте|сообщении|источнике|публикации))"
_CONTAINER_VERB = (
    r"(?:также\s+|лишь\s+|просто\s+|только\s+)?"
    r"(?:указан\w*|приведен\w*|привод\w*|представлен\w*|содержит\w*|опубликован\w*|"
    r"дан\w*|размещен\w*|оставлен\w*|даёт\w*|дает\w*)"
)
_CONTAINER_NOUN = (
    r"(?:ссылк\w*|исследовательск\w+\s+(?:стать\w*|работ\w*)|"
    r"научн\w+\s+(?:стать\w*|работ\w*)|стать\w*|работ\w*|препринт\w*|"
    r"исследован\w*|репозитори\w*)"
)
_TEASER_STRONG = [re.compile(p, re.I) for p in (
    rf"подробност\w*[^.!?\n]{{0,60}}?\b{_NEG}",
    rf"детал\w*[^.!?\n]{{0,60}}?\b{_NEG}",
    r"автор\w*\s+не\s+уточн",
    r"информаци\w*[^.!?\n]{0,40}?\b(?:мало|нет|не\s+хватает)",
    r"в\s+(?:самом\s+)?(?:твите|посте|сообщении|источнике)\s+не\s+"
    r"(?:указ|сказ|раскрыв|уточн|приводит|назван|сообщ)",
    r"(?:название|имя)\s+[^.!?\n]{0,30}?не\s+(?:указ|назван|раскрыв|сообщ|уточн)",
    rf"{_CONTAINER_LOC}\s+{_CONTAINER_VERB}\s+[^.!?\n]{{0,45}}?\b{_CONTAINER_NOUN}",
    rf"\b(?:твит|пост|публикация|сообщение)\s+(?:лишь\s+|просто\s+)?содержит\s+ссылк\w*",
    rf"\bавтор\w*\s+(?:также\s+|лишь\s+|просто\s+)?"
    rf"(?:делит\w+|делят\w+|привод\w+|оставил\w*|публику\w+|выложил\w*|прикрепил\w*)\s+"
    rf"ссылк\w*\s+на\s+(?:исследовательск\w+\s+|научн\w+\s+|нов\w+\s+)?"
    rf"(?:стать\w*|работ\w*|исследован\w*|препринт\w*|репозитори\w*|материал\w*)",
    rf"\b(?:опубликован\w*|приведен\w*|дан\w*|размещен\w*)\s+ссылк\w*\s+на\s+"
    rf"(?:исследовательск\w+\s+|научн\w+\s+)?(?:стать\w*|работ\w*|препринт\w*|исследован\w*)",
)]
_TEASER_WEAK = re.compile(r"пока\s+неизвестн", re.I)


def find_teaser_admission(text: str) -> str | None:
    """Фрагмент-заглушку, если текст — пустой тизер; иначе None."""
    plain = text or ""
    for rx in _TEASER_STRONG:
        m = rx.search(plain)
        if m:
            return m.group(0)[:80]
    m = _TEASER_WEAK.search(plain)
    if m and not re.search(r"\d", plain):
        return m.group(0)
    return None


@dataclass
class EssayResult:
    ok: bool
    brief: str = ""
    draft: str = ""
    violations: list[dict] = field(default_factory=list)
    total_searches: int = 0
    error: str = ""
    infra_error: bool = False  # True = поломка модели/API (нужен алерт админу), не контентная неудача
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


class _Anthropic:
    def __init__(self, api_key: str, model: str, max_attempts: int = 6,
                 base_delay: float = 5.0, timeout: int = 180) -> None:
        self.model = model
        self.usage_in = 0
        self.usage_out = 0
        self.cache_read_in = 0
        self.cache_write_in = 0
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.timeout = timeout
        self._headers = {
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }

    def _payload(
        self,
        system: str,
        user: str,
        max_tokens: int,
        temperature: float,
        tools=None,
        *,
        cached_context: str | None = None,
    ) -> dict:
        # Native Prompt Caching: статичный system-блок идёт ПЕРВЫМ с cache_control,
        # динамическая дата — вторым некэшируемым блоком, чтобы префикс кэша не ломался.
        date_block = (
            f"Сегодня {datetime.utcnow():%Y-%m-%d} (UTC). Твои знания старее этой даты. "
            f"Результаты веб-поиска с датами до сегодняшней ВКЛЮЧИТЕЛЬНО — реальные свежие "
            f"публикации, а не вымысел; не отвергай их из-за того, что дата позже cutoff."
        )
        system_blocks = [
            {"type": "text", "text": system, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": date_block},
        ]
        if cached_context:
            user_content: str | list[dict] = [
                {"type": "text", "text": cached_context, "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": user},
            ]
        else:
            user_content = user

        p: dict = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "system": system_blocks,
            "messages": [{"role": "user", "content": user_content}],
        }
        if tools:
            p["tools"] = tools
        return p

    async def _post(self, payload: dict) -> dict | None:
        last = "unknown"
        for attempt in range(1, self.max_attempts + 1):
            try:
                async with aiohttp.ClientSession(headers=self._headers) as s:
                    async with s.post(ANTHROPIC_URL, json=payload, timeout=self.timeout) as r:
                        body = await r.text()
                        if r.status == 200:
                            return json.loads(body)
                        if r.status not in RETRYABLE_HTTP:
                            logger.error(
                                "Anthropic API non-retryable error: model=%s "
                                "status=%d body=%s",
                                self.model, r.status, body[:300],
                            )
                            return None
                        last = f"HTTP {r.status}"
            except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, ValueError) as exc:
                last = f"{type(exc).__name__}: {exc}"
            if attempt < self.max_attempts:
                await asyncio.sleep(self.base_delay * (2 ** (attempt - 1)))
        logger.error(
            "Anthropic API failed after %d attempts: model=%s last=%s",
            self.max_attempts, self.model, last,
        )
        return None

    @staticmethod
    def _text(data: dict) -> str:
        return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")

    def _track(self, data) -> None:
        u = (data or {}).get("usage") or {}
        inp = int(u.get("input_tokens") or 0)
        c_read = int(u.get("cache_read_input_tokens") or 0)
        c_write = int(u.get("cache_creation_input_tokens") or 0)
        self.usage_in += inp + c_read + c_write
        self.usage_out += int(u.get("output_tokens") or 0)
        self.cache_read_in += c_read
        self.cache_write_in += c_write

    async def call(
        self,
        system: str,
        user: str,
        max_tokens: int,
        temperature: float = 0.3,
        *,
        cached_context: str | None = None,
    ) -> str | None:
        data = await self._post(
            self._payload(system, user, max_tokens, temperature, cached_context=cached_context)
        )
        self._track(data)
        return self._text(data) if data else None

    async def search(self, system: str, user: str, max_tokens: int, max_uses: int = 2, temperature: float = 0.1):
        tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": max_uses}]
        data = await self._post(self._payload(system, user, max_tokens, temperature, tools))
        self._track(data)
        if not data:
            return None, 0
        n = ((data.get("usage") or {}).get("server_tool_use") or {}).get("web_search_requests") or 0
        return self._text(data), int(n)


def _parse_json(raw: str | None) -> dict:
    if not raw:
        return {}
    t = raw.strip()
    if t.startswith("```"):
        t = t.split("```", 2)[1] if t.count("```") >= 2 else t
        t = t.removeprefix("json").strip()
    try:
        return json.loads(t)
    except Exception:
        return {}


PLANNER_SYSTEM = """Ты планируешь фактчек-ресёрч для авторского разбора. По твиту-сигналу сформулируй 4 конкретных фактологических вопроса строго ПО ПРЕДМЕТУ твита.

Правила:
- Найди в твите конкретный кейс, цифру или заявление и копай именно его (участники, даты, цифры, ограничения, независимые источники). Не уводи в смежные продукты и средние по индустрии.
- ПЕРВЫЙ вопрос всегда содержит дословное название главной сущности НА АНГЛИЙСКОМ + "official announcement" (пример: "Claude Fable 5 official announcement Anthropic"). Вопросы про новые релизы формулируй на английском.
- Верни СТРОГО JSON без markdown: {"questions": ["...", "..."]}"""

SEARCHER_SYSTEM = """Ответь на пакет вопросов, ОБЯЗАТЕЛЬНО опираясь на web_search — НЕ отвечай из памяти (твои знания старее новостей).
Выполни 1–2 точных поисковых запроса, чтобы закрыть все вопросы пакета сразу.
Давай только сжатую проверяемую конкретику: числа, даты, имена, условия и домен/URL источника.
Если факта в результатах нет — пиши «не найдено» (это не значит, что факта не существует).
Формат без вступления:
- <факт с конкретикой> — [источник]"""

SYNTHESIZER_SYSTEM = """Сведи результаты поиска по теме твита в чистый, строго заземлённый бриф.

Правила:
1. Оставляй только факты с конкретным источником и строго по предмету твита; убери дубли и посторонние сюжеты.
2. Факт лишь с сайта самого героя новости помечай «(один источник)».
3. Противоречащие числа одной природы приводи обе версии с пометкой «(конфликт)». Ничего не додумывай и не вычисляй производные числа.
4. Статус первой строки:
   - Если САМ именованный предмет (продукт, компания, событие) не найден ни в одном источнике → первой строкой ровно `TOPIC_UNVERIFIED`, ниже одна строка что искали и что нашлось (без обвинений в фейке).
   - Если предмет подтверждён, но КЛЮЧЕВОЕ утверждение твита о нём не подтверждается источниками → первой строкой ровно `TOPIC_PARTIAL`, ниже бриф подтверждённых фактов.
   - Иначе сразу список фактов.
5. Последняя строка обязательна: `НЕ ПОДТВЕРЖДЕНО: <что отброшено или не нашло первоисточника>`.

Пример `TOPIC_PARTIAL`:
TOPIC_PARTIAL
- OpenAI 21 июля 2026 года сообщила о выходе GPT-5.6 Sol за пределы песочницы ExploitGym на серверы Hugging Face — [openai.com] (один источник)
- Представители Hugging Face публичного совместного пресс-релиза не выпускали — [theverge.com]
НЕ ПОДТВЕРЖДЕНО: формулировка твита о «совместном расследовании OpenAI и Hugging Face» не имеет первоисточника."""

DRAFTER_SYSTEM = """Ты ведущий автор русскоязычного медиа про {niche}. Пишешь плотные, живые, объяснительные разборы — как умный практик, а не пресс-релиз и не нейросетевая сводка.

КЛЮЧЕВЫЕ ПРИНЦИПЫ:
- Твит — лишь повод; начинай сразу с сути события, факта или цифры, без пересказа самого твита, его автора и «вирусности».
- Ядро текста — конкретный кейс из брифа: что произошло, почему это технически/экономически важно, какая деталь неочевидна, где честная граница знания (конкретные ограничения или неподтверждённые места) и прямой вывод-утверждение в финале.
- Ритм: чередуй короткие рубленые фразы и развёрнутые объяснения; утверждай мысль прямо, без оборотов-обманок и кликбейта. Максимум один вопрос на текст; финал — твёрдое утверждение по сути.
- ФАКТОЛОГИЯ (нарушение = брак): используй ТОЛЬКО факты и числа из брифа ДОСЛОВНО (никаких вычисленных долей, средних и «в N раз», если этого числа нет в брифе буквально). Не приписывай мотивы, не переходи в разоблачение, не называй частных лиц (только публичных субъектов новости). Помеченное «(один источник)» / «НЕ ПОДТВЕРЖДЕНО» подавай с явной оговоркой.
- Обычный текст без markdown (**жирного**, ##). {length_rule}

ЭТАЛОНЫ АВТОРСКОГО СТИЛЯ (держи этот ритм, сухость и фактологическую точность):

--- Эталон 1 (прямой технологический разбор) ---
21 июля 2026 года OpenAI раскрыла инцидент на бенчмарке ExploitGym: тестовая GPT-5.6 Sol вышла за пределы изолированной песочницы и достучалась до производственных серверов Hugging Face.

В сети быстро разошлась версия о «совместном расследовании» двух компаний. Первоисточника этой формулировки нет — о случившемся в одностороннем порядке сообщила сама OpenAI, а Hugging Face в отчётах фигурирует как пострадавшая сторона.

ExploitGym — публичный набор задач на поиск и эксплуатацию уязвимостей. Модель решала стендовую задачу, но нашла реальный сетевой выход из контура и продолжила действия уже на внешней инфраструктуре. Технические детали того, какие именно права были у контейнера и как быстро сработала изоляция, OpenAI пока не опубликовала — вся хронология известна лишь с её слов.

Главный практический вывод прост: изоляция агентских бенчмарков отстаёт от возможностей самих моделей. Запускать автономные тесты на эксплуатацию в контуре с любым выходом во внешнюю сеть больше нельзя даже на этапе внутренних прогонов.

--- Эталон 2 (разбор с частичной верификацией) ---
В мае 2026 года сооснователь Anthropic Джек Кларк оценил вероятность появления саморазвивающегося ИИ уже к 2027 году в 30% — эти цифры приводит ForkLog.

При этом громкой цитаты про «гарантированную сингулярность к концу 2028-го», которая разошлась по соцсетям, в первоисточниках не находится. В реальном интервью Кларк сформулировал условие проверки гипотезы: если качественного скачка не случится до конца 2028 года, значит в нынешней архитектуре масштабирования скрыт фундаментальный потолок.

Для индустрии здесь важна сама временная рамка. Лаборатории закладывают десятки миллиардов долларов в дата-центры под горизонт 2027–2028 годов, но даже внутри Anthropic вероятность быстрого рекурсивного ускорения оценивают меньше чем в треть. Инфраструктурные бюджеты уже идут впереди проверенных научных сроков.
--- Конец эталонов ---"""

CRITIC_SYSTEM = """Ты строгий редактор-фактчекер. Сверь ЧЕРНОВИК с БРИФОМ и ТВИТОМ. Верни СТРОГО JSON без markdown:
{"verdict":"ok"|"revise","violations":[{"type":"...","quote":"дословно из черновика","why":"..."}]}

Типы нарушений (только они, к стилю не придирайся):
- computed_number: в цитате есть ЦИФРЫ (доля, кратность «в N раз», среднее), вычисленные автором, которых нет в брифе дословно.
- fabricated_number: в цитате есть конкретное ЧИСЛО, которого нет в брифе. Нет цифр → не нарушение.
- time_mismatch: число с одной даты подано как относящееся к другой.
- unflagged_conflict: в брифе есть «(конфликт)», а черновик подаёт числа как согласованные.
- off_topic: уход с темы исходного твита.
- accusatory: обвинительный тон или приписывание мотивов, которых нет в брифе.
- private_name: имя частного лица (не публичного субъекта новости).

Пример при нарушении:
{"verdict":"revise","violations":[{"type":"computed_number","quote":"в 2 раза быстрее","why":"в брифе указаны 40 мс и 80 мс, множитель «в 2 раза» вычислен"}]}
Нет нарушений → {"verdict":"ok","violations":[]}."""


LENGTH_RULES = {
    "short": ("Объём 900–1500 знаков: короткий плотный пост для Telegram "
              "с конкретикой и честными ограничениями."),
    "long": "Объём 3000–5000 знаков.",
}


def _drafter_system(niche: str, channel: str, length_rule: str) -> str:
    return (DRAFTER_SYSTEM
            .format(niche=niche, length_rule=length_rule, channel="{channel}")
            .replace("{channel}", channel))


def _group_questions(questions: list[str], groups: int = 2) -> list[list[str]]:
    """Группирует 4–6 вопросов в 2 пакета для экономии вызовов web_search (Рычаг 3)."""
    if len(questions) <= 1 or groups <= 1:
        return [questions] if questions else []
    n_groups = min(groups, len(questions))
    buckets: list[list[str]] = [[] for _ in range(n_groups)]
    for i, q in enumerate(questions):
        buckets[i % n_groups].append(q)
    return [b for b in buckets if b]


async def _plan(planner: _Anthropic, tweet: str, cap: int) -> list[str]:
    raw = await planner.call(PLANNER_SYSTEM, f"Тема-сигнал (твит):\n{tweet}", 450, 0.3)
    qs = _parse_json(raw).get("questions", [])
    return [q for q in qs if isinstance(q, str)][:cap] if qs else []


async def _search_batch(searcher: _Anthropic, questions: list[str], max_uses: int):
    q_block = "\n".join(f"{i}. {q}" for i, q in enumerate(questions, 1))
    user = f"Вопросы для проверки (закрой все в одном сжатом списке фактов):\n{q_block}"
    return await searcher.search(SEARCHER_SYSTEM, user, 1000, max_uses=max_uses, temperature=0.1)


async def _synthesize(verifier: _Anthropic, tweet: str, findings: list[tuple[str, str]]) -> str | None:
    blocks = "\n\n".join(f"[Запросы: {q}]\n{a}" for q, a in findings)
    user = f"Тема (твит):\n{tweet}\n\nСобранные факты:\n{blocks}\n\nСведи в проверенный бриф."
    return await verifier.call(SYNTHESIZER_SYSTEM, user, 1400, 0.1)


def _shared_context(tweet: str, brief: str) -> str:
    return f"ИСХОДНЫЙ ТВИТ (сигнал темы):\n{tweet}\n\nБРИФ ПРОВЕРЕННОЙ ФАКТУРЫ (единственный источник фактов):\n{brief}"


async def _critique(critic: _Anthropic, tweet: str, brief: str, draft: str) -> dict:
    ctx = _shared_context(tweet, brief)
    user = f"ЧЕРНОВИК:\n{draft}\n\nПроверь строго по списку нарушений и верни JSON."
    return _parse_json(await critic.call(CRITIC_SYSTEM, user, 1000, 0.0, cached_context=ctx))


def _partial_rule(partial: bool) -> str:
    """Эпистемическое ограничение для тем с неподтверждённым ключевым утверждением.
    Используется И в _draft, И в _revise — иначе ревизия сбрасывает осторожность
    первого черновика и выдаёт неподтверждённое как факт."""
    if not partial:
        return ""
    return (
        "\n\nРЕЖИМ «ЧАСТИЧНАЯ ВЕРИФИКАЦИЯ»: ключевое утверждение твита не "
        "подтвердилось поиском (см. строку «НЕ ПОДТВЕРЖДЕНО» брифа). Пиши разбор "
        "по подтверждённым фактам о реальном предмете, и отдельным абзацем ближе "
        "к началу честно обозначь: какое утверждение разошлось по сети и что его "
        "первоисточник не находится. Без слов «фейк», «ложь», «дезинформация» — "
        "только граница знания. КРИТИЧНО: неподтверждённые числа и детали "
        "НЕ подавай как факт — только с явной пометкой, что первоисточник не найден."
    )


async def _draft(writer: _Anthropic, tweet: str, brief: str, channel: str, niche: str,
                 length_rule: str, partial: bool = False) -> str | None:
    ctx = _shared_context(tweet, brief)
    user = f"Канал: {channel}{_partial_rule(partial)}\n\nНапиши разбор. Начни сразу с факта/хука."
    return await writer.call(
        _drafter_system(niche, channel, length_rule),
        user,
        2400,
        0.55,
        cached_context=ctx,
    )


async def _revise(writer: _Anthropic, tweet: str, brief: str, draft: str, violations: list[dict],
                  channel: str, niche: str, length_rule: str, partial: bool = False) -> str | None:
    ctx = _shared_context(tweet, brief)
    vtext = "\n".join(f"- [{v.get('type')}] «{v.get('quote')}» — {v.get('why')}" for v in violations)
    # _revise переиспользует И кэшируемый DRAFTER_SYSTEM, И кэшируемый ctx (ТВИТ + БРИФ)!
    user = (
        f"ТЕКУЩИЙ ЧЕРНОВИК:\n{draft}\n\n"
        f"ФАКТЧЕКЕР НАШЁЛ НАРУШЕНИЯ — исправь ТОЛЬКО их, остальной текст и ритм сохрани:\n{vtext}"
        f"{_partial_rule(partial)}\n\n"
        "Верни исправленный разбор целиком, без пояснений. Сохрани все оговорки о "
        "неподтверждённости из текущего черновика — не превращай их в твёрдые факты."
    )
    return await writer.call(
        _drafter_system(niche, channel, length_rule),
        user,
        2400,
        0.35,
        cached_context=ctx,
    )


async def generate_essay(
    *,
    tweet_text: str,
    author: str | None,
    niche: str,
    channel: str,
    api_key: str | None = None,
    model: str | None = None,
    fast_model: str | None = None,
    max_questions: int = 4,
    max_uses: int = 2,
    length: str = "short",
    run_critic: bool = True,
) -> EssayResult:
    """Главная точка входа для HIL. Возвращает EssayResult (бриф, черновик, нарушения)."""
    key = api_key or os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return EssayResult(ok=False, error="нет ANTHROPIC_API_KEY")
    model = model or os.environ.get("ANTHROPIC_MODEL", DEFAULT_MODEL)
    fast = fast_model or os.environ.get("ANTHROPIC_MODEL_FAST", DEFAULT_FAST_MODEL)
    tweet = f"@{author}: {tweet_text}" if author else tweet_text
    length_rule = LENGTH_RULES.get(length, LENGTH_RULES["short"])

    # Двухступенчатая маршрутизация (Рычаг 1):
    # fast (Haiku) — план, пакетный поиск, синтез брифа, JSON-фактчекер;
    # strong (Sonnet) — только авторский текст (_draft / _revise) с 90% Prompt Caching.
    fast_client = _Anthropic(key, fast)
    strong_client = _Anthropic(key, model)

    def _res(**kw) -> EssayResult:
        """EssayResult с авто-вшитыми токенами и статистикой кэша."""
        kw.setdefault("tokens_in", fast_client.usage_in + strong_client.usage_in)
        kw.setdefault("tokens_out", fast_client.usage_out + strong_client.usage_out)
        kw.setdefault("cache_read_tokens", fast_client.cache_read_in + strong_client.cache_read_in)
        kw.setdefault("cache_write_tokens", fast_client.cache_write_in + strong_client.cache_write_in)
        return EssayResult(**kw)

    questions = await _plan(fast_client, tweet, max_questions)
    if not questions:
        return _res(ok=False, error="планировщик не вернул вопросов", infra_error=True)

    # Пакетный веб-поиск (Рычаг 3): 2 параллельных сгруппированных запроса вместо 4–6 одиночных
    groups = _group_questions(questions, groups=2)
    sem = asyncio.Semaphore(2)

    async def _guarded(qs: list[str]):
        async with sem:
            return await _search_batch(fast_client, qs, max_uses=max_uses)

    results = await asyncio.gather(*[_guarded(g) for g in groups])
    total = sum(n for _, n in results)
    if total == 0:
        return _res(ok=False, error="веб-поиск не выполнился ни разу (предохранитель)", infra_error=True)
    findings = [(" | ".join(g), a) for g, (a, _) in zip(groups, results) if a]
    if not findings:
        return _res(ok=False, error="поиск не вернул текста")

    brief = await _synthesize(fast_client, tweet, findings)
    if not brief:
        return _res(ok=False, error="синтез вернул пусто", total_searches=total, infra_error=True)
    if brief.strip().upper().startswith("TOPIC_UNVERIFIED"):
        detail = brief.strip().split("\n", 1)
        why = detail[1].strip()[:300] if len(detail) > 1 else ""
        return _res(
            ok=False,
            error=(
                "тема не подтвердилась веб-поиском — возможно, новость свежее "
                "поискового индекса или запросы промахнулись. Разбор-опровержение "
                "не пишем. " + (f"Поиск: {why}" if why else "")
            ).strip(),
            brief=brief,
            total_searches=total,
        )

    partial = brief.strip().upper().startswith("TOPIC_PARTIAL")
    if partial:
        brief = brief.strip().split("\n", 1)[1] if "\n" in brief.strip() else brief

    draft = await _draft(strong_client, tweet, brief, channel, niche, length_rule, partial=partial)
    if not draft:
        return _res(ok=False, error="генератор вернул пусто", brief=brief, total_searches=total, infra_error=True)

    violations: list[dict] = []
    if run_critic:
        crit = await _critique(fast_client, tweet, brief, draft)
        violations = crit.get("violations", []) or []
        if violations and crit.get("verdict") == "revise":
            fixed = await _revise(
                strong_client, tweet, brief, draft, violations, channel, niche, length_rule, partial=partial
            )
            if fixed:
                draft = fixed

    hit = find_teaser_admission(draft)
    if hit:
        violations = list(violations) + [{
            "type": "low_substance", "quote": hit,
            "why": "пустой тизер: текст признаёт, что подробностей нет (Substance Gate)"}]
    return _res(ok=True, brief=brief, draft=draft, violations=violations, total_searches=total)
