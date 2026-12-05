import calendar
import re
from datetime import date, timedelta
from typing import List, Dict, Optional, Tuple, Any
from backend.date_policy import get_default_planning_year

MONTHS_MAP = {
    "январ": 1, "янв": 1,
    "феврал": 2, "фев": 2,
    "март": 3, "мар": 3,
    "апрел": 4, "апр": 4,
    "ма": 5, "май": 5, "мая": 5,
    "июн": 6,
    "июл": 7,
    "август": 8, "авг": 8,
    "сентябр": 9, "сен": 9, "сент": 9,
    "октябр": 10, "окт": 10,
    "ноябр": 11, "ноя": 11,
    "декабр": 12, "дек": 12,
}


def _get_month_number(month_str: str) -> Optional[int]:
    month_clean = month_str.lower().strip().rstrip(".")
    for prefix, num in sorted(MONTHS_MAP.items(), key=lambda x: -len(x[0])):
        if month_clean.startswith(prefix):
            return num
    return None


def extract_year_from_text(text: str, default_year: Optional[int] = None) -> int:
    """Extracts explicit 4-digit year like 2026, 2027, 2028 if mentioned."""
    m = re.search(r"\b(202[5-9]|203[0-5])\b", text)
    if m:
        return int(m.group(1))
    return default_year if default_year is not None else get_default_planning_year()


MONTH_WORD_REGEX = (
    r"(?:январ[яье]|январь|феврал[яье]|февраль|март[ае]?|апрел[яье]|апрель|"
    r"ма[яйе]|июн[яье]|июнь|июл[яье]|июль|август[ае]?|"
    r"сентябр[яье]|сентябрь|октябр[яье]|октябрь|ноябр[яье]|ноябрь|декабр[яье]|декабрь)"
)


def _mask_spans(text: str, spans: List[Tuple[int, int]]) -> str:
    if not spans:
        return text
    chars = list(text)
    for start_idx, end_idx in spans:
        for i in range(max(0, start_idx), min(len(chars), end_idx)):
            chars[i] = " "
    return "".join(chars)


def _duration_from_match(num_str: str, unit_str: str) -> int:
    val = int(num_str)
    if unit_str.startswith("недел"):
        return val * 7
    return val


def parse_russian_vacation_text(text: str, default_year: Optional[int] = None) -> List[Dict[str, date]]:
    """
    Parses natural language Russian text containing one or more vacation intervals.
    Automatically detects explicit years (e.g. 2027).
    Supports exact date ranges and month + duration phrases (e.g. "в июле на 14 дней").
    """
    if not text:
        return []

    target_year = extract_year_from_text(text, default_year)
    text_lower = text.lower().replace("ё", "е")
    found_slots: List[Dict[str, date]] = []
    consumed_spans: List[Tuple[int, int]] = []

    # Pattern 1: ISO format YYYY-MM-DD - YYYY-MM-DD
    iso_pattern = re.compile(
        r"(\d{4})[./-](\d{1,2})[./-](\d{1,2})\s*(?:по|-|до|—|–)\s*(\d{4})[./-](\d{1,2})[./-](\d{1,2})"
    )
    for m in iso_pattern.finditer(text_lower):
        y1, m1, d1, y2, m2, d2 = map(int, m.groups())
        try:
            st = date(y1, m1, d1)
            en = date(y2, m2, d2)
            if en >= st:
                found_slots.append({"start": st, "end": en})
                consumed_spans.append(m.span())
        except ValueError:
            pass

    # Pattern 2: DD.MM[.YYYY] - DD.MM[.YYYY]
    dot_pattern = re.compile(
        r"(\d{1,2})[.](\d{1,2})(?:[.](\d{2,4}))?\s*(?:по|-|до|—|–)\s*(\d{1,2})[.](\d{1,2})(?:[.](\d{2,4}))?"
    )
    for m in dot_pattern.finditer(text_lower):
        d1, m1, y1_str, d2, m2, y2_str = m.groups()
        y1 = int(y1_str) if y1_str else (int(y2_str) if y2_str else target_year)
        if y1 < 100:
            y1 += 2000
        y2 = int(y2_str) if y2_str else y1
        if y2 < 100:
            y2 += 2000
        try:
            st = date(y1, int(m1), int(d1))
            en = date(y2, int(m2), int(d2))
            if en >= st and not any(s["start"] == st and s["end"] == en for s in found_slots):
                found_slots.append({"start": st, "end": en})
                consumed_spans.append(m.span())
        except ValueError:
            pass

    # Pattern 3: "с D1 [месяца1] по D2 месяца2 [YYYY]" / "D1-D2 месяца [YYYY]"
    month_names_regex = MONTH_WORD_REGEX

    # Format 3a: "с 1 июля по 14 июля 2027"
    regex_3a = re.compile(
        rf"(?:с\s+)?(\d{{1,2}})\s+\b({month_names_regex})\b\s*(?:года|\s*г\.?)?\s*(?:по|до|-|—|–)\s*(\d{{1,2}})\s+\b({month_names_regex})\b(?:\s*(\d{{4}}))?",
        re.IGNORECASE
    )
    for m in regex_3a.finditer(text_lower):
        d1, mon1_str, d2, mon2_str, yr_str = m.groups()
        m1 = _get_month_number(mon1_str)
        m2 = _get_month_number(mon2_str)
        yr = int(yr_str) if yr_str else target_year
        if m1 and m2:
            try:
                st = date(yr, m1, int(d1))
                en = date(yr, m2, int(d2))
                if en >= st and not any(s["start"] == st and s["end"] == en for s in found_slots):
                    found_slots.append({"start": st, "end": en})
                    consumed_spans.append(m.span())
            except ValueError:
                pass

    # Format 3b: "с 1 по 14 июля 2027" or "1-14 июля"
    regex_3b = re.compile(
        rf"(?:с\s+)?(\d{{1,2}})\s*(?:по|до|-|—|–)\s*(\d{{1,2}})\s+\b({month_names_regex})\b(?:\s*(\d{{4}}))?",
        re.IGNORECASE
    )
    for m in regex_3b.finditer(text_lower):
        d1, d2, mon_str, yr_str = m.groups()
        m_num = _get_month_number(mon_str)
        yr = int(yr_str) if yr_str else target_year
        if m_num:
            try:
                st = date(yr, m_num, int(d1))
                en = date(yr, m_num, int(d2))
                if en >= st and not any(s["start"] == st and s["end"] == en for s in found_slots):
                    found_slots.append({"start": st, "end": en})
                    consumed_spans.append(m.span())
            except ValueError:
                pass

    # Format 3c: "с D месяца на N дней/недель" e.g. "с 10 июня на 14 дней 2027"
    regex_3c = re.compile(
        rf"с\s+(\d{{1,2}})\s+\b({month_names_regex})\b(?:\s*(\d{{4}}))?\s+на\s+(\d{{1,2}})\s+(дн\w*|ден\w*|сут\w*|недел\w*)",
        re.IGNORECASE
    )
    for m in regex_3c.finditer(text_lower):
        d1, mon_str, yr_str, duration_str, unit_str = m.groups()
        m_num = _get_month_number(mon_str)
        yr = int(yr_str) if yr_str else target_year
        dur = _duration_from_match(duration_str, unit_str)
        if m_num and 1 <= dur <= 60:
            try:
                st = date(yr, m_num, int(d1))
                en = st + timedelta(days=dur - 1)
                if not any(s["start"] == st and s["end"] == en for s in found_slots):
                    found_slots.append({"start": st, "end": en})
                    consumed_spans.append(m.span())
            except ValueError:
                pass

    # Pattern 4: Month + duration without explicit day (run on remaining unconsumed text)
    remaining_text = _mask_spans(text_lower, consumed_spans)

    # Format 4a: "в июле [2027] на 14 дней" / "в августе на 2 недели"
    regex_4a = re.compile(
        rf"(?:в\s+)?\b({month_names_regex})\b(?:\s+(\d{{4}})(?:\s*(?:г\.?|года))?)?\s+на\s+(\d{{1,2}})\s+(дн\w*|ден\w*|сут\w*|недел\w*)",
        re.IGNORECASE,
    )
    spans_4a: List[Tuple[int, int]] = []
    for m in regex_4a.finditer(remaining_text):
        mon_str, yr_str, duration_str, unit_str = m.groups()
        m_num = _get_month_number(mon_str)
        yr = int(yr_str) if yr_str else target_year
        dur = _duration_from_match(duration_str, unit_str)
        if m_num and 1 <= dur <= 60:
            try:
                st = date(yr, m_num, 1)
                en = st + timedelta(days=dur - 1)
                if not any(s["start"] == st and s["end"] == en for s in found_slots):
                    found_slots.append({"start": st, "end": en})
                    spans_4a.append(m.span())
            except ValueError:
                pass

    remaining_text = _mask_spans(remaining_text, spans_4a)

    # Format 4b: "14 дней в июле [2027]" / "2 недели в августе"
    regex_4b = re.compile(
        rf"(\d{{1,2}})\s+(дн\w*|ден\w*|сут\w*|недел\w*)\s+(?:в\s+)?\b({month_names_regex})\b(?:\s+(\d{{4}})(?:\s*(?:г\.?|года))?)?",
        re.IGNORECASE,
    )
    for m in regex_4b.finditer(remaining_text):
        duration_str, unit_str, mon_str, yr_str = m.groups()
        m_num = _get_month_number(mon_str)
        yr = int(yr_str) if yr_str else target_year
        dur = _duration_from_match(duration_str, unit_str)
        if m_num and 1 <= dur <= 60:
            try:
                st = date(yr, m_num, 1)
                en = st + timedelta(days=dur - 1)
                if not any(s["start"] == st and s["end"] == en for s in found_slots):
                    found_slots.append({"start": st, "end": en})
            except ValueError:
                pass

    found_slots.sort(key=lambda s: s["start"])
    return found_slots


def _count_summer_window_days(start_date: date, end_date: date, summer_start_month: int, summer_end_month: int) -> int:
    """Counts calendar days of [start_date, end_date] falling inside [summer_start_month..summer_end_month]."""
    if end_date < start_date:
        return 0
    total = 0
    for yr in range(start_date.year, end_date.year + 1):
        win_start = date(yr, summer_start_month, 1)
        last_day = calendar.monthrange(yr, summer_end_month)[1]
        win_end = date(yr, summer_end_month, last_day)
        ov_start = max(start_date, win_start)
        ov_end = min(end_date, win_end)
        if ov_end >= ov_start:
            total += (ov_end - ov_start).days + 1
    return total


# Season/weather anchor definitions for Khakassia / Siberia fallback when Gemini API is unavailable
_SEASONAL_PROFILES = [
    (
        "winter_frost",
        r"(?:мороз\w*|зим\w*|холод\w*|сугроб\w*|снег\w*|лыж\w*|горнолыж\w*|крещенск\w*)",
        (1, 12),
        "мороз/зима",
        False,
    ),
    (
        "summer_heat",
        r"(?:жар[ауеыо]\w*|жарк\w*|пекл\w*|зно[йяюе]\w*|лет[оауе]\w*|летн\w*|пляж\w*|загар\w*|солнц\w*|озер\w*|шира|беле|море|мор[яюе]\b|купа\w*)",
        (7, 6),
        "жара/лето",
        False,
    ),
    (
        "potato_harvest",
        r"(?:картош\w*|картофел\w*|копк\w*|копа\w*|урожа\w*|огород\w*)",
        (9, 7),
        "копка картошки",
        True,
    ),
    (
        "velvet_season",
        r"(?:бархатн\w*\s+сезон\w*|бархатн\w*)",
        (9, 1),
        "бархатный сезон",
        True,
    ),
    (
        "spring",
        r"(?:весн\w*|весенн\w*|майск\w*|посадк\w*|дачн\w*\s+сезон\w*)",
        (5, 11),
        "весна",
        False,
    ),
    (
        "autumn",
        r"(?:осен\w*|листопад\w*|бабь\w*\s+лет\w*)",
        (10, 5),
        "осень",
        False,
    ),
]


def _extract_clause_duration(clause: str) -> Tuple[Optional[int], bool]:
    """
    Returns (explicit_days, is_remainder) from a single seasonal clause.
    Examples: "14 дней в мороз" -> (14, False), "2 недели в жару" -> (14, False),
    "оставшиеся дни в период копки картошки" -> (None, True).
    """
    m_num = re.search(r"(\d{1,2})\s*(дн\w*|ден\w*|сут\w*|недел\w*)", clause)
    if m_num:
        dur = _duration_from_match(m_num.group(1), m_num.group(2))
        if 1 <= dur <= 60:
            return dur, False

    word_weeks = [
        (r"\b(?:одн[ау]|один)\s+недел\w*\b", 7),
        (r"\b(?:две|двух|пару)\s+недел\w*\b", 14),
        (r"\b(?:три|трех)\s+недел\w*\b", 21),
    ]
    for pat, days in word_weeks:
        if re.search(pat, clause):
            return days, False

    if re.search(r"\b(?:оставш\w*|остат\w*|остальн\w*|догул\w*|остальное)\b", clause):
        return None, True

    return None, False


def _detect_clause_season(clause: str) -> Optional[Tuple[str, Tuple[int, int], str, bool]]:
    """Detects a seasonal/weather profile or fallback Russian month anchor in a clause."""
    for key, pattern, anchor_md, label, shift_after_summer in _SEASONAL_PROFILES:
        if re.search(pattern, clause):
            return key, anchor_md, label, shift_after_summer

    m_mon = re.search(rf"\b({MONTH_WORD_REGEX})\b", clause)
    if m_mon:
        mon_num = _get_month_number(m_mon.group(1))
        if mon_num:
            return f"month_{mon_num}", (mon_num, 1), m_mon.group(1), (mon_num == 9)

    return None


def parse_seasonal_fallback_text(
    text: str,
    default_year: Optional[int] = None,
    remaining_days: int = 36,
    limits_config: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], str]:
    """
    Local deterministic fallback for Russian seasonal/weather vacation requests
    when the external Gemini API is temporarily unavailable (503 / timeout / no key).
    Respects max_single_slot_days and max_summer_days when placing seasonal anchors.
    """
    if not text or not text.strip() or remaining_days <= 0:
        return [], ""

    target_year = extract_year_from_text(text, default_year)
    text_lower = text.lower().replace("ё", "е")

    cfg = limits_config if isinstance(limits_config, dict) else {}
    max_single = int(cfg.get("max_single_slot_days", 21) or 21)
    max_summer = int(cfg.get("max_summer_days", 21) or 21)
    summer_start_m = int(cfg.get("summer_start_month", 6) or 6)
    summer_end_m = int(cfg.get("summer_end_month", 9) or 9)

    # Split into clauses by commas, semicolons, "и", "а также", "плюс"
    raw_clauses = re.split(r"[,;]+|\s+(?:и|а\s+также|плюс)\s+", text_lower)
    matched_clauses: List[Dict[str, Any]] = []
    for raw_c in raw_clauses:
        clause = raw_c.strip()
        if not clause:
            continue
        season_info = _detect_clause_season(clause)
        if not season_info:
            continue
        dur, is_rem = _extract_clause_duration(clause)
        key, anchor_md, label, shift_after_summer = season_info
        matched_clauses.append({
            "key": key,
            "anchor_md": anchor_md,
            "label": label,
            "shift_after_summer": shift_after_summer,
            "days": dur,
            "is_remainder": is_rem,
        })

    if not matched_clauses:
        return [], ""

    # Assign durations to remainder / unspecified clauses
    explicit_sum = sum(c["days"] for c in matched_clauses if c["days"] is not None)
    unassigned = [c for c in matched_clauses if c["days"] is None]
    left_days = max(0, remaining_days - explicit_sum)

    if len(unassigned) == 1:
        c = unassigned[0]
        if c["is_remainder"] or len(matched_clauses) > 1:
            c["days"] = left_days
        else:
            # Single seasonal phrase without explicit duration (e.g. "в бархатный сезон")
            c["days"] = min(remaining_days, max_single) if remaining_days <= max_single else min(14, max_single, remaining_days)
    elif len(unassigned) > 1 and left_days > 0:
        base = left_days // len(unassigned)
        extra = left_days % len(unassigned)
        for idx, c in enumerate(unassigned):
            c["days"] = base + (1 if idx < extra else 0)

    # Build non-overlapping date intervals respecting summer limit where possible
    built_slots: List[Dict[str, Any]] = []
    used_summer_days = 0
    labels_used: List[str] = []

    for c in matched_clauses:
        dur = c["days"] or 0
        if dur <= 0:
            continue

        # If a remainder clause exceeds max_single_slot_days, cap to remaining parts cleanly
        chunks = [dur]
        if c["is_remainder"] and dur > max_single:
            chunks = []
            rem_chunk = dur
            while rem_chunk > 0:
                take = min(max_single, rem_chunk)
                chunks.append(take)
                rem_chunk -= take

        mon, day = c["anchor_md"]
        base_start = date(target_year, mon, day)

        for chunk_idx, chunk_dur in enumerate(chunks):
            st = base_start if chunk_idx == 0 else (built_slots[-1]["end"] + timedelta(days=8))
            en = st + timedelta(days=chunk_dur - 1)

            # Avoid violating max_summer_days for flexible late-summer/September seasons (e.g. potato harvest, velvet season)
            cand_summer = _count_summer_window_days(st, en, summer_start_m, summer_end_m)
            if cand_summer > 0 and (used_summer_days + cand_summer) > max_summer:
                summer_budget = max(0, max_summer - used_summer_days)
                if c["shift_after_summer"] or mon == summer_end_m:
                    last_summer_day = date(target_year, summer_end_m, calendar.monthrange(target_year, summer_end_m)[1])
                    if summer_budget > 0:
                        st = last_summer_day - timedelta(days=summer_budget - 1)
                    else:
                        st = last_summer_day + timedelta(days=1)
                    en = st + timedelta(days=chunk_dur - 1)

            # Prevent self-overlap with already placed fallback slots
            for existing in sorted(built_slots, key=lambda x: x["start"]):
                if max(st, existing["start"]) <= min(en, existing["end"]):
                    st = existing["end"] + timedelta(days=1)
                    en = st + timedelta(days=chunk_dur - 1)

            # Clamp inside target_year only if it spilled past Dec 31
            if en.year > target_year:
                en = date(target_year, 12, 31)
                st = en - timedelta(days=chunk_dur - 1)

            actual_days = calculate_slot_days(st, en)
            used_summer_days += _count_summer_window_days(st, en, summer_start_m, summer_end_m)
            built_slots.append({"start": st, "end": en, "days": actual_days})

        if c["label"] not in labels_used:
            labels_used.append(c["label"])

    built_slots.sort(key=lambda s: s["start"])
    if not built_slots:
        return [], ""

    comment = f"Подобрано по сезонам ({', '.join(labels_used)})."
    return built_slots, comment


def calculate_slot_days(start_date: date, end_date: date) -> int:
    if end_date < start_date:
        return 0
    return (end_date - start_date).days + 1


def check_option_selection(text: str) -> Optional[int]:
    if not text:
        return None
    text_clean = text.lower().strip().rstrip(".!")
    if text_clean in ["1", "1️⃣", "первый", "вариант 1", "вариант 1️⃣", "1 вариант", "выбираю 1", "давай 1", "номер 1"]:
        return 1
    if text_clean in ["2", "2️⃣", "второй", "вариант 2", "вариант 2️⃣", "2 вариант", "выбираю 2", "давай 2", "номер 2"]:
        return 2
    if text_clean in ["3", "3️⃣", "третий", "вариант 3", "вариант 3️⃣", "3 вариант", "выбираю 3", "давай 3", "номер 3"]:
        return 3

    # Never treat a message with explicit vacation dates as an option number
    if parse_russian_vacation_text(text):
        return None

    m = re.search(r"\b(?:вариант|опци[яю]|номер)\s*([1-3])\b", text_clean)
    if m:
        return int(m.group(1))
    return None



def check_confirmation_intent(text: str) -> bool:
    """Returns True if text expresses confirmation to submit draft to manager."""
    text_clean = text.lower().strip()
    words = set(re.findall(r'\b\w+\b', text_clean))
    exact_shorts = {"да", "ок", "ok", "yes", "ага", "угу"}
    confirm_phrases = [
        "подтверждаю", "подтвердить", "отправь", "отправить", "отправляй",
        "согласен", "согласна", "все верно", "всё верно", "подходит", "готово",
        "confirm", "submit"
    ]
    return bool(words & exact_shorts) or any(re.search(r'\b' + re.escape(k) + r'\b', text_clean) for k in confirm_phrases)


def check_reset_intent(text: str) -> bool:
    """Returns True if text requests clearing or resetting the draft."""
    text_clean = text.lower().strip()
    words = set(re.findall(r'\b\w+\b', text_clean))
    exact_shorts = {"сброс", "заново", "отмена", "reset", "clear"}
    reset_phrases = [
        "сбросить", "начать заново", "очистить", "переделать", "сбросить черновик"
    ]
    return bool(words & exact_shorts) or any(re.search(r'\b' + re.escape(k) + r'\b', text_clean) for k in reset_phrases)

