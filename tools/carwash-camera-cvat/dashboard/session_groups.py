"""Read-only presentation of merged sessions; never changes stored OCR results."""
from datetime import datetime

from ocr_utils import validate_plate


def _timestamp(value):
    if not value:
        return None
    for fmt in ("%Y-%m-%d_%H-%M-%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(value[:19], fmt)
        except ValueError:
            pass
    return None


def enrich_session_groups(sessions):
    """Add group duration and an unambiguous plate with its source segment."""
    result = [dict(s) for s in sessions]
    children = {}
    for s in result:
        if s.get("merged_into"):
            key = (s.get("box"), s["merged_into"], s.get("merge_group_id"))
            children.setdefault(key, []).append(s)
    for main in result:
        if not main.get("merge_group_id") or main.get("merged_into"):
            continue
        key = (main.get("box"), main["dir_name"], main["merge_group_id"])
        members = [main] + children.get(key, [])
        main["aggregated_count"] = len(members)
        main["aggregated_duration_sec"] = sum(s.get("duration_sec", 0) or 0 for s in members)
        starts = [_timestamp(s.get("start")) for s in members]
        ends = [_timestamp(s.get("end")) for s in members]
        if all(starts) and all(ends) and max(ends) >= min(starts):
            main["aggregated_elapsed_sec"] = (max(ends) - min(starts)).total_seconds()

        # Explicit corrections take priority. Conflicting OCR numbers stay visible
        # in the segments; do not invent a group winner from a close vote.
        corrected = [s for s in members if s.get("corrected_plate")]
        sources = corrected or [s for s in members if validate_plate(s.get("plate_number") or "")]
        field = "corrected_plate" if corrected else "plate_number"
        numbers = {s[field] for s in sources}
        main["group_plate_conflict"] = len(numbers) > 1
        if len(numbers) == 1:
            source = max(sources, key=lambda s: s.get("plate_confidence", 0) or 0)
            main["group_plate_number"] = source[field]
            main["group_plate_source_dir"] = source["dir_name"]
    return result
