//! Контракты обмена между `radar-ingest` / `radar-ui` (Python) и `radar-core` (Rust).
//!
//! Три документа, версия контракта — [`CONTRACT_VERSION`]:
//! * [`StagedRecord`] — нормализованная запись источника, которую сборщик кладёт в
//!   `staged_records.normalized_json`; `radar-core process` превращает её в
//!   канонические молекулы, исследования и события;
//! * [`ReleaseReport`] — вывод `radar-core release --json` (топ кандидатов);
//! * [`SimulateReport`] — вывод `radar-core simulate --json` (фармакоэкономика);
//! * [`ScoringBatch`] / [`ScoreReport`] — вход и вывод `radar-core score` (скоринг,
//!   типы — в [`crate::scoring`]).
//!
//! Rust-типы — источник истины. JSON Schema для Python генерируется из них
//! (`radar-core schema`) в `contracts/schema/`; тест `schemas_are_up_to_date`
//! падает, если закоммиченные схемы устарели. Изменения контракта — только
//! добавлением необязательных полей; удаление или смена смысла поля требует
//! повышения [`CONTRACT_VERSION`].

use crate::models::*;
use crate::scoring::{ScoreBreakdown, ScoreReport, ScoringBatch, Tier};
use schemars::JsonSchema;
use serde::{Deserialize, Serialize};

/// Текущая версия контрактов обмена.
pub const CONTRACT_VERSION: u32 = 1;

// ---------------------------------------------------------------------------
// Перечисления контракта
// ---------------------------------------------------------------------------

crate::string_enum! {
    /// Тип нормализованной записи; определяет, какой блок заполнен.
    pub enum RecordKind {
        Trial => "TRIAL",
        RegulatoryAction => "REGULATORY_ACTION",
        Publication => "PUBLICATION",
        RfRegistration => "RF_REGISTRATION",
    }
}

crate::string_enum! {
    /// Кто извлёк данные из сырой записи.
    pub enum ExtractorKind {
        /// Детерминированный парсер адаптера.
        Deterministic => "DETERMINISTIC",
        /// LLM-экстрактор: каждое значение обязано иметь дословную цитату.
        Llm => "LLM",
        /// Ручной ввод аналитика.
        Manual => "MANUAL",
    }
}

crate::string_enum! {
    /// Статус набора исследования (нормализованный из реестра).
    pub enum TrialStatus {
        NotYetRecruiting => "NOT_YET_RECRUITING",
        Recruiting => "RECRUITING",
        EnrollingByInvitation => "ENROLLING_BY_INVITATION",
        ActiveNotRecruiting => "ACTIVE_NOT_RECRUITING",
        Completed => "COMPLETED",
        Suspended => "SUSPENDED",
        Terminated => "TERMINATED",
        Withdrawn => "WITHDRAWN",
        Unknown => "UNKNOWN",
    }
}

crate::string_enum! {
    /// Фактическое или плановое число участников.
    pub enum EnrollmentKind {
        Actual => "ACTUAL",
        Anticipated => "ANTICIPATED",
        Unknown => "UNKNOWN",
    }
}

crate::string_enum! {
    /// Регулятор.
    pub enum Authority {
        Fda => "FDA",
        Pmda => "PMDA",
        Nmpa => "NMPA",
        Cde => "CDE",
        Ema => "EMA",
        MinzdravRf => "MINZDRAV_RF",
        Other => "OTHER",
    }
}

crate::string_enum! {
    /// Статус компонента скоринга.
    pub enum ComponentStatus {
        /// Значение вычислено из данных.
        Computed => "COMPUTED",
        /// Данных нет; вклад не вычисляется (не подменяется нулём).
        NotExtracted => "NOT_EXTRACTED",
        /// Компонент неприменим к этому кандидату.
        NotApplicable => "NOT_APPLICABLE",
    }
}

crate::string_enum! {
    /// Итог расчёта ICER.
    pub enum IcerStatus {
        Computed => "COMPUTED",
        /// Эффекты равны: ICER не определён (деление на ноль не выполняется).
        EffectDiffZero => "EFFECT_DIFF_ZERO",
        /// Новый препарат дешевле и эффективнее.
        Dominant => "DOMINANT",
        /// Новый препарат дороже и не эффективнее.
        Dominated => "DOMINATED",
        /// Нет данных о стоимости или эффекте.
        NotExtracted => "NOT_EXTRACTED",
    }
}

/// Действия регулятора, допустимые в [`StagedRegulatory::action`].
pub const REGULATORY_ACTIONS: &[EventType] = &[
    EventType::Submission,
    EventType::SubmissionAccepted,
    EventType::Approval,
    EventType::NewIndication,
    EventType::Rejection,
    EventType::Withdrawal,
    EventType::StatusChange,
    EventType::Other,
];

// ---------------------------------------------------------------------------
// StagedRecord — то, что пишет сборщик
// ---------------------------------------------------------------------------

/// Нормализованная запись одного источника (одна строка `staged_records`).
///
/// Сборщик не присваивает `canonical_id` и не сшивает молекулы: он передаёт
/// сырые названия, коды и подсказки; сшивка — `radar-core` (dedup.rs).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct StagedRecord {
    /// Версия контракта; сейчас 1.
    pub contract_version: u32,
    pub record_kind: RecordKind,
    /// Код источника: ctgov | openfda | pubmed | jrct | chictr | cde | grls | manual.
    pub source: String,
    /// Идентификатор в источнике (NCT-номер, jRCT-ID, номер заявки, PMID …); совпадает с raw_records.external_id.
    pub external_id: String,
    /// Прямая http(s)-ссылка на запись в первоисточнике.
    pub source_url: String,
    /// Дата самого события (старт набора, одобрение …); null — неизвестна.
    pub event_date: Option<PartialDate>,
    /// Дата публикации записи источником (posted / published); null — неизвестна.
    pub publication_date: Option<PartialDate>,
    /// Дата загрузки нами: YYYY-MM-DD или дата-время ISO-8601.
    pub load_date: String,
    /// OBSERVED — данные источника; ESTIMATED — оценка/допущение.
    pub data_kind: DataKind,
    pub extractor: Extractor,
    /// Вмешательства (препараты/продукты) в том виде, как в источнике.
    #[serde(default)]
    pub interventions: Vec<Intervention>,
    /// Заполняется только при record_kind = TRIAL.
    pub trial: Option<StagedTrial>,
    /// Заполняется только при record_kind = REGULATORY_ACTION.
    pub regulatory: Option<StagedRegulatory>,
    /// Заполняется только при record_kind = PUBLICATION.
    pub publication: Option<StagedPublication>,
    /// Заполняется только при record_kind = RF_REGISTRATION.
    pub rf_registration: Option<StagedRfRegistration>,
    /// Замечания парсера (неоднозначности, пропущенные поля).
    #[serde(default)]
    pub warnings: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Extractor {
    pub kind: ExtractorKind,
    /// Имя парсера, например 'ctgov_v2'.
    pub name: String,
    /// Версия парсера (semver).
    pub version: String,
    /// Модель LLM; обязательна при kind = LLM и запрещена иначе.
    pub model: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Intervention {
    /// Название ровно как в источнике.
    pub name_raw: String,
    /// МНН (INN), если источник его явно указывает; не угадывать.
    pub inn: Option<String>,
    /// Коды разработки (например 'ABC-1234'), найденные в источнике.
    #[serde(default)]
    pub dev_codes: Vec<String>,
    /// Прочие названия из источника (торговые, синонимы).
    #[serde(default)]
    pub synonyms: Vec<String>,
    /// Подсказка о модальности, если источник её сообщает.
    pub modality_hint: Option<Modality>,
    pub arm_role: ArmRole,
    pub quote: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct StagedTrial {
    pub registry: Registry,
    pub registry_id: String,
    /// Другие номера того же КИ (NCT ↔ jRCT ↔ ChiCTR, номера спонсора).
    #[serde(default)]
    pub secondary_ids: Vec<String>,
    pub title: Option<String>,
    pub acronym: Option<String>,
    pub phase: Phase,
    pub phase_raw: Option<String>,
    pub overall_status: TrialStatus,
    pub status_raw: Option<String>,
    pub why_stopped: Option<String>,
    pub sponsor: Option<String>,
    /// Заболевания как в источнике.
    #[serde(default)]
    pub conditions: Vec<String>,
    /// Терапевтическая область: 'oncology/prostate', 'cardiology', 'endocrinology' …; null — не определена.
    pub disease_area: Option<String>,
    pub disease_state_hint: Option<DiseaseState>,
    pub cohort_hint: Option<CohortHint>,
    pub enrollment: Option<Enrollment>,
    pub start_date: Option<PartialDate>,
    pub primary_completion_date: Option<PartialDate>,
    pub completion_date: Option<PartialDate>,
    pub first_posted_date: Option<PartialDate>,
    pub last_update_date: Option<PartialDate>,
    pub results_first_posted_date: Option<PartialDate>,
    /// Страны центров (как в источнике).
    #[serde(default)]
    pub countries: Vec<String>,
    /// Есть ли опубликованные в реестре результаты; null — неизвестно.
    pub has_results: Option<bool>,
    /// Конечные точки (контракт EndpointValue). Пусто — ничего не извлекалось.
    #[serde(default)]
    pub endpoints: Vec<TrialEndpoint>,
    /// Нежелательные явления степени ≥ 3.
    #[serde(default)]
    pub safety_events: Vec<SafetyEvent>,
    /// Отличие от клинреков РФ (обычно от LLM, всегда с цитатой).
    pub guideline_diff: Option<QuotedText>,
    /// Конкуренты на горизонте ~5 лет, упомянутые в источнике.
    #[serde(default)]
    pub competitors_5y: Vec<CompetitorNote>,
}

/// Гипотеза сборщика об узле маршрута пациента (узлы — cohort_nodes).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct CohortHint {
    /// node_id из cohort_nodes; null при status = UNMAPPED.
    pub node_id: Option<String>,
    pub status: CohortStatus,
    /// Правило или цитата, по которой сделано сопоставление.
    pub rule: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Enrollment {
    /// Число участников; null — не указано (не 0).
    pub count: Option<u32>,
    pub kind: EnrollmentKind,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct SafetyEvent {
    /// Название НЯ как в источнике.
    pub term: String,
    /// Минимальная степень CTCAE; допускается только ≥ 3.
    pub grade_min: u8,
    pub arm: ArmRole,
    /// Частота, %; null — не извлечена.
    pub rate_percent: Option<f64>,
    pub n_events: Option<u32>,
    pub denominator: Option<u32>,
    pub quote: String,
    pub source_url: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct QuotedText {
    /// Краткая формулировка.
    pub text: String,
    /// Дословная цитата-основание.
    pub quote: String,
    pub source_url: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct CompetitorNote {
    pub name: String,
    pub note: Option<String>,
    pub quote: String,
    pub source_url: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct StagedRegulatory {
    pub authority: Authority,
    /// Одно из: SUBMISSION, SUBMISSION_ACCEPTED, APPROVAL, NEW_INDICATION, REJECTION, WITHDRAWAL, STATUS_CHANGE, OTHER.
    pub action: EventType,
    /// Номер заявки (NDA/BLA, номер PMDA/NMPA).
    pub application_number: Option<String>,
    pub product_name: Option<String>,
    pub sponsor: Option<String>,
    pub indication_text: Option<String>,
    pub action_date: Option<PartialDate>,
    /// Ссылка на документ (письмо об одобрении, инструкция), если отличается от source_url.
    pub document_url: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct StagedPublication {
    pub pmid: Option<String>,
    pub doi: Option<String>,
    pub title: String,
    pub journal: Option<String>,
    /// Номера КИ, упомянутые в публикации (NCT…, jRCT…, ChiCTR…).
    #[serde(default)]
    pub linked_registry_ids: Vec<String>,
    pub abstract_text: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct StagedRfRegistration {
    /// Номер регистрационного удостоверения (ЛП-№…).
    pub registration_number: Option<String>,
    pub trade_name: Option<String>,
    /// МНН как в ГРЛС.
    pub inn_raw: String,
    pub holder: Option<String>,
    pub registration_date: Option<PartialDate>,
    pub status_raw: String,
    /// NOT_VERIFIED — не сверено; это не утверждение об отсутствии регистрации.
    pub grls_status: GrlsStatus,
    #[serde(default)]
    pub dosage_forms: Vec<String>,
}

fn is_http_url(s: &str) -> bool {
    s.starts_with("https://") || s.starts_with("http://")
}

impl StagedRecord {
    /// Проверки, которые не выражаются JSON Schema. Пустой список — запись корректна.
    pub fn problems(&self) -> Vec<String> {
        let mut out = Vec::new();
        if self.contract_version != CONTRACT_VERSION {
            out.push(format!("contract_version {} не поддерживается (ожидается {CONTRACT_VERSION})", self.contract_version));
        }
        if self.source.trim().is_empty() || self.external_id.trim().is_empty() {
            out.push("source и external_id обязательны".into());
        }
        if !is_http_url(&self.source_url) {
            out.push(format!("source_url {:?}: нужна http(s)-ссылка на первоисточник", self.source_url));
        }
        if !is_valid_load_date(&self.load_date) {
            out.push(format!("load_date {:?}: ожидается YYYY-MM-DD или дата-время", self.load_date));
        }
        let llm = self.extractor.kind == ExtractorKind::Llm;
        if llm != self.extractor.model.is_some() {
            out.push("extractor.model указывается тогда и только тогда, когда extractor.kind = LLM".into());
        }
        let blocks = [
            (RecordKind::Trial, self.trial.is_some()),
            (RecordKind::RegulatoryAction, self.regulatory.is_some()),
            (RecordKind::Publication, self.publication.is_some()),
            (RecordKind::RfRegistration, self.rf_registration.is_some()),
        ];
        for (kind, present) in blocks {
            if present != (kind == self.record_kind) {
                out.push(format!("record_kind = {}: блок для {kind} {}", self.record_kind, if present { "лишний" } else { "отсутствует" }));
            }
        }
        if llm {
            for i in &self.interventions {
                if i.quote.as_deref().is_none_or(|q| q.trim().is_empty()) {
                    out.push(format!("вмешательство {:?} от LLM без цитаты", i.name_raw));
                }
            }
        }
        if let Some(t) = &self.trial {
            self.trial_problems(t, llm, &mut out);
        }
        if let Some(r) = &self.regulatory {
            if !REGULATORY_ACTIONS.contains(&r.action) {
                out.push(format!("regulatory.action {} не относится к действиям регулятора", r.action));
            }
            if let Some(u) = &r.document_url {
                if !is_http_url(u) {
                    out.push(format!("regulatory.document_url {u:?}: нужна http(s)-ссылка"));
                }
            }
        }
        if let Some(p) = &self.publication {
            if p.title.trim().is_empty() {
                out.push("publication.title пуст".into());
            }
        }
        out
    }

    fn trial_problems(&self, t: &StagedTrial, llm: bool, out: &mut Vec<String>) {
        if t.registry_id.trim().is_empty() {
            out.push("trial.registry_id пуст".into());
        }
        if t.registry == Registry::Reference {
            out.push("trial.registry = REFERENCE зарезервирован за эталонным справочником".into());
        }
        if let Some(h) = &t.cohort_hint {
            if (h.status == CohortStatus::Unmapped) != h.node_id.is_none() {
                out.push("cohort_hint: node_id = null тогда и только тогда, когда status = UNMAPPED".into());
            }
            if llm && h.status == CohortStatus::Confirmed {
                out.push("cohort_hint от LLM может быть только HYPOTHESIS или UNMAPPED".into());
            }
        }
        if let Some(Enrollment { count: Some(0), .. }) = &t.enrollment {
            out.push("enrollment.count = 0: неизвестное число участников передаётся как null".into());
        }
        let mut codes = std::collections::BTreeSet::new();
        for e in &t.endpoints {
            if !codes.insert(e.endpoint_code) {
                out.push(format!("конечная точка {} повторяется", e.endpoint_code));
            }
            if let Err(err) = e.validate() {
                out.push(format!("{}: {err}", e.endpoint_code));
            }
            if !is_http_url(&e.value.source_url) {
                out.push(format!("{}: source_url должен быть http(s)-ссылкой", e.endpoint_code));
            }
            if llm && e.value.status.allows_estimate() && e.value.quote.as_deref().is_none_or(|q| q.trim().is_empty()) {
                out.push(format!("{}: значение от LLM без дословной цитаты не принимается", e.endpoint_code));
            }
        }
        for s in &t.safety_events {
            if s.grade_min < 3 {
                out.push(format!("НЯ {:?}: grade_min {} < 3", s.term, s.grade_min));
            }
            if s.rate_percent.is_some_and(|r| !(0.0..=100.0).contains(&r)) {
                out.push(format!("НЯ {:?}: rate_percent вне 0–100", s.term));
            }
            if s.quote.trim().is_empty() || !is_http_url(&s.source_url) {
                out.push(format!("НЯ {:?}: нужны цитата и http(s)-источник", s.term));
            }
        }
        let quoted = t.guideline_diff.iter().map(|q| (&q.quote, &q.source_url));
        let competitors = t.competitors_5y.iter().map(|c| (&c.quote, &c.source_url));
        if quoted.chain(competitors).any(|(q, u)| q.trim().is_empty() || !is_http_url(u)) {
            out.push("guideline_diff / competitors_5y: нужны цитата и http(s)-источник".into());
        }
    }
}

// ---------------------------------------------------------------------------
// ReleaseReport — вывод `radar-core release --json`
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct ReleaseReport {
    pub contract_version: u32,
    /// Момент формирования, ISO-8601 UTC.
    pub generated_at: String,
    pub window: DateWindow,
    /// Срезы, данные которых вошли в выпуск.
    pub snapshot_ids: Vec<String>,
    /// Версия формулы скоринга (меняется при изменении весов).
    pub scoring_version: String,
    /// Кандидаты по порядку выдачи; rank начинается с 1. С `score_breakdown` —
    /// по Tier (A → C), внутри ранга по убыванию score; без него — по убыванию score.
    pub candidates: Vec<Candidate>,
    #[serde(default)]
    pub warnings: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct DateWindow {
    pub from: PartialDate,
    pub to: PartialDate,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Candidate {
    pub rank: u32,
    pub canonical_molecule_id: String,
    pub inn: String,
    pub inn_ru: Option<String>,
    #[serde(default)]
    pub dev_codes: Vec<String>,
    pub modality: Modality,
    /// Итоговый балл 0–100 (= score_breakdown.potential_score, если раскладка есть).
    pub score: f64,
    /// Балл в предыдущем выпуске; null — кандидат новый.
    pub score_prev: Option<f64>,
    pub decision: DecisionType,
    /// Разложение балла по блокам: сумма вычисленных вкладов = score.
    pub score_components: Vec<ScoreComponent>,
    /// Полная раскладка: стоп-факторы, 16 подкритериев, DataConfidence, Tier, лог.
    /// Необязательное поле (добавлено без смены версии контракта).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub score_breakdown: Option<ScoreBreakdown>,
    /// События окна, изменившие приоритет.
    #[serde(default)]
    pub events: Vec<CandidateEvent>,
    #[serde(default)]
    pub trials: Vec<CandidateTrial>,
    pub rf_context: Option<RfContextSummary>,
    /// Ограничения сопоставимости (клинические данные из разных КИ не ранжируются напрямую).
    pub comparability_note: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct ScoreComponent {
    /// Машинный код блока: CLINICAL_SIGNAL, COHORT_NEED_RF, COMPETITIVE_WINDOW, IP_RF, IZVARINO_FIT.
    pub code: String,
    /// Подпись для интерфейса.
    pub label: String,
    /// Вес компонента, 0–1.
    pub weight: f64,
    /// Нормированное значение 0–1 (средний балл блока / 5); null при NOT_EXTRACTED / NOT_APPLICABLE.
    pub value: Option<f64>,
    /// Вклад в баллах после перевзвешивания по доступным критериям; null, если value = null (не 0).
    pub contribution: Option<f64>,
    pub status: ComponentStatus,
    /// Объяснение на русском, с указанием источника данных.
    pub reason: String,
    #[serde(default)]
    pub source_urls: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct CandidateEvent {
    pub event_type: EventType,
    pub trial_id: Option<String>,
    pub event_date: Option<PartialDate>,
    pub publication_date: Option<PartialDate>,
    pub load_date: String,
    /// Изменение балла из-за события.
    pub priority_delta: f64,
    pub reason: String,
    pub source_url: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct CandidateTrial {
    pub trial_id: String,
    pub registry: Registry,
    pub registry_id: String,
    pub phase: Phase,
    pub overall_status: Option<TrialStatus>,
    pub cohort_node_id: Option<String>,
    pub cohort_status: CohortStatus,
    pub source_url: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct RfContextSummary {
    pub grls_status: GrlsStatus,
    /// null — не анализировалось.
    pub guideline_diff: Option<String>,
    /// null — патентный поиск не проводился (не «патентов нет»).
    pub patents_note: Option<String>,
    #[serde(default)]
    pub five_year_competitors: Vec<String>,
}

impl ReleaseReport {
    pub fn problems(&self) -> Vec<String> {
        let mut out = Vec::new();
        if self.contract_version != CONTRACT_VERSION {
            out.push(format!("contract_version {} ≠ {CONTRACT_VERSION}", self.contract_version));
        }
        if self.window.from > self.window.to {
            out.push("window.from > window.to".into());
        }
        for (i, c) in self.candidates.iter().enumerate() {
            let id = &c.canonical_molecule_id;
            if c.rank as usize != i + 1 {
                out.push(format!("{id}: rank {} вместо {}", c.rank, i + 1));
            }
            if i > 0 {
                let prev = &self.candidates[i - 1];
                let tier = |c: &Candidate| c.score_breakdown.as_ref().map(|b| b.tier);
                let ordered = match (tier(prev), tier(c)) {
                    (Some(a), Some(b)) => a < b || (a == b && prev.score >= c.score),
                    _ => prev.score >= c.score,
                };
                if !ordered {
                    out.push(format!("{id}: нарушен порядок выдачи (Tier, затем score по убыванию)"));
                }
            }
            if !(0.0..=100.0).contains(&c.score) {
                out.push(format!("{id}: score {} вне 0–100", c.score));
            }
            if c.comparability_note.trim().is_empty() {
                out.push(format!("{id}: пустой comparability_note"));
            }
            let mut sum = 0.0;
            for sc in &c.score_components {
                if sc.value.is_some() != sc.contribution.is_some() {
                    out.push(format!("{id}/{}: value и contribution задаются вместе", sc.code));
                }
                if (sc.status == ComponentStatus::Computed) != sc.value.is_some() {
                    out.push(format!("{id}/{}: value задаётся тогда и только тогда, когда status = COMPUTED", sc.code));
                }
                sum += sc.contribution.unwrap_or(0.0);
            }
            if (sum - c.score).abs() > 0.01 {
                out.push(format!("{id}: сумма вкладов {sum:.2} ≠ score {:.2}", c.score));
            }
            if let Some(b) = &c.score_breakdown {
                out.extend(crate::scoring::breakdown_problems(b).into_iter().map(|p| format!("{id}: {p}")));
                if b.potential_score.is_none_or(|p| (p - c.score).abs() > 0.01) {
                    out.push(format!("{id}: score ≠ score_breakdown.potential_score"));
                }
                if b.decision != c.decision {
                    out.push(format!("{id}: decision ≠ score_breakdown.decision"));
                }
                if b.scoring_version != self.scoring_version {
                    out.push(format!("{id}: scoring_version раскладки ≠ выпуска"));
                }
                for blk in &b.blocks {
                    let comp = c.score_components.iter().find(|sc| sc.code == blk.code.as_str());
                    let same = comp.is_some_and(|sc| match (sc.contribution, blk.contribution) {
                        (Some(x), Some(y)) => (x - y).abs() <= 0.01,
                        (None, None) => true,
                        _ => false,
                    });
                    if !same {
                        out.push(format!("{id}/{}: score_components не совпадает с блоком раскладки", blk.code));
                    }
                }
                if b.tier == Tier::TierC && c.decision != DecisionType::Deprioritize {
                    out.push(format!("{id}: TIER_C — только DEPRIORITIZE"));
                }
            }
        }
        out
    }
}

// ---------------------------------------------------------------------------
// SimulateReport — вывод `radar-core simulate --json`
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct SimulateReport {
    pub contract_version: u32,
    pub scenario_id: String,
    pub cohort_name: String,
    pub inputs: SimulateInputs,
    /// Воронка когорты: base → tested → mutation → eligible → started.
    pub funnel: Vec<FunnelStep>,
    /// Помесячные когорты, агрегированные по календарным годам.
    pub years: Vec<YearRow>,
    pub totals: Totals,
    /// CAGR стартов терапии; null при N_start = 0 или горизонте < 1 года.
    pub cagr: Option<f64>,
    pub pharmacoeconomics: Option<PeResult>,
    pub decision: DecisionType,
    /// Пороговые значения параметров, при которых меняется рекомендация.
    #[serde(default)]
    pub sensitivity: Vec<SensitivityRow>,
    #[serde(default)]
    pub warnings: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct SimulateInputs {
    /// Цена для плательщика за цикл, ₽.
    pub price_rub: f64,
    /// Чистая цена компании за цикл, ₽; null — равна price_rub.
    pub net_price_rub: Option<f64>,
    /// Доля назначений (рыночная доля), 0–1.
    pub share: f64,
    pub launch_year: i32,
    pub horizon_years: u32,
    /// Откуда взяты допущения (assumptions.scenario_id / файл Excel).
    pub assumptions_source: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct FunnelStep {
    /// BASE_PATIENTS | TESTED | MUTATION_POSITIVE | ELIGIBLE | STARTED
    pub step: String,
    /// Доля перехода с предыдущего шага; null для BASE_PATIENTS.
    pub rate: Option<f64>,
    pub patients: f64,
    /// Пациенты, не ЗНО: единица всегда PATIENTS.
    pub unit: CountUnit,
    pub data_kind: DataKind,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct YearRow {
    pub year: i32,
    /// Новые старты терапии за год.
    pub starts: f64,
    /// Пациенто-месяцы (циклы) с учётом удержания и обрезки по концу года.
    pub patient_months: f64,
    /// Бюджет плательщика РФ, ₽ (контур 1).
    pub payer_budget_rub: f64,
    /// Выручка «Изварино Фарма», ₽ (контур 2; не складывается с бюджетом).
    pub company_revenue_rub: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct Totals {
    pub payer_budget_rub: f64,
    pub company_revenue_rub: f64,
    pub company_ltv_rub: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct PeResult {
    pub cost_new_rub: Option<f64>,
    pub cost_cmp_rub: Option<f64>,
    pub effect_new: Option<f64>,
    pub effect_cmp: Option<f64>,
    /// Единица эффекта (например 'LYG' — сохранённые годы жизни).
    pub effect_unit: Option<String>,
    pub cer: Option<f64>,
    pub icer: Option<f64>,
    pub icer_status: IcerStatus,
    /// Порог готовности платить, ₽ (сценарно 3 × ВВП на душу).
    pub threshold_rub: f64,
    /// null, если ICER не вычислен.
    pub below_threshold: Option<bool>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct SensitivityRow {
    /// PRICE_RUB | SHARE | LAUNCH_YEAR
    pub parameter: String,
    pub current: f64,
    /// Значение, при котором меняется рекомендация; null — в диапазоне не меняется.
    pub threshold: Option<f64>,
    pub decision_below: DecisionType,
    pub decision_above: DecisionType,
    pub note: Option<String>,
}

impl SimulateReport {
    pub fn problems(&self) -> Vec<String> {
        let mut out = Vec::new();
        if self.contract_version != CONTRACT_VERSION {
            out.push(format!("contract_version {} ≠ {CONTRACT_VERSION}", self.contract_version));
        }
        if !(0.0..=1.0).contains(&self.inputs.share) {
            out.push("inputs.share вне 0–1".into());
        }
        for f in &self.funnel {
            if f.unit != CountUnit::Patients {
                out.push(format!("воронка {}: единица {} — воронка считается в пациентах", f.step, f.unit));
            }
            if f.rate.is_some_and(|r| !(0.0..=1.0).contains(&r)) {
                out.push(format!("воронка {}: rate вне 0–1", f.step));
            }
        }
        let sum = |g: fn(&YearRow) -> f64| self.years.iter().map(g).sum::<f64>();
        let tol = |a: f64, b: f64| (a - b).abs() <= 1.0_f64.max(b.abs() * 1e-9);
        if !tol(sum(|y| y.payer_budget_rub), self.totals.payer_budget_rub) {
            out.push("totals.payer_budget_rub ≠ сумме по годам".into());
        }
        if !tol(sum(|y| y.company_revenue_rub), self.totals.company_revenue_rub) {
            out.push("totals.company_revenue_rub ≠ сумме по годам".into());
        }
        if let Some(pe) = &self.pharmacoeconomics {
            if (pe.icer_status == IcerStatus::Computed) != pe.icer.is_some() {
                out.push("icer задаётся тогда и только тогда, когда icer_status = COMPUTED".into());
            }
            if pe.icer.is_none() && pe.below_threshold.is_some() {
                out.push("below_threshold без вычисленного ICER".into());
            }
        }
        out
    }
}

// ---------------------------------------------------------------------------
// Генерация JSON Schema
// ---------------------------------------------------------------------------

/// Имена файлов схем в `contracts/schema/` и их содержимое.
pub fn json_schemas() -> Vec<(&'static str, String)> {
    fn render<T: JsonSchema>() -> String {
        let mut s = serde_json::to_string_pretty(&schemars::schema_for!(T)).expect("schema serializes");
        s.push('\n');
        s
    }
    vec![
        ("staged_record.schema.json", render::<StagedRecord>()),
        ("release_report.schema.json", render::<ReleaseReport>()),
        ("simulate_report.schema.json", render::<SimulateReport>()),
        ("scoring_input.schema.json", render::<ScoringBatch>()),
        ("score_report.schema.json", render::<ScoreReport>()),
    ]
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::{Path, PathBuf};

    fn contracts_dir() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../contracts")
    }

    fn fixtures(prefix: &str) -> Vec<(String, String)> {
        let mut v: Vec<_> = std::fs::read_dir(contracts_dir().join("fixtures"))
            .expect("contracts/fixtures")
            .map(|e| e.unwrap().path())
            .filter(|p| p.file_name().unwrap().to_string_lossy().starts_with(prefix))
            .map(|p| (p.file_name().unwrap().to_string_lossy().into_owned(), std::fs::read_to_string(&p).unwrap()))
            .collect();
        v.sort();
        assert!(!v.is_empty(), "нет фикстур {prefix}*");
        v
    }

    #[test]
    fn schemas_are_up_to_date() {
        for (name, generated) in json_schemas() {
            let path = contracts_dir().join("schema").join(name);
            let committed = std::fs::read_to_string(&path).unwrap_or_default().replace("\r\n", "\n");
            assert!(
                committed == generated,
                "{name} устарела: выполните `cargo run --manifest-path radar-core/Cargo.toml -- schema`"
            );
        }
    }

    #[test]
    fn staged_fixtures_parse_and_pass_checks() {
        for (name, text) in fixtures("staged_") {
            let rec: StagedRecord = serde_json::from_str(&text).unwrap_or_else(|e| panic!("{name}: {e}"));
            assert_eq!(rec.problems(), Vec::<String>::new(), "{name}");
        }
    }

    #[test]
    fn release_and_simulate_fixtures_parse_and_pass_checks() {
        for (name, text) in fixtures("release_") {
            let r: ReleaseReport = serde_json::from_str(&text).unwrap_or_else(|e| panic!("{name}: {e}"));
            assert_eq!(r.problems(), Vec::<String>::new(), "{name}");
        }
        for (name, text) in fixtures("simulate_") {
            let r: SimulateReport = serde_json::from_str(&text).unwrap_or_else(|e| panic!("{name}: {e}"));
            assert_eq!(r.problems(), Vec::<String>::new(), "{name}");
        }
    }

    #[test]
    fn invalid_fixtures_are_rejected() {
        for (name, text) in fixtures("invalid_staged_") {
            let ok = serde_json::from_str::<StagedRecord>(&text).map(|r| r.problems().is_empty()).unwrap_or(false);
            assert!(!ok, "{name} должна отклоняться");
        }
    }

    #[test]
    fn llm_values_require_quotes_and_zero_is_not_missing() {
        let (_, text) = fixtures("staged_trial_llm").remove(0);
        let mut rec: StagedRecord = serde_json::from_str(&text).unwrap();
        let t = rec.trial.as_mut().unwrap();
        let ep = t.endpoints.iter_mut().find(|e| e.value.status.allows_estimate()).unwrap();
        ep.value.quote = None;
        assert!(rec.problems().iter().any(|p| p.contains("без дословной цитаты")));

        let (_, text) = fixtures("staged_trial_ctgov").remove(0);
        let mut rec: StagedRecord = serde_json::from_str(&text).unwrap();
        rec.trial.as_mut().unwrap().enrollment = Some(Enrollment { count: Some(0), kind: EnrollmentKind::Anticipated });
        assert!(rec.problems().iter().any(|p| p.contains("null")));
    }

    #[test]
    fn unknown_fields_are_rejected() {
        let (_, text) = fixtures("staged_trial_ctgov").remove(0);
        let mut v: serde_json::Value = serde_json::from_str(&text).unwrap();
        v["trial"]["n_patients"] = 10.into();
        assert!(serde_json::from_value::<StagedRecord>(v).is_err());
    }
}
