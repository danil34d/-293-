"""Index evidence of a possible vehicle change inside a completed recorder file."""
import re
import os
from pathlib import Path
from threading import Lock


FOLDER = re.compile(r"^\s*Папка: (\d{4}-\d\d-\d\d_\d\d-\d\d_\S+)")
SAMPLE = re.compile(r"^(\d\d:\d\d:\d\d).*? \| (OCCUPIED|WASHING|EXITING) .*?Rear-absent: (\d+)с")


class RecorderLog:
    def __init__(self):
        self.offset = 0
        self.folder = None
        self.last_absent = None
        self.saw_vehicle = False
        self.intervals = {}
        self.signature = None

    def line(self, text):
        opened = FOLDER.match(text)
        if opened or ("завершена" in text and "Сессия #" in text):
            self.folder = opened[1] if opened else None
            self.last_absent = None
            self.saw_vehicle = False
            return
        match = SAMPLE.search(text) if self.folder else None
        if not match:
            return
        clock, state, seconds = match.groups()
        if int(seconds) >= 30 and self.saw_vehicle:
            self.last_absent = clock
        elif int(seconds) <= 2 and state == "OCCUPIED":
            if self.last_absent:
                self.intervals.setdefault(self.folder, []).append((self.last_absent, clock))
                self.last_absent = None
            self.saw_vehicle = True

    def refresh(self, path):
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            signature = stat.st_dev, stat.st_ino
            if self.signature != signature or stat.st_size < self.offset:
                self.__init__()
            self.signature = signature
            stream.seek(self.offset)
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                self.line(line.decode("utf-8", "replace"))
                self.offset = stream.tell()


class BoundaryReview:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.logs = {}
        self.lock = Lock()

    def attach(self, rows):
        if not rows:
            return
        by_box = {}
        for row in rows:
            if not (row.get("archive_split") or row.get("merged_into") or row.get("is_dismissed")):
                by_box.setdefault(row["box"], {})[row["dir_name"]] = row
        with self.lock:
            for box, sessions in by_box.items():
                dates = [s[:10] for s in sessions]
                files = sorted(self.directory.glob(f"бокс{box}_????-??-??.log"))
                previous = [p for p in files if p.stem[-10:] < min(dates)]
                relevant = previous[-1:] + [p for p in files if min(dates) <= p.stem[-10:] <= max(dates)]
                for path in relevant:
                    log = self.logs.setdefault(path, RecorderLog())
                    try:
                        log.refresh(path)
                    except OSError:
                        continue
                    for name, row in sessions.items():
                        intervals = log.intervals.get(name)
                        if intervals:
                            row["boundary_windows"] = [{"from": a, "to": b} for a, b in intervals]
