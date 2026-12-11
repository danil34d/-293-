"""
SQLite база данных автомойки.
Файл: carwash.db (рядом со скриптами)

Таблицы:
  sessions     — записи сессий мойки
  api_logs     — логи API-вызовов
  health_checks — история проверок здоровья
"""

import json
import sqlite3
import threading
import time
from datetime import datetime, date
from pathlib import Path
from typing import Optional

DB_PATH = Path(__file__).resolve().parent / "carwash.db"

_local = threading.local()


def _open_conn() -> sqlite3.Connection:
    """Новое соединение; вызывающий обязан закрыть его."""
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
    except Exception:
        conn.close()
        raise
    return conn


def _get_conn() -> sqlite3.Connection:
    """Потокобезопасное соединение (одно на поток)."""
    if not hasattr(_local, "conn") or _local.conn is None:
        _local.conn = _open_conn()
    return _local.conn


def init_db():
    """Создаёт таблицы если не существуют."""
    conn = _get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            box INTEGER NOT NULL,
            dir_name TEXT NOT NULL UNIQUE,
            vehicle_class TEXT,
            start_time TEXT,
            end_time TEXT,
            duration_sec REAL DEFAULT 0,
            washing_sec REAL DEFAULT 0,
            yolo_detections INTEGER DEFAULT 0,
            plate_number TEXT,
            plate_confidence REAL DEFAULT 0,
            exit_reason TEXT,
            session_path TEXT,
            is_negative INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now', 'localtime'))
        );

        -- Миграция: добавляем is_negative если таблица уже существует
        -- (ALTER TABLE ... ADD COLUMN не ломается если колонка есть — ловим ошибку в Python)

        CREATE INDEX IF NOT EXISTS idx_sessions_date
            ON sessions(start_time);
        CREATE INDEX IF NOT EXISTS idx_sessions_plate
            ON sessions(plate_number);
        CREATE INDEX IF NOT EXISTS idx_sessions_box
            ON sessions(box);

        CREATE TABLE IF NOT EXISTS frame_marks (
            box INTEGER NOT NULL,
            dir_name TEXT NOT NULL,
            camera TEXT NOT NULL,
            frame_index INTEGER NOT NULL,
            seconds REAL NOT NULL,
            purpose TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (box, dir_name, camera, frame_index)
        );

        CREATE TABLE IF NOT EXISTS frame_plate_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            box INTEGER NOT NULL, dir_name TEXT NOT NULL,
            camera TEXT NOT NULL, frame_index INTEGER NOT NULL,
            plate TEXT NOT NULL, before_state TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_frame_decisions_visit ON frame_plate_decisions(box,dir_name,id);

        CREATE TABLE IF NOT EXISTS trailer_frame_marks (
            box INTEGER NOT NULL, dir_name TEXT NOT NULL,
            camera TEXT NOT NULL, frame_index INTEGER NOT NULL, seconds REAL NOT NULL,
            ocr_reading TEXT, confirmed_plate TEXT NOT NULL,
            PRIMARY KEY (box,dir_name,camera,frame_index)
        );
        CREATE TABLE IF NOT EXISTS frame_departures (
            box INTEGER NOT NULL, dir_name TEXT NOT NULL,
            camera TEXT NOT NULL, frame_index INTEGER NOT NULL, seconds REAL NOT NULL,
            PRIMARY KEY (box,dir_name,camera,frame_index)
        );
        CREATE TABLE IF NOT EXISTS frame_vehicle_changes (
            box INTEGER NOT NULL, dir_name TEXT NOT NULL, camera TEXT NOT NULL, frame_index INTEGER NOT NULL,
            seconds REAL NOT NULL, frame_sha256 TEXT NOT NULL, reported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            resolved_dir TEXT, resolved_at TEXT, resolved_camera TEXT, resolved_frame_index INTEGER,
            PRIMARY KEY (box,dir_name,camera,frame_index)
        );
        CREATE INDEX IF NOT EXISTS idx_vehicle_changes_open ON frame_vehicle_changes(resolved_at,dir_name);

        CREATE TABLE IF NOT EXISTS api_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            endpoint TEXT NOT NULL,
            method TEXT NOT NULL,
            status_code INTEGER,
            duration_ms REAL,
            timestamp TEXT DEFAULT (datetime('now', 'localtime'))
        );

        CREATE INDEX IF NOT EXISTS idx_api_logs_time
            ON api_logs(timestamp);

        CREATE TABLE IF NOT EXISTS health_checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            component TEXT NOT NULL,
            status TEXT NOT NULL,
            message TEXT,
            timestamp TEXT DEFAULT (datetime('now', 'localtime'))
        );

        CREATE INDEX IF NOT EXISTS idx_health_time
            ON health_checks(timestamp);
    """)
    conn.commit()

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        mark_columns = {row[1] for row in conn.execute("PRAGMA table_info(frame_marks)")}
        for column in ("ocr_reading", "confirmed_plate"):
            if column not in mark_columns:
                conn.execute(f"ALTER TABLE frame_marks ADD COLUMN {column} TEXT")
        if "plate_role" not in mark_columns:
            conn.execute("ALTER TABLE frame_marks ADD COLUMN plate_role TEXT")
        decisions = {row[1] for row in conn.execute("PRAGMA table_info(frame_plate_decisions)")}
        if "role" not in decisions:
            conn.execute("ALTER TABLE frame_plate_decisions ADD COLUMN role TEXT NOT NULL DEFAULT 'vehicle'")
        sessions = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
        if "trailer_plate" not in sessions:
            conn.execute("ALTER TABLE sessions ADD COLUMN trailer_plate TEXT")

    # Миграция: добавить is_negative если таблица уже существовала без него
    try:
        conn.execute("ALTER TABLE sessions ADD COLUMN is_negative INTEGER DEFAULT 0")
        conn.commit()
    except Exception:
        pass  # колонка уже есть

    # Миграции для post-hoc редактуры оператором (operator overrides):
    #   merged_into       — dir_name главной сессии, в которую объединена эта (NULL если самостоятельная)
    #   merge_group_id    — uuid группы объединённых сессий (общий для main + всех children)
    #   corrected_plate   — исправленный оператором номер (имеет приоритет над OCR)
    #   note              — свободная заметка оператора
    #   is_for_retraining — отдать в датасет для переобучения OCR/YOLO
    #   is_dismissed      — «не оформлять» (стояла, заехала-уехала)
    #   is_for_review     — 🔥 2026-05-24: «разобрать причину» (для Claude/инженера).
    #                       Сопровождается заметкой `note` с описанием почему странная сессия:
    #                       «отсечена», «поздно сохранена», «плохое освещение», «грузовик закрыл».
    #   retrain_reason    — 🔥 2026-05-25: машинная причина для retraining-флага. Значения:
    #                       'merge_split' (оператор объединил → YOLO разорвал реальную одну машину
    #                       на куски — feedback loop для переобучения детекции),
    #                       'ocr_wrong' (плата исправлена оператором), 'manual' (вручную).
    #   reviewed_at       — 🔥 2026-07-30: когда оператор отметил сессию просмотренной
    #                       (ISO datetime). Просмотренное скрывается из очереди «требуют
    #                       решения» на дашборде. Раньше состояния «оператор это видел»
    #                       не было вообще — из-за этого провал 16.06→29.07 (6 недель
    #                       без записей) никто не заметил.
    for col, ddl in (
        ('merged_into',       'TEXT'),
        ('merge_group_id',    'TEXT'),
        ('merge_kind',        'TEXT'),
        ('corrected_plate',   'TEXT'),
        ('note',              'TEXT'),
        ('is_for_retraining', 'INTEGER DEFAULT 0'),
        ('is_dismissed',      'INTEGER DEFAULT 0'),
        ('is_for_review',     'INTEGER DEFAULT 0'),
        ('retrain_reason',    'TEXT'),
        ('reviewed_at',       'TEXT'),
    ):
        try:
            conn.execute(f"ALTER TABLE sessions ADD COLUMN {col} {ddl}")
            conn.commit()
        except Exception:
            pass  # колонка уже есть

    # 🔥 2026-05-25 — backfill для существующих merge-групп: они тоже должны попасть
    # в датасет для переобучения (оператор уже сделал работу по разметке через merge).
    try:
        conn.execute(
            "UPDATE sessions SET is_for_retraining = 1, retrain_reason = 'merge_split' "
            "WHERE merge_group_id IS NOT NULL AND COALESCE(merge_kind, 'split') <> 'return_visit' "
            "AND (retrain_reason IS NULL OR retrain_reason = '')"
        )
        conn.commit()
    except Exception:
        pass


# ============================================================
# Sessions
# ============================================================

def upsert_session(meta: dict, box: int, dir_name: str, session_path: str):
    """Вставляет или обновляет сессию из meta.json."""
    conn = _get_conn()
    conn.execute("""
        INSERT INTO sessions (box, dir_name, vehicle_class, start_time, end_time,
                              duration_sec, washing_sec, yolo_detections,
                              plate_number, plate_confidence, exit_reason, session_path)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(dir_name) DO UPDATE SET
            end_time = excluded.end_time,
            duration_sec = excluded.duration_sec,
            washing_sec = excluded.washing_sec,
            yolo_detections = excluded.yolo_detections,
            plate_number = excluded.plate_number,
            plate_confidence = excluded.plate_confidence,
            exit_reason = excluded.exit_reason
    """, (
        box,
        dir_name,
        meta.get("vehicle_class"),
        meta.get("start"),
        meta.get("end"),
        meta.get("duration_sec", 0),
        meta.get("washing_sec", 0),
        meta.get("yolo_detections", 0),
        meta.get("plate_number"),
        meta.get("plate_confidence", 0),
        meta.get("analytics", {}).get("exit_reason"),
        session_path,
    ))
    conn.commit()


def update_plate(dir_name: str, plate_number: str, plate_confidence: float):
    """Обновляет номер после OCR."""
    conn = _get_conn()
    conn.execute("""
        UPDATE sessions SET plate_number = ?, plate_confidence = ?
        WHERE dir_name = ?
    """, (plate_number, plate_confidence, dir_name))
    conn.commit()


def mark_negative(dir_name: str, is_negative: bool = True):
    """Помечает сессию как негатив (ложное срабатывание)."""
    conn = _get_conn()
    conn.execute(
        "UPDATE sessions SET is_negative = ? WHERE dir_name = ?",
        (1 if is_negative else 0, dir_name)
    )
    conn.commit()


def get_sessions_today(box: Optional[int] = None) -> list:
    """Сессии за сегодня."""
    conn = _get_conn()
    today_str = date.today().isoformat()
    if box:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE start_time LIKE ? AND box = ? ORDER BY start_time",
            (f"{today_str}%", box)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE start_time LIKE ? ORDER BY start_time",
            (f"{today_str}%",)
        ).fetchall()
    return [dict(r) for r in rows]


def get_sessions_range(days: int = 7) -> list:
    """Сессии за N дней."""
    conn = _get_conn()
    rows = conn.execute("""
        SELECT * FROM sessions
        WHERE date(substr(start_time, 1, 10)) >= date('now', 'localtime', ?)
        ORDER BY start_time
    """, (f"-{days} days",)).fetchall()
    return [dict(r) for r in rows]


def search_by_plate(plate: str) -> list:
    """Поиск сессий по номеру (частичное совпадение)."""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM sessions WHERE plate_number LIKE ? ORDER BY start_time DESC",
        (f"%{plate}%",)
    ).fetchall()
    return [dict(r) for r in rows]


def get_session_count() -> int:
    """Общее количество сессий."""
    conn = _get_conn()
    return conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]


# ============================================================
# Operator overrides (merge/edit/flags)
# ============================================================

ALLOWED_OVERRIDE_FIELDS = ('corrected_plate', 'note', 'is_for_retraining', 'is_dismissed', 'is_for_review', 'retrain_reason', 'reviewed_at')


def ensure_session_row(box: int, dir_name: str, session_path: str = "") -> bool:
    """Гарантирует, что строка для сессии есть в БД.
    Если нет — создаёт минимальную (без meta), оператор только редактирует overrides.
    Возвращает True если создал, False если уже была.
    """
    conn = _get_conn()
    row = conn.execute("SELECT id FROM sessions WHERE dir_name = ?", (dir_name,)).fetchone()
    if row:
        return False
    conn.execute(
        "INSERT INTO sessions (box, dir_name, session_path) VALUES (?, ?, ?)",
        (box, dir_name, session_path)
    )
    conn.commit()
    return True


def merge_sessions(box: int, dir_names: list, main_dir: str,
                   *, session_paths: Optional[dict] = None, merge_kind=None) -> str:
    """Объединяет выбранные сессии вместе со всеми участниками их старых групп.

    В UI выбирается только главная карточка: скрытые children должны перейти
    в новую группу вместе с ней. Возвращает merge_group_id. Если переданы
    session_paths, недостающие строки создаются в той же транзакции.
    Соединение принадлежит только этой операции: чужую транзакцию не трогаем.
    """
    import uuid
    if merge_kind not in (None, "split", "return_visit"):
        raise ValueError("Неизвестный тип объединения")
    if main_dir not in dir_names:
        raise ValueError("main_dir must be in dir_names")
    group_id = str(uuid.uuid4())
    dir_names = list(dict.fromkeys(dir_names))
    conn = _open_conn()
    try:
        with conn:
            # Состав группы и обновление связей должны быть одной транзакцией.
            conn.execute("BEGIN IMMEDIATE")
            if session_paths is not None:
                for name in dir_names:
                    if name not in session_paths:
                        raise ValueError("session path required for every selected session")
                    conn.execute(
                        "INSERT INTO sessions (box, dir_name, session_path) "
                        "SELECT ?, ?, ? WHERE NOT EXISTS "
                        "(SELECT 1 FROM sessions WHERE dir_name = ?)",
                        (box, name, str(session_paths[name]), name)
                    )
            placeholders = ','.join(['?'] * len(dir_names))
            selected = conn.execute(
                f"SELECT dir_name, merge_group_id, merge_kind FROM sessions "
                f"WHERE dir_name IN ({placeholders}) AND box = ?",
                dir_names + [box]
            ).fetchall()
            if len(selected) != len(dir_names):
                raise ValueError("all sessions must exist in the selected box")
            old_group_ids = {r['merge_group_id'] for r in selected if r['merge_group_id']}
            members = set(dir_names)
            for old_gid in old_group_ids:
                members.update(r['dir_name'] for r in conn.execute(
                    "SELECT dir_name FROM sessions WHERE merge_group_id = ? AND box = ?",
                    (old_gid, box)
                ))

            existing_return = any(r["merge_kind"] == "return_visit" for r in selected)
            if existing_return and merge_kind == "split":
                raise ValueError("Повторный заезд нельзя превратить в ошибку записи. Сначала разъедините группу.")
            kind = merge_kind or ("return_visit" if existing_return else "split")
            if kind == "return_visit":
                from ocr_utils import normalize_plate, validate_plate
                placeholders = ",".join("?" for _ in members)
                rows = conn.execute(
                    f"SELECT dir_name, corrected_plate, plate_number, merge_group_id, merge_kind "
                    f"FROM sessions WHERE box = ? AND dir_name IN ({placeholders})",
                    [box, *sorted(members)]
                ).fetchall()
                plates = {normalize_plate(r["corrected_plate"] or r["plate_number"] or "") for r in rows}
                if len(plates) != 1 or not all(validate_plate(p) for p in plates):
                    raise ValueError("Для повторного заезда подтвердите одинаковый полный номер во всех записях.")
                days = {r["dir_name"][:10] for r in rows}
                if len(days) != 1:
                    raise ValueError("Повторный заезд объединяется только в пределах одних суток.")
                try:
                    date.fromisoformat(next(iter(days)))
                except ValueError:
                    raise ValueError("Не удалось определить дату заездов")
                if main_dir != min(members):
                    raise ValueError("Главной должна быть самая ранняя запись.")
                if any(r["merge_group_id"] and r["merge_kind"] != "return_visit" for r in rows):
                    raise ValueError("Сначала разъедините группу фрагментов; повторные заезды учитываются отдельно.")
            # Возвращение реальной машины не является ошибкой детектора.
            # Существующие независимые отметки переобучения сохраняются.
            training_sql = (
                ", is_for_retraining = 1, retrain_reason = COALESCE(retrain_reason, 'merge_split')"
                if kind == "split" else ""
            )
            conn.execute(
                "UPDATE sessions SET merge_group_id = ?, merged_into = NULL, merge_kind = ? "
                + training_sql +
                " WHERE dir_name = ? AND box = ?",
                (group_id, kind, main_dir, box)
            )
            conn.executemany(
                "UPDATE sessions SET merged_into = ?, merge_group_id = ?, merge_kind = ? "
                + training_sql +
                " WHERE dir_name = ? AND box = ?",
                [(main_dir, group_id, kind, d, box) for d in sorted(members) if d != main_dir]
            )
    finally:
        conn.close()
    return group_id


def repair_orphan_groups() -> dict:
    """🔥 2026-05-08: чинит "битые" merge-группы где нет main (все children).
    Стратегия: самую раннюю child делаем main (merged_into = NULL).
    Возвращает {group_id: promoted_main_dir} — список того что починили.
    """
    conn = _get_conn()
    # Найти group_id где НЕТ main (все строки имеют merged_into != NULL)
    orphan_groups = conn.execute("""
        SELECT merge_group_id
        FROM sessions
        WHERE merge_group_id IS NOT NULL
        GROUP BY merge_group_id
        HAVING SUM(CASE WHEN merged_into IS NULL THEN 1 ELSE 0 END) = 0
    """).fetchall()

    repaired = {}
    for r in orphan_groups:
        gid = r['merge_group_id']
        # Самая ранняя child (по dir_name = по времени)
        earliest = conn.execute(
            "SELECT dir_name FROM sessions WHERE merge_group_id = ? ORDER BY dir_name LIMIT 1",
            (gid,)
        ).fetchone()
        if not earliest:
            continue
        main_dir = earliest['dir_name']
        # Promote: убрать merged_into у самой ранней
        conn.execute(
            "UPDATE sessions SET merged_into = NULL WHERE dir_name = ? AND merge_group_id = ?",
            (main_dir, gid)
        )
        # Остальные children теперь должны указывать на новый main
        conn.execute(
            "UPDATE sessions SET merged_into = ? WHERE merge_group_id = ? AND dir_name <> ?",
            (main_dir, gid, main_dir)
        )
        repaired[gid] = main_dir
    conn.commit()
    return repaired


def unmerge_session(dir_name: str) -> bool:
    """Разъединяет: чистит merged_into и merge_group_id у всей группы."""
    conn = _get_conn()
    row = conn.execute(
        "SELECT merge_group_id FROM sessions WHERE dir_name = ?", (dir_name,)
    ).fetchone()
    if not row or not row['merge_group_id']:
        return False
    group_id = row['merge_group_id']
    conn.execute(
        "UPDATE sessions SET merged_into = NULL, merge_group_id = NULL, merge_kind = NULL WHERE merge_group_id = ?",
        (group_id,)
    )
    conn.commit()
    return True


def update_session_overrides(dir_name: str, **kwargs) -> bool:
    """Обновляет corrected_plate, note, is_for_retraining, is_dismissed.
    Возвращает True если что-то обновлено."""
    fields = {k: v for k, v in kwargs.items() if k in ALLOWED_OVERRIDE_FIELDS}
    if not fields:
        return False
    conn = _get_conn()
    set_clause = ', '.join(f"{k} = ?" for k in fields)
    values = list(fields.values())
    values.append(dir_name)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if "corrected_plate" in fields:
            ambiguous = conn.execute(
                "SELECT 1 FROM sessions s WHERE s.dir_name=? AND s.corrected_plate IS NOT ? AND EXISTS "
                "(SELECT 1 FROM frame_vehicle_changes r WHERE r.box=s.box AND r.dir_name=s.dir_name AND r.resolved_at IS NULL)",
                (dir_name, fields["corrected_plate"])).fetchone()
            if ambiguous:
                raise ValueError("В записи отмечена другая машина. Откройте кадр нужного заезда для сохранения номера.")
        conn.execute(f"UPDATE sessions SET {set_clause} WHERE dir_name = ?", values)
    return True


def get_session_overrides(dir_names: list) -> dict:
    """Возвращает {dir_name: {merged_into, merge_group_id, corrected_plate, note,
    is_for_retraining, is_dismissed, is_for_review, retrain_reason}}."""
    if not dir_names:
        return {}
    conn = _get_conn()
    placeholders = ','.join(['?'] * len(dir_names))
    rows = conn.execute(
        f"SELECT dir_name, merged_into, merge_group_id, merge_kind, corrected_plate, trailer_plate, note, "
        f"is_for_retraining, is_dismissed, is_for_review, retrain_reason, reviewed_at "
        f"FROM sessions WHERE dir_name IN ({placeholders})",
        list(dir_names)
    ).fetchall()
    return {r['dir_name']: dict(r) for r in rows}


def frame_marks(box, dir_name):
    conn = _open_conn()
    try:
        rows = conn.execute("""
            SELECT camera,frame_index,seconds,purpose,note,ocr_reading,confirmed_plate,
                   CASE WHEN confirmed_plate IS NOT NULL THEN COALESCE(plate_role,'vehicle') END AS role,
                   NULL AS status, NULL AS resolved_dir, NULL AS resolved_camera, NULL AS resolved_frame_index
              FROM frame_marks WHERE box=:box AND dir_name=:name
            UNION ALL
            SELECT camera,frame_index,seconds,'plate','',ocr_reading,confirmed_plate,'trailer',NULL,NULL,NULL,NULL
              FROM trailer_frame_marks WHERE box=:box AND dir_name=:name
            UNION ALL
            SELECT camera,frame_index,seconds,'departure','',NULL,NULL,NULL,NULL,NULL,NULL,NULL
              FROM frame_departures WHERE box=:box AND dir_name=:name
            UNION ALL
            SELECT camera,frame_index,seconds,'vehicle_change','',NULL,NULL,NULL,
                   CASE WHEN resolved_at IS NULL THEN 'pending' ELSE 'resolved' END,resolved_dir,resolved_camera,resolved_frame_index
              FROM frame_vehicle_changes WHERE box=:box AND dir_name=:name
            ORDER BY seconds,camera,frame_index,purpose,role
        """, {"box": box, "name": dir_name})
        extra = {"status","resolved_dir","resolved_camera","resolved_frame_index"}
        return [{k:v for k,v in dict(row).items() if k not in extra or v is not None} for row in rows]
    finally:
        conn.close()


def confirm_frame_plate(box, dir_name, session_path, camera, index, seconds, plate, reading, expected, role="vehicle"):
    """Save the operator's decision and pin its frame in the same transaction."""
    if role not in ("vehicle", "tractor", "trailer"):
        raise ValueError("Неизвестная роль номера.")
    trailer = role == "trailer"
    field = "trailer_plate" if trailer else "corrected_plate"
    table = "trailer_frame_marks" if trailer else "frame_marks"
    role_clause = "role='trailer'" if trailer else "role IN ('vehicle','tractor')"
    conn = _open_conn()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO sessions(box,dir_name,session_path) VALUES(?,?,?) "
                         "ON CONFLICT(dir_name) DO NOTHING", (box, dir_name, session_path))
            row = conn.execute("SELECT corrected_plate,trailer_plate,is_for_retraining,retrain_reason FROM sessions "
                               "WHERE box=? AND dir_name=?", (box, dir_name)).fetchone()
            mark_key = (box, dir_name, camera, index)
            mark = conn.execute(f"SELECT ocr_reading,confirmed_plate"
                                + ("" if trailer else ",plate_role") + f" FROM {table} "
                                "WHERE box=? AND dir_name=? AND camera=? AND frame_index=?", mark_key).fetchone()
            if row and row[field] == plate and mark and mark["confirmed_plate"] == plate and (mark["ocr_reading"] or "") == reading:
                last = conn.execute("SELECT id,before_state,camera,frame_index,role,plate FROM frame_plate_decisions "
                                    f"WHERE box=? AND dir_name=? AND {role_clause} ORDER BY id DESC LIMIT 1",
                                    (box, dir_name)).fetchone()
                if (last and last["camera"] == camera and last["frame_index"] == index and last["role"] == role
                        and last["plate"] == plate and json.loads(last["before_state"])["session"][field] == expected):
                    return last["id"]
            if row is None or (row[field] or None) != expected:
                raise ValueError("Номер уже изменён. Обновите карточку и сверьте его ещё раз.")
            pending = conn.execute("SELECT camera, frame_index FROM frame_vehicle_changes WHERE box=? AND dir_name=? "
                                   "AND resolved_at IS NULL", (box,dir_name)).fetchall()
            if any(p["camera"] == camera and index >= p["frame_index"] for p in pending):
                raise ValueError("Здесь отмечена другая машина. Её номер можно сохранить после разделения заездов.")
            if any(p["camera"] != camera for p in pending):
                known = row[field]
                if not known and not trailer:
                    known = conn.execute("SELECT plate_number FROM sessions WHERE box=? AND dir_name=?",(box,dir_name)).fetchone()[0]
                if known and known != plate:
                    raise ValueError("На другой камере отмечена смена машины. Сверьте номер до отметки на той камере "
                                     "или дождитесь разделения заездов.")
            before = {"session": dict(row), "mark": dict(mark) if mark else None}
            if trailer:
                conn.execute("UPDATE sessions SET trailer_plate=? WHERE box=? AND dir_name=?", (plate, box, dir_name))
                conn.execute("INSERT INTO trailer_frame_marks(box,dir_name,camera,frame_index,seconds,ocr_reading,confirmed_plate) "
                             "VALUES(?,?,?,?,?,?,?) ON CONFLICT(box,dir_name,camera,frame_index) DO UPDATE SET "
                             "ocr_reading=excluded.ocr_reading,confirmed_plate=excluded.confirmed_plate",
                             (*mark_key, seconds, reading or None, plate))
            else:
                feedback = bool(row["is_for_retraining"]) or plate != reading
                reason = row["retrain_reason"] or ("ocr_wrong" if plate != reading else None)
                before["training_after"] = [int(feedback), reason]
                conn.execute("UPDATE sessions SET corrected_plate=?,is_for_retraining=?,retrain_reason=? "
                             "WHERE box=? AND dir_name=?", (plate, feedback, reason, box, dir_name))
                conn.execute("INSERT INTO frame_marks(box,dir_name,camera,frame_index,seconds,purpose,ocr_reading,confirmed_plate,plate_role) "
                             "VALUES(?,?,?,?,?,'plate',?,?,?) ON CONFLICT(box,dir_name,camera,frame_index) DO UPDATE SET "
                             "ocr_reading=excluded.ocr_reading,confirmed_plate=excluded.confirmed_plate,plate_role=excluded.plate_role",
                             (*mark_key, seconds, reading or None, plate, role))
            receipt = conn.execute("INSERT INTO frame_plate_decisions(box,dir_name,camera,frame_index,plate,before_state,role) "
                                   "VALUES(?,?,?,?,?,?,?)", (*mark_key, plate, json.dumps(before), role)).lastrowid
        return receipt
    finally:
        conn.close()


def undo_frame_plate(box, dir_name, receipt):
    conn = _open_conn()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            latest = conn.execute("SELECT d.* FROM frame_plate_decisions d WHERE box=? AND dir_name=? AND id=? "
                                  "AND NOT EXISTS(SELECT 1 FROM frame_plate_decisions n WHERE n.box=d.box "
                                  "AND n.dir_name=d.dir_name AND n.id>d.id AND (n.role='trailer')=(d.role='trailer'))",
                                  (box, dir_name, receipt)).fetchone()
            trailer = latest and latest["role"] == "trailer"
            field = "trailer_plate" if trailer else "corrected_plate"
            row = conn.execute("SELECT corrected_plate,trailer_plate,is_for_retraining,retrain_reason FROM sessions "
                               "WHERE box=? AND dir_name=?", (box, dir_name)).fetchone()
            if not latest or not row or row[field] != latest["plate"]:
                raise ValueError("После этого решения номер изменился. Обновите карточку.")
            before = json.loads(latest["before_state"])
            previous = before["session"]
            key = (box, dir_name, latest["camera"], latest["frame_index"])
            mark = before["mark"] or {}
            if trailer:
                conn.execute("UPDATE sessions SET trailer_plate=? WHERE box=? AND dir_name=?",
                             (previous[field], box, dir_name))
                if before["mark"] is None:
                    conn.execute("DELETE FROM trailer_frame_marks WHERE box=? AND dir_name=? AND camera=? AND frame_index=?",
                                 key)
                else:
                    conn.execute("UPDATE trailer_frame_marks SET ocr_reading=?,confirmed_plate=? WHERE "
                                 "box=? AND dir_name=? AND camera=? AND frame_index=?",
                                 (mark.get("ocr_reading"), mark.get("confirmed_plate"), *key))
                conn.execute("DELETE FROM frame_plate_decisions WHERE id=?", (receipt,))
                return {field: previous[field]}
            training = [row["is_for_retraining"], row["retrain_reason"]]
            if training == before["training_after"]:
                training = [previous["is_for_retraining"], previous["retrain_reason"]]
            conn.execute("UPDATE sessions SET corrected_plate=?,is_for_retraining=?,retrain_reason=? "
                         "WHERE box=? AND dir_name=?", (previous["corrected_plate"], *training, box, dir_name))
            if before["mark"] is None:
                conn.execute("DELETE FROM frame_marks WHERE box=? AND dir_name=? AND camera=? AND frame_index=? "
                             "AND purpose='plate' AND note='' AND confirmed_plate=?", (*key, latest["plate"]))
            conn.execute("UPDATE frame_marks SET ocr_reading=?,confirmed_plate=?,plate_role=? "
                         "WHERE box=? AND dir_name=? AND camera=? AND frame_index=? AND confirmed_plate=?",
                         (mark.get("ocr_reading"), mark.get("confirmed_plate"), mark.get("plate_role"), *key, latest["plate"]))
            conn.execute("DELETE FROM frame_plate_decisions WHERE id=?", (receipt,))
        return {"corrected_plate": previous["corrected_plate"], "is_for_retraining": training[0],
                "retrain_reason": training[1]}
    finally:
        conn.close()


def save_frame_mark(box, dir_name, camera, index, seconds, purpose, note):
    conn = _open_conn()
    try:
        conn.execute(
            "INSERT INTO frame_marks(box,dir_name,camera,frame_index,seconds,purpose,note) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(box,dir_name,camera,frame_index) DO UPDATE SET "
            "seconds=excluded.seconds,purpose=excluded.purpose,note=excluded.note",
            (box, dir_name, camera, index, seconds, purpose, note))
        conn.commit()
    finally:
        conn.close()


def remove_frame_mark(box, dir_name, camera, index):
    conn = _open_conn()
    try:
        conn.execute("DELETE FROM frame_marks WHERE box=? AND dir_name=? AND camera=? AND frame_index=?",
                     (box, dir_name, camera, index))
        conn.commit()
    finally:
        conn.close()


def frame_departure(box, dir_name, camera, index, seconds=None):
    conn = _open_conn()
    try:
        with conn:
            key = (box, dir_name, camera, index)
            if seconds is None:
                conn.execute("DELETE FROM frame_departures WHERE box=? AND dir_name=? AND camera=? AND frame_index=?", key)
            else:
                conn.execute("INSERT INTO frame_departures(box,dir_name,camera,frame_index,seconds) VALUES(?,?,?,?,?) "
                             "ON CONFLICT(box,dir_name,camera,frame_index) DO UPDATE SET seconds=excluded.seconds",
                             (*key, seconds))
    finally:
        conn.close()


def report_vehicle_change(box, name, camera, index, seconds, digest):
    conn = _open_conn()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            key = box, name, camera, index
            previous = conn.execute("SELECT frame_sha256 FROM frame_vehicle_changes "
                                    "WHERE box=? AND dir_name=? AND camera=? AND frame_index=?", key).fetchone()
            if previous:
                if previous[0] != digest:
                    raise ValueError("Здесь уже отмечен кадр другой версии видео.")
                return
            conn.execute("INSERT INTO frame_vehicle_changes(box,dir_name,camera,frame_index,seconds,frame_sha256) "
                         "VALUES(?,?,?,?,?,?)", (*key, seconds, digest))
    finally:
        conn.close()


def withdraw_vehicle_change(box, name, camera, index):
    key = box, name, camera, index
    conn = _open_conn()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            where = "WHERE box=? AND dir_name=? AND camera=? AND frame_index=?"
            if conn.execute("SELECT 1 FROM frame_vehicle_changes "+where+" AND resolved_at IS NOT NULL", key).fetchone():
                raise ValueError("По этой отметке заезды уже разделены.")
            conn.execute("DELETE FROM frame_vehicle_changes "+where, key)
    finally:
        conn.close()


def resolve_vehicle_change(conn, box, name, camera, index, resolved_dir, resolved_frame_index=0, resolved_camera=None):
    """Link a verified repair to its original report, in the repair transaction."""
    target_camera = resolved_camera or camera
    if not resolved_dir or target_camera not in ("front","rear","grid") or resolved_frame_index < 0:
        raise ValueError("Укажите файл и кадр нового заезда.")
    target = resolved_dir, target_camera, resolved_frame_index
    cursor = conn.execute("UPDATE frame_vehicle_changes SET resolved_dir=?,resolved_camera=?,resolved_frame_index=?,"
                          "resolved_at=COALESCE(resolved_at,CURRENT_TIMESTAMP) WHERE box=? AND dir_name=? AND camera=? "
                          "AND frame_index=? AND (resolved_dir IS NULL OR (resolved_dir=? AND resolved_camera=? AND resolved_frame_index=?))",
                          (*target,box,name,camera,index,*target))
    if cursor.rowcount != 1:
        raise ValueError("Отметка отсутствует или связана с другим заездом.")


def vehicle_change_reports(status="pending", names=None):
    constraints, args = [], []
    if status != "all":
        constraints.append("resolved_at IS NULL" if status == "pending" else "resolved_at IS NOT NULL")
    if names is not None:
        if not names:
            return []
        constraints.append("dir_name IN (" + ",".join("?" for _ in names) + ")")
        args.extend(names)
    query = "SELECT *,CASE WHEN resolved_at IS NULL THEN 'pending' ELSE 'resolved' END AS status FROM frame_vehicle_changes"
    if constraints:
        query += " WHERE " + " AND ".join(constraints)
    conn = _open_conn()
    try:
        return [dict(row) for row in conn.execute(query+" ORDER BY reported_at,dir_name,seconds,camera",args)]
    finally:
        conn.close()


def get_for_retraining(limit: int = 200) -> list:
    """Сессии, помеченные оператором для отправки в переобучение."""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM sessions WHERE is_for_retraining = 1 "
        "ORDER BY start_time DESC LIMIT ?",
        (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


# ============================================================
# API Logs
# ============================================================

def log_api_call(endpoint: str, method: str, status_code: int, duration_ms: float):
    """Логирует API вызов."""
    conn = _get_conn()
    if conn.in_transaction:
        # Лог не должен коммитить или откатывать изменения другого вызова.
        raise sqlite3.ProgrammingError("API logging requires an idle connection")
    with conn:
        conn.execute(
            "INSERT INTO api_logs (endpoint, method, status_code, duration_ms) VALUES (?, ?, ?, ?)",
            (endpoint, method, status_code, duration_ms)
        )


def get_api_stats(hours: int = 24) -> dict:
    """Статистика API за N часов."""
    conn = _get_conn()
    rows = conn.execute("""
        SELECT endpoint, method,
               COUNT(*) as calls,
               AVG(duration_ms) as avg_ms,
               SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END) as errors
        FROM api_logs
        WHERE timestamp >= datetime('now', 'localtime', ?)
        GROUP BY endpoint, method
        ORDER BY calls DESC
    """, (f"-{hours} hours",)).fetchall()
    return [dict(r) for r in rows]


# ============================================================
# Health Checks
# ============================================================

def log_health(component: str, status: str, message: str = ""):
    """Записывает результат проверки здоровья."""
    conn = _get_conn()
    conn.execute(
        "INSERT INTO health_checks (component, status, message) VALUES (?, ?, ?)",
        (component, status, message)
    )
    conn.commit()


def get_latest_health() -> list:
    """Последний статус каждого компонента."""
    conn = _get_conn()
    rows = conn.execute("""
        SELECT component, status, message, timestamp
        FROM health_checks h1
        WHERE id = (
            SELECT MAX(id) FROM health_checks h2
            WHERE h2.component = h1.component
        )
        ORDER BY component
    """).fetchall()
    return [dict(r) for r in rows]


# ============================================================
# Миграция: импорт существующих meta.json в БД
# ============================================================

def import_existing_sessions(boxes: dict):
    """Импортирует все существующие сессии из папок в БД."""
    import json
    import re as re_mod
    count = 0
    re_session_dir = re_mod.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}_")

    for bnum, box_dir in boxes.items():
        if not box_dir.exists():
            continue
        for d in sorted(box_dir.iterdir()):
            if not d.is_dir() or not re_session_dir.match(d.name):
                continue
            meta_path = d / "meta.json"
            if not meta_path.exists():
                continue
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                upsert_session(meta, bnum, d.name, str(d))
                count += 1
            except (json.JSONDecodeError, OSError):
                continue

    print(f"[DB] Импортировано {count} сессий в {DB_PATH.name}")
    return count


# Автоинициализация при импорте
init_db()
