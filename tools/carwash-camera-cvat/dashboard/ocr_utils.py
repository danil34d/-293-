"""
Общие утилиты для работы с российскими номерными пластинами.
Используется в: ocr_session.py, record_cars_v3.py
"""

import re

# ============================================================
# Константы для российских номеров (формат: А123БВ77)
# ============================================================

VALID_CYR = 'АВЕКМНОРСТУХ'

# Латиница → Кириллица (визуально похожие буквы)
LAT_TO_CYR = dict(zip('ABEKMHOPCTYX', VALID_CYR))
LAT_TO_CYR['V'] = 'У'   # V → У
LAT_TO_CYR['U'] = 'У'   # U → У

# Цифра → Буква (для позиций где ожидается буква)
# 🔥 Добавлено 2026-05-25 после диагностики сессии 22.05 23:12 В371Е772:
# OCR читал позицию 5 как «7» — должна быть буква. 7 визуально похож на Т.
DIGIT_TO_LETTER = {
    '0': 'О', '8': 'В', '6': 'В',
    '2': 'Р', '4': 'Н', '3': 'Е',
    '7': 'Т',  # 🔥 2026-05-25
    '1': 'Т',  # «1» визуально как «Т» (палочка с засечкой) — фрагмент Т
    '5': 'В',  # Иногда «5» как «В» (округлый верх) — фрагмент В
}

# Буква → Цифра (для позиций где ожидается цифра)
LETTER_TO_DIGIT = {
    'О': '0', 'O': '0', 'В': '8', 'B': '8', 'З': '3',
    'Ч': '4', 'Z': '7', 'I': '1', 'L': '1', 'S': '5', 'G': '6',
}

# Известные 3-значные регионы РФ (расширено 2026-05-25 после диагностики
# случая А000АА00 → OCR обрезал до А000АА00 потому что 550 отсутствовал).
REGIONS_3DIGIT = {
    102, 113, 116, 118, 121, 122, 123, 124, 125, 126,
    134, 136, 138, 142, 150, 152, 154, 156, 159,
    161, 163, 164, 174, 178, 186,
    190, 193, 196, 197, 198, 199,
    550, 555, 590,                                        # 🔥 добавлены 2026-05-25
    702, 716, 725, 750, 763, 774, 777, 790, 797, 799,
    977,
}


# ============================================================
# Функции нормализации
# ============================================================

def normalize_plate(text):
    """Убирает спецсимволы, переводит латиницу в кириллицу."""
    text = text.upper().strip()
    text = re.sub(r'[^A-ZА-Я0-9]', '', text)
    return ''.join(LAT_TO_CYR.get(c, c) for c in text)


def smart_correct(text):
    """Позиционная коррекция: буква↔цифра по позиции в номере А123БВ77."""
    if len(text) < 8:
        return text
    result = list(text)
    # Позиция 0: должна быть буква
    if result[0].isdigit() and result[0] in DIGIT_TO_LETTER:
        result[0] = DIGIT_TO_LETTER[result[0]]
    # Позиции 1-3: должны быть цифры
    for pos in [1, 2, 3]:
        if pos < len(result) and result[pos] in LETTER_TO_DIGIT:
            result[pos] = LETTER_TO_DIGIT[result[pos]]
    # Позиции 4-5: должны быть буквы
    for pos in [4, 5]:
        if pos < len(result) and result[pos] in DIGIT_TO_LETTER:
            result[pos] = DIGIT_TO_LETTER[result[pos]]
    # Позиции 6+: регион — цифры
    for pos in range(6, len(result)):
        if result[pos] in LETTER_TO_DIGIT:
            result[pos] = LETTER_TO_DIGIT[result[pos]]
    return ''.join(result)


def validate_plate(text):
    """Проверка формата: А123БВ77 или А123БВ777."""
    return bool(re.match(r'^[АВЕКМНОРСТУХ]\d{3}[АВЕКМНОРСТУХ]{2}\d{2,3}$', text))


# 🔥 2026-08-14: ядро номера без региона — «М043АН» из «А000АА00».
# Понадобилось после сессии 2026-08-14_10-17_track00_бокс1: грузовик А000АА00
# прочитан как М043АНР7 — семь знаков из восьми верны, шестёрка в регионе
# принята за «Р». validate_plate такое не пропускает, и результат отбрасывался
# целиком: оператор видел два мусорных варианта вместо почти готового ответа.
PLATE_CORE_RE = re.compile(r'^([АВЕКМНОРСТУХ]\d{3}[АВЕКМНОРСТУХ]{2})')


def extract_core(text):
    """Ядро номера, если оно на месте. Иначе None.

    Ядро — первые 6 знаков российского номера: буква, три цифры, две буквы.
    Регион (2-3 цифры) сюда не входит намеренно: именно он чаще всего и
    ломается, потому что стоит с краю знака, а у грузовиков — вообще на
    второй строке квадратной плашки.
    """
    if not text:
        return None
    m = PLATE_CORE_RE.match(text)
    return m.group(1) if m else None


def try_restore_plate(text, hint_plates=None):
    """Восстановление обрезанной первой буквы (8 символов → 9).
    Использует подсказки из других прочтений или единственный валидный вариант."""
    if len(text) != 8 or not text[0].isdigit():
        return text
    if hint_plates:
        for p_text in hint_plates:
            if len(p_text) == 9 and p_text[1:] == text and p_text[0] in VALID_CYR:
                return p_text
    candidates = [letter + text for letter in VALID_CYR if validate_plate(letter + text)]
    if len(candidates) == 1:
        return candidates[0]
    return text


def try_fix_region(text):
    """Если номер с 2-значным регионом, попробовать расширить до 3-значного.
    Расширяет только если есть ровно один подходящий 3-значный регион."""
    m = re.match(r'^([АВЕКМНОРСТУХ]\d{3}[АВЕКМНОРСТУХ]{2})(\d{2})$', text)
    if not m:
        return text
    base, reg2 = m.group(1), m.group(2)
    candidates = []
    for d in '123456789':
        reg3 = int(d + reg2)
        if reg3 in REGIONS_3DIGIT:
            candidates.append(base + str(reg3))
    if len(candidates) == 1:
        return candidates[0]
    return text


def upgrade_regions(plates):
    """🔥 ПЕРЕСМОТРЕНО 2026-05-25 (после диагностики А000АА00 → ошибочно стало 113):

    Раньше: если есть и 2-значный (13) и 3-значный (113) вариант одной базы,
    заменяли ВСЕ 2-значные на 3-значный. Это давало систематическую ошибку —
    OCR чаще ДОБАВЛЯЕТ лишний шум-символ в регион чем теряет реальный.

    Теперь: апгрейдим до 3-значного ТОЛЬКО ЕСЛИ 3-значных голосов >= 2-значных
    (consensus). Иначе majority vote в run_ocr сам выберет более частый вариант.
    Это решает А000АА00 case (5×13 vs 1×113 → останется 13) и сохраняет
    защиту для реальных 3-значных регионов с обрезкой первого символа.

    plates: list of (text, conf, frame, cam, bbox) tuples."""
    texts = [p[0] for p in plates]
    from collections import Counter
    counts = Counter(texts)
    upgrade_map = {}
    for t, c3 in counts.items():
        m = re.match(r'^([АВЕКМНОРСТУХ]\d{3}[АВЕКМНОРСТУХ]{2})(\d{3})$', t)
        if not m:
            continue
        base, reg3 = m.group(1), m.group(2)
        short = base + reg3[1:]  # 977 → 77
        if short in counts:
            c2 = counts[short]
            # Consensus: апгрейдим только если 3-значных >= 2-значных
            if c3 >= c2:
                upgrade_map[short] = t
            # Иначе оставляем 2-значный (он выиграет в majority vote)
    if upgrade_map:
        return [(upgrade_map.get(p[0], p[0]),) + p[1:] for p in plates]
    return plates


# ============================================================
# Голосование: какой из прочитанных вариантов считать номером
# ============================================================
# Единая точка принятия решения для ocr_session.py (std) и ocr_session_deep.py (deep).
# Пороги и обоснование каждого — в vault:
#   D:\автомойка\ВАЖНОЕ-АВТОМОЙКА 01\11-OCR-КАЧЕСТВО\10-РЕШЕНИЯ-И-ПОРОГИ.md
# Регрессионные кейсы — в test_plate_voting.py. Менять пороги только вместе с тестом.

VOTING_PROFILES = {
    # std: 10 кадров. Реальный номер даёт стабильные повторы, решётка радиатора — разброс.
    "std":  {"min_samples": 5, "max_variants": 3, "min_top_ratio": 0.30},
    # deep: 29 кадров x 4 аугментации → вариантов объективно больше, пороги мягче.
    "deep": {"min_samples": 5, "max_variants": 5, "min_top_ratio": 0.20},
}

# Исключение из stability check (2026-07-30): валидный по формату лидер с явным отрывом
# не может быть галлюцинацией — решётка не выдаёт один и тот же валидный номер трижды.
VALID_OVERRIDE_MIN_VOTES = 3    # абсолютный минимум голосов
VALID_OVERRIDE_MARGIN = 2.0     # во сколько раз опережает ближайшего конкурента


def choose_plate(plate_counts, total_readings=None, profile="std"):
    """Решает, какой вариант признать номером.

    plate_counts   — Counter/dict {текст: сколько раз прочитан}
    total_readings — всего прочтений (по умолчанию сумма голосов)
    profile        — 'std' | 'deep'

    Возвращает (winner|None, reason, details):
      'valid_winner'   — валидный лидер, всё чисто
      'valid_override' — stability check сработал, но валидный лидер с отрывом → принимаем
      'hallucination'  — разброс вариантов, реального номера нет
      'partial_core'   — ядро прочитано (М043АН), регион нет; вернуть оператору
      'no_valid_format'— читалось что-то (ADR/реклама/стикер), но не номер
      'no_readings'    — прочтений нет вообще
    """
    cfg = VOTING_PROFILES.get(profile, VOTING_PROFILES["std"])
    counts = dict(plate_counts or {})
    details = {"profile": profile, "unique": len(counts), "top_ratio": 0.0,
               "winner_votes": 0, "runner_up_votes": 0}

    if not counts:
        return None, "no_readings", details

    total = total_readings if total_readings is not None else sum(counts.values())
    details["total"] = total

    valid = {p: c for p, c in counts.items() if validate_plate(p)}
    top_text = max(counts, key=counts.get)
    top_ratio = counts[top_text] / total if total else 0.0
    details["top_ratio"] = top_ratio
    details["top_text"] = top_text

    is_hallucination = (
        total >= cfg["min_samples"]
        and len(counts) > cfg["max_variants"]
        and top_ratio < cfg["min_top_ratio"]
    )

    if is_hallucination and valid:
        best = max(valid, key=valid.get)
        votes = valid[best]
        # 🔥 2026-08-08: отрыв считаем только против ВАЛИДНЫХ конкурентов.
        # Мусор не должен блокировать номер: сессия 08.08 15-30 имела
        # А000АА00 ×3 против '000S02' ×2 — единственный валидный кандидат
        # не проходил из-за отрыва к нечитаемой строке. Замер за июль-август:
        # уточнение возвращает 6 номеров из 8 потерянных, оставшиеся 2 —
        # честная ничья двух валидных вариантов, там нужен человек.
        runner_up = max([c for p, c in valid.items() if p != best], default=0)
        details["winner_votes"] = votes
        details["runner_up_votes"] = runner_up
        if votes >= VALID_OVERRIDE_MIN_VOTES and votes >= runner_up * VALID_OVERRIDE_MARGIN:
            return best, "valid_override", details

    if is_hallucination:
        return None, "hallucination", details

    if not valid:
        # 🔥 2026-08-14: прежде чем сдаться — посмотреть, не прочитано ли ЯДРО.
        # Между «валидный номер» и «ничего не видели» третьего состояния не было,
        # и случай «ядро верное, регион испорчен» падал сюда же, в «не номер».
        # Отдаём ядро оператору: дописать две цифры быстрее, чем набирать восемь
        # знаков заново. Правило то же, что у try_restore_plate и try_fix_region —
        # отдаём, ТОЛЬКО если вариант однозначен: одно ядро на всех кандидатов.
        cores = {}
        for p_text, c in counts.items():
            core = extract_core(p_text)
            if core:
                cores[core] = cores.get(core, 0) + c
        if len(cores) == 1:
            core = next(iter(cores))
            details["core"] = core
            details["core_votes"] = cores[core]
            details["core_sources"] = [p for p in counts if extract_core(p) == core]
            return core, "partial_core", details
        return None, "no_valid_format", details

    best = max(valid, key=valid.get)
    details["winner_votes"] = valid[best]
    details["runner_up_votes"] = max([c for p, c in counts.items() if p != best], default=0)
    return best, "valid_winner", details
