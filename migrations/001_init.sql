-- =============================================================================
-- 001_init.sql — единая схема SQLite «Радара перспективных лекарственных молекул»
-- =============================================================================
-- Применяется обоими компонентами: radar-core (Rust, db.rs) и radar-ingest
-- (Python, seed_prostate.py). Контрольная сумма файла хранится
-- в schema_migrations.sha256; `radar-core validate` сверяет её с вшитой копией.
--
-- Принципы контракта:
--   * Отсутствие данных = NULL + явный статус, никогда не 0.
--   * Даты хранятся как ISO-8601 с допустимой частичной точностью:
--     'YYYY', 'YYYY-MM', 'YYYY-MM-DD' (для load_date — дата или дата-время).
--   * У каждой записи из внешнего источника три даты (event_date,
--     publication_date, load_date) и прямой source_url.
--   * OBSERVED (наблюдение) и ESTIMATED (оценка/допущение) различаются явно.
--   * Таблицы STRICT: SQLite не преобразует типы молча.
-- =============================================================================

PRAGMA foreign_keys = ON;

-- -----------------------------------------------------------------------------
-- Служебное: версия схемы
-- -----------------------------------------------------------------------------
CREATE TABLE schema_migrations (
    version     INTEGER PRIMARY KEY,
    name        TEXT    NOT NULL,
    sha256      TEXT    NOT NULL CHECK (length(sha256) = 64),
    applied_at  TEXT    NOT NULL,
    applied_by  TEXT    NOT NULL           -- 'radar-core' | 'radar-ingest'
) STRICT;

-- -----------------------------------------------------------------------------
-- Срезы: каждая загрузка (эталон, еженедельный запуск) — отдельный снимок
-- -----------------------------------------------------------------------------
CREATE TABLE snapshots (
    id                 TEXT PRIMARY KEY,   -- 'ref-prostate-<sha8>' | 'weekly-2026-11-30'
    created_at         TEXT NOT NULL,
    kind               TEXT NOT NULL CHECK (kind IN ('REFERENCE', 'WEEKLY', 'MANUAL')),
    window_start       TEXT CHECK (window_start IS NULL OR window_start GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    window_end         TEXT CHECK (window_end   IS NULL OR window_end   GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    therapeutic_areas  TEXT NOT NULL CHECK (json_valid(therapeutic_areas) AND json_type(therapeutic_areas) = 'array'),
    status             TEXT NOT NULL CHECK (status IN ('IN_PROGRESS', 'COMPLETE', 'FAILED', 'PARTIAL')),
    source_file        TEXT,               -- для эталона: путь к файлу
    source_sha256      TEXT CHECK (source_sha256 IS NULL OR length(source_sha256) = 64),
    snapshot_dir       TEXT,               -- data/snapshots/<date>/ для еженедельных срезов
    note               TEXT,
    CHECK (window_start IS NULL OR window_end IS NULL OR window_start <= window_end)
) STRICT;

-- -----------------------------------------------------------------------------
-- Сырые записи в исходном виде (аудит, воспроизводимость)
-- -----------------------------------------------------------------------------
CREATE TABLE raw_records (
    id                INTEGER PRIMARY KEY,
    snapshot_id       TEXT NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    source            TEXT NOT NULL,       -- 'reference_xlsx' | 'reference_pathway_html' | 'ctgov' | 'openfda' | 'jrct' | 'chictr' | 'cde' | 'pubmed' | 'grls'
    external_id       TEXT NOT NULL,       -- NCT-номер, jRCT-ID или 'Лист!R7' для эталона
    raw_payload       TEXT NOT NULL CHECK (json_valid(raw_payload)),
    payload_sha256    TEXT NOT NULL CHECK (length(payload_sha256) = 64),
    event_date        TEXT CHECK (event_date IS NULL OR event_date GLOB '[0-9][0-9][0-9][0-9]' OR event_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]' OR event_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]'),
    publication_date  TEXT CHECK (publication_date IS NULL OR publication_date GLOB '[0-9][0-9][0-9][0-9]' OR publication_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]' OR publication_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]'),
    load_date         TEXT NOT NULL CHECK (load_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]*'),
    source_url        TEXT NOT NULL CHECK (length(trim(source_url)) > 0),
    UNIQUE (snapshot_id, source, external_id)
) STRICT;

CREATE INDEX idx_raw_records_source ON raw_records(source, external_id);

-- -----------------------------------------------------------------------------
-- Источники (URL) и связь «факт → источник»
-- -----------------------------------------------------------------------------
CREATE TABLE sources (
    id      INTEGER PRIMARY KEY,
    url     TEXT NOT NULL UNIQUE CHECK (url GLOB 'http*://*' OR url GLOB 'file:*'),
    domain  TEXT NOT NULL,
    kind    TEXT NOT NULL CHECK (kind IN ('PUBLICATION', 'REGISTRY', 'REGULATOR', 'LABEL', 'GUIDELINE', 'STATISTICS', 'MANUFACTURER', 'METHODOLOGY', 'REFERENCE_FILE', 'OTHER'))
) STRICT;

CREATE TABLE entity_sources (
    entity_type  TEXT    NOT NULL CHECK (entity_type IN ('trial', 'rf_registration', 'rf_epidemiology', 'endpoint_definition', 'molecule', 'event', 'pe_example')),
    entity_id    TEXT    NOT NULL,
    source_id    INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    ordinal      INTEGER NOT NULL CHECK (ordinal >= 1),
    PRIMARY KEY (entity_type, entity_id, source_id)
) STRICT;

-- -----------------------------------------------------------------------------
-- Молекулы (канонический словарь; сшивка кодов — Этап 4, dedup.rs)
-- -----------------------------------------------------------------------------
CREATE TABLE molecules (
    canonical_id        TEXT PRIMARY KEY CHECK (canonical_id GLOB 'mol_*'),
    inn                 TEXT NOT NULL,     -- МНН (англ., INN)
    inn_ru              TEXT,              -- МНН на русском (как в ГРЛС/справочнике)
    dev_codes_json      TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(dev_codes_json) AND json_type(dev_codes_json) = 'array'),
    synonyms_json       TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(synonyms_json) AND json_type(synonyms_json) = 'array'),
    modality            TEXT NOT NULL CHECK (modality IN ('SMALL_MOLECULE', 'PEPTIDE', 'PROTEIN', 'MONOCLONAL_ANTIBODY', 'ADC', 'RADIOPHARMACEUTICAL', 'CELL_THERAPY', 'GENE_THERAPY', 'MRNA_LNP', 'PLASMID_DNA', 'OTHER', 'UNSPECIFIED')),
    mechanism           TEXT,              -- NULL = не извлечено
    target              TEXT,              -- NULL = не извлечено
    izvarino_fit_score  REAL CHECK (izvarino_fit_score IS NULL OR (izvarino_fit_score >= 0 AND izvarino_fit_score <= 1)),
    dictionary_source   TEXT NOT NULL,     -- происхождение записи словаря
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX idx_molecules_inn ON molecules(lower(inn));

-- -----------------------------------------------------------------------------
-- Узлы клинического маршрута (из Prostate_Cancer_Pathway.html)
-- -----------------------------------------------------------------------------
CREATE TABLE cohort_nodes (
    node_id          TEXT PRIMARY KEY,
    node_kind        TEXT NOT NULL CHECK (node_kind IN ('NODE', 'LINK_LABEL')),
    label            TEXT NOT NULL,
    sublabel         TEXT,
    disease_state    TEXT CHECK (disease_state IS NULL OR disease_state IN ('LOCALIZED', 'M0_HORMONE_SENSITIVE', 'BCR', 'MHSPC', 'CRPC', 'NMCRPC', 'MCRPC', 'ADT_CANDIDATE', 'METASTATIC_UNSPECIFIED')),
    parent_node_id   TEXT REFERENCES cohort_nodes(node_id),
    source_url       TEXT NOT NULL
) STRICT;

-- -----------------------------------------------------------------------------
-- Клинические исследования (одна строка = исследование + конкретный срез данных)
-- -----------------------------------------------------------------------------
CREATE TABLE trials (
    id                      TEXT PRIMARY KEY,           -- 'KI-01' для эталона; '<registry>:<registry_id>' для реестров
    raw_record_id           INTEGER REFERENCES raw_records(id) ON DELETE SET NULL,
    canonical_molecule_id   TEXT REFERENCES molecules(canonical_id),   -- исследуемая молекула (отличие экспериментальной группы от контроля)
    molecule_rule           TEXT,                        -- как определена canonical_molecule_id
    registry                TEXT NOT NULL CHECK (registry IN ('REFERENCE', 'CTGOV', 'JRCT', 'JPRN', 'CHICTR', 'CDE', 'EUCTR', 'OTHER')),
    registry_id             TEXT NOT NULL,
    acronym                 TEXT,
    nct_ids_json            TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(nct_ids_json) AND json_type(nct_ids_json) = 'array'),
    phase                   TEXT NOT NULL CHECK (phase IN ('EARLY_PHASE1', 'PHASE1', 'PHASE1_2', 'PHASE2', 'PHASE2_3', 'PHASE3', 'PHASE4', 'NOT_APPLICABLE', 'UNKNOWN')),
    phase_raw               TEXT,
    design_note             TEXT,                        -- 'одногрупповое', 'рандомизированная II' …
    disease_area            TEXT NOT NULL,               -- 'oncology/prostate'
    disease_state           TEXT CHECK (disease_state IS NULL OR disease_state IN ('LOCALIZED', 'M0_HORMONE_SENSITIVE', 'BCR', 'MHSPC', 'CRPC', 'NMCRPC', 'MCRPC', 'ADT_CANDIDATE', 'METASTATIC_UNSPECIFIED')),
    disease_state_raw       TEXT,
    population              TEXT,
    experimental_arm        TEXT,
    control_arm             TEXT,
    cohort_node_id          TEXT REFERENCES cohort_nodes(node_id),
    cohort_status           TEXT NOT NULL CHECK (cohort_status IN ('CONFIRMED', 'HYPOTHESIS', 'UNMAPPED')),
    cohort_rule             TEXT NOT NULL,               -- правило сопоставления с узлом (лог причин)
    n_enrolled              INTEGER CHECK (n_enrolled IS NULL OR n_enrolled > 0),   -- всего включено; НЕ знаменатель каждой конечной точки
    endpoints_json          TEXT NOT NULL CHECK (json_valid(endpoints_json) AND json_type(endpoints_json) = 'array'),  -- сериализация trial_endpoints (контракт EndpointValue)
    safety_json             TEXT NOT NULL CHECK (json_valid(safety_json) AND json_type(safety_json) = 'object'),
    limitations             TEXT,
    comparability_note      TEXT NOT NULL,               -- флаг ограничений сопоставимости между КИ
    source_url              TEXT NOT NULL CHECK (length(trim(source_url)) > 0),
    publication_years       TEXT,                        -- как в источнике: '2017 / 2019'
    event_date              TEXT CHECK (event_date IS NULL OR event_date GLOB '[0-9][0-9][0-9][0-9]' OR event_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]' OR event_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]'),
    publication_date        TEXT CHECK (publication_date IS NULL OR publication_date GLOB '[0-9][0-9][0-9][0-9]' OR publication_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]' OR publication_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]'),
    load_date               TEXT NOT NULL CHECK (load_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]*'),
    check_date              TEXT CHECK (check_date IS NULL OR check_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]'),
    data_kind               TEXT NOT NULL CHECK (data_kind IN ('OBSERVED', 'ESTIMATED')),
    UNIQUE (registry, registry_id),
    CHECK ((cohort_status = 'UNMAPPED') = (cohort_node_id IS NULL))
) STRICT;

CREATE INDEX idx_trials_molecule ON trials(canonical_molecule_id);
CREATE INDEX idx_trials_cohort   ON trials(cohort_node_id);

-- -----------------------------------------------------------------------------
-- Конечные точки: одна строка = (исследование, конечная точка)
-- -----------------------------------------------------------------------------
CREATE TABLE trial_endpoints (
    id                       INTEGER PRIMARY KEY,
    trial_id                 TEXT NOT NULL REFERENCES trials(id) ON DELETE CASCADE,
    endpoint_code            TEXT NOT NULL CHECK (endpoint_code IN ('PFS', 'OS', 'ORR', 'PR_RATE', 'SAFETY')),
    -- Тип точки прогрессирования: rPFS, PSA-PFS, клиническая PFS и MFS не смешиваются
    progression_kind         TEXT CHECK (progression_kind IS NULL OR progression_kind IN ('RPFS', 'PSA_PFS', 'CLINICAL_PFS', 'COMPOSITE_PFS', 'TIME_TO_COMPOSITE_PROGRESSION', 'MFS', 'TIME_TO_SRE', 'TESTOSTERONE_SUPPRESSION', 'TIME_TO_TREATMENT_FAILURE', 'UNSPECIFIED')),
    endpoint_label_raw       TEXT,
    status                   TEXT NOT NULL CHECK (status IN ('AVAILABLE', 'AVAILABLE_WITH_NOT_REACHED', 'NOT_EXTRACTED', 'NO_SIGNIFICANT_DIFFERENCE_WITH_MISSING_ESTIMATE', 'NOT_APPLICABLE')),
    -- Контракт EndpointValue: value/ci_* — основная оценка (для PFS/OS — HR)
    value                    REAL,
    unit                     TEXT,
    ci_low                   REAL,
    ci_high                  REAL,
    ci_level                 REAL CHECK (ci_level IS NULL OR (ci_level > 0 AND ci_level < 100)),  -- NULL = уровень в источнике не указан (не подставляем 95%)
    denominator              INTEGER CHECK (denominator IS NULL OR denominator > 0),
    -- Медианы по группам (экспериментальная, контроль); NR — отдельный флаг, не 0
    median_experimental      REAL CHECK (median_experimental IS NULL OR median_experimental > 0),
    median_control           REAL CHECK (median_control IS NULL OR median_control > 0),
    median_unit              TEXT CHECK (median_unit IS NULL OR median_unit IN ('months')),
    median_exp_not_reached   INTEGER CHECK (median_exp_not_reached IS NULL OR median_exp_not_reached IN (0, 1)),
    median_ctrl_not_reached  INTEGER CHECK (median_ctrl_not_reached IS NULL OR median_ctrl_not_reached IN (0, 1)),
    quote                    TEXT,                -- дословный текст из источника
    parse_rule               TEXT NOT NULL,       -- детерминированное правило извлечения чисел
    data_kind                TEXT NOT NULL CHECK (data_kind IN ('OBSERVED', 'ESTIMATED')),
    source_url               TEXT NOT NULL CHECK (length(trim(source_url)) > 0),
    UNIQUE (trial_id, endpoint_code),
    CHECK ((endpoint_code = 'PFS') = (progression_kind IS NOT NULL)),
    -- «Не извлечено» и «нет оценки» никогда не несут чисел (в т.ч. нулей)
    CHECK (status NOT IN ('NOT_EXTRACTED', 'NOT_APPLICABLE') OR (value IS NULL AND ci_low IS NULL AND ci_high IS NULL AND median_experimental IS NULL AND median_control IS NULL AND denominator IS NULL)),
    CHECK (status <> 'NO_SIGNIFICANT_DIFFERENCE_WITH_MISSING_ESTIMATE' OR value IS NULL),
    CHECK (value IS NULL OR unit IS NOT NULL),
    CHECK ((median_experimental IS NULL AND median_control IS NULL) OR median_unit IS NOT NULL),
    CHECK (ci_low IS NULL OR ci_high IS NULL OR ci_low <= ci_high),
    CHECK (NOT (median_experimental IS NOT NULL AND median_exp_not_reached = 1)),
    CHECK (NOT (median_control IS NOT NULL AND median_ctrl_not_reached = 1))
) STRICT;

-- Связь исследование ↔ молекула с ролью в схеме
CREATE TABLE trial_molecules (
    trial_id               TEXT NOT NULL REFERENCES trials(id) ON DELETE CASCADE,
    canonical_molecule_id  TEXT NOT NULL REFERENCES molecules(canonical_id),
    arm_role               TEXT NOT NULL CHECK (arm_role IN ('EXPERIMENTAL', 'CONTROL', 'BOTH_ARMS', 'UNSPECIFIED')),
    role_note              TEXT,
    match_rule             TEXT NOT NULL,
    PRIMARY KEY (trial_id, canonical_molecule_id)
) STRICT;

-- -----------------------------------------------------------------------------
-- События радара (изменения приоритета) — заполняются начиная с Этапа 2
-- -----------------------------------------------------------------------------
CREATE TABLE events (
    id                     INTEGER PRIMARY KEY,
    trial_id               TEXT REFERENCES trials(id) ON DELETE CASCADE,
    canonical_molecule_id  TEXT REFERENCES molecules(canonical_id),
    raw_record_id          INTEGER REFERENCES raw_records(id) ON DELETE SET NULL,
    event_type             TEXT NOT NULL CHECK (event_type IN (
                               'NEW_PROTOCOL', 'RECRUITMENT_START', 'FIRST_IN_HUMAN_DATA',
                               'PHASE2_TARGET_POPULATION_START', 'INTERIM_RESULTS', 'FINAL_RESULTS',
                               'NEGATIVE_RESULTS', 'TRIAL_TERMINATED', 'TRIAL_SUSPENDED', 'TRIAL_WITHDRAWN',
                               'SUBMISSION', 'SUBMISSION_ACCEPTED', 'APPROVAL', 'NEW_INDICATION',
                               'REJECTION', 'WITHDRAWAL', 'STATUS_CHANGE', 'OTHER')),
    event_date             TEXT CHECK (event_date IS NULL OR event_date GLOB '[0-9][0-9][0-9][0-9]' OR event_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]' OR event_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]'),
    publication_date       TEXT CHECK (publication_date IS NULL OR publication_date GLOB '[0-9][0-9][0-9][0-9]' OR publication_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]' OR publication_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]'),
    load_date              TEXT NOT NULL CHECK (load_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]*'),
    priority_delta         REAL NOT NULL,
    reason                 TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    source_url             TEXT NOT NULL CHECK (length(trim(source_url)) > 0),
    CHECK (trial_id IS NOT NULL OR canonical_molecule_id IS NOT NULL)
) STRICT;

CREATE INDEX idx_events_dates ON events(event_date, load_date);

-- -----------------------------------------------------------------------------
-- Российский контекст по молекуле (сводно)
-- -----------------------------------------------------------------------------
CREATE TABLE rf_context (
    canonical_molecule_id       TEXT PRIMARY KEY REFERENCES molecules(canonical_id) ON DELETE CASCADE,
    -- NOT_VERIFIED: статус в ГРЛС не сверен; это НЕ утверждение об отсутствии регистрации
    grls_status                 TEXT NOT NULL CHECK (grls_status IN ('REGISTERED', 'NOT_REGISTERED', 'NOT_VERIFIED', 'UNKNOWN')),
    guideline_diff              TEXT,          -- NULL = не анализировалось
    patents_json                TEXT CHECK (patents_json IS NULL OR json_valid(patents_json)),               -- NULL = поиск не проводился (не «патентов нет»)
    five_year_competitors_json  TEXT CHECK (five_year_competitors_json IS NULL OR json_valid(five_year_competitors_json)),
    updated_at                  TEXT NOT NULL,
    source_note                 TEXT
) STRICT;

-- Российские инструкции и регистрационные сведения (лист «Регистрация РФ»)
CREATE TABLE rf_registrations (
    id                   TEXT PRIMARY KEY,     -- 'RU-REG-01'
    raw_record_id        INTEGER REFERENCES raw_records(id) ON DELETE SET NULL,
    inn_or_regimen       TEXT NOT NULL,
    product_details      TEXT,
    indication_text      TEXT,
    verification_level   TEXT,
    reference_codes      TEXT,                 -- '[R1]' и т.п. из справочника
    grls_status_raw      TEXT NOT NULL,
    grls_status          TEXT NOT NULL CHECK (grls_status IN ('REGISTERED', 'NOT_REGISTERED', 'NOT_VERIFIED', 'UNKNOWN')),
    source_note          TEXT,                 -- текст, если первичный документ не получен
    check_date           TEXT CHECK (check_date IS NULL OR check_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]'),
    load_date            TEXT NOT NULL
) STRICT;

CREATE TABLE rf_registration_molecules (
    registration_id        TEXT NOT NULL REFERENCES rf_registrations(id) ON DELETE CASCADE,
    canonical_molecule_id  TEXT NOT NULL REFERENCES molecules(canonical_id),
    match_rule             TEXT NOT NULL,
    PRIMARY KEY (registration_id, canonical_molecule_id)
) STRICT;

-- -----------------------------------------------------------------------------
-- Эпидемиология РФ (лист «РФ 2024», Каприн и соавт., табл. 51)
-- Единица счёта обязательна: пациенты и ЗНО — разные знаменатели
-- -----------------------------------------------------------------------------
CREATE TABLE rf_epidemiology (
    id                         INTEGER PRIMARY KEY,
    raw_record_id              INTEGER REFERENCES raw_records(id) ON DELETE SET NULL,
    year                       INTEGER NOT NULL CHECK (year BETWEEN 1990 AND 2100),
    territory                  TEXT NOT NULL DEFAULT 'RU',
    icd10                      TEXT NOT NULL,                 -- 'C61'
    indicator_code             TEXT NOT NULL,
    indicator_label            TEXT NOT NULL,
    value                      REAL NOT NULL,
    unit_raw                   TEXT NOT NULL,
    count_unit                 TEXT NOT NULL CHECK (count_unit IN ('PATIENTS', 'TUMORS', 'PERCENT', 'PERCENT_OF_TUMORS', 'PER_100K_POPULATION')),
    denominator_indicator_code TEXT,                          -- для долей: относительно какого показателя
    interpretation_note        TEXT,
    print_page                 INTEGER,
    source_table               TEXT,
    source_url                 TEXT NOT NULL,
    publication_date           TEXT CHECK (publication_date IS NULL OR publication_date GLOB '[0-9][0-9][0-9][0-9]' OR publication_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]' OR publication_date GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]'),
    load_date                  TEXT NOT NULL,
    data_kind                  TEXT NOT NULL CHECK (data_kind IN ('OBSERVED', 'ESTIMATED')),
    UNIQUE (year, territory, icd10, indicator_code),
    CHECK (count_unit NOT IN ('PATIENTS', 'TUMORS') OR (value >= 0 AND value = CAST(value AS INTEGER))),
    CHECK (count_unit NOT IN ('PERCENT', 'PERCENT_OF_TUMORS') OR (value >= 0 AND value <= 100)),
    CHECK (count_unit <> 'PERCENT_OF_TUMORS' OR denominator_indicator_code IS NOT NULL)
) STRICT;

-- -----------------------------------------------------------------------------
-- Словарь конечных точек и критериев (лист «Критерии»)
-- -----------------------------------------------------------------------------
CREATE TABLE endpoint_definitions (
    code              TEXT PRIMARY KEY,
    category          TEXT NOT NULL CHECK (category IN ('ENDPOINT', 'RESPONSE_CRITERIA', 'SAFETY_SCALE', 'BIOCHEMICAL_RESPONSE', 'SOURCE_TEXT_CODE', 'REGISTRY_STATUS_CODE')),
    name              TEXT NOT NULL,
    definition        TEXT NOT NULL,
    required_context  TEXT,
    source_ref        TEXT NOT NULL,       -- URL или 'Метаданные справочника' / 'Коды реестра'
    raw_record_id     INTEGER REFERENCES raw_records(id) ON DELETE SET NULL
) STRICT;

-- Правила чтения справочника (лист «Как использовать»)
CREATE TABLE reference_rules (
    id             INTEGER PRIMARY KEY,
    topic          TEXT NOT NULL UNIQUE,
    rule           TEXT NOT NULL,
    consequence    TEXT,
    raw_record_id  INTEGER REFERENCES raw_records(id) ON DELETE SET NULL
) STRICT;

-- Оговорки листов (строка 4 каждого листа) и ограничения интерпретации
CREATE TABLE reference_notes (
    id         INTEGER PRIMARY KEY,
    sheet      TEXT NOT NULL,
    cell       TEXT NOT NULL,
    note_kind  TEXT NOT NULL CHECK (note_kind IN ('SHEET_TITLE', 'SHEET_DISCLAIMER', 'INTERPRETATION_LIMIT')),
    text       TEXT NOT NULL,
    UNIQUE (sheet, cell)
) STRICT;

-- Учебный пример ФЭ (лист «Пример ФЭ»): ячейки с формулами для автосверки Excel ↔ Rust
CREATE TABLE pe_example_cells (
    cell               TEXT PRIMARY KEY,            -- 'B14'
    row_num            INTEGER NOT NULL,
    col_letter         TEXT NOT NULL,
    section            TEXT,
    row_label          TEXT,
    column_header      TEXT,
    value_num          REAL,
    value_text         TEXT,
    formula            TEXT,
    cached_value_text  TEXT,
    is_editable_input  INTEGER NOT NULL CHECK (is_editable_input IN (0, 1)),
    note               TEXT,
    CHECK (formula IS NULL OR formula GLOB '=*'),
    CHECK (NOT (formula IS NOT NULL AND is_editable_input = 1))
) STRICT;

-- -----------------------------------------------------------------------------
-- Допущения для когортной модели (все — ESTIMATED, если не доказано обратное)
-- -----------------------------------------------------------------------------
CREATE TABLE assumptions (
    scenario_id           TEXT NOT NULL,
    cohort_name           TEXT NOT NULL,
    base_patients         REAL CHECK (base_patients IS NULL OR base_patients >= 0),
    base_patients_unit    TEXT CHECK (base_patients_unit IS NULL OR base_patients_unit IN ('PATIENTS', 'TUMORS')),
    data_kind             TEXT NOT NULL CHECK (data_kind IN ('OBSERVED', 'ESTIMATED')),
    test_rate             REAL CHECK (test_rate        IS NULL OR (test_rate        >= 0 AND test_rate        <= 1)),
    mutation_rate         REAL CHECK (mutation_rate    IS NULL OR (mutation_rate    >= 0 AND mutation_rate    <= 1)),
    eligibility_rate      REAL CHECK (eligibility_rate IS NULL OR (eligibility_rate >= 0 AND eligibility_rate <= 1)),
    start_rate            REAL CHECK (start_rate       IS NULL OR (start_rate       >= 0 AND start_rate       <= 1)),
    price_rub             REAL CHECK (price_rub     IS NULL OR price_rub     >= 0),
    net_price_rub         REAL CHECK (net_price_rub IS NULL OR net_price_rub >= 0),
    launch_year           INTEGER CHECK (launch_year IS NULL OR launch_year BETWEEN 2000 AND 2100),
    cycle_retention_json  TEXT CHECK (cycle_retention_json IS NULL OR (json_valid(cycle_retention_json) AND json_type(cycle_retention_json) = 'array')),
    extra_json            TEXT CHECK (extra_json IS NULL OR json_valid(extra_json)),
    source_note           TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    PRIMARY KEY (scenario_id, cohort_name)
) STRICT;

-- -----------------------------------------------------------------------------
-- Представления для проверок и UI
-- -----------------------------------------------------------------------------
CREATE VIEW v_endpoint_status_summary AS
SELECT endpoint_code, status, COUNT(*) AS n
FROM trial_endpoints
GROUP BY endpoint_code, status;

-- Медианы для сравнения ТОЛЬКО внутри одного КИ (экспериментальная vs контроль).
-- Межисследовательское ранжирование запрещено: см. trials.comparability_note.
CREATE VIEW v_within_trial_medians AS
SELECT t.id AS trial_id, t.acronym, e.endpoint_code, e.progression_kind,
       e.median_experimental, e.median_exp_not_reached,
       e.median_control, e.median_ctrl_not_reached, e.median_unit,
       e.value AS hazard_ratio, e.ci_low, e.ci_high, e.ci_level,
       t.comparability_note
FROM trial_endpoints e
JOIN trials t ON t.id = e.trial_id
WHERE e.endpoint_code IN ('PFS', 'OS');
