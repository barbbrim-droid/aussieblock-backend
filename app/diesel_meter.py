"""Yard diesel meter log. The yard controller posts each metered fill here.

Kept apart from FuelTransaction on purpose: drivers log fills by hand (/fuel/manual),
so putting meter readings in the same table would count the same fuel twice in costs.
"""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field as PField
from sqlmodel import Field, Session, SQLModel, select

from .auth import require_staff
from .db import get_session
from .mixer import require_device_key

router = APIRouter(tags=["diesel meter"])


class DieselMeterFill(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    device_id: str = Field(index=True)
    gallons: float
    pulses: int = 0
    uptime_ms: Optional[int] = None
    received_at: datetime = Field(default_factory=datetime.utcnow)


class FillIn(BaseModel):
    device_id: str
    gallons: float = PField(ge=0, le=5000)
    pulses: int = 0
    uptime_ms: Optional[int] = None


@router.post("/fuel_fill")
def post_fill(body: FillIn, _: None = Depends(require_device_key), s: Session = Depends(get_session)):
    """Record one metered fill (device only). A resend of the last fill isn't stored twice."""
    last = s.exec(select(DieselMeterFill).where(DieselMeterFill.device_id == body.device_id)
                  .order_by(DieselMeterFill.id.desc())).first()
    if last and body.uptime_ms is not None and (last.uptime_ms, last.pulses) == (body.uptime_ms, body.pulses):
        return {"ok": True, "duplicate": True, "id": last.id}
    row = DieselMeterFill(**body.model_dump())
    s.add(row); s.commit(); s.refresh(row)
    return {"ok": True, "duplicate": False, "id": row.id}


@router.get("/fuel_fill")
def list_fills(limit: int = 100, _=Depends(require_staff), s: Session = Depends(get_session)):
    """Newest metered fills first (staff only)."""
    return s.exec(select(DieselMeterFill).order_by(DieselMeterFill.id.desc()).limit(min(max(limit, 1), 1000))).all()
