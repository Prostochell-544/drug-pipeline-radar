"""Вызов ``radar-core`` подпроцессом с ``--json`` (единственный способ общения с ядром).

Путь к бинарнику: ``RADAR_CORE_BIN`` или ``radar-core/target/{release,debug}/radar-core[.exe]``.
Коды возврата ядра: 0 — успех, 1 — ошибка, 2 — команда ещё не реализована.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import radar_db  # noqa: E402

DEFAULT_DB = radar_db.DEFAULT_DB
FIXTURES = ROOT / "contracts" / "fixtures"


class CoreError(RuntimeError):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def core_bin() -> Path:
    env = os.getenv("RADAR_CORE_BIN")
    if env:
        return Path(env)
    exe = "radar-core.exe" if sys.platform.startswith("win") else "radar-core"
    bundled = ROOT / "bin" / exe  # десктоп-сборка кладёт ядро рядом с кодом
    if bundled.exists():
        return bundled
    for profile in ("release", "debug"):
        p = ROOT / "radar-core" / "target" / profile / exe
        if p.exists():
            return p
    raise CoreError("radar-core не собран: cargo build --release --manifest-path radar-core/Cargo.toml")


def run(args: list[str], *, db: Path | str = DEFAULT_DB, config: Path | str | None = None,
        timeout: float = 120, stdin: str | None = None) -> Any:
    cmd = [str(core_bin()), "--db", str(db)]
    if config:
        cmd += ["--config", str(config)]
    cmd += args + ["--json"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # без консольного окна в десктоп-приложении
    proc = subprocess.run(cmd, capture_output=True, timeout=timeout, cwd=ROOT, creationflags=flags,
                          input=stdin.encode("utf-8") if stdin is not None else None)
    out = proc.stdout.decode("utf-8", errors="replace")
    err = proc.stderr.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        raise CoreError(f"radar-core {' '.join(args)}: код {proc.returncode}: {err.strip() or out.strip()}",
                        proc.returncode)
    return json.loads(out)


def process(snapshot_id: str | None = None, **kw: Any) -> Any:
    return run(["process"] + (["--snapshot", snapshot_id] if snapshot_id else []), **kw)


def release(date_from: str, date_to: str, top: int = 5, **kw: Any) -> Any:
    return run(["release", "--from", date_from, "--to", date_to, "--top", str(top)], **kw)


def simulate(scenario: str = "BASE", *, price: float | None = None, share: float | None = None,
             launch_year: int | None = None, assumptions: str | None = None, **kw: Any) -> Any:
    args = ["simulate", "--scenario", scenario]
    if assumptions:
        args += ["--assumptions", assumptions]
    if price is not None:
        args += ["--price", str(price)]
    if share is not None:
        args += ["--share", str(share)]
    if launch_year is not None:
        args += ["--launch-year", str(launch_year)]
    return run(args, **kw)


def card(card_input: dict, **kw: Any) -> Any:
    """Карточка препарата: пересчёт пунктов 7–16 и сверка итогов (radar-core card)."""
    return run(["card", "--input", "-"], stdin=json.dumps(card_input, ensure_ascii=False), **kw)


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))
