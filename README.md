# Радар перспективных лекарственных молекул — «Изварино Фарма»

Прототип для кейс-чемпионата «Биосборка». Исходные материалы кейса — в
[docs/spec/](docs/spec/README.md). Лицензия: [Proprietary / Evaluation Only](LICENSE).

## Состав

| Компонент | Язык | Назначение |
|---|---|---|
| `radar-core/` | Rust | контракт данных, валидация, прозрачный скоринг; далее — дедупликация, фармакоэкономика |
| `radar-ingest/` | Python | импорт эталона, адаптеры реестров, Excel, хуки, LLM-экстрактор |
| `radar-ui/` | Python | локальное демо и интерактивная схема маршрута РПЖ |
| `migrations/` | SQL | единая схема SQLite для Rust и Python (`001_init`, `002_staging`) |
| `contracts/` | JSON Schema | форматы обмена Python ↔ Rust и синтетические фикстуры |

Методика оценки перспективности: [docs/methodology/scoring.md](docs/methodology/scoring.md).
Как работаем: [CONTRIBUTING.md](CONTRIBUTING.md). Бриф Python-части:
[docs/handoff/python-ingest-ui.md](docs/handoff/python-ingest-ui.md). Контракты:
[contracts/README.md](contracts/README.md).

## Быстрый старт

```powershell
pip install -r radar-ingest/requirements-dev.txt
```

```powershell
python radar-ingest/seed_prostate.py --reset
```

```powershell
cargo test --manifest-path radar-core/Cargo.toml
```

```powershell
cargo run --quiet --manifest-path radar-core/Cargo.toml -- --db data/radar.db validate
```

```powershell
python -m unittest discover -s radar-ingest/tests
```

Интерактивная схема (офлайн, только чтение БД):

```powershell
python radar-ui/build_pathway.py
```

```powershell
python radar-ui/app.py
```

Python ≥ 3.11, Rust ≥ 1.80. Секреты и сетевые настройки — через `.env`
(шаблон `.env.example`) и `config/config.example.toml`.
