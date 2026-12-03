//! `radar-core release --from --to`: топ кандидатов за окно.
//!
//! Кандидат — каноническая молекула, у которой в окне есть событие (новый протокол,
//! старт набора, результаты, остановка КИ, решение регулятора, публикация).
//! Баллы 16 подкритериев выводятся из фактов БД по правилам [`criteria_for`]
//! (каждое правило — в тексте причины), дальше работает [`crate::scoring`]:
//! стоп-факторы, PotentialScore, DataConfidence, Tier и рекомендация.
//! Нет данных — критерий `NOT_EXTRACTED`, вес исключается, балл не подменяется нулём.

use crate::contract::{Candidate, CandidateEvent, CandidateTrial, DateWindow, ReleaseReport, RfContextSummary, CONTRACT_VERSION};
use crate::db::now_utc_iso;
use crate::models::{CohortStatus, DataKind, DecisionType, EventType, GrlsStatus, Modality, PartialDate, Phase, Registry};
use crate::pharmacoec;
use crate::scoring::{
    self, AreaFact, CriterionCode as C, CriterionInput, IpFacts, ScoredCandidate, ScoringConfig, ScoringInput, StopReason, StoppedTrial,
};
use rusqlite::{params, Connection, OptionalExtension};

/// Модальность → совпадение с мощностями «Изварино Фарма» (0–5) и пояснение.
/// Профиль: полный цикл малых молекул, в т.ч. токсичных онкопрепаратов; пептиды (GLP-1/GIP);
/// клеточные продукты (CAR-T, NK, МСК) и генная терапия (плазмиды, векторы, мРНК/LNP) — биотехнопарк в Сколково.
pub fn modality_fit(m: Modality) -> Option<(u8, &'static str)> {
    use Modality::*;
    Some(match m {
        SmallMolecule => (5, "малая молекула: полный цикл субстанция → ГЛФ, в т.ч. токсичные онкопрепараты"),
        Peptide => (4, "пептид: опыт GLP-1/GIP (семаглутид, тирзепатид)"),
        CellTherapy => (4, "клеточный продукт: CAR-T с КФУ, NK/МСК — площадка в Сколково"),
        GeneTherapy | PlasmidDna | MrnaLnp => (3, "генная терапия/плазмиды/мРНК-LNP: прототипы есть, мощности — в проекте Сколково"),
        Protein | MonoclonalAntibody | Adc => (2, "биопрепарат белковой природы: собственных мощностей нет, возможна лицензия"),
        Radiopharmaceutical => (1, "радиофармпрепарат: вне производственного профиля"),
        Other => (1, "модальность вне профиля"),
        Unspecified => return None,
    })
}

#[derive(Debug, Clone)]
struct TrialFact {
    id: String,
    registry: Registry,
    registry_id: String,
    phase: Phase,
    status: Option<String>,
    why_stopped: Option<String>,
    disease_area: String,
    cohort_node_id: Option<String>,
    cohort_status: CohortStatus,
    has_control: bool,
    n_enrolled: Option<i64>,
    source_url: String,
    countries: Vec<String>,
}

fn phase_rank(p: Phase) -> u8 {
    match p {
        Phase::EarlyPhase1 | Phase::Phase1 => 1,
        Phase::Phase1_2 => 2,
        Phase::Phase2 => 3,
        Phase::Phase2_3 => 4,
        Phase::Phase3 => 5,
        Phase::Phase4 => 6,
        _ => 0,
    }
}

fn stop_reason(why: &str) -> StopReason {
    let w = why.to_lowercase();
    if w.contains("futil") || w.contains("efficacy") || w.contains("lack of benefit") || w.contains("did not meet") {
        StopReason::LackOfEfficacy
    } else if w.contains("toxic") || w.contains("safety") || w.contains("adverse") {
        StopReason::CriticalToxicity
    } else if w.contains("business") || w.contains("sponsor decision") || w.contains("strateg") || w.contains("funding") || w.contains("portfolio") || w.contains("commercial") {
        StopReason::Business
    } else if w.contains("enrol") || w.contains("accrual") || w.contains("recruit") {
        StopReason::Enrollment
    } else if w.trim().is_empty() {
        StopReason::Unknown
    } else {
        StopReason::Other
    }
}

fn trials_of(conn: &Connection, mol: &str) -> rusqlite::Result<Vec<TrialFact>> {
    let mut stmt = conn.prepare(
        "SELECT t.id, t.registry, t.registry_id, t.phase, t.overall_status, t.why_stopped, t.disease_area, t.cohort_node_id, t.cohort_status,
                (t.control_arm IS NOT NULL OR EXISTS (SELECT 1 FROM trial_molecules tm WHERE tm.trial_id = t.id AND tm.arm_role = 'CONTROL')),
                t.n_enrolled, t.source_url, t.countries_json
         FROM trials t WHERE t.canonical_molecule_id = ?1 ORDER BY t.id",
    )?;
    let rows = stmt.query_map([mol], |r| {
        let countries: Option<String> = r.get(12)?;
        Ok(TrialFact {
            id: r.get(0)?,
            registry: r.get::<_, String>(1)?.parse().unwrap_or(Registry::Other),
            registry_id: r.get(2)?,
            phase: r.get::<_, String>(3)?.parse().unwrap_or(Phase::Unknown),
            status: r.get(4)?,
            why_stopped: r.get(5)?,
            disease_area: r.get(6)?,
            cohort_node_id: r.get(7)?,
            cohort_status: r.get::<_, String>(8)?.parse().unwrap_or(CohortStatus::Unmapped),
            has_control: r.get::<_, i64>(9)? != 0,
            n_enrolled: r.get(10)?,
            source_url: r.get(11)?,
            countries: countries.and_then(|c| serde_json::from_str(&c).ok()).unwrap_or_default(),
        })
    })?;
    rows.collect()
}

fn events_in_window(conn: &Connection, mol: &str, from: &str, to: &str) -> rusqlite::Result<Vec<CandidateEvent>> {
    let mut stmt = conn.prepare(
        "SELECT e.event_type, e.trial_id, e.event_date, e.publication_date, e.load_date, e.priority_delta, e.reason, e.source_url
         FROM events e LEFT JOIN trials t ON t.id = e.trial_id
         WHERE (e.canonical_molecule_id = ?1 OR t.canonical_molecule_id = ?1)
           AND substr(COALESCE(e.event_date, e.publication_date, e.load_date), 1, 10) >= substr(?2, 1, length(substr(COALESCE(e.event_date, e.publication_date, e.load_date), 1, 10)))
           AND substr(COALESCE(e.event_date, e.publication_date, e.load_date), 1, 10) <= substr(?3, 1, length(substr(COALESCE(e.event_date, e.publication_date, e.load_date), 1, 10)))
         ORDER BY COALESCE(e.event_date, e.publication_date) DESC, e.id",
    )?;
    let rows = stmt.query_map(params![mol, from, to], |r| {
        let ed: Option<String> = r.get(2)?;
        let pd: Option<String> = r.get(3)?;
        Ok(CandidateEvent {
            event_type: r.get::<_, String>(0)?.parse().unwrap_or(EventType::Other),
            trial_id: r.get(1)?,
            event_date: ed.and_then(|d| PartialDate::parse(&d).ok()),
            publication_date: pd.and_then(|d| PartialDate::parse(&d).ok()),
            load_date: r.get(4)?,
            priority_delta: r.get(5)?,
            reason: r.get(6)?,
            source_url: r.get(7)?,
        })
    })?;
    let mut out: Vec<CandidateEvent> = rows.collect::<Result<_, _>>()?;
    out.dedup_by(|a, b| a.event_type == b.event_type && a.trial_id == b.trial_id && a.event_date == b.event_date);
    Ok(out)
}

/// Лучший HR (OS или PFS) среди КИ, где молекула — исследуемая.
fn best_hr(conn: &Connection, mol: &str) -> rusqlite::Result<Option<(f64, String, String)>> {
    conn.query_row(
        "SELECT e.value, e.source_url, t.id || ' ' || COALESCE(t.acronym, '') || ': ' || e.endpoint_code || COALESCE(' ' || e.progression_kind, '')
         FROM trial_endpoints e JOIN trials t ON t.id = e.trial_id
         WHERE t.canonical_molecule_id = ?1 AND e.endpoint_code IN ('OS', 'PFS') AND e.unit = 'HR' AND e.value IS NOT NULL
           AND e.status IN ('AVAILABLE', 'AVAILABLE_WITH_NOT_REACHED')
         ORDER BY e.value ASC LIMIT 1",
        [mol],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )
    .optional()
}

/// Число других молекул с КИ II фазы и выше в той же когорте (или области).
fn competitor_density(conn: &Connection, mol: &str, node: Option<&str>, area: &str) -> rusqlite::Result<i64> {
    match node {
        Some(n) => conn.query_row(
            "SELECT COUNT(DISTINCT canonical_molecule_id) FROM trials WHERE cohort_node_id = ?1 AND canonical_molecule_id IS NOT NULL
               AND canonical_molecule_id <> ?2 AND phase IN ('PHASE2', 'PHASE2_3', 'PHASE3')",
            params![n, mol],
            |r| r.get(0),
        ),
        None => conn.query_row(
            "SELECT COUNT(DISTINCT canonical_molecule_id) FROM trials WHERE disease_area = ?1 AND canonical_molecule_id IS NOT NULL
               AND canonical_molecule_id <> ?2 AND phase IN ('PHASE2', 'PHASE2_3', 'PHASE3')",
            params![area, mol],
            |r| r.get(0),
        ),
    }
}

/// Строка `rf_context`: статус ГРЛС, отличие от клинреков, патенты (JSON), конкуренты (JSON), примечание.
type RfRow = (GrlsStatus, Option<String>, Option<String>, Option<String>, Option<String>);
/// Молекула-кандидат: id, МНН, МНН (рус.), коды разработки, модальность.
type MolRow = (String, String, Option<String>, Vec<String>, Modality);

fn rf_context(conn: &Connection, mol: &str) -> rusqlite::Result<Option<RfRow>> {
    conn.query_row(
        "SELECT grls_status, guideline_diff, patents_json, five_year_competitors_json, source_note FROM rf_context WHERE canonical_molecule_id = ?1",
        [mol],
        |r| Ok((r.get::<_, String>(0)?.parse().unwrap_or(GrlsStatus::Unknown), r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
    )
    .optional()
}

/// Сценарий экономики, привязанный к молекуле (`assumptions.extra_json.canonical_molecule_id`).
fn linked_scenario(conn: &Connection, mol: &str) -> rusqlite::Result<Option<String>> {
    conn.query_row(
        "SELECT scenario_id FROM assumptions WHERE json_extract(extra_json, '$.canonical_molecule_id') = ?1
         ORDER BY CASE WHEN scenario_id LIKE '%BASE%' THEN 0 ELSE 1 END, scenario_id LIMIT 1",
        [mol],
        |r| r.get(0),
    )
    .optional()
}

/// Факты → входы скоринга. Каждое правило записано в `reason`.
fn criteria_for(conn: &Connection, mol: &str, modality: Modality, trials: &[TrialFact], events: &[CandidateEvent]) -> rusqlite::Result<(Vec<CriterionInput>, Vec<String>)> {
    let mut out = Vec::new();
    let mut notes = Vec::new();
    let lead = trials.iter().max_by_key(|t| (phase_rank(t.phase), t.n_enrolled.unwrap_or(0)));

    // 1. Эффективность: HR из того же КИ (внутри-КИ сравнение, не между КИ).
    match best_hr(conn, mol)? {
        Some((hr, url, what)) => {
            let s = if hr <= 0.5 { 5 } else if hr <= 0.65 { 4 } else if hr <= 0.8 { 3 } else if hr <= 0.95 { 2 } else { 1 };
            let url = if url.starts_with("http") { Some(url) } else { lead.map(|t| t.source_url.clone()).filter(|u| u.starts_with("http")) };
            out.push(CriterionInput::scored(C::Efficacy, s, DataKind::Observed,
                format!("лучший HR внутри КИ = {hr:.2} ({what}); шкала: ≤0,50→5, ≤0,65→4, ≤0,80→3, ≤0,95→2, иначе 1"), url));
        }
        None => out.push(CriterionInput::missing(C::Efficacy, "HR/ORR не извлечены: результатов в реестре нет или они не разобраны")),
    }
    // 2. Безопасность: только извлечённые НЯ ≥ 3.
    out.push(CriterionInput::missing(C::Safety, "частоты НЯ степени ≥3 не извлечены (нужна публикация или LLM-экстракция с цитатой)"));
    // 3. Дизайн: фаза и наличие контроля ведущего КИ.
    match lead {
        Some(t) => {
            let pr = phase_rank(t.phase);
            let s = match (pr, t.has_control) {
                (5.., true) => 5,
                (5.., false) | (4, _) => 4,
                (3, true) => 4,
                (3, false) => 3,
                (2, _) => 2,
                (1, _) => 1,
                _ => 0,
            };
            out.push(CriterionInput::scored(C::Design, s, DataKind::Observed,
                format!("ведущее КИ {} — {}, {}{}", t.registry_id, t.phase, if t.has_control { "есть контрольная группа" } else { "без контрольной группы" },
                    t.n_enrolled.map(|n| format!(", N = {n}")).unwrap_or_default()), Some(t.source_url.clone()).filter(|u| u.starts_with("http"))));
        }
        None => out.push(CriterionInput::missing(C::Design, "КИ молекулы в базе нет")),
    }
    // 4. Регуляторная динамика: самые сильные события окна.
    let has = |t: EventType| events.iter().find(|e| e.event_type == t);
    let reg = if let Some(e) = has(EventType::Approval).or(has(EventType::NewIndication)) {
        Some((5, format!("{}: {}", e.event_type, e.reason), e.source_url.clone()))
    } else if let Some(e) = has(EventType::TrialTerminated).or(has(EventType::TrialWithdrawn)) {
        Some((1, format!("{}: {}", e.event_type, e.reason), e.source_url.clone()))
    } else if let Some(e) = has(EventType::FinalResults).or(has(EventType::InterimResults)).or(has(EventType::FirstInHumanData)) {
        Some((4, format!("{}: {}", e.event_type, e.reason), e.source_url.clone()))
    } else if let Some(e) = has(EventType::Phase2TargetPopulationStart).or(has(EventType::NewProtocol)).or(has(EventType::RecruitmentStart)) {
        Some((3, format!("{}: {}", e.event_type, e.reason), e.source_url.clone()))
    } else {
        events.first().map(|e| (2, format!("{}: {}", e.event_type, e.reason), e.source_url.clone()))
    };
    match reg {
        Some((s, why, url)) => out.push(CriterionInput::scored(C::RegMomentum, s, DataKind::Observed, format!("событие окна {why}; шкала: одобрение 5, результаты 4, новый протокол/набор 3, прочее 2, остановка 1"), Some(url).filter(|u| u.starts_with("http")))),
        None => out.push(CriterionInput::missing(C::RegMomentum, "событий в окне нет")),
    }
    // 5–7. Когорта в РФ: эпидемиология загружена только для РПЖ (сборник Каприна).
    let area = lead.map(|t| t.disease_area.clone()).unwrap_or_default();
    if area == "oncology/prostate" {
        let new_pts: Option<f64> = conn.query_row(
            "SELECT value FROM rf_epidemiology WHERE icd10 = 'C61' AND indicator_code = 'NEW_PATIENTS_REGISTERED' ORDER BY year DESC LIMIT 1",
            [], |r| r.get(0)).optional()?;
        match new_pts {
            Some(n) => out.push(CriterionInput::scored(C::CohortSize, 4, DataKind::Estimated,
                format!("РПЖ: {n:.0} впервые взятых на учёт за год (Каприн, табл. 51 — пациенты, не ЗНО); доля узла когорты не извлечена — оценка 4/5"), None)),
            None => out.push(CriterionInput::missing(C::CohortSize, "эпидемиология C61 не загружена")),
        }
        out.push(CriterionInput::missing(C::Cagr, "в справочнике один год наблюдений (2024) — CAGR когорты не считается"));
    } else {
        out.push(CriterionInput::missing(C::CohortSize, format!("эпидемиология РФ для области «{area}» не загружена")));
        out.push(CriterionInput::missing(C::Cagr, "ряд эпидемиологии РФ для области не загружен"));
    }
    let rf = rf_context(conn, mol)?;
    match rf.as_ref().map(|r| r.0) {
        Some(GrlsStatus::NotRegistered) => out.push(CriterionInput::scored(C::UnmetNeedRf, 4, DataKind::Observed, "в ГРЛС не зарегистрирован — для РФ новая опция", None)),
        Some(GrlsStatus::Registered) => out.push(CriterionInput::scored(C::UnmetNeedRf, 2, DataKind::Observed, "уже зарегистрирован в ГРЛС — потребность частично закрыта", None)),
        _ => out.push(CriterionInput::missing(C::UnmetNeedRf, "статус в ГРЛС не сверен (NOT_VERIFIED ≠ «не зарегистрирован»)")),
    }
    // 8. Плотность конкурентов II–III фазы в той же когорте (по данным радара).
    if let Some(t) = lead {
        let n = competitor_density(conn, mol, t.cohort_node_id.as_deref(), &t.disease_area)?;
        let s = match n { 0..=2 => 5, 3..=5 => 4, 6..=10 => 3, 11..=20 => 2, _ => 1 };
        let scope = t.cohort_node_id.as_deref().map(|n| format!("узел «{n}»")).unwrap_or_else(|| format!("область «{}»", t.disease_area));
        out.push(CriterionInput::scored(C::Density5y, s, DataKind::Estimated,
            format!("{n} других молекул с КИ II–III фазы ({scope}) в базе радара — выборка неполная; шкала 0–2→5 … >20→1"), None));
    } else {
        out.push(CriterionInput::missing(C::Density5y, "КИ молекулы в базе нет"));
    }
    out.push(CriterionInput::missing(C::TimeGap, "отставание от лидера класса не оценено (нужна экспертная разметка класса)"));
    out.push(CriterionInput::missing(C::Differentiation, "дифференциация не оценена (нужно сравнение механизма и популяции)"));
    // 11–13. IP: только если патентный поиск проводился (patents_json), шкала окна — автоматически.
    let ip = ip_facts(rf.as_ref().and_then(|r| r.2.as_deref()));
    match ip.years_to_expiry {
        Some(y) => {
            let s = if y <= 3.0 { 5 } else if y <= 7.0 { 4 } else if y <= 10.0 { 2 } else { 1 };
            out.push(CriterionInput::scored(C::PatentWindow, s, ip.data_kind.unwrap_or(DataKind::Estimated),
                format!("ключевой патент РФ/ЕАПВ истекает через {y:.1} лет; шкала: истёк/≤3→5, ≤7→4, ≤10→2, >10→1"), ip.source_url.clone()));
        }
        None => out.push(CriterionInput::missing(C::PatentWindow, "патентный поиск РФ/ЕАПВ не проводился (это не «патентов нет»)")),
    }
    match ip.owner {
        Some(o) => {
            use crate::scoring::OwnerCategory::*;
            let s = match o { ChineseBiotech | IndependentBiotech | Academic => 5, RussianCompany | MidPharma => 3, BigPharma => 1 };
            out.push(CriterionInput::scored(C::OwnerType, s, ip.data_kind.unwrap_or(DataKind::Estimated),
                format!("правообладатель: {o}; биотех/академия охотнее лицензируют на РФ"), ip.source_url.clone()));
        }
        None => out.push(CriterionInput::missing(C::OwnerType, "правообладатель ключевого патента не установлен")),
    }
    out.push(CriterionInput::missing(C::UmbrellaRisk, "риск «зонтичных» патентов не оценён"));
    let _ = &mut notes;
    // 14. Модальность ↔ мощности.
    match modality_fit(modality) {
        Some((s, why)) => out.push(CriterionInput::scored(C::ModalityFit, s, DataKind::Estimated, format!("{modality}: {why}"), None)),
        None => out.push(CriterionInput::missing(C::ModalityFit, "модальность не определена")),
    }
    // 15. Экономика: если к молекуле привязан сценарий — результат simulate.
    match linked_scenario(conn, mol)? {
        Some(sc) => match pharmacoec::load_params(conn, &sc, &Default::default()).map_err(|e| e.to_string()).and_then(|p| pharmacoec::simulate(&p).map_err(|e| e.to_string())) {
            Ok(r) => {
                let s = match r.decision { DecisionType::Develop | DecisionType::License | DecisionType::Manufacture => 4, DecisionType::Watch | DecisionType::Wait => 3, DecisionType::Deprioritize => 1 };
                out.push(CriterionInput::scored(C::EconomicsHta, s, DataKind::Estimated,
                    format!("simulate {sc}: выручка компании {:.1} млн ₽ за окно, бюджет плательщика {:.1} млн ₽ → {}", r.totals.company_revenue_rub / 1e6, r.totals.payer_budget_rub / 1e6, r.decision), None));
            }
            Err(e) => out.push(CriterionInput::missing(C::EconomicsHta, format!("сценарий {sc} не считается: {e}"))),
        },
        None => out.push(CriterionInput::missing(C::EconomicsHta, "сценарий экономики для молекулы не задан (assumptions)")),
    }
    // 16. Канал финансирования по области.
    if area.starts_with("oncology") {
        out.push(CriterionInput::scored(C::FundingChannel, 4, DataKind::Estimated, "онкология: ОМС (КСГ лекарственной терапии ЗНО) и госзакупки", None));
    } else if area == "cardiology" || area == "endocrinology" {
        out.push(CriterionInput::scored(C::FundingChannel, 3, DataKind::Estimated, "льготное лекарственное обеспечение (ОНЛС/региональные программы)", None));
    } else {
        out.push(CriterionInput::missing(C::FundingChannel, "область не определена"));
    }
    Ok((out, notes))
}

/// Экспертные оценки подкритериев (`analyst_inputs`) заменяют автоматические.
fn apply_analyst(conn: &Connection, mol: &str, criteria: &mut [CriterionInput]) -> rusqlite::Result<usize> {
    let mut stmt = conn.prepare(
        "SELECT criterion_code, score, status, reason, source_url, author FROM analyst_inputs WHERE canonical_molecule_id = ?1")?;
    let rows: Vec<(String, i64, String, String, Option<String>, String)> =
        stmt.query_map([mol], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?, r.get(5)?)))?.collect::<Result<_, _>>()?;
    let mut n = 0;
    for (code, score, status, reason, url, author) in rows {
        let Ok(code) = code.parse::<C>() else { continue };
        let kind: DataKind = status.parse().unwrap_or(DataKind::Estimated);
        if let Some(c) = criteria.iter_mut().find(|c| c.code == code) {
            let auto = match c.score { Some(s) => format!(" (заменяет автоматическое {s}/5)"), None => String::new() };
            *c = CriterionInput::scored(code, score.clamp(0, 5) as u8, kind, format!("экспертная оценка ({author}){auto}: {reason}"), url);
            n += 1;
        }
    }
    Ok(n)
}

/// Противоречия сшивки (ключи одной записи указывают на разные молекулы).
fn conflicts_of(conn: &Connection, mol: &str) -> rusqlite::Result<Vec<crate::scoring::SourceConflict>> {
    let mut stmt = conn.prepare(
        "SELECT DISTINCT l.name_raw, r.source_url FROM molecule_links l JOIN staged_records s ON s.id = l.staged_record_id
         JOIN raw_records r ON r.id = s.raw_record_id WHERE l.canonical_molecule_id = ?1 AND l.match_rule = 'CONFLICT' LIMIT 3")?;
    let rows = stmt.query_map([mol], |r| {
        let name: String = r.get(0)?;
        let url: String = r.get(1)?;
        Ok(crate::scoring::SourceConflict {
            field: "canonical_molecule_id".into(),
            explanation: format!("ключи записи указывают на разные молекулы: {name} — нужна ручная проверка сшивки"),
            source_urls: vec![url],
        })
    })?;
    rows.collect()
}

/// Патентные факты из `rf_context.patents_json` (заполняет аналитик по Роспатенту/ЕАПВ).
fn ip_facts(patents_json: Option<&str>) -> IpFacts {
    patents_json.and_then(|s| serde_json::from_str::<IpFacts>(s).ok()).unwrap_or_default()
}

/// Собирает выпуск за окно.
pub fn release(conn: &Connection, cfg: &ScoringConfig, from: &str, to: &str, top: u32) -> Result<ReleaseReport, Box<dyn std::error::Error>> {
    let from_d = PartialDate::parse(from)?;
    let to_d = PartialDate::parse(to)?;
    let mut warnings = Vec::new();

    let molecules: Vec<MolRow> = {
        let mut stmt = conn.prepare(
            "SELECT DISTINCT m.canonical_id, m.inn, m.inn_ru, m.dev_codes_json, m.modality
             FROM molecules m
             JOIN events e ON e.canonical_molecule_id = m.canonical_id
                           OR e.trial_id IN (SELECT id FROM trials WHERE canonical_molecule_id = m.canonical_id)
             WHERE substr(COALESCE(e.event_date, e.publication_date, e.load_date), 1, 10) >= substr(?1, 1, length(substr(COALESCE(e.event_date, e.publication_date, e.load_date), 1, 10)))
               AND substr(COALESCE(e.event_date, e.publication_date, e.load_date), 1, 10) <= substr(?2, 1, length(substr(COALESCE(e.event_date, e.publication_date, e.load_date), 1, 10)))
             ORDER BY m.canonical_id",
        )?;
        let rows = stmt.query_map(params![from, to], |r| {
            let codes: String = r.get(3)?;
            Ok((r.get(0)?, r.get(1)?, r.get(2)?, serde_json::from_str(&codes).unwrap_or_default(), r.get::<_, String>(4)?.parse().unwrap_or(Modality::Unspecified)))
        })?;
        rows.collect::<Result<_, _>>()?
    };

    let mut scored: Vec<(ScoredCandidate, Candidate)> = Vec::new();
    let mut skipped_no_trials = 0;
    for (id, inn, inn_ru, codes, modality) in molecules {
        let trials = trials_of(conn, &id)?;
        let events = events_in_window(conn, &id, from, to)?;
        if events.is_empty() {
            continue;
        }
        // Без КИ в базе показание неизвестно (drugsfda его не содержит): такой кандидат
        // не ранжируется, а учитывается в счётчике — иначе один факт одобрения давал бы 100 баллов.
        if trials.iter().all(|t| t.disease_area == "unspecified") {
            skipped_no_trials += 1;
            continue;
        }
        let (mut criteria, _notes) = criteria_for(conn, &id, modality, &trials, &events)?;
        apply_analyst(conn, &id, &mut criteria)?;
        let rf_row = rf_context(conn, &id)?;
        let lead = trials.iter().max_by_key(|t| (phase_rank(t.phase), t.n_enrolled.unwrap_or(0)));
        let input = ScoringInput {
            canonical_molecule_id: id.clone(),
            inn: inn.clone(),
            modality,
            therapeutic_area: lead.filter(|t| t.disease_area != "unspecified" && t.source_url.starts_with("http")).map(|t| AreaFact { area: t.disease_area.clone(), source_url: t.source_url.clone() }),
            criteria,
            ip: ip_facts(rf_row.as_ref().and_then(|r| r.2.as_deref())),
            stopped_trials: trials
                .iter()
                .filter(|t| t.status.as_deref() == Some("TERMINATED") && t.source_url.starts_with("http"))
                .map(|t| StoppedTrial {
                    registry_id: t.registry_id.clone(),
                    reason: stop_reason(t.why_stopped.as_deref().unwrap_or("")),
                    quote: t.why_stopped.clone(),
                    source_url: t.source_url.clone(),
                })
                .collect(),
            regulatory_negatives: vec![],
            source_conflicts: conflicts_of(conn, &id)?,
        };
        let breakdown = scoring::score_candidate(cfg, &input)?;
        let rf = rf_context(conn, &id)?;
        let comps = scoring::score_components(&breakdown);
        let regions: Vec<&str> = {
            let mut v: Vec<&str> = trials
                .iter()
                .flat_map(|t| t.countries.iter())
                .filter_map(|c| match c.as_str() { "China" => Some("Китай"), "Japan" => Some("Япония"), "United States" => Some("США"), _ => None })
                .collect();
            v.sort();
            v.dedup();
            v
        };
        let cand = Candidate {
            rank: 0,
            canonical_molecule_id: id.clone(),
            inn: inn.clone(),
            inn_ru,
            dev_codes: codes,
            modality,
            score: breakdown.potential_score.unwrap_or(0.0),
            score_prev: None,
            decision: breakdown.decision,
            score_components: comps,
            events,
            trials: trials
                .iter()
                .map(|t| CandidateTrial {
                    trial_id: t.id.clone(),
                    registry: t.registry,
                    registry_id: t.registry_id.clone(),
                    phase: t.phase,
                    overall_status: t.status.as_deref().and_then(|s| s.parse().ok()),
                    cohort_node_id: t.cohort_node_id.clone(),
                    cohort_status: t.cohort_status,
                    source_url: t.source_url.clone(),
                })
                .collect(),
            rf_context: rf.map(|r| RfContextSummary {
                grls_status: r.0,
                guideline_diff: r.1,
                patents_note: r.2,
                five_year_competitors: r.3.and_then(|s| serde_json::from_str(&s).ok()).unwrap_or_default(),
            }),
            comparability_note: format!(
                "Клинические показатели разных КИ не ранжируются напрямую (разные популяции, линии и типы конечных точек); эффективность оценена только внутри КИ. Центры КИ: {}.",
                if regions.is_empty() { "страны не указаны".to_string() } else { regions.join(", ") }
            ),
            score_breakdown: Some(breakdown.clone()),
        };
        scored.push((ScoredCandidate { canonical_molecule_id: id, inn, modality, breakdown }, cand));
    }
    // Нулевой балл без данных не участвует в выдаче как «0»: такие кандидаты уходят в конец (Tier C).
    scored.retain(|(s, _)| s.breakdown.potential_score.is_some());
    scored.sort_by(|a, b| scoring::release_order(&a.0, &b.0));
    let total = scored.len();
    let mut candidates: Vec<Candidate> = scored.into_iter().take(top as usize).map(|(_, c)| c).collect();
    for (i, c) in candidates.iter_mut().enumerate() {
        c.rank = i as u32 + 1;
    }

    // Покрытие источников и стран — в предупреждениях выпуска.
    let mut stmt = conn.prepare(
        "SELECT f.source, f.status, SUM(COALESCE(f.n_records, 0)) FROM source_fetches f JOIN snapshots s ON s.id = f.snapshot_id
         WHERE s.window_end BETWEEN ?1 AND ?2 OR s.created_at BETWEEN ?1 AND ?2 || 'T23:59:59' GROUP BY f.source, f.status ORDER BY f.source",
    )?;
    let cov: Vec<(String, String, i64)> = stmt.query_map(params![from, to], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?.collect::<Result<_, _>>()?;
    if cov.is_empty() {
        warnings.push("в окне нет еженедельных срезов: выпуск построен по ранее загруженным данным".into());
    } else {
        warnings.push(format!("покрытие источников: {}", cov.iter().map(|(s, st, n)| format!("{s} {st} ({n})")).collect::<Vec<_>>().join("; ")));
    }
    let cn_jp: (i64, i64) = conn.query_row(
        "SELECT SUM(EXISTS (SELECT 1 FROM json_each(countries_json) WHERE value = 'China')), SUM(EXISTS (SELECT 1 FROM json_each(countries_json) WHERE value = 'Japan'))
         FROM trials WHERE countries_json IS NOT NULL AND substr(COALESCE(event_date, publication_date, load_date), 1, 10) BETWEEN ?1 AND ?2",
        params![from, to], |r| Ok((r.get::<_, Option<i64>>(0)?.unwrap_or(0), r.get::<_, Option<i64>>(1)?.unwrap_or(0))),
    )?;
    warnings.push(format!("КИ окна с центрами в Китае: {}, в Японии: {} (через ClinicalTrials.gov; jRCT/ChiCTR/CDE без открытого API)", cn_jp.0, cn_jp.1));
    warnings.push(format!("оценено кандидатов: {total}; пропущено без КИ/показания в базе (только событие регулятора): {skipped_no_trials}"));

    let snapshot_ids: Vec<String> = {
        let mut stmt = conn.prepare("SELECT id FROM snapshots WHERE kind = 'REFERENCE' OR (window_end BETWEEN ?1 AND ?2) ORDER BY created_at")?;
        let rows = stmt.query_map(params![from, to], |r| r.get(0))?;
        rows.collect::<Result<_, _>>()?
    };
    let report = ReleaseReport {
        contract_version: CONTRACT_VERSION,
        generated_at: now_utc_iso(),
        window: DateWindow { from: from_d, to: to_d },
        snapshot_ids,
        scoring_version: cfg.version(),
        candidates,
        warnings,
    };
    let problems = report.problems();
    if !problems.is_empty() {
        return Err(format!("выпуск не прошёл проверку контракта: {}", problems.join("; ")).into());
    }
    Ok(report)
}
