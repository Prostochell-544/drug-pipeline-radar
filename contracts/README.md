# Контракты обмена Python ↔ Rust

Python (`radar-ingest`, `radar-ui`) и Rust (`radar-core`) общаются через две вещи:
**SQLite-БД** (`data/radar.db`) и **JSON** (stdout команд `radar-core … --json`).
Форматы JSON заданы здесь.

| Документ | Кто пишет | Кто читает | Схема | Фикстуры |
|---|---|---|---|---|
| `StagedRecord` — нормализованная запись источника | `radar-ingest` → `staged_records.normalized_json` | `radar-core process` | [`schema/staged_record.schema.json`](schema/staged_record.schema.json) | `fixtures/staged_*.json` |
| `ReleaseReport` — топ кандидатов за окно | `radar-core release --json` | `radar-ui`, хуки, Excel | [`schema/release_report.schema.json`](schema/release_report.schema.json) | `fixtures/release_report.json` |
| `SimulateReport` — фармакоэкономика | `radar-core simulate --json` | `radar-ui` (ползунки), Excel-автосверка | [`schema/simulate_report.schema.json`](schema/simulate_report.schema.json) | `fixtures/simulate_report.json` |
| `ScoringBatch` — факты и баллы кандидатов для оценки | `radar-core process` (позже), тесты, ручной ввод | `radar-core score --input` | [`schema/scoring_input.schema.json`](schema/scoring_input.schema.json) | `fixtures/scoring_input.json` |
| `ScoreReport` — раскладка оценки | `radar-core score --json` | `radar-ui` (досье, «что если» по весам) | [`schema/score_report.schema.json`](schema/score_report.schema.json) | `fixtures/score_report.json` |
| `HookPayload` — сводка запуска | `radar-ingest` (`hooks.py`) | Webhook-получатели | [`schema/hook_payload.schema.json`](schema/hook_payload.schema.json) | `fixtures/hook_payload.json` |

## Источник истины

* `StagedRecord`, `ReleaseReport`, `SimulateReport` — Rust-типы в
  [`radar-core/src/contract.rs`](../radar-core/src/contract.rs), `ScoringBatch`,
  `ScoreReport` и `ScoreBreakdown` — в
  [`radar-core/src/scoring.rs`](../radar-core/src/scoring.rs). JSON Schema
  **генерируется** из них, руками не редактируется:

  ```powershell
  cargo run --manifest-path radar-core/Cargo.toml -- schema
  ```

  Тест `schemas_are_up_to_date` падает, если схемы в репозитории устарели.
* `HookPayload` — только Python, схема пишется вручную.

## Что проверяется и где

| Проверка | JSON Schema | `radar_db.check_staged_record` (Python) | `StagedRecord::problems` / `radar-core validate` (Rust) |
|---|---|---|---|
| Типы, обязательные поля, словари статусов, лишние поля | ✓ | частично | ✓ |
| `NOT_EXTRACTED` / `NOT_APPLICABLE` без чисел (не `0`) | — | ✓ | ✓ |
| Значение от LLM только с дословной цитатой | — | ✓ | ✓ |
| Ровно один блок под `record_kind` | — | ✓ | ✓ |
| Календарно корректные даты (`2026-02-30` — ошибка) | только формат | ✓ | ✓ |
| `PFS` ⇔ задан `progression_kind`; медиана и «не достигнута» не одновременно | — | — | ✓ |
| `cohort_hint` от LLM — только `HYPOTHESIS`/`UNMAPPED` | — | — | ✓ |

Раскладка оценки (`score_breakdown` в `ReleaseReport`) дополнительно проверяется
в Rust: сумма вкладов равна `score`, `DataConfidence` равен доле доступного веса,
`REJECT` даёт только `TIER_C` и требует ссылку на источник, `TIER_A` возможен только
при `PASS`, рекомендация соответствует рангу. Тест `fixtures_are_reproducible`
пересчитывает `score_report.json` из `scoring_input.json` и сверяет результат с
раскладками в `release_report.json`. Методика —
[docs/methodology/scoring.md](../docs/methodology/scoring.md).

Полная проверка — `radar-core validate`: каждая `PENDING`-запись буфера
разбирается Rust-типом. Тест `radar-ingest/tests/test_contracts.py` прогоняет
весь путь: фикстуры → `radar_db` → SQLite → `radar-core validate`.

## Правила изменения

1. Добавить **необязательное** поле — можно без смены версии: поле в Rust-тип
   (`Option<…>` или `#[serde(default)]`), перегенерировать схемы, обновить фикстуру.
2. Удалить/переименовать поле, сделать его обязательным, поменять смысл —
   только с повышением `CONTRACT_VERSION` (Rust) и `radar_db.CONTRACT_VERSION`
   (Python) и с ревью обеих сторон.
3. Новое значение перечисления (статус, тип события) — сначала в Rust
   (`models.rs`/`contract.rs`) и в CHECK миграции (новой миграцией), потом в Python.
4. Применённые миграции (`migrations/NNN_*.sql`) не редактируются: изменение
   схемы — новый файл `NNN+1_*.sql` и строка в `MIGRATIONS` в `radar-core/src/db.rs`
   **и** `radar-ingest/radar_db.py`.

## Фикстуры

Все молекулы, номера КИ (`NCT9999…`), PMID (`9999…`), заявки и числа в
`fixtures/` **вымышлены** (`demoxutamide`, `DMX-101`, `examplecel`, `failitinib`) и помечены
`SYNTHETIC`. Они нужны для разработки UI и хуков, пока `release`/`simulate`
не реализованы, и как эталон формата. `invalid_staged_*.json` — намеренно
некорректные записи, которые обязаны отклоняться.
