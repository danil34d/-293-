"""
GPU info через NVML Python API (pynvml) вместо subprocess nvidia-smi.

🔥 ФИКС 2026-05-14: nvidia-smi.exe каждый раз спавнил консольный процесс +
conhost.exe + (на Windows 11) пустое WindowsTerminal окно. Это давало мигание
терминалов которое жаловался владелец. pynvml вызывает Nvidia NVML.dll напрямую
из Python — без subprocess, без console, без окон. Также в 10-20× быстрее.

Drop-in замена для всех subprocess.run(["nvidia-smi", ...]) вызовов.
"""

from __future__ import annotations

import threading
import time
from typing import Optional

try:
    import pynvml
    _HAS_PYNVML = True
except ImportError:
    pynvml = None
    _HAS_PYNVML = False


_init_lock = threading.Lock()
_initialized = False
_init_failed = False


def _ensure_init() -> bool:
    """Ленивая инициализация NVML. True если pynvml готов к работе."""
    global _initialized, _init_failed
    if _initialized:
        return True
    if _init_failed or not _HAS_PYNVML:
        return False
    with _init_lock:
        if _initialized:
            return True
        if _init_failed:
            return False
        try:
            pynvml.nvmlInit()
            _initialized = True
            return True
        except Exception:
            _init_failed = True
            return False


def get_temp() -> Optional[int]:
    """Температура GPU в Цельсиях. None если NVML недоступен."""
    if not _ensure_init():
        return None
    try:
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        return int(pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU))
    except Exception:
        return None


def get_vram() -> tuple[Optional[int], Optional[int]]:
    """VRAM (used_mb, total_mb) или (None, None)."""
    if not _ensure_init():
        return None, None
    try:
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        mem = pynvml.nvmlDeviceGetMemoryInfo(h)
        return mem.used // (1024 * 1024), mem.total // (1024 * 1024)
    except Exception:
        return None, None


def get_full() -> Optional[dict]:
    """Полная инфо: temp, util, vram, power, fan, clocks, pstate. None если NVML недоступен.

    Возвращает поля совместимые с старым форматом nvidia-smi parsing:
      {name, temp, gpu_util, mem_util, vram_used, vram_total,
       power_draw, power_limit, fan_speed, clock_current, clock_max, pstate}
    """
    if not _ensure_init():
        return None
    try:
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        info = {"name": pynvml.nvmlDeviceGetName(h)}
        # Если name возвращает bytes (на старых pynvml версиях)
        if isinstance(info["name"], bytes):
            info["name"] = info["name"].decode("utf-8", errors="replace")
        try:
            info["temp"] = int(pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU))
        except Exception:
            info["temp"] = None
        try:
            util = pynvml.nvmlDeviceGetUtilizationRates(h)
            info["gpu_util"] = int(util.gpu)
            info["mem_util"] = int(util.memory)
        except Exception:
            info["gpu_util"] = None
            info["mem_util"] = None
        try:
            mem = pynvml.nvmlDeviceGetMemoryInfo(h)
            info["vram_used"] = int(mem.used // (1024 * 1024))
            info["vram_total"] = int(mem.total // (1024 * 1024))
        except Exception:
            info["vram_used"] = None
            info["vram_total"] = None
        try:
            info["power_draw"] = float(pynvml.nvmlDeviceGetPowerUsage(h)) / 1000.0  # mW → W
        except Exception:
            info["power_draw"] = None
        try:
            info["power_limit"] = float(pynvml.nvmlDeviceGetEnforcedPowerLimit(h)) / 1000.0
        except Exception:
            info["power_limit"] = None
        try:
            info["fan_speed"] = int(pynvml.nvmlDeviceGetFanSpeed(h))
        except Exception:
            info["fan_speed"] = None
        try:
            info["clock_current"] = int(pynvml.nvmlDeviceGetClockInfo(h, pynvml.NVML_CLOCK_GRAPHICS))
        except Exception:
            info["clock_current"] = None
        try:
            info["clock_max"] = int(pynvml.nvmlDeviceGetMaxClockInfo(h, pynvml.NVML_CLOCK_GRAPHICS))
        except Exception:
            info["clock_max"] = None
        try:
            ps = pynvml.nvmlDeviceGetPerformanceState(h)
            info["pstate"] = f"P{ps}" if ps is not None else None
        except Exception:
            info["pstate"] = None
        return info
    except Exception:
        return None


def get_compute_processes() -> list[dict]:
    """Список GPU compute процессов: [{pid, name, used_gpu_memory_mb}, ...].
    Пустой если NVML недоступен или процессов нет."""
    if not _ensure_init():
        return []
    try:
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        procs = pynvml.nvmlDeviceGetComputeRunningProcesses(h)
        result = []
        for p in procs:
            try:
                pname = pynvml.nvmlSystemGetProcessName(p.pid)
                if isinstance(pname, bytes):
                    pname = pname.decode("utf-8", errors="replace")
            except Exception:
                pname = "?"
            result.append({
                "pid": p.pid,
                "name": pname,
                "used_gpu_memory_mb": (p.usedGpuMemory // (1024 * 1024)) if p.usedGpuMemory else 0,
            })
        return result
    except Exception:
        return []
