//! Фармакоэкономическое ядро (5 кейсов методички по РПЖ).
//!
//! 1. Воронка когорты `base → tested → mutation → eligible → started` и CAGR стартов
//!    (`None` при нулевой базе или горизонте < 1 года).
//! 2. Помесячные когорты: стартовавшие в месяце `m` получают цикл `k` с долей
//!    `retention[k]`; цикл попадает в бюджет того календарного года, на который
//!    приходится (начавшие в июле — только июль–декабрь первого года).
//! 3. Два контура раздельно: бюджет плательщика РФ (цена × циклы + тариф ОМС/ВМП
//!    за цикл, если задан) и выручка «Изварино Фарма» (чистая цена × циклы).
//!    Контуры никогда не складываются.
//! 4. CER = затраты / эффект, ICER = ΔC / ΔE; при ΔE = 0 ICER не считается,
//!    показывается только разность затрат. Порог — сценарно 3 × ВВП на душу.
//! 5. Пороги чувствительности цены, доли назначений и года запуска, при которых
//!    меняется рекомендация.
//!
//! Вся арифметика детерминирована; входы — строка таблицы `assumptions`
//! (`data_kind = ESTIMATED`, `source_note`) с переопределениями из CLI/UI.

use crate::contract::{FunnelStep, IcerStatus, PeResult, SensitivityRow, SimulateInputs, SimulateReport, Totals, YearRow, CONTRACT_VERSION};
use crate::models::{CountUnit, DataKind, DecisionType};
use rusqlite::{Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use thiserror::Error;

/// Сколько месячных циклов максимум учитывать у одного пациента.
pub const MAX_CYCLES: usize = 120;

#[derive(Debug, Error)]
pub enum PeError {
    #[error("сценарий {0:?} не найден в таблице assumptions")]
    ScenarioNotFound(String),
    #[error("сценарий {scenario}: не задано {field} — расчёт без него невозможен (0 не подставляется)")]
    Missing { scenario: String, field: &'static str },
    #[error("параметр {field} = {value}: {why}")]
    Bad { field: &'static str, value: f64, why: &'static str },
    #[error("assumptions.extra_json: {0}")]
    Extra(String),
    #[error(transparent)]
    Sql(#[from] rusqlite::Error),
}

/// Входы сравнения стратегий для CER/ICER (на одного пациента за общий горизонт).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
pub struct PeInputs {
    pub cost_new_rub: Option<f64>,
    pub cost_cmp_rub: Option<f64>,
    pub effect_new: Option<f64>,
    pub effect_cmp: Option<f64>,
    pub effect_unit: Option<String>,
}

/// Дополнительные параметры сценария (`assumptions.extra_json`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct ScenarioExtra {
    /// Доля назначений продукта компании среди начавших терапию, 0–1.
    pub share: Option<f64>,
    /// Первый год окна планирования (по умолчанию — год запуска).
    pub plan_start_year: Option<i32>,
    pub horizon_years: Option<u32>,
    /// Ежегодный прирост базовой популяции (0.02 = +2 %/год).
    pub base_growth_rate: Option<f64>,
    /// Медиана длительности терапии, мес. — экспоненциальное удержание, если нет cycle_retention_json.
    pub median_duration_months: Option<f64>,
    /// Максимум циклов на пациента.
    pub max_cycles: Option<usize>,
    /// Тариф ОМС/ВМП на цикл, ₽ (контур плательщика; без двойного учёта лекарства).
    pub oms_tariff_per_cycle_rub: Option<f64>,
    /// Упаковок на цикл (для перевода циклов в упаковки в отчёте).
    pub packs_per_cycle: Option<f64>,
    pub pe: Option<PeInputs>,
    /// Порог готовности платить, ₽ (сценарно 3 × ВВП на душу).
    pub wtp_threshold_rub: Option<f64>,
    /// Минимальная суммарная выручка компании за окно для «зелёной» рекомендации, ₽.
    pub min_revenue_rub: Option<f64>,
    /// Рекомендация при достаточной выручке (DEVELOP / LICENSE / MANUFACTURE).
    pub viable_decision: Option<DecisionType>,
}

/// Полный набор входов расчёта (после переопределений).
#[derive(Debug, Clone, PartialEq)]
pub struct PeParams {
    pub scenario_id: String,
    pub cohort_name: String,
    pub base_patients: f64,
    pub base_kind: DataKind,
    pub test_rate: Option<f64>,
    pub mutation_rate: Option<f64>,
    pub eligibility_rate: Option<f64>,
    /// Доступ к терапии (доля подходящих, начинающих лечение).
    pub start_rate: Option<f64>,
    pub share: f64,
    pub price_rub: f64,
    pub net_price_rub: Option<f64>,
    pub launch_year: i32,
    pub plan_start_year: i32,
    pub horizon_years: u32,
    pub base_growth_rate: f64,
    /// Доля продолжающих лечение в цикле k (retention[0] — первый месяц).
    pub retention: Vec<f64>,
    pub oms_tariff_per_cycle_rub: Option<f64>,
    pub pe: Option<PeInputs>,
    pub wtp_threshold_rub: f64,
    pub min_revenue_rub: f64,
    pub viable_decision: DecisionType,
    pub assumptions_source: String,
}

impl PeParams {
    fn check(&self) -> Result<(), PeError> {
        let rate = |field: &'static str, v: Option<f64>| -> Result<(), PeError> {
            match v {
                Some(x) if !(0.0..=1.0).contains(&x) || !x.is_finite() => Err(PeError::Bad { field, value: x, why: "ожидается доля 0–1" }),
                _ => Ok(()),
            }
        };
        rate("test_rate", self.test_rate)?;
        rate("mutation_rate", self.mutation_rate)?;
        rate("eligibility_rate", self.eligibility_rate)?;
        rate("start_rate", self.start_rate)?;
        rate("share", Some(self.share))?;
        for (field, v) in [("base_patients", self.base_patients), ("price_rub", self.price_rub), ("min_revenue_rub", self.min_revenue_rub)] {
            if !v.is_finite() || v < 0.0 {
                return Err(PeError::Bad { field, value: v, why: "ожидается число ≥ 0" });
            }
        }
        if self.horizon_years == 0 {
            return Err(PeError::Bad { field: "horizon_years", value: 0.0, why: "горизонт ≥ 1 года" });
        }
        if self.retention.iter().any(|r| !(0.0..=1.0).contains(r)) {
            return Err(PeError::Bad { field: "cycle_retention", value: f64::NAN, why: "доли удержания 0–1" });
        }
        Ok(())
    }

    fn net_price(&self) -> f64 {
        self.net_price_rub.unwrap_or(self.price_rub)
    }
}

/// Экспоненциальное удержание с медианой `median` месяцев: доля на цикле k = 0.5^(k/median).
pub fn exponential_retention(median: f64, max_cycles: usize) -> Vec<f64> {
    (0..max_cycles).map(|k| 0.5_f64.powf(k as f64 / median)).collect()
}

/// Начавшие терапию за год из базы (без календарной разбивки).
fn annual_starts(p: &PeParams, base: f64) -> f64 {
    let r = |x: Option<f64>| x.unwrap_or(1.0);
    base * r(p.test_rate) * r(p.mutation_rate) * r(p.eligibility_rate) * r(p.start_rate) * p.share
}

fn funnel(p: &PeParams) -> (Vec<FunnelStep>, Vec<String>) {
    let mut steps = vec![FunnelStep { step: "BASE_PATIENTS".into(), rate: None, patients: p.base_patients, unit: CountUnit::Patients, data_kind: p.base_kind }];
    let mut warnings = Vec::new();
    let mut n = p.base_patients;
    for (code, rate) in [("TESTED", p.test_rate), ("MUTATION_POSITIVE", p.mutation_rate), ("ELIGIBLE", p.eligibility_rate)] {
        match rate {
            Some(r) => {
                n *= r;
                steps.push(FunnelStep { step: code.into(), rate: Some(r), patients: n, unit: CountUnit::Patients, data_kind: DataKind::Estimated });
            }
            None => warnings.push(format!("шаг воронки {code} не задан в сценарии — не применяется (доля 1, не 0)")),
        }
    }
    let start = p.start_rate.unwrap_or(1.0) * p.share;
    n *= start;
    steps.push(FunnelStep { step: "STARTED".into(), rate: Some(start), patients: n, unit: CountUnit::Patients, data_kind: DataKind::Estimated });
    if p.start_rate.is_none() {
        warnings.push("доступ к терапии (start_rate) не задан — STARTED = ELIGIBLE × доля назначений".into());
    }
    (steps, warnings)
}

/// Помесячный расчёт по календарным годам окна планирования.
pub fn yearly(p: &PeParams) -> Vec<YearRow> {
    let first = p.plan_start_year;
    let n_years = p.horizon_years as usize;
    let mut pm = vec![0.0_f64; n_years];
    let mut starts = vec![0.0_f64; n_years];
    for (yi, year_starts) in starts.iter_mut().enumerate() {
        let year = first + yi as i32;
        if year < p.launch_year {
            continue;
        }
        let base = p.base_patients * (1.0 + p.base_growth_rate).powi(year - first);
        let monthly = annual_starts(p, base) / 12.0;
        *year_starts = monthly * 12.0;
        for m in 0..12usize {
            for (k, r) in p.retention.iter().enumerate() {
                let target = yi + (m + k) / 12; // календарный год цикла
                if target >= n_years {
                    break; // за горизонтом: не попадает ни в один год окна
                }
                pm[target] += monthly * r;
            }
        }
    }
    let net = p.net_price();
    let tariff = p.oms_tariff_per_cycle_rub.unwrap_or(0.0);
    (0..n_years)
        .map(|i| YearRow {
            year: first + i as i32,
            starts: starts[i],
            patient_months: pm[i],
            payer_budget_rub: pm[i] * (p.price_rub + tariff),
            company_revenue_rub: pm[i] * net,
        })
        .collect()
}

fn cagr(years: &[YearRow]) -> Option<f64> {
    let active: Vec<&YearRow> = years.iter().filter(|y| y.starts > 0.0).collect();
    let (first, last) = (active.first()?, active.last()?);
    let t = (last.year - first.year) as f64;
    if first.starts <= 0.0 || t < 1.0 {
        return None;
    }
    Some((last.starts / first.starts).powf(1.0 / t) - 1.0)
}

/// CER/ICER на одного пациента. При ΔE = 0 ICER не вычисляется.
pub fn pharmacoeconomics(pe: &PeInputs, threshold: f64) -> PeResult {
    let cer = match (pe.cost_new_rub, pe.effect_new) {
        (Some(c), Some(e)) if e > 0.0 => Some(c / e),
        _ => None,
    };
    let (icer, status) = match (pe.cost_new_rub, pe.cost_cmp_rub, pe.effect_new, pe.effect_cmp) {
        (Some(cn), Some(cc), Some(en), Some(ec)) => {
            let (dc, de) = (cn - cc, en - ec);
            if de == 0.0 {
                (None, IcerStatus::EffectDiffZero)
            } else if de > 0.0 && dc <= 0.0 {
                (None, IcerStatus::Dominant)
            } else if de < 0.0 && dc >= 0.0 {
                (None, IcerStatus::Dominated)
            } else {
                (Some(dc / de), IcerStatus::Computed)
            }
        }
        _ => (None, IcerStatus::NotExtracted),
    };
    PeResult {
        cost_new_rub: pe.cost_new_rub,
        cost_cmp_rub: pe.cost_cmp_rub,
        effect_new: pe.effect_new,
        effect_cmp: pe.effect_cmp,
        effect_unit: pe.effect_unit.clone(),
        cer,
        icer,
        icer_status: status,
        threshold_rub: threshold,
        below_threshold: icer.map(|i| i <= threshold),
    }
}

/// Рекомендация по выручке за окно и результату ФЭ-анализа.
fn decide(p: &PeParams, revenue: f64, pe: Option<&PeResult>) -> (DecisionType, String) {
    if let Some(pe) = pe {
        match pe.icer_status {
            IcerStatus::Dominated => return (DecisionType::Watch, "новая схема дороже и не эффективнее (доминируема)".into()),
            IcerStatus::Computed if pe.below_threshold == Some(false) => {
                return (DecisionType::Watch, format!("ICER {:.0} ₽ выше порога {:.0} ₽", pe.icer.unwrap_or_default(), pe.threshold_rub));
            }
            _ => {}
        }
    }
    if revenue >= p.min_revenue_rub {
        (p.viable_decision, format!("выручка за окно {:.1} млн ₽ ≥ порога {:.1} млн ₽", revenue / 1e6, p.min_revenue_rub / 1e6))
    } else if revenue >= p.min_revenue_rub * 0.25 {
        (DecisionType::Watch, format!("выручка {:.1} млн ₽ ниже порога {:.1} млн ₽", revenue / 1e6, p.min_revenue_rub / 1e6))
    } else {
        (DecisionType::Deprioritize, format!("выручка {:.1} млн ₽ < 25 % порога", revenue / 1e6))
    }
}

fn revenue_total(p: &PeParams) -> f64 {
    yearly(p).iter().map(|y| y.company_revenue_rub).sum()
}

fn sensitivity(p: &PeParams, pe: Option<&PeResult>) -> Vec<SensitivityRow> {
    let revenue = revenue_total(p);
    let (current, _) = decide(p, revenue, pe);
    let mut rows = Vec::new();
    let below = |x: f64| decide(p, x, pe).0;
    // Выручка линейна по чистой цене и по доле назначений → порог считается точно.
    let net = p.net_price();
    let price_threshold = (revenue > 0.0 && net > 0.0).then(|| p.price_rub * p.min_revenue_rub / revenue);
    rows.push(SensitivityRow {
        parameter: "PRICE_RUB".into(),
        current: p.price_rub,
        threshold: price_threshold,
        decision_below: below(p.min_revenue_rub * 0.999),
        decision_above: p.viable_decision,
        note: Some(if p.net_price_rub.is_some() {
            "чистая цена меняется пропорционально цене плательщика".into()
        } else {
            "чистая цена = цене плательщика".into()
        }),
    });
    let share_threshold = (revenue > 0.0).then(|| p.share * p.min_revenue_rub / revenue).filter(|s| *s <= 1.0);
    rows.push(SensitivityRow {
        parameter: "SHARE".into(),
        current: p.share,
        threshold: share_threshold,
        decision_below: below(p.min_revenue_rub * 0.999),
        decision_above: p.viable_decision,
        note: share_threshold.is_none().then(|| "даже при доле 100 % порог выручки не достигается".into()),
    });
    // Год запуска: перебор внутри окна планирования.
    let last = p.plan_start_year + p.horizon_years as i32 - 1;
    let mut threshold_year = None;
    let mut prev = None;
    for y in p.plan_start_year..=last {
        let mut q = p.clone();
        q.launch_year = y;
        let d = decide(&q, revenue_total(&q), pe).0;
        if let Some(pd) = prev {
            if pd != d && threshold_year.is_none() {
                threshold_year = Some(y as f64);
            }
        }
        prev = Some(d);
    }
    rows.push(SensitivityRow {
        parameter: "LAUNCH_YEAR".into(),
        current: p.launch_year as f64,
        threshold: threshold_year,
        decision_below: if threshold_year.is_some() { p.viable_decision } else { current },
        decision_above: if let Some(t) = threshold_year {
            let mut q = p.clone();
            q.launch_year = t as i32;
            decide(&q, revenue_total(&q), pe).0
        } else {
            current
        },
        note: Some(format!("запуск с этого года и позже меняет рекомендацию; окно {}–{last}", p.plan_start_year)),
    });
    rows
}

/// Полный расчёт сценария.
pub fn simulate(p: &PeParams) -> Result<SimulateReport, PeError> {
    p.check()?;
    let (funnel, mut warnings) = funnel(p);
    let years = yearly(p);
    let payer: f64 = years.iter().map(|y| y.payer_budget_rub).sum();
    let revenue: f64 = years.iter().map(|y| y.company_revenue_rub).sum();
    let ltv = p.retention.iter().sum::<f64>() * p.net_price();
    let pe = p.pe.as_ref().map(|x| pharmacoeconomics(x, p.wtp_threshold_rub));
    if pe.is_none() {
        warnings.push("CER/ICER: входы сравнения стратегий в сценарии не заданы".into());
    }
    if p.launch_year < p.plan_start_year || p.launch_year >= p.plan_start_year + p.horizon_years as i32 {
        warnings.push(format!("год запуска {} вне окна {}–{}: выручки в окне нет", p.launch_year, p.plan_start_year, p.plan_start_year + p.horizon_years as i32 - 1));
    }
    let (decision, why) = decide(p, revenue, pe.as_ref());
    warnings.push(format!("рекомендация: {decision} — {why}"));
    warnings.push("все входы сценария — ESTIMATED (допущения), кроме базы, если она помечена OBSERVED".into());
    Ok(SimulateReport {
        contract_version: CONTRACT_VERSION,
        scenario_id: p.scenario_id.clone(),
        cohort_name: p.cohort_name.clone(),
        inputs: SimulateInputs {
            price_rub: p.price_rub,
            net_price_rub: p.net_price_rub,
            share: p.share,
            launch_year: p.launch_year,
            horizon_years: p.horizon_years,
            assumptions_source: p.assumptions_source.clone(),
        },
        funnel,
        cagr: cagr(&years),
        totals: Totals { payer_budget_rub: payer, company_revenue_rub: revenue, company_ltv_rub: ltv },
        years,
        sensitivity: sensitivity(p, pe.as_ref()),
        pharmacoeconomics: pe,
        decision,
        warnings,
    })
}

/// Переопределения из CLI/UI.
#[derive(Debug, Clone, Default)]
pub struct Overrides {
    pub price_rub: Option<f64>,
    pub share: Option<f64>,
    pub launch_year: Option<i32>,
    pub horizon_years: Option<u32>,
}

/// Загружает сценарий из `assumptions` (первая строка с данным `scenario_id`).
pub fn load_params(conn: &Connection, scenario: &str, ov: &Overrides) -> Result<PeParams, PeError> {
    type Row = (String, Option<f64>, Option<String>, String, Option<f64>, Option<f64>, Option<f64>, Option<f64>, Option<f64>, Option<f64>, Option<i64>, Option<String>, Option<String>, String);
    let row: Option<Row> = conn
        .query_row(
            "SELECT cohort_name, base_patients, base_patients_unit, data_kind, test_rate, mutation_rate, eligibility_rate,
                    start_rate, price_rub, net_price_rub, launch_year, cycle_retention_json, extra_json, source_note
             FROM assumptions WHERE scenario_id = ?1 ORDER BY cohort_name LIMIT 1",
            [scenario],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?, r.get(5)?, r.get(6)?, r.get(7)?, r.get(8)?, r.get(9)?, r.get(10)?, r.get(11)?, r.get(12)?, r.get(13)?)),
        )
        .optional()?;
    let (cohort, base, unit, kind, test, mutation, elig, start, price, net, launch, retention_json, extra_json, note) =
        row.ok_or_else(|| PeError::ScenarioNotFound(scenario.into()))?;
    let missing = |field| PeError::Missing { scenario: scenario.into(), field };
    let extra: ScenarioExtra = match extra_json {
        Some(s) => serde_json::from_str(&s).map_err(|e| PeError::Extra(e.to_string()))?,
        None => ScenarioExtra::default(),
    };
    if unit.as_deref() == Some("TUMORS") {
        return Err(PeError::Bad { field: "base_patients_unit", value: f64::NAN, why: "база в опухолях (ЗНО): воронка считается в пациентах" });
    }
    let launch_year = ov.launch_year.or(launch.map(|y| y as i32)).ok_or_else(|| missing("launch_year"))?;
    let retention = match retention_json {
        Some(s) => serde_json::from_str::<Vec<f64>>(&s).map_err(|e| PeError::Extra(format!("cycle_retention_json: {e}")))?,
        None => match extra.median_duration_months {
            Some(m) if m > 0.0 => exponential_retention(m, extra.max_cycles.unwrap_or(36).min(MAX_CYCLES)),
            _ => return Err(missing("cycle_retention_json или median_duration_months")),
        },
    };
    let db_price = price;
    let price = ov.price_rub.or(db_price).ok_or_else(|| missing("price_rub"))?;
    // Чистая цена меняется вместе с ценой плательщика в той же пропорции.
    let net_price = match (net, ov.price_rub, db_price) {
        (Some(n), Some(new), Some(old)) if old > 0.0 => Some(n * new / old),
        (n, _, _) => n,
    };
    Ok(PeParams {
        scenario_id: scenario.into(),
        cohort_name: cohort,
        base_patients: base.ok_or_else(|| missing("base_patients"))?,
        base_kind: kind.parse().unwrap_or(DataKind::Estimated),
        test_rate: test,
        mutation_rate: mutation,
        eligibility_rate: elig,
        start_rate: start,
        share: ov.share.or(extra.share).ok_or_else(|| missing("share (extra_json.share)"))?,
        price_rub: price,
        net_price_rub: net_price,
        launch_year,
        plan_start_year: extra.plan_start_year.unwrap_or(launch_year),
        horizon_years: ov.horizon_years.or(extra.horizon_years).unwrap_or(10),
        base_growth_rate: extra.base_growth_rate.unwrap_or(0.0),
        retention,
        oms_tariff_per_cycle_rub: extra.oms_tariff_per_cycle_rub,
        pe: extra.pe,
        wtp_threshold_rub: extra.wtp_threshold_rub.ok_or_else(|| missing("wtp_threshold_rub (extra_json)"))?,
        min_revenue_rub: extra.min_revenue_rub.ok_or_else(|| missing("min_revenue_rub (extra_json)"))?,
        viable_decision: extra.viable_decision.unwrap_or(DecisionType::License),
        assumptions_source: format!("assumptions.scenario_id = {scenario}: {note}"),
    })
}

/// Список сценариев из `assumptions` (для UI).
pub fn list_scenarios(conn: &Connection) -> Result<Vec<(String, String)>, PeError> {
    let mut stmt = conn.prepare("SELECT scenario_id, cohort_name FROM assumptions ORDER BY scenario_id")?;
    let rows = stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<Result<_, _>>()?;
    Ok(rows)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Учебный пример презентации: 1000 пациентов, 60 % доступ, 20 % назначений,
    /// 6 месяцев по 1 упаковке, 40 000 ₽ → 720 упаковок и 28,8 млн ₽ в установившемся году.
    fn case_example() -> PeParams {
        PeParams {
            scenario_id: "CASE".into(),
            cohort_name: "учебный пример".into(),
            base_patients: 1000.0,
            base_kind: DataKind::Estimated,
            test_rate: None,
            mutation_rate: None,
            eligibility_rate: None,
            start_rate: Some(0.6),
            share: 0.2,
            price_rub: 40_000.0,
            net_price_rub: None,
            launch_year: 2027,
            plan_start_year: 2027,
            horizon_years: 3,
            base_growth_rate: 0.0,
            retention: vec![1.0; 6],
            oms_tariff_per_cycle_rub: None,
            pe: None,
            wtp_threshold_rub: 4_000_000.0,
            min_revenue_rub: 50_000_000.0,
            viable_decision: DecisionType::Manufacture,
            assumptions_source: "test".into(),
        }
    }

    #[test]
    fn steady_state_matches_presentation_example() {
        let r = simulate(&case_example()).unwrap();
        assert!((r.funnel.last().unwrap().patients - 120.0).abs() < 1e-9);
        // Второй год — установившийся режим: 120 стартов × 6 циклов = 720 упаковок.
        assert!((r.years[1].patient_months - 720.0).abs() < 1e-9);
        assert!((r.years[1].company_revenue_rub - 28_800_000.0).abs() < 1e-6);
    }

    #[test]
    fn calendar_truncation_first_year() {
        // Старты 10/мес; начавшие в августе–декабре недополучают циклы в первом году:
        // 7 месяцев × 6 + 5 + 4 + 3 + 2 + 1 = 57 «месяцев на старт» × 10 = 570.
        let r = simulate(&case_example()).unwrap();
        assert!((r.years[0].patient_months - 570.0).abs() < 1e-9);
        // Перенос в следующий год: 720 − 570 = 150 циклов прошлогодних стартов.
        let total: f64 = r.years.iter().map(|y| y.patient_months).sum();
        assert!((total - (570.0 + 720.0 + 720.0)).abs() < 1e-9);
    }

    #[test]
    fn payer_and_company_contours_are_separate() {
        let mut p = case_example();
        p.net_price_rub = Some(30_000.0);
        p.oms_tariff_per_cycle_rub = Some(5_000.0);
        let r = simulate(&p).unwrap();
        let y = &r.years[1];
        assert!((y.payer_budget_rub - 720.0 * 45_000.0).abs() < 1e-6);
        assert!((y.company_revenue_rub - 720.0 * 30_000.0).abs() < 1e-6);
        assert!((r.totals.company_ltv_rub - 6.0 * 30_000.0).abs() < 1e-9);
        assert!(r.problems().is_empty(), "{:?}", r.problems());
    }

    #[test]
    fn launch_inside_window_shifts_revenue() {
        let mut p = case_example();
        p.launch_year = 2028;
        let r = simulate(&p).unwrap();
        assert_eq!(r.years[0].starts, 0.0);
        assert_eq!(r.years[0].company_revenue_rub, 0.0);
        assert!((r.years[1].patient_months - 570.0).abs() < 1e-9);
    }

    #[test]
    fn cagr_none_for_single_year_and_zero_base() {
        let mut p = case_example();
        p.horizon_years = 1;
        assert_eq!(simulate(&p).unwrap().cagr, None);
        p.horizon_years = 3;
        p.base_patients = 0.0;
        assert_eq!(simulate(&p).unwrap().cagr, None);
        let mut g = case_example();
        g.base_growth_rate = 0.05;
        assert!((simulate(&g).unwrap().cagr.unwrap() - 0.05).abs() < 1e-12);
    }

    #[test]
    fn icer_edge_cases() {
        let base = PeInputs { cost_new_rub: Some(1_800_000.0), cost_cmp_rub: Some(1_200_000.0), effect_new: Some(1.8), effect_cmp: Some(1.4), effect_unit: Some("QALY".into()) };
        // Эталон листа «Пример ФЭ»: ICUR = 600 000 / 0,4 = 1 500 000 ₽ за QALY.
        let r = pharmacoeconomics(&base, 4_000_000.0);
        assert_eq!(r.icer_status, IcerStatus::Computed);
        assert!((r.icer.unwrap() - 1_500_000.0).abs() < 1e-6);
        assert_eq!(r.below_threshold, Some(true));
        assert!((r.cer.unwrap() - 1_000_000.0).abs() < 1e-6);

        let zero = PeInputs { effect_new: Some(1.4), ..base.clone() };
        let r = pharmacoeconomics(&zero, 4_000_000.0);
        assert_eq!(r.icer_status, IcerStatus::EffectDiffZero);
        assert_eq!(r.icer, None);
        assert_eq!(r.below_threshold, None);

        let dominant = PeInputs { cost_new_rub: Some(1_000_000.0), ..base.clone() };
        assert_eq!(pharmacoeconomics(&dominant, 4e6).icer_status, IcerStatus::Dominant);
        let dominated = PeInputs { effect_new: Some(1.0), ..base.clone() };
        assert_eq!(pharmacoeconomics(&dominated, 4e6).icer_status, IcerStatus::Dominated);
        let missing = PeInputs { cost_cmp_rub: None, ..base };
        assert_eq!(pharmacoeconomics(&missing, 4e6).icer_status, IcerStatus::NotExtracted);
    }

    #[test]
    fn sensitivity_thresholds_flip_decision() {
        let p = case_example(); // выручка за 3 года = (570 + 720 + 720) × 40 000 = 80,4 млн ₽
        let r = simulate(&p).unwrap();
        assert_eq!(r.decision, DecisionType::Manufacture);
        let price = r.sensitivity.iter().find(|s| s.parameter == "PRICE_RUB").unwrap();
        let t = price.threshold.unwrap();
        assert!((t - 40_000.0 * 50.0 / 80.4).abs() < 1e-6);
        let mut q = p.clone();
        q.price_rub = t * 0.99;
        assert_ne!(simulate(&q).unwrap().decision, DecisionType::Manufacture);
        let year = r.sensitivity.iter().find(|s| s.parameter == "LAUNCH_YEAR").unwrap();
        // Запуск в 2028: (570 + 720) × 40 000 = 51,6 млн ≥ 50 — решение то же; в 2029: 22,8 млн — WATCH.
        assert_eq!(year.threshold, Some(2029.0));
    }

    #[test]
    fn missing_price_is_error_not_zero() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE assumptions (scenario_id TEXT, cohort_name TEXT, base_patients REAL, base_patients_unit TEXT, data_kind TEXT,
             test_rate REAL, mutation_rate REAL, eligibility_rate REAL, start_rate REAL, price_rub REAL, net_price_rub REAL, launch_year INTEGER,
             cycle_retention_json TEXT, extra_json TEXT, source_note TEXT, updated_at TEXT);
             INSERT INTO assumptions VALUES ('X','c',1000,'PATIENTS','ESTIMATED',NULL,NULL,NULL,0.2,NULL,NULL,2027,'[1,1]','{\"share\":1,\"wtp_threshold_rub\":1,\"min_revenue_rub\":1}','n','t');",
        )
        .unwrap();
        let err = load_params(&conn, "X", &Overrides::default()).unwrap_err();
        assert!(matches!(err, PeError::Missing { field: "price_rub", .. }));
        let ok = load_params(&conn, "X", &Overrides { price_rub: Some(10.0), ..Default::default() }).unwrap();
        assert_eq!(ok.price_rub, 10.0);
    }
}
