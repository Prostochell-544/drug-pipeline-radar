//! Прозрачная детерминированная оценка перспективности молекул.
//!
//! Три уровня (методика — `docs/methodology/scoring.md`):
//! 1. **Стоп-факторы** ([`GateStatus`]: `PASS` / `WATCH` / `REJECT`) — проверяются
//!    до баллов; у каждого сработавшего фактора есть код, объяснение и ссылки.
//! 2. **Баллы**: 16 подкритериев в 5 блоках, шкала 0–5 или «нет данных».
//!    `PotentialScore` перевзвешивается по доступным критериям (пропуск не
//!    становится нулём), `DataConfidence` = доля веса, по которой данные есть.
//! 3. **Ранг и рекомендация** ([`Tier`] + [`DecisionType`]).
//!
//! Веса и пороги — [`ScoringConfig`]: задаются в `[scoring.*]` файла конфигурации
//! и меняются без перекомпиляции; сумма весов проверяется (1.0 ± 1e-6).
//! Шкалы 0–5 для фактов из источников — модуль [`rubric`].

pub mod rubric;

use crate::contract::{Authority, ComponentStatus, ScoreComponent, CONTRACT_VERSION};
use crate::models::{DataKind, DecisionType, EventType, Modality};
use schemars::JsonSchema;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::path::Path;
use thiserror::Error;

/// Версия методики (формулы и правил). Веса и пороги входят в [`ScoringConfig::version`].
pub const METHODOLOGY_VERSION: u32 = 1;

/// Допуск при проверке суммы весов.
pub const WEIGHT_SUM_TOLERANCE: f64 = 1e-6;

/// Максимальный балл подкритерия.
pub const MAX_CRITERION_SCORE: u8 = 5;

// ---------------------------------------------------------------------------
// Перечисления
// ---------------------------------------------------------------------------

crate::string_enum! {
    /// Блок оценки.
    pub enum BlockCode {
        ClinicalSignal => "CLINICAL_SIGNAL",
        CohortNeedRf => "COHORT_NEED_RF",
        CompetitiveWindow => "COMPETITIVE_WINDOW",
        IpRf => "IP_RF",
        IzvarinoFit => "IZVARINO_FIT",
    }
}

crate::string_enum! {
    /// Подкритерий оценки (16 штук, порядок — как в методике).
    pub enum CriterionCode {
        Efficacy => "EFFICACY",
        Safety => "SAFETY",
        Design => "DESIGN",
        RegMomentum => "REG_MOMENTUM",
        CohortSize => "COHORT_SIZE",
        UnmetNeedRf => "UNMET_NEED_RF",
        Cagr => "CAGR",
        Density5y => "DENSITY_5Y",
        TimeGap => "TIME_GAP",
        Differentiation => "DIFFERENTIATION",
        PatentWindow => "PATENT_WINDOW",
        OwnerType => "OWNER_TYPE",
        UmbrellaRisk => "UMBRELLA_RISK",
        ModalityFit => "MODALITY_FIT",
        EconomicsHta => "ECONOMICS_HTA",
        FundingChannel => "FUNDING_CHANNEL",
    }
}

crate::string_enum! {
    /// Статус данных подкритерия на входе.
    pub enum CriterionStatus {
        /// Балл выведен из данных источника.
        Observed => "OBSERVED",
        /// Балл — оценка/допущение аналитика или модели.
        Estimated => "ESTIMATED",
        /// Данных нет: балла нет, вес исключается из знаменателя.
        NotExtracted => "NOT_EXTRACTED",
        /// Критерий неприменим к кандидату: балла нет, вес исключается.
        NotApplicable => "NOT_APPLICABLE",
    }
}

crate::string_enum! {
    /// Укрупнённый статус данных подкритерия на выходе.
    pub enum DataStatus {
        Observed => "OBSERVED",
        Estimated => "ESTIMATED",
        /// NOT_EXTRACTED или NOT_APPLICABLE.
        Missing => "MISSING",
    }
}

crate::string_enum! {
    /// Итог проверки стоп-факторов (порядок — по возрастанию строгости).
    pub enum GateStatus {
        Pass => "PASS",
        Watch => "WATCH",
        Reject => "REJECT",
    }
}

crate::string_enum! {
    /// Ранг кандидата (порядок — от лучшего).
    pub enum Tier {
        TierA => "TIER_A",
        TierB => "TIER_B",
        TierC => "TIER_C",
    }
}

crate::string_enum! {
    /// Код сработавшего стоп-фактора.
    pub enum GateCode {
        /// КИ прекращено из-за неэффективности (REJECT).
        TrialStoppedFutility => "TRIAL_STOPPED_FUTILITY",
        /// КИ прекращено из-за критической токсичности (REJECT).
        TrialStoppedToxicity => "TRIAL_STOPPED_TOXICITY",
        /// КИ прекращено по неизвестной причине (WATCH).
        TrialStoppedUnknown => "TRIAL_STOPPED_UNKNOWN",
        /// Отказ FDA/PMDA/NMPA по целевому показанию (REJECT).
        RegulatoryRejection => "REGULATORY_REJECTION",
        /// Отзыв регистрации FDA/PMDA/NMPA по целевому показанию (REJECT).
        LicenseWithdrawn => "LICENSE_WITHDRAWN",
        /// Негативное решение другого регулятора или не по целевому показанию (WATCH).
        RegulatoryNegativeOther => "REGULATORY_NEGATIVE_OTHER",
        /// Терапевтическая область вне профиля компании (REJECT).
        IncompatibleArea => "INCOMPATIBLE_AREA",
        /// Патент > N лет у Big Pharma без пути лицензирования (REJECT).
        HardIpBlock => "HARD_IP_BLOCK",
        /// То же, но без ссылки на источник: требуется проверка (WATCH).
        HardIpBlockUnsourced => "HARD_IP_BLOCK_UNSOURCED",
        /// DataConfidence ниже порога (WATCH).
        LowDataConfidence => "LOW_DATA_CONFIDENCE",
        /// Источники противоречат друг другу (WATCH).
        ConflictingSources => "CONFLICTING_SOURCES",
    }
}

crate::string_enum! {
    /// Причина досрочной остановки КИ (нормализованная из why_stopped).
    pub enum StopReason {
        LackOfEfficacy => "LACK_OF_EFFICACY",
        CriticalToxicity => "CRITICAL_TOXICITY",
        /// Бизнес-решение спонсора — не стоп-фактор.
        Business => "BUSINESS",
        /// Медленный набор — не стоп-фактор.
        Enrollment => "ENROLLMENT",
        Other => "OTHER",
        Unknown => "UNKNOWN",
    }
}

crate::string_enum! {
    /// Профиль правообладателя ключевого патента.
    pub enum OwnerCategory {
        ChineseBiotech => "CHINESE_BIOTECH",
        IndependentBiotech => "INDEPENDENT_BIOTECH",
        Academic => "ACADEMIC",
        RussianCompany => "RUSSIAN_COMPANY",
        MidPharma => "MID_PHARMA",
        BigPharma => "BIG_PHARMA",
    }
}

impl BlockCode {
    pub fn label(self) -> &'static str {
        match self {
            BlockCode::ClinicalSignal => "Клинический сигнал",
            BlockCode::CohortNeedRf => "Когорта и потребность в РФ",
            BlockCode::CompetitiveWindow => "Конкурентное окно 5–10 лет",
            BlockCode::IpRf => "Патенты и IP в РФ/ЕАПВ",
            BlockCode::IzvarinoFit => "Фит с «Изварино Фарма» и экономика РФ",
        }
    }

    /// Подкритерии блока в порядке методики.
    pub fn criteria(self) -> impl Iterator<Item = CriterionCode> {
        CriterionCode::ALL.iter().copied().filter(move |c| c.block() == self)
    }
}

impl CriterionCode {
    pub fn block(self) -> BlockCode {
        use CriterionCode::*;
        match self {
            Efficacy | Safety | Design | RegMomentum => BlockCode::ClinicalSignal,
            CohortSize | UnmetNeedRf | Cagr => BlockCode::CohortNeedRf,
            Density5y | TimeGap | Differentiation => BlockCode::CompetitiveWindow,
            PatentWindow | OwnerType | UmbrellaRisk => BlockCode::IpRf,
            ModalityFit | EconomicsHta | FundingChannel => BlockCode::IzvarinoFit,
        }
    }

    pub fn label(self) -> &'static str {
        use CriterionCode::*;
        match self {
            Efficacy => "Эффективность (HR / прирост ответа)",
            Safety => "Безопасность (НЯ ≥3, отмены, SAE)",
            Design => "Дизайн КИ",
            RegMomentum => "Регуляторная динамика",
            CohortSize => "Размер целевой когорты в РФ",
            UnmetNeedRf => "Неудовлетворённая потребность в РФ",
            Cagr => "Динамика когорты (CAGR)",
            Density5y => "Плотность конкурентов II–III фазы",
            TimeGap => "Отставание от лидера класса",
            Differentiation => "Дифференциация",
            PatentWindow => "Патентное окно 5–10 лет",
            OwnerType => "Профиль правообладателя",
            UmbrellaRisk => "Риск «зонтичных» патентов",
            ModalityFit => "Совпадение с мощностями",
            EconomicsHta => "Экономика и ICER",
            FundingChannel => "Канал финансирования",
        }
    }
}

impl CriterionStatus {
    pub fn has_score(self) -> bool {
        matches!(self, CriterionStatus::Observed | CriterionStatus::Estimated)
    }

    pub fn data_status(self) -> DataStatus {
        match self {
            CriterionStatus::Observed => DataStatus::Observed,
            CriterionStatus::Estimated => DataStatus::Estimated,
            CriterionStatus::NotExtracted | CriterionStatus::NotApplicable => DataStatus::Missing,
        }
    }
}

impl From<DataKind> for CriterionStatus {
    fn from(k: DataKind) -> Self {
        match k {
            DataKind::Observed => CriterionStatus::Observed,
            DataKind::Estimated => CriterionStatus::Estimated,
        }
    }
}

// ---------------------------------------------------------------------------
// Конфигурация
// ---------------------------------------------------------------------------

#[derive(Debug, Error)]
pub enum ScoringError {
    #[error("сумма весов {sum:.9} ≠ 1.0 (допуск {WEIGHT_SUM_TOLERANCE})")]
    WeightSum { sum: f64 },
    #[error("вес {name} = {value}: ожидается конечное число ≥ 0")]
    BadWeight { name: &'static str, value: f64 },
    #[error("порог {0}")]
    BadThreshold(String),
    #[error("конфигурация {path}: {message}")]
    Config { path: String, message: String },
    #[error("кандидат {id}: {message}")]
    Input { id: String, message: String },
}

/// Веса 16 подкритериев. Вес блока — сумма весов его подкритериев.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(default, deny_unknown_fields)]
pub struct Weights {
    pub efficacy: f64,
    pub safety: f64,
    pub design: f64,
    pub reg_momentum: f64,
    pub cohort_size: f64,
    pub unmet_need_rf: f64,
    pub cagr: f64,
    pub density_5y: f64,
    pub time_gap: f64,
    pub differentiation: f64,
    pub patent_window: f64,
    pub owner_type: f64,
    pub umbrella_risk: f64,
    pub modality_fit: f64,
    pub economics_hta: f64,
    pub funding_channel: f64,
}

impl Default for Weights {
    fn default() -> Self {
        Weights {
            efficacy: 0.10,
            safety: 0.06,
            design: 0.05,
            reg_momentum: 0.04,
            cohort_size: 0.10,
            unmet_need_rf: 0.10,
            cagr: 0.05,
            density_5y: 0.08,
            time_gap: 0.06,
            differentiation: 0.06,
            patent_window: 0.08,
            owner_type: 0.04,
            umbrella_risk: 0.03,
            modality_fit: 0.07,
            economics_hta: 0.05,
            funding_channel: 0.03,
        }
    }
}

impl Weights {
    pub fn get(&self, c: CriterionCode) -> f64 {
        use CriterionCode::*;
        match c {
            Efficacy => self.efficacy,
            Safety => self.safety,
            Design => self.design,
            RegMomentum => self.reg_momentum,
            CohortSize => self.cohort_size,
            UnmetNeedRf => self.unmet_need_rf,
            Cagr => self.cagr,
            Density5y => self.density_5y,
            TimeGap => self.time_gap,
            Differentiation => self.differentiation,
            PatentWindow => self.patent_window,
            OwnerType => self.owner_type,
            UmbrellaRisk => self.umbrella_risk,
            ModalityFit => self.modality_fit,
            EconomicsHta => self.economics_hta,
            FundingChannel => self.funding_channel,
        }
    }

    pub fn block(&self, b: BlockCode) -> f64 {
        b.criteria().map(|c| self.get(c)).sum()
    }

    pub fn sum(&self) -> f64 {
        CriterionCode::ALL.iter().map(|c| self.get(*c)).sum()
    }
}

/// Пороги ранжирования и ветвления рекомендации.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(default, deny_unknown_fields)]
pub struct Thresholds {
    /// TIER_A: PotentialScore не ниже.
    pub tier_a_min_score: f64,
    /// TIER_B: PotentialScore не ниже (иначе TIER_C, если данных достаточно).
    pub tier_b_min_score: f64,
    /// DataConfidence (%) для TIER_A; ниже — стоп-фактор WATCH.
    pub min_confidence_for_tier_a: f64,
    /// Собственная разработка: лет до истечения ключевого патента, от.
    pub own_development_patent_years_min: f64,
    /// Собственная разработка: лет до истечения ключевого патента, до.
    pub own_development_patent_years_max: f64,
    /// «Высокий» балл MODALITY_FIT (0–5).
    pub high_modality_fit_min: u8,
    /// «Высокий» балл OWNER_TYPE (0–5).
    pub high_owner_type_min: u8,
    /// Жёсткий IP-блок: лет до истечения патента Big Pharma больше этого значения.
    pub hard_ip_block_years: f64,
}

impl Default for Thresholds {
    fn default() -> Self {
        Thresholds {
            tier_a_min_score: 75.0,
            tier_b_min_score: 55.0,
            min_confidence_for_tier_a: 70.0,
            own_development_patent_years_min: 3.0,
            own_development_patent_years_max: 7.0,
            high_modality_fit_min: 4,
            high_owner_type_min: 4,
            hard_ip_block_years: 10.0,
        }
    }
}

/// Полная конфигурация скоринга.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct ScoringConfig {
    pub weights: Weights,
    pub thresholds: Thresholds,
    /// Терапевтические области профиля компании (`[scope].therapeutic_areas`);
    /// область кандидата совпадает с элементом или начинается с «элемент/».
    pub therapeutic_areas: Vec<String>,
}

impl Default for ScoringConfig {
    fn default() -> Self {
        ScoringConfig {
            weights: Weights::default(),
            thresholds: Thresholds::default(),
            therapeutic_areas: vec!["oncology".into(), "cardiology".into(), "endocrinology".into()],
        }
    }
}

#[derive(Deserialize, Default)]
struct ConfigFile {
    #[serde(default)]
    scope: ScopeSection,
    #[serde(default)]
    scoring: ScoringSection,
}

/// Из `[scope]` нужен только список областей; остальные ключи игнорируются.
#[derive(Deserialize, Default)]
struct ScopeSection {
    therapeutic_areas: Option<Vec<String>>,
}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct ScoringSection {
    #[serde(default)]
    weights: Weights,
    #[serde(default)]
    thresholds: Thresholds,
}

impl ScoringConfig {
    /// Разбирает TOML конфигурации (`config/config.toml`): секции
    /// `[scoring.weights]`, `[scoring.thresholds]` и `[scope].therapeutic_areas`.
    /// Неуказанные значения берутся по умолчанию; результат проверяется.
    pub fn from_toml_str(text: &str, origin: &str) -> Result<Self, ScoringError> {
        let file: ConfigFile = toml::from_str(text)
            .map_err(|e| ScoringError::Config { path: origin.into(), message: e.to_string() })?;
        let mut cfg = ScoringConfig {
            weights: file.scoring.weights,
            thresholds: file.scoring.thresholds,
            ..ScoringConfig::default()
        };
        if let Some(areas) = file.scope.therapeutic_areas {
            cfg.therapeutic_areas = areas;
        }
        cfg.validate()?;
        Ok(cfg)
    }

    pub fn load(path: &Path) -> Result<Self, ScoringError> {
        let origin = path.display().to_string();
        let text = std::fs::read_to_string(path)
            .map_err(|e| ScoringError::Config { path: origin.clone(), message: e.to_string() })?;
        Self::from_toml_str(&text, &origin)
    }

    pub fn validate(&self) -> Result<(), ScoringError> {
        let w = &self.weights;
        for c in CriterionCode::ALL {
            let v = w.get(*c);
            if !v.is_finite() || v < 0.0 {
                return Err(ScoringError::BadWeight { name: c.as_str(), value: v });
            }
        }
        let sum = w.sum();
        if (sum - 1.0).abs() > WEIGHT_SUM_TOLERANCE {
            return Err(ScoringError::WeightSum { sum });
        }
        let t = &self.thresholds;
        let pct = |v: f64| v.is_finite() && (0.0..=100.0).contains(&v);
        if !pct(t.tier_a_min_score) || !pct(t.tier_b_min_score) || t.tier_b_min_score > t.tier_a_min_score {
            return Err(ScoringError::BadThreshold("tier_*_min_score: нужно 0 ≤ tier_b ≤ tier_a ≤ 100".into()));
        }
        if !pct(t.min_confidence_for_tier_a) {
            return Err(ScoringError::BadThreshold("min_confidence_for_tier_a вне 0–100".into()));
        }
        let (lo, hi) = (t.own_development_patent_years_min, t.own_development_patent_years_max);
        if !(lo.is_finite() && hi.is_finite() && 0.0 <= lo && lo <= hi) {
            return Err(ScoringError::BadThreshold("own_development_patent_years_*: нужно 0 ≤ min ≤ max".into()));
        }
        if t.high_modality_fit_min > MAX_CRITERION_SCORE || t.high_owner_type_min > MAX_CRITERION_SCORE {
            return Err(ScoringError::BadThreshold("high_*_min: шкала 0–5".into()));
        }
        if !(t.hard_ip_block_years.is_finite() && t.hard_ip_block_years >= 0.0) {
            return Err(ScoringError::BadThreshold("hard_ip_block_years < 0".into()));
        }
        if self.therapeutic_areas.iter().any(|a| a.trim().is_empty()) {
            return Err(ScoringError::BadThreshold("пустая терапевтическая область в therapeutic_areas".into()));
        }
        Ok(())
    }

    /// Версия формулы: методика + отпечаток весов, порогов и областей.
    /// Меняется при любом изменении конфигурации — попадает в выпуск.
    pub fn version(&self) -> String {
        let json = serde_json::to_string(self).expect("config serializes");
        let hex: String = Sha256::digest(json.as_bytes()).iter().take(6).map(|b| format!("{b:02x}")).collect();
        format!("scoring-v{METHODOLOGY_VERSION}-{hex}")
    }

    fn area_allowed(&self, area: &str) -> bool {
        let area = area.trim().to_lowercase();
        self.therapeutic_areas.iter().any(|a| {
            let a = a.trim().to_lowercase();
            area == a || area.starts_with(&format!("{a}/"))
        })
    }
}

// ---------------------------------------------------------------------------
// Вход
// ---------------------------------------------------------------------------

/// Пакет кандидатов для `radar-core score --input`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct ScoringBatch {
    pub contract_version: u32,
    pub candidates: Vec<ScoringInput>,
    /// Замечания к пакету (например, пометка синтетических данных); копируются в отчёт.
    #[serde(default)]
    pub warnings: Vec<String>,
}

/// Факты по одному кандидату (канонической молекуле).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct ScoringInput {
    pub canonical_molecule_id: String,
    pub inn: String,
    pub modality: Modality,
    /// Терапевтическая область целевого показания; null — не определена (стоп-фактор не проверяется).
    pub therapeutic_area: Option<AreaFact>,
    /// Баллы подкритериев; не переданный критерий считается NOT_EXTRACTED.
    pub criteria: Vec<CriterionInput>,
    /// Патентная ситуация (для стоп-фактора IP и ветвления рекомендации).
    #[serde(default)]
    pub ip: IpFacts,
    /// Досрочно остановленные КИ кандидата.
    #[serde(default)]
    pub stopped_trials: Vec<StoppedTrial>,
    /// Отказы и отзывы регуляторов.
    #[serde(default)]
    pub regulatory_negatives: Vec<RegulatoryNegative>,
    /// Противоречия между источниками, найденные при сшивке.
    #[serde(default)]
    pub source_conflicts: Vec<SourceConflict>,
}

/// Балл одного подкритерия на входе.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct CriterionInput {
    pub code: CriterionCode,
    /// 0–5; null тогда и только тогда, когда status = NOT_EXTRACTED / NOT_APPLICABLE.
    pub score: Option<u8>,
    pub status: CriterionStatus,
    /// Объяснение балла (факты, правило шкалы) или причина отсутствия данных.
    pub reason: String,
    pub source_url: Option<String>,
}

impl CriterionInput {
    pub fn scored(code: CriterionCode, score: u8, kind: DataKind, reason: impl Into<String>, source_url: Option<String>) -> Self {
        CriterionInput { code, score: Some(score.min(MAX_CRITERION_SCORE)), status: kind.into(), reason: reason.into(), source_url }
    }

    pub fn missing(code: CriterionCode, reason: impl Into<String>) -> Self {
        CriterionInput { code, score: None, status: CriterionStatus::NotExtracted, reason: reason.into(), source_url: None }
    }

    pub fn not_applicable(code: CriterionCode, reason: impl Into<String>) -> Self {
        CriterionInput { code, score: None, status: CriterionStatus::NotApplicable, reason: reason.into(), source_url: None }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct AreaFact {
    /// Например 'oncology/prostate', 'cardiology', 'dermatology'.
    pub area: String,
    pub source_url: String,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct IpFacts {
    /// Лет до истечения ключевого патента в РФ/ЕАПВ (отрицательное — истёк); null — не установлено.
    pub years_to_expiry: Option<f64>,
    pub owner: Option<OwnerCategory>,
    /// Есть ли путь лицензирования (переговоры, практика out-licensing); null — неизвестно.
    pub licensing_path: Option<bool>,
    pub data_kind: Option<DataKind>,
    pub source_url: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct StoppedTrial {
    pub registry_id: String,
    pub reason: StopReason,
    /// Дословно why_stopped из реестра.
    pub quote: Option<String>,
    pub source_url: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct RegulatoryNegative {
    pub authority: Authority,
    /// REJECTION или WITHDRAWAL.
    pub action: EventType,
    /// Решение касается целевого показания кандидата.
    pub target_indication: bool,
    pub source_url: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct SourceConflict {
    /// Поле, по которому источники расходятся (например 'phase', 'inn').
    pub field: String,
    pub explanation: String,
    pub source_urls: Vec<String>,
}

// ---------------------------------------------------------------------------
// Выход
// ---------------------------------------------------------------------------

/// Полная раскладка оценки кандидата (входит в `ReleaseReport` и `ScoreReport`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct ScoreBreakdown {
    pub scoring_version: String,
    /// PotentialScore 0–100 по доступным критериям; null — ни одного критерия с данными.
    pub potential_score: Option<f64>,
    /// DataConfidence, %: доля суммарного веса критериев, по которым есть данные.
    pub data_confidence: f64,
    pub missing_criteria: MissingCriteria,
    pub gate: GateResult,
    pub tier: Tier,
    pub decision: DecisionType,
    pub decision_reason: String,
    pub blocks: Vec<BlockScore>,
    /// Пошаговый лог расчёта на русском.
    pub log: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct MissingCriteria {
    pub criteria: Vec<CriterionCode>,
    /// Суммарный вес пропущенных критериев, 0–1.
    pub total_weight: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct GateResult {
    pub status: GateStatus,
    pub triggers: Vec<GateTrigger>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct GateTrigger {
    pub code: GateCode,
    /// WATCH или REJECT.
    pub status: GateStatus,
    pub explanation: String,
    /// Ссылки на источник; для REJECT обязательна хотя бы одна.
    pub source_urls: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct BlockScore {
    pub code: BlockCode,
    pub label: String,
    /// Вес блока (сумма весов подкритериев), 0–1.
    pub weight: f64,
    /// Вес подкритериев блока, по которым есть данные.
    pub available_weight: f64,
    /// Средневзвешенный балл блока 0–5; null — нет данных ни по одному подкритерию.
    pub score: Option<f64>,
    /// Вклад блока в PotentialScore, баллы; null — нет данных.
    pub contribution: Option<f64>,
    pub criteria: Vec<CriterionScore>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct CriterionScore {
    pub code: CriterionCode,
    pub label: String,
    pub weight: f64,
    /// 0–5; null — нет данных (не 0).
    pub score: Option<u8>,
    /// Вклад в PotentialScore после перевзвешивания: 100 × (score/5) × weight / available_weight.
    pub contribution: Option<f64>,
    pub status: CriterionStatus,
    pub data_status: DataStatus,
    pub reason: String,
    pub source_url: Option<String>,
}

/// Вывод `radar-core score --json`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct ScoreReport {
    pub contract_version: u32,
    pub scoring_version: String,
    /// Применённые веса и пороги.
    pub config: ScoringConfig,
    /// Кандидаты в порядке выдачи (Tier, затем PotentialScore по убыванию).
    pub results: Vec<ScoredCandidate>,
    #[serde(default)]
    pub warnings: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct ScoredCandidate {
    pub canonical_molecule_id: String,
    pub inn: String,
    pub modality: Modality,
    pub breakdown: ScoreBreakdown,
}

// ---------------------------------------------------------------------------
// Расчёт
// ---------------------------------------------------------------------------

const EPS: f64 = 1e-12;

fn input_error(input: &ScoringInput, message: impl Into<String>) -> ScoringError {
    ScoringError::Input { id: input.canonical_molecule_id.clone(), message: message.into() }
}

fn is_http_url(s: &str) -> bool {
    s.starts_with("https://") || s.starts_with("http://")
}

fn check_input(input: &ScoringInput) -> Result<BTreeMap<CriterionCode, &CriterionInput>, ScoringError> {
    if input.canonical_molecule_id.trim().is_empty() {
        return Err(input_error(input, "пустой canonical_molecule_id"));
    }
    let mut by_code = BTreeMap::new();
    for c in &input.criteria {
        if by_code.insert(c.code, c).is_some() {
            return Err(input_error(input, format!("критерий {} передан дважды", c.code)));
        }
        if c.status.has_score() != c.score.is_some() {
            return Err(input_error(input, format!(
                "{}: score задаётся тогда и только тогда, когда status = OBSERVED/ESTIMATED (сейчас {})",
                c.code, c.status
            )));
        }
        if c.score.is_some_and(|s| s > MAX_CRITERION_SCORE) {
            return Err(input_error(input, format!("{}: балл вне шкалы 0–5", c.code)));
        }
        if c.reason.trim().is_empty() {
            return Err(input_error(input, format!("{}: пустое объяснение", c.code)));
        }
        if c.source_url.as_deref().is_some_and(|u| !is_http_url(u)) {
            return Err(input_error(input, format!("{}: source_url должен быть http(s)-ссылкой", c.code)));
        }
    }
    if let Some(y) = input.ip.years_to_expiry {
        if !y.is_finite() {
            return Err(input_error(input, "ip.years_to_expiry не число"));
        }
    }
    for r in &input.regulatory_negatives {
        if !matches!(r.action, EventType::Rejection | EventType::Withdrawal) {
            return Err(input_error(input, format!("regulatory_negatives: действие {} — ожидается REJECTION или WITHDRAWAL", r.action)));
        }
    }
    let urls = input.stopped_trials.iter().map(|t| &t.source_url)
        .chain(input.regulatory_negatives.iter().map(|r| &r.source_url))
        .chain(input.therapeutic_area.iter().map(|a| &a.source_url));
    for u in urls {
        if !is_http_url(u) {
            return Err(input_error(input, format!("ссылка {u:?}: нужна http(s)-ссылка на источник")));
        }
    }
    Ok(by_code)
}

/// Стоп-факторы по фактам кандидата (без порога DataConfidence — он в [`score_candidate`]).
pub fn evaluate_gates(cfg: &ScoringConfig, input: &ScoringInput) -> Vec<GateTrigger> {
    let mut out = Vec::new();
    let mut push = |code, status, explanation: String, source_urls: Vec<String>| {
        out.push(GateTrigger { code, status, explanation, source_urls });
    };
    for t in &input.stopped_trials {
        let why = t.quote.as_deref().map(|q| format!(" («{q}»)")).unwrap_or_default();
        let (code, status, text) = match t.reason {
            StopReason::LackOfEfficacy => (GateCode::TrialStoppedFutility, GateStatus::Reject, "прекращено из-за неэффективности"),
            StopReason::CriticalToxicity => (GateCode::TrialStoppedToxicity, GateStatus::Reject, "прекращено из-за критической токсичности"),
            StopReason::Unknown | StopReason::Other => (GateCode::TrialStoppedUnknown, GateStatus::Watch, "прекращено, причина не установлена"),
            StopReason::Business | StopReason::Enrollment => continue,
        };
        push(code, status, format!("КИ {} {text}{why}", t.registry_id), vec![t.source_url.clone()]);
    }
    for r in &input.regulatory_negatives {
        let key = matches!(r.authority, Authority::Fda | Authority::Pmda | Authority::Nmpa | Authority::Cde);
        let what = if r.action == EventType::Withdrawal { "отзыв регистрации" } else { "отказ в регистрации" };
        if key && r.target_indication {
            let code = if r.action == EventType::Withdrawal { GateCode::LicenseWithdrawn } else { GateCode::RegulatoryRejection };
            push(code, GateStatus::Reject, format!("{}: {what} по целевому показанию", r.authority), vec![r.source_url.clone()]);
        } else {
            let scope = if r.target_indication { "по целевому показанию" } else { "не по целевому показанию" };
            push(GateCode::RegulatoryNegativeOther, GateStatus::Watch, format!("{}: {what} {scope}", r.authority), vec![r.source_url.clone()]);
        }
    }
    if let Some(a) = &input.therapeutic_area {
        if !cfg.area_allowed(&a.area) {
            push(GateCode::IncompatibleArea, GateStatus::Reject,
                format!("область «{}» вне профиля ({})", a.area, cfg.therapeutic_areas.join(", ")), vec![a.source_url.clone()]);
        }
    }
    let ip = &input.ip;
    let limit = cfg.thresholds.hard_ip_block_years;
    if ip.owner == Some(OwnerCategory::BigPharma) && ip.licensing_path == Some(false) && ip.years_to_expiry.is_some_and(|y| y > limit) {
        let years = ip.years_to_expiry.unwrap_or_default();
        let text = format!("патент Big Pharma действует ещё {years:.1} г. (> {limit}), пути лицензирования нет");
        match &ip.source_url {
            Some(u) => push(GateCode::HardIpBlock, GateStatus::Reject, text, vec![u.clone()]),
            None => push(GateCode::HardIpBlockUnsourced, GateStatus::Watch, format!("{text}; нет ссылки на источник — нужна проверка"), vec![]),
        }
    }
    for c in &input.source_conflicts {
        push(GateCode::ConflictingSources, GateStatus::Watch, format!("{}: {}", c.field, c.explanation), c.source_urls.clone());
    }
    out
}

/// Ранг по баллу, полноте данных и стоп-факторам.
pub fn assign_tier(t: &Thresholds, potential: Option<f64>, confidence: f64, gate: GateStatus) -> Tier {
    if gate == GateStatus::Reject {
        return Tier::TierC;
    }
    let enough_data = confidence >= t.min_confidence_for_tier_a;
    match potential {
        Some(s) if s >= t.tier_a_min_score && enough_data && gate == GateStatus::Pass => Tier::TierA,
        Some(s) if s >= t.tier_b_min_score => Tier::TierB,
        _ if !enough_data => Tier::TierB,
        _ => Tier::TierC,
    }
}

/// Продуктовая рекомендация и её объяснение.
pub fn decide(t: &Thresholds, tier: Tier, ip: &IpFacts, modality_fit: Option<u8>, owner_type: Option<u8>) -> (DecisionType, String) {
    match tier {
        Tier::TierB => (DecisionType::Watch, "TIER_B: следить за новыми данными".into()),
        Tier::TierC => (DecisionType::Deprioritize, "TIER_C: в архив с сохранением причины".into()),
        Tier::TierA => {
            let (lo, hi) = (t.own_development_patent_years_min, t.own_development_patent_years_max);
            let fit_high = modality_fit.is_some_and(|s| s >= t.high_modality_fit_min);
            let owner_high = owner_type.is_some_and(|s| s >= t.high_owner_type_min);
            let fmt_score = |s: Option<u8>| s.map_or("нет данных".to_string(), |v| format!("{v}/5"));
            match ip.years_to_expiry {
                Some(y) if (lo..=hi).contains(&y) && fit_high => (DecisionType::Develop, format!(
                    "собственная разработка: патент истекает через {y:.1} г. (окно {lo}–{hi}), MODALITY_FIT {}",
                    fmt_score(modality_fit)
                )),
                Some(y) if y > 0.0 && owner_high => (DecisionType::License, format!(
                    "лицензирование: патент действует ещё {y:.1} г., OWNER_TYPE {}",
                    fmt_score(owner_type)
                )),
                Some(y) => (DecisionType::Manufacture, format!(
                    "контрактное производство: патент {y:.1} г., MODALITY_FIT {}, OWNER_TYPE {} — условия разработки и лицензии не выполнены",
                    fmt_score(modality_fit), fmt_score(owner_type)
                )),
                None => (DecisionType::Manufacture, "контрактное производство: срок патента не установлен — разработка и лицензия не обоснованы".into()),
            }
        }
    }
}

/// Почему кандидат не в TIER_A (для объяснения рекомендации).
fn tier_causes(t: &Thresholds, potential: Option<f64>, confidence: f64, triggers: &[GateTrigger]) -> Vec<String> {
    let codes = |s: GateStatus| triggers.iter().filter(|g| g.status == s).map(|g| g.code.as_str()).collect::<Vec<_>>().join(", ");
    let rejects = codes(GateStatus::Reject);
    if !rejects.is_empty() {
        return vec![format!("стоп-факторы REJECT: {rejects}")];
    }
    let mut out = Vec::new();
    match potential {
        Some(p) if p < t.tier_b_min_score => out.push(format!("PotentialScore {p:.2} < {}", t.tier_b_min_score)),
        Some(p) if p < t.tier_a_min_score => out.push(format!("PotentialScore {p:.2} < {}", t.tier_a_min_score)),
        Some(_) => {}
        None => out.push("PotentialScore не вычислен".into()),
    }
    if confidence < t.min_confidence_for_tier_a {
        out.push(format!("DataConfidence {confidence:.1}% < {}%", t.min_confidence_for_tier_a));
    }
    let watches: Vec<_> = triggers.iter()
        .filter(|g| g.status == GateStatus::Watch && g.code != GateCode::LowDataConfidence)
        .map(|g| g.code.as_str()).collect();
    if !watches.is_empty() {
        out.push(format!("стоп-факторы WATCH: {}", watches.join(", ")));
    }
    out
}

fn round2(v: f64) -> f64 {
    (v * 100.0).round() / 100.0
}

/// Оценка одного кандидата. Детерминирована: одинаковый вход и конфигурация →
/// побитово одинаковый результат.
pub fn score_candidate(cfg: &ScoringConfig, input: &ScoringInput) -> Result<ScoreBreakdown, ScoringError> {
    cfg.validate()?;
    let by_code = check_input(input)?;
    let w = &cfg.weights;
    let version = cfg.version();
    let mut log = vec![format!("Конфигурация {version}; сумма весов {:.6}", w.sum())];

    let score_of = |c: CriterionCode| by_code.get(&c).and_then(|i| i.score);
    let avail: f64 = CriterionCode::ALL.iter().filter(|c| score_of(**c).is_some()).map(|c| w.get(*c)).sum();
    let weighted: f64 = CriterionCode::ALL.iter()
        .filter_map(|c| score_of(*c).map(|s| f64::from(s) / 5.0 * w.get(*c)))
        .sum();
    let has_data = avail > EPS;
    let potential = has_data.then(|| (100.0 * weighted / avail).clamp(0.0, 100.0));
    let confidence = (100.0 * avail).clamp(0.0, 100.0);

    let mut blocks = Vec::new();
    let mut missing = Vec::new();
    let mut missing_weight = 0.0;
    for b in BlockCode::ALL {
        let mut criteria = Vec::new();
        let (mut b_avail, mut b_sum, mut b_contrib) = (0.0, 0.0, 0.0);
        for c in b.criteria() {
            let weight = w.get(c);
            let fallback;
            let inp = match by_code.get(&c) {
                Some(i) => *i,
                None => {
                    fallback = CriterionInput::missing(c, "критерий не передан в данных кандидата");
                    &fallback
                }
            };
            let contribution = inp.score.filter(|_| has_data).map(|s| 100.0 * f64::from(s) / 5.0 * weight / avail);
            match (inp.score, contribution) {
                (Some(s), Some(v)) => {
                    b_avail += weight;
                    b_sum += f64::from(s) * weight;
                    b_contrib += v;
                    log.push(format!("{c}: {s}/5 × {weight} → вклад {v:.2} ({}) — {}", inp.status, inp.reason));
                }
                _ => {
                    missing.push(c);
                    missing_weight += weight;
                    log.push(format!("{c}: нет балла ({}), вес {weight} исключён из знаменателя — {}", inp.status, inp.reason));
                }
            }
            criteria.push(CriterionScore {
                code: c,
                label: c.label().into(),
                weight,
                score: inp.score,
                contribution,
                status: inp.status,
                data_status: inp.status.data_status(),
                reason: inp.reason.clone(),
                source_url: inp.source_url.clone(),
            });
        }
        let present = b_avail > EPS;
        blocks.push(BlockScore {
            code: *b,
            label: b.label().into(),
            weight: w.block(*b),
            available_weight: b_avail,
            score: present.then(|| b_sum / b_avail),
            contribution: present.then_some(b_contrib),
            criteria,
        });
    }

    let missing_list = if missing.is_empty() {
        "нет".to_string()
    } else {
        missing.iter().map(|c| format!("{c} ({})", w.get(*c))).collect::<Vec<_>>().join(", ")
    };
    log.push(format!("Пропущены: {missing_list}; суммарный вес {missing_weight:.2} → DataConfidence {confidence:.1}%"));
    match potential {
        Some(p) => log.push(format!("PotentialScore = 100 × {weighted:.4} / {avail:.4} = {p:.2}")),
        None => log.push("PotentialScore не вычисляется: нет ни одного критерия с данными".into()),
    }

    let mut triggers = evaluate_gates(cfg, input);
    let t = &cfg.thresholds;
    if confidence < t.min_confidence_for_tier_a {
        triggers.push(GateTrigger {
            code: GateCode::LowDataConfidence,
            status: GateStatus::Watch,
            explanation: format!("DataConfidence {confidence:.1}% < {}%: не хватает {missing_list}", t.min_confidence_for_tier_a),
            source_urls: vec![],
        });
    }
    let gate = triggers.iter().map(|g| g.status).max().unwrap_or(GateStatus::Pass);
    for g in &triggers {
        log.push(format!("Стоп-фактор {} [{}]: {}", g.code, g.status, g.explanation));
    }
    log.push(format!("Стоп-факторы: итог {gate}"));

    let tier = assign_tier(t, potential, confidence, gate);
    let (decision, mut decision_reason) = decide(t, tier, &input.ip, score_of(CriterionCode::ModalityFit), score_of(CriterionCode::OwnerType));
    if tier != Tier::TierA {
        decision_reason = format!("{decision_reason} — {}", tier_causes(t, potential, confidence, &triggers).join("; "));
    }
    let score_txt = potential.map_or("нет".to_string(), |p| format!("{:.2}", round2(p)));
    log.push(format!(
        "{tier}: PotentialScore {score_txt} (A ≥ {}, B ≥ {}), DataConfidence {confidence:.1}% (A ≥ {}), стоп-факторы {gate} → {decision}: {decision_reason}",
        t.tier_a_min_score, t.tier_b_min_score, t.min_confidence_for_tier_a
    ));

    Ok(ScoreBreakdown {
        scoring_version: version,
        potential_score: potential,
        data_confidence: confidence,
        missing_criteria: MissingCriteria { criteria: missing, total_weight: missing_weight },
        gate: GateResult { status: gate, triggers },
        tier,
        decision,
        decision_reason,
        blocks,
        log,
    })
}

/// Оценка пакета (`radar-core score`); результаты упорядочены [`release_order`].
pub fn score_batch(cfg: &ScoringConfig, batch: &ScoringBatch) -> Result<ScoreReport, ScoringError> {
    if batch.contract_version != CONTRACT_VERSION {
        return Err(ScoringError::Input {
            id: "<пакет>".into(),
            message: format!("contract_version {} не поддерживается (ожидается {CONTRACT_VERSION})", batch.contract_version),
        });
    }
    let mut results = batch.candidates.iter().map(|c| {
        Ok(ScoredCandidate {
            canonical_molecule_id: c.canonical_molecule_id.clone(),
            inn: c.inn.clone(),
            modality: c.modality,
            breakdown: score_candidate(cfg, c)?,
        })
    }).collect::<Result<Vec<_>, ScoringError>>()?;
    results.sort_by(release_order);
    Ok(ScoreReport {
        contract_version: CONTRACT_VERSION,
        scoring_version: cfg.version(),
        config: cfg.clone(),
        results,
        warnings: batch.warnings.clone(),
    })
}

/// Порядок выдачи: Tier, затем PotentialScore по убыванию, затем id (стабильно).
pub fn release_order(a: &ScoredCandidate, b: &ScoredCandidate) -> std::cmp::Ordering {
    let key = |c: &ScoredCandidate| (c.breakdown.tier, -c.breakdown.potential_score.unwrap_or(f64::NEG_INFINITY));
    let (ka, kb) = (key(a), key(b));
    ka.0.cmp(&kb.0)
        .then(ka.1.total_cmp(&kb.1))
        .then_with(|| a.canonical_molecule_id.cmp(&b.canonical_molecule_id))
}

/// Укрупнённая проекция раскладки в `score_components` выпуска (по блокам).
/// Сумма `contribution` равна PotentialScore.
pub fn score_components(b: &ScoreBreakdown) -> Vec<ScoreComponent> {
    b.blocks.iter().map(|blk| {
        let status = match blk.score {
            Some(_) => ComponentStatus::Computed,
            None if blk.criteria.iter().all(|c| c.status == CriterionStatus::NotApplicable) => ComponentStatus::NotApplicable,
            None => ComponentStatus::NotExtracted,
        };
        let reason = blk.criteria.iter().map(|c| match c.score {
            Some(s) => format!("{} {s}/5", c.code),
            None => format!("{} нет данных", c.code),
        }).collect::<Vec<_>>().join("; ");
        let mut urls: Vec<String> = blk.criteria.iter().filter_map(|c| c.source_url.clone()).collect();
        urls.dedup();
        ScoreComponent {
            code: blk.code.as_str().into(),
            label: blk.label.clone(),
            weight: blk.weight,
            value: blk.score.map(|s| s / 5.0),
            contribution: blk.contribution,
            status,
            reason,
            source_urls: urls,
        }
    }).collect()
}

/// Внутренняя согласованность раскладки (для `ReleaseReport::problems`).
pub fn breakdown_problems(b: &ScoreBreakdown) -> Vec<String> {
    let mut out = Vec::new();
    let mut contrib_sum = 0.0;
    let mut avail = 0.0;
    let mut missing = 0.0;
    for blk in &b.blocks {
        let mut blk_sum = 0.0;
        for c in &blk.criteria {
            if c.score.is_some_and(|s| s > MAX_CRITERION_SCORE) {
                out.push(format!("{}: балл вне 0–5", c.code));
            }
            if c.score.is_some() != c.status.has_score() || c.data_status != c.status.data_status() {
                out.push(format!("{}: score/status/data_status не согласованы", c.code));
            }
            if c.score.is_some() != c.contribution.is_some() && b.potential_score.is_some() {
                out.push(format!("{}: contribution задаётся тогда и только тогда, когда есть балл", c.code));
            }
            if c.score.is_some() { avail += c.weight } else { missing += c.weight }
            blk_sum += c.contribution.unwrap_or(0.0);
        }
        if blk.contribution.is_some_and(|v| (v - blk_sum).abs() > 0.01) {
            out.push(format!("{}: вклад блока ≠ сумме вкладов подкритериев", blk.code));
        }
        contrib_sum += blk_sum;
    }
    match b.potential_score {
        Some(p) if (p - contrib_sum).abs() > 0.01 => out.push(format!("сумма вкладов {contrib_sum:.2} ≠ PotentialScore {p:.2}")),
        _ => {}
    }
    if (b.data_confidence - 100.0 * avail).abs() > 0.01 {
        out.push(format!("DataConfidence {:.2} ≠ 100 × доступный вес {:.4}", b.data_confidence, avail));
    }
    if (b.missing_criteria.total_weight - missing).abs() > 1e-6 {
        out.push("missing_criteria.total_weight ≠ сумме весов пропущенных критериев".into());
    }
    if b.gate.triggers.iter().map(|g| g.status).max().unwrap_or(GateStatus::Pass) != b.gate.status {
        out.push("gate.status ≠ самому строгому из сработавших стоп-факторов".into());
    }
    if b.gate.triggers.iter().any(|g| g.status == GateStatus::Reject && g.source_urls.is_empty()) {
        out.push("стоп-фактор REJECT без ссылки на источник".into());
    }
    if b.gate.status == GateStatus::Reject && b.tier != Tier::TierC {
        out.push("при REJECT ранг только TIER_C".into());
    }
    if b.tier == Tier::TierA && b.gate.status != GateStatus::Pass {
        out.push("TIER_A только при стоп-факторах PASS".into());
    }
    let expected = match b.tier {
        Tier::TierA => matches!(b.decision, DecisionType::Develop | DecisionType::License | DecisionType::Manufacture),
        Tier::TierB => b.decision == DecisionType::Watch,
        Tier::TierC => b.decision == DecisionType::Deprioritize,
    };
    if !expected {
        out.push(format!("рекомендация {} не соответствует {}", b.decision, b.tier));
    }
    out
}

// ---------------------------------------------------------------------------
// Тесты
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    const URL: &str = "https://example.org/source";

    fn repo() -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR")).join("..")
    }

    /// Кандидат, у которого все 16 критериев имеют один и тот же балл.
    fn uniform(score: u8) -> ScoringInput {
        ScoringInput {
            canonical_molecule_id: "mol_test".into(),
            inn: "testinib".into(),
            modality: Modality::SmallMolecule,
            therapeutic_area: Some(AreaFact { area: "oncology/prostate".into(), source_url: URL.into() }),
            criteria: CriterionCode::ALL.iter()
                .map(|c| CriterionInput::scored(*c, score, DataKind::Observed, "тест", Some(URL.into())))
                .collect(),
            ip: IpFacts::default(),
            stopped_trials: vec![],
            regulatory_negatives: vec![],
            source_conflicts: vec![],
        }
    }

    fn set(input: &mut ScoringInput, code: CriterionCode, score: Option<u8>) {
        let c = input.criteria.iter_mut().find(|c| c.code == code).unwrap();
        *c = match score {
            Some(s) => CriterionInput::scored(code, s, DataKind::Observed, "тест", Some(URL.into())),
            None => CriterionInput::missing(code, "нет данных"),
        };
    }

    fn score(input: &ScoringInput) -> ScoreBreakdown {
        let b = score_candidate(&ScoringConfig::default(), input).unwrap();
        assert_eq!(breakdown_problems(&b), Vec::<String>::new());
        b
    }

    #[test]
    fn default_weights_sum_to_one_and_blocks_match_methodology() {
        let cfg = ScoringConfig::default();
        cfg.validate().unwrap();
        let w = &cfg.weights;
        let blocks: Vec<f64> = BlockCode::ALL.iter().map(|b| w.block(*b)).collect();
        for (got, want) in blocks.iter().zip([0.25, 0.25, 0.20, 0.15, 0.15]) {
            assert!((got - want).abs() < 1e-9, "{blocks:?}");
        }
        assert_eq!(CriterionCode::ALL.len(), 16);
    }

    #[test]
    fn example_config_equals_defaults() {
        let cfg = ScoringConfig::load(&repo().join("config/config.example.toml")).unwrap();
        assert_eq!(cfg, ScoringConfig::default());
    }

    #[test]
    fn weights_override_without_recompilation_and_bad_sum_rejected() {
        let ok = "[scoring.weights]\nefficacy = 0.15\ncohort_size = 0.05\n";
        let cfg = ScoringConfig::from_toml_str(ok, "test").unwrap();
        assert_eq!(cfg.weights.efficacy, 0.15);
        assert_ne!(cfg.version(), ScoringConfig::default().version());

        let bad = "[scoring.weights]\nefficacy = 0.2\n";
        assert!(matches!(ScoringConfig::from_toml_str(bad, "test"), Err(ScoringError::WeightSum { .. })));
        let negative = "[scoring.weights]\nefficacy = -0.1\ncohort_size = 0.3\n";
        assert!(matches!(ScoringConfig::from_toml_str(negative, "test"), Err(ScoringError::BadWeight { .. })));
        let typo = "[scoring.weights]\neficacy = 0.1\n";
        assert!(ScoringConfig::from_toml_str(typo, "test").is_err());
        let thresholds = "[scoring.thresholds]\ntier_a_min_score = 50.0\n";
        assert!(matches!(ScoringConfig::from_toml_str(thresholds, "test"), Err(ScoringError::BadThreshold(_))));
    }

    #[test]
    fn full_data_uniform_scores() {
        let b = score(&uniform(5));
        assert_eq!(b.potential_score, Some(100.0));
        assert!((b.data_confidence - 100.0).abs() < 1e-9);
        assert!(b.missing_criteria.criteria.is_empty());
        let b = score(&uniform(0));
        assert_eq!(b.potential_score, Some(0.0), "наблюдаемый 0 — это 0, а не пропуск");
    }

    #[test]
    fn not_extracted_is_reweighted_not_zeroed() {
        let mut input = uniform(4);
        set(&mut input, CriterionCode::UnmetNeedRf, None);
        set(&mut input, CriterionCode::EconomicsHta, None);
        let b = score(&input);
        // Все доступные критерии = 4/5 → 80 независимо от пропусков.
        assert!((b.potential_score.unwrap() - 80.0).abs() < 1e-9);
        assert!((b.data_confidence - 85.0).abs() < 1e-9);
        assert_eq!(b.missing_criteria.criteria, vec![CriterionCode::UnmetNeedRf, CriterionCode::EconomicsHta]);
        assert!((b.missing_criteria.total_weight - 0.15).abs() < 1e-9);
        let crit = b.blocks.iter().flat_map(|x| &x.criteria).find(|c| c.code == CriterionCode::UnmetNeedRf).unwrap();
        assert_eq!((crit.score, crit.contribution, crit.data_status), (None, None, DataStatus::Missing));
        // Подмена нулём дала бы 80 × 0.85 = 68.
        assert!(b.potential_score.unwrap() > 68.0 + 1.0);
    }

    #[test]
    fn criterion_not_passed_counts_as_missing() {
        let mut input = uniform(3);
        input.criteria.retain(|c| c.code != CriterionCode::Cagr);
        let b = score(&input);
        assert_eq!(b.missing_criteria.criteria, vec![CriterionCode::Cagr]);
    }

    #[test]
    fn no_data_at_all_gives_null_score_and_tier_b() {
        let mut input = uniform(3);
        input.criteria.clear();
        let b = score(&input);
        assert_eq!(b.potential_score, None);
        assert_eq!(b.data_confidence, 0.0);
        assert_eq!(b.tier, Tier::TierB);
        assert_eq!(b.decision, DecisionType::Watch);
        assert!(b.blocks.iter().all(|x| x.contribution.is_none()));
    }

    #[test]
    fn low_confidence_downgrades_to_tier_b() {
        let mut input = uniform(5);
        for c in [CriterionCode::CohortSize, CriterionCode::UnmetNeedRf, CriterionCode::Cagr, CriterionCode::PatentWindow] {
            set(&mut input, c, None);
        }
        let b = score(&input);
        assert!((b.data_confidence - 67.0).abs() < 1e-9);
        assert_eq!(b.potential_score, Some(100.0));
        assert_eq!(b.gate.status, GateStatus::Watch);
        assert!(b.gate.triggers.iter().any(|g| g.code == GateCode::LowDataConfidence));
        assert_eq!((b.tier, b.decision), (Tier::TierB, DecisionType::Watch));
    }

    #[test]
    fn stop_factors_reject_with_reason_and_source() {
        let mut input = uniform(5);
        input.stopped_trials.push(StoppedTrial {
            registry_id: "NCT00000000".into(),
            reason: StopReason::LackOfEfficacy,
            quote: Some("futility".into()),
            source_url: URL.into(),
        });
        let b = score(&input);
        assert_eq!(b.potential_score, Some(100.0), "баллы считаются и при REJECT — для прозрачности");
        assert_eq!((b.gate.status, b.tier, b.decision), (GateStatus::Reject, Tier::TierC, DecisionType::Deprioritize));
        let g = &b.gate.triggers[0];
        assert_eq!(g.code, GateCode::TrialStoppedFutility);
        assert!(g.explanation.contains("NCT00000000") && g.source_urls == vec![URL.to_string()]);

        let mut input = uniform(5);
        input.regulatory_negatives.push(RegulatoryNegative {
            authority: Authority::Pmda, action: EventType::Rejection, target_indication: true, source_url: URL.into(),
        });
        assert_eq!(score(&input).gate.triggers[0].code, GateCode::RegulatoryRejection);

        let mut input = uniform(5);
        input.regulatory_negatives.push(RegulatoryNegative {
            authority: Authority::Ema, action: EventType::Withdrawal, target_indication: true, source_url: URL.into(),
        });
        assert_eq!(score(&input).gate.status, GateStatus::Watch, "EMA — сигнал, не стоп");

        let mut input = uniform(5);
        input.therapeutic_area = Some(AreaFact { area: "dermatology".into(), source_url: URL.into() });
        assert_eq!(score(&input).gate.triggers[0].code, GateCode::IncompatibleArea);
        input.therapeutic_area = Some(AreaFact { area: "Oncology/Prostate".into(), source_url: URL.into() });
        assert_eq!(score(&input).gate.status, GateStatus::Pass);
        input.therapeutic_area = Some(AreaFact { area: "oncologyx".into(), source_url: URL.into() });
        assert_eq!(score(&input).gate.status, GateStatus::Reject, "совпадение только по целому сегменту");

        let mut input = uniform(5);
        input.stopped_trials.push(StoppedTrial {
            registry_id: "NCT1".into(), reason: StopReason::Business, quote: None, source_url: URL.into(),
        });
        assert_eq!(score(&input).gate.status, GateStatus::Pass, "бизнес-причина — не стоп-фактор");
    }

    #[test]
    fn hard_ip_block_requires_source() {
        let mut input = uniform(5);
        input.ip = IpFacts {
            years_to_expiry: Some(12.0),
            owner: Some(OwnerCategory::BigPharma),
            licensing_path: Some(false),
            data_kind: Some(DataKind::Observed),
            source_url: Some(URL.into()),
        };
        assert_eq!(score(&input).gate.triggers[0].code, GateCode::HardIpBlock);
        input.ip.source_url = None;
        let b = score(&input);
        assert_eq!((b.gate.triggers[0].code, b.gate.status), (GateCode::HardIpBlockUnsourced, GateStatus::Watch));
        input.ip.licensing_path = None;
        assert_eq!(score(&input).gate.status, GateStatus::Pass, "неизвестность пути лицензирования — не стоп-фактор");
    }

    #[test]
    fn conflicting_sources_watch() {
        let mut input = uniform(5);
        input.source_conflicts.push(SourceConflict {
            field: "phase".into(), explanation: "ctgov PHASE3, jRCT PHASE2".into(), source_urls: vec![URL.into()],
        });
        let b = score(&input);
        assert_eq!((b.gate.status, b.tier), (GateStatus::Watch, Tier::TierB));
    }

    #[test]
    fn tier_boundaries() {
        let t = Thresholds::default();
        assert_eq!(assign_tier(&t, Some(75.0), 70.0, GateStatus::Pass), Tier::TierA);
        assert_eq!(assign_tier(&t, Some(74.99), 100.0, GateStatus::Pass), Tier::TierB);
        assert_eq!(assign_tier(&t, Some(90.0), 69.9, GateStatus::Pass), Tier::TierB);
        assert_eq!(assign_tier(&t, Some(90.0), 100.0, GateStatus::Watch), Tier::TierB);
        assert_eq!(assign_tier(&t, Some(55.0), 100.0, GateStatus::Pass), Tier::TierB);
        assert_eq!(assign_tier(&t, Some(54.9), 100.0, GateStatus::Pass), Tier::TierC);
        assert_eq!(assign_tier(&t, Some(40.0), 50.0, GateStatus::Pass), Tier::TierB, "мало данных — ждём, а не архивируем");
        assert_eq!(assign_tier(&t, Some(99.0), 100.0, GateStatus::Reject), Tier::TierC);
        assert_eq!(assign_tier(&t, None, 0.0, GateStatus::Pass), Tier::TierB);
    }

    #[test]
    fn decision_changes_with_ip_and_modality() {
        let mut input = uniform(5);
        input.ip = IpFacts { years_to_expiry: Some(5.0), ..IpFacts::default() };
        assert_eq!(score(&input).decision, DecisionType::Develop);

        set(&mut input, CriterionCode::ModalityFit, Some(2));
        assert_eq!(score(&input).decision, DecisionType::License, "мощности не подходят, правообладатель лицензирует");

        set(&mut input, CriterionCode::OwnerType, Some(1));
        assert_eq!(score(&input).decision, DecisionType::Manufacture);

        set(&mut input, CriterionCode::ModalityFit, Some(5));
        input.ip.years_to_expiry = Some(9.0);
        set(&mut input, CriterionCode::OwnerType, Some(5));
        assert_eq!(score(&input).decision, DecisionType::License, "патент вне окна 3–7 лет");

        input.ip.years_to_expiry = Some(-1.0);
        assert_eq!(score(&input).decision, DecisionType::Manufacture, "патент истёк");
        input.ip.years_to_expiry = None;
        assert_eq!(score(&input).decision, DecisionType::Manufacture);
    }

    #[test]
    fn invalid_input_rejected() {
        let cfg = ScoringConfig::default();
        let mut input = uniform(3);
        input.criteria.push(input.criteria[0].clone());
        assert!(score_candidate(&cfg, &input).is_err(), "дубликат");

        let mut input = uniform(3);
        input.criteria[0].score = Some(6);
        assert!(score_candidate(&cfg, &input).is_err(), "вне шкалы");

        let mut input = uniform(3);
        input.criteria[0].status = CriterionStatus::NotExtracted;
        assert!(score_candidate(&cfg, &input).is_err(), "балл при NOT_EXTRACTED");

        let mut input = uniform(3);
        input.criteria[0].score = None;
        assert!(score_candidate(&cfg, &input).is_err(), "OBSERVED без балла");

        let mut input = uniform(3);
        input.regulatory_negatives.push(RegulatoryNegative {
            authority: Authority::Fda, action: EventType::Approval, target_indication: true, source_url: URL.into(),
        });
        assert!(score_candidate(&cfg, &input).is_err(), "одобрение — не негативное решение");
    }

    #[test]
    fn components_projection_sums_to_score() {
        let mut input = uniform(4);
        set(&mut input, CriterionCode::Efficacy, Some(1));
        set(&mut input, CriterionCode::UnmetNeedRf, None);
        set(&mut input, CriterionCode::Cagr, None);
        set(&mut input, CriterionCode::CohortSize, None);
        let b = score(&input);
        let comps = score_components(&b);
        assert_eq!(comps.len(), 5);
        let sum: f64 = comps.iter().filter_map(|c| c.contribution).sum();
        assert!((sum - b.potential_score.unwrap()).abs() < 1e-9);
        let cohort = comps.iter().find(|c| c.code == "COHORT_NEED_RF").unwrap();
        assert_eq!((cohort.value, cohort.status), (None, ComponentStatus::NotExtracted));
    }

    #[test]
    fn deterministic() {
        let mut input = uniform(3);
        set(&mut input, CriterionCode::Safety, Some(1));
        set(&mut input, CriterionCode::TimeGap, None);
        let a = serde_json::to_string(&score(&input)).unwrap();
        let b = serde_json::to_string(&score(&input)).unwrap();
        assert_eq!(a, b);
    }

    /// Фикстуры: scoring_input.json → score_report.json → раскладки в release_report.json.
    #[test]
    fn fixtures_are_reproducible() {
        let dir = repo().join("contracts/fixtures");
        let read = |name: &str| std::fs::read_to_string(dir.join(name)).unwrap();
        let batch: ScoringBatch = serde_json::from_str(&read("scoring_input.json")).unwrap();
        let report = score_batch(&ScoringConfig::default(), &batch).unwrap();

        let committed: serde_json::Value = serde_json::from_str(&read("score_report.json")).unwrap();
        assert!(
            serde_json::to_value(&report).unwrap() == committed,
            "score_report.json устарел: radar-core score --input contracts/fixtures/scoring_input.json --json"
        );

        let release: crate::contract::ReleaseReport = serde_json::from_str(&read("release_report.json")).unwrap();
        assert_eq!(release.scoring_version, report.scoring_version);
        let ordered = &report.results;
        assert_eq!(release.candidates.len(), ordered.len());
        for (cand, scored) in release.candidates.iter().zip(ordered) {
            assert_eq!(cand.canonical_molecule_id, scored.canonical_molecule_id);
            assert_eq!(cand.score_breakdown.as_ref(), Some(&scored.breakdown), "{}", cand.inn);
            assert_eq!(cand.score_components, score_components(&scored.breakdown), "{}", cand.inn);
            assert_eq!(Some(cand.score), scored.breakdown.potential_score);
            assert_eq!(cand.decision, scored.breakdown.decision);
        }
        let tiers: Vec<Tier> = ordered.iter().map(|c| c.breakdown.tier).collect();
        assert_eq!(tiers, vec![Tier::TierA, Tier::TierB, Tier::TierC], "фикстуры показывают все три ранга");
        assert!(ordered.iter().any(|c| c.breakdown.data_confidence < 70.0));
    }
}
