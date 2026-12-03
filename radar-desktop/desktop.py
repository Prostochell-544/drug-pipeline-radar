"""Десктоп-приложение «Радар перспективных молекул» для Windows (pywebview + WebView2).

Окно приложения показывает тот же интерфейс, что и ``radar-ui``, но:
* работает без браузера и без интернета (сеть нужна только кнопкам «Найти молекулу»
  и «Обновить данные»);
* данные пользователя — в ``%LOCALAPPDATA%\\PharmaRadar`` (БД, срезы, выгрузки);
  при первом запуске туда копируется готовая база из поставки;
* файлы сохраняются через системный диалог Windows, папку выгрузок можно открыть в Проводнике.

Запуск из исходников:  ``python radar-desktop/desktop.py``
Сборка .exe:           ``python radar-desktop/build.py``
"""
from __future__ import annotations

import os
import shutil
import socket
import sys
import threading
from functools import partial
from pathlib import Path

APP_NAME = "PharmaRadar"
TITLE = "Радар перспективных молекул — Изварино Фарма"


def base_dir() -> Path:
    """Каталог с кодом и справочниками: папка программы (сборка) или корень репозитория."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parents[1]


def data_dir() -> Path:
    if os.environ.get("RADAR_DATA_DIR"):
        return Path(os.environ["RADAR_DATA_DIR"])
    if not getattr(sys, "frozen", False):
        return base_dir() / "data"  # из исходников — рабочая папка репозитория
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    return root / APP_NAME


def prepare() -> Path:
    root = base_dir()
    data = data_dir()
    os.environ["RADAR_DATA_DIR"] = str(data)
    (data / "exports").mkdir(parents=True, exist_ok=True)
    (data / "snapshots").mkdir(parents=True, exist_ok=True)
    db = data / "radar.db"
    seed = root / "seed" / "radar.db"
    if not db.exists() and seed.exists():
        shutil.copy2(seed, db)  # первый запуск: готовая база из поставки
    sys.path.insert(0, str(root / "radar-ingest"))
    sys.path.insert(0, str(root / "radar-ui"))
    return db


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Api:
    """Функции Windows, доступные интерфейсу через ``window.pywebview.api``."""

    def __init__(self) -> None:
        # Подчёркивание обязательно: pywebview не отдаёт такие атрибуты в JS
        # (иначе объект окна сериализуется рекурсивно).
        self._window = None

    def save_file(self, src: str) -> str | None:
        import webview

        src_p = Path(src)
        if not src_p.is_file():
            return None
        target = self._window.create_file_dialog(webview.SAVE_DIALOG, save_filename=src_p.name,
                                                file_types=("Excel (*.xlsx)", "Все файлы (*.*)"))
        if not target:
            return None
        target = target if isinstance(target, str) else target[0]
        shutil.copy2(src_p, target)
        return target

    def open_exports(self) -> str:
        folder = Path(os.environ["RADAR_DATA_DIR"]) / "exports"
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(folder)  # noqa: S606 — открыть папку в Проводнике
        return str(folder)

    def data_folder(self) -> str:
        return os.environ["RADAR_DATA_DIR"]


def main() -> None:
    db = prepare()
    import webview
    from http.server import ThreadingHTTPServer

    import app as radar_app  # radar-ui/app.py

    port = int(os.environ.get("RADAR_PORT") or free_port())
    server = ThreadingHTTPServer(("127.0.0.1", port), partial(radar_app.Handler, db=db))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    api = Api()
    window = webview.create_window(TITLE, f"http://127.0.0.1:{port}/", js_api=api,
                                   width=1440, height=920, min_size=(1100, 700))
    api._window = window
    webview.start(private_mode=False, storage_path=str(Path(os.environ["RADAR_DATA_DIR"]) / "webview"))
    server.shutdown()


if __name__ == "__main__":
    main()
