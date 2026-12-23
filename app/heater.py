"""Plant water heater/chiller (Pentair UltraTemp): off / heat / cool and target temps.

A Waveshare ESP32-S3 at the heater posts its status to /api/heater/device about
every 10 s with the shared X-Device-Key (MIXER_DEVICE_KEY) and gets back the mode
staff picked, that mode's target, and the latest tank temp. The board is the
thermostat: with no fresh tank temp for 10 minutes it turns the unit off.

Heat and cool keep separate targets, so switching modes never reuses the wrong one.
HEATER_WATER_STATION picks which water-temp station to use (default "Water Tank").
"""
import os
from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field as PField
from sqlmodel import Field, Session, SQLModel, select

from .auth import require_staff
from .db import get_session
from .mixer import require_device_key
from .models import MixerWaterTemp, User

router = APIRouter(prefix="/api/heater", tags=["heater"])
Mode = Literal["off", "heat", "cool"]
WATER_STATION = os.getenv("HEATER_WATER_STATION", "").strip() or "Water Tank"
BOARD_LOST_SECONDS = 60


class HeaterState(SQLModel, table=True):
    """Single row (id 1): what staff asked for, and what the board last reported."""
    id: Optional[int] = Field(default=None, primary_key=True)
    mode: str = "off"
    heat_target_f: float = 103.0
    cool_target_f: float = 60.0
    changed_by: Optional[str] = None
    changed_at: Optional[datetime] = None
    commanded: str = "off"
    heater_reports: str = "off"
    heater_online: bool = False
    reason: Optional[str] = None
    received_at: Optional[datetime] = None


class DeviceStatusIn(BaseModel):
    commanded: Mode
    heater_reports: Mode
    heater_online: bool
    reason: str = ""


class CommandIn(BaseModel):
    mode: Mode
    # The firmware enforces the same outer limits (104 max heat, 45 min cool).
    heat_target_f: Optional[float] = PField(default=None, ge=60, le=104)
    cool_target_f: Optional[float] = PField(default=None, ge=45, le=90)


def _row(s: Session) -> HeaterState:
    return s.get(HeaterState, 1) or HeaterState(id=1)


def _water(s: Session) -> tuple[Optional[float], Optional[float]]:
    """(tank temp in F, its age in seconds), or (None, None)."""
    w = s.exec(select(MixerWaterTemp).where(MixerWaterTemp.station == WATER_STATION)).first()
    if not w or w.temp_f is None or not w.received_at:
        return None, None
    return w.temp_f, max(0.0, (datetime.utcnow() - w.received_at).total_seconds())


def _status(s: Session) -> dict:
    r = _row(s)
    water_f, age = _water(s)
    online = bool(r.received_at and (datetime.utcnow() - r.received_at).total_seconds() < BOARD_LOST_SECONDS)
    return {
        "mode": r.mode, "heat_target_f": r.heat_target_f, "cool_target_f": r.cool_target_f,
        "changed_by": r.changed_by,
        "changed_at": r.changed_at.isoformat() if r.changed_at else None,
        "board_online": online,
        "heater_online": online and r.heater_online,
        "commanded": r.commanded, "heater_reports": r.heater_reports, "reason": r.reason,
        "received_at": r.received_at.isoformat() if r.received_at else None,
        "water_f": water_f, "water_age_s": age,
    }


@router.post("/device")
def device_sync(body: DeviceStatusIn, _: None = Depends(require_device_key),
                s: Session = Depends(get_session)):
    """Board check-in (device only, needs X-Device-Key)."""
    r = _row(s)
    r.commanded, r.heater_reports = body.commanded, body.heater_reports
    r.heater_online, r.reason, r.received_at = body.heater_online, body.reason, datetime.utcnow()
    s.add(r); s.commit(); s.refresh(r)
    water_f, age = _water(s)
    return {"mode": r.mode, "target_f": r.cool_target_f if r.mode == "cool" else r.heat_target_f,
            "water_f": water_f, "water_age_s": age}


@router.post("/command")
def set_command(body: CommandIn, user: User = Depends(require_staff),
                s: Session = Depends(get_session)):
    """Pick off / heat / cool and the target temps (staff only)."""
    r = _row(s)
    r.mode = body.mode
    if body.heat_target_f is not None:
        r.heat_target_f = body.heat_target_f
    if body.cool_target_f is not None:
        r.cool_target_f = body.cool_target_f
    r.changed_by, r.changed_at = user.email, datetime.utcnow()
    s.add(r); s.commit()
    return _status(s)


@router.get("/status")
def get_status(_: User = Depends(require_staff), s: Session = Depends(get_session)):
    return _status(s)
