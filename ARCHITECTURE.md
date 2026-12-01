# Архитектура Essayist Bot

## Обзор и принцип изоляции

Essayist — отдельный бот и отдельный процесс, намеренно **не** встроенный в
Twidgest. Причина: Twidgest — это продакшн multi-tenant SaaS, обслуживающий
каналы клиентов. Essayist — инструмент глубоких авторских разборов поверх ленты
кандидатов. Их разделение означает: баг или перезапуск Essayist физически не
может затронуть автопубликацию Twidgest.

Связь между ними **односторонняя и только на чтение**: Essayist открывает базу
Twidgest в режиме `mode=ro` (read-only) и берёт оттуда твиты-кандидаты,
карточки предложки (`pending_posts`) и метаданные каналов. Записать в базу
Twidgest он не может в принципе — даже при баге попытка записи отклоняется SQLite.

```mermaid
flowchart LR
    TW[(Twidgest SQLite<br/>read-only)] -->|кандидаты, предложка, каналы| EB[Essayist Bot]
    EB -->|план/поиск/синтез/черновик/критик| OR["OpenRouter API<br/>chat/completions + plugins:web"]
    OR --> EB
    EB -->|карточка с кнопками| ADM[Владелец / Админ в Telegram]
    ADM -->|Опубликовать| CH[Канал]
    EB -->|свои данные + cost_usd| ES[(Essayist SQLite)]
```

## Модули

- **`essayist.py`** — движок. Одна точка входа `generate_essay(...) -> EssayResult`.
  Импортирует только `aiohttp`, не зависит ни от чего из Twidgest. Содержит единый
  HTTP-клиент `_OpenRouter` (ретраи с экспоненциальным бэкоффом на 408/429/5xx/529,
  защиту цены `provider.sort="price"`, плагин веб-поиска и парсер `url_citation`),
  системные промпты всех шагов и пайплайн генерации.
- **`candidates.py`** — read-only доступ к базе Twidgest (`list_channels`,
  `top_candidates`, `get_by_tweet`, `get_by_pending_post`, `get_channel`).
- **`store.py`** — собственная SQLite. Класс `Store`: создание/чтение черновиков,
  статус-машина публикации, квоты пользователей, автоподбор по каналам, дедуп и
  таблица фактических расходов `essay_costs` (с `cost_usd`).
- **`bot.py`** — aiogram-приложение: команды `/start` (включая deep-link мост из
  предложки Twidgest `essay_p<id>` и `essay_<cid>_<tid>`), `/essay`, `/timer`,
  `/costs`, обработчики кнопок и фоновый таймер автоподбора.

## Пайплайн генерации (essayist.py)

`generate_essay` выполняет 6 шагов + жёсткий предохранитель веб-поиска:

1. **PLANNER** (`OPENROUTER_MODEL_FAST`) — по твиту формулирует 4 конкретных
   фактологических вопроса строго по предмету твита (первый запрос всегда на
   английском с официальным названием сущности).
2. **SEARCHER** (`OPENROUTER_MODEL_FAST` + штатный плагин OpenRouter
   `"plugins": [{"id": "web", "max_results": 5}]`) — параллельно (2 сгруппированных
   пакета под семафором=2) ищет первоисточники и извлекает реальные цитаты
   `message.annotations` (`type == "url_citation"`, очищенные от `utm_*` меток URL,
   заголовки и сниппеты).
3. **Жёсткий предохранитель** — если суммарно по всем пакетам SEARCHER получено `0`
   реальных веб-источников (`url_citation`), генерация немедленно прерывается без
   выдумки, а списанный разбор возвращается пользователю (`refund_essay`). Ссылки,
   сгенерированные моделью «из головы» без `url_citation`, предохранитель не обходят.
4. **SYNTHESIZER** (`OPENROUTER_MODEL_CRITIC`) — сводит ответы поиска и очищенные
   `url_citation` в проверенный бриф: отбрасывает факты без источника, помечает
   «(один источник)» и «(конфликт)», ничего не вычисляет сам.
5. **DRAFTER** (`OPENROUTER_MODEL_STRONG`) — пишет авторский разбор с опорой на
   2 few-shot эталона стиля и кэшированием общего блока `ТВИТ + БРИФ`.
6. **CRITIC** (`OPENROUTER_MODEL_CRITIC`) — строгий JSON-фактчекер (`computed_number`,
   `fabricated_number`, `time_mismatch`, `unflagged_conflict`, `off_topic`,
   `accusatory`, `private_name`). При вердикте `revise` запускается точечная правка
   **REVISE** (`OPENROUTER_MODEL_STRONG`), переиспользующая кэш `DRAFTER_SYSTEM` и
   `ТВИТ + БРИФ`. Финальный текст дополнительно проверяется зеркалом Substance Gate.

`EssayResult(ok, brief, draft, violations, total_searches, error, tokens_in, tokens_out, cost_usd)` — результат.

### Эпистемика: TOPIC_UNVERIFIED и TOPIC_PARTIAL

SYNTHESIZER различает три исхода:
- предмет и утверждение подтверждены → обычный бриф;
- **TOPIC_PARTIAL**: именованная сущность найдена, но ключевое утверждение твита о ней
  не подтверждается → бриф подтверждённых фактов + строка `НЕ ПОДТВЕРЖДЕНО: <что>`.
  `generate_essay` передаёт `partial=True` и в `_draft`, и в `_revise`: разбор по
  подтверждённым фактам с явной границей знания, без обвинений в «фейке»;
- **TOPIC_UNVERIFIED**: сама сущность/событие не находятся → честный отказ без
  разбора-опровержения и с возвратом квоты.

### Трёхступенчатое разделение моделей и защита цены OpenRouter

Все запросы идут в единый `https://openrouter.ai/api/v1/chat/completions` с
маршрутизацией по минимальной цене провайдера:
```json
"provider": {"sort": "price", "allow_fallbacks": true}
```
Это защищает от скачков цены в 3–10× при 429 у дешёвого провайдера, сохраняя при
этом отказоустойчивость.

| Уровень | Переменная `.env` | Дефолт | Шаги пайплайна |
|---|---|---|---|
| Быстрый | `OPENROUTER_MODEL_FAST` | `google/gemini-2.5-flash-lite` | PLANNER, SEARCHER (+ `plugins: web`) |
| Критик | `OPENROUTER_MODEL_CRITIC` | `google/gemini-2.5-flash` | SYNTHESIZER, CRITIC (JSON-фактчек) |
| Авторский | `OPENROUTER_MODEL_STRONG` | `deepseek/deepseek-v3.2-exp` | DRAFTER, REVISE (для премиум-редактуры можно поставить `anthropic/claude-sonnet-4.5`) |
| Фолбэк слага | `OPENROUTER_MODEL_FALLBACK` | `deepseek/deepseek-v3.2` | Автоподхват при HTTP 404 `No endpoints found` |

## Поток HIL и мост с Twidgest (bot.py)

Ручной путь (`/essay`), переход одной кнопкой из карточки предложки Twidgest
(`/start essay_p<pending_id>` или `/start essay_<channel_id>_<tweet_id>`) и
автоматический таймер сходятся в одной карточке:

```
кандидат -> generate_essay -> store.record_cost(cost_usd)
         -> store.create_draft (status=pending)
         -> черновик кусками + карточка с кнопками владельцу
```

## Переменные окружения

| Переменная | Назначение |
|---|---|
| `TELEGRAM_BOT_TOKEN` | токен Essayist-бота (BotFather) |
| `ADMIN_USER_ID` | Telegram ID суперадмина |
| `TWIDGEST_DB` | путь к SQLite Twidgest (открывается строго `mode=ro`) |
| `ESSBOT_DB` | путь к собственной SQLite |
| `OPENROUTER_API_KEY` | единый ключ OpenRouter API |
| `OPENROUTER_MODEL_FAST` | быстрая модель для PLANNER и SEARCHER |
| `OPENROUTER_MODEL_CRITIC` | модель для SYNTHESIZER и JSON-фактчека CRITIC |
| `OPENROUTER_MODEL_STRONG` | редакторская модель для DRAFTER и REVISE |
| `OPENROUTER_MODEL_FALLBACK` | резервная модель при HTTP 404 мёртвого слага |
| `OPENROUTER_PROVIDER_SORT` | сортировка провайдеров (`price` по умолчанию, `off` — выкл) |
| `OPENROUTER_ALLOW_FALLBACKS` | разрешать ли фолбэк провайдеров (`true` по умолчанию) |
| `OPENROUTER_WEB_MAX_RESULTS` | `max_results` плагина `web` (по умолчанию `5`) |
| `OPENROUTER_WEB_ENGINE` | опциональный поисковый движок OpenRouter (`parallel`, `exa` и т.д.) |

## Точный учёт себестоимости в USD (`/costs`)

- `_OpenRouter._track` считывает фактическое поле `usage.cost` (в USD), которое
  OpenRouter возвращает в каждом ответе (включая стоимость токенов, скидку кэша и
  стоимость веб-поиска). Если конкретный провайдер не прислал `usage.cost`,
  включается точный расчётный фолбэк `estimate_fallback_cost_usd` по тарифам модели.
- `generate_essay` суммирует `cost_usd` всех трёх клиентов (`fast`, `critic`,
  `strong`) в `EssayResult.cost_usd`.
- Каждая генерация (включая неудачные) сохраняется в `essay_costs` с колонкой
  `cost_usd REAL DEFAULT 0.0` (автомиграция SQLite `ALTER TABLE essay_costs ADD COLUMN cost_usd REAL DEFAULT 0.0`
  идемпотентна и сохраняет обратную совместимость со старыми записями через `legacy_*`).
- Команда `/costs [days]` выводит реальную себестоимость по каналам в USD, среднюю
  цену одного разбора и проекцию себестоимости пакета из 20 разборов против `1490⭐`:
  на связке `gemini-2.5-flash-lite` + `deepseek-v3.2` + `plugins:web` себестоимость
  1 разбора составляет **~$0.012–$0.025** (**~$0.24–$0.50** за пакет 20 разборов
  вместо прежних **$2.10–$3.20** на прямом Sonnet + Anthropic web_search).
