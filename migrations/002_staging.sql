-- =============================================================================
-- 002_staging.sql — буфер между сборщиком (Python) и ядром (Rust)
-- =============================================================================
-- Граница ответственности:
--   radar-ingest (Python) ПИШЕТ: snapshots, raw_records, source_fetches,
--                                staged_records (status = 'PENDING').
--   radar-core   (Rust)   ЧИТАЕТ staged_records, сшивает молекулы (dedup),
--                         пишет molecules / trials / trial_endpoints / events /
--                         rf_context и переводит запись в PROCESSED или REJECTED.
-- Python не пишет канонические таблицы и не присваивает canonical_id.
--
-- Формат staged_records.normalized_json — contracts/staged_record.schema.json
-- (версия контракта — в столбце contract_version).
-- =============================================================================

-- -----------------------------------------------------------------------------
-- Журнал обращений к источникам: недоступность фиксируется, а не скрывается
-- -----------------------------------------------------------------------------
CREATE TABLE source_fetches (
    id              INTEGER PRIMARY KEY,
    snapshot_id     TEXT    NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    source          TEXT    NOT NULL,         -- 'ctgov' | 'openfda' | 'pubmed' | 'jrct' | 'chictr' | 'cde' | 'grls'
    status          TEXT    NOT NULL CHECK (status IN (
                        'OK',                 -- ответ получен и сохранён
                        'EMPTY',              -- ответ получен, записей за окно нет
                        'FAILED',             -- сетевая/HTTP-ошибка после повторов
                        'BLOCKED',            -- источник требует CAPTCHA/входа: не обходим
                        'SKIPPED_OFFLINE',    -- офлайн-режим, источник не опрашивался
                        'NOT_IMPLEMENTED')),  -- адаптер ещё заготовка
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    query           TEXT,                     -- параметры запроса (без секретов)
    http_status     INTEGER,
    n_records       INTEGER CHECK (n_records IS NULL OR n_records >= 0),
    snapshot_path   TEXT,                     -- data/snapshots/<date>/<source>/...
    error           TEXT,
    CHECK (status NOT IN ('FAILED', 'BLOCKED') OR error IS NOT NULL),
    CHECK (status <> 'OK' OR n_records IS NOT NULL)
) STRICT;

CREATE INDEX idx_source_fetches_snapshot ON source_fetches(snapshot_id, source);

-- -----------------------------------------------------------------------------
-- Нормализованные записи, ожидающие обработки ядром
-- -----------------------------------------------------------------------------
CREATE TABLE staged_records (
    id                INTEGER PRIMARY KEY,
    raw_record_id     INTEGER NOT NULL REFERENCES raw_records(id) ON DELETE CASCADE,
    snapshot_id       TEXT    NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    source            TEXT    NOT NULL,
    external_id       TEXT    NOT NULL,
    record_kind       TEXT    NOT NULL CHECK (record_kind IN ('TRIAL', 'REGULATORY_ACTION', 'PUBLICATION', 'RF_REGISTRATION')),
    contract_version  INTEGER NOT NULL CHECK (contract_version >= 1),
    extractor_kind    TEXT    NOT NULL CHECK (extractor_kind IN ('DETERMINISTIC', 'LLM', 'MANUAL')),
    extractor_name    TEXT    NOT NULL,
    extractor_model   TEXT,                   -- только для LLM
    normalized_json   TEXT    NOT NULL CHECK (json_valid(normalized_json) AND json_type(normalized_json) = 'object'),
    status            TEXT    NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'PROCESSED', 'REJECTED')),
    reject_reason     TEXT,
    created_at        TEXT    NOT NULL,
    processed_at      TEXT,
    UNIQUE (raw_record_id, extractor_kind),
    CHECK ((extractor_kind = 'LLM') = (extractor_model IS NOT NULL)),
    CHECK (status <> 'REJECTED' OR reject_reason IS NOT NULL),
    CHECK ((status = 'PENDING') = (processed_at IS NULL))
) STRICT;

CREATE INDEX idx_staged_records_pending ON staged_records(status, snapshot_id);
