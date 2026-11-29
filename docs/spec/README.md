# Исходные материалы кейса (неизменяемые копии)

Копии входных файлов кейса «Изварино Фарма» в том виде, в каком они были получены.
Оригиналы остаются в корне рабочей директории. В копиях исправлены только имена:
убраны двойное расширение `.md.md` и суффикс ` (1)`, содержимое побайтно совпадает.

| Файл | Исходное имя | SHA-256 | Байт |
|---|---|---|---|
| `opening_transcript.md` | `opening_transcript.md.md` | `9604afde0efbd4a42807ce15dac5caf737e9f009e2e9c363c39d9ec7421c1d18` | 50 837 |
| `Prostate_Cancer_Data_and_Cases.docx` | `Prostate_Cancer_Data_and_Cases (1).docx` | `9f882d228ce5d2ac49dc51161df476be1b77dfc6a7c89eca0fe58ea7b72fdf1a` | 50 488 |
| `Кейс_Изварино_Фарма_Радар_перспективных_лекарственных_молекул.pdf` | то же | `3a26c944a60345c0326b08bf4b845ef20896254567387c190e9950d90628c310` | 6 014 258 |

Эталонные данные лежат в `data/reference/`:

| Файл | SHA-256 | Байт | Кто читает |
|---|---|---|---|
| `Prostate_Cancer_Trial_Registry.xlsx` | `f0276d29d45e2f192254b427b57287b25b8edf6592eed1ba9b89b24fc8f540c7` | 49 565 | `radar-ingest/seed_prostate.py` |
| `Prostate_Cancer_Pathway.html` | `be659388981e711b0a04fc7135b6b3df002fe58e21edd43c8859477f713311a5` | 32 556 | `seed_prostate.py` (узлы когорт), `radar-ui/build_pathway.py` |

`seed_prostate.py` записывает SHA-256 справочника в `snapshots.source_sha256`, поэтому
любую строку БД можно проследить до конкретной версии файла и до ячейки листа
(`raw_records.source_url = file:data/reference/...#Лист!A7`).
