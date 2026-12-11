"""Evidence-based group diagnostics. No DB imports or writes to recordings."""
import json
import math
import threading
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

import cv2

_decode_slots = threading.BoundedSemaphore(2)
_frame_lock = threading.Lock()
_frame_cache = OrderedDict()
_last_requests = OrderedDict()
_cache_bytes = 0
_max_frame_bytes = 16 * 1024 * 1024


def session_path(box_dir, name):
    if box_dir is None or not name or name in ('.', '..') or any(c in name for c in '/\\:'):
        raise ValueError('invalid session')
    base = Path(box_dir).resolve()
    path = base / name
    if path.is_symlink() or path.resolve().parent != base or path.resolve() != path:
        raise ValueError('session outside box')
    return path


def read_json(path):
    try:
        if path.is_symlink() or path.stat().st_size > 1024 * 1024:
            return {}
        value = json.loads(path.read_text(encoding='utf-8-sig'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def parse_time(value):
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        try:
            return datetime.strptime(str(value), '%Y-%m-%d_%H-%M-%S')
        except ValueError:
            return None


def number(value):
    try:
        x = float(value)
        return x if math.isfinite(x) and x >= 0 else 0.0
    except (ValueError, TypeError):
        return 0.0


def boundary_reason(meta):
    analytics = meta.get('analytics') or {}
    if not isinstance(analytics, dict):
        analytics = {}
    transitions = analytics.get('transitions') or []
    last = transitions[-1] if isinstance(transitions, list) and transitions else {}
    reason = str(last.get('reason', '')) if isinstance(last, dict) else ''
    if 'CAR SWAP' in reason:
        return {'kind': 'car_swap', 'text': 'Программа решила, что машина сменилась: ' + reason,
                'source': 'analytics.transitions',
                'caveat': 'Это решение алгоритма. Реальную смену автомобиля нужно проверить по видео.'}
    exit_reason = str(analytics.get('exit_reason') or '')
    if reason:
        return {'kind': 'recorded_transition', 'text': reason, 'source': 'analytics.transitions', 'caveat': ''}
    if exit_reason and exit_reason != 'normal':
        return {'kind': 'recorded_exit', 'text': exit_reason, 'source': 'analytics.exit_reason', 'caveat': ''}
    return {'kind': 'unknown', 'text': 'Причина закрытия не записана.', 'source': None,
            'caveat': 'По величине паузы нельзя определить, выезжала ли машина или пропала детекция.'}


def pending_fragments(boxes, start, end):
    result = []
    if not start or not end:
        return result
    for box, base in boxes.items():
        if not base.exists():
            continue
        for path in base.iterdir():
            if not path.name[:10] >= start.date().isoformat() or not path.name[:10] <= end.date().isoformat():
                continue
            try:
                path = session_path(base, path.name)
            except ValueError:
                continue
            review = read_json(path/'review.json')
            a, b = parse_time(review.get('start')), parse_time(review.get('end'))
            if a and b and a <= end and b >= start:
                urls = {cam: f'/media/box{box}/{quote(path.name)}/{cam}.mp4'
                        for cam in ('front', 'rear') if (path/f'{cam}.mp4').is_file()}
                result.append({'box': box, 'dir_name': path.name, 'start_iso': a.isoformat(),
                               'duration_sec': number(review.get('duration_sec')),
                               'reason': str(review.get('reason') or ''), 'videos': urls})
    return result


def build_diagnosis(group_id, rows, boxes):
    members = []
    for row in rows:
        try:
            path = session_path(boxes.get(row['box']), row['dir_name'])
        except ValueError:
            continue
        meta = read_json(path/'meta.json')
        start = parse_time(meta.get('start'))
        duration = number(meta.get('duration_sec'))
        end = parse_time(meta.get('end'))
        if not end and start:
            end = start + timedelta(seconds=duration)
        members.append({
            'dir_name': row['dir_name'], 'box': row['box'],
            'start_iso': start.isoformat() if start else None,
            'end_iso': end.isoformat() if end else None,
            'end_source': 'meta.end' if parse_time(meta.get('end')) else 'start + duration',
            'duration_sec': duration, 'plate_number': meta.get('plate_number') or row.get('plate_number'),
            'corrected_plate': row.get('corrected_plate'), 'is_main': not row.get('merged_into'),
            'yolo_detections': number(meta.get('yolo_detections')), 'reason': boundary_reason(meta),
            'has_grid': (path/'grid.mp4').is_file(),
        })
    members.sort(key=lambda m: m['start_iso'] or '')
    gaps = []
    for a,b in zip(members, members[1:]):
        if not a['end_iso'] or not b['start_iso']:
            continue
        gap = (parse_time(b['start_iso'])-parse_time(a['end_iso'])).total_seconds()
        def frame_url(m, edge):
            return f"/api/sessions/boundary/{m['box']}/{quote(m['dir_name'])}/{edge}" if m['has_grid'] else None
        gaps.append({'from_dir': a['dir_name'], 'to_dir': b['dir_name'], 'gap_sec': round(gap,1),
                     'hint': a['reason']['text'], 'reason_source': a['reason']['source'],
                     'caveat': a['reason']['caveat'],
                     'from_frame_url': frame_url(a, 'end'), 'to_frame_url': frame_url(b, 'start'),
                     'from_yolo_detections': a['yolo_detections'], 'to_yolo_detections': b['yolo_detections']})
    main = next((m for m in members if m['is_main']), None)
    starts = [parse_time(m['start_iso']) for m in members if m['start_iso']]
    ends = [parse_time(m['end_iso']) for m in members if m['end_iso']]
    start, end = min(starts, default=None), max(ends, default=None)
    relevant_boxes = {m['box']: boxes[m['box']] for m in members}
    return {'group_id': group_id, 'members': members, 'gaps': gaps,
            'main_dir_name': main['dir_name'] if main else None,
            'plate': (main['corrected_plate'] or main['plate_number']) if main else None,
            'box': main['box'] if main else None,
            'group_start_iso': start.isoformat() if start else None,
            'group_end_iso': end.isoformat() if end else None,
            'total_duration_sec': sum(m['duration_sec'] for m in members),
            'pending_fragments': pending_fragments(relevant_boxes, start, end),
            'timing_note': 'Пауза рассчитана по времени сессий. Фактическое время кадра смотрите на часах камеры. Отсутствие файла не доказывает пустой бокс.'}


@lru_cache(maxsize=32)
def _boundary_cached(filename, size, mtime_ns, edge):
    path = Path(filename)
    with _decode_slots:
        cap = cv2.VideoCapture(filename)
        try:
            count, fps = cap.get(cv2.CAP_PROP_FRAME_COUNT), cap.get(cv2.CAP_PROP_FPS)
            if not math.isfinite(count) or not math.isfinite(fps) or count < 1 or fps <= 0:
                return None
            indexes = [0] if edge == 'start' else [max(0, int(count)-1-int(fps*t)) for t in (0, .2, .5, 1)]
            for index in indexes:
                cap.set(cv2.CAP_PROP_POS_FRAMES, index)
                ok, frame = cap.read()
                if not ok:
                    continue
                if frame.shape[1] > 1280:
                    frame = cv2.resize(frame, (1280, round(frame.shape[0]*1280/frame.shape[1])))
                ok, encoded = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 90])
                stat = path.stat()
                if ok and (stat.st_size, stat.st_mtime_ns) == (size, mtime_ns):
                    return encoded.tobytes()
                return None
        finally:
            cap.release()
    return None


def read_boundary_jpeg(box_dir, name, edge):
    if edge not in ('start', 'end'):
        raise ValueError('invalid edge')
    path = session_path(box_dir, name)
    video = path/'grid.mp4'
    if not (path/'meta.json').is_file() or not video.is_file() or video.is_symlink() or video.resolve().parent != path:
        return None
    try:
        stat = video.stat()
        return _boundary_cached(str(video), stat.st_size, stat.st_mtime_ns, edge)
    except (OSError, cv2.error):
        return None


def _archived_video(folder, camera):
    if camera not in ("front", "rear", "grid"):
        raise ValueError("unknown camera")
    video = folder / (camera + ".mp4")
    meta = folder / "meta.json"
    if meta.is_file() and not meta.is_symlink() and video.is_file() and video.resolve() == video:
        return video
    return None


@contextmanager
def _open_for_review(video):
    with _decode_slots:
        cap = cv2.VideoCapture(str(video), cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, 1])
        try:
            yield cap
        finally:
            cap.release()


@lru_cache(maxsize=128)
def _video_info(video, size, mtime_ns):
    # Recovered or replaced archive files get a new cache key.
    with _open_for_review(video) as cap:
        if not cap.isOpened():
            return None
        count = number(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = number(cap.get(cv2.CAP_PROP_FPS))
        if count >= 1 and fps > 0:
            return {"frames": int(count), "fps": fps}
    return None


def frame_sources(box_dir, name):
    folder = session_path(box_dir, name)
    sources = {}
    for cam in ("front", "rear", "grid"):
        if cam == "grid" and sources:
            break  # Prefer the original camera streams. Older visits may only have a grid.
        try:
            video = _archived_video(folder, cam)
            if video:
                stat = video.stat()
                info = _video_info(video, stat.st_size, stat.st_mtime_ns)
                if info:
                    sources[cam] = info
        except (OSError, cv2.error):
            continue
    return sources


def read_archive_frame(box_dir, name, camera, index):
    global _cache_bytes
    folder = session_path(box_dir, name)
    if index < 0:
        raise ValueError("negative frame")
    try:
        video = _archived_video(folder, camera)
        if not video:
            return None
        stat = video.stat()
        revision = (video, stat.st_size, stat.st_mtime_ns, stat.st_ino)
        with _frame_lock:
            previous = _last_requests.pop(revision, None)
            _last_requests[revision] = index
            if len(_last_requests) > 8:
                _last_requests.popitem(last=False)
            key = (revision, index)
            if key in _frame_cache:
                _frame_cache.move_to_end(key)
                return _frame_cache[key]
        info = _video_info(video, stat.st_size, stat.st_mtime_ns)
        if not info or index >= info["frames"]:
            return None
        # Neighbouring steps amortize an H.264 keyframe seek. A large jump decodes only
        # the requested frame. All file handles close before the archive can be moved.
        step = index - previous if previous is not None else 0
        first = max(0, index - 3) if step == -1 else index
        last = min(info["frames"] - 1, index + 3) if step == 1 else index
        batch = {}
        with _open_for_review(video) as cap:
            if first and not cap.set(cv2.CAP_PROP_POS_FRAMES, first):
                return None
            for pos in range(first, last + 1):
                ok, frame = cap.read()
                if not ok or cap.get(cv2.CAP_PROP_POS_FRAMES) != pos + 1:
                    break
                ok, png = cv2.imencode(".png", frame, [cv2.IMWRITE_PNG_COMPRESSION, 1])
                if ok:
                    batch[pos] = png.tobytes()
        after = video.stat()
        if (video, after.st_size, after.st_mtime_ns, after.st_ino) != revision:
            return None
        with _frame_lock:
            for pos, data in batch.items():
                key = (revision, pos)
                if key not in _frame_cache and len(data) <= _max_frame_bytes:
                    _frame_cache[key] = data
                    _cache_bytes += len(data)
            while _cache_bytes > _max_frame_bytes or len(_frame_cache) > 64:
                _cache_bytes -= len(_frame_cache.popitem(last=False)[1])
        return batch.get(index)
    except (OSError, cv2.error):
        return None
