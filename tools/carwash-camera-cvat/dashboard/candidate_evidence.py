"""Camera-scoped OCR observations and exact frame references for archive review."""
import hashlib
from collections import Counter
from pathlib import Path
import re

from ocr_utils import normalize_plate, try_fix_region, try_restore_plate, upgrade_regions, validate_plate
from session_diagnostics import frame_sources, read_archive_frame, read_json, session_path


CAMERAS = ("front", "rear")
SIDE_FILE = "ocr_frame_evidence.json"
MAX_FRAMES = 4
TRAILER = re.compile(r"^[АВЕКМНОРСТУХ]{2}[0-9]{6,7}$")


def _correct_group(readings):
    hints = [p[0] for p in readings]
    fixed = [(try_fix_region(try_restore_plate(p[0], hints)), *p[1:]) for p in readings]
    return upgrade_regions(fixed)


def prepare_readings(readings, separate):
    """Return eligible readings, all visible candidates and a camera conflict flag.

    Each original tuple holds (text, confidence, frame, camera, bbox, frame_index, ...).
    Character and region restoration operate only within a compatible group.
    """
    if separate:
        front = _correct_group([p for p in readings if p[3] == "front"])
        rear = _correct_group([p for p in readings if p[3] == "rear"])
        main = [p for p in front if not TRAILER.fullmatch(p[0])]
        main_texts = {p[0] for p in main if validate_plate(p[0])}
        rear_texts = {p[0] for p in rear if validate_plate(p[0])}
        conflict = bool(main_texts and (rear_texts - main_texts))
        stages = [(front, "front", False), (rear, "rear", True)]
    else:
        main = _correct_group(readings)
        conflict = False
        stages = [(main, None, False)]

    candidates = []
    for group, camera, review_only in stages:
        counts = Counter(p[0] for p in group)
        for text, votes in counts.most_common(5):
            occurrences = [p for p in group if p[0] == text]
            occurrences.sort(key=lambda p: -p[1])
            candidate = {"text": text, "votes": votes, "conf": round(occurrences[0][1], 3)}
            if camera:
                candidate["camera"] = camera
            if review_only or conflict or (separate and TRAILER.fullmatch(text)):
                candidate["review_only"] = True
            frames = []
            seen = set()
            first_cameras = {}
            for p in occurrences:
                if p[5] is not None:
                    first_cameras.setdefault(p[3], p)
            for p in [*first_cameras.values(), *occurrences]:
                key = (p[3], p[5])
                if p[5] is None or key in seen:
                    continue
                seen.add(key)
                ref = {"camera": p[3], "frame_index": p[5], "kind": "ocr"}
                if p[4] is not None and len(p[4]) == 4:
                    ref["bbox"] = list(map(int, p[4]))
                frames.append(ref)
                if len(frames) == MAX_FRAMES:
                    break
            candidate["frames"] = frames
            candidates.append(candidate)
    return main, candidates, conflict


def stream_signatures(folder, candidates):
    cameras = {r["camera"] for c in candidates for r in c.get("frames", [])}
    signatures = {}
    for camera in cameras:
        if camera not in CAMERAS:
            continue
        video = folder / (camera + ".mp4")
        try:
            stat = video.stat()
            signatures[camera] = [stat.st_size, stat.st_mtime_ns]
        except OSError:
            pass
    return signatures


def attach_partial_frames(candidate, sources, candidates):
    """A synthesized partial points to the actual readings that support it."""
    rows = [row for row in candidates if row["text"] in sources and not row.get("review_only")]
    seen, frames = set(), []
    for row in sorted(rows, key=lambda c: -c.get("conf", 0)):
        for ref in row.get("frames", []):
            key = (ref["camera"], ref["frame_index"])
            if key in seen:
                continue
            seen.add(key)
            frames.append({**ref, "reading": row["text"]})
            if len(frames) == MAX_FRAMES:
                break
        if len(frames) == MAX_FRAMES:
            break
    if frames:
        candidate["frames"] = frames


def find_candidate_frames(box_dir, dir_name, text):
    """Fast read only. Old clips without verified positions return an empty list."""
    folder = session_path(box_dir, dir_name)
    plate = normalize_plate(text)
    if not 2 <= len(plate) <= 12:
        return []
    meta = read_json(folder / "meta.json")
    if not meta:
        return []
    candidates = meta.get("plate_candidates") or meta.get("plate_invalid_candidates") or []
    if not isinstance(candidates, list):
        return []
    matches = [c for c in candidates if isinstance(c, dict) and c.get("text") == plate]
    if not matches:
        return []
    modern = [ref for row in matches if isinstance(row.get("frames"), list)
              for ref in row["frames"][:MAX_FRAMES]]
    if not modern and not (folder / SIDE_FILE).is_file():
        return []
    signatures = meta.get("ocr_evidence_streams") or {}
    available = frame_sources(box_dir, dir_name)

    def display_ref(ref, kind):
        if not isinstance(ref, dict):
            return None
        camera, index = ref.get("camera"), ref.get("frame_index")
        if camera not in CAMERAS or type(index) is not int:
            return None
        if not 0 <= index < available.get(camera, {}).get("frames", 0):
            return None
        result = {"camera": camera, "frame_index": index, "kind": kind}
        box = ref.get("bbox")
        if isinstance(box, list) and len(box) == 4 and all(type(n) is int for n in box):
            result["bbox"] = box
        if isinstance(ref.get("reading"), str):
            result["reading"] = ref["reading"][:12]
        return result

    found = []
    for ref in modern:
        verified = display_ref(ref, "ocr")
        if not verified:
            continue
        camera = verified["camera"]
        video = folder / (camera + ".mp4")
        try:
            stat = video.stat()
        except OSError:
            continue
        if isinstance(signatures, dict) and signatures.get(camera) == [stat.st_size, stat.st_mtime_ns]:
            found.append(verified)
    if found:
        return found
    side = read_json(folder / SIDE_FILE)
    if side.get("version") != 1 or side.get("session") != dir_name:
        return []
    recovered = side.get("readings")
    if not isinstance(recovered, dict) or not isinstance(recovered.get(plate), list):
        return []
    # Hash the exact lossless display image; replacing the archive invalidates the link.
    for ref in recovered[plate][:MAX_FRAMES]:
        result = display_ref(ref, "recovered")
        if not result:
            continue
        png = read_archive_frame(box_dir, dir_name, result["camera"], result["frame_index"])
        if png and hashlib.sha256(png).hexdigest() == ref.get("png_sha256"):
            found.append(result)
    return found


def recover_archive_readings(folder):
    """Replay original standard samples locally. Matching text is re-observation, not an original receipt."""
    import os
    # This maintenance entry point is independent from any running recorder or scheduled OCR.
    os.environ.update(CUDA_VISIBLE_DEVICES="-1", OMP_NUM_THREADS="2", MKL_NUM_THREADS="2",
                      OPENBLAS_NUM_THREADS="2", KMP_DUPLICATE_LIB_OK="TRUE")
    import cv2
    import torch
    from ocr_session import PlateReader, standard_sample_indices

    folder = Path(folder).resolve()
    meta = read_json(folder / "meta.json")
    candidates = meta.get("plate_candidates") or meta.get("plate_invalid_candidates") or []
    wanted = {c["text"] for c in candidates if isinstance(c, dict) and isinstance(c.get("text"), str)}
    if not wanted:
        raise ValueError("В архивной карточке нет вариантов OCR.")
    streams = frame_sources(folder.parent, folder.name)
    torch.set_num_threads(2)
    cv2.setNumThreads(1)
    reader = PlateReader()
    reader._ensure_loaded()
    by_text = {}
    archived_frame = folder / "plate.jpg"
    saved = None
    if archived_frame.is_file() and not archived_frame.is_symlink():
        saved = archived_frame.read_bytes()
    for camera in CAMERAS:
        if camera not in streams:
            continue
        info = streams[camera]
        cap = cv2.VideoCapture(str(folder / (camera + ".mp4")), cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, 1])
        try:
            for i in standard_sample_indices(info["frames"], info["fps"]):
                if not cap.set(cv2.CAP_PROP_POS_FRAMES, i):
                    continue
                ok, image = cap.read()
                if not ok or cap.get(cv2.CAP_PROP_POS_FRAMES) != i + 1:
                    continue
                text, conf, box = reader.read_plate(image)
                if text not in wanted:
                    continue
                ok, png = cv2.imencode(".png", image, [cv2.IMWRITE_PNG_COMPRESSION, 1])
                if not ok:
                    continue
                ref = {"camera": camera, "frame_index": i, "png_sha256": hashlib.sha256(png).hexdigest()}
                if box is not None:
                    ref["bbox"] = list(map(int, box))
                if saved is not None and text == meta.get("plate_number"):
                    for quality in (92, 90):
                        ok, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, quality])
                        if ok and jpeg.tobytes() == saved:
                            ref["matches_plate_jpg"] = True
                            break
                by_text.setdefault(text, []).append((conf, ref))
        finally:
            cap.release()
    readings = {}
    for text, rows in by_text.items():
        rows.sort(key=lambda pair: (not pair[1].get("matches_plate_jpg"), -pair[0]))
        readings[text] = [ref for _, ref in rows[:MAX_FRAMES]]
    return {"version": 1, "session": folder.name, "readings": readings}


if __name__ == "__main__":
    import argparse
    import json
    import os
    import tempfile
    parser = argparse.ArgumentParser(description="Найти реальные кадры для старых вариантов OCR.")
    parser.add_argument("--session", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="Отдельный файл ocr_frame_evidence.json")
    args = parser.parse_args()
    if args.output.name != SIDE_FILE:
        parser.error("--output должен оканчиваться на " + SIDE_FILE)
    result = recover_archive_readings(args.session)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.output.parent, delete=False) as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
        tmp = Path(handle.name)
    try:
        os.replace(tmp, args.output)
    finally:
        tmp.unlink(missing_ok=True)
    print(json.dumps(result, ensure_ascii=False))
