from datetime import date
from unittest.mock import patch, MagicMock
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database import Base
from backend.models import Department, JobRole, WorkShift, Employee, ScheduleRule, VacationSlot
from backend.agents.intake_agent import IntakeAgent
from backend.agents.solver_agent import SolverAgent
from backend.agents.manager_agent import ManagerAgent
from backend.services.llm_service import llm_service


@pytest.fixture
def agent_test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine)
    db = TestingSession()

    dept = Department(name="Швейный цех №1", code="SEW_1", manager_name="Ковалева Т.И.")
    db.add(dept)
    db.commit()

    role1 = JobRole(name="Швея (портной)", department_id=dept.id, default_quota=1)
    db.add(role1)
    db.commit()

    shift1 = WorkShift(name="Смена 1 (дневная)", code="SHIFT_1")
    db.add(shift1)
    db.commit()

    emp1 = Employee(
        phone="+79001112233",
        max_user_id="max_user_01",
        full_name="Иванова Татьяна Сергеевна",
        role="Швея (портной)",
        department_id=dept.id,
        shift="Смена 1 (дневная)",
        region="Республика Хакасия",
        total_vacation_days=36,
        seniority_years=7,
        consent_152fz=True,
    )
    emp2 = Employee(
        phone="+79002223344",
        max_user_id="max_user_02",
        full_name="Петрова Светлана Александровна",
        role="Швея (портной)",
        department_id=dept.id,
        shift="Смена 1 (дневная)",
        region="Республика Хакасия",
        total_vacation_days=36,
        seniority_years=3,
        consent_152fz=True,
    )
    db.add_all([emp1, emp2])
    db.commit()

    r1 = ScheduleRule(
        rule_key="max_concurrent_roles",
        rule_type="HARD",
        parameters={"quotas": {"Швея (портной)": 1}},
        is_active=True,
    )
    db.add(r1)

    # Pre-existing slot for Ivanova: 01.07.2027 - 14.07.2027
    s1 = VacationSlot(
        employee_id=emp1.id,
        start_date=date(2027, 7, 1),
        end_date=date(2027, 7, 14),
        days_count=14,
        is_primary_block=True,
        status="APPROVED",
    )
    db.add(s1)
    db.commit()

    yield db
    db.close()


def test_accumulative_draft_and_confirmation(agent_test_db):
    intake_agent = IntakeAgent(agent_test_db)
    emp2 = agent_test_db.query(Employee).filter(Employee.phone == "+79002223344").first()

    # Step 1: Send 1st interval (14 days in August 2027)
    r1 = intake_agent.process_message(emp2.id, "с 1 по 14 августа 2027")
    assert r1["payload"]["action"] == "DRAFT_UPDATED"
    assert r1["payload"]["accum_days"] == 14
    assert r1["payload"]["rem_days"] == 22

    # Step 2: Send 2nd interval (22 days in November 2027) -> reaches 36 days!
    r2 = intake_agent.process_message(emp2.id, "и с 1 по 22 ноября 2027")
    assert r2["payload"]["action"] == "AWAITING_CONFIRMATION"
    assert r2["payload"]["show_confirm_buttons"] is True
    assert "Проверьте ваш итоговый график" in r2["text"]

    # Step 3: Employee confirms submission
    r3 = intake_agent.process_message(emp2.id, "Подтверждаю")
    assert r3["payload"]["action"] == "SUBMISSION_CONFIRMED"
    assert "официально отправлена" in r3["text"]

    # Check committed slots
    slots = agent_test_db.query(VacationSlot).filter(VacationSlot.employee_id == emp2.id).all()
    assert len(slots) == 2
    assert sum(s.days_count for s in slots) == 36


def test_chat_self_overlap_and_conflict_reentry(agent_test_db):
    intake_agent = IntakeAgent(agent_test_db)
    emp2 = agent_test_db.query(Employee).filter(Employee.phone == "+79002223344").first()

    # 1. Start draft with 14 days (1-14 Aug 2027)
    r1 = intake_agent.process_message(emp2.id, "с 1 по 14 августа 2027")
    assert r1["payload"]["action"] == "DRAFT_UPDATED"

    # 2. Send overlapping period (10-31 Aug 2027) -> must be rejected as self-overlap
    r_overlap = intake_agent.process_message(emp2.id, "с 10 по 31 августа 2027")
    assert r_overlap["payload"]["action"] == "PARSE_ERROR"
    assert "накладывается" in r_overlap["text"]

    # 3. Send a complete 36-day schedule that conflicts with emp1 (1-14 July 2027)
    r_conflict = intake_agent.process_message(
        emp2.id, "Хочу с 1 по 14 июля 2027 и с 1 по 22 сентября 2027"
    )
    assert r_conflict["payload"]["action"] == "OFFER_ALTERNATIVES"
    assert "превышает квоту" in r_conflict["text"]

    # 4. Instead of picking option 1/2/3, send new valid dates starting with '1' -> must NOT trigger option 1!
    r_new_dates = intake_agent.process_message(
        emp2.id, "Хочу с 1 по 14 августа 2027 и с 1 по 22 октября 2027"
    )
    assert r_new_dates["payload"]["action"] == "AWAITING_CONFIRMATION"
    assert "01.08.2027 – 14.08.2027" in r_new_dates["text"]
    assert "01.10.2027 – 22.10.2027" in r_new_dates["text"]


def test_intake_agent_seasonal_request_survives_gemini_503_and_respects_workshop_rules(agent_test_db):
    """When Gemini returns HTTP 503, seasonal request uses local fallback and passes CSP solver with workshop rules."""
    agent_test_db.add(
        ScheduleRule(
            rule_key="vacation_limits",
            rule_type="HARD",
            parameters={
                "max_single_slot_days": 21,
                "max_summer_days": 21,
                "summer_start_month": 6,
                "summer_end_month": 9,
                "min_total_year_days": 14,
                "allow_flexible_total": True,
            },
            is_active=True,
        )
    )
    agent_test_db.commit()

    intake_agent = IntakeAgent(agent_test_db)
    emp2 = agent_test_db.query(Employee).filter(Employee.phone == "+79002223344").first()

    resp_503 = MagicMock()
    resp_503.status_code = 503

    orig_key = llm_service.api_key
    orig_backoff = llm_service._backoff_sec
    try:
        llm_service.api_key = "AIzaSyDummyKeyForTest12345"
        llm_service._backoff_sec = 0.0
        with patch.object(llm_service._client, "post", return_value=resp_503):
            res = intake_agent.process_message(
                emp2.id,
                "хочу в 2028 году 14 дней в мороз, 14 дней в жару и оставшиеся дни в период копки картошки",
            )
            assert res["payload"]["action"] == "AWAITING_CONFIRMATION"
            assert "Проверьте ваш итоговый график" in res["text"]
            assert sum(s["days"] for s in res["payload"]["draft_slots"]) == 36

            # Unknown phrase under Gemini 503 -> honest LLM_UNAVAILABLE instead of misleading PARSE_ERROR
            res_unavail = intake_agent.process_message(emp2.id, "хочу когда прилетят инопланетяне")
            assert res_unavail["payload"]["action"] == "LLM_UNAVAILABLE"
            assert "временно перегружен" in res_unavail["text"]
    finally:
        llm_service.api_key = orig_key
        llm_service._backoff_sec = orig_backoff


def test_intake_agent_workshop_rule_violation_wording(agent_test_db):
    """Violating vacation_limits (>21 summer days) reports workshop rules, NOT TK RF."""
    agent_test_db.add(
        ScheduleRule(
            rule_key="vacation_limits",
            rule_type="HARD",
            parameters={
                "max_single_slot_days": 21,
                "max_summer_days": 21,
                "summer_start_month": 6,
                "summer_end_month": 9,
                "min_total_year_days": 14,
                "allow_flexible_total": True,
            },
            is_active=True,
        )
    )
    agent_test_db.commit()

    intake_agent = IntakeAgent(agent_test_db)
    emp2 = agent_test_db.query(Employee).filter(Employee.phone == "+79002223344").first()

    # 14 days in Jan + 14 days in Jul + 8 days in Sep = 36 days total, 22 days in Jun-Sep (>21 workshop rule!)
    res = intake_agent.process_message(
        emp2.id,
        "с 12 по 25 января 2027, с 1 по 14 июля 2027 и с 1 по 8 сентября 2027",
    )
    assert res["payload"]["action"] == "INVALID_TK"
    assert "не соблюдены правила мастерской" in res["text"]
    assert "не соблюдены требования ТК РФ" not in res["text"]
    assert "По правилам мастерской" in res["text"]

