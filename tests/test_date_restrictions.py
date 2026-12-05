from datetime import date
from pathlib import Path
from fastapi import HTTPException
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.database import Base
from backend.models import Department, Employee, EmployeeDraft, ScheduleRule, VacationSlot
from backend.date_policy import (
    MIN_PLANNING_YEAR,
    get_allowed_planning_years,
    get_default_planning_year,
    get_min_allowed_vacation_date,
    validate_vacation_date_bounds,
)
from backend.solver.optimizer import VacationOptimizer
from backend.agents.intake_agent import IntakeAgent
from backend.api.miniapp_routes import (
    MiniAppAddSlotIn,
    MiniAppSelectAlternativeIn,
    MiniAppSubmitDraftIn,
    MiniAppUpdateDraftSlotIn,
    add_miniapp_draft_slot,
    get_miniapp_context,
    select_miniapp_alternative,
    submit_miniapp_draft,
    update_miniapp_draft_slot,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def date_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine)
    db = TestingSession()

    dept = Department(name="Швейный цех", code="SEW_1", manager_name="Руководитель")
    db.add(dept)
    db.commit()

    emp1 = Employee(
        phone="+79110001111",
        max_user_id="uid_date_1",
        full_name="Смирнова Анна",
        role="Швея",
        shift="Смена 1",
        department_id=dept.id,
        total_vacation_days=36,
        consent_152fz=True,
    )
    emp2 = Employee(
        phone="+79110002222",
        max_user_id="uid_date_2",
        full_name="Кузнецова Мария",
        role="Швея",
        shift="Смена 1",
        department_id=dept.id,
        total_vacation_days=36,
        consent_152fz=True,
    )
    db.add_all([emp1, emp2])
    db.commit()

    db.add(
        ScheduleRule(
            rule_key="max_concurrent_roles",
            rule_type="HARD",
            parameters={"quotas": {"Швея": 1}},
            is_active=True,
        )
    )
    db.commit()

    yield db
    db.close()


def test_date_policy_bounds_and_dynamic_years():
    # In 2026: 2026 is closed, default year is 2027, min allowed date is 2027-01-01
    t_2026 = date(2026, 4, 20)
    assert get_default_planning_year(t_2026) == 2027
    assert get_min_allowed_vacation_date(t_2026) == date(2027, 1, 1)
    assert get_allowed_planning_years(t_2026) == [2027, 2028]
    assert validate_vacation_date_bounds(date(2026, 7, 1), date(2026, 7, 14), today=t_2026) is not None
    assert validate_vacation_date_bounds(date(2027, 1, 1), date(2027, 1, 14), today=t_2026) is None

    # In 2027: dates < today are banned, today itself is allowed
    t_2027 = date(2027, 6, 15)
    assert get_default_planning_year(t_2027) == 2027
    assert get_min_allowed_vacation_date(t_2027) == date(2027, 6, 15)
    assert get_allowed_planning_years(t_2027) == [2027, 2028]
    err_past = validate_vacation_date_bounds(date(2027, 6, 14), date(2027, 6, 27), today=t_2027)
    assert err_past is not None and "15.06.2027" in err_past
    assert validate_vacation_date_bounds(date(2027, 6, 15), date(2027, 6, 28), today=t_2027) is None

    # In 2028: dynamic rollover to [2028, 2029], 2027 past dates banned
    t_2028 = date(2028, 2, 1)
    assert get_default_planning_year(t_2028) == 2028
    assert get_min_allowed_vacation_date(t_2028) == date(2028, 2, 1)
    assert get_allowed_planning_years(t_2028) == [2028, 2029]
    assert validate_vacation_date_bounds(date(2028, 1, 15), date(2028, 1, 28), today=t_2028) is not None
    assert validate_vacation_date_bounds(date(2028, 2, 1), date(2028, 2, 14), today=t_2028) is None


def test_optimizer_rejects_2026_and_past_dates_even_without_vacation_limits(date_db, monkeypatch):
    monkeypatch.setattr("backend.date_policy.get_today", lambda: date(2027, 8, 1))
    emp1 = date_db.query(Employee).filter(Employee.max_user_id == "uid_date_1").first()
    opt = VacationOptimizer(date_db)

    # Even with vacation_limits disabled, check_single_slot_limits_violation rejects 2026 and < today
    assert opt.check_single_slot_limits_violation(emp1, date(2026, 9, 1), date(2026, 9, 14)) is not None
    assert opt.check_single_slot_limits_violation(emp1, date(2027, 7, 1), date(2027, 7, 14)) is not None
    assert opt.check_single_slot_limits_violation(emp1, date(2027, 8, 1), date(2027, 8, 14)) is None

    # Full validation rejects 2026 and < today
    res_2026 = opt.validate_and_check_slots(
        emp1.id,
        [{"start": date(2026, 10, 1), "end": date(2026, 10, 14)}, {"start": date(2026, 11, 1), "end": date(2026, 11, 22)}],
    )
    assert res_2026["status"] == "INVALID_TK"

    res_past = opt.validate_and_check_slots(
        emp1.id,
        [{"start": date(2027, 7, 1), "end": date(2027, 7, 14)}, {"start": date(2027, 10, 1), "end": date(2027, 10, 22)}],
    )
    assert res_past["status"] == "INVALID_TK"


def test_optimizer_exempts_own_approved_past_slots_and_never_suggests_past_alternatives(date_db, monkeypatch):
    monkeypatch.setattr("backend.date_policy.get_today", lambda: date(2027, 9, 20))
    emp1 = date_db.query(Employee).filter(Employee.max_user_id == "uid_date_1").first()
    emp2 = date_db.query(Employee).filter(Employee.max_user_id == "uid_date_2").first()

    # emp1 already took 14 APPROVED days in May 2027 (in the past relative to 2027-09-20)
    # and emp2 already has an approved slot in Oct 2027 causing a conflict for emp1's remaining 22 days
    date_db.add_all([
        VacationSlot(
            employee_id=emp1.id,
            start_date=date(2027, 5, 1),
            end_date=date(2027, 5, 14),
            days_count=14,
            is_primary_block=True,
            status="APPROVED",
        ),
        VacationSlot(
            employee_id=emp2.id,
            start_date=date(2027, 10, 1),
            end_date=date(2027, 10, 22),
            days_count=22,
            is_primary_block=True,
            status="APPROVED",
        ),
    ])
    date_db.commit()

    opt = VacationOptimizer(date_db)

    # 1. Valid future remaining 22 days combined with own already-APPROVED past 14 days -> VALID
    res_ok = opt.validate_and_check_slots(
        emp1.id,
        [{"start": date(2027, 5, 1), "end": date(2027, 5, 14)}, {"start": date(2027, 11, 1), "end": date(2027, 11, 22)}],
    )
    assert res_ok["status"] == "VALID"

    # 2. Conflict on Oct 2027 -> alternatives for the unapproved slot MUST all be >= today (2027-09-20)
    res_conflict = opt.validate_and_check_slots(
        emp1.id,
        [{"start": date(2027, 5, 1), "end": date(2027, 5, 14)}, {"start": date(2027, 10, 1), "end": date(2027, 10, 22)}],
    )
    assert res_conflict["status"] == "CONFLICT"
    for alt in res_conflict["suggested_alternatives"]:
        # Second slot is the newly requested one; it must never move before today
        alt_second_start = date.fromisoformat(alt["slots"][1]["start"])
        assert alt_second_start >= date(2027, 9, 20), f"Suggested past alternative: {alt}"


def test_intake_agent_rejects_2026_past_dates_and_legacy_drafts(date_db, monkeypatch):
    monkeypatch.setattr("backend.date_policy.get_today", lambda: date(2027, 8, 1))
    emp = date_db.query(Employee).filter(Employee.max_user_id == "uid_date_1").first()

    # Legacy 2026 draft sitting in DB
    legacy_draft = EmployeeDraft(
        employee_id=emp.id,
        target_year=2026,
        slots=[
            {"start": "2026-07-01", "end": "2026-07-14", "days": 14},
            {"start": "2026-09-01", "end": "2026-09-22", "days": 22},
        ],
        status="AWAITING_CONFIRMATION",
    )
    date_db.add(legacy_draft)
    date_db.commit()

    agent = IntakeAgent(date_db)

    # 1. Confirming a legacy 2026 draft is blocked and does not create VacationSlots
    res_confirm = agent.process_message(emp.id, "Подтверждаю")
    assert res_confirm["payload"]["action"] == "INVALID_TK"
    assert "2026" in res_confirm["text"]
    assert date_db.query(VacationSlot).filter(VacationSlot.employee_id == emp.id).count() == 0

    # 2. Explicit 2026 text is rejected
    res_2026 = agent.process_message(emp.id, "с 1 по 14 июля 2026")
    assert res_2026["payload"]["action"] == "INVALID_TK"
    assert "2026" in res_2026["text"]

    # 3. Past date in current year (today=2027-08-01, July 2027 is in the past) is rejected
    res_past = agent.process_message(emp.id, "с 1 по 14 июля 2027")
    assert res_past["payload"]["action"] == "INVALID_TK"
    assert "01.08.2027" in res_past["text"]

    # 4. Yearless text defaults to 2027 (never 2026 even though legacy draft had target_year=2026) and clears stale 2026 slots
    res_ok = agent.process_message(emp.id, "с 1 по 14 сентября")
    assert res_ok["payload"]["action"] == "DRAFT_UPDATED"
    assert res_ok["payload"]["draft_slots"] == [{"start": "2027-09-01", "end": "2027-09-14", "days": 14}]


def test_miniapp_api_rejects_2026_and_past_dates(date_db, monkeypatch):
    monkeypatch.setattr("backend.date_policy.get_today", lambda: date(2027, 6, 15))
    emp = date_db.query(Employee).filter(Employee.max_user_id == "uid_date_1").first()

    # Even if DB has historical 2026 slot, context never defaults to 2026 and clamps year=2026 -> 2027
    date_db.add(
        VacationSlot(
            employee_id=emp.id,
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 14),
            days_count=14,
            is_primary_block=True,
            status="APPROVED",
        )
    )
    date_db.commit()

    ctx_auto = get_miniapp_context(max_user_id="uid_date_1", employee_id=None, year=None, x_admin_token=None, db=date_db)
    assert ctx_auto["year"] == 2027
    assert ctx_auto["min_planning_year"] == MIN_PLANNING_YEAR
    assert ctx_auto["min_allowed_date"] == "2027-06-15"
    assert 2026 not in ctx_auto["allowed_years"]

    ctx_clamped = get_miniapp_context(max_user_id="uid_date_1", employee_id=None, year=2026, x_admin_token=None, db=date_db)
    assert ctx_clamped["year"] == 2027

    # /draft/add rejects 2026 and < today
    with pytest.raises(HTTPException) as exc_2026:
        add_miniapp_draft_slot(
            MiniAppAddSlotIn(max_user_id="uid_date_1", start_date=date(2026, 8, 1), end_date=date(2026, 8, 14)),
            db=date_db,
        )
    assert exc_2026.value.status_code == 400

    with pytest.raises(HTTPException) as exc_past:
        add_miniapp_draft_slot(
            MiniAppAddSlotIn(max_user_id="uid_date_1", start_date=date(2027, 6, 10), end_date=date(2027, 6, 23)),
            db=date_db,
        )
    assert exc_past.value.status_code == 400

    # /draft/select-alternative rejects 2026
    with pytest.raises(HTTPException) as exc_alt:
        select_miniapp_alternative(
            MiniAppSelectAlternativeIn(
                max_user_id="uid_date_1",
                slots=[{"start": "2026-08-01", "end": "2026-08-14"}],
                replace_draft=True,
            ),
            db=date_db,
        )
    assert exc_alt.value.status_code == 400

    # Add valid 2027 slot, then /draft/update rejects moving it to 2026 or < today
    add_miniapp_draft_slot(
        MiniAppAddSlotIn(max_user_id="uid_date_1", start_date=date(2027, 7, 1), end_date=date(2027, 7, 14)),
        db=date_db,
    )
    with pytest.raises(HTTPException) as exc_upd:
        update_miniapp_draft_slot(
            MiniAppUpdateDraftSlotIn(max_user_id="uid_date_1", index=0, start_date=date(2027, 6, 1), end_date=date(2027, 6, 14)),
            db=date_db,
        )
    assert exc_upd.value.status_code == 400

    # /draft/submit blocks a stale 2026 draft if present directly in DB
    draft = date_db.query(EmployeeDraft).filter(EmployeeDraft.employee_id == emp.id).first()
    draft.slots = [{"start": "2026-07-01", "end": "2026-07-14", "days": 14}]
    draft.target_year = 2026
    date_db.commit()
    with pytest.raises(HTTPException) as exc_sub:
        submit_miniapp_draft(MiniAppSubmitDraftIn(max_user_id="uid_date_1"), db=date_db)
    assert exc_sub.value.status_code == 400


def test_frontend_miniapp_removes_2026_and_enforces_min_date():
    miniapp_html = (REPO_ROOT / "frontend" / "miniapp.html").read_text(encoding="utf-8")
    miniapp_js = (REPO_ROOT / "frontend" / "miniapp.js").read_text(encoding="utf-8")

    assert "changeYear(2026)" not in miniapp_html
    assert 'v-for="yr in allowedYears"' in miniapp_html
    assert ':min="minDateForSelectedYear"' in miniapp_html
    assert ':min="minEndDateForForm"' in miniapp_html
    assert "ref(2026)" not in miniapp_js
    assert "MIN_PLANNING_YEAR = 2027" in miniapp_js
