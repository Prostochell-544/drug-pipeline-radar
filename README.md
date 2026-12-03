# Радар перспективных лекарственных молекул — «Изварино Фарма»

Прототип для кейс-чемпионата «Биосборка». Раз в неделю радар собирает новые события
по клиническим исследованиям и регистрациям (США, Япония, Китай), сшивает одну
молекулу из разных реестров, оценивает кандидатов прозрачной формулой и считает
годовую потребность и выручку в России. Каждое число в выпуске ведёт к источнику
и дате; пропуски данных показаны как пропуски, а не нули.

Исходные материалы кейса — в [docs/spec/](docs/spec/README.md). Лицензия:
[Proprietary / Evaluation Only](LICENSE).

## Состав

| Компонент | Язык | Что делает |
|---|---|---|
| `radar-ingest/` | Python | адаптеры CT.gov, openFDA (Drugs@FDA), PubMed; заглушки jRCT/ChiCTR/CDE со статусом; импорт ГРЛС; датированные срезы; LLM-экстрактор (необязательный); хуки; Excel |
| `radar-core/` | Rust | контракт данных и валидация, `process` (дедупликация и события), `release` (скоринг и выпуск), `simulate` (фармакоэкономика) |
| `radar-ui/` | Python + HTML | локальное демо: выпуск, досье, ползунки пересчёта, маршрут пациента с РПЖ; без интернета |
| `migrations/` | SQL | единая схема SQLite (`001_init`, `002_staging`, `003_process`) |
| `contracts/` | JSON Schema | форматы обмена Python ↔ Rust |
| `data/snapshots/` | JSON/XML | неизменяемые сырые ответы реестров по срезам |

Заметки к релизу — [docs/release/v0.1.0.md](docs/release/v0.1.0.md). Ответы для предзащиты — [docs/predefense.md](docs/predefense.md). Документы: методика скоринга — [docs/methodology/scoring.md](docs/methodology/scoring.md);
проверка по чек-листу кейса — [docs/checklist.md](docs/checklist.md); вопросы заказчику —
[docs/customer_questions.md](docs/customer_questions.md); конкуренты —
[docs/research/competitors.md](docs/research/competitors.md); правила разработки —
[CONTRIBUTING.md](CONTRIBUTING.md).

## Десктоп-приложение для Windows

Готовая сборка: `dist/PharmaRadar/PharmaRadar.exe` (или архив `dist/PharmaRadar-windows.zip`;
распаковать и запустить `PharmaRadar.exe`). Python и Rust ставить не нужно. Данные
пользователя — в `%LOCALAPPDATA%\PharmaRadar`; при первом запуске туда копируется
готовая база. Нужен Microsoft Edge WebView2 (в Windows 10/11 уже установлен).

Из исходников (после быстрого старта ниже):

```powershell
pip install -r radar-desktop/requirements.txt
```

```powershell
python radar-desktop/desktop.py
```

Сборка `.exe`:

```powershell
pip install -r radar-desktop/requirements.txt
```

```powershell
python radar-desktop/build.py
```

## Карточка препарата (формат заказчика)

Вкладка «Карточка препарата» или команда:

```powershell
python radar-ingest/card_io.py --import "data/reference/customer/Карточка препарата Пример.xlsx" --out data/exports/card_ralinepag.xlsx
```

Радар читает карточку, пересчитывает пункты 7–16 (`radar-core card`), проверяет
арифметику, добавляет КИ молекулы и конкурентов в нозологии и выгружает карточку в том
же формате с живыми формулами. Молекулу, которой нет в срезах, можно найти точечно:

```powershell
python radar-ingest/cli.py search --term ralinepag
```

## Быстрый старт (без интернета, из закоммиченных срезов)

Python ≥ 3.11, Rust ≥ 1.80. Для сверки Excel нужен LibreOffice (необязательно).

```powershell
pip install -r radar-ingest/requirements-dev.txt
```

```powershell
cargo build --release --manifest-path radar-core/Cargo.toml
```

```powershell
python radar-ingest/cli.py seed --reset
```

```powershell
python radar-ingest/cli.py restore
```

```powershell
python radar-ui/build_pathway.py
```

```powershell
python radar-ui/app.py
```

Демо открывается на http://127.0.0.1:8765/.

## Еженедельный запуск (с интернетом)

```powershell
python radar-ingest/cli.py run-weekly --days 30 --no-llm
```

Шаги: срез `weekly-<дата>` → загрузка источников (ошибка одного не останавливает
остальные) → сырые ответы в `data/snapshots/<срез>/` → буфер → `radar-core process`
→ `radar-core release` → `.md`/`.json`/`.xlsx` в `data/exports/` → хуки (вебхук,
сетевая папка, почта). Код возврата: 0 — срез полный, 3 — частичный, 1 — сбой.
Прокси и корпоративный сертификат берутся из `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`
и `SSL_CERT_FILE`/`REQUESTS_CA_BUNDLE`; LLM — из `LLM_BASE_URL`, `LLM_MODEL`,
`LLM_API_KEY` (Ollama, vLLM, корпоративный шлюз или облако).

Другие команды:

| Команда | Зачем |
|---|---|
| `python radar-ingest/cli.py export --from 2026-11-02 --to 2026-12-02` | выпуск, 3 досье и Excel-модель за окно |
| `python radar-ingest/release_export.py --scenario PARP_MCRPC_BASE` | Excel-модель с живыми формулами + сверка с Rust до 1 ₽ |
| `python radar-ingest/cli.py rebuild` | пересобрать канонические таблицы из сырых записей (после правки правил) |
| `python radar-ingest/cli.py grls-import --file выгрузка.xlsx` | загрузить ручную выгрузку ГРЛС |
| `radar-core release --from … --to … --top 5` | выпуск в консоли |
| `radar-core simulate --scenario PARP_MCRPC_BASE --price 90000 --share 0.25 --launch-year 2028` | пересчёт экономики |
| `radar-core validate` | проверка БД на контракт данных |

## Сценарий демонстрации на защите (≈7 минут)

1. **Выпуск.** Вкладка «Выпуск» → срез `weekly-2026-12-02` → «Построить выпуск».
   Показать строку покрытия: сколько записей из каждого источника, что jRCT/ChiCTR/CDE
   без API, сколько КИ с центрами в Китае и Японии пришло через CT.gov.
2. **Дубликаты.** Открыть досье апалутамида → «Журнал сшивки»: одна молекула под
   названиями `Apalutamide [Erleada]`, `JNJ-56021927`, `JNJ 56021927` из разных КИ;
   афикамтен — запись CT.gov и одобрение FDA в одной карточке. Конфликтные случаи
   (бренд ↔ МНН без кода) не сливаются, а помечены «проверить».
3. **Досье по 5 разделам** (олапариб и сарупариб): когорта и узел маршрута, схема и
   контроль, конечные точки только внутри КИ, события окна с тремя датами,
   рекомендация, главный риск, что изменит решение.
4. **Почему не «чёрный ящик».** Раскладка 16 критериев: где наблюдение, где оценка,
   где «нет данных» (вес исключён, а не ноль). Полнота данных < 70 % → ранг не выше B.
5. **Пересчёт.** Вкладка «Экономика РФ» → `PARP_MCRPC_BASE` → двигаем цену, долю и год
   запуска; видно, при каком пороге рекомендация меняется. «Сравнить Low / Base / High».
6. **Excel.** Открыть `model_PARP_MCRPC_BASE.xlsx`: жёлтые ячейки — ввод, остальное —
   формулы; сверка с ядром до 1 ₽ (`release_export.py`).
7. **Маршрут РПЖ.** Клик по узлу mCRPC: КИ эталона и КИ, которые радар отнёс к узлу
   (с пометкой «гипотеза»).

## Тесты

```powershell
cargo test --manifest-path radar-core/Cargo.toml
```

```powershell
python -m unittest discover -s radar-ingest/tests
```

Тесты не ходят в интернет: сетевые ответы — сохранённые файлы в
`radar-ingest/tests/data/` или `httpx.MockTransport`.
