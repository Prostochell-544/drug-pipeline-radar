from __future__ import annotations

from .base import (
    Adapter,
    AdapterBlocked,
    AdapterError,
    AdapterNotImplemented,
    AdapterOffline,
    RawItem,
)
from .chictr import ChiCTRAdapter
from .ctgov import CtgovAdapter
from .fda import OpenFDAAdapter
from .grls import GrlsAdapter
from .jrct import JrctAdapter
from .pubmed import PubMedAdapter
from .runner import ingest

ADAPTERS: list[Adapter] = [
    CtgovAdapter(),
    OpenFDAAdapter(),
    PubMedAdapter(),
    JrctAdapter(),
    ChiCTRAdapter(),
    GrlsAdapter(),
]

__all__ = [
    "Adapter", "AdapterBlocked", "AdapterError", "AdapterNotImplemented",
    "AdapterOffline", "RawItem", "ADAPTERS", "ingest",
    "CtgovAdapter", "OpenFDAAdapter", "PubMedAdapter",
    "JrctAdapter", "ChiCTRAdapter", "GrlsAdapter",
]