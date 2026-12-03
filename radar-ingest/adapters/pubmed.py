"""PubMed E-utilities → публикации КИ (record_kind = PUBLICATION).

``esearch`` (окно по дате добавления в PubMed, фильтр типа публикации «Clinical Trial»)
→ ``efetch`` (XML: название, журнал, DOI, аннотация, ссылки DataBank на NCT/ChiCTR/jRCT).
Номера КИ ищутся и в DataBank, и в тексте аннотации — так публикация связывается
с записью реестра. Аннотация — сырьё для необязательного LLM-экстрактора.

Ключ ``NCBI_API_KEY`` необязателен; без ключа NCBI разрешает ~3 запроса в секунду.
"""
from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from datetime import date
from typing import Any

from .base import BaseAdapter, utc_iso

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
PARSER = {"kind": "DETERMINISTIC", "name": "pubmed_eutils", "version": "0.2.0", "model": None}
REGISTRY_ID_RE = re.compile(r"\b(NCT\d{8}|ChiCTR[-\w]{6,20}\d|jRCT\w?\d{6,12}|JapicCTI-\d{5,8}|CTR\d{8})\b")
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _text(el: ET.Element | None) -> str | None:
    if el is None:
        return None
    value = "".join(el.itertext()).strip()
    return value or None


def _pub_date(article: ET.Element) -> str | None:
    pd = article.find(".//Journal/JournalIssue/PubDate")
    if pd is None:
        return None
    year = _text(pd.find("Year"))
    if not year or not year.isdigit():
        medline = _text(pd.find("MedlineDate")) or ""
        m = re.match(r"(\d{4})", medline)
        return m.group(1) if m else None
    month = (_text(pd.find("Month")) or "").lower()[:3]
    mnum = MONTHS.get(month) or (int(month) if month.isdigit() else None)
    day = _text(pd.find("Day"))
    if mnum and day and day.isdigit():
        return f"{year}-{mnum:02d}-{int(day):02d}"
    if mnum:
        return f"{year}-{mnum:02d}"
    return year


def parse_articles(xml_bytes: bytes) -> list[dict[str, Any]]:
    """XML efetch → список статей в виде словарей (сырьё для raw_records)."""
    root = ET.fromstring(xml_bytes)
    out = []
    for art in root.findall(".//PubmedArticle"):
        pmid = _text(art.find(".//MedlineCitation/PMID"))
        if not pmid:
            continue
        abstract = " ".join(filter(None, (_text(a) for a in art.findall(".//Abstract/AbstractText")))) or None
        databank = [_text(a) for a in art.findall(".//DataBank/AccessionNumberList/AccessionNumber")]
        doi = next((_text(a) for a in art.findall(".//ArticleIdList/ArticleId") if a.get("IdType") == "doi"), None)
        out.append({
            "pmid": pmid,
            "title": _text(art.find(".//ArticleTitle")),
            "journal": _text(art.find(".//Journal/Title")),
            "doi": doi,
            "abstract": abstract,
            "databank_ids": [d for d in databank if d],
            "publication_types": [_text(p) for p in art.findall(".//PublicationTypeList/PublicationType")],
            "pub_date": _pub_date(art),
        })
    return out


def to_staged(article: dict[str, Any], load_date: str | None = None) -> dict[str, Any]:
    linked = list(dict.fromkeys(
        [d for d in article["databank_ids"] if REGISTRY_ID_RE.fullmatch(d or "")]
        + REGISTRY_ID_RE.findall(article.get("abstract") or "")
    ))
    return {
        "contract_version": 1, "record_kind": "PUBLICATION", "source": "pubmed",
        "external_id": f"PMID:{article['pmid']}",
        "source_url": f"https://pubmed.ncbi.nlm.nih.gov/{article['pmid']}/",
        "event_date": None, "publication_date": article.get("pub_date"),
        "load_date": load_date or utc_iso(), "data_kind": "OBSERVED", "extractor": dict(PARSER),
        "interventions": [], "trial": None, "regulatory": None,
        "publication": {
            "pmid": article["pmid"], "doi": article.get("doi"),
            "title": article.get("title") or "(без названия)", "journal": article.get("journal"),
            "linked_registry_ids": linked, "abstract_text": article.get("abstract"),
        },
        "rf_registration": None,
        "warnings": [] if linked else ["номер КИ в публикации не найден — связь с реестром не установлена"],
    }


class PubMedAdapter(BaseAdapter):
    """Публикации клинических исследований за окно дат."""

    source_name = "pubmed"

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("therapeutic_areas", ("oncology/prostate",))
        kwargs.setdefault("min_interval", 0.12 if os.getenv("NCBI_API_KEY") else 0.4)
        super().__init__(source_name=self.source_name, **kwargs)

    def _auth(self) -> dict[str, str]:
        params = {"tool": "pharma-radar"}
        if os.getenv("NCBI_API_KEY"):
            params["api_key"] = os.environ["NCBI_API_KEY"]
        return params

    def search_window(self, term: str, start: date, end: date, *, retmax: int = 100) -> list[dict[str, Any]]:
        if self.offline:
            return [r for r in self._load_json_records() if r.get("pmid")]
        query = f"({term}) AND (clinical trial[pt])"
        started = utc_iso()
        last_status: int | None = None
        last_path: str | None = None
        n = 0
        try:
            res = self._request("GET", f"{EUTILS}/esearch.fcgi", params={
                **self._auth(), "db": "pubmed", "term": query, "retmax": retmax, "retmode": "json",
                "datetype": "edat", "mindate": start.strftime("%Y/%m/%d"), "maxdate": end.strftime("%Y/%m/%d"),
            })
            last_status = res.status_code
            ids = res.json().get("esearchresult", {}).get("idlist", []) or []
            if not ids:
                self._record_fetch(status="EMPTY", started_at=started, query=query, http_status=last_status, n_records=0)
                return []
            fetched = self._request("GET", f"{EUTILS}/efetch.fcgi", params={
                **self._auth(), "db": "pubmed", "id": ",".join(ids), "retmode": "xml",
            })
            last_status = fetched.status_code
            slug = "".join(ch for ch in term if ch.isalnum())[:20]
            last_path = str(self._write_snapshot(f"page-{slug}.xml", fetched.content, url=str(fetched.url),
                                                 http_status=last_status))
            articles = parse_articles(fetched.content)
            for art in articles:
                rec = to_staged(art)
                saved = self._save_json_record(external_id=rec["external_id"], payload=art,
                                               source_url=rec["source_url"],
                                               publication_date=rec["publication_date"])
                self._stage_normalized(raw_record_id=saved["raw_record_id"], record=rec)
                n += 1
            self._record_fetch(status="OK" if n else "EMPTY", started_at=started, query=query,
                               http_status=last_status, n_records=n, snapshot_path=last_path)
            return articles
        except Exception as exc:
            self._record_fetch(status="FAILED", started_at=started, query=query, http_status=last_status,
                               n_records=n, snapshot_path=last_path, error=str(exc))
            raise
