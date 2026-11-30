//! Шкалы 0–5: перевод фактов из источников в баллы подкритериев.
//!
//! Каждая функция детерминирована, возвращает [`CriterionInput`] с объяснением
//! (какой факт → какая ступень шкалы) и не подменяет отсутствие данных нулём:
//! если ключевого факта нет, вызывающий код использует [`CriterionInput::missing`].
//! Таблицы шкал продублированы в `docs/methodology/scoring.md`.

use super::{CriterionCode as C, CriterionInput, OwnerCategory};
use crate::contract::IcerStatus;
use crate::models::{DataKind, Modality};

/// Происхождение факта.
#[derive(Debug, Clone)]
pub struct Evidence {
    pub kind: DataKind,
    pub source_url: Option<String>,
}

impl Evidence {
    pub fn observed(url: impl Into<String>) -> Self {
        Evidence { kind: DataKind::Observed, source_url: Some(url.into()) }
    }

    pub fn estimated(url: Option<String>) -> Self {
        Evidence { kind: DataKind::Estimated, source_url: url }
    }
}

fn out(code: C, score: u8, reason: String, ev: &Evidence) -> CriterionInput {
    CriterionInput::scored(code, score, ev.kind, reason, ev.source_url.clone())
}

/// Ступенчатая шкала «чем больше, тем лучше»: `steps` — пороги для 5, 4, 3, 2, 1.
fn ladder_high(v: f64, steps: [f64; 5]) -> u8 {
    steps.iter().position(|t| v >= *t).map_or(0, |i| 5 - i as u8)
}

/// Ступенчатая шкала «чем меньше, тем лучше»: `steps` — пороги для 5, 4, 3, 2, 1.
fn ladder_low(v: f64, steps: [f64; 5]) -> u8 {
    steps.iter().position(|t| v <= *t).map_or(0, |i| 5 - i as u8)
}

/// EFFICACY по HR из рандомизированного сравнения внутри одного КИ.
/// Верхняя граница 95% ДИ < 1: HR ≤ 0.60 → 5, ≤ 0.75 → 4, иначе 3.
/// ДИ пересекает 1 или не извлечён: HR < 1 → 2, < 1.1 → 1, иначе 0.
pub fn efficacy_hr(hr: f64, ci_high: Option<f64>, endpoint: &str, ev: &Evidence) -> CriterionInput {
    let significant = ci_high.is_some_and(|h| h < 1.0);
    let score = match (significant, hr) {
        (true, h) if h <= 0.60 => 5,
        (true, h) if h <= 0.75 => 4,
        (true, _) => 3,
        (false, h) if h < 1.0 => 2,
        (false, h) if h < 1.1 => 1,
        _ => 0,
    };
    let ci = ci_high.map_or("верхняя граница ДИ не извлечена".to_string(), |h| format!("верхняя граница 95% ДИ {h}"));
    out(C::Efficacy, score, format!("{endpoint} HR {hr} ({ci}) внутри одного КИ"), ev)
}

/// EFFICACY по приросту ORR/PSA50 (п.п.) против ориентира стандарта; без
/// рандомизации балл ограничен 3: ≥ 20 → 3, ≥ 10 → 2, > 0 → 1, иначе 0.
pub fn efficacy_response_gain(metric: &str, gain_pp: f64, benchmark: &str, ev: &Evidence) -> CriterionInput {
    let score = if gain_pp >= 20.0 { 3 } else if gain_pp >= 10.0 { 2 } else if gain_pp > 0.0 { 1 } else { 0 };
    out(C::Efficacy, score, format!("{metric}: +{gain_pp} п.п. к ориентиру ({benchmark}); одногрупповое — потолок 3"), ev)
}

/// SAFETY: НЯ степени ≥ 3 (тяжесть) и SAE (серьёзность) учитываются раздельно.
/// С контролем — разница частот НЯ ≥ 3 (п.п.): ≤ 0 → 5, ≤ 5 → 4, ≤ 10 → 3, ≤ 20 → 2, ≤ 30 → 1.
/// Без контроля — абсолютная частота: ≤ 20 → 4, ≤ 35 → 3, ≤ 50 → 2, ≤ 70 → 1 (потолок 4).
/// Штрафы (не ниже 0): отмены из-за НЯ ≥ 15% → −1; SAE ≥ 30% → −1.
pub fn safety(grade3_pct: f64, grade3_control_pct: Option<f64>, discontinuation_pct: Option<f64>, sae_pct: Option<f64>, ev: &Evidence) -> CriterionInput {
    let (base, basis) = match grade3_control_pct {
        Some(ctrl) => {
            let d = grade3_pct - ctrl;
            (ladder_low(d, [0.0, 5.0, 10.0, 20.0, 30.0]), format!("НЯ ≥3: {grade3_pct}% против {ctrl}% в контроле (Δ {d:+.1} п.п.)"))
        }
        None => (ladder_low(grade3_pct, [f64::NEG_INFINITY, 20.0, 35.0, 50.0, 70.0]), format!("НЯ ≥3: {grade3_pct}% без контроля")),
    };
    let mut penalty = 0;
    let mut notes = Vec::new();
    if let Some(d) = discontinuation_pct {
        notes.push(format!("отмены из-за НЯ {d}%"));
        if d >= 15.0 {
            penalty += 1;
        }
    }
    if let Some(s) = sae_pct {
        notes.push(format!("SAE {s}%"));
        if s >= 30.0 {
            penalty += 1;
        }
    }
    let score = base.saturating_sub(penalty);
    let extra = if notes.is_empty() { String::new() } else { format!("; {}", notes.join(", ")) };
    out(C::Safety, score, format!("{basis}{extra}; штраф {penalty}"), ev)
}

/// DESIGN: рандомизация +2, активный контроль +1, N ≥ 300 +1, валидированные
/// критерии (RECIST 1.1 / PCWG3–4) +1. Неподтверждённый признак баллов не даёт.
pub fn design(randomized: bool, active_control: Option<bool>, n: Option<u32>, validated_criteria: Option<bool>, ev: &Evidence) -> CriterionInput {
    let mut score = 0u8;
    let mut parts = Vec::new();
    if randomized {
        score += 2;
        parts.push("рандомизированное (+2)".to_string());
    } else {
        parts.push("одногрупповое/нерандомизированное".to_string());
    }
    match active_control {
        Some(true) => { score += 1; parts.push("активный контроль (+1)".into()) }
        Some(false) => parts.push("без активного контроля".into()),
        None => parts.push("контроль не извлечён".into()),
    }
    match n {
        Some(n) if n >= 300 => { score += 1; parts.push(format!("N = {n} (+1)")) }
        Some(n) => parts.push(format!("N = {n}")),
        None => parts.push("N не извлечено".into()),
    }
    match validated_criteria {
        Some(true) => { score += 1; parts.push("валидированные критерии (+1)".into()) }
        _ => parts.push("критерии оценки не подтверждены".into()),
    }
    out(C::Design, score, parts.join(", "), ev)
}

/// Регуляторный статус, ускоряющий выход.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Designation {
    Breakthrough,
    PriorityReview,
    FastTrack,
    Orphan,
}

/// REG_MOMENTUM за окно среза: одобрение / новое показание → 5; Breakthrough
/// или Priority → 4; Fast Track / Orphan → 3; переход между фазами → 2; событий нет → 0.
pub fn reg_momentum(approval_or_new_indication: bool, designations: &[Designation], phase_transition: bool, ev: &Evidence) -> CriterionInput {
    let has = |d: Designation| designations.contains(&d);
    let (score, why) = if approval_or_new_indication {
        (5, "одобрение или новое показание в окне")
    } else if has(Designation::Breakthrough) || has(Designation::PriorityReview) {
        (4, "статус Breakthrough / Priority Review")
    } else if has(Designation::FastTrack) || has(Designation::Orphan) {
        (3, "статус Fast Track / Orphan")
    } else if phase_transition {
        (2, "переход в следующую фазу в окне")
    } else {
        (0, "регуляторных событий в окне нет")
    };
    out(C::RegMomentum, score, why.into(), ev)
}

/// COHORT_SIZE по целевой когорте РФ, пациентов в год:
/// ≥ 10 000 → 5, ≥ 5 000 → 4, ≥ 2 000 → 3, ≥ 500 → 2, ≥ 100 → 1, иначе 0.
pub fn cohort_size(n_target_patients: f64, ev: &Evidence) -> CriterionInput {
    let score = ladder_high(n_target_patients, [10_000.0, 5_000.0, 2_000.0, 500.0, 100.0]);
    out(C::CohortSize, score, format!("N_target ≈ {n_target_patients:.0} пациентов/год (пациенты, не ЗНО)"), ev)
}

/// Неудовлетворённая потребность в РФ.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum UnmetNeed {
    /// В ГРЛС нет зарегистрированных вариантов для этой линии.
    NoRegisteredOption,
    /// Варианты зарегистрированы, но не входят в клинреки или в дефиците.
    RegisteredButGapOrShortage,
    /// Варианты в клинреках есть, но со значимыми ограничениями (токсичность, резистентность).
    OptionsWithLimitations,
    /// Покрыто клинреками, есть частичный пробел.
    PartialGap,
    /// Потребность закрыта.
    Covered,
}

/// UNMET_NEED_RF: 5 / 4 / 3 / 2 / 1 по уровням [`UnmetNeed`].
pub fn unmet_need_rf(level: UnmetNeed, detail: &str, ev: &Evidence) -> CriterionInput {
    let score = match level {
        UnmetNeed::NoRegisteredOption => 5,
        UnmetNeed::RegisteredButGapOrShortage => 4,
        UnmetNeed::OptionsWithLimitations => 3,
        UnmetNeed::PartialGap => 2,
        UnmetNeed::Covered => 1,
    };
    out(C::UnmetNeedRf, score, detail.into(), ev)
}

/// CAGR когорты, % в год: ≥ 10 → 5, ≥ 5 → 4, ≥ 2 → 3, ≥ 0 → 2, ≥ −3 → 1, иначе 0.
pub fn cagr(cagr_pct: f64, ev: &Evidence) -> CriterionInput {
    let score = ladder_high(cagr_pct, [10.0, 5.0, 2.0, 0.0, -3.0]);
    out(C::Cagr, score, format!("CAGR когорты {cagr_pct:+.1}% в год"), ev)
}

/// DENSITY_5Y: прямых конкурентов в фазах II–III по той же мишени/когорте:
/// 0 → 5, 1 → 4, 2–3 → 3, 4–5 → 2, 6–9 → 1, ≥ 10 → 0.
pub fn density_5y(n_competitors: u32, ev: &Evidence) -> CriterionInput {
    let score = ladder_low(f64::from(n_competitors), [0.0, 1.0, 3.0, 5.0, 9.0]);
    out(C::Density5y, score, format!("{n_competitors} прямых конкурентов в фазах II–III"), ev)
}

/// TIME_GAP: отставание от лидера класса, лет (≤ 0 — первый в классе):
/// ≤ 0 → 5, ≤ 1 → 4, ≤ 2 → 3, ≤ 4 → 2, ≤ 6 → 1, иначе 0.
pub fn time_gap(years_behind_leader: f64, ev: &Evidence) -> CriterionInput {
    let score = ladder_low(years_behind_leader, [0.0, 1.0, 2.0, 4.0, 6.0]);
    out(C::TimeGap, score, format!("отставание от лидера класса {years_behind_leader:.1} г."), ev)
}

/// DIFFERENTIATION: новый механизм +2, преодоление резистентности +2,
/// улучшенная форма/режим +1.
pub fn differentiation(novel_mechanism: bool, overcomes_resistance: bool, improved_form_or_regimen: bool, ev: &Evidence) -> CriterionInput {
    let mut parts = Vec::new();
    let mut score = 0u8;
    for (flag, pts, text) in [
        (novel_mechanism, 2, "новый механизм (+2)"),
        (overcomes_resistance, 2, "преодоление резистентности (+2)"),
        (improved_form_or_regimen, 1, "улучшенная форма/режим (+1)"),
    ] {
        if flag {
            score += pts;
            parts.push(text);
        }
    }
    let reason = if parts.is_empty() { "отличий от стандарта не выявлено".to_string() } else { parts.join(", ") };
    out(C::Differentiation, score, reason, ev)
}

/// PATENT_WINDOW: лет до истечения ключевого патента в РФ/ЕАПВ:
/// 5–10 → 5 (обрыв на горизонте планирования), 3–5 → 4, 10–15 → 3,
/// 0–3 или уже истёк → 2, > 15 → 1.
pub fn patent_window(years_to_expiry: f64, ev: &Evidence) -> CriterionInput {
    let y = years_to_expiry;
    let score = if (5.0..=10.0).contains(&y) {
        5
    } else if (3.0..5.0).contains(&y) {
        4
    } else if y > 10.0 && y <= 15.0 {
        3
    } else if y < 3.0 {
        2
    } else {
        1
    };
    let what = if y < 0.0 { format!("патент истёк {:.1} г. назад", -y) } else { format!("до истечения патента {y:.1} г.") };
    out(C::PatentWindow, score, what, ev)
}

/// OWNER_TYPE: китайский биотех → 5; независимый биотех / академия → 4;
/// российская компания / средняя фарма → 3; Big Pharma → 1.
pub fn owner_type(owner: OwnerCategory, ev: &Evidence) -> CriterionInput {
    let (score, why) = match owner {
        OwnerCategory::ChineseBiotech => (5, "китайский биотех: высокая вероятность out-licensing"),
        OwnerCategory::IndependentBiotech => (4, "независимый биотех: лицензия вероятна"),
        OwnerCategory::Academic => (4, "академический правообладатель: лицензия вероятна"),
        OwnerCategory::RussianCompany => (3, "российская компания: партнёрство возможно"),
        OwnerCategory::MidPharma => (3, "средняя фарма: лицензия возможна по регионам"),
        OwnerCategory::BigPharma => (1, "Big Pharma: ставка на дженерик после обрыва"),
    };
    out(C::OwnerType, score, why.into(), ev)
}

/// UMBRELLA_RISK (выше балл — ниже риск): вторичных патентов
/// 0 → 5, 1–2 → 4, 3–5 → 3, 6–10 → 2, 11–20 → 1, > 20 → 0.
pub fn umbrella_risk(n_secondary_patents: u32, ev: &Evidence) -> CriterionInput {
    let score = ladder_low(f64::from(n_secondary_patents), [0.0, 2.0, 5.0, 10.0, 20.0]);
    out(C::UmbrellaRisk, score, format!("{n_secondary_patents} вторичных патентов (формы, полиморфы, применение)"), ev)
}

/// MODALITY_FIT: совпадение с действующими заводами и биотехнопарком.
/// Малые молекулы, пептиды → 5; CAR-T/NK/МСК, плазмиды, векторы, мРНК-LNP → 4
/// (мощности биотехнопарка строятся); ADC → 3 (высокотоксичная нагрузка);
/// белки и антитела → 2; радиофармпрепараты и прочее → 1;
/// модальность не установлена → данных нет.
pub fn modality_fit(modality: Modality) -> CriterionInput {
    let (score, why) = match modality {
        Modality::SmallMolecule => (5, "малая молекула: заводы полного цикла, включая высокотоксичные онкосубстанции"),
        Modality::Peptide => (5, "пептид (GLP-1/GIP): действующие мощности"),
        Modality::CellTherapy => (4, "клеточная терапия: биотехнопарк в Сколково (строится)"),
        Modality::GeneTherapy => (4, "вирусные векторы: биотехнопарк в Сколково (строится)"),
        Modality::MrnaLnp => (4, "мРНК/LNP: биотехнопарк в Сколково (строится)"),
        Modality::PlasmidDna => (4, "плазмидная ДНК: биотехнопарк в Сколково (строится)"),
        Modality::Adc => (3, "ADC: опыт работы с высокотоксичной нагрузкой, конъюгация — новая компетенция"),
        Modality::Protein | Modality::MonoclonalAntibody => (2, "белки/антитела: нет профильных мощностей"),
        Modality::Radiopharmaceutical | Modality::Other => (1, "нет профильных мощностей"),
        Modality::Unspecified => {
            return CriterionInput::missing(C::ModalityFit, "модальность не установлена");
        }
    };
    CriterionInput::scored(C::ModalityFit, score, DataKind::Observed, why, None)
}

/// ECONOMICS_HTA: ICER против порога 3 × ВВП на душу.
/// Доминирует → 5; ICER/порог ≤ 0.5 → 5, ≤ 1 → 4, ≤ 1.5 → 2, ≤ 2 → 1, иначе 0;
/// доминируется → 0. LTV компании < 1 млрд ₽ → −1.
/// Без ICER — только по LTV (потолок 3): ≥ 10 млрд → 3, ≥ 3 млрд → 2, ≥ 1 млрд → 1, иначе 0.
/// Ни ICER, ни LTV или порог не задан → данных нет.
pub fn economics_hta(icer_status: IcerStatus, icer_rub: Option<f64>, threshold_rub: f64, ltv_rub: Option<f64>, ev: &Evidence) -> CriterionInput {
    let threshold_ok = threshold_rub.is_finite() && threshold_rub > 0.0;
    let icer_score = match (icer_status, icer_rub) {
        (IcerStatus::Dominant, _) => Some((5u8, "новый препарат доминирует".to_string())),
        (IcerStatus::Dominated, _) => Some((0, "новый препарат доминируется".to_string())),
        (IcerStatus::Computed, Some(icer)) if threshold_ok => {
            let r = icer / threshold_rub;
            let s = if r <= 0.5 { 5 } else if r <= 1.0 { 4 } else if r <= 1.5 { 2 } else if r <= 2.0 { 1 } else { 0 };
            Some((s, format!("ICER {icer:.0} ₽ = {r:.2} × порога")))
        }
        _ => None,
    };
    let ltv_txt = |v: f64| format!("LTV {:.2} млрд ₽", v / 1e9);
    match (icer_score, ltv_rub) {
        (Some((s, why)), Some(ltv)) if ltv < 1e9 => out(C::EconomicsHta, s.saturating_sub(1), format!("{why}; {} (< 1 млрд, −1)", ltv_txt(ltv)), ev),
        (Some((s, why)), ltv) => out(C::EconomicsHta, s, format!("{why}{}", ltv.map(|v| format!("; {}", ltv_txt(v))).unwrap_or_default()), ev),
        (None, Some(ltv)) => {
            let s = if ltv >= 10e9 { 3 } else if ltv >= 3e9 { 2 } else if ltv >= 1e9 { 1 } else { 0 };
            out(C::EconomicsHta, s, format!("ICER не вычислен; {} (потолок 3)", ltv_txt(ltv)), ev)
        }
        (None, None) => {
            let why = if threshold_ok { "нет ICER и LTV" } else { "порог 3 × ВВП не задан, LTV нет" };
            CriterionInput::missing(C::EconomicsHta, why)
        }
    }
}

/// Канал финансирования в РФ.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Funding {
    /// ОМС, клинико-статистическая группа.
    OmsKsg,
    /// Высокотехнологичная медицинская помощь.
    Vmp,
    /// Федеральные программы (ВЗН, ОНЛС).
    FederalProgram,
    /// Региональная льгота.
    RegionalProgram,
}

/// FUNDING_CHANNEL: ≥ 2 федеральных канала (ОМС/КСГ, ВМП, федеральные программы) → 5;
/// один → 4; только региональный → 2; каналов нет → 0.
pub fn funding_channel(channels: &[Funding], ev: &Evidence) -> CriterionInput {
    let federal = channels.iter().filter(|c| !matches!(c, Funding::RegionalProgram)).count();
    let (score, why) = match federal {
        n if n >= 2 => (5, format!("{n} федеральных канала")),
        1 => (4, "один федеральный канал".to_string()),
        _ if channels.contains(&Funding::RegionalProgram) => (2, "только региональная льгота".to_string()),
        _ => (0, "канала финансирования нет".to_string()),
    };
    out(C::FundingChannel, score, why, ev)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ev() -> Evidence {
        Evidence::observed("https://example.org")
    }

    #[test]
    fn efficacy_hr_scale() {
        let s = |hr, ci| efficacy_hr(hr, ci, "rPFS", &ev()).score.unwrap();
        assert_eq!(s(0.58, Some(0.80)), 5);
        assert_eq!(s(0.62, Some(0.88)), 4);
        assert_eq!(s(0.85, Some(0.97)), 3);
        assert_eq!(s(0.85, Some(1.05)), 2);
        assert_eq!(s(0.85, None), 2, "без ДИ значимость не предполагается");
        assert_eq!(s(1.05, Some(1.3)), 1);
        assert_eq!(s(1.30, Some(1.6)), 0);
        assert_eq!(efficacy_response_gain("ORR", 25.0, "стандарт", &ev()).score, Some(3));
    }

    #[test]
    fn safety_keeps_severity_and_seriousness_apart() {
        assert_eq!(safety(40.0, Some(38.0), None, None, &ev()).score, Some(4));
        assert_eq!(safety(40.0, Some(38.0), Some(20.0), Some(35.0), &ev()).score, Some(2));
        assert_eq!(safety(15.0, None, None, None, &ev()).score, Some(4), "без контроля потолок 4");
        assert_eq!(safety(80.0, None, Some(30.0), None, &ev()).score, Some(0), "не ниже нуля");
    }

    #[test]
    fn ladders_and_fixed_scales() {
        assert_eq!(design(true, Some(true), Some(600), Some(true), &ev()).score, Some(5));
        assert_eq!(design(false, None, Some(40), Some(true), &ev()).score, Some(1));
        assert_eq!(cohort_size(5_000.0, &ev()).score, Some(4));
        assert_eq!(cohort_size(99.0, &ev()).score, Some(0));
        assert_eq!(cagr(-5.0, &ev()).score, Some(0));
        assert_eq!(density_5y(3, &ev()).score, Some(3));
        assert_eq!(density_5y(12, &ev()).score, Some(0));
        assert_eq!(time_gap(-1.0, &ev()).score, Some(5));
        assert_eq!(patent_window(7.0, &ev()).score, Some(5));
        assert_eq!(patent_window(12.0, &ev()).score, Some(3));
        assert_eq!(patent_window(-2.0, &ev()).score, Some(2));
        assert_eq!(patent_window(20.0, &ev()).score, Some(1));
        assert_eq!(umbrella_risk(2, &ev()).score, Some(4));
        assert_eq!(owner_type(OwnerCategory::BigPharma, &ev()).score, Some(1));
        assert_eq!(modality_fit(Modality::Peptide).score, Some(5));
        assert_eq!(modality_fit(Modality::Unspecified).score, None);
        assert_eq!(reg_momentum(false, &[Designation::Orphan], true, &ev()).score, Some(3));
        assert_eq!(differentiation(true, true, true, &ev()).score, Some(5));
        assert_eq!(funding_channel(&[Funding::Vmp], &ev()).score, Some(4));
        assert_eq!(funding_channel(&[], &ev()).score, Some(0));
    }

    #[test]
    fn economics_without_threshold_is_missing_not_zero() {
        let r = economics_hta(IcerStatus::Computed, Some(1e6), 0.0, None, &ev());
        assert_eq!(r.score, None);
        assert_eq!(economics_hta(IcerStatus::Computed, Some(1e6), 3e6, None, &ev()).score, Some(5));
        assert_eq!(economics_hta(IcerStatus::Computed, Some(2.5e6), 2e6, Some(5e8), &ev()).score, Some(1));
        assert_eq!(economics_hta(IcerStatus::NotExtracted, None, 3e6, Some(4e9), &ev()).score, Some(2));
    }
}
