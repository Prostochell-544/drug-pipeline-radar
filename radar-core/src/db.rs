//! Работа с единой SQLite-БД: миграции, запись/чтение контрактных сущностей и
//! детерминированная валидация (`radar-core validate`).
//!
//! Схема берётся из `migrations/NNN_*.sql` (вшиты в бинарник через
//! `include_str!`), SHA-256 каждой сверяется с `schema_migrations.sha256`, поэтому
//! расхождение схемы между Rust и Python обнаруживается сразу.

use crate::models::*;
use rusqlite::types::{FromSql, FromSqlError, FromSqlResult, ToSql, ToSqlOutput, ValueRef};
use rusqlite::{params, Connection, OptionalExtension, Row};
use serde::Serialize;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::path::Path;
use thiserror::Error;

/// Миграция схемы: те же файлы применяет Python (`radar-ingest/radar_db.py`).
#[derive(Debug, Clone, Copy)]
pub struct Migration {
    pub version: i64,
    pub name: &'static str,
    pub sql: &'static str,
}

/// Все миграции по возрастанию версии. Новая миграция — новый файл и новая строка
/// здесь и в `radar_db.MIGRATIONS`; применённые файлы не редактируются.
pub const MIGRATIONS: &[Migration] = &[
    Migration { version: 1, name: "001_init.sql", sql: include_str!("../../migrations/001_init.sql") },
    Migration { version: 2, name: "002_staging.sql", sql: include_str!("../../migrations/002_staging.sql") },
    Migration { version: 3, name: "003_process.sql", sql: include_str!("../../migrations/003_process.sql") },
];

/// Отпечаток схемы: SHA-256 от строк `<version>:<sha256 файла>\n` всех миграций.
/// Python вычисляет его так же (`radar_db.schema_fingerprint`).
pub fn schema_fingerprint() -> String {
    let joined: String =
        MIGRATIONS.iter().map(|m| format!("{}:{}\n", m.version, sha256_hex(m.sql.as_bytes()))).collect();
    sha256_hex(joined.as_bytes())
}

/// Все прикладные таблицы схемы (для статистики и проверок).
pub const TABLES: &[&str] = &[
    "snapshots",
    "raw_records",
    "sources",
    "entity_sources",
    "molecules",
    "cohort_nodes",
    "trials",
    "trial_endpoints",
    "trial_molecules",
    "events",
    "rf_context",
    "rf_registrations",
    "rf_registration_molecules",
    "rf_epidemiology",
    "endpoint_definitions",
    "reference_rules",
    "reference_notes",
    "pe_example_cells",
    "assumptions",
    "source_fetches",
    "staged_records",
];

#[derive(Debug, Error)]
pub enum DbError {
    #[error("SQLite: {0}")]
    Sqlite(#[from] rusqlite::Error),
    #[error("JSON: {0}")]
    Json(#[from] serde_json::Error),
    #[error("нарушение контракта: {0}")]
    Contract(#[from] ContractError),
    #[error("контрольная сумма миграции {name} в БД ({stored}) не совпадает с вшитой ({expected})")]
    ChecksumMismatch { name: String, stored: String, expected: String },
    #[error("в БД применены миграции новее этой сборки radar-core: {0:?}; обновите код")]
    UnknownMigrations(Vec<i64>),
    #[error("некорректная дата: {0}")]
    Date(#[from] DateParseError),
}

pub type DbResult<T> = Result<T, DbError>;

// --- Мост enum ↔ SQLite -----------------------------------------------------

macro_rules! impl_sql_for_string_enums {
    ($($t:ty),+ $(,)?) => {$(
        impl ToSql for $t {
            fn to_sql(&self) -> rusqlite::Result<ToSqlOutput<'_>> {
                Ok(ToSqlOutput::from(self.as_str()))
            }
        }
        impl FromSql for $t {
            fn column_result(value: ValueRef<'_>) -> FromSqlResult<Self> {
                let s = value.as_str()?;
                s.parse::<$t>().map_err(|e| FromSqlError::Other(Box::new(e)))
            }
        }
    )+};
}

impl_sql_for_string_enums!(
    EndpointStatus, DataKind, EndpointCode, ProgressionKind, Phase, DiseaseState, CohortStatus,
    ArmRole, Modality, DecisionType, GrlsStatus, Registry, SnapshotKind, SnapshotStatus, EventType, CountUnit,
);

impl ToSql for PartialDate {
    fn to_sql(&self) -> rusqlite::Result<ToSqlOutput<'_>> {
        Ok(ToSqlOutput::from(self.to_string()))
    }
}

impl FromSql for PartialDate {
    fn column_result(value: ValueRef<'_>) -> FromSqlResult<Self> {
        PartialDate::parse(value.as_str()?).map_err(|e| FromSqlError::Other(Box::new(e)))
    }
}

/// SHA-256 в нижнем шестнадцатеричном виде.
pub fn sha256_hex(data: &[u8]) -> String {
    Sha256::digest(data).iter().map(|b| format!("{b:02x}")).collect()
}

pub fn now_utc_iso() -> String {
    // Без внешних зависимостей: секунды Unix → ISO-8601 UTC.
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    // Алгоритм civil_from_days (Howard Hinnant)
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + i64::from(m <= 2);
    format!("{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}Z", rem / 3600, (rem % 3600) / 60, rem % 60)
}

/// Итог применения миграций.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MigrationOutcome {
    /// Применены перечисленные версии.
    Applied(Vec<i64>),
    AlreadyApplied,
}

// --- Отчёт валидации -----------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum Severity {
    Error,
    Warning,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ValidationIssue {
    pub severity: Severity,
    pub check: &'static str,
    pub entity: String,
    pub message: String,
}

#[derive(Debug, Clone, Default, Serialize)]
pub struct ValidationReport {
    pub schema_sha256: String,
    /// Сколько объектов проверено каждой проверкой.
    pub checked: BTreeMap<&'static str, usize>,
    pub issues: Vec<ValidationIssue>,
}

impl ValidationReport {
    pub fn errors(&self) -> usize {
        self.issues.iter().filter(|i| i.severity == Severity::Error).count()
    }
    pub fn warnings(&self) -> usize {
        self.issues.iter().filter(|i| i.severity == Severity::Warning).count()
    }
    pub fn is_ok(&self) -> bool {
        self.errors() == 0
    }
    fn push(&mut self, severity: Severity, check: &'static str, entity: impl Into<String>, message: impl Into<String>) {
        self.issues.push(ValidationIssue { severity, check, entity: entity.into(), message: message.into() });
    }
    fn count(&mut self, check: &'static str, n: usize) {
        *self.checked.entry(check).or_default() += n;
    }
}

/// Ожидаемые единицы ключевых показателей РФ: пациенты и ЗНО не взаимозаменяемы.
const EPI_EXPECTED_UNITS: &[(&str, CountUnit)] = &[
    ("NEW_PATIENTS_REGISTERED", CountUnit::Patients),
    ("REGISTERED_TUMORS", CountUnit::Tumors),
    ("CONTINGENT_EOY", CountUnit::Patients),
    ("CONTINGENT_5Y_PLUS", CountUnit::Patients),
];

// --- Db --------------------------------------------------------------------------

pub struct Db {
    conn: Connection,
}

impl Db {
    pub fn open(path: impl AsRef<Path>) -> DbResult<Self> {
        Self::configure(Connection::open(path)?)
    }

    pub fn open_in_memory() -> DbResult<Self> {
        Self::configure(Connection::open_in_memory()?)
    }

    fn configure(conn: Connection) -> DbResult<Self> {
        conn.pragma_update(None, "foreign_keys", true)?;
        Ok(Db { conn })
    }

    pub fn conn(&self) -> &Connection {
        &self.conn
    }

    fn table_exists(&self, name: &str) -> DbResult<bool> {
        Ok(self
            .conn
            .query_row("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?1", [name], |_| Ok(()))
            .optional()?
            .is_some())
    }

    /// Версии и контрольные суммы миграций, записанные в БД.
    fn applied_migrations(&self) -> DbResult<BTreeMap<i64, String>> {
        if !self.table_exists("schema_migrations")? {
            return Ok(BTreeMap::new());
        }
        let mut stmt = self.conn.prepare("SELECT version, sha256 FROM schema_migrations")?;
        let rows = stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<_, _>>()?;
        Ok(rows)
    }

    /// Применяет недостающие миграции по порядку; сверяет контрольные суммы применённых.
    pub fn migrate(&mut self) -> DbResult<MigrationOutcome> {
        let applied = self.applied_migrations()?;
        let unknown: Vec<i64> =
            applied.keys().filter(|v| !MIGRATIONS.iter().any(|m| m.version == **v)).copied().collect();
        if !unknown.is_empty() {
            return Err(DbError::UnknownMigrations(unknown));
        }
        let mut done = Vec::new();
        for m in MIGRATIONS {
            let expected = sha256_hex(m.sql.as_bytes());
            if let Some(stored) = applied.get(&m.version) {
                if *stored != expected {
                    return Err(DbError::ChecksumMismatch { name: m.name.into(), stored: stored.clone(), expected });
                }
                continue;
            }
            let tx = self.conn.transaction()?;
            tx.execute_batch(m.sql)?;
            tx.execute(
                "INSERT INTO schema_migrations (version, name, sha256, applied_at, applied_by) VALUES (?1, ?2, ?3, ?4, 'radar-core')",
                params![m.version, m.name, expected, now_utc_iso()],
            )?;
            tx.commit()?;
            done.push(m.version);
        }
        Ok(if done.is_empty() { MigrationOutcome::AlreadyApplied } else { MigrationOutcome::Applied(done) })
    }

    // --- запись -------------------------------------------------------------

    pub fn insert_snapshot(&self, s: &Snapshot) -> DbResult<()> {
        self.conn.execute(
            "INSERT INTO snapshots (id, created_at, kind, window_start, window_end, therapeutic_areas, status, source_file, source_sha256, snapshot_dir, note)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11)",
            params![
                s.id, s.created_at, s.kind, s.window_start, s.window_end,
                serde_json::to_string(&s.therapeutic_areas)?, s.status, s.source_file, s.source_sha256, s.snapshot_dir, s.note
            ],
        )?;
        Ok(())
    }

    pub fn insert_raw_record(&self, r: &RawRecord) -> DbResult<i64> {
        if r.source_url.trim().is_empty() {
            return Err(ContractError::MissingSourceUrl.into());
        }
        let payload = serde_json::to_string(&r.raw_payload)?;
        self.conn.execute(
            "INSERT INTO raw_records (snapshot_id, source, external_id, raw_payload, payload_sha256, event_date, publication_date, load_date, source_url)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9)",
            params![
                r.snapshot_id, r.source, r.external_id, payload, sha256_hex(payload.as_bytes()),
                r.event_date, r.publication_date, r.load_date, r.source_url
            ],
        )?;
        Ok(self.conn.last_insert_rowid())
    }

    pub fn upsert_molecule(&self, m: &Molecule) -> DbResult<()> {
        let now = now_utc_iso();
        self.conn.execute(
            "INSERT INTO molecules (canonical_id, inn, inn_ru, dev_codes_json, synonyms_json, modality, mechanism, target, izvarino_fit_score, dictionary_source, created_at, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?11)
             ON CONFLICT(canonical_id) DO UPDATE SET
                inn = excluded.inn, inn_ru = excluded.inn_ru, dev_codes_json = excluded.dev_codes_json,
                synonyms_json = excluded.synonyms_json, modality = excluded.modality, mechanism = excluded.mechanism,
                target = excluded.target, izvarino_fit_score = excluded.izvarino_fit_score,
                dictionary_source = excluded.dictionary_source, updated_at = excluded.updated_at",
            params![
                m.canonical_id, m.inn, m.inn_ru, serde_json::to_string(&m.dev_codes)?, serde_json::to_string(&m.synonyms)?,
                m.modality, m.mechanism, m.target, m.izvarino_fit_score, m.dictionary_source, now
            ],
        )?;
        Ok(())
    }

    /// Записывает исследование вместе с конечными точками в одной транзакции.
    /// Каждая конечная точка предварительно проходит [`TrialEndpoint::validate`].
    pub fn insert_trial(&mut self, t: &Trial, endpoints: &[TrialEndpoint]) -> DbResult<()> {
        for ep in endpoints {
            ep.validate()?;
        }
        let tx = self.conn.transaction()?;
        tx.execute(
            "INSERT INTO trials (id, canonical_molecule_id, molecule_rule, registry, registry_id, acronym, nct_ids_json, phase, phase_raw,
                                 disease_area, disease_state, disease_state_raw, population, experimental_arm, control_arm,
                                 cohort_node_id, cohort_status, cohort_rule, n_enrolled, endpoints_json, safety_json, limitations,
                                 comparability_note, source_url, publication_years, event_date, publication_date, load_date, check_date, data_kind)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20, ?21, ?22, ?23, ?24, ?25, ?26, ?27, ?28, ?29, ?30)",
            params![
                t.id, t.canonical_molecule_id, t.molecule_rule, t.registry, t.registry_id, t.acronym,
                serde_json::to_string(&t.nct_ids)?, t.phase, t.phase_raw, t.disease_area, t.disease_state, t.disease_state_raw,
                t.population, t.experimental_arm, t.control_arm, t.cohort_node_id, t.cohort_status, t.cohort_rule, t.n_enrolled,
                serde_json::to_string(endpoints)?, serde_json::to_string(&t.safety)?, t.limitations, t.comparability_note,
                t.source_url, t.publication_years, t.event_date, t.publication_date, t.load_date, t.check_date, t.data_kind
            ],
        )?;
        for ep in endpoints {
            insert_endpoint(&tx, &t.id, ep)?;
        }
        tx.commit()?;
        Ok(())
    }

    // --- чтение -------------------------------------------------------------

    pub fn get_trial(&self, id: &str) -> DbResult<Option<Trial>> {
        let row = self
            .conn
            .query_row(
                "SELECT id, canonical_molecule_id, molecule_rule, registry, registry_id, acronym, nct_ids_json, phase, phase_raw,
                        disease_area, disease_state, disease_state_raw, population, experimental_arm, control_arm, cohort_node_id,
                        cohort_status, cohort_rule, n_enrolled, safety_json, limitations, comparability_note, source_url,
                        publication_years, event_date, publication_date, load_date, check_date, data_kind
                 FROM trials WHERE id = ?1",
                [id],
                |r| {
                    let nct: String = r.get(6)?;
                    let safety: String = r.get(19)?;
                    Ok((
                        Trial {
                            id: r.get(0)?,
                            canonical_molecule_id: r.get(1)?,
                            molecule_rule: r.get(2)?,
                            registry: r.get(3)?,
                            registry_id: r.get(4)?,
                            acronym: r.get(5)?,
                            nct_ids: Vec::new(),
                            phase: r.get(7)?,
                            phase_raw: r.get(8)?,
                            disease_area: r.get(9)?,
                            disease_state: r.get(10)?,
                            disease_state_raw: r.get(11)?,
                            population: r.get(12)?,
                            experimental_arm: r.get(13)?,
                            control_arm: r.get(14)?,
                            cohort_node_id: r.get(15)?,
                            cohort_status: r.get(16)?,
                            cohort_rule: r.get(17)?,
                            n_enrolled: r.get(18)?,
                            safety: serde_json::Value::Null,
                            limitations: r.get(20)?,
                            comparability_note: r.get(21)?,
                            source_url: r.get(22)?,
                            publication_years: r.get(23)?,
                            event_date: r.get(24)?,
                            publication_date: r.get(25)?,
                            load_date: r.get(26)?,
                            check_date: r.get(27)?,
                            data_kind: r.get(28)?,
                        },
                        nct,
                        safety,
                    ))
                },
            )
            .optional()?;
        match row {
            None => Ok(None),
            Some((mut t, nct, safety)) => {
                t.nct_ids = serde_json::from_str(&nct)?;
                t.safety = serde_json::from_str(&safety)?;
                Ok(Some(t))
            }
        }
    }

    pub fn trial_endpoints(&self, trial_id: &str) -> DbResult<Vec<TrialEndpoint>> {
        let mut stmt = self.conn.prepare(&format!("{ENDPOINT_SELECT} WHERE trial_id = ?1 ORDER BY id"))?;
        let rows = stmt.query_map([trial_id], |r| endpoint_from_row(r).map(|(_, ep)| ep))?;
        Ok(rows.collect::<Result<Vec<_>, _>>()?)
    }

    /// Число строк в каждой прикладной таблице (в порядке [`TABLES`]).
    pub fn table_counts(&self) -> DbResult<Vec<(&'static str, i64)>> {
        TABLES
            .iter()
            .map(|t| {
                let n: i64 = self.conn.query_row(&format!("SELECT COUNT(*) FROM {t}"), [], |r| r.get(0))?;
                Ok((*t, n))
            })
            .collect()
    }

    // --- валидация -------------------------------------------------------------

    /// Полная детерминированная проверка БД на соответствие контракту.
    pub fn validate(&self) -> DbResult<ValidationReport> {
        let mut rep = ValidationReport { schema_sha256: schema_fingerprint(), ..Default::default() };
        self.check_schema(&mut rep)?;
        self.check_foreign_keys(&mut rep)?;
        self.check_endpoints(&mut rep)?;
        self.check_trials(&mut rep)?;
        self.check_dates(&mut rep)?;
        self.check_epidemiology(&mut rep)?;
        self.check_molecules(&mut rep)?;
        self.check_staged(&mut rep)?;
        Ok(rep)
    }

    fn check_schema(&self, rep: &mut ValidationReport) -> DbResult<()> {
        rep.count("schema_checksum", MIGRATIONS.len());
        let applied = self.applied_migrations()?;
        for m in MIGRATIONS {
            let expected = sha256_hex(m.sql.as_bytes());
            match applied.get(&m.version) {
                None => rep.push(
                    Severity::Error,
                    "schema_checksum",
                    m.name,
                    "миграция не применена (radar-core migrate или radar-ingest seed)",
                ),
                Some(s) if *s != expected => {
                    rep.push(Severity::Error, "schema_checksum", m.name, format!("SHA-256 в БД {s} ≠ вшитой {expected}"))
                }
                Some(_) => {}
            }
        }
        for v in applied.keys().filter(|v| !MIGRATIONS.iter().any(|m| m.version == **v)) {
            rep.push(Severity::Error, "schema_checksum", "schema_migrations", format!("версия {v} неизвестна этой сборке"));
        }
        Ok(())
    }

    /// Буфер сборщика: каждая запись PENDING разбирается по контракту StagedRecord.
    fn check_staged(&self, rep: &mut ValidationReport) -> DbResult<()> {
        let mut stmt = self.conn.prepare(
            "SELECT s.id, s.source, s.external_id, s.record_kind, s.extractor_kind, s.normalized_json, r.source, r.external_id \
             FROM staged_records s JOIN raw_records r ON r.id = s.raw_record_id WHERE s.status = 'PENDING' ORDER BY s.id",
        )?;
        type Row8 = (i64, String, String, String, String, String, String, String);
        let rows: Vec<Row8> = stmt
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?, r.get(5)?, r.get(6)?, r.get(7)?)))?
            .collect::<Result<_, _>>()?;
        rep.count("staged_contract", rows.len());
        for (id, source, external_id, kind, extractor, json, raw_source, raw_external) in rows {
            let entity = format!("staged_records#{id} {source}:{external_id}");
            if (&source, &external_id) != (&raw_source, &raw_external) {
                rep.push(Severity::Error, "staged_contract", &entity, "source/external_id не совпадают с raw_records");
            }
            match serde_json::from_str::<crate::contract::StagedRecord>(&json) {
                Err(e) => rep.push(Severity::Error, "staged_contract", &entity, format!("не разбирается: {e}")),
                Ok(rec) => {
                    if rec.record_kind.as_str() != kind || rec.extractor.kind.as_str() != extractor {
                        rep.push(Severity::Error, "staged_contract", &entity, "record_kind/extractor_kind ≠ столбцам таблицы");
                    }
                    if (rec.source.as_str(), rec.external_id.as_str()) != (source.as_str(), external_id.as_str()) {
                        rep.push(Severity::Error, "staged_contract", &entity, "source/external_id в JSON ≠ столбцам таблицы");
                    }
                    for p in rec.problems() {
                        rep.push(Severity::Error, "staged_contract", &entity, p);
                    }
                }
            }
        }
        Ok(())
    }

    fn check_foreign_keys(&self, rep: &mut ValidationReport) -> DbResult<()> {
        let mut stmt = self.conn.prepare("PRAGMA foreign_key_check")?;
        let rows: Vec<(String, Option<i64>, String)> =
            stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?.collect::<Result<_, _>>()?;
        rep.count("foreign_keys", 1);
        for (table, rowid, parent) in rows {
            rep.push(Severity::Error, "foreign_keys", format!("{table}#{}", rowid.unwrap_or(-1)), format!("нет родителя в {parent}"));
        }
        Ok(())
    }

    fn check_endpoints(&self, rep: &mut ValidationReport) -> DbResult<()> {
        let mut by_trial: BTreeMap<String, Vec<TrialEndpoint>> = BTreeMap::new();
        {
            let mut stmt = self.conn.prepare(&format!("{ENDPOINT_SELECT} ORDER BY trial_id, id"))?;
            let mut rows = stmt.query([])?;
            while let Some(r) = rows.next()? {
                let id: i64 = r.get("id")?;
                match endpoint_from_row(r) {
                    Ok((trial_id, ep)) => {
                        rep.count("endpoint_contract", 1);
                        if let Err(e) = ep.validate() {
                            rep.push(Severity::Error, "endpoint_contract", format!("{trial_id}/{}", ep.endpoint_code), e.to_string());
                        }
                        self.endpoint_text_warnings(rep, &trial_id, &ep);
                        by_trial.entry(trial_id).or_default().push(ep);
                    }
                    Err(e) => rep.push(Severity::Error, "endpoint_contract", format!("trial_endpoints#{id}"), e.to_string()),
                }
            }
        }
        // endpoints_json — точная сериализация строк trial_endpoints
        let mut stmt = self.conn.prepare("SELECT id, endpoints_json FROM trials ORDER BY id")?;
        let trials: Vec<(String, String)> = stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<_, _>>()?;
        for (trial_id, json) in trials {
            rep.count("endpoints_json_consistency", 1);
            let parsed: Vec<TrialEndpoint> = match serde_json::from_str(&json) {
                Ok(v) => v,
                Err(e) => {
                    rep.push(Severity::Error, "endpoints_json_consistency", &trial_id, format!("endpoints_json не соответствует контракту: {e}"));
                    continue;
                }
            };
            let key = |v: &[TrialEndpoint]| {
                let mut v = v.to_vec();
                v.sort_by_key(|e| e.endpoint_code);
                v
            };
            let rows = by_trial.get(&trial_id).map(|v| key(v)).unwrap_or_default();
            if key(&parsed) != rows {
                rep.push(Severity::Error, "endpoints_json_consistency", &trial_id, "endpoints_json расходится с trial_endpoints");
            }
        }
        Ok(())
    }

    fn endpoint_text_warnings(&self, rep: &mut ValidationReport, trial_id: &str, ep: &TrialEndpoint) {
        let quote = ep.value.quote.as_deref().unwrap_or("").to_lowercase();
        let entity = || format!("{trial_id}/{}", ep.endpoint_code);
        match ep.value.status {
            EndpointStatus::AvailableWithNotReached if !quote.contains("не достигнут") => {
                rep.push(Severity::Warning, "endpoint_text", entity(), "статус AVAILABLE_WITH_NOT_REACHED, но в цитате нет «не достигнута»")
            }
            EndpointStatus::AvailableWithNotReached if ep.median_experimental.is_some() && ep.median_control.is_some() => rep.push(
                Severity::Warning,
                "endpoint_text",
                entity(),
                "статус AVAILABLE_WITH_NOT_REACHED, но обе медианы извлечены — «не достигнута» может относиться к значимости; сверить статус",
            ),
            // Пустая цитата у NOT_EXTRACTED — норма (реестр без результатов); предупреждаем только о тексте результата.
            EndpointStatus::NotExtracted if !quote.trim().is_empty() && !quote.starts_with("не извлечено") => {
                rep.push(Severity::Warning, "endpoint_text", entity(), "статус NOT_EXTRACTED, но цитата содержит текст результата — требуется ручная сверка")
            }
            EndpointStatus::Available if quote.starts_with("не извлечено") => {
                rep.push(Severity::Error, "endpoint_text", entity(), "статус AVAILABLE при цитате «Не извлечено»")
            }
            _ => {}
        }
    }

    fn check_trials(&self, rep: &mut ValidationReport) -> DbResult<()> {
        let mut stmt = self.conn.prepare("SELECT id FROM trials ORDER BY id")?;
        let ids: Vec<String> = stmt.query_map([], |r| r.get(0))?.collect::<Result<_, _>>()?;
        for id in ids {
            rep.count("trial_contract", 1);
            match self.get_trial(&id) {
                Err(e) => rep.push(Severity::Error, "trial_contract", &id, e.to_string()),
                Ok(None) => {}
                Ok(Some(t)) => {
                    if t.comparability_note.trim().is_empty() {
                        rep.push(Severity::Error, "trial_contract", &id, "нет флага ограничений сопоставимости");
                    }
                    if !is_valid_load_date(&t.load_date) {
                        rep.push(Severity::Error, "trial_contract", &id, format!("некорректная load_date {:?}", t.load_date));
                    }
                    if t.canonical_molecule_id.is_some() != t.molecule_rule.is_some() {
                        rep.push(Severity::Warning, "trial_contract", &id, "canonical_molecule_id без правила выбора (или наоборот)");
                    }
                }
            }
        }
        Ok(())
    }

    fn check_dates(&self, rep: &mut ValidationReport) -> DbResult<()> {
        // GLOB в схеме проверяет форму, здесь — календарную корректность.
        for (table, key) in [("raw_records", "id"), ("trials", "id"), ("events", "id")] {
            let sql = format!("SELECT CAST({key} AS TEXT), event_date, publication_date, load_date FROM {table}");
            let mut stmt = self.conn.prepare(&sql)?;
            let rows: Vec<(String, Option<String>, Option<String>, String)> =
                stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))?.collect::<Result<_, _>>()?;
            for (id, ev, publ, load) in rows {
                rep.count("three_dates", 1);
                for (field, val) in [("event_date", ev), ("publication_date", publ)] {
                    if let Some(v) = val {
                        if let Err(e) = PartialDate::parse(&v) {
                            rep.push(Severity::Error, "three_dates", format!("{table}#{id}"), format!("{field}: {e}"));
                        }
                    }
                }
                if !is_valid_load_date(&load) {
                    rep.push(Severity::Error, "three_dates", format!("{table}#{id}"), format!("load_date {load:?}"));
                }
            }
        }
        Ok(())
    }

    fn check_epidemiology(&self, rep: &mut ValidationReport) -> DbResult<()> {
        let mut stmt = self.conn.prepare(
            "SELECT year, indicator_code, count_unit, denominator_indicator_code FROM rf_epidemiology ORDER BY year, indicator_code",
        )?;
        let rows: Vec<(i64, String, CountUnit, Option<String>)> =
            stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))?.collect::<Result<_, _>>()?;
        let unit_of: BTreeMap<(i64, &str), CountUnit> = rows.iter().map(|(y, c, u, _)| ((*y, c.as_str()), *u)).collect();
        for (year, code, unit, denom) in &rows {
            rep.count("rf_units", 1);
            let entity = format!("{year}/{code}");
            if let Some((_, expected)) = EPI_EXPECTED_UNITS.iter().find(|(c, _)| c == code) {
                if expected != unit {
                    rep.push(Severity::Error, "rf_units", &entity, format!("ожидалась единица {expected}, в БД {unit}"));
                }
            }
            if let Some(d) = denom {
                match unit_of.get(&(*year, d.as_str())) {
                    None => rep.push(Severity::Error, "rf_units", &entity, format!("знаменатель {d} отсутствует за {year}")),
                    Some(du) if *unit == CountUnit::PercentOfTumors && *du != CountUnit::Tumors => rep.push(
                        Severity::Error,
                        "rf_units",
                        &entity,
                        format!("доля от ЗНО, но знаменатель {d} в единицах {du}"),
                    ),
                    Some(du) if *unit == CountUnit::Percent && du.is_share() => {
                        rep.push(Severity::Error, "rf_units", &entity, format!("знаменатель {d} сам является долей"))
                    }
                    _ => {}
                }
            }
        }
        Ok(())
    }

    fn check_molecules(&self, rep: &mut ValidationReport) -> DbResult<()> {
        let mut stmt = self.conn.prepare("SELECT canonical_id, dev_codes_json, synonyms_json, modality FROM molecules")?;
        let rows: Vec<(String, String, String, String)> =
            stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))?.collect::<Result<_, _>>()?;
        for (id, codes, syn, modality) in rows {
            rep.count("molecule_contract", 1);
            for (field, json) in [("dev_codes_json", codes), ("synonyms_json", syn)] {
                if serde_json::from_str::<Vec<String>>(&json).is_err() {
                    rep.push(Severity::Error, "molecule_contract", &id, format!("{field} не является массивом строк"));
                }
            }
            if modality.parse::<Modality>().is_err() {
                rep.push(Severity::Error, "molecule_contract", &id, format!("неизвестная модальность {modality}"));
            }
        }
        Ok(())
    }
}

const ENDPOINT_SELECT: &str = "SELECT id, trial_id, endpoint_code, progression_kind, endpoint_label_raw, status, value, unit, ci_low, ci_high,
        ci_level, denominator, median_experimental, median_control, median_unit, median_exp_not_reached, median_ctrl_not_reached,
        quote, parse_rule, data_kind, source_url FROM trial_endpoints";

fn endpoint_from_row(r: &Row<'_>) -> rusqlite::Result<(String, TrialEndpoint)> {
    let flag = |v: Option<i64>| v.map(|x| x != 0);
    Ok((
        r.get("trial_id")?,
        TrialEndpoint {
            endpoint_code: r.get("endpoint_code")?,
            progression_kind: r.get("progression_kind")?,
            endpoint_label_raw: r.get("endpoint_label_raw")?,
            value: EndpointValue {
                status: r.get("status")?,
                value: r.get("value")?,
                unit: r.get("unit")?,
                ci_low: r.get("ci_low")?,
                ci_high: r.get("ci_high")?,
                denominator: r.get("denominator")?,
                source_url: r.get("source_url")?,
                quote: r.get("quote")?,
            },
            ci_level: r.get("ci_level")?,
            median_experimental: r.get("median_experimental")?,
            median_control: r.get("median_control")?,
            median_unit: r.get("median_unit")?,
            median_exp_not_reached: flag(r.get("median_exp_not_reached")?),
            median_ctrl_not_reached: flag(r.get("median_ctrl_not_reached")?),
            parse_rule: r.get("parse_rule")?,
            data_kind: r.get("data_kind")?,
        },
    ))
}

fn insert_endpoint(conn: &Connection, trial_id: &str, ep: &TrialEndpoint) -> DbResult<()> {
    let v = &ep.value;
    conn.execute(
        "INSERT INTO trial_endpoints (trial_id, endpoint_code, progression_kind, endpoint_label_raw, status, value, unit, ci_low, ci_high,
                                      ci_level, denominator, median_experimental, median_control, median_unit, median_exp_not_reached,
                                      median_ctrl_not_reached, quote, parse_rule, data_kind, source_url)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20)",
        params![
            trial_id, ep.endpoint_code, ep.progression_kind, ep.endpoint_label_raw, v.status, v.value, v.unit, v.ci_low, v.ci_high,
            ep.ci_level, v.denominator, ep.median_experimental, ep.median_control, ep.median_unit,
            ep.median_exp_not_reached.map(i64::from), ep.median_ctrl_not_reached.map(i64::from),
            v.quote, ep.parse_rule, ep.data_kind, v.source_url
        ],
    )?;
    Ok(())
}

// ---------------------------------------------------------------------------
// Тесты
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    const URL: &str = "https://pubmed.ncbi.nlm.nih.gov/28578607/";

    fn migrated() -> Db {
        let mut db = Db::open_in_memory().unwrap();
        assert_eq!(db.migrate().unwrap(), MigrationOutcome::Applied(vec![1, 2, 3]));
        db
    }

    fn snapshot(db: &Db) {
        db.insert_snapshot(&Snapshot {
            id: "ref-test".into(),
            created_at: "2026-11-29T00:00:00Z".into(),
            kind: SnapshotKind::Reference,
            window_start: None,
            window_end: None,
            therapeutic_areas: vec!["oncology/prostate".into()],
            status: SnapshotStatus::Complete,
            source_file: Some("data/reference/Prostate_Cancer_Trial_Registry.xlsx".into()),
            source_sha256: None,
            snapshot_dir: None,
            note: None,
        })
        .unwrap();
    }

    fn molecule(db: &Db) {
        db.upsert_molecule(&Molecule {
            canonical_id: "mol_abiraterone".into(),
            inn: "abiraterone".into(),
            inn_ru: Some("абиратерон".into()),
            dev_codes: vec!["CB7630".into()],
            synonyms: vec![],
            modality: Modality::SmallMolecule,
            mechanism: None,
            target: None,
            izvarino_fit_score: None,
            dictionary_source: "test".into(),
        })
        .unwrap();
    }

    fn cohort_node(db: &Db) {
        db.conn()
            .execute(
                "INSERT INTO cohort_nodes (node_id, node_kind, label, disease_state, source_url) VALUES ('mhspc', 'NODE', 'мГЧРПЖ', 'MHSPC', 'file:test')",
                [],
            )
            .unwrap();
    }

    fn trial() -> Trial {
        Trial {
            id: "KI-01".into(),
            canonical_molecule_id: Some("mol_abiraterone".into()),
            molecule_rule: Some("test".into()),
            registry: Registry::Reference,
            registry_id: "KI-01".into(),
            acronym: Some("LATITUDE".into()),
            nct_ids: vec![],
            phase: Phase::Phase3,
            phase_raw: Some("III".into()),
            disease_area: "oncology/prostate".into(),
            disease_state: Some(DiseaseState::Mhspc),
            disease_state_raw: Some("mHSPC".into()),
            population: None,
            experimental_arm: Some("Абиратерон + преднизон + АДТ".into()),
            control_arm: Some("Плацебо + АДТ".into()),
            cohort_node_id: Some("mhspc".into()),
            cohort_status: CohortStatus::Confirmed,
            cohort_rule: "test".into(),
            n_enrolled: Some(1199),
            safety: serde_json::json!({"status": "AVAILABLE"}),
            limitations: None,
            comparability_note: "Не ранжировать между КИ".into(),
            source_url: URL.into(),
            publication_years: Some("2017 / 2019".into()),
            event_date: None,
            publication_date: Some(PartialDate::Year(2019)),
            load_date: "2026-11-29T00:00:00Z".into(),
            check_date: Some(PartialDate::Date(2026, 11, 21)),
            data_kind: DataKind::Observed,
        }
    }

    fn endpoints() -> Vec<TrialEndpoint> {
        vec![
            TrialEndpoint {
                endpoint_code: EndpointCode::Pfs,
                progression_kind: Some(ProgressionKind::Rpfs),
                endpoint_label_raw: Some("rPFS".into()),
                value: EndpointValue {
                    status: EndpointStatus::Available,
                    value: Some(0.47),
                    unit: Some("HR".into()),
                    ci_low: Some(0.39),
                    ci_high: Some(0.55),
                    denominator: None,
                    source_url: URL.into(),
                    quote: Some("33,0 против 14,8 мес; HR 0,47 (95% ДИ 0,39–0,55), 2017".into()),
                },
                ci_level: Some(95.0),
                median_experimental: Some(33.0),
                median_control: Some(14.8),
                median_unit: Some("months".into()),
                median_exp_not_reached: Some(false),
                median_ctrl_not_reached: Some(false),
                parse_rule: "test".into(),
                data_kind: DataKind::Observed,
            },
            TrialEndpoint {
                endpoint_code: EndpointCode::Orr,
                progression_kind: None,
                endpoint_label_raw: None,
                value: EndpointValue::not_extracted(URL, Some("Не извлечено из проверенного источника".into())),
                ci_level: None,
                median_experimental: None,
                median_control: None,
                median_unit: None,
                median_exp_not_reached: None,
                median_ctrl_not_reached: None,
                parse_rule: "test".into(),
                data_kind: DataKind::Observed,
            },
        ]
    }

    fn seeded() -> Db {
        let mut db = migrated();
        snapshot(&db);
        molecule(&db);
        cohort_node(&db);
        db.insert_trial(&trial(), &endpoints()).unwrap();
        db
    }

    #[test]
    fn migration_is_idempotent_and_checksummed() {
        let mut db = migrated();
        assert_eq!(db.migrate().unwrap(), MigrationOutcome::AlreadyApplied);
        db.conn().execute("UPDATE schema_migrations SET sha256 = ?1 WHERE version = 2", [&"0".repeat(64)]).unwrap();
        assert!(matches!(db.migrate(), Err(DbError::ChecksumMismatch { .. })));
        let rep = db.validate().unwrap();
        assert!(rep.issues.iter().any(|i| i.check == "schema_checksum"));
    }

    #[test]
    fn all_contract_tables_exist() {
        let db = migrated();
        let counts = db.table_counts().unwrap();
        assert_eq!(counts.len(), TABLES.len());
        assert!(counts.iter().all(|(_, n)| *n == 0));
    }

    #[test]
    fn trial_roundtrip_with_endpoints() {
        let db = seeded();
        let t = db.get_trial("KI-01").unwrap().unwrap();
        assert_eq!(t, trial());
        let eps = db.trial_endpoints("KI-01").unwrap();
        assert_eq!(eps, endpoints());
        let rep = db.validate().unwrap();
        assert!(rep.is_ok(), "{:?}", rep.issues);
        assert_eq!(rep.warnings(), 0, "{:?}", rep.issues);
    }

    #[test]
    fn schema_rejects_numbers_for_not_extracted() {
        let db = seeded();
        let err = db.conn().execute(
            "UPDATE trial_endpoints SET value = 0, unit = '%' WHERE trial_id = 'KI-01' AND endpoint_code = 'ORR'",
            [],
        );
        assert!(err.is_err(), "CHECK должен запрещать 0 при NOT_EXTRACTED");
    }

    #[test]
    fn schema_rejects_unknown_status_and_phase() {
        let db = seeded();
        assert!(db.conn().execute("UPDATE trial_endpoints SET status = 'MISSING' WHERE id = 1", []).is_err());
        assert!(db.conn().execute("UPDATE trials SET phase = 'III' WHERE id = 'KI-01'", []).is_err());
    }

    #[test]
    fn schema_requires_progression_kind_only_for_pfs() {
        let db = seeded();
        assert!(db.conn().execute("UPDATE trial_endpoints SET progression_kind = NULL WHERE endpoint_code = 'PFS'", []).is_err());
        assert!(db.conn().execute("UPDATE trial_endpoints SET progression_kind = 'MFS' WHERE endpoint_code = 'ORR'", []).is_err());
    }

    #[test]
    fn insert_trial_rejects_contract_violation_atomically() {
        let mut db = migrated();
        snapshot(&db);
        molecule(&db);
        cohort_node(&db);
        let mut eps = endpoints();
        eps[1].value.value = Some(0.0);
        eps[1].value.unit = Some("%".into());
        assert!(matches!(db.insert_trial(&trial(), &eps), Err(DbError::Contract(_))));
        assert!(db.get_trial("KI-01").unwrap().is_none());
    }

    #[test]
    fn raw_records_require_load_date_and_url() {
        let db = seeded();
        let rec = RawRecord {
            id: None,
            snapshot_id: "ref-test".into(),
            source: "reference_xlsx".into(),
            external_id: "Исследования!R7".into(),
            raw_payload: serde_json::json!({"ID": "KI-01"}),
            event_date: None,
            publication_date: Some(PartialDate::Date(2026, 11, 21)),
            load_date: "2026-11-29T00:00:00Z".into(),
            source_url: "file:data/reference/Prostate_Cancer_Trial_Registry.xlsx#Исследования!A7:W7".into(),
        };
        assert!(db.insert_raw_record(&rec).unwrap() > 0);

        let mut no_url = rec.clone();
        no_url.external_id = "x".into();
        no_url.source_url = " ".into();
        assert!(matches!(db.insert_raw_record(&no_url), Err(DbError::Contract(ContractError::MissingSourceUrl))));

        let bad_date = db.conn().execute(
            "INSERT INTO raw_records (snapshot_id, source, external_id, raw_payload, payload_sha256, load_date, source_url)
             VALUES ('ref-test', 's', 'y', '{}', ?1, '29.11.2026', 'https://x')",
            [&"a".repeat(64)],
        );
        assert!(bad_date.is_err());
    }

    #[test]
    fn validate_detects_endpoints_json_drift() {
        let db = seeded();
        db.conn().execute("UPDATE trial_endpoints SET value = 0.5 WHERE endpoint_code = 'PFS'", []).unwrap();
        let rep = db.validate().unwrap();
        assert!(rep.issues.iter().any(|i| i.check == "endpoints_json_consistency"), "{:?}", rep.issues);
    }

    #[test]
    fn validate_flags_calendar_invalid_dates() {
        let db = seeded();
        db.conn().execute("UPDATE trials SET event_date = '2024-02-30' WHERE id = 'KI-01'", []).unwrap();
        let rep = db.validate().unwrap();
        assert!(rep.issues.iter().any(|i| i.check == "three_dates" && i.severity == Severity::Error));
    }

    #[test]
    fn patients_and_tumors_units_are_enforced() {
        let db = migrated();
        let ins = |code: &str, value: f64, unit: &str, denom: Option<&str>| {
            db.conn().execute(
                "INSERT INTO rf_epidemiology (year, icd10, indicator_code, indicator_label, value, unit_raw, count_unit, denominator_indicator_code, source_url, load_date, data_kind)
                 VALUES (2024, 'C61', ?1, ?1, ?2, ?3, ?3, ?4, 'https://glavonco.ru/upload/onco2024.pdf', '2026-11-29', 'OBSERVED')",
                params![code, value, unit, denom],
            )
        };
        // Ошибка: 65 200 ЗНО записаны как пациенты
        ins("NEW_PATIENTS_REGISTERED", 59_405.0, "PATIENTS", None).unwrap();
        ins("REGISTERED_TUMORS", 65_200.0, "PATIENTS", None).unwrap();
        // Доля стадии от ЗНО со знаменателем-пациентами
        ins("STAGE_IV", 18.1, "PERCENT_OF_TUMORS", Some("NEW_PATIENTS_REGISTERED")).unwrap();
        let rep = db.validate().unwrap();
        let unit_errors = rep.issues.iter().filter(|i| i.check == "rf_units").count();
        assert_eq!(unit_errors, 2, "{:?}", rep.issues);
        // Доля стадии без знаменателя запрещена схемой
        assert!(ins("STAGE_III", 14.2, "PERCENT_OF_TUMORS", None).is_err());
        // Дробное число пациентов запрещено схемой
        assert!(ins("CONTINGENT_EOY", 343_636.5, "PATIENTS", None).is_err());
    }

    #[test]
    fn now_utc_iso_is_valid_load_date() {
        assert!(is_valid_load_date(&now_utc_iso()));
    }
}
