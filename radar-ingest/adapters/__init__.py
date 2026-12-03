"""Независимые адаптеры реестров (Этап 2).

Состав: ``ctgov`` (ClinicalTrials.gov API v2), ``openfda`` (Drugs@FDA,
события), ``pubmed`` (E-utilities), ``jrct`` (Япония), ``chictr``/``cde`` (Китай),
``grls`` (РФ).

Общий контракт каждого адаптера (см. ``base.py``):
* HTTP только через ``httpx`` с ``trust_env=True``
  (``HTTP_PROXY``/``HTTPS_PROXY``/``NO_PROXY``) и ``verify`` =
  ``SSL_CERT_FILE``/``REQUESTS_CA_BUNDLE`` при их наличии;
* сырой ответ сохраняется без изменений в ``data/snapshots/<date>/<source>/``
  и в ``raw_records`` с тремя датами и прямым ``source_url``;
* режим ``offline`` читает только уже сохранённые срезы;
* каждый адаптер создаёт собственный ``snapshot`` (kind по умолчанию
  ``MANUAL``; для еженедельного прогона передаётся ``snapshot_kind="WEEKLY"``);
* статус источника виден в ``source_fetches`` (``OK``/``EMPTY``/``FAILED``/
  ``BLOCKED``/``SKIPPED_OFFLINE``/``NOT_IMPLEMENTED``).
"""
from __future__ import annotations

from .base import (
    AdapterError,
    BaseAdapter,
    OfflineDataNotFoundError,
    SourceUnavailableError,
)
from .chictr import CdeAdapter, ChiCTRAdapter
from .ctgov import ClinicalTrialsAdapter
from .fda import OpenFDAAdapter
from .grls import GrlsAdapter
from .jrct import JrctAdapter
from .pubmed import PubMedAdapter

__all__ = [
    "AdapterError",
    "BaseAdapter",
    "OfflineDataNotFoundError",
    "SourceUnavailableError",
    "ClinicalTrialsAdapter",
    "OpenFDAAdapter",
    "PubMedAdapter",
    "JrctAdapter",
    "ChiCTRAdapter",
    "CdeAdapter",
    "GrlsAdapter",
    "ALL_ADAPTERS",
]

ALL_ADAPTERS: tuple[type[BaseAdapter], ...] = (
    ClinicalTrialsAdapter,
    OpenFDAAdapter,
    PubMedAdapter,
    JrctAdapter,
    ChiCTRAdapter,
    CdeAdapter,
    GrlsAdapter,
)