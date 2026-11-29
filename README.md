# Радар перспективных лекарственных молекул — «Изварино Фарма»

Прототип для кейс-чемпионата «Биосборка». Исходные материалы кейса — в
[docs/spec/](docs/spec/README.md).
Лицензия: [Proprietary / Evaluation Only](LICENSE).

## Состав

| Компонент | Язык | Назначение |
|---|---|---|
| `radar-core/` | Rust | контракт данных, валидация; далее — дедупликация, скоринг, фармакоэкономика |
| `radar-ingest/` | Python | импорт эталона, адаптеры реестров, Excel, хуки, LLM-экстрактор |
| `radar-ui/` | Python | локальное демо и интерактивная схема маршрута РПЖ |
| `migrations/001_init.sql` | SQL | единая схема SQLite для Rust и Python |

## Этап 1: сборка БД и проверка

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

Зависимости Python: `openpyxl`, `httpx` (см. `radar-ingest/pyproject.toml`). Rust ≥ 1.80.
Секреты и сетевые настройки — через `.env` (шаблон `.env.example`) и `config/config.example.toml`.
