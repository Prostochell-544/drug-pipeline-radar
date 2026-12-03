"""Детерминированные подсказки для ``StagedRecord``: коды разработки, модальность,
терапевтическая область, состояние РПЖ и узел маршрута пациента.

Здесь только «подсказки» (hints): сшивку молекул и окончательное решение
принимает ``radar-core process``. Каждое правило возвращает текст причины,
чтобы его можно было показать в досье.
"""
from __future__ import annotations

import re
from typing import Any

# Код разработки: 2–5 букв, затем дефис/пробел/ничего, затем 2–7 цифр, опц. суффикс.
# BAY-1841788, ODM-201, AZD2281, MK-3475, JNJ-56021927, HRS-9531, SHR-A1811, TAK-385.
DEV_CODE_RE = re.compile(r"\b([A-Z]{2,5}(?:-[A-Z0-9]{1,4})?[- ]?\d{2,7}[A-Z]?)\b")
_ISOTOPE_RE = re.compile(r"(LU|AC|RA|GA|Y|I|TC|PB|CU|ZR|IN|SM|SR|F|C|TB|BI|AT)-?\d{1,3}M?")
_NOT_CODES = {"PHASE", "COVID", "ECOG", "PSMA", "HER2", "CD19", "CD20", "CD38", "BCMA", "GLP1", "PD1", "PDL1"}

# Тип вмешательства CT.gov → модальность (только надёжные случаи).
CTGOV_TYPE_MODALITY = {
    "GENETIC": "GENE_THERAPY",
    "RADIATION": None,  # лучевая терапия — не продукт
    "BIOLOGICAL": None,  # слишком широкий класс: решаем по названию
    "DRUG": None,
}

_MODALITY_WORDS: list[tuple[str, str, str]] = [
    (r"car[- ]?t|chimeric antigen receptor|car-nk|\bnk cell|tumor[- ]infiltrating lymph|\btil\b|mesenchymal|\bmsc\b", "CELL_THERAPY", "слова «CAR-T/NK/МСК» в названии"),
    (r"\baav\b|adeno-associated|lentivir|gene therapy|oncolytic", "GENE_THERAPY", "слова «AAV/лентивирус/генная терапия»"),
    (r"\bmrna\b|lipid nanoparticle|\blnp\b", "MRNA_LNP", "слова «mRNA/LNP»"),
    (r"plasmid", "PLASMID_DNA", "слово «plasmid»"),
    (r"177lu|\blu-177|lutetium|225ac|actinium|radium|\bra-223|radioligand|\[18f\]|68ga|99mtc", "RADIOPHARMACEUTICAL", "радионуклид в названии"),
    (r"deruxtecan|vedotin|govitecan|emtansine|\badc\b|antibody[- ]drug conjugate", "ADC", "суффикс/слово конъюгата"),
    (r"mab\b|monoclonal antibody|bispecific", "MONOCLONAL_ANTIBODY", "окончание «-mab»/«antibody»"),
    (r"glutide\b|(?<!nucleo)tide\b|relin\b|peptide\b", "PEPTIDE", "окончание пептида («-tide/-relin»)"),
    (r"inib\b|lutamide\b|parib\b|ciclib\b|taxel\b|platin\b|statin\b|gliflozin\b|terone\b|lisib\b|rafenib\b|tinib\b|sertib\b", "SMALL_MOLECULE", "окончание МНН малой молекулы"),
]

# Терапевтические области (поисковый запрос CT.gov query.cond → код области).
AREA_QUERIES: dict[str, str] = {
    "oncology/prostate": "prostate cancer",
    "oncology": "cancer OR neoplasm OR tumor OR lymphoma OR leukemia OR myeloma",
    "cardiology": "heart failure OR hypertension OR atrial fibrillation OR coronary OR cardiomyopathy OR dyslipidemia",
    "endocrinology": "diabetes OR obesity OR thyroid OR acromegaly OR adrenal",
}

# Состояние РПЖ по формулировке условий (порядок важен: от частного к общему).
_STATE_RULES: list[tuple[str, str, str]] = [
    (r"non[- ]?metastatic castration[- ]resistant|nmcrpc", "NMCRPC", "nmcrpc"),
    (r"metastatic castration[- ]resistant|mcrpc", "MCRPC", "mcrpc"),
    (r"castration[- ]resistant|crpc", "CRPC", "crpc"),
    (r"metastatic hormone[- ]sensitive|metastatic castration[- ]sensitive|mhspc|mcspc", "MHSPC", "mhspc"),
    (r"biochemical(ly)? recurren|biochemical relapse|rising psa|\bbcr\b", "BCR", "bcr"),
    (r"localized|localised|high[- ]risk prostate|intermediate[- ]risk", "LOCALIZED", "m0"),
]


def dev_codes(*texts: str | None) -> list[str]:
    """Коды разработки, найденные в текстах (без дублей, в порядке появления)."""
    out: list[str] = []
    for text in texts:
        if not text:
            continue
        for m in DEV_CODE_RE.finditer(text.upper()):
            code = m.group(1).replace(" ", "-")
            head = re.split(r"[- ]?\d", code, maxsplit=1)[0]
            if head in _NOT_CODES or code.replace("-", "") in _NOT_CODES or _ISOTOPE_RE.fullmatch(code):
                continue
            if code not in out:
                out.append(code)
    return out


def modality_hint(name: str, ctgov_type: str | None = None) -> tuple[str | None, str | None]:
    """(модальность, причина) или (None, None), если правило не уверено."""
    if ctgov_type:
        m = CTGOV_TYPE_MODALITY.get(ctgov_type.upper())
        if m:
            return m, f"тип вмешательства CT.gov = {ctgov_type}"
    low = name.lower()
    for pattern, modality, why in _MODALITY_WORDS:
        if re.search(pattern, low):
            return modality, why
    return None, None


def disease_hints(conditions: list[str], title: str | None) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """(область, состояние РПЖ, cohort_hint) по условиям и названию КИ."""
    text = " ".join(conditions + [title or ""]).lower()
    area = None
    if re.search(r"prostat", text):
        area = "oncology/prostate"
    elif re.search(r"cancer|carcinoma|neoplasm|tumou?r|lymphoma|leuk(a)?emia|myeloma|sarcoma|glioma|melanoma", text):
        area = "oncology"
    elif re.search(r"heart|cardi|hypertens|atrial|coronary|myocard|dyslipid|cholesterol|thromb", text):
        area = "cardiology"
    elif re.search(r"diabet|obes|thyroid|acromegal|adrenal|insulin|glyc|weight", text):
        area = "endocrinology"
    if area != "oncology/prostate":
        return area, None, None
    for pattern, state, node in _STATE_RULES:
        m = re.search(pattern, text)
        if m:
            return area, state, {
                "node_id": node, "status": "HYPOTHESIS",
                "rule": f"условия/название содержат «{m.group(0)}» → узел {node}",
            }
    return area, None, {"node_id": None, "status": "UNMAPPED", "rule": "состояние РПЖ в условиях не указано"}


def progression_kind(label: str) -> str:
    low = label.lower()
    if re.search(r"radiographic|\brpfs\b|radiological", low):
        return "RPFS"
    if re.search(r"psa", low) and re.search(r"progress", low):
        return "PSA_PFS"
    if re.search(r"metastas[ie]s[- ]free|\bmfs\b", low):
        return "MFS"
    if re.search(r"skeletal[- ]related|\bsre\b", low):
        return "TIME_TO_SRE"
    return "UNSPECIFIED"


def endpoint_code(label: str) -> tuple[str | None, str | None]:
    """(код конечной точки, progression_kind) по названию исхода; None — не поддерживаем."""
    low = label.lower()
    if re.search(r"overall survival|\bos\b", low) and "progression" not in low:
        return "OS", None
    if re.search(r"progression[- ]free|\bpfs\b|\brpfs\b|metastas[ie]s[- ]free|\bmfs\b", low):
        return "PFS", progression_kind(label)
    if re.search(r"objective response|overall response rate|\borr\b", low):
        return "ORR", None
    if re.search(r"adverse event|toxicit|dose[- ]limiting|safety", low):
        return "SAFETY", None
    return None, None
