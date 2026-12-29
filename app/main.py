"""Aussieblock Ready Mix — backend API.

Run it:
    uvicorn app.main:app --reload

Then open the interactive docs:
    http://localhost:8000/docs

Every endpoint below returns JSON in the exact shape the customer app expects,
so wiring the front-end to it later is a drop-in.
"""
import asyncio
import httpx
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError
from typing import List, Optional
import glob
import json
import os
import re
import secrets
import shutil
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends, HTTPException, status, BackgroundTasks, UploadFile, File, Form, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel
from sqlmodel import Session, select

from datetime import date, datetime, timedelta, timezone
try:
    from zoneinfo import ZoneInfo
    _BIZ_TZ = ZoneInfo("America/Chicago")   # San Angelo is US Central
except Exception:   # noqa: BLE001 — zoneinfo/tzdata missing → fall back to slack below
    _BIZ_TZ = None

from .db import init_db, get_session, engine
from .seed import seed_if_empty
from .models import Customer, Truck, Order, PlusLoadRequest, User, Invoice, Doc, Load, FuelTransaction, Material, MaterialReceipt, MixDesign, MixerReading, PurchaseOrder, Driver, InvoicePaidOverride, Message, PlantChecklist, Employee, TimeEntry, WeightTicket, IncentiveDay, IncentivePayout, IncentiveExclusion
from .auth import (
    verify_password, hash_password, create_access_token, get_current_user, require_staff, require_finance,
    require_driver, require_timeclock, require_sales,
)


class CustomerLoginIn(BaseModel):
    """Body for creating/resetting a customer's login (staff action)."""
    email: str
    password: str
    phone: str = ""               # optional — updates the customer's contact phone (used for the invite text)


class StaffLoginIn(BaseModel):
    """Body for creating/resetting a login. role: 'staff' = the dispatch operator
    (full board); 'worker' = a customer's field person, scoped to ONE company
    (their orders + tracking only, no billing, no board)."""
    email: str = ""               # required for most logins; a driver may instead sign in with a PIN (no email)
    password: str = ""            # required for a NEW login; blank when editing = keep current password
    role: str = "worker"
    phone: str = ""               # worker's cell, so they can be texted their login
    customer_id: int | None = None  # REQUIRED for a worker — the company they work for (scopes what they see)
    project: str = ""             # their current project/job (label only)
    company: str = ""             # for a 'driver' login: the driver's name (matches Order.driver)
    pin: str = ""                 # for a 'driver' login: 4–6 digit tablet sign-in PIN (blank = leave unchanged)


class OrderIn(BaseModel):
    """Body for scheduling a new order (staff action). `truck` is optional — an
    order starts 'scheduled' and a truck can be assigned later from the board."""
    customer_id: int
    site: str
    mix: str
    qty: str
    scheduled_for: str            # date the customer wants it (e.g. "2026-06-10")
    time: str = ""                # delivery time (e.g. "9:30 AM" or "08:00")
    truck: str | None = None      # optional truck label to assign now
    driver: str = ""              # optional driver name to assign now
    notes: str = ""               # delivery instructions (optional)
    slump: str = ""
    admixtures: list[str] = []
    use_for: str = ""
    project: str = ""             # optional project / job name


class OrderRequestIn(BaseModel):
    """Body for a customer placing an order from the app (becomes 'requested')."""
    site: str
    mix: str
    qty: str
    scheduled_for: str
    time: str = ""
    notes: str = ""
    slump: str = ""
    admixtures: list[str] = []
    use_for: str = ""
    project: str = ""             # optional project / job name


class TruckIn(BaseModel):
    """Body for adding/updating a truck (staff action). `gps_device_id` is the
    One Step GPS device id used to match live positions; `fluidsecure_vehicle_id`
    is the FluidSecure vehicle number used to attach fuel fills — both optional."""
    label: str
    gps_device_id: str | None = None
    fluidsecure_vehicle_id: str | None = None
    notes: str = ""
    kind: str = "mixer"           # "mixer" (ready-mix) or "aggregate" (rock/sand hauler)


class TextInviteIn(BaseModel):
    """Body for sending a customer an invite text via the texting service."""
    message: str


class CodIn(BaseModel):
    cod: bool


class ChargeIn(BaseModel):
    amount: float | None = None
from .integrations.onestep_gps import (
    gps_poll_loop, arrival_pending, learn_site_location,
    pin_job_location, pin_load_job_location, stamp_onsite, stamp_departed,
    _haversine_m,
)
from .integrations.fluidsecure import fuel_poll_loop, ingest_csv as ingest_fuel_csv, veh_keys
from .integrations.fuel_email import fuel_email_loop
from .integrations.moby_mix_csv import import_orders_from_csv
from .integrations.quickbooks import (
    get_billing_for_customer, sync_ar_from_quickbooks, qbo_sync_loop,
    import_customers_from_quickbooks, backfill_customer_emails, get_invoice_pay_link,
    name_key, find_customer_by_name, create_qbo_customer,
    create_cod_invoice, cod_link_from_existing, cod_invoice_status,
)
from .integrations.sms import send_sms
from .ticketgen import convert as ticket_convert
from . import pricing
from . import config
from . import mixer
from .pump import router as pump_router
from .heater import router as heater_router
from .plant_water import router as plant_water_router
from .diesel_meter import router as diesel_meter_router


async def keepalive_loop() -> None:
    """Self-ping so the host never spins the service down for being idle.

    Render (and similar hosts) put a web service to sleep after ~15 min with no
    inbound traffic; the first request after that takes 30-60s to answer, which
    was timing out the dispatch board first thing in the morning or after a quiet
    spell. Hitting our own public /health every 10 min counts as inbound traffic,
    so the service stays warm and there's no cold start to wait on.

    The URL comes from RENDER_EXTERNAL_URL (Render sets this automatically to the
    service's public https URL) or an explicit KEEPALIVE_URL override. When neither
    is set — e.g. local dev — the loop does nothing, so it's a no-op off Render.
    """
    base = (os.environ.get("KEEPALIVE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    if not base:
        print("Keep-alive: no RENDER_EXTERNAL_URL/KEEPALIVE_URL set — self-ping disabled (fine for local dev).")
        return
    url = f"{base}/health"
    print(f"Keep-alive: pinging {url} every 600s to stay warm.")
    while True:
        # Sleep first: at startup we're obviously already awake, so there's no
        # need to ping immediately — wait out the first interval, then keep it warm.
        await asyncio.sleep(600)   # 10 min — safely under the ~15 min idle window
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                await client.get(url)
        except Exception as e:   # never let a network hiccup kill the loop
            print("Keep-alive ping error:", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    seed_if_empty()
    with Session(engine) as _s:
        _ensure_materials(_s)   # seed/backfill materials + apply any dated rate revisions on deploy
        _flag_fuel_odometers(_s)   # surface fuel fills whose typed mileage doesn't add up
        _repair_wt_dates(_s)       # driver tickets the photo reader dated somewhere implausible
        _ensure_incentive_exclusions(_s)   # P&L drivers never get the daily bonus
        _ensure_fleet(_s)                  # trucks from FLEET_TRUCKS exist on the board
    tasks = [
        asyncio.create_task(gps_poll_loop()),   # live truck updates
        asyncio.create_task(stale_order_sweep_loop()),   # nothing stays "ongoing" past its pour day
        asyncio.create_task(qbo_sync_loop()),   # periodic QuickBooks A/R sync
        asyncio.create_task(keepalive_loop()),  # self-ping so the host never spins us down
    ]
    # FluidSecure retired 2026-06-23 — fuel now comes from the on-truck ESP32
    # meters via POST /api/fuel/fill. The poll/email loops are no longer started.
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="Aussieblock Ready Mix API", version="0.1.0", lifespan=lifespan)

# Allow the front-end (running on another port) to call this during development.
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)

# Mixer-drum telemetry (device-authenticated, separate from the dispatch flow).
app.include_router(mixer.router)

# Yard pump relay — driver PIN auth + ESP32 polling.
app.include_router(pump_router)

# Plant water heater/chiller: staff pick mode + temp; the ESP32 at the unit polls for it.
app.include_router(heater_router)

# Plant water: circulating pump + tank valves; the ESP32 relay board polls for commands.
app.include_router(plant_water_router)
app.include_router(diesel_meter_router)   # yard diesel meter log


LOAD_SIZE_YD = 10.0   # one truck-load; orders over this are continuous pours, split into loads


def _split_loads(qty: str):
    """Yards per load for a pour. '80' -> [10]*8; '25' -> [10,10,5]. Returns [] for a
    single-truck order (<= 10 yd)."""
    total = pricing._num(qty)
    if total <= LOAD_SIZE_YD + 1e-9:
        return []
    loads, rem = [], total
    while rem > LOAD_SIZE_YD + 1e-9:
        loads.append(LOAD_SIZE_YD); rem -= LOAD_SIZE_YD
    loads.append(round(rem, 2))
    return loads


def _create_loads(order: Order, s: Session):
    """Create the per-load rows for a continuous pour (no-op for single-load orders)."""
    sizes = _split_loads(order.qty)
    for i, q in enumerate(sizes, start=1):
        s.add(Load(order_id=order.id, seq=i, qty=("%g" % q), status="scheduled"))
    if sizes:
        s.commit()


def _rollup_pour(o: Order, s: Session):
    """Roll a pour's progress up from its loads (progress = delivered / ordered).

    Pours are NOT auto-completed: a big pour can take more loads than the ordered
    estimate, so finishing it is a deliberate staff action (set "complete" on the
    pour). We only keep progress current and mark it "ongoing" while in flight. A
    pour staff have already marked complete stays complete through later load edits
    (e.g. correcting a load's yards)."""
    loads = s.exec(select(Load).where(Load.order_id == o.id)).all()
    if not loads:
        return   # no loads added yet — leave the order as scheduled
    if o.status == "complete":
        return   # staff completed it manually — don't reopen on a load edit
    total = pricing._num(o.qty)
    delivered = sum(pricing._num(ld.qty) for ld in loads if ld.status == "complete")
    # A pour with loads in flight is "ongoing" (umbrella status) — each truck
    # carries its own per-load status. Progress is capped at 100% even if the
    # delivered yards run past the ordered estimate.
    o.status = "ongoing"
    o.progress = min(1.0, round(delivered / total, 3)) if total else 0.0
    s.add(o); s.commit()


def _complete_open_loads(o: Order, s: Session) -> int:
    """Dispatch marking a pour Complete finishes every load still in flight.

    The pour's Complete is the dispatcher's word that the job is done, so a load
    left at En route / On site / Pouring (a driver who never tapped Delivered, or
    a truck stage nobody stepped forward) shouldn't linger: it would keep the
    "x/y done" count short, hide the load from per-truck delivered yards, and
    leave the driver's tablet showing an open delivery. Each load gets the same
    stamping a manual "complete" would (progress, standby clock stop). Loads that
    are already complete are untouched, so their timestamps stay as recorded.
    Returns how many loads were finished. The caller commits."""
    n = 0
    for ld in s.exec(select(Load).where(Load.order_id == o.id)).all():
        if ld.status == "complete":
            continue
        ld.status = "complete"
        ld.progress = _STATUS_PROGRESS["complete"]
        stamp_departed(ld)
        s.add(ld)
        n += 1
    return n



# Order stages that mean a truck is (or was) out on the job. An order still in one
# of these after its pour day is over is a job nobody closed out on the board.
_IN_FLIGHT_STATUSES = {"batched", "enroute", "onsite", "pouring", "washout", "returning", "ongoing"}


def _finish_order(o: Order, s: Session, completed_on: str) -> None:
    """Mark an order complete the way the board's Complete does (progress, standby
    clock, completion date, mixer water, open loads), but dated `completed_on`
    (its pour day) instead of today so it lands on the right day everywhere."""
    o.status = "complete"
    o.progress = _STATUS_PROGRESS["complete"]
    stamp_departed(o)
    if not o.completed_at:
        o.completed_at = completed_on
    _capture_mixer_water(o, s)
    _complete_open_loads(o, s)
    s.add(o)


def _close_out_stale_orders(s: Session) -> list:
    """Every pour or delivery still in flight after its pour day is over gets
    completed — nothing is left 'ongoing' into the next day. A pour that runs past
    midnight is safe: only orders whose scheduled date is BEFORE today qualify, so
    tonight's job is untouched until tomorrow. An in-flight order still carrying a
    legacy "today"/"tomorrow" date (from before ISO dates) is closed too — it is
    long past. Requested / scheduled orders that never dispatched are left alone
    (they show as overdue on the board).
    Runs at startup and hourly; returns the refs it completed."""
    today = _business_today().isoformat()
    yesterday = (_business_today() - timedelta(days=1)).isoformat()
    done = []
    for o in s.exec(select(Order).where(Order.status.in_(_IN_FLIGHT_STATUSES))).all():
        d = (o.scheduled_for or "").strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}$", d):
            if d >= today:
                continue                      # today's (or a future) job — leave it alone
            pour_day = d
        else:
            # Legacy "today"/"tomorrow" date from before ISO dates were used — that
            # order is long past. Date its completion to the last thing that
            # happened on it (arrival, departure, a load), else yesterday, so it
            # never lands on today's numbers.
            pour_day = _order_last_activity_day(o, s) or yesterday
            if pour_day >= today:
                pour_day = yesterday
        _finish_order(o, s, pour_day)
        done.append(o.ref)
    if done:
        s.commit()
        print(f"closed out {len(done)} order(s) left in flight from past days: {', '.join(done)}")
    return done


def _order_last_activity_day(o: Order, s: Session):
    """ISO date of the most recent timestamp on an order or its loads, or None."""
    stamps = [o.onsite_at, o.departed_at]
    for ld in s.exec(select(Load).where(Load.order_id == o.id)).all():
        stamps += [ld.onsite_at, ld.departed_at]
        if ld.signed_at:
            try:
                stamps.append(datetime.fromisoformat(str(ld.signed_at).replace("Z", "+00:00")).replace(tzinfo=None))
            except ValueError:
                pass
    stamps = [t for t in stamps if isinstance(t, datetime)]
    return max(stamps).date().isoformat() if stamps else None


async def stale_order_sweep_loop():
    """Hourly: close out anything left in flight from a previous day."""
    while True:
        try:
            with Session(engine) as s:
                _close_out_stale_orders(s)
        except Exception as e:   # noqa: BLE001 — never let the sweep kill the app
            print("stale-order sweep failed:", e)
        await asyncio.sleep(3600)


@app.post("/orders/close-out-stale")
def close_out_stale_orders(_: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Complete every order still in flight from a previous day, now (staff)."""
    refs = _close_out_stale_orders(s)
    return {"completed": refs, "count": len(refs)}


def _load_ticket_prefix(ref: str, seq: int) -> str:
    """Files for a pour load's own batch ticket live alongside the order's, but
    namespaced by load (e.g. AB1042_L2.pdf, AB1042_L2_original.jpg)."""
    return f"{ref}_L{seq}"


def _driver_phone_map(s: Session) -> dict:
    """Driver name (lower-cased) -> phone, from the driver logins that have a phone
    on file. Surfaced on orders/loads so a customer can call the driver bringing
    their concrete. Two logins for the same name (email + PIN) resolve to whichever
    has a number."""
    out = {}
    for u in s.exec(select(User).where(User.role == "driver")).all():
        nm = (u.company or "").strip().lower()
        ph = (u.phone or "").strip()
        if nm and ph and nm not in out:
            out[nm] = ph
    return out


def _driver_phone(name, s: Session, ctx=None):
    nm = (name or "").strip().lower()
    if not nm or nm == "—":
        return None
    phones = ctx.driver_phones if ctx is not None else _driver_phone_map(s)
    return phones.get(nm)


def _load_json(ld: Load, s: Session, ref: str, ctx=None) -> dict:
    t = (ctx.trucks.get(ld.truck_id) if ctx else s.get(Truck, ld.truck_id)) if ld.truck_id else None
    prefix = _load_ticket_prefix(ref, ld.seq)
    # has_original is a filesystem glob per load; when a batch context is supplied
    # (the /orders board poll) it's answered from a single pre-read set instead.
    if ctx is not None:
        has_orig = bool(ld.batch_ticket == f"{prefix}.pdf" and prefix in ctx.original_prefixes)
    else:
        has_orig = bool(ld.batch_ticket == f"{prefix}.pdf"
                        and glob.glob(os.path.join(_batch_ticket_dir(), f"{prefix}_original.*")))
    return {
        "seq": ld.seq, "qty": ld.qty,
        "truck": t.label if t else "—", "driver": ld.driver or "—",
        "driver_phone": _driver_phone(ld.driver, s, ctx),
        "status": ld.status, "progress": round(ld.progress, 3),
        "has_batch_ticket": bool(ld.batch_ticket),
        "has_original": has_orig,
        "batch_status": ld.batch_status,   # "branding" while the branded ticket is still rendering
        "signed_by": ld.signed_by, "signed_at": ld.signed_at,
        "water_added": ld.water_added, "has_signature": bool(ld.signature),
        # On-site clock (UTC ISO) — the frontend shows live time-on-site for this truck.
        "onsite_at": (ld.onsite_at.isoformat() + "Z") if ld.onsite_at else None,
        "departed_at": (ld.departed_at.isoformat() + "Z") if ld.departed_at else None,
        "truck_position": ({"lat": t.lat, "lng": t.lng, "heading": t.heading}
                           if t and t.lat is not None else None),
    }


class _OrderJsonCtx:
    """Pre-computed lookups shared across a batch of _order_json() calls so the
    /orders board poll runs a handful of queries + one directory read instead of
    several DB gets and a filesystem glob *per order and per load*. That per-item
    work is invisible with a few orders but scales with the whole order history —
    which the board re-serializes on every 5-second poll — so on a growing dataset
    (and Render's network-attached disk) it's what makes the board slow to load.

    Passing ctx is optional: single-order endpoints call _order_json(o, s) with no
    ctx and each helper falls back to its own per-item lookups, exactly as before.
    """
    def __init__(self, s: Session):
        self.trucks = {t.id: t for t in s.exec(select(Truck)).all()}
        self.customers = {c.id: c for c in s.exec(select(Customer)).all()}
        self.loads_by_order: dict = {}
        for ld in s.exec(select(Load).order_by(Load.seq)).all():
            self.loads_by_order.setdefault(ld.order_id, []).append(ld)
        # Every filename in the batch-ticket dir, read once. An "…_original.<ext>"
        # upload is recorded by its prefix (the order ref, or "<ref>_L<seq>" for a
        # pour load) so has_original is an in-memory set check, not a glob per item.
        try:
            names = os.listdir(_batch_ticket_dir())
        except OSError:
            names = []
        self.original_prefixes = {n[: n.index("_original.")] for n in names if "_original." in n}
        self.driver_phones = _driver_phone_map(s)


def _order_json(o: Order, s: Session, ctx=None) -> dict:
    if ctx is not None:
        truck = ctx.trucks.get(o.truck_id) if o.truck_id else None
        customer = ctx.customers.get(o.customer_id) if o.customer_id else None
        loads = ctx.loads_by_order.get(o.id, [])
    else:
        truck = s.get(Truck, o.truck_id) if o.truck_id else None
        customer = s.get(Customer, o.customer_id) if o.customer_id else None
        loads = s.exec(select(Load).where(Load.order_id == o.id).order_by(Load.seq)).all()
    return {
        "ref": o.ref,
        "customer": customer.name if customer else None,
        "site": o.site,
        "mix": o.mix,
        "qty": o.qty,
        "when": o.scheduled_for,
        "time": o.time,
        "status": o.status,
        "truck": truck.label if truck else "—",
        "driver": o.driver or "—",
        "driver_phone": _driver_phone(o.driver, s, ctx),
        "progress": round(o.progress, 3),
        "notes": o.notes,
        "slump": o.slump,
        "admixtures": o.admixtures,
        "use_for": o.use_for,
        "project": o.project,
        "site_lat": o.site_lat,
        "site_lng": o.site_lng,
        "has_batch_ticket": bool(o.batch_ticket),
        "has_print_ticket": bool(o.batch_ticket_print),
        "has_original": (
            bool(o.batch_ticket == f"{o.ref}.pdf" and o.ref in ctx.original_prefixes)
            if ctx is not None else _has_original(o.ref, o.batch_ticket)
        ),
        "batch_data": json.loads(o.batch_data) if o.batch_data else None,
        "batch_status": o.batch_status,   # "branding" while the branded ticket is still rendering
        "archived": bool(o.archived),
        "signed_by": o.signed_by,
        "signed_at": o.signed_at,
        "water_added": o.water_added,
        # On-site clock (UTC ISO) — drives the live "time on site" on the order tab.
        "onsite_at": (o.onsite_at.isoformat() + "Z") if o.onsite_at else None,
        "departed_at": (o.departed_at.isoformat() + "Z") if o.departed_at else None,
        "mixer_water_gal": o.mixer_water_gal,
        "mixer_total_revs": o.mixer_total_revs,
        "mixer_temp_f": o.mixer_temp_f,
        "mixer_temp_enroute_f": o.mixer_temp_enroute_f,
        "mixer_temp_pour_f": o.mixer_temp_pour_f,
        "driver_notes": o.driver_notes,
        "has_signature": bool(o.signature),
        "prepay_required": o.prepay_required,
        "prepaid": o.prepaid,
        "prepay_amount": o.prepay_amount,
        "price_override": o.price_override,
        "fiber_rate": o.fiber_rate,
        "truck_position": (
            {"lat": truck.lat, "lng": truck.lng, "heading": truck.heading}
            if truck and truck.lat is not None else None
        ),
        # True when an en-route truck looks parked at the job — dispatch confirms On site.
        "arrival_pending": (o.status == "enroute" and arrival_pending(truck)),
        # A continuous pour is for orders bigger than one truck (>10 yd): staff add
        # one load per truck, each with its own GPS, status and batch ticket. An order
        # of 10 yd or less is a single delivery (one truck, one ticket) and skips the
        # per-load machinery. If staff have explicitly split an order into loads, it
        # stays a pour regardless of size.
        "is_pour": pricing._num(o.qty) > 10 or len(loads) > 0,
        "loads_total": len(loads),
        "loads_done": sum(1 for ld in loads if ld.status == "complete"),
        "yards_loaded": round(sum(pricing._num(ld.qty) for ld in loads), 2),
        "loads": [_load_json(ld, s, o.ref, ctx) for ld in loads],
    }


# The delivery stages an order moves through, in order. Staff drive these from
# the dispatch board. The progress snap keeps the map + progress bar coherent
# with whatever stage was just set (e.g. "onsite" => full bar, not 40%).
# "requested" = placed by a customer in the app, awaiting staff confirmation.
# "ongoing" is the umbrella status for a continuous pour while its loads are in
# flight (set by _rollup_pour, not a single-truck stage). Single orders never use it.
ORDER_STATUSES = ["requested", "scheduled", "ongoing", "batched", "enroute", "onsite", "pouring", "washout", "returning", "complete"]
_STATUS_PROGRESS = {"requested": 0.0, "scheduled": 0.0, "batched": 0.05, "onsite": 1.0, "pouring": 1.0, "washout": 1.0, "returning": 1.0, "complete": 1.0}
# Stages that mean a truck is carrying the load — you can't enter them unassigned.
# "ongoing" is NOT here: it's a pour umbrella, trucks live on its loads.
_STATUSES_NEEDING_TRUCK = {"batched", "enroute", "onsite", "pouring", "washout", "returning"}

TRUCK_KINDS = ("mixer", "aggregate")


def _truck_kind(t: Truck) -> str:
    return t.kind if t.kind in TRUCK_KINDS else "mixer"


def _concrete_truck_or_409(label: str, s: Session) -> Truck:
    """Look a truck up by label for putting it on an order/load. An aggregate
    hauler (rock/sand only) is refused: it can't carry concrete, and letting it
    onto a pour would confuse the board, the batch ticket and per-truck yards."""
    t = s.exec(select(Truck).where(Truck.label == label)).first()
    if not t:
        raise HTTPException(404, f"No truck labelled '{label}'")
    if _truck_kind(t) == "aggregate":
        raise HTTPException(409, f"{t.label} is an aggregate hauler, not a ready-mix truck — it can't be put on a concrete order")
    return t


@app.get("/health")
def health():
    return {"ok": True}


# Deploy marker — bump APP_VERSION on each backend change so we can confirm from
# the outside which build is actually live (the API surface alone doesn't reveal it).
APP_VERSION = "2026-11-03.31-auto-loading"


@app.get("/version")
def version():
    # `vision` reports whether ANTHROPIC_API_KEY is configured on this service —
    # batch-ticket auto-branding is skipped (original kept as-is) when it's False.
    return {"version": APP_VERSION, "vision": ticket_convert.available()}


@app.get("/diag/mixer")
def diag_mixer(k: str = Query(""), s: Session = Depends(get_session)):
    """Each truck's most recent mixer/water reading + when (secret-code gated).
    A recent timestamp means that truck's water meter has reported = online."""
    if k != "ab-vision-7f3a9c2e":
        raise HTTPException(404, "Not found")
    rows = s.exec(select(MixerReading)
                  .order_by(MixerReading.received_at.desc(), MixerReading.id.desc())
                  .limit(200)).all()
    latest = {}
    for r in rows:
        lbl = r.truck_label or "(no truck)"
        if lbl not in latest:
            latest[lbl] = {"received_at": r.received_at.isoformat() if r.received_at else None,
                           "water_gal": r.gallons, "load_uid": r.load_uid}
    return {"latest_by_truck": latest, "readings_seen": len(rows)}


# ── Authentication ──────────────────────────────────────────────────────────
@app.post("/auth/login")
def login(form: OAuth2PasswordRequestForm = Depends(), s: Session = Depends(get_session)):
    """Log in with email + password, get a bearer token back.

    In /docs, click the green "Authorize" button and enter the email as the
    username — every protected endpoint then sends the token for you.
    """
    user = s.exec(select(User).where(User.email == form.username)).first()
    if not user or not verify_password(form.password, user.password_hash):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    # company name for company-scoped users; for a driver it's their own name.
    company = (s.get(Customer, user.customer_id).name if user.customer_id else None) or user.company
    return {
        "access_token": create_access_token(user),
        "token_type": "bearer",
        "role": user.role,
        "customer_id": user.customer_id,
        "company": company,
    }


class PinLoginIn(BaseModel):
    pin: str


@app.post("/auth/pin-login")
def pin_login(body: PinLoginIn, s: Session = Depends(get_session)):
    """Driver tablet sign-in with just a PIN — no email/password to type. The PIN
    is unique among driver logins, so it identifies exactly one driver. Returns the
    same token payload as /auth/login."""
    pin = "".join(ch for ch in (body.pin or "") if ch.isdigit())
    unauthorized = HTTPException(status.HTTP_401_UNAUTHORIZED, "Incorrect PIN")
    if not (4 <= len(pin) <= 6):
        raise unauthorized
    user = s.exec(
        select(User).where(User.role == "driver").where(User.login_pin == pin)
    ).first()
    if not user:
        raise unauthorized
    return {
        "access_token": create_access_token(user),
        "token_type": "bearer",
        "role": user.role,
        "customer_id": user.customer_id,
        "company": user.company,
    }


@app.get("/auth/me")
def me(user: User = Depends(get_current_user), s: Session = Depends(get_session)):
    """Who am I? Handy for the front-end to render the right screen. `company` is
    the customer name for company-scoped users (customer/worker), else None."""
    company = (s.get(Customer, user.customer_id).name if user.customer_id else None) or user.company
    return {"email": user.email, "role": user.role, "customer_id": user.customer_id, "company": company}


def _next_order_ref(s: Session) -> str:
    """Generate the next order reference, e.g. 'AB-10042'. Continues from the
    highest existing numeric ref so refs stay unique and roughly sequential."""
    nums = []
    for o in s.exec(select(Order)).all():
        tail = o.ref.split("-")[-1]
        if tail.isdigit():
            nums.append(int(tail))
    return f"AB-{(max(nums) + 1) if nums else 10001}"


# Customers that only ever take one mix — force it on create/edit so an order for
# them can never go out on the wrong mix. Matched as a substring of the customer
# name (case-insensitive), so "Landers" covers "Landers Concrete" etc.
_FORCED_MIX = {"landers": "Precast"}


def _forced_mix(customer_name: str, mix: str) -> str:
    n = (customer_name or "").lower()
    for key, forced in _FORCED_MIX.items():
        if key in n:
            return forced
    return mix


@app.post("/orders")
def create_order(
    body: OrderIn,
    user: User = Depends(require_sales),
    s: Session = Depends(get_session),
):
    """Schedule a new order for a customer (staff, or a salesperson — who can't
    put it on a truck; dispatch does that from the board).

    Requires a customer, site, mix, quantity, and date; time and truck are
    optional. The order starts in the 'scheduled' stage — assign a truck and
    advance it from the dispatch board. Returns the new order in the same shape
    as /orders, so the board can drop it straight into the list."""
    customer = s.get(Customer, body.customer_id)
    if not customer:
        raise HTTPException(404, "Customer not found")
    site, mix, qty = body.site.strip(), body.mix.strip(), body.qty.strip()
    mix = _forced_mix(customer.name, mix)   # precast-only customers (Landers) → always Precast
    when = body.scheduled_for.strip()
    if not all([site, mix, qty, when]):
        raise HTTPException(422, "Site, mix, quantity, and date are all required")
    if _is_past_date(when):
        raise HTTPException(422, "Delivery date can't be in the past.")

    truck_id = None
    label = (body.truck or "").strip()
    if label and label not in ("—", "-") and user.role == "staff":
        t = _concrete_truck_or_409(label, s)
        truck_id = t.id
    driver = ((body.driver or "").strip() or None) if user.role == "staff" else None

    o = Order(ref=_next_order_ref(s), customer_id=body.customer_id, site=site, mix=mix,
              qty=qty, scheduled_for=when, time=body.time.strip(), status="scheduled",
              truck_id=truck_id, driver=driver, progress=0.0,
              notes=pricing.strip_self_haul_fee((body.notes or "").strip() or None, customer.name),
              slump=(body.slump or "").strip() or None, admixtures=", ".join(body.admixtures) or None,
              use_for=(body.use_for or "").strip() or None, project=(body.project or "").strip() or None,
              prepay_required=bool(customer.cod))
    s.add(o); s.commit(); s.refresh(o)
    return _order_json(o, s)


def _business_today() -> date:
    """Today in the business's timezone (Central). Falls back to UTC minus a day of
    slack so an evening order is never wrongly flagged as 'past' when the server
    clock (UTC) has already rolled to tomorrow."""
    if _BIZ_TZ is not None:
        return datetime.now(_BIZ_TZ).date()
    return date.today() - timedelta(days=1)


def _is_past_date(s: str) -> bool:
    """True if a YYYY-MM-DD string is before today (business tz). Non-ISO → False."""
    try:
        return datetime.strptime(s, "%Y-%m-%d").date() < _business_today()
    except ValueError:
        return False


@app.post("/orders/request")
def request_order(
    body: OrderRequestIn,
    background: BackgroundTasks,
    user: User = Depends(get_current_user),
    s: Session = Depends(get_session),
):
    """A customer (or their worker) places a concrete order from the app. It lands
    as 'requested' on the dispatch board for staff to confirm. Always tied to the
    caller's own company — the customer_id can't be spoofed."""
    if user.customer_id is None:   # company-scoped users only (customer or worker); staff use /orders
        raise HTTPException(403, "Only a company account can place orders here")
    site, mix, qty = body.site.strip(), body.mix.strip(), body.qty.strip()
    when = body.scheduled_for.strip()
    if not all([site, mix, qty, when]):
        raise HTTPException(422, "Site, mix, quantity, and date are all required")
    if _is_past_date(when):
        raise HTTPException(422, "Delivery date can't be in the past.")
    cust = s.get(Customer, user.customer_id)
    mix = _forced_mix(cust.name if cust else "", mix)   # precast-only customers (Landers) → always Precast
    o = Order(ref=_next_order_ref(s), customer_id=user.customer_id, site=site, mix=mix,
              qty=qty, scheduled_for=when, time=body.time.strip(), status="requested",
              truck_id=None, progress=0.0,
              notes=pricing.strip_self_haul_fee((body.notes or "").strip() or None, cust.name if cust else ""),
              slump=(body.slump or "").strip() or None, admixtures=", ".join(body.admixtures) or None,
              use_for=(body.use_for or "").strip() or None, project=(body.project or "").strip() or None,
              prepay_required=bool(cust and cust.cod))
    s.add(o); s.commit(); s.refresh(o)
    data = _order_json(o, s)
    # Alert staff (text/email) in the background — never blocks or fails the order.
    from .integrations.notify import notify_new_order
    background.add_task(notify_new_order, data, cust.name if cust else "Customer")
    return data


_EDITABLE_STATUSES = ("requested", "scheduled")   # before the load is on a truck


@app.delete("/orders/{ref}")
def cancel_order(ref: str, user: User = Depends(get_current_user), s: Session = Depends(get_session)):
    """Cancel (delete) an order. Staff can cancel any order; a customer can cancel
    their own only while it's still requested/scheduled (not yet dispatched).
    Also clears any plus-load requests tied to it."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o or (user.role not in ("staff", "sales") and o.customer_id != user.customer_id):
        raise HTTPException(404, "Order not found")
    if user.role != "staff" and o.status not in _EDITABLE_STATUSES:
        raise HTTPException(409, "This delivery is already in progress — please call the office to change it.")
    for r in s.exec(select(PlusLoadRequest).where(PlusLoadRequest.order_id == o.id)).all():
        s.delete(r)
    for ld in s.exec(select(Load).where(Load.order_id == o.id)).all():
        s.delete(ld)
    s.delete(o)
    s.commit()
    return {"ok": True, "cancelled": True, "ref": ref}


@app.patch("/orders/{ref}")
def edit_order(ref: str, body: OrderRequestIn, user: User = Depends(get_current_user),
               s: Session = Depends(get_session)):
    """Modify an order's details. Staff, sales, or the owning customer, only while
    the order is still requested/scheduled (not yet on a truck)."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o or (user.role not in ("staff", "sales") and o.customer_id != user.customer_id):
        raise HTTPException(404, "Order not found")
    if user.role != "staff" and o.status not in _EDITABLE_STATUSES:
        raise HTTPException(409, "This delivery is already in progress — please call the office to change it.")
    site, mix, qty, when = body.site.strip(), body.mix.strip(), body.qty.strip(), body.scheduled_for.strip()
    if not all([site, mix, qty, when]):
        raise HTTPException(422, "Site, mix, quantity, and date are all required")
    if user.role != "staff" and _is_past_date(when):
        raise HTTPException(422, "Delivery date can't be in the past.")
    _cust = s.get(Customer, o.customer_id)
    mix = _forced_mix(_cust.name if _cust else "", mix)   # precast-only customers (Landers) → always Precast
    o.site, o.mix, o.qty, o.scheduled_for, o.time = site, mix, qty, when, body.time.strip()
    o.slump = (body.slump or "").strip() or None
    o.admixtures = ", ".join(body.admixtures) or None
    o.use_for = (body.use_for or "").strip() or None
    o.project = (body.project or "").strip() or None
    o.notes = pricing.strip_self_haul_fee((body.notes or "").strip() or None, _cust.name if _cust else "")
    s.add(o); s.commit(); s.refresh(o)
    return _order_json(o, s)


class LoadIn(BaseModel):
    truck: Optional[str] = None
    driver: Optional[str] = None
    status: Optional[str] = None
    qty: Optional[str] = None


@app.patch("/orders/{ref}/loads/{seq}")
def update_load(ref: str, seq: int, body: LoadIn, _: User = Depends(require_staff),
                s: Session = Depends(get_session)):
    """Assign a truck/driver, advance the status, or correct the yards of one
    load within a pour (the actual yards a truck poured drive what we bill)."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    ld = s.exec(select(Load).where(Load.order_id == o.id, Load.seq == seq)).first()
    if not ld:
        raise HTTPException(404, "Load not found")
    if body.qty is not None:
        q = body.qty.strip()
        if q and pricing._num(q) > 0:
            ld.qty = q
        else:
            raise HTTPException(422, "Load yards must be a positive number")
    if body.truck is not None:
        label = body.truck.strip()
        if label and label not in ("—", "-"):
            t = _concrete_truck_or_409(label, s)
            ld.truck_id = t.id
        else:
            ld.truck_id = None
    if body.driver is not None:
        ld.driver = body.driver.strip() or None
    if body.status is None and (body.truck is not None or body.driver is not None):
        _auto_start_load(ld, s)      # truck + driver on a scheduled load → batched
    if body.status is not None:
        st = body.status.strip()
        if st not in ORDER_STATUSES:
            raise HTTPException(422, "Unknown status")
        if st in _STATUSES_NEEDING_TRUCK and not ld.truck_id:
            raise HTTPException(409, "Assign a truck to this load first")
        ld.status = st
        ld.progress = _STATUS_PROGRESS.get(st, ld.progress)
        _capture_transition_temp(ld, st, s)
        # Standby clock for this load/truck (per-truck billing on a pour).
        if st == "onsite":
            stamp_onsite(ld)
        elif st in ("returning", "complete"):
            stamp_departed(ld)
        # On site: learn the truck's real parked spot as this job's pin and anchor
        # the return-trip check to it, so a wrongly-geocoded address doesn't read as
        # the load having "left the job" and flip it straight to 'returning'.
        if st == "onsite" and ld.truck_id:
            truck = s.get(Truck, ld.truck_id)
            if truck and truck.lat is not None:
                learn_site_location(o, truck)
                pin_load_job_location(ld.id, truck)
    s.add(ld); s.commit()
    _rollup_pour(o, s)
    return _order_json(o, s)


class AddLoadIn(BaseModel):
    truck: Optional[str] = None
    qty: Optional[str] = None
    driver: Optional[str] = None
    status: Optional[str] = "batched"


@app.post("/orders/{ref}/loads")
def add_load(ref: str, body: AddLoadIn, _: User = Depends(require_staff),
             s: Session = Depends(get_session)):
    """Add a load to a pour — one truck-load, recorded as it's batched/loaded.
    Defaults its yards to what's left of the order, capped at one truck."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    existing = s.exec(select(Load).where(Load.order_id == o.id)).all()
    seq = max((ld.seq for ld in existing), default=0) + 1
    remaining = pricing._num(o.qty) - sum(pricing._num(ld.qty) for ld in existing)
    default_q = min(LOAD_SIZE_YD, remaining) if remaining > 0 else LOAD_SIZE_YD
    qty = (body.qty or "").strip() or ("%g" % round(default_q, 2))
    truck_id = None
    label = (body.truck or "").strip()
    if label and label not in ("—", "-"):
        t = _concrete_truck_or_409(label, s)
        truck_id = t.id
    st = (body.status or "batched").strip()
    if st in _STATUSES_NEEDING_TRUCK and not truck_id:
        st = "scheduled"   # no truck yet — keep it pre-dispatch
    ld = Load(order_id=o.id, seq=seq, qty=qty, truck_id=truck_id,
              driver=(body.driver or "").strip() or None, status=st,
              progress=_STATUS_PROGRESS.get(st, 0.0))
    s.add(ld); s.commit()
    _rollup_pour(o, s)
    return _order_json(o, s)


@app.delete("/orders/{ref}/loads/{seq}")
def remove_load(ref: str, seq: int, _: User = Depends(require_staff),
                s: Session = Depends(get_session)):
    """Remove a load from a pour (mis-add / cancelled truck)."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    ld = s.exec(select(Load).where(Load.order_id == o.id, Load.seq == seq)).first()
    if ld:
        s.delete(ld); s.commit()
        _rollup_pour(o, s)
    return _order_json(o, s)


# ── Batch tickets (the plant's PDF, attached by staff once an order is batched) ──
_BATCHABLE_STATUSES = {"ongoing", "batched", "enroute", "onsite", "pouring", "returning", "complete"}


def _batch_ticket_dir() -> str:
    d = config.data_path("batch_tickets")
    os.makedirs(d, exist_ok=True)
    return d


def _media_type(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(ext, "application/octet-stream")


def _has_original(ref: str, batch_ticket: str | None) -> bool:
    """An 'Original' upload exists alongside a branded ticket (so it's worth showing)."""
    if not batch_ticket or batch_ticket != f"{ref}.pdf":
        return False
    return bool(glob.glob(os.path.join(_batch_ticket_dir(), f"{ref}_original.*")))


def _capture_mixer_water(o, s) -> None:
    """When an order is completed, freeze the truck's on-site mixer telemetry for this
    job — the auto-posted 'truck…' readings not yet claimed by an order — onto the
    order (total water gallons, and total drum revolutions for the TxDOT ticket), and
    tag those readings with this order so the next job can't double-count them.
    Idempotent: a no-op once this order's readings are already claimed. The caller
    commits. Only sets a metric when the readings actually carry it, so a drum-only
    truck (no water probe) doesn't get a bogus 0.0 gal line, and vice versa."""
    if o.mixer_water_gal is not None or not o.truck_id:
        return
    t = s.get(Truck, o.truck_id)
    if not t or not t.label:
        return
    rows = s.exec(
        select(MixerReading).where(
            MixerReading.truck_label == t.label,
            MixerReading.order_ref.is_(None),
            MixerReading.load_uid.like("truck%"),
        )
    ).all()
    if not rows:
        return
    water_rows = [r for r in rows if r.gallons is not None]
    if water_rows:
        o.mixer_water_gal = round(sum(r.gallons or 0 for r in water_rows), 1)
    revs_rows = [r for r in rows if r.total_revs is not None]
    if revs_rows:
        o.mixer_total_revs = int(round(sum(r.total_revs or 0 for r in revs_rows)))
    for r in rows:
        r.order_ref = o.ref
        s.add(r)
    s.add(o)


def _latest_temp_f(truck_label, s, max_age_min: int = 30):
    """Most recent mixer temp (°F) for a truck, or None. A freshness window keeps an
    hours-old reading from being stamped as the 'now' temp. Only a truck with a live
    temp probe ever returns a value."""
    if not truck_label:
        return None
    r = s.exec(
        select(MixerReading).where(
            MixerReading.truck_label == truck_label,
            MixerReading.mix_temp_f.is_not(None),
        ).order_by(MixerReading.received_at.desc(), MixerReading.id.desc())
    ).first()
    if not r or r.mix_temp_f is None or not r.received_at:
        return None
    if datetime.utcnow() - r.received_at > timedelta(minutes=max_age_min):
        return None
    return round(r.mix_temp_f, 1)


def _capture_transition_temp(carrier, new_status, s) -> None:
    """TxDOT temp rise: the instant an order/load goes EN ROUTE or POURING, stamp the
    truck's current mixer temp onto it (once per leg), so the batch ticket can show
    en route -> pour. `carrier` is an Order OR a Load — both carry truck_id and the two
    mixer_temp_*_f fields. No-op for any truck without a live temp reading. The
    caller commits."""
    if new_status not in ("enroute", "pouring"):
        return
    field = "mixer_temp_enroute_f" if new_status == "enroute" else "mixer_temp_pour_f"
    if getattr(carrier, field, None) is not None:
        return                                    # already captured for this leg
    tid = getattr(carrier, "truck_id", None)
    if not tid:
        return
    t = s.get(Truck, tid)
    if not t or not t.label:
        return
    temp = _latest_temp_f(t.label, s)
    if temp is None:
        return
    setattr(carrier, field, temp)
    s.add(carrier)


# ── Knowledge Center ─────────────────────────────────────────────────────────
# A shared library of PDFs (spec sheets, safety, how-tos). The office uploads
# them; every logged-in user (workers, admins, customers) can list & view.
def _docs_dir() -> str:
    d = config.data_path("knowledge")
    os.makedirs(d, exist_ok=True)
    return d


@app.get("/knowledge")
def list_docs(_: User = Depends(get_current_user), s: Session = Depends(get_session)):
    """The Knowledge Center library — any logged-in user can list it.
    (Path is /knowledge, not /docs — FastAPI reserves /docs for Swagger UI.)"""
    return [{"id": d.id, "title": d.title, "uploaded_at": d.uploaded_at}
            for d in s.exec(select(Doc).order_by(Doc.title)).all()]


@app.post("/knowledge")
async def upload_doc(title: str = Query(...), file: UploadFile = File(...),
                     _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Add a Knowledge Center PDF (operator/office only)."""
    t = (title or "").strip()
    if not t:
        raise HTTPException(422, "Give the document a title.")
    name = (file.filename or "").lower()
    if not (name.endswith(".pdf") or (file.content_type or "").lower() == "application/pdf"):
        raise HTTPException(422, "The document must be a PDF.")
    data = await file.read()
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(413, "That PDF is too large (25 MB max).")
    d = Doc(title=t, filename="", uploaded_at=date.today().isoformat())
    s.add(d); s.commit(); s.refresh(d)          # need the id to name the file
    fname = f"{d.id}.pdf"
    with open(os.path.join(_docs_dir(), fname), "wb") as fh:
        fh.write(data)
    d.filename = fname
    s.add(d); s.commit(); s.refresh(d)
    return {"id": d.id, "title": d.title, "uploaded_at": d.uploaded_at}


@app.get("/knowledge/{doc_id}")
def get_doc(doc_id: int, _: User = Depends(get_current_user), s: Session = Depends(get_session)):
    """View/download a Knowledge Center PDF (any logged-in user)."""
    d = s.get(Doc, doc_id)
    if not d or not d.filename:
        raise HTTPException(404, "Document not found")
    path = os.path.join(_docs_dir(), d.filename)
    if not os.path.exists(path):
        raise HTTPException(404, "The document file is missing.")
    safe = "".join(c for c in d.title if c.isalnum() or c in " -_").strip() or "document"
    return FileResponse(path, media_type="application/pdf", filename=f"{safe}.pdf")


@app.delete("/knowledge/{doc_id}")
def delete_doc(doc_id: int, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Remove a Knowledge Center PDF (operator/office only)."""
    d = s.get(Doc, doc_id)
    if not d:
        raise HTTPException(404, "Document not found")
    if d.filename:
        try:
            os.remove(os.path.join(_docs_dir(), d.filename))
        except OSError:
            pass
    s.delete(d); s.commit()
    return {"ok": True, "removed": doc_id}


# ── Cement & Slag tracker ────────────────────────────────────────────────────
# Two pieces: (1) a receiving log of incoming cement/slag loads, to reconcile
# against supplier invoices; (2) a silo gauge — on-hand = opening + received −
# used, where "used" is completed-order yards × the mix design's lb/yd ÷ 2000.
# Operator/office only (require_staff). Silos seed themselves on first read.
TONS_PER_LB = 1 / 2000.0
# Ballpark cementitious content per cubic yard (lb), ~25% slag replacement. These
# are EDITABLE defaults so the gauge works out of the box — the office should set
# their real numbers in the mix-design editor.
DEFAULT_MIX_DESIGNS = [
    {"mix": "3000 PSI", "cement_lb_yd": 376, "slag_lb_yd": 94},
    {"mix": "3500 PSI", "cement_lb_yd": 413, "slag_lb_yd": 104},
    {"mix": "4000 PSI", "cement_lb_yd": 451, "slag_lb_yd": 113},
    {"mix": "4500 PSI", "cement_lb_yd": 480, "slag_lb_yd": 120},
    {"mix": "5000 PSI", "cement_lb_yd": 508, "slag_lb_yd": 132},
    # TxDOT Item 421 Class A — 470 lb/yd³ binder, 50% slag replacement (per the
    # certified batch protocol: 235 lb/yd³ Portland + 235 lb/yd³ slag).
    {"mix": "TxDOT Class A", "cement_lb_yd": 235, "slag_lb_yd": 235},
]
_MATERIAL_FIELD = {"Portland": "cement_lb_yd", "Slag": "slag_lb_yd"}

# Every tracked material, keyed by name → (batch_data mix_design key it reads its
# actual batched amount from, display/cost unit, convert that actual from lb→ton?).
# Cement & slag are silos (inventory + lb/yd estimate fallback); the rest are tracked
# by ACTUAL ticket amounts + cost only. Aggregates batch in lb (shown as tons); fiber
# in lb; liquid admixtures in oz — the cost rate is per that unit.
_MATERIAL_SPEC = {
    "Portland":         ("cement",        "ton", True),
    "Slag":             ("slag",          "ton", True),
    "Gravel":           ("rock",          "ton", True),
    "Sand":             ("sand",          "ton", True),
    "Mac Matrix Fiber": ("fiber",         "lb",  False),
    "Masterset Delvo":  ("retarder",      "oz",  False),
    "Water Reducer":    ("water_reducer", "oz",  False),
    "E5 LFA":           ("e5_lfa",        "oz",  False),
    "MasterSet 534":    ("masterset_534", "oz",  False),
}
# Silos (on-hand draw-down) vs usage-only (just used + cost). order = display order.
# `cost_rate` is the DELIVERED $/unit a material starts at; it's applied when the
# material is created and to an existing one whose rate is still 0 — a rate set on
# the Materials screen is never overwritten.
DEFAULT_MATERIALS = [
    {"name": "Portland",         "unit": "ton", "track_inventory": True,  "cost_rate": 210.0},   # $/ton delivered
    {"name": "Slag",             "unit": "ton", "track_inventory": True,  "cost_rate": 165.0},   # $/ton delivered
    {"name": "Gravel",           "unit": "ton", "track_inventory": False, "cost_rate": 17.0, "haul_rate": 8.5},   # $/ton at the pit + $/ton to haul it in
    {"name": "Sand",             "unit": "ton", "track_inventory": False, "cost_rate": 15.0, "haul_rate": 8.5},
    # Commercial Base (road base): hauled in and weight-ticketed like gravel/sand, but never batched into
    # concrete, so it has no _MATERIAL_SPEC entry (no batch-data key to read usage from).
    {"name": "Commercial Base",  "unit": "ton", "track_inventory": False, "cost_rate": 5.5, "haul_rate": 8.5},
    {"name": "Mac Matrix Fiber", "unit": "lb",  "track_inventory": False},
    {"name": "Masterset Delvo",  "unit": "oz",  "track_inventory": False},
    {"name": "Water Reducer",    "unit": "oz",  "track_inventory": False},
    {"name": "E5 LFA",           "unit": "oz",  "track_inventory": False},
    {"name": "MasterSet 534",    "unit": "oz",  "track_inventory": False},
]


def _ensure_materials(s: Session) -> None:
    """Create the tracked materials and seed default mix designs once. Backfills any
    material missing by name so new ones (gravel/sand/admixtures) reach an
    already-seeded production DB on deploy. Runs in production too; idempotent."""
    today = _business_today().isoformat()
    changed = False
    # Rename a retired material in place so it's REPLACED (keeping its id, cost rate
    # and history), not duplicated alongside the new one. Air Entrainer → Masterset
    # Delvo (the plant tracks the retarder, not air entrainer).
    _RENAMES = {"air entrainer": "Masterset Delvo"}
    existing_mats = s.exec(select(Material)).all()
    have = {(m.name or "").strip().lower() for m in existing_mats}
    for m in existing_mats:
        new = _RENAMES.get((m.name or "").strip().lower())
        if new and new.strip().lower() not in have:
            m.name = new; s.add(m); have.add(new.strip().lower()); changed = True
    by_name = {(m.name or "").strip().lower(): m for m in existing_mats}
    for spec in DEFAULT_MATERIALS:
        key = spec["name"].strip().lower()
        if key not in have:
            # Inventory silos count from today; usage-only materials count all-time
            # (counted_on stays null) so historical actuals aren't excluded.
            s.add(Material(name=spec["name"], unit=spec["unit"],
                           track_inventory=spec["track_inventory"],
                           cost_rate=spec.get("cost_rate", 0.0), haul_rate=spec.get("haul_rate", 0.0),
                           rates_revision=max((r["effective"] for r in RATE_REVISIONS if r["material"] == spec["name"]), default=None),
                           counted_on=today if spec["track_inventory"] else None))
            changed = True
        elif spec.get("cost_rate") and not (by_name[key].cost_rate or 0):
            # Existing material with no rate yet → start it at the default delivered rate.
            by_name[key].cost_rate = spec["cost_rate"]; s.add(by_name[key]); changed = True
    # Backfill any default design missing by name (not just on an empty table) so
    # new defaults like TxDOT Class A reach an already-seeded production DB on
    # deploy. Office-customized lb/yd values are left untouched.
    existing = {(d.mix or "").strip().lower() for d in s.exec(select(MixDesign)).all()}
    for d in DEFAULT_MIX_DESIGNS:
        if d["mix"].strip().lower() not in existing:
            s.add(MixDesign(**d)); changed = True
    if changed:
        s.commit()
    _apply_rate_revisions(s)


# Dated rate changes that must reach the production database exactly once, without
# clobbering anything the office edits afterwards. Each entry sets a material's
# $/unit (cost_rate = the price AT THE PIT / delivered, per the material) and, for
# aggregates, the $/ton haul-in. On the first startup on/after `effective`, every
# material whose rates_revision is older gets the new rates, and the aggregate
# weight tickets dated on/after `effective` that nobody has reviewed yet are
# re-rated too (their snapshots were taken under the old prices).
RATE_REVISIONS = [
    # 2026-09-12: gravel/sand had been carried at a DELIVERED price. Split it: the
    # material is $17 (gravel) / $15 (sand) per ton and delivery is $6/ton on
    # either, so haul-in shows on its own line and isn't double counted.
    {"effective": "2026-09-12", "material": "Gravel", "cost_rate": 17.0, "haul_rate": 6.0},
    {"effective": "2026-09-12", "material": "Sand",   "cost_rate": 15.0, "haul_rate": 6.0},
    # 2026-09-14: E5 LFA is supplied at no charge — it had been carried at a
    # $/oz rate, which inflated material cost and pulled the margin down. Usage
    # is still tracked; it just costs nothing.
    {"effective": "2026-09-14", "material": "E5 LFA", "cost_rate": 0.0},
    # 2026-12-14: haul-in is one rate for every aggregate — $8.50/ton. Only the
    # haul changes; each material's pit price is left as the office set it.
    {"effective": "2026-12-14", "material": "Gravel", "haul_rate": 8.5},
    {"effective": "2026-12-14", "material": "Sand",   "haul_rate": 8.5},
    # 2026-12-17: Portland is $210/ton delivered for every date. Undoes a $190
    # rate briefly set on 2026-12-16 (that entry is removed, so no date is costed
    # at $190); this entry puts $210 back on any DB that picked the $190 up.
    {"effective": "2026-12-17", "material": "Portland", "cost_rate": 210.0},
]


def _cost_rate_on(m, day: str) -> float:
    """A material's $/unit on a given day (YYYY-MM-DD). From its latest revision on,
    that's the material's current rate (so a later edit on the Materials screen still
    applies); before a revision that records the old price ("was"), it's that old
    price — so a price change costs usage from its effective date only. No day, or a
    revision without "was", leaves the current rate (the original behaviour)."""
    rate = m.cost_rate or 0.0
    if not day:
        return rate
    revs = sorted((r for r in RATE_REVISIONS
                   if r["material"].strip().lower() == (m.name or "").strip().lower() and "cost_rate" in r),
                  key=lambda r: r["effective"], reverse=True)
    for r in revs:
        if day >= r["effective"]:
            break
        if "was" in r:
            rate = r["was"]
    return rate


def _apply_rate_revisions(s: Session) -> None:
    today = _business_today().isoformat()
    mats = {(m.name or "").strip().lower(): m for m in s.exec(select(Material)).all()}
    changed = False
    for rev in sorted(RATE_REVISIONS, key=lambda r: r["effective"]):
        if rev["effective"] > today:
            continue   # not in force yet
        m = mats.get(rev["material"].strip().lower())
        if not m or (m.rates_revision or "") >= rev["effective"]:
            continue   # already applied (or superseded)
        if "cost_rate" in rev:
            m.cost_rate = rev["cost_rate"]
        if "haul_rate" in rev:
            m.haul_rate = rev["haul_rate"]
        m.rates_revision = rev["effective"]
        s.add(m); changed = True
        # Re-rate this material's unreviewed weight tickets from the effective date on.
        for t in s.exec(select(WeightTicket).where(WeightTicket.material_id == m.id,
                                                   WeightTicket.ticket_date >= rev["effective"])).all():
            if t.reviewed:
                continue
            if "cost_rate" in rev:
                t.material_rate = rev["cost_rate"]
            if "haul_rate" in rev:
                t.haul_rate = rev["haul_rate"]
            s.add(t)
        print(f"rate revision {rev['effective']} applied to {m.name}:"
              + (f" ${rev['cost_rate']}/{m.unit}" if "cost_rate" in rev else "")
              + (f" ${rev['haul_rate']}/ton haul" if "haul_rate" in rev else ""))
    if changed:
        s.commit()


def _design_for(mix: str, designs: list):
    """Best mix-design match for an order's mix string. Exact first, then the
    longest design whose label is contained (so '4000 PSI · 3/4\" Limestone' maps
    to '4000 PSI'). None if nothing matches."""
    m = (mix or "").strip().lower()
    if not m:
        return None
    for d in designs:
        if d.mix.strip().lower() == m:
            return d
    for d in sorted(designs, key=lambda d: -len(d.mix or "")):
        dm = d.mix.strip().lower()
        if dm and dm in m:
            return d
    return None


def _actuals_from_bd(bd: str) -> dict:
    """Actual batched amounts from one batch_data JSON blob, keyed by mix-design key
    (cement/slag/rock/sand/fiber/retarder/water_reducer/e5_lfa) in the value's
    native unit as printed (lb for solids, oz for liquid admixtures). Empty when the
    blob is missing or unparseable."""
    if not bd:
        return {}
    try:
        md = (json.loads(bd) or {}).get("mix_design") or {}
    except (ValueError, TypeError):
        return {}
    out = {}
    for key in ("cement", "slag", "rock", "sand", "fiber", "retarder", "water_reducer", "e5_lfa",
                "masterset_534"):
        v = pricing._num((md.get(key) or {}).get("actual"))
        if v > 0:
            out[key] = v
    return out


def _ticket_actuals(o: Order, s: Session) -> dict:
    """Actual batched amounts for an order, SUMMED across its own batch ticket and —
    for a continuous pour — every per-load batch ticket. A pour's tickets live on the
    loads (the order itself has no batch_data), so the silo tracker must add them up
    here or it sees nothing. Empty when no ticket is on file anywhere."""
    out = dict(_actuals_from_bd(o.batch_data))
    for ld in s.exec(select(Load).where(Load.order_id == o.id)).all():
        for k, v in _actuals_from_bd(ld.batch_data).items():
            out[k] = out.get(k, 0.0) + v
    return out


def _materials_summary(s: Session, frm: str = None, to: str = None) -> dict:
    """Per-material usage + cost. Cement & slag are silos (on-hand draw-down): each
    completed order draws them down from the ACTUAL batched cement/slag weight on its
    ticket, or — when it has no parsed ticket — falls back to the mix-design lb/yd ×
    billable yards estimate, so completing an order draws material down even before
    its ticket is uploaded. Aggregates and admixtures are actual-only (ticket needed).
    Cost = used × the material's cost rate. Also returns mixes of completed orders
    that can't draw down at all (no ticket weight AND no mix design to estimate).

    frm/to (yyyy-mm-dd, optional) restrict the USAGE/cost figures to orders completed
    in that window — for "material used on a given day / range". Silo on-hand and
    received tons stay computed over the full cutoff (the true current balance) so the
    window only ever narrows what's shown as used, never the live inventory level."""
    _ensure_materials(s)
    designs = s.exec(select(MixDesign)).all()
    mats = sorted(s.exec(select(Material)).all(),
                  key=lambda m: next((i for i, d in enumerate(DEFAULT_MATERIALS)
                                      if d["name"] == m.name), 99))
    cutoffs = [m.counted_on for m in mats if m.counted_on]
    earliest = min(cutoffs) if cutoffs else ""
    # Resolve every production event into {done, actuals, yds, design}:
    #   • a single delivery → its completed order (ticket actuals or lb/yd estimate);
    #   • a continuous pour → each DELIVERED load as it's signed off, whether or not
    #     staff have manually marked the umbrella pour "complete". Pours stay
    #     "ongoing" until finished (see _rollup_pour), so waiting on order-complete
    #     would hide every load's cement/slag mid-pour — the silos would never draw
    #     down. A pour the staff HAVE completed counts all its loads.
    today = _business_today().isoformat()
    loads_by_order = {}
    for ld in s.exec(select(Load)).all():
        loads_by_order.setdefault(ld.order_id, []).append(ld)
    completed, unmapped = [], {}

    def _add(done, actuals, yds, mix):
        d = _design_for(mix, designs) if yds > 0 else None
        completed.append({"done": done, "actuals": actuals, "yds": yds, "design": d})
        # Yards with no cement/slag actual AND no mix design can't draw the silos
        # down — surface the mix so staff can add a design for it.
        if yds > 0 and not actuals.get("cement") and not actuals.get("slag") and not d:
            if not earliest or done >= earliest:
                unmapped[mix] = round(unmapped.get(mix, 0.0) + yds, 2)

    for o in s.exec(select(Order)).all():
        loads = loads_by_order.get(o.id, [])
        if loads:   # continuous pour — draw down per delivered load
            order_done = o.status == "complete"
            for ld in loads:
                if not order_done and ld.status != "complete":
                    continue   # load still in flight on an unfinished pour
                # When it was poured: the sign-off, else when the truck left the site,
                # else the pour's completion date, else the pour's scheduled date. It
                # must never fall to "today" — that used to pile every unsigned load of
                # every unfinished pour in history onto today's usage.
                done = ((ld.signed_at or "")[:10]
                        or (ld.departed_at.date().isoformat() if ld.departed_at else "")
                        or (o.completed_at or "")[:10]
                        or (o.scheduled_for if re.match(r"^\d{4}-\d{2}-\d{2}$", o.scheduled_for or "") else "")
                        or today)
                _add(done, _actuals_from_bd(ld.batch_data), pricing._num(ld.qty), o.mix)
        elif o.status == "complete":   # single delivery (no loads)
            _add(o.completed_at or "", _ticket_actuals(o, s),
                 pricing._num(_billable_yards(o, s)), o.mix)

    _EST_FIELD = {"cement": "cement_lb_yd", "slag": "slag_lb_yd"}
    items, total_cost = [], 0.0
    for m in mats:
        key, unit, to_ton = _MATERIAL_SPEC.get(m.name, ("", m.unit or "ton", (m.unit or "ton") == "ton"))
        cutoff = m.counted_on or ""
        # used_native = within the requested window (what's shown as "used"/cost);
        # bal_native = cutoff..now regardless of window, used only for the silo balance.
        used_native = used_ticket_native = bal_native = cost_native = 0.0
        for c in completed:
            done = c["done"]
            if cutoff and done < cutoff:
                continue
            a = c["actuals"].get(key)
            ticket = a if a else 0.0
            est = (c["yds"] * (getattr(c["design"], _EST_FIELD[key]) or 0)
                   if (not a and m.track_inventory and key in _EST_FIELD and c["design"] and c["yds"] > 0)
                   else 0.0)
            bal_native += ticket + est
            if (not frm or done >= frm) and (not to or done <= to):
                used_native += ticket + est
                used_ticket_native += ticket
                cost_native += (ticket + est) * _cost_rate_on(m, done[:10])
        conv = TONS_PER_LB if to_ton else 1.0
        used = used_native * conv
        used_ticket = used_ticket_native * conv
        balance_used = bal_native * conv
        cost = cost_native * conv   # each day's usage at that day's rate
        total_cost += cost
        item = {
            "id": m.id, "name": m.name, "unit": unit,
            "cost_rate": m.cost_rate or 0, "haul_rate": m.haul_rate or 0,
            "track_inventory": bool(m.track_inventory),
            "counted_on": m.counted_on,
            "used_amount": round(used, 2), "used_ticket_amount": round(used_ticket, 2),
            "used_estimate_amount": round(used - used_ticket, 2),
            "cost": round(cost, 2),
        }
        if m.track_inventory:
            received = sum((r.tons or 0) for r in s.exec(
                select(MaterialReceipt).where(MaterialReceipt.material_id == m.id)).all()
                if (r.received_on or "") >= cutoff)
            on_hand = (m.opening_tons or 0) + received - balance_used
            item.update({
                "capacity_tons": m.capacity_tons, "reorder_tons": m.reorder_tons,
                "opening_tons": m.opening_tons, "received_tons": round(received, 2),
                "on_hand_tons": round(on_hand, 2),
                "low": bool((m.reorder_tons or 0) > 0 and on_hand <= m.reorder_tons),
                "pct": (round(max(0.0, min(1.0, on_hand / m.capacity_tons)), 3)
                        if m.capacity_tons else None),
            })
        items.append(item)
    return {"materials": items, "total_cost": round(total_cost, 2),
            "unmapped_mixes": [{"mix": k, "yards": v} for k, v in sorted(unmapped.items())]}


_PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".gif"}
# A receipt attachment can be a photo OR a PDF delivery/scale ticket.
_ATTACH_EXTS = _PHOTO_EXTS | {".pdf"}


def _photo_root() -> str:
    return config.data_path("material_photos")


def _receipt_photo_dir(receipt_id: int, create: bool = False) -> str:
    d = os.path.join(_photo_root(), str(receipt_id))
    if create:
        os.makedirs(d, exist_ok=True)
    return d


def _receipt_photos(receipt_id: int) -> list:
    """Filenames of the attachments (photos or PDFs) on a receipt, in upload order."""
    d = _receipt_photo_dir(receipt_id)
    if not os.path.isdir(d):
        return []
    names = [f for f in os.listdir(d) if os.path.splitext(f)[1].lower() in _ATTACH_EXTS]
    return sorted(names, key=lambda n: (int(os.path.splitext(n)[0]) if os.path.splitext(n)[0].isdigit() else 1 << 30, n))


def _receipt_json(r: MaterialReceipt, mat_name: str) -> dict:
    return {"id": r.id, "material_id": r.material_id, "material": mat_name,
            "received_on": r.received_on, "supplier": r.supplier, "tons": r.tons,
            "ticket_no": r.ticket_no, "invoice_no": r.invoice_no,
            "unit_cost": r.unit_cost, "total_cost": r.total_cost,
            "invoice_matched": r.invoice_matched, "notes": r.notes,
            "po_id": r.po_id, "photos": _receipt_photos(r.id)}


@app.get("/materials")
def get_materials(_: User = Depends(require_staff), s: Session = Depends(get_session),
                  frm: Optional[str] = Query(None, alias="from"),
                  to: Optional[str] = Query(None)):
    """Silo levels + per-material usage/cost (staff). Optional from/to (yyyy-mm-dd)
    narrow the usage figures to orders completed in that window."""
    return _materials_summary(s, frm=frm, to=to)


class MaterialIn(BaseModel):
    capacity_tons: Optional[float] = None
    reorder_tons: Optional[float] = None
    opening_tons: Optional[float] = None
    on_hand_tons: Optional[float] = None         # "set current tons" — desired on-hand NOW
    counted_on: Optional[str] = None             # ISO date
    cost_rate: Optional[float] = None            # $ per unit, for usage-based cost
    haul_rate: Optional[float] = None            # default $/ton hauling (aggregate weight tickets)


@app.put("/materials/{material_id:int}")
def update_material(material_id: int, body: MaterialIn, _: User = Depends(require_staff),
                    s: Session = Depends(get_session)):
    """Set a material's cost rate, and (for silos) capacity, reorder point, and
    opening balance/date (staff). `on_hand_tons` is a physical-count override: it
    sets the silo to read EXACTLY that amount right now (today's already-completed
    orders aren't subtracted from the count again), and future deliveries draw it
    down from there."""
    m = s.get(Material, material_id)
    if not m:
        raise HTTPException(404, "Material not found")
    for f in ("capacity_tons", "reorder_tons", "opening_tons", "counted_on", "cost_rate", "haul_rate"):
        v = getattr(body, f)
        if v is not None:
            setattr(m, f, v)
    # Physical count: store opening so on-hand == the counted amount. on-hand =
    # opening + receipts_in_window − usage_in_window, so opening = count + usage −
    # receipts (computed against the now-current count window).
    if body.on_hand_tons is not None:
        if body.counted_on is None:
            m.counted_on = _business_today().isoformat()
        s.add(m); s.commit()
        mi = next((x for x in _materials_summary(s)["materials"] if x["id"] == m.id), None)
        used = (mi or {}).get("used_amount", 0.0)
        received = (mi or {}).get("received_tons", 0.0)
        m.opening_tons = round(body.on_hand_tons + used - received, 3)
    s.add(m); s.commit()
    return _materials_summary(s)


@app.get("/materials/receipts")
def list_receipts(material_id: Optional[int] = None, _: User = Depends(require_staff),
                  s: Session = Depends(get_session)):
    """The receiving log — incoming cement/slag loads, newest first (staff)."""
    _ensure_materials(s)
    names = {m.id: m.name for m in s.exec(select(Material)).all()}
    q = select(MaterialReceipt)
    if material_id is not None:
        q = q.where(MaterialReceipt.material_id == material_id)
    rows = s.exec(q).all()
    rows.sort(key=lambda r: (r.received_on or "", r.id or 0), reverse=True)
    return [_receipt_json(r, names.get(r.material_id, "")) for r in rows]


class ReceiptIn(BaseModel):
    material_id: int
    received_on: str                             # ISO date
    tons: float
    supplier: Optional[str] = None
    ticket_no: Optional[str] = None
    invoice_no: Optional[str] = None
    unit_cost: Optional[float] = None
    total_cost: Optional[float] = None
    invoice_matched: bool = False
    notes: Optional[str] = None
    po_id: Optional[int] = None                   # the cement PO this delivery fills


@app.post("/materials/receipts")
def add_receipt(body: ReceiptIn, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Log an incoming cement/slag load received from a supplier (staff)."""
    if not s.get(Material, body.material_id):
        raise HTTPException(404, "Material not found")
    if body.tons <= 0:
        raise HTTPException(422, "Tons must be a positive number")
    data = body.model_dump()
    # default the line total to tons × $/ton when a unit cost was given but no total
    if data.get("total_cost") is None and data.get("unit_cost") is not None:
        data["total_cost"] = round(body.tons * body.unit_cost, 2)
    r = MaterialReceipt(**data)
    s.add(r); s.commit(); s.refresh(r)
    mat = s.get(Material, r.material_id)
    return _receipt_json(r, mat.name if mat else "")


class ReceiptPatch(BaseModel):
    received_on: Optional[str] = None
    tons: Optional[float] = None
    supplier: Optional[str] = None
    ticket_no: Optional[str] = None
    invoice_no: Optional[str] = None
    unit_cost: Optional[float] = None
    total_cost: Optional[float] = None
    invoice_matched: Optional[bool] = None
    notes: Optional[str] = None
    po_id: Optional[int] = None


@app.patch("/materials/receipts/{receipt_id}")
def edit_receipt(receipt_id: int, body: ReceiptPatch, _: User = Depends(require_staff),
                 s: Session = Depends(get_session)):
    """Edit a logged receipt — correct figures or tick 'invoice matched' (staff)."""
    r = s.get(MaterialReceipt, receipt_id)
    if not r:
        raise HTTPException(404, "Receipt not found")
    for f, v in body.model_dump(exclude_unset=True).items():
        setattr(r, f, v)
    s.add(r); s.commit()
    names = {m.id: m.name for m in s.exec(select(Material)).all()}
    return _receipt_json(r, names.get(r.material_id, ""))


@app.delete("/materials/receipts/{receipt_id}")
def delete_receipt(receipt_id: int, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Remove a logged receipt and any photos attached to it (staff)."""
    r = s.get(MaterialReceipt, receipt_id)
    if r:
        s.delete(r); s.commit()
    d = _receipt_photo_dir(receipt_id)
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
    return {"ok": True, "removed": receipt_id}


@app.post("/materials/receipts/{receipt_id}/photos")
async def add_receipt_photo(receipt_id: int, file: UploadFile = File(...),
                            _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Attach a delivery/scale ticket to a receipt — a photo (JPG/PNG/HEIC…) or a
    PDF, 15 MB max, up to 12 per receipt (staff)."""
    r = s.get(MaterialReceipt, receipt_id)
    if not r:
        raise HTTPException(404, "Receipt not found")
    ext = os.path.splitext(file.filename or "")[1].lower()
    ctype = (file.content_type or "").lower()
    ok = (ctype.startswith("image/") or ctype == "application/pdf"
          or ext in _ATTACH_EXTS)
    if not ok:
        raise HTTPException(422, "Attach a photo (JPG, PNG, HEIC…) or a PDF.")
    existing = _receipt_photos(receipt_id)
    if len(existing) >= 12:
        raise HTTPException(409, "That receipt already has the maximum of 12 attachments.")
    data = await file.read()
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(413, "That file is too large (15 MB max).")
    nums = [int(os.path.splitext(n)[0]) for n in existing if os.path.splitext(n)[0].isdigit()]
    if ext not in _ATTACH_EXTS:
        ext = ".pdf" if ctype == "application/pdf" else ".jpg"
    fname = f"{(max(nums) + 1) if nums else 1}{ext}"
    with open(os.path.join(_receipt_photo_dir(receipt_id, create=True), fname), "wb") as fh:
        fh.write(data)
    mat = s.get(Material, r.material_id)
    return _receipt_json(r, mat.name if mat else "")


@app.get("/materials/receipts/{receipt_id}/photos/{name}")
def get_receipt_photo(receipt_id: int, name: str, _: User = Depends(require_staff)):
    """View a receipt's photo (staff). Authed, so the app fetches it as a blob."""
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "Bad photo name")
    path = os.path.join(_receipt_photo_dir(receipt_id), name)
    if not os.path.exists(path):
        raise HTTPException(404, "Photo not found")
    return FileResponse(path, media_type=_media_type(path), filename=name)


@app.delete("/materials/receipts/{receipt_id}/photos/{name}")
def delete_receipt_photo(receipt_id: int, name: str, _: User = Depends(require_staff),
                         s: Session = Depends(get_session)):
    """Remove one photo from a receipt (staff)."""
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "Bad photo name")
    path = os.path.join(_receipt_photo_dir(receipt_id), name)
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
    r = s.get(MaterialReceipt, receipt_id)
    mat = s.get(Material, r.material_id) if r else None
    return _receipt_json(r, mat.name if mat else "") if r else {"ok": True}


# ── Cement / slag purchase orders ────────────────────────────────────────────
# A PO is what you send a supplier; deliveries are receipts linked by po_id, so
# received tons, status, and invoice-match all roll up from the receiving log.
PO_START_NUMBER = 11   # the numbering begins at AB-CEM-0011


def _next_po_number(s: Session) -> str:
    """Next PO number, e.g. 'AB-CEM-0011', continuing from the highest existing one
    but never below PO_START_NUMBER. Derived from the max (not a stored counter)
    so it can never collide."""
    nums = []
    for po in s.exec(select(PurchaseOrder)).all():
        tail = (po.po_number or "").split("-")[-1]
        if tail.isdigit():
            nums.append(int(tail))
    nxt = max((max(nums) + 1) if nums else 1, PO_START_NUMBER)
    return f"AB-CEM-{nxt:04d}"


def _po_json(po: PurchaseOrder, s: Session, mat_names: dict) -> dict:
    receipts = s.exec(select(MaterialReceipt).where(MaterialReceipt.po_id == po.id)).all()
    received = round(sum(r.tons or 0 for r in receipts), 2)
    ordered = po.tons_ordered or 0.0
    inv_total = len(receipts)
    inv_matched = sum(1 for r in receipts if r.invoice_matched)
    if po.status in ("closed", "cancelled"):
        eff = po.status.capitalize()
    elif received <= 0:
        eff = "Open"
    elif received < ordered - 0.01:
        eff = "Partial"
    else:
        eff = "Received"
    unit_all = (po.fob_price or 0.0) + ((po.freight_cost or 0.0) if po.freight_terms == "Vendor Delivered" else 0.0)
    return {
        "id": po.id, "po_number": po.po_number, "vendor": po.vendor,
        "material_id": po.material_id, "material": mat_names.get(po.material_id, ""),
        "tons_ordered": ordered, "received_tons": received,
        "remaining": round(max(ordered - received, 0.0), 2),
        "fob_price": po.fob_price, "freight_terms": po.freight_terms, "freight_cost": po.freight_cost,
        "unit_all": round(unit_all, 2), "committed": round(ordered * unit_all, 2),
        "expected": po.expected, "dest": po.dest, "notes": po.notes,
        "status": eff, "raw_status": po.status,
        "created_at": po.created_at.isoformat() if po.created_at else None,
        "deliveries": inv_total, "invoices_matched": inv_matched,
        "fully_matched": inv_total > 0 and inv_matched == inv_total,
    }


class POIn(BaseModel):
    vendor: str
    material_id: Optional[int] = None
    tons_ordered: float
    fob_price: Optional[float] = None
    freight_terms: Optional[str] = None
    freight_cost: Optional[float] = None
    expected: Optional[str] = None
    dest: Optional[str] = None
    notes: Optional[str] = None


class POPatch(BaseModel):
    vendor: Optional[str] = None
    material_id: Optional[int] = None
    tons_ordered: Optional[float] = None
    fob_price: Optional[float] = None
    freight_terms: Optional[str] = None
    freight_cost: Optional[float] = None
    expected: Optional[str] = None
    dest: Optional[str] = None
    notes: Optional[str] = None
    status: Optional[str] = None   # open | closed | cancelled


@app.get("/materials/pos")
def list_pos(_: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Cement/slag purchase orders, newest first, with rolled-up status (staff)."""
    _ensure_materials(s)
    names = {m.id: m.name for m in s.exec(select(Material)).all()}
    pos = s.exec(select(PurchaseOrder)).all()
    pos.sort(key=lambda p: (p.created_at or datetime.min), reverse=True)
    return [_po_json(p, s, names) for p in pos]


@app.post("/materials/pos")
def create_po(body: POIn, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Create a cement/slag PO — auto-numbered AB-CEM-NNNN (staff)."""
    if not (body.vendor or "").strip():
        raise HTTPException(422, "Vendor is required")
    if body.tons_ordered is None or body.tons_ordered <= 0:
        raise HTTPException(422, "Tons ordered must be a positive number")
    if body.material_id is not None and not s.get(Material, body.material_id):
        raise HTTPException(404, "Material not found")
    po = PurchaseOrder(po_number=_next_po_number(s), vendor=body.vendor.strip(),
                       material_id=body.material_id, tons_ordered=body.tons_ordered,
                       fob_price=body.fob_price, freight_terms=body.freight_terms,
                       freight_cost=body.freight_cost, expected=body.expected,
                       dest=(body.dest or "").strip() or None,
                       notes=(body.notes or "").strip() or None)
    s.add(po); s.commit(); s.refresh(po)
    names = {m.id: m.name for m in s.exec(select(Material)).all()}
    return _po_json(po, s, names)


@app.patch("/materials/pos/{po_id}")
def edit_po(po_id: int, body: POPatch, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Edit a PO or set its status (open/closed/cancelled) (staff)."""
    po = s.get(PurchaseOrder, po_id)
    if not po:
        raise HTTPException(404, "Purchase order not found")
    data = body.model_dump(exclude_unset=True)
    if "status" in data and data["status"] not in ("open", "closed", "cancelled"):
        raise HTTPException(422, "status must be open, closed, or cancelled")
    for f, v in data.items():
        setattr(po, f, v)
    s.add(po); s.commit(); s.refresh(po)
    names = {m.id: m.name for m in s.exec(select(Material)).all()}
    return _po_json(po, s, names)


@app.delete("/materials/pos/{po_id}")
def delete_po(po_id: int, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Delete a PO. Its deliveries stay in the receiving log but are unlinked (staff)."""
    po = s.get(PurchaseOrder, po_id)
    if not po:
        raise HTTPException(404, "Purchase order not found")
    for r in s.exec(select(MaterialReceipt).where(MaterialReceipt.po_id == po_id)).all():
        r.po_id = None
        s.add(r)
    s.delete(po); s.commit()
    return {"ok": True, "removed": po_id}


@app.get("/materials/mix-designs")
def list_mix_designs(_: User = Depends(require_staff), s: Session = Depends(get_session)):
    """The cement & slag lb/yd per mix that drive silo draw-down (staff)."""
    _ensure_materials(s)
    rows = sorted(s.exec(select(MixDesign)).all(), key=lambda d: d.mix)
    return [{"id": d.id, "mix": d.mix, "cement_lb_yd": d.cement_lb_yd, "slag_lb_yd": d.slag_lb_yd}
            for d in rows]


class MixDesignIn(BaseModel):
    mix: str
    cement_lb_yd: float = 0.0
    slag_lb_yd: float = 0.0


class MixDesignsIn(BaseModel):
    designs: list[MixDesignIn] = []


@app.put("/materials/mix-designs")
def save_mix_designs(body: MixDesignsIn, _: User = Depends(require_staff),
                     s: Session = Depends(get_session)):
    """Upsert the mix-design table by mix name; rows omitted are left as-is (staff)."""
    for d in body.designs:
        name = d.mix.strip()
        if not name:
            continue
        row = s.exec(select(MixDesign).where(MixDesign.mix == name)).first()
        if row:
            row.cement_lb_yd = d.cement_lb_yd
            row.slag_lb_yd = d.slag_lb_yd
        else:
            row = MixDesign(mix=name, cement_lb_yd=d.cement_lb_yd, slag_lb_yd=d.slag_lb_yd)
        s.add(row)
    s.commit()
    return list_mix_designs(s=s)


class BatchDataIn(BaseModel):
    """The full set of paper batch-ticket fields, saved against an order.
    Free-form so the form can grow without an API change; the front-end owns
    the field layout (plant, air, load, ordered/delivered, water reducer,
    retarder, the four times, inspector, the mix-design grid, pricing,
    received-by)."""
    data: dict


@app.put("/orders/{ref}/batch-data")
def save_batch_data(ref: str, body: BatchDataIn,
                    _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Save the complete delivered batch-ticket fields for an order (staff)."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    o.batch_data = json.dumps(body.data)
    s.add(o); s.commit(); s.refresh(o)
    return _order_json(o, s)


# How far the entered yardage may sit from the ticket before it's pulled into line.
# 0 means the box always matches the ticket exactly, including normal batch overrun
# (a ticket reading 9.002 puts 9.002 in the box). Raise it to e.g. 0.05 to keep the
# round number the dispatcher typed when the plant only overran by a hair.
QTY_SYNC_TOLERANCE = 0.0


def _sync_load_qty_to_ticket(ld: Load, ref: str, ticket_qty) -> None:
    """Hold the load's entered yardage to what its batch ticket says.

    The plant's ticket is the record of what was actually batched, so it wins over
    whatever was typed into the box. Billing sums Load.qty (see _billable_yards), so
    this keeps the invoice on the ticket too. No-op when the ticket carries no
    quantity — an unreadable or quantity-less ticket leaves the entered value alone
    rather than zeroing it."""
    if ticket_qty is None or ticket_qty <= 0:
        return
    was = (ld.qty or "").strip()
    if abs((pricing._num(was) or 0) - ticket_qty) <= QTY_SYNC_TOLERANCE:
        return
    ld.qty = "%g" % round(ticket_qty, 3)
    print(f"load qty synced to ticket: {ref} L{ld.seq} {was!r} -> {ld.qty!r}")


def _brand_order_ticket_bg(ref: str, raw: bytes, name: str) -> None:
    """Convert an uploaded order ticket into the branded Aussieblock ticket.

    Runs AFTER the upload response has been sent. Branding is slow (a Claude vision
    call, retried on overload) and memory-heavy, and holding the request open for it
    meant a worker recycle mid-conversion reached the browser as a CORS-less 502 —
    i.e. "Failed to fetch" on an upload that had in fact been saved. Doing it here
    means the upload is already acknowledged; the worst case is an unbranded ticket.
    Opens its own session: the request's session is closed by the time this runs.
    """
    with Session(engine) as s:
        o = s.exec(select(Order).where(Order.ref == ref)).first()
        if not o:
            return
        try:
            cust = s.get(Customer, o.customer_id).name if o.customer_id else None
            trk = s.get(Truck, o.truck_id).label if o.truck_id else None
            # Order.qty is what the customer ORDERED, not what was delivered, so the
            # ticket's quantity is deliberately not written back to it here — the
            # delivered figure reaches billing via batch_data (see _billable_yards).
            branded, parsed_bd, _ticket_qty = ticket_convert.convert(
                raw, name, customer_name=cust, site=o.site,
                order_mix=o.mix, order_qty=o.qty,
                price_sheet=pricing.load_sheet(),
                order_admixtures=o.admixtures or "", return_data=True,
                mixer_water=o.mixer_water_gal, mixer_total_revs=o.mixer_total_revs,
                mixer_temp_enroute=o.mixer_temp_enroute_f, mixer_temp_pour=o.mixer_temp_pour_f,
                truck=trk)
            if branded:
                fname = f"{ref}.pdf"
                with open(os.path.join(_batch_ticket_dir(), fname), "wb") as fh:
                    fh.write(branded)
                o.batch_ticket = fname
            # Keep the parsed cement/slag actuals so the silo tracker draws down from
            # the real batched weights (not the lb/yd estimate).
            if parsed_bd and (parsed_bd.get("mix_design") or {}):
                o.batch_data = json.dumps(parsed_bd)
            o.batch_status = "ready" if branded else "failed"
        except Exception as e:
            print("batch-ticket branding failed:", e)
            o.batch_status = "failed"
        s.add(o); s.commit(); s.refresh(o)
        # If this order is already signed, stamp the signature onto the new ticket.
        _stamp_signature_on_ticket(o, s)


def _brand_load_ticket_bg(ref: str, seq: int, raw: bytes, name: str) -> None:
    """Same as _brand_order_ticket_bg, for one load of a continuous pour."""
    with Session(engine) as s:
        o = s.exec(select(Order).where(Order.ref == ref)).first()
        if not o:
            return
        ld = s.exec(select(Load).where(Load.order_id == o.id, Load.seq == seq)).first()
        if not ld:
            return
        prefix = _load_ticket_prefix(ref, seq)
        try:
            cust = s.get(Customer, o.customer_id).name if o.customer_id else None
            # The truck that actually ran THIS load (not the order's), so a re-assigned
            # load prints the right vehicle even when the plant protocol says otherwise.
            trk = s.get(Truck, ld.truck_id).label if ld.truck_id else None
            # "Load N of M" so the customer's ticket shows which load it is.
            total_loads = len(s.exec(select(Load).where(Load.order_id == o.id)).all())
            label = f"{seq} of {total_loads}" if total_loads > 1 else str(seq)
            # Running volume: yards already on the pour's earlier loads (this load's
            # own yards are added from its ticket inside convert).
            prior = sum(pricing._num(x.qty) for x in s.exec(
                select(Load).where(Load.order_id == o.id, Load.seq < seq)).all())
            branded, parsed_bd, ticket_qty = ticket_convert.convert(
                raw, name, customer_name=cust, site=o.site,
                order_mix=o.mix, order_qty=ld.qty,
                price_sheet=pricing.load_sheet(),
                order_admixtures=o.admixtures or "", return_data=True, load_label=label,
                mixer_water=o.mixer_water_gal, mixer_total_revs=o.mixer_total_revs,
                mixer_temp_enroute=ld.mixer_temp_enroute_f, mixer_temp_pour=ld.mixer_temp_pour_f,
                truck=trk, prior_yards=prior, pour_ordered=o.qty)
            if branded:
                fname = f"{prefix}.pdf"
                with open(os.path.join(_batch_ticket_dir(), fname), "wb") as fh:
                    fh.write(branded)
                ld.batch_ticket = fname
                # Keep the parsed weights so this load draws the silos down from real
                # ticket actuals (cement/slag + admixtures), like the order ticket does.
                if parsed_bd:
                    ld.batch_data = json.dumps(parsed_bd)
                # …and hold the box to the yardage the ticket prints.
                _sync_load_qty_to_ticket(ld, ref, ticket_qty)
            ld.batch_status = "ready" if branded else "failed"
        except Exception as e:
            print("load batch-ticket branding failed:", e)
            ld.batch_status = "failed"
        s.add(ld); s.commit()


@app.post("/orders/{ref}/batch-ticket")
async def upload_batch_ticket(ref: str, background: BackgroundTasks, file: UploadFile = File(...),
                              variant: str = Query("view"),
                              _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Attach a batch ticket to an order (staff only, once it's batched).

    A scan or photo of the paper ticket is auto-converted to the branded
    Aussieblock ticket (via Claude vision), and the original upload is kept too.
    A PDF that can't be branded (or when no vision key is set) is stored as-is.
    variant='print' stores a light PDF as-is (legacy)."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    if o.status not in _BATCHABLE_STATUSES:
        raise HTTPException(409, "You can add a batch ticket once the order is batched.")
    raw = await file.read()
    if len(raw) > 15 * 1024 * 1024:
        raise HTTPException(413, "That file is too large (15 MB max).")
    name = (file.filename or "").lower()
    ctype = (file.content_type or "").lower()
    is_pdf = name.endswith(".pdf") or ctype == "application/pdf" or raw[:5] == b"%PDF-"
    is_img = ctype.startswith("image/") or name.endswith((".jpg", ".jpeg", ".png", ".heic", ".webp"))
    if not (is_pdf or is_img):
        raise HTTPException(422, "The batch ticket must be a PDF or a photo (JPG/PNG).")
    bdir = _batch_ticket_dir()

    # Legacy 'print' variant: store the light PDF as-is.
    if variant == "print":
        fname = f"{ref}_print.pdf"
        with open(os.path.join(bdir, fname), "wb") as fh:
            fh.write(raw)
        o.batch_ticket_print = fname
        s.add(o); s.commit(); s.refresh(o)
        return _order_json(o, s)

    # Keep the original upload so staff can verify a field against the paper.
    for old in glob.glob(os.path.join(bdir, f"{ref}_original.*")):
        try:
            os.remove(old)
        except OSError:
            pass
    ext = ".pdf" if is_pdf else (os.path.splitext(name)[1] or ".jpg")
    orig_name = f"{ref}_original{ext}"
    with open(os.path.join(bdir, orig_name), "wb") as fh:
        fh.write(raw)

    # Record the original NOW and commit, so the upload is never lost even if the
    # (memory-heavy) branding step crashes the worker.
    o.batch_ticket = orig_name
    o.batch_ticket_print = None   # branded ticket prints fine on its own
    o.batch_status = "branding" if ticket_convert.available() else "ready"
    s.add(o); s.commit(); s.refresh(o)

    # Brand it AFTER responding — see _brand_order_ticket_bg. The upload is saved and
    # acknowledged in ~a second; the board polls and swaps in the branded ticket when
    # it lands. Nothing slow or memory-heavy stays inside the request any more.
    if ticket_convert.available():
        background.add_task(_brand_order_ticket_bg, ref, raw, name)
    else:
        # No vision key: the original is the final ticket, so stamp it now.
        _stamp_signature_on_ticket(o, s)
    return _order_json(o, s)


class PriceSheetIn(BaseModel):
    tax_pct: float = 6.75
    short_load_fee: float = 200.0
    short_load_under_yd: float = 5.0
    backhaul_per_yd: float = 50.0
    backhaul_under_yd: float = 3.0
    standby_per_hour: float = 150.0
    standby_free_hours: float = 1.0
    mixes: list = []        # [{"mix","price","haul"}]
    overrides: list = []    # [{"customer","mix","price"}]
    admixtures: list = []   # [{"name","rate","per":"lb"|"yard"}]
    self_haul_customers: list = []   # pickup customers — no delivery/load fees
    standby_exempt_customers: list = []   # customers not charged standby (still pay haul)
    tax_exempt_customers: list = ["P&L Concrete", "P&L Trucking Services"]   # no sales tax on their tickets


@app.get("/price-sheet")
def get_price_sheet(user: User = Depends(require_sales)):
    """The pricing sheet that fills the ticket's pricing block (staff). Sales get
    the customer-facing list: prices, fees, admixtures, customer set prices and
    the exemption lists — never the haul cost we pay per yard."""
    sheet = pricing.load_sheet()
    if user.role == "sales":
        sheet = {k: v for k, v in sheet.items() if k not in ("fuel_prices", "fuel_price_default")}
        sheet["mixes"] = [{k: v for k, v in m.items() if k != "haul"} for m in sheet.get("mixes", [])]
        sheet["read_only"] = True
    return sheet


@app.put("/price-sheet")
def put_price_sheet(body: PriceSheetIn, _: User = Depends(require_staff)):
    """Save the pricing sheet (staff)."""
    return pricing.save_sheet(body.model_dump())


@app.get("/mixes")
def list_mixes(_: User = Depends(get_current_user)):
    """Mix NAMES from the price sheet, for the order form's Mix dropdown — so a mix
    added to the sheet is orderable without a code change. Names only: customers
    order too, and the sheet's prices are staff-only (see /price-sheet)."""
    seen, names = set(), []
    for m in pricing.load_sheet().get("mixes", []):
        name = (m.get("mix") or "").strip()
        key = pricing._norm(name)
        if name and key not in seen:
            seen.add(key)
            names.append(name)
    return {"mixes": names}


def _is_rts(label: str | None) -> bool:
    return bool((label or "").strip().upper().startswith("RTS"))


def _order_hauler(o: Order, s: Session):
    """Staff-set hauler, else auto: a truck labelled 'RTS…' is Ray; otherwise
    blank for staff to fill in. For a pour the trucks are on its loads, so check
    those too — any RTS truck on the order or its loads means Ray hauls it."""
    if o.hauler:
        return o.hauler
    if o.truck_id:
        t = s.get(Truck, o.truck_id)
        if t and _is_rts(t.label):
            return "RAY"
    # Continuous pour: trucks live on the loads, not the order.
    loads = s.exec(select(Load).where(Load.order_id == o.id)).all()
    for ld in loads:
        if ld.truck_id:
            t = s.get(Truck, ld.truck_id)
            if t and _is_rts(t.label):
                return "RAY"
    return None


# Which trucks belong to which hauler, matched on the NUMBER in the truck label
# ("RTS 4554" / "4554" both → "4554"), so the label text doesn't matter. EDIT
# these as trucks change; a truck in neither list falls through to P&L Concrete.
RTS_TRUCK_NUMBERS = {"4554", "7329", "7336", "5964"}
PNL_TRUCK_NUMBERS: set = set()   # P&L Concrete's trucks (optional — others default to P&L)


def _truck_num(label: str) -> str:
    """The truck's number from its label ('RTS 4554' -> '4554'), digits only."""
    n = pricing._num(label)
    return ("%g" % n) if n else ""


def _hauler_for_truck(truck_id, s: Session) -> str:
    """The hauler of a single truck (one load), by its number: RTS_TRUCK_NUMBERS
    -> 'RTS'; anything else (or unassigned) -> 'P&L Concrete'. Used to split a
    pour's haul across the multiple haulers that ran its loads."""
    if truck_id:
        t = s.get(Truck, truck_id)
        if t:
            num = _truck_num(t.label)
            if num in RTS_TRUCK_NUMBERS:
                return "RTS"
            if num in PNL_TRUCK_NUMBERS:
                return "P&L Concrete"
    return "P&L Concrete"


def _cost_hauler_group(o: Order, s: Session, sheet: dict, customer: str) -> str:
    """Which hauler bucket an order falls in for the Costs 'by hauler' view:
      • a self-haul customer hauls their own concrete → listed under the CUSTOMER
        name (no hauling payout);
      • delivered by an RTS truck number → 'RTS';
      • any other truck (P&L Concrete helping haul) → 'P&L Concrete'.
    Matched on the truck NUMBER (not the 'RTS' label text). A pour's trucks live on
    its loads, so those are checked too (like _order_hauler).

    Self-pickup gets its OWN bucket ('<customer> · self-pickup') so it never merges
    with that same name as a HAULER (e.g. P&L Concrete both hauls for us AND picks
    up its own concrete) — the frontend shows what they OWE us there, not a payout."""
    if pricing.is_self_haul(customer, sheet):
        return f"{customer} · self-pickup" if customer else "Self-pickup"
    # A staff-set hauler on the order WINS over the truck guess — e.g. an RTS truck
    # is assigned for GPS but staff marked the load as hauled by P&L ("PL").
    h = (o.hauler or "").strip()
    if h:
        hu = h.upper().replace(" ", "")
        if "RTS" in hu or "RAY" in hu:
            return "RTS"
        if hu.startswith("PL") or "P&L" in h.upper() or "PANDL" in hu:
            return "P&L Concrete"
        return h            # some other named hauler — bucket under that name
    nums = set()
    if o.truck_id:
        t = s.get(Truck, o.truck_id)
        if t:
            nums.add(_truck_num(t.label))
    for ld in s.exec(select(Load).where(Load.order_id == o.id)).all():
        if ld.truck_id:
            t = s.get(Truck, ld.truck_id)
            if t:
                nums.add(_truck_num(t.label))
    nums.discard("")
    if nums & RTS_TRUCK_NUMBERS:
        return "RTS"
    if nums & PNL_TRUCK_NUMBERS:
        return "P&L Concrete"
    return "P&L Concrete"   # any other truck → P&L Concrete


def _billable_yards(o: Order, s: Session) -> str:
    """The yards to bill the customer and haul on — ACTUAL delivered, never the
    ordered estimate. Priority:
      1. summed loads (a pour: ordered 15, loaded 18 -> 18),
      2. the batch ticket's 'delivered' field (a single delivery's actual yards),
      3. the ordered qty as a fallback (nothing actual recorded yet).
    Returns a string quantity."""
    loads = s.exec(select(Load).where(Load.order_id == o.id)).all()
    loaded = round(sum(pricing._num(ld.qty) for ld in loads), 2)
    if loads and loaded > 0:
        return "%g" % loaded
    if o.batch_data:
        try:
            delivered = pricing._num(json.loads(o.batch_data).get("delivered"))
            if delivered > 0:
                return "%g" % delivered
        except (ValueError, TypeError):
            pass
    return o.qty


def _batched_yards(o: Order, s: Session) -> float:
    """Yards of concrete actually batched for an order: the loads' yards, else the
    batch ticket's delivered yards. 0.0 when nothing was batched — unlike
    _billable_yards, this never falls back to the ordered quantity."""
    loads = s.exec(select(Load).where(Load.order_id == o.id)).all()
    loaded = round(sum(pricing._num(ld.qty) for ld in loads), 2)
    if loads and loaded > 0:
        return loaded
    if o.batch_data:
        try:
            delivered = pricing._num(json.loads(o.batch_data).get("delivered"))
            if delivered > 0:
                return round(delivered, 2)
        except (ValueError, TypeError):
            pass
    return 0.0


def _is_driver_of(o: Order, user: User, s: Session = None) -> bool:
    """True when this driver login is a driver on the order — the order-level driver,
    or (for a continuous pour, which is unassigned at the order level) the driver of
    any of its loads. Matched by name: User.company vs the driver field. Pass the
    session to enable the per-load check (omit it for an order-level-only check)."""
    if user.role != "driver" or not user.company:
        return False
    me = user.company.strip().lower()
    if o.driver and o.driver.strip().lower() == me:
        return True
    if s is not None:
        for ld in s.exec(select(Load).where(Load.order_id == o.id)).all():
            if ld.driver and ld.driver.strip().lower() == me:
                return True
    return False


def _pricing_for(o: Order, s: Session, sheet: dict, key_name: dict, compute_miles: bool = True) -> dict:
    """Build the pricing payload for one order (customer bill + delivery/haul cost).
    Caches a freshly-computed mileage on the order but does NOT commit — the caller
    commits (once) so a bulk run doesn't fire a write per order. compute_miles=False
    skips the (slow) road-miles lookup and uses only the stored value — the bulk path
    prefetches mileages in parallel up front, so it must not look them up again here."""
    cust = s.get(Customer, o.customer_id).name if o.customer_id else ""
    # bill the ACTUAL yards delivered (loads for a pour, batch-ticket delivered for
    # a single order), falling back to the ordered qty — see _billable_yards.
    billable = _billable_yards(o, s)
    # Admixtures actually batched on the ticket(s), by tracked-material name — so
    # plant-added ones (e.g. Masterset Delvo) bill even though they're not in the
    # order's admixtures text. _ticket_actuals reliably maps the ticket row to its
    # key (e.g. a Delvo/retarder row -> 'retarder'); map back to the material name.
    # Each is a material row (name, unit, density, recipe, set, actual, …) so a
    # per-gallon admixture (MasterSet 534) bills on the batched amount.
    batched_adx = [(key_name[k], _MATERIAL_SPEC[key_name[k]][1], 0.0, 0.0, 0.0, v, 0.0, "")
                   for k, v in _ticket_actuals(o, s).items() if k in key_name]
    # Road miles from the yard — resolved BEFORE pricing so the customer's bill can
    # include the distance haul (mixes are priced as pure concrete + bracket haul).
    # Use the stored value, else auto-compute once and cache it on the order.
    mi = o.mileage
    if mi is None and compute_miles:
        mi = pricing.road_miles(o.site)
        if mi is not None:
            o.mileage = mi
            s.add(o)
    cp = pricing.compute_pricing(sheet, o.mix, cust, billable, billable,
                                 materials=batched_adx,
                                 order_admixtures=o.admixtures or "", unit_override=o.price_override,
                                 fiber_rate_override=o.fiber_rate, mileage=mi)
    # Per-load fees the order-total pricing can't see — back-haul (continuation
    # loads) and standby (on-site wait). Query the loads once and fold both in.
    # Skipped for self-haul customers (no delivery/load fees).
    loads = s.exec(select(Load).where(Load.order_id == o.id)).all()
    exempt = pricing.is_self_haul(cust, sheet)
    order_total = pricing._num(billable)
    # Back-haul: each continuation load ≤ threshold (≤3 yd) that's smaller than the pour.
    bh_rate = pricing._num(sheet.get("backhaul_per_yd"))
    bh_thresh = pricing._num(sheet.get("backhaul_under_yd"))
    extra_bh = 0.0
    if bh_rate and bh_thresh and not exempt:
        for ld in loads:
            lq = pricing._num(ld.qty)
            if lq and lq <= bh_thresh and order_total > lq:
                extra_bh += round(bh_rate * lq, 2)
    # Standby: first standby_free_hours on site free, then $/hr prorated by the
    # minute, PER TRUCK — a single delivery uses the order's on-site clock; a pour
    # sums each load's (each truck gets its own free hour).
    sb_rate = pricing._num(sheet.get("standby_per_hour"))
    sb_free = pricing._num(sheet.get("standby_free_hours"))
    # On-site time is still tracked for everyone; the CHARGE is waived for self-haul
    # and for customers on the standby-exempt list (e.g. Landers).
    sb_exempt = exempt or pricing.is_standby_exempt(cust, sheet)
    spans = [(ld.onsite_at, ld.departed_at) for ld in loads] if loads else [(o.onsite_at, o.departed_at)]
    onsite_minutes, standby = 0.0, 0.0
    for start, end in spans:
        if start and end:
            secs = (end - start).total_seconds()
            if secs > 0:
                onsite_minutes += secs / 60.0
                if sb_rate and not sb_exempt:
                    standby += max(0.0, secs / 3600.0 - sb_free) * sb_rate
    standby = round(standby, 2)
    onsite_minutes = round(onsite_minutes)
    if extra_bh:
        cp["backhaul"] = round(pricing._num(cp.get("backhaul")) + extra_bh, 2)
    if standby:
        cp["standby"] = round(pricing._num(cp.get("standby")) + standby, 2)
    extra = round(extra_bh + standby, 2)
    if extra:
        cp["subtotal"] = round(pricing._num(cp.get("subtotal")) + extra, 2)
        cp["tax"] = round(cp["subtotal"] * pricing._num(cp.get("tax_pct")) / 100.0, 2)
        cp["total"] = round(cp["subtotal"] + cp["tax"], 2)
        cp["job_running_total"] = cp["total"]
    # Delivery (haul) cost paid to the hauler — same bracket × yards as the customer-
    # billed haul above (pass-through), using the mileage resolved before pricing.
    dl = pricing.compute_delivery(sheet, mi, billable)
    dl["hauler"] = _order_hauler(o, s)
    dl["hauler_group"] = _cost_hauler_group(o, s, sheet, cust)   # Costs "by hauler" bucket
    dl["self_haul"] = pricing.is_self_haul(cust, sheet)          # self-pickup → they OWE us
    # Per-hauler split of the haul $: a pour run by multiple haulers (some loads
    # RTS, some P&L) splits the to-hauler by each LOAD's truck, so each hauler's
    # share shows separately instead of the whole order landing in one bucket.
    # Per-hauler breakdown so a hauler statement can show yards/miles/fees/pay.
    hauler_split = {}   # hauler -> {yards, delivery, short, backhaul, total}

    def _hs(h):
        return hauler_split.setdefault(h, {"yards": 0.0, "delivery": 0.0, "short": 0.0, "backhaul": 0.0, "total": 0.0})

    if not exempt:
        rate = pricing._num(dl.get("rate"))
        if loads:
            bh_rate = pricing._num(sheet.get("backhaul_per_yd"))
            bh_thresh = pricing._num(sheet.get("backhaul_under_yd"))
            order_total = pricing._num(billable)
            for ld in loads:
                lq = pricing._num(ld.qty)
                if lq <= 0:
                    continue
                e = _hs(_hauler_for_truck(ld.truck_id, s))
                d = rate * lq                            # this load's delivery $
                bh = bh_rate * lq if (bh_rate and bh_thresh and lq <= bh_thresh and order_total > lq) else 0.0
                e["yards"] += lq; e["delivery"] += d; e["backhaul"] += bh; e["total"] += d + bh
            short = pricing._num(cp.get("short_load"))   # flat (≤5yd orders, i.e. singles)
            if short:
                e = _hs(_cost_hauler_group(o, s, sheet, cust))
                e["short"] += short; e["total"] += short
        else:
            d = pricing._num(dl.get("total")); short = pricing._num(cp.get("short_load")); bh = pricing._num(cp.get("backhaul"))
            if d + short + bh:
                e = _hs(_cost_hauler_group(o, s, sheet, cust))
                e["yards"] += pricing._num(billable); e["delivery"] += d; e["short"] += short; e["backhaul"] += bh; e["total"] += d + short + bh
        for e in hauler_split.values():
            for k in e:
                e[k] = round(e[k], 2)
    # The order's invoice + effective paid status, so the Costs tab can show
    # paid/outstanding and toggle it (marks the invoice paid via its number).
    inv = s.exec(select(Invoice).where(Invoice.order_ref == o.ref)).first() if o.ref else None
    invoice_info = None
    if inv:
        override = s.exec(select(InvoicePaidOverride).where(
            InvoicePaidOverride.number == inv.number)).first()
        paid = inv.status == "paid" or override is not None
        invoice_info = {"number": inv.number, "amount": inv.amount,
                        "status": "paid" if paid else inv.status,
                        "manually_paid": (override is not None and inv.status != "paid")}
    return {"customer": cp, "delivery": dl, "billed_qty": billable,
            "ordered_qty": o.qty, "price_override": o.price_override,
            "invoice": invoice_info, "hauler_split": hauler_split,
            # On-site time + standby for the Costs detail (minutes total across the
            # order's trucks, the billed standby $, and the truck count).
            "onsite": {"minutes": onsite_minutes, "standby": standby,
                       "trucks": sum(1 for st, en in spans if st and en)}}


@app.get("/orders/{ref}/pricing")
def order_pricing(ref: str, user: User = Depends(get_current_user), s: Session = Depends(get_session)):
    """Per-order pricing: what we bill the customer + the delivery (haul) cost."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o or (user.role not in ("staff", "sales") and o.customer_id != user.customer_id):
        raise HTTPException(404, "Order not found")
    key_name = {spec[0]: name for name, spec in _MATERIAL_SPEC.items()}
    payload = _pricing_for(o, s, pricing.load_sheet(), key_name)
    s.commit()   # persist a freshly-cached mileage, if any
    return _sales_pricing(payload) if user.role == "sales" else payload


def _sales_pricing(payload: dict) -> dict:
    """What a salesperson sees of an order's pricing: the customer's side only —
    never the haul cost, hauler split or invoice state."""
    cp = {k: v for k, v in (payload.get("customer") or {}).items() if k != "haul_internal"}
    return {"customer": cp, "billed_qty": payload.get("billed_qty"),
            "ordered_qty": payload.get("ordered_qty"), "price_override": payload.get("price_override")}


class BulkPricingIn(BaseModel):
    refs: Optional[List[str]] = None   # limit to these orders; None/empty = all completed
    include_open: bool = False         # also price orders not yet complete (sales' upcoming list)


@app.post("/orders/pricing-bulk")
def orders_pricing_bulk(body: BulkPricingIn, user: User = Depends(get_current_user),
                        s: Session = Depends(get_session)):
    """Pricing for many completed orders in ONE request — the Costs screen uses this
    instead of firing one request per order, which used to flood the server and lock
    the database. Returns { ref: pricingPayload } for every order the user may see."""
    q = select(Order) if (body.include_open and body.refs) else select(Order).where(Order.status == "complete")
    if user.role not in ("staff", "sales"):
        q = q.where(Order.customer_id == user.customer_id)
    if body.refs:
        q = q.where(Order.ref.in_(body.refs))
    orders = s.exec(q).all()
    sheet = pricing.load_sheet()
    key_name = {spec[0]: name for name, spec in _MATERIAL_SPEC.items()}
    # Pre-compute any missing haul mileages in PARALLEL (each is a ~Google lookup).
    # Doing them one-by-one inside the loop is what made the Costs screen take ages
    # on first open. Dedupe by address so repeat job sites cost one lookup, cache the
    # result on each order, and commit once — later opens then have nothing to fetch.
    need = sorted({o.site for o in orders if o.mileage is None and o.site})
    if need:
        miles = {}
        with ThreadPoolExecutor(max_workers=min(16, len(need))) as ex:
            futs = {ex.submit(pricing.road_miles, site): site for site in need}
            try:
                # Hard overall budget: whatever doesn't resolve in time is left
                # uncached and picked up on a later open, so this request can never
                # hang the Costs screen even if an address lookup is slow.
                for fut in as_completed(futs, timeout=12):
                    try:
                        miles[futs[fut]] = fut.result()
                    except Exception:
                        pass
            except TimeoutError:
                pass
        changed = False
        for o in orders:
            if o.mileage is None and miles.get(o.site) is not None:
                o.mileage = miles[o.site]; s.add(o); changed = True
        if changed:
            s.commit()
    out = {}
    for o in orders:
        try:
            payload = _pricing_for(o, s, sheet, key_name, compute_miles=False)
            out[o.ref] = _sales_pricing(payload) if user.role == "sales" else payload
        except Exception:
            out[o.ref] = {"error": True}
    s.commit()   # one commit for any mileages cached across the whole batch
    return out


class PriceOverrideIn(BaseModel):
    price_override: Optional[float] = None   # $/yd; null clears it back to the sheet price


@app.put("/orders/{ref}/price")
def set_order_price(ref: str, body: PriceOverrideIn, _: User = Depends(require_staff),
                    s: Session = Depends(get_session)):
    """Set (or clear) a custom $/yd unit price on an order — allowed at any stage,
    including completed orders, so staff can correct billing after the fact."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    if body.price_override is not None and body.price_override < 0:
        raise HTTPException(422, "Price must be zero or more")
    o.price_override = body.price_override
    s.add(o); s.commit(); s.refresh(o)
    return _order_json(o, s)


class FiberIn(BaseModel):
    lbs: Optional[float] = None    # Mac Matrix Fiber dosage in lbs/yd; null or 0 removes it
    rate: Optional[float] = None   # custom $/lb for this order; null = use the price-sheet rate


@app.put("/orders/{ref}/fiber")
def set_order_fiber(ref: str, body: FiberIn, _: User = Depends(require_staff),
                    s: Session = Depends(get_session)):
    """Set (or clear) the Mac Matrix Fiber dosage (lbs/yd) and the $/lb rate on an
    order from the Ticket-details panel. The dosage rewrites the fiber entry in the
    admixtures string; the rate is stored per-order and overrides the price sheet
    (blank = sheet rate). Allowed at any stage, including completed orders, so staff
    can correct billing after the fact."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    if body.lbs is not None and body.lbs < 0:
        raise HTTPException(422, "Fiber lbs/yd must be zero or more")
    if body.rate is not None and body.rate < 0:
        raise HTTPException(422, "Fiber $/lb must be zero or more")
    # drop any existing fiber entry, then re-add when a dosage was given. Matches
    # the "Mac Matrix Fiber: 4.5 lbs/yd" format the order form writes.
    parts = [p.strip() for p in (o.admixtures or "").split(",")
             if p.strip() and "fiber" not in p.lower()]
    if body.lbs and body.lbs > 0:
        parts.append(f"Mac Matrix Fiber: {body.lbs:g} lbs/yd")
    o.admixtures = ", ".join(parts) or None
    o.fiber_rate = body.rate if (body.rate is not None and body.rate > 0) else None
    s.add(o); s.commit(); s.refresh(o)
    return _order_json(o, s)


class DeliveryIn(BaseModel):
    hauler: Optional[str] = None
    mileage: Optional[float] = None


@app.put("/orders/{ref}/delivery")
def set_delivery(ref: str, body: DeliveryIn, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Set the hauler and/or mileage on an order (mileage auto-computed if omitted)."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    o.hauler = (body.hauler or "").strip() or None
    o.mileage = body.mileage if body.mileage is not None else pricing.road_miles(o.site)
    s.add(o); s.commit(); s.refresh(o)
    # haul on the ACTUAL delivered yards (not o.qty) so saving the hauler can't
    # revert the figure to the ordered estimate — matches GET /pricing.
    dl = pricing.compute_delivery(pricing.load_sheet(), o.mileage, _billable_yards(o, s))
    dl["hauler"] = _order_hauler(o, s)
    return dl


@app.get("/orders/{ref}/batch-ticket")
def get_batch_ticket(ref: str, variant: str = Query("view"),
                     user: User = Depends(get_current_user), s: Session = Depends(get_session)):
    """Download an order's batch-ticket PDF (staff, or anyone on that company).
    variant='print' serves the light copy if one exists (else falls back)."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o or (user.role != "staff" and o.customer_id != user.customer_id and not _is_driver_of(o, user, s)):
        raise HTTPException(404, "Order not found")
    if variant == "original":
        matches = glob.glob(os.path.join(_batch_ticket_dir(), f"{ref}_original.*"))
        path = matches[0] if matches else None
    else:
        fileref = (o.batch_ticket_print or o.batch_ticket) if variant == "print" else o.batch_ticket
        path = os.path.join(_batch_ticket_dir(), fileref) if fileref else None
    if not path:
        raise HTTPException(404, "No batch ticket for this order yet.")
    if not os.path.exists(path):
        raise HTTPException(404, "The batch ticket file is missing.")
    return FileResponse(path, media_type=_media_type(path),
                        filename=f"batch-ticket-{ref}{os.path.splitext(path)[1]}",
                        headers={"Cache-Control": "no-store, must-revalidate"})


@app.delete("/orders/{ref}/batch-ticket")
def delete_batch_ticket(ref: str, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Remove an order's batch-ticket PDF (staff)."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    for fileref in (o.batch_ticket, o.batch_ticket_print):
        if fileref:
            try:
                os.remove(os.path.join(_batch_ticket_dir(), fileref))
            except OSError:
                pass   # file already gone — still clear the reference
    for orig in glob.glob(os.path.join(_batch_ticket_dir(), f"{ref}_original.*")):
        try:
            os.remove(orig)
        except OSError:
            pass
    if o.batch_ticket or o.batch_ticket_print:
        o.batch_ticket = None
        o.batch_ticket_print = None
        s.add(o); s.commit(); s.refresh(o)
    return _order_json(o, s)


# ── Driver tablet ────────────────────────────────────────────────────────────
# Aussieblock's own drivers run the app on a truck tablet: they see today's
# deliveries assigned to them, show/open the batch ticket, and capture the
# customer's signature on delivery (proof of delivery → marks the order complete).
def _signature_dir() -> str:
    d = config.data_path("signatures")
    os.makedirs(d, exist_ok=True)
    return d


def _stamp_signature_on_ticket(o: Order, s: Session) -> None:
    """Stamp the order's customer sign-off onto its batch-ticket PDF (no-op if either
    is missing). Runs on sign-off AND on each batch-ticket upload."""
    if not o.batch_ticket:
        return
    _stamp_signature_pdf(os.path.join(_batch_ticket_dir(), o.batch_ticket),
                         o.signature, o.signed_by, o.signed_at, o.water_added)


def _stamp_signature_pdf(pdf_path: str, signature: str, signed_by: str,
                         signed_at_iso: str, water_added: str) -> None:
    """Stamp a customer sign-off (signature image + water added + signed-by/date)
    onto a batch-ticket PDF — placed at the bottom of the LAST page, just under the
    existing content so it never covers the batch data. Best-effort (never raises)."""
    if not (pdf_path and pdf_path.lower().endswith(".pdf") and signature):
        return
    sig_path = os.path.join(_signature_dir(), signature)
    if not (os.path.exists(pdf_path) and os.path.exists(sig_path)):
        return
    try:
        import fitz   # PyMuPDF
        navy, grey = (0.05, 0.07, 0.09), (0.4, 0.4, 0.46)
        signed_at = signed_at_iso or ""
        try:
            # signed_at_iso is naive UTC (datetime.utcnow) — convert to the plant's
            # local time (Central, DST-aware) so the ticket matches the tablet clock,
            # not UTC. Falls back to UTC only if the tz database is unavailable.
            dt = datetime.fromisoformat(signed_at_iso)
            if _BIZ_TZ is not None:
                dt = dt.replace(tzinfo=timezone.utc).astimezone(_BIZ_TZ)
                signed_at = dt.strftime("%b %d, %Y %I:%M %p CT")
            else:
                signed_at = dt.strftime("%b %d, %Y %I:%M %p UTC")
        except (ValueError, TypeError):
            pass
        meta = f"Signed by {signed_by or '—'}"
        if water_added:
            meta += f"      Water added on site: {water_added} gal"
        if signed_at:
            meta += f"      {signed_at}"

        # Rebuild the PDF: shrink the LAST ticket page into the top ~84% of the
        # sheet and put the customer sign-off in the freed footer strip — so it's
        # ON the actual ticket page and covers none of the batch data.
        src = fitz.open(pdf_path)
        out = fitz.open()
        n = src.page_count
        for i in range(n - 1):                  # earlier pages copied unchanged
            out.insert_pdf(src, from_page=i, to_page=i)
        last = src[n - 1]
        W, H = last.rect.width, last.rect.height
        page = out.new_page(width=W, height=H)
        content_h = H * 0.84
        page.show_pdf_page(fitz.Rect(0, 0, W, content_h), src, n - 1, keep_proportion=False)

        m = 36
        y = content_h + 14
        page.draw_line((m, y), (W - m, y), color=(0.7, 0.72, 0.75), width=0.8); y += 16
        page.insert_text((m, y), "CUSTOMER SIGN-OFF", fontsize=10, fontname="hebo", color=navy)
        page.insert_text((m, y + 15), meta, fontsize=8.5, color=grey)
        page.insert_text((m, y + 29), "By signing, the customer's representative accepted this delivery and the Terms & Conditions printed above,",
                         fontsize=7.5, color=grey)
        page.insert_text((m, y + 39), "and confirmed they are authorized to do so for the Purchaser.", fontsize=7.5, color=grey)
        sig_rect = fitz.Rect(W - m - 170, content_h + 18, W - m, H - 10)
        page.draw_rect(sig_rect, color=(0.8, 0.8, 0.8), width=0.6)
        page.insert_image(sig_rect, filename=sig_path, keep_proportion=True)

        tmp = pdf_path + ".tmp"
        out.save(tmp, garbage=3, deflate=True)
        out.close(); src.close()
        os.replace(tmp, pdf_path)
    except Exception as e:   # never let stamping break the request
        print("signature stamp failed:", e)


@app.get("/driver/orders")
def driver_orders(user: User = Depends(require_driver), s: Session = Depends(get_session)):
    """Today's deliveries assigned to THIS driver only (newest scheduled first).
    A driver sees an order solely when they're its assigned driver — the order-level
    driver for a single delivery, or the driver of one of its loads for a pour
    (_is_driver_of). Unassigned orders and other drivers' orders are NOT shown."""
    today = _business_today().isoformat()
    rows = []
    for o in s.exec(select(Order).where(Order.scheduled_for == today)).all():
        if o.status in ("requested", "complete"):
            continue   # not yet confirmed, or already delivered
        if not _is_driver_of(o, user, s):
            continue   # only what's assigned to this driver (order-level or a load)
        j = _order_json(o, s)
        # On a shared pour, show this driver ONLY their own load(s), not co-drivers'.
        me = (user.company or "").strip().lower()
        mine = [l for l in (j.get("loads") or []) if (l.get("driver") or "").strip().lower() == me]
        if mine:
            j["loads"] = mine
        rows.append(j)
    rows.sort(key=lambda r: r.get("time") or "")
    return {"driver": user.company, "date": today, "orders": rows}


@app.post("/orders/{ref}/signoff")
async def sign_off_order(ref: str, file: UploadFile = File(...),
                         signed_by: str = Query(...),
                         water_added: str = Query(""),
                         user: User = Depends(require_driver),
                         s: Session = Depends(get_session)):
    """Driver captures the customer's signature on delivery: store the signature
    image + printed name + water added on site + timestamp. Does NOT complete the
    order — completing is the batch-plant operator's call; this just records the
    sign-off (proof of delivery). Driver may only sign their own assigned order."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o or not _is_driver_of(o, user, s):
        raise HTTPException(404, "Order not found")
    if o.status == "requested":
        raise HTTPException(409, "This delivery hasn't been confirmed yet.")
    if o.signature:
        raise HTTPException(409, "This delivery has already been signed.")
    name = (signed_by or "").strip()
    if not name:
        raise HTTPException(422, "Enter who signed for the delivery.")
    raw = await file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(413, "Signature image is too large.")
    ctype = (file.content_type or "").lower()
    if not (ctype.startswith("image/") or raw[:8] == b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(422, "Signature must be an image.")
    fname = f"{ref}_signature.png"
    with open(os.path.join(_signature_dir(), fname), "wb") as fh:
        fh.write(raw)
    o.signature = fname
    o.signed_by = name
    o.water_added = (water_added or "").strip() or None
    o.signed_at = datetime.utcnow().isoformat()
    # status is left as-is — the operator completes the order when they decide.
    s.add(o); s.commit(); s.refresh(o)
    _stamp_signature_on_ticket(o, s)   # add the signature to the batch-ticket PDF if one's uploaded
    return _order_json(o, s)


@app.post("/orders/{ref}/loads/{seq}/signoff")
async def sign_off_load(ref: str, seq: int, file: UploadFile = File(...),
                        signed_by: str = Query(...),
                        water_added: str = Query(""),
                        user: User = Depends(require_driver),
                        s: Session = Depends(get_session)):
    """Capture the customer's signature for ONE load of a continuous pour, so each
    truck is signed for as it's delivered (a pour has many loads/drivers — one
    order-level signature can't cover them). Driver must have driven this load."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    ld = s.exec(select(Load).where(Load.order_id == o.id, Load.seq == seq)).first()
    if not ld:
        raise HTTPException(404, "Load not found")
    drives_load = (bool(user.company) and bool(ld.driver)
                   and ld.driver.strip().lower() == user.company.strip().lower())
    if not drives_load and not _is_driver_of(o, user, s):
        raise HTTPException(404, "Order not found")
    if ld.signature:
        raise HTTPException(409, "This load has already been signed.")
    name = (signed_by or "").strip()
    if not name:
        raise HTTPException(422, "Enter who signed for the delivery.")
    raw = await file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(413, "Signature image is too large.")
    ctype = (file.content_type or "").lower()
    if not (ctype.startswith("image/") or raw[:8] == b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(422, "Signature must be an image.")
    fname = f"{_load_ticket_prefix(ref, seq)}_signature.png"
    with open(os.path.join(_signature_dir(), fname), "wb") as fh:
        fh.write(raw)
    ld.signature = fname
    ld.signed_by = name
    ld.water_added = (water_added or "").strip() or None
    ld.signed_at = datetime.utcnow().isoformat()
    s.add(ld); s.commit(); s.refresh(ld)
    if ld.batch_ticket:
        _stamp_signature_pdf(os.path.join(_batch_ticket_dir(), ld.batch_ticket),
                             ld.signature, ld.signed_by, ld.signed_at, ld.water_added)
    return _order_json(o, s)


class DriverNotesIn(BaseModel):
    notes: Optional[str] = None   # free text; null/blank clears it


@app.put("/orders/{ref}/driver-notes")
def set_driver_notes(ref: str, body: DriverNotesIn, user: User = Depends(get_current_user),
                     s: Session = Depends(get_session)):
    """Driver's on-site notes (site access, who received it, issues, etc.). The
    assigned driver or any staff user may set it; visible to dispatch on the board."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o or (user.role != "staff" and not _is_driver_of(o, user, s)):
        raise HTTPException(404, "Order not found")
    o.driver_notes = (body.notes or "").strip() or None
    s.add(o); s.commit(); s.refresh(o)
    return _order_json(o, s)


class DriverStatusIn(BaseModel):
    status: str
    seq: Optional[int] = None   # load # for a pour; omit for a single delivery


@app.post("/orders/{ref}/driver-status")
def driver_set_status(ref: str, body: DriverStatusIn, user: User = Depends(get_current_user),
                      s: Session = Depends(get_session)):
    """Driver pushes their on-site status when the geofence misses it: On site,
    Washing out, or Returning to yard. Assigned driver (or staff) only. For a pour
    pass the load seq (the driver's truck); else it sets the single order. Stamps
    the on-site clock (start on 'onsite', stop on 'returning')."""
    st = (body.status or "").strip()
    if st not in {"onsite", "pouring", "washout", "returning"}:
        raise HTTPException(422, "Status must be onsite, pouring, washout, or returning")
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o or (user.role != "staff" and not _is_driver_of(o, user, s)):
        raise HTTPException(404, "Order not found")
    if body.seq is not None:
        ld = s.exec(select(Load).where(Load.order_id == o.id, Load.seq == body.seq)).first()
        if not ld:
            raise HTTPException(404, "Load not found")
        ld.status = st
        ld.progress = _STATUS_PROGRESS.get(st, ld.progress)
        _capture_transition_temp(ld, st, s)
        if st == "onsite":
            stamp_onsite(ld)
        elif st == "returning":
            stamp_departed(ld)
        s.add(ld); s.commit()
        _rollup_pour(o, s)
    else:
        o.status = st
        o.progress = _STATUS_PROGRESS.get(st, o.progress)
        _capture_transition_temp(o, st, s)
        if st == "onsite":
            stamp_onsite(o)
        elif st == "returning":
            stamp_departed(o)
        s.add(o); s.commit()
    s.refresh(o)
    print(f"POST /orders/{ref}/driver-status  {st}{f' load#{body.seq}' if body.seq else ''} by {user.email}")
    return _order_json(o, s)


# Google Places (New) autocomplete — proxied server-side so the key stays off the
# browser and we dodge HTTP-referrer/CORS quirks on the live domain. Uses the
# configured Google key (override with PLACES_API_KEY); falls back to the public
# web key the frontend already shipped.
_PLACES_KEY = os.getenv("PLACES_API_KEY", "").strip() or config.GEOCODE_API_KEY or "AIzaSyCw3ArUqZT7XHLujqAmrf6IpXGm1qNe9v4"


@app.get("/places/autocomplete")
def places_autocomplete(q: str = Query(""), _: User = Depends(get_current_user)):
    """As-you-type job-site address suggestions (server-side), biased to the plant
    region. Returns {"suggestions": [str, ...]}."""
    query = (q or "").strip()
    if len(query) < 3 or not _PLACES_KEY:
        return {"suggestions": []}
    try:
        import httpx
        r = httpx.post(
            "https://places.googleapis.com/v1/places:autocomplete",
            headers={"Content-Type": "application/json", "X-Goog-Api-Key": _PLACES_KEY},
            json={"input": query, "includedRegionCodes": ["us"],
                  "locationBias": {"rectangle": {"low": {"latitude": 29.27, "longitude": -103.0},
                                                 "high": {"latitude": 33.61, "longitude": -97.91}}}},
            timeout=8,
        )
        data = r.json()
        sugs = [(s.get("placePrediction") or {}).get("text", {}).get("text") for s in data.get("suggestions", [])]
        return {"suggestions": [x for x in sugs if x]}
    except Exception as e:
        print("places_autocomplete failed:", e)
        return {"suggestions": []}


# ── Dispatch ↔ driver messaging ──────────────────────────────────────────────
def _message_image_dir() -> str:
    d = config.data_path("message_images")
    os.makedirs(d, exist_ok=True)
    return d


def _msg_json(m: Message) -> dict:
    return {"id": m.id, "driver": m.driver, "from_dispatch": m.from_dispatch,
            "body": m.body, "sender": m.sender, "has_image": bool(m.image),
            "at": (m.created_at.isoformat() + "Z") if m.created_at else None}


async def _save_message_image(file: UploadFile, msg_id: int) -> str:
    """Validate + store a chat photo on the persistent disk, return its filename."""
    ctype = (file.content_type or "").lower()
    ext = os.path.splitext(file.filename or "")[1].lower()
    if not (ctype.startswith("image/") or ext in _PHOTO_EXTS):
        raise HTTPException(422, "Attach a photo (JPG, PNG, HEIC…).")
    data = await file.read()
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(413, "That photo is too large (15 MB max).")
    if ext not in _PHOTO_EXTS:
        ext = ".jpg"
    fname = f"{msg_id}{ext}"
    with open(os.path.join(_message_image_dir(), fname), "wb") as fh:
        fh.write(data)
    return fname


class MessageIn(BaseModel):
    driver: str
    body: str


@app.get("/messages/threads")
def message_threads(_: User = Depends(require_staff), s: Session = Depends(get_session)):
    """One row per driver who has a thread: last message + count of driver→dispatch
    messages dispatch hasn't read yet (staff). Drives the Messages panel + badge."""
    msgs = s.exec(select(Message)).all()
    by_driver: dict = {}
    for m in sorted(msgs, key=lambda x: x.created_at or datetime.min):
        d = by_driver.setdefault(m.driver, {"driver": m.driver, "last": "", "at": None, "unread": 0})
        preview = (m.body or "").strip() or ("📷 Photo" if m.image else "")
        d["last"] = ("You: " if m.from_dispatch else "") + preview
        d["at"] = (m.created_at.isoformat() + "Z") if m.created_at else None
        if (not m.from_dispatch) and (not m.read_by_dispatch):
            d["unread"] += 1
    return {"threads": sorted(by_driver.values(), key=lambda t: t["at"] or "", reverse=True),
            "unread_total": sum(t["unread"] for t in by_driver.values())}


@app.get("/messages/{driver}")
def message_thread(driver: str, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Full thread with one driver (staff); marks the driver's messages as read."""
    msgs = [m for m in s.exec(select(Message).where(Message.driver == driver)).all()]
    msgs.sort(key=lambda m: m.created_at or datetime.min)
    changed = False
    for m in msgs:
        if (not m.from_dispatch) and (not m.read_by_dispatch):
            m.read_by_dispatch = True; s.add(m); changed = True
    if changed:
        s.commit()
    return {"driver": driver, "messages": [_msg_json(m) for m in msgs]}


@app.post("/messages")
def send_message(body: MessageIn, user: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Dispatch sends a message to a driver (by name)."""
    drv = (body.driver or "").strip()
    txt = (body.body or "").strip()
    if not drv or not txt:
        raise HTTPException(422, "Pick a driver and type a message")
    m = Message(driver=drv, from_dispatch=True, body=txt, sender=(user.company or user.email), read_by_dispatch=True)
    s.add(m); s.commit(); s.refresh(m)
    return _msg_json(m)


@app.post("/messages/photo")
async def send_message_photo(driver: str = Query(...), body: str = Query(""),
                             file: UploadFile = File(...),
                             user: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Dispatch sends a photo (with optional caption) to a driver."""
    drv = (driver or "").strip()
    if not drv:
        raise HTTPException(422, "Pick a driver")
    m = Message(driver=drv, from_dispatch=True, body=(body or "").strip(),
                sender=(user.company or user.email), read_by_dispatch=True)
    s.add(m); s.commit(); s.refresh(m)
    m.image = await _save_message_image(file, m.id)
    s.add(m); s.commit(); s.refresh(m)
    return _msg_json(m)


@app.get("/driver/messages")
def driver_messages(user: User = Depends(require_driver), s: Session = Depends(get_session)):
    """The driver's own thread with dispatch; marks dispatch's messages read."""
    drv = (user.company or "").strip()
    msgs = [m for m in s.exec(select(Message).where(Message.driver == drv)).all()]
    msgs.sort(key=lambda m: m.created_at or datetime.min)
    changed = False
    for m in msgs:
        if m.from_dispatch and (not m.read_by_driver):
            m.read_by_driver = True; s.add(m); changed = True
    if changed:
        s.commit()
    return {"driver": drv, "messages": [_msg_json(m) for m in msgs]}


@app.get("/driver/messages/unread")
def driver_unread(user: User = Depends(require_driver), s: Session = Depends(get_session)):
    """Count of dispatch messages this driver hasn't read — for the badge."""
    drv = (user.company or "").strip()
    n = sum(1 for m in s.exec(select(Message).where(Message.driver == drv)).all()
            if m.from_dispatch and not m.read_by_driver)
    return {"count": n}


class DriverMessageIn(BaseModel):
    body: str


@app.post("/driver/messages")
def driver_send_message(body: DriverMessageIn, user: User = Depends(require_driver), s: Session = Depends(get_session)):
    """Driver sends a message to dispatch."""
    drv = (user.company or "").strip()
    txt = (body.body or "").strip()
    if not drv or not txt:
        raise HTTPException(422, "Type a message")
    m = Message(driver=drv, from_dispatch=False, body=txt, sender=drv, read_by_driver=True)
    s.add(m); s.commit(); s.refresh(m)
    return _msg_json(m)


@app.post("/driver/messages/photo")
async def driver_send_photo(body: str = Query(""), file: UploadFile = File(...),
                            user: User = Depends(require_driver), s: Session = Depends(get_session)):
    """Driver sends a photo (with optional caption) to dispatch."""
    drv = (user.company or "").strip()
    if not drv:
        raise HTTPException(422, "Driver has no name on file")
    m = Message(driver=drv, from_dispatch=False, body=(body or "").strip(),
                sender=drv, read_by_driver=True)
    s.add(m); s.commit(); s.refresh(m)
    m.image = await _save_message_image(file, m.id)
    s.add(m); s.commit(); s.refresh(m)
    return _msg_json(m)


@app.get("/messages/{msg_id}/image")
def get_message_image(msg_id: int, user: User = Depends(get_current_user), s: Session = Depends(get_session)):
    """View a chat photo — staff, or the driver whose thread it belongs to."""
    m = s.get(Message, msg_id)
    if not m or not m.image:
        raise HTTPException(404, "No photo on this message")
    if user.role != "staff" and (user.company or "").strip() != m.driver:
        raise HTTPException(404, "No photo on this message")
    path = os.path.join(_message_image_dir(), m.image)
    if not os.path.exists(path):
        raise HTTPException(404, "Photo not found")
    return FileResponse(path, media_type=_media_type(path), filename=m.image)


@app.get("/orders/{ref}/signature")
def get_signature(ref: str, user: User = Depends(get_current_user), s: Session = Depends(get_session)):
    """View the captured signature image (staff, the owning company, or the driver)."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o or (user.role != "staff" and o.customer_id != user.customer_id and not _is_driver_of(o, user, s)):
        raise HTTPException(404, "Order not found")
    if not o.signature:
        raise HTTPException(404, "No signature on this order yet.")
    path = os.path.join(_signature_dir(), o.signature)
    if not os.path.exists(path):
        raise HTTPException(404, "The signature file is missing.")
    return FileResponse(path, media_type="image/png",
                        headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/orders/{ref}/batch-ticket-images")
def batch_ticket_images(ref: str, user: User = Depends(get_current_user), s: Session = Depends(get_session)):
    """The batch ticket rendered to PNG page images (data URLs) — for showing it
    INSIDE the app (an <iframe> PDF won't render on Android; images always do).
    Staff, the owning company, or the assigned driver."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o or (user.role != "staff" and o.customer_id != user.customer_id and not _is_driver_of(o, user, s)):
        raise HTTPException(404, "Order not found")
    if not o.batch_ticket:
        raise HTTPException(404, "No batch ticket for this order yet.")
    path = os.path.join(_batch_ticket_dir(), o.batch_ticket)
    if not os.path.exists(path):
        raise HTTPException(404, "The batch ticket file is missing.")
    import base64
    pages = []
    if o.batch_ticket.lower().endswith(".pdf"):
        import fitz
        doc = fitz.open(path)
        for pg in doc:
            png = pg.get_pixmap(dpi=110).tobytes("png")
            pages.append("data:image/png;base64," + base64.b64encode(png).decode())
        doc.close()
    else:   # an image ticket (no branding) — serve it as a single page
        with open(path, "rb") as fh:
            mt = _media_type(path)
            pages.append(f"data:{mt};base64," + base64.b64encode(fh.read()).decode())
    return {"pages": pages}


# ── Per-load batch tickets ───────────────────────────────────────────────────
# A continuous pour delivers in ~10-yd loads, each on its own truck — so each
# load gets its own paper batch ticket. These mirror the order-level endpoints
# but key files/records to the individual Load (AB1042_L2.pdf, …).
@app.post("/orders/{ref}/loads/{seq}/batch-ticket")
async def upload_load_batch_ticket(ref: str, seq: int, background: BackgroundTasks,
                                   file: UploadFile = File(...),
                                   _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Attach a batch ticket to one load of a pour (staff). Same auto-branding
    (scan/photo → branded Aussieblock ticket via Claude vision) as the order
    ticket; the original upload is kept too."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    ld = s.exec(select(Load).where(Load.order_id == o.id, Load.seq == seq)).first()
    if not ld:
        raise HTTPException(404, "Load not found")
    raw = await file.read()
    if len(raw) > 15 * 1024 * 1024:
        raise HTTPException(413, "That file is too large (15 MB max).")
    name = (file.filename or "").lower()
    ctype = (file.content_type or "").lower()
    is_pdf = name.endswith(".pdf") or ctype == "application/pdf" or raw[:5] == b"%PDF-"
    is_img = ctype.startswith("image/") or name.endswith((".jpg", ".jpeg", ".png", ".heic", ".webp"))
    if not (is_pdf or is_img):
        raise HTTPException(422, "The batch ticket must be a PDF or a photo (JPG/PNG).")
    bdir = _batch_ticket_dir()
    prefix = _load_ticket_prefix(ref, seq)

    # Keep the original upload so staff can verify a field against the paper.
    for old in glob.glob(os.path.join(bdir, f"{prefix}_original.*")):
        try:
            os.remove(old)
        except OSError:
            pass
    ext = ".pdf" if is_pdf else (os.path.splitext(name)[1] or ".jpg")
    orig_name = f"{prefix}_original{ext}"
    with open(os.path.join(bdir, orig_name), "wb") as fh:
        fh.write(raw)

    # Record the original NOW so the upload survives even if branding crashes.
    ld.batch_ticket = orig_name
    ld.batch_status = "branding" if ticket_convert.available() else "ready"
    s.add(ld); s.commit(); s.refresh(ld)

    # Brand it after responding — see _brand_load_ticket_bg.
    if ticket_convert.available():
        background.add_task(_brand_load_ticket_bg, ref, seq, raw, name)
    return _order_json(o, s)


@app.get("/orders/{ref}/loads/{seq}/batch-ticket")
def get_load_batch_ticket(ref: str, seq: int, variant: str = Query("view"),
                          user: User = Depends(get_current_user), s: Session = Depends(get_session)):
    """Download a load's batch-ticket PDF (staff, or anyone on that company).
    variant='original' serves the raw scan/photo that was uploaded."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o or (user.role != "staff" and o.customer_id != user.customer_id):
        raise HTTPException(404, "Order not found")
    ld = s.exec(select(Load).where(Load.order_id == o.id, Load.seq == seq)).first()
    if not ld:
        raise HTTPException(404, "Load not found")
    prefix = _load_ticket_prefix(ref, seq)
    if variant == "original":
        matches = glob.glob(os.path.join(_batch_ticket_dir(), f"{prefix}_original.*"))
        path = matches[0] if matches else None
    else:
        path = os.path.join(_batch_ticket_dir(), ld.batch_ticket) if ld.batch_ticket else None
    if not path:
        raise HTTPException(404, "No batch ticket for this load yet.")
    if not os.path.exists(path):
        raise HTTPException(404, "The batch ticket file is missing.")
    return FileResponse(path, media_type=_media_type(path),
                        filename=f"batch-ticket-{ref}-L{seq}{os.path.splitext(path)[1]}",
                        headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/orders/{ref}/loads/{seq}/batch-ticket-images")
def load_batch_ticket_images(ref: str, seq: int, user: User = Depends(get_current_user),
                             s: Session = Depends(get_session)):
    """A load's batch ticket rendered to PNG page images (data URLs) — for showing
    it INSIDE the app, including on the driver tablet for a continuous pour (where
    the ticket lives on the load, not the order). Staff, the owning company, or the
    assigned driver."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    ld = s.exec(select(Load).where(Load.order_id == o.id, Load.seq == seq)).first()
    if not ld or not ld.batch_ticket:
        raise HTTPException(404, "No batch ticket for this load yet.")
    # A pour is usually unassigned at the order level (drivers live on the loads),
    # so authorize a driver who drove THIS load, not just the order's driver.
    drives_load = (user.role == "driver" and bool(user.company) and bool(ld.driver)
                   and ld.driver.strip().lower() == user.company.strip().lower())
    if user.role != "staff" and o.customer_id != user.customer_id and not _is_driver_of(o, user, s) and not drives_load:
        raise HTTPException(404, "Order not found")
    path = os.path.join(_batch_ticket_dir(), ld.batch_ticket)
    if not os.path.exists(path):
        raise HTTPException(404, "The batch ticket file is missing.")
    import base64
    pages = []
    if path.lower().endswith(".pdf"):
        import fitz
        doc = fitz.open(path)
        for pg in doc:
            pages.append("data:image/png;base64," + base64.b64encode(pg.get_pixmap(dpi=110).tobytes("png")).decode())
        doc.close()
    else:
        with open(path, "rb") as fh:
            pages.append(f"data:{_media_type(path)};base64," + base64.b64encode(fh.read()).decode())
    return {"pages": pages}


@app.delete("/orders/{ref}/loads/{seq}/batch-ticket")
def delete_load_batch_ticket(ref: str, seq: int, _: User = Depends(require_staff),
                             s: Session = Depends(get_session)):
    """Remove one load's batch-ticket PDF (staff)."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    ld = s.exec(select(Load).where(Load.order_id == o.id, Load.seq == seq)).first()
    if not ld:
        raise HTTPException(404, "Load not found")
    prefix = _load_ticket_prefix(ref, seq)
    if ld.batch_ticket:
        try:
            os.remove(os.path.join(_batch_ticket_dir(), ld.batch_ticket))
        except OSError:
            pass
    for orig in glob.glob(os.path.join(_batch_ticket_dir(), f"{prefix}_original.*")):
        try:
            os.remove(orig)
        except OSError:
            pass
    if ld.batch_ticket or ld.batch_data:
        ld.batch_ticket = None
        ld.batch_data = None
        s.add(ld); s.commit()
    return _order_json(o, s)


@app.post("/materials/backfill-load-tickets")
def backfill_load_tickets(force: bool = False, sync_qty: bool = False,
                          _: User = Depends(require_staff),
                          s: Session = Depends(get_session)):
    """Re-parse the stored ORIGINAL of every load batch ticket that has no saved
    weights yet (e.g. uploaded before per-load batch_data existed) and fill it in,
    so the silo tracker draws those pours down from real ticket actuals without
    staff re-uploading anything. Idempotent; skips loads already parsed and photos
    (only typed protocols carry per-material weights). Needs the vision key.

    `force=true` re-parses loads that ALREADY have weights too — use it after a
    parser change (e.g. a new admixture mapping) so existing tickets pick it up.

    `sync_qty=true` also pulls each load's entered yardage into line with its ticket,
    the way a fresh upload now does. OFF by default: it rewrites the yardage on past
    loads and so changes what those orders bill, which is not something a backfill
    run should do behind your back. Returns the count under "qty_synced"."""
    if not ticket_convert.available():
        raise HTTPException(503, "Ticket reader unavailable (ANTHROPIC_API_KEY not set).")
    bdir = _batch_ticket_dir()
    filled, skipped, failed, qty_synced = 0, 0, 0, 0
    q = select(Load).where(Load.batch_ticket.is_not(None))
    if not force:
        q = q.where(Load.batch_data.is_(None))
    for ld in s.exec(q).all():
        o = s.get(Order, ld.order_id)
        if not o:
            skipped += 1; continue
        prefix = _load_ticket_prefix(o.ref, ld.seq)
        origs = glob.glob(os.path.join(bdir, f"{prefix}_original.*"))
        if not origs:
            skipped += 1; continue
        try:
            with open(origs[0], "rb") as fh:
                raw = fh.read()
            cust = s.get(Customer, o.customer_id).name if o.customer_id else None
            _, parsed_bd, ticket_qty = ticket_convert.convert(
                raw, os.path.basename(origs[0]), customer_name=cust, site=o.site,
                order_mix=o.mix, order_qty=ld.qty, price_sheet=pricing.load_sheet(),
                order_admixtures=o.admixtures or "", return_data=True)
            if sync_qty:
                before = ld.qty
                _sync_load_qty_to_ticket(ld, o.ref, ticket_qty)
                if ld.qty != before:
                    qty_synced += 1
                    s.add(ld); s.commit()
            if parsed_bd:
                ld.batch_data = json.dumps(parsed_bd)
                s.add(ld); s.commit()
                filled += 1
            else:
                skipped += 1   # handwritten photo / no per-material weights
        except Exception as e:
            print(f"backfill load {o.ref} L{ld.seq} failed:", e)
            failed += 1
    return {"filled": filled, "skipped": skipped, "failed": failed, "qty_synced": qty_synced}


@app.post("/orders/{ref}/archive")
def archive_order(ref: str, archived: bool = True, _: User = Depends(require_staff),
                  s: Session = Depends(get_session)):
    """Archive (or unarchive) a completed order so it drops out of the default
    past-orders lists. Staff only; only completed orders can be archived."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    if archived and o.status != "complete":
        raise HTTPException(409, "Only completed orders can be archived.")
    o.archived = archived
    s.add(o); s.commit(); s.refresh(o)
    return _order_json(o, s)


@app.post("/orders/{ref}/charge")
def charge_order(
    ref: str,
    body: ChargeIn,
    _: User = Depends(require_finance),
    s: Session = Depends(get_session),
):
    """Take payment on a COD load using the invoice the office already made in
    QuickBooks — the app no longer creates invoices (that duplicated). Finds the
    customer's open QuickBooks invoice and returns its hosted pay link; the amount
    comes straight from that invoice, so staff don't enter one. Staff only."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    res = cod_link_from_existing(o.customer_id, body.amount)
    if not res.get("ok"):
        raise HTTPException(400, res.get("reason", "Could not find a QuickBooks invoice to charge"))
    o.prepay_required = True
    o.prepay_amount = round(float(res.get("amount") or 0), 2)
    o.prepay_invoice_id = res["invoice_id"]
    o.prepaid = False
    s.add(o); s.commit()
    return {"ok": True, "ref": o.ref, "amount": o.prepay_amount,
            "link": res["link"], "doc_number": res.get("doc_number")}


@app.get("/orders/{ref}/payment-status")
def order_payment_status(
    ref: str,
    user: User = Depends(get_current_user),
    s: Session = Depends(get_session),
):
    """COD payment status for an order. The owning customer or staff can read it;
    when the QuickBooks invoice shows paid, the order flips to prepaid (unlocks
    dispatch). Returns the hosted pay link while still unpaid."""
    if user.role == "worker":
        raise HTTPException(403, "Financial access is restricted to approved staff")
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o or (user.role == "customer" and o.customer_id != user.customer_id):
        raise HTTPException(404, "Order not found")
    link = balance = None
    if o.prepay_invoice_id and not o.prepaid:
        st = cod_invoice_status(o.prepay_invoice_id)
        link, balance = st.get("link"), st.get("balance")
        if st.get("paid"):
            o.prepaid = True
            s.add(o); s.commit()
    return {"ref": o.ref, "prepay_required": o.prepay_required, "prepaid": o.prepaid,
            "amount": o.prepay_amount, "charged": o.prepay_invoice_id is not None,
            "link": link, "balance": balance}


@app.get("/orders")
def list_orders(
    customer_id: int | None = None,
    user: User = Depends(get_current_user),
    s: Session = Depends(get_session),
):
    q = select(Order)
    if user.role in ("staff", "sales"):
        # The dispatch operator and sales see everything (optionally one company).
        if customer_id is not None:
            q = q.where(Order.customer_id == customer_id)
    elif user.customer_id is not None:
        # Company-scoped (customer or worker): locked to their own company.
        q = q.where(Order.customer_id == user.customer_id)
    else:
        # Non-staff with no company → nothing (defensive; shouldn't happen).
        return []
    orders = s.exec(q).all()
    ctx = _OrderJsonCtx(s)   # one batch of lookups for the whole list (see class docstring)
    return [_order_json(o, s, ctx) for o in orders]


@app.get("/orders/{ref}")
def get_order(
    ref: str,
    user: User = Depends(get_current_user),
    s: Session = Depends(get_session),
):
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    # Company-scoped users (customer/worker) can't even tell whether another
    # company's order exists -> 404, not 403. Staff and sales see any.
    if not o or (user.role not in ("staff", "sales") and o.customer_id != user.customer_id):
        raise HTTPException(404, "Order not found")
    return _order_json(o, s)


@app.get("/trucks")
def list_trucks(
    user: User = Depends(get_current_user),
    s: Session = Depends(get_session),
):
    """Live truck positions (updated by the GPS poller in the background)."""
    # Latest mixer temperature (°F) per truck, for the live truck card. One pass over
    # recent readings that carry a temp; first hit per truck is the newest.
    # Only a reading from the last MIXER_SHOW_HOURS counts: a probe that has
    # stopped (or been taken off the truck) drops off the card instead of sitting
    # there as "sensor down?" for weeks. The Mixer screen still has the history.
    cutoff = datetime.utcnow() - timedelta(hours=config.MIXER_SHOW_HOURS)
    trows = s.exec(select(MixerReading)
                   .where(MixerReading.mix_temp_f.is_not(None))
                   .where(MixerReading.received_at >= cutoff)
                   .order_by(MixerReading.received_at.desc(), MixerReading.id.desc())
                   .limit(300)).all()
    latest_temp, latest_batt, latest_at = {}, {}, {}
    for r in trows:
        if r.truck_label and r.truck_label not in latest_temp:
            latest_temp[r.truck_label] = r.mix_temp_f
            # When that temperature landed. Without it the card can't tell a live
            # probe from one that stopped days ago — the last reading just sits
            # there reading like a current temperature.
            latest_at[r.truck_label] = r.received_at
        if r.truck_label and r.batt_pct is not None and r.truck_label not in latest_batt:
            latest_batt[r.truck_label] = r.batt_pct
    # Latest drum revolutions / speed per truck, for the live driver readout. Separate
    # pass because a drum-rotation node posts no temperature, so its readings are
    # filtered out of the temp query above.
    drows = s.exec(select(MixerReading)
                   .where(MixerReading.total_revs.is_not(None))
                   .where(MixerReading.received_at >= cutoff)
                   .order_by(MixerReading.received_at.desc(), MixerReading.id.desc())
                   .limit(300)).all()
    latest_revs, latest_rpm, latest_revs_at, latest_dir = {}, {}, {}, {}
    for r in drows:
        if r.truck_label and r.truck_label not in latest_revs:
            latest_revs[r.truck_label] = r.total_revs
            latest_rpm[r.truck_label] = r.avg_rpm
            latest_revs_at[r.truck_label] = r.received_at
            latest_dir[r.truck_label] = r.dir
    # Aggregate haulers: today's weight tickets, so the fleet card can say what the
    # truck has hauled instead of pretending it has a concrete job.
    from .integrations import onestep_gps as _gps
    today = _business_today().isoformat()
    agg_today: dict = {}
    for wt in s.exec(select(WeightTicket).where(WeightTicket.ticket_date == today)).all():
        key = wt.truck_id
        if key is None:
            continue
        a = agg_today.setdefault(key, {"loads": 0, "tons": 0.0, "last_pit": None, "last_material": None})
        a["loads"] += 1; a["tons"] = round(a["tons"] + pricing._num(wt.net_tons), 2)
        a["last_pit"] = wt.supplier or a["last_pit"]; a["last_material"] = wt.material or a["last_material"]
    return [
        {"label": t.label, "device": t.gps_device_id, "fuel_vehicle": t.fluidsecure_vehicle_id,
         "lat": t.lat, "lng": t.lng,
         "heading": t.heading, "updated_at": t.updated_at, "notes": t.notes,
         "kind": _truck_kind(t),
         "stopped_min": round(_gps._stopped_seconds(t.id) / 60.0, 1),
         "agg_today": agg_today.get(t.id) if _truck_kind(t) == "aggregate" else None,
         "gps_odometer": _truck_gps_odometer(t), "odo_baseline": t.odo_baseline,
         "odo_baseline_at": t.odo_baseline_at, "gps_miles": round(t.gps_miles or 0.0, 1),
         "gps_odometer_reported": t.gps_odometer_reported,
         "mixer_temp_f": latest_temp.get(t.label),
         "mixer_batt_pct": latest_batt.get(t.label),
         "mixer_updated_at": latest_at.get(t.label),
         "mixer_total_revs": latest_revs.get(t.label),
         "mixer_avg_rpm": latest_rpm.get(t.label),
         "mixer_revs_at": latest_revs_at.get(t.label),
         "mixer_dir": latest_dir.get(t.label)}
        for t in s.exec(select(Truck)).all()
    ]


@app.post("/trucks")
def add_truck(body: TruckIn, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Add a truck, or update its GPS device id if the label already exists (staff
    only). The device id is what live One Step GPS positions match on — leave it
    blank for now and fill it in later to enable live tracking for this truck."""
    label = body.label.strip()
    if not label:
        raise HTTPException(422, "Truck name is required")
    device = (body.gps_device_id or "").strip() or None
    fuel_vehicle = (body.fluidsecure_vehicle_id or "").strip() or None
    notes = (body.notes or "").strip() or None
    kind = (body.kind or "mixer").strip().lower()
    if kind not in TRUCK_KINDS:
        raise HTTPException(422, f"Truck type must be one of: {', '.join(TRUCK_KINDS)}")
    truck = s.exec(select(Truck).where(Truck.label == label)).first()
    if truck:
        truck.gps_device_id = device
        truck.fluidsecure_vehicle_id = fuel_vehicle
        truck.notes = notes
        truck.kind = kind
        s.add(truck)
        action = "updated"
    else:
        truck = Truck(label=label, gps_device_id=device,
                      fluidsecure_vehicle_id=fuel_vehicle, notes=notes, kind=kind)
        s.add(truck)
        action = "added"
    s.commit(); s.refresh(truck)
    # Re-attach any fuel pulled before this truck was mapped (or remap on change),
    # tolerant of the RTS prefix/spacing (see veh_keys).
    if fuel_vehicle:
        targets = veh_keys(fuel_vehicle)
        changed = False
        for ft in s.exec(select(FuelTransaction).where(FuelTransaction.vehicle_no.is_not(None))).all():
            if (veh_keys(ft.vehicle_no) & targets) and ft.truck_id != truck.id:
                ft.truck_id = truck.id
                s.add(ft)
                changed = True
        if changed:
            s.commit()
    return {"ok": True, "action": action, "label": truck.label, "device": truck.gps_device_id, "kind": _truck_kind(truck)}


@app.delete("/trucks/{label}")
def delete_truck(label: str, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Remove a truck (staff only). It's first taken off any orders it's on, so
    those orders simply become unassigned rather than pointing at a missing truck."""
    truck = s.exec(select(Truck).where(Truck.label == label)).first()
    if not truck:
        raise HTTPException(404, f"No truck named '{label}'")
    for o in s.exec(select(Order).where(Order.truck_id == truck.id)).all():
        o.truck_id = None
        s.add(o)
    s.delete(truck)
    s.commit()
    return {"ok": True, "removed": True}


def _yards_by_truck(s: Session) -> dict:
    """Delivered cubic yards per truck_id, summed from completed work: each
    completed pour LOAD on its truck, plus each completed single order on its truck
    (orders that are split into loads are counted via their loads, not twice)."""
    loads = s.exec(select(Load)).all()
    order_has_loads = {ld.order_id for ld in loads}
    yards: dict = {}
    for ld in loads:
        if ld.truck_id and ld.status == "complete":
            yards[ld.truck_id] = yards.get(ld.truck_id, 0.0) + pricing._num(ld.qty)
    for o in s.exec(select(Order).where(Order.status == "complete")).all():
        if o.truck_id and o.id not in order_has_loads:
            yards[o.truck_id] = yards.get(o.truck_id, 0.0) + pricing._num(o.qty)
    return yards


class FuelFillIn(BaseModel):
    """One fuel fill as the on-truck ESP32 meter reports it. Everything but
    truck_id is optional so a partial read still posts."""
    truck_id: Optional[str] = None      # truck label/number the device knows (e.g. "4554")
    gallons: Optional[float] = None
    pulses: Optional[int] = None
    uptime_ms: Optional[int] = None
    occurred_at: Optional[float] = None  # epoch seconds; defaults to receipt time


@app.post("/api/fuel/fill")
def post_fuel_fill(body: FuelFillIn, _: None = Depends(mixer.require_device_key),
                   s: Session = Depends(get_session)):
    """Record one fuel fill from an on-truck ESP32 meter (device only — needs the
    X-Device-Key header, same secret as the mixer). Replaces FluidSecure as the
    fuel source. Idempotent on external_id so a resend can't double-count."""
    veh = (str(body.truck_id).strip() if body.truck_id is not None else "")
    # external_id uniquely identifies a fill: device + boot-uptime + pulse total.
    ext = f"esp:{veh or '?'}|{body.uptime_ms if body.uptime_ms is not None else '?'}|{body.pulses if body.pulses is not None else '?'}"
    existing = s.exec(select(FuelTransaction).where(FuelTransaction.external_id == ext)).first()
    if existing:
        return {"ok": True, "duplicate": True, "id": existing.id, "truck_id": existing.truck_id}
    # Map to a truck by label (or the legacy fluidsecure id), tolerant of an RTS
    # prefix/spacing — '4554', 'RTS4554' and 'RTS 4554' all match.
    truck_id = None
    targets = veh_keys(veh)
    if targets:
        for t in s.exec(select(Truck)).all():
            if (veh_keys(t.label) | veh_keys(t.fluidsecure_vehicle_id)) & targets:
                truck_id = t.id
                break
    try:
        when = datetime.utcfromtimestamp(float(body.occurred_at)) if body.occurred_at else datetime.utcnow()
    except (ValueError, OSError, OverflowError):
        when = datetime.utcnow()
    ft = FuelTransaction(
        external_id=ext, truck_id=truck_id, vehicle_no=veh or None,
        gallons=body.gallons, fuel_type="Diesel", occurred_at=when,
        raw=json.dumps(body.model_dump()))
    s.add(ft); s.commit(); s.refresh(ft)
    print(f"POST /api/fuel/fill  truck={veh or '?'} gal={body.gallons} -> id={ft.id} truck_id={truck_id}")
    return {"ok": True, "duplicate": False, "id": ft.id, "truck_id": truck_id}


@app.delete("/fuel/unmatched/{vehicle_no}")
def delete_unmatched_fuel(vehicle_no: str, k: str = Query(""), purge: int = Query(0),
                          include_matched: int = Query(0),
                          s: Session = Depends(get_session)):
    """Delete fuel fills. Secret-code gated. Default: only UNMATCHED fills for the
    given vehicle number. ?include_matched=1: also delete that vehicle's fills that
    are already assigned to a truck (claimed test fills). ?purge=1: delete ALL fuel
    transactions (one-shot clear of test data)."""
    if k != "ab-vision-7f3a9c2e":
        raise HTTPException(404, "Not found")
    if purge:
        rows = s.exec(select(FuelTransaction)).all()
        n = len(rows)
        for ft in rows:
            s.delete(ft)
        s.commit()
        return {"ok": True, "deleted": n, "purged_all": True}
    targets = veh_keys(vehicle_no)
    pool = (s.exec(select(FuelTransaction)).all() if include_matched
            else s.exec(select(FuelTransaction).where(FuelTransaction.truck_id.is_(None))).all())
    n = 0
    for ft in pool:
        # match the claimed truck (vehicle_no is set to the truck label on claim)
        if veh_keys(ft.vehicle_no) & targets:
            s.delete(ft)
            n += 1
    s.commit()
    return {"ok": True, "deleted": n}


class FuelMileageIn(BaseModel):
    truck_no: str                  # truck number the driver typed (e.g. "4554")
    odometer: float                # current mileage; gallons come from the meter


# ── GPS odometer ─────────────────────────────────────────────────────────────
# The app keeps its own odometer per truck: the dash reading the office entered
# once (baseline) plus every mile the GPS tracker has seen since. It pre-fills
# the driver's fuel-fill mileage and sanity-checks what they type.
_ODO_GPS_TOLERANCE_MI = 250.0   # typed reading this far from the GPS odometer → "off_gps" ...
_ODO_GPS_DRIFT = 0.03           # ...plus 3% of the GPS miles since the baseline (polled GPS cuts corners)
_ODO_MAX_JUMP_MI = 3000.0     # more than this since the previous fill → "jump" (another truck's mileage / typo)


def _truck_gps_odometer(t: Truck):
    if t.odo_baseline is None:
        return None
    return round(float(t.odo_baseline) + float(t.gps_miles or 0.0), 1)


def _odo_tolerance_mi(t: Truck) -> float:
    return _ODO_GPS_TOLERANCE_MI + _ODO_GPS_DRIFT * float(t.gps_miles or 0.0)


def _find_truck_by_number(veh: str, s: Session):
    targets = veh_keys(veh)
    if not targets:
        return None
    for t in s.exec(select(Truck)).all():
        if (veh_keys(t.label) | veh_keys(t.fluidsecure_vehicle_id)) & targets:
            return t
    return None


def _prev_fill_odometer(s: Session, truck_id: int, before, exclude_id=None):
    """The odometer on the truck's most recent earlier fill that has one."""
    best = None
    for f in s.exec(select(FuelTransaction).where(FuelTransaction.truck_id == truck_id)).all():
        if f.odometer is None or f.id == exclude_id or f.odometer_flag:
            continue      # a reading already flagged as wrong isn't a baseline to check the next one against
        when = f.occurred_at or f.created_at or datetime.min
        if before is not None and when >= before:
            continue
        if best is None or when > (best.occurred_at or best.created_at or datetime.min):
            best = f
    return best.odometer if best else None


def _odometer_flag(odo, gps, prev, tol_mi=_ODO_GPS_TOLERANCE_MI):
    """Sanity-check a typed odometer. Returns None when it looks right. When the
    fill has a GPS odometer snapshot that is the authority: within tolerance is
    fine even if an earlier (mistyped) fill reads higher. Without GPS, fall back
    to the sequence checks against the previous trusted reading."""
    if odo is None:
        return None
    if gps:
        return "off_gps" if abs(odo - gps) > tol_mi else None
    if prev is not None and odo < prev:
        return "out_of_sequence"
    if prev is not None and odo - prev > _ODO_MAX_JUMP_MI:
        return "jump"
    return None


def _stamp_fill_odometer(ft: FuelTransaction, truck: Truck) -> None:
    """Snapshot the truck's GPS odometer onto a fill at the moment it's logged.
    Flagging happens in _flag_fuel_odometers (call it after the commit)."""
    ft.odometer_gps = _truck_gps_odometer(truck)


def _flag_fuel_odometers(s: Session, truck_id=None) -> int:
    """Re-check each fill's typed odometer: against its GPS snapshot when it has
    one, else against the previous trusted reading. Then a backward pass — an
    unverified reading that is HIGHER than a later GPS-verified one was mistyped
    (the classic "entered another truck's mileage"), so it's flagged too. Runs at
    startup (so entries logged before this check existed get flagged) and after
    every fill logged/edited. Returns the count now flagged (for the truck, or
    fleet-wide)."""
    n = 0
    q = select(FuelTransaction).where(FuelTransaction.truck_id.is_not(None))
    if truck_id is not None:
        q = q.where(FuelTransaction.truck_id == truck_id)
    by_truck: dict = {}
    for f in s.exec(q).all():
        by_truck.setdefault(f.truck_id, []).append(f)
    for tid, lst in by_truck.items():
        tr = s.get(Truck, tid)
        tol = _odo_tolerance_mi(tr) if tr else _ODO_GPS_TOLERANCE_MI
        lst.sort(key=lambda f: f.occurred_at or f.created_at or datetime.min)
        lst = [f for f in lst if f.odometer is not None]
        flags = {}
        prev = None
        for f in lst:
            flag = _odometer_flag(f.odometer, f.odometer_gps, prev, tol)
            flags[f.id] = flag
            # a flagged reading is NOT the new "previous" — otherwise one typo would
            # flag every correct reading after it
            if not flag:
                prev = f.odometer
        # backward pass: GPS-verified readings are the authority for what came before
        floor = None
        for f in reversed(lst):
            if flags[f.id] is None and f.odometer_gps:
                floor = f.odometer if floor is None else min(floor, f.odometer)
            elif flags[f.id] is None and floor is not None and f.odometer > floor:
                flags[f.id] = "out_of_sequence"
        for f in lst:
            if flags[f.id] != f.odometer_flag:
                f.odometer_flag = flags[f.id]; s.add(f)
            if flags[f.id]:
                n += 1
    s.commit()
    if n and truck_id is None:
        print(f"fuel: {n} fill(s) carry an odometer that doesn't add up — see the Fuel screen")
    return n


class TruckOdometerIn(BaseModel):
    odometer: float               # the dash reading right now


@app.put("/trucks/{label}/odometer")
def set_truck_odometer(label: str, body: TruckOdometerIn, _: User = Depends(require_staff),
                       s: Session = Depends(get_session)):
    """Office enters a truck's real dash odometer (staff). Becomes the baseline the
    GPS miles count up from — the app's odometer restarts from this reading."""
    t = s.exec(select(Truck).where(Truck.label == label)).first() or _find_truck_by_number(label, s)
    if not t:
        raise HTTPException(404, f"No truck named '{label}'")
    if body.odometer is None or body.odometer <= 0:
        raise HTTPException(422, "Enter the odometer reading")
    t.odo_baseline = float(body.odometer)
    t.odo_baseline_at = datetime.utcnow()
    t.gps_miles = 0.0
    s.add(t); s.commit(); s.refresh(t)
    return {"ok": True, "label": t.label, "gps_odometer": _truck_gps_odometer(t), "odo_baseline_at": t.odo_baseline_at}


@app.get("/fuel/odometer")
def fuel_odometer(truck_no: str = Query(""), user: User = Depends(get_current_user), s: Session = Depends(get_session)):
    """What the app knows about a truck's mileage, for the fuel-fill form: the GPS
    odometer to pre-fill, and the previous fill's reading to check against.
    Drivers and staff."""
    if user.role not in ("driver", "staff"):
        raise HTTPException(403, "Driver or staff access required")
    t = _find_truck_by_number(truck_no, s)
    if not t:
        return {"ok": False, "reason": "no_truck"}
    prev_fill = None
    for f in s.exec(select(FuelTransaction).where(FuelTransaction.truck_id == t.id)).all():
        if f.odometer is None:
            continue
        if prev_fill is None or (f.occurred_at or f.created_at or datetime.min) > (prev_fill.occurred_at or prev_fill.created_at or datetime.min):
            prev_fill = f
    stale = t.updated_at is None or (datetime.utcnow() - t.updated_at) > timedelta(hours=6)
    return {"ok": True, "truck": t.label, "gps_odometer": _truck_gps_odometer(t),
            "gps_live": bool(t.gps_device_id) and not stale, "has_baseline": t.odo_baseline is not None,
            "last_odometer": prev_fill.odometer if prev_fill else None,
            "last_fill_at": (prev_fill.occurred_at or prev_fill.created_at).isoformat() if prev_fill else None,
            "tolerance_mi": round(_odo_tolerance_mi(t)), "max_jump_mi": _ODO_MAX_JUMP_MI}


@app.get("/gps/devices")
async def gps_devices(_: User = Depends(require_staff), s: Session = Depends(get_session)):
    """The GPS units on the One Step account, with the truck each is linked to, so
    the office can pick one under Manage trucks instead of typing a device ID."""
    from .integrations import onestep_gps as _gps
    try:
        devs = await _gps.list_devices()
    except Exception as e:   # noqa: BLE001 — surface the reason, don't 500
        raise HTTPException(502, f"Couldn't reach One Step GPS: {e}")
    by_dev = {t.gps_device_id: t.label for t in s.exec(select(Truck)).all() if t.gps_device_id}
    return {"mode": "mock" if config.USE_MOCK_GPS else "live",
            "devices": sorted(({**d, "truck": by_dev.get(d["id"])} for d in devs), key=lambda d: (d.get("name") or d["id"]).lower())}


@app.get("/diag/gps")
def diag_gps(k: str = Query(""), s: Session = Depends(get_session)):
    """Per truck: GPS odometer state and the keys the GPS platform sends on its
    latest point (to confirm whether it reports an odometer). Secret-code gated."""
    if k != "ab-vision-7f3a9c2e":
        raise HTTPException(404, "Not found")
    from .integrations import onestep_gps as _gps
    return {"mode": "mock" if config.USE_MOCK_GPS else "live", "poll": _gps.poll_state,
            "devices_seen": list(_gps.known_devices.values()),
            "trucks": [{"label": t.label, "device": t.gps_device_id, "odo_baseline": t.odo_baseline,
                        "gps_miles": t.gps_miles, "gps_odometer": _truck_gps_odometer(t),
                        "gps_odometer_reported": t.gps_odometer_reported, "updated_at": t.updated_at,
                        "point_keys": _gps.last_points.get(t.gps_device_id or "")}
                       for t in s.exec(select(Truck)).all()]}


@app.post("/fuel/mileage")
def attach_fuel_mileage(body: FuelMileageIn, user: User = Depends(get_current_user),
                        s: Session = Depends(get_session)):
    """Shared-pump fuel claim: the driver enters their truck number + current
    mileage, and we tag the most recent UNCLAIMED pump fill (gallons from the ESP
    meter) to their truck. The pump meter posts fills as truck "PUMP" (unclaimed);
    the driver assigns them here. Used by the driver app."""
    veh = (body.truck_no or "").strip()
    if not veh:
        raise HTTPException(422, "Enter your truck number")
    if body.odometer is None or body.odometer <= 0:
        raise HTTPException(422, "Enter the current mileage")
    # The driver's truck must exist (so the fill lands on a real truck).
    targets = veh_keys(veh)
    truck = None
    for t in s.exec(select(Truck)).all():
        if (veh_keys(t.label) | veh_keys(t.fluidsecure_vehicle_id)) & targets:
            truck = t
            break
    if truck is None:
        return {"ok": False, "reason": "no_truck"}
    # Most recent unclaimed fill (not yet assigned to a truck) — that's the pump
    # fill this driver just made.
    unclaimed = s.exec(select(FuelTransaction).where(FuelTransaction.truck_id.is_(None))).all()
    if not unclaimed:
        return {"ok": False, "reason": "no_fill"}
    latest = max(unclaimed, key=lambda f: (f.occurred_at or f.created_at or datetime.min))
    latest.truck_id = truck.id
    latest.vehicle_no = truck.label or veh
    latest.odometer = body.odometer
    latest.driver = user.company or user.email
    _stamp_fill_odometer(latest, truck)
    s.add(latest); s.commit()
    _flag_fuel_odometers(s, truck.id); s.refresh(latest)
    when = latest.occurred_at or latest.created_at
    print(f"POST /fuel/mileage  CLAIM truck={truck.label} odo={body.odometer} gps={latest.odometer_gps} flag={latest.odometer_flag} by={user.email} -> fill {latest.id} ({latest.gallons} gal)")
    return {"ok": True, "gallons": latest.gallons, "odometer": latest.odometer,
            "odometer_gps": latest.odometer_gps, "odometer_flag": latest.odometer_flag,
            "truck": truck.label, "occurred_at": when.isoformat() if when else None}


class FuelManualIn(BaseModel):
    truck_no: str                  # truck number the driver typed (e.g. "4554")
    gallons: float                 # gallons the driver pumped (meter didn't record it)
    odometer: Optional[float] = None


@app.post("/fuel/manual")
def manual_fuel_fill(body: FuelManualIn, user: User = Depends(get_current_user),
                     s: Session = Depends(get_session)):
    """Driver logs a fuel fill BY HAND when the on-truck meter didn't record it
    (meter offline, fueled off-site, hand pump). Unlike /fuel/mileage — which only
    claims a fill the meter already posted — this creates the fill from the gallons
    the driver enters. Flagged manual in `raw` for the audit trail. Used by the
    driver app's fuel form as a fallback when there's no pending meter fill."""
    veh = (body.truck_no or "").strip()
    if not veh:
        raise HTTPException(422, "Enter your truck number")
    if body.gallons is None or body.gallons <= 0:
        raise HTTPException(422, "Enter the gallons you put in")
    targets = veh_keys(veh)
    truck = None
    for t in s.exec(select(Truck)).all():
        if (veh_keys(t.label) | veh_keys(t.fluidsecure_vehicle_id)) & targets:
            truck = t
            break
    if truck is None:
        return {"ok": False, "reason": "no_truck"}
    when = datetime.utcnow()
    # external_id is timestamped so repeated manual fills never collide, but a
    # double-tap within the same instant is deduped.
    ext = f"manual:{truck.id}:{when.isoformat()}"
    ft = FuelTransaction(
        external_id=ext, truck_id=truck.id, vehicle_no=truck.label or veh,
        gallons=body.gallons, fuel_type="Diesel",
        odometer=(body.odometer if (body.odometer and body.odometer > 0) else None),
        driver=(user.company or user.email), occurred_at=when,
        raw=json.dumps({"manual": True, "by": user.email}))
    _stamp_fill_odometer(ft, truck)
    s.add(ft); s.commit()
    _flag_fuel_odometers(s, truck.id); s.refresh(ft)
    print(f"POST /fuel/manual  truck={truck.label} gal={body.gallons} odo={ft.odometer} gps={ft.odometer_gps} flag={ft.odometer_flag} by={user.email} -> id={ft.id}")
    return {"ok": True, "gallons": ft.gallons, "truck": truck.label,
            "odometer": ft.odometer, "odometer_gps": ft.odometer_gps, "odometer_flag": ft.odometer_flag,
            "occurred_at": when.isoformat()}


class FuelAddIn(BaseModel):
    truck_label: str               # truck to log the fill against (from the dropdown)
    gallons: float
    odometer: Optional[float] = None
    occurred_at: Optional[str] = None   # 'YYYY-MM-DD' or ISO; defaults to now


@app.post("/fuel")
def add_fuel_fill(body: FuelAddIn, _: User = Depends(require_staff),
                  s: Session = Depends(get_session)):
    """Staff add a fuel fill by hand from the office (e.g. fuel pumped overnight
    when the meter/PC was off). Pick the truck by label; gallons required; optional
    odometer and date. Flagged manual in `raw`. Distinct from the device's
    POST /api/fuel/fill and the driver's POST /fuel/manual."""
    lbl = (body.truck_label or "").strip()
    if not lbl:
        raise HTTPException(422, "Pick a truck")
    if body.gallons is None or body.gallons <= 0:
        raise HTTPException(422, "Enter the gallons")
    truck = s.exec(select(Truck).where(Truck.label == lbl)).first()
    if not truck:
        targets = veh_keys(lbl)
        for t in s.exec(select(Truck)).all():
            if (veh_keys(t.label) | veh_keys(t.fluidsecure_vehicle_id)) & targets:
                truck = t
                break
    if not truck:
        raise HTTPException(404, f"No truck '{lbl}'")
    # The fill's date (occurred_at) may be backdated; the dedup key uses the real
    # creation instant so two same-day manual fills never collide on external_id.
    created = datetime.utcnow()
    when = created
    if body.occurred_at:
        oc = body.occurred_at.strip()
        try:
            when = datetime.fromisoformat(oc if "T" in oc else f"{oc}T12:00:00")
        except ValueError:
            pass
    ft = FuelTransaction(
        external_id=f"manual:{truck.id}:{created.isoformat()}", truck_id=truck.id,
        vehicle_no=truck.label, gallons=body.gallons, fuel_type="Diesel",
        odometer=(body.odometer if (body.odometer and body.odometer > 0) else None),
        occurred_at=when, raw=json.dumps({"manual": True, "staff": True}))
    if when >= datetime.utcnow() - timedelta(hours=1):
        _stamp_fill_odometer(ft, truck)     # logged for "now": the GPS odometer applies; a back-dated fill has no snapshot
    s.add(ft); s.commit()
    _flag_fuel_odometers(s, truck.id); s.refresh(ft)
    print(f"POST /fuel  staff add truck={truck.label} gal={body.gallons} when={when.date()} -> id={ft.id}")
    return {"ok": True, "id": ft.id, "truck": truck.label, "gallons": ft.gallons}


@app.get("/fuel")
def fuel_summary(frm: str = Query(""), to: str = Query(""),
                 _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Per-truck fuel usage rolled up from on-truck fuel-meter fills (staff only),
    with cost (gallons × the $/gal in the price sheet) and per-yard efficiency
    (gallons and fuel-$ per delivered yard). `unmatched` collects fills for vehicle
    numbers no truck is mapped to yet — map that number on the truck to pull them in.

    Optional frm/to (yyyy-mm-dd) restrict the rollup to fills in that date window —
    used by the Costs screen so fuel matches the same date range as the orders."""
    sheet = pricing.load_sheet()
    trucks = s.exec(select(Truck)).all()
    txns = s.exec(select(FuelTransaction)).all()
    yards_by_truck = _yards_by_truck(s)
    by_truck: dict = {}
    products: dict = {}   # product name -> its current $/gal, for the price editor
    unmatched = {"gallons": 0.0, "cost": 0.0, "fills": 0, "vehicles": set(), "list": []}

    def _in_window(t) -> bool:
        if not (frm or to):
            return True
        d = t.occurred_at.date().isoformat() if t.occurred_at else ""
        if not d:
            return False               # no date → can't place it in a window
        if frm and d < frm:
            return False
        if to and d > to:
            return False
        return True

    for t in txns:
        if not _in_window(t):
            continue
        gal = t.gallons or 0.0
        cost = gal * pricing.fuel_price_for(sheet, t.fuel_type)
        if t.fuel_type:
            products.setdefault(t.fuel_type, pricing.fuel_price_for(sheet, t.fuel_type))
        if t.truck_id is None:
            unmatched["gallons"] += gal
            unmatched["cost"] += cost
            unmatched["fills"] += 1
            if t.vehicle_no:
                unmatched["vehicles"].add(t.vehicle_no)
            unmatched["list"].append({"id": t.id, "vehicle_no": t.vehicle_no, "gallons": t.gallons,
                                      "when": t.occurred_at, "driver": t.driver,
                                      "odometer": t.odometer, "fuel_type": t.fuel_type})
            continue
        agg = by_truck.setdefault(t.truck_id, {"gallons": 0.0, "cost": 0.0, "fills": 0,
                                               "last_fill": None, "last_odometer": None})
        agg["gallons"] += gal
        agg["cost"] += cost
        agg["fills"] += 1
        if t.occurred_at and (agg["last_fill"] is None or t.occurred_at > agg["last_fill"]):
            agg["last_fill"] = t.occurred_at
            agg["last_odometer"] = t.odometer
    rows = []
    fleet = {"gallons": 0.0, "cost": 0.0, "yards": 0.0}
    for t in trucks:
        a = by_truck.get(t.id, {"gallons": 0.0, "cost": 0.0, "fills": 0,
                                "last_fill": None, "last_odometer": None})
        yd = yards_by_truck.get(t.id, 0.0)
        fleet["gallons"] += a["gallons"]
        fleet["cost"] += a["cost"]
        fleet["yards"] += yd
        rows.append({
            "label": t.label, "fuel_vehicle": t.fluidsecure_vehicle_id,
            "gps_odometer": _truck_gps_odometer(t),
            "gallons": round(a["gallons"], 1), "cost": round(a["cost"], 2),
            "fills": a["fills"], "last_fill": a["last_fill"], "last_odometer": a["last_odometer"],
            "yards": round(yd, 1),
            "gal_per_yd": round(a["gallons"] / yd, 2) if yd else None,
            "cost_per_yd": round(a["cost"] / yd, 2) if yd else None,
        })
    rows.sort(key=lambda r: r["gallons"], reverse=True)
    # Fills whose typed odometer doesn't add up (all time, newest first) so the
    # office can fix them — a bad reading distorts miles-per-gallon twice over.
    tlabel = {t.id: t.label for t in trucks}
    flagged = []
    for f in txns:
        if f.odometer_flag and f.truck_id:
            prev = _prev_fill_odometer(s, f.truck_id, f.occurred_at or f.created_at, exclude_id=f.id)
            flagged.append({"id": f.id, "truck": tlabel.get(f.truck_id, "?"), "when": f.occurred_at,
                            "driver": f.driver, "gallons": f.gallons, "odometer": f.odometer,
                            "odometer_gps": f.odometer_gps, "prev_odometer": prev, "flag": f.odometer_flag})
    flagged.sort(key=lambda r: r["when"] or datetime.min, reverse=True)
    return {
        "trucks": rows,
        "flagged": flagged,
        "fleet": {
            "gallons": round(fleet["gallons"], 1), "cost": round(fleet["cost"], 2),
            "yards": round(fleet["yards"], 1),
            "gal_per_yd": round(fleet["gallons"] / fleet["yards"], 2) if fleet["yards"] else None,
            "cost_per_yd": round(fleet["cost"] / fleet["yards"], 2) if fleet["yards"] else None,
        },
        "unmatched": {"gallons": round(unmatched["gallons"], 1), "cost": round(unmatched["cost"], 2),
                      "fills": unmatched["fills"], "vehicles": sorted(unmatched["vehicles"]),
                      "list": sorted(unmatched["list"],
                                     key=lambda f: f["when"] or datetime.min, reverse=True)},
        "products": [{"product": p, "price": pr} for p, pr in sorted(products.items())],
        "fuel_price_default": pricing.fuel_price_for(sheet, "Diesel"),
        "window": {"frm": frm or None, "to": to or None},
        "live": config.USE_FLUIDSECURE,
    }


class FuelPricesIn(BaseModel):
    """Body for saving fuel $/gal — a default plus optional per-product rates.
    `fuel_prices` is optional: omit it to update only the default $/gal and leave
    any per-product overrides untouched (what the Costs screen's price box does)."""
    fuel_price_default: float = 0.0
    fuel_prices: Optional[list] = None   # [{"product": "Diesel", "price": 3.85}]


@app.put("/fuel/prices")
def put_fuel_prices(body: FuelPricesIn, _: User = Depends(require_staff)):
    """Save fuel $/gal rates into the price sheet (staff). Other sheet fields are
    preserved (see pricing.save_sheet). When fuel_prices is omitted, only the
    default $/gal changes."""
    sheet = pricing.load_sheet()
    sheet["fuel_price_default"] = body.fuel_price_default
    if body.fuel_prices is not None:
        sheet["fuel_prices"] = body.fuel_prices
    pricing.save_sheet(sheet)
    return {"ok": True, "fuel_price_default": body.fuel_price_default}


@app.post("/fuel/import")
async def import_fuel(file: UploadFile = File(...), _: User = Depends(require_staff)):
    """Import a FluidSecure transaction export (CSV) — the no-API-token path.

    Staff export the transactions from the FluidSecure portal and upload the CSV
    here; rows are de-duped on the FluidSecure transaction id and attached to the
    truck whose `fluidsecure_vehicle_id` matches the Vehicle Number, exactly like
    the live poller. Re-uploading the same file is safe (already-seen rows skip).
    Returns how many rows were read and how many were newly stored."""
    raw = await file.read()
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(413, "That file is too large (10 MB max).")
    name = (file.filename or "").lower()
    ctype = (file.content_type or "").lower()
    looks_csv = (name.endswith((".csv", ".txt", ".tsv"))
                 or ctype.startswith("text/")
                 or "csv" in ctype or "excel" in ctype)
    if not looks_csv:
        raise HTTPException(422, "Upload the FluidSecure export as a CSV file "
                                 "(in the portal choose File Type = CSV).")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1", errors="replace")
    result = ingest_fuel_csv(text)
    if result["rows"] == 0:
        raise HTTPException(422, "No transaction rows found in that file — make sure "
                                 "it's the FluidSecure transaction export with a header row.")
    return {"ok": True, **result}


@app.get("/trucks/{label}/fuel")
def truck_fuel(label: str, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """The fuel fills for one truck, newest first (staff only)."""
    truck = s.exec(select(Truck).where(Truck.label == label)).first()
    if not truck:
        raise HTTPException(404, f"No truck named '{label}'")
    txns = s.exec(select(FuelTransaction).where(FuelTransaction.truck_id == truck.id)).all()
    txns.sort(key=lambda t: t.occurred_at or datetime.min, reverse=True)
    return {
        "label": truck.label,
        "fuel_vehicle": truck.fluidsecure_vehicle_id,
        "fills": [
            {"id": t.id, "when": t.occurred_at, "gallons": t.gallons, "fuel_type": t.fuel_type,
             "odometer": t.odometer, "odometer_gps": t.odometer_gps, "odometer_flag": t.odometer_flag,
             "driver": t.driver, "pin": t.pin, "vehicle_no": t.vehicle_no}
            for t in txns
        ],
        "gps_odometer": _truck_gps_odometer(truck),
    }


class FuelFillEditIn(BaseModel):
    """Staff correction to one fuel fill. Every field is optional — omit a field to
    leave it unchanged. `truck_label` reassigns the fill to a different truck;
    pass "" to move it back to Unmatched."""
    truck_label: Optional[str] = None   # None = leave as-is; "" = unmatch; else assign to that truck
    gallons: Optional[float] = None
    odometer: Optional[float] = None


@app.patch("/fuel/{fill_id}")
def edit_fuel_fill(fill_id: int, body: FuelFillEditIn, _: User = Depends(require_staff),
                   s: Session = Depends(get_session)):
    """Edit one fuel fill (staff): reassign it to the right truck (e.g. a driver
    claimed the pump fill on the wrong truck), or correct the gallons/odometer.
    Pass truck_label="" to send it back to Unmatched."""
    ft = s.get(FuelTransaction, fill_id)
    if not ft:
        raise HTTPException(404, "No such fuel fill")
    if body.truck_label is not None:
        lbl = body.truck_label.strip()
        if lbl == "":
            ft.truck_id = None          # back to Unmatched
        else:
            # exact label first, then tolerant number match (RTS prefix/spacing)
            truck = s.exec(select(Truck).where(Truck.label == lbl)).first()
            if not truck:
                targets = veh_keys(lbl)
                for t in s.exec(select(Truck)).all():
                    if (veh_keys(t.label) | veh_keys(t.fluidsecure_vehicle_id)) & targets:
                        truck = t
                        break
            if not truck:
                raise HTTPException(404, f"No truck '{lbl}'")
            ft.truck_id = truck.id
            ft.vehicle_no = truck.label or ft.vehicle_no
    if body.gallons is not None:
        ft.gallons = body.gallons
    if body.odometer is not None:
        ft.odometer = body.odometer
    if not ft.truck_id:
        ft.odometer_flag = None
    s.add(ft); s.commit()
    if ft.truck_id:
        _flag_fuel_odometers(s, ft.truck_id)     # re-check this fill and the ones around it
    s.refresh(ft)
    print(f"PATCH /fuel/{fill_id}  -> truck_id={ft.truck_id} gal={ft.gallons} odo={ft.odometer} flag={ft.odometer_flag}")
    return {"ok": True, "id": ft.id, "truck_id": ft.truck_id,
            "gallons": ft.gallons, "odometer": ft.odometer, "odometer_flag": ft.odometer_flag}


@app.delete("/fuel/{fill_id}")
def delete_fuel_fill(fill_id: int, _: User = Depends(require_staff),
                     s: Session = Depends(get_session)):
    """Delete one fuel fill by id (staff) — e.g. a duplicate or a fill logged in
    error. Idempotent: returns ok even if it was already gone."""
    ft = s.get(FuelTransaction, fill_id)
    if ft:
        s.delete(ft); s.commit()
        print(f"DELETE /fuel/{fill_id}  removed (truck_id={ft.truck_id} gal={ft.gallons})")
    return {"ok": True, "deleted": fill_id}


# Keep billing fresh without depending on the background loop: opening billing
# kicks off a QuickBooks sync in the background, at most once every few minutes.
_LAST_AUTO_SYNC = {"t": 0.0}
_AUTO_SYNC_EVERY = 180   # seconds


def _maybe_auto_sync(background: BackgroundTasks):
    if config.USE_MOCK_QBO:
        return
    now = time.monotonic()
    if now - _LAST_AUTO_SYNC["t"] >= _AUTO_SYNC_EVERY:
        _LAST_AUTO_SYNC["t"] = now
        background.add_task(sync_ar_from_quickbooks)


@app.get("/billing/{customer_id}")
def billing(customer_id: int, background: BackgroundTasks,
            user: User = Depends(get_current_user)):
    """Customer balance + invoices — the data behind the app's Account screen.
    A customer may only view their own account; staff may view anyone's."""
    if user.role == "worker":
        raise HTTPException(403, "Financial access is restricted to approved staff")
    if user.role == "customer" and customer_id != user.customer_id:
        raise HTTPException(403, "Not your account")
    _maybe_auto_sync(background)
    data = get_billing_for_customer(customer_id)
    if not data:
        raise HTTPException(404, "Customer not found")
    return data


@app.get("/billing/{customer_id}/invoices/{invoice_number}/pay-link")
def invoice_pay_link(
    customer_id: int,
    invoice_number: str,
    user: User = Depends(get_current_user),
):
    """Get a customer-facing QuickBooks payment link for one of this customer's
    invoices — what the app's "Make a payment" button opens.

    Same ownership rule as billing: a customer may only pay their own invoices;
    staff may pull a link for anyone. Returns 409 (with a plain-language reason)
    when no link is available — already paid, demo mode, or online payment not
    enabled on the invoice in QuickBooks."""
    if user.role == "worker":
        raise HTTPException(403, "Financial access is restricted to approved staff")
    if user.role == "customer" and customer_id != user.customer_id:
        raise HTTPException(403, "Not your account")
    result = get_invoice_pay_link(customer_id, invoice_number)
    if not result.get("ok"):
        reason = result.get("reason", "No payment link available.")
        # "not found" → 404; everything else is a state/config issue → 409.
        code = 404 if "not found" in reason.lower() else 409
        raise HTTPException(code, reason)
    return result


@app.post("/billing/invoices/{number}/paid")
def mark_invoice_paid(number: str, user: User = Depends(require_finance),
                      s: Session = Depends(get_session)):
    """Staff mark an invoice paid in the app (dispatch board), so it drops out of the
    customer's owed balance. Stored as an override in its own table so the next
    QuickBooks A/R sync can't wipe it. App-only — does NOT record a payment in
    QuickBooks; reconcile the actual payment there separately. Idempotent."""
    num = (number or "").strip()
    if not num:
        raise HTTPException(422, "Missing invoice number")
    existing = s.exec(select(InvoicePaidOverride).where(InvoicePaidOverride.number == num)).first()
    if not existing:
        s.add(InvoicePaidOverride(number=num, by=user.email)); s.commit()
        print(f"POST /billing/invoices/{num}/paid  marked paid by {user.email}")
    return {"ok": True, "number": num, "paid": True}


@app.delete("/billing/invoices/{number}/paid")
def unmark_invoice_paid(number: str, _: User = Depends(require_finance),
                        s: Session = Depends(get_session)):
    """Undo a staff "mark paid" override — the invoice returns to its QuickBooks
    status and back into the owed balance. Idempotent."""
    num = (number or "").strip()
    existing = s.exec(select(InvoicePaidOverride).where(InvoicePaidOverride.number == num)).first()
    if existing:
        s.delete(existing); s.commit()
        print(f"DELETE /billing/invoices/{num}/paid  override removed")
    return {"ok": True, "number": num, "paid": False}


@app.post("/billing/sync")
def sync_billing(_: User = Depends(require_finance)):
    """Pull the latest A/R from QuickBooks into the local invoice table (staff only).

    Runs the same job as the background loop, on demand. No-ops with a reason if
    QuickBooks isn't configured yet (mock mode), so it's always safe to call.
    """
    return sync_ar_from_quickbooks()


@app.post("/import/customers")
def import_customers(_: User = Depends(require_finance)):
    """Import the QuickBooks customer roster into the local Customer table (staff only).

    Run this once (then as needed) so the A/R sync can match invoices to customers
    by their QuickBooks Id. No-ops with a reason in mock mode. Upserts by qbo_id,
    so it's safe to re-run.
    """
    return import_customers_from_quickbooks()


# ── Customer logins (staff only) ─────────────────────────────────────────────
# Lets the office create/reset the login a customer uses to see their own
# orders & billing — without any server shell access.
@app.get("/customers")
def list_customers(background: BackgroundTasks, user: User = Depends(require_sales),
                   s: Session = Depends(get_session)):
    """All customers. Full staff get account info (login, contact, terms, COD) for
    the Customers panel. Sales get id, name and contact — enough for the New Order
    picker and a phone call, without account/financial details."""
    if user.role == "staff":
        _maybe_auto_sync(background)
    customers = s.exec(select(Customer).order_by(Customer.name)).all()
    if user.role != "staff":
        return [{"id": c.id, "name": c.name, "contact": c.contact, "email": c.email, "cod": c.cod} for c in customers]
    logins = {
        u.customer_id: u.email
        for u in s.exec(select(User).where(User.role == "customer")).all()
        if u.customer_id is not None
    }
    # The customer's flat $/yd set price (the price-sheet override that applies to
    # ANY mix for them), so the Customers panel can show/edit it.
    sheet = pricing.load_sheet()
    set_price = {}
    for ov in sheet.get("overrides", []):
        if not (ov.get("mix") or "").strip():            # blank mix = all mixes
            set_price[pricing._norm(ov.get("customer"))] = pricing._num(ov.get("price"))
    return [
        {"id": c.id, "name": c.name, "acct_no": c.acct_no, "terms": c.terms,
         "contact": c.contact, "email": c.email, "login_email": logins.get(c.id), "cod": c.cod,
         "set_price": set_price.get(pricing._norm(c.name))}
        for c in customers
    ]


class CustomerIn(BaseModel):
    """Body for adding a customer who isn't in QuickBooks yet."""
    name: str
    phone: str = ""
    email: str = ""
    add_to_quickbooks: bool = False   # also create them in QuickBooks (full staff only)


@app.post("/customers")
def create_customer(body: CustomerIn, user: User = Depends(require_sales),
                    s: Session = Depends(get_session)):
    """Add a customer from the dashboard (staff or sales), ready to order right away.

    Never makes a duplicate: a name already on the dashboard returns that customer
    (existed=True), and one already in QuickBooks is linked to it. The dashboard
    customer is saved first, so a QuickBooks problem can't hold up an order; it
    comes back as `warning`. Unlinked customers are matched by name on later syncs."""
    name = " ".join(body.name.split())
    phone, email = body.phone.strip(), body.email.strip().lower()
    if not name_key(name):
        raise HTTPException(422, "Enter the customer's name")
    if len(name) > 100 or ":" in name:
        raise HTTPException(422, "The name must be under 100 characters, with no colon")
    if email and not re.fullmatch(r"[^@\s,]+@[^@\s,]+\.[^@\s,]+", email):
        raise HTTPException(422, "That email doesn't look right")

    def reply(c: Customer, existed: bool, quickbooks: str, warning: str | None = None) -> dict:
        return {"id": c.id, "name": c.name, "contact": c.contact, "email": c.email, "cod": c.cod,
                "existed": existed, "quickbooks": quickbooks, "warning": warning}

    key = name_key(name)
    for c in s.exec(select(Customer)).all():
        if name_key(c.name) == key:
            return reply(c, True, "linked" if c.qbo_id else "none")

    c = Customer(name=name, acct_no="", terms="Net 10", contact=phone, email=email or None)
    s.add(c); s.commit(); s.refresh(c)
    c.acct_no = f"AB-{c.id}"
    s.add(c); s.commit(); s.refresh(c)
    print(f"POST /customers  {user.email} added {name}")
    if config.USE_MOCK_QBO:
        return reply(c, False, "none", "QuickBooks isn't connected." if body.add_to_quickbooks else None)

    status, warning, qbo_id = "none", None, None
    try:
        found = find_customer_by_name(name)
        if found:
            status, qbo_id = "linked", str(found["Id"])
        elif body.add_to_quickbooks and user.role == "staff":
            res = create_qbo_customer(name, phone, email)
            if res["ok"]:
                status, qbo_id = "created", res["qbo_id"]
            else:
                warning = res["reason"]
    except Exception as e:   # network/token trouble: the customer is saved either way
        print("QuickBooks customer add failed:", e)
        warning = "Couldn't reach QuickBooks. Check there before adding them by hand."
    if qbo_id:
        s.refresh(c)         # a background sync may have linked it meanwhile
        taken = s.exec(select(Customer).where(Customer.qbo_id == qbo_id, Customer.id != c.id)).first()
        if taken:            # already here under a different display name; use that one
            s.delete(c); s.commit()
            return reply(taken, True, "linked")
        c.qbo_id, c.acct_no = qbo_id, f"QB-{qbo_id}"
        s.add(c); s.commit(); s.refresh(c)
    return reply(c, False, status, warning)


@app.post("/customers/backfill-emails")
def backfill_emails(_: User = Depends(require_finance)):
    """Fill existing customers' email from QuickBooks (staff only). Safe to re-run;
    only updates rows already present, never re-adds removed customers."""
    return backfill_customer_emails()


@app.post("/staff")
def create_staff_login(body: StaffLoginIn, _: User = Depends(require_finance),
                       s: Session = Depends(get_session)):
    """Create or update a login (full staff only).

    Roles (all created here):
      • 'staff'    = the dispatch operator — full board + all companies + billing.
      • 'sales'    = a salesperson — every customer's orders + the price list, places orders.
      • 'customer' = a company ADMIN — tied to ONE company (customer_id, REQUIRED),
                     sees that company's orders + tracking + billing.
      • 'worker'   = a company field person — ONE company, orders + tracking, NO billing.

    For an EXISTING login, a blank password leaves the current one in place — so
    company/phone/project/role can be updated without resetting the password. A
    new login always requires a 6+ character password."""
    role = body.role if body.role in ("staff", "sales", "worker", "customer", "driver", "kiosk") else "worker"
    email = (body.email or "").strip().lower()
    pw = body.password or ""
    phone = (body.phone or "").strip() or None
    project = (body.project or "").strip() or None
    # A driver may sign in with a 4–6 digit PIN instead of email/password. Normalize
    # to digits; a blank PIN means "leave it unchanged" (on edit) or "no PIN" (on create).
    pin = "".join(ch for ch in (body.pin or "") if ch.isdigit()) if role == "driver" else ""
    if pin and not (4 <= len(pin) <= 6):
        raise HTTPException(422, "The PIN must be 4 to 6 digits")

    def _pin_taken(new_pin: str, exclude_id: int | None) -> bool:
        """A driver PIN must identify exactly one driver, so it can't clash with
        another driver's PIN (this user's own row is excluded on edit)."""
        other = s.exec(
            select(User).where(User.role == "driver").where(User.login_pin == new_pin)
        ).first()
        return bool(other and other.id != exclude_id)

    # Workers AND company admins (customer) MUST belong to a real company — that's
    # what scopes their view. Only the full operator (staff) has no company.
    # A 'driver' has no company; `company` instead holds their NAME (matches Order.driver).
    cust_id = None
    company = None
    if role in ("worker", "customer"):
        cust = s.get(Customer, body.customer_id) if body.customer_id else None
        if not cust:
            raise HTTPException(422, "Pick the company this person belongs to")
        cust_id = cust.id
        company = cust.name            # stored for easy display in the list
    elif role == "driver":
        company = (body.company or "").strip()    # the driver's name, used to match deliveries
        if not company:
            raise HTTPException(422, "Enter the driver's name (must match the name on their orders)")

    # A driver can be set up with just a name + PIN — no email to invent. Mint a
    # placeholder login handle + random password so the row is valid and unique;
    # the driver never uses them (they sign in with the PIN or the tap-to-login link).
    if role == "driver" and not email:
        if not pin:
            raise HTTPException(422, "Enter an email or a PIN so the driver can sign in")
        email = f"driver-{secrets.token_hex(3)}@texausrock.com"
        if not pw:
            pw = secrets.token_urlsafe(9)

    if not email:
        raise HTTPException(422, "Email is required")

    u = s.exec(select(User).where(User.email == email)).first()
    if u:
        if pw:                                   # only reset the password when one is supplied
            if len(pw) < 6:
                raise HTTPException(422, "Password must be at least 6 characters")
            u.password_hash = hash_password(pw)
        if pin:                                  # blank leaves the existing PIN in place
            if _pin_taken(pin, u.id):
                raise HTTPException(422, "That PIN is already used by another driver — pick a different one")
            u.login_pin = pin
        u.role = role
        u.customer_id = cust_id
        u.phone = phone
        u.company = company
        u.project = project
        s.add(u); s.commit()
        return {"ok": True, "action": "updated", "email": email, "role": role,
                "phone": phone, "customer_id": cust_id, "company": company,
                "project": project, "password_changed": bool(pw), "pin": u.login_pin}
    if len(pw) < 6:
        raise HTTPException(422, "A 6+ character password is required for a new login")
    if pin and _pin_taken(pin, None):
        raise HTTPException(422, "That PIN is already used by another driver — pick a different one")
    u = User(email=email, password_hash=hash_password(pw), role=role,
             customer_id=cust_id, phone=phone, company=company, project=project,
             login_pin=pin or None)
    s.add(u); s.commit()
    return {"ok": True, "action": "created", "email": email, "role": role,
            "phone": phone, "customer_id": cust_id, "company": company,
            "project": project, "password_changed": True, "pin": u.login_pin}


@app.get("/staff")
def list_staff(_: User = Depends(require_finance), s: Session = Depends(get_session)):
    """All logins — operators (staff), company admins (customer), and workers
    (full staff only). For company-scoped logins, `company` is their customer name."""
    out = []
    for u in s.exec(select(User).where(User.role.in_(("staff", "sales", "worker", "customer", "driver")))).all():
        company = u.company
        if u.customer_id and not company:   # customer logins made via the Customers tab have no stored company name
            c = s.get(Customer, u.customer_id)
            company = c.name if c else None
        out.append({"email": u.email, "role": u.role, "phone": u.phone,
                    "customer_id": u.customer_id, "company": company, "project": u.project,
                    "pin": u.login_pin if u.role == "driver" else None})
    return out


def _driver_names(s: Session) -> list[str]:
    """All assignable driver names, distinct (case-insensitive, first casing wins):
    the names of 'driver' logins (User.company) PLUS the name-only Driver roster."""
    seen, out = set(), []
    def add(nm):
        nm = (nm or "").strip()
        if nm and nm.lower() not in seen:
            seen.add(nm.lower()); out.append(nm)
    for u in s.exec(select(User).where(User.role == "driver")).all():
        add(u.company)
    for d in s.exec(select(Driver)).all():
        add(d.name)
    return sorted(out, key=str.lower)


@app.get("/drivers")
def list_drivers(_: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Driver names for the dispatch assignment dropdowns. Staff-accessible (dispatch
    needs it, not just finance). A driver appears here either by having a Driver login
    (Manage Staff) or as a name-only roster entry added via POST /drivers."""
    return _driver_names(s)


class DriverIn(BaseModel):
    name: str


@app.post("/drivers")
def add_driver(body: DriverIn, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Add a name-only driver (no login/email) to the roster — assignable on orders.
    Idempotent on name (case-insensitive); a name that already exists (roster OR a
    driver login) is a no-op. Returns the full merged driver-name list."""
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(422, "name is required")
    if name.lower() not in {n.lower() for n in _driver_names(s)}:
        s.add(Driver(name=name)); s.commit()
    return _driver_names(s)


@app.delete("/drivers/{name}")
def delete_driver(name: str, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Remove a name-only roster driver. Drivers WITH a login are removed via
    Manage Staff (DELETE /staff) instead — this only clears roster entries.
    Idempotent: ok even if the name wasn't on the roster."""
    target = (name or "").strip().lower()
    removed = 0
    for d in s.exec(select(Driver)).all():
        if (d.name or "").strip().lower() == target:
            s.delete(d); removed += 1
    if removed:
        s.commit()
    return {"ok": True, "removed": name, "count": removed}


# ── Batch plant: daily operator checklist ─────────────────────────────────────
class PlantChecklistIn(BaseModel):
    date: str = ""
    operator: str = ""
    ambient_temp: str = ""
    weather: str = ""
    items: dict = {}       # { itemKey: "ok" | "na" | "issue" }
    readings: dict = {}    # { readingKey: "value" }
    notes: str = ""


@app.post("/plant-checklist")
def submit_plant_checklist(body: PlantChecklistIn, user: User = Depends(require_staff),
                           s: Session = Depends(get_session)):
    """Save one day's completed plant checklist. Ticked items + readings are kept as
    a JSON blob; `issues` counts items the operator flagged so the office can spot a
    problem day at a glance. Each submission is its own record (supports >1 shift)."""
    date = (body.date or "").strip() or datetime.utcnow().strftime("%Y-%m-%d")
    operator = (body.operator or "").strip() or (user.company or user.email)
    issues = sum(1 for v in (body.items or {}).values() if v == "issue")
    payload = json.dumps({
        "ambient_temp": body.ambient_temp, "weather": body.weather,
        "items": body.items or {}, "readings": body.readings or {}, "notes": body.notes,
    })
    row = PlantChecklist(date=date, operator=operator, issues=issues, data=payload)
    s.add(row); s.commit(); s.refresh(row)
    print(f"POST /plant-checklist  {date} by {operator} — {issues} issue(s)")
    return {"id": row.id, "date": row.date, "operator": row.operator,
            "submitted_at": row.submitted_at.isoformat(), "issues": row.issues}


@app.get("/plant-checklist")
def list_plant_checklists(_: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Recent checklist submissions (newest first) — summary rows for the history list."""
    rows = s.exec(select(PlantChecklist).order_by(PlantChecklist.submitted_at.desc())).all()
    return [{"id": r.id, "date": r.date, "operator": r.operator,
             "submitted_at": r.submitted_at.isoformat(), "issues": r.issues}
            for r in rows[:90]]


@app.get("/plant-checklist/{cid}")
def get_plant_checklist(cid: int, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """One submission, with the full ticked items + readings for the read-only view."""
    r = s.get(PlantChecklist, cid)
    if not r:
        raise HTTPException(404, "Checklist not found")
    try:
        data = json.loads(r.data) if r.data else {}
    except ValueError:
        data = {}
    return {"id": r.id, "date": r.date, "operator": r.operator,
            "submitted_at": r.submitted_at.isoformat(), "issues": r.issues, **data}


@app.delete("/staff/{email}")
def delete_staff(email: str, user: User = Depends(require_finance), s: Session = Depends(get_session)):
    """Remove a login — operator, company admin, or worker (full staff only).
    Can't delete your own account."""
    target = (email or "").strip().lower()
    u = s.exec(select(User).where(User.email == target)).first()
    if not u or u.role not in ("staff", "sales", "worker", "customer", "driver"):
        raise HTTPException(404, "Login not found")
    if u.id == user.id:
        raise HTTPException(409, "You can't remove your own login")
    s.delete(u); s.commit()
    return {"ok": True, "removed": target}


@app.post("/customers/{customer_id}/cod")
def set_customer_cod(customer_id: int, body: CodIn,
                     _: User = Depends(require_finance), s: Session = Depends(get_session)):
    """Mark a customer COD (pay before delivery) on/off (staff only). New orders
    for a COD customer require prepayment before they can be dispatched."""
    c = s.get(Customer, customer_id)
    if not c:
        raise HTTPException(404, "Customer not found")
    c.cod = bool(body.cod)
    s.add(c); s.commit()
    return {"ok": True, "customer": c.name, "cod": c.cod}


class CustomerPriceIn(BaseModel):
    price: Optional[float] = None   # $/yd for all this customer's mixes; 0/None clears it


@app.put("/customers/{customer_id}/price")
def set_customer_price(customer_id: int, body: CustomerPriceIn,
                       _: User = Depends(require_finance), s: Session = Depends(get_session)):
    """Set (or clear) a customer's flat $/yd price — a price-sheet override that
    applies to ANY mix for them (staff). Writes the same `overrides` the Price
    Sheet edits, so pricing/billing pick it up everywhere. Send 0 or null to clear.
    Per-mix prices can still be set in the Price Sheet's Customer overrides."""
    c = s.get(Customer, customer_id)
    if not c:
        raise HTTPException(404, "Customer not found")
    price = pricing._num(body.price) if body.price is not None else 0.0
    sheet = pricing.load_sheet()
    cust_n = pricing._norm(c.name)
    # Keep every override EXCEPT this customer's blank-mix (all-mix) one — we replace it.
    overrides = [ov for ov in sheet.get("overrides", [])
                 if not (pricing._norm(ov.get("customer")) == cust_n and not (ov.get("mix") or "").strip())]
    if price > 0:
        overrides.append({"customer": c.name, "mix": "", "price": price})
    sheet["overrides"] = overrides
    pricing.save_sheet(sheet)
    print(f"PUT /customers/{customer_id}/price  {c.name} -> {'$%.2f/yd' % price if price > 0 else 'cleared'}")
    return {"ok": True, "customer": c.name, "set_price": price or None}


def _invoice_age_days(date_str: str) -> int | None:
    """Age in days of an invoice from its stored date string, or None if unparseable."""
    for fmt in ("%b %d, %Y", "%Y-%m-%d"):
        try:
            return (date.today() - datetime.strptime(date_str, fmt).date()).days
        except (ValueError, TypeError):
            continue
    return None


@app.post("/customers/cod-from-aging")
def cod_from_aging(days: int = 30, _: User = Depends(require_finance), s: Session = Depends(get_session)):
    """Flag every customer who has an unpaid invoice at least `days` days old as COD
    (staff only). Only sets COD on (never clears it), so manual flags are preserved
    and a customer doesn't flip off COD just because they paid — re-run any time."""
    aged: set[int] = set()
    for inv in s.exec(select(Invoice)).all():
        if inv.status == "paid":
            continue
        age = _invoice_age_days(inv.date)
        if age is not None and age >= days:
            aged.add(inv.customer_id)
    newly_flagged = []
    for cid in aged:
        c = s.get(Customer, cid)
        if c and not c.cod:
            c.cod = True
            s.add(c)
            newly_flagged.append(c.name)
    s.commit()
    return {"ok": True, "days": days, "aged_customers": len(aged),
            "newly_flagged": sorted(newly_flagged)}


@app.post("/customers/{customer_id}/login")
def set_customer_login(
    customer_id: int,
    body: CustomerLoginIn,
    _: User = Depends(require_finance),
    s: Session = Depends(get_session),
):
    """Create or reset a customer's login (staff only).

    Give it the email + password the customer will sign in with. If the customer
    already has a login, this updates that one (email + password); otherwise it
    creates one. The email must not already belong to a different login."""
    customer = s.get(Customer, customer_id)
    if not customer:
        raise HTTPException(404, "Customer not found")
    email = body.email.strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(422, "Enter a valid email address")
    if len(body.password) < 6:
        raise HTTPException(422, "Password must be at least 6 characters")
    # Persist an edited phone to the customer's contact (used for the invite text).
    phone = (body.phone or "").strip()
    if phone and phone != (customer.contact or ""):
        customer.contact = phone
        s.add(customer)

    # The email can't collide with a different user's login.
    clash = s.exec(select(User).where(User.email == email)).first()
    if clash and clash.customer_id != customer_id:
        raise HTTPException(409, "That email is already used by another login")

    user = s.exec(
        select(User).where(User.customer_id == customer_id).where(User.role == "customer")
    ).first()
    if user:
        user.email = email
        user.password_hash = hash_password(body.password)
        s.add(user)
        action = "reset"
    else:
        s.add(User(email=email, password_hash=hash_password(body.password),
                   role="customer", customer_id=customer_id))
        action = "created"
    s.commit()
    return {"ok": True, "action": action, "customer": customer.name, "email": email}


@app.delete("/customers/{customer_id}/login")
def remove_customer_login(
    customer_id: int,
    _: User = Depends(require_finance),
    s: Session = Depends(get_session),
):
    """Revoke a customer's login (staff only). They can no longer sign in; their
    orders/billing are untouched and a new login can be created later."""
    user = s.exec(
        select(User).where(User.customer_id == customer_id).where(User.role == "customer")
    ).first()
    if not user:
        raise HTTPException(404, "This customer has no login")
    s.delete(user)
    s.commit()
    return {"ok": True, "removed": True}


@app.get("/sms/enabled")
def sms_enabled(_: User = Depends(get_current_user)):
    """Whether the app can send texts itself (Twilio configured). The board uses
    this to choose between auto-send and opening the staff phone's messaging app."""
    return {"enabled": config.USE_TWILIO}


@app.post("/customers/{customer_id}/text-invite")
def text_invite(
    customer_id: int,
    body: TextInviteIn,
    _: User = Depends(require_finance),
    s: Session = Depends(get_session),
):
    """Send a customer their invite text via the texting service (staff only).

    Texts the customer's phone on file. Returns 503 if texting isn't set up yet
    (the board then falls back to the phone's messaging app), or 400 with the
    provider's reason if the send fails (e.g. no valid number, not yet
    registered)."""
    cust = s.get(Customer, customer_id)
    if not cust:
        raise HTTPException(404, "Customer not found")
    if not (body.message or "").strip():
        raise HTTPException(422, "Message is empty")
    result = send_sms(cust.contact, body.message)
    if not result.get("ok"):
        code = 503 if result.get("configured") is False else 400
        raise HTTPException(code, result.get("reason", "Could not send text"))
    return {"ok": True, "to": result["to"], "customer": cust.name}


@app.post("/staff/{email}/text-invite")
def staff_text_invite(
    email: str,
    body: TextInviteIn,
    _: User = Depends(require_finance),
    s: Session = Depends(get_session),
):
    """Text a worker/staffer their login invite (full staff only).

    Texts the phone on file for that office login. Returns 404 if there's no such
    login, 422 if they have no phone number on file, 503 if texting isn't set up
    yet (the board then falls back to the phone's messaging app), or 400 with the
    provider's reason if the send fails."""
    target = (email or "").strip().lower()
    u = s.exec(select(User).where(User.email == target)).first()
    if not u or u.role not in ("staff", "sales", "worker"):
        raise HTTPException(404, "Office login not found")
    if not (u.phone or "").strip():
        raise HTTPException(422, "No phone number on file for this login")
    if not (body.message or "").strip():
        raise HTTPException(422, "Message is empty")
    result = send_sms(u.phone, body.message)
    if not result.get("ok"):
        code = 503 if result.get("configured") is False else 400
        raise HTTPException(code, result.get("reason", "Could not send text"))
    return {"ok": True, "to": result["to"], "email": target}


# ── Dispatch — order control (staff only) ────────────────────────────────────
# These are the two things staff do from the dispatch board: move an order along
# its delivery stages, and put a truck on a job.
def _staff_order_or_404(ref: str, s: Session) -> Order:
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o:
        raise HTTPException(404, "Order not found")
    return o


@app.post("/orders/{ref}/status")
def set_order_status(
    ref: str,
    status: str,
    _: User = Depends(require_staff),
    s: Session = Depends(get_session),
):
    """Advance (or correct) an order's delivery stage from the dispatch board.

    Guards that keep the board honest:
      • `status` must be one of ORDER_STATUSES.
      • A load-carrying stage (batched/enroute/onsite) needs a truck assigned
        first — otherwise the map + progress bar would have nothing to follow.
    Setting a stage snaps `progress` to match (e.g. onsite => full bar); enroute
    is left alone so the live GPS feed keeps driving it.
    """
    if status not in ORDER_STATUSES:
        raise HTTPException(
            422, f"Unknown status '{status}'. Expected one of: {', '.join(ORDER_STATUSES)}"
        )
    o = _staff_order_or_404(ref, s)
    if status in _STATUSES_NEEDING_TRUCK and o.truck_id is None:
        raise HTTPException(409, f"Assign a truck before setting status to '{status}'")
    # COD: can't dispatch until paid. Re-check the invoice live in case they just paid.
    if status in _STATUSES_NEEDING_TRUCK and o.prepay_required and not o.prepaid:
        if o.prepay_invoice_id and cod_invoice_status(o.prepay_invoice_id).get("paid"):
            o.prepaid = True
        else:
            raise HTTPException(409, "Payment required before dispatch — this COD order is awaiting payment.")
    o.status = status
    if status in _STATUS_PROGRESS:
        o.progress = _STATUS_PROGRESS[status]
    # Standby clock: start when On site, stop when the truck leaves (returning/complete).
    if status == "onsite":
        stamp_onsite(o)
    elif status in ("returning", "complete"):
        stamp_departed(o)
    # Stamp the completion date the first time it's marked complete — drives the
    # cement/slag silo draw-down (usage counts orders completed since the count).
    if status == "complete" and not o.completed_at:
        o.completed_at = _business_today().isoformat()
    # Freeze the truck's on-site mixer water onto the order at completion (for the
    # ticket). Concrete temp is captured earlier, at the en-route/pouring transitions.
    if status == "complete":
        _capture_mixer_water(o, s)
        # Completing the pour completes every load still in flight (see helper).
        _complete_open_loads(o, s)
    _capture_transition_temp(o, status, s)
    # When dispatch confirms On site, LEARN where the truck is parked as this job's
    # location — replaces the inaccurate address geocode and is reused next time.
    if status == "onsite" and o.truck_id:
        truck = s.get(Truck, o.truck_id)
        if truck and truck.lat is not None:
            learn_site_location(o, truck)
            # Pin the return-trip anchor to where the truck ACTUALLY is right now —
            # not the address geocode — so the next GPS poll doesn't read a wrongly
            # geocoded site as "left the job" and flip the order to 'returning'.
            pin_job_location(o.id, truck)
    s.add(o); s.commit(); s.refresh(o)
    return _order_json(o, s)


def _auto_start_loading(o: Order, s: Session) -> bool:
    """Once a scheduled order has BOTH a truck and a driver it is being loaded —
    move it to 'batched' (Loading at yard) so the dispatcher doesn't have to, and
    so the GPS poller can take it to En route when the truck leaves the yard. A
    COD order still waiting on payment is left at scheduled (the same guard the
    status endpoint applies). Returns True when the status changed."""
    if o.status != "scheduled" or not o.truck_id or not (o.driver or "").strip():
        return False
    if o.prepay_required and not o.prepaid:
        if o.prepay_invoice_id and cod_invoice_status(o.prepay_invoice_id).get("paid"):
            o.prepaid = True
        else:
            return False
    o.status = "batched"
    o.progress = _STATUS_PROGRESS.get("batched", o.progress)
    _capture_transition_temp(o, "batched", s)
    print(f"{o.ref}: truck + driver assigned -> Loading at yard (auto)")
    return True


def _auto_start_load(ld: Load, s: Session) -> bool:
    """Same for one load of a pour: truck + driver on a scheduled load → batched."""
    if ld.status != "scheduled" or not ld.truck_id or not (ld.driver or "").strip():
        return False
    ld.status = "batched"
    return True


@app.post("/orders/{ref}/assign")
def assign_truck(
    ref: str,
    truck: str,
    _: User = Depends(require_staff),
    s: Session = Depends(get_session),
):
    """Put a truck on an order (or take it off).

    Pass the truck's label, e.g. `?truck=Truck 14`. Pass an empty value (or "—")
    to unassign — but you can't unassign while the order is in a stage that needs
    a truck; move it back to 'scheduled' first.
    """
    o = _staff_order_or_404(ref, s)
    label = truck.strip()
    if label in ("", "—", "-"):
        if o.status in _STATUSES_NEEDING_TRUCK:
            raise HTTPException(
                409, f"Can't unassign while status is '{o.status}'; set it to 'scheduled' first"
            )
        o.truck_id = None
    else:
        t = _concrete_truck_or_409(label, s)
        o.truck_id = t.id
        _auto_start_loading(o, s)   # truck + driver both set → Loading at yard
    s.add(o); s.commit(); s.refresh(o)
    return _order_json(o, s)


@app.post("/orders/{ref}/driver")
def assign_driver(ref: str, driver: str = "", _: User = Depends(require_staff),
                  s: Session = Depends(get_session)):
    """Set (or clear) the driver on an order. Pass `?driver=Rodney`, or empty/"—" to
    clear. With a truck already on a scheduled order, setting the driver moves it to
    Loading at yard automatically."""
    o = _staff_order_or_404(ref, s)
    name = driver.strip()
    o.driver = None if name in ("", "—", "-") else name
    if o.driver:
        _auto_start_loading(o, s)
    s.add(o); s.commit(); s.refresh(o)
    return _order_json(o, s)


@app.post("/orders/{ref}/plus-load")
def request_plus_load(
    ref: str,
    note: str = "",
    user: User = Depends(get_current_user),
    s: Session = Depends(get_session),
):
    """Customer tapped 'Request plus load' — store it for the office to action."""
    o = s.exec(select(Order).where(Order.ref == ref)).first()
    if not o or (user.role == "customer" and o.customer_id != user.customer_id):
        raise HTTPException(404, "Order not found")
    req = PlusLoadRequest(order_id=o.id, note=note)
    s.add(req); s.commit(); s.refresh(req)
    return {"ok": True, "request_id": req.id, "message": "Sent to Aussieblock dispatch"}


@app.get("/dispatch/plus-loads")
def list_plus_loads(
    _: User = Depends(require_staff),
    s: Session = Depends(get_session),
):
    """Office/dispatch view: incoming customer requests (the feed-back-to-office).
    Each row is enriched with the order + customer details staff need to act."""
    rows = s.exec(
        select(PlusLoadRequest)
        .where(PlusLoadRequest.handled == False)  # noqa: E712
        .order_by(PlusLoadRequest.created_at)
    ).all()
    out = []
    for r in rows:
        o = s.get(Order, r.order_id)
        customer = s.get(Customer, o.customer_id) if o and o.customer_id else None
        out.append({
            "id": r.id,
            "order_id": r.order_id,
            "order_ref": o.ref if o else None,
            "customer": customer.name if customer else None,
            "site": o.site if o else None,
            "time": o.time if o else None,
            "note": r.note,
            "at": r.created_at,
        })
    return out


@app.post("/dispatch/plus-loads/{request_id}/handle")
def handle_plus_load(
    request_id: int,
    _: User = Depends(require_staff),
    s: Session = Depends(get_session),
):
    """Staff marks a plus-load request as handled — it drops off the queue."""
    req = s.get(PlusLoadRequest, request_id)
    if not req:
        raise HTTPException(404, "Request not found")
    req.handled = True
    s.add(req)
    s.commit()
    return {"ok": True, "id": request_id, "handled": True}


@app.post("/import/moby-mix")
def import_moby_mix(
    path: str = "sample_data/moby_mix_sample.csv",
    _: User = Depends(require_staff),
):
    """Import a Moby Mix CSV export. Defaults to the bundled sample file. Staff only."""
    return import_orders_from_csv(path)


# ── Employee time clock ──────────────────────────────────────────────────────
# Batch-plant operators + yard crew punch a shared plant tablet (kiosk) with a
# short PIN. Every punch is GPS-gated to the yard geofence (config.TIMECLOCK_
# GEOFENCE_M around PLANT_LAT/LNG) so no one can clock in off-site. At clock-out
# the kiosk asks (English/Spanish) whether they took a 30- or 60-min lunch, or
# worked through — recorded on the shift and used in the hours math. The office
# (finance) manages employees and reviews/edits timesheets.

def _iso(dt) -> Optional[str]:
    """Naive UTC datetime → ISO string marked UTC ('Z'), so the browser converts it
    to the office's local time (Central) instead of reading it as local."""
    return (dt.isoformat() + "Z") if dt else None


def _employee_json(e: Employee) -> dict:
    return {"id": e.id, "name": e.name, "pin": e.pin, "kind": e.kind, "active": e.active}


def _entry_hours(en: TimeEntry) -> Optional[float]:
    """Paid hours for a closed shift = (out - in) - lunch, else None (still open)."""
    if not en.clock_out or not en.clock_in:
        return None
    secs = (en.clock_out - en.clock_in).total_seconds() - (en.lunch_minutes or 0) * 60
    return round(max(0.0, secs) / 3600.0, 2)


def _entry_json(en: TimeEntry, s: Session) -> dict:
    emp = s.get(Employee, en.employee_id)
    return {
        "id": en.id,
        "employee_id": en.employee_id,
        "employee": emp.name if emp else "-",
        "kind": emp.kind if emp else None,
        "clock_in": _iso(en.clock_in),
        "clock_out": _iso(en.clock_out),
        "lunch_minutes": en.lunch_minutes,
        "end_of_day": en.end_of_day,
        # Worked through = they said they were leaving for the day AND took no lunch.
        # A mid-day clock-out (end_of_day False) with 0 lunch is NOT "worked through".
        "worked_through_lunch": (en.clock_out is not None and bool(en.end_of_day) and (en.lunch_minutes or 0) == 0),
        "open": en.clock_out is None,
        "hours": _entry_hours(en),
        "in_lat": en.in_lat, "in_lng": en.in_lng,
        "out_lat": en.out_lat, "out_lng": en.out_lng,
        "source": en.source, "note": en.note, "edited_by": en.edited_by,
    }


def _open_entry(s: Session, employee_id: int):
    """The employee's currently-open (not clocked-out) shift, if any."""
    return s.exec(
        select(TimeEntry).where(TimeEntry.employee_id == employee_id, TimeEntry.clock_out == None)  # noqa: E711
        .order_by(TimeEntry.clock_in.desc())
    ).first()


def _within_yard(lat, lng):
    """(inside, distance_m) - is this GPS fix within the yard time-clock geofence?"""
    if lat is None or lng is None:
        return (False, None)
    d = _haversine_m(float(lat), float(lng), config.PLANT_LAT, config.PLANT_LNG)
    return (d <= config.TIMECLOCK_GEOFENCE_M, round(d))


class EmployeeIn(BaseModel):
    name: str
    pin: str
    kind: str = "yard"                 # "plant" | "yard"
    active: bool = True


@app.get("/employees")
def list_employees(_: User = Depends(require_finance), s: Session = Depends(get_session)):
    """All time-clock employees + whether each is currently clocked in (finance)."""
    emps = s.exec(select(Employee).order_by(Employee.active.desc(), Employee.name)).all()
    out = []
    for e in emps:
        oe = _open_entry(s, e.id)
        j = _employee_json(e)
        j["clocked_in"] = oe is not None
        j["since"] = _iso(oe.clock_in) if oe else None
        # How many shifts on record — drives whether they can be permanently deleted
        # (0 hours = safe to remove) vs only deactivated (keep the timesheet history).
        j["entry_count"] = len(s.exec(select(TimeEntry.id).where(TimeEntry.employee_id == e.id)).all())
        out.append(j)
    return out


@app.post("/employees")
def upsert_employee(body: EmployeeIn, _: User = Depends(require_finance), s: Session = Depends(get_session)):
    """Create or update an employee. PIN must be unique among ACTIVE employees so a
    PIN identifies exactly one person at the kiosk. Matches an existing employee by
    exact name (case-insensitive) to edit them; otherwise creates a new one."""
    pin = (body.pin or "").strip()
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(422, "Name is required")
    if not (pin.isdigit() and 3 <= len(pin) <= 8):
        raise HTTPException(422, "PIN must be 3-8 digits")
    if (body.kind or "yard") not in ("plant", "yard"):
        raise HTTPException(422, "kind must be 'plant' or 'yard'")
    existing = next((e for e in s.exec(select(Employee)).all()
                     if e.name.strip().lower() == name.lower()), None)
    # PIN collision with a DIFFERENT active employee?
    clash = next((e for e in s.exec(select(Employee).where(Employee.pin == pin, Employee.active == True)).all()  # noqa: E712
                  if not existing or e.id != existing.id), None)
    if clash and body.active:
        raise HTTPException(409, f"PIN {pin} is already used by {clash.name}")
    if existing:
        existing.name = name
        existing.pin = pin
        existing.kind = body.kind or "yard"
        existing.active = body.active
        s.add(existing)
        s.commit()
        s.refresh(existing)
        return _employee_json(existing)
    e = Employee(name=name, pin=pin, kind=body.kind or "yard", active=body.active)
    s.add(e)
    s.commit()
    s.refresh(e)
    return _employee_json(e)


@app.delete("/employees/{emp_id}")
def delete_employee(emp_id: int, hard: bool = False, _: User = Depends(require_finance), s: Session = Depends(get_session)):
    """Remove an employee. Default = DEACTIVATE (kept for timesheet history, hidden
    from the kiosk). hard=true = PERMANENTLY delete the row, but only when they have
    NO recorded shifts — someone with hours can't be deleted (would lose payroll
    history); deactivate them instead."""
    e = s.get(Employee, emp_id)
    if not e:
        raise HTTPException(404, "Employee not found")
    if hard:
        n = len(s.exec(select(TimeEntry.id).where(TimeEntry.employee_id == emp_id)).all())
        if n > 0:
            raise HTTPException(409, f"{e.name} has {n} recorded shift{'s' if n != 1 else ''} — deactivate instead to keep the timesheet history.")
        s.delete(e)
        s.commit()
        return {"ok": True, "id": emp_id, "deleted": True}
    e.active = False
    s.add(e)
    s.commit()
    return {"ok": True, "id": emp_id, "active": False}


class PunchIn(BaseModel):
    pin: str
    lat: Optional[float] = None
    lng: Optional[float] = None
    lunch_minutes: Optional[int] = None   # supplied on the SECOND clock-out call (minutes to deduct; 0=none)
    end_of_day: Optional[bool] = None     # clock-out: True=leaving for the day, False=stepping out


@app.post("/timeclock/punch")
def timeclock_punch(body: PunchIn, _: User = Depends(require_timeclock), s: Session = Depends(get_session)):
    """Kiosk punch. Toggles clock-in <-> clock-out for the employee whose PIN this is,
    but ONLY when the tablet's GPS is inside the yard geofence. Clock-out is a two-
    step call: the first (no lunch_minutes) returns action='out_pending' so the
    kiosk can show the bilingual lunch prompt; the second (with lunch_minutes) closes
    the shift. Requires a staff session (the tablet runs in the ops kiosk)."""
    inside, dist = _within_yard(body.lat, body.lng)
    if not inside:
        # GPS missing or outside the yard -> refuse (English + Spanish for the kiosk).
        raise HTTPException(403, {
            "code": "outside_geofence",
            "message": "You must be at the plant to clock in or out.",
            "message_es": "Debe estar en la planta para marcar entrada o salida.",
            "distance_m": dist,
        })
    pin = (body.pin or "").strip()
    emp = s.exec(select(Employee).where(Employee.pin == pin, Employee.active == True)).first()  # noqa: E712
    if not emp:
        raise HTTPException(404, {"code": "bad_pin", "message": "PIN not recognized.",
                                  "message_es": "PIN no reconocido."})
    open_e = _open_entry(s, emp.id)
    now = datetime.utcnow()
    if not open_e:
        # Clock IN.
        en = TimeEntry(employee_id=emp.id, clock_in=now, in_lat=body.lat, in_lng=body.lng, source="kiosk")
        s.add(en)
        s.commit()
        s.refresh(en)
        return {"action": "in", "employee": emp.name, "at": _iso(now), "entry_id": en.id}
    # Clock OUT - needs the lunch answer. First call (no lunch) -> ask; second -> close.
    if body.lunch_minutes is None:
        return {"action": "out_pending", "employee": emp.name, "entry_id": open_e.id,
                "since": _iso(open_e.clock_in)}
    lm = int(body.lunch_minutes)
    if lm < 0 or lm > 600:
        raise HTTPException(422, "lunch_minutes must be 0–600")
    eod = bool(body.end_of_day) if body.end_of_day is not None else True   # default: leaving for the day
    open_e.clock_out = now
    open_e.lunch_minutes = lm
    open_e.end_of_day = eod
    open_e.out_lat = body.lat
    open_e.out_lng = body.lng
    s.add(open_e)
    s.commit()
    s.refresh(open_e)
    return {"action": "out", "employee": emp.name, "at": _iso(now),
            "hours": _entry_hours(open_e), "lunch_minutes": lm, "end_of_day": eod,
            "worked_through_lunch": eod and lm == 0}


class TimeEntryIn(BaseModel):
    employee_id: Optional[int] = None
    clock_in: Optional[str] = None        # ISO
    clock_out: Optional[str] = None       # ISO; null keeps it open
    lunch_minutes: Optional[int] = None
    end_of_day: Optional[bool] = None
    note: Optional[str] = None


def _parse_dt(v):
    if not v:
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).replace(tzinfo=None)
    except (ValueError, AttributeError):
        raise HTTPException(422, f"Bad datetime: {v}")


@app.get("/timeclock/entries")
def list_time_entries(frm: Optional[str] = None, to: Optional[str] = None,
                      employee_id: Optional[int] = None,
                      _: User = Depends(require_finance), s: Session = Depends(get_session)):
    """Shifts in a date window (by clock-in date), for the timesheet. Open shifts are
    always included so the office sees who's still clocked in."""
    q = select(TimeEntry)
    if employee_id:
        q = q.where(TimeEntry.employee_id == employee_id)
    ens = s.exec(q.order_by(TimeEntry.clock_in.desc())).all()

    def in_range(en: TimeEntry) -> bool:
        d = en.clock_in.date().isoformat() if en.clock_in else ""
        if frm and d and d < frm:
            return False
        if to and d and d > to:
            return False
        return True
    return [_entry_json(en, s) for en in ens if in_range(en)]


@app.post("/timeclock/entries")
def add_time_entry(body: TimeEntryIn, u: User = Depends(require_finance), s: Session = Depends(get_session)):
    """Office manually adds a shift (a missed punch). employee_id + clock_in required."""
    if not body.employee_id or not s.get(Employee, body.employee_id):
        raise HTTPException(422, "Valid employee_id required")
    ci = _parse_dt(body.clock_in)
    if not ci:
        raise HTTPException(422, "clock_in required")
    en = TimeEntry(employee_id=body.employee_id, clock_in=ci, clock_out=_parse_dt(body.clock_out),
                   lunch_minutes=body.lunch_minutes, end_of_day=body.end_of_day,
                   note=body.note, source="office", edited_by=u.email)
    s.add(en)
    s.commit()
    s.refresh(en)
    return _entry_json(en, s)


@app.put("/timeclock/entries/{entry_id}")
def edit_time_entry(entry_id: int, body: TimeEntryIn, u: User = Depends(require_finance), s: Session = Depends(get_session)):
    """Office edits a shift - fix times, set/clear lunch, add a note."""
    en = s.get(TimeEntry, entry_id)
    if not en:
        raise HTTPException(404, "Entry not found")
    if body.clock_in is not None:
        ci = _parse_dt(body.clock_in)
        if not ci:
            raise HTTPException(422, "clock_in cannot be blank")
        en.clock_in = ci
    if body.clock_out is not None:
        en.clock_out = _parse_dt(body.clock_out)   # "" / null -> reopen the shift
    if body.lunch_minutes is not None:
        if int(body.lunch_minutes) < 0 or int(body.lunch_minutes) > 600:
            raise HTTPException(422, "lunch_minutes must be 0–600")
        en.lunch_minutes = int(body.lunch_minutes)
    if body.end_of_day is not None:
        en.end_of_day = bool(body.end_of_day)
    if body.note is not None:
        en.note = body.note
    en.edited_by = u.email
    s.add(en)
    s.commit()
    s.refresh(en)
    return _entry_json(en, s)


@app.delete("/timeclock/entries/{entry_id}")
def delete_time_entry(entry_id: int, _: User = Depends(require_finance), s: Session = Depends(get_session)):
    """Office deletes a shift (e.g. a duplicate/erroneous punch)."""
    en = s.get(TimeEntry, entry_id)
    if not en:
        raise HTTPException(404, "Entry not found")
    s.delete(en)
    s.commit()
    return {"ok": True, "id": entry_id}


# ── Aggregate weight tickets ─────────────────────────────────────────────────
# The pit/quarry scale ticket for each load of rock or sand our aggregate trucks
# haul in. Drivers snap it on the tablet at pickup (POST /weight-tickets); the
# office reviews and corrects it on the dispatch board. Aggregate cost and hauling
# cost both roll up from net tons × the rates snapshotted on the ticket.
from .ticketgen import read_weight_ticket as _wt_reader
from .ticketgen import weight_ticket_pdf as _wt_pdf
from .ticketgen import profit_report as _profit_pdf

_WT_LB_PER_TON = 2000.0
_WT_PDF_NAME = "ticket.pdf"   # the generated readable PDF, alongside the raw photos


def _wt_root() -> str:
    return config.data_path("weight_tickets")


def _wt_dir(ticket_id: int, create: bool = False) -> str:
    d = os.path.join(_wt_root(), str(ticket_id))
    if create:
        os.makedirs(d, exist_ok=True)
    return d


def _wt_photos(ticket_id: int) -> list:
    d = _wt_dir(ticket_id)
    if not os.path.isdir(d):
        return []
    names = [f for f in os.listdir(d) if os.path.splitext(f)[1].lower() in _ATTACH_EXTS and f != _WT_PDF_NAME]
    return sorted(names, key=lambda n: (int(os.path.splitext(n)[0]) if os.path.splitext(n)[0].isdigit() else 1 << 30, n))


def _wt_pdf_path(ticket_id: int) -> str:
    return os.path.join(_wt_dir(ticket_id), _WT_PDF_NAME)


def _wt_build_pdf(ticket_id: int) -> str | None:
    """(Re)generate the ticket's readable PDF from its current figures + photos:
    a typed, searchable header block and the cleaned-up photo(s). Runs after an
    upload, a photo read, an edit, or a photo add/remove, so the PDF always
    matches what's on the ticket. Never raises — a PDF failure must not break
    the request that triggered it."""
    try:
        with Session(engine) as s:
            t = s.get(WeightTicket, ticket_id)
            if not t:
                return None
            j = _wt_json(t)
        photos = [os.path.join(_wt_dir(ticket_id), n) for n in _wt_photos(ticket_id)]
        try:
            company = ticket_convert._cfg().get("company") or {}
        except Exception:   # noqa: BLE001 — config missing → plain header
            company = {}
        _wt_dir(ticket_id, create=True)   # a typed-only ticket (no photo) has no folder yet
        return _wt_pdf.render_weight_ticket_pdf(j, photos, _wt_pdf_path(ticket_id), company=company)
    except Exception as e:   # noqa: BLE001
        print(f"weight ticket {ticket_id} pdf failed:", e)
        return None


def _wt_costs(t: WeightTicket) -> tuple:
    tons = pricing._num(t.net_tons)
    mat = round(tons * pricing._num(t.material_rate), 2)
    haul = round(tons * pricing._num(t.haul_rate), 2)
    return mat, haul


def _wt_json(t: WeightTicket) -> dict:
    mat_cost, haul_cost = _wt_costs(t)
    read = None
    if t.read_data:
        try:
            read = json.loads(t.read_data)
        except (ValueError, TypeError):
            read = None
    return {"id": t.id, "ticket_date": t.ticket_date, "material_id": t.material_id, "material": t.material,
            "supplier": t.supplier, "ticket_no": t.ticket_no, "truck_id": t.truck_id, "truck": t.truck_label,
            "driver": t.driver, "gross_lb": t.gross_lb, "tare_lb": t.tare_lb, "net_tons": t.net_tons,
            "material_rate": t.material_rate, "haul_rate": t.haul_rate,
            "material_cost": mat_cost, "haul_cost": haul_cost, "total_cost": round(mat_cost + haul_cost, 2),
            "notes": t.notes, "uploaded_by": t.uploaded_by, "source": t.source, "reviewed": bool(t.reviewed),
            "read_status": t.read_status, "read": read,
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "photos": _wt_photos(t.id),
            "pdf": os.path.exists(_wt_pdf_path(t.id))}   # the readable PDF is ready to view


def _wt_aggregate_materials(s: Session) -> list:
    """Materials a weight ticket can be logged against: the usage-tracked
    aggregates (Gravel, Sand, Commercial Base — anything priced per ton that isn't a silo)."""
    _ensure_materials(s)
    out = []
    for m in s.exec(select(Material)).all():
        if (m.unit or "ton") == "ton" and not m.track_inventory:
            out.append(m)
    return sorted(out, key=lambda m: next((i for i, d in enumerate(DEFAULT_MATERIALS) if d["name"] == m.name), 99))


def _wt_material_for(name: str, material_id, s: Session):
    """Resolve the material a ticket is for: by id, else by name (exact, then a
    keyword match so a pit's '3/4\" Limestone' lands on Gravel and 'Concrete Sand'
    on Sand). None when nothing fits — the ticket keeps the raw product text."""
    if material_id:
        m = s.get(Material, int(material_id))
        if m:
            return m
    n = (name or "").strip().lower()
    if not n:
        return None
    mats = _wt_aggregate_materials(s)
    for m in mats:
        if m.name.strip().lower() == n:
            return m
    for m in mats:
        if m.name.strip().lower() in n:
            return m
    if "base" in n:   # 'Flex Base', 'Road Base', 'Crushed Base' → Commercial Base, not Gravel
        return next((m for m in mats if m.name.lower() == "commercial base"), None)
    if any(k in n for k in ("gravel", "rock", "stone", "lime", "3/4", "1\"", "pea", "#57", "57")):
        return next((m for m in mats if m.name.lower() == "gravel"), None)
    if "sand" in n or "fines" in n or "screening" in n:
        return next((m for m in mats if m.name.lower() == "sand"), None)
    return None


def _wt_truck_for(label: str, s: Session):
    """Match a typed truck label/number to a Truck row the way fuel fills do —
    'RTS 4554', 'rts4554' and '4554' all hit the same truck. None if no match."""
    want = veh_keys(label)
    if not want:
        return None
    for t in s.exec(select(Truck)).all():
        if veh_keys(t.label) & want:
            return t
    return None


def _wt_read_photo(ticket_id: int, path: str) -> None:
    """Background: read the ticket photo with Claude vision and fill in whatever
    the uploader left BLANK (never overwrite a typed value). Sets read_status."""
    with Session(engine) as s:
        t = s.get(WeightTicket, ticket_id)
        if not t:
            return
        try:
            d = _wt_reader.read_weight_ticket(path)
        except Exception as e:   # noqa: BLE001 — a read failure must never lose the upload
            print(f"weight ticket {ticket_id} read failed:", e)
            t.read_status = "failed"
            s.add(t); s.commit()
            _wt_build_pdf(ticket_id)
            return
        t.read_data = json.dumps(d)
        t.read_status = "done"
        if not t.ticket_no and d.get("ticket_no"):
            t.ticket_no = d["ticket_no"]
        if not t.supplier and d.get("supplier"):
            t.supplier = d["supplier"]
        if d.get("date") and re.match(r"^\d{4}-\d{2}-\d{2}$", d["date"]) and t.source == "driver" \
                and t.ticket_date == _business_today().isoformat() and d["date"] != t.ticket_date \
                and _wt_date_plausible(d["date"]):
            # the driver took the default (today); the ticket says otherwise (and it's a
            # believable date — a few days back at most) → trust the ticket. A date the
            # reader got wrong (some pits print it in a format that misreads to another
            # month or year) would otherwise move the ticket off the driver's list and
            # onto the wrong day.
            t.ticket_date = d["date"]
        if t.gross_lb is None and d.get("gross_lb"):
            t.gross_lb = d["gross_lb"]
        if t.tare_lb is None and d.get("tare_lb"):
            t.tare_lb = d["tare_lb"]
        if not t.net_tons and d.get("net_tons"):
            t.net_tons = round(float(d["net_tons"]), 2)
        if not t.material_id and d.get("product"):
            m = _wt_material_for(d["product"], None, s)
            if m:
                t.material_id = m.id
                t.material = t.material or m.name
                if not t.material_rate:
                    t.material_rate = m.cost_rate or None
                if not t.haul_rate:
                    t.haul_rate = m.haul_rate or None
            elif not t.material:
                t.material = d["product"]
        if not t.material_rate and d.get("unit_price"):
            t.material_rate = d["unit_price"]
        if not t.truck_id and d.get("truck"):
            tr = _wt_truck_for(d["truck"], s)
            if tr:
                t.truck_id = tr.id
                t.truck_label = t.truck_label or tr.label
            elif not t.truck_label:
                t.truck_label = d["truck"]
        s.add(t); s.commit()
    _wt_build_pdf(ticket_id)   # the PDF carries whatever the reader filled in


_WT_DATE_BACK_DAYS = 7      # a ticket read off a photo may be dated up to this many days back — never ahead


def _utc_to_biz_date(dt: datetime) -> date:
    """The business-day (Central) date of a UTC timestamp — an evening upload in
    Texas is still 'today' there even though the UTC clock has rolled over."""
    if _BIZ_TZ is not None:
        return dt.replace(tzinfo=timezone.utc).astimezone(_BIZ_TZ).date()
    return dt.date()


def _wt_date_plausible(iso: str, today=None) -> bool:
    today = today or _business_today()
    try:
        d = date.fromisoformat(iso)
    except ValueError:
        return False
    return (today - timedelta(days=_WT_DATE_BACK_DAYS)) <= d <= today


def _repair_wt_dates(s: Session) -> int:
    """Startup: a driver ticket whose date the photo reader moved somewhere
    implausible (more than a week before the day it was logged, or after it) goes
    back to the day it was logged. Runs once per ticket in effect — a repaired
    ticket is plausible afterwards. Returns how many were fixed."""
    n = 0
    for t in s.exec(select(WeightTicket).where(WeightTicket.source == "driver")).all():
        if not t.created_at or not re.match(r"^\d{4}-\d{2}-\d{2}$", t.ticket_date or ""):
            continue
        logged = _utc_to_biz_date(t.created_at)
        try:
            d = date.fromisoformat(t.ticket_date)
        except ValueError:
            continue
        if d < logged - timedelta(days=_WT_DATE_BACK_DAYS) or d > logged + timedelta(days=1):
            print(f"weight ticket {t.id}: date {t.ticket_date} is off — reset to the day it was logged ({logged.isoformat()})")
            t.ticket_date = logged.isoformat(); s.add(t); n += 1
    if n:
        s.commit()
    return n


def _wt_can_see(t: WeightTicket, user: User) -> bool:
    if user.role == "staff":
        return True
    if user.role == "driver":
        me = (user.company or "").strip().lower()
        return bool(me) and (t.driver or "").strip().lower() == me
    return False


def _require_driver_or_staff(user: User = Depends(get_current_user)) -> User:
    if user.role not in ("staff", "driver"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Driver or staff access required")
    return user


async def _wt_store_upload(ticket_id: int, file: UploadFile) -> str:
    """Save an uploaded photo/PDF under the ticket's folder; returns the path."""
    ext = os.path.splitext(file.filename or "")[1].lower()
    ctype = (file.content_type or "").lower()
    if not (ctype.startswith("image/") or ctype == "application/pdf" or ext in _ATTACH_EXTS):
        raise HTTPException(422, "Attach a photo (JPG, PNG, HEIC…) or a PDF of the ticket.")
    existing = _wt_photos(ticket_id)
    if len(existing) >= 6:
        raise HTTPException(409, "That ticket already has the maximum of 6 attachments.")
    data = await file.read()
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(413, "That file is too large (15 MB max).")
    if not data:
        raise HTTPException(422, "The file was empty — try taking the photo again.")
    nums = [int(os.path.splitext(n)[0]) for n in existing if os.path.splitext(n)[0].isdigit()]
    if ext not in _ATTACH_EXTS:
        ext = ".pdf" if ctype == "application/pdf" else ".jpg"
    fname = f"{(max(nums) + 1) if nums else 1}{ext}"
    path = os.path.join(_wt_dir(ticket_id, create=True), fname)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def _wt_readable_image(path: str) -> bool:
    """The vision reader takes a raster image. HEIC/PDF uploads are stored but not
    auto-read (the office keys them in on review)."""
    return os.path.splitext(path)[1].lower() in {".jpg", ".jpeg", ".png", ".webp", ".gif"}


@app.get("/weight-tickets/options")
def weight_ticket_options(user: User = Depends(_require_driver_or_staff), s: Session = Depends(get_session)):
    """What the log-a-ticket form needs: the aggregate materials (with default
    rates for staff), the aggregate haulers first then every other truck, pits seen
    on past tickets, and — for staff — the driver roster."""
    mats = _wt_aggregate_materials(s)
    trucks = s.exec(select(Truck)).all()
    trucks = sorted(trucks, key=lambda t: (0 if _truck_kind(t) == "aggregate" else 1, t.label.lower()))
    sups = {}
    for t in s.exec(select(WeightTicket)).all():
        if t.supplier:
            k = t.supplier.strip().lower()
            if k and k not in sups:
                sups[k] = t.supplier.strip()
    out = {
        "materials": [{"id": m.id, "name": m.name,
                       **({"cost_rate": m.cost_rate or 0, "haul_rate": m.haul_rate or 0} if user.role == "staff" else {})}
                      for m in mats],
        "trucks": [{"label": t.label, "kind": _truck_kind(t)} for t in trucks],
        "suppliers": sorted(sups.values(), key=str.lower),
        "vision": ticket_convert.available(),
    }
    if user.role == "staff":
        out["drivers"] = _driver_names(s)
    return out


@app.post("/weight-tickets")
async def create_weight_ticket(
    background: BackgroundTasks,
    file: Optional[UploadFile] = File(None),
    ticket_date: str = Form(""),
    material: str = Form(""),
    material_id: str = Form(""),
    supplier: str = Form(""),
    ticket_no: str = Form(""),
    truck: str = Form(""),
    driver: str = Form(""),
    net_tons: str = Form(""),
    gross_lb: str = Form(""),
    tare_lb: str = Form(""),
    material_rate: str = Form(""),
    haul_rate: str = Form(""),
    notes: str = Form(""),
    user: User = Depends(_require_driver_or_staff),
    s: Session = Depends(get_session),
):
    """Log a weight ticket — from the driver tablet (photo required; the rest is
    optional and gets read off the photo when the vision key is set) or from the
    dispatch board (staff; photo optional). Net tons may be typed directly, or
    computed from gross/tare lb. Rates default from the material's settings."""
    is_driver = user.role == "driver"
    if is_driver and file is None:
        raise HTTPException(422, "Take a photo of the weight ticket to log it.")

    def _f(v):
        v = (v or "").strip().replace(",", "")
        if not v:
            return None
        try:
            return float(v)
        except ValueError:
            raise HTTPException(422, f"'{v}' isn't a number.")

    tons, gross, tare = _f(net_tons), _f(gross_lb), _f(tare_lb)
    if tons is None and gross is not None and tare is not None:
        if gross <= tare:
            raise HTTPException(422, "Gross weight must be more than tare.")
        tons = round((gross - tare) / _WT_LB_PER_TON, 2)
    if tons is not None and tons <= 0:
        raise HTTPException(422, "Net tons must be a positive number.")
    if tons is not None and tons > 100:
        raise HTTPException(422, "Net tons looks wrong (over 100) — check whether you typed pounds.")
    td = (ticket_date or "").strip() or _business_today().isoformat()
    try:
        datetime.strptime(td, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(422, "Ticket date must be YYYY-MM-DD.")

    m = _wt_material_for(material, material_id or None, s)
    tr = _wt_truck_for(truck, s) if truck.strip() else None
    drv = (user.company or "").strip() if is_driver else (driver or "").strip()
    mrate, hrate = _f(material_rate), _f(haul_rate)
    if is_driver:
        mrate = hrate = None   # drivers never set money; the office's defaults apply
    if m:
        if mrate is None:
            mrate = m.cost_rate or None
        if hrate is None:
            hrate = m.haul_rate or None
    t = WeightTicket(
        ticket_date=td, material_id=m.id if m else None,
        material=(m.name if m else (material or "").strip() or None),
        supplier=supplier.strip() or None, ticket_no=ticket_no.strip() or None,
        truck_id=tr.id if tr else None, truck_label=(tr.label if tr else truck.strip() or None),
        driver=drv or None, gross_lb=gross, tare_lb=tare, net_tons=tons,
        material_rate=mrate, haul_rate=hrate, notes=notes.strip() or None,
        uploaded_by=(user.email or user.company or "").strip() or None,
        source="driver" if is_driver else "staff",
    )
    s.add(t); s.commit(); s.refresh(t)
    path = None
    if file is not None:
        try:
            path = await _wt_store_upload(t.id, file)
        except HTTPException:
            s.delete(t); s.commit()
            raise
    if path and ticket_convert.available() and _wt_readable_image(path):
        t.read_status = "pending"
        s.add(t); s.commit()
        background.add_task(_wt_read_photo, t.id, path)
    elif path:
        t.read_status = "skipped"
        s.add(t); s.commit()
        background.add_task(_wt_build_pdf, t.id)
    else:
        background.add_task(_wt_build_pdf, t.id)   # no photo: a typed-only PDF for the file
    print(f"POST /weight-tickets  #{t.id} {t.material or '?'} {t.net_tons or '?'} t by {user.email or user.company}")
    return _wt_json(t)


def _wt_summary(rows: list) -> dict:
    """Roll tickets up: totals plus per-material, per-truck and per-pit buckets."""
    def bucket(key):
        out = {}
        for t in rows:
            k = key(t) or "—"
            b = out.setdefault(k, {"label": k, "loads": 0, "tons": 0.0, "material_cost": 0.0, "haul_cost": 0.0})
            mc, hc = _wt_costs(t)
            b["loads"] += 1
            b["tons"] += pricing._num(t.net_tons)
            b["material_cost"] += mc
            b["haul_cost"] += hc
        res = []
        for b in out.values():
            b["tons"] = round(b["tons"], 2)
            b["material_cost"] = round(b["material_cost"], 2)
            b["haul_cost"] = round(b["haul_cost"], 2)
            b["total_cost"] = round(b["material_cost"] + b["haul_cost"], 2)
            res.append(b)
        return sorted(res, key=lambda b: (-b["tons"], b["label"].lower()))
    tons = round(sum(pricing._num(t.net_tons) for t in rows), 2)
    mc = round(sum(_wt_costs(t)[0] for t in rows), 2)
    hc = round(sum(_wt_costs(t)[1] for t in rows), 2)
    return {"loads": len(rows), "tons": tons, "material_cost": mc, "haul_cost": hc,
            "total_cost": round(mc + hc, 2),
            "missing_tons": sum(1 for t in rows if not t.net_tons),
            "unreviewed": sum(1 for t in rows if not t.reviewed),
            "by_material": bucket(lambda t: t.material),
            "by_truck": bucket(lambda t: t.truck_label),
            "by_supplier": bucket(lambda t: t.supplier),
            "by_driver": bucket(lambda t: t.driver)}


@app.get("/weight-tickets")
def list_weight_tickets(_: User = Depends(require_staff), s: Session = Depends(get_session),
                        frm: Optional[str] = Query(None, alias="from"), to: Optional[str] = Query(None),
                        material_id: Optional[int] = None, truck: Optional[str] = None):
    """Weight tickets newest first (staff), with cost roll-ups for the window.
    from/to are ticket dates (yyyy-mm-dd, inclusive); both blank = everything."""
    q = select(WeightTicket)
    if frm:
        q = q.where(WeightTicket.ticket_date >= frm)
    if to:
        q = q.where(WeightTicket.ticket_date <= to)
    if material_id is not None:
        q = q.where(WeightTicket.material_id == material_id)
    rows = s.exec(q).all()
    if truck:
        want = veh_keys(truck)
        rows = [t for t in rows if veh_keys(t.truck_label) & want]
    rows.sort(key=lambda t: (t.ticket_date or "", t.id or 0), reverse=True)
    return {"tickets": [_wt_json(t) for t in rows], "summary": _wt_summary(rows),
            "vision": ticket_convert.available()}


@app.get("/weight-tickets/mine")
def my_weight_tickets(user: User = Depends(require_driver), s: Session = Depends(get_session),
                      days: int = 14):
    """The tickets THIS driver has logged recently (tablet), newest first, so they
    can see it went through and what the reader pulled off the photo."""
    me = (user.company or "").strip().lower()
    since = (_business_today() - timedelta(days=max(1, min(days, 90)))).isoformat()
    # Recent by ticket date OR by when it was logged, so a ticket the reader dated
    # differently never drops off the driver's screen.
    rows = [t for t in s.exec(select(WeightTicket)).all()
            if me and (t.driver or "").strip().lower() == me
            and ((t.ticket_date or "") >= since or (t.created_at and _utc_to_biz_date(t.created_at).isoformat() >= since))]
    rows.sort(key=lambda t: (t.ticket_date or "", t.id or 0), reverse=True)
    today = _business_today().isoformat()
    todays = [t for t in rows if t.ticket_date == today]
    out = []
    for t in rows:
        j = _wt_json(t)
        # Drivers don't see money — strip the rates/costs from their view.
        for k in ("material_rate", "haul_rate", "material_cost", "haul_cost", "total_cost", "read"):
            j.pop(k, None)
        out.append(j)
    return {"driver": user.company, "date": today, "tickets": out,
            "today": {"loads": len(todays), "tons": round(sum(pricing._num(t.net_tons) for t in todays), 2)}}


class WeightTicketPatch(BaseModel):
    ticket_date: Optional[str] = None
    material_id: Optional[int] = None
    material: Optional[str] = None
    supplier: Optional[str] = None
    ticket_no: Optional[str] = None
    truck: Optional[str] = None
    driver: Optional[str] = None
    gross_lb: Optional[float] = None
    tare_lb: Optional[float] = None
    net_tons: Optional[float] = None
    material_rate: Optional[float] = None
    haul_rate: Optional[float] = None
    notes: Optional[str] = None
    reviewed: Optional[bool] = None


@app.patch("/weight-tickets/{ticket_id}")
def edit_weight_ticket(ticket_id: int, body: WeightTicketPatch, background: BackgroundTasks,
                       _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Office corrects a ticket's figures / marks it reviewed (staff). Sending
    material_id re-resolves the material name and, when the ticket has no rate
    yet, pulls that material's default rates in."""
    t = s.get(WeightTicket, ticket_id)
    if not t:
        raise HTTPException(404, "Ticket not found")
    data = body.model_dump(exclude_unset=True)
    if "ticket_date" in data:
        try:
            datetime.strptime(data["ticket_date"] or "", "%Y-%m-%d")
        except ValueError:
            raise HTTPException(422, "Ticket date must be YYYY-MM-DD.")
    if "net_tons" in data and data["net_tons"] is not None and data["net_tons"] <= 0:
        raise HTTPException(422, "Net tons must be a positive number.")
    if "material_id" in data:
        m = s.get(Material, data["material_id"]) if data["material_id"] else None
        t.material_id = m.id if m else None
        if m:
            t.material = m.name
            if not t.material_rate:
                t.material_rate = m.cost_rate or None
            if not t.haul_rate:
                t.haul_rate = m.haul_rate or None
        data.pop("material_id")
        if m:
            data.pop("material", None)
    if "truck" in data:
        lbl = (data.pop("truck") or "").strip()
        tr = _wt_truck_for(lbl, s) if lbl else None
        t.truck_id = tr.id if tr else None
        t.truck_label = tr.label if tr else (lbl or None)
    for f, v in data.items():
        if isinstance(v, str):
            v = v.strip() or None
        setattr(t, f, v)
    # gross/tare edited with no explicit net → recompute
    if ("gross_lb" in data or "tare_lb" in data) and "net_tons" not in data \
            and t.gross_lb and t.tare_lb and t.gross_lb > t.tare_lb:
        t.net_tons = round((t.gross_lb - t.tare_lb) / _WT_LB_PER_TON, 2)
    s.add(t); s.commit(); s.refresh(t)
    background.add_task(_wt_build_pdf, t.id)   # keep the PDF's typed block in step with the edit
    return _wt_json(t)


@app.delete("/weight-tickets/{ticket_id}")
def delete_weight_ticket(ticket_id: int, _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Remove a ticket and its photos (staff)."""
    t = s.get(WeightTicket, ticket_id)
    if t:
        s.delete(t); s.commit()
    d = _wt_dir(ticket_id)
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
    return {"ok": True, "removed": ticket_id}


@app.post("/weight-tickets/{ticket_id}/photos")
async def add_weight_ticket_photo(ticket_id: int, background: BackgroundTasks, file: UploadFile = File(...),
                                  user: User = Depends(_require_driver_or_staff), s: Session = Depends(get_session)):
    """Attach another photo/PDF (e.g. the back of the ticket). Staff, or the driver
    who logged it. A ticket with no figures yet gets the new photo auto-read."""
    t = s.get(WeightTicket, ticket_id)
    if not t or not _wt_can_see(t, user):
        raise HTTPException(404, "Ticket not found")
    path = await _wt_store_upload(t.id, file)
    if not t.net_tons and ticket_convert.available() and _wt_readable_image(path):
        t.read_status = "pending"
        s.add(t); s.commit()
        background.add_task(_wt_read_photo, t.id, path)   # rebuilds the PDF when done
    else:
        background.add_task(_wt_build_pdf, t.id)
    return _wt_json(t)


@app.post("/weight-tickets/{ticket_id}/reread")
def reread_weight_ticket(ticket_id: int, background: BackgroundTasks, _: User = Depends(require_staff),
                         s: Session = Depends(get_session)):
    """Run the vision reader again on the ticket's first photo (staff) — e.g. after
    a failed read. Only fills fields that are still blank."""
    t = s.get(WeightTicket, ticket_id)
    if not t:
        raise HTTPException(404, "Ticket not found")
    if not ticket_convert.available():
        raise HTTPException(503, "Ticket reader unavailable (ANTHROPIC_API_KEY not set).")
    imgs = [n for n in _wt_photos(t.id) if _wt_readable_image(n)]
    if not imgs:
        raise HTTPException(409, "No readable photo on this ticket (only PDF/HEIC).")
    t.read_status = "pending"
    s.add(t); s.commit()
    background.add_task(_wt_read_photo, t.id, os.path.join(_wt_dir(t.id), imgs[0]))
    return _wt_json(t)


@app.get("/weight-tickets/{ticket_id}/pdf")
def get_weight_ticket_pdf(ticket_id: int, user: User = Depends(_require_driver_or_staff),
                          s: Session = Depends(get_session)):
    """The readable PDF of a weight ticket (typed figures + cleaned-up photo) —
    staff, or the driver who logged it. Built on demand if it isn't there yet
    (e.g. the background build is still running), so this never 404s on a real
    ticket."""
    t = s.get(WeightTicket, ticket_id)
    if not t or not _wt_can_see(t, user):
        raise HTTPException(404, "Ticket not found")
    path = _wt_pdf_path(ticket_id)
    if not os.path.exists(path) and not _wt_build_pdf(ticket_id):
        raise HTTPException(503, "Couldn't build the ticket PDF — try again in a moment.")
    label = (t.ticket_no or f"AB{t.id}").replace("/", "-")
    return FileResponse(path, media_type="application/pdf",
                        filename=f"weight-ticket-{t.ticket_date or ''}-{label}.pdf")


@app.get("/weight-tickets/{ticket_id}/photos/{name}")
def get_weight_ticket_photo(ticket_id: int, name: str, user: User = Depends(_require_driver_or_staff),
                            s: Session = Depends(get_session)):
    """View a ticket photo/PDF — staff, or the driver who logged it. Authed, so the
    app fetches it as a blob."""
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "Bad photo name")
    t = s.get(WeightTicket, ticket_id)
    if not t or not _wt_can_see(t, user):
        raise HTTPException(404, "Ticket not found")
    path = os.path.join(_wt_dir(ticket_id), name)
    if not os.path.exists(path):
        raise HTTPException(404, "Photo not found")
    return FileResponse(path, media_type=_media_type(path), filename=name)


@app.delete("/weight-tickets/{ticket_id}/photos/{name}")
def delete_weight_ticket_photo(ticket_id: int, name: str, background: BackgroundTasks,
                               _: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Remove one attachment from a ticket (staff)."""
    if "/" in name or "\\" in name or ".." in name or name == _WT_PDF_NAME:
        raise HTTPException(400, "Bad photo name")
    path = os.path.join(_wt_dir(ticket_id), name)
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
    t = s.get(WeightTicket, ticket_id)
    if t:
        background.add_task(_wt_build_pdf, t.id)
    return _wt_json(t) if t else {"ok": True}


# ── Daily yardage incentive ──────────────────────────────────────────────────
def _incentive_tiers() -> list:
    """[(yards, bonus)] lowest first, from config INCENTIVE_TIERS ("100:25,150:50")."""
    out = []
    for part in (config.INCENTIVE_TIERS or "").split(","):
        if ":" not in part:
            continue
        y, b = part.split(":", 1)
        try:
            out.append((float(y), float(b)))
        except ValueError:
            continue
    return sorted(out)


def _orders_on_day(s: Session, day: str, counting_only: bool = True) -> list:
    """[(order, yards)] for every order placed on that day (scheduled date; a
    legacy "today" value falls back to the completion date) that has gone out —
    batched yards when there are loads / a batch ticket, else the ordered quantity
    for a completed single delivery. Requested, scheduled and cancelled orders
    don't count; a live pour counts the loads batched so far. With counting_only,
    orders for an excluded customer (P&L Concrete — their crew hauls it) are left
    out, so they never move the bonus bar."""
    out = []
    excluded = _incentive_exclusions(s, "customer") if counting_only else []
    cust = {c.id: c.name for c in s.exec(select(Customer)).all()} if counting_only else {}
    for o in s.exec(select(Order).where(Order.status.in_(_IN_FLIGHT_STATUSES | {"complete"}))).all():
        d = (o.scheduled_for or "").strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
            d = (o.completed_at or "")[:10]
        if d != day:
            continue
        if counting_only and _customer_excluded(cust.get(o.customer_id, ""), excluded):
            continue   # self-pickup (P&L) or an excluded customer — their crew hauls it
        b = _batched_yards(o, s)
        if b > 0:
            out.append((o, b))
        elif o.status == "complete":
            out.append((o, pricing._num(o.qty)))
    return out


def _yards_on_day(s: Session, day: str, counting_only: bool = True) -> float:
    """Yards the plant has poured on a day so far (see _orders_on_day)."""
    return round(sum(y for _, y in _orders_on_day(s, day, counting_only)), 2)


def _incentive_exclusions(s: Session, kind: str = "person") -> list:
    return sorted((e.name for e in s.exec(select(IncentiveExclusion)).all() if (e.kind or "person") == kind), key=str.lower)


def _norm_name(v: str) -> str:
    """Loose key for a company name: 'P&L Concrete', 'PL Concrete', 'P & L Concrete'
    all become 'plconcrete'."""
    return re.sub(r"[^a-z0-9]", "", (v or "").lower().replace(" and ", "&"))


def _ensure_incentive_exclusions(s: Session) -> None:
    """Seed the never-gets-it people from INCENTIVE_EXCLUDE and the doesn't-count
    customers from INCENTIVE_EXCLUDE_CUSTOMERS — each only when its list is empty."""
    rows = s.exec(select(IncentiveExclusion)).all()
    seeded = []
    if not any((r.kind or "person") == "person" for r in rows):
        for n in (config.INCENTIVE_EXCLUDE or "").split(","):
            n = n.strip()
            if n:
                s.add(IncentiveExclusion(name=n, kind="person", note="P&L driver")); seeded.append(n)
    if not any((r.kind or "person") == "customer" for r in rows):
        for n in (config.INCENTIVE_EXCLUDE_CUSTOMERS or "").split(","):
            n = n.strip()
            if n:
                s.add(IncentiveExclusion(name=n, kind="customer", note="their crew hauls it")); seeded.append(n)
    if seeded:
        s.commit(); print(f"bonus: seeded exclusions: {', '.join(seeded)}")


def _label_nums(label: str) -> set:
    """Every run of 3+ digits in a truck label: 'RTS 5964 (2015 Freightliner)' ->
    {'5964', '2015'}, so a truck is recognised whichever way the office spelled it."""
    return set(re.findall(r"\d{3,}", str(label or "")))


def _fleet_same_truck(label: str, t: Truck) -> bool:
    """Is truck t the one FLEET_TRUCKS calls `label`? Same label, same number
    anywhere in its label, or named after its One Step unit (GPS_DEVICE_TRUCKS)."""
    from .integrations.onestep_gps import _device_aliases, _squash
    if _squash(t.label) == _squash(label):
        return True
    num = _truck_num(label)
    if num and num in _label_nums(t.label):
        return True
    units = [u for u, lab in _device_aliases().items() if _squash(lab) == _squash(label)]
    return _squash(t.label) in units


def _merge_trucks(s: Session, keep: Truck, drop: Truck) -> None:
    """Fold `drop` into `keep`: whatever keep is missing (GPS unit, odometer,
    position, fuel id, notes) comes across, every order, load, fuel fill, mixer
    reading and weight ticket on drop is repointed, then drop is deleted."""
    for f in ("gps_device_id", "fluidsecure_vehicle_id", "notes", "odo_baseline", "odo_baseline_at",
              "gps_odometer_reported", "lat", "lng", "heading", "updated_at"):
        if getattr(keep, f) in (None, "") and getattr(drop, f) not in (None, ""):
            setattr(keep, f, getattr(drop, f))
    if not keep.gps_miles and drop.gps_miles:
        keep.gps_miles = drop.gps_miles
    for model in (Order, Load, FuelTransaction, MixerReading, WeightTicket):
        for row in s.exec(select(model).where(model.truck_id == drop.id)).all():
            row.truck_id = keep.id
            s.add(row)
    s.add(keep)
    s.delete(drop)
    s.commit()
    print(f"fleet: merged duplicate truck '{drop.label}' into '{keep.label}'")


def _ensure_fleet(s: Session) -> None:
    """Add each truck named in FLEET_TRUCKS (e.g. "RTS 5964") unless it's already
    on the board, however the office spelled it. If a deploy once added a copy
    beside the office's own entry, the copy is folded into the office's truck
    (nothing on it is lost). Trucks not in FLEET_TRUCKS are never touched."""
    added = []
    for label in (config.FLEET_TRUCKS or "").split(","):
        label = " ".join(label.split())
        if not label:
            continue
        same = [t for t in s.exec(select(Truck)).all() if _fleet_same_truck(label, t)]
        if not same:
            s.add(Truck(label=label, kind="mixer")); added.append(label)
        elif len(same) == 2:
            # Two entries for one truck. Keep the office's own (a label that isn't
            # the seed's), else — both spelled like the seed, maybe with a stray
            # space or case — keep the one with a GPS unit, else the older one.
            office = [t for t in same if " ".join((t.label or "").split()).lower() != label.lower()]
            if len(office) == 1:
                keep = office[0]
            else:
                ranked = sorted(same, key=lambda t: (0 if t.gps_device_id else 1, t.id or 0))
                keep = ranked[0]
            drop = [t for t in same if t is not keep][0]
            print(f"fleet: two entries for {label}: keeping {keep.label!r} (id {keep.id}), folding in {drop.label!r} (id {drop.id})")
            _merge_trucks(s, keep=keep, drop=drop)
            # An office entry named after the unit ("2015 Freightliner") takes the
            # fleet label, so fuel fills and tickets match it by number.
            if _truck_num(label) and _truck_num(label) not in _label_nums(keep.label):
                keep.label = label; s.add(keep); s.commit()
                print(f"fleet: renamed the survivor to '{label}'")
            elif " ".join((keep.label or "").split()).lower() == label.lower() and keep.label != label:
                keep.label = label; s.add(keep); s.commit()   # tidy a stray space / case
    if added:
        s.commit(); print(f"fleet: added trucks: {', '.join(added)}")


def _pickup_customers() -> list:
    """Customers who pick concrete up with their own trucks (the Price sheet's
    self-haul list, e.g. P&L Concrete). Our crew doesn't haul it, so it never
    counts toward the daily goal."""
    try:
        return [c for c in (pricing.load_sheet().get("self_haul_customers") or []) if c]
    except Exception:   # noqa: BLE001 — a bad sheet must never break the bonus
        return []


def _customer_excluded(name: str, excluded_customers: list) -> bool:
    """True when the order's customer is on the doesn't-count list OR is a
    self-pickup customer on the Price sheet."""
    k = _norm_name(name)
    if not k:
        return False
    if any(k == _norm_name(x) or k.startswith(_norm_name(x)) for x in excluded_customers if _norm_name(x)):
        return True
    return pricing.is_self_haul(name)


def _is_excluded(name: str, exclusions: list) -> bool:
    n = (name or "").strip().lower()
    if not n:
        return False
    first = n.split()[0]
    return any(n == x.lower() or first == x.lower() for x in exclusions)


def _people_on_day(s: Session, day: str, orders=None) -> list:
    """Who earns the day's bonus automatically: every driver named on a load (or
    on a single delivery) that counted toward the day's yards, plus the active
    plant operators (Employee.kind == "plant") — minus anyone on the never-gets-it
    list (third-party hauler drivers). Sorted, de-duplicated by name."""
    orders = _orders_on_day(s, day) if orders is None else orders
    excluded = _incentive_exclusions(s)
    names: dict = {}
    def add(n):
        n = (n or "").strip()
        if n and n != "—" and not _is_excluded(n, excluded):
            names.setdefault(n.lower(), n)
    for o, _y in orders:
        loads = s.exec(select(Load).where(Load.order_id == o.id)).all()
        if loads:
            for ld in loads:
                if ld.status not in ("scheduled", "requested", "cancelled"):
                    add(ld.driver)
        else:
            add(o.driver)
    for e in s.exec(select(Employee).where(Employee.active == True)).all():   # noqa: E712
        if (e.kind or "") == "plant":
            add(e.name)
    return sorted(names.values(), key=str.lower)


def _incentive_history(s: Session, frm: str, to: str) -> dict:
    tiers = _incentive_tiers()
    rows_by_date = {r.date: r for r in s.exec(select(IncentiveDay).where(IncentiveDay.date >= frm, IncentiveDay.date <= to)).all()}
    d0, d1 = date.fromisoformat(frm), date.fromisoformat(to)
    days, per_person = [], {}
    d = d0
    while d <= d1:
        day = d.isoformat()
        orders = _orders_on_day(s, day)
        yards = round(sum(y for _, y in orders), 2)
        yards_all = _yards_on_day(s, day, counting_only=False)
        row = rows_by_date.get(day)
        if yards > 0 or yards_all > 0 or row is not None:
            inc = _incentive_for(yards, tiers, _incentive_active(day))
            auto = _people_on_day(s, day, orders)
            people = auto
            if row is not None and row.people:
                try:
                    people = json.loads(row.people)
                except ValueError:
                    people = auto
            bonus = inc["earned"]
            days.append({"date": day, "yards": yards, "excluded_yards": round(yards_all - yards, 2), "bonus": bonus, "active": inc["active"],
                         "tier": next((t["yards"] for t in reversed(inc["tiers"]) if t["hit"]), None),
                         "people": people, "auto_people": auto, "overridden": bool(row and row.people),
                         "paid": bool(row and row.paid), "paid_at": row.paid_at if row else None,
                         "paid_on": (row.paid_at.date().isoformat() if row and row.paid and row.paid_at else None),
                         "notes": (row.notes if row else None) or "", "total": round(bonus * len(people), 2)})
            if bonus > 0:
                for n in people:
                    pp = per_person.setdefault(n, {"name": n, "days": 0, "bonus": 0.0, "unpaid": 0.0})
                    pp["days"] += 1; pp["bonus"] = round(pp["bonus"] + bonus, 2)
                    if not (row and row.paid):
                        pp["unpaid"] = round(pp["unpaid"] + bonus, 2)
        d += timedelta(days=1)
    days.sort(key=lambda r: r["date"], reverse=True)
    bonus_days = [r for r in days if r["bonus"] > 0]
    payouts = sorted(s.exec(select(IncentivePayout)).all(), key=lambda p: (p.through, p.id or 0))
    last = payouts[-1] if payouts else None
    return {"from": frm, "to": to, "start": config.INCENTIVE_START, "tiers": [{"yards": t[0], "bonus": t[1]} for t in tiers],
            "paid_through": last.through if last else None,
            "exclusions": _incentive_exclusions(s, "person"),
            "excluded_customers": _incentive_exclusions(s, "customer"),
            "pickup_customers": _pickup_customers(),
            "last_payout": ({"id": last.id, "paid_on": last.paid_on, "from_day": last.from_day, "through": last.through,
                             "amount": last.amount, "days": last.days, "notes": last.notes or ""} if last else None),
            "payouts": [{"id": p.id, "paid_on": p.paid_on, "from_day": p.from_day, "through": p.through, "amount": p.amount,
                         "days": p.days, "notes": p.notes or ""} for p in reversed(payouts)],
            "days": days,
            "people": sorted(per_person.values(), key=lambda p: (-p["bonus"], p["name"].lower())),
            "totals": {"bonus_days": len(bonus_days), "payable": round(sum(r["total"] for r in bonus_days), 2),
                       "unpaid": round(sum(r["total"] for r in bonus_days if not r["paid"]), 2)}}


def _incentive_range(frm: str, to: str):
    today = _business_today()
    to_d = date.fromisoformat(to) if re.match(r"^\d{4}-\d{2}-\d{2}$", to or "") else today
    if re.match(r"^\d{4}-\d{2}-\d{2}$", frm or ""):
        frm_d = date.fromisoformat(frm)
    else:
        start = config.INCENTIVE_START if re.match(r"^\d{4}-\d{2}-\d{2}$", config.INCENTIVE_START or "") else None
        frm_d = max(date.fromisoformat(start), to_d - timedelta(days=30)) if start else to_d - timedelta(days=30)
    if (to_d - frm_d).days > 400:
        frm_d = to_d - timedelta(days=400)
    if frm_d > to_d:
        frm_d = to_d
    return frm_d.isoformat(), to_d.isoformat()


@app.get("/incentive/history")
def incentive_history(from_: str = Query("", alias="from"), to: str = Query(""), _: User = Depends(require_staff),
                      s: Session = Depends(get_session)):
    """Which days hit the bonus and who earned it (staff). Default: from the
    program start (or 30 days back) to today."""
    frm, to_ = _incentive_range(from_, to)
    return _incentive_history(s, frm, to_)


@app.get("/incentive/history.csv")
def incentive_history_csv(from_: str = Query("", alias="from"), to: str = Query(""), _: User = Depends(require_staff),
                          s: Session = Depends(get_session)):
    """The same, as a CSV for payroll: one line per person per bonus day."""
    frm, to_ = _incentive_range(from_, to)
    h = _incentive_history(s, frm, to_)
    import csv, io
    buf = io.StringIO(); w = csv.writer(buf)
    w.writerow(["Date", "Yards", "Tier (CY)", "Bonus each", "Person", "Paid", "Notes"])
    for r in sorted(h["days"], key=lambda r: r["date"]):
        if r["bonus"] <= 0:
            continue
        for n in r["people"]:
            w.writerow([r["date"], r["yards"], r["tier"], f'{r["bonus"]:.2f}', n, "yes" if r["paid"] else "no", r["notes"]])
    w.writerow([]); w.writerow(["Person", "Bonus days", "Total", "Unpaid"])
    for p in h["people"]:
        w.writerow([p["name"], p["days"], f'{p["bonus"]:.2f}', f'{p["unpaid"]:.2f}'])
    from fastapi.responses import Response as _Resp
    return _Resp(content=buf.getvalue(), media_type="text/csv",
                 headers={"Content-Disposition": f'attachment; filename="bonus_{frm}_to_{to_}.csv"'})


class IncentiveExclusionIn(BaseModel):
    name: str
    note: Optional[str] = None
    kind: str = "person"               # "person": never gets the bonus; "customer": their yards don't count


@app.get("/incentive/exclusions")
def list_incentive_exclusions(_: User = Depends(require_staff), s: Session = Depends(get_session)):
    return {"names": [{"id": e.id, "name": e.name, "kind": e.kind or "person", "note": e.note or ""} for e in
                      sorted(s.exec(select(IncentiveExclusion)).all(), key=lambda e: e.name.lower())]}


@app.post("/incentive/exclusions")
def add_incentive_exclusion(body: IncentiveExclusionIn, user: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Add a name that never gets the bonus, or a customer whose yards don't
    count (staff). Applies to every day, past and future; a day's edited people
    list is left as it is."""
    n = (body.name or "").strip()
    kind = body.kind if body.kind in ("person", "customer") else "person"
    if not n:
        raise HTTPException(422, "Enter a name")
    if s.exec(select(IncentiveExclusion).where(IncentiveExclusion.name == n)).first():
        return {"ok": True, "name": n, "kind": kind}
    s.add(IncentiveExclusion(name=n, kind=kind, note=(body.note or "").strip() or None)); s.commit()
    print(f"POST /incentive/exclusions  {kind}: {n} by={user.email}")
    return {"ok": True, "name": n, "kind": kind}


@app.delete("/incentive/exclusions/{name}")
def remove_incentive_exclusion(name: str, user: User = Depends(require_staff), s: Session = Depends(get_session)):
    e = s.exec(select(IncentiveExclusion).where(IncentiveExclusion.name == name)).first()
    if e:
        s.delete(e); s.commit()
        print(f"DELETE /incentive/exclusions/{name} by={user.email}")
    return {"ok": True}


class IncentivePayoutIn(BaseModel):
    paid_on: str                       # the day the money went out
    through: str                       # last bonus day the payment covers
    notes: Optional[str] = None


@app.post("/incentive/payouts")
def record_incentive_payout(body: IncentivePayoutIn, user: User = Depends(require_staff), s: Session = Depends(get_session)):
    """"We paid the bonus on X, covering everything through Y." Marks every
    bonus day after the previous payout (or from the program start) through Y as
    paid on X, and keeps a payout record with the amount that covered (staff)."""
    for v in (body.paid_on, body.through):
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", v or ""):
            raise HTTPException(422, "Dates must be YYYY-MM-DD")
    prev = sorted(s.exec(select(IncentivePayout)).all(), key=lambda p: (p.through, p.id or 0))
    if prev and body.through <= prev[-1].through:
        raise HTTPException(422, f"Already paid through {prev[-1].through} — undo that payout first to re-do it")
    start = config.INCENTIVE_START if re.match(r"^\d{4}-\d{2}-\d{2}$", config.INCENTIVE_START or "") else body.through
    from_day = (date.fromisoformat(prev[-1].through) + timedelta(days=1)).isoformat() if prev else start
    if from_day > body.through:
        raise HTTPException(422, "Nothing to pay in that range")
    h = _incentive_history(s, from_day, body.through)
    paid_at = datetime.fromisoformat(body.paid_on + "T12:00:00")
    amount, n = 0.0, 0
    for r in h["days"]:
        if r["bonus"] <= 0:
            continue
        row = s.exec(select(IncentiveDay).where(IncentiveDay.date == r["date"])).first() or IncentiveDay(date=r["date"])
        row.paid = True; row.paid_at = paid_at
        s.add(row); amount += r["total"]; n += 1
    po = IncentivePayout(paid_on=body.paid_on, from_day=from_day, through=body.through, amount=round(amount, 2), days=n,
                         notes=(body.notes or "").strip() or None, created_by=user.email)
    s.add(po); s.commit(); s.refresh(po)
    print(f"POST /incentive/payouts  paid_on={po.paid_on} {po.from_day}..{po.through} ${po.amount} ({n} days) by={user.email}")
    return {"ok": True, "id": po.id, "paid_on": po.paid_on, "from_day": po.from_day, "through": po.through, "amount": po.amount, "days": n}


@app.delete("/incentive/payouts/{payout_id}")
def undo_incentive_payout(payout_id: int, user: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Undo the most recent payout: its days go back to unpaid (staff)."""
    po = s.get(IncentivePayout, payout_id)
    if not po:
        raise HTTPException(404, "No such payout")
    latest = sorted(s.exec(select(IncentivePayout)).all(), key=lambda p: (p.through, p.id or 0))[-1]
    if latest.id != po.id:
        raise HTTPException(422, "Only the most recent payout can be undone")
    for row in s.exec(select(IncentiveDay).where(IncentiveDay.date >= po.from_day, IncentiveDay.date <= po.through)).all():
        row.paid = False; row.paid_at = None; s.add(row)
    s.delete(po); s.commit()
    print(f"DELETE /incentive/payouts/{payout_id}  {po.from_day}..{po.through} undone by={user.email}")
    return {"ok": True}


class IncentiveDayIn(BaseModel):
    paid: Optional[bool] = None
    people: Optional[list] = None      # full list of names; [] = nobody; omit = leave as is
    reset_people: bool = False         # back to the automatic list
    notes: Optional[str] = None


@app.put("/incentive/days/{day}")
def set_incentive_day(day: str, body: IncentiveDayIn, user: User = Depends(require_staff), s: Session = Depends(get_session)):
    """Mark a bonus day paid / unpaid, correct who gets it, or add a note (staff)."""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
        raise HTTPException(422, "Bad date")
    row = s.exec(select(IncentiveDay).where(IncentiveDay.date == day)).first() or IncentiveDay(date=day)
    if body.paid is not None:
        row.paid = body.paid
        row.paid_at = datetime.utcnow() if body.paid else None
    if body.reset_people:
        row.people = None
    elif body.people is not None:
        names, seen = [], set()
        for n in body.people:
            n = str(n or "").strip()
            if n and n.lower() not in seen:
                seen.add(n.lower()); names.append(n)
        row.people = json.dumps(names)
    if body.notes is not None:
        row.notes = body.notes.strip() or None
    s.add(row); s.commit()
    print(f"PUT /incentive/days/{day}  paid={row.paid} people={row.people} by={user.email}")
    h = _incentive_history(s, day, day)
    return h["days"][0] if h["days"] else {"date": day, "paid": row.paid, "people": json.loads(row.people) if row.people else [], "notes": row.notes or ""}


def _incentive_active(day: str) -> bool:
    """The program pays out from INCENTIVE_START; earlier days are history only."""
    start = config.INCENTIVE_START if re.match(r"^\d{4}-\d{2}-\d{2}$", config.INCENTIVE_START or "") else ""
    return not start or day >= start


def _incentive_for(yards: float, tiers: list, active: bool = True) -> dict:
    if not active:
        top = tiers[-1] if tiers else None
        return {"yards": yards, "active": False,
                "tiers": [{"yards": t[0], "bonus": t[1], "hit": False} for t in tiers],
                "earned": 0.0, "next": None,
                "pct_of_top": round(min(100.0, yards / top[0] * 100.0), 1) if top else 0.0, "maxed": False}
    hit = [t for t in tiers if yards >= t[0]]
    nxt = next((t for t in tiers if yards < t[0]), None)
    earned = max((t[1] for t in hit), default=0.0)     # tiers step up: the top one reached is the bonus
    top = tiers[-1] if tiers else None
    return {
        "yards": yards, "active": True,
        "tiers": [{"yards": t[0], "bonus": t[1], "hit": yards >= t[0]} for t in tiers],
        "earned": earned,
        "next": ({"yards": nxt[0], "bonus": nxt[1], "remaining": round(nxt[0] - yards, 2),
                  "pct": round(min(100.0, yards / nxt[0] * 100.0), 1)} if nxt else None),
        "pct_of_top": round(min(100.0, yards / top[0] * 100.0), 1) if top else 0.0,
        "maxed": bool(top) and yards >= top[0],
    }


@app.get("/terms")
def delivery_terms():
    """The delivery terms printed on every ticket — shown to the customer at the
    moment they sign on the driver's tablet, so the screen and the paper agree.
    Public: no customer data, just the boilerplate."""
    from .ticketgen.delivery_ticket import TERMS, WARNING
    return {"terms": TERMS, "warning": WARNING}


@app.get("/incentive/today")
def incentive_today(date_: str = Query("", alias="date"), user: User = Depends(get_current_user),
                    s: Session = Depends(get_session)):
    """Progress toward the daily yardage bonus — for the driver app and the
    dispatch board (drivers and staff). Today by default; ?date=YYYY-MM-DD for
    another day. Also the last 7 days so everyone can see the run of days."""
    if user.role not in ("driver", "staff"):
        raise HTTPException(403, "Driver or staff access required")
    tiers = _incentive_tiers()
    today = _business_today()
    day = date_ if re.match(r"^\d{4}-\d{2}-\d{2}$", date_ or "") else today.isoformat()
    yards_all = _yards_on_day(s, day, counting_only=False)
    out = {"date": day, "is_today": day == today.isoformat(), "start": config.INCENTIVE_START,
           **_incentive_for(_yards_on_day(s, day), tiers, _incentive_active(day))}
    out["yards_all"] = yards_all                                   # everything poured, P&L included (the board's chip)
    out["excluded_yards"] = round(yards_all - out["yards"], 2)     # what didn't count
    out["excluded_customers"] = _incentive_exclusions(s, "customer")
    out["pickup_customers"] = _pickup_customers()
    week = []
    for i in range(6, -1, -1):
        d = (today - timedelta(days=i)).isoformat()
        y = _yards_on_day(s, d)
        act = _incentive_active(d)
        week.append({"date": d, "yards": y, "active": act, "earned": _incentive_for(y, tiers, act)["earned"]})
    out["week"] = week
    return out


def _driver_roster(s: Session) -> dict:
    """lowercased name -> display name for Aussieblock's own drivers: the name-only
    roster plus driver logins (their name lives in User.company). Anyone else on a
    load (a third-party hauler's driver) isn't in the bonus program."""
    names = {}
    for d in s.exec(select(Driver)).all():
        if (d.name or "").strip():
            names[d.name.strip().lower()] = d.name.strip()
    for u in s.exec(select(User).where(User.role == "driver")).all():
        if (u.company or "").strip():
            names.setdefault(u.company.strip().lower(), u.company.strip())
    return names


@app.get("/incentive/report")
def incentive_report(frm: Optional[str] = Query(None, alias="from"), to: Optional[str] = Query(None),
                     _: User = Depends(require_finance), s: Session = Depends(get_session)):
    """Bonus history for a date window (yyyy-mm-dd, inclusive): each day the plant
    poured, the tier it hit, and who earned the per-person bonus — the drivers who
    ran loads that day and the batch plant operators on the clock — plus totals per
    person so the office can pay it out with payroll. Same yard count as the live
    bar (_yards_on_day). Default window: the current Mon–Sun pay week."""
    today = _business_today()
    ok = lambda v: bool(re.match(r"^\d{4}-\d{2}-\d{2}$", v or ""))
    start_d = datetime.strptime(frm, "%Y-%m-%d").date() if ok(frm) else today - timedelta(days=today.weekday())
    end_d = datetime.strptime(to, "%Y-%m-%d").date() if ok(to) else today
    if end_d < start_d:
        start_d, end_d = end_d, start_d
    if (end_d - start_d).days > 400:
        raise HTTPException(400, "Pick a window of about a year or less")
    lo, hi = start_d.isoformat(), end_d.isoformat()
    tiers = _incentive_tiers()
    roster = _driver_roster(s)

    # Yards + drivers per day, from the same orders the live bar counts.
    per_day: dict = {}
    for o in s.exec(select(Order).where(Order.status.in_(_IN_FLIGHT_STATUSES | {"complete"}))).all():
        d = (o.scheduled_for or "").strip()
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
            d = (o.completed_at or "")[:10]
        if not (lo <= d <= hi):
            continue
        rec = per_day.setdefault(d, {"yards": 0.0, "drivers": set()})
        b = _batched_yards(o, s)
        if b > 0:
            rec["yards"] += b
        elif o.status == "complete":
            rec["yards"] += pricing._num(o.qty)
        loads = s.exec(select(Load).where(Load.order_id == o.id)).all()
        went = [ld for ld in loads if ld.status in (_IN_FLIGHT_STATUSES | {"complete"})]
        for name in ([ld.driver for ld in went] if loads else [o.driver]):
            if (name or "").strip():
                rec["drivers"].add(name.strip())

    # Batch plant operators on the clock each day (plant-kind employees).
    plant = {e.id: e.name for e in s.exec(select(Employee).where(Employee.kind == "plant")).all()}
    ops: dict = {}
    if plant:
        pad_lo = datetime.combine(start_d - timedelta(days=1), datetime.min.time())
        pad_hi = datetime.combine(end_d + timedelta(days=2), datetime.min.time())
        for te in s.exec(select(TimeEntry).where(TimeEntry.clock_in >= pad_lo, TimeEntry.clock_in < pad_hi)).all():
            if te.employee_id not in plant:
                continue
            d = _utc_to_biz_date(te.clock_in).isoformat()
            if lo <= d <= hi:
                ops.setdefault(d, set()).add(plant[te.employee_id])

    days, people = [], {}
    for d in sorted(set(per_day) | set(ops)):
        rec = per_day.get(d, {"yards": 0.0, "drivers": set()})
        yards = round(rec["yards"], 2)
        inc = _incentive_for(yards, tiers, _incentive_active(d))
        ours = sorted({roster[n.lower()] for n in rec["drivers"] if n.lower() in roster})
        others = sorted(n for n in rec["drivers"] if n.lower() not in roster)
        operators = sorted(ops.get(d, set()))
        earned = inc["earned"]
        tier = max((t["yards"] for t in inc["tiers"] if t["hit"]), default=None) if inc["active"] else None
        earners = ([(n, "Driver") for n in ours] + [(n, "Plant operator") for n in operators]) if earned > 0 else []
        for n, role in earners:
            p = people.setdefault((n.lower(), role), {"name": n, "role": role, "days": 0, "total": 0.0, "dates": []})
            p["days"] += 1
            p["total"] += earned
            p["dates"].append(d)
        if yards <= 0 and not earners:
            continue
        days.append({"date": d, "yards": yards, "active": inc["active"], "tier_yards": tier,
                     "earned": earned, "drivers": ours, "other_drivers": others, "operators": operators,
                     "payout": round(earned * len(earners), 2),
                     "no_operator": earned > 0 and not operators})
    plist = sorted(people.values(), key=lambda p: (-p["total"], p["role"], p["name"]))
    for p in plist:
        p["total"] = round(p["total"], 2)
    return {
        "from": lo, "to": hi, "start": config.INCENTIVE_START,
        "tiers": [{"yards": t[0], "bonus": t[1]} for t in tiers],
        "days": days, "people": plist,
        "totals": {"yards": round(sum(x["yards"] for x in days), 2),
                   "days_poured": sum(1 for x in days if x["yards"] > 0),
                   "days_hit": sum(1 for x in days if x["earned"] > 0),
                   "payout": round(sum(x["payout"] for x in days), 2)},
    }


# ── Profit (P&L by poured yardage) ───────────────────────────────────────────
# Net profit for a day or date range, built from what the app already knows:
#   revenue  = what customers are billed (pre-tax subtotal) for the ACTUAL yards
#              poured on completed orders in the window — same pricing as Costs;
#   costs    = materials batched (Materials tracker: ticket actuals × $/unit),
#              hauling paid out to third-party haulers (Costs "to hauler"),
#              fuel (fills × $/gal), and aggregate haul-in from weight tickets.
# Orders are placed in the window by their scheduled (pour) date, like the Costs
# screen; materials and fuel by the date they were used/filled.

def _fuel_cost_in_window(s: Session, sheet: dict, frm: str, to: str) -> dict:
    """Fuel fills in the window × the sheet's $/gal, by day and in total."""
    by_day, total_gal, total_cost = {}, 0.0, 0.0
    for t in s.exec(select(FuelTransaction)).all():
        d = t.occurred_at.date().isoformat() if t.occurred_at else ""
        if not d or (frm and d < frm) or (to and d > to):
            continue
        gal = t.gallons or 0.0
        cost = gal * pricing.fuel_price_for(sheet, t.fuel_type)
        by_day[d] = round(by_day.get(d, 0.0) + cost, 2)
        total_gal += gal; total_cost += cost
    return {"gallons": round(total_gal, 1), "cost": round(total_cost, 2), "by_day": by_day}


def _profit_window(frm, to):
    frm = (frm or "").strip() or None
    to = (to or "").strip() or None
    for v in (frm, to):
        if v:
            try:
                datetime.strptime(v, "%Y-%m-%d")
            except ValueError:
                raise HTTPException(422, "Dates must be YYYY-MM-DD.")
    return frm, to


@app.get("/profit")
def profit_summary(_: User = Depends(require_finance), s: Session = Depends(get_session),
                   frm: Optional[str] = Query(None, alias="from"), to: Optional[str] = Query(None)):
    """Net profit for a date window (yyyy-mm-dd, inclusive; blank = all time).
    Returns totals, a per-day breakdown, the orders that make up the revenue, the
    materials that make up the material cost, and hauling by hauler."""
    frm, to = _profit_window(frm, to)
    return _profit_data(s, frm, to)


@app.get("/profit/report.pdf")
def profit_report_pdf(_: User = Depends(require_finance), s: Session = Depends(get_session),
                      frm: Optional[str] = Query(None, alias="from"), to: Optional[str] = Query(None)):
    """The same figures as GET /profit laid out as a ONE-PAGE Letter PDF — the
    margin report for a day or range, ready to print or email."""
    frm, to = _profit_window(frm, to)
    data = _profit_data(s, frm, to)
    try:
        company = ticket_convert._cfg().get("company") or {}
    except Exception:   # noqa: BLE001
        company = {}
    # Rendered fresh every time into a scratch folder on the data disk (one file
    # per window; overwritten on the next request for the same window).
    rdir = config.data_path("reports")
    os.makedirs(rdir, exist_ok=True)
    out = os.path.join(rdir, f"profit-{frm or 'all'}-{to or 'all'}.pdf")
    _profit_pdf.render_profit_report(data, out, company=company,
                                     generated_at=datetime.now(_BIZ_TZ) if _BIZ_TZ else datetime.now())
    label = f"{frm}_to_{to}" if frm and to and frm != to else (frm or "all-time")
    return FileResponse(out, media_type="application/pdf", filename=f"aussieblock-margin-{label}.pdf")


_EST_FIELD = {"cement": "cement_lb_yd", "slag": "slag_lb_yd"}


def _order_material_lines(o: Order, s: Session, mats: list, designs: list, day: str = None):
    """What one completed order consumed, per tracked material: {name: {used (in the
    material's unit), cost, delivery, estimated, unit, cost_rate, haul_rate}} plus
    whether the mix is unmapped (no cement/slag weights AND no mix design). Actuals
    come from the order's batch ticket(s) — the order's own and every load's — with
    the mix-design lb/yd estimate standing in for cement/slag when no ticket has
    weights, exactly as the Materials tracker does."""
    actuals = _ticket_actuals(o, s)
    yds = pricing._num(_billable_yards(o, s))
    design = _design_for(o.mix, designs) if yds > 0 else None
    out = {}
    for m in mats:
        key, unit, to_ton = _MATERIAL_SPEC.get(m.name, ("", m.unit or "ton", (m.unit or "ton") == "ton"))
        if not key:
            continue
        a = pricing._num(actuals.get(key))
        est = (yds * (getattr(design, _EST_FIELD[key]) or 0)
               if (not a and m.track_inventory and key in _EST_FIELD and design and yds > 0) else 0.0)
        native = a + est
        if native <= 0:
            continue
        used = native * (TONS_PER_LB if to_ton else 1.0)
        rate = _cost_rate_on(m, day)   # the pour day's $/unit (a price change isn't back-dated)
        out[m.name] = {"unit": unit, "cost_rate": rate, "haul_rate": (m.haul_rate or 0.0) if unit == "ton" else 0.0,
                       "used": used, "cost": used * rate,
                       "delivery": used * (m.haul_rate or 0.0) if unit == "ton" else 0.0,
                       "estimated": est > 0}
    is_unmapped = yds > 0 and not actuals.get("cement") and not actuals.get("slag") and design is None
    return out, is_unmapped


def _profit_data(s: Session, frm, to) -> dict:
    """Build the profit payload (see profit_summary). Shared by the JSON route and
    the one-page PDF report so both always agree to the cent."""
    sheet = pricing.load_sheet()
    key_name = {spec[0]: name for name, spec in _MATERIAL_SPEC.items()}

    # Place each completed order on its pour date. Normally scheduled_for (an ISO
    # date, as the Costs screen uses); a legacy "today"/"tomorrow" value falls back
    # to the day it was completed.
    def _pour_date(o: Order) -> str:
        d = (o.scheduled_for or "").strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}$", d):
            return d
        return (o.completed_at or "")[:10] or _business_today().isoformat()
    in_window = [o for o in s.exec(select(Order).where(Order.status == "complete")).all()
                 if (not frm or _pour_date(o) >= frm) and (not to or _pour_date(o) <= to)]
    # Only orders with concrete actually batched count: loads with yards, or a
    # batch ticket with delivered yards. An order marked Complete with nothing
    # batched (closed out by hand, rescheduled after the fact) would otherwise be
    # billed at its ORDERED quantity and invent revenue on a day with no
    # production. Those are listed separately so the office can see them.
    orders, unbatched = [], []
    for o in in_window:
        if _batched_yards(o, s) > 0:
            orders.append(o)
        else:
            unbatched.append({"ref": o.ref, "when": _pour_date(o), "site": o.site, "mix": o.mix,
                              "qty": pricing._num(o.qty), "customer_id": o.customer_id})

    # Prefetch any missing road mileages in parallel (same trick as the Costs bulk
    # pricing) so haul figures are right the first time this is opened.
    need = sorted({o.site for o in orders if o.mileage is None and o.site})
    if need:
        miles = {}
        with ThreadPoolExecutor(max_workers=min(16, len(need))) as ex:
            futs = {ex.submit(pricing.road_miles, site): site for site in need}
            try:
                for fut in as_completed(futs, timeout=12):
                    try:
                        miles[futs[fut]] = fut.result()
                    except Exception:   # noqa: BLE001
                        pass
            except TimeoutError:
                pass
        changed = False
        for o in orders:
            if o.mileage is None and miles.get(o.site) is not None:
                o.mileage = miles[o.site]; s.add(o); changed = True
        if changed:
            s.commit()

    cust_names = {c.id: c.name for c in s.exec(select(Customer)).all()}
    for u in unbatched:
        u["customer"] = cust_names.get(u.pop("customer_id"), "")
    unbatched.sort(key=lambda u: (u["when"], u["ref"]), reverse=True)
    days: dict = {}
    haulers: dict = {}
    rows = []
    missing_mileage = 0
    for o in orders:
        try:
            p = _pricing_for(o, s, sheet, key_name, compute_miles=False)
        except Exception as e:   # noqa: BLE001 — one bad order must not blank the whole report
            print(f"profit: pricing {o.ref} failed:", e)
            continue
        cp = p.get("customer") or {}
        yards = pricing._num(p.get("billed_qty"))
        revenue = round(pricing._num(cp.get("subtotal")), 2)      # pre-tax: sales tax is passed through
        tax = round(pricing._num(cp.get("tax")), 2)
        hauling = round(sum(pricing._num(e.get("total")) for e in (p.get("hauler_split") or {}).values()), 2)
        if o.mileage is None and o.site:
            missing_mileage += 1
        for h, e in (p.get("hauler_split") or {}).items():
            b = haulers.setdefault(h, {"hauler": h, "yards": 0.0, "total": 0.0, "orders": 0})
            b["yards"] += pricing._num(e.get("yards")); b["total"] += pricing._num(e.get("total")); b["orders"] += 1
        cust = cust_names.get(o.customer_id, "")
        rows.append({"ref": o.ref, "when": _pour_date(o), "customer": cust, "site": o.site, "mix": o.mix,
                     "project": o.project, "yards": yards, "revenue": revenue, "tax": tax, "hauling": hauling,
                     "unit_price": pricing._num(cp.get("unit_price")), "is_pour": bool(o.qty and pricing._num(o.qty) > 10),
                     "self_haul": bool((p.get("delivery") or {}).get("self_haul"))})
        d = days.setdefault(_pour_date(o), {"date": _pour_date(o), "orders": 0, "yards": 0.0,
                                                     "revenue": 0.0, "hauling": 0.0, "materials": 0.0,
                                                     "aggregate_delivery": 0.0, "fuel": 0.0})
        d["orders"] += 1; d["yards"] += yards; d["revenue"] += revenue; d["hauling"] += hauling
    s.commit()   # persist any mileage cached by pricing

    # Materials: costed on EXACTLY the orders that make up the revenue — for each
    # completed order in the window, the tons batched into it (ticket actuals across
    # the order and its loads; mix-design estimate for cement/slag when a ticket has
    # no weights) × $/unit at the pit, plus for the aggregates the delivery of those
    # same tons (× the material's $/ton haul rate). Keying materials off the same
    # orders as revenue is what keeps a day's margin honest: nothing poured on
    # another day, and no in-flight pour, can land in this window.
    mats_all = sorted(s.exec(select(Material)).all(),
                      key=lambda m: next((i for i, d in enumerate(DEFAULT_MATERIALS) if d["name"] == m.name), 99))
    designs = s.exec(select(MixDesign)).all()
    mat_tot: dict = {}    # name -> {used, cost, delivery, estimated, unit, cost_rate, haul_rate}
    unmapped: dict = {}
    for r in rows:
        o = next((x for x in orders if x.ref == r["ref"]), None)
        if o is None:
            continue
        lines, is_unmapped = _order_material_lines(o, s, mats_all, designs, day=_pour_date(o))
        d = days.get(_pour_date(o))
        for name, ln in lines.items():
            t = mat_tot.setdefault(name, {"name": name, "unit": ln["unit"], "cost_rate": ln["cost_rate"], "haul_rate": ln["haul_rate"],
                                          "used": 0.0, "cost": 0.0, "delivery": 0.0, "estimated": False})
            t["used"] += ln["used"]; t["cost"] += ln["cost"]; t["delivery"] += ln["delivery"]; t["estimated"] |= ln["estimated"]
            # A window spanning a price change shows the blended $/unit actually paid.
            t["cost_rate"] = (t["cost"] / t["used"]) if t["used"] else ln["cost_rate"]
            if d is not None:
                d["materials"] += ln["cost"]; d["aggregate_delivery"] += ln["delivery"]
        r["materials"] = round(sum(ln["cost"] for ln in lines.values()), 2)
        r["aggregate_delivery"] = round(sum(ln["delivery"] for ln in lines.values()), 2)
        if is_unmapped:
            unmapped[o.mix] = round(unmapped.get(o.mix, 0.0) + r["yards"], 2)
    material_cost = round(sum(t["cost"] for t in mat_tot.values()), 2)
    agg_delivery = round(sum(t["delivery"] for t in mat_tot.values()), 2)
    for dk in days:
        days[dk]["materials"] = round(days[dk]["materials"], 2)
        days[dk]["aggregate_delivery"] = round(days[dk]["aggregate_delivery"], 2)
    day_keys = sorted(k for k in days if k != "—")

    yards_total = round(sum(r["yards"] for r in rows), 2)

    # Fuel: a truck fills every few days, so charging fills to the day they happen
    # swings a daily margin wildly. Allocate instead at the fleet's $/CY over the
    # 30 days ending at the window (fills ÷ yards poured), applied to the yards in
    # the window. The actual fills inside the window are reported for reference.
    end_day = to or _business_today().isoformat()
    trail_from = (datetime.strptime(end_day, "%Y-%m-%d").date() - timedelta(days=29)).isoformat()
    trail_fuel = _fuel_cost_in_window(s, sheet, trail_from, end_day)
    trail_yards = 0.0
    for o in s.exec(select(Order).where(Order.status == "complete")).all():
        if trail_from <= _pour_date(o) <= end_day:
            trail_yards += _batched_yards(o, s)      # same rule as revenue: only what was batched
    fuel_rate = round(trail_fuel["cost"] / trail_yards, 4) if trail_yards > 0 else 0.0
    fuel_total = round(yards_total * fuel_rate, 2)
    for dk in day_keys:
        days[dk]["fuel"] = round(days[dk]["yards"] * fuel_rate, 2)
    fuel_fills = _fuel_cost_in_window(s, sheet, frm, to)

    # Aggregate weight tickets in the window — the purchase/inventory record. Shown
    # for reference only: gravel/sand and their delivery are costed above as the
    # tons are BATCHED, so counting the tickets here would double count.
    wq = select(WeightTicket)
    if frm:
        wq = wq.where(WeightTicket.ticket_date >= frm)
    if to:
        wq = wq.where(WeightTicket.ticket_date <= to)
    wt_loads = 0; wt_haul = wt_material = wt_tons = 0.0
    for t in s.exec(wq).all():
        mc, hc = _wt_costs(t)
        wt_loads += 1; wt_haul += hc; wt_material += mc; wt_tons += pricing._num(t.net_tons)

    revenue_total = round(sum(r["revenue"] for r in rows), 2)
    hauling_total = round(sum(r["hauling"] for r in rows), 2)
    costs_total = round(material_cost + agg_delivery + hauling_total + fuel_total, 2)
    profit = round(revenue_total - costs_total, 2)

    day_rows = []
    for dk in sorted(days, reverse=True):
        d = days[dk]
        d["yards"] = round(d["yards"], 2); d["revenue"] = round(d["revenue"], 2); d["hauling"] = round(d["hauling"], 2)
        d["costs"] = round(d["materials"] + d["aggregate_delivery"] + d["hauling"] + d["fuel"], 2)
        d["profit"] = round(d["revenue"] - d["costs"], 2)
        day_rows.append(d)
    rows.sort(key=lambda r: (r["when"] or "", r["ref"]), reverse=True)
    hauler_rows = sorted(({**b, "yards": round(b["yards"], 2), "total": round(b["total"], 2)} for b in haulers.values()),
                         key=lambda b: -b["total"])
    return {
        "from": frm, "to": to,
        "totals": {
            "orders": len(rows), "yards": yards_total,
            "revenue": revenue_total, "tax_collected": round(sum(r["tax"] for r in rows), 2),
            "materials": material_cost, "aggregate_delivery": agg_delivery,
            "hauling": hauling_total, "fuel": fuel_total,
            "fuel_rate_per_yd": fuel_rate, "fuel_trailing_days": 30,
            "fuel_fills": {"gallons": fuel_fills["gallons"], "cost": fuel_fills["cost"]},   # actual fills in window (reference)
            "weight_tickets": {"loads": wt_loads, "tons": round(wt_tons, 2), "material_cost": round(wt_material, 2),
                               "haul_cost": round(wt_haul, 2)},                                # purchases in window (reference)
            "costs": costs_total, "profit": profit,
            "margin_pct": round(profit / revenue_total * 100.0, 1) if revenue_total else None,
            "per_yd": {"revenue": round(revenue_total / yards_total, 2) if yards_total else None,
                       "costs": round(costs_total / yards_total, 2) if yards_total else None,
                       "profit": round(profit / yards_total, 2) if yards_total else None},
        },
        "days": day_rows,
        "orders": rows,
        "materials": [{**t, "used": round(t["used"], 2), "cost": round(t["cost"], 2), "delivery": round(t["delivery"], 2)}
                      for t in mat_tot.values() if t["used"] > 0],
        "haulers": hauler_rows,
        "notes": {"missing_mileage": missing_mileage,
                  "unmapped_mixes": [{"mix": k, "yards": v} for k, v in sorted(unmapped.items())],
                  "unbatched": unbatched},     # completed in the window with nothing batched — not counted
    }
