"""Сборка десктоп-приложения для Windows: ``dist/PharmaRadar/PharmaRadar.exe`` + zip.

Шаги: ядро Rust (release) → схема маршрута → компактная копия базы (seed) → PyInstaller.
Код radar-ingest / radar-ui кладётся в сборку исходниками с той же структурой папок,
поэтому пути (миграции, справочники, интерфейс) работают так же, как из репозитория.

    python radar-desktop/build.py
"""
from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build" / "desktop"
DIST = ROOT / "dist"
NAME = "PharmaRadar"


def run(cmd: list[str]) -> None:
    print("›", " ".join(cmd))
    subprocess.run(cmd, check=True, cwd=ROOT)


def main() -> int:
    run(["cargo", "build", "--release", "--manifest-path", "radar-core/Cargo.toml"])
    run([sys.executable, "radar-ui/build_pathway.py"])
    seed_dir = BUILD / "seed"
    seed_dir.mkdir(parents=True, exist_ok=True)
    seed = seed_dir / "radar.db"
    if seed.exists():
        seed.unlink()
    src = sqlite3.connect(ROOT / "data" / "radar.db")
    src.execute(f"VACUUM INTO '{seed.as_posix()}'")  # компактная копия без журнала
    src.close()
    sep = ";" if sys.platform.startswith("win") else ":"
    datas = [
        ("radar-ingest", "radar-ingest"),
        ("radar-ui/static", "radar-ui/static"),
        ("radar-ui/app.py", "radar-ui"),
        ("radar-ui/pathway_interactive.html", "radar-ui"),
        ("migrations", "migrations"),
        ("contracts", "contracts"),
        ("config/config.example.toml", "config"),
        ("data/reference", "data/reference"),
        (str(seed), "seed"),
        ("radar-core/target/release/radar-core.exe", "bin"),
    ]
    args = [
        "--noconfirm", "--clean", "--windowed", "--name", NAME,
        "--distpath", str(DIST), "--workpath", str(BUILD / "work"), "--specpath", str(BUILD),
        "--collect-submodules", "httpx", "--collect-submodules", "openpyxl", "--collect-all", "webview",
        "--hidden-import", "sqlite3", "--hidden-import", "xml.etree.ElementTree", "--hidden-import", "smtplib",
        "--hidden-import", "email.message", "--hidden-import", "http.server", "--hidden-import", "jsonschema",
        "--exclude-module", "tkinter", "--exclude-module", "matplotlib", "--exclude-module", "numpy", "--exclude-module", "pandas",
        "--exclude-module", "PIL", "--exclude-module", "cryptography",
    ]
    for src_path, dest in datas:
        args += ["--add-data", f"{ROOT / src_path}{sep}{dest}"]
    args.append(str(ROOT / "radar-desktop" / "desktop.py"))
    import PyInstaller.__main__

    PyInstaller.__main__.run(args)
    # Кэш __pycache__ и тесты в поставку не нужны.
    app_dir = DIST / NAME / "_internal"
    for junk in list(app_dir.rglob("__pycache__")) + [app_dir / "radar-ingest" / "tests"]:
        shutil.rmtree(junk, ignore_errors=True)
    archive = shutil.make_archive(str(DIST / f"{NAME}-windows"), "zip", DIST, NAME)
    print("готово:", DIST / NAME / f"{NAME}.exe")
    print("архив:", archive)
    return 0


if __name__ == "__main__":
    sys.exit(main())
