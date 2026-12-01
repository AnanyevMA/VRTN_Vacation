from datetime import date
from backend.solver.nlp_date_parser import (
    parse_russian_vacation_text,
    parse_seasonal_fallback_text,
    calculate_slot_days,
    check_option_selection,
    check_confirmation_intent,
    check_reset_intent,
    extract_year_from_text,
)


def test_parse_russian_month_names_multi_year():
    text = "Хочу уйти с 1 по 14 июля 2027 и еще с 1 по 22 сентября 2027"
    slots = parse_russian_vacation_text(text, default_year=2026)
    assert len(slots) == 2
    assert slots[0]["start"] == date(2027, 7, 1)
    assert slots[0]["end"] == date(2027, 7, 14)
    assert slots[1]["start"] == date(2027, 9, 1)
    assert slots[1]["end"] == date(2027, 9, 22)

    d1 = calculate_slot_days(slots[0]["start"], slots[0]["end"])
    d2 = calculate_slot_days(slots[1]["start"], slots[1]["end"])
    assert d1 == 14
    assert d2 == 22
    assert d1 + d2 == 36


def test_extract_year():
    assert extract_year_from_text("отпуск в 2027 году", default_year=2026) == 2027
    assert extract_year_from_text("хочу в августе", default_year=2026) == 2026


def test_confirmation_and_reset_intents():
    assert check_confirmation_intent("да, подтверждаю") is True
    assert check_confirmation_intent("отправь руководителю") is True
    assert check_confirmation_intent("ок") is True
    assert check_reset_intent("сброс") is True
    assert check_reset_intent("начать заново") is True


def test_option_selection_does_not_match_dates():
    assert check_option_selection("1") == 1
    assert check_option_selection("Вариант 2") == 2
    assert check_option_selection("выбираю вариант 3") == 3
    # Must NOT match date strings containing digits 1, 2, or 3
    assert check_option_selection("Хочу с 1 по 14 августа 2026") is None
    assert check_option_selection("с 2 по 15 сентября 2026") is None
    assert check_option_selection("с 3 октября на 14 дней") is None


def test_parse_month_plus_duration_without_day():
    s1 = parse_russian_vacation_text("хочу в июле на 14 дней", default_year=2026)
    assert len(s1) == 1
    assert s1[0]["start"] == date(2026, 7, 1)
    assert s1[0]["end"] == date(2026, 7, 14)

    s2 = parse_russian_vacation_text("2 недели в августе 2027 и 14 дней в марте 2027", default_year=2026)
    assert len(s2) == 2
    assert s2[0]["start"] == date(2027, 3, 1)
    assert s2[0]["end"] == date(2027, 3, 14)
    assert s2[1]["start"] == date(2027, 8, 1)
    assert s2[1]["end"] == date(2027, 8, 14)

    # Ensure Format 3c ("с 10 июня на 14 дней") is NOT double-matched by Format 4a
    s3 = parse_russian_vacation_text("с 10 июня на 14 дней", default_year=2026)
    assert len(s3) == 1
    assert s3[0]["start"] == date(2026, 6, 10)
    assert s3[0]["end"] == date(2026, 6, 23)


def test_seasonal_fallback_frost_heat_potato_respects_summer_limit():
    limits = {
        "max_single_slot_days": 21,
        "max_summer_days": 21,
        "summer_start_month": 6,
        "summer_end_month": 9,
    }
    slots, comment = parse_seasonal_fallback_text(
        "хочу 14 дней в мороз, 14 дней в жару и оставшиеся дни в период копки картошки",
        default_year=2026,
        remaining_days=36,
        limits_config=limits,
    )
    assert len(slots) == 3
    assert sum(s["days"] for s in slots) == 36
    assert any(s["days"] >= 14 for s in slots)
    assert all(s["days"] <= 21 for s in slots)
    # Winter (Jan), Summer (Jul), Potato harvest shifted across Sep 24 -> Oct 1 so Jun-Sep <= 21 days!
    assert slots[0]["start"].month == 1 and slots[0]["days"] == 14
    assert slots[1]["start"].month == 7 and slots[1]["days"] == 14
    assert slots[2]["days"] == 8
    assert slots[2]["start"] == date(2026, 9, 24)
    assert slots[2]["end"] == date(2026, 10, 1)
    assert comment


def test_seasonal_fallback_velvet_and_non_vacation():
    slots, comment = parse_seasonal_fallback_text("в бархатный сезон", default_year=2026, remaining_days=36)
    assert len(slots) == 1
    assert slots[0]["start"].month == 9
    assert slots[0]["days"] == 14
    assert comment

    empty_slots, empty_comment = parse_seasonal_fallback_text("привет как дела", default_year=2026, remaining_days=36)
    assert empty_slots == []
    assert empty_comment == ""

