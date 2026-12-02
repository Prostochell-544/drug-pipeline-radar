from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo


class ExcelIOError(RuntimeError):
    """Invalid input workbook or failed export/reconciliation."""


@dataclass
class ImportResult:
    source: str
    sheets: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _normalise_header(value: Any, index: int) -> str:
    text = str(value).strip() if value is not None else ""
    return text or f"column_{index + 1}"


def import_workbook(path: str | Path, *, data_only: bool = True) -> ImportResult:
    """Read every non-empty worksheet as a list of dictionaries.

    First non-empty row is treated as the header. Duplicate/blank headers are
    made unique. Formula cells are read as cached values by default.
    """
    path = Path(path)
    if not path.is_file():
        raise ExcelIOError(f"Excel file not found: {path}")
    try:
        wb = load_workbook(path, read_only=True, data_only=data_only)
    except Exception as exc:
        raise ExcelIOError(f"Cannot open workbook {path}: {exc}") from exc

    result = ImportResult(source=str(path))
    try:
        for ws in wb.worksheets:
            rows = ws.iter_rows(values_only=True)
            header_row = None
            for row in rows:
                if any(value is not None for value in row):
                    header_row = row
                    break
            if header_row is None:
                result.warnings.append(f"Sheet {ws.title!r} is empty")
                continue

            headers: list[str] = []
            seen: dict[str, int] = {}
            for i, value in enumerate(header_row):
                name = _normalise_header(value, i)
                seen[name] = seen.get(name, 0) + 1
                if seen[name] > 1:
                    name = f"{name}_{seen[name]}"
                headers.append(name)

            records: list[dict[str, Any]] = []
            for row in rows:
                if not any(value is not None for value in row):
                    continue
                padded = list(row) + [None] * max(0, len(headers) - len(row))
                records.append({h: padded[i] for i, h in enumerate(headers)})
            result.sheets[ws.title] = records
    finally:
        wb.close()
    return result


def import_assumptions(path: str | Path) -> ImportResult:
    """Import user assumptions/statistics without guessing their DB schema."""
    result = import_workbook(path)
    if not result.sheets:
        result.warnings.append("No usable worksheets found")
    return result


def _write_table(ws, headers: Sequence[str], rows: Iterable[Sequence[Any]], table_name: str) -> None:
    ws.append(list(headers))