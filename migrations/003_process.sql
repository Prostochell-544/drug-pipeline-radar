-- 003: поля, которые заполняет `radar-core process` из буфера staged_records.
-- Статус КИ, причина остановки, спонсор, страны центров и дата последнего
-- обновления нужны для стоп-факторов, событий и отчёта о покрытии стран.

ALTER TABLE trials ADD COLUMN title TEXT;
ALTER TABLE trials ADD COLUMN overall_status TEXT CHECK (overall_status IS NULL OR overall_status IN (
    'NOT_YET_RECRUITING', 'RECRUITING', 'ENROLLING_BY_INVITATION', 'ACTIVE_NOT_RECRUITING',
    'COMPLETED', 'SUSPENDED', 'TERMINATED', 'WITHDRAWN', 'UNKNOWN'));
ALTER TABLE trials ADD COLUMN why_stopped TEXT;
ALTER TABLE trials ADD COLUMN sponsor TEXT;
ALTER TABLE trials ADD COLUMN countries_json TEXT CHECK (countries_json IS NULL OR (json_valid(countries_json) AND json_type(countries_json) = 'array'));
ALTER TABLE trials ADD COLUMN last_update_date TEXT;
ALTER TABLE trials ADD COLUMN staged_record_id INTEGER REFERENCES staged_records(id) ON DELETE SET NULL;

-- Журнал сшивки молекул (лог причин dedup.rs): какая запись источника к какой
-- канонической молекуле отнесена и по какому правилу.
CREATE TABLE molecule_links (
    id                     INTEGER PRIMARY KEY,
    staged_record_id       INTEGER NOT NULL REFERENCES staged_records(id) ON DELETE CASCADE,
    canonical_molecule_id  TEXT    NOT NULL REFERENCES molecules(canonical_id),
    name_raw               TEXT    NOT NULL,
    match_rule             TEXT    NOT NULL,   -- 'DEV_CODE' | 'INN' | 'SYNONYM' | 'NEW'
    match_key              TEXT,
    created_new            INTEGER NOT NULL CHECK (created_new IN (0, 1)),
    UNIQUE (staged_record_id, name_raw)
) STRICT;
CREATE INDEX idx_molecule_links_molecule ON molecule_links(canonical_molecule_id);
CREATE UNIQUE INDEX idx_events_unique ON events(COALESCE(trial_id, ''), COALESCE(canonical_molecule_id, ''), event_type, COALESCE(event_date, ''), source_url);

-- Экспертные оценки подкритериев для досье (то, что не извлекается автоматически:
-- безопасность из публикаций, патентное окно, дифференциация). Каждая строка —
-- с автором, причиной и ссылкой; в скоринге видна как ESTIMATED/OBSERVED с пометкой.
CREATE TABLE analyst_inputs (
    canonical_molecule_id  TEXT    NOT NULL REFERENCES molecules(canonical_id) ON DELETE CASCADE,
    criterion_code         TEXT    NOT NULL CHECK (criterion_code IN (
                               'EFFICACY', 'SAFETY', 'DESIGN', 'REG_MOMENTUM', 'COHORT_SIZE', 'UNMET_NEED_RF', 'CAGR',
                               'DENSITY_5Y', 'TIME_GAP', 'DIFFERENTIATION', 'PATENT_WINDOW', 'OWNER_TYPE', 'UMBRELLA_RISK',
                               'MODALITY_FIT', 'ECONOMICS_HTA', 'FUNDING_CHANNEL')),
    score                  INTEGER NOT NULL CHECK (score BETWEEN 0 AND 5),
    status                 TEXT    NOT NULL CHECK (status IN ('OBSERVED', 'ESTIMATED')),
    reason                 TEXT    NOT NULL CHECK (length(trim(reason)) > 0),
    source_url             TEXT    CHECK (source_url IS NULL OR source_url GLOB 'http*://*'),
    author                 TEXT    NOT NULL,
    updated_at             TEXT    NOT NULL,
    PRIMARY KEY (canonical_molecule_id, criterion_code)
) STRICT;
