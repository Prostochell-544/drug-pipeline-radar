//! Карточка препарата в формате «Изварино Фарма» (лист «Карточка препарата»).
//!
//! Пункты 7–16 карточки — детерминированный расчёт:
//! * 7) пул пациентов нозологии (молекула) на пике;
//! * 9) доля нашего (лицензионного) дженерика на пике → 10) наши пациенты = 7 × 9;
//! * 11) упаковок на пациента в год → 12) упаковок в год = 10 × 11;
//! * 13) справедливая цена за упаковку → пиковые продажи = 12 × 13;
//! * 15) диапазон пиковых продаж: пессимистичный / базовый / оптимистичный сценарии;
//! * 14в) каналы закупок — доли должны давать 100 %;
//! * 16) жизненный цикл: вывод N лет (линейно до пика) → плато M лет → снижение X %/год.
//!
//! Если карточка импортирована из Excel заказчика, указанные в ней итоги
//! (36 чел., 468 уп., 84 – 164 – 252 млн ₽) сверяются с пересчётом: расхождения
//! и непроверяемые числа возвращаются списком, а не исправляются молча.

use crate::models::DecisionType;
use schemars::JsonSchema;
use serde::{Deserialize, Serialize};

/// Сценарий пиковых продаж; незаданные поля берутся из базового.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema, Default)]
#[serde(deny_unknown_fields)]
pub struct CardScenario {
    /// PESSIMISTIC | BASE | OPTIMISTIC
    pub name: String,
    pub pool_patients: Option<f64>,
    pub share: Option<f64>,
    pub packs_per_patient_year: Option<f64>,
    pub price_rub: Option<f64>,
}

/// Указанные в карточке заказчика итоги — для сверки.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema, Default)]
#[serde(default, deny_unknown_fields)]
pub struct CardStated {
    pub our_patients_peak: Option<f64>,
    pub packs_peak: Option<f64>,
    /// Диапазон пиковых продаж, млн ₽: [пессим., базовый, оптим.].
    pub peak_sales_mln_rub: Option<[f64; 3]>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct CardInput {
    pub molecule: String,
    pub nosology: String,
    pub launch_year_rf: Option<i32>,
    pub patent_expiry_year: Option<i32>,
    /// 7) пул пациентов нозологии (молекула), пик.
    pub pool_patients: f64,
    /// 9) доля нашего дженерика на пике (базовый), 0–1.
    pub share: f64,
    /// 11) упаковок на пациента в год.
    pub packs_per_patient_year: f64,
    /// 13) справедливая цена за упаковку, ₽.
    pub price_rub: f64,
    /// Пессимистичный и оптимистичный сценарии (необязательно).
    #[serde(default)]
    pub scenarios: Vec<CardScenario>,
    /// 14в) каналы закупок: название → доля (сумма = 1).
    #[serde(default)]
    pub channels: Vec<(String, f64)>,
    /// 16) жизненный цикл.
    pub ramp_years: u32,
    pub plateau_years: u32,
    pub decline_rate: f64,
    /// Горизонт кривой продаж, лет (по умолчанию вывод + плато + 5).
    pub horizon_years: Option<u32>,
    /// Порог пиковых продаж для включения в разработку, ₽ (допущение компании).
    pub min_peak_sales_rub: f64,
    #[serde(default)]
    pub stated: CardStated,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
pub struct CardScenarioResult {
    pub name: String,
    pub pool_patients: f64,
    pub share: f64,
    pub our_patients: f64,
    pub packs_per_year: f64,
    pub price_rub: f64,
    pub peak_sales_rub: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
pub struct LifecycleYear {
    /// Год от старта продаж (1 = первый год).
    pub year_index: u32,
    /// Календарный год, если известен год запуска.
    pub year: Option<i32>,
    pub phase: String,
    pub sales_rub: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
pub struct CardCheck {
    /// OK | MISMATCH | NOT_REPRODUCIBLE | WARNING
    pub status: String,
    pub item: String,
    pub message: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, JsonSchema)]
pub struct CardReport {
    pub molecule: String,
    pub nosology: String,
    pub scenarios: Vec<CardScenarioResult>,
    pub lifecycle: Vec<LifecycleYear>,
    pub lifecycle_total_rub: f64,
    /// Пиковые продажи базового сценария по каналам закупок, ₽.
    pub channels_peak_rub: Vec<(String, f64)>,
    pub decision: DecisionType,
    pub decision_reason: String,
    pub checks: Vec<CardCheck>,
}

fn scenario(input: &CardInput, s: &CardScenario) -> CardScenarioResult {
    let pool = s.pool_patients.unwrap_or(input.pool_patients);
    let share = s.share.unwrap_or(input.share);
    let packs = s.packs_per_patient_year.unwrap_or(input.packs_per_patient_year);
    let price = s.price_rub.unwrap_or(input.price_rub);
    let our = pool * share;
    CardScenarioResult {
        name: s.name.clone(),
        pool_patients: pool,
        share,
        our_patients: our,
        packs_per_year: our * packs,
        price_rub: price,
        peak_sales_rub: our * packs * price,
    }
}

/// Кривая жизненного цикла: линейный вывод до пика, плато, затем снижение с постоянным темпом.
pub fn lifecycle(peak: f64, ramp: u32, plateau: u32, decline: f64, horizon: u32, launch: Option<i32>) -> Vec<LifecycleYear> {
    let mut out = Vec::new();
    let mut last = peak;
    for i in 1..=horizon {
        let (phase, v) = if i <= ramp {
            ("вывод", peak * i as f64 / ramp as f64)
        } else if i <= ramp + plateau {
            ("плато", peak)
        } else {
            last *= 1.0 - decline;
            ("снижение", last)
        };
        if i <= ramp + plateau {
            last = v;
        }
        out.push(LifecycleYear { year_index: i, year: launch.map(|y| y + i as i32 - 1), phase: phase.into(), sales_rub: v });
    }
    out
}

fn close(a: f64, b: f64, rel: f64) -> bool {
    (a - b).abs() <= b.abs().max(1.0) * rel
}

/// Расчёт карточки и сверка с указанными в ней итогами.
pub fn compute(input: &CardInput) -> CardReport {
    let mut checks = Vec::new();
    let mut push = |status: &str, item: &str, message: String| checks.push(CardCheck { status: status.into(), item: item.into(), message });

    for (name, v) in [("9) доля", input.share), ("16) снижение", input.decline_rate)] {
        if !(0.0..=1.0).contains(&v) {
            push("WARNING", name, format!("значение {v} вне 0–1"));
        }
    }
    let base_s = CardScenario { name: "BASE".into(), ..Default::default() };
    let base = scenario(input, &base_s);
    let mut scenarios: Vec<CardScenarioResult> = Vec::new();
    for name in ["PESSIMISTIC", "BASE", "OPTIMISTIC"] {
        if name == "BASE" {
            scenarios.push(base.clone());
        } else if let Some(s) = input.scenarios.iter().find(|s| s.name == name) {
            scenarios.push(scenario(input, s));
        }
    }

    // Сверка указанных в карточке итогов.
    let st = &input.stated;
    if let Some(v) = st.our_patients_peak {
        if close(base.our_patients, v, 0.01) {
            push("OK", "10) наши пациенты", format!("{} × {:.0}% = {:.1} — совпадает с карточкой ({v})", input.pool_patients, input.share * 100.0, base.our_patients));
        } else {
            push("MISMATCH", "10) наши пациенты", format!("пересчёт {:.1} ≠ в карточке {v}", base.our_patients));
        }
    }
    if let Some(v) = st.packs_peak {
        if close(base.packs_per_year, v, 0.01) {
            push("OK", "12) упаковок в год", format!("{:.1} × {} = {:.0} — совпадает с карточкой ({v})", base.our_patients, input.packs_per_patient_year, base.packs_per_year));
        } else {
            push("MISMATCH", "12) упаковок в год", format!("пересчёт {:.0} ≠ в карточке {v}", base.packs_per_year));
        }
    }
    if let Some([pess, b, opt]) = st.peak_sales_mln_rub {
        let calc = base.peak_sales_rub / 1e6;
        if close(calc, b, 0.01) {
            push("OK", "15) пиковые продажи, базовый", format!("{:.0} уп. × {:.0} ₽ = {calc:.1} млн ₽ — совпадает с карточкой ({b})", base.packs_per_year, input.price_rub));
        } else {
            push("MISMATCH", "15) пиковые продажи, базовый", format!("пересчёт {calc:.1} млн ₽ ≠ в карточке {b}"));
        }
        for (name, stated) in [("PESSIMISTIC", pess), ("OPTIMISTIC", opt)] {
            match scenarios.iter().find(|s| s.name == name) {
                Some(s) if close(s.peak_sales_rub / 1e6, stated, 0.02) => push("OK", "15) диапазон", format!("{name}: {:.1} млн ₽ — совпадает ({stated})", s.peak_sales_rub / 1e6)),
                Some(s) => push("MISMATCH", "15) диапазон", format!("{name}: пересчёт {:.1} млн ₽ ≠ в карточке {stated}", s.peak_sales_rub / 1e6)),
                None => push("NOT_REPRODUCIBLE", "15) диапазон",
                    format!("{name} = {stated} млн ₽ ({:+.0}% к базовому): входы сценария в карточке не указаны — число нельзя проверить", (stated / b - 1.0) * 100.0)),
            }
        }
    }
    if !input.channels.is_empty() {
        let sum: f64 = input.channels.iter().map(|c| c.1).sum();
        if close(sum, 1.0, 0.001) {
            push("OK", "14в) каналы закупок", "доли каналов дают 100 %".into());
        } else {
            push("MISMATCH", "14в) каналы закупок", format!("сумма долей {:.0} % ≠ 100 %", sum * 100.0));
        }
    }
    match (input.launch_year_rf, input.patent_expiry_year) {
        (Some(l), Some(p)) if l < p => push("WARNING", "патент", format!("старт продаж {l} раньше окончания патента {p}: нужна лицензия или выход после {p}")),
        (Some(l), Some(p)) if l == p => push("WARNING", "патент", format!("старт продаж в год окончания патента ({p}): уточнить дату истечения и SPC")),
        (Some(_), Some(_)) => push("OK", "патент", "старт продаж после окончания патента".into()),
        _ => push("WARNING", "патент", "год запуска или окончания патента не указан".into()),
    }

    let horizon = input.horizon_years.unwrap_or(input.ramp_years + input.plateau_years + 5);
    let lc = lifecycle(base.peak_sales_rub, input.ramp_years.max(1), input.plateau_years, input.decline_rate, horizon, input.launch_year_rf);
    let total: f64 = lc.iter().map(|y| y.sales_rub).sum();
    let channels_peak_rub = input.channels.iter().map(|(n, s)| (n.clone(), base.peak_sales_rub * s)).collect();

    let (decision, decision_reason) = if base.peak_sales_rub >= input.min_peak_sales_rub {
        (DecisionType::License, format!("пиковые продажи {:.0} млн ₽ ≥ порога {:.0} млн ₽", base.peak_sales_rub / 1e6, input.min_peak_sales_rub / 1e6))
    } else if base.peak_sales_rub >= input.min_peak_sales_rub * 0.5 {
        (DecisionType::Watch, format!("пиковые продажи {:.0} млн ₽ ниже порога {:.0} млн ₽: не включать сейчас, наблюдать", base.peak_sales_rub / 1e6, input.min_peak_sales_rub / 1e6))
    } else {
        (DecisionType::Deprioritize, format!("пиковые продажи {:.0} млн ₽ < 50 % порога {:.0} млн ₽: не включать", base.peak_sales_rub / 1e6, input.min_peak_sales_rub / 1e6))
    };
    CardReport {
        molecule: input.molecule.clone(),
        nosology: input.nosology.clone(),
        scenarios,
        lifecycle: lc,
        lifecycle_total_rub: total,
        channels_peak_rub,
        decision,
        decision_reason,
        checks,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Тестовый набор заказчика: «Карточка препарата Пример.xlsx» (ралинепаг, ЛАГ).
    fn ralinepag() -> CardInput {
        CardInput {
            molecule: "ralinepag".into(),
            nosology: "Лёгочная артериальная гипертензия".into(),
            launch_year_rf: Some(2029),
            patent_expiry_year: Some(2029),
            pool_patients: 120.0,
            share: 0.30,
            packs_per_patient_year: 13.0,
            price_rub: 350_000.0,
            scenarios: vec![],
            channels: vec![("Федеральная льгота".into(), 0.5), ("Региональная льгота".into(), 0.25), ("Больница".into(), 0.10), ("Круг добра".into(), 0.15)],
            ramp_years: 4,
            plateau_years: 5,
            decline_rate: 0.06,
            horizon_years: Some(14),
            min_peak_sales_rub: 300_000_000.0,
            stated: CardStated { our_patients_peak: Some(36.0), packs_peak: Some(468.0), peak_sales_mln_rub: Some([84.0, 164.0, 252.0]) },
        }
    }

    #[test]
    fn reproduces_customer_card_arithmetic() {
        let r = compute(&ralinepag());
        let b = r.scenarios.iter().find(|s| s.name == "BASE").unwrap();
        assert!((b.our_patients - 36.0).abs() < 1e-9);
        assert!((b.packs_per_year - 468.0).abs() < 1e-9);
        assert!((b.peak_sales_rub - 163_800_000.0).abs() < 1e-3);
        let st = |item: &str| r.checks.iter().filter(|c| c.item.starts_with(item)).map(|c| c.status.clone()).collect::<Vec<_>>();
        assert_eq!(st("10)"), vec!["OK"]);
        assert_eq!(st("12)"), vec!["OK"]);
        assert_eq!(st("15) пиковые"), vec!["OK"]);
        // Пессимистичный и оптимистичный сценарии в карточке без входов — помечены, а не подогнаны.
        assert_eq!(st("15) диапазон"), vec!["NOT_REPRODUCIBLE", "NOT_REPRODUCIBLE"]);
        assert_eq!(st("14в)"), vec!["OK"]);
        assert_eq!(st("патент"), vec!["WARNING"]); // старт продаж в год окончания патента
        // 164 млн ₽ < 300 млн ₽, но ≥ 50 % порога — «не включать сейчас», как и вывод карточки.
        assert_eq!(r.decision, DecisionType::Watch);
    }

    #[test]
    fn lifecycle_ramp_plateau_decline() {
        let lc = lifecycle(100.0, 4, 5, 0.06, 11, Some(2029));
        assert_eq!(lc[0].sales_rub, 25.0);
        assert_eq!(lc[3].sales_rub, 100.0);
        assert_eq!(lc[8].sales_rub, 100.0);
        assert!((lc[9].sales_rub - 94.0).abs() < 1e-9);
        assert!((lc[10].sales_rub - 88.36).abs() < 1e-9);
        assert_eq!(lc[0].year, Some(2029));
        assert_eq!(lc[0].phase, "вывод");
        assert_eq!(lc[9].phase, "снижение");
    }

    #[test]
    fn mismatch_and_channel_sum_are_reported() {
        let mut c = ralinepag();
        c.stated.packs_peak = Some(500.0);
        c.channels[0].1 = 0.6;
        let r = compute(&c);
        assert!(r.checks.iter().any(|x| x.item.starts_with("12)") && x.status == "MISMATCH"));
        assert!(r.checks.iter().any(|x| x.item.starts_with("14в)") && x.status == "MISMATCH"));
    }

    #[test]
    fn explicit_scenarios_are_checked() {
        let mut c = ralinepag();
        c.scenarios = vec![
            CardScenario { name: "PESSIMISTIC".into(), share: Some(0.154), ..Default::default() },
            CardScenario { name: "OPTIMISTIC".into(), share: Some(0.4615), ..Default::default() },
        ];
        let r = compute(&c);
        assert_eq!(r.checks.iter().filter(|x| x.item == "15) диапазон" && x.status == "OK").count(), 2);
    }
}
