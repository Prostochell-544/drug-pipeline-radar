"""Общая заготовка для реестров без публичного API (jRCT, ChiCTR, CDE)."""
from __future__ import annotations

from typing import Any

from .base import BaseAdapter


class RegistryStub(BaseAdapter):
    """Источник без открытого API: запуск фиксирует статус и причину, а не падает.

    Покрытие этих стран в прототипе идёт через ClinicalTrials.gov (центры в Японии
    и Китае, поле ``trial.countries``) и через публикации PubMed с номерами
    jRCT/ChiCTR. Автоматический сбор с сайтов — только если это разрешают
    ``robots.txt`` и условия сайта; CAPTCHA и вход не обходятся.
    """

    reason = ""
    status = "NOT_IMPLEMENTED"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(source_name=self.source_name, **kwargs)

    def fetch(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        self.record_not_available(self.status, self.reason)
        return []
