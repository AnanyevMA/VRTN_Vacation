from typing import List
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from backend.auth import require_admin
from backend.database import get_db
from backend.models import WorkShift, Employee, ScheduleRule
from backend.schemas import WorkShiftCreate, WorkShiftUpdate, WorkShiftOut

router = APIRouter(prefix="/api/shifts", tags=["Work Shifts Management"], dependencies=[Depends(require_admin)])


def _sync_schedule_rule_shift_quotas(db: Session):
    """Synchronizes ScheduleRule 'max_concurrent_shifts' with the WorkShift table."""
    all_shifts = db.query(WorkShift).all()
    quotas_dict = {s.name: (s.default_quota if s.default_quota is not None else 2) for s in all_shifts}

    rule = db.query(ScheduleRule).filter(ScheduleRule.rule_key == "max_concurrent_shifts").first()
    if not rule:
        rule = ScheduleRule(
            rule_key="max_concurrent_shifts",
            rule_type="HARD",
            parameters={"quotas": quotas_dict},
            description="Квоты одновременных отпусков сотрудников одной смены.",
            is_active=True,
        )
        db.add(rule)
    else:
        rule.parameters = {"quotas": quotas_dict}
    db.commit()


@router.get("", response_model=List[WorkShiftOut])
def list_shifts(db: Session = Depends(get_db)):
    return db.query(WorkShift).order_by(WorkShift.id.asc()).all()


@router.post("", response_model=WorkShiftOut)
def create_shift(shift_in: WorkShiftCreate, db: Session = Depends(get_db)):
    existing = db.query(WorkShift).filter(WorkShift.name == shift_in.name.strip()).first()
    if existing:
        raise HTTPException(status_code=400, detail="Смена с таким наименованием уже существует")

    shift = WorkShift(
        name=shift_in.name.strip(),
        code=shift_in.code,
        description=shift_in.description,
        default_quota=shift_in.default_quota if shift_in.default_quota is not None else 2,
        is_active=shift_in.is_active,
    )
    db.add(shift)
    db.commit()
    db.refresh(shift)

    _sync_schedule_rule_shift_quotas(db)
    return shift


@router.put("/{shift_id}", response_model=WorkShiftOut)
def update_shift(shift_id: int, shift_in: WorkShiftUpdate, db: Session = Depends(get_db)):
    shift = db.query(WorkShift).filter(WorkShift.id == shift_id).first()
    if not shift:
        raise HTTPException(status_code=404, detail="Смена не найдена")

    old_name = shift.name
    new_name = shift_in.name.strip() if shift_in.name is not None else old_name

    if new_name != old_name:
        existing = db.query(WorkShift).filter(WorkShift.name == new_name, WorkShift.id != shift_id).first()
        if existing:
            raise HTTPException(status_code=400, detail="Смена с таким наименованием уже существует")

        employees_in_shift = db.query(Employee).filter(Employee.shift == old_name).all()
        for emp in employees_in_shift:
            emp.shift = new_name

    if shift_in.name is not None:
        shift.name = new_name
    if shift_in.code is not None:
        shift.code = shift_in.code
    if shift_in.description is not None:
        shift.description = shift_in.description
    if shift_in.default_quota is not None:
        shift.default_quota = shift_in.default_quota
    if shift_in.is_active is not None:
        shift.is_active = shift_in.is_active

    db.commit()
    db.refresh(shift)

    _sync_schedule_rule_shift_quotas(db)
    return shift


@router.delete("/{shift_id}")
def delete_shift(shift_id: int, db: Session = Depends(get_db)):
    shift = db.query(WorkShift).filter(WorkShift.id == shift_id).first()
    if not shift:
        raise HTTPException(status_code=404, detail="Смена не найдена")

    assigned_emp = db.query(Employee).filter(Employee.shift == shift.name, Employee.is_active == True).first()
    if assigned_emp:
        raise HTTPException(
            status_code=400,
            detail=f"Нельзя удалить смену «{shift.name}», так как она назначена сотруднику ({assigned_emp.full_name}). Сначала измените смену сотрудника.",
        )

    db.delete(shift)
    db.commit()

    _sync_schedule_rule_shift_quotas(db)
    return {"message": "Смена удалена"}
