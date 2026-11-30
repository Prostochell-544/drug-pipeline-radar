# Бриф: Python-часть «Радара» (`radar-ingest`, `radar-ui`)

Для участника команды, который ведёт сбор данных и интерфейс. Ядро на Rust
(`radar-core`) ведёт вторая сторона. Работать можно параллельно: всё, что
отдаёт ядро, уже описано контрактом и есть в фикстурах.

Сначала прочитать: [CONTRIBUTING.md](../../CONTRIBUTING.md) (правила данных),
[contracts/README.md](../../contracts/README.md) (форматы обмена). Если работаете
с ИИ-ассистентом — дайте ему эти два файла и этот бриф как контекст.

## 1. Что уже есть

| Файл | Состояние |
|---|---|
| `radar-ingest/radar_db.py` | готов: миграции, запись `snapshots` / `raw_records` / `source_fetches` / `staged_records` с проверками контракта |
| `radar-ingest/seed_prostate.py` | готов: импорт эталона РПЖ (7 листов xlsx + узлы маршрута) |
| `radar-ingest/cli.py` | `seed` работает; `run-weekly` — заглушка (exit 2) |
| `radar-ingest/adapters/`, `excel_io.py`, `hooks.py`, `llm_extractor.py` | пустые модули с описанием |
| `radar-ui/app.py` | stdlib-сервер: `/api/stats`, `/api/nodes`, `/api/node/<id>` |
| `radar-ui/build_pathway.py` → `pathway_interactive.html` | кликабельная схема маршрута РПЖ, тянет данные узла из `/api/node/<id>` |
| `contracts/fixtures/*` | синтетические примеры всех JSON-документов |
| `radar-core` | `migrate`, `validate`, `stats`, `schema`, `score` работают; `process` / `release` / `simulate` принимают итоговые флаги, но пока возвращают **exit 2** |

## 2. Граница с ядром

```
адаптер ──► data/snapshots/<дата>/<источник>/…   (сырые ответы, побайтно)
        ──► raw_records        (radar_db.insert_raw_record)
        ──► staged_records     (radar_db.stage_record, статус PENDING, формат StagedRecord)
        ──► source_fetches     (radar_db.record_fetch: OK / EMPTY / FAILED / BLOCKED / …)
radar-core process  ──► molecules, trials, trial_endpoints, events, rf_context
radar-core release  ──► ReleaseReport (JSON) ──► UI, Excel, хуки
radar-core simulate ──► SimulateReport (JSON) ──► ползунки UI, автосверка Excel
```

Python **не пишет** канонические таблицы (`molecules`, `trials`, `events` …),
**не присваивает** `canonical_id`, **не сшивает** молекулы между реестрами и
**не считает** скоринг и фармакоэкономику — это ядро. Python передаёт сырые
названия, коды разработки и подсказки (`modality_hint`, `cohort_hint`,
`disease_state_hint`).

Вызов ядра — только через подпроцесс с `--json`:

| Команда | Ответ | Пока не реализована (exit 2) |
|---|---|---|
| `radar-core --db <путь> process --snapshot <id> --json` | отчёт обработки | пропустить шаг, предупреждение в сводке |
| `radar-core --db <путь> release --from YYYY-MM-DD --to YYYY-MM-DD --top 5 --json` | `ReleaseReport` | UI: взять `contracts/fixtures/release_report.json` с плашкой «ДЕМО-ДАННЫЕ» |
| `radar-core --db <путь> simulate --scenario BASE --price … --share … --launch-year … --json` | `SimulateReport` | UI: `contracts/fixtures/simulate_report.json` с плашкой «ДЕМО-ДАННЫЕ» |
| `radar-core --db <путь> validate --json` | отчёт проверок | — |
| `radar-core [--config <toml>] score --input <файл> --json` | `ScoreReport` (оценка по готовым баллам, без БД) | — |

Путь к бинарнику — `RADAR_CORE_BIN` (по умолчанию `radar-core/target/release/radar-core[.exe]`,
затем `…/debug/…`). Коды возврата: 0 — успех, 1 — ошибка, 2 — не реализовано.
Совет: одна обёртка `radar-ingest/core_client.py` с функциями `release()`,
`simulate()`, `process()`, которая проверяет ответ по JSON Schema и умеет
режим фикстур.

### Оценка кандидатов в ответе `release`

Методика — [docs/methodology/scoring.md](../methodology/scoring.md). Прежние поля
кандидата (`score`, `decision`, `score_components`) не изменились по смыслу и
формату, версия контракта осталась 1. Что добавилось:

* `score_components` — теперь пять блоков: `CLINICAL_SIGNAL`, `COHORT_NEED_RF`,
  `COMPETITIVE_WINDOW`, `IP_RF`, `IZVARINO_FIT`. Сумма `contribution` по-прежнему
  равна `score`.
* Необязательное поле `score_breakdown`:
  * `potential_score` — балл 0–100, может быть `null`;
  * `data_confidence` — полнота данных, %;
  * `missing_criteria` — какие критерии пропущены и их суммарный вес;
  * `gate` — стоп-факторы: `status` равен `PASS`, `WATCH` или `REJECT`, в `triggers`
    у каждого сработавшего фактора есть код, объяснение и ссылки;
  * `tier` — `TIER_A`, `TIER_B` или `TIER_C`;
  * `decision` и `decision_reason` — рекомендация и её объяснение;
  * `blocks[].criteria[]` — 16 подкритериев: балл 0–5 или `null`, вклад, статус
    `OBSERVED`/`ESTIMATED`/`MISSING`, причина, ссылка;
  * `log` — расчёт по шагам, текстом.
* Порядок кандидатов: по `tier` (A → C), внутри — по убыванию `score`.
* Код должен работать и без `score_breakdown`: в старых ответах поля нет.

Рекомендации `decision` по рангам:

| Ранг | Значение | Смысл |
|---|---|---|
| `TIER_A` | `DEVELOP` | собственная разработка |
| `TIER_A` | `LICENSE` | лицензирование |
| `TIER_A` | `MANUFACTURE` | контрактное производство |
| `TIER_B` | `WATCH` | следить за новыми данными |
| `TIER_C` | `DEPRIORITIZE` | в архив |

В фикстуре [release_report.json](../../contracts/fixtures/release_report.json) три
синтетических кандидата, по одному на каждый ранг. У `examplecel` `DataConfidence`
50%, у него явно помечены пропуски и сработал стоп-фактор `LOW_DATA_CONFIDENCE`.

## 3. Задачи

Порядок — по зависимостям. Каждая задача — отдельная ветка и PR.

### Этап 2. Сбор данных

**T1. Общий HTTP-клиент** (`radar-ingest/net.py`)
* `httpx.Client(trust_env=True)` — прокси из `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY`;
  CA из `SSL_CERT_FILE` или `REQUESTS_CA_BUNDLE`, если заданы.
* Таймауты, повторы с экспоненциальной паузой на 429/5xx (учитывать `Retry-After`),
  ограничение частоты на источник; нейтральный `User-Agent` вида `pharma-radar/0.1`
  (без имён и почты участников).
* Сохранение каждого ответа побайтно в `data/snapshots/<YYYY-MM-DD>/<source>/NNN.<ext>` +
  `manifest.json` (URL без ключей API, время, HTTP-статус, SHA-256 файла).
* Режим `--offline`: сеть не трогается, источники получают `SKIPPED_OFFLINE`,
  обработка идёт по уже сохранённым срезам.
* Готово, когда: тесты на подставном транспорте (`httpx.MockTransport`) покрывают
  повторы, прокси-переменные, офлайн и то, что ключ API не попадает в манифест.

**T2. `adapters/ctgov.py` — ClinicalTrials.gov API v2**
* `GET https://clinicaltrials.gov/api/v2/studies` с `query.cond` / `query.intr`,
  `filter.advanced=AREA[LastUpdatePostDate]RANGE[<from>,<to>]`, `pageSize`,
  пагинация по `nextPageToken`.
* Одна сырая запись на исследование (`external_id` = NCT-номер). `StagedRecord`
  `TRIAL`: фаза из `designModule.phases` (`["PHASE1","PHASE2"]` → `PHASE1_2`,
  `["NA"]` → `NOT_APPLICABLE`), статус, даты (`startDateStruct`,
  `firstPostDateStruct`, `lastUpdatePostDateStruct`, `resultsFirstPostDateStruct`),
  вмешательства с `otherNames`, условия, страны, `hasResults`.
* Конечные точки из реестра без результатов — `NOT_EXTRACTED` с `progression_kind`
  по названию (`rPFS` → `RPFS`, `PSA progression` → `PSA_PFS`, `metastasis-free` → `MFS`;
  не уверены → `UNSPECIFIED`). Числа из `resultsSection` — только при однозначном
  соответствии, иначе цитата и `NOT_EXTRACTED`.
* `event_date` — дата события, ради которого запись попала в окно (старт набора,
  публикация результатов, смена статуса); `publication_date` — дата публикации
  изменения в реестре.
* Готово, когда: разбор 3–5 сохранённых реальных ответов в `radar-ingest/tests/data/`
  проходит JSON Schema и `radar-core validate`.

**T3. `adapters/openfda.py` — Drugs@FDA**
* `GET https://api.fda.gov/drug/drugsfda.json`, поиск по
  `submissions.submission_status_date:[YYYYMMDD TO YYYYMMDD]`, пагинация `limit`/`skip`,
  ключ `OPENFDA_API_KEY` (необязателен).
* `REGULATORY_ACTION`: `ORIG` + `AP` → `APPROVAL`; `SUPPL` с классом эффективности
  → `NEW_INDICATION`; остальное → `STATUS_CHANGE`/`OTHER` (правило — в `parse_rule`/
  `warnings`). Источник — страница заявки Drugs@FDA.

**T4. `adapters/pubmed.py` — E-utilities**
* `esearch.fcgi` (окно по дате, запрос по терапевтическим областям) → `efetch.fcgi`
  (XML). Ключ `NCBI_API_KEY` и параметры `tool`/`email` — из конфига; без ключа
  соблюдать лимит частоты NCBI.
* `PUBLICATION` с `linked_registry_ids` (NCT/jRCT/ChiCTR из текста и DataBank).
  Аннотация — сырьё для LLM-экстрактора (T8).

**T5. Заготовки `jrct.py`, `chictr.py`, `cde.py`, `grls.py`**
* jRCT, ChiCTR, CDE: публичного API нет. Разбор только тех страниц, которые
  разрешены `robots.txt` и условиями сайта; при CAPTCHA/блокировке — `BLOCKED`
  с текстом причины. Минимум: парсер сохранённой HTML-страницы карточки + тест.
* ГРЛС: импорт файла выгрузки, сделанной вручную (`extractor.kind = MANUAL`),
  в `RF_REGISTRATION`. Статус, который не удалось сверить, — `NOT_VERIFIED`, а не
  `NOT_REGISTERED`.

**T6. `cli.py run-weekly`**
```
radar-ingest run-weekly --days 30 [--no-llm] [--offline] [--sources ctgov,openfda] [--db …]
```
1. срез `weekly-<дата>` (`window_start` = сегодня − days, `window_end` = сегодня);
2. по каждому включённому источнику: загрузка → файлы среза → `raw_records` →
   `stage_record` → `record_fetch`; ошибка одного источника не останавливает остальные;
3. без `--no-llm` и при заданном `LLM_BASE_URL` — проход LLM (T8);
4. `finish_snapshot`: `COMPLETE` / `PARTIAL` (часть источников FAILED/BLOCKED) / `FAILED`;
5. `radar-core process` → `radar-core release` (exit 2 — пропуск с предупреждением);
6. Excel и `.md`-выпуск в `data/exports/` (T9), хуки (T7).
Коды возврата: 0 — COMPLETE, 3 — PARTIAL, 1 — FAILED.
Требование кейса: в репозитории должны лежать **два датированных среза**.

**T7. `hooks.py`**
* `WebhookHook` — POST `HookPayload` (схема `contracts/schema/hook_payload.schema.json`)
  на `RADAR_WEBHOOK_URL`, опциональный заголовок авторизации из `.env`; таймаут,
  1–2 повтора; ошибка хука не роняет запуск.
* `FileDropHook` — копирование `.xlsx`/`.md` в `RADAR_FILEDROP_DIR` (сетевая папка),
  атомарно (временное имя → переименование).
* Готово, когда: тест на `httpx.MockTransport` и временной папке; payload проходит схему.

### Этап 3. LLM-экстрактор (необязательный слой)

**T8. `llm_extractor.py`**
* OpenAI-совместимый `POST {LLM_BASE_URL}/chat/completions` (`LLM_MODEL`,
  необязательный `LLM_API_KEY`); работает с Ollama/vLLM/корпоративным шлюзом.
  По умолчанию выключен.
* На входе — текст (аннотация, раздел результатов), на выходе — `StagedRecord`
  с `extractor.kind = LLM`, `extractor.model` = имя модели. Отдельная строка
  буфера рядом с детерминированной (`UNIQUE(raw_record_id, extractor_kind)`).
* Защита от галлюцинаций (детерминированно, после ответа модели):
  каждое число `value`/`ci_*`/медиан **встречается в `quote`**, а `quote`
  встречается в исходном тексте — иначе точка понижается до `NOT_EXTRACTED`
  с предупреждением; `cohort_hint` — только `HYPOTHESIS`/`UNMAPPED`; НЯ — только
  степень ≥ 3.
* Готово, когда: тест на подставном сервере (ответ с подменённым числом
  отбрасывается), запуск `--no-llm` не делает сетевых вызовов к LLM.

### Этап 5 (Python-часть). Excel

**T9. `excel_io.py`**
* Импорт: таблица допущений (→ `assumptions`, всё `ESTIMATED`, с `source_note`),
  выгрузка госзакупок «Курсор»/ЕИС (формат согласовать — пример файла нужен от команды).
* Экспорт `.xlsx` с **живыми формулами** (не значениями): воронка когорты,
  помесячные циклы, бюджет плательщика и выручка компании раздельно, CER/ICER,
  сценарии Low/Base/High. Входы — ячейки с заливкой ввода, как в листе «Пример ФЭ».
* Автосверка: пересчёт книги (LibreOffice headless, если доступен, или
  собственный вычислитель формул) совпадает с `radar-core simulate --json`
  до 1 ₽. До готовности `simulate` — сверка с `pe_example_cells` (кешированные
  значения листа «Пример ФЭ» в БД).

### Этап 6. Демо-интерфейс

**T10. `radar-ui`**
* Стек на выбор (Streamlit или FastAPI + шаблоны), но **полностью офлайн**:
  никаких CDN, шрифтов и скриптов из интернета; БД открывается только на чтение.
* Экраны:
  1. выбор среза или окна;
  2. топ кандидатов (`ReleaseReport`): ранг, `score` рядом с `data_confidence`,
     статус стоп-факторов, разложение по пяти блокам;
  3. карточка досье: 16 подкритериев с причинами и ссылками, пропущенные критерии,
     стоп-факторы с источниками, `decision_reason`, КИ, события с тремя датами и
     ссылками, контекст РФ, `comparability_note`;
  4. ползунки цены, доли и года запуска (`simulate`, ответ < 1 с);
  5. схема маршрута РПЖ (уже есть) с кандидатами на узлах.
* Отображение: `NOT_EXTRACTED` — «не извлечено», `contribution = null` и балл
  подкритерия `null` — «нет данных» (не 0, не пустая полоска),
  `ESTIMATED` визуально отличается от `OBSERVED`; медианы разных КИ не
  сортируются в одну шкалу; источники — кликабельные ссылки.
* Пока `release`/`simulate` отдают exit 2 — фикстуры и плашка «ДЕМО-ДАННЫЕ».

## 4. Как запускать

```powershell
pip install -r radar-ingest/requirements-dev.txt
```

```powershell
python radar-ingest/seed_prostate.py --reset
```

```powershell
cargo build --manifest-path radar-core/Cargo.toml
```

```powershell
python -m unittest discover -s radar-ingest/tests
```

```powershell
python radar-ui/app.py
```

## 5. Что считается готовым PR

* CI зелёный (`cargo test`, `radar-core validate`, Python-тесты).
* Новые записи буфера проходят `radar-core validate` без ошибок.
* Тесты не ходят в интернет: сетевые ответы — сохранённые файлы в
  `radar-ingest/tests/data/` или `httpx.MockTransport`.
* Нет секретов, личных данных и абсолютных путей вашей машины в коде и срезах.
