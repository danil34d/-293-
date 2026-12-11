"""
Общий хелпер для запуска subprocess без видимых терминалов на Windows.

🔥 ФИКС 2026-05-14: владелец жаловался «выскочил терминал». Причина —
во многих местах `subprocess.Popen` / `subprocess.run` вызывались без
`creationflags=CREATE_NO_WINDOW`, и Windows показывал окно cmd.exe + conhost.exe
на короткое время (особенно для nvidia-smi который дёргается каждую секунду).

Использование:
    from win_quiet import quiet_run, quiet_popen, audit_spawn

    # Замена subprocess.run — никаких окон
    quiet_run(["nvidia-smi", "--query-gpu=temperature.gpu", ...], capture_output=True, timeout=5)

    # Замена subprocess.Popen — никаких окон + лог в spawn-audit.log
    proc = quiet_popen(
        ["ffmpeg", ...],
        reason="ffmpeg-postprocess",  # для аудита
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

Все спавны логируются в `логи/spawn-audit.log`. Это позволяет владельцу/админу
увидеть кто и когда что запустил — даже если новый spawn-источник всё-таки
проскочит, в логе будет видно его reason= и cmdline.
"""

from __future__ import annotations

import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence


_BASE_DIR = Path(__file__).resolve().parent
_AUDIT_LOG = _BASE_DIR / "логи" / "spawn-audit.log"
_AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)


# Windows process creation flags
_CREATE_NO_WINDOW = 0x08000000          # без cmd.exe / conhost.exe
_DETACHED_PROCESS = 0x00000008          # отвязка от родительской консоли
_CREATE_NEW_PROCESS_GROUP = 0x00000200  # отдельная process group (для Ctrl+C)


def win_no_window_flag() -> int:
    """Возвращает CREATE_NO_WINDOW на Windows, 0 на других ОС."""
    return _CREATE_NO_WINDOW if os.name == "nt" else 0


def daemon_creationflags() -> int:
    """Для long-running daemon процессов: без окна + отвязка от родителя.

    Используется для dashboard.py, record_cars_v3.py, auto_ocr_bridge.py и
    подобных — чтобы пережить смерть родителя (watchdog) и не показывать окно.
    """
    if os.name != "nt":
        return 0
    return _CREATE_NO_WINDOW | _DETACHED_PROCESS


def quick_run_creationflags() -> int:
    """Для одноразовых quick-команд (nvidia-smi, tasklist, taskkill, ffprobe).
    Только CREATE_NO_WINDOW (без DETACHED — нам важно дождаться результата)."""
    return _CREATE_NO_WINDOW if os.name == "nt" else 0


def audit_spawn(reason: str, cmd: Sequence[str], pid: int | None = None) -> None:
    """Логирует факт спавна subprocess в логи/spawn-audit.log.

    reason — короткая причина (например "ocr-session", "ffmpeg-postprocess",
    "nvidia-smi-temp"), помогает быстро понять источник.
    """
    try:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        cmd_str = " ".join(str(c) for c in cmd[:6])
        if len(cmd) > 6:
            cmd_str += f" ...({len(cmd)} args)"
        pid_str = f"pid={pid} " if pid is not None else ""
        line = f"{ts} [{reason}] {pid_str}cmd={cmd_str}\n"
        with open(_AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        # Аудит не должен ломать прод
        pass


def quiet_run(cmd: Sequence[str], reason: str | None = None, **kwargs) -> subprocess.CompletedProcess:
    """Замена subprocess.run без видимых окон на Windows.

    Если reason передан — пишет короткую запись в spawn-audit.log.
    Часто вызываемые команды (nvidia-smi каждую секунду) reason передавать
    НЕ нужно — иначе log-файл взорвётся.
    """
    if os.name == "nt":
        cf = kwargs.pop("creationflags", 0) | _CREATE_NO_WINDOW
        kwargs["creationflags"] = cf
        # 🔥 STARTUPINFO SW_HIDE: добавлять только если не передан явно — позволяет
        # вызывающему отключить если нужно показать окно (редкий случай).
        if "startupinfo" not in kwargs:
            kwargs["startupinfo"] = _hidden_startupinfo()
    if reason:
        audit_spawn(reason, cmd)
    return subprocess.run(cmd, **kwargs)


def _hidden_startupinfo():
    """STARTUPINFO с SW_HIDE — гарантия что окно НЕ покажется.

    🔥 ФИКС 2026-05-14 (вечер 2): на Windows 11 с default terminal app =
    WindowsTerminal комбинация CREATE_NO_WINDOW | DETACHED_PROCESS НЕДОСТАТОЧНА —
    Windows всё равно открывает пустое окно WindowsTerminal с заголовком
    "C:\\ocr-venv\\Scripts\\python.exe". STARTUPINFO с STARTF_USESHOWWINDOW + SW_HIDE
    явно говорит "не показывать окно" и переопределяет default terminal app.
    """
    if os.name != "nt":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE  # = 0
    return si


def _convert_to_pythonw(cmd: Sequence[str]) -> list[str]:
    """🔥 ФИКС 2026-05-14 (вечер 3): для daemon-процессов заменяем python.exe →
    pythonw.exe (GUI Python без console handle).

    Зачем: даже CREATE_NO_WINDOW | DETACHED_PROCESS + STARTUPINFO SW_HIDE НЕ помогают
    против Windows 11 default-terminal=WindowsTerminal — система всё равно открывает
    пустое WT окно с заголовком C:\\ocr-venv\\Scripts\\python.exe.

    pythonw.exe технически = GUI subsystem binary без console subsystem → Windows
    вообще не запрашивает терминал. Это финальное и единственное надёжное решение.

    Требование: stdout/stderr должны быть DEVNULL или файлы (pythonw не имеет терминала
    для print()). Логирование через FileHandler работает.
    """
    if os.name != "nt" or not cmd:
        return list(cmd)
    converted = list(cmd)
    exe = converted[0]
    # Замена только если это python.exe и есть pythonw.exe рядом
    if exe.lower().endswith("python.exe"):
        pythonw = exe[:-len("python.exe")] + "pythonw.exe"
        try:
            if os.path.isfile(pythonw):
                converted[0] = pythonw
        except OSError:
            pass
    return converted


def quiet_popen(cmd: Sequence[str], reason: str = "unspecified", detached: bool = False, **kwargs) -> subprocess.Popen:
    """Замена subprocess.Popen без видимых окон на Windows + audit log.

    detached=True:
      - добавляет DETACHED_PROCESS (для long-running daemon'ов)
      - 🔥 заменяет python.exe → pythonw.exe (Windows 11 + default WT не открывает окно)

    Для detached daemon'ов stdout/stderr ДОЛЖНЫ быть DEVNULL или файлы
    (pythonw.exe не имеет терминала для print()).
    """
    cmd_list = list(cmd)
    if os.name == "nt":
        cf = kwargs.pop("creationflags", 0) | _CREATE_NO_WINDOW
        if detached:
            cf |= _DETACHED_PROCESS
            # 🔥 daemon = pythonw.exe (без console subsystem → Windows НЕ открывает WT)
            cmd_list = _convert_to_pythonw(cmd_list)
        kwargs["creationflags"] = cf
        # 🔥 STARTUPINFO с SW_HIDE — дополнительная защита
        if "startupinfo" not in kwargs:
            kwargs["startupinfo"] = _hidden_startupinfo()
    proc = subprocess.Popen(cmd_list, **kwargs)
    audit_spawn(reason, cmd_list, pid=proc.pid)
    return proc
