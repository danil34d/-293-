#!/usr/bin/env python3
"""
Standalone OCR для сессии мойки (Nomeroff-net).
Запуск: python ocr_session.py --dir "D:\...\бокс1\2026-04-13_15-30_track00_бокс1"

Сэмплирует кадры на ЗАЕЗД (первые 10%) и ВЫЕЗД (последние 10%),
распознаёт номер через Nomeroff-net, голосует за самый частый.
Результат пишет в meta.json.
"""

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path

import cv2

from candidate_evidence import TRAILER, attach_partial_frames, prepare_readings, stream_signatures
from ocr_utils import (
    normalize_plate, smart_correct, validate_plate,
    choose_plate,
    VALID_OVERRIDE_MIN_VOTES, VALID_OVERRIDE_MARGIN,
)

# ============================================================
# Константы
# ============================================================

# Позиции сэмплирования (доля от длительности видео)
ENTRY_POINTS = [0.02, 0.04, 0.06, 0.08, 0.10]   # заезд
EXIT_POINTS  = [0.90, 0.92, 0.94, 0.96, 0.98]    # выезд  # неоднозначно или нет совпадений
# 🔥 ДОБАВЛЕНО: абсолютные секунды покрывают окно 15-90с, где часто виден номер
# на фронт-камере (момент когда машина подъезжает). Раньше для длинных сессий
# относительные точки 0.02 = 30+ сек пропускали этот момент.
ENTRY_ABSOLUTE_SEC = [15, 20, 25, 30, 45, 60]
EXIT_ABSOLUTE_SEC_FROM_END = [-60, -45, -30, -25, -20, -15]
OCR_LOCK_FILENAME = ".ocr.lock"


def get_ocr_lock_path(session_dir: Path) -> Path:
    return session_dir / OCR_LOCK_FILENAME


def acquire_ocr_lock(session_dir: Path) -> Path | None:
    """Берёт эксклюзивный lock на OCR этой сессии."""
    lock_path = get_ocr_lock_path(session_dir)
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return None

    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(f"pid={os.getpid()}\nstarted_at={time.time():.3f}\n")

    return lock_path


def release_ocr_lock(lock_path: Path | None):
    if not lock_path:
        return
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass


# ============================================================
# PlateReader (Nomeroff-net)
# ============================================================

def load_plate_pipeline(image_loader='cv2'):
    """Load the local Nomeroff model for file paths or in-memory RGB frames."""
    os.environ['KMP_DUPLICATE_LIB_OK'] = 'TRUE'
    import torch
    original_load = torch.load
    def load_checkpoint(*args, **kwargs):
        kwargs.setdefault('weights_only', False)
        return original_load(*args, **kwargs)
    torch.load = load_checkpoint
    from nomeroff_net import pipeline
    return pipeline('number_plate_detection_and_reading', image_loader=image_loader)


class PlateReader:
    def __init__(self):
        self._nomeroff = None
        self._loaded = False

    def _ensure_loaded(self):
        if self._loaded:
            return
        print("[OCR] Загрузка Nomeroff-net...")
        self._nomeroff = load_plate_pipeline()
        print("[OCR] Nomeroff-net OK")
        self._loaded = True

    def read_plate(self, frame):
        """Nomeroff-net: детекция + OCR на полном кадре.
        Returns (plate_text, confidence, bbox_or_None).
        bbox = [x1, y1, x2, y2] в пикселях кадра."""
        self._ensure_loaded()
        import tempfile, os
        tmp_name = None
        try:
            tmp = tempfile.NamedTemporaryFile(suffix='.jpg', delete=False)
            tmp_name = tmp.name
            cv2.imwrite(tmp_name, frame)
            tmp.close()

            from nomeroff_net.tools import unzip
            result = self._nomeroff([tmp_name])
            (_, bboxs, _, _, _, _, _, confidences, texts) = unzip(result)

            if texts and texts[0]:
                for idx, (txt_list, conf_list) in enumerate(zip(texts, confidences)):
                    for j, (txt, confs) in enumerate(zip(txt_list, conf_list)):
                        normalized = normalize_plate(txt)
                        corrected = normalized if TRAILER.fullmatch(normalized) else smart_correct(normalized)
                        avg_conf = sum(confs) / len(confs) if confs else 0
                        if len(corrected) >= 6:
                            bbox = None
                            try:
                                if bboxs and idx < len(bboxs) and bboxs[idx] is not None and j < len(bboxs[idx]):
                                    bb = bboxs[idx][j]
                                    bbox = [int(bb[0]), int(bb[1]), int(bb[2]), int(bb[3])]
                            except (IndexError, TypeError, ValueError):
                                pass
                            return corrected, round(avg_conf, 3), bbox
        except Exception as e:
            print(f"  [NF] ошибка: {e}")
        finally:
            # 🔥 ФИКС 2026-05-14: гарантированная очистка tempfile даже при exception.
            # Раньше при ошибке Nomeroff-net tempfile оставался в %TEMP% (мусор).
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        return None, 0, None


# ============================================================
# Enhance plate crop (фикс 2026-05-04 — улучшение читаемости)
# ============================================================

def enhance_plate_crop(crop_bgr, target_height=120):
    """Улучшение читаемости crop номера для UI и людей.

    Pipeline:
    1. Upscale до целевой высоты через Lanczos (резкие края, не размывает)
    2. CLAHE на L-канале LAB → улучшает контраст в тенях/пересветах
    3. Unsharp mask → подчёркивает границы букв

    Не меняет соотношение сторон. Для номера 4.6:1 финальный размер ~552x120.

    🔥 2026-08-08: target_height стал параметром. Кроп с ненадёжной рамкой
    берётся с широкими полями, номер занимает в нём малую часть — и при
    прежнем фиксированном 120px увеличение вовсе не срабатывало (кроп уже
    был выше). Такому кропу нужен больший таргет, иначе оператор не прочитает.
    """
    import numpy as np
    h, w = crop_bgr.shape[:2]
    if h < 5 or w < 5:
        return crop_bgr  # слишком маленький — не трогаем

    TARGET_HEIGHT = target_height
    scale = TARGET_HEIGHT / h if h < TARGET_HEIGHT else 1.0
    if scale > 1.0:
        new_w = int(w * scale)
        crop_bgr = cv2.resize(crop_bgr, (new_w, TARGET_HEIGHT), interpolation=cv2.INTER_LANCZOS4)

    # 2. CLAHE на L-канале (увеличивает локальный контраст)
    lab = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
    l_enhanced = clahe.apply(l)
    enhanced = cv2.cvtColor(cv2.merge([l_enhanced, a, b]), cv2.COLOR_LAB2BGR)

    # 3. Unsharp mask (подчёркивает границы)
    blurred = cv2.GaussianBlur(enhanced, (0, 0), sigmaX=1.5)
    sharpened = cv2.addWeighted(enhanced, 1.6, blurred, -0.6, 0)

    return sharpened


# ============================================================
# DB-sync (фикс 2026-05-04)
# ============================================================

def _sync_to_db(session_dir: Path):
    """🔥 ФИКС 2026-05-04: после OCR обновить carwash.db, иначе dashboard
    видит старое (NULL) даже когда meta.json уже содержит правильный номер.

    Раньше auto_ocr_bridge запускал ocr_session.py напрямую, обновлял meta.json,
    но в SQLite оставалось NULL — потому что dashboard.upsert_session() не
    вызывался. Эта функция читает meta + делает upsert.
    """
    try:
        import db
        meta_path = session_dir / "meta.json"
        if not meta_path.exists():
            return
        with open(str(meta_path), "r", encoding="utf-8") as f:
            meta = json.load(f)
        # Извлекаем box и dir_name из имени папки: 2026-05-04_HH-MM_track00_бокс<N>
        dir_name = session_dir.name
        box_match = re.search(r'бокс(\d+)$', dir_name)
        box = int(box_match.group(1)) if box_match else 1
        db.upsert_session(meta, box, dir_name, str(session_dir))
        plate = meta.get("plate_number")
        print(f"[OCR] DB sync: dir_name={dir_name}, plate={plate}")
    except Exception as e:
        # Не падаем если БД недоступна — meta.json и файлы уже сохранены
        print(f"[OCR] DB sync skipped: {e}")


# ============================================================
# Основная логика OCR сессии
# ============================================================

def _save_partial_result(session_dir: Path, meta, core, details, conf_by_text):
    """Save a regionless suggestion, never an automatically accepted plate.

    choose_plate(partial_core) returns a synthesized core, not necessarily one
    of the OCR readings. Keep its evidence separate from a previous full plate
    (including that plate's votes, confidence and images). Both OCR modes use
    this path and report False: this attempt did not find a complete number.
    """
    sources = details["core_sources"]
    candidate = {
        "text": core, "votes": details["core_votes"],
        "conf": round(max((conf_by_text.get(text, 0.0) for text in sources), default=0.0), 3),
        "partial": True,
    }
    attach_partial_frames(candidate, sources, meta.get("plate_candidates", []))
    meta["plate_partial"] = {**candidate, "sources": list(sources)}
    # Existing dashboard versions read these candidate lists. The suggestion
    # remains editable and is visibly invalid under the full-plate format.
    previous = meta.get("plate_candidates", [])
    meta["plate_candidates"] = [candidate] + [
        c for c in previous if c["text"] != core and not c.get("review_only")
    ][:4] + [c for c in previous if c.get("review_only")][:5]
    meta["plate_invalid_candidates"] = [
        {"text": c["text"], "votes": c["votes"]}
        for c in meta["plate_candidates"][:3]
    ]
    if not (meta.get("plate_number") or "").strip():
        meta["plate_number"] = None
        meta["plate_confidence"] = 0
        meta["plate_votes"] = 0
        meta["plate_rejected_reason"] = "partial_core"
    meta["ocr_done"] = True
    with open(session_dir / "meta.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    print(f"[OCR] PARTIAL_CORE: {core} — регион не прочитан; сохранена подсказка оператору")
    _sync_to_db(session_dir)
    return False


def _clear_partial_result(meta):
    """A newly accepted full number supersedes the previous partial suggestion."""
    if "plate_partial" in meta or meta.get("plate_rejected_reason") == "partial_core":
        meta.pop("plate_partial", None)
        meta.pop("plate_invalid_candidates", None)
        if meta.get("plate_rejected_reason") == "partial_core":
            meta.pop("plate_rejected_reason", None)


def _defer_vehicle_role(session_dir, meta):
    """Keep operator-visible observations without assigning an unverified truck plate."""
    meta["ocr_done"] = True
    meta["plate_role_unverified"] = True
    if not meta.get("plate_number"):
        meta["plate_number"] = None
        meta["plate_confidence"] = 0
        meta["plate_votes"] = 0
        meta["plate_rejected_reason"] = "plate_role_unverified"
    with (session_dir / "meta.json").open("w", encoding="utf-8") as handle:
        json.dump(meta, handle, ensure_ascii=False, indent=2)
    _sync_to_db(session_dir)
    return False


def standard_sample_indices(total_frames, fps):
    indices = {int(total_frames * point) for point in ENTRY_POINTS + EXIT_POINTS}
    indices.update(int(sec * fps) for sec in ENTRY_ABSOLUTE_SEC)
    indices.update(total_frames + int(sec * fps) for sec in EXIT_ABSOLUTE_SEC_FROM_END)
    return sorted(i for i in indices if 0 <= i < total_frames)


def read_early_truck_plate(path, reader, already_checked):
    """Check the front bumper on entry; require corroboration on distinct frames."""
    cap = cv2.VideoCapture(str(path))
    readings = []
    try:
        fps = cap.get(cv2.CAP_PROP_FPS)
        count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if not (0 < fps <= 240 and count > 0):
            return []
        checked = set(already_checked)
        # Recorder prepends up to three seconds before this visit starts.
        first_frame = round(4 * fps)

        def check(index):
            if index in checked or not first_frame <= index < count:
                return
            checked.add(index)
            if not cap.set(cv2.CAP_PROP_POS_FRAMES, index):
                return
            ok, frame = cap.read()
            if not ok or frame is None:
                return
            plate, confidence, bbox = reader.read_plate(frame)
            if plate and bbox and validate_plate(plate):
                exact = index if cap.get(cv2.CAP_PROP_POS_FRAMES) == index + 1 else None
                readings.append((index, (plate, confidence, frame, "front", bbox, exact)))

        # One sample per second. Refine at most two distinct candidate plates,
        # giving competitors the same chance to collect evidence.
        for sec in range(4, 15):
            check(round(sec * fps))
        seeds = {}
        for index, (plate, *_) in readings:
            seeds.setdefault(plate, index)
        if len(seeds) > 2:
            return []
        for index in seeds.values():
            for offset in (-.4, -.2, .2, .4):
                check(index + round(offset * fps))
        counts = Counter(obs[0] for _, obs in readings)
        # Preserve the existing OCR publication and crop checks, with a
        # stricter gate for this optional pass than for the ordinary samples.
        if not counts:
            return []
        ranked = counts.most_common()
        if (ranked[0][1] < VALID_OVERRIDE_MIN_VOTES
                or (len(ranked) > 1 and ranked[0][1] < VALID_OVERRIDE_MARGIN * ranked[1][1])):
            return []
        print(f"[OCR] Ранний въезд: {ranked[0][0]}, подтверждений на разных кадрах: {ranked[0][1]}")
        return [obs for _, obs in readings]
    except (OSError, ValueError, cv2.error) as error:
        print(f"[OCR] Early front pass unavailable: {error}")
        return []
    finally:
        cap.release()


def run_ocr(session_dir: Path):
    meta_path = session_dir / "meta.json"
    if not meta_path.exists():
        print(f"[OCR] meta.json не найден: {meta_path}")
        return False

    with open(str(meta_path), "r", encoding="utf-8") as f:
        meta = json.load(f)

    # Порядок камер зависит от класса:
    # truck/bus → front первый (прицеп закрывает задний номер)
    # car → rear первый (легковая проезжает мимо задней камеры на выезде)
    vehicle_class = meta.get("vehicle_class", "truck")
    if vehicle_class == "car":
        video_order = ["rear.mp4", "front.mp4"]
    else:
        video_order = ["front.mp4", "rear.mp4"]
    all_plates = []  # (plate_text, confidence, frame, cam_name, bbox, frame_index)
    reader = PlateReader()
    front_checked = set()

    for video_name in video_order:
        video_path = session_dir / video_name
        if not video_path.exists():
            continue

        cam_name = "front" if "front" in video_name else "rear"
        print(f"[OCR] Обработка {video_name}...")

        # 🔥 ФИКС 2026-05-14: try/finally гарантирует release() даже при exception.
        # Раньше при ошибке в cap.set/read мы делали continue без release →
        # video handle оставался открытым → один из источников зомби.
        cap = None
        try:
            cap = cv2.VideoCapture(str(video_path))
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            fps = cap.get(cv2.CAP_PROP_FPS) or 5
            if total_frames < 10:
                continue

            # 🔥 НАБОР ИНДЕКСОВ КАДРОВ: относительные + абсолютные секунды.
            # Абсолютные критичны для длинных сессий (>5 мин), где относительные
            # точки 0.02-0.10 пропускают окно ~15-30с когда машина подъезжает
            # и её передний номер чётко виден.
            for frame_idx in standard_sample_indices(total_frames, fps):
                if not cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx):
                    continue
                ret, frame = cap.read()
                if not ret or frame is None:
                    continue

                if cam_name == "front":
                    front_checked.add(frame_idx)
                plate, conf, bbox = reader.read_plate(frame)
                if plate:
                    exact = frame_idx if cap.get(cv2.CAP_PROP_POS_FRAMES) == frame_idx + 1 else None
                    all_plates.append((plate, conf, frame.copy(), cam_name, bbox, exact))
                    print(f"  кадр {frame_idx} ({frame_idx/fps:.0f}s): {plate} (conf={conf:.0%})")
        except Exception as e:
            print(f"[OCR] Ошибка {video_name}: {e}")
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass

    # A truck can pass below the front camera before the first absolute
    # sample (15 s). Rescue only a genuinely empty run on an unassigned visit.
    if (not any(p[3] == "front" and not TRAILER.fullmatch(p[0]) for p in all_plates)
            and not (meta.get("plate_number") or "").strip()
            and vehicle_class == "truck" and (session_dir / "front.mp4").is_file()):
        all_plates.extend(read_early_truck_plate(session_dir / "front.mp4", reader, front_checked))

    if not all_plates:
        # 🔥 ФИКС 2026-07-31: НЕ затирать уже найденный номер неудачной попыткой.
        # Раньше повторный прогон, не нашедший ничего, обнулял plate_number в
        # meta.json и выходил БЕЗ _sync_to_db. Дашборд читает номер из meta —
        # оператор видел «Номер», хотя номер был распознан, лежал в БД, а
        # plate_crop.jpg оставался на диске (случай 2026-07-29_18-23, А000АА00).
        prev_plate = (meta.get("plate_number") or "").strip()
        if prev_plate:
            print(f"[OCR] Номер не распознан в этом прогоне, "
                  f"сохраняем прежний результат: {prev_plate}")
            meta["ocr_done"] = True
            meta["last_empty_attempt"] = time.strftime("%Y-%m-%d %H:%M:%S")
        else:
            print("[OCR] Номер не распознан")
            meta["plate_number"] = None
            meta["plate_confidence"] = 0
            meta["ocr_done"] = True
        with open(str(meta_path), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        _sync_to_db(session_dir)
        return bool(prev_plate)

    all_plates, candidates, role_conflict = prepare_readings(all_plates, vehicle_class == "truck")

    # 🔥 ФИКС 2026-05-03: Голосование с защитой от ADR-табличек / стикеров / рекламы.
    # 🔥 ФИКС 2026-05-04: Stability check — отбрасываем галлюцинации на радиаторах/решётках.
    # Если на 5+ кадрах OCR даёт >3 разных результатов — это паттерн (не реальный номер).
    # Реальный номер машины даёт стабильные результаты на соседних кадрах. Радиатор/сетка
    # каждый раз даёт новые буквы и цифры с высокой confidence — классическая галлюцинация.
    # 🔥 ФИКС 2026-07-30: решение вынесено в ocr_utils.choose_plate — одна точка для
    # std и deep, покрыта регрессионными тестами (test_plate_voting.py). Пороги и их
    # обоснование: 11-OCR-КАЧЕСТВО/10-РЕШЕНИЯ-И-ПОРОГИ.md. Правя пороги — правь тест.
    plate_counts = Counter(p[0] for p in all_plates)
    valid_plates = {p: c for p, c in plate_counts.items() if validate_plate(p)}
    invalid_top = plate_counts.most_common(1)[0][0] if plate_counts else None

    # 🔥 2026-07-31 (редизайн, этап 0): полный список кандидатов с confidence —
    # пишется ВСЕГДА (и при принятом номере, и при отброшенном). UI показывает
    # «×4 · 100%» и клавиши 1–9 в режиме разбора. Старый ключ
    # plate_invalid_candidates остаётся в reject-ветках для совместимости.
    # 🔥 2026-08-08: запоминаем результат ПРЕДЫДУЩЕГО прогона ДО перезаписи
    # plate_candidates — иначе сравнивать силу доказательств будет не с чем.
    prev_plate = (meta.get("plate_number") or "").strip()
    # Сила прежнего результата берётся из ОТДЕЛЬНОГО поля plate_votes, а не из
    # plate_candidates: список кандидатов перезаписывается каждым прогоном, и
    # доказательства сохранённого номера размывались бы с каждым запуском —
    # на втором прогоне защита переставала работать (поймано 08.08 на 05.08 07-42).
    prev_votes = int(meta.get("plate_votes") or 0)
    if not prev_votes:
        for _c in (meta.get("plate_candidates") or []):
            if _c.get("text") == prev_plate:
                prev_votes = int(_c.get("votes") or 0)
                break

    conf_by_text = {}
    for p in all_plates:
        conf_by_text[p[0]] = max(conf_by_text.get(p[0], 0.0), p[1])
    meta["plate_candidates"] = candidates
    meta["ocr_evidence_streams"] = stream_signatures(session_dir, candidates)
    if role_conflict or not all_plates:
        return _defer_vehicle_role(session_dir, meta)
    meta.pop("plate_role_unverified", None)

    winner_plate, decision_reason, decision_details = choose_plate(
        plate_counts, total_readings=len(all_plates), profile="std"
    )
    if decision_reason == "partial_core":
        return _save_partial_result(
            session_dir, meta, winner_plate, decision_details, conf_by_text
        )
    winner_is_valid = bool(winner_plate and validate_plate(winner_plate))

    if decision_reason == "hallucination":
        print(f"[OCR] ⚠ STABILITY CHECK FAILED: {decision_details['unique']} разных результатов "
              f"на {len(all_plates)} кадрах, топ '{invalid_top}' = "
              f"{plate_counts[invalid_top]}/{len(all_plates)} ({decision_details['top_ratio']:.0%})")
        print(f"[OCR] ⚠ Это паттерн (радиатор / решётка / сетка), не реальный номер. ОТБРАСЫВАЕМ ВСЁ.")
    elif decision_reason == "valid_override":
        print(f"[OCR] ✓ STABILITY CHECK обойдён: разброс большой "
              f"({decision_details['unique']} вариантов, топ {decision_details['top_ratio']:.0%}), "
              f"но '{winner_plate}' валиден и ведёт {decision_details['winner_votes']}:"
              f"{decision_details['runner_up_votes']} — принимаем")
    elif decision_reason == "no_valid_format":
        print(f"[OCR] ⚠ Найдено {len(all_plates)} OCR-результатов, но НИ ОДИН не валидный формат")
        print(f"[OCR] ⚠ Топ невалидный: {invalid_top!r} ({plate_counts[invalid_top]} раз) — возможно ADR-табличка / реклама / стикер")

    # Из всех вхождений победителя берём кадр с лучшей confidence (если winner есть)
    if winner_plate:
        winner_entries = [(p[1], p[2], p[3], p[4]) for p in all_plates if p[0] == winner_plate]
        winner_entries.sort(key=lambda x: -x[0])
        best_conf, best_frame, best_cam, best_bbox = winner_entries[0]

        # 🔥 ФИКС 2026-05-04: BBOX shape validation
        # Российский номерной знак — длинный прямоугольник с пропорцией ~5:1 (520×112мм).
        # Если bbox квадратный (≈1:1) — это скорее всего НЕ номер (плитка, радиатор, окно).
        # 🔥 2026-05-25: aspect=1.7..6.5 (раньше было 2.0..6.5). Снизил нижнюю границу
        # потому что на дальних кадрах (35×19 пикселей) Nomeroff может вернуть bbox
        # с aspect 1.7-2.0 из-за округления пикселей и захвата левой/правой рамки.
        # Также: если winner stable — не отвергать, это сильный сигнал реального
        # номера даже при странном bbox.
        #
        # 🔥 ФИКС 2026-08-08: критерий стабильности переписан. Было
        # `votes >= 5 И доля > 50%` — та же структурная ошибка, что чинили 30.07
        # в анти-галлюцинационном фильтре: критерием взята ДОЛЯ, хотя значимы
        # абсолютное число прочтений и отрыв от второго места. OCR читает номер
        # семейством близких вариантов (А000АА00 / А000АА00 / А000АА00 — одна
        # машина), доля лидера падает ниже половины, и исключение не срабатывало.
        # Замер за июль-август: так потеряно 8 валидных номеров, среди них
        # прочитанные 18 и 25 раз подряд.
        # Новое правило совпадает с ocr_utils.choose_plate: валидный формат +
        # >=3 голосов + двукратный отрыв. Решётка радиатора такого не даёт —
        # там варианты идут по одному-двум без лидера.
        bbox_approx = False  # рамка признана ненадёжной → кроп берём с запасом
        if best_bbox:
            bw = best_bbox[2] - best_bbox[0]
            bh = best_bbox[3] - best_bbox[1]
            aspect = bw / bh if bh > 0 else 0
            winner_votes = plate_counts[winner_plate]
            top_ratio = winner_votes / len(all_plates) if all_plates else 0
            # отрыв — только против ВАЛИДНЫХ конкурентов: мусор вроде '000S02'
            # не должен блокировать номер (см. ocr_utils.choose_plate)
            runner_up = max([c for p, c in plate_counts.items()
                             if p != winner_plate and validate_plate(p)], default=0)
            winner_stable = (
                winner_is_valid
                and winner_votes >= VALID_OVERRIDE_MIN_VOTES
                and winner_votes >= runner_up * VALID_OVERRIDE_MARGIN
            )

            if aspect < 1.7 or aspect > 6.5:
                if winner_stable:
                    print(f"[OCR] ⚠ BBOX SHAPE WARN: {bw}x{bh} aspect={aspect:.2f}, "
                          f"но '{winner_plate}' валиден и ведёт {winner_votes}:{runner_up} "
                          f"({winner_votes}/{len(all_plates)}) — ПРИНИМАЕМ, кроп с запасом")
                    # 🔥 ФИКС 2026-08-08 (вечер): раньше здесь стояло best_bbox = None,
                    # и plate_crop.jpg не сохранялся вовсе. API отдаёт кроп по цепочке
                    # plate_crop → plate → thumbnail, поэтому оператору показывался
                    # ПОЛНЫЙ КАДР под подписью «Номер машины (крупный план)» — проверить
                    # по нему номер невозможно. Рамке не доверяем, но кроп с большим
                    # запасом полей всё равно во много раз полезнее общего плана.
                    bbox_approx = True
                else:
                    print(f"[OCR] ⚠ BBOX SHAPE FAIL: {bw}x{bh} aspect={aspect:.2f} (норма 1.7-6.5)")
                    print(f"[OCR] ⚠ Winner '{winner_plate}' только {winner_votes}/{len(all_plates)} "
                          f"({top_ratio:.0%}) голосов — недостаточно стабильно. ОТБРАСЫВАЕМ.")
                    meta["plate_number"] = None
                    meta["plate_confidence"] = 0
                    meta["plate_invalid_candidates"] = [
                        {"text": txt, "votes": cnt} for txt, cnt in plate_counts.most_common(3)
                    ]
                    meta["plate_rejected_reason"] = f"bbox_shape_fail: {bw}x{bh} aspect={aspect:.2f}"
                    meta["ocr_done"] = True
                    with open(str(meta_path), "w", encoding="utf-8") as f:
                        json.dump(meta, f, ensure_ascii=False, indent=2)
                    _sync_to_db(session_dir)
                    return False

        votes = plate_counts[winner_plate]
        total = len(all_plates)
        print(f"[OCR] НОМЕР: {winner_plate} (conf={best_conf:.0%}, valid=True, "
              f"голосов={votes}/{total}, камера={best_cam}, bbox={best_bbox})")

        # Keep the accepted number and its saved pictures in sync on a weaker retry.
        if prev_plate and prev_plate != winner_plate and prev_votes > votes:
            meta["plate_conflict"] = {
                "kept": prev_plate, "kept_votes": prev_votes,
                "rejected": winner_plate, "rejected_votes": votes,
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            meta["ocr_done"] = True
            with meta_path.open("w", encoding="utf-8") as handle:
                json.dump(meta, handle, ensure_ascii=False, indent=2)
            _sync_to_db(session_dir)
            return True

        # Сохраняем plate.jpg
        plate_img_path = session_dir / "plate.jpg"
        ok, buf = cv2.imencode('.jpg', best_frame, [cv2.IMWRITE_JPEG_QUALITY, 92])
        if ok:
            with open(str(plate_img_path), 'wb') as f:
                f.write(buf.tobytes())

        # Сохраняем plate_crop.jpg (с enhance: Lanczos upscale + CLAHE + Unsharp)
        if best_bbox:
            x1, y1, x2, y2 = best_bbox
            h, w = best_frame.shape[:2]
            # Ненадёжной рамке даём широкие поля: настоящий номер почти наверняка
            # рядом, и лучше показать оператору область с запасом, чем весь бокс.
            pad_ratio_x, pad_ratio_y = (2.0, 1.2) if bbox_approx else (0.3, 0.3)
            pad_x = int((x2 - x1) * pad_ratio_x)
            pad_y = int((y2 - y1) * pad_ratio_y)
            crop = best_frame[max(0, y1 - pad_y):min(h, y2 + pad_y),
                              max(0, x1 - pad_x):min(w, x2 + pad_x)]
            if crop.size > 0:
                # у кропа с запасом номер занимает малую часть — тянем сильнее
                enhanced = enhance_plate_crop(crop, target_height=360 if bbox_approx else 120)
                crop_path = session_dir / "plate_crop.jpg"
                ok, buf = cv2.imencode('.jpg', enhanced, [cv2.IMWRITE_JPEG_QUALITY, 95])
                if ok:
                    with open(str(crop_path), 'wb') as f:
                        f.write(buf.tobytes())
                print(f"[OCR] plate_crop.jpg сохранён {crop.shape[1]}x{crop.shape[0]} → enhanced {enhanced.shape[1]}x{enhanced.shape[0]}")
        # 🔥 ФИКС 2026-08-08: повторный прогон НЕ идемпотентен — сэмплируются
        # другие кадры, и слабый прогон может перебить сильный ДРУГИМ номером.
        # Реальный случай: сессия 05.08 07-42 имела А000АА00 ×25, повторный
        # прогон дал А000АА00 ×7 (другая буква) и затёр запись.
        # Правило: если раньше был ДРУГОЙ номер, набравший больше голосов —
        # оставляем прежний, а расхождение помечаем для оператора.
        # prev_plate / prev_votes сняты выше, ДО перезаписи plate_candidates
        _clear_partial_result(meta)
        meta["plate_number"] = winner_plate
        meta["plate_confidence"] = round(best_conf, 3)
        if best_bbox:
            meta["plate_bbox"] = best_bbox
        meta.pop("plate_rejected_reason", None)
        meta["plate_crop_approx"] = bool(bbox_approx)
        meta["plate_votes"] = votes
    else:
        # Только мусор — записываем null, но логируем кандидатов для отладки
        meta["plate_number"] = None
        meta["plate_confidence"] = 0
        # Топ-3 невалидных кандидатов в meta для UI и будущего ручного ввода
        meta["plate_invalid_candidates"] = [
            {"text": txt, "votes": cnt} for txt, cnt in plate_counts.most_common(3)
        ]
    meta["ocr_done"] = True
    with open(str(meta_path), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    print("[OCR] meta.json обновлён")
    _sync_to_db(session_dir)
    return winner_plate is not None


# ============================================================
# CLI
# ============================================================

def _hard_exit(code: int) -> None:
    """🔥 ФИКС 2026-05-14: жёсткий выход через os._exit вместо sys.exit.

    Зачем: PyTorch / Nomeroff-net / OpenCV / CUDA создают background threads
    (DataLoader workers, OpenMP pool, CUDA context, ONNX runtime thread pool).
    sys.exit бросает SystemExit и Python ждёт завершения всех non-daemon потоков
    при shutdown → процесс висит ЧАСАМИ как зомби (с двумя PID на компонент:
    venv-shim C:\\ocr-venv\\Scripts\\python.exe + worker C:\\Program Files\\Python311\\python.exe).
    Каждый такой зомби тянет cmd.exe + conhost.exe (по 2 окна), отсюда «много терминалов».

    os._exit обрывает процесс немедленно без cleanup background threads. Здесь это
    безопасно — все важные побочные эффекты (meta.json, plate.jpg, SQLite upsert, lock)
    уже сделаны на этой точке.
    """
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(code)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OCR номера для сессии мойки")
    parser.add_argument("--dir", required=True, help="Путь к папке сессии")
    args = parser.parse_args()

    session_dir = Path(args.dir)
    if not session_dir.exists():
        print(f"[OCR] Папка не найдена: {session_dir}")
        _hard_exit(1)

    lock_path = acquire_ocr_lock(session_dir)
    if lock_path is None:
        print(f"[OCR] Уже выполняется для сессии: {session_dir.name}")
        _hard_exit(0)

    t0 = time.time()
    exit_code = 1
    try:
        success = run_ocr(session_dir)
        print(f"[OCR] Время: {time.time() - t0:.1f}с")
        exit_code = 0 if success else 1
    except Exception as e:
        import traceback
        print(f"[OCR] Фатальная ошибка: {e}")
        traceback.print_exc()
        exit_code = 2
    finally:
        release_ocr_lock(lock_path)
        _hard_exit(exit_code)
