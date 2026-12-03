//! Интеграционная проверка эталонной БД, собранной `radar-ingest/seed_prostate.py`.
//!
//! Тест читает `data/radar.db` (или путь из `RADAR_DB_PATH`). Если БД ещё не
//! собрана, тест пропускается с сообщением — unit-тесты контракта при этом
//! выполняются всегда.

use radar_core::db::{Db, Severity};
use radar_core::models::*;
use std::path::PathBuf;

fn reference_db() -> Option<Db> {
    let path = std::env::var_os("RADAR_DB_PATH")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../data/radar.db"));
    if !path.exists() {
        eprintln!("пропуск: {} не найдена — запустите python radar-ingest/seed_prostate.py", path.display());
        return None;
    }
    Some(Db::open(&path).expect("открытие БД"))
}

#[test]
fn reference_db_passes_contract_validation() {
    let Some(db) = reference_db() else { return };
    let rep = db.validate().expect("валидация");
    let errors: Vec<_> = rep.issues.iter().filter(|i| i.severity == Severity::Error).collect();
    assert!(errors.is_empty(), "ошибки контракта: {errors:#?}");
}

#[test]
fn reference_db_has_all_seven_sheets_loaded() {
    let Some(db) = reference_db() else { return };
    let counts: std::collections::HashMap<_, _> = db.table_counts().unwrap().into_iter().collect();
    // В рабочей БД кроме эталона лежат еженедельные срезы: считаем только строки эталона.
    let n = |sql: &str| -> i64 { db.conn().query_row(sql, [], |r| r.get(0)).unwrap() };
    assert_eq!(n("SELECT COUNT(*) FROM trials WHERE registry = 'REFERENCE'"), 35, "лист «Исследования»");
    assert_eq!(n("SELECT COUNT(*) FROM trial_endpoints WHERE trial_id IN (SELECT id FROM trials WHERE registry = 'REFERENCE')"), 35 * 5);
    assert_eq!(n("SELECT COUNT(*) FROM molecules WHERE dictionary_source NOT LIKE 'radar-core process%'"), 28, "лист «Препараты»");
    assert_eq!(counts["rf_registrations"], 17, "лист «Регистрация РФ»");
    assert_eq!(counts["endpoint_definitions"], 20, "лист «Критерии»");
    assert_eq!(counts["rf_epidemiology"], 13, "лист «РФ 2024»");
    assert_eq!(counts["reference_rules"], 11, "лист «Как использовать»");
    assert!(counts["pe_example_cells"] > 0, "лист «Пример ФЭ»");
}

#[test]
fn reference_trials_roundtrip_into_strict_types() {
    let Some(db) = reference_db() else { return };
    let latitude = db.get_trial("KI-01").unwrap().expect("KI-01");
    assert_eq!(latitude.acronym.as_deref(), Some("LATITUDE"));
    assert_eq!(latitude.phase, Phase::Phase3);
    assert_eq!(latitude.disease_state, Some(DiseaseState::Mhspc));
    assert!(!latitude.comparability_note.is_empty());

    let eps = db.trial_endpoints("KI-01").unwrap();
    let pfs = eps.iter().find(|e| e.endpoint_code == EndpointCode::Pfs).unwrap();
    assert_eq!(pfs.progression_kind, Some(ProgressionKind::Rpfs));
    assert_eq!(pfs.value.value, Some(0.47));
    assert_eq!((pfs.median_experimental, pfs.median_control), (Some(33.0), Some(14.8)));
    let orr = eps.iter().find(|e| e.endpoint_code == EndpointCode::Orr).unwrap();
    assert_eq!(orr.value.status, EndpointStatus::NotExtracted);
    assert_eq!(orr.value.value, None);
}

#[test]
fn reference_medians_cannot_be_ranked_across_trials_without_waiver() {
    let Some(db) = reference_db() else { return };
    let a = db.trial_endpoints("KI-09").unwrap(); // COU-AA-301
    let b = db.trial_endpoints("KI-10").unwrap(); // COU-AA-302
    let os = |v: &[TrialEndpoint]| v.iter().find(|e| e.endpoint_code == EndpointCode::Os).unwrap().clone();
    let (a, b) = (os(&a), os(&b));
    let err = rank_medians_across_trials(&[("KI-09", &a), ("KI-10", &b)], None).unwrap_err();
    assert!(matches!(err, ComparabilityError::CrossTrialRankingForbidden { .. }));
}
