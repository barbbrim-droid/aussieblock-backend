"""Plant water system: circulating pump, two tank valves, and a fill-valve lockout.

An ESP32 with a relay board posts what its outputs are doing to /api/plant_water/device
every few seconds (X-Device-Key) and gets back what staff asked for.

The fill valve still runs off its own float relay. This only adds a lockout in series,
so the dashboard can hold it closed but can never force it open past the float.
"""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Field, Session, SQLModel, select

from .auth import require_staff
from .db import get_session
from .mixer import require_device_key
from .models import User

router = APIRouter(prefix="/api/plant_water", tags=["plant water"])
BOARD_LOST_SECONDS = 45
KEEP_EVENTS = 200
OUTPUTS = ("pump", "ag_suction", "bg_return", "fill_lock")


class PlantWaterState(SQLModel, table=True):
    """Single row (id 1). Plain names are what staff asked for; act_* is what the board reports."""
    id: Optional[int] = Field(default=None, primary_key=True)
    pump: bool = False
    ag_suction: bool = False        # above-ground tank suction valve, normally closed
    bg_return: bool = True          # below-ground tank return valve, normally open
    fill_lock: bool = False         # True = fill valve held closed; False = float decides
    act_pump: bool = False
    act_ag_suction: bool = False
    act_bg_return: bool = True
    act_fill_lock: bool = False
    pump_changed_at: Optional[datetime] = None   # when the board last reported a start/stop
    note: Optional[str] = None                   # board's reason when it is not doing as asked
    fw: Optional[str] = None
    received_at: Optional[datetime] = None


class PlantWaterEvent(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    at: datetime = Field(default_factory=datetime.utcnow)
    output: str
    on: bool
    by: str


class DeviceIn(BaseModel):
    pump: bool
    ag_suction: bool
    bg_return: bool
    fill_lock: bool
    note: str = ""
    fw: str = ""


class CommandIn(BaseModel):
    pump: Optional[bool] = None
    ag_suction: Optional[bool] = None
    bg_return: Optional[bool] = None
    fill_lock: Optional[bool] = None


def _row(s: Session) -> PlantWaterState:
    return s.get(PlantWaterState, 1) or PlantWaterState(id=1)


def _status(s: Session) -> dict:
    r = _row(s)
    online = bool(r.received_at and (datetime.utcnow() - r.received_at).total_seconds() < BOARD_LOST_SECONDS)
    ev = s.exec(select(PlantWaterEvent).order_by(PlantWaterEvent.id.desc()).limit(8)).all()
    return {
        "want": {k: getattr(r, k) for k in OUTPUTS},
        "actual": {k: getattr(r, "act_" + k) for k in OUTPUTS},
        "board_online": online,
        "note": r.note, "fw": r.fw,
        "pump_changed_at": r.pump_changed_at.isoformat() if r.pump_changed_at else None,
        "received_at": r.received_at.isoformat() if r.received_at else None,
        "events": [{"at": e.at.isoformat(), "output": e.output, "on": e.on, "by": e.by} for e in ev],
    }


@router.post("/device")
def device_sync(body: DeviceIn, _: None = Depends(require_device_key), s: Session = Depends(get_session)):
    """Board check-in (device only, needs X-Device-Key)."""
    r = _row(s)
    now = datetime.utcnow()
    if r.received_at is None or r.act_pump != body.pump:
        r.pump_changed_at = now
    for k in OUTPUTS:
        setattr(r, "act_" + k, getattr(body, k))
    r.note, r.fw, r.received_at = body.note or None, body.fw or None, now
    s.add(r); s.commit(); s.refresh(r)
    return {k: getattr(r, k) for k in OUTPUTS}


@router.post("/command")
def set_command(body: CommandIn, user: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Change one or more outputs (staff only)."""
    r = _row(s)
    want = {k: getattr(r, k) if getattr(body, k) is None else getattr(body, k) for k in OUTPUTS}
    if want["pump"] and not (want["bg_return"] or want["ag_suction"]):
        raise HTTPException(409, "The pump needs the above-ground suction or the below-ground return open. "
                                 "Open one first, or stop the pump.")
    for k in OUTPUTS:
        if getattr(r, k) != want[k]:
            setattr(r, k, want[k])
            s.add(PlantWaterEvent(output=k, on=want[k], by=user.email))
    s.add(r); s.commit()
    old = s.exec(select(PlantWaterEvent).order_by(PlantWaterEvent.id.desc()).offset(KEEP_EVENTS)).all()
    if old:
        for e in old:
            s.delete(e)
        s.commit()
    return _status(s)


@router.get("/status")
def get_status(_: User = Depends(require_staff), s: Session = Depends(get_session)):
    return _status(s)
