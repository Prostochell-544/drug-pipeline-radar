//! `radar-core process`: буфер `staged_records` (PENDING) → канонические таблицы.
//!
//! * Каждая запись разбирается контрактом [`StagedRecord`]; при нарушении — `REJECTED`
//!   с причиной, а не молчаливый пропуск.
//! * Вмешательства сшиваются с молекулами словаря ([`crate::dedup`]); каждое
//!   решение пишется в `molecule_links` (правило и ключ).
//! * Повтор одного КИ в разных срезах обновляет одну строку `trials`
//!   (`UNIQUE(registry, registry_id)`), выборка не увеличивается.
//! * События (`events`) порождаются по таблице [`event_weight`]: тип события,
//!   изменение приоритета и причина на русском. Повторная обработка не дублирует
//!   события (уникальный индекс миграции 003).

use crate::contract::{RecordKind, StagedRecord, StagedTrial, TrialStatus};
use crate::db::now_utc_iso;
use crate::dedup::{self, DictEntry, Dictionary, MatchRule};
use crate::models::{ArmRole, EventType, Modality, Phase};
use rusqlite::{params, Connection, OptionalExtension};
use serde::Serialize;

/// Вес события для приоритета кандидата и пояснение (таблица методики).
pub fn event_weight(t: EventType) -> f64 {
    use EventType::*;
    match t {
        Approval => 10.0,
        NewIndication => 7.0,
        FinalResults => 6.0,
        InterimResults => 5.0,
        FirstInHumanData => 4.0,
        Phase2TargetPopulationStart => 5.0,
        NewProtocol => 3.0,
        RecruitmentStart => 2.0,
        SubmissionAccepted => 6.0,
        Submission => 5.0,
        StatusChange => 0.5,
        Other => 0.0,
        TrialSuspended => -5.0,
        TrialWithdrawn => -8.0,
        NegativeResults => -12.0,
        TrialTerminated => -12.0,
        Rejection => -15.0,
        Withdrawal => -15.0,
    }
}

#[derive(Debug, Default, Serialize)]
pub struct ProcessReport {
    pub processed: usize,
    pub rejected: usize,
    pub trials_upserted: usize,
    pub molecules_created: usize,
    pub molecules_matched: usize,
    pub molecules_merged: usize,
    pub events_created: usize,
    pub publications_linked: usize,
    pub publications_unlinked: usize,
    pub conflicts: Vec<String>,
    pub rejected_reasons: Vec<String>,
}

fn load_dictionary(conn: &Connection) -> rusqlite::Result<Dictionary> {
    let mut stmt = conn.prepare("SELECT canonical_id, inn, inn_ru, dev_codes_json, synonyms_json FROM molecules")?;
    let entries = stmt
        .query_map([], |r| {
            let codes: String = r.get(3)?;
            let syn: String = r.get(4)?;
            Ok(DictEntry {
                canonical_id: r.get(0)?,
                inn: r.get(1)?,
                inn_ru: r.get(2)?,
                dev_codes: serde_json::from_str(&codes).unwrap_or_default(),
                synonyms: serde_json::from_str(&syn).unwrap_or_default(),
            })
        })?
        .collect::<Result<Vec<_>, _>>()?;
    Ok(Dictionary::new(&entries))
}

struct Ctx<'a> {
    conn: &'a Connection,
    dict: Dictionary,
    report: ProcessReport,
    now: String,
}

impl Ctx<'_> {
    /// Сопоставляет одно название с молекулой; при отсутствии — создаёт новую.
    #[allow(clippy::too_many_arguments)]
    fn resolve(&mut self, staged_id: i64, name_raw: &str, inn: Option<&str>, codes: &[String], synonyms: &[String],
               modality: Option<Modality>, source: &str) -> rusqlite::Result<Option<String>> {
        if dedup::is_generic_term(name_raw) {
            return Ok(None);
        }
        let m = self.dict.lookup(name_raw, inn, codes, synonyms);
        let (id, created) = match &m.canonical_id {
            Some(id) => {
                self.report.molecules_matched += 1;
                (id.clone(), false)
            }
            None => {
                let display = inn.map(str::to_string).unwrap_or_else(|| dedup::strip_name(name_raw));
                let mut id = dedup::new_canonical_id(&display);
                if self.conn.query_row("SELECT 1 FROM molecules WHERE canonical_id = ?1", [&id], |_| Ok(())).optional()?.is_some() {
                    id = format!("{id}_{staged_id}");
                }
                let mut all_codes: Vec<String> = codes.to_vec();
                if dedup::looks_like_code(&display) && !all_codes.iter().any(|c| dedup::norm_key(c) == dedup::norm_key(&display)) {
                    all_codes.push(display.clone());
                }
                let inn_value = dedup::strip_name(&display).to_lowercase();
                let exists_inn = self.conn
                    .query_row("SELECT canonical_id FROM molecules WHERE lower(inn) = lower(?1)", [&inn_value], |r| r.get::<_, String>(0))
                    .optional()?;
                if let Some(existing) = exists_inn {
                    (existing, false)
                } else {
                    self.conn.execute(
                        "INSERT INTO molecules (canonical_id, inn, inn_ru, dev_codes_json, synonyms_json, modality, mechanism, target,
                                                izvarino_fit_score, dictionary_source, created_at, updated_at)
                         VALUES (?1, ?2, NULL, ?3, ?4, ?5, NULL, NULL, NULL, ?6, ?7, ?7)",
                        params![
                            id, inn_value, serde_json::to_string(&all_codes).unwrap_or_else(|_| "[]".into()),
                            serde_json::to_string(synonyms).unwrap_or_else(|_| "[]".into()),
                            modality.unwrap_or(Modality::Unspecified).as_str(),
                            format!("radar-core process: {source}; название в источнике «{name_raw}»; МНН не подтверждено словарём"),
                            self.now
                        ],
                    )?;
                    self.dict.add(&DictEntry { canonical_id: id.clone(), inn: inn_value, inn_ru: None, dev_codes: all_codes, synonyms: synonyms.to_vec() });
                    self.report.molecules_created += 1;
                    (id, true)
                }
            }
        };
        // Несколько кодов в одной записи — это комбинация, а не синонимы: не сливаем.
        let combination = codes.len() > 1;
        let mut id = id;
        for other in &m.conflicts {
            // Автослияние — только «молекула под кодом» ↔ «та же молекула под МНН» (обе созданы радаром).
            // Две молекулы с разными МНН никогда не сливаются автоматически.
            let code_named = |x: &str| -> rusqlite::Result<bool> {
                Ok(self.conn.query_row("SELECT inn FROM molecules WHERE canonical_id = ?1", [x], |r| r.get::<_, String>(0)).optional()?
                    .is_some_and(|inn| dedup::looks_like_code(&inn)))
            };
            let mergeable = !combination && self.is_auto(&id)? && self.is_auto(other)? && (code_named(&id)? != code_named(other)?);
            if mergeable {
                let (from, into) = if code_named(&id)? { (id.clone(), other.clone()) } else { (other.clone(), id.clone()) };
                self.merge(&from, &into)?;
                self.report.conflicts.push(format!("«{name_raw}»: {from} (код разработки) слита с {into} (МНН), ключ {}", m.key));
                id = into;
            } else {
                self.report.conflicts.push(format!("«{name_raw}»: {id} по {} ({}), но ключи указывают и на {other} — оставлено для проверки", m.rule.as_str(), m.key));
                self.conn.execute(
                    "INSERT OR IGNORE INTO molecule_links (staged_record_id, canonical_molecule_id, name_raw, match_rule, match_key, created_new)
                     VALUES (?1, ?2, ?3, 'CONFLICT', ?4, 0)",
                    params![staged_id, id, format!("{name_raw} ⇄ {other}"), m.key],
                )?;
            }
        }
        if !created && !combination {
            // Название записи становится синонимом только если сопоставление шло по единственному коду разработки.
            let alias = if m.rule == MatchRule::DevCode && codes.len() <= 1 { name_raw } else { "" };
            self.enrich(&id, alias, codes)?;
        }
        // Уточняем модальность, если в словаре она не определена.
        if let Some(mo) = modality {
            self.conn.execute(
                "UPDATE molecules SET modality = ?2, updated_at = ?3 WHERE canonical_id = ?1 AND modality = 'UNSPECIFIED'",
                params![id, mo.as_str(), self.now],
            )?;
        }
        self.conn.execute(
            "INSERT OR IGNORE INTO molecule_links (staged_record_id, canonical_molecule_id, name_raw, match_rule, match_key, created_new)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
            params![staged_id, id, name_raw, if created { MatchRule::New.as_str() } else { m.rule.as_str() }, m.key, created as i64],
        )?;
        Ok(Some(id))
    }

    /// Молекула создана автоматически (а не из словаря-эталона).
    fn is_auto(&self, id: &str) -> rusqlite::Result<bool> {
        Ok(self.conn
            .query_row("SELECT dictionary_source LIKE 'radar-core process%' FROM molecules WHERE canonical_id = ?1", [id], |r| r.get::<_, bool>(0))
            .optional()?
            .unwrap_or(false))
    }

    /// Добавляет в словарь молекулы новые коды и название из источника (для будущих сопоставлений).
    fn enrich(&mut self, id: &str, name_raw: &str, codes: &[String]) -> rusqlite::Result<()> {
        let (inn, codes_json, syn_json): (String, String, String) = self.conn.query_row(
            "SELECT inn, dev_codes_json, synonyms_json FROM molecules WHERE canonical_id = ?1", [id], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?;
        let mut all_codes: Vec<String> = serde_json::from_str(&codes_json).unwrap_or_default();
        let mut syn: Vec<String> = serde_json::from_str(&syn_json).unwrap_or_default();
        let mut changed = false;
        for c in codes {
            if !all_codes.iter().any(|x| dedup::norm_key(x) == dedup::norm_key(c)) {
                all_codes.push(c.clone());
                changed = true;
            }
        }
        let stripped = dedup::strip_name(name_raw);
        let k = dedup::norm_key(&stripped);
        if !name_raw.is_empty() && !dedup::is_generic_term(name_raw) && k.len() >= 3 && k != dedup::norm_key(&inn) && !all_codes.iter().any(|x| dedup::norm_key(x) == k) && !syn.iter().any(|x| dedup::norm_key(x) == k) {
            syn.push(stripped);
            changed = true;
        }
        if changed {
            self.conn.execute(
                "UPDATE molecules SET dev_codes_json = ?2, synonyms_json = ?3, updated_at = ?4 WHERE canonical_id = ?1",
                params![id, serde_json::to_string(&all_codes).unwrap_or_else(|_| "[]".into()), serde_json::to_string(&syn).unwrap_or_else(|_| "[]".into()), self.now],
            )?;
            self.dict.add(&DictEntry { canonical_id: id.into(), inn, inn_ru: None, dev_codes: all_codes, synonyms: syn });
        }
        Ok(())
    }

    /// Сливает автоматически созданную молекулу `from` в `into` (дубль, найденный по коду/МНН).
    fn merge(&mut self, from: &str, into: &str) -> rusqlite::Result<()> {
        let (inn, codes_json, syn_json): (String, String, String) = self.conn.query_row(
            "SELECT inn, dev_codes_json, synonyms_json FROM molecules WHERE canonical_id = ?1", [from], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?;
        let codes: Vec<String> = serde_json::from_str(&codes_json).unwrap_or_default();
        let syn: Vec<String> = serde_json::from_str(&syn_json).unwrap_or_default();
        for sql in [
            "UPDATE trials SET canonical_molecule_id = ?2 WHERE canonical_molecule_id = ?1",
            "UPDATE OR IGNORE trial_molecules SET canonical_molecule_id = ?2 WHERE canonical_molecule_id = ?1",
            "DELETE FROM trial_molecules WHERE canonical_molecule_id = ?1",
            "UPDATE OR IGNORE events SET canonical_molecule_id = ?2 WHERE canonical_molecule_id = ?1",
            "DELETE FROM events WHERE canonical_molecule_id = ?1",
            "UPDATE molecule_links SET canonical_molecule_id = ?2 WHERE canonical_molecule_id = ?1",
            "UPDATE OR IGNORE rf_context SET canonical_molecule_id = ?2 WHERE canonical_molecule_id = ?1",
            "DELETE FROM rf_context WHERE canonical_molecule_id = ?1",
            "UPDATE OR IGNORE rf_registration_molecules SET canonical_molecule_id = ?2 WHERE canonical_molecule_id = ?1",
            "DELETE FROM rf_registration_molecules WHERE canonical_molecule_id = ?1",
        ] {
            if sql.contains("?2") {
                self.conn.execute(sql, params![from, into])?;
            } else {
                self.conn.execute(sql, params![from])?;
            }
        }
        self.conn.execute("DELETE FROM molecules WHERE canonical_id = ?1", [from])?;
        self.enrich(into, &inn, &codes)?;
        for s in syn {
            self.enrich(into, &s, &[])?;
        }
        self.dict = load_dictionary(self.conn)?;
        self.report.molecules_merged += 1;
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    fn event(&mut self, trial_id: Option<&str>, molecule: Option<&str>, raw_id: i64, t: EventType, rec: &StagedRecord,
             event_date: Option<String>, reason: String) -> rusqlite::Result<()> {
        let n = self.conn.execute(
            "INSERT OR IGNORE INTO events (trial_id, canonical_molecule_id, raw_record_id, event_type, event_date, publication_date,
                                           load_date, priority_delta, reason, source_url)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
            params![
                trial_id, molecule, raw_id, t.as_str(), event_date,
                rec.publication_date.map(|d| d.to_string()), rec.load_date, event_weight(t), reason, rec.source_url
            ],
        )?;
        self.report.events_created += n;
        Ok(())
    }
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

fn process_trial(ctx: &mut Ctx, staged_id: i64, raw_id: i64, rec: &StagedRecord, t: &StagedTrial) -> rusqlite::Result<()> {
    let trial_id = format!("{}:{}", t.registry, t.registry_id);
    // Молекулы вмешательств (комбинации разбиваются на компоненты).
    let mut linked: Vec<(String, ArmRole, String)> = Vec::new();
    for iv in &rec.interventions {
        let parts = dedup::split_combination(&iv.name_raw);
        let single = parts.len() == 1;
        for part in parts {
            let inn = if single { iv.inn.as_deref() } else { None };
            let codes = if single { iv.dev_codes.clone() } else { vec![] };
            let syn = if single { iv.synonyms.clone() } else { vec![] };
            if let Some(id) = ctx.resolve(staged_id, &part, inn, &codes, &syn, iv.modality_hint, &rec.external_id)? {
                if !linked.iter().any(|(x, _, _)| *x == id) {
                    linked.push((id, iv.arm_role, part.clone()));
                }
            }
        }
    }
    // Слияние дублей внутри записи могло удалить ранее найденную молекулу.
    let mut kept = Vec::new();
    for l in linked {
        if ctx.conn.query_row("SELECT 1 FROM molecules WHERE canonical_id = ?1", [&l.0], |_| Ok(())).optional()?.is_some() {
            kept.push(l);
        }
    }
    let linked = kept;
    // Исследуемая молекула: первая из экспериментальной группы, которой нет в контроле.
    let primary = linked
        .iter()
        .find(|(_, r, _)| *r == ArmRole::Experimental)
        .or_else(|| linked.iter().find(|(_, r, _)| matches!(r, ArmRole::Unspecified)))
        .or_else(|| linked.first())
        .cloned();
    // Правило выбора хранится тогда и только тогда, когда молекула определена (контракт trials).
    let molecule_rule: Option<String> = primary.as_ref().map(|(_, role, name)| format!("первое вмешательство с ролью {role}: «{name}»"));
    let (node, cstatus, crule) = match &t.cohort_hint {
        Some(h) => (h.node_id.clone(), h.status.as_str().to_string(), h.rule.clone()),
        None => (None, "UNMAPPED".into(), "подсказка когорты не передана".into()),
    };
    // Узел когорты должен существовать в справочнике маршрута.
    let node = match node {
        Some(n) if ctx.conn.query_row("SELECT 1 FROM cohort_nodes WHERE node_id = ?1", [&n], |_| Ok(())).optional()?.is_some() => Some(n),
        _ => None,
    };
    let cstatus = if node.is_none() { "UNMAPPED".to_string() } else { cstatus };
    let endpoints_json = serde_json::to_string(&t.endpoints).unwrap_or_else(|_| "[]".into());
    let safety_json = serde_json::json!({ "grade3plus_events": t.safety_events }).to_string();
    let prev_status: Option<Option<String>> = ctx.conn
        .query_row("SELECT overall_status FROM trials WHERE id = ?1", [&trial_id], |r| r.get(0))
        .optional()?;
    ctx.conn.execute(
        "INSERT INTO trials (id, raw_record_id, canonical_molecule_id, molecule_rule, registry, registry_id, acronym, nct_ids_json, phase, phase_raw,
                             design_note, disease_area, disease_state, disease_state_raw, population, experimental_arm, control_arm,
                             cohort_node_id, cohort_status, cohort_rule, n_enrolled, endpoints_json, safety_json, limitations, comparability_note,
                             source_url, publication_years, event_date, publication_date, load_date, check_date, data_kind,
                             title, overall_status, why_stopped, sponsor, countries_json, last_update_date, staged_record_id)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, NULL, ?11, ?12, NULL, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20, ?21, NULL, ?22,
                 ?23, NULL, ?24, ?25, ?26, NULL, ?27, ?28, ?29, ?30, ?31, ?32, ?33, ?34)
         ON CONFLICT(id) DO UPDATE SET raw_record_id = excluded.raw_record_id, canonical_molecule_id = excluded.canonical_molecule_id,
             molecule_rule = excluded.molecule_rule, phase = excluded.phase, phase_raw = excluded.phase_raw, disease_area = excluded.disease_area,
             disease_state = excluded.disease_state, cohort_node_id = excluded.cohort_node_id, cohort_status = excluded.cohort_status,
             cohort_rule = excluded.cohort_rule, n_enrolled = excluded.n_enrolled, endpoints_json = excluded.endpoints_json,
             event_date = excluded.event_date, publication_date = excluded.publication_date, load_date = excluded.load_date,
             overall_status = excluded.overall_status, why_stopped = excluded.why_stopped, countries_json = excluded.countries_json,
             last_update_date = excluded.last_update_date, staged_record_id = excluded.staged_record_id",
        params![
            trial_id, raw_id, primary.as_ref().map(|p| p.0.clone()), molecule_rule, t.registry.as_str(), t.registry_id, t.acronym,
            serde_json::to_string(&std::iter::once(t.registry_id.clone()).filter(|x| x.starts_with("NCT"))
                .chain(t.secondary_ids.iter().filter(|x| x.starts_with("NCT")).cloned()).collect::<Vec<_>>()).unwrap_or_else(|_| "[]".into()),
            t.phase.as_str(), t.phase_raw,
            t.disease_area.clone().unwrap_or_else(|| "unspecified".into()), t.disease_state_hint.map(|d| d.as_str()),
            t.conditions.join("; "),
            rec.interventions.iter().filter(|i| matches!(i.arm_role, ArmRole::Experimental | ArmRole::BothArms)).map(|i| i.name_raw.clone()).collect::<Vec<_>>().join(" + "),
            {
                // Контроль — по исходным названиям (включая плацебо, которое молекулой не считается).
                let c: Vec<String> = rec.interventions.iter().filter(|i| i.arm_role == ArmRole::Control).map(|i| i.name_raw.clone()).collect();
                if c.is_empty() { None } else { Some(c.join(" + ")) }
            },
            node, cstatus, crule,
            t.enrollment.as_ref().and_then(|e| e.count),
            endpoints_json, safety_json,
            "Данные реестра: результаты не сравниваются с другими КИ без проверки популяции, дизайна и типа конечной точки.",
            rec.source_url, rec.event_date.map(|d| d.to_string()), rec.publication_date.map(|d| d.to_string()), rec.load_date,
            rec.data_kind.as_str(), t.title, t.overall_status.as_str(), t.why_stopped, t.sponsor,
            serde_json::to_string(&t.countries).unwrap_or_else(|_| "[]".into()), t.last_update_date.map(|d| d.to_string()), staged_id
        ],
    )?;
    ctx.report.trials_upserted += 1;
    ctx.conn.execute("DELETE FROM trial_endpoints WHERE trial_id = ?1", [&trial_id])?;
    for e in &t.endpoints {
        ctx.conn.execute(
            "INSERT OR IGNORE INTO trial_endpoints (trial_id, endpoint_code, progression_kind, endpoint_label_raw, status, value, unit, ci_low, ci_high,
                ci_level, denominator, median_experimental, median_control, median_unit, median_exp_not_reached, median_ctrl_not_reached, quote, parse_rule, data_kind, source_url)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20)",
            params![
                trial_id, e.endpoint_code.as_str(), e.progression_kind.map(|p| p.as_str()), e.endpoint_label_raw, e.value.status.as_str(),
                e.value.value, e.value.unit, e.value.ci_low, e.value.ci_high, e.ci_level, e.value.denominator, e.median_experimental,
                e.median_control, e.median_unit, e.median_exp_not_reached.map(|b| b as i64), e.median_ctrl_not_reached.map(|b| b as i64),
                e.value.quote, e.parse_rule, e.data_kind.as_str(), e.value.source_url
            ],
        )?;
    }
    for (mol, role, name) in &linked {
        ctx.conn.execute(
            "INSERT OR REPLACE INTO trial_molecules (trial_id, canonical_molecule_id, arm_role, role_note, match_rule) VALUES (?1, ?2, ?3, ?4, ?5)",
            params![trial_id, mol, role.as_str(), format!("«{name}»"), "radar-core dedup (см. molecule_links)"],
        )?;
    }

    // --- события ----------------------------------------------------------------
    let mol = primary.as_ref().map(|p| p.0.as_str());
    let ev_date = rec.event_date.map(|d| d.to_string());
    let status_changed = prev_status.as_ref().is_some_and(|p| p.as_deref() != Some(t.overall_status.as_str()));
    let label = format!("{} ({}, {})", t.registry_id, t.phase, t.overall_status);
    let same = |d: Option<crate::models::PartialDate>| d.is_some() && d == rec.event_date;
    match t.overall_status {
        TrialStatus::Terminated => {
            let why = t.why_stopped.clone().unwrap_or_else(|| "причина не указана".into());
            ctx.event(Some(&trial_id), mol, raw_id, EventType::TrialTerminated, rec, ev_date.clone(), format!("КИ {label} прекращено: «{why}»"))?;
        }
        TrialStatus::Suspended => ctx.event(Some(&trial_id), mol, raw_id, EventType::TrialSuspended, rec, ev_date.clone(), format!("КИ {label} приостановлено"))?,
        TrialStatus::Withdrawn => ctx.event(Some(&trial_id), mol, raw_id, EventType::TrialWithdrawn, rec, ev_date.clone(), format!("КИ {label} отозвано до набора"))?,
        _ => {}
    }
    if same(t.results_first_posted_date) {
        let (et, what) = if t.overall_status == TrialStatus::Completed { (EventType::FinalResults, "итоговые") } else { (EventType::InterimResults, "промежуточные") };
        ctx.event(Some(&trial_id), mol, raw_id, et, rec, ev_date.clone(), format!("{label}: в реестре опубликованы {what} результаты"))?;
    } else if same(t.first_posted_date) {
        let target_pop = phase_rank(t.phase) >= 3 && node.is_some();
        let (et, why) = if target_pop {
            (EventType::Phase2TargetPopulationStart, format!("новое КИ {label} в целевой когорте «{}»", t.cohort_hint.as_ref().and_then(|h| h.node_id.clone()).unwrap_or_default()))
        } else {
            (EventType::NewProtocol, format!("новый протокол {label}"))
        };
        ctx.event(Some(&trial_id), mol, raw_id, et, rec, ev_date.clone(), why)?;
    } else if same(t.start_date) && matches!(t.overall_status, TrialStatus::Recruiting | TrialStatus::EnrollingByInvitation) {
        ctx.event(Some(&trial_id), mol, raw_id, EventType::RecruitmentStart, rec, ev_date.clone(), format!("{label}: начат набор"))?;
    } else if status_changed || prev_status.is_none() && !matches!(t.overall_status, TrialStatus::Terminated | TrialStatus::Suspended | TrialStatus::Withdrawn) {
        ctx.event(Some(&trial_id), mol, raw_id, EventType::StatusChange, rec, ev_date, format!("{label}: обновление записи реестра"))?;
    }
    Ok(())
}

fn process_regulatory(ctx: &mut Ctx, staged_id: i64, raw_id: i64, rec: &StagedRecord) -> rusqlite::Result<()> {
    let r = rec.regulatory.as_ref().expect("checked by problems()");
    for iv in &rec.interventions {
        if let Some(id) = ctx.resolve(staged_id, &iv.name_raw, iv.inn.as_deref(), &iv.dev_codes, &iv.synonyms, iv.modality_hint, &rec.external_id)? {
            let reason = format!(
                "{} {}: {} {}{}",
                r.authority, r.action, r.application_number.clone().unwrap_or_default(),
                r.product_name.clone().unwrap_or_default(),
                r.sponsor.as_ref().map(|s| format!(" ({s})")).unwrap_or_default()
            );
            ctx.event(None, Some(&id), raw_id, r.action, rec, rec.event_date.map(|d| d.to_string()), reason)?;
        }
    }
    Ok(())
}

fn process_publication(ctx: &mut Ctx, raw_id: i64, rec: &StagedRecord) -> rusqlite::Result<()> {
    let p = rec.publication.as_ref().expect("checked by problems()");
    let mut linked = false;
    for reg_id in &p.linked_registry_ids {
        let hit: Option<(String, Option<String>, String)> = ctx.conn
            .query_row(
                "SELECT id, canonical_molecule_id, phase FROM trials WHERE registry_id = ?1 OR EXISTS (SELECT 1 FROM json_each(nct_ids_json) WHERE value = ?1)",
                [reg_id], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .optional()?;
        if let Some((trial_id, mol, phase)) = hit {
            linked = true;
            let et = if phase == "PHASE1" || phase == "EARLY_PHASE1" { EventType::FirstInHumanData } else { EventType::InterimResults };
            let date = rec.publication_date.map(|d| d.to_string());
            ctx.event(Some(&trial_id), mol.as_deref(), raw_id, et, rec, date,
                      format!("публикация PMID {}: «{}» ({reg_id})", p.pmid.clone().unwrap_or_default(), p.title.chars().take(120).collect::<String>()))?;
        }
    }
    if linked { ctx.report.publications_linked += 1 } else { ctx.report.publications_unlinked += 1 }
    Ok(())
}

fn process_rf(ctx: &mut Ctx, staged_id: i64, rec: &StagedRecord) -> rusqlite::Result<()> {
    let r = rec.rf_registration.as_ref().expect("checked by problems()");
    let m = ctx.dict.lookup(&r.inn_raw, None, &[], &[]);
    let Some(id) = m.canonical_id else { return Ok(()) };
    ctx.conn.execute(
        "INSERT OR IGNORE INTO molecule_links (staged_record_id, canonical_molecule_id, name_raw, match_rule, match_key, created_new) VALUES (?1, ?2, ?3, ?4, ?5, 0)",
        params![staged_id, id, r.inn_raw, m.rule.as_str(), m.key],
    )?;
    ctx.conn.execute(
        "INSERT INTO rf_context (canonical_molecule_id, grls_status, updated_at, source_note) VALUES (?1, ?2, ?3, ?4)
         ON CONFLICT(canonical_molecule_id) DO UPDATE SET grls_status = excluded.grls_status, updated_at = excluded.updated_at,
             source_note = excluded.source_note
         WHERE rf_context.grls_status IN ('NOT_VERIFIED', 'UNKNOWN') OR excluded.grls_status = 'REGISTERED'",
        params![id, r.grls_status.as_str(), ctx.now, format!("ГРЛС ({}): {} — {}", rec.external_id, r.status_raw, rec.source_url)],
    )?;
    Ok(())
}

/// Обрабатывает все записи буфера в статусе PENDING (или только одного среза).
pub fn process(conn: &mut Connection, snapshot: Option<&str>) -> Result<ProcessReport, Box<dyn std::error::Error>> {
    let tx = conn.transaction()?;
    let pending: Vec<(i64, i64, String)> = {
        let mut stmt = tx.prepare(
            "SELECT id, raw_record_id, normalized_json FROM staged_records
             WHERE status = 'PENDING' AND (?1 IS NULL OR snapshot_id = ?1) ORDER BY id",
        )?;
        let rows = stmt.query_map([snapshot], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?.collect::<Result<_, _>>()?;
        rows
    };
    let mut ctx = Ctx { conn: &tx, dict: load_dictionary(&tx)?, report: ProcessReport::default(), now: now_utc_iso() };
    // Сначала реестры КИ, затем регуляторы и публикации: публикации ссылаются на КИ.
    let mut order: Vec<(u8, i64, i64, StagedRecord)> = Vec::new();
    for (id, raw_id, json) in pending {
        let rec: Result<StagedRecord, _> = serde_json::from_str(&json);
        let problems = match &rec {
            Ok(r) => r.problems(),
            Err(e) => vec![format!("не разбирается контрактом: {e}")],
        };
        if !problems.is_empty() {
            let reason = problems.join("; ");
            ctx.conn.execute("UPDATE staged_records SET status = 'REJECTED', reject_reason = ?2, processed_at = ?3 WHERE id = ?1", params![id, reason, ctx.now])?;
            ctx.report.rejected += 1;
            if ctx.report.rejected_reasons.len() < 20 {
                ctx.report.rejected_reasons.push(format!("#{id}: {reason}"));
            }
            continue;
        }
        let rec = rec.expect("checked");
        let rank = match rec.record_kind {
            RecordKind::Trial => 0,
            RecordKind::RegulatoryAction => 1,
            RecordKind::RfRegistration => 2,
            RecordKind::Publication => 3,
        };
        order.push((rank, id, raw_id, rec));
    }
    order.sort_by_key(|o| (o.0, o.1));
    for (_, id, raw_id, rec) in &order {
        let res = match rec.record_kind {
            RecordKind::Trial => process_trial(&mut ctx, *id, *raw_id, rec, rec.trial.as_ref().expect("checked")),
            RecordKind::RegulatoryAction => process_regulatory(&mut ctx, *id, *raw_id, rec),
            RecordKind::Publication => process_publication(&mut ctx, *raw_id, rec),
            RecordKind::RfRegistration => process_rf(&mut ctx, *id, rec),
        };
        res.map_err(|e| format!("staged_records #{id} ({} {}): {e}", rec.source, rec.external_id))?;
        ctx.conn.execute("UPDATE staged_records SET status = 'PROCESSED', processed_at = ?2 WHERE id = ?1", params![id, ctx.now])?;
        ctx.report.processed += 1;
    }
    let report = std::mem::take(&mut ctx.report);
    drop(ctx);
    tx.commit()?;
    Ok(report)
}
