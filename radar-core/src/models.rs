//! Строгие типы контракта данных «Радара».
//!
//! Все перечисления сериализуются в строки `SCREAMING_SNAKE_CASE`, совпадающие
//! с CHECK-ограничениями `migrations/001_init.sql`. Источник истины для строкового
//! представления — макрос [`string_enum!`]: одна таблица соответствий даёт
//! `as_str`, `FromStr`, `Display` и serde, поэтому рассинхронизация невозможна.
//!
//! Клинические правила, закреплённые типами:
//! * статусы метрик ([`EndpointStatus`]) — отсутствие данных не превращается в `0`;
//! * `rPFS`, `PSA-PFS`, клиническая `PFS` и `MFS` — разные [`ProgressionKind`];
//! * стадия `IVA` (N1M0) и `IVB` (M1) — разные варианты [`TnmStage`];
//! * пациенты ([`PatientCount`]) и опухоли ([`TumorCount`]) — несовместимые типы;
//! * ранжирование медиан между разными КИ без флага ограничений запрещено
//!   ([`rank_medians_across_trials`]).

use serde::{Deserialize, Serialize};
use std::cmp::Ordering;
use std::fmt;
use thiserror::Error;

// ---------------------------------------------------------------------------
// Строковые перечисления
// ---------------------------------------------------------------------------

/// Значение не входит в допустимый словарь перечисления.
#[derive(Debug, Clone, PartialEq, Eq, Error)]
#[error("недопустимое значение {value:?} для {type_name}")]
pub struct ParseEnumError {
    pub type_name: &'static str,
    pub value: String,
}

/// Объявляет перечисление со строковым представлением, `FromStr`, `Display` и serde.
#[macro_export]
macro_rules! string_enum {
    (
        $(#[$meta:meta])*
        pub enum $name:ident {
            $( $(#[$vmeta:meta])* $variant:ident => $s:literal ),+ $(,)?
        }
    ) => {
        $(#[$meta])*
        #[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
        pub enum $name {
            $( $(#[$vmeta])* $variant ),+
        }

        impl $name {
            /// Все варианты в порядке объявления.
            pub const ALL: &'static [$name] = &[ $( $name::$variant ),+ ];

            /// Каноническое строковое представление (совпадает со схемой БД).
            pub fn as_str(&self) -> &'static str {
                match self { $( $name::$variant => $s ),+ }
            }
        }

        impl ::std::fmt::Display for $name {
            fn fmt(&self, f: &mut ::std::fmt::Formatter<'_>) -> ::std::fmt::Result {
                f.write_str(self.as_str())
            }
        }

        impl ::std::str::FromStr for $name {
            type Err = $crate::models::ParseEnumError;
            fn from_str(s: &str) -> Result<Self, Self::Err> {
                match s {
                    $( $s => Ok($name::$variant), )+
                    _ => Err($crate::models::ParseEnumError {
                        type_name: stringify!($name),
                        value: s.to_string(),
                    }),
                }
            }
        }

        impl ::serde::Serialize for $name {
            fn serialize<S: ::serde::Serializer>(&self, s: S) -> Result<S::Ok, S::Error> {
                s.serialize_str(self.as_str())
            }
        }

        impl ::schemars::JsonSchema for $name {
            fn schema_name() -> ::std::borrow::Cow<'static, str> {
                stringify!($name).into()
            }
            fn json_schema(_: &mut ::schemars::SchemaGenerator) -> ::schemars::Schema {
                ::schemars::json_schema!({ "type": "string", "enum": [ $( $s ),+ ] })
            }
        }

        impl<'de> ::serde::Deserialize<'de> for $name {
            fn deserialize<D: ::serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
                let s = <String as ::serde::Deserialize>::deserialize(d)?;
                s.parse().map_err(::serde::de::Error::custom)
            }
        }
    };
}

string_enum! {
    /// Статус клинической метрики. Отсутствие данных никогда не заменяется на `0`.
    pub enum EndpointStatus {
        /// Есть числовой результат, извлечённый из указанного источника.
        Available => "AVAILABLE",
        /// Есть результат (например, HR), но медиана одной или обеих групп не достигнута.
        AvailableWithNotReached => "AVAILABLE_WITH_NOT_REACHED",
        /// Показатель не извлечён из проверенного текста (не означает, что он не публиковался).
        NotExtracted => "NOT_EXTRACTED",
        /// Источник сообщает незначимое различие, точная оценка не извлечена (не эквивалентность).
        NoSignificantDifferenceWithMissingEstimate => "NO_SIGNIFICANT_DIFFERENCE_WITH_MISSING_ESTIMATE",
        /// Показатель неприменим (например, ORR без измеримой популяции).
        NotApplicable => "NOT_APPLICABLE",
    }
}

impl EndpointStatus {
    /// Может ли при этом статусе храниться числовая оценка (value / ДИ / медианы).
    pub fn allows_estimate(&self) -> bool {
        matches!(self, EndpointStatus::Available | EndpointStatus::AvailableWithNotReached)
    }

    /// Может ли при этом статусе храниться знаменатель или медианы
    /// (для «незначимо, оценка не извлечена» медианы допустимы, HR — нет).
    pub fn allows_supporting_numbers(&self) -> bool {
        !matches!(self, EndpointStatus::NotExtracted | EndpointStatus::NotApplicable)
    }
}

string_enum! {
    /// Наблюдение или оценка/допущение.
    pub enum DataKind {
        Observed => "OBSERVED",
        Estimated => "ESTIMATED",
    }
}

string_enum! {
    /// Конечная точка, извлекаемая из исследования.
    pub enum EndpointCode {
        /// Точка прогрессирования; конкретный тип — в [`ProgressionKind`].
        Pfs => "PFS",
        Os => "OS",
        Orr => "ORR",
        PrRate => "PR_RATE",
        Safety => "SAFETY",
    }
}

string_enum! {
    /// Тип точки прогрессирования. Разные типы нельзя сравнивать между собой.
    pub enum ProgressionKind {
        Rpfs => "RPFS",
        PsaPfs => "PSA_PFS",
        ClinicalPfs => "CLINICAL_PFS",
        CompositePfs => "COMPOSITE_PFS",
        /// Время до биохимического, симптоматического или радиографического прогрессирования.
        TimeToCompositeProgression => "TIME_TO_COMPOSITE_PROGRESSION",
        Mfs => "MFS",
        TimeToSre => "TIME_TO_SRE",
        TestosteroneSuppression => "TESTOSTERONE_SUPPRESSION",
        TimeToTreatmentFailure => "TIME_TO_TREATMENT_FAILURE",
        Unspecified => "UNSPECIFIED",
    }
}

impl ProgressionKind {
    /// Является ли точка выживаемостью без события (а не, например, контролем тестостерона).
    pub fn is_survival_type(&self) -> bool {
        !matches!(self, ProgressionKind::TestosteroneSuppression | ProgressionKind::Unspecified)
    }
}

string_enum! {
    /// Фаза клинического исследования (совмещённые фазы хранятся отдельно).
    pub enum Phase {
        EarlyPhase1 => "EARLY_PHASE1",
        Phase1 => "PHASE1",
        Phase1_2 => "PHASE1_2",
        Phase2 => "PHASE2",
        Phase2_3 => "PHASE2_3",
        Phase3 => "PHASE3",
        Phase4 => "PHASE4",
        NotApplicable => "NOT_APPLICABLE",
        Unknown => "UNKNOWN",
    }
}

string_enum! {
    /// Клиническое состояние РПЖ.
    pub enum DiseaseState {
        Localized => "LOCALIZED",
        M0HormoneSensitive => "M0_HORMONE_SENSITIVE",
        /// Биохимический рецидив.
        Bcr => "BCR",
        /// Метастатический гормоночувствительный РПЖ (мГЧРПЖ).
        Mhspc => "MHSPC",
        Crpc => "CRPC",
        /// Неметастатический кастрационно-резистентный РПЖ (нмКРРПЖ).
        Nmcrpc => "NMCRPC",
        /// Метастатический кастрационно-резистентный РПЖ (мКРРПЖ).
        Mcrpc => "MCRPC",
        /// Показана АДТ, распространённость/чувствительность не уточнены.
        AdtCandidate => "ADT_CANDIDATE",
        /// Метастатический, гормональная чувствительность не уточнена.
        MetastaticUnspecified => "METASTATIC_UNSPECIFIED",
    }
}

string_enum! {
    /// Статус привязки исследования к узлу когорты.
    pub enum CohortStatus {
        Confirmed => "CONFIRMED",
        Hypothesis => "HYPOTHESIS",
        Unmapped => "UNMAPPED",
    }
}

string_enum! {
    /// Роль молекулы в схеме исследования.
    pub enum ArmRole {
        Experimental => "EXPERIMENTAL",
        Control => "CONTROL",
        BothArms => "BOTH_ARMS",
        Unspecified => "UNSPECIFIED",
    }
}

string_enum! {
    /// Модальность продукта (важно для профиля производства «Изварино Фарма»).
    pub enum Modality {
        SmallMolecule => "SMALL_MOLECULE",
        Peptide => "PEPTIDE",
        Protein => "PROTEIN",
        MonoclonalAntibody => "MONOCLONAL_ANTIBODY",
        Adc => "ADC",
        Radiopharmaceutical => "RADIOPHARMACEUTICAL",
        CellTherapy => "CELL_THERAPY",
        GeneTherapy => "GENE_THERAPY",
        MrnaLnp => "MRNA_LNP",
        PlasmidDna => "PLASMID_DNA",
        Other => "OTHER",
        Unspecified => "UNSPECIFIED",
    }
}

string_enum! {
    /// Рекомендация радара по кандидату.
    pub enum DecisionType {
        Develop => "DEVELOP",
        License => "LICENSE",
        Manufacture => "MANUFACTURE",
        Wait => "WAIT",
        Watch => "WATCH",
        Deprioritize => "DEPRIORITIZE",
    }
}

string_enum! {
    /// Статус в ГРЛС. `NotVerified` — не сверен; это не утверждение об отсутствии регистрации.
    pub enum GrlsStatus {
        Registered => "REGISTERED",
        NotRegistered => "NOT_REGISTERED",
        NotVerified => "NOT_VERIFIED",
        Unknown => "UNKNOWN",
    }
}

string_enum! {
    /// Реестр, из которого получена запись об исследовании.
    pub enum Registry {
        Reference => "REFERENCE",
        Ctgov => "CTGOV",
        Jrct => "JRCT",
        Jprn => "JPRN",
        Chictr => "CHICTR",
        Cde => "CDE",
        Euctr => "EUCTR",
        Other => "OTHER",
    }
}

string_enum! {
    pub enum SnapshotKind {
        Reference => "REFERENCE",
        Weekly => "WEEKLY",
        Manual => "MANUAL",
    }
}

string_enum! {
    pub enum SnapshotStatus {
        InProgress => "IN_PROGRESS",
        Complete => "COMPLETE",
        Failed => "FAILED",
        Partial => "PARTIAL",
    }
}

string_enum! {
    /// Тип события, меняющего приоритет кандидата.
    pub enum EventType {
        NewProtocol => "NEW_PROTOCOL",
        RecruitmentStart => "RECRUITMENT_START",
        FirstInHumanData => "FIRST_IN_HUMAN_DATA",
        Phase2TargetPopulationStart => "PHASE2_TARGET_POPULATION_START",
        InterimResults => "INTERIM_RESULTS",
        FinalResults => "FINAL_RESULTS",
        NegativeResults => "NEGATIVE_RESULTS",
        TrialTerminated => "TRIAL_TERMINATED",
        TrialSuspended => "TRIAL_SUSPENDED",
        TrialWithdrawn => "TRIAL_WITHDRAWN",
        Submission => "SUBMISSION",
        SubmissionAccepted => "SUBMISSION_ACCEPTED",
        Approval => "APPROVAL",
        NewIndication => "NEW_INDICATION",
        Rejection => "REJECTION",
        Withdrawal => "WITHDRAWAL",
        StatusChange => "STATUS_CHANGE",
        Other => "OTHER",
    }
}

string_enum! {
    /// Единица счёта эпидемиологического показателя.
    pub enum CountUnit {
        Patients => "PATIENTS",
        Tumors => "TUMORS",
        Percent => "PERCENT",
        PercentOfTumors => "PERCENT_OF_TUMORS",
        Per100kPopulation => "PER_100K_POPULATION",
    }
}

// ---------------------------------------------------------------------------
// Даты с частичной точностью
// ---------------------------------------------------------------------------

/// Дата ISO-8601 с явной точностью: год, год-месяц или полная дата.
/// Частичная дата не «достраивается» до 1 января — точность сохраняется.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum PartialDate {
    Year(i32),
    YearMonth(i32, u8),
    Date(i32, u8, u8),
}

#[derive(Debug, Clone, PartialEq, Eq, Error)]
#[error("некорректная дата {0:?}: ожидается YYYY, YYYY-MM или YYYY-MM-DD")]
pub struct DateParseError(pub String);

fn is_leap(y: i32) -> bool {
    (y % 4 == 0 && y % 100 != 0) || y % 400 == 0
}

fn days_in_month(y: i32, m: u8) -> u8 {
    match m {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if is_leap(y) => 29,
        2 => 28,
        _ => 0,
    }
}

impl PartialDate {
    pub fn parse(s: &str) -> Result<Self, DateParseError> {
        let err = || DateParseError(s.to_string());
        let parts: Vec<&str> = s.split('-').collect();
        let num = |p: &str, len: usize| -> Result<u32, DateParseError> {
            if p.len() != len || !p.bytes().all(|b| b.is_ascii_digit()) {
                return Err(err());
            }
            p.parse::<u32>().map_err(|_| err())
        };
        let year = num(parts.first().ok_or_else(err)?, 4)? as i32;
        if !(1900..=2100).contains(&year) {
            return Err(err());
        }
        match parts.len() {
            1 => Ok(PartialDate::Year(year)),
            2 | 3 => {
                let month = num(parts[1], 2)? as u8;
                if !(1..=12).contains(&month) {
                    return Err(err());
                }
                if parts.len() == 2 {
                    return Ok(PartialDate::YearMonth(year, month));
                }
                let day = num(parts[2], 2)? as u8;
                if day == 0 || day > days_in_month(year, month) {
                    return Err(err());
                }
                Ok(PartialDate::Date(year, month, day))
            }
            _ => Err(err()),
        }
    }

    pub fn year(&self) -> i32 {
        match *self {
            PartialDate::Year(y) | PartialDate::YearMonth(y, _) | PartialDate::Date(y, _, _) => y,
        }
    }
}

impl fmt::Display for PartialDate {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match *self {
            PartialDate::Year(y) => write!(f, "{y:04}"),
            PartialDate::YearMonth(y, m) => write!(f, "{y:04}-{m:02}"),
            PartialDate::Date(y, m, d) => write!(f, "{y:04}-{m:02}-{d:02}"),
        }
    }
}

impl schemars::JsonSchema for PartialDate {
    fn schema_name() -> std::borrow::Cow<'static, str> {
        "PartialDate".into()
    }
    fn json_schema(_: &mut schemars::SchemaGenerator) -> schemars::Schema {
        schemars::json_schema!({
            "type": "string",
            "description": "ISO-8601 с явной точностью: YYYY, YYYY-MM или YYYY-MM-DD (не достраивается до 1 января)",
            "pattern": "^[0-9]{4}(-(0[1-9]|1[0-2])(-(0[1-9]|[12][0-9]|3[01]))?)?$"
        })
    }
}

impl Serialize for PartialDate {
    fn serialize<S: serde::Serializer>(&self, s: S) -> Result<S::Ok, S::Error> {
        s.serialize_str(&self.to_string())
    }
}

impl<'de> Deserialize<'de> for PartialDate {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        let s = String::deserialize(d)?;
        PartialDate::parse(&s).map_err(serde::de::Error::custom)
    }
}

/// `load_date` — полная дата или дата-время ISO-8601 (`YYYY-MM-DD[THH:MM:SS…]`).
pub fn is_valid_load_date(s: &str) -> bool {
    if s.len() < 10 || !s.is_char_boundary(10) {
        return false;
    }
    let (date, rest) = s.split_at(10);
    matches!(PartialDate::parse(date), Ok(PartialDate::Date(..)))
        && (rest.is_empty() || rest.starts_with('T') || rest.starts_with(' '))
}

// ---------------------------------------------------------------------------
// Клинические величины
// ---------------------------------------------------------------------------

/// Стадия по TNM. IV без уточнения N/M не считается метастатической (M1) автоматически.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum TnmStage {
    I,
    Ii,
    Iii,
    /// N1M0 — регионарные лимфоузлы, без отдалённых метастазов.
    Iva,
    /// M1 — отдалённые метастазы.
    Ivb,
    /// «IV стадия» без уточнения — нельзя приравнивать к M1.
    IvUnspecified,
}

impl TnmStage {
    /// Стадия IV из компонентов N и M. Возвращает `None` для N0M0 (это не IV стадия).
    pub fn stage_iv_from(n1: bool, m1: bool) -> Option<TnmStage> {
        match (n1, m1) {
            (_, true) => Some(TnmStage::Ivb),
            (true, false) => Some(TnmStage::Iva),
            (false, false) => None,
        }
    }

    /// Есть ли отдалённые метастазы (M1). `None` — из стадии вывести нельзя.
    pub fn distant_metastasis(&self) -> Option<bool> {
        match self {
            TnmStage::I | TnmStage::Ii | TnmStage::Iii | TnmStage::Iva => Some(false),
            TnmStage::Ivb => Some(true),
            TnmStage::IvUnspecified => None,
        }
    }
}

/// Число пациентов (например, впервые взятые на учёт: РФ 2024 — 59 405).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct PatientCount(pub u64);

/// Число зарегистрированных опухолей / ЗНО (РФ 2024 — 65 200). Не складывается с пациентами.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
pub struct TumorCount(pub u64);

impl std::ops::Add for PatientCount {
    type Output = PatientCount;
    fn add(self, rhs: PatientCount) -> PatientCount {
        PatientCount(self.0 + rhs.0)
    }
}

impl std::ops::Add for TumorCount {
    type Output = TumorCount;
    fn add(self, rhs: TumorCount) -> TumorCount {
        TumorCount(self.0 + rhs.0)
    }
}

impl CountUnit {
    /// Доля, а не абсолютное число.
    pub fn is_share(&self) -> bool {
        matches!(self, CountUnit::Percent | CountUnit::PercentOfTumors | CountUnit::Per100kPopulation)
    }
}

// ---------------------------------------------------------------------------
// Конечные точки
// ---------------------------------------------------------------------------

/// Нарушение контракта данных.
#[derive(Debug, Clone, PartialEq, Error)]
pub enum ContractError {
    #[error("пустой source_url")]
    MissingSourceUrl,
    #[error("статус {status} не допускает числовых значений (поле {field}); отсутствие данных не равно 0")]
    NumbersWithoutData { status: EndpointStatus, field: &'static str },
    #[error("нечисловое значение в поле {0}")]
    NonFinite(&'static str),
    #[error("ci_low {low} > ci_high {high}")]
    InvertedInterval { low: f64, high: f64 },
    #[error("значение без единицы измерения")]
    ValueWithoutUnit,
    #[error("статус AVAILABLE без числа и без цитаты источника")]
    AvailableWithoutEvidence,
    #[error("progression_kind обязателен для PFS и запрещён для {0}")]
    ProgressionKindMismatch(EndpointCode),
    #[error("медиана {arm} указана одновременно с флагом «не достигнута»")]
    MedianAndNotReached { arm: &'static str },
    #[error("медианы без единицы измерения")]
    MedianWithoutUnit,
}

/// Контракт извлечённой метрики (единый для SQLite и Rust).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, schemars::JsonSchema)]
pub struct EndpointValue {
    /// Статус метрики; при NOT_EXTRACTED / NOT_APPLICABLE чисел нет (null, не 0).
    pub status: EndpointStatus,
    /// Основная оценка; для PFS/OS — отношение рисков (HR).
    pub value: Option<f64>,
    /// Единица `value` ('HR', '%', …); обязательна, если `value` задано.
    pub unit: Option<String>,
    pub ci_low: Option<f64>,
    pub ci_high: Option<f64>,
    /// Знаменатель именно этой метрики (не общий N включённых).
    pub denominator: Option<u32>,
    /// Прямая ссылка на первоисточник значения.
    pub source_url: String,
    /// Дословная цитата источника; для значений от LLM обязательна.
    pub quote: Option<String>,
}

fn check_finite(v: Option<f64>, field: &'static str) -> Result<(), ContractError> {
    match v {
        Some(x) if !x.is_finite() => Err(ContractError::NonFinite(field)),
        _ => Ok(()),
    }
}

impl EndpointValue {
    /// Значение «не извлечено» со ссылкой на проверенный источник.
    pub fn not_extracted(source_url: impl Into<String>, quote: Option<String>) -> Self {
        EndpointValue {
            status: EndpointStatus::NotExtracted,
            value: None,
            unit: None,
            ci_low: None,
            ci_high: None,
            denominator: None,
            source_url: source_url.into(),
            quote,
        }
    }

    pub fn validate(&self) -> Result<(), ContractError> {
        if self.source_url.trim().is_empty() {
            return Err(ContractError::MissingSourceUrl);
        }
        check_finite(self.value, "value")?;
        check_finite(self.ci_low, "ci_low")?;
        check_finite(self.ci_high, "ci_high")?;
        if !self.status.allows_estimate() {
            let numeric = [("value", self.value.is_some()), ("ci_low", self.ci_low.is_some()), ("ci_high", self.ci_high.is_some())];
            if let Some((field, _)) = numeric.iter().find(|(_, present)| *present) {
                return Err(ContractError::NumbersWithoutData { status: self.status, field });
            }
        }
        if !self.status.allows_supporting_numbers() && self.denominator.is_some() {
            return Err(ContractError::NumbersWithoutData { status: self.status, field: "denominator" });
        }
        if let (Some(low), Some(high)) = (self.ci_low, self.ci_high) {
            if low > high {
                return Err(ContractError::InvertedInterval { low, high });
            }
        }
        if self.value.is_some() && self.unit.as_deref().is_none_or(|u| u.trim().is_empty()) {
            return Err(ContractError::ValueWithoutUnit);
        }
        if self.status == EndpointStatus::Available
            && self.value.is_none()
            && self.quote.as_deref().is_none_or(|q| q.trim().is_empty())
        {
            return Err(ContractError::AvailableWithoutEvidence);
        }
        Ok(())
    }
}

/// Конечная точка исследования: контракт [`EndpointValue`] + медианы по группам.
/// Для PFS/OS `value` — отношение рисков (HR), медианы — в `median_*`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, schemars::JsonSchema)]
pub struct TrialEndpoint {
    pub endpoint_code: EndpointCode,
    pub progression_kind: Option<ProgressionKind>,
    pub endpoint_label_raw: Option<String>,
    #[serde(flatten)]
    pub value: EndpointValue,
    /// Уровень ДИ, если указан в источнике. `None` — не указан (95% не подставляется).
    pub ci_level: Option<f64>,
    pub median_experimental: Option<f64>,
    pub median_control: Option<f64>,
    pub median_unit: Option<String>,
    pub median_exp_not_reached: Option<bool>,
    pub median_ctrl_not_reached: Option<bool>,
    pub parse_rule: String,
    pub data_kind: DataKind,
}

impl TrialEndpoint {
    pub fn validate(&self) -> Result<(), ContractError> {
        self.value.validate()?;
        let is_pfs = self.endpoint_code == EndpointCode::Pfs;
        if is_pfs != self.progression_kind.is_some() {
            return Err(ContractError::ProgressionKindMismatch(self.endpoint_code));
        }
        check_finite(self.median_experimental, "median_experimental")?;
        check_finite(self.median_control, "median_control")?;
        if !self.value.status.allows_supporting_numbers()
            && (self.median_experimental.is_some() || self.median_control.is_some())
        {
            return Err(ContractError::NumbersWithoutData { status: self.value.status, field: "median" });
        }
        if self.median_experimental.is_some() && self.median_exp_not_reached == Some(true) {
            return Err(ContractError::MedianAndNotReached { arm: "experimental" });
        }
        if self.median_control.is_some() && self.median_ctrl_not_reached == Some(true) {
            return Err(ContractError::MedianAndNotReached { arm: "control" });
        }
        if (self.median_experimental.is_some() || self.median_control.is_some()) && self.median_unit.is_none() {
            return Err(ContractError::MedianWithoutUnit);
        }
        Ok(())
    }
}

// ---------------------------------------------------------------------------
// Сопоставимость: запрет прямого ранжирования медиан между разными КИ
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum ComparabilityError {
    #[error("ранжирование медиан между разными КИ ({trials:?}) запрещено без флага ограничений сопоставимости")]
    CrossTrialRankingForbidden { trials: Vec<String> },
    #[error("разные конечные точки или типы прогрессирования не сравниваются: {0}")]
    DifferentEndpoints(String),
    #[error("медиана не извлечена или не достигнута у {0}")]
    MissingMedian(String),
    #[error("флаг ограничений сопоставимости должен содержать обоснование")]
    EmptyWaiverReason,
}

/// Явный флаг: аналитик осознаёт ограничения межисследовательского сравнения.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ComparabilityWaiver {
    pub reason: String,
}

/// Результат межисследовательского упорядочивания — всегда помечен флагом ограничений.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct FlaggedRanking {
    /// Идентификаторы КИ по убыванию медианы экспериментальной группы.
    pub order: Vec<String>,
    pub comparability_limited: bool,
    pub waiver_reason: String,
}

/// Сравнение экспериментальной группы с контролем внутри одного КИ.
pub fn compare_within_trial(ep: &TrialEndpoint) -> Result<Ordering, ComparabilityError> {
    match (ep.median_experimental, ep.median_control) {
        (Some(e), Some(c)) => Ok(e.partial_cmp(&c).unwrap_or(Ordering::Equal)),
        _ => Err(ComparabilityError::MissingMedian(ep.endpoint_code.to_string())),
    }
}

/// Упорядочивает медианы экспериментальных групп из нескольких КИ.
/// Без [`ComparabilityWaiver`] межисследовательское ранжирование запрещено;
/// разные конечные точки / типы прогрессирования не сравниваются даже с флагом.
pub fn rank_medians_across_trials(
    items: &[(&str, &TrialEndpoint)],
    waiver: Option<&ComparabilityWaiver>,
) -> Result<FlaggedRanking, ComparabilityError> {
    let mut trials: Vec<String> = items.iter().map(|(id, _)| id.to_string()).collect();
    trials.sort();
    trials.dedup();
    if let Some((_, first)) = items.first() {
        for (id, ep) in items {
            if ep.endpoint_code != first.endpoint_code || ep.progression_kind != first.progression_kind {
                return Err(ComparabilityError::DifferentEndpoints(format!(
                    "{id}: {}/{:?} vs {}/{:?}",
                    ep.endpoint_code, ep.progression_kind, first.endpoint_code, first.progression_kind
                )));
            }
        }
    }
    let waiver = match waiver {
        None if trials.len() > 1 => return Err(ComparabilityError::CrossTrialRankingForbidden { trials }),
        None => None,
        Some(w) if w.reason.trim().is_empty() => return Err(ComparabilityError::EmptyWaiverReason),
        Some(w) => Some(w),
    };
    let mut scored = Vec::with_capacity(items.len());
    for (id, ep) in items {
        let m = ep.median_experimental.ok_or_else(|| ComparabilityError::MissingMedian(id.to_string()))?;
        scored.push((id.to_string(), m));
    }
    scored.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(Ordering::Equal).then_with(|| a.0.cmp(&b.0)));
    Ok(FlaggedRanking {
        order: scored.into_iter().map(|(id, _)| id).collect(),
        comparability_limited: trials.len() > 1,
        waiver_reason: waiver.map(|w| w.reason.clone()).unwrap_or_default(),
    })
}

// ---------------------------------------------------------------------------
// Сущности БД
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Snapshot {
    pub id: String,
    pub created_at: String,
    pub kind: SnapshotKind,
    pub window_start: Option<PartialDate>,
    pub window_end: Option<PartialDate>,
    pub therapeutic_areas: Vec<String>,
    pub status: SnapshotStatus,
    pub source_file: Option<String>,
    pub source_sha256: Option<String>,
    pub snapshot_dir: Option<String>,
    pub note: Option<String>,
}

/// Сырая запись источника: три даты + прямой URL обязательны.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RawRecord {
    pub id: Option<i64>,
    pub snapshot_id: String,
    pub source: String,
    pub external_id: String,
    pub raw_payload: serde_json::Value,
    pub event_date: Option<PartialDate>,
    pub publication_date: Option<PartialDate>,
    pub load_date: String,
    pub source_url: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Molecule {
    pub canonical_id: String,
    pub inn: String,
    pub inn_ru: Option<String>,
    pub dev_codes: Vec<String>,
    pub synonyms: Vec<String>,
    pub modality: Modality,
    pub mechanism: Option<String>,
    pub target: Option<String>,
    pub izvarino_fit_score: Option<f64>,
    pub dictionary_source: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Trial {
    pub id: String,
    pub canonical_molecule_id: Option<String>,
    pub molecule_rule: Option<String>,
    pub registry: Registry,
    pub registry_id: String,
    pub acronym: Option<String>,
    pub nct_ids: Vec<String>,
    pub phase: Phase,
    pub phase_raw: Option<String>,
    pub disease_area: String,
    pub disease_state: Option<DiseaseState>,
    pub disease_state_raw: Option<String>,
    pub population: Option<String>,
    pub experimental_arm: Option<String>,
    pub control_arm: Option<String>,
    pub cohort_node_id: Option<String>,
    pub cohort_status: CohortStatus,
    pub cohort_rule: String,
    pub n_enrolled: Option<u32>,
    pub safety: serde_json::Value,
    pub limitations: Option<String>,
    pub comparability_note: String,
    pub source_url: String,
    pub publication_years: Option<String>,
    pub event_date: Option<PartialDate>,
    pub publication_date: Option<PartialDate>,
    pub load_date: String,
    pub check_date: Option<PartialDate>,
    pub data_kind: DataKind,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Event {
    pub id: Option<i64>,
    pub trial_id: Option<String>,
    pub canonical_molecule_id: Option<String>,
    pub event_type: EventType,
    pub event_date: Option<PartialDate>,
    pub publication_date: Option<PartialDate>,
    pub load_date: String,
    pub priority_delta: f64,
    pub reason: String,
    pub source_url: String,
}

// ---------------------------------------------------------------------------
// Тесты
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    fn available_hr(value: f64) -> EndpointValue {
        EndpointValue {
            status: EndpointStatus::Available,
            value: Some(value),
            unit: Some("HR".into()),
            ci_low: Some(0.39),
            ci_high: Some(0.55),
            denominator: None,
            source_url: "https://pubmed.ncbi.nlm.nih.gov/28578607/".into(),
            quote: Some("HR 0,47 (95% ДИ 0,39–0,55)".into()),
        }
    }

    fn pfs(median_exp: Option<f64>, kind: ProgressionKind) -> TrialEndpoint {
        TrialEndpoint {
            endpoint_code: EndpointCode::Pfs,
            progression_kind: Some(kind),
            endpoint_label_raw: Some("rPFS".into()),
            value: available_hr(0.47),
            ci_level: Some(95.0),
            median_experimental: median_exp,
            median_control: Some(14.8),
            median_unit: Some("months".into()),
            median_exp_not_reached: Some(false),
            median_ctrl_not_reached: Some(false),
            parse_rule: "test".into(),
            data_kind: DataKind::Observed,
        }
    }

    #[test]
    fn enum_strings_roundtrip_through_serde_and_fromstr() {
        for s in EndpointStatus::ALL {
            let json = serde_json::to_string(s).unwrap();
            assert_eq!(json, format!("\"{}\"", s.as_str()));
            assert_eq!(serde_json::from_str::<EndpointStatus>(&json).unwrap(), *s);
            assert_eq!(s.as_str().parse::<EndpointStatus>().unwrap(), *s);
        }
        assert_eq!(Phase::Phase1_2.as_str(), "PHASE1_2");
        assert_eq!(serde_json::to_string(&DataKind::Estimated).unwrap(), "\"ESTIMATED\"");
    }

    #[test]
    fn unknown_status_is_rejected() {
        let err = "MISSING".parse::<EndpointStatus>().unwrap_err();
        assert_eq!(err.type_name, "EndpointStatus");
        assert!(serde_json::from_str::<EndpointStatus>("\"0\"").is_err());
    }

    #[test]
    fn not_extracted_never_carries_zero() {
        let ok = EndpointValue::not_extracted("https://example.org", Some("Не извлечено".into()));
        assert!(ok.validate().is_ok());

        let mut zero = ok.clone();
        zero.value = Some(0.0);
        zero.unit = Some("%".into());
        assert_eq!(
            zero.validate(),
            Err(ContractError::NumbersWithoutData { status: EndpointStatus::NotExtracted, field: "value" })
        );

        let mut denom = ok.clone();
        denom.denominator = Some(100);
        assert!(matches!(denom.validate(), Err(ContractError::NumbersWithoutData { field: "denominator", .. })));
    }

    #[test]
    fn no_significant_difference_has_no_estimate() {
        let mut v = available_hr(0.9);
        v.status = EndpointStatus::NoSignificantDifferenceWithMissingEstimate;
        assert!(matches!(v.validate(), Err(ContractError::NumbersWithoutData { field: "value", .. })));
        v.value = None;
        v.ci_low = None;
        v.ci_high = None;
        v.unit = None;
        assert!(v.validate().is_ok());
    }

    #[test]
    fn endpoint_value_basic_contract() {
        assert!(available_hr(0.47).validate().is_ok());

        let mut no_url = available_hr(0.47);
        no_url.source_url = "  ".into();
        assert_eq!(no_url.validate(), Err(ContractError::MissingSourceUrl));

        let mut inverted = available_hr(0.47);
        inverted.ci_low = Some(0.9);
        assert!(matches!(inverted.validate(), Err(ContractError::InvertedInterval { .. })));

        let mut nan = available_hr(f64::NAN);
        nan.ci_low = None;
        assert_eq!(nan.validate(), Err(ContractError::NonFinite("value")));

        let mut no_unit = available_hr(0.47);
        no_unit.unit = None;
        assert_eq!(no_unit.validate(), Err(ContractError::ValueWithoutUnit));

        let empty = EndpointValue { status: EndpointStatus::Available, value: None, unit: None, ci_low: None, ci_high: None, denominator: None, source_url: "https://x".into(), quote: None };
        assert_eq!(empty.validate(), Err(ContractError::AvailableWithoutEvidence));
    }

    #[test]
    fn trial_endpoint_rules() {
        assert!(pfs(Some(33.0), ProgressionKind::Rpfs).validate().is_ok());

        let mut os_with_kind = pfs(Some(53.3), ProgressionKind::Rpfs);
        os_with_kind.endpoint_code = EndpointCode::Os;
        assert_eq!(os_with_kind.validate(), Err(ContractError::ProgressionKindMismatch(EndpointCode::Os)));

        let mut nr_and_value = pfs(Some(10.0), ProgressionKind::Rpfs);
        nr_and_value.median_exp_not_reached = Some(true);
        assert_eq!(nr_and_value.validate(), Err(ContractError::MedianAndNotReached { arm: "experimental" }));

        let mut not_reached = pfs(None, ProgressionKind::Rpfs);
        not_reached.value.status = EndpointStatus::AvailableWithNotReached;
        not_reached.median_exp_not_reached = Some(true);
        assert!(not_reached.validate().is_ok());
    }

    #[test]
    fn trial_endpoint_json_shape_is_flat() {
        let ep = pfs(Some(33.0), ProgressionKind::Rpfs);
        let json = serde_json::to_value(&ep).unwrap();
        assert_eq!(json["status"], "AVAILABLE");
        assert_eq!(json["progression_kind"], "RPFS");
        assert_eq!(json["value"], 0.47);
        let back: TrialEndpoint = serde_json::from_value(json).unwrap();
        assert_eq!(back, ep);
    }

    #[test]
    fn cross_trial_median_ranking_requires_waiver() {
        let a = pfs(Some(33.0), ProgressionKind::Rpfs);
        let b = pfs(Some(16.5), ProgressionKind::Rpfs);
        let items = [("KI-01", &a), ("KI-10", &b)];

        let err = rank_medians_across_trials(&items, None).unwrap_err();
        assert!(matches!(err, ComparabilityError::CrossTrialRankingForbidden { .. }));

        let empty = ComparabilityWaiver { reason: " ".into() };
        assert_eq!(rank_medians_across_trials(&items, Some(&empty)).unwrap_err(), ComparabilityError::EmptyWaiverReason);

        let waiver = ComparabilityWaiver { reason: "иллюстрация, популяции различаются".into() };
        let ranked = rank_medians_across_trials(&items, Some(&waiver)).unwrap();
        assert_eq!(ranked.order, vec!["KI-01", "KI-10"]);
        assert!(ranked.comparability_limited);
    }

    #[test]
    fn different_progression_kinds_never_compared() {
        let rpfs = pfs(Some(33.0), ProgressionKind::Rpfs);
        let mfs = pfs(Some(40.5), ProgressionKind::Mfs);
        let waiver = ComparabilityWaiver { reason: "любое".into() };
        let err = rank_medians_across_trials(&[("KI-01", &rpfs), ("KI-32", &mfs)], Some(&waiver)).unwrap_err();
        assert!(matches!(err, ComparabilityError::DifferentEndpoints(_)));
    }

    #[test]
    fn within_trial_comparison_is_allowed() {
        assert_eq!(compare_within_trial(&pfs(Some(33.0), ProgressionKind::Rpfs)), Ok(Ordering::Greater));
        assert!(compare_within_trial(&pfs(None, ProgressionKind::Rpfs)).is_err());
    }

    #[test]
    fn stage_iva_is_not_m1() {
        assert_eq!(TnmStage::stage_iv_from(true, false), Some(TnmStage::Iva));
        assert_eq!(TnmStage::stage_iv_from(false, true), Some(TnmStage::Ivb));
        assert_eq!(TnmStage::stage_iv_from(true, true), Some(TnmStage::Ivb));
        assert_eq!(TnmStage::stage_iv_from(false, false), None);
        assert_eq!(TnmStage::Iva.distant_metastasis(), Some(false));
        assert_eq!(TnmStage::Ivb.distant_metastasis(), Some(true));
        assert_eq!(TnmStage::IvUnspecified.distant_metastasis(), None);
    }

    #[test]
    fn patients_and_tumors_are_distinct_types() {
        let patients = PatientCount(59_405) + PatientCount(0);
        let tumors = TumorCount(65_200);
        assert_eq!(patients.0, 59_405);
        assert_eq!(tumors.0, 65_200);
        // `patients + tumors` не компилируется: разные типы.
        assert!(CountUnit::PercentOfTumors.is_share());
        assert!(!CountUnit::Patients.is_share());
    }

    #[test]
    fn partial_dates() {
        assert_eq!(PartialDate::parse("2019").unwrap(), PartialDate::Year(2019));
        assert_eq!(PartialDate::parse("2024-06").unwrap(), PartialDate::YearMonth(2024, 6));
        assert_eq!(PartialDate::parse("2024-02-29").unwrap(), PartialDate::Date(2024, 2, 29));
        for bad in ["2023-02-29", "2024-13", "24-01-01", "2024-1-1", "", "2024-01-01-01", "abcd"] {
            assert!(PartialDate::parse(bad).is_err(), "{bad}");
        }
        assert_eq!(PartialDate::Date(2025, 1, 7).to_string(), "2025-01-07");
        assert!(is_valid_load_date("2026-11-29"));
        assert!(is_valid_load_date("2026-11-29T10:15:00+00:00"));
        assert!(!is_valid_load_date("2026-11"));
        assert!(!is_valid_load_date("2026-11-31T00:00:00"));
    }
}
