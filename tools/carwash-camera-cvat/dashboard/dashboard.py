#!/usr/bin/env python3
"""
Веб-дашборд автомойки — реальный мониторинг.
FastAPI + SSE + встроенный HTML/CSS/JS.

Запуск:
  python dashboard.py              # порт 8050
  python dashboard.py --port 9000  # другой порт
"""

import argparse
import os
import sys
import asyncio
import hashlib
import json
import re
import sqlite3
import traceback
import subprocess
# 🔥 ФИКС 2026-05-14: quiet_run/quiet_popen с CREATE_NO_WINDOW + audit log в логи/spawn-audit.log
from win_quiet import quiet_run, quiet_popen, daemon_creationflags
import time
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Optional
from typing import Literal
from urllib.parse import urlencode
from pydantic import BaseModel, Field

from contextlib import asynccontextmanager
from fastapi import FastAPI, Query, Request
from fastapi.responses import Response, HTMLResponse, StreamingResponse, JSONResponse, PlainTextResponse
from starlette.staticfiles import StaticFiles
import uvicorn
import threading
import cv2
import numpy as np

import db
from session_diagnostics import build_diagnosis, read_boundary_jpeg, pending_fragments, frame_sources, read_archive_frame, session_path, read_json
from candidate_evidence import find_candidate_frames
from html import escape as html_escape
from session_groups import enrich_session_groups
from frame_ocr import FrameReader, FrameOcrBusy, FrameOcrUnavailable
from ocr_utils import normalize_plate, validate_plate
from recording_inventory import InventoryCache, read_training_evidence
from archive_catalogue_ui import decorate_archive_page

# ============================================================
# Пути
# ============================================================
from boundary_review import BoundaryReview

BASE_DIR = Path(__file__).resolve().parent
boundary_review = BoundaryReview(BASE_DIR / "логи")
LOG_DIR = BASE_DIR / "логи"
BOXES = {
    1: BASE_DIR / "бокс1",
    2: BASE_DIR / "бокс2",
}
RECORDING_INVENTORY = InventoryCache(BOXES, db.DB_PATH, ttl=60)
FRAME_READER = FrameReader()

# ============================================================
# Regex для парсинга логов
# ============================================================
# Формат лога: "HH:MM:SS | <message>"
RE_STATUS_ACTIVE = re.compile(
    r"\[Бокс (\d+)\] [\d:]+\s*\|\s*"
    r"(\w+)\s+\((\w+)\)\s+([\d.]+)с\s*\|\s*"
    r"Det:\s*(\d+)\s*\|\s*"
    r"Activity:\s*([\d.]+)\s*\|\s*"
    r"Presence:\s*F=([\d.]+)\s+R=([\d.]+)"
)
RE_STATUS_IDLE = re.compile(
    r"\[Бокс (\d+)\] [\d:]+\s*\|\s*"
    r"(\w+)\s*\|\s*Сессий:\s*(\d+)"
)
RE_STATE_CHANGE = re.compile(
    r"\[Бокс (\d+)\] STATE:\s*(\w+)\s*->\s*(\w+)\s*(?:\((.+)\))?"
)
RE_SESSION_START = re.compile(
    r"\[Бокс (\d+)\] === СЕССИЯ #(\d+) ==="
)
RE_SESSION_END = re.compile(
    r"\[Бокс (\d+)\] Сессия #(\d+) завершена"
)
RE_TIMESTAMP = re.compile(r"^(\d{2}:\d{2}:\d{2})\s*\|")

# ============================================================
# GPU
# ============================================================
_gpu_cache = {"data": None, "ts": 0}

def get_gpu_info():
    now = time.time()
    if now - _gpu_cache["ts"] < 5:
        return _gpu_cache["data"]
    # 🔥 ФИКС 2026-05-14 (вечер 3): nvidia-smi.exe давал вспышки терминалов на Win11.
    # Переключение на NVML/pynvml (gpu_info модуль) — in-process, без subprocess.
    try:
        import gpu_info
        info = gpu_info.get_full()
        if info is not None:
            # info уже содержит правильные ключи (name, temp, gpu_util, mem_util,
            # vram_used, vram_total, power_draw, power_limit, fan_speed,
            # clock_current, clock_max, pstate). Кешируем и возвращаем.
            _gpu_cache["ts"] = now
            _gpu_cache["data"] = info
            return info
        # Fallback к старому subprocess коду если NVML не работает
        result = quiet_run(
            ["nvidia-smi",
             "--query-gpu=name,temperature.gpu,utilization.gpu,utilization.memory,"
             "memory.used,memory.total,power.draw,power.limit,fan.speed,"
             "clocks.current.graphics,clocks.max.graphics,pstate",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return None
        parts = [p.strip() for p in result.stdout.strip().split(",")]
        if len(parts) < 12:
            return None
        info = {
            "name": parts[0],
            "temp": int(parts[1]) if parts[1] not in ("[N/A]", "") else None,
            "gpu_util": int(parts[2]) if parts[2] not in ("[N/A]", "") else None,
            "mem_util": int(parts[3]) if parts[3] not in ("[N/A]", "") else None,
            "vram_used": int(parts[4]) if parts[4] not in ("[N/A]", "") else None,
            "vram_total": int(parts[5]) if parts[5] not in ("[N/A]", "") else None,
            "power_draw": float(parts[6]) if parts[6] not in ("[N/A]", "") else None,
            "power_limit": float(parts[7]) if parts[7] not in ("[N/A]", "") else None,
            "fan_speed": int(parts[8]) if parts[8] not in ("[N/A]", "") else None,
            "clock_current": int(parts[9]) if parts[9] not in ("[N/A]", "") else None,
            "clock_max": int(parts[10]) if parts[10] not in ("[N/A]", "") else None,
            "pstate": parts[11],
        }
        _gpu_cache["data"] = info
        _gpu_cache["ts"] = now
        return info
    except Exception:
        return None

# ============================================================
# Загрузка сессий
# ============================================================
SHIFTS = {
    "day":   {"start": 8, "end": 20, "label": "Дневная 8-20"},
    "night": {"start": 20, "end": 8, "label": "Ночная 20-8"},
}


def get_current_shift() -> str:
    """Определяет текущую смену по часу: day (8-19) или night (20-7)."""
    hour = datetime.now().hour
    return "day" if 8 <= hour < 20 else "night"


def _get_shift_dates(shift: str = "day"):
    """Возвращает (base_date, list_of_(date_str, hour_min, hour_max)) для фильтрации.

    Дневная: одна дата, часы 08..19
    Ночная: вечер (20..23) + утро следующего дня (00..07)
      Если сейчас 0-7  → ночная = вчера 20:00 .. сегодня 7:59
      Если сейчас 20-23 → ночная = сегодня 20:00 .. завтра 7:59
    """
    from datetime import timedelta
    now = datetime.now()
    today = now.date()

    if shift == "night":
        if now.hour < 8:
            # Утро — ночная смена началась вчера
            evening_date = (today - timedelta(days=1)).isoformat()
            morning_date = today.isoformat()
        else:
            # Вечер или день — ночная смена начинается сегодня
            evening_date = today.isoformat()
            morning_date = (today + timedelta(days=1)).isoformat()
        return evening_date, [
            (evening_date, "20", "24"),   # 20:00-23:59
            (morning_date, "00", "08"),   # 00:00-07:59
        ]
    else:
        # Дневная смена
        if now.hour < 8:
            # До 8 утра — показываем вчерашнюю дневную
            shift_date = (today - timedelta(days=1)).isoformat()
        else:
            shift_date = today.isoformat()
        return shift_date, [
            (shift_date, "08", "20"),
        ]


def _dir_matches_shift(dir_name: str, ranges: list) -> bool:
    """Проверяет, попадает ли директория сессии в диапазоны смены."""
    dir_date = dir_name[:10]
    dir_hour = dir_name[11:13]
    for range_date, hour_min, hour_max in ranges:
        if dir_date == range_date and dir_hour >= hour_min and dir_hour < hour_max:
            return True
    return False


def load_today_sessions(box_num: Optional[int] = None, shift: str = "day"):
    base_date, ranges = _get_shift_dates(shift)
    sessions = []
    boxes = {box_num: BOXES[box_num]} if box_num and box_num in BOXES else BOXES
    for bnum, box_dir in boxes.items():
        if not box_dir.exists():
            continue
        re_session_dir = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}_")
        all_dirs = sorted([d for d in box_dir.iterdir()
                          if d.is_dir() and re_session_dir.match(d.name)])
        shift_dirs = [d for d in all_dirs if _dir_matches_shift(d.name, ranges)]
        for d in shift_dirs:
            meta_path = d / "meta.json"
            if not meta_path.exists():
                continue
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                meta["_box"] = bnum
                meta["_dir_name"] = d.name
                meta["_has_thumbnail"] = (d / "thumbnail.jpg").exists()
                meta["_has_grid"] = (d / "grid.mp4").exists()
                sessions.append(meta)
            except (json.JSONDecodeError, OSError):
                continue
    return sessions

WASH_PRICES = {"car": 0, "truck": 0, "bus": 0}  # no business prices in this snapshot

def compute_stats(sessions):
    # Исключаем негативы из статистики
    sessions = [s for s in sessions if not s.get("is_negative")]
    if not sessions:
        return {"total": 0, "avg_duration": 0, "by_class": {}, "total_time": 0, "estimated_revenue": 0}
    durations = [s.get("duration_sec", 0) for s in sessions]
    by_class = {}
    revenue = 0
    for s in sessions:
        cls = s.get("vehicle_class", "unknown")
        if cls not in by_class:
            by_class[cls] = {"count": 0, "total_duration": 0}
        by_class[cls]["count"] += 1
        by_class[cls]["total_duration"] += s.get("duration_sec", 0)
        revenue += WASH_PRICES.get(cls, 500)
    for cls in by_class:
        bc = by_class[cls]
        bc["avg_duration"] = bc["total_duration"] / bc["count"] if bc["count"] else 0
    return {
        "total": len(sessions),
        "avg_duration": sum(durations) / len(durations),
        "total_time": sum(durations),
        "by_class": by_class,
        "estimated_revenue": revenue,
    }


def compute_hourly_stats(sessions, shift: str = "day"):
    """Статистика по часам для графика.

    Дневная: часы 8-19.  Ночная: часы 20-23, 0-7.
    """
    # Исключаем негативы
    sessions = [s for s in sessions if not s.get("is_negative")]
    hourly = {}
    if shift == "night":
        hours = list(range(20, 24)) + list(range(0, 8))
    else:
        hours = list(range(8, 20))
    for h in hours:
        hourly[h] = {"count": 0, "duration": 0}
    for s in sessions:
        start = s.get("start", "")
        m = re.match(r"\d{4}-\d{2}-\d{2}[_T](\d{2})", start)
        if m:
            hour = int(m.group(1))
            if hour in hourly:
                hourly[hour]["count"] += 1
                hourly[hour]["duration"] += s.get("duration_sec", 0)
    return hourly


def load_weekly_sessions():
    """7 календарных дней: группы отдельно от фрагментов и физических папок."""
    return RECORDING_INVENTORY.weekly()

# ============================================================
# LogTailer — парсинг логов
# ============================================================
class LogTailer:
    def __init__(self):
        self.box_status = {}
        self._file_handles = {}
        self._file_positions = {}
        self._current_date = None
        self._init_boxes()

    def _init_boxes(self):
        for bnum in BOXES:
            self.box_status[bnum] = {
                "state": "unknown",
                "vehicle_class": None,
                "duration_sec": 0,
                "detections": 0,
                "activity": 0.0,
                "presence_front": 0.0,
                "presence_rear": 0.0,
                "session_count": 0,
                "recording_active": False,
                "last_update": None,
            }

    def _log_path(self, box_num):
        """Find today's log or the most recent one."""
        today_path = LOG_DIR / f"бокс{box_num}_{date.today().isoformat()}.log"
        if today_path.exists():
            return today_path
        # Fallback: most recent log file for this box
        pattern = f"бокс{box_num}_*.log"
        logs = sorted(LOG_DIR.glob(pattern))
        return logs[-1] if logs else today_path

    def _open_log(self, box_num):
        path = self._log_path(box_num)
        if not path.exists():
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                f.seek(0, 2)  # seek to end
                self._file_positions[box_num] = f.tell()
        except OSError:
            pass

    def _read_new_lines(self, box_num):
        path = self._log_path(box_num)
        if not path.exists():
            return []
        if box_num not in self._file_positions:
            self._open_log(box_num)
        pos = self._file_positions.get(box_num, 0)
        try:
            try:
                size = path.stat().st_size
                if size < pos:
                    pos = 0
            except OSError:
                pass
            with open(path, "r", encoding="utf-8") as f:
                f.seek(pos)
                lines = f.readlines()
                self._file_positions[box_num] = f.tell()
                return lines
        except OSError:
            self._file_positions.pop(box_num, None)
            return []

    def _parse_line(self, line, box_num):
        line = line.strip()
        if not line:
            return None

        # Active status: OCCUPIED/WASHING/EXITING with data
        m = RE_STATUS_ACTIVE.search(line)
        if m:
            bnum = int(m.group(1))
            status = self.box_status.get(bnum, self.box_status.get(box_num))
            status["state"] = m.group(2).lower()
            status["vehicle_class"] = m.group(3)
            status["duration_sec"] = float(m.group(4))
            status["detections"] = int(m.group(5))
            status["activity"] = float(m.group(6))
            status["presence_front"] = float(m.group(7))
            status["presence_rear"] = float(m.group(8))
            status["recording_active"] = True
            status["last_update"] = datetime.now().isoformat()
            return {"type": "status", "box": bnum, "data": dict(status)}

        # Idle status
        m = RE_STATUS_IDLE.search(line)
        if m:
            bnum = int(m.group(1))
            status = self.box_status.get(bnum, self.box_status.get(box_num))
            status["state"] = m.group(2).lower()
            status["vehicle_class"] = None
            status["duration_sec"] = 0
            status["detections"] = 0
            status["activity"] = 0.0
            status["session_count"] = int(m.group(3))
            status["recording_active"] = True
            status["last_update"] = datetime.now().isoformat()
            return {"type": "status", "box": bnum, "data": dict(status)}

        # State change
        m = RE_STATE_CHANGE.search(line)
        if m:
            bnum = int(m.group(1))
            status = self.box_status.get(bnum, self.box_status.get(box_num))
            status["state"] = m.group(3).lower()
            status["recording_active"] = True
            status["last_update"] = datetime.now().isoformat()
            return {
                "type": "state_change",
                "box": bnum,
                "from": m.group(2),
                "to": m.group(3),
                "reason": m.group(4) or "",
            }

        # Session end
        m = RE_SESSION_END.search(line)
        if m:
            return {"type": "session_end", "box": int(m.group(1)), "num": int(m.group(2))}

        return None

    def poll(self):
        """Poll all box logs, return list of events."""
        today = date.today()
        if self._current_date != today:
            # Date changed — clear positions so new logs are read from the start
            self._file_positions.clear()
            self._current_date = today

        events = []
        for bnum in BOXES:
            lines = self._read_new_lines(bnum)
            for line in lines:
                evt = self._parse_line(line, bnum)
                if evt:
                    events.append(evt)
        return events

    def read_full_log(self, box_num):
        """Read full log for today and parse all status lines (for initial state)."""
        path = self._log_path(box_num)
        if not path.exists():
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    self._parse_line(line, box_num)
        except OSError:
            pass


# ============================================================
# FastAPI app
# ============================================================
tailer = LogTailer()

@asynccontextmanager
async def lifespan(app):
    # Startup: read full logs to get current state
    for bnum in BOXES:
        tailer.read_full_log(bnum)
        tailer._open_log(bnum)
    try:
        yield
    finally:
        await asyncio.to_thread(FRAME_READER.close)

app = FastAPI(title="Автомойка — Мониторинг", lifespan=lifespan)

@app.middleware("http")
async def local_snapshot_read_only(request: Request, call_next):
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        return JSONResponse({"detail": "Эта копия панели открыта только для просмотра"}, status_code=405)
    return await call_next(request)

_db_error_times = {}


def _log_database_error(context, error):
    """Keep failures visible even when the watchdog launches with stderr=DEVNULL."""
    now = time.monotonic()
    if now - _db_error_times.get(context, -60) < 60:
        return
    _db_error_times[context] = now
    try:
        LOG_DIR.mkdir(exist_ok=True)
        with (LOG_DIR / 'dashboard-errors.log').open('a', encoding='utf-8') as handle:
            handle.write(f'{datetime.now().isoformat()} {context}: {type(error).__name__}: {error}\n')
            handle.write(traceback.format_exc() + '\n')
    except OSError:
        pass


# --- API Logging Middleware ---
@app.middleware("http")
async def api_logging_middleware(request: Request, call_next):
    if request.url.path.startswith("/api/"):
        t0 = time.time()
        response = await call_next(request)
        frame_decision = request.method == "PUT" and request.url.path.endswith("/plate")
        if ((frame_decision or request.method in ("POST", "PATCH", "DELETE"))
                and not request.url.path.endswith("/ocr") and response.status_code < 400
                and request.url.path.startswith(("/api/session/", "/api/sessions/", "/api/negative/"))):
            await asyncio.to_thread(RECORDING_INVENTORY.invalidate)
        duration_ms = (time.time() - t0) * 1000
        try:
            db.log_api_call(request.url.path, request.method, response.status_code, duration_ms)
        except Exception as error:
            _log_database_error('api_logging', error)
        return response
    return await call_next(request)


# --- API ---

@app.get("/api/status")
async def api_status():
    tailer.poll()
    return tailer.box_status


@app.get("/api/plate-history")
async def api_plate_history(plate: str = "", exclude: str = "", limit: int = 10):
    """🔥 2026-07-31 (редизайн, этап 0): визиты этого номера ранее.

    Для блока «N-й визит» в панели сессии: одновременно подсказка о постоянном
    клиенте и косвенная проверка кандидата — если номер уже приезжал в таком
    написании, принимать безопасно. Ищем и по plate_number, и по corrected_plate
    (COALESCE-логика: corrected имеет приоритет, см. 10-РЕШЕНИЯ-И-ПОРОГИ).
    """
    plate = (plate or "").strip().upper()
    if len(plate) < 5:
        return {"plate": plate, "visits": []}
    conn = db._get_conn()
    rows = conn.execute(
        """
        SELECT dir_name, box, start_time, duration_sec,
               COALESCE(NULLIF(corrected_plate, ''), plate_number) AS plate
        FROM sessions
        WHERE COALESCE(NULLIF(corrected_plate, ''), plate_number) = ?
          AND dir_name != ?
          AND COALESCE(is_negative, 0) = 0
          AND COALESCE(is_dismissed, 0) = 0
          AND merged_into IS NULL
        ORDER BY start_time DESC
        LIMIT ?
        """,
        (plate, exclude or "", max(1, min(limit, 50))),
    ).fetchall()
    visits = [
        {
            "dir_name": r["dir_name"],
            "box": r["box"],
            "start_time": r["start_time"],
            "duration_sec": r["duration_sec"],
        }
        for r in rows
    ]
    return {"plate": plate, "count": len(visits), "visits": visits}


@app.get("/api/freshness")
async def api_freshness():
    """🔥 2026-07-30: свежесть данных — когда была последняя записанная сессия.

    Watchdog'и проверяют «жив ли процесс», но не «появляются ли записи»:
    из-за этого провал 16.06→29.07 (6 недель без единой сессии при живых
    процессах) никто не заметил. Этот эндпоинт — сигнал для баннера на
    дашборде и для внешних проверок.

    start_time хранится как '2026-07-30_15-14-26' — SQLite date() его не
    парсит (см. 11-OCR-КАЧЕСТВО/10-РЕШЕНИЯ-И-ПОРОГИ), поэтому строковый
    max + разбор в Python.
    """
    from datetime import datetime
    conn = db._get_conn()
    row = conn.execute(
        "SELECT MAX(start_time) AS latest FROM sessions WHERE start_time IS NOT NULL"
    ).fetchone()
    latest = row["latest"] if row else None
    age_hours = None
    if latest:
        try:
            dt = datetime.strptime(latest[:19], "%Y-%m-%d_%H-%M-%S")
            age_hours = round((datetime.now() - dt).total_seconds() / 3600, 1)
        except ValueError:
            pass
    return {"latest_session": latest, "age_hours": age_hours}

def queue_reason(row, now):
    """Classify the evidence. Operator acknowledgement is a separate field."""
    if row.get("is_dismissed") or row.get("merged_into"):
        return None
    plate = row.get("corrected_plate") or row.get("plate_number") or row.get("group_plate_number")
    if plate and row.get("is_negative"):
        return "negplate"
    if not row.get("corrected_plate") and (row.get("plate_role_unverified")
                                           or row.get("plate_rejected_reason") == "plate_role_unverified"):
        return "plate_role"
    full = row.get("plate_candidates") or row.get("plate_invalid_candidates") or []
    votes = {}
    strongest = 0
    for candidate in full:
        if not isinstance(candidate, dict) or candidate.get("review_only") or not isinstance(candidate.get("text"), str):
            continue
        text = normalize_plate(candidate["text"])
        count = candidate.get("votes")
        if not isinstance(count, int) or count <= 0:
            continue
        strongest = max(strongest, count)
        if validate_plate(text):
            votes[text] = max(votes.get(text, 0), count)
    top = max(votes.values(), default=0)
    if not row.get("corrected_plate") and sum(n == top for n in votes.values()) > 1:
        try:
            saved_votes = int(row.get("plate_votes") or 0)
        except (ValueError, TypeError, OverflowError):
            saved_votes = 0
        if not plate or (votes.get(normalize_plate(plate)) == top and saved_votes <= top):
            return "tie"
    if plate:
        return None
    if not votes and strongest >= 3:
        return "badformat"
    if full or row.get("ocr_done"):
        return "noplate"
    try:
        end = datetime.fromisoformat(row["end"]).timestamp()
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        return None
    return "noocr" if now - end >= 15 * 60 else None


def review_rows(rows, grouped):
    now = time.time()
    result = enrich_session_groups(rows)
    boundary_review.attach(result)
    by_source = {(r["box"], r["dir_name"]): r for r in result}
    for report in db.vehicle_change_reports(names=[r["dir_name"] for r in result]):
        source = by_source.get((report["box"], report["dir_name"]))
        if source is None:
            continue
        report["url"] = vehicle_change_url(report)
        source.setdefault("vehicle_change_reports", []).append(report)
        main = by_source.get((report["box"], source.get("merged_into")))
        if main is not None and main is not source:
            main.setdefault("vehicle_change_reports", []).append(report)
    for row in result:
        row["queue_reason"] = "vehicle_change" if row.get("vehicle_change_reports") else queue_reason(row, now)
        if row.get("boundary_windows") and not row.get("reviewed_at") and row["queue_reason"] != "vehicle_change":
            row["queue_reason"] = "possible_vehicle_change"
    return [row for row in result if not (grouped and row.get("merged_into"))]


@app.get("/api/sessions/today")
async def api_sessions_today(shift: str = "", grouped: int = 0):
    """
    Сессии за сегодняшнюю смену.

    Параметры:
      shift   = day|night (по умолчанию — текущая)
      grouped = 1 → скрыть merged-children, в main вернуть aggregated_count и
                aggregated_duration_sec (сумма по всей группе). Используется
                клиентами (carwash-web /api/camera-pending), которым важно
                видеть «одну машину = одна запись».
                По умолчанию (0) — отдаём всё, дочерние с полем merged_into,
                клиент сам решает как отобразить (наш дашборд раскрывает).
    """
    if shift not in ("day", "night"):
        shift = get_current_shift()
    sessions = load_today_sessions(shift=shift)
    # Подтягиваем overrides оператора (исправленный номер, заметка, флаги, merge)
    dir_names = [s.get("_dir_name") for s in sessions if s.get("_dir_name")]
    overrides = db.get_session_overrides(dir_names)

    # Считаем агрегаты по группам (для grouped-режима и просто как доп. поле)
    children_by_main = {}     # main_dir_name → list of children dicts {dur, dir_name}
    for s in sessions:
        dn = s.get("_dir_name")
        ov = overrides.get(dn, {})
        merged_into = ov.get("merged_into")
        if merged_into:
            children_by_main.setdefault(merged_into, []).append({
                "dir_name": dn,
                "duration_sec": s.get("duration_sec", 0) or 0,
            })

    result = []
    for s in sessions:
        dir_name = s.get("_dir_name")
        ov = overrides.get(dir_name, {})
        merged_into = ov.get("merged_into")
        is_main = bool(ov.get("merge_group_id")) and not merged_into
        # Дочерние нужны для номера группы; фильтруем их после агрегации.
        # Для main или одиночной — считаем aggregated (даже если одиночная,
        # чтобы клиенту был один и тот же контракт)
        kids = children_by_main.get(dir_name, [])
        aggregated_count = 1 + len(kids)
        aggregated_duration_sec = (s.get("duration_sec", 0) or 0) + sum(k["duration_sec"] for k in kids)
        result.append({
            "box": s.get("_box"),
            "dir_name": dir_name,
            "vehicle_class": s.get("vehicle_class"),
            "start": s.get("start"),
            "end": s.get("end"),
            "duration_sec": s.get("duration_sec", 0),
            "washing_sec": s.get("washing_sec", 0),
            "yolo_detections": s.get("yolo_detections", 0),
            "plate_number": s.get("plate_number"),
            "plate_confidence": s.get("plate_confidence", 0),
            # 🔥 2026-07-30: кандидаты OCR отдаём в список — оператор принимает номер
            # одним кликом, не открывая модалку. См. 11-OCR-КАЧЕСТВО/10-РЕШЕНИЯ-И-ПОРОГИ.
            "plate_invalid_candidates": s.get("plate_invalid_candidates"),
            # 🔥 2026-07-31 (редизайн): полный список с conf, есть у новых сессий
            "plate_candidates": s.get("plate_candidates"),
            "plate_votes": s.get("plate_votes"),
            "plate_rejected_reason": s.get("plate_rejected_reason"),
            "plate_role_unverified": bool(s.get("plate_role_unverified")),
            "archive_split": bool(s.get("archive_split")),
            "ocr_done": s.get("ocr_done", False),
            "has_thumbnail": s.get("_has_thumbnail", False),
            "has_grid": s.get("_has_grid", False),
            "is_negative": s.get("is_negative", False),
            # Operator overrides:
            "merged_into": merged_into,
            "merge_group_id": ov.get("merge_group_id"),
            "merge_kind": ov.get("merge_kind"),
            "corrected_plate": ov.get("corrected_plate"),
            "trailer_plate": ov.get("trailer_plate"),
            "reviewed_at": ov.get("reviewed_at"),
            "note": ov.get("note"),
            "is_for_retraining": bool(ov.get("is_for_retraining") or 0),
            "is_dismissed": bool(ov.get("is_dismissed") or 0),
            # Агрегаты группы (для main или одиночной — = 1; в grouped полезно)
            "aggregated_count": aggregated_count,
            "aggregated_duration_sec": aggregated_duration_sec,
            "is_main": is_main,
        })
    return review_rows(result, grouped)


# ============================================================
# Operator overrides API: merge / edit / retraining-list
# ============================================================

@app.post("/api/sessions/merge")
async def api_sessions_merge(payload: dict):
    """Body: {"box": 1, "dirs": ["dir1","dir2"], "main": "dir1"} → объединить в группу."""
    try:
        box = int(payload.get("box", 0))
        dirs = payload.get("dirs", [])
        main = payload.get("main")
    except (TypeError, ValueError):
        return JSONResponse({"error": "invalid payload"}, status_code=400)
    if (not isinstance(dirs, list) or any(not isinstance(d, str) or not d
            or d in ('.', '..') or '/' in d or '\\' in d or ':' in d for d in dirs)):
        return JSONResponse({"error": "invalid session names"}, status_code=400)
    dirs = list(dict.fromkeys(dirs))
    if not box or len(dirs) < 2 or not isinstance(main, str) or main not in dirs:
        return JSONResponse({"error": "need box, dirs[>=2], main in dirs"}, status_code=400)
    box_dir = BOXES.get(box)
    if not box_dir:
        return JSONResponse({"error": f"unknown box {box}"}, status_code=400)
    if any(not (box_dir / d / 'meta.json').is_file() for d in dirs):
        return JSONResponse({"error": "Одна из записей недоступна. Обновите список."}, status_code=400)
    try:
        group_id = db.merge_sessions(box, dirs, main,
                                     session_paths={d: str(box_dir / d) for d in dirs},
                                     merge_kind=payload.get("merge_kind"))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except sqlite3.Error as error:
        _log_database_error('merge', error)
        busy = (getattr(error, 'sqlite_errorcode', 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        return JSONResponse({"error": (
            "База временно занята. Выделение сохранено, повторите объединение." if busy else
            "Не удалось сохранить объединение. Выделение сохранено; ошибка записана в журнал.")},
            status_code=503 if busy else 500)
    return {
        "ok": True,
        "group_id": group_id,
        "main": main,
        "merged_children": [d for d in dirs if d != main],
    }


@app.post("/api/sessions/unmerge")
async def api_sessions_unmerge(payload: dict):
    """Body: {"dir_name": "..."} — разъединить группу, в которой состоит эта сессия."""
    dir_name = payload.get("dir_name")
    if not dir_name:
        return JSONResponse({"error": "missing dir_name"}, status_code=400)
    success = db.unmerge_session(dir_name)
    return {"ok": success}


@app.patch("/api/session/{box}/{dir_name}")
async def api_session_patch(box: int, dir_name: str, payload: dict):
    """Body: {"corrected_plate": "...", "note": "...", "is_for_retraining": true, "is_dismissed": false}.
    Любые поля опциональны."""
    box_dir = BOXES.get(box)
    if not box_dir:
        return JSONResponse({"error": f"unknown box {box}"}, status_code=400)
    db.ensure_session_row(box, dir_name, str(box_dir / dir_name))
    # Нормализуем boolean-like значения
    fields = {}
    for k in db.ALLOWED_OVERRIDE_FIELDS:
        if k in payload:
            v = payload[k]
            if k in ("is_for_retraining", "is_dismissed", "is_for_review"):
                fields[k] = 1 if v in (True, 1, "1", "true", "True") else 0
            else:
                fields[k] = (str(v).strip() if v is not None else None) or None
    if not fields:
        return JSONResponse({"error": "no allowed fields"}, status_code=400)
    # 🔥 2026-05-25: auto-set retrain_reason если меняем corrected_plate (OCR ошибся)
    # или is_for_retraining=true без явного reason — это feedback loop для retraining.
    if fields.get("corrected_plate") and not fields.get("retrain_reason"):
        fields["retrain_reason"] = "ocr_wrong"
        fields["is_for_retraining"] = 1  # corrected_plate → автоматом в датасет
    elif fields.get("is_for_retraining") == 1 and not fields.get("retrain_reason"):
        fields["retrain_reason"] = "manual"
    try:
        db.update_session_overrides(dir_name, **fields)
    except ValueError as error:
        return JSONResponse({"error":str(error)}, status_code=409)
    return {"ok": True, "updated": fields}


@app.get("/api/sessions/for-retraining")
async def api_sessions_for_retraining(limit: int = 200, reason: str = ""):
    """Список сессий, помеченных оператором для переобучения.

    Параметры:
      limit — макс. число сессий (default 200)
      reason — фильтр: 'merge_split' / 'ocr_wrong' / 'manual' (опционально)
    """
    rows = db.get_for_retraining(limit)
    if reason:
        rows = [r for r in rows if r.get("retrain_reason") == reason]
    return rows


@app.post("/api/session/{box}/{dir_name}/open-folder")
async def api_open_folder(box: int, dir_name: str):
    """🔥 2026-05-25: открывает папку сессии в Проводнике Windows (для копирования видео)."""
    if box not in BOXES:
        return JSONResponse({"error": "unknown box"}, status_code=404)
    path = BOXES[box] / dir_name
    if not path.exists():
        return JSONResponse({"error": "session not found"}, status_code=404)
    try:
        # explorer.exe — Windows-native, не требует console
        subprocess.Popen(
            ["explorer", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=0x08000000 if os.name == "nt" else 0,
            close_fds=True,
        )
        return {"ok": True, "path": str(path)}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/sessions/group/{group_id}/diagnose")
async def api_diagnose_merge_group(group_id: str):
    rows = db._get_conn().execute(
        "SELECT dir_name, box, merged_into, corrected_plate, plate_number "
        "FROM sessions WHERE merge_group_id = ?", (group_id,)).fetchall()
    if not rows:
        return JSONResponse({"error": "group not found"}, status_code=404)
    return build_diagnosis(group_id, [dict(r) for r in rows], BOXES)


@app.get("/api/sessions/boundary/{box}/{dir_name}/{edge}")
def api_session_boundary(box: int, dir_name: str, edge: str):
    # Decode on a worker thread, never on the async dashboard loop.
    try:
        jpeg = read_boundary_jpeg(BOXES.get(box), dir_name, edge)
    except ValueError:
        return JSONResponse({"error": "invalid boundary request"}, status_code=400)
    if jpeg is None:
        return JSONResponse({"error": "Граничный кадр недоступен"}, status_code=404)
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=60"})


@app.get("/api/sessions/{box}/{dir_name}/frames")
def api_frame_sources(box: int, dir_name: str):
    try:
        return frame_sources(BOXES.get(box), dir_name)
    except ValueError:
        return JSONResponse({"error": "Неверный адрес записи"}, status_code=400)


@app.get("/api/sessions/{box}/{dir_name}/candidate-frames")
def api_candidate_frames(box: int, dir_name: str, text: str = Query(min_length=1, max_length=12)):
    try:
        return {"frames": find_candidate_frames(BOXES.get(box), dir_name, text)}
    except ValueError:
        return JSONResponse({"error": "Неверный адрес записи"}, status_code=400)


@app.get("/frames/{box}/{dir_name}/{camera}/{index}.png")
def api_archive_frame(box: int, dir_name: str, camera: str, index: int):
    try:
        png = read_archive_frame(BOXES.get(box), dir_name, camera, index)
    except ValueError:
        return JSONResponse({"error": "Неверный адрес кадра"}, status_code=400)
    if png is None:
        return JSONResponse({"error": "Кадр недоступен"}, status_code=404)
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=30",
                    "ETag": '"' + hashlib.sha256(png).hexdigest() + '"'})


@app.post("/api/sessions/{box}/{dir_name}/frames/{camera}/{index}/ocr")
def api_frame_ocr(box: int, dir_name: str, camera: Literal["front", "rear", "grid"], index: int, request: Request):
    try:
        png = read_archive_frame(BOXES.get(box), dir_name, camera, index)
    except ValueError:
        return JSONResponse({"error": "Неверный адрес кадра"}, status_code=400)
    if png is None:
        return JSONResponse({"error": "Кадр недоступен"}, status_code=404)
    expected = request.headers.get("if-match")
    if expected and expected != '"' + hashlib.sha256(png).hexdigest() + '"':
        return JSONResponse({"error": "Архивный кадр изменился. Откройте запись заново."}, status_code=412)
    try:
        candidates = FRAME_READER.read(png)
    except FrameOcrBusy:
        return JSONResponse({"error": "OCR читает другой кадр. Повторите через несколько секунд."},
                            status_code=429, headers={"Retry-After": "3"})
    except (OSError, FrameOcrUnavailable) as error:
        return JSONResponse({"error": str(error) if isinstance(error, FrameOcrUnavailable)
                             else "Не удалось запустить OCR."}, status_code=503)
    return {"box": box, "dir_name": dir_name, "camera": camera, "index": index, "candidates": candidates}


class FramePlate(BaseModel):
    plate: str = Field(min_length=5, max_length=12, pattern=r"^[A-ZА-Я0-9]+$")
    reading: str | None = Field(default=None, max_length=12)
    expected: str | None
    role: Literal["vehicle", "tractor", "trailer"] | None = None


@app.put("/api/sessions/{box}/{dir_name}/frames/{camera}/{index}/plate")
def api_confirm_frame_plate(box: int, dir_name: str, camera: Literal["front", "rear", "grid"],
                            index: int, decision: FramePlate, request: Request):
    try:
        info = frame_sources(BOXES.get(box), dir_name).get(camera)
    except ValueError:
        return JSONResponse({"error": "Неверный адрес записи"}, status_code=400)
    if not info or not 0 <= index < info["frames"]:
        return JSONResponse({"error": "Кадр недоступен"}, status_code=404)
    expected_frame = request.headers.get("if-match")
    if expected_frame:
        png = read_archive_frame(BOXES[box], dir_name, camera, index)
        if png is None or expected_frame != '"' + hashlib.sha256(png).hexdigest() + '"':
            return JSONResponse({"error": "Архивный кадр изменился. Откройте запись заново."}, status_code=412)
    plate = normalize_plate(decision.plate)
    role = decision.role or "vehicle"
    folder = session_path(BOXES[box], dir_name)
    vehicle_class = read_json(folder / "meta.json").get("vehicle_class")
    if role == "vehicle" and vehicle_class == "truck":
        return JSONResponse({"error": "Укажите, чей номер виден на кадре — тягача или прицепа."}, status_code=422)
    try:
        receipt = db.confirm_frame_plate(box, dir_name, str(folder), camera, index,
                                         index / info["fps"], plate,
                                         normalize_plate(decision.reading or ""), decision.expected, role)
    except ValueError as error:
        return JSONResponse({"error": str(error)}, status_code=409)
    field = "trailer_plate" if role == "trailer" else "corrected_plate"
    return {"plate": plate, "role": role, "fields": {field: plate},
            "receipt": receipt, "marks": api_frame_marks(box, dir_name)}


@app.delete("/api/sessions/{box}/{dir_name}/frame-decisions/{receipt}")
def api_undo_frame_plate(box: int, dir_name: str, receipt: int):
    try:
        fields = db.undo_frame_plate(box, dir_name, receipt)
    except ValueError as error:
        return JSONResponse({"error": str(error)}, status_code=409)
    return {"fields": fields, "marks": api_frame_marks(box, dir_name)}


class FrameMark(BaseModel):
    purpose: Literal["plate", "vehicle", "other"]
    note: str = Field(default="", max_length=240)


@app.get("/api/sessions/{box}/{dir_name}/frame-marks")
def api_frame_marks(box: int, dir_name: str):
    marks = db.frame_marks(box, dir_name)
    for mark in marks:
        if mark["purpose"] == "vehicle_change":
            mark["url"] = vehicle_change_url({**mark,"dir_name":dir_name})
    return marks


def vehicle_change_url(report):
    name, camera, index = report["dir_name"], report["camera"], report["frame_index"]
    if report.get("resolved_dir"):
        name, camera, index = report["resolved_dir"], report["resolved_camera"], report["resolved_frame_index"]
    return "/v2?" + urlencode({"date":name[:10], "session":name, "camera":camera, "frame":index+1})


@app.get("/api/sessions/vehicle-changes")
def api_vehicle_changes(status: Literal["pending","resolved","all"] = "pending"):
    reports = db.vehicle_change_reports(status)
    return [{**row, "url":vehicle_change_url(row)} for row in reports]


@app.put("/api/sessions/{box}/{dir_name}/vehicle-change/{camera}/{index}")
def api_report_vehicle_change(box: int, dir_name: str, camera: Literal["front","rear","grid"], index: int, request: Request):
    try:
        folder = session_path(BOXES.get(box), dir_name)
        info = frame_sources(BOXES.get(box), dir_name).get(camera)
    except ValueError:
        return JSONResponse({"error":"Неверный адрес записи."}, status_code=400)
    if not info or not 0 <= index < info["frames"]:
        return JSONResponse({"error":"Кадр недоступен."}, status_code=404)
    if not read_json(folder / "meta.json").get("end"):
        return JSONResponse({"error":"Дождитесь завершения записи."}, status_code=409)
    expected = request.headers.get("if-match")
    if not expected:
        return JSONResponse({"error":"Откройте исходный кадр перед отметкой."}, status_code=428)
    png = read_archive_frame(BOXES[box], dir_name, camera, index)
    if png is None or expected != '"' + hashlib.sha256(png).hexdigest() + '"':
        return JSONResponse({"error":"Кадр в архиве изменился. Откройте запись заново."}, status_code=412)
    try:
        db.report_vehicle_change(box, dir_name, camera, index, index / info["fps"], expected[1:-1])
    except ValueError as error:
        return JSONResponse({"error":str(error)}, status_code=409)
    return api_frame_marks(box, dir_name)


@app.delete("/api/sessions/{box}/{dir_name}/vehicle-change/{camera}/{index}")
def api_withdraw_vehicle_change(box: int, dir_name: str, camera: Literal["front","rear","grid"], index: int):
    try:
        session_path(BOXES.get(box), dir_name)
        db.withdraw_vehicle_change(box, dir_name, camera, index)
    except ValueError as error:
        return JSONResponse({"error":str(error)}, status_code=409)
    return api_frame_marks(box, dir_name)


@app.put("/api/sessions/{box}/{dir_name}/frame-marks/{camera}/{index}")
def api_save_frame_mark(box: int, dir_name: str, camera: str, index: int, mark: FrameMark):
    try:
        info = frame_sources(BOXES.get(box), dir_name).get(camera)
    except ValueError:
        return JSONResponse({"error": "Неверный адрес записи"}, status_code=400)
    if not info or not 0 <= index < info["frames"]:
        return JSONResponse({"error": "Кадр недоступен"}, status_code=404)
    note = mark.note.strip()
    if mark.purpose == "other" and not note:
        return JSONResponse({"error": "Укажите, что видно на кадре"}, status_code=422)
    db.save_frame_mark(box, dir_name, camera, index, index / info["fps"], mark.purpose, note)
    return api_frame_marks(box, dir_name)


@app.delete("/api/sessions/{box}/{dir_name}/frame-marks/{camera}/{index}")
def api_remove_frame_mark(box: int, dir_name: str, camera: str, index: int):
    db.remove_frame_mark(box, dir_name, camera, index)
    return api_frame_marks(box, dir_name)


@app.put("/api/sessions/{box}/{dir_name}/frame-departures/{camera}/{index}")
def api_mark_departure(box: int, dir_name: str, camera: Literal["front", "rear", "grid"], index: int, request: Request):
    try:
        info = frame_sources(BOXES.get(box), dir_name).get(camera)
    except ValueError:
        return JSONResponse({"error": "Неверный адрес записи"}, status_code=400)
    if not info or not 0 <= index < info["frames"]:
        return JSONResponse({"error": "Кадр недоступен"}, status_code=404)
    expected = request.headers.get("if-match")
    if expected:
        png = read_archive_frame(BOXES[box], dir_name, camera, index)
        if png is None or expected != '"' + hashlib.sha256(png).hexdigest() + '"':
            return JSONResponse({"error": "Архивный кадр изменился. Откройте запись заново."}, status_code=412)
    db.frame_departure(box, dir_name, camera, index, index / info["fps"])
    return api_frame_marks(box, dir_name)


@app.delete("/api/sessions/{box}/{dir_name}/frame-departures/{camera}/{index}")
def api_clear_departure(box: int, dir_name: str, camera: Literal["front", "rear", "grid"], index: int):
    try:
        session_path(BOXES.get(box), dir_name)
    except ValueError:
        return JSONResponse({"error": "Неверный адрес записи"}, status_code=400)
    if index < 0:
        return JSONResponse({"error": "Неверный кадр"}, status_code=400)
    db.frame_departure(box, dir_name, camera, index)
    return api_frame_marks(box, dir_name)


@app.get("/review-fragments", response_class=HTMLResponse)
def review_fragments_page(date: Optional[str] = None):
    try:
        day = datetime.strptime(date, "%Y-%m-%d") if date else datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    except ValueError:
        return HTMLResponse("Некорректная дата", status_code=400)
    rows = pending_fragments(BOXES, day, day + timedelta(days=1, microseconds=-1))
    body = '<p>За выбранную дату коротких фрагментов для проверки нет. Ранее удалённые видео сюда автоматически не возвращаются.</p>'
    if rows:
        body = ''
        for row in sorted(rows, key=lambda r: r['start_iso']):
            body += '<article><h2>Бокс ' + str(row['box']) + ' · ' + html_escape(row['start_iso'][11:19]) + '</h2><p>' + str(round(row['duration_sec'],1)) + 'с · ' + html_escape(row['reason']) + '</p>'
            for cam, url in row['videos'].items():
                body += '<a href="' + html_escape(url, quote=True) + '" target="_blank" rel="noopener">' + ('Передняя камера' if cam == 'front' else 'Задняя камера') + '</a> '
            body += '</article>'
    return HTMLResponse('<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Короткие записи на проверку</title><style>body{background:#101115;color:#eee;font:17px system-ui;max-width:850px;margin:30px auto;padding:16px}a{color:#76baff}article{padding:16px;border:1px solid #444;border-radius:12px;margin:14px 0}input,button{font:inherit;padding:8px}p{line-height:1.5}</style><a href="/">← Дашборд</a><h1>Короткие записи на проверку</h1><p>Видео сохранены. Они не включены в счётчик машин: сначала нужно проверить, что попало в кадр.</p><form><label>Дата <input type="date" name="date" value="' + day.strftime('%Y-%m-%d') + '"></label> <button>Показать</button></form>' + body + '</html>')


@app.get("/api/sessions/merge-groups")
async def api_sessions_merge_groups(limit: int = 100):
    """🔥 2026-05-25 (идея владельца): группы объединённых оператором сессий.

    Для каждой merge-группы возвращает {main, children, total_duration, plate}.
    Это датасет для переобучения YOLO детекции: каждая группа = реальная одна машина
    которую модель разорвала на N кусков. Кадры из всех сессий группы образуют
    непрерывное видео мойки одной машины — ценный training data для tracking.

    Параметры:
      limit — макс. число групп (default 100)
    """
    conn = db._get_conn()
    # Получаем все merge_group_id с количеством сессий >=2
    groups = conn.execute(
        "SELECT merge_group_id, COUNT(*) as n FROM sessions "
        "WHERE merge_group_id IS NOT NULL "
        "GROUP BY merge_group_id "
        "ORDER BY MAX(rowid) DESC "
        "LIMIT ?",
        (limit,)
    ).fetchall()
    result = []
    for g in groups:
        gid = g["merge_group_id"]
        members = conn.execute(
            "SELECT dir_name, box, merged_into, corrected_plate, plate_number, "
            "is_for_retraining, retrain_reason "
            "FROM sessions WHERE merge_group_id = ? ORDER BY dir_name",
            (gid,)
        ).fetchall()
        main = next((m for m in members if not m["merged_into"]), None)
        if not main:
            continue
        plate = main["corrected_plate"] or main["plate_number"] or ""
        result.append({
            "merge_group_id": gid,
            "main_dir_name": main["dir_name"],
            "box": main["box"],
            "plate": plate,
            "children_count": len(members) - 1,
            "members": [dict(m) for m in members],
            "is_for_retraining": bool(main["is_for_retraining"]),
            "retrain_reason": main["retrain_reason"],
        })
    return result

@app.get("/api/stats")
async def api_stats(shift: str = ""):
    if shift not in ("day", "night"):
        shift = get_current_shift()
    _, ranges = _get_shift_dates(shift)
    sessions, inventory_status = await asyncio.to_thread(RECORDING_INVENTORY.shift, ranges)
    stats = compute_stats(sessions)
    stats.update(inventory_status)
    stats["current_shift"] = shift
    return stats

@app.get("/api/stats/hourly")
async def api_stats_hourly(shift: str = ""):
    if shift not in ("day", "night"):
        shift = get_current_shift()
    _, ranges = _get_shift_dates(shift)
    sessions, _ = await asyncio.to_thread(RECORDING_INVENTORY.shift, ranges)
    return compute_hourly_stats(sessions, shift=shift)

@app.get("/api/sessions/week")
async def api_sessions_week():
    return await asyncio.to_thread(load_weekly_sessions)


@app.get("/api/recordings/inventory")
async def api_recording_inventory(page: int = 1, page_size: int = 25, q: str = "",
                                  box: int = 1, kind: str = "all", status: str = "all",
                                  sort: str = "date", from_date: str = "", to_date: str = ""):
    try:
        return await asyncio.to_thread(RECORDING_INVENTORY.query, page=page, page_size=page_size,
                                       q=q, box=box, kind=kind, status=status, sort=sort,
                                       from_date=from_date, to_date=to_date)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.get("/api/recordings/training-report", response_class=PlainTextResponse)
async def api_recording_training_report():
    if not read_training_evidence(BOXES):
        return PlainTextResponse("Подтверждённый отчёт для этого источника не подключён", status_code=404)
    return (BASE_DIR / "recording_training_audit.md").read_text(encoding="utf-8")


def load_sessions_range(from_date: str, to_date: str):
    """Загружает все сессии в диапазоне дат [from_date, to_date] включительно.
    from_date/to_date в формате YYYY-MM-DD.
    Возвращает список метов сессий с _box, _dir_name, _has_thumbnail, _has_grid."""
    try:
        d_from = date.fromisoformat(from_date)
        d_to = date.fromisoformat(to_date)
    except (ValueError, TypeError):
        return []
    if d_from > d_to:
        d_from, d_to = d_to, d_from

    sessions = []
    for bnum, box_dir in BOXES.items():
        if not box_dir.exists():
            continue
        re_session_dir = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}_")
        for d in sorted(box_dir.iterdir()):
            if not d.is_dir() or not re_session_dir.match(d.name):
                continue
            try:
                dir_date = date.fromisoformat(d.name[:10])
            except ValueError:
                continue
            if dir_date < d_from or dir_date > d_to:
                continue
            meta_path = d / "meta.json"
            if not meta_path.exists():
                continue
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                meta["_box"] = bnum
                meta["_dir_name"] = d.name
                meta["_has_thumbnail"] = (d / "thumbnail.jpg").exists()
                meta["_has_grid"] = (d / "grid.mp4").exists()
                sessions.append(meta)
            except (json.JSONDecodeError, OSError):
                continue
    return sessions


@app.get("/api/sessions/range")
async def api_sessions_range(from_date: str, to_date: str, grouped: int = 0):
    """Сессии за произвольный диапазон дат [from_date, to_date] включительно.

    Параметры:
      from_date, to_date — YYYY-MM-DD
      grouped = 1 → скрыть merged-children, в main вернуть aggregated_count и
                aggregated_duration_sec. Аналогично /api/sessions/today.

    Используется carwash-web для страницы /wash-log/unprocessed.
    """
    sessions = load_sessions_range(from_date, to_date)
    dir_names = [s.get("_dir_name") for s in sessions if s.get("_dir_name")]
    overrides = db.get_session_overrides(dir_names)

    children_by_main = {}
    for s in sessions:
        dn = s.get("_dir_name")
        ov = overrides.get(dn, {})
        merged_into = ov.get("merged_into")
        if merged_into:
            children_by_main.setdefault(merged_into, []).append({
                "dir_name": dn,
                "duration_sec": s.get("duration_sec", 0) or 0,
            })

    result = []
    for s in sessions:
        dir_name = s.get("_dir_name")
        ov = overrides.get(dir_name, {})
        merged_into = ov.get("merged_into")
        is_main = bool(ov.get("merge_group_id")) and not merged_into
        kids = children_by_main.get(dir_name, [])
        aggregated_count = 1 + len(kids)
        aggregated_duration_sec = (s.get("duration_sec", 0) or 0) + sum(k["duration_sec"] for k in kids)
        result.append({
            "box": s.get("_box"),
            "dir_name": dir_name,
            "vehicle_class": s.get("vehicle_class"),
            "start": s.get("start"),
            "end": s.get("end"),
            "duration_sec": s.get("duration_sec", 0),
            "washing_sec": s.get("washing_sec", 0),
            "yolo_detections": s.get("yolo_detections", 0),
            "plate_number": s.get("plate_number"),
            "plate_confidence": s.get("plate_confidence", 0),
            # 🔥 2026-07-30: кандидаты OCR отдаём в список — оператор принимает номер
            # одним кликом, не открывая модалку. См. 11-OCR-КАЧЕСТВО/10-РЕШЕНИЯ-И-ПОРОГИ.
            "plate_invalid_candidates": s.get("plate_invalid_candidates"),
            # 🔥 2026-07-31 (редизайн): полный список с conf, есть у новых сессий
            "plate_candidates": s.get("plate_candidates"),
            "plate_votes": s.get("plate_votes"),
            "plate_rejected_reason": s.get("plate_rejected_reason"),
            "plate_role_unverified": bool(s.get("plate_role_unverified")),
            "archive_split": bool(s.get("archive_split")),
            "ocr_done": s.get("ocr_done", False),
            "has_thumbnail": s.get("_has_thumbnail", False),
            "has_grid": s.get("_has_grid", False),
            "is_negative": s.get("is_negative", False),
            "merged_into": merged_into,
            "merge_group_id": ov.get("merge_group_id"),
            "merge_kind": ov.get("merge_kind"),
            "corrected_plate": ov.get("corrected_plate"),
            "trailer_plate": ov.get("trailer_plate"),
            "reviewed_at": ov.get("reviewed_at"),
            "note": ov.get("note"),
            "is_for_retraining": bool(ov.get("is_for_retraining") or 0),
            "is_dismissed": bool(ov.get("is_dismissed") or 0),
            "aggregated_count": aggregated_count,
            "aggregated_duration_sec": aggregated_duration_sec,
            "is_main": is_main,
        })
    return review_rows(result, grouped)


_DIR_NAME_TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})_")


def _parse_session_start_from_dirname(dir_name: str) -> "datetime | None":
    """Извлекает datetime начала сессии из имени папки 'YYYY-MM-DD_HH-MM_...'.

    Имя папки — наш единственный надёжный источник timestamp (поля `end`/`start`
    в meta.json имеют локализованный формат DD.MM.YYYY HH:MM:SS, парсить мутно).
    """
    if not dir_name:
        return None
    m = _DIR_NAME_TS_RE.match(dir_name)
    if not m:
        return None
    try:
        return datetime(
            int(m.group(1)), int(m.group(2)), int(m.group(3)),
            int(m.group(4)), int(m.group(5)),
        )
    except (ValueError, TypeError):
        return None


def _session_passes_day_shift(dir_name: str, date_str: str, shift: str) -> bool:
    """Проверяет, попадает ли сессия в выбранный день+смену.

    shift:
      "all" — весь календарный день date_str (00:00..23:59)
      "day" — date_str 08:00..19:59
      "night" — date_str 20:00..23:59 + (date_str+1) 00:00..07:59
    """
    if not dir_name or len(dir_name) < 13:
        return False
    dir_date = dir_name[:10]
    try:
        dir_hour = int(dir_name[11:13])
    except (ValueError, TypeError):
        return False
    if shift == "all":
        return dir_date == date_str
    if shift == "day":
        return dir_date == date_str and 8 <= dir_hour < 20
    if shift == "night":
        # вечер выбранной даты
        if dir_date == date_str and dir_hour >= 20:
            return True
        # утро следующего дня
        try:
            next_date = (date.fromisoformat(date_str) + timedelta(days=1)).isoformat()
        except (ValueError, TypeError):
            return False
        return dir_date == next_date and dir_hour < 8
    return False


@app.get("/api/sessions/recent")
async def api_sessions_recent(minutes: int = 60, date: str = "", shift: str = "", grouped: int = 1):
    """🔥 ФИЧА 2026-05-24: сессии за окно времени ИЛИ за конкретный день+смену.

    Используется страницей /recent (история + превью кадров + drill-down из weekly-table).

    Режим 1 — окно (без `date`):
      ?minutes=N — последние N минут (1-4320, default 60)

    Режим 2 — день (с `date=YYYY-MM-DD`):
      ?date=2026-05-24&shift=day|night|all
      Игнорирует `minutes`. Возвращает все сессии этого дня+смены.

    `shift` (только в режиме 2):
      "all" (default) — весь календарный день
      "day"  — 08:00..19:59
      "night" — 20:00..07:59 (вечер этого дня + утро следующего)

    🔥 2026-05-25: `grouped=1` (default) — схлопывает merged-группы:
      возвращаются только main-сессии, у них поля aggregated_count и
      aggregated_duration_sec собраны от всей группы. Children'ы скрыты.
      `grouped=0` — отдаёт все сессии включая children (старое поведение).
    """
    use_day_mode = bool(date)

    if use_day_mode:
        # Режим "конкретный день"
        try:
            base_date = datetime.fromisoformat(date).date()
        except (ValueError, TypeError):
            return JSONResponse({"error": "Invalid date format, expected YYYY-MM-DD"}, status_code=400)
        if shift not in ("day", "night", "all"):
            shift = "all"
        # Для night-смены нужен ещё следующий день (утро 0..7)
        from_date_iso = base_date.isoformat()
        to_date_iso = (base_date + timedelta(days=1)).isoformat()
        cutoff = None  # не используется
    else:
        # Режим "последние N минут" (backward-compat)
        if minutes < 1:
            minutes = 1
        if minutes > 4320:
            minutes = 4320
        now = datetime.now()
        cutoff = now - timedelta(minutes=minutes)
        # Берём даты с запасом ±1 день чтобы не упустить из-за полуночи
        from_date_iso = (cutoff.date() - timedelta(days=1)).isoformat()
        to_date_iso = (now.date() + timedelta(days=1)).isoformat()

    sessions = load_sessions_range(from_date_iso, to_date_iso)
    dir_names = [s.get("_dir_name") for s in sessions if s.get("_dir_name")]
    overrides = db.get_session_overrides(dir_names)

    # 🔥 Сначала собираем aggregates по группам (для grouped=1 и для main всегда)
    children_by_main = {}  # main_dir → [{dir_name, duration_sec, has_thumbnail, start_iso}]
    for s in sessions:
        dn = s.get("_dir_name")
        ov = overrides.get(dn, {})
        merged_into = ov.get("merged_into")
        if merged_into:
            ss = _parse_session_start_from_dirname(dn)
            children_by_main.setdefault(merged_into, []).append({
                "dir_name": dn,
                "duration_sec": s.get("duration_sec", 0) or 0,
                "start_iso": ss.isoformat() if ss else None,
                "has_thumbnail": s.get("_has_thumbnail", False),
                "plate_number": s.get("plate_number"),
            })

    result = []
    for s in sessions:
        dir_name = s.get("_dir_name")
        session_start = _parse_session_start_from_dirname(dir_name)
        if session_start is None:
            continue

        if use_day_mode:
            # Фильтр по date+shift
            if not _session_passes_day_shift(dir_name, date, shift):
                continue
        else:
            # Фильтр по окну: end >= cutoff
            duration = s.get("duration_sec", 0) or 0
            session_end = session_start + timedelta(seconds=duration)
            if session_end < cutoff:
                continue

        ov = overrides.get(dir_name, {})
        merged_into = ov.get("merged_into")

        # 🔥 grouped=1 — скрываем children, оставляем только main и одиночные
        if grouped and merged_into:
            continue

        duration = s.get("duration_sec", 0) or 0
        session_end_dt = session_start + timedelta(seconds=duration)

        # Aggregates если это main группы
        kids = children_by_main.get(dir_name, [])
        aggregated_count = 1 + len(kids)
        aggregated_duration = duration + sum(k["duration_sec"] for k in kids)
        result.append({
            "box": s.get("_box"),
            "dir_name": dir_name,
            "vehicle_class": s.get("vehicle_class"),
            "start": s.get("start"),
            "end": s.get("end"),
            # Также отдаём ISO timestamp для удобной сортировки на клиенте
            "start_iso": session_start.isoformat(),
            "end_iso": session_end_dt.isoformat(),
            "duration_sec": duration,
            "plate_number": s.get("plate_number"),
            "plate_confidence": s.get("plate_confidence", 0),
            "plate_invalid_candidates": s.get("plate_invalid_candidates"),  # 🔥 для UI debug
            "plate_candidates": s.get("plate_candidates"),
            "plate_role_unverified": bool(s.get("plate_role_unverified")),
            "plate_rejected_reason": s.get("plate_rejected_reason"),
            "yolo_detections": s.get("yolo_detections", 0),
            "archive_split": bool(s.get("archive_split")),
            "ocr_done": s.get("ocr_done", False),
            "has_thumbnail": s.get("_has_thumbnail", False),
            "has_grid": s.get("_has_grid", False),
            "is_negative": s.get("is_negative", False),
            "merged_into": ov.get("merged_into"),
            "merge_group_id": ov.get("merge_group_id"),
            "merge_kind": ov.get("merge_kind"),
            "corrected_plate": ov.get("corrected_plate"),
            "trailer_plate": ov.get("trailer_plate"),
            "reviewed_at": ov.get("reviewed_at"),
            "note": ov.get("note"),
            "is_dismissed": bool(ov.get("is_dismissed") or 0),
            "is_for_retraining": bool(ov.get("is_for_retraining") or 0),
            "is_for_review": bool(ov.get("is_for_review") or 0),
            "retrain_reason": ov.get("retrain_reason"),  # 🔥 2026-05-25
            # 🔥 2026-05-25: aggregates для grouped-режима
            "is_main": bool(ov.get("merge_group_id")) and not merged_into,
            "aggregated_count": aggregated_count,
            "aggregated_duration_sec": aggregated_duration,
            "group_members": kids,  # [{dir_name, duration_sec, start_iso, ...}, ...]
        })
    return result


@app.get("/api/gpu")
async def api_gpu():
    info = get_gpu_info()
    if info is None:
        return {"error": "GPU недоступен"}
    return info

@app.get("/api/events")
async def api_events(request: Request):
    async def event_stream():
        while True:
            if await request.is_disconnected():
                break
            events = tailer.poll()
            for evt in events:
                yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
            await asyncio.sleep(1)
    return StreamingResponse(event_stream(), media_type="text/event-stream")


# ============================================================
# Управление сервисами
# ============================================================
LAUNCH_CONFIG = BASE_DIR / "local-launch.json"
PYTHON_EXE = sys.executable
OCR_LOCK_FILENAME = ".ocr.lock"
_managed_processes = {}  # name -> subprocess.Popen


def _load_launch_config():
    """Загружает конфигурацию сервисов из launch.json."""
    if not LAUNCH_CONFIG.exists():
        return []
    try:
        with open(LAUNCH_CONFIG, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("configurations", [])
    except (json.JSONDecodeError, OSError):
        return []


def _save_launch_config(configs):
    """Сохраняет конфигурацию сервисов."""
    LAUNCH_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    data = {"version": "0.0.1", "configurations": configs}
    with open(LAUNCH_CONFIG, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def _is_port_in_use(port):
    """Проверяет занят ли порт."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            s.connect(("localhost", port))
            return True
    except (ConnectionRefusedError, OSError):
        return False


def _get_pid_by_port(port):
    """Получает PID процесса, слушающего порт."""
    try:
        # 🔥 quiet_run: netstat без вспышки окна
        result = quiet_run(
            ["netstat", "-aon"], capture_output=True, text=True, timeout=5, errors="replace"
        )
        for line in result.stdout.splitlines():
            if f":{port} " in line and "LISTENING" in line:
                parts = line.split()
                return int(parts[-1])
    except Exception:
        pass
    return None


def _is_service_running(name):
    """Проверяет запущен ли сервис."""
    proc = _managed_processes.get(name)
    if proc and proc.poll() is None:
        return True
    # Проверяем по порту (Dashboard и другие сервисы с портом)
    configs = _load_launch_config()
    cfg = next((c for c in configs if c.get("name") == name), None)
    if cfg and cfg.get("port"):
        if _is_port_in_use(cfg["port"]):
            return True
    # Проверяем также по lock-файлу для record_cars
    if "record" in name.lower():
        lock = BASE_DIR / ".record_cars.lock"
        if lock.exists():
            try:
                pid = int(lock.read_text().strip())
                import ctypes
                kernel32 = ctypes.windll.kernel32
                handle = kernel32.OpenProcess(0x1000, False, pid)
                if handle:
                    kernel32.CloseHandle(handle)
                    return True
            except Exception:
                pass
    return False


def _get_service_pid(name):
    proc = _managed_processes.get(name)
    if proc and proc.poll() is None:
        return proc.pid
    # PID по порту
    configs = _load_launch_config()
    cfg = next((c for c in configs if c.get("name") == name), None)
    if cfg and cfg.get("port"):
        pid = _get_pid_by_port(cfg["port"])
        if pid:
            return pid
    if "record" in name.lower():
        lock = BASE_DIR / ".record_cars.lock"
        if lock.exists():
            try:
                return int(lock.read_text().strip())
            except Exception:
                pass
    return None


@app.get("/api/services")
async def api_services():
    configs = _load_launch_config()
    result = []
    for cfg in configs:
        name = cfg.get("name", "?")
        running = _is_service_running(name)
        pid = _get_service_pid(name) if running else None
        result.append({
            "name": name,
            "description": cfg.get("description", ""),
            "executable": cfg.get("runtimeExecutable", ""),
            "args": cfg.get("runtimeArgs", []),
            "port": cfg.get("port"),
            "running": running,
            "pid": pid,
        })
    return result


@app.post("/api/services/start/{name}")
async def api_service_start(name: str):
    configs = _load_launch_config()
    cfg = next((c for c in configs if c.get("name") == name), None)
    if not cfg:
        return JSONResponse({"error": f"Сервис '{name}' не найден"}, status_code=404)

    if _is_service_running(name):
        return {"status": "already_running", "pid": _get_service_pid(name)}

    exe = cfg.get("runtimeExecutable", PYTHON_EXE)
    args = cfg.get("runtimeArgs", [])
    cmd = [exe] + args

    try:
        # 🔥 ФИКС 2026-05-14: главный источник «выскакивающих терминалов» —
        # раньше тут было `creationflags=CREATE_NEW_PROCESS_GROUP` БЕЗ CREATE_NO_WINDOW.
        # Каждый клик в UI «Запустить сервис» открывал cmd.exe + conhost.exe.
        # Теперь daemon_creationflags() = CREATE_NO_WINDOW | DETACHED_PROCESS — сервис
        # переживёт смерть dashboard и не покажет окно.
        proc = quiet_popen(
            cmd,
            reason=f"service-start-{name}",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=daemon_creationflags(),
        )
        _managed_processes[name] = proc
        return {"status": "started", "pid": proc.pid}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/services/stop/{name}")
async def api_service_stop(name: str):
    pid = _get_service_pid(name)
    if not pid:
        return {"status": "not_running"}

    import signal
    try:
        os.kill(pid, signal.SIGTERM)
        # Ждём завершения
        for _ in range(10):
            await asyncio.sleep(0.5)
            if not _is_service_running(name):
                break
        else:
            # Force kill
            # 🔥 quiet_run: taskkill без окна
            quiet_run(["taskkill", "/F", "/PID", str(pid)],
                      capture_output=True, timeout=5)
        _managed_processes.pop(name, None)
        return {"status": "stopped"}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/services/config")
async def api_service_config_update(request: Request):
    """Обновляет настройки сервиса."""
    body = await request.json()
    configs = _load_launch_config()
    name = body.get("name")
    cfg = next((c for c in configs if c.get("name") == name), None)
    if not cfg:
        return JSONResponse({"error": "Сервис не найден"}, status_code=404)

    if "runtimeArgs" in body:
        cfg["runtimeArgs"] = body["runtimeArgs"]
    if "port" in body:
        cfg["port"] = body["port"]

    _save_launch_config(configs)
    return {"status": "saved"}


# ============================================================
# OCR по кнопке — запуск распознавания номера для сессии
# ============================================================

# 🔥 ФИКС 2026-05-14: структура `{"proc": Popen, "started_at": float}`.
# Раньше хранили голый Popen → не было способа понять как давно процесс висит.
# Сейчас reaper убивает всё что работает дольше OCR_MAX_AGE_SEC (зависший Nomeroff,
# CUDA OOM, GPU lock и т.д.).
_ocr_processes = {}  # ключ: "box:dir_name" -> {"proc": Popen, "started_at": float}

# 🔥 OCR одной сессии должен укладываться в ~30-60 секунд. Если процесс висит
# дольше 5 минут — он гарантированно зомби и его никогда не дождёшься.
OCR_MAX_AGE_SEC = 300

# 🔥 ФИКС 2026-05-14 (вечер): глобальный лимит одновременных OCR.
# Каждый OCR грузит Nomeroff-net модель (~2.5 GB VRAM на RTX 3050 8GB).
# Bridge при перезапуске видел 5 необработанных сессий и слал /api/ocr подряд
# → 5 одновременных = 12.5 GB > 8 GB VRAM → CUDA OOM, все 5 крашатся.
# Сериализуем: 1 OCR одновременно. Bridge получает {"status": "busy"} и ретраит.
OCR_MAX_CONCURRENT = 1


def _count_active_ocr_processes() -> int:
    """Считает живые OCR-процессы в _ocr_processes (после reap)."""
    count = 0
    for entry in _ocr_processes.values():
        proc = entry["proc"] if isinstance(entry, dict) else entry
        if proc.poll() is None:
            count += 1
    return count

# Флаги для Windows: без cmd.exe, без conhost.exe, отвязка от родителя.
# Без этих флагов dashboard.py при каждом OCR порождал cmd.exe + conhost.exe +
# venv-shim python + worker python = 4 окна. После очистки 22 зомби — 22×4 = 88 окон.
# 🔥 daemon_creationflags() из win_quiet — runtime-проверка os.name (модуль импортируется
# на самом верху файла, до `import os` на строке 1191).
_OCR_CREATIONFLAGS = daemon_creationflags()


def get_ocr_lock_path(session_dir: Path) -> Path:
    return session_dir / OCR_LOCK_FILENAME


def _reap_ocr_processes() -> None:
    """🔥 ФИКС 2026-05-14: периодическая чистка _ocr_processes.

    - Завершённые процессы — удаляем из словаря (освобождает Popen handle).
    - Процессы старше OCR_MAX_AGE_SEC — убиваем taskkill /T (вместе с детьми:
      venv-shim + worker + любые DataLoader child).
    """
    if not _ocr_processes:
        return
    now = time.time()
    for key in list(_ocr_processes.keys()):
        entry = _ocr_processes[key]
        # Backward-compat: если кто-то засунул сюда голый Popen — обернём
        if not isinstance(entry, dict):
            entry = {"proc": entry, "started_at": now}
            _ocr_processes[key] = entry

        proc = entry["proc"]
        started_at = entry.get("started_at", now)

        # Завершённые — просто удалить
        if proc.poll() is not None:
            del _ocr_processes[key]
            continue

        # Зависшие дольше OCR_MAX_AGE_SEC — убить вместе с детьми
        age = now - started_at
        if age > OCR_MAX_AGE_SEC:
            print(f"[OCR] reaper: убиваю зомби {key} (возраст {age:.0f}с, PID {proc.pid})", flush=True)
            try:
                # /T = убить дерево процессов (включая venv-shim child и worker child)
                # 🔥 quiet_run: taskkill без вспышки окна
                quiet_run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=10,
                )
            except Exception as e:
                print(f"[OCR] reaper: taskkill failed for {key}: {e}", flush=True)
            # Удалить orphan .ocr.lock чтобы не блокировать повтор
            try:
                box_str, dir_n = key.split(":", 1)
                box_n = int(box_str)
                if box_n in BOXES:
                    lock_path = BOXES[box_n] / dir_n / OCR_LOCK_FILENAME
                    if lock_path.exists():
                        lock_path.unlink()
                        print(f"[OCR] reaper: удалён orphan {lock_path.name}", flush=True)
            except Exception:
                pass
            del _ocr_processes[key]


@app.post("/api/ocr/{box}/{dir_name}")
async def api_run_ocr(box: int, dir_name: str):
    """Запускает OCR для сессии в отдельном процессе."""
    if box not in BOXES:
        return JSONResponse({"error": "Неизвестный бокс"}, status_code=404)

    session_dir = BOXES[box] / dir_name
    if not session_dir.exists():
        return JSONResponse({"error": "Папка сессии не найдена"}, status_code=404)

    meta_path = session_dir / "meta.json"
    if not meta_path.exists():
        # 🔥 2026-07-31: meta.json пишется ТОЛЬКО при завершении сессии, поэтому
        # у машины, которая ещё в боксе, его нет — кнопка «Номер» молча не работала,
        # а UI уходил в бесконечный опрос. Отличаем «ещё пишется» от «битая папка»
        # по свежести front.mp4 и говорим оператору по-человечески.
        front = session_dir / "front.mp4"
        recording = False
        if front.exists():
            try:
                recording = (time.time() - front.stat().st_mtime) < 120
            except OSError:
                pass
        if recording:
            return JSONResponse(
                {
                    "error": "recording_in_progress",
                    "message": "Машина ещё в боксе — распознавание запустится после выезда.",
                },
                status_code=409,
            )
        return JSONResponse(
            {"error": "no_meta", "message": "Сессия не завершена корректно, meta.json отсутствует."},
            status_code=404,
        )

    # 🔥 Чистим зомби перед каждым новым спавном — иначе словарь копит мёртвые Popen.
    _reap_ocr_processes()

    # 🔥 2026-05-25: если есть orphan .ocr.lock старше OCR_MAX_AGE_SEC — удалить.
    # Это случай когда OCR был запущен раньше, помер, но lock остался → новые
    # попытки получают «already_running» навсегда. Reaper выше чистит только
    # процессы которые dashboard сам запустил (in-memory словарь), не lock'и
    # от killed/crashed процессов из других сессий.
    lock_path = get_ocr_lock_path(session_dir)
    if lock_path.exists():
        try:
            lock_age_sec = time.time() - lock_path.stat().st_mtime
        except OSError:
            lock_age_sec = 0
        if lock_age_sec > OCR_MAX_AGE_SEC:
            try:
                lock_path.unlink()
                print(f"[OCR] cleared orphan {lock_path.name} (age {lock_age_sec:.0f}s)", flush=True)
            except OSError:
                pass
        else:
            return {"status": "already_running"}

    key = f"{box}:{dir_name}"
    # Если уже запущен — не дублировать
    if key in _ocr_processes:
        entry = _ocr_processes[key]
        proc = entry["proc"] if isinstance(entry, dict) else entry
        if proc.poll() is None:
            return {"status": "already_running"}

    # 🔥 ФИКС 2026-05-14 (вечер): глобальный лимит. 5 одновременных OCR = CUDA OOM
    # (см. инцидент 17:57:34 когда bridge запустил 5 OCR за 1 секунду). Bridge получает
    # {"status": "busy"} и через RETRY_DELAY_SEC попробует снова.
    active_count = _count_active_ocr_processes()
    if active_count >= OCR_MAX_CONCURRENT:
        return {"status": "busy", "active_count": active_count, "limit": OCR_MAX_CONCURRENT}

    # Запускаем ocr_session.py как subprocess.
    # 🔥 ФИКС 2026-05-14: quiet_popen → DEVNULL вместо PIPE (раньше PIPE без
    # чтения забивал буфер OS → ocr_session.py зомби навсегда) + CREATE_NO_WINDOW
    # | DETACHED_PROCESS (без cmd.exe/conhost.exe) + audit log в spawn-audit.log.
    ocr_script = BASE_DIR / "ocr_session.py"
    proc = quiet_popen(
        [PYTHON_EXE, "-u", str(ocr_script), "--dir", str(session_dir)],
        reason=f"ocr-session-{box}-{dir_name[:20]}",
        detached=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        cwd=str(BASE_DIR),
        close_fds=True,
    )
    _ocr_processes[key] = {"proc": proc, "started_at": time.time()}
    return {"status": "started", "pid": proc.pid}


@app.get("/api/ocr/status/{box}/{dir_name}")
async def api_ocr_status(box: int, dir_name: str):
    """Проверяет статус OCR для сессии."""
    if box not in BOXES:
        return JSONResponse({"error": "Неизвестный бокс"}, status_code=404)

    session_dir = BOXES[box] / dir_name
    meta_path = session_dir / "meta.json"

    if not meta_path.exists():
        return {"done": True, "plate_number": None, "skip_auto_ocr": True}

    try:
        with open(str(meta_path), "r", encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return {"done": False}

    plate = meta.get("plate_number")
    conf = meta.get("plate_confidence", 0)

    # 🔥 Чистим зомби и при опросе статуса — bridge каждые 5с опрашивает,
    # это дешёвая возможность держать словарь чистым.
    _reap_ocr_processes()

    # Проверяем: процесс ещё работает?
    key = f"{box}:{dir_name}"
    try:
        still_running = time.time() - get_ocr_lock_path(session_dir).stat().st_mtime <= OCR_MAX_AGE_SEC
    except FileNotFoundError:
        still_running = False
    if key in _ocr_processes:
        entry = _ocr_processes[key]
        proc = entry["proc"] if isinstance(entry, dict) else entry
        if proc.poll() is None:
            still_running = True
        else:
            del _ocr_processes[key]

    if plate:
        try:
            db.update_plate(dir_name, plate, conf)
        except Exception:
            pass
        return {"done": True, "plate_number": plate, "plate_confidence": conf}
    if still_running:
        return {"done": False}
    overrides = db.get_session_overrides([dir_name]).get(dir_name, {})
    return {"done": True, "plate_number": None,
            "skip_auto_ocr": bool(overrides.get("corrected_plate") or overrides.get("is_dismissed"))}


import os  # noqa: E402 (уже импортирован выше, но на всякий случай)


# --- Health & DB endpoints ---

def _mask_rtsp(url: str) -> str:
    """rtsp://user:pass@host → rtsp://***@host (ФИКС 2026-09-28).

    /api/health открыт без авторизации всей локальной сети и отдавал адреса
    камер вместе с логином и паролем.
    """
    return re.sub(r"rtsp://[^@/]+@", "rtsp://***@", url)


@app.get("/api/health")
async def api_health():
    """Проверка здоровья всех компонентов."""
    checks = {}

    # 1. Камеры
    for name, url in CAMERA_URLS.items():
        try:
            cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
            cap.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 3000)
            ok = cap.isOpened()
            cap.release()
            checks[f"camera_{name}"] = {"status": "ok" if ok else "error", "url": _mask_rtsp(url)}
        except Exception as e:
            checks[f"camera_{name}"] = {"status": "error", "message": str(e)}

    # 2. GPU
    gpu = get_gpu_info()
    if gpu:
        temp = gpu.get("temperature", 0)
        status = "ok" if temp < 75 else "warn" if temp < 83 else "critical"
        checks["gpu"] = {"status": status, "temperature": temp, "vram_used": gpu.get("vram_used")}
    else:
        checks["gpu"] = {"status": "error", "message": "GPU unavailable"}

    # 3. Запись (record_cars_v3)
    lock_file = BASE_DIR / ".record_cars.lock"
    if lock_file.exists():
        try:
            pid = int(lock_file.read_text().strip())
            # Проверяем жив ли процесс
            # 🔥 quiet_run: tasklist без окна
            result = quiet_run(["tasklist", "/FI", f"PID eq {pid}"],
                               capture_output=True, text=True, timeout=3, errors="replace")
            alive = str(pid) in result.stdout
            checks["recording"] = {"status": "ok" if alive else "error", "pid": pid}
        except Exception:
            checks["recording"] = {"status": "unknown"}
    else:
        checks["recording"] = {"status": "stopped"}

    # 4. Папки данных
    for bnum, box_dir in BOXES.items():
        exists = box_dir.exists()
        checks[f"data_box{bnum}"] = {"status": "ok" if exists else "error", "path": str(box_dir)}

    # 5. БД
    try:
        count = db.get_session_count()
        checks["database"] = {"status": "ok", "sessions": count, "path": str(db.DB_PATH)}
    except Exception as e:
        checks["database"] = {"status": "error", "message": str(e)}

    # Общий статус
    statuses = [c["status"] for c in checks.values()]
    if "critical" in statuses or "error" in statuses:
        overall = "error"
    elif "warn" in statuses:
        overall = "warn"
    else:
        overall = "ok"

    # Логируем в БД
    for comp, check in checks.items():
        try:
            db.log_health(comp, check["status"], check.get("message", ""))
        except Exception:
            pass

    return {"status": overall, "components": checks}


@app.get("/api/search")
async def api_search(plate: str = ""):
    """Поиск сессий по номеру."""
    if not plate or len(plate) < 2:
        return {"error": "Минимум 2 символа", "results": []}
    results = db.search_by_plate(plate)
    return {"query": plate, "count": len(results), "results": results}


@app.get("/api/db/stats")
async def api_db_stats():
    """Статистика БД и API."""
    return {
        "total_sessions": db.get_session_count(),
        "api_stats": db.get_api_stats(24),
        "health": db.get_latest_health(),
    }


@app.post("/api/negative/{box}/{dir_name}")
async def api_mark_negative(box: int, dir_name: str, value: int = 1):
    """Ставит или СНИМАЕТ метку негатива (ложное срабатывание).

    🔥 2026-07-31: добавлен параметр ?value=0 — раньше метку нельзя было снять
    из интерфейса вообще (кейс SCANIA 30.07: оператор промахнулся кнопкой, чинить
    пришлось руками в БД + meta.json). Пишем в ОБА места сразу — is_negative
    живёт и в meta.json (список читает его), и в БД (rescuer читает её);
    расхождение этих двух мест — известная ловушка из ПЛАН-UX-ДАШБОРДА.
    """
    if box not in BOXES:
        return JSONResponse({"error": "Неизвестный бокс"}, status_code=404)
    session_dir = BOXES[box] / dir_name
    if not session_dir.exists():
        return JSONResponse({"error": "Папка не найдена"}, status_code=404)
    flag = bool(value)

    # Обновляем meta.json
    meta_path = session_dir / "meta.json"
    if meta_path.exists():
        try:
            with open(str(meta_path), "r", encoding="utf-8") as f:
                meta = json.load(f)
            meta["is_negative"] = flag
            with open(str(meta_path), "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    # Обновляем БД
    try:
        db.mark_negative(dir_name, flag)
    except Exception:
        pass

    return {"status": "ok", "dir_name": dir_name, "is_negative": flag}


# --- Static files for media ---
for bnum, box_dir in BOXES.items():
    if box_dir.exists():
        app.mount(f"/media/box{bnum}", StaticFiles(directory=str(box_dir)), name=f"media_box{bnum}")


# ============================================================
# MJPEG стриминг камер (лёгкий — 1-2 fps, 480x270)
# ============================================================
CAMERA_URLS = {
    side: value
    for side, key in (("front", "CARWASH_FRONT_RTSP"), ("rear", "CARWASH_REAR_RTSP"))
    if (value := os.environ.get(key))
}
STREAM_FPS = 1.5        # кадров в секунду
STREAM_WIDTH = 480       # ширина превью
STREAM_QUALITY = 50      # JPEG quality (1-100)
STREAM_TIMEOUT = 10      # секунд на подключение к RTSP


class CameraStream:
    """Лёгкий MJPEG стрим с RTSP камеры."""

    def __init__(self, url: str):
        self.url = url
        self._cap = None
        self._lock = threading.Lock()
        self._last_frame = None
        self._last_time = 0
        self._fail_count = 0

    def _connect(self):
        if self._cap is not None:
            self._cap.release()
        cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
        cap.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, STREAM_TIMEOUT * 1000)
        cap.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        if cap.isOpened():
            self._cap = cap
            self._fail_count = 0
            return True
        cap.release()
        self._fail_count += 1
        return False

    def get_frame(self) -> Optional[bytes]:
        with self._lock:
            now = time.time()
            # Ограничение FPS
            if now - self._last_time < 1.0 / STREAM_FPS and self._last_frame is not None:
                return self._last_frame

            # Подключение при необходимости
            if self._cap is None or not self._cap.isOpened():
                if self._fail_count > 3 and now - self._last_time < 30:
                    return self._last_frame  # не спамить реконнектами
                if not self._connect():
                    return self._error_frame("Нет связи с камерой")

            ret, frame = self._cap.read()
            if not ret:
                self._cap.release()
                self._cap = None
                return self._last_frame or self._error_frame("Нет сигнала")

            # Ресайз
            h, w = frame.shape[:2]
            scale = STREAM_WIDTH / w
            small = cv2.resize(frame, (STREAM_WIDTH, int(h * scale)))

            # Encode JPEG
            _, buf = cv2.imencode('.jpg', small,
                                  [cv2.IMWRITE_JPEG_QUALITY, STREAM_QUALITY])
            self._last_frame = buf.tobytes()
            self._last_time = now
            return self._last_frame

    def _error_frame(self, text: str) -> bytes:
        """Чёрный кадр с текстом ошибки."""
        img = np.zeros((270, 480, 3), dtype=np.uint8)
        cv2.putText(img, text, (60, 140), cv2.FONT_HERSHEY_SIMPLEX,
                    0.8, (100, 100, 100), 2)
        _, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 50])
        self._last_frame = buf.tobytes()
        self._last_time = time.time()
        return self._last_frame

    def release(self):
        with self._lock:
            if self._cap:
                self._cap.release()
                self._cap = None


_streams = {name: CameraStream(url) for name, url in CAMERA_URLS.items()}


def _mjpeg_generator(stream: CameraStream):
    """Генератор MJPEG потока."""
    while True:
        frame = stream.get_frame()
        if frame:
            yield (b"--frame\r\n"
                   b"Content-Type: image/jpeg\r\n\r\n" +
                   frame + b"\r\n")
        time.sleep(1.0 / STREAM_FPS)


@app.get("/stream/{camera}")
async def camera_stream(camera: str):
    """MJPEG стрим: /stream/front или /stream/rear"""
    if camera not in _streams:
        return JSONResponse({"error": f"Unknown camera: {camera}"}, 404)

    return StreamingResponse(
        _mjpeg_generator(_streams[camera]),
        media_type="multipart/x-mixed-replace; boundary=frame"
    )


@app.get("/snapshot/{camera}")
async def camera_snapshot(camera: str):
    """Один кадр JPEG: /snapshot/front или /snapshot/rear"""
    if camera not in _streams:
        return JSONResponse({"error": f"Unknown camera: {camera}"}, 404)

    frame = _streams[camera].get_frame()
    if frame:
        from fastapi.responses import Response
        return Response(content=frame, media_type="image/jpeg")
    return JSONResponse({"error": "No frame"}, 503)


# --- Main HTML page ---
@app.get("/", response_class=HTMLResponse)
async def index():
    return decorate_archive_page(HTML_PAGE)


# 🔥 2026-07-31: редизайн (handoff в design_handoff/). Шаблон — ОТДЕЛЬНЫЙ файл,
# читается с диска на каждый запрос: правки видны по F5 без рестарта, и уходит
# класс ошибок «\' в Python-строке молча рвёт JS» (ловил дважды 30.07).
@app.get("/v2", response_class=HTMLResponse)
async def v2_page():
    p = BASE_DIR / "page_v2.html"
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return HTMLResponse("page_v2.html не найден рядом с dashboard.py", status_code=404)


@app.get("/recent", response_class=HTMLResponse)
async def recent_page():
    """🔥 ФИЧА 2026-05-14: страница последнего часа с превью кадров.

    Грид карточек: thumbnail (front камера) + plate_crop (обрезанный номер) +
    plate_number + бокс + relative time + статус OCR. Auto-refresh 30с.
    Данные через существующий /api/sessions/range.
    """
    return RECENT_PAGE


# ============================================================
# HTML / CSS / JS
# ============================================================
HTML_PAGE = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Автомойка — Мониторинг</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js"></script>
<style>
:root {
  --bg: #0f0f14;
  --bg2: #16161e;
  --bg3: #1c1c28;
  --text: #f5f5f7;
  --text2: #8e8e93;
  --accent: #ff453a;
  --green: #30d158;
  --yellow: #ffd60a;
  --blue: #0a84ff;
  --orange: #ff9f0a;
  --gray: #48484a;
  --card: #1c1c24;
  --card-hover: #26262e;
  --border: rgba(255,255,255,0.08);
  --shadow: 0 2px 16px rgba(0,0,0,0.25);
  --radius: 16px;
  --radius-sm: 12px;
}
* { margin:0; padding:0; box-sizing:border-box; }
body {
  font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Display', 'Segoe UI', system-ui, sans-serif;
  background: var(--bg);
  color: var(--text);
  min-height: 100vh;
  -webkit-font-smoothing: antialiased;
}
.header {
  background: var(--bg2);
  padding: 16px 24px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  border-bottom: 1px solid var(--border);
}
.header h1 { font-size: 1.2em; font-weight: 700; letter-spacing: -0.02em; }
.header-right { display: flex; align-items: center; gap: 16px; }
.health-dot {
  width: 14px; height: 14px;
  border-radius: 50%;
  background: var(--green);
  cursor: pointer;
  transition: background 0.3s, box-shadow 0.3s;
}
.health-dot.warning { background: var(--orange); box-shadow: 0 0 10px rgba(255,159,10,0.4); }
.health-dot.error { background: var(--accent); box-shadow: 0 0 10px rgba(255,69,58,0.4); }
.header-icon {
  background: none; border: none;
  color: var(--text2); font-size: 1.3em;
  cursor: pointer; padding: 4px;
  transition: color 0.2s;
}
.header-icon:hover { color: var(--text); }
.container { max-width: 1280px; margin: 0 auto; padding: 24px; }

/* Hero section — camera + status */
.hero {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 24px;
  margin-bottom: 24px;
  background: var(--card);
  border-radius: var(--radius);
  padding: 20px;
  border: 1px solid var(--border);
  box-shadow: var(--shadow);
  transition: box-shadow 0.3s;
}
.hero.active {
  box-shadow: 0 0 30px rgba(48, 209, 88, 0.1);
}
@keyframes pulse {
  0%, 100% { box-shadow: 0 0 0 0 rgba(48, 209, 88, 0.25); }
  50% { box-shadow: 0 0 0 14px rgba(48, 209, 88, 0); }
}
.hero.washing { animation: pulse 2.5s ease-in-out infinite; }
.hero-camera { position: relative; }
.hero-camera img {
  width: 100%;
  display: block;
  border-radius: var(--radius-sm);
  background: var(--bg3);
  min-height: 200px;
}
.cam-placeholder {
  display: none;
  width: 100%;
  min-height: 270px;
  background: var(--bg3);
  border-radius: var(--radius-sm);
  align-items: center;
  justify-content: center;
  color: var(--gray);
  font-size: 1.1em;
}
.cam-switch {
  display: flex;
  gap: 4px;
  position: absolute;
  bottom: 10px; left: 50%;
  transform: translateX(-50%);
  background: rgba(0,0,0,0.55);
  border-radius: 8px;
  padding: 3px;
}
.cam-btn {
  background: transparent;
  border: none;
  color: rgba(255,255,255,0.6);
  padding: 6px 14px;
  border-radius: 6px;
  font-size: 0.8em;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.2s;
}
.cam-btn.active {
  background: rgba(255,255,255,0.2);
  color: #fff;
}
.hero-status {
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 8px;
  padding: 8px 0;
}
.hero-state {
  font-size: 2em;
  font-weight: 800;
  text-transform: uppercase;
  letter-spacing: -0.02em;
  line-height: 1.1;
}
.hero-class {
  font-size: 1.1em;
  color: var(--text2);
  display: flex;
  align-items: center;
  gap: 8px;
}
.hero-dur {
  font-size: 1.8em;
  font-weight: 300;
  color: var(--text2);
  font-variant-numeric: tabular-nums;
}
.hero-rec {
  font-size: 0.85em;
  color: var(--green);
  font-weight: 600;
}
.state-idle { color: var(--gray); }
.state-entering { color: var(--yellow); }
.state-occupied { color: var(--green); }
.state-washing { color: var(--blue); }
.state-exiting { color: var(--orange); }
.state-unknown { color: var(--gray); }

/* Stats bar — 3 large cards */
.stats-bar {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 16px;
  margin-bottom: 24px;
}
.stat-item {
  background: var(--card);
  border-radius: var(--radius);
  padding: 24px;
  border: 1px solid var(--border);
  text-align: center;
  box-shadow: var(--shadow);
  transition: transform 0.2s, box-shadow 0.2s;
}
.stat-item:hover {
  transform: translateY(-2px);
  box-shadow: 0 4px 24px rgba(0,0,0,0.35);
}
.stat-item .stat-value {
  font-size: 2.4em;
  font-weight: 800;
  color: var(--text);
  letter-spacing: -0.03em;
  font-variant-numeric: tabular-nums;
}
.stat-item .stat-label {
  font-size: 0.85em;
  color: var(--text2);
  margin-top: 6px;
  font-weight: 500;
}
.stat-item .stat-sub {
  font-size: 0.75em;
  color: var(--gray);
  margin-top: 2px;
}

/* Session cards */
.section-title {
  font-size: 1.1em;
  font-weight: 700;
  margin-bottom: 16px;
  color: var(--text);
}
.sessions-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.session-card {
  display: grid;
  grid-template-columns: 22px 72px minmax(0, 1fr) auto;
  align-items: center;
  gap: 16px;
  background: var(--card);
  border-radius: var(--radius-sm);
  padding: 12px 16px;
  border: 1px solid var(--border);
  cursor: pointer;
  transition: transform 0.15s, background 0.2s, box-shadow 0.2s;
}
.session-card:hover {
  background: var(--card-hover);
  box-shadow: 0 2px 12px rgba(0,0,0,0.2);
}
.session-card:active { transform: scale(0.98); }
.session-card .thumb {
  width: 72px; height: 40px;
  object-fit: cover;
  border-radius: 8px;
  flex-shrink: 0;
}
.session-card .thumb-placeholder {
  width: 72px; height: 40px;
  background: var(--bg3);
  border-radius: 8px;
  display: flex; align-items: center; justify-content: center;
  color: var(--gray); font-size: 0.75em;
  flex-shrink: 0;
}
.session-info {
  flex: 1;
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  flex-wrap: wrap;
}
.session-heading, .session-plate-row, .session-badges {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}
.session-plate-row, .session-badges { flex-basis: 100%; }
.session-actions { display: flex; align-items: center; gap: 8px; }
.session-actions button { min-height: 32px; }
.session-info > .session-note { flex-basis: 100%; }
.session-time {
  font-weight: 600;
  font-size: 1em;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.session-class {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 0.9em;
  color: var(--text2);
}
.session-class .dot {
  width: 8px; height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
}
.session-dur {
  font-size: 0.9em;
  color: var(--text2);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  margin-left: auto;
}
.session-plate {
  font-size: 0.8em;
  color: var(--text2);
  font-family: 'SF Mono', 'Consolas', monospace;
  white-space: nowrap;
}
.ocr-btn {
  background: var(--bg3);
  border: 1px solid var(--border);
  color: var(--text2);
  padding: 4px 12px;
  border-radius: 8px;
  font-size: 0.8em;
  cursor: pointer;
  transition: all 0.2s;
  white-space: nowrap;
  flex-shrink: 0;
}
.ocr-btn:hover { background: var(--blue); color: #fff; border-color: var(--blue); }
.ocr-btn:disabled { opacity: 0.5; cursor: wait; }

/* 🔥 2026-07-30: чипы OCR-кандидатов — приём номера одним кликом */
.cand-chip {
  font-family: ui-monospace, Consolas, monospace;
  font-size: 0.82em;
  letter-spacing: 0.03em;
  padding: 3px 8px;
  margin-right: 5px;
  border-radius: 6px;
  cursor: pointer;
  border: 1px solid transparent;
  background: transparent;
  white-space: nowrap;
}
.cand-chip:disabled { opacity: 0.5; cursor: wait; }
.cand-ok {
  color: #4ade80;
  border-color: rgba(74, 222, 128, 0.45);
  background: rgba(74, 222, 128, 0.10);
  font-weight: 600;
}
.cand-ok:hover { background: rgba(74, 222, 128, 0.24); }
.cand-weak {
  color: var(--text2);
  border-color: rgba(148, 163, 184, 0.30);
}
.cand-weak:hover { background: rgba(148, 163, 184, 0.15); color: var(--text); }
.cand-votes { opacity: 0.6; margin-left: 4px; font-size: 0.9em; }
.neg-btn {
  background: transparent;
  border: 1px solid var(--border);
  color: var(--text2);
  padding: 4px 8px;
  border-radius: 8px;
  font-size: 0.75em;
  cursor: pointer;
  transition: all 0.2s;
  flex-shrink: 0;
  opacity: 0.5;
}
.neg-btn:hover { background: var(--red); color: #fff; border-color: var(--red); opacity: 1; }
.session-card.negative { opacity: 0.4; }
.session-card.negative .thumb { filter: grayscale(1); }
.neg-label { font-size: 0.75em; color: var(--red); font-weight: 600; }

/* Operator overrides UI */
.session-checkbox {
  width: 22px; height: 22px;
  margin: 0 6px 0 0;
  flex-shrink: 0;
  cursor: pointer;
  accent-color: var(--accent, #2563eb);
}
.edit-btn {
  background: transparent;
  border: 1px solid var(--bg3);
  border-radius: 8px;
  padding: 4px 10px;
  font-size: 0.78em;
  color: var(--text2);
  cursor: pointer;
  transition: all 0.15s;
  flex-shrink: 0;
}
.edit-btn:hover { background: var(--bg3); color: var(--text); }
.session-card.merged-child { opacity: 0.7; border-left: 3px solid #888; margin-left: 24px; background: var(--bg2); }
.session-checkbox-spacer { display: inline-block; width: 22px; margin: 0 6px 0 0; flex-shrink: 0; }
.group-toggle {
  background: #2563eb15;
  color: #2563eb;
  border: 1px solid #2563eb40;
  border-radius: 6px;
  padding: 3px 10px;
  font-size: 0.78em;
  cursor: pointer;
  margin-left: 4px;
  font-weight: 500;
  transition: all 0.15s;
  white-space: nowrap;
  flex-shrink: 0;
  min-height: 32px;
}
.group-toggle:hover { background: #2563eb30; }
.session-card.is-dismissed { opacity: 0.55; }
.session-card.is-merge-main { border-left: 3px solid #2563eb; }
.session-badge {
  font-size: 0.7em;
  padding: 2px 6px;
  border-radius: 6px;
  margin-left: 4px;
  vertical-align: middle;
  white-space: nowrap;
}
.session-badge.badge-merge-main { background: #2563eb20; color: #2563eb; }
.session-badge.badge-merge-child { background: #88888830; color: #888; }
.session-badge.badge-retrain { background: #f5970020; color: #f59700; }
.session-badge.badge-dismissed { background: #6b728030; color: #6b7280; }
.session-badge.badge-reviewed { background: #38bdf820; color: #38bdf8; }
.session-plate.corrected { color: #16a34a; font-weight: 700; }
.session-plate.original-strikethrough {
  text-decoration: line-through;
  color: var(--text2);
  font-weight: 400;
  margin-right: 4px;
}
.session-note {
  font-size: 0.72em;
  color: var(--text2);
  font-style: italic;
  margin-top: 2px;
  word-break: break-word;
  /* 🔥 2026-07-30: длинная заметка раньше разъезжалась на 4 строки и вытесняла
     из строки всё остальное. Две строки максимум, полный текст — в title. */
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

/* 🔥 2026-07-30: кроп номера прямо в строке — проверка глазами без открытия карточки */
.row-plate-crop {
  height: 26px;
  max-width: 120px;
  object-fit: contain;
  border-radius: 4px;
  vertical-align: middle;
  margin-right: 8px;
  background: #fff;
  flex-shrink: 0;
}

@media (max-width: 760px) {
  .session-card { gap: 10px; grid-template-columns: 22px 72px minmax(0, 1fr); }
  .session-actions { grid-column: 3; justify-content: flex-end; flex-wrap: wrap; }
  .session-card.merged-child { margin-left: 12px; }
  .hero { grid-template-columns: minmax(0, 1fr); }
  .stats-bar { gap: 8px; grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .stat-item { padding: 16px 6px; }
  .stat-item .stat-value { font-size: 1.7em; }
}
@media (max-width: 420px) {
  .container { padding: 12px; }
  .session-card { padding: 12px; grid-template-columns: 22px minmax(0, 1fr); }
  .session-card > .thumb-wrap, .session-card > .thumb-placeholder { display: none; }
  .session-actions { grid-column: 2; }
}

/* 🔥 2026-07-30: превью по наведению (grid_x64.mp4) */
.thumb-wrap { position: relative; flex-shrink: 0; width: 72px; height: 40px; }
.thumb-wrap video.thumb-video {
  position: absolute; inset: 0;
  width: 72px; height: 40px;
  object-fit: cover; border-radius: 8px;
}
.thumb-play {
  position: absolute; right: 3px; bottom: 2px;
  font-size: 9px; color: #fff;
  text-shadow: 0 0 4px rgba(0,0,0,0.9);
  opacity: 0.75; pointer-events: none;
}

/* 🔥 2026-07-30: баннер «данные не пишутся» — во всю ширину, не проморгать */
.freshness-banner {
  position: sticky; top: 0; z-index: 200;
  background: #7f1d1d;
  color: #fecaca;
  padding: 10px 18px;
  font-size: 0.9em;
  font-weight: 600;
  border-bottom: 2px solid #ef4444;
}

/* 🔥 2026-07-30: фильтр очереди разбора */
.queue-filter {
  display: flex; align-items: center; gap: 8px;
  margin: 0 0 10px 2px; flex-wrap: wrap;
}
.queue-btn {
  background: var(--bg3);
  color: var(--text2);
  border: 1px solid transparent;
  border-radius: 8px;
  padding: 5px 12px;
  font-size: 0.82em;
  cursor: pointer;
}
.queue-btn:hover { color: var(--text); }
.queue-btn.active {
  background: var(--bg2);
  color: var(--text);
  border-color: rgba(148, 163, 184, 0.35);
  font-weight: 600;
}
.queue-count {
  display: inline-block;
  min-width: 18px; padding: 0 5px; margin-left: 4px;
  border-radius: 9px;
  background: rgba(251, 146, 60, 0.20);
  color: #fb923c;
  font-weight: 700; font-size: 0.9em;
  text-align: center;
}
.queue-hint { font-size: 0.72em; color: var(--text2); }
.kb-legend { font-size: 0.7em; color: var(--text2); margin-left: auto; opacity: 0.8; }

/* 🔥 2026-07-30: строка под клавиатурным фокусом */
.session-card.kb-focus {
  outline: 2px solid var(--blue);
  outline-offset: -2px;
  background: var(--card-hover);
}

/* Toolbar at top of session list */
.merge-toolbar {
  display: flex; align-items: center; gap: 12px;
  background: var(--bg2);
  padding: 10px 16px;
  border-radius: 12px;
  margin-bottom: 10px;
  font-size: 0.95em;
  color: var(--text);
}
.btn.merge-btn {
  background: #2563eb;
  color: #fff;
  border: none;
  border-radius: 8px;
  padding: 6px 14px;
  cursor: pointer;
  font-weight: 500;
}
.btn.merge-btn:hover { background: #1d4ed8; }
.btn.merge-btn-clear {
  background: var(--bg3);
  color: var(--text);
  border: none;
  border-radius: 8px;
  padding: 6px 14px;
  cursor: pointer;
}
.btn.merge-btn-clear:hover { background: var(--bg1); }

/* Edit modal — display управляется .modal.show (как у других модалок) */
.modal#editModal .edit-modal-content {
  background: var(--bg1);
  color: var(--text);
  padding: 22px 22px 18px;
  border-radius: 14px;
  width: min(420px, calc(100vw - 32px));
  max-height: 80vh;
  overflow-y: auto;
  box-shadow: 0 12px 40px rgba(0,0,0,0.4);
}
.edit-modal-title { font-size: 1.15em; font-weight: 600; margin-bottom: 12px; }
.edit-context {
  display: flex; gap: 12px; align-items: center;
  background: var(--bg2);
  border-radius: 10px;
  padding: 10px;
  margin-bottom: 10px;
}
.edit-thumb {
  width: 90px; height: 60px; object-fit: cover;
  border-radius: 6px; background: var(--bg3);
}
.edit-meta { display: flex; flex-direction: column; gap: 4px; flex: 1; }
.edit-meta-row { font-size: 0.88em; color: var(--text); }
.edit-meta-row .label { color: var(--text2); margin-right: 6px; }
.edit-original {
  font-size: 0.85em; color: var(--text2);
  margin-bottom: 14px;
  padding: 8px 10px;
  background: #f5970015;
  border-left: 3px solid #f59700;
  border-radius: 6px;
}
.edit-original.empty { background: #6b728015; border-color: #6b7280; }
.edit-section-title {
  font-size: 0.9em; font-weight: 600; color: var(--text);
  margin: 8px 0 8px;
}
.edit-help {
  display: block;
  font-size: 0.78em;
  color: var(--text2);
  margin-top: 4px;
  line-height: 1.35;
}
.edit-checkbox span b { font-weight: 600; }
.edit-checkbox span { line-height: 1.35; }
.edit-field { display: block; margin-bottom: 12px; }
.edit-field span { display: block; font-size: 0.85em; color: var(--text2); margin-bottom: 4px; }
.edit-field input, .edit-field textarea {
  width: 100%;
  background: var(--bg2);
  color: var(--text);
  border: 1px solid var(--bg3);
  border-radius: 8px;
  padding: 8px 10px;
  font-size: 1em;
  font-family: inherit;
  box-sizing: border-box;
}
.edit-field input:focus, .edit-field textarea:focus { outline: none; border-color: #2563eb; }
.edit-checkbox {
  display: flex; align-items: center; gap: 8px;
  margin-bottom: 8px;
  cursor: pointer;
  font-size: 0.9em;
}
.edit-checkbox input { accent-color: #2563eb; width: 18px; height: 18px; cursor: pointer; }
.edit-modal-actions {
  display: flex; justify-content: flex-end; gap: 8px;
  margin-top: 14px;
}
.class-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 10px;
  border-radius: 20px;
  font-size: 0.8em;
  font-weight: 600;
}
.class-truck { background: rgba(48,209,88,0.15); color: var(--green); }
.class-car { background: rgba(10,132,255,0.15); color: var(--blue); }
.class-bus { background: rgba(255,159,10,0.15); color: var(--orange); }
.dot-truck { background: var(--green); }
.dot-car { background: var(--blue); }
.dot-bus { background: var(--orange); }
.video-link { color: var(--blue); text-decoration: none; }
.video-link:hover { text-decoration: underline; }

/* GPU panel — collapsible */
.gpu-panel {
  background: var(--card);
  border-radius: var(--radius);
  border: 1px solid var(--border);
  box-shadow: var(--shadow);
  max-height: 0;
  overflow: hidden;
  opacity: 0;
  padding: 0 20px;
  margin-top: 0;
  transition: max-height 0.4s ease, opacity 0.3s ease, padding 0.4s ease, margin 0.4s ease;
}
.gpu-panel.open {
  max-height: 300px;
  opacity: 1;
  padding: 20px;
  margin-top: 20px;
}
.gpu-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: 16px;
}
.gpu-item { text-align: center; }
.gpu-item .gpu-val { font-size: 1.4em; font-weight: 700; }
.gpu-item .gpu-label { font-size: 0.75em; color: var(--text2); margin-top: 2px; }
.temp-ok { color: var(--green); }
.temp-warm { color: var(--yellow); }
.temp-hot { color: var(--orange); }
.temp-critical { color: var(--accent); }

/* Modal for images and video */
.modal {
  display: none; position: fixed; z-index: 100;
  left: 0; top: 0; width: 100%; height: 100%;
  background: rgba(0,0,0,0.85);
  backdrop-filter: blur(20px);
  -webkit-backdrop-filter: blur(20px);
  justify-content: center; align-items: center;
  flex-direction: column;
  animation: fadeIn 0.2s ease;
}
@keyframes fadeIn { from { opacity: 0; } to { opacity: 1; } }
.modal.show { display: flex; }
.modal img { max-width: 92%; max-height: 82%; border-radius: var(--radius-sm); }
.modal video { max-width: 92%; max-height: 82%; border-radius: var(--radius-sm); background: #000; }
.modal-close {
  position: absolute; top: 16px; right: 20px;
  color: #fff; font-size: 1.4em; cursor: pointer;
  z-index: 101; width: 40px; height: 40px;
  display: flex; align-items: center; justify-content: center;
  background: rgba(255,255,255,0.12);
  border-radius: 50%;
  transition: background 0.2s;
}
.modal-close:hover { background: rgba(255,255,255,0.25); }

/* Segment control (iOS style) */
.segment-control {
  display: inline-flex;
  background: var(--bg3);
  border-radius: 10px;
  padding: 3px;
  margin-bottom: 20px;
  margin-top: 20px;
}
.segment-btn {
  background: none;
  border: none;
  color: var(--text2);
  padding: 8px 24px;
  cursor: pointer;
  font-size: 0.9em;
  font-weight: 600;
  border-radius: 8px;
  transition: all 0.25s ease;
  position: relative;
}
.segment-btn:hover { color: var(--text); }
.segment-btn.active {
  background: var(--card);
  color: var(--text);
  box-shadow: 0 1px 4px rgba(0,0,0,0.3);
}
.tab-content { display: none; }
.tab-content.active { display: block; }

/* Shift switcher */
.shift-control {
  display: inline-flex;
  background: var(--bg3);
  border-radius: 10px;
  padding: 3px;
  margin-bottom: 12px;
}
.shift-btn {
  background: none;
  border: none;
  color: var(--text2);
  padding: 6px 18px;
  cursor: pointer;
  border-radius: 8px;
  font-size: 13px;
  font-weight: 500;
  transition: all 0.2s;
}
.shift-btn:hover { color: var(--text); }
.shift-btn.active {
  background: var(--card);
  color: var(--text);
  box-shadow: 0 1px 4px rgba(0,0,0,0.3);
}
.shift-label {
  color: var(--text2);
  font-size: 12px;
  margin-left: 12px;
  align-self: center;
}

/* Charts */
.charts-row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
  margin-top: 16px;
  margin-bottom: 24px;
}
.chart-card {
  min-width: 0;
  background: var(--card);
  border-radius: var(--radius);
  padding: 20px;
  border: 1px solid var(--border);
  box-shadow: var(--shadow);
}
.chart-card .chart-title {
  font-size: 0.9em;
  font-weight: 600;
  color: var(--text2);
  margin-bottom: 12px;
}
.chart-card .chart-wrap {
  position: relative;
  height: 220px;
}
@media (max-width: 760px) {
  .charts-row { grid-template-columns: minmax(0, 1fr); }
}

/* Weekly table */
.weekly-table {
  width: 100%;
  border-collapse: separate;
  border-spacing: 0;
  font-size: 0.85em;
}
.weekly-table th {
  background: var(--bg3);
  padding: 10px 16px;
  text-align: left;
  font-weight: 600;
  color: var(--text2);
}
.weekly-table th:first-child { border-radius: 10px 0 0 0; }
.weekly-table th:last-child { border-radius: 0 10px 0 0; }
.weekly-table td {
  padding: 10px 16px;
  border-bottom: 1px solid var(--border);
}
.weekly-table tr:hover { background: rgba(255,255,255,0.03); }
.weekly-table .today-row { background: rgba(48, 209, 88, 0.08); }
.weekly-table tr.clickable-row:hover { background: rgba(10, 132, 255, 0.08); }
.weekly-table tr.clickable-row td { transition: background 0.1s; }
.weekly-table tr.clickable-row td:hover { background: rgba(10, 132, 255, 0.15); }
.weekly-table tr.clickable-row td u { text-decoration: none; border-bottom: 1px dashed rgba(255,255,255,0.2); }

/* Alerts toast */
.alert-container {
  position: fixed; top: 70px; right: 20px; width: 340px;
  max-height: 50vh; overflow-y: auto; z-index: 200;
  display: flex; flex-direction: column; gap: 10px;
  pointer-events: none;
}
.alert-toast {
  background: var(--card);
  border-left: 3px solid var(--accent);
  padding: 12px 16px;
  border-radius: var(--radius-sm);
  box-shadow: 0 4px 20px rgba(0,0,0,0.4);
  backdrop-filter: blur(12px);
  animation: slideInRight 0.3s ease;
  pointer-events: auto;
  font-size: 0.85em;
}
.alert-toast .alert-time { color: var(--text2); font-size: 0.75em; }
.alert-toast .alert-msg { margin-top: 3px; }
.alert-info { border-left-color: var(--blue); }
.alert-success { border-left-color: var(--green); }
.alert-warn { border-left-color: var(--yellow); }
.alert-error { border-left-color: var(--accent); }
@keyframes slideInRight {
  from { transform: translateX(100%); opacity: 0; }
  to { transform: translateX(0); opacity: 1; }
}

/* Services management */
.service-card {
  background: var(--card);
  border-radius: var(--radius);
  padding: 20px 24px;
  border: 1px solid var(--border);
  margin-bottom: 12px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  box-shadow: var(--shadow);
  transition: border-color 0.3s, box-shadow 0.3s;
}
.service-card.running { border-color: rgba(48,209,88,0.4); }
.service-info { flex: 1; }
.service-name {
  font-weight: 700; font-size: 1.05em;
  display: flex; align-items: center; gap: 10px;
}
.service-status {
  display: inline-block;
  width: 10px; height: 10px;
  border-radius: 50%;
  background: var(--gray);
  transition: background 0.3s, box-shadow 0.3s;
}
.service-status.on {
  background: var(--green);
  box-shadow: 0 0 8px rgba(48,209,88,0.5);
}
.service-desc {
  color: var(--text2); font-size: 0.82em; margin-top: 6px;
  line-height: 1.4;
}
.service-meta { color: var(--text2); font-size: 0.8em; margin-top: 4px; }
.service-meta code {
  background: rgba(255,255,255,0.06);
  padding: 2px 8px; border-radius: 6px;
  font-size: 0.85em;
}
.service-actions { display: flex; gap: 10px; align-items: center; }
.btn {
  padding: 8px 20px;
  border: none;
  border-radius: 10px;
  font-size: 0.85em;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.2s;
}
.btn:active { transform: scale(0.96); }
.btn-start { background: var(--green); color: #000; }
.btn-start:hover { background: #3ddb65; }
.btn-stop { background: var(--accent); color: #fff; }
.btn-stop:hover { background: #ff6961; }
.btn-start:disabled, .btn-stop:disabled {
  opacity: 0.35; cursor: not-allowed;
  transform: none;
}
.service-pid { color: var(--text2); font-size: 0.75em; }
.settings-row {
  display: flex; gap: 10px; align-items: center;
  margin-top: 10px;
}
.settings-row label { color: var(--text2); font-size: 0.8em; min-width: 50px; }
.settings-row input {
  background: var(--bg); color: var(--text);
  border: 1px solid var(--border); border-radius: 8px;
  padding: 6px 10px; font-size: 0.85em;
  width: 200px;
  transition: border-color 0.2s;
}
.settings-row input:focus {
  outline: none;
  border-color: var(--blue);
}

/* Scrollbar */
::-webkit-scrollbar { width: 6px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: var(--gray); border-radius: 3px; }
::-webkit-scrollbar-thumb:hover { background: var(--text2); }
</style>
</head>
<body>

<div class="header">
  <h1>Автомойка</h1>
  <div class="header-right">
    <a href="/recent" style="color:#8e8e93; text-decoration:none; font-size:0.9em;" title="История за последний час с превью кадров">🕐 Последний час</a>
    <a href="/review-fragments" style="color:#8e8e93;text-decoration:none;font-size:0.9em">Короткие записи</a>
    <div class="health-dot" id="healthDot" title="Состояние системы" onclick="toggleGpuPanel()"></div>
    <button class="header-icon" id="settingsBtn" title="Управление" onclick="switchTab('manage')">&#9881;</button>
  </div>
</div>

<div class="container">
  <!-- Hero: camera + status -->
  <div class="hero" id="heroCard">
    <div class="hero-camera">
      <img id="camStream" src="" alt="">
      <div class="cam-placeholder" id="camPlaceholder" style="display:flex">Подключение...</div>
      <div class="cam-switch">
        <button class="cam-btn active" id="btnFront" onclick="switchCam('front')">Бокс 1 — въезд</button>
        <button class="cam-btn" id="btnRear" onclick="switchCam('rear')">Бокс 1 — выезд</button>
      </div>
    </div>
    <div class="hero-status">
      <div class="hero-state state-unknown" id="heroState">ПУСТО</div>
      <div class="hero-class" id="heroClass"></div>
      <div class="hero-dur" id="heroDur"></div>
      <div class="hero-rec" id="heroRec"></div>
    </div>
  </div>

  <!-- Shift switcher -->
  <div style="display:flex;align-items:center;gap:8px;margin-bottom:4px">
    <div class="shift-control">
      <button class="shift-btn active" data-shift="day" onclick="switchShift('day')">День 8-20</button>
      <button class="shift-btn" data-shift="night" onclick="switchShift('night')">Ночь 20-8</button>
    </div>
    <span class="shift-label" id="shiftLabel"></span>
  </div>

  <!-- Stats: 3 cards -->
  <div class="stats-bar" id="statsBar">
    <div class="stat-item">
      <div class="stat-value" id="statTotal">0</div>
      <div class="stat-label" id="statLabel" title="Объединённая группа считается один раз по основной записи; число разных машин требует проверки">Карточек / групп за смену</div>
      <div class="stat-sub" id="statBreakdown"></div>
    </div>
    <div class="stat-item">
      <div class="stat-value" id="statAvg">&mdash;</div>
      <div class="stat-label">Среднее время</div>
    </div>
    <div class="stat-item">
      <div class="stat-value" id="statRevenue">&mdash;</div>
      <div class="stat-label">Выручка</div>
      <div class="stat-sub" id="statPrices" style="cursor:help" title="Легковой ~500₽ | Грузовик ~800₽ | Автобус ~1200₽">оценка</div>
    </div>
  </div>

  <!-- Charts -->
  <div class="charts-row">
    <div class="chart-card">
      <div class="chart-title" id="hourlyChartTitle">Карточки / группы по часам</div>
      <div class="chart-wrap"><canvas id="hourlyChart"></canvas></div>
    </div>
    <div class="chart-card">
      <div class="chart-title">За неделю</div>
      <div class="chart-wrap"><canvas id="weeklyChart"></canvas></div>
    </div>
  </div>

  <!-- Segment control -->
  <div class="segment-control">
    <button class="segment-btn active" onclick="switchTab('today')">Сегодня</button>
      <button class="segment-btn" onclick="switchTab('week')">Архив и место</button>
  </div>

  <div id="tab-today" class="tab-content active">
    <!-- Operator merge toolbar (появляется когда выбраны >=2 сессии) -->
    <div id="mergeToolbar" class="merge-toolbar" style="display:none">
      <span id="mergeCount">0</span> выбрано
      <button class="btn merge-btn" onclick="mergeSelected()">Объединить фрагменты</button>
      <button class="btn merge-btn" onclick="mergeSelected('return_visit')">Одна машина — повторный заезд</button>
      <button class="btn merge-btn-clear" onclick="clearSelection()">Снять выбор</button>
    </div>
    <!-- 🔥 2026-07-30: фильтр очереди разбора (паттерн alerts/detections из Frigate) -->
    <div class="queue-filter">
      <button class="queue-btn active" data-queue="all" onclick="setQueueFilter('all')">Все</button>
      <button class="queue-btn" data-queue="todo" onclick="setQueueFilter('todo')">
        ⚠ Требуют решения <span class="queue-count" id="queueTodoCount">0</span>
      </button>
      <span class="queue-hint" id="queueHint"></span>
      <span class="kb-legend" title="Работает когда не открыта модалка и курсор не в поле ввода">
        ⌨ ↑↓ выбор · Enter принять номер · V просмотрено · X не оформлять · R переобучение · E правка
      </span>
    </div>
    <div class="sessions-list" id="sessionsBody"></div>
    <div id="noSessions" style="text-align:center;color:var(--text2);padding:24px;display:none">
      <span id="noSessionsText">Нет сессий за эту смену</span>
    </div>
  </div>

  <!-- Edit-session modal (corrected_plate / note / flags) -->
  <div class="modal" id="editModal">
    <div class="edit-modal-content" onclick="event.stopPropagation()">
      <div class="edit-modal-title">Сессия мойки</div>

      <!-- Контекст сессии: миниатюра + ключевые цифры -->
      <div class="edit-context" id="editContext">
        <img class="edit-thumb" id="editThumb" src="" style="display:none">
        <div class="edit-meta" id="editMeta"></div>
      </div>
      <div class="edit-original" id="editOriginal"></div>

      <div class="edit-section-title">Что хочешь исправить?</div>

      <label class="edit-field">
        <span>📝 Правильный номер машины</span>
        <input type="text" id="editPlate" autocomplete="off">
        <small class="edit-help">Если камера прочитала неправильно или не прочитала вовсе — впиши сюда. Пусто = оставить как есть.</small>
      </label>

      <label class="edit-field">
        <span>💬 Заметка для себя</span>
        <textarea id="editNote" rows="2"></textarea>
        <small class="edit-help">Например: «машина просто стояла, не мылась» или «фура без груза».</small>
      </label>

      <div class="edit-section-title" style="margin-top:14px">Метки</div>

      <label class="edit-checkbox">
        <input type="checkbox" id="editForRetraining">
        <span>🎯 <b>Отдать в переобучение</b> — пометить, что AI ошибся, и эту сессию использовать для дообучения OCR/YOLO</span>
      </label>

      <label class="edit-checkbox">
        <input type="checkbox" id="editDismissed">
        <span>🚫 <b>Не оформлять</b> — машина стояла или просто заехала-уехала, мойки не было (не считать в кассу)</span>
      </label>

      <div class="edit-modal-actions">
        <button class="btn merge-btn-clear" onclick="closeEditModal()">Отмена</button>
        <button class="btn merge-btn" onclick="saveEdit()">💾 Сохранить</button>
      </div>
    </div>
  </div>

  <div id="tab-week" class="tab-content">
    <div class="section-title">История за 7 дней</div>
    <p style="color:var(--text2);font-size:12px;line-height:1.5">Карточки / группы — без негативов; объединённые части считаются один раз по дате основной записи. Это не доказанное число разных машин. Фрагменты — записи с метаданными вне архивных контейнеров; все папки — включая архивы, негативы и папки без метаданных. День и ночь указаны внутри календарной даты (ночь: 00–08 и 20–24).</p>
    <div id="weeklyWarning" class="archive-warning" role="status"></div>
    <div class="archive-week-scroll">
    <table class="weekly-table">
      <thead>
        <tr>
          <th>Дата</th><th></th><th>Карточки / группы</th>
          <th>День</th><th>Ночь в дате</th><th>Фрагменты</th><th>Все папки</th>
          <th>Грузовики</th><th>Легковые</th><th>Автобусы</th>
          <th>Ср. время</th>
        </tr>
      </thead>
      <tbody id="weeklyBody"></tbody>
    </table>
    </div>
    <!-- recording-inventory -->
  </div>

  <div id="tab-manage" class="tab-content">
    <div style="display:flex;align-items:center;gap:12px;margin-bottom:16px">
      <button class="btn" style="background:var(--bg3);color:var(--text);padding:6px 14px" onclick="switchTab('today')">&larr; Назад</button>
      <span class="section-title" style="margin:0">Сервисы</span>
    </div>
    <div id="servicesList">
      <div style="text-align:center;color:var(--text2);padding:20px">Загрузка...</div>
    </div>
  </div>

  <!-- GPU panel (collapsed) -->
  <div class="gpu-panel" id="gpuPanel">
    <div class="section-title">GPU</div>
    <div class="gpu-grid" id="gpuGrid">
      <div class="gpu-item"><div class="gpu-val" id="gpuTemp">&mdash;</div><div class="gpu-label">Температура</div></div>
      <div class="gpu-item"><div class="gpu-val" id="gpuUtil">&mdash;</div><div class="gpu-label">Загрузка</div></div>
      <div class="gpu-item"><div class="gpu-val" id="gpuVram">&mdash;</div><div class="gpu-label">VRAM</div></div>
      <div class="gpu-item"><div class="gpu-val" id="gpuPower">&mdash;</div><div class="gpu-label">Мощность</div></div>
      <div class="gpu-item"><div class="gpu-val" id="gpuFan">&mdash;</div><div class="gpu-label">Вентилятор</div></div>
      <div class="gpu-item"><div class="gpu-val" id="gpuClock">&mdash;</div><div class="gpu-label">Частота</div></div>
    </div>
  </div>
</div>

<!-- Alert toasts -->
<div class="alert-container" id="alertContainer"></div>

<!-- Image modal -->
<div class="modal" id="imgModal" onclick="closeModal('imgModal')">
  <span class="modal-close" onclick="closeModal('imgModal')">&times;</span>
  <img id="modalImg" src="">
</div>

<!-- Video modal -->
<div class="modal" id="videoModal" onclick="closeVideoModal(event)">
  <span class="modal-close" onclick="closeModal('videoModal')">&times;</span>
  <video id="modalVideo" controls autoplay></video>
</div>

<script>
// ============================================================
// Utils
// ============================================================
function fmtDur(sec) {
  if (!sec || sec <= 0) return '—';
  sec = Math.round(sec);
  if (sec < 60) return sec + 'с';
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  if (m < 60) return m + 'м ' + String(s).padStart(2, '0') + 'с';
  const h = Math.floor(m / 60);
  return h + 'ч ' + String(m % 60).padStart(2, '0') + 'м';
}

function tempClass(t) {
  if (t == null) return '';
  if (t < 65) return 'temp-ok';
  if (t < 75) return 'temp-warm';
  if (t < 85) return 'temp-hot';
  return 'temp-critical';
}

function parseTime(s) {
  if (!s) return '';
  // "2026-04-05_12-56-04" → "12:56"
  const m1 = s.match(/\d{4}-\d{2}-\d{2}[_T](\d{2})[:-](\d{2})/);
  if (m1) return m1[1] + ':' + m1[2];
  return s;
}

function showImg(src) {
  document.getElementById('modalImg').src = src;
  document.getElementById('imgModal').classList.add('show');
}

function closeModal(id) {
  const modal = document.getElementById(id);
  modal.classList.remove('show');
  if (id === 'videoModal') {
    const v = document.getElementById('modalVideo');
    v.pause();
    v.src = '';
  }
}

function showVideo(src) {
  const v = document.getElementById('modalVideo');
  v.src = src;
  document.getElementById('videoModal').classList.add('show');
}

function closeVideoModal(e) {
  if (e.target === document.getElementById('videoModal') || e.target.classList.contains('modal-close')) {
    closeModal('videoModal');
  }
}

// ============================================================
// Hero status
// ============================================================
let heroStartTime = null;
let heroServerDur = 0;
let currentCam = 'front';

// Shift state: auto-detect on page load
var currentShift = (new Date().getHours() >= 8 && new Date().getHours() < 20) ? 'day' : 'night';

function switchShift(shift) {
  currentShift = shift;
  document.querySelectorAll('.shift-btn').forEach(function(b) { b.classList.remove('active'); });
  var btn = document.querySelector('.shift-btn[data-shift="' + shift + '"]');
  if (btn) btn.classList.add('active');
  var label = document.getElementById('shiftLabel');
  if (label) label.textContent = shift === 'day' ? 'Дневная смена' : 'Ночная смена';
  loadSessions();
  loadStats();
  loadHourlyChart();
}

function shiftParam() {
  return '?shift=' + currentShift;
}

const STATE_LABELS = {
  idle: 'ПУСТО', entering: 'ЗАЕЗД', occupied: 'В БОКСЕ',
  washing: 'МОЙКА', exiting: 'ВЫЕЗД', unknown: 'ПУСТО'
};
const CLASS_LABELS = {truck: 'грузовик', car: 'легковой', bus: 'автобус'};

function switchCam(cam) {
  currentCam = cam;
  const img = document.getElementById('camStream');
  img.alt = cam === 'rear' ? 'Бокс 1 — выезд' : 'Бокс 1 — въезд';
  const ph = document.getElementById('camPlaceholder');
  // Show placeholder while loading
  ph.style.display = 'flex';
  ph.textContent = 'Подключение...';
  img.style.display = 'none';
  // Try stream directly
  img.onload = function() {
    img.style.display = 'block';
    ph.style.display = 'none';
  };
  img.onerror = function() {
    ph.textContent = 'Нет сигнала';
    ph.style.display = 'flex';
    img.style.display = 'none';
    // Retry with snapshot after 3s
    setTimeout(function() {
      if (currentCam === cam) img.src = '/snapshot/' + cam;
    }, 3000);
  };
  img.src = '/stream/' + cam;
  document.getElementById('btnFront').classList.toggle('active', cam === 'front');
  document.getElementById('btnRear').classList.toggle('active', cam === 'rear');
}

function updateBox(num, data) {
  if (num !== 1) return;
  const hero = document.getElementById('heroCard');
  const stateEl = document.getElementById('heroState');
  const state = (data.state || 'unknown').toLowerCase();

  // State text
  stateEl.textContent = STATE_LABELS[state] || state.toUpperCase();
  stateEl.className = 'hero-state state-' + state;

  // Hero card effects
  hero.classList.toggle('active', state !== 'idle' && state !== 'unknown');
  hero.classList.toggle('washing', state === 'washing' || state === 'occupied');

  // Vehicle class
  const cls = data.vehicle_class;
  const classEl = document.getElementById('heroClass');
  if (cls && state !== 'idle') {
    const dot = '<span class="dot dot-' + cls + '"></span>';
    classEl.innerHTML = dot + (CLASS_LABELS[cls] || cls);
  } else {
    classEl.innerHTML = '';
  }

  // Recording
  const recEl = document.getElementById('heroRec');
  recEl.textContent = data.recording_active ? '● REC' : '';

  // Duration
  if (data.duration_sec > 0) {
    heroServerDur = data.duration_sec;
    heroStartTime = Date.now() / 1000 - data.duration_sec;
    document.getElementById('heroDur').textContent = fmtDur(data.duration_sec);
  } else {
    heroStartTime = null;
    heroServerDur = 0;
    document.getElementById('heroDur').textContent = '';
  }
}

// Duration ticker
setInterval(() => {
  if (heroStartTime) {
    const dur = Date.now() / 1000 - heroStartTime;
    document.getElementById('heroDur').textContent = fmtDur(dur);
  }
}, 1000);

// Toggle GPU panel
function toggleGpuPanel() {
  document.getElementById('gpuPanel').classList.toggle('open');
}

// OCR button click + session card click delegation
document.addEventListener('click', function(e) {
  // Checkbox для выбора сессий (для merge)
  var cb = e.target.closest('.session-checkbox');
  if (cb) {
    e.stopPropagation();
    var key = cb.dataset.box + ':' + cb.dataset.dir;
    if (cb.checked) _selectedSessions.add(key);
    else _selectedSessions.delete(key);
    updateMergeToolbar();
    return;
  }
  // Edit button (карандаш) — открыть модалку редактирования
  var editBtn = e.target.closest('.edit-btn');
  if (editBtn) {
    e.stopPropagation();
    openEditModal(parseInt(editBtn.dataset.box, 10), editBtn.dataset.dir);
    return;
  }
  // Кнопка «Развернуть/Свернуть» группы
  var groupToggle = e.target.closest('.group-toggle');
  if (groupToggle) {
    e.stopPropagation();
    toggleGroup(groupToggle.dataset.group);
    return;
  }
  // Бэйдж сегмента → unmerge всей группы (по клику на child)
  var childBadge = e.target.closest('.badge-merge-child');
  if (childBadge) {
    e.stopPropagation();
    var card = childBadge.closest('.session-card');
    var editBtnInCard = card ? card.querySelector('.edit-btn') : null;
    var dirName = editBtnInCard ? editBtnInCard.dataset.dir : null;
    if (dirName && confirm('Разъединить группу? Все сегменты снова станут отдельными сессиями.')) {
      unmergeSession(dirName);
    }
    return;
  }
  // Negative button
  var negBtn = e.target.closest('.neg-btn');
  if (negBtn) {
    e.stopPropagation();
    var box = negBtn.dataset.box;
    var dir = negBtn.dataset.dir;
    negBtn.textContent = '...';
    negBtn.disabled = true;
    fetch('/api/negative/' + box + '/' + encodeURIComponent(dir), {method: 'POST'})
      .then(function(r) { return r.json(); })
      .then(function() {
        negBtn.outerHTML = '<span class="neg-label">НЕГАТИВ</span>';
        var card = document.querySelector('.session-card [data-dir="' + dir + '"]');
        if (card) card.closest('.session-card').classList.add('negative');
        loadSessions();
        loadStats();
      })
      .catch(function() { negBtn.textContent = 'Err'; });
    return;
  }
  // 🔥 2026-07-30: приём OCR-кандидата одним кликом → corrected_plate
  var candBtn = e.target.closest('button.cand-chip[data-plate]');
  if (candBtn) {
    e.stopPropagation();
    var cBox = candBtn.dataset.box;
    var cDir = candBtn.dataset.dir;
    var cPlate = candBtn.dataset.plate;
    candBtn.disabled = true;
    candBtn.textContent = '...';
    fetch('/api/session/' + cBox + '/' + encodeURIComponent(cDir), {
      method: 'PATCH',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({corrected_plate: cPlate})
    })
      .then(function(r) { return r.json(); })
      .then(function() { loadSessions(); })
      .catch(function() { candBtn.textContent = 'Ошибка'; candBtn.disabled = false; });
    return;
  }
  // OCR button
  var ocrBtn = e.target.closest('.ocr-btn');
  if (ocrBtn) {
    e.stopPropagation();
    var box = ocrBtn.dataset.box;
    var dir = ocrBtn.dataset.dir;
    ocrBtn.textContent = '...';
    ocrBtn.disabled = true;
    // 🔥 2026-07-31: раньше любой ответ (включая 404/409) уводил в бесконечный
    // опрос, а оператор видел «...» навсегда. Теперь ошибку показываем словами.
    fetch('/api/ocr/' + box + '/' + encodeURIComponent(dir), {method: 'POST'})
      .then(function(r) { return r.json().then(function(d) { return {ok: r.ok, data: d}; }); })
      .then(function(res) {
        if (!res.ok || (res.data && res.data.error)) {
          var msg = (res.data && res.data.message) || 'Не удалось запустить распознавание';
          if (typeof showAlert === 'function') showAlert(msg, 'warn', 7000);
          ocrBtn.textContent = 'Номер';
          ocrBtn.disabled = false;
          ocrBtn.title = msg;
          return;
        }
        if (res.data && res.data.status === 'busy') {
          if (typeof showAlert === 'function')
            showAlert('OCR занят другими сессиями — повтори через минуту', 'warn', 6000);
          ocrBtn.textContent = 'Номер';
          ocrBtn.disabled = false;
          return;
        }
        pollOcrResult(box, dir, ocrBtn, 0);
      })
      .catch(function() { ocrBtn.textContent = 'Err'; ocrBtn.disabled = false; });
    return;
  }
  // Edit modal — клик вне content закрывает
  if (e.target.id === 'editModal') {
    closeEditModal();
    return;
  }
  // Session card
  var card = e.target.closest('.session-card');
  if (!card) return;
  if (card.dataset.video) {
    e.stopPropagation();
    showVideo(card.dataset.video);
  } else if (card.dataset.img) {
    showImg(card.dataset.img);
  }
});

// 🔥 2026-07-31: добавлен счётчик попыток. Раньше при сессии без meta.json
// опрос крутился вечно (каждые 3 с), кнопка навсегда оставалась «...».
// 40 попыток × 3 с = 2 минуты — с запасом на deep-режим (~40-60 с).
function pollOcrResult(box, dir, btn, attempt) {
  attempt = attempt || 0;
  if (attempt > 40) {
    btn.textContent = 'Номер';
    btn.disabled = false;
    btn.title = 'Распознавание не ответило за 2 минуты — попробуй ещё раз';
    if (typeof showAlert === 'function')
      showAlert('OCR не ответил за 2 минуты. Проверь логи ocr_session.', 'warn', 7000);
    return;
  }
  setTimeout(function() {
    fetch('/api/ocr/status/' + box + '/' + encodeURIComponent(dir))
      .then(function(r) { return r.json(); })
      .then(function(data) {
        if (data.plate_number) {
          btn.outerHTML = '<span class="session-plate">' + data.plate_number + '</span>';
        } else if (data.done) {
          btn.textContent = '—';
          btn.disabled = true;
          btn.title = 'OCR отработал, номер не найден';
        } else {
          pollOcrResult(box, dir, btn, attempt + 1);
        }
      })
      .catch(function() { btn.textContent = 'Err'; btn.disabled = false; });
  }, 3000);
}

// ============================================================
// SSE events (see connectSSEEnhanced below)
// ============================================================
let evtSource = null;

// ============================================================
// Sessions table
// ============================================================
let _selectedSessions = new Set();   // ключ: box + ":" + dir_name
let _lastSessionsList = [];          // кэш последнего ответа /api/sessions/today
let _editTarget = null;              // {box, dir_name, ...} для модалки
let _expandedGroups = new Set();     // merge_group_id, которые сейчас раскрыты

function _sessionKey(box, dir) { return box + ':' + dir; }

function toggleGroup(groupId) {
  if (_expandedGroups.has(groupId)) _expandedGroups.delete(groupId);
  else _expandedGroups.add(groupId);
  loadSessions();
}

function escapeHtml(s) {
  if (s === null || s === undefined) return '';
  return String(s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// 🔥 2026-07-30: превью по наведению. Ролик создаётся только на hover и убивается
// на уходе — иначе десяток <video> в списке съест память и сеть.
document.addEventListener('mouseover', function(e) {
  const wrap = e.target.closest('.thumb-wrap[data-preview]');
  if (!wrap || wrap.querySelector('video')) return;
  const v = document.createElement('video');
  v.className = 'thumb-video';
  v.src = wrap.dataset.preview;
  v.muted = true; v.loop = true; v.playsInline = true;
  v.play().catch(() => {});
  wrap.appendChild(v);
});
document.addEventListener('mouseout', function(e) {
  const wrap = e.target.closest('.thumb-wrap[data-preview]');
  if (!wrap || wrap.contains(e.relatedTarget)) return;
  const v = wrap.querySelector('video');
  if (v) { v.pause(); v.removeAttribute('src'); v.load(); v.remove(); }
});

// 🔥 2026-07-30: быстрый приём OCR-кандидата одним кликом.
// Формат российского номера — тот же regex, что в ocr_utils.validate_plate.
const PLATE_RE = /^[АВЕКМНОРСТУХ]\d{3}[АВЕКМНОРСТУХ]{2}\d{2,3}$/;

function candidateChipsHtml(s) {
  if (s.vehicle_class === 'truck' && (s.plate_role_unverified || (s.plate_candidates || s.plate_invalid_candidates || []).length)) {
    const query = new URLSearchParams({date:s.dir_name.slice(0,10), view:'review', session:s.dir_name});
    return '<a class="cand-chip" href="/v2?' + escapeHtml(query.toString()) + '">Сверить кадр и выбрать тягач или прицеп</a>';
  }
  const cands = (s.queue_reason === 'tie' ? (s.plate_candidates || s.plate_invalid_candidates || [])
                                         : (s.plate_invalid_candidates || [])).filter(c => !c.review_only);
  if (!cands.length) return '';
  // Валидные по формату — вперёд и зелёные: это почти наверняка настоящий номер,
  // отброшенный фильтром. Невалидные показываем тускло, максимум два.
  const valid = cands.filter(c => PLATE_RE.test(c.text));
  const invalid = cands.filter(c => !PLATE_RE.test(c.text)).slice(0, 2);
  let html = '';
  for (const c of valid) {
    html += '<button class="cand-chip cand-ok" data-box="' + s.box + '"'
          + ' data-dir="' + escapeHtml(s.dir_name) + '" data-plate="' + escapeHtml(c.text) + '"'
          + ' title="OCR прочитал ' + c.votes + ' раз. Клик — принять как номер">'
          + '✓ ' + escapeHtml(c.text) + '<span class="cand-votes">×' + c.votes + '</span></button>';
  }
  for (const c of invalid) {
    html += '<button class="cand-chip cand-weak" data-box="' + s.box + '"'
          + ' data-dir="' + escapeHtml(s.dir_name) + '" data-plate="' + escapeHtml(c.text) + '"'
          + ' title="Не проходит формат номера. Клик — принять как есть">'
          + escapeHtml(c.text) + '<span class="cand-votes">×' + c.votes + '</span></button>';
  }
  return html;
}

function _renderSessionCard(s, isChild) {
        const key = _sessionKey(s.box, s.dir_name);
        const isSelected = _selectedSessions.has(key);
        const thumbUrl = s.has_thumbnail
          ? '/media/box' + s.box + '/' + encodeURIComponent(s.dir_name) + '/thumbnail.jpg'
          : '';
        const gridUrl = s.has_grid
          ? '/media/box' + s.box + '/' + encodeURIComponent(s.dir_name) + '/grid.mp4'
          : '';
        // 🔥 2026-07-30: превью по наведению — как review-лента во Frigate.
        // Играем grid_x64.mp4 (~9 МБ против 400 МБ полного набора), он уже пишется.
        const previewUrl = s.has_grid
          ? '/media/box' + s.box + '/' + encodeURIComponent(s.dir_name) + '/grid_x64.mp4'
          : '';
        const thumbHtml = thumbUrl
          ? '<div class="thumb-wrap"' + (previewUrl ? ' data-preview="' + previewUrl + '"' : '') + '>'
            + '<img class="thumb" src="' + thumbUrl + '" loading="lazy">'
            + (previewUrl ? '<span class="thumb-play">▶</span>' : '')
            + '</div>'
          : '<div class="thumb-placeholder">&mdash;</div>';
        // Кроп номера — оператор проверяет глазами прямо в списке, не открывая карточку
        const inheritedPlate = !s.corrected_plate && !s.plate_number && s.group_plate_number;
        const plateDir = inheritedPlate ? s.group_plate_source_dir : s.dir_name;
        const cropHtml = (s.corrected_plate || s.plate_number || inheritedPlate)
          ? '<img class="row-plate-crop" loading="lazy" src="/media/box' + s.box + '/'
            + encodeURIComponent(plateDir) + '/plate_crop.jpg"'
            + ' onerror="this.remove()">'
          : '';
        const cls = s.vehicle_class || '?';
        const dotCls = 'dot-' + cls;
        const clsLabel = CLASS_LABELS[cls] || cls;

        // Plate с overrides
        let plateHtml;
        if (s.corrected_plate) {
          plateHtml = cropHtml
            + (s.plate_number
            ? '<span class="session-plate original-strikethrough">' + escapeHtml(s.plate_number) + '</span>'
            : '')
            + '<span class="session-plate corrected">' + escapeHtml(s.corrected_plate) + '</span>';
        } else if (s.plate_number) {
          plateHtml = cropHtml + '<span class="session-plate">' + escapeHtml(s.plate_number) + '</span>';
          if (s.queue_reason === 'tie' || s.queue_reason === 'plate_role') plateHtml += candidateChipsHtml(s);
        } else if (inheritedPlate) {
          plateHtml = cropHtml + '<span class="session-plate" title="Номер из сегмента группы">'
            + escapeHtml(inheritedPlate) + '</span>';
        } else {
          // 🔥 2026-07-30: если OCR что-то прочитал, но не записал (не прошёл формат
          // или stability check) — показываем кандидатов кликабельными чипами.
          // Клик = принять номер, без открытия модалки.
          plateHtml = candidateChipsHtml(s)
            + (s.ocr_done ? '<span class="session-plate">Не распознан</span>' : '')
            + '<button class="ocr-btn" data-box="' + s.box + '" data-dir="' + escapeHtml(s.dir_name) + '">'
            + (s.ocr_done ? 'Повторить OCR' : 'Номер') + '</button>';
        }

        // Бэйджи
        let badges = '';
        if (s.queue_reason === 'possible_vehicle_change') {
          const windows = s.boundary_windows.map(w => w.from + '–' + w.to).join(', ');
          badges += '<span class="session-badge badge-retrain">Проверить смену машины у ворот · ' + escapeHtml(windows) + '</span>';
        }
        if (s.queue_reason === 'tie') badges += '<span class="session-badge badge-retrain">Спорный номер · поровну голосов</span>';
        if (s.queue_reason === 'noocr') badges += '<span class="session-badge badge-retrain">Результата OCR нет более 15 минут</span>';
        if (s.vehicle_change_reports?.length) {
          badges += '<a class="session-badge badge-retrain" href="' + escapeHtml(s.vehicle_change_reports[0].url)
            + '">Другая машина в записи · открыть кадр</a>';
        }
        if (s.merge_group_id && !s.merged_into) {
          const expanded = _expandedGroups.has(s.merge_group_id);
          badges += '<button class="group-toggle" data-group="' + escapeHtml(s.merge_group_id) +
                    '">' + (expanded ? '▼ Свернуть' : '▶ Развернуть ' + s.aggregated_count + (s.merge_kind === 'return_visit' ? ' заезда' : ' сегментов')) + '</button>';
        } else if (s.merged_into) {
          badges += '<span class="session-badge badge-merge-child">' + (s.merge_kind === 'return_visit' ? 'заезд той же машины' : 'сегмент группы') + '</span>';
        }
        if (s.merge_kind === 'return_visit' && !s.merged_into) badges += '<span class="session-badge badge-merge-child">1 машина · повторный заезд</span>';
        if (s.is_for_retraining) badges += '<span class="session-badge badge-retrain">⚙ переобучение</span>';
        if (s.group_plate_conflict) badges += '<span class="session-badge badge-retrain">разные номера в сегментах</span>';
        if (s.is_dismissed) badges += '<span class="session-badge badge-dismissed">не оформлять</span>';
        if (s.reviewed_at) badges += '<span class="session-badge badge-reviewed" title="Просмотрено оператором ' + escapeHtml(s.reviewed_at) + '. Клавиша V снимает">👁</span>';

        const noteHtml = s.note
          ? '<div class="session-note" title="' + escapeHtml(s.note) + '">' + escapeHtml(s.note) + '</div>'
          : '';

        const negHtml = s.is_negative
          ? '<span class="neg-label">НЕГАТИВ</span>'
          : '<button class="neg-btn" data-box="' + s.box + '" data-dir="' + escapeHtml(s.dir_name) + '">Neg</button>';
        const startTime = parseTime(s.start);
        const dataAttr = gridUrl
          ? ' data-video="' + gridUrl + '"'
          : (thumbUrl ? ' data-img="' + thumbUrl + '"' : '');
        let extraClass = s.is_negative ? ' negative' : '';
        if (isChild) extraClass += ' merged-child';
        if (s.is_dismissed) extraClass += ' is-dismissed';
        if (s.merge_group_id && !s.merged_into) extraClass += ' is-merge-main';

        // Чекбокс только у самостоятельных сессий и у главных групп.
        // У уже-объединённых дочерних — не показываем (нельзя случайно перемержить).
        const checkboxHtml = isChild ? '<span class="session-checkbox-spacer"></span>' :
          '<input type="checkbox" class="session-checkbox" data-box="' + s.box + '" data-dir="' + escapeHtml(s.dir_name) + '"' + (isSelected ? ' checked' : '') + '>';
        const editHtml = '<button class="edit-btn" data-box="' + s.box + '" data-dir="' + escapeHtml(s.dir_name) + '">✎</button>';

        return '<div class="session-card' + extraClass + '"' + dataAttr
          + ' data-box="' + s.box + '" data-dir="' + escapeHtml(s.dir_name) + '">' +
          checkboxHtml +
          thumbHtml +
          '<div class="session-info">' +
            '<div class="session-heading">' +
            '<span class="session-time">' + startTime + '</span>' +
            '<span class="session-class"><span class="dot ' + dotCls + '"></span>' + clsLabel + '</span>' +
            '</div><div class="session-plate-row">' + plateHtml + '</div>' +
            (badges ? '<div class="session-badges">' + badges + '</div>' : '') +
            noteHtml +
          '</div>' +
          '<div class="session-actions">' +
          negHtml +
          editHtml +
          '<span class="session-dur">' + fmtDur(sessionDuration(s)) + '</span>' +
          '</div>' +
          '</div>';
}

function sessionDuration(s) {
  if (s.merge_group_id && !s.merged_into) {
    if (s.merge_kind === 'return_visit') return s.aggregated_duration_sec ?? s.duration_sec;
    return s.aggregated_elapsed_sec ?? s.aggregated_duration_sec ?? s.duration_sec;
  }
  return s.duration_sec;
}

// 🔥 2026-07-30: очередь разбора. Сессия требует решения оператора если:
//  · нет номера (ни OCR, ни исправленного) — но OCR уже отрабатывал;
//  · OCR что-то читал, но не записал (кандидаты есть, номера нет);
//  · помечена негативом, хотя YOLO уверенно видел машину — как SCANIA 30.07.
// Уже разобранное (не оформлять / в переобучение / есть номер) в очередь не идёт.
function needsDecision(s) {
  return !!s.queue_reason && (!s.reviewed_at || s.queue_reason === 'vehicle_change');
}

let _queueFilter = 'all';
function setQueueFilter(mode) {
  _queueFilter = mode;
  document.querySelectorAll('.queue-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.queue === mode);
  });
  loadSessions();
}

function loadSessions() {
  fetch('/api/sessions/today' + shiftParam())
    .then(r => r.json())
    .then(allSessions => {
      // Счётчик очереди считаем по полному списку, а фильтруем — после
      const todoCount = allSessions.filter(needsDecision).length;
      const countEl = document.getElementById('queueTodoCount');
      if (countEl) countEl.textContent = todoCount;
      const hintEl = document.getElementById('queueHint');
      if (hintEl) {
        hintEl.textContent = _queueFilter === 'todo'
          ? 'ожидание OCR · нет номера · спорный номер · негатив при номере'
          : '';
      }
      const sessions = _queueFilter === 'todo'
        ? allSessions.filter(needsDecision)
        : allSessions;
      _lastSessionsList = sessions.slice();
      const container = document.getElementById('sessionsBody');
      const noSess = document.getElementById('noSessions');
      if (!sessions.length) {
        container.innerHTML = '';
        const emptyText = document.getElementById('noSessionsText');
        if (emptyText) {
          emptyText.textContent = _queueFilter === 'todo'
            ? '✓ Разбирать нечего — по всем сессиям смены есть решение'
            : 'Нет сессий за эту смену';
        }
        noSess.style.display = 'block';
        updateMergeToolbar();
        return;
      }
      noSess.style.display = 'none';

      // Группируем сессии: главные (или самостоятельные) идут в основной список,
      // дочерние спрятаны под главной до раскрытия группы.
      const childrenByMain = {};   // dir_name главной → [child sessions]
      const standaloneOrMain = [];
      for (const s of sessions) {
        if (s.merged_into) {
          (childrenByMain[s.merged_into] = childrenByMain[s.merged_into] || []).push(s);
        } else {
          standaloneOrMain.push(s);
        }
      }
      // Считаем количество сегментов в каждой группе для бэйджа
      for (const main of standaloneOrMain) {
        if (main.merge_group_id) {
          main._child_count = (childrenByMain[main.dir_name] || []).length;
        }
      }
      // Сортировка: новые сверху
      standaloneOrMain.sort((a, b) => (a.start || '').localeCompare(b.start || '')).reverse();

      const html = [];
      for (const s of standaloneOrMain) {
        html.push(_renderSessionCard(s, false));
        if (s.merge_group_id && _expandedGroups.has(s.merge_group_id)) {
          const kids = (childrenByMain[s.dir_name] || []).slice()
            .sort((a, b) => (a.start || '').localeCompare(b.start || ''));
          for (const child of kids) {
            html.push(_renderSessionCard(child, true));
          }
        }
      }
      container.innerHTML = html.join('');
      updateMergeToolbar();
      // 🔥 2026-07-30: после перерисовки вернуть клавиатурный фокус — строка под
      // тем же индексом теперь следующая в очереди (обработанная исчезла из todo)
      if (_kbIndex >= 0) kbFocus(_kbIndex);
    })
    .catch(err => console.error('Sessions error:', err));
}

// ============================================================
// 🔥 2026-07-30: клавиатурный разбор — как culling в Lightroom/Aftershoot.
// ↑↓ выбор строки · Enter принять зелёного кандидата (или открыть правку) ·
// X не оформлять · R в переобучение · N негатив · E правка.
// Буквы ловим по e.code (KeyX работает и в русской раскладке).
// ============================================================
let _kbIndex = -1;

function kbRows() {
  return Array.prototype.slice.call(document.querySelectorAll('#sessionsBody .session-card'));
}

function kbFocus(i) {
  const rows = kbRows();
  if (!rows.length) { _kbIndex = -1; return; }
  i = Math.max(0, Math.min(i, rows.length - 1));
  rows.forEach(r => r.classList.remove('kb-focus'));
  _kbIndex = i;
  rows[i].classList.add('kb-focus');
  rows[i].scrollIntoView({block: 'nearest'});
}

function kbPatch(row, fields) {
  const box = row.dataset.box, dir = row.dataset.dir;
  if (!box || !dir) return;
  fetch('/api/session/' + box + '/' + encodeURIComponent(dir), {
    method: 'PATCH',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(fields)
  })
    .then(r => r.json())
    .then(() => loadSessions())
    .catch(err => console.error('kbPatch error:', err));
}

document.addEventListener('keydown', function(e) {
  // Не вмешиваемся, когда оператор печатает или открыта модалка.
  // e.target может быть document (нет .closest) — проверяем наличие метода.
  const t = e.target;
  if (t && t.closest && (t.closest('input, textarea, select') || t.isContentEditable)) return;
  if (document.querySelector('.modal.show')) return;
  const tab = document.getElementById('tab-today');
  if (!tab || !tab.classList.contains('active')) return;
  const rows = kbRows();
  if (!rows.length) return;
  const code = e.code;
  if (code === 'ArrowDown' || code === 'ArrowRight') {
    e.preventDefault();
    kbFocus(_kbIndex < 0 ? 0 : _kbIndex + 1);
    return;
  }
  if (code === 'ArrowUp' || code === 'ArrowLeft') {
    e.preventDefault();
    kbFocus(_kbIndex <= 0 ? 0 : _kbIndex - 1);
    return;
  }
  if (_kbIndex < 0 || _kbIndex >= rows.length) return;
  const row = rows[_kbIndex];
  if (code === 'Enter') {
    e.preventDefault();
    const chip = row.querySelector('.cand-chip.cand-ok');
    const s = _lastSessionsList.find(item => item.dir_name === row.dataset.dir);
    if (chip && s && s.queue_reason !== 'tie') { chip.click(); return; }
    const eb = row.querySelector('.edit-btn');
    if (eb) eb.click();
    return;
  }
  if (code === 'KeyX') { e.preventDefault(); kbPatch(row, {is_dismissed: true}); return; }
  if (code === 'KeyR') { e.preventDefault(); kbPatch(row, {is_for_retraining: true}); return; }
  if (code === 'KeyV') {
    // Просмотрено: «видел, ок как есть» — уходит из очереди разбора. Повторное V снимает.
    e.preventDefault();
    const s = _lastSessionsList.find(x => x.dir_name === row.dataset.dir);
    // 🔥 2026-07-31: МЕСТНОЕ время. toISOString() отдавал UTC — отметки уезжали
    // на 3 часа назад относительно start_time и заметок.
    const _p = n => String(n).padStart(2, '0');
    const _d = new Date();
    const _local = _d.getFullYear() + '-' + _p(_d.getMonth()+1) + '-' + _p(_d.getDate())
                 + 'T' + _p(_d.getHours()) + ':' + _p(_d.getMinutes()) + ':' + _p(_d.getSeconds());
    const val = (s && s.reviewed_at) ? null : _local;
    kbPatch(row, {reviewed_at: val});
    return;
  }
  if (code === 'KeyE') {
    e.preventDefault();
    const eb = row.querySelector('.edit-btn');
    if (eb) eb.click();
    return;
  }
  if (code === 'KeyN') {
    e.preventDefault();
    const nb = row.querySelector('.neg-btn');
    if (nb) nb.click();
    return;
  }
});

// ============================================================
// Operator merge / edit handlers
// ============================================================

function updateMergeToolbar() {
  const tb = document.getElementById('mergeToolbar');
  const cnt = document.getElementById('mergeCount');
  if (_selectedSessions.size >= 1) {
    tb.style.display = 'flex';
    cnt.textContent = String(_selectedSessions.size);
  } else {
    tb.style.display = 'none';
  }
}

function clearSelection() {
  _selectedSessions.clear();
  document.querySelectorAll('.session-checkbox').forEach(cb => { cb.checked = false; });
  updateMergeToolbar();
}

async function readMergeResponse(response) {
  const text = await response.text();
  let data;
  try { data = JSON.parse(text); } catch (_) { data = null; }
  if (!response.ok) {
    throw new Error((data && data.error) || ('Ошибка сервера HTTP ' + response.status + '. Выделение сохранено.'));
  }
  if (!data || data.ok !== true) {
    throw new Error((data && data.error) || 'Сервер не подтвердил объединение. Выделение сохранено.');
  }
  return data;
}

function mergeSelected(kind = null) {
  if (_selectedSessions.size < 2) {
    showAlert('Выберите минимум 2 сессии для объединения', 'warn');
    return;
  }
  // Группируем по box, объединять можно только в пределах одного бокса
  const byBox = {};
  for (const key of _selectedSessions) {
    const idx = key.indexOf(':');
    const box = key.slice(0, idx);
    const dir = key.slice(idx + 1);
    (byBox[box] = byBox[box] || []).push(dir);
  }
  if (Object.keys(byBox).length > 1) {
    showAlert('Нельзя объединять сессии из разных боксов', 'warn');
    return;
  }
  const box = Object.keys(byBox)[0];
  const dirs = byBox[box].slice().sort();      // самая ранняя по времени = main
  const main = dirs[0];
  fetch('/api/sessions/merge', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({box: parseInt(box, 10), dirs: dirs, main: main, merge_kind: kind})
  }).then(readMergeResponse).then(data => {
    if (data.error) { showAlert('Ошибка: ' + data.error, 'error'); return; }
    showAlert(kind === 'return_visit' ? 'Одна машина: заезды сохранены в общей карточке' : 'Объединено: главная ' + parseTime(main), 'info');
    clearSelection();
    loadSessions();
  }).catch(err => { showAlert(err.message || String(err), 'error'); });
}

function unmergeSession(dirName) {
  fetch('/api/sessions/unmerge', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({dir_name: dirName})
  }).then(r => r.json()).then(data => {
    if (data.ok) { showAlert('Группа разъединена', 'info'); loadSessions(); }
    else { showAlert('Не было группы', 'warn'); }
  });
}

function openEditModal(box, dir) {
  const session = _lastSessionsList.find(s => s.box == box && s.dir_name === dir);
  if (!session) {
    showAlert('Не нашёл сессию ' + dir, 'error');
    return;
  }
  _editTarget = session;

  // Миниатюра
  const thumb = document.getElementById('editThumb');
  if (session.has_thumbnail) {
    thumb.src = '/media/box' + session.box + '/' + encodeURIComponent(session.dir_name) + '/thumbnail.jpg';
    thumb.style.display = 'block';
  } else {
    thumb.style.display = 'none';
  }

  // Метаданные сессии (время, длительность, класс, мойка/нет)
  const cls = session.vehicle_class || '?';
  const clsLabel = CLASS_LABELS[cls] || cls;
  const wasWashed = (session.washing_sec || 0) > 30;
  const startTime = parseTime(session.start);
  const meta = document.getElementById('editMeta');
  meta.innerHTML =
    '<div class="edit-meta-row"><span class="label">Время:</span><b>' + escapeHtml(startTime) + '</b> · бокс ' + escapeHtml(String(session.box)) + '</div>' +
    '<div class="edit-meta-row"><span class="label">Длительность:</span>' + escapeHtml(fmtDur(sessionDuration(session))) + '</div>' +
    '<div class="edit-meta-row"><span class="label">Класс:</span>' + escapeHtml(clsLabel) +
      (wasWashed ? ' · <span style="color:#16a34a">мойка зафиксирована</span>'
                 : ' · <span style="color:#f59700">активной мойки не было</span>') + '</div>';

  // Что показала камера (исходный OCR)
  const original = document.getElementById('editOriginal');
  if (session.plate_number) {
    original.classList.remove('empty');
    const conf = session.plate_confidence || 0;
    const confPct = Math.round(conf * 100);
    original.innerHTML = '🤖 Камера прочитала: <b>' + escapeHtml(session.plate_number) +
      '</b> · уверенность ' + confPct + '%';
  } else {
    original.classList.add('empty');
    original.textContent = '🤖 Камера не смогла прочитать номер';
  }

  // Заполнить поля редактирования (если уже что-то было сохранено)
  document.getElementById('editPlate').value = session.corrected_plate || '';
  document.getElementById('editPlate').placeholder = session.plate_number
    ? 'Если правильно — оставь пустым. Если ошибка — впиши верный номер'
    : 'Впиши номер если знаешь';
  document.getElementById('editNote').value = session.note || '';
  document.getElementById('editNote').placeholder = wasWashed
    ? 'Например: фура с краской, особый клиент, нужна доп. услуга...'
    : 'Например: машина просто стояла, водитель ушёл, мойки не было';
  document.getElementById('editForRetraining').checked = !!session.is_for_retraining;
  document.getElementById('editDismissed').checked = !!session.is_dismissed;
  // Подсказка для dismissed по умолчанию если мойки не было
  if (!wasWashed && !session.is_dismissed && !session.corrected_plate && !session.note) {
    document.getElementById('editDismissed').checked = false;  // не выставляем сами, но подскажем визуально
  }

  document.getElementById('editModal').classList.add('show');
}

function closeEditModal() {
  document.getElementById('editModal').classList.remove('show');
  _editTarget = null;
}

function saveEdit() {
  if (!_editTarget) return;
  const payload = {
    corrected_plate: document.getElementById('editPlate').value.trim() || null,
    note: document.getElementById('editNote').value.trim() || null,
    is_for_retraining: document.getElementById('editForRetraining').checked,
    is_dismissed: document.getElementById('editDismissed').checked,
  };
  fetch('/api/session/' + _editTarget.box + '/' + encodeURIComponent(_editTarget.dir_name), {
    method: 'PATCH',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload)
  }).then(r => r.json()).then(data => {
    if (data.ok) {
      showAlert('Сохранено', 'info');
      closeEditModal();
      loadSessions();
    } else {
      showAlert('Ошибка: ' + (data.error || 'unknown'), 'error');
    }
  }).catch(err => { showAlert('Сеть: ' + err, 'error'); });
}

// ============================================================
// Stats
// ============================================================
function fmtRevenue(val) {
  if (!val || val <= 0) return '—';
  if (val >= 1000) return '~' + Math.round(val / 1000) + ' ' + '000 ₽';
  return '~' + Math.round(val) + ' ₽';
}

function loadStats() {
  fetch('/api/stats' + shiftParam())
    .then(r => r.json())
    .then(st => {
      document.getElementById('statTotal').textContent = st.total || 0;
      document.getElementById('statAvg').textContent = fmtDur(st.avg_duration);
      const rev = st.estimated_revenue || 0;
      document.getElementById('statRevenue').textContent = fmtRevenue(rev);
      // Breakdown by class
      const bc = st.by_class || {};
      const parts = [];
      if (bc.truck) parts.push(bc.truck.count + ' груз');
      if (bc.car) parts.push(bc.car.count + ' легк');
      if (bc.bus) parts.push(bc.bus.count + ' авт');
      if (st.fragment_count != null) parts.push(st.fragment_count + ' фрагм.');
      if (st.groups_available === false) parts.push('группы не проверены');
      if (st.incomplete_scan) parts.push('обход неполный');
      document.getElementById('statBreakdown').textContent = parts.join(' / ');
      document.getElementById('statBreakdown').title = st.scanned_at ? 'Снимок: ' + new Date(st.scanned_at).toLocaleString('ru-RU') : '';
    })
    .catch(err => console.error('Stats error:', err));
}

// GPU: see loadGpuEnhanced below

// ============================================================
// Polling status as fallback
// ============================================================
function pollStatus() {
  fetch('/api/status')
    .then(r => r.json())
    .then(status => {
      if (status['1']) updateBox(1, status['1']);
    })
    .catch(err => console.error('Status error:', err));
}

// 🔥 2026-07-30: баннер «данные не пишутся». Процессы могут быть живы,
// а записей нет — как в провал 16.06→29.07. Проверяем раз в 10 минут.
const FRESHNESS_ALERT_HOURS = 24;
function checkFreshness() {
  fetch('/api/freshness')
    .then(r => r.json())
    .then(f => {
      let banner = document.getElementById('freshnessBanner');
      const stale = f.age_hours !== null && f.age_hours > FRESHNESS_ALERT_HOURS;
      if (stale) {
        const days = (f.age_hours / 24).toFixed(1);
        const text = '⚠ Записи не появляются: последняя сессия ' +
          (f.latest_session || '—') + ' (' + days + ' дн назад). ' +
          'Процессы могут быть живы, но детекция/камеры не работают — проверь СТАРТ.bat и RTSP.';
        if (!banner) {
          banner = document.createElement('div');
          banner.id = 'freshnessBanner';
          banner.className = 'freshness-banner';
          document.body.prepend(banner);
        }
        banner.textContent = text;
      } else if (banner) {
        banner.remove();
      }
    })
    .catch(() => {});
}
checkFreshness();
setInterval(checkFreshness, 10 * 60 * 1000);

// ============================================================
// Tabs
// ============================================================
function switchTab(tab) {
  document.querySelectorAll('.segment-btn').forEach(b => b.classList.remove('active'));
  document.querySelectorAll('.tab-content').forEach(c => c.classList.remove('active'));
  document.getElementById('tab-' + tab).classList.add('active');
  const segBtn = document.querySelector('.segment-btn[onclick*="' + tab + '"]');
  if (segBtn) segBtn.classList.add('active');
  if (tab === 'week') { loadWeekly(); loadInventory(1); }
  if (tab === 'manage') loadServices();
}

// ============================================================
// Alerts (toast notifications)
// ============================================================
let lastAlertState = {};

function showAlert(msg, type, duration) {
  type = type || 'info';
  duration = duration || 6000;
  const container = document.getElementById('alertContainer');
  const el = document.createElement('div');
  el.className = 'alert-toast alert-' + type;
  const now = new Date();
  const timeStr = String(now.getHours()).padStart(2,'0') + ':' +
                  String(now.getMinutes()).padStart(2,'0') + ':' +
                  String(now.getSeconds()).padStart(2,'0');
  el.innerHTML = '<div class="alert-time">' + timeStr + '</div>' +
                 '<div class="alert-msg">' + msg + '</div>';
  container.prepend(el);
  // Макс 5 алертов
  while (container.children.length > 5) {
    container.removeChild(container.lastChild);
  }
  if (duration > 0) {
    setTimeout(function() {
      el.style.opacity = '0';
      el.style.transition = 'opacity 0.3s';
      setTimeout(function() { el.remove(); }, 300);
    }, duration);
  }
}

function checkAlerts(evt) {
  // Алерт на смену состояния
  if (evt.type === 'state_change') {
    const box = evt.box || 1;
    const from = (evt.from || '').toLowerCase();
    const to = (evt.to || '').toLowerCase();
    const key = 'box' + box;

    if (to === 'entering' && lastAlertState[key] !== 'entering') {
      showAlert('Бокс ' + box + ': заезд машины', 'info');
    } else if (to === 'occupied' && from === 'entering') {
      showAlert('Бокс ' + box + ': машина в боксе', 'success');
    } else if (to === 'exiting') {
      showAlert('Бокс ' + box + ': выезд', 'warn');
    } else if (to === 'idle' && from === 'exiting') {
      showAlert('Бокс ' + box + ': сессия завершена', 'success');
    }
    lastAlertState[key] = to;
  }
}

let lastGpuAlertLevel = 'ok';  // ok, warm, hot
function checkGpuAlerts(g) {
  if (g.temp == null) return;
  let level = 'ok';
  if (g.temp >= 83) level = 'hot';
  else if (g.temp >= 75) level = 'warm';

  if (level !== lastGpuAlertLevel) {
    if (level === 'hot') {
      showAlert('GPU перегрев: ' + g.temp + ' C! Троттлинг!', 'error', 15000);
    } else if (level === 'warm') {
      showAlert('GPU нагрев: ' + g.temp + ' C', 'warn', 10000);
    } else if (lastGpuAlertLevel !== 'ok') {
      showAlert('GPU остыл: ' + g.temp + ' C', 'success', 5000);
    }
    lastGpuAlertLevel = level;
  }
}

// ============================================================
// Charts (Chart.js)
// ============================================================
let hourlyChartInstance = null;
let weeklyChartInstance = null;

function loadHourlyChart() {
  fetch('/api/stats/hourly' + shiftParam())
    .then(function(r) { return r.json(); })
    .then(function(data) {
      const hours = [];
      const counts = [];
      const durations = [];
      var hourList;
      if (currentShift === 'night') {
        hourList = [20,21,22,23,0,1,2,3,4,5,6,7];
      } else {
        hourList = [8,9,10,11,12,13,14,15,16,17,18,19];
      }
      hourList.forEach(function(h) {
        hours.push(String(h).padStart(2, '0') + ':00');
        const d = data[String(h)] || {count: 0, duration: 0};
        counts.push(d.count);
        durations.push(Math.round(d.duration / 60));
      });
      const ctx = document.getElementById('hourlyChart');
      if (hourlyChartInstance) hourlyChartInstance.destroy();
      hourlyChartInstance = new Chart(ctx, {
        type: 'bar',
        data: {
          labels: hours,
          datasets: [
            {
              label: 'Карточек / групп',
              data: counts,
              backgroundColor: 'rgba(48,209,88,0.6)',
              borderRadius: 6,
              yAxisID: 'y'
            },
            {
              label: 'Время (мин)',
              data: durations,
              type: 'line',
              borderColor: 'rgba(10,132,255,0.9)',
              backgroundColor: 'rgba(10,132,255,0.08)',
              fill: true,
              tension: 0.4,
              pointRadius: 3,
              pointBackgroundColor: 'rgba(10,132,255,1)',
              yAxisID: 'y1'
            }
          ]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          interaction: { mode: 'index', intersect: false },
          plugins: {
            legend: { labels: { color: '#8e8e93', font: { size: 11 } } }
          },
          scales: {
            x: { ticks: { color: '#8e8e93', font: { size: 10 } }, grid: { color: 'rgba(255,255,255,0.06)' } },
            y: {
              position: 'left',
              ticks: { color: '#30d158', stepSize: 1 },
              grid: { color: 'rgba(255,255,255,0.06)' },
              title: { display: true, text: 'Карточек / групп', color: '#30d158' }
            },
            y1: {
              position: 'right',
              ticks: { color: '#0a84ff' },
              grid: { drawOnChartArea: false },
              title: { display: true, text: 'Минут', color: '#0a84ff' }
            }
          }
        }
      });
    })
    .catch(function(err) { console.error('Hourly chart error:', err); });
}

function loadWeeklyChart() {
  fetch('/api/sessions/week')
    .then(function(r) { return r.json(); })
    .then(function(data) {
      const labels = [];
      const trucks = [];
      const cars = [];
      const buses = [];
      data.forEach(function(d) {
        labels.push(d.date.slice(5) + ' ' + d.weekday);
        trucks.push((d.by_class || {}).truck || 0);
        cars.push((d.by_class || {}).car || 0);
        buses.push((d.by_class || {}).bus || 0);
      });
      const ctx = document.getElementById('weeklyChart');
      if (weeklyChartInstance) weeklyChartInstance.destroy();
      weeklyChartInstance = new Chart(ctx, {
        type: 'bar',
        data: {
          labels: labels,
          datasets: [
            {
              label: 'Грузовики',
              data: trucks,
              backgroundColor: 'rgba(48,209,88,0.6)',
              borderRadius: 6
            },
            {
              label: 'Легковые',
              data: cars,
              backgroundColor: 'rgba(10,132,255,0.6)',
              borderRadius: 6
            },
            {
              label: 'Автобусы',
              data: buses,
              backgroundColor: 'rgba(255,159,10,0.6)',
              borderRadius: 6
            }
          ]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: { labels: { color: '#8e8e93', font: { size: 11 } } }
          },
          scales: {
            x: { stacked: true, ticks: { color: '#8e8e93', font: { size: 10 } }, grid: { color: 'rgba(255,255,255,0.06)' } },
            y: { stacked: true, ticks: { color: '#8e8e93', stepSize: 1 }, grid: { color: 'rgba(255,255,255,0.06)' } }
          }
        }
      });
    })
    .catch(function(err) { console.error('Weekly chart error:', err); });
}

// ============================================================
// Weekly sessions table
// ============================================================
// 🔥 2026-05-24: drill-down weekly-table → /recent?date=...&shift=...
// 🔥 2026-05-25 КРИТИЧНЫЙ FIX: переход с inline onclick="location.href='...'" на
// event delegation через data-shift атрибуты. Раньше Python triple-string съел \'
// (escape) → JS получал ''' (двойная одиночная кавычка) → SyntaxError на 867
// строке → ВЕСЬ скрипт главной не выполнялся → главная страница не работала.
let _weeklyDelegationAttached = false;
function loadWeekly() {
  fetch('/api/sessions/week')
    .then(function(r) { return r.json(); })
    .then(function(data) {
      const tbody = document.getElementById('weeklyBody');
      const today = new Date().toISOString().slice(0, 10);
      const warnings = [];
      if (data.some(d => !d.groups_available)) warnings.push('База групп недоступна: количество карточек может быть завышено.');
      if (data.some(d => d.incomplete_scan)) warnings.push('Обход папок неполный: проверьте ошибки и пропущенные ссылки в каталоге ниже.');
      if (data.some(d => d.orphan_count)) warnings.push('Есть части с недоступной основной записью группы. Они учтены отдельно; переход по такой дате откроет каталог ниже.');
      document.getElementById('weeklyWarning').textContent = warnings.join(' ');
      tbody.innerHTML = data.reverse().map(function(d) {
        const isToday = d.date === today;
        const bc = d.by_class || {};
        return '<tr class="' + (isToday ? 'today-row' : '') + ' clickable-row" data-date="' + d.date + '" data-orphans="' + (d.orphan_count || 0) + '" style="cursor:pointer;">' +
          '<td data-shift="all" title="Все сессии за этот день">' + d.date + (isToday ? ' <b>(сегодня)</b>' : '') + '</td>' +
          '<td data-shift="all">' + d.weekday + '</td>' +
          '<td data-shift="all" title="Все сессии за этот день"><b>' + d.count + '</b></td>' +
          '<td data-shift="day" title="Дневная смена 8-20"><u>' + (d.day_count || 0) + '</u></td>' +
          '<td data-shift="all" title="00–08 и 20–24 этой даты; открыть весь календарный день">' + (d.night_count || 0) + '</td>' +
          '<td data-shift="all">' + (d.fragment_count || 0) + '</td>' +
          '<td title="Все физические папки; просмотр в каталоге ниже">' + (d.physical_folder_count || 0) + '</td>' +
          '<td data-shift="all">' + (bc.truck || 0) + '</td>' +
          '<td data-shift="all">' + (bc.car || 0) + '</td>' +
          '<td data-shift="all">' + (bc.bus || 0) + '</td>' +
          '<td data-shift="all">' + fmtDur(d.avg_duration) + '</td>' +
          '</tr>';
      }).join('');
      // Event delegation — один раз, потом переиспользуется
      if (!_weeklyDelegationAttached) {
        tbody.addEventListener('click', function(e) {
          const td = e.target.closest('td[data-shift]');
          if (!td) return;
          const tr = td.closest('tr.clickable-row');
          if (!tr || !tr.dataset.date) return;
          if (Number(tr.dataset.orphans)) {
            document.getElementById('archiveBox').value = '0';
            document.getElementById('archiveFrom').value = tr.dataset.date;
            document.getElementById('archiveTo').value = tr.dataset.date;
            document.getElementById('archiveQuery').value = '';
            document.getElementById('archiveKind').value = 'session';
            document.getElementById('archiveStatus').value = 'all';
            loadInventory(1);
            document.getElementById('archiveTitle').scrollIntoView({behavior:'smooth'});
            return;
          }
          location.href = '/recent?date=' + tr.dataset.date + '&shift=' + td.dataset.shift;
        });
        _weeklyDelegationAttached = true;
      }
    })
    .catch(function(err) { document.getElementById('weeklyWarning').textContent = 'Не удалось загрузить недельную сводку: ' + err; });
}

// ============================================================
// Enhanced SSE with alerts
// ============================================================
function connectSSEEnhanced() {
  evtSource = new EventSource('/api/events');
  evtSource.onmessage = function(e) {
    try {
      const evt = JSON.parse(e.data);
      if (evt.type === 'status' && evt.data) {
        updateBox(evt.box, evt.data);
      } else if (evt.type === 'state_change') {
        updateBox(evt.box, {state: evt.to, recording_active: true});
        checkAlerts(evt);
      } else if (evt.type === 'session_end') {
        loadSessions();
        loadStats();
        loadHourlyChart();
        showAlert('Сессия #' + (evt.num || '?') + ' завершена', 'success');
      }
    } catch(err) { console.error('SSE parse error:', err); }
  };
  evtSource.onerror = function() {
    console.log('SSE error, reconnecting...');
  };
}

// ============================================================
// Enhanced GPU loader with alerts
// ============================================================
function loadGpuEnhanced() {
  fetch('/api/gpu')
    .then(r => r.json())
    .then(g => {
      const dot = document.getElementById('healthDot');
      if (g.error) {
        dot.className = 'health-dot';
        dot.title = 'GPU: N/A';
        return;
      }
      // Health dot color
      const tc = tempClass(g.temp);
      if (tc === 'temp-critical' || tc === 'temp-hot') {
        dot.className = 'health-dot error';
      } else if (tc === 'temp-warm') {
        dot.className = 'health-dot warning';
      } else {
        dot.className = 'health-dot';
      }
      dot.title = 'GPU: ' + (g.temp != null ? g.temp + '°C' : 'N/A');

      // Panel
      const tempEl = document.getElementById('gpuTemp');
      tempEl.textContent = g.temp != null ? g.temp + '°C' : '—';
      tempEl.className = 'gpu-val ' + tc;

      document.getElementById('gpuUtil').textContent = g.gpu_util != null ? g.gpu_util + '%' : '—';
      document.getElementById('gpuVram').textContent = g.vram_used != null && g.vram_total != null
        ? g.vram_used + '/' + g.vram_total + ' MB' : '—';
      document.getElementById('gpuPower').textContent = g.power_draw != null ? g.power_draw.toFixed(0) + 'W' : '—';
      document.getElementById('gpuFan').textContent = g.fan_speed != null ? g.fan_speed + '%' : '—';
      document.getElementById('gpuClock').textContent = g.clock_current != null ? g.clock_current + ' MHz' : '—';

      // Alerts
      checkGpuAlerts(g);
    })
    .catch(err => console.error('GPU error:', err));
}

// ============================================================
// Services management
// ============================================================
function loadServices() {
  fetch('/api/services')
    .then(function(r) { return r.json(); })
    .then(function(services) {
      const el = document.getElementById('servicesList');
      if (!services.length) {
        el.innerHTML = '<div style="text-align:center;color:var(--text2);padding:20px">Нет сервисов в launch.json</div>';
        return;
      }
      el.innerHTML = services.map(function(s) {
        const running = s.running;
        const statusCls = running ? 'on' : '';
        const cardCls = running ? 'running' : '';
        const pidText = s.pid ? 'PID ' + s.pid : '';
        const portText = s.port ? ':' + s.port : '';
        const argsText = s.args.join(' ');
        var descHtml = s.description ? '<div class="service-desc">' + s.description + '</div>' : '';
        // Подсказки для кнопок
        var stopTip = 'Остановить ' + s.name + '. Процесс будет завершён.';
        var startTip = 'Запустить ' + s.name + ' в фоне.';
        if (s.name.toLowerCase().indexOf('record') >= 0) {
          stopTip = 'Остановить запись. Новые машины НЕ будут записываться!';
          startTip = 'Начать запись машин в боксе. Видео будет сохраняться автоматически.';
        } else if (s.name.toLowerCase().indexOf('dashboard') >= 0) {
          stopTip = 'Остановить дашборд. Эта страница перестанет работать!';
          startTip = 'Запустить веб-панель мониторинга на порту ' + (s.port || 8050) + '.';
        } else if (s.name.toLowerCase().indexOf('gpu') >= 0) {
          stopTip = 'Выключить мониторинг GPU. Температура не будет отслеживаться.';
          startTip = 'Включить мониторинг температуры и нагрузки видеокарты.';
        }
        return '<div class="service-card ' + cardCls + '" data-name="' + s.name + '">' +
          '<div class="service-info">' +
            '<div class="service-name">' +
              '<span class="service-status ' + statusCls + '"></span>' +
              s.name +
              (running ? ' <span class="service-pid">' + pidText + '</span>' : '') +
            '</div>' +
            descHtml +
            '<div class="service-meta">' +
              '<code>' + s.executable.split('\\\\').pop().split('/').pop() + ' ' + argsText + '</code>' +
              (s.port ? ' &mdash; порт <b>' + s.port + '</b>' : '') +
            '</div>' +
          '</div>' +
          '<div class="service-actions">' +
            (running
              ? '<button class="btn btn-stop" title="' + stopTip + '" data-svc="' + s.name + '" onclick="stopService(this.dataset.svc)">⏹ Стоп</button>' +
                (s.port ? ' <a href="http://localhost' + portText + '" target="_blank" class="btn" style="background:var(--blue);color:#fff;text-decoration:none" title="Открыть в новой вкладке">↗ Открыть</a>' : '')
              : '<button class="btn btn-start" title="' + startTip + '" data-svc="' + s.name + '" onclick="startService(this.dataset.svc)">▶ Запуск</button>'
            ) +
          '</div>' +
        '</div>';
      }).join('');
    })
    .catch(function(err) {
      console.error('Services error:', err);
      document.getElementById('servicesList').innerHTML =
        '<div style="color:var(--accent);padding:10px">Ошибка загрузки: ' + err + '</div>';
    });
}

function startService(name) {
  const btn = event.target;
  btn.disabled = true;
  btn.textContent = '...';
  fetch('/api/services/start/' + encodeURIComponent(name), { method: 'POST' })
    .then(function(r) { return r.json(); })
    .then(function(data) {
      if (data.error) {
        showAlert('Ошибка запуска ' + name + ': ' + data.error, 'error');
      } else if (data.status === 'already_running') {
        showAlert(name + ' уже запущен (PID ' + data.pid + ')', 'warn');
      } else {
        showAlert(name + ' запущен (PID ' + data.pid + ')', 'success');
      }
      setTimeout(loadServices, 1000);
    })
    .catch(function(err) {
      showAlert('Ошибка: ' + err, 'error');
      btn.disabled = false;
      btn.textContent = 'Запуск';
    });
}

function stopService(name) {
  const btn = event.target;
  btn.disabled = true;
  btn.textContent = '...';
  fetch('/api/services/stop/' + encodeURIComponent(name), { method: 'POST' })
    .then(function(r) { return r.json(); })
    .then(function(data) {
      if (data.error) {
        showAlert('Ошибка остановки ' + name + ': ' + data.error, 'error');
      } else {
        showAlert(name + ' остановлен', 'success');
      }
      setTimeout(loadServices, 1500);
    })
    .catch(function(err) {
      showAlert('Ошибка: ' + err, 'error');
      btn.disabled = false;
      btn.textContent = 'Стоп';
    });
}

// ============================================================
// Init
// ============================================================
function init() {
  try {
    // Auto-select current shift
    switchShift(currentShift);
    switchCam('front');
    connectSSEEnhanced();
    pollStatus();
    loadGpuEnhanced();
    loadWeeklyChart();
  } catch(e) { console.error('Init error:', e); }

  setInterval(pollStatus, 5000);
  setInterval(loadSessions, 30000);
  setInterval(loadStats, 30000);
  setInterval(loadGpuEnhanced, 10000);
  setInterval(loadHourlyChart, 60000);
  setInterval(loadWeeklyChart, 300000);
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init);
} else {
  init();
}
</script>
</body>
</html>"""


# ============================================================
# /recent — история за последний час с превью кадров
# ============================================================
RECENT_PAGE = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Автомойка — Последний час</title>
<style>
:root {
  --bg: #0f0f14;
  --bg2: #16161e;
  --bg3: #1c1c28;
  --text: #f5f5f7;
  --text2: #8e8e93;
  --accent: #ff453a;
  --green: #30d158;
  --yellow: #ffd60a;
  --blue: #0a84ff;
  --orange: #ff9f0a;
  --gray: #48484a;
  --card: #1c1c24;
  --card-hover: #26262e;
  --border: rgba(255,255,255,0.08);
  --shadow: 0 2px 16px rgba(0,0,0,0.25);
  --radius: 16px;
  --radius-sm: 12px;
}
* { margin:0; padding:0; box-sizing:border-box; }
body {
  font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Display', 'Segoe UI', system-ui, sans-serif;
  background: var(--bg);
  color: var(--text);
  min-height: 100vh;
  -webkit-font-smoothing: antialiased;
}
.header {
  background: var(--bg2);
  padding: 16px 24px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  border-bottom: 1px solid var(--border);
  position: sticky; top: 0; z-index: 10;
}
.header h1 { font-size: 1.2em; font-weight: 700; letter-spacing: -0.02em; }
.header-right { display: flex; align-items: center; gap: 16px; font-size: 0.85em; color: var(--text2); }
.header a { color: var(--blue); text-decoration: none; }
.header a:hover { text-decoration: underline; }
.container { max-width: 1280px; margin: 0 auto; padding: 24px; }

.controls {
  display: flex;
  gap: 12px;
  margin-bottom: 20px;
  align-items: center;
  flex-wrap: wrap;
}
.controls label {
  color: var(--text2);
  font-size: 0.9em;
}
.controls select, .controls input {
  background: var(--card);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 8px 12px;
  font-size: 0.95em;
  outline: none;
}
.controls input:focus, .controls select:focus { border-color: var(--blue); }
.controls .stats {
  margin-left: auto;
  color: var(--text2);
  font-size: 0.85em;
}
.controls .refresh-info {
  color: var(--text2);
  font-size: 0.8em;
}
.controls .refresh-info .pulse {
  display: inline-block;
  width: 8px; height: 8px;
  background: var(--green);
  border-radius: 50%;
  margin-right: 6px;
  animation: pulseDot 2s ease-in-out infinite;
}
@keyframes pulseDot {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.3; }
}

.grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 16px;
}
.card {
  background: var(--card);
  border-radius: var(--radius);
  border: 1px solid var(--border);
  overflow: hidden;
  transition: transform 0.15s, box-shadow 0.15s;
  display: flex;
  flex-direction: column;
}
.card:hover {
  transform: translateY(-2px);
  box-shadow: 0 6px 24px rgba(0,0,0,0.3);
}
.card-thumb {
  width: 100%;
  aspect-ratio: 16/9;
  background: var(--bg3);
  object-fit: cover;
  display: block;
}
.card-thumb-placeholder {
  width: 100%;
  aspect-ratio: 16/9;
  background: var(--bg3);
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--gray);
  font-size: 0.9em;
}
.card-body { padding: 12px 14px; flex: 1; }
.card-plate-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
}
.card-plate-crop {
  height: 32px;
  border-radius: 4px;
  background: var(--bg3);
  flex-shrink: 0;
}
.card-plate-text {
  font-size: 1.1em;
  font-weight: 700;
  letter-spacing: 0.5px;
  font-family: 'SF Mono', 'Consolas', monospace;
}
.card-plate-text.unknown { color: var(--text2); font-style: italic; font-weight: 400; }
.card-meta {
  display: flex;
  justify-content: space-between;
  align-items: center;
  color: var(--text2);
  font-size: 0.85em;
}
.card-meta .left { display: flex; gap: 8px; align-items: center; }
.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 8px;
  font-size: 0.75em;
  font-weight: 600;
  background: var(--bg3);
  color: var(--text);
}
.badge.box-1 { background: rgba(10,132,255,0.15); color: var(--blue); }
.badge.box-2 { background: rgba(255,159,10,0.15); color: var(--orange); }
.badge.ok { background: rgba(48,209,88,0.15); color: var(--green); }
.badge.fail { background: rgba(255,69,58,0.15); color: var(--accent); }
.badge.pending { background: rgba(255,214,10,0.15); color: var(--yellow); }
.badge.skipped { background: rgba(255,159,10,0.15); color: var(--orange); border: 1px dashed rgba(255,159,10,0.4); cursor: help; }
.badge.dismissed { background: rgba(72,72,74,0.3); color: var(--text2); }

.empty {
  text-align: center;
  padding: 60px 20px;
  color: var(--text2);
}
.empty .icon { font-size: 3em; margin-bottom: 12px; opacity: 0.5; }

.loading {
  text-align: center;
  padding: 40px;
  color: var(--text2);
}

/* === Select checkbox (top-LEFT) === */
.card { position: relative; }
.card-checkbox {
  position: absolute;
  top: 8px; left: 8px;
  width: 24px; height: 24px;
  background: rgba(0,0,0,0.55);
  border: 1.5px solid rgba(255,255,255,0.5);
  border-radius: 6px;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 14px;
  color: transparent;
  z-index: 3;
  transition: all 0.15s;
}
.card-checkbox::after {
  content: 'выбрать';
  position: absolute;
  left: 30px;
  background: rgba(0,0,0,0.8);
  color: white;
  font-size: 10px;
  padding: 2px 6px;
  border-radius: 4px;
  white-space: nowrap;
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.15s;
}
.card-checkbox:hover { background: rgba(10,132,255,0.4); border-color: var(--blue); }
.card-checkbox:hover::after { opacity: 1; }
.card.selected { outline: 2px solid var(--blue); outline-offset: -1px; }
.card.selected .card-checkbox {
  background: var(--blue);
  border-color: var(--blue);
  color: white;
}

/* === Quick-actions hover overlay (поверх thumbnail, bottom-right) === */
.card-actions {
  position: absolute;
  bottom: 8px; right: 8px;
  display: flex;
  gap: 4px;
  z-index: 2;
  opacity: 0;
  transform: translateY(6px);
  transition: opacity 0.2s, transform 0.2s;
}
.card-media { position: relative; }
.card:hover .card-actions, .card-actions:focus-within { opacity: 1; transform: translateY(0); }
@media (hover: none) {
  /* Touch-устройства: иконки всегда видны (нет hover) */
  .card-actions { opacity: 0.9; transform: none; }
}
.card-action-btn {
  width: 34px; height: 34px;
  border-radius: 8px;
  background: rgba(0,0,0,0.75);
  border: 1px solid rgba(255,255,255,0.15);
  color: white;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 15px;
  transition: background 0.15s, transform 0.1s;
  padding: 0;
}
.card-action-btn:hover { background: rgba(10,132,255,0.85); transform: scale(1.05); }
.card-action-btn[data-act="diagnose"]:hover { background: rgba(147,51,234,0.9); }
.card-action-btn[data-act="folder"]:hover { background: rgba(96,165,250,0.85); }
.card-action-btn[data-act="edit"]:hover { background: rgba(48,209,88,0.85); }
.card-action-tooltip {
  position: absolute;
  bottom: 100%; right: 0;
  background: rgba(0,0,0,0.9);
  color: white;
  font-size: 11px;
  padding: 4px 8px;
  border-radius: 4px;
  margin-bottom: 6px;
  white-space: nowrap;
  pointer-events: none;
  opacity: 0;
  transition: opacity 0.15s;
}
.card-action-btn:hover .card-action-tooltip { opacity: 1; }
.card.merged-child { opacity: 0.7; }
.card.merge-main { outline: 2px solid var(--green); outline-offset: -1px; }
.badge.merge-main { background: rgba(48,209,88,0.15); color: var(--green); }
.badge.merge-child { background: rgba(72,72,74,0.5); color: var(--text2); }
.badge.for-review { background: rgba(255,159,10,0.2); color: var(--orange); border: 1px solid rgba(255,159,10,0.4); }
.badge.for-retraining { background: rgba(10,132,255,0.15); color: var(--blue); }
.card.for-review-card { outline: 2px solid rgba(255,159,10,0.5); }

/* Floating action bar */
.action-bar {
  position: fixed;
  bottom: 24px; left: 50%;
  transform: translateX(-50%);
  background: var(--bg2);
  border: 1px solid var(--border);
  box-shadow: 0 8px 32px rgba(0,0,0,0.5);
  padding: 12px 18px;
  border-radius: 14px;
  display: none;
  align-items: center;
  gap: 12px;
  z-index: 50;
}
.action-bar.visible { display: flex; }
.action-bar .count {
  color: var(--text);
  font-weight: 600;
}
.action-bar button {
  background: var(--blue);
  color: white;
  border: none;
  padding: 8px 16px;
  border-radius: 8px;
  cursor: pointer;
  font-weight: 600;
  font-size: 0.9em;
}
.action-bar button:disabled { opacity: 0.4; cursor: not-allowed; }
.action-bar button.secondary { background: var(--gray); }

/* Modal */
.modal-overlay {
  position: fixed;
  inset: 0;
  background: rgba(0,0,0,0.7);
  display: none;
  align-items: center;
  justify-content: center;
  z-index: 100;
  padding: 20px;
}
.modal-overlay.visible { display: flex; }
.modal-box {
  background: var(--bg2);
  border-radius: var(--radius);
  padding: 24px;
  max-width: 540px;
  width: 100%;
  max-height: 90vh;
  overflow-y: auto;
  border: 1px solid var(--border);
  box-shadow: 0 16px 64px rgba(0,0,0,0.6);
}
.modal-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 18px;
}
.modal-header h2 { font-size: 1.1em; font-weight: 700; }
.modal-close {
  background: none; border: none;
  color: var(--text2);
  font-size: 1.5em; cursor: pointer;
  line-height: 1;
}
.modal-preview {
  display: flex;
  gap: 12px;
  margin-bottom: 18px;
  align-items: center;
}
.modal-preview img {
  max-width: 50%;
  border-radius: 8px;
  background: var(--bg3);
}
.modal-preview .info { font-size: 0.85em; color: var(--text2); }
.modal-preview .info b { color: var(--text); }
.field { margin-bottom: 14px; }
.field label {
  display: block;
  font-size: 0.85em;
  color: var(--text2);
  margin-bottom: 6px;
}
.field input[type=text], .field textarea {
  width: 100%;
  background: var(--card);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px 10px;
  font-size: 0.95em;
  outline: none;
  font-family: inherit;
}
.field input[type=text]:focus, .field textarea:focus { border-color: var(--blue); }
.field textarea { resize: vertical; min-height: 60px; }
.field-checkbox { display: flex; align-items: center; gap: 8px; cursor: pointer; padding: 6px 0; }
.field-checkbox input { width: 18px; height: 18px; cursor: pointer; accent-color: var(--blue); }
.field-checkbox label { color: var(--text); font-size: 0.95em; cursor: pointer; margin: 0; }
.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  margin-top: 18px;
}
.btn {
  padding: 8px 18px;
  border-radius: 8px;
  border: none;
  cursor: pointer;
  font-weight: 600;
  font-size: 0.9em;
}
.btn-primary { background: var(--blue); color: white; }
.btn-danger { background: var(--accent); color: white; }
.btn-secondary { background: var(--gray); color: var(--text); }
.btn-ghost { background: transparent; color: var(--text2); }
</style>
</head>
<body>

<div class="header">
  <h1>🕐 Последний час</h1>
  <div class="header-right">
    <a href="/">← Главная</a>
    <a href="/review-fragments">Короткие записи</a>
  </div>
</div>

<div class="container">
  <div class="controls">
    <label id="lbl-window">Окно:
      <select id="window">
        <option value="60">Последний час</option>
        <option value="180">Последние 3 часа</option>
        <option value="360">Последние 6 часов</option>
        <option value="720">Последние 12 часов</option>
        <option value="1440">Последние 24 часа</option>
      </select>
    </label>
    <label id="lbl-date" style="display:none;">Дата:
      <input type="date" id="datePicker" style="width:150px;">
    </label>
    <label id="lbl-shift" style="display:none;">Смена:
      <select id="shiftFilter">
        <option value="all">Все сутки</option>
        <option value="day">День 8-20</option>
        <option value="night">Ночь 20-8</option>
      </select>
    </label>
    <label>Бокс:
      <select id="boxFilter">
        <option value="all">Все</option>
        <option value="1">Бокс 1</option>
        <option value="2">Бокс 2</option>
      </select>
    </label>
    <label>Номер:
      <input type="text" id="plateFilter" placeholder="A123 · ±1 опечатка" title="Работает в любой раскладке. Полный номер найдётся даже с одной опечаткой" maxlength="20" style="width:140px; text-transform: uppercase;">
    </label>
    <button id="modeToggle" style="background:var(--card); color:var(--text); border:1px solid var(--border); border-radius:var(--radius-sm); padding:8px 14px; cursor:pointer; font-size:0.9em;">📅 Режим суток</button>
    <div class="stats" id="stats">—</div>
    <div class="refresh-info"><span class="pulse"></span>авто-обновление 30с</div>
  </div>

  <div id="grid" class="grid"></div>
  <div id="empty" class="empty" style="display:none;">
    <div class="icon">🚗</div>
    <div>За выбранный период машин не найдено</div>
  </div>
  <div id="loading" class="loading">Загрузка…</div>
</div>

<!-- Floating action bar (виден когда >=1 карточка выбрана) -->
<div id="actionBar" class="action-bar">
  <div class="count" id="actionCount">Выбрано: 0</div>
  <button id="actionMerge" disabled>🔗 Объединить</button>
  <button id="actionBulkRetrain" style="background:var(--blue);">📚 На переобучение</button>
  <button id="actionBulkReview" style="background:var(--orange);">⚠ Помечу для разбора</button>
  <button id="actionCancel" class="secondary">Отмена</button>
</div>

<!-- Modal: Редактировать сессию -->
<div id="editModal" class="modal-overlay" data-mode="edit">
  <div class="modal-box" onclick="event.stopPropagation()">
    <div class="modal-header">
      <h2 id="editTitle">Сессия</h2>
      <button class="modal-close" onclick="closeModal()">×</button>
    </div>
    <div class="modal-preview">
      <img id="editThumb" alt="превью" style="display:none;">
      <div class="info">
        <div><b id="editDirName"></b></div>
        <div id="editTimeBox" style="margin-top:4px;"></div>
        <div id="editGroupInfo" style="margin-top:4px; color:var(--green);"></div>
      </div>
    </div>
    <div class="field">
      <label>Исправленный номер (приоритет над OCR)</label>
      <input type="text" id="editPlate" placeholder="оставить пустым = использовать OCR" maxlength="20" style="text-transform:uppercase;">
      <div style="font-size:0.8em; color:var(--text2); margin-top:4px;">OCR: <span id="editPlateOcr">—</span></div>
      <div id="editPlateCandidates" style="font-size:0.78em; color:var(--orange); margin-top:4px; font-family:monospace; display:none;"></div>
    </div>
    <div class="field">
      <label>Заметка <span id="editNoteHint" style="color:var(--text2); font-weight:normal; font-size:0.8em;"></span></label>
      <textarea id="editNote" rows="2" placeholder="Например: 'клиент Иванов', 'жалоба', 'грязная машина'"></textarea>
    </div>
    <div class="field-checkbox" style="background:rgba(255,159,10,0.08); border:1px solid rgba(255,159,10,0.25); border-radius:8px; padding:8px 10px;">
      <input type="checkbox" id="editReview">
      <label for="editReview">
        ⚠ <b>Помечу для разбора</b> — Claude посмотрит почему странная сессия
        <span style="display:block; font-size:0.8em; color:var(--text2); font-weight:normal; margin-top:2px;">
          опиши в заметке: «отсечена», «поздно сохранена», «грузовик закрыл», «плохое освещение»
        </span>
      </label>
    </div>
    <div class="field-checkbox">
      <input type="checkbox" id="editDismissed">
      <label for="editDismissed">Не оформлять (заехала-уехала, не клиент)</label>
    </div>
    <div class="field-checkbox">
      <input type="checkbox" id="editRetraining">
      <label for="editRetraining" title="Только отметка отбора: отправка в разметку, датасет и обучение не выполняется автоматически">📚 Пометить для разбора и отбора кадров
        <span id="editRetrainReason" style="display:block; font-size:0.8em; color:var(--text2); font-weight:normal; margin-top:2px;"></span>
      </label>
    </div>
    <div style="background:rgba(10,132,255,0.05); border-left:3px solid var(--blue); padding:8px 12px; border-radius:6px; color:var(--text2); font-size:0.8em; margin-top:10px;">
      💡 Видео / папка / разбор разрыва — кнопки на самой карточке (наведи мышь на превью)
    </div>
    <div class="modal-actions" style="flex-wrap:wrap;">
      <button id="editRunOcr" class="btn" style="display:none; background:var(--orange); color:white;" title="Запустить OCR прямо сейчас">▶ Запустить OCR</button>
      <button id="editUnmerge" class="btn btn-danger" style="display:none;">Разъединить группу</button>
      <button class="btn btn-ghost" onclick="closeModal()">Отмена</button>
      <button class="btn btn-primary" id="editSave">Сохранить</button>
    </div>
  </div>
</div>

<!-- Modal: Видео-плеер -->
<div id="videoModal" class="modal-overlay">
  <div class="modal-box" style="max-width:900px;" onclick="event.stopPropagation()">
    <div class="modal-header">
      <h2 id="videoTitle">Видео сессии</h2>
      <button class="modal-close" onclick="closeVideoModal()">×</button>
    </div>
    <div style="display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-bottom:10px;">
      <button class="btn btn-secondary" id="vidBtnGrid" data-cam="grid" style="font-size:0.85em;">Сетка (обе)</button>
      <button class="btn btn-secondary" id="vidBtnFront" data-cam="front" style="font-size:0.85em;">Въезд</button>
      <button class="btn btn-secondary" id="vidBtnRear" data-cam="rear" style="font-size:0.85em;">Выезд</button>
      <div style="flex:1;"></div>
      <a id="vidDownload" class="btn" style="background:#374151; color:white; text-decoration:none; font-size:0.85em;" download>⬇ Скачать</a>
    </div>
    <video id="videoPlayer" controls style="width:100%; background:black; border-radius:8px; max-height:65vh;"></video>
    <div class="modal-actions">
      <button class="btn btn-ghost" onclick="closeVideoModal()">Закрыть</button>
    </div>
  </div>
</div>

<!-- Modal: Diagnose merge group (анализ разрыва) -->
<div id="diagnoseModal" class="modal-overlay">
  <div class="modal-box" style="max-width:800px;" onclick="event.stopPropagation()">
    <div class="modal-header">
      <h2>🔍 Анализ разрыва группы</h2>
      <button class="modal-close" onclick="closeDiagnoseModal()">×</button>
    </div>
    <div id="diagnoseContent">
      <div style="text-align:center; padding:40px; color:var(--text2);">Загрузка…</div>
    </div>
    <div class="modal-actions">
      <button class="btn btn-ghost" onclick="closeDiagnoseModal()">Закрыть</button>
    </div>
  </div>
</div>

<!-- Modal: Объединение сессий — выбор главной -->
<div id="mergeModal" class="modal-overlay">
  <div class="modal-box" onclick="event.stopPropagation()">
    <div class="modal-header">
      <h2>Связать записи одной машины</h2>
      <button class="modal-close" onclick="closeMergeModal()">×</button>
    </div>
    <div style="color:var(--text2); font-size:0.9em; margin-bottom:14px;">
      Выберите главную сессию (например с лучшим распознанным номером). Остальные станут её дочерними.
    </div>
    <label>Что произошло: <select id="mergeKind"><option value="">Разрыв одной непрерывной записи</option><option value="return_visit">Повторный заезд той же машины — считать один раз</option></select></label>
    <div id="mergeOptions"></div>
    <div style="margin-top:14px; padding:10px 12px; background:rgba(10,132,255,0.06); border-radius:8px; border-left:3px solid var(--blue); color:var(--text2); font-size:0.85em;">
      Все видео сохраняются. Повторный заезд считается одной машиной, время между заездами не прибавляется.
      Для него главной станет самая ранняя запись. Разрыв непрерывной записи отправляется на разбор детекции;
      повторный заезд сам по себе не требует переобучения.
    </div>
    <div class="modal-actions">
      <button class="btn btn-ghost" onclick="closeMergeModal()">Отмена</button>
      <button class="btn btn-primary" id="mergeConfirm">Объединить</button>
    </div>
  </div>
</div>

<script>
const REFRESH_MS = 30000;

const $window = document.getElementById('window');
const $datePicker = document.getElementById('datePicker');
const $shiftFilter = document.getElementById('shiftFilter');
const $boxFilter = document.getElementById('boxFilter');
const $plateFilter = document.getElementById('plateFilter');
const $modeToggle = document.getElementById('modeToggle');
const $lblWindow = document.getElementById('lbl-window');
const $lblDate = document.getElementById('lbl-date');
const $lblShift = document.getElementById('lbl-shift');
const $h1 = document.querySelector('.header h1');
const $grid = document.getElementById('grid');
const $empty = document.getElementById('empty');
const $loading = document.getElementById('loading');
const $stats = document.getElementById('stats');

let _lastData = [];
let _mode = 'recent';  // 'recent' (последние N мин) или 'day' (конкретные сутки)

function todayIso() {
  const d = new Date();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  return d.getFullYear() + '-' + m + '-' + dd;
}

function applyMode() {
  if (_mode === 'day') {
    $lblWindow.style.display = 'none';
    $lblDate.style.display = '';
    $lblShift.style.display = '';
    $modeToggle.textContent = '🕐 Режим окна';
    const dateVal = $datePicker.value || todayIso();
    const shiftVal = $shiftFilter.value || 'all';
    const shiftLabel = {all: 'все сутки', day: 'день 8-20', night: 'ночь 20-8'}[shiftVal] || 'все';
    $h1.textContent = '📅 ' + dateVal + ' · ' + shiftLabel;
  } else {
    $lblWindow.style.display = '';
    $lblDate.style.display = 'none';
    $lblShift.style.display = 'none';
    $modeToggle.textContent = '📅 Режим суток';
    $h1.textContent = '🕐 Последний час';
  }
}

function timeAgo(isoStr) {
  if (!isoStr) return '—';
  const t = new Date(isoStr).getTime();
  const now = Date.now();
  const diff = Math.max(0, Math.floor((now - t) / 1000));
  if (diff < 60) return diff + ' сек назад';
  if (diff < 3600) return Math.floor(diff / 60) + ' мин назад';
  if (diff < 86400) return Math.floor(diff / 3600) + ' ч назад';
  return Math.floor(diff / 86400) + ' д назад';
}

function fmtTime(isoStr) {
  if (!isoStr) return '—';
  const d = new Date(isoStr);
  return d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' });
}

function ocrStatus(s) {
  if (s.is_dismissed) return { cls: 'dismissed', text: 'отклонена' };
  if (s.plate_number && s.plate_number.trim()) return { cls: 'ok', text: '✓ номер' };
  if (s.ocr_done) return { cls: 'fail', text: '✗ не распознан' };
  // ocr_done=false → ждёт OCR. Различаем «свежий» (норма, OCR в работе)
  // и «застрял» (старее 15 мин — bridge не подберёт, нужно вручную)
  const endTs = s.end_iso ? new Date(s.end_iso).getTime() : Date.now();
  const ageMin = (Date.now() - endTs) / 60000;
  if (ageMin > 15) return { cls: 'skipped', text: '❓ OCR пропущен' };
  return { cls: 'pending', text: '⏳ в очереди' };
}

function renderCards(sessions) {
  $grid.innerHTML = '';
  if (sessions.length === 0) {
    $empty.style.display = 'block';
    $loading.style.display = 'none';
    return;
  }
  $empty.style.display = 'none';
  $loading.style.display = 'none';

  // Подсчёт детей для main сессий (чтобы на main показать "🔗 N в группе")
  const childrenByMain = {};
  for (const s of sessions) {
    if (s.merged_into) {
      childrenByMain[s.merged_into] = (childrenByMain[s.merged_into] || 0) + 1;
    }
  }

  const frag = document.createDocumentFragment();
  for (const s of sessions) {
    const card = document.createElement('div');
    card.className = 'card';
    card.dataset.dirName = s.dir_name;
    card.dataset.box = s.box;
    if (s.merged_into) card.classList.add('merged-child');
    if (childrenByMain[s.dir_name]) card.classList.add('merge-main');
    if (_selected.has(s.dir_name)) card.classList.add('selected');

    // Чекбокс для multi-select (правый верх)
    const check = document.createElement('div');
    check.className = 'card-checkbox';
    check.textContent = '✓';
    check.title = 'Выбрать для объединения';
    check.addEventListener('click', (e) => {
      e.stopPropagation();
      toggleSelect(s.dir_name, s.box, card);
    });
    card.appendChild(check);

    const mediaBase = '/media/box' + s.box + '/' + encodeURIComponent(s.dir_name);
    // Thumbnail — кликабельный → открывает video modal (не edit!)
    let thumbEl;
    if (s.has_thumbnail) {
      thumbEl = document.createElement('img');
      thumbEl.className = 'card-thumb';
      thumbEl.loading = 'lazy';
      thumbEl.src = mediaBase + '/thumbnail.jpg';
      thumbEl.alt = 'превью';
    } else {
      thumbEl = document.createElement('div');
      thumbEl.className = 'card-thumb-placeholder';
      thumbEl.textContent = 'нет превью';
    }
    thumbEl.style.cursor = 'pointer';
    thumbEl.title = 'Клик — посмотреть видео';
    thumbEl.addEventListener('click', (e) => { e.stopPropagation(); openVideoModalFor(s); });
    // 🔥 2026-10-01: превью + панель иконок в одном контейнере с position:relative.
    // Раньше панель позиционировалась от всей карточки и садилась на нижний текст
    // (закрывала «14 мин (всего)»), а не на картинку.
    const media = document.createElement('div');
    media.className = 'card-media';
    media.appendChild(thumbEl);
    card.appendChild(media);

    // 🔥 Quick actions overlay (поверх thumbnail, bottom-right). На hover видно.
    const actions = document.createElement('div');
    actions.className = 'card-actions';

    const actionBtn = (icon, act, tooltip) => {
      const b = document.createElement('button');
      b.className = 'card-action-btn';
      b.dataset.act = act;
      b.type = 'button';
      b.innerHTML = icon + '<span class="card-action-tooltip">' + tooltip + '</span>';
      b.addEventListener('click', (e) => { e.stopPropagation(); handleQuickAction(act, s); });
      return b;
    };
    actions.appendChild(actionBtn('▶️', 'video', 'Видео'));
    actions.appendChild(actionBtn('📁', 'folder', 'Папка'));
    if (s.is_main && s.aggregated_count > 1) {
      actions.appendChild(actionBtn('🔍', 'diagnose', 'Разобрать разрыв'));
    }
    actions.appendChild(actionBtn('✎', 'edit', 'Редактировать'));
    media.appendChild(actions);

    const body = document.createElement('div');
    body.className = 'card-body';

    const plateRow = document.createElement('div');
    plateRow.className = 'card-plate-row';
    const plate = s.corrected_plate || s.plate_number;
    if (plate) {
      const cropImg = document.createElement('img');
      cropImg.className = 'card-plate-crop';
      cropImg.src = mediaBase + '/plate_crop.jpg';
      cropImg.alt = '';
      cropImg.onerror = () => { cropImg.style.display = 'none'; };
      plateRow.appendChild(cropImg);
    }

    const plateText = document.createElement('div');
    plateText.className = 'card-plate-text' + (plate ? '' : ' unknown');
    plateText.textContent = plate || '— не распознан';
    if (s.corrected_plate) plateText.title = 'Исправлено оператором (OCR: ' + (s.plate_number || '—') + ')';
    plateRow.appendChild(plateText);
    body.appendChild(plateRow);

    // 🔥 OCR-кандидаты (когда plate_number пуст, но что-то OCR прочитал)
    if (!plate && Array.isArray(s.plate_invalid_candidates) && s.plate_invalid_candidates.length > 0) {
      const candDiv = document.createElement('div');
      candDiv.style.cssText = 'font-size:0.78em; color:var(--orange); margin-bottom:6px; font-family:monospace;';
      const top = s.plate_invalid_candidates.slice(0, 2).map(c => c.text + '×' + c.votes).join('  ');
      candDiv.textContent = 'OCR прочитал: ' + top;
      candDiv.title = 'OCR прочитал эти варианты, но они не валидный российский формат';
      body.appendChild(candDiv);
    }

    // Note hint (если есть заметка)
    if (s.note) {
      const noteDiv = document.createElement('div');
      noteDiv.style.cssText = 'font-size:0.82em; color:var(--text2); margin-bottom:6px; font-style:italic;';
      noteDiv.textContent = '✎ ' + s.note;
      body.appendChild(noteDiv);
    }

    const meta = document.createElement('div');
    meta.className = 'card-meta';
    const left = document.createElement('div');
    left.className = 'left';
    const boxBadge = document.createElement('span');
    boxBadge.className = 'badge box-' + s.box;
    boxBadge.textContent = 'Бокс ' + s.box;
    left.appendChild(boxBadge);

    const status = ocrStatus(s);
    const statusBadge = document.createElement('span');
    statusBadge.className = 'badge ' + status.cls;
    statusBadge.textContent = status.text;
    if (status.cls === 'skipped') {
      statusBadge.title = 'OCR не запущен — bridge подбирает только сегодняшние сессии. ' +
                          'Открой карточку и нажми «▶ Запустить OCR».';
    } else if (status.cls === 'pending') {
      statusBadge.title = 'OCR в очереди — должен запуститься через 15-60 секунд';
    }
    left.appendChild(statusBadge);

    // 🔥 2026-05-25: aggregated_count из endpoint в grouped-режиме (одна
    // карточка = вся группа). Раньше показывали main + children отдельно.
    if (s.is_main && s.aggregated_count > 1) {
      const groupBadge = document.createElement('span');
      groupBadge.className = 'badge merge-main';
      groupBadge.textContent = s.merge_kind === 'return_visit' ? '1 машина · ' + s.aggregated_count + ' заезда' : '🔗 ' + s.aggregated_count + ' сессий';
      const totalMin = Math.round(s.aggregated_duration_sec / 60);
      groupBadge.title = s.merge_kind === 'return_visit' ? 'Повторный заезд. Все видео сохранены; время между заездами исключено.' :
        'Группа из ' + s.aggregated_count + ' разорванных сессий. Суммарно: ' + totalMin + ' мин.';
      left.appendChild(groupBadge);
    } else if (childrenByMain[s.dir_name]) {
      // fallback для grouped=0 режима — backward-compat
      const groupBadge = document.createElement('span');
      groupBadge.className = 'badge merge-main';
      groupBadge.textContent = '🔗 ' + (childrenByMain[s.dir_name] + 1);
      groupBadge.title = 'Главная в группе из ' + (childrenByMain[s.dir_name] + 1) + ' сессий';
      left.appendChild(groupBadge);
    } else if (s.merged_into) {
      const childBadge = document.createElement('span');
      childBadge.className = 'badge merge-child';
      childBadge.textContent = '↳ в группе';
      childBadge.title = 'Объединена с ' + s.merged_into;
      left.appendChild(childBadge);
    }
    // 🔥 Помечу для разбора (Claude)
    if (s.is_for_review) {
      const reviewBadge = document.createElement('span');
      reviewBadge.className = 'badge for-review';
      reviewBadge.textContent = '⚠ для разбора';
      reviewBadge.title = 'Оператор пометил для разбора. Заметка: ' + (s.note || 'нет');
      left.appendChild(reviewBadge);
    }
    // 📚 Для переобучения (с причиной)
    if (s.is_for_retraining) {
      const retrainBadge = document.createElement('span');
      retrainBadge.className = 'badge for-retraining';
      const reasonLabels = {
        'merge_split': 'merge (YOLO разорвал)',
        'ocr_wrong': 'OCR ошибся',
        'manual': 'вручную',
      };
      const reasonShort = {
        'merge_split': ' merge',
        'ocr_wrong': ' OCR',
        'manual': '',
      };
      const reason = s.retrain_reason || 'manual';
      retrainBadge.textContent = '📚' + (reasonShort[reason] || '');
      retrainBadge.title = 'В датасет для переобучения · причина: ' + (reasonLabels[reason] || reason);
      left.appendChild(retrainBadge);
    }
    meta.appendChild(left);

    const right = document.createElement('div');
    right.title = fmtTime(s.end_iso);
    // Для main-группы — показываем суммарную длительность вместо relative time
    if (s.is_main && s.aggregated_count > 1) {
      const totalMin = Math.round(s.aggregated_duration_sec / 60);
      right.textContent = totalMin + ' мин (всего)';
      right.title = 'Сумма по всем ' + s.aggregated_count + ' сессий группы. ' +
                    'Конец: ' + fmtTime(s.end_iso);
    } else {
      right.textContent = timeAgo(s.end_iso);
    }
    meta.appendChild(right);
    body.appendChild(meta);

    // 🔥 2026-05-25 архитектура: body НЕ кликабельный (раньше был — путало).
    // Теперь явные действия: thumbnail = видео, hover-overlay = quick actions,
    // ✎ в overlay = edit modal. Один клик = одно действие.
    card.appendChild(body);
    frag.appendChild(card);
  }
  $grid.appendChild(frag);
}

// ============================================================
// Selection + Merge
// ============================================================
const _selected = new Map(); // dir_name -> {dir_name, box}
const $actionBar = document.getElementById('actionBar');
const $actionCount = document.getElementById('actionCount');
const $actionMerge = document.getElementById('actionMerge');
const $actionCancel = document.getElementById('actionCancel');

function toggleSelect(dirName, box, cardEl) {
  if (_selected.has(dirName)) {
    _selected.delete(dirName);
    cardEl.classList.remove('selected');
  } else {
    _selected.set(dirName, {dir_name: dirName, box: parseInt(box, 10)});
    cardEl.classList.add('selected');
  }
  updateActionBar();
}

function clearSelection() {
  _selected.clear();
  document.querySelectorAll('.card.selected').forEach(c => c.classList.remove('selected'));
  updateActionBar();
}

function updateActionBar() {
  const n = _selected.size;
  if (n === 0) {
    $actionBar.classList.remove('visible');
    return;
  }
  $actionBar.classList.add('visible');
  $actionCount.textContent = 'Выбрано: ' + n;
  // Merge доступен если >=2 в одном боксе
  const boxes = new Set([..._selected.values()].map(v => v.box));
  $actionMerge.disabled = n < 2 || boxes.size !== 1;
  $actionMerge.title = boxes.size !== 1 ? 'Можно объединять только сессии одного бокса' :
                       n < 2 ? 'Выберите минимум 2 сессии' : '';
}

$actionCancel.addEventListener('click', clearSelection);
$actionMerge.addEventListener('click', openMergeModal);

// Bulk-action: «📚 На переобучение» для всех выбранных
const $actionBulkRetrain = document.getElementById('actionBulkRetrain');
const $actionBulkReview = document.getElementById('actionBulkReview');

async function bulkPatch(field, value, confirmMsg) {
  if (_selected.size === 0) return;
  if (confirmMsg && !confirm(confirmMsg)) return;
  const items = [..._selected.values()];
  $actionBulkRetrain.disabled = true;
  $actionBulkReview.disabled = true;
  try {
    const results = await Promise.all(items.map(item =>
      fetch('/api/session/' + item.box + '/' + encodeURIComponent(item.dir_name), {
        method: 'PATCH',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({[field]: value}),
      }).then(r => r.ok)
    ));
    const failed = results.filter(ok => !ok).length;
    if (failed > 0) {
      showToast('⚠ ' + failed + ' из ' + items.length + ' не сохранились', 'error', 5000);
    } else {
      showToast('✓ ' + items.length + ' сессий обновлено', 'success', 3000);
    }
    clearSelection();
    await loadRecent();
  } catch (e) {
    showToast('⚠ Ошибка: ' + e.message, 'error', 5000);
  } finally {
    $actionBulkRetrain.disabled = false;
    $actionBulkReview.disabled = false;
  }
}

$actionBulkRetrain.addEventListener('click', () => {
  bulkPatch('is_for_retraining', true, 'Пометить ' + _selected.size + ' сессий для разбора и переобучения? Это только отбор; отправка в разметку и обучение не автоматическая.');
});

$actionBulkReview.addEventListener('click', () => {
  // Для review нужна заметка — спросим через prompt
  const note = prompt('Опиши почему ' + _selected.size + ' сессий нужно разобрать (например: «отсечены», «поздно сохранены», «плохое освещение»)');
  if (!note || !note.trim()) return;
  // Применяем 2 поля сразу: is_for_review + note
  (async () => {
    const items = [..._selected.values()];
    $actionBulkReview.disabled = true;
    try {
      const results = await Promise.all(items.map(item =>
        fetch('/api/session/' + item.box + '/' + encodeURIComponent(item.dir_name), {
          method: 'PATCH',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({is_for_review: true, note: note.trim()}),
        }).then(r => r.ok)
      ));
      const failed = results.filter(ok => !ok).length;
      if (failed > 0) alert(failed + ' из ' + items.length + ' не сохранились');
      clearSelection();
      await loadRecent();
    } catch (e) {
      alert('Ошибка: ' + e.message);
    } finally {
      $actionBulkReview.disabled = false;
    }
  })();
});

// ============================================================
// Edit modal
// ============================================================
const $editModal = document.getElementById('editModal');
const $editTitle = document.getElementById('editTitle');
const $editDirName = document.getElementById('editDirName');
const $editTimeBox = document.getElementById('editTimeBox');
const $editGroupInfo = document.getElementById('editGroupInfo');
const $editThumb = document.getElementById('editThumb');
const $editPlate = document.getElementById('editPlate');
const $editPlateOcr = document.getElementById('editPlateOcr');
const $editNote = document.getElementById('editNote');
const $editNoteHint = document.getElementById('editNoteHint');
const $editReview = document.getElementById('editReview');
const $editDismissed = document.getElementById('editDismissed');
const $editRetraining = document.getElementById('editRetraining');
const $editSave = document.getElementById('editSave');
const $editUnmerge = document.getElementById('editUnmerge');
let _editingSession = null;

// При чекании «Помечу для разбора» — обновить placeholder заметки на подсказку
$editReview.addEventListener('change', () => {
  if ($editReview.checked) {
    $editNote.placeholder = 'Опиши почему странная сессия: отсечена / поздно сохранена / плохое освещение / грузовик закрыл задний номер';
    $editNoteHint.textContent = '— обязательно для разбора';
    $editNote.focus();
  } else {
    $editNote.placeholder = "Например: 'клиент Иванов', 'жалоба', 'грязная машина'";
    $editNoteHint.textContent = '';
  }
});

function openEditModal(s) {
  _editingSession = s;
  $editTitle.textContent = 'Сессия Бокс ' + s.box;
  $editDirName.textContent = s.dir_name;
  $editTimeBox.textContent = fmtTime(s.start_iso) + ' — ' + fmtTime(s.end_iso) + ' · ' + Math.round((s.duration_sec || 0) / 60) + ' мин';
  if (s.merged_into) {
    $editGroupInfo.innerHTML = '↳ объединена с ' + s.merged_into +
      ' · <span style="color:var(--text2); font-size:0.85em;">кнопка «🔍 Разобрать разрыв» на главной карточке группы</span>';
    $editUnmerge.style.display = '';
  } else if (s.is_main && s.aggregated_count > 1) {
    $editGroupInfo.textContent = '🔗 главная в группе из ' + s.aggregated_count + ' сессий (' +
                                  Math.round(s.aggregated_duration_sec / 60) + ' мин суммарно)';
    $editUnmerge.style.display = '';
  } else {
    const mainGroupChildren = _lastData.filter(x => x.merged_into === s.dir_name);
    if (mainGroupChildren.length > 0) {
      $editGroupInfo.textContent = '🔗 главная в группе из ' + (mainGroupChildren.length + 1) + ' сессий';
      $editUnmerge.style.display = '';
    } else {
      $editGroupInfo.textContent = '';
      $editUnmerge.style.display = 'none';
    }
  }
  if (s.has_thumbnail) {
    $editThumb.src = '/media/box' + s.box + '/' + encodeURIComponent(s.dir_name) + '/thumbnail.jpg';
    $editThumb.style.display = '';
  } else {
    $editThumb.style.display = 'none';
  }
  $editPlate.value = s.corrected_plate || '';
  $editPlateOcr.textContent = s.plate_number || '— не распознан';
  // 🔥 Показать OCR-кандидатов если есть (для дебага оператором)
  const candEl = document.getElementById('editPlateCandidates');
  if (Array.isArray(s.plate_invalid_candidates) && s.plate_invalid_candidates.length > 0) {
    // 🔥 2026-07-30: кандидаты кликабельны — подставляются в поле номера.
    // Валидные по формату отмечены зелёным: их отбросил фильтр, а не формат.
    // Строим через DOM, а не склейкой HTML — в этом шаблоне нет escapeHtml.
    const RE = /^[АВЕКМНОРСТУХ]\d{3}[АВЕКМНОРСТУХ]{2}\d{2,3}$/;
    candEl.textContent = '';
    const lbl = document.createElement('span');
    lbl.style.color = 'var(--text2)';
    lbl.textContent = 'OCR пытался: ';
    candEl.appendChild(lbl);
    s.plate_invalid_candidates.forEach(c => {
      const ok = RE.test(c.text);
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.title = (ok ? 'Проходит формат номера. ' : 'Не проходит формат. ') + 'Клик — подставить в поле';
      btn.style.cssText = 'cursor:pointer;font-family:inherit;font-size:1em;margin-right:6px;'
                        + 'padding:2px 7px;border-radius:5px;'
                        + (ok ? 'color:#4ade80;border:1px solid rgba(74,222,128,.45);'
                              + 'background:rgba(74,222,128,.10);font-weight:600;'
                              : 'color:var(--text2);border:1px solid rgba(148,163,184,.3);background:transparent;');
      btn.textContent = (ok ? '✓ ' : '') + c.text;
      const votes = document.createElement('span');
      votes.style.cssText = 'opacity:.6;margin-left:4px';
      votes.textContent = '×' + c.votes;
      btn.appendChild(votes);
      btn.addEventListener('click', () => {
        $editPlate.value = c.text;
        $editPlate.focus();
      });
      candEl.appendChild(btn);
    });
  } else if (s.plate_rejected_reason) {
    candEl.textContent = 'OCR отклонил: ' + s.plate_rejected_reason;
    candEl.style.display = '';
  } else {
    candEl.style.display = 'none';
  }
  $editNote.value = s.note || '';
  $editDismissed.checked = !!s.is_dismissed;
  $editRetraining.checked = !!s.is_for_retraining;
  $editReview.checked = !!s.is_for_review;
  // Кнопка «▶ Запустить OCR» — показываем если OCR ещё не прогонялся ИЛИ
  // нет распознанного номера (можно перезапустить вручную)
  const $btnOcr = document.getElementById('editRunOcr');
  $btnOcr.disabled = false;
  $btnOcr.style.background = 'var(--orange)';
  if (!s.ocr_done || (!s.plate_number && !s.corrected_plate)) {
    $btnOcr.style.display = '';
    $btnOcr.textContent = s.ocr_done ? '▶ Перезапустить OCR' : '▶ Запустить OCR';
  } else {
    $btnOcr.style.display = 'none';
  }
  // Snapshot формы для detect-dirty в кнопке OCR
  _editInitialSnapshot = snapshotEdit();
  // Показать причину retrain (откуда флаг)
  const reasonLabels = {
    'merge_split': '🔗 авто — оператор объединил группу (YOLO разорвал)',
    'ocr_wrong': '✏ авто — оператор исправил номер (OCR ошибся)',
    'manual': '👆 вручную через эту галочку',
  };
  const retrainReasonEl = document.getElementById('editRetrainReason');
  if (s.is_for_retraining && s.retrain_reason) {
    retrainReasonEl.textContent = 'причина: ' + (reasonLabels[s.retrain_reason] || s.retrain_reason);
  } else {
    retrainReasonEl.textContent = '';
  }
  // Триггерим change для обновления подсказки
  $editReview.dispatchEvent(new Event('change'));
  $editModal.classList.add('visible');
}

function closeModal() {
  $editModal.classList.remove('visible');
  _editingSession = null;
  _editInitialSnapshot = null;
}

$editModal.addEventListener('click', (e) => {
  if (e.target === $editModal) closeModal();
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    // 🔥 2026-10-01: раньше Esc не закрывал окна разбора и видео (видео ещё и играло дальше)
    closeModal();
    closeMergeModal();
    closeDiagnoseModal();
    closeVideoModal();
  }
});

$editSave.addEventListener('click', async () => {
  if (!_editingSession) return;
  const s = _editingSession;
  // Валидация: «Для разбора» требует заметку (иначе непонятно зачем)
  if ($editReview.checked && !$editNote.value.trim()) {
    alert('Опиши в заметке почему странная сессия (например: «отсечена», «поздно сохранена»)');
    $editNote.focus();
    return;
  }
  const body = {
    corrected_plate: $editPlate.value.trim().toUpperCase() || null,
    note: $editNote.value.trim() || null,
    is_dismissed: $editDismissed.checked,
    is_for_retraining: $editRetraining.checked,
    is_for_review: $editReview.checked,
  };
  $editSave.disabled = true;
  $editSave.textContent = 'Сохранение…';
  try {
    const r = await fetch('/api/session/' + s.box + '/' + encodeURIComponent(s.dir_name), {
      method: 'PATCH',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    closeModal();
    await loadRecent();
  } catch (e) {
    alert('Ошибка сохранения: ' + e.message);
  } finally {
    $editSave.disabled = false;
    $editSave.textContent = 'Сохранить';
  }
});

// 🔥 «▶ Запустить OCR» вручную — с защитой формы + polling + timeout
//
// Что делаем при клике:
// 1. Если форма редактировалась (plate/note/checkboxes !== initial) — сначала
//    предложить сохранить (чтобы не потерять changes при reload).
// 2. POST с AbortController timeout=10s.
// 3. После started — НЕ закрываем modal. Поллим /api/ocr/status каждые 3с.
// 4. Когда done → обновляем поля modal новым plate + reload данных под капотом.
// 5. Кнопка остаётся видимой как индикатор прогресса.

let _editInitialSnapshot = null;  // снимок формы при открытии modal, для detect-changes

function snapshotEdit() {
  return JSON.stringify({
    plate: $editPlate.value || '',
    note: $editNote.value || '',
    dismissed: $editDismissed.checked,
    retrain: $editRetraining.checked,
    review: $editReview.checked,
  });
}

function formIsDirty() {
  return _editInitialSnapshot !== null && _editInitialSnapshot !== snapshotEdit();
}

async function fetchWithTimeout(url, opts, timeoutMs) {
  const ctrl = new AbortController();
  const tid = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    return await fetch(url, {...opts, signal: ctrl.signal});
  } finally {
    clearTimeout(tid);
  }
}

async function pollOcrStatus(box, dirName, btn) {
  const url = '/api/ocr/status/' + box + '/' + encodeURIComponent(dirName);
  const startTs = Date.now();
  const TIMEOUT_MS = 5 * 60 * 1000; // 5 минут на OCR
  while (Date.now() - startTs < TIMEOUT_MS) {
    await new Promise(r => setTimeout(r, 3000));
    try {
      const r = await fetchWithTimeout(url, {}, 5000);
      if (!r.ok) continue;
      const data = await r.json();
      if (data.done) {
        // Готово — обновим UI
        const plate = data.plate_number;
        if (plate) {
          btn.textContent = '✓ Распознан: ' + plate;
          btn.style.background = 'var(--green)';
        } else {
          btn.textContent = '✗ OCR завершён, номер не найден';
          btn.style.background = 'var(--gray)';
        }
        // Подгрузить актуальные данные сессии в фоне (не закрывая modal)
        await loadRecent();
        // Обновить поля modal новым plate
        const updated = _lastData.find(x => x.dir_name === dirName);
        if (updated) {
          _editingSession = updated;
          $editPlateOcr.textContent = updated.plate_number || '— не распознан';
        }
        return;
      } else {
        const elapsed = Math.round((Date.now() - startTs) / 1000);
        btn.textContent = '⏳ OCR идёт… (' + elapsed + 'с)';
      }
    } catch (e) {
      // network blip — продолжаем
    }
  }
  btn.textContent = '⚠ OCR не завершился за 5 мин';
}

document.getElementById('editRunOcr').addEventListener('click', async () => {
  if (!_editingSession) return;
  const s = _editingSession;
  const btn = document.getElementById('editRunOcr');

  // Защита от потери изменений в форме
  if (formIsDirty()) {
    const choice = confirm('Форма редактировалась — сохранить изменения перед запуском OCR? OK = сохранить и запустить, Cancel = отменить запуск');
    if (!choice) return;
    // Сохраняем форму первым делом
    btn.disabled = true;
    btn.textContent = 'Сохранение формы…';
    try {
      const body = {
        corrected_plate: $editPlate.value.trim().toUpperCase() || null,
        note: $editNote.value.trim() || null,
        is_dismissed: $editDismissed.checked,
        is_for_retraining: $editRetraining.checked,
        is_for_review: $editReview.checked,
      };
      await fetchWithTimeout('/api/session/' + s.box + '/' + encodeURIComponent(s.dir_name), {
        method: 'PATCH',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body),
      }, 10000);
      _editInitialSnapshot = snapshotEdit();  // обновили — теперь не dirty
    } catch (e) {
      alert('Не удалось сохранить форму: ' + e.message);
      btn.disabled = false;
      btn.textContent = '▶ Запустить OCR';
      return;
    }
  }

  btn.disabled = true;
  const origText = btn.textContent;
  btn.textContent = 'Запуск…';
  try {
    const r = await fetchWithTimeout('/api/ocr/' + s.box + '/' + encodeURIComponent(s.dir_name), {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}',
    }, 10000);
    const data = await r.json();
    if (data.status === 'started') {
      btn.textContent = '⏳ OCR запущен (PID ' + (data.pid || '?') + ')…';
      // Поллим статус — modal остаётся открытым
      await pollOcrStatus(s.box, s.dir_name, btn);
    } else if (data.status === 'already_running') {
      btn.textContent = '⏳ Уже идёт — слежу…';
      await pollOcrStatus(s.box, s.dir_name, btn);
    } else if (data.status === 'busy') {
      btn.textContent = '⏳ Очередь занята (active=' + data.active_count + '/' + data.limit + ') — жду…';
      // Подождать 30с и попробовать ещё раз
      setTimeout(() => { btn.disabled = false; btn.textContent = '▶ Запустить OCR'; }, 30000);
    } else {
      btn.textContent = '⚠ ' + (data.error || data.status || 'неизвестная ошибка');
      setTimeout(() => { btn.disabled = false; btn.textContent = origText; }, 5000);
    }
  } catch (e) {
    btn.textContent = (e.name === 'AbortError' ? '⚠ Таймаут — сервер не ответил за 10с' : '⚠ ' + e.message);
    setTimeout(() => { btn.disabled = false; btn.textContent = origText; }, 5000);
  }
});

// 🔥 2026-05-25 архитектура: один dispatcher для всех quick-actions на карточках.
// Это позволяет легко добавлять новые действия + единое место для логики.
function handleQuickAction(act, sess) {
  switch (act) {
    case 'video':   openVideoModalFor(sess); break;
    case 'folder':  openFolderFor(sess); break;
    case 'diagnose': openDiagnoseFor(sess); break;
    case 'edit':    openEditModal(sess); break;
    default: console.warn('unknown action', act);
  }
}

async function openFolderFor(s) {
  try {
    const r = await fetchWithTimeout('/api/session/' + s.box + '/' + encodeURIComponent(s.dir_name) + '/open-folder',
      {method: 'POST'}, 5000);
    if (r.ok) {
      showToast('📁 Открыт Проводник на сессии ' + s.dir_name.slice(11, 16), 'success', 2500);
    } else {
      const err = await r.json();
      showToast('⚠ ' + (err.error || 'не удалось открыть'), 'error', 4000);
    }
  } catch (e) {
    showToast('⚠ ' + e.message, 'error', 4000);
  }
}

function openVideoModalFor(s) {
  const plate = s.corrected_plate || s.plate_number || '— нет —';
  document.getElementById('videoTitle').textContent = 'Видео: ' + plate + ' · ' + s.dir_name.slice(11, 16) + ' · Бокс ' + s.box;
  document.getElementById('vidBtnFront').textContent = 'Бокс ' + s.box + ' — въезд';
  document.getElementById('vidBtnRear').textContent = 'Бокс ' + s.box + ' — выезд';
  document.getElementById('videoModal').classList.add('visible');
  _videoSession = s;
  setVideoCam(s.has_grid ? 'grid' : 'front');
}

function openDiagnoseFor(s) {
  if (!s.merge_group_id) { showToast('Эта сессия не в группе', 'error', 3000); return; }
  $diagnoseContent.innerHTML = '<div style="text-align:center; padding:40px; color:var(--text2);">Загрузка анализа…</div>';
  $diagnoseModal.classList.add('visible');
  fetch('/api/sessions/group/' + encodeURIComponent(s.merge_group_id) + '/diagnose')
    .then(r => r.ok ? r.json() : Promise.reject('HTTP ' + r.status))
    .then(data => renderDiagnose(data))
    .catch(e => { $diagnoseContent.innerHTML = '<div style="color:var(--accent); padding:20px;">Ошибка: ' + e + '</div>'; });
}

// 🔥 Video modal (отдельный от edit). Управляется через _videoSession.
const $videoModal = document.getElementById('videoModal');
const $videoPlayer = document.getElementById('videoPlayer');
const $vidDownload = document.getElementById('vidDownload');
let _videoSession = null;

function closeVideoModal() {
  $videoModal.classList.remove('visible');
  $videoPlayer.pause();
  $videoPlayer.removeAttribute('src');
  $videoPlayer.load();
  _videoSession = null;
}
$videoModal.addEventListener('click', e => { if (e.target === $videoModal) closeVideoModal(); });

function setVideoCam(camName) {
  if (!_videoSession) return;
  const s = _videoSession;
  const url = '/media/box' + s.box + '/' + encodeURIComponent(s.dir_name) + '/' + camName + '.mp4';
  $videoPlayer.src = url;
  $vidDownload.href = url;
  $vidDownload.setAttribute('download', s.dir_name + '_' + camName + '.mp4');
  ['Grid', 'Front', 'Rear'].forEach(c => {
    const btn = document.getElementById('vidBtn' + c);
    if (!btn) return;
    btn.style.opacity = btn.dataset.cam === camName ? '1' : '0.5';
  });
  $videoPlayer.play().catch(() => {});
}

document.getElementById('vidBtnGrid').addEventListener('click', () => setVideoCam('grid'));
document.getElementById('vidBtnFront').addEventListener('click', () => setVideoCam('front'));
document.getElementById('vidBtnRear').addEventListener('click', () => setVideoCam('rear'));

// 🔥 Diagnose modal (отдельный от edit)
const $diagnoseModal = document.getElementById('diagnoseModal');
const $diagnoseContent = document.getElementById('diagnoseContent');

function closeDiagnoseModal() {
  $diagnoseModal.classList.remove('visible');
}
$diagnoseModal.addEventListener('click', e => { if (e.target === $diagnoseModal) closeDiagnoseModal(); });

function renderDiagnose(data) {
  const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
  const clock = value => value ? String(value).slice(11,19) : 'неизвестно';
  const duration = sec => Math.floor(sec/60) + 'м ' + Math.round(sec%60) + 'с';
  let html = '<p><b>Одна группа · ' + (data.members || []).length + ' фрагмента</b><br>' +
    'Начало: <b>' + esc(clock(data.group_start_iso)) + '</b> · конец: ' + esc(clock(data.group_end_iso)) +
    '<br>Сумма длительностей: ' + duration(data.total_duration_sec || 0) + '</p>' +
    '<p style="color:var(--text2)">' + esc(data.timing_note) + '</p>';
  (data.gaps || []).forEach(g => {
    const gap = g.gap_sec < 0 ? 'Перекрытие времени: ' + Math.abs(g.gap_sec) + 'с' :
      g.gap_sec === 0 ? 'Встык по времени сессий' : 'Между сохранёнными сессиями: ' + g.gap_sec + 'с';
    html += '<div style="border:1px solid var(--border);border-radius:10px;padding:12px;margin:12px 0">' +
      '<b>' + esc(g.from_dir.slice(11,16).replace('-',':')) + ' → ' + esc(g.to_dir.slice(11,16).replace('-',':')) + '</b>' +
      '<p>' + esc(gap) + '</p><p><b>Причина в записи:</b> ' + esc(g.hint) + '</p>' +
      (g.caveat ? '<p style="color:var(--yellow)">' + esc(g.caveat) + '</p>' : '') +
      '<p style="color:var(--text2)">Обнаружений за целые сессии: ' + esc(g.from_yolo_detections) + ' → ' + esc(g.to_yolo_detections) + '</p>' +
      '<div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">';
    [[g.from_frame_url,'Последние кадры предыдущего видео'],[g.to_frame_url,'Первый кадр следующего видео']].forEach(([url,label]) => {
      html += '<div>' + label + (url ? '<img loading="lazy" src="' + esc(url) + '" alt="' + label + '" style="width:100%;border-radius:6px">' : '<p>Видео недоступно</p>') + '</div>';
    });
    html += '</div></div>';
  });
  if ((data.pending_fragments || []).length) {
    html += '<h3>Короткие фрагменты для проверки</h3><p>Сохранены отдельно от счётчика машин.</p>';
    data.pending_fragments.forEach(p => {
      html += '<p><b>' + esc(clock(p.start_iso)) + '</b> · ' + duration(p.duration_sec) + ' · ' + esc(p.reason);
      Object.entries(p.videos).forEach(([cam,url]) => { html += ' · <a target="_blank" rel="noopener" href="' + esc(url) + '">' + (cam==='front'?'Передняя':'Задняя') + '</a>'; });
      html += '</p>';
    });
  }
  html += '<h3>Все фрагменты группы</h3><p style="color:var(--text2)">Главная карточка представляет группу; начало группы указано выше. Отметка «на переобучение» означает отбор для проверки, а не завершённое обучение.</p>';
  (data.members || []).forEach(m => {
    html += '<p>' + (m.is_main ? '★ Главная карточка · ' : '') + esc(clock(m.start_iso)) + ' · ' + duration(m.duration_sec) + ' · ' + esc(m.corrected_plate || m.plate_number || 'Номер не распознан') + '</p>';
  });
  $diagnoseContent.innerHTML = html;
}

$editUnmerge.addEventListener('click', async () => {
  if (!_editingSession) return;
  if (!confirm('Разъединить группу?')) return;
  const s = _editingSession;
  $editUnmerge.disabled = true;
  try {
    const r = await fetch('/api/sessions/unmerge', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({dir_name: s.dir_name}),
    });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    closeModal();
    await loadRecent();
  } catch (e) {
    alert('Ошибка: ' + e.message);
  } finally {
    $editUnmerge.disabled = false;
  }
});

// ============================================================
// Merge modal
// ============================================================
const $mergeModal = document.getElementById('mergeModal');
const $mergeOptions = document.getElementById('mergeOptions');
const $mergeConfirm = document.getElementById('mergeConfirm');

function openMergeModal() {
  if (_selected.size < 2) return;
  const items = [..._selected.values()];
  $mergeOptions.innerHTML = '';
  document.getElementById('mergeKind').value = '';

  // 🔥 2026-05-25: проверка — кто из выбранных уже в группе. Если есть —
  // показываем предупреждение «эти группы будут разъединены и пересобраны».
  // Это объясняет «непонятное разъединение» о котором спрашивал владелец.
  const alreadyInGroup = [];
  items.forEach(item => {
    const sessData = _lastData.find(s => s.dir_name === item.dir_name);
    if (sessData && sessData.merge_group_id) {
      alreadyInGroup.push({dir: item.dir_name, gid: sessData.merge_group_id});
    }
  });
  if (alreadyInGroup.length > 0) {
    const warn = document.createElement('div');
    warn.style.cssText = 'background:rgba(255,159,10,0.1); border-left:3px solid var(--orange); ' +
                        'padding:10px 12px; border-radius:8px; color:var(--text); font-size:0.85em; margin-bottom:12px;';
    warn.innerHTML = '⚠ <b>' + alreadyInGroup.length + ' из выбранных уже в группе.</b> ' +
      'Старые группы будут полностью разъединены и пересобраны в новую с выбранной главной.';
    $mergeOptions.appendChild(warn);
  }

  items.forEach((item, idx) => {
    const sessData = _lastData.find(s => s.dir_name === item.dir_name);
    const plate = sessData?.corrected_plate || sessData?.plate_number || '— нет —';
    const time = sessData ? fmtTime(sessData.start_iso) : '';
    const wasInGroup = sessData?.merge_group_id;
    const wrap = document.createElement('label');
    wrap.style.cssText = 'display:flex; gap:10px; align-items:center; padding:10px; border:1px solid var(--border); border-radius:8px; margin-bottom:8px; cursor:pointer;';
    wrap.innerHTML =
      '<input type="radio" name="mergeMain" value="' + item.dir_name + '" ' + (idx === 0 ? 'checked' : '') + ' style="accent-color:var(--green);">' +
      '<div style="flex:1;">' +
        '<div style="font-weight:600;">' + plate + (wasInGroup ? ' <span style="font-size:0.75em; color:var(--orange);">(уже в группе)</span>' : '') + '</div>' +
        '<div style="font-size:0.85em; color:var(--text2);">' + time + ' · ' + item.dir_name + '</div>' +
      '</div>';
    $mergeOptions.appendChild(wrap);
  });
  $mergeModal.classList.add('visible');
}

function closeMergeModal() {
  $mergeModal.classList.remove('visible');
}

$mergeModal.addEventListener('click', (e) => {
  if (e.target === $mergeModal) closeMergeModal();
});

$mergeConfirm.addEventListener('click', async () => {
  const items = [..._selected.values()];
  if (items.length < 2) return;
  const mainInput = $mergeOptions.querySelector('input[name="mergeMain"]:checked');
  if (!mainInput) { alert('Выбери главную сессию'); return; }
  const box = items[0].box;
  const mergeKind = document.getElementById('mergeKind').value || null;
  const mainDir = mergeKind === 'return_visit' ? items.map(i => i.dir_name).sort()[0] : mainInput.value;
  $mergeConfirm.disabled = true;
  $mergeConfirm.textContent = 'Объединение…';
  try {
    const r = await fetch('/api/sessions/merge', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({box, dirs: items.map(i => i.dir_name), main: mainDir, merge_kind: mergeKind}),
    });
    if (!r.ok) {
      const err = await r.text();
      throw new Error('HTTP ' + r.status + ': ' + err);
    }
    const result = await r.json();
    // 🔥 2026-05-25: явный toast — оператор должен видеть что произошло.
    // Без этого многие думали «merge не работает» (бэк работал, но UI был тихий).
    showToast('✓ Объединено ' + items.length + ' сессий в группу. Главная: ' +
              mainDir.slice(11, 16) + ' · группа ' + (result.group_id || '').slice(0,8) + '.. ' +
              (mergeKind === 'return_visit' ? '· одна машина, повторные заезды сохранены' : '· записи связаны'),
              'success', 6000);
    closeMergeModal();
    clearSelection();
    await loadRecent();
  } catch (e) {
    alert('Ошибка merge: ' + e.message);
  } finally {
    $mergeConfirm.disabled = false;
    $mergeConfirm.textContent = 'Объединить';
  }
});

// 🔥 Toast helper — нужен для feedback после merge/bulk-actions
function showToast(message, kind, durationMs) {
  let toast = document.getElementById('appToast');
  if (!toast) {
    toast = document.createElement('div');
    toast.id = 'appToast';
    toast.style.cssText =
      'position:fixed; bottom:90px; left:50%; transform:translateX(-50%); ' +
      'padding:14px 22px; border-radius:14px; font-weight:600; max-width:80vw; text-align:center; ' +
      'box-shadow:0 8px 32px rgba(0,0,0,0.5); z-index:200; display:none; ' +
      'border:1px solid var(--border); font-size:0.95em; line-height:1.4;';
    document.body.appendChild(toast);
  }
  const bg = kind === 'success' ? 'var(--green)' : (kind === 'error' ? 'var(--accent)' : 'var(--bg2)');
  toast.style.background = bg;
  toast.style.color = (kind === 'success' || kind === 'error') ? 'white' : 'var(--text)';
  toast.textContent = message;
  toast.style.display = 'block';
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { toast.style.display = 'none'; }, durationMs || 4000);
}

// 🔥 2026-07-30: поиск терпимый к человеку.
// 1) Латиница → кириллица (визуальные двойники): оператор набирает A123BC
//    в латинской раскладке, а в БД номер кириллицей — раньше поиск молча пустел.
// 2) Допуск одной опечатки (Левенштейн ≤1) для почти полного номера (≥5 символов):
//    Н120У79 находит А000АА00. Аналог match_distance во Frigate LPR.
const LAT2CYR = {'A':'А','B':'В','E':'Е','K':'К','M':'М','H':'Н','O':'О','P':'Р','C':'С','T':'Т','Y':'У','X':'Х'};
function normPlate(s) {
  let out = '';
  for (const ch of (s || '').toUpperCase()) out += (LAT2CYR[ch] || ch);
  return out;
}
function lev1(a, b) {
  if (a === b) return true;
  const la = a.length, lb = b.length;
  if (Math.abs(la - lb) > 1) return false;
  let i = 0, j = 0, edits = 0;
  while (i < la && j < lb) {
    if (a[i] === b[j]) { i++; j++; continue; }
    if (++edits > 1) return false;
    if (la === lb) { i++; j++; }
    else if (la > lb) { i++; }
    else { j++; }
  }
  return edits + (la - i) + (lb - j) <= 1;
}

function applyFilters() {
  const box = $boxFilter.value;
  const plateQuery = normPlate(($plateFilter.value || '').trim());
  let filtered = _lastData;
  if (box !== 'all') filtered = filtered.filter(s => String(s.box) === box);
  if (plateQuery) {
    filtered = filtered.filter(s => {
      const p = normPlate(s.corrected_plate || s.plate_number || '');
      if (p.includes(plateQuery)) return true;
      return plateQuery.length >= 5 && lev1(p, plateQuery);
    });
  }
  $stats.textContent = filtered.length + ' из ' + _lastData.length;
  renderCards(filtered);
}

async function loadRecent() {
  let url;
  if (_mode === 'day') {
    const dateVal = $datePicker.value || todayIso();
    const shiftVal = $shiftFilter.value || 'all';
    url = '/api/sessions/recent?date=' + encodeURIComponent(dateVal) + '&shift=' + shiftVal;
  } else {
    const minutes = parseInt($window.value, 10) || 60;
    url = '/api/sessions/recent?minutes=' + minutes;
  }
  try {
    const r = await fetch(url);
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const data = await r.json();
    data.sort((a, b) => (b.end_iso || '').localeCompare(a.end_iso || ''));
    _lastData = data;
    applyFilters();
  } catch (e) {
    console.error('loadRecent failed', e);
    $loading.textContent = 'Ошибка загрузки: ' + e.message;
    $loading.style.display = 'block';
    $empty.style.display = 'none';
  }
}

function updateUrl() {
  // Sync URL с текущим state (без перезагрузки)
  const params = new URLSearchParams();
  if (_mode === 'day') {
    params.set('date', $datePicker.value || todayIso());
    params.set('shift', $shiftFilter.value || 'all');
  }
  const newUrl = window.location.pathname + (params.toString() ? '?' + params.toString() : '');
  if (newUrl !== window.location.pathname + window.location.search) {
    window.history.replaceState(null, '', newUrl);
  }
}

function setMode(mode) {
  _mode = mode;
  applyMode();
  updateUrl();
  loadRecent();
}

// Кнопка переключения режима
$modeToggle.addEventListener('click', () => {
  setMode(_mode === 'day' ? 'recent' : 'day');
});

$window.addEventListener('change', loadRecent);
$datePicker.addEventListener('change', () => { applyMode(); updateUrl(); loadRecent(); });
$shiftFilter.addEventListener('change', () => { applyMode(); updateUrl(); loadRecent(); });
$boxFilter.addEventListener('change', applyFilters);
$plateFilter.addEventListener('input', applyFilters);

// Инициализация: парсим URL ?date=&shift=
(function init() {
  const params = new URLSearchParams(window.location.search);
  const dateParam = params.get('date');
  const shiftParam = params.get('shift');
  if (dateParam) {
    $datePicker.value = dateParam;
    if (shiftParam && ['all','day','night'].includes(shiftParam)) {
      $shiftFilter.value = shiftParam;
    }
    _mode = 'day';
  } else {
    $datePicker.value = todayIso();
  }
  applyMode();
  loadRecent();
})();

setInterval(loadRecent, REFRESH_MS);
</script>

</body>
</html>"""


# ============================================================
# Main
# ============================================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Дашборд автомойки")
    parser.add_argument("--port", type=int, default=8050, help="Порт (по умолчанию 8050)")
    parser.add_argument("--host", default="127.0.0.1", help="Хост (по умолчанию 127.0.0.1)")
    args = parser.parse_args()

    print(f"\n  Дашборд автомойки запускается...")
    print(f"  http://localhost:{args.port}")


    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
