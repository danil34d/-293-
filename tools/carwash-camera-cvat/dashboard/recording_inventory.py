"""Read-only recording catalogue. Filesystem sizes are logical, not reclaimable bytes.

No camera/ML imports, DB migrations, writes or deletion operations. A container's
tree_bytes includes its dated children; bytes excludes them, so totals add up.
"""
from datetime import date, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from urllib.parse import quote

from session_groups import enrich_session_groups

SESSION_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})(?:-\d{2})?_")
VIDEOS = {".mp4", ".avi", ".mkv", ".ts", ".mov"}
DB_FIELDS = ("box", "dir_name", "is_negative", "corrected_plate", "merged_into",
             "merge_group_id", "is_for_retraining", "retrain_reason", "merge_kind")
UNKNOWN_TRAINING = {"annotation": "unknown", "dataset": "unknown", "training": "unknown"}


def read_training_evidence(boxes, evidence_path=None):
    """Historical audit only: bind it to its root and the exact saved report.

    Do not infer current folder lineage from a name or from the audit's date.
    The inventory digest identifies the audited snapshot, not today's scan.
    """
    path = Path(evidence_path) if evidence_path else Path(__file__).with_name("recording_training_evidence.json")
    try:
        if _linked(path.lstat()) or path.stat().st_size > 128 * 1024:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            return None
        if (not isinstance(data.get("facts"), list) or not all(isinstance(item, str) for item in data["facts"])
                or not isinstance(data.get("scope"), str)):
            return None
        date.fromisoformat(data["checked_date"])
        expected_root = os.path.normcase(os.path.abspath(data["box_root"]))
        if not any(os.path.normcase(os.path.abspath(root)) == expected_root for root in boxes.values()):
            return None
        report = path.with_name("recording_training_audit.md")
        if _linked(report.lstat()) or report.stat().st_size > 1024 * 1024:
            return None
        if hashlib.sha256(report.read_bytes()).hexdigest() != data["report_sha256"]:
            return None
        if not re.fullmatch(r"[a-f0-9]{64}", data["inventory_sha256"]):
            return None
        data["current_contents_reverified"] = False
        data["report_url"] = "/api/recordings/training-report"
        return data
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _linked(info):
    # Junctions also cross the selected root on Windows.
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) and value >= 0 else 0
    except (TypeError, ValueError):
        return 0


def _text(value):
    return value if isinstance(value, str) else ""


def read_overrides(db_path):
    """Read only the existing schema; never create an absent database."""
    if db_path is None:
        return {}, False, "База групп не указана"
    path = Path(db_path)
    if not path.is_file() or _linked(path.lstat()):
        return {}, False, "База групп недоступна"
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            conn.row_factory = sqlite3.Row
            columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
            required = {"box", "dir_name", "merged_into", "merge_group_id"}
            if not required <= columns:
                return {}, False, "В базе нет полей группировки"
            selected = [name for name in DB_FIELDS if name in columns]
            rows = conn.execute("SELECT " + ",".join(selected) + " FROM sessions").fetchall()
            return {(row["box"], row["dir_name"]): dict(row) for row in rows}, True, None
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return {}, False, "Не удалось прочитать базу групп"


def _purpose(entry):
    name = entry["name"].casefold()
    if entry["kind"] == "container":
        if name == "cvat-negatives":
            return "Пакет фоновых кадров для детектора машин; участие в обучении требует связи с манифестом."
        if name == "_analysis_frames":
            return "Рабочие кадры анализа. Пустая папка не занимает место видео; содержимое требует проверки."
        if "эталон" in name:
            return "Эталонные примеры для проверки качества; сохранить для сравнения моделей."
        return "Служебный архив: история записи и исходники для разбора ошибок и отбора кадров."
    if entry["meta_status"] != "ok":
        return "Нет читаемых метаданных. Видео может быть единственным исходником; проверить вручную."
    if entry["is_negative"]:
        return "Отрицательный пример для детектора; отметка не подтверждает разметку или обучение."
    if entry["is_for_retraining"]:
        return "Отобрано для разбора ошибки и переобучения; исходные кадры ещё нужны для проверки."
    if entry["merge_group_id"]:
        return "Фрагмент общей записи; объединение карточек не создаёт резервную копию видео."
    return "Исходная запись для проверки посещения, номера и последующего отбора кадров."


def scan_boxes(boxes, db_path=None, previous=None, now=None):
    """Stat files once, read bounded meta.json, and skip symlinks/reparse points.

    A scan is a moving snapshot while recording continues. It never claims disk
    space can be freed: hardlinks, compression and allocation differ from sizes.
    """
    now = time.time() if now is None else now
    overrides, groups_available, db_warning = read_overrides(db_path)
    entries, errors, skipped, box_totals = [], [], [], {}
    total = {"bytes": 0, "files": 0, "video_bytes": 0, "video_files": 0, "root_bytes": 0}
    old = {item["key"]: item for item in (previous or {}).get("entries", [])}

    def failure(box, rel, exc):
        errors.append({"box": box, "path": rel, "reason": type(exc).__name__})

    def walk(path, box, rel, owner=None):
        entry = None
        match = SESSION_NAME.match(path.name) if rel else None
        if match:
            try:
                date.fromisoformat(match[1])
                if int(match[2]) > 23 or int(match[3]) > 59:
                    match = None
            except ValueError:
                match = None
        if rel and (match or "/" not in rel):
            entry = {"key": str(box) + ":" + rel, "box": box, "path": rel, "name": path.name,
                     "kind": "session" if match else "container", "direct": "/" not in rel,
                     "date": match[1] if match else None, "hour": int(match[2]) if match else None,
                     "bytes": 0, "tree_bytes": 0, "files": 0, "video_files": 0, "video_bytes": 0,
                     "latest_mtime": 0, "meta_status": "missing" if match else "not_applicable",
                     "vehicle_class": "unknown", "plate_number": "", "start": "", "end": "",
                     "duration_sec": 0, "plate_confidence": 0, "corrected_plate": "",
                     "is_negative": False, "is_for_retraining": False, "merged_into": "",
                     "merge_group_id": "", "retrain_reason": "", "media": [], "tags": [],
                     "training": dict(UNKNOWN_TRAINING), "activity": "unknown"}
            entries.append(entry)
            owner = entry
        tree_bytes = 0
        try:
            with os.scandir(path) as scan:
                children = sorted(scan, key=lambda item: item.name)
        except OSError as exc:
            failure(box, rel, exc)
            return 0
        for child in children:
            child_rel = (rel + "/" if rel else "") + child.name
            try:
                info = child.stat(follow_symlinks=False)
                if _linked(info):
                    skipped.append({"box": box, "path": child_rel, "reason": "link_or_reparse"})
                    continue
                if stat.S_ISDIR(info.st_mode):
                    tree_bytes += walk(Path(child.path), box, child_rel, owner)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                size = info.st_size
                tree_bytes += size
                total["bytes"] += size
                total["files"] += 1
                video = Path(child.name).suffix.lower() in VIDEOS
                if video:
                    total["video_bytes"] += size
                    total["video_files"] += 1
                if owner:
                    owner["bytes"] += size
                    owner["files"] += 1
                    owner["latest_mtime"] = max(owner["latest_mtime"], info.st_mtime)
                    if video:
                        owner["video_bytes"] += size
                        owner["video_files"] += 1
                else:
                    total["root_bytes"] += size
                # Media and metadata must belong to this directory, not its descendants.
                if not entry:
                    continue
                if video and size > 0 and entry["kind"] == "session":
                    entry["media"].append({"name": child.name, "bytes": size,
                        "url": "/media/box" + str(box) + "/" + quote(child_rel, safe="/")})
                if child.name != "meta.json" or entry["kind"] != "session":
                    continue
                try:
                    if size > 4 * 1024 * 1024:
                        raise ValueError("oversized metadata")
                    with open(child.path, "r", encoding="utf-8-sig") as stream:
                        meta = json.load(stream)
                    if not isinstance(meta, dict):
                        raise ValueError("metadata must be an object")
                    entry["meta_status"] = "ok"
                    for field in ("vehicle_class", "plate_number", "start", "end"):
                        entry[field] = _text(meta.get(field)) or entry[field]
                    entry["duration_sec"] = _number(meta.get("duration_sec"))
                    entry["plate_confidence"] = _number(meta.get("plate_confidence"))
                    entry["is_negative"] = meta.get("is_negative") in (True, 1)
                except (ValueError, OSError, UnicodeError):
                    entry["meta_status"] = "invalid"
            except OSError as exc:
                failure(box, child_rel, exc)
        if entry:
            entry["tree_bytes"] = tree_bytes
        return tree_bytes

    for box, root in sorted(boxes.items()):
        path = Path(root)
        before = dict(total)
        try:
            info = path.lstat()
            if _linked(info):
                skipped.append({"box": box, "path": "", "reason": "root_link_or_reparse"})
            elif stat.S_ISDIR(info.st_mode):
                walk(path, box, "")
        except OSError as exc:
            failure(box, "", exc)
        box_totals[box] = {key: total[key] - before[key] for key in total}

    for entry in entries:
        if entry["kind"] == "session":
            # DB keys identify root-level records. Same-named archived copies are distinct.
            override = overrides.get((entry["box"], entry["name"])) if entry["direct"] else None
            if override:
                for field in DB_FIELDS[2:]:
                    if field in override and override[field] is not None:
                        entry[field] = override[field]
            prior = old.get(entry["key"])
            if prior and entry["video_bytes"] > prior["video_bytes"] and entry["video_files"]:
                entry["activity"] = "growing"
                entry["tags"].append("active")
            elif entry["video_files"] and not entry["end"] and now - entry["latest_mtime"] < 120:
                entry["activity"] = "possibly_active"
                entry["tags"].append("possibly_active")
            elif entry["video_files"] and not entry["end"]:
                entry["activity"] = "unfinished"
                entry["tags"].append("unfinished")
            if entry["meta_status"] != "ok":
                entry["tags"].append("missing_meta" if entry["meta_status"] == "missing" else "invalid_meta")
            if not entry["direct"]:
                entry["tags"].append("nested")
            if entry["is_negative"]:
                entry["tags"].append("negative")
            if entry["is_for_retraining"]:
                entry["tags"].append("retraining")
            if entry["merge_group_id"] or entry["merged_into"]:
                entry["tags"].append("group")
            if entry["direct"]:
                entry["record_url"] = "/recent?date=" + entry["date"] + "&shift=all"
        entry["purpose"] = _purpose(entry)
        entry["retention"] = "keep"
        entry["retention_reason"] = "Оставить. Удаление требует проверки резервной копии и происхождения кадров."
    mains = {(e["box"], e["name"], e["merge_group_id"]) for e in entries
             if e["kind"] == "session" and e["direct"] and e["meta_status"] == "ok"
             and not e["is_negative"] and e["merge_group_id"] and not e["merged_into"]}
    for entry in entries:
        if entry["merged_into"] and (entry["box"], entry["merged_into"], entry["merge_group_id"]) not in mains:
            entry["tags"].append("orphan_group")
            # The older recent-page grouping hides orphans; direct media stays usable.
            entry.pop("record_url", None)
    return {"entries": entries, "totals": total, "box_totals": box_totals,
            "scanned_at": datetime.fromtimestamp(now).astimezone().isoformat(),
            "scanned_epoch": now, "groups_available": groups_available, "db_warning": db_warning,
            "errors": errors, "skipped": skipped}


def logical_sessions(snapshot):
    """Resolve groups before any date/shift filtering, including overnight groups."""
    fragments = [e for e in snapshot["entries"] if e["kind"] == "session" and e["direct"]
                 and e["meta_status"] == "ok" and not e["is_negative"]]
    sessions = enrich_session_groups([dict(e, dir_name=e["name"]) for e in fragments])
    mains = {(e["box"], e["dir_name"], e["merge_group_id"]) for e in sessions
             if e["merge_group_id"] and not e["merged_into"]}
    # Orphans remain visible; missing/negative main must not erase an existing record.
    logical = [e for e in sessions if not e["merged_into"] or
               (e["box"], e["merged_into"], e["merge_group_id"]) not in mains]
    return logical, fragments


def shift_sessions(snapshot, ranges):
    """Select logical records by existing dashboard shift ranges (date, min, max)."""
    logical, fragments = logical_sessions(snapshot)
    def selected(entry):
        return any(entry["date"] == day and int(first) <= entry["hour"] < int(last)
                   for day, first, last in ranges)
    result = []
    for entry in logical:
        if selected(entry):
            row = dict(entry)
            row["duration_sec"] = entry.get("aggregated_duration_sec", entry["duration_sec"])
            row["start"] = entry["date"] + "T" + entry["name"][11:16].replace("-", ":") + ":00"
            result.append(row)
    return result, sum(selected(entry) for entry in fragments)


def weekly_summary(snapshot, today=None):
    """Seven calendar days; group membership follows the shared presentation API."""
    today = today or date.today()
    physical = [e for e in snapshot["entries"] if e["kind"] == "session"]
    logical, fragments = logical_sessions(snapshot)
    result = []
    for offset in range(6, -1, -1):
        day = today - timedelta(days=offset)
        key = day.isoformat()
        rows = [e for e in logical if e["date"] == key]
        counts = {}
        for entry in rows:
            cls = entry["vehicle_class"]
            counts[cls] = counts.get(cls, 0) + 1
        duration = sum(e.get("aggregated_duration_sec", e["duration_sec"]) for e in rows)
        result.append({"date": key, "weekday": day.strftime("%a"), "count": len(rows),
                       "day_count": sum(8 <= e["hour"] < 20 for e in rows),
                       "night_count": sum(not 8 <= e["hour"] < 20 for e in rows),
                       "total_duration": duration, "avg_duration": duration / len(rows) if rows else 0,
                       "by_class": counts, "fragment_count": sum(e["date"] == key for e in fragments),
                       "physical_folder_count": sum(e["date"] == key for e in physical),
                       "orphan_count": sum(bool(e["merged_into"]) for e in rows),
                       "groups_available": snapshot["groups_available"],
                       "incomplete_scan": bool(snapshot["errors"] or snapshot["skipped"])})
    return result


def query_inventory(snapshot, *, page=1, page_size=25, q="", box=1, kind="all", status="all", sort="date", from_date="", to_date=""):
    if not 1 <= page_size <= 100 or page < 1 or box not in (0, 1, 2) or len(q) > 160:
        raise ValueError("Неверная страница, размер страницы, бокс или поисковая строка")
    if kind not in ("all", "session", "container") or sort not in ("date", "size"):
        raise ValueError("Неверный тип папки или сортировка")
    if status not in ("all", "missing_meta", "invalid_meta", "negative", "retraining", "group", "active", "nested"):
        raise ValueError("Неверный статус")
    for value in (from_date, to_date):
        if value and (len(value) != 10 or date.fromisoformat(value).isoformat() != value):
            raise ValueError("Дата должна быть ГГГГ-ММ-ДД")
    if from_date and to_date and from_date > to_date:
        raise ValueError("Начальная дата позже конечной")
    scope = [e for e in snapshot["entries"] if not box or e["box"] == box]
    scope_totals = snapshot["totals"] if not box else snapshot["box_totals"].get(box, {})
    rows = []
    for entry in scope:
        if kind != "all" and entry["kind"] != kind:
            continue
        if status == "active":
            if entry["activity"] not in ("growing", "possibly_active", "unfinished"):
                continue
        elif status != "all" and status not in entry["tags"]:
            continue
        if q.casefold() not in " ".join(str(entry.get(key, "")) for key in
                                        ("path", "plate_number", "corrected_plate", "merge_group_id")).casefold():
            continue
        if from_date and (not entry["date"] or entry["date"] < from_date):
            continue
        if to_date and (not entry["date"] or entry["date"] > to_date):
            continue
        # A folder's visible weight must include its children. Preserve `bytes`
        # for non-overlapping accounting when sessions and containers coexist.
        rows.append(dict(entry, display_bytes=entry["tree_bytes"] if entry["kind"] == "container" else entry["bytes"]))
    rows.sort(key=lambda e: (e["display_bytes"] if sort == "size" else e["date"] or "", e["path"], e["box"]), reverse=True)
    count = len(rows)
    pages = max(1, math.ceil(count / page_size))
    page = min(page, pages)
    return {"entries": rows[(page - 1) * page_size:page * page_size], "page": page, "page_size": page_size,
            "pages": pages, "matched": count,
            "matched_bytes": sum(e["tree_bytes"] if kind == "container" else e["bytes"] for e in rows),
            "matched_size_basis": "container_tree" if kind == "container" else "unique_owned_files",
            "summary": {"sessions": sum(e["kind"] == "session" for e in scope),
                        "containers": sum(e["kind"] == "container" for e in scope),
                        "bytes": scope_totals.get("bytes", 0), "root_bytes": scope_totals.get("root_bytes", 0),
                        "nested": sum(e["kind"] == "session" and not e["direct"] for e in scope)},
            "totals": snapshot["totals"], "scanned_at": snapshot["scanned_at"],
            "groups_available": snapshot["groups_available"], "db_warning": snapshot["db_warning"],
            "errors": snapshot["errors"][:20], "error_count": len(snapshot["errors"]),
            "skipped": snapshot["skipped"][:20], "skipped_count": len(snapshot["skipped"])}


class InventoryCache:
    def __init__(self, boxes, db_path=None, ttl=60):
        self.boxes, self.db_path, self.ttl = boxes, db_path, ttl
        self._snapshot, self._time = None, 0
        self._lock = threading.Lock()

    def snapshot(self):
        with self._lock:
            if self._snapshot is None or time.monotonic() - self._time >= self.ttl:
                self._snapshot = scan_boxes(self.boxes, self.db_path, self._snapshot)
                self._time = time.monotonic()
            return self._snapshot

    def query(self, **kwargs):
        result = query_inventory(self.snapshot(), **kwargs)
        result["training_evidence"] = read_training_evidence(self.boxes)
        return result

    def invalidate(self):
        with self._lock:
            self._time = float("-inf")

    def weekly(self, today=None):
        return weekly_summary(self.snapshot(), today)

    def shift(self, ranges):
        snapshot = self.snapshot()
        sessions, fragments = shift_sessions(snapshot, ranges)
        return sessions, {"fragment_count": fragments, "groups_available": snapshot["groups_available"],
                          "incomplete_scan": bool(snapshot["errors"] or snapshot["skipped"]),
                          "scanned_at": snapshot["scanned_at"]}
