//! Дедупликация молекул между реестрами (США, Япония, Китай) с логом причин.
//!
//! Правила (все детерминированные, порядок = приоритет):
//! 1. **Код разработки.** Коды нормализуются (`BAY-1841788` ≡ `BAY 1841788` ≡ `bay1841788`)
//!    и сравниваются со словарём `molecules.dev_codes_json`.
//! 2. **МНН.** Название без солей и лекарственной формы (`olaparib tablets`,
//!    `Abiraterone acetate` → `OLAPARIB`, `ABIRATERONE`) сравнивается с `inn` и `inn_ru`.
//! 3. **Синоним.** Торговые и прочие названия — с `synonyms_json`.
//! 4. Совпадений нет — новая каноническая молекула (`mol_<имя>`), правило `NEW`.
//!
//! Если ключи одной записи указывают на разные молекулы, берётся совпадение
//! высшего приоритета, а расхождение возвращается как конфликт (стоп-фактор
//! `CONFLICTING_SOURCES` в скоринге). Общие названия («chemotherapy»,
//! «standard of care») молекулами не считаются.

use std::collections::BTreeMap;

/// Соли, эфиры и формы выпуска, которые не меняют действующее вещество.
const SALT_WORDS: &[&str] = &[
    "HYDROCHLORIDE", "HCL", "DIHYDROCHLORIDE", "MESYLATE", "MESILATE", "DIMESYLATE", "TOSYLATE", "SODIUM",
    "POTASSIUM", "CALCIUM", "ACETATE", "MALEATE", "CITRATE", "SULFATE", "SULPHATE", "PHOSPHATE", "FUMARATE",
    "SUCCINATE", "TARTRATE", "BESYLATE", "BROMIDE", "CHLORIDE", "MONOHYDRATE", "HYDRATE", "TABLETS", "TABLET",
    "CAPSULES", "CAPSULE", "INJECTION", "INFUSION", "ORAL", "SOLUTION", "FOR", "IV", "SC", "PO", "MG", "KG",
    "FILM", "COATED", "EXTENDED", "RELEASE", "GENERIC", "DRUG", "THE", "OF", "AND",
    "INJECTABLE", "TREATMENT", "THERAPY", "NEOADJUVANT", "ADJUVANT", "MAINTENANCE", "ARM", "REGIMEN", "DOSE",
    "DOSING", "ADMINISTERED", "ESCALATION", "DEESCALATION", "INTERMITTENT", "CONTINUOUS", "TRANSDERMAL", "LOW", "HIGH", "COHORT", "PART", "MONOTHERAPY", "COMBINATION", "ONLY", "ALONE", "DAILY", "WEEKLY",
];

/// Общие названия, которые не являются молекулой.
const GENERIC_TERMS: &[&str] = &[
    "PLACEBO", "STANDARDOFCARE", "SOC", "BESTSUPPORTIVECARE", "CHEMOTHERAPY", "INVESTIGATORSCHOICE",
    "PHYSICIANSCHOICE", "TREATMENTOFPHYSICIANSCHOICE", "STANDARDTHERAPY", "STANDARDTREATMENT", "RADIOTHERAPY",
    "RADIATIONTHERAPY", "SURGERY", "ADT", "ANDROGENDEPRIVATIONTHERAPY", "HORMONETHERAPY", "IMMUNOTHERAPY",
    "LHRHAGONIST", "LHRHAGONISTS", "GNRHAGONIST", "GNRHANALOG", "GNRHANALOGUE", "LHRHANALOG", "GONADOTROPINRELEASINGHORMONEANALOG",
    "ANTIANDROGEN", "ANDROGENRECEPTORINHIBITOR", "ARPI", "ARSI", "PARPINHIBITOR", "TAXANE", "PLATINUM", "BISPHOSPHONATE",
    "ANTIVEGF", "ANTIPD1", "ANTIPDL1", "RESCUEMEDICATION", "GLP1RA", "GLP1RECEPTORAGONIST", "CHECKPOINTINHIBITOR",
    "SGLT2INHIBITOR", "STATIN", "INSULIN", "BACKGROUNDTHERAPY", "STANDARDOFCARETHERAPY",
    "ACTIVE", "ACTIVEDRUG", "ACTIVEARM", "STUDYMEDICATION", "STUDYTREATMENT", "EXPERIMENTALDRUG",
    "FORMULATION", "REFERENCEFORMULATION", "TESTFORMULATION", "TESTPRODUCT", "REFERENCEPRODUCT",
    "SALINE", "NORMALSALINE", "VEHICLE", "OBSERVATION", "USUALCARE", "CONTROL", "STUDYDRUG", "INVESTIGATIONALPRODUCT",
];

/// Ключ сравнения: только буквы и цифры, верхний регистр (латиница и кириллица).
pub fn norm_key(s: &str) -> String {
    s.chars().filter(|c| c.is_alphanumeric()).flat_map(|c| c.to_uppercase()).collect()
}

/// Метка изотопа: «177Lu», «Lu-177», «Ac225».
fn is_isotope_token(w: &str) -> bool {
    let w = w.replace('-', "");
    let digits = w.chars().filter(|c| c.is_ascii_digit()).count();
    let letters = w.chars().filter(|c| c.is_ascii_alphabetic()).count();
    let lead_digits = w.chars().take_while(|c| c.is_ascii_digit()).count();
    (1..=3).contains(&digits) && (1..=2).contains(&letters) && (lead_digits == digits || w.chars().rev().take_while(|c| c.is_ascii_digit()).count() == digits)
}

/// Название без солей/форм и без скобок: «Abiraterone Acetate 250 mg tablets» → «ABIRATERONE».
pub fn strip_name(name: &str) -> String {
    let no_paren: String = {
        let mut depth = 0;
        name.chars().filter(|c| {
            match c {
                '(' | '[' => { depth += 1; false }
                ')' | ']' => { depth = (depth - 1).max(0); false }
                _ => depth == 0,
            }
        }).collect()
    };
    // «JNJ 64007957» → «JNJ-64007957»: код разработки с пробелом не теряет цифры.
    let raw_words: Vec<&str> = no_paren.split_whitespace().collect();
    let mut glued: Vec<String> = Vec::new();
    let mut i = 0;
    while i < raw_words.len() {
        let w = raw_words[i];
        let next = raw_words.get(i + 1).copied().unwrap_or("");
        if (2..=5).contains(&w.len()) && w.chars().all(|c| c.is_ascii_uppercase()) && next.len() >= 3 && next.chars().all(|c| c.is_ascii_digit()) {
            glued.push(format!("{w}-{next}"));
            i += 2;
        } else {
            glued.push(w.to_string());
            i += 1;
        }
    }
    // «relugolix-neoadjuvant» → «relugolix neoadjuvant»; коды с дефисом («ODM-201») не трогаем.
    let glued: Vec<String> = glued.into_iter().map(|w| {
        let parts: Vec<&str> = w.split('-').collect();
        if parts.len() > 1 && parts.iter().all(|p| p.len() >= 4 && p.chars().all(|c| c.is_alphabetic())) { parts.join(" ") } else { w }
    }).collect();
    let no_paren = glued.join(" ");
    let words: Vec<&str> = no_paren
        .split(|c: char| c.is_whitespace() || c == ',' || c == '/')
        .map(|w| w.trim_matches(|c: char| !c.is_alphanumeric()))
        .filter(|w| !w.is_empty())
        .filter(|w| !SALT_WORDS.contains(&w.to_uppercase().as_str()))
        .filter(|w| !w.chars().all(|c| c.is_ascii_digit() || c == '.'))
        .collect();
    if words.len() == 1 && looks_like_code(words[0]) {
        return words[0].to_string();
    }
    // Метки изотопов («Lu 177», «177Lu») — не часть МНН, если остаётся основное название.
    let core: Vec<&str> = words.iter().copied()
        .filter(|w| !(is_isotope_token(w) || (w.len() <= 2 && w.chars().all(|c| c.is_ascii_alphabetic()))))
        .collect();
    if core.is_empty() { words.join(" ") } else { core.join(" ") }
}

/// Содержимое скобок: «Darolutamide (ODM-201)» → ["ODM-201"].
pub fn parenthesized(name: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut depth = 0;
    for c in name.chars() {
        match c {
            '(' | '[' => { depth += 1; if depth == 1 { cur.clear(); continue; } }
            ')' | ']' => { depth -= 1; if depth == 0 { let t = cur.trim().to_string(); if !t.is_empty() { out.push(t); } continue; } }
            _ => {}
        }
        if depth >= 1 { cur.push(c); }
    }
    out
}

/// Разбивает комбинацию «A + B», «A plus B» на компоненты.
pub fn split_combination(name: &str) -> Vec<String> {
    let mut parts = vec![name.to_string()];
    for sep in [" + ", "+", " plus ", " PLUS ", " Plus ", " in combination with ", " combined with ", " with ", " or ", ", ", " and "] {
        parts = parts.iter().flat_map(|p| p.split(sep).map(str::to_string).collect::<Vec<_>>()).collect();
    }
    parts.into_iter().map(|p| p.trim().to_string()).filter(|p| !p.is_empty()).collect()
}

/// Фрагменты, по которым вмешательство — не молекула («Investigator's choice of …», «Standard of care …»).
const GENERIC_FRAGMENTS: &[&str] = &["SBRT", "RADIOTHERAPY", "RADIATION", "BRACHYTHERAPY", "PROSTATECTOMY", "SURGERY",
    "PROCEDURE", "EXTRACT", "ANALOGUE", "ANDROGENDEPRIVATION", "SUPPLEMENT", "IMAGING", "PETCT", "BIOPSY", "EXERCISE", "DIETARY", "COUNSEL", "EDUCATION", "STANDARDCARE", "STANDARDOFCARE", "INVESTIGATORSCHOICE", "PHYSICIANSCHOICE", "PLACEBO",
    "SALINE", "BESTSUPPORTIVE", "USUALCARE", "BACKGROUNDTHERAPY", "STANDARDTREATMENT", "STANDARDTHERAPY"];

pub fn is_generic_term(name: &str) -> bool {
    let k = norm_key(&strip_name(name));
    let full = norm_key(name);
    k.is_empty() || k.len() < 3 || GENERIC_TERMS.contains(&k.as_str())
        || GENERIC_FRAGMENTS.iter().any(|f| k.contains(f) || full.contains(f))
}

/// Похоже ли название на код разработки (буквы + цифры, без пробелов в ядре).
pub fn looks_like_code(s: &str) -> bool {
    let k = norm_key(s);
    let has_digit = k.chars().any(|c| c.is_ascii_digit());
    let has_alpha = k.chars().any(|c| c.is_ascii_alphabetic());
    has_digit && has_alpha && k.len() <= 14 && !s.trim().contains(' ')
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum MatchRule {
    DevCode,
    Inn,
    Synonym,
    New,
}

impl MatchRule {
    pub fn as_str(self) -> &'static str {
        match self {
            MatchRule::DevCode => "DEV_CODE",
            MatchRule::Inn => "INN",
            MatchRule::Synonym => "SYNONYM",
            MatchRule::New => "NEW",
        }
    }
}

/// Запись словаря для сопоставления.
#[derive(Debug, Clone)]
pub struct DictEntry {
    pub canonical_id: String,
    pub inn: String,
    pub inn_ru: Option<String>,
    pub dev_codes: Vec<String>,
    pub synonyms: Vec<String>,
}

/// Индекс словаря: нормализованный ключ → (молекула, правило).
#[derive(Debug, Default)]
pub struct Dictionary {
    index: BTreeMap<(MatchRule, String), String>,
}

/// Результат сопоставления одного названия.
#[derive(Debug, Clone, PartialEq)]
pub struct Match {
    pub canonical_id: Option<String>,
    pub rule: MatchRule,
    pub key: String,
    /// Другие молекулы, на которые указывают ключи записи (конфликт).
    pub conflicts: Vec<String>,
}

impl Dictionary {
    pub fn new(entries: &[DictEntry]) -> Self {
        let mut d = Dictionary::default();
        for e in entries {
            d.add(e);
        }
        d
    }

    pub fn add(&mut self, e: &DictEntry) {
        let mut put = |rule, raw: &str| {
            let k = norm_key(raw);
            if k.len() >= 3 {
                self.index.entry((rule, k)).or_insert_with(|| e.canonical_id.clone());
            }
        };
        for c in &e.dev_codes {
            put(MatchRule::DevCode, c);
        }
        put(MatchRule::Inn, &e.inn);
        put(MatchRule::Inn, &strip_name(&e.inn));
        if let Some(ru) = &e.inn_ru {
            put(MatchRule::Inn, ru);
        }
        for s in &e.synonyms {
            put(MatchRule::Synonym, s);
        }
    }

    /// Ключи одной записи источника по приоритету правил.
    pub fn candidate_keys(name_raw: &str, inn: Option<&str>, dev_codes: &[String], synonyms: &[String]) -> Vec<(MatchRule, String)> {
        let mut keys = Vec::new();
        for c in dev_codes.iter().filter(|c| !is_isotope_token(c)).cloned().chain(parenthesized(name_raw).into_iter().filter(|p| looks_like_code(p))) {
            keys.push((MatchRule::DevCode, norm_key(&c)));
        }
        if looks_like_code(&strip_name(name_raw)) {
            keys.push((MatchRule::DevCode, norm_key(&strip_name(name_raw))));
        }
        if let Some(i) = inn {
            keys.push((MatchRule::Inn, norm_key(&strip_name(i))));
        }
        keys.push((MatchRule::Inn, norm_key(&strip_name(name_raw))));
        keys.push((MatchRule::Synonym, norm_key(&strip_name(name_raw))));
        for p in parenthesized(name_raw).into_iter().filter(|p| !looks_like_code(p)) {
            keys.push((MatchRule::Inn, norm_key(&strip_name(&p))));
        }
        for s in synonyms {
            keys.push((MatchRule::Synonym, norm_key(s)));
            keys.push((MatchRule::Inn, norm_key(&strip_name(s))));
        }
        keys.retain(|(_, k)| k.len() >= 3);
        keys.dedup();
        keys
    }

    pub fn lookup(&self, name_raw: &str, inn: Option<&str>, dev_codes: &[String], synonyms: &[String]) -> Match {
        let keys = Self::candidate_keys(name_raw, inn, dev_codes, synonyms);
        let mut hits: Vec<(MatchRule, String, String)> = keys
            .iter()
            .filter_map(|(rule, k)| self.index.get(&(*rule, k.clone())).map(|id| (*rule, k.clone(), id.clone())))
            .collect();
        hits.sort_by(|a, b| a.0.cmp(&b.0));
        match hits.first() {
            Some((rule, key, id)) => {
                let mut conflicts: Vec<String> = hits.iter().map(|h| h.2.clone()).filter(|x| x != id).collect();
                conflicts.sort();
                conflicts.dedup();
                Match { canonical_id: Some(id.clone()), rule: *rule, key: key.clone(), conflicts }
            }
            None => Match {
                canonical_id: None,
                rule: MatchRule::New,
                key: keys.iter().find(|(r, _)| *r == MatchRule::Inn).or(keys.first()).map(|(_, k)| k.clone()).unwrap_or_default(),
                conflicts: vec![],
            },
        }
    }
}

/// Идентификатор новой молекулы: `mol_` + латиница/цифры через `_`.
pub fn new_canonical_id(name: &str) -> String {
    let base: String = strip_name(name)
        .to_lowercase()
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() { c } else { '_' })
        .collect();
    let base = base.split('_').filter(|s| !s.is_empty()).collect::<Vec<_>>().join("_");
    format!("mol_{}", if base.is_empty() { "unnamed".into() } else { base })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn dict() -> Dictionary {
        Dictionary::new(&[
            DictEntry {
                canonical_id: "mol_darolutamide".into(),
                inn: "darolutamide".into(),
                inn_ru: Some("даролутамид".into()),
                dev_codes: vec!["ODM-201".into(), "BAY-1841788".into()],
                synonyms: vec!["Nubeqa".into()],
            },
            DictEntry {
                canonical_id: "mol_abiraterone".into(),
                inn: "abiraterone".into(),
                inn_ru: None,
                dev_codes: vec!["CB7630".into()],
                synonyms: vec!["Zytiga".into()],
            },
        ])
    }

    #[test]
    fn dev_code_variants_match_across_registries() {
        let d = dict();
        for code in ["BAY 1841788", "bay1841788", "BAY-1841788"] {
            let m = d.lookup(code, None, &[], &[]);
            assert_eq!(m.canonical_id.as_deref(), Some("mol_darolutamide"), "{code}");
            assert_eq!(m.rule, MatchRule::DevCode);
        }
        let m = d.lookup("Darolutamide (ODM-201)", None, &[], &[]);
        assert_eq!(m.canonical_id.as_deref(), Some("mol_darolutamide"));
        assert_eq!(m.rule, MatchRule::DevCode);
    }

    #[test]
    fn salts_forms_and_russian_inn() {
        let d = dict();
        assert_eq!(d.lookup("Abiraterone Acetate 250 mg tablets", None, &[], &[]).canonical_id.as_deref(), Some("mol_abiraterone"));
        assert_eq!(d.lookup("Даролутамид", None, &[], &[]).canonical_id.as_deref(), Some("mol_darolutamide"));
        let m = d.lookup("NUBEQA", None, &[], &[]);
        assert_eq!(m.canonical_id.as_deref(), Some("mol_darolutamide"));
    }

    #[test]
    fn conflicting_keys_are_reported() {
        let d = dict();
        let m = d.lookup("Zytiga", None, &["ODM-201".into()], &[]);
        assert_eq!(m.canonical_id.as_deref(), Some("mol_darolutamide")); // код разработки важнее синонима
        assert_eq!(m.conflicts, vec!["mol_abiraterone".to_string()]);
    }

    #[test]
    fn unknown_molecule_gets_new_id_and_generic_terms_are_skipped() {
        let d = dict();
        let m = d.lookup("HRS-9531", None, &[], &[]);
        assert_eq!(m.rule, MatchRule::New);
        assert_eq!(new_canonical_id("HRS-9531 injection"), "mol_hrs_9531");
        assert!(is_generic_term("Standard of Care"));
        assert!(is_generic_term("Placebo"));
        assert!(!is_generic_term("Olaparib"));
        assert_eq!(split_combination("Olaparib + Abiraterone"), vec!["Olaparib", "Abiraterone"]);
        assert!(is_generic_term("LHRH agonist"));
        assert_eq!(strip_name("JNJ 64007957"), "JNJ-64007957");
        assert_eq!(strip_name("Relugolix-neoadjuvant treatment"), "Relugolix");
        assert_eq!(strip_name("Testosterone enanthate injectable"), "Testosterone enanthate");
        assert!(is_generic_term("SBRT all sites metastatic disease"));
        assert_eq!(new_canonical_id("JNJ 64007957"), "mol_jnj_64007957");
    }

    #[test]
    fn isotope_labels_do_not_split_radioligands() {
        let d = Dictionary::new(&[DictEntry {
            canonical_id: "mol_lutetium_177lu_vipivotide_tetraxetan".into(),
            inn: "lutetium (177Lu) vipivotide tetraxetan".into(),
            inn_ru: None,
            dev_codes: vec!["AAA617".into()],
            synonyms: vec![],
        }]);
        let m = d.lookup("Lutetium Lu 177 Vipivotide Tetraxetan", None, &["LU-177".into()], &[]);
        assert_eq!(m.canonical_id.as_deref(), Some("mol_lutetium_177lu_vipivotide_tetraxetan"));
        assert_eq!(m.rule, MatchRule::Inn);
    }
}
