# Как работаем в репозитории

Код проприетарный ([LICENSE](LICENSE)): только для оценки на кейс-чемпионате
«Биосборка». Репозиторий не публикуется, код не переносится в другие проекты.

## Зоны ответственности

| Зона | Владелец | Что внутри |
|---|---|---|
| `radar-core/`, `migrations/`, `contracts/schema/*` (генерируются) | ядро (Rust) | контракт данных, валидация, дедупликация, скоринг, фармакоэкономика |
| `radar-ingest/` (кроме `radar_db.py`), `radar-ui/` | сбор и интерфейс (Python) | адаптеры, срезы, LLM, Excel, хуки, демо |
| `radar-ingest/radar_db.py`, `contracts/`, `config/`, `.github/`, `README.md`, этот файл | совместно | изменения только через PR с ревью второй стороны |

Подробный бриф Python-части — [docs/handoff/python-ingest-ui.md](docs/handoff/python-ingest-ui.md).

## Правила данных (обязательны для любого кода)

1. **Отсутствие данных — `NULL` + статус, никогда не `0`.** Статусы метрик:
   `AVAILABLE`, `AVAILABLE_WITH_NOT_REACHED`, `NOT_EXTRACTED`,
   `NO_SIGNIFICANT_DIFFERENCE_WITH_MISSING_ESTIMATE`, `NOT_APPLICABLE`.
   В интерфейсе `NOT_EXTRACTED` показывается словами («не извлечено»), не прочерком-нулём.
2. **Три даты + ссылка у каждой внешней записи:** `event_date` (когда произошло),
   `publication_date` (когда источник опубликовал), `load_date` (когда мы загрузили),
   `source_url` (прямая ссылка на первоисточник). Частичные даты (`2026`, `2026-11`)
   не достраиваются до 1-го числа.
3. **`OBSERVED` ≠ `ESTIMATED`.** Всё, что не взято из источника (допущения, прогнозы,
   оценки IP-окна), помечается `ESTIMATED`.
4. **Нельзя путать:** впервые выявленных пациентов и зарегистрированные ЗНО
   (`PATIENTS` ≠ `TUMORS`); накопленный контингент и 5-летнюю выживаемость; стадию
   IVA (N1M0) и IVB (M1); типы выживаемости (`rPFS`, `PSA-PFS`, клиническая `PFS`, `MFS` —
   разные `progression_kind`).
5. **Медианы OS/PFS из разных КИ напрямую не ранжируются.** Сравнение — только внутри
   одного КИ; у каждого кандидата и КИ есть `comparability_note`, его нужно показывать.
6. **Решения принимает детерминированный код на Rust** (дедупликация, валидация,
   скоринг, фармакоэкономика). LLM — только опциональный экстрактор текста в JSON
   с дословной цитатой; всё обязано работать с `--no-llm`.
7. **Чистая разработка:** код пишется с нуля в этом репозитории; не копировать код
   из других личных или чужих проектов. Сторонние библиотеки — только через
   зависимости (`Cargo.toml`, `requirements*.txt`) с совместимой лицензией.
8. **Веса и пороги скоринга живут только в конфиге** (`[scoring.*]`, сумма весов 1.0)
   и меняются через PR с обоснованием. Код их не дублирует, а `scoring_version`
   в выпуске показывает, какими весами посчитан результат. Методика —
   [docs/methodology/scoring.md](docs/methodology/scoring.md).
9. **Источники не обходим:** CAPTCHA, вход, запрет в `robots.txt` или условиях
   использования → статус `BLOCKED` в `source_fetches` и сообщение в сводке. Никаких
   обходов защиты, подмены браузера, ротации IP.

## Окружение

* Python ≥ 3.11: `pip install -r radar-ingest/requirements-dev.txt`
* Rust stable (rustup) — нужен для `cargo test` и сквозного теста Python ↔ Rust;
  без него Python-тесты пропускают только сквозную проверку, CI её выполнит.
* Секреты — только в `.env` (шаблон `.env.example`) и `config/config.toml`
  (шаблон `config/config.example.toml`); оба файла в `.gitignore`. Ключи API не
  попадают в логи, сохранённые срезы и URL в `source_url`.

Проверка перед PR (то же делает CI):

```powershell
python radar-ingest/seed_prostate.py --reset --quiet
```

```powershell
cargo test --manifest-path radar-core/Cargo.toml
```

```powershell
cargo run -q --manifest-path radar-core/Cargo.toml -- --db data/radar.db validate
```

```powershell
python -m unittest discover -s radar-ingest/tests
```

## Git

* `main` защищена: работа в ветках `feat/…`, `fix/…`, `docs/…`, слияние через PR
  с зелёным CI.
* PR, затрагивающий `migrations/`, `contracts/`, `radar_db.py`, — с ревью второй стороны.
* Сообщения коммитов — по-русски, в повелительном наклонении: «Добавить адаптер
  ClinicalTrials.gov v2», «Исправить разбор частичных дат jRCT».
* Не коммитить: `.env`, `config/config.toml`, `data/radar.db`, `data/exports/*`,
  большие временные выгрузки. Датированные срезы `data/snapshots/<дата>/`
  коммитятся сознательно (аудит); если срез больше ~20 МБ — обсудить до коммита.
* Переводы строк фиксирует `.gitattributes` (LF). Эталонные файлы в
  `data/reference/` и `docs/spec/` хранятся побайтно — не пересохранять.
