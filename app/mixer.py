"""Mixer-drum telemetry endpoint.

The on-truck sensor box posts one summary per load to /api/mixer/load and
authenticates with a shared secret in the X-Device-Key header (no per-user
login — it's a headless device). Readings are stored standalone; they're
best-effort linked to a Truck by label so the board can show them, but the
endpoint never touches the order/load dispatch flow.

Set MIXER_DEVICE_KEY in the environment to the secret the devices send;
defaults to "ab-mixer-change-me" for local dev.
"""
import os
import secrets
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel
from sqlmodel import Session, select

from .auth import require_staff
from .db import get_session
from .models import Load, MixerReading, MixerReset, MixerWaterTemp, Order, Truck, User, WaterValveState

router = APIRouter(prefix="/api/mixer", tags=["mixer"])

# Shared secret the on-truck devices send in the X-Device-Key header. Override
# with MIXER_DEVICE_KEY in production — the default is for local dev only.
DEVICE_KEY = os.getenv("MIXER_DEVICE_KEY", "").strip() or "ab-mixer-change-me"


def require_device_key(x_device_key: str = Header(default="")):
    """Reject any post that doesn't carry the shared device secret. Uses a
    constant-time compare so the key can't be guessed by timing."""
    if not secrets.compare_digest((x_device_key or "").strip(), DEVICE_KEY):
        raise HTTPException(401, "Invalid or missing device key")


class MixerLoadIn(BaseModel):
    """One load's telemetry as the device reports it. `started_at`/`ended_at`
    are epoch seconds; everything but `load_uid` is optional so a sensor that
    can't read a field still posts the rest."""
    load_uid: str
    truck_id: Optional[str] = None        # the truck label/id the device knows itself by
    started_at: Optional[float] = None    # epoch seconds
    ended_at: Optional[float] = None      # epoch seconds
    gallons: Optional[float] = None
    total_revs: Optional[int] = None
    charge_revs: Optional[int] = None
    discharge_revs: Optional[int] = None
    max_rpm: Optional[float] = None
    avg_rpm: Optional[float] = None
    dir: Optional[str] = None             # current drum direction: "charge" | "discharge" | "idle"
    pressure_idx_avg: Optional[float] = None
    pressure_idx_max: Optional[float] = None
    mix_temp_c: Optional[float] = None
    mix_temp_f: Optional[float] = None
    batt_pct: Optional[float] = None
    batt_v: Optional[float] = None
    fw: Optional[str] = None


def _from_epoch(secs: Optional[float]) -> Optional[datetime]:
    """Epoch seconds -> naive UTC datetime (matches the rest of the app, which
    stores naive UTC). Bad/blank values just become None."""
    if secs is None:
        return None
    try:
        return datetime.utcfromtimestamp(float(secs))
    except (ValueError, OSError, OverflowError):
        return None


def _reading_json(r: MixerReading) -> dict:
    return {
        "load_uid": r.load_uid,
        "truck": r.truck_label or "—",
        "truck_id": r.truck_id,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "ended_at": r.ended_at.isoformat() if r.ended_at else None,
        "gallons": r.gallons,
        "total_revs": r.total_revs,
        "charge_revs": r.charge_revs,
        "discharge_revs": r.discharge_revs,
        "max_rpm": r.max_rpm,
        "avg_rpm": r.avg_rpm,
        "dir": r.dir,
        "pressure_idx_avg": r.pressure_idx_avg,
        "pressure_idx_max": r.pressure_idx_max,
        "mix_temp_c": r.mix_temp_c,
        "mix_temp_f": r.mix_temp_f,
        "batt_pct": r.batt_pct,
        "batt_v": r.batt_v,
        "fw": r.fw,
        "received_at": r.received_at.isoformat() if r.received_at else None,
    }


# Dispatch stages that mean concrete is in (or about to be in) the drum.
ACTIVE_LOAD_STATUSES = ("batched", "enroute", "onsite")


@router.get("/active-load")
def active_load(truck: str = Query(..., description="Truck label, e.g. 'RTS 7329'"),
                _: None = Depends(require_device_key),
                s: Session = Depends(get_session)):
    """Is this truck carrying a confirmed load right now? (device only — X-Device-Key)

    The on-truck gateway polls this so the drum temperature only gets recorded
    while dispatch shows the truck batched, en route or on site. Checks per-load
    rows (split pours) first, then single-truck orders."""
    label = (truck or "").strip()
    t = s.exec(select(Truck).where(Truck.label == label)).first() if label else None
    if not t:
        return {"active": False, "truck": label, "reason": "unknown truck"}

    ld = s.exec(select(Load)
                .where(Load.truck_id == t.id)
                .where(Load.status.in_(ACTIVE_LOAD_STATUSES))
                .order_by(Load.id.desc())).first()
    if ld:
        o = s.get(Order, ld.order_id)
        return {"active": True, "truck": label, "status": ld.status,
                "ref": o.ref if o else None, "load_seq": ld.seq}

    o = s.exec(select(Order)
               .where(Order.truck_id == t.id)
               .where(Order.status.in_(ACTIVE_LOAD_STATUSES))
               .order_by(Order.id.desc())).first()
    if o:
        return {"active": True, "truck": label, "status": o.status,
                "ref": o.ref, "load_seq": None}
    return {"active": False, "truck": label}


@router.post("/load")
def post_load(body: MixerLoadIn, _: None = Depends(require_device_key),
              s: Session = Depends(get_session)):
    """Record one load's mixer telemetry (device only — needs X-Device-Key).

    Upsert on `load_uid`: a live device re-posts the same load_uid as the load runs
    (every ~30 s), so a matching row is refreshed in place rather than duplicated —
    this keeps one row per load whose figures climb as the drum turns. A field sent as
    null leaves the stored value untouched (a partial post never wipes data), and an
    already-claimed reading keeps its order_ref."""
    uid = (body.load_uid or "").strip()
    if not uid:
        raise HTTPException(422, "load_uid is required")

    # Best-effort link to a Truck by matching the device's truck_id to Truck.label.
    truck_label = (body.truck_id or "").strip() or None
    truck_id = None
    if truck_label:
        t = s.exec(select(Truck).where(Truck.label == truck_label)).first()
        if t:
            truck_id = t.id

    existing = s.exec(select(MixerReading).where(MixerReading.load_uid == uid)).first()
    r = existing or MixerReading(load_uid=uid)
    r.truck_label = truck_label
    r.truck_id = truck_id
    if body.started_at is not None: r.started_at = _from_epoch(body.started_at)
    if body.ended_at is not None:   r.ended_at = _from_epoch(body.ended_at)
    if body.gallons is not None:          r.gallons = body.gallons
    if body.total_revs is not None:       r.total_revs = body.total_revs
    if body.charge_revs is not None:      r.charge_revs = body.charge_revs
    if body.discharge_revs is not None:   r.discharge_revs = body.discharge_revs
    if body.max_rpm is not None:          r.max_rpm = body.max_rpm
    if body.avg_rpm is not None:          r.avg_rpm = body.avg_rpm
    if body.dir is not None:              r.dir = (body.dir or "").strip() or None
    if body.pressure_idx_avg is not None: r.pressure_idx_avg = body.pressure_idx_avg
    if body.pressure_idx_max is not None: r.pressure_idx_max = body.pressure_idx_max
    if body.mix_temp_c is not None:       r.mix_temp_c = body.mix_temp_c
    if body.mix_temp_f is not None:       r.mix_temp_f = body.mix_temp_f
    if body.batt_pct is not None:         r.batt_pct = body.batt_pct
    if body.batt_v is not None:           r.batt_v = body.batt_v
    if (body.fw or "").strip():           r.fw = body.fw.strip()
    r.received_at = datetime.utcnow()
    s.add(r); s.commit(); s.refresh(r)
    return {"ok": True, "duplicate": existing is not None, "reading": _reading_json(r)}


def _apply_resets(j: dict, received_at, resets: dict) -> dict:
    """Zero a reading's water/drum figures if staff reset that truck's total at or
    after this reading was received (display-only — the stored row is untouched)."""
    label = j.get("truck")
    if not received_at or not label:
        return j
    wr = resets.get((label, "water"))
    if wr and wr >= received_at:
        j["gallons"] = 0
    dr = resets.get((label, "drum"))
    if dr and dr >= received_at:
        j["total_revs"] = j["charge_revs"] = j["discharge_revs"] = 0
    return j


@router.get("/readings")
def list_readings(limit: int = Query(100, ge=1, le=1000),
                  truck: Optional[str] = None,
                  s: Session = Depends(get_session)):
    """Newest-first mixer readings, optionally filtered to one truck label. Honors
    any staff 'zero totals' resets (a metric reads 0 until a newer load posts)."""
    q = select(MixerReading)
    if truck and truck.strip():
        q = q.where(MixerReading.truck_label == truck.strip())
    q = q.order_by(MixerReading.received_at.desc(), MixerReading.id.desc()).limit(limit)
    resets = {(x.truck_label, x.metric): x.reset_at for x in s.exec(select(MixerReset)).all()}
    return [_apply_resets(_reading_json(r), r.received_at, resets) for r in s.exec(q).all()]


class MixerResetIn(BaseModel):
    truck: str                # truck label whose total to zero
    metric: str               # "water" | "drum"


@router.post("/reset")
def reset_total(body: MixerResetIn, _: User = Depends(require_staff),
                s: Session = Depends(get_session)):
    """Zero one truck's displayed water OR drum total (staff only). Records the
    reset time; the Mixer panel then shows 0 for that metric until the truck posts
    a newer load. Does not delete readings or alter any ticket's captured water."""
    truck = (body.truck or "").strip()
    metric = (body.metric or "").strip().lower()
    if not truck:
        raise HTTPException(422, "truck is required")
    if metric not in ("water", "drum"):
        raise HTTPException(422, "metric must be 'water' or 'drum'")
    row = s.exec(select(MixerReset).where(
        MixerReset.truck_label == truck, MixerReset.metric == metric)).first()
    now = datetime.utcnow()
    if row:
        row.reset_at = now
    else:
        row = MixerReset(truck_label=truck, metric=metric, reset_at=now)
    s.add(row); s.commit()
    return {"ok": True, "truck": truck, "metric": metric, "reset_at": now.isoformat()}


@router.delete("/readings/{load_uid}")
def delete_reading(load_uid: str, _: None = Depends(require_device_key),
                   s: Session = Depends(get_session)):
    """Delete one reading by load_uid (needs X-Device-Key) — for clearing bench/test
    rows. Idempotent: returns ok even if it was already gone."""
    r = s.exec(select(MixerReading).where(MixerReading.load_uid == load_uid)).first()
    if r:
        s.delete(r); s.commit()
    return {"ok": True, "removed": load_uid, "existed": r is not None}


# ──────────────────────────── Batch water-tank temp ─────────────────────────
# A standalone DS18B20 node in the plant's batch-water tank posts its current
# temperature here on a timer (not per-load). We keep only the latest reading per
# station so the dashboard can show a live "Batch Water Tank" tile.

class WaterTempIn(BaseModel):
    """A water-tank temp sample. `station` names which tank (e.g. "Batch Plant").
    Send °C or °F (or both) — the server fills in whichever is missing."""
    station: Optional[str] = None
    temp_c: Optional[float] = None
    temp_f: Optional[float] = None
    fw: Optional[str] = None


def _water_temp_json(w: MixerWaterTemp) -> dict:
    return {
        "station": w.station,
        "temp_c": w.temp_c,
        "temp_f": w.temp_f,
        "fw": w.fw,
        "received_at": w.received_at.isoformat() if w.received_at else None,
    }


@router.post("/water_temp")
def post_water_temp(body: WaterTempIn, _: None = Depends(require_device_key),
                    s: Session = Depends(get_session)):
    """Record the latest batch-water-tank temp for a station (device only — needs
    X-Device-Key). Upserts one row per station so the dashboard shows the current
    tank temperature. If only one of °C/°F is sent, the other is computed."""
    station = (body.station or "").strip() or "Batch Plant"

    c, f = body.temp_c, body.temp_f
    if c is None and f is not None:
        c = (f - 32.0) * 5.0 / 9.0
    if f is None and c is not None:
        f = c * 9.0 / 5.0 + 32.0
    if c is None and f is None:
        raise HTTPException(422, "temp_c or temp_f is required")

    row = s.exec(select(MixerWaterTemp).where(MixerWaterTemp.station == station)).first()
    now = datetime.utcnow()
    if row:
        row.temp_c, row.temp_f = c, f
        row.fw = (body.fw or "").strip() or None
        row.received_at = now
    else:
        row = MixerWaterTemp(station=station, temp_c=c, temp_f=f,
                             fw=(body.fw or "").strip() or None, received_at=now)
    s.add(row); s.commit(); s.refresh(row)
    return {"ok": True, "water_temp": _water_temp_json(row)}


@router.get("/water_temp")
def list_water_temps(s: Session = Depends(get_session)):
    """Latest water-tank temp per station, newest first. Read-only (no auth) so the
    dashboard can show a live tile."""
    q = select(MixerWaterTemp).order_by(MixerWaterTemp.received_at.desc())
    return [_water_temp_json(w) for w in s.exec(q).all()]


@router.delete("/water_temp/{station}")
def delete_water_temp(station: str, _: None = Depends(require_device_key),
                      s: Session = Depends(get_session)):
    """Remove a station's water-temp row (needs X-Device-Key) — for retiring a probe
    or clearing a renamed/test station. Idempotent: ok even if already gone."""
    row = s.exec(select(MixerWaterTemp).where(MixerWaterTemp.station == station)).first()
    if row:
        s.delete(row); s.commit()
    return {"ok": True, "removed": station, "existed": row is not None}


# ──────────────────────────── Water fill valve ──────────────────────────────
# The relay system opens/closes a 120V fill solenoid from a float switch; an ESP32
# reads the same state and posts it here so the dashboard can show OPEN / CLOSED.

class WaterValveIn(BaseModel):
    station: Optional[str] = None
    valve_open: bool
    device_id: Optional[str] = None
    fw: Optional[str] = None


def _water_valve_json(v: WaterValveState) -> dict:
    return {
        "station": v.station,
        "valve_open": v.valve_open,
        "changed_at": v.changed_at.isoformat() if v.changed_at else None,
        "device_id": v.device_id,
        "fw": v.fw,
        "received_at": v.received_at.isoformat() if v.received_at else None,
    }


@router.post("/water_valve")
def post_water_valve(body: WaterValveIn, _: None = Depends(require_device_key),
                     s: Session = Depends(get_session)):
    """Record the current fill-valve state for a station (device only — needs
    X-Device-Key). Upserts one row per station; `changed_at` moves only when the
    state actually flips, so the dashboard can say how long it's been open."""
    station = (body.station or "").strip() or "Water Fill"
    row = s.exec(select(WaterValveState).where(WaterValveState.station == station)).first()
    now = datetime.utcnow()
    if row is None:
        row = WaterValveState(station=station, valve_open=body.valve_open, changed_at=now)
    elif row.valve_open != body.valve_open:
        row.valve_open = body.valve_open
        row.changed_at = now
    row.device_id = (body.device_id or "").strip() or None
    row.fw = (body.fw or "").strip() or None
    row.received_at = now
    s.add(row); s.commit(); s.refresh(row)
    return {"ok": True, "water_valve": _water_valve_json(row)}


@router.get("/water_valve")
def list_water_valves(s: Session = Depends(get_session)):
    """Latest fill-valve state per station. Read-only (no auth) for the dashboard."""
    q = select(WaterValveState).order_by(WaterValveState.station)
    return [_water_valve_json(v) for v in s.exec(q).all()]


@router.delete("/water_valve/{station}")
def delete_water_valve(station: str, _: None = Depends(require_device_key),
                       s: Session = Depends(get_session)):
    """Remove a station's valve row (needs X-Device-Key). Idempotent."""
    row = s.exec(select(WaterValveState).where(WaterValveState.station == station)).first()
    if row:
        s.delete(row); s.commit()
    return {"ok": True, "removed": station, "existed": row is not None}
