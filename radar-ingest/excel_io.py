from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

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
    """Read every non-empty worksheet as a list of dictionaries."""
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


# --- export ------------------------------------------------------------------------------


@dataclass
class ExportSheet:
    """One output worksheet. Cells may be literal values or formula strings ('=...')."""

    name: str
    headers: list[str]
    rows: list[list[Any]]
    table_name: str | None = None


def _write_table(ws, headers: Sequence[str], rows: Iterable[Sequence[Any]], table_name: str) -> None:
    ws.append(list(headers))
    for row in rows:
        padded = list(row) + [None] * max(0, len(headers) - len(row))
        ws.append(padded[: len(headers)])
    if not headers or ws.max_row < 2:
        return
    n_cols = len(headers)
    ref = f"A1:{get_column_letter(n_cols)}{ws.max_row}"
    safe_name = re.sub(r"[^A-Za-z0-9_]", "_", table_name)
    if not safe_name or not safe_name[0].isalpha():
        safe_name = f"T_{safe_name}"
    try:
        table = Table(displayName=safe_name, ref=ref)
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium9",
            showFirstColumn=False,
            showLastColumn=False,
            showRowStripes=True,
            showColumnStripes=False,
        )
        ws.add_table(table)
    except ValueError:
        # Table with this name already exists or ref is invalid — still write data.
        pass
    for i, header in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(i)].width = max(14, min(40, len(str(header)) + 4))
    ws.freeze_panes = "A2"


def export_workbook(path: str | Path, sheets: Sequence[ExportSheet]) -> Path:
    """Write an editable .xlsx with live formulas (strings starting with '=')."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    wb.remove(wb.active)
    for sheet in sheets:
        ws = wb.create_sheet(sheet.name)
        _write_table(
            ws,
            sheet.headers,
            sheet.rows,
            table_name=sheet.table_name or sheet.name,
        )
    wb.save(path)
    return path


def reconcile_with_rust(
    xlsx_path: str | Path,
    rust_values: dict[str, dict[str, float]],
    *,
    tolerance: float = 1e-6,
    recalculate: bool = False,
) -> list[str]:
    """Compare exported formula results with Rust-computed values.

    ``rust_values`` is ``{sheet_name: {cell_ref: expected_value}}``, e.g.
    ``{"Экономика": {"B12": 12345678.0}}``. Returns a list of mismatch strings
    (empty means reconciled). If ``recalculate=True``, calls LibreOffice headless
    first — this is the only way to force Excel/LibreOffice to compute formulas
    written by openpyxl.
    """
    xlsx_path = Path(xlsx_path)
    if recalculate:
        _recalculate_with_libreoffice(xlsx_path)
    wb = load_workbook(xlsx_path, data_only=True)
    mismatches: list[str] = []
    try:
        for sheet_name, cells in rust_values.items():
            if sheet_name not in wb.sheetnames:
                mismatches.append(f"sheet {sheet_name!r} not found in {xlsx_path}")
                continue
            ws = wb[sheet_name]
            for cell_ref, expected in cells.items():
                actual = ws[cell_ref].value
                if actual is None or abs(float(actual) - float(expected)) > tolerance:
                    mismatches.append(
                        f"{sheet_name}!{cell_ref}: excel={actual!r}, rust={expected!r}"
                    )
    finally:
        wb.close()
    return mismatches


def _recalculate_with_libreoffice(xlsx_path: Path) -> None:
    """Best-effort: convert file in-place via LibreOffice so cached values appear."""
    try:
        subprocess.run(
            ["libreoffice", "--headless", "--convert-to", "xlsx",
             "--outdir", str(xlsx_path.parent), str(xlsx_path)],
            check=True, capture_output=True, timeout=120,
        )
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ExcelIOError(
            f"LibreOffice recalculation failed (install libreoffice or set recalculate=False): {exc}"
        ) from exc