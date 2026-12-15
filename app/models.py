"""Database models. SQLModel gives us tables + validation in one place."""
from typing import Optional
from datetime import datetime
from sqlmodel import SQLModel, Field


class User(SQLModel, table=True):
    """A login. `role` decides what they can see:
      • "customer" — scoped to their own Customer (via customer_id).
      • "staff"    — office/dispatch; sees everything.
      • "sales"    — a salesperson: every customer's orders + the price list,
                     and can place orders. No board, costs, billing or logins.
    Passwords are never stored raw — only the PBKDF2 hash (see app/auth.py)."""
    id: Optional[int] = Field(default=None, primary_key=True)
    email: str = Field(index=True, unique=True)
    password_hash: str
    role: str = "customer"                       # "customer" | "staff" | "sales" | "worker" | "driver" | "kiosk"
    customer_id: Optional[int] = Field(default=None, foreign_key="customer.id")
    phone: Optional[str] = None                  # for worker logins, so they can be texted their login
    # For a "driver" login, `company` holds the driver's NAME as it appears in
    # Order.driver (e.g. "Rodney") — that's how their deliveries are matched.
    company: Optional[str] = None                # worker's employer / who they work for (label only, not access)
    project: Optional[str] = None                # worker's current project/job (label only)
    # Driver tablet convenience login: a 4–6 digit PIN the driver types to sign in
    # (no email/password). Stored as-is so the office can view/reissue it, same as
    # the fuel-pump PIN. Unique among driver logins so a PIN identifies one driver.
    login_pin: Optional[str] = None


class Customer(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    acct_no: str
    terms: str = "Net 10"
    credit_limit: float = 0.0
    contact: str = ""
    email: Optional[str] = None                  # billing email (from QuickBooks); pre-fills the login form
    # QuickBooks Customer Id — the stable join key the A/R sync matches on.
    # Stable across renames/punctuation; set by the customer importer.
    qbo_id: Optional[str] = Field(default=None, index=True)
    # COD: this customer must pay before delivery; their orders require prepayment.
    cod: bool = False


class Truck(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    label: str                                  # e.g. "Truck 14"
    gps_device_id: Optional[str] = None         # maps to a One Step GPS device
    # FluidSecure (Graco) vehicle number — attaches fuel fills pulled from
    # FluidSecure to this truck. Optional; fill it in to start tracking fuel.
    fluidsecure_vehicle_id: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    heading: Optional[float] = None             # degrees, 0 = north
    updated_at: Optional[datetime] = None
    notes: Optional[str] = None                 # free-form (driver, capacity, maintenance…)
    # What the truck hauls: "mixer" (ready-mix, can carry concrete orders) or
    # "aggregate" (rock/sand hauler — tracked for GPS/fuel, never put on a pour).
    kind: str = "mixer"
    # GPS mileage. The office enters the dash reading once (odo_baseline, at
    # odo_baseline_at); from then on the poller adds up the miles the tracker sees
    # (gps_miles), so the app's odometer = baseline + gps_miles. Pre-fills the
    # driver's fuel-fill mileage and checks what they type against it.
    odo_baseline: Optional[float] = None
    odo_baseline_at: Optional[datetime] = None
    gps_miles: float = 0.0
    gps_odometer_reported: Optional[float] = None   # an odometer figure the GPS platform itself reports, if any (raw, units as sent)
    # internal: phase used only by the mock simulator
    mock_phase: float = 0.0


class Order(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    ref: str                                    # e.g. "AB-24817"
    customer_id: int = Field(foreign_key="customer.id")
    site: str
    mix: str
    qty: str
    scheduled_for: str                          # "today" / "tomorrow" / a date
    time: str
    status: str = "scheduled"                   # requested|scheduled|batched|enroute|onsite|complete
    truck_id: Optional[int] = Field(default=None, foreign_key="truck.id")
    driver: Optional[str] = None                 # assigned driver name (Rodney/Brandon/Henry)
    progress: float = 0.0                       # 0..1 along the route
    notes: Optional[str] = None                 # customer's delivery instructions (optional)
    slump: Optional[str] = None                 # e.g. '5"'
    admixtures: Optional[str] = None            # comma-joined, e.g. "Fiber, Color"
    hauler: Optional[str] = None                # trucking co. hauling the load (LGTZ/P&L/RAY)
    mileage: Optional[float] = None             # road miles yard→job (auto, staff-overridable)
    # Exact job-site coordinates, LEARNED from where the truck actually parked when
    # the order went On site (overrides the often-inaccurate address geocode for
    # arrival detection; reused for the same customer+site on future orders).
    site_lat: Optional[float] = None
    site_lng: Optional[float] = None
    price_override: Optional[float] = None      # staff-set custom $/yd unit price (any status, incl. complete)
    fiber_rate: Optional[float] = None          # staff-set custom fiber $/lb for this order (blank = price-sheet rate)
    use_for: Optional[str] = None               # what the concrete is for (slab, curbs, …)
    project: Optional[str] = None               # optional project / job name or reference
    batch_ticket: Optional[str] = None          # stored PDF filename once a batch ticket is uploaded
    # Full delivered batch-ticket, as a JSON string: every field on the paper
    # ticket (plant, air, load, ordered/delivered, water reducer, retarder, the
    # four times, inspector, the Rock/Sand/Cement/Air/Water mix-design grid,
    # pricing, received-by). Lets the app hold a complete digital copy.
    batch_data: Optional[str] = None
    # Light/print-friendly version of the batch ticket (the on-screen one is dark
    # to match the app; this is what the "Print" button serves).
    batch_ticket_print: Optional[str] = None
    # Where the auto-branding of the uploaded scan has got to: "branding" while the
    # vision conversion runs in the background, then "ready", or "failed" when the
    # original is all we could keep. None on tickets uploaded before this existed.
    batch_status: Optional[str] = None
    archived: bool = False                       # staff hid this completed order from the default lists
    # COD / prepay: when required, the order can't be dispatched until paid.
    prepay_required: bool = False
    prepay_amount: Optional[float] = None       # load total staff set
    prepay_invoice_id: Optional[str] = None     # QuickBooks invoice created for the prepayment
    prepaid: bool = False
    # Proof of delivery — the customer's on-site sign-off captured by the driver.
    signed_by: Optional[str] = None             # printed name of who signed for it
    signature: Optional[str] = None             # stored signature image filename
    signed_at: Optional[str] = None             # ISO timestamp of the sign-off
    water_added: Optional[str] = None           # gallons of water added on site (driver records at sign-off)
    # On-site water (gal) totalled from the truck's mixer sensor, frozen onto the
    # order when it's completed. Shown on the batch ticket. None = not captured yet.
    mixer_water_gal: Optional[float] = None
    # Total drum revolutions for this load, from the truck's drum-rotation sensor,
    # frozen onto the order at completion. Shown on the batch ticket (TxDOT). None = not captured.
    mixer_total_revs: Optional[int] = None
    # First-batch concrete temperature (°F) from the truck's mixer temp sensor,
    # frozen onto the order at completion. Shown on the batch ticket. None = not captured.
    mixer_temp_f: Optional[float] = None
    # TxDOT temp-rise pair: the mixer concrete temp stamped the moment the order goes
    # EN ROUTE and again when it goes POURING, so the ticket shows the rise. Only trucks
    # with a live temp probe (currently RTS 7329) populate these. None = not captured.
    mixer_temp_enroute_f: Optional[float] = None
    mixer_temp_pour_f: Optional[float] = None
    completed_at: Optional[str] = None           # ISO date the order was marked complete (drives material draw-down)
    driver_notes: Optional[str] = None           # free notes the driver records on site (visible to dispatch)
    # On-site clock for standby billing: stamped when the truck reaches the job
    # (status -> onsite) and when it leaves (status -> returning/complete). For a
    # single delivery the times live here; for a pour they live on each Load.
    onsite_at: Optional[datetime] = None
    departed_at: Optional[datetime] = None


class Invoice(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    number: str                                 # e.g. "INV-10428"
    customer_id: int = Field(foreign_key="customer.id")
    date: str
    amount: float
    status: str                                 # paid|due|overdue
    order_ref: Optional[str] = None
    # QuickBooks Invoice Id — lets us fetch a fresh customer-payable hosted link
    # (InvoiceLink) on demand for the "Make a payment" flow. Set by the A/R sync.
    qbo_invoice_id: Optional[str] = None


class Message(SQLModel, table=True):
    """A dispatch ↔ driver chat message. `driver` (the driver's name) is the thread
    key; `from_dispatch` marks direction. The read flags drive the unread badges on
    each side. Auto-created via create_all — no migration needed."""
    id: Optional[int] = Field(default=None, primary_key=True)
    driver: str = Field(index=True)            # thread = one driver
    from_dispatch: bool = True                 # True dispatch→driver, False driver→dispatch
    body: str = ""                             # may be empty when only a photo is sent
    image: Optional[str] = None                # filename of an attached photo, if any
    sender: Optional[str] = None               # display name (staff email or driver)
    image: Optional[str] = None                # filename of an attached photo (in the message_photos dir)
    created_at: datetime = Field(default_factory=datetime.utcnow)
    read_by_driver: bool = False
    read_by_dispatch: bool = False


class InvoicePaidOverride(SQLModel, table=True):
    """Staff manually marked this invoice paid in the app, independent of QuickBooks.
    Kept in its OWN table (keyed by invoice number) so the A/R mirror-sync — which
    deletes and re-adds every QuickBooks-sourced Invoice row — can't wipe the
    override. Billing treats a matching invoice number as paid (drops it from the
    owed balance). Removing the row undoes it."""
    id: Optional[int] = Field(default=None, primary_key=True)
    number: str = Field(index=True, unique=True)     # invoice number, e.g. "INV-10428"
    marked_at: datetime = Field(default_factory=datetime.utcnow)
    by: Optional[str] = None                          # staff email who marked it paid


class PlusLoadRequest(SQLModel, table=True):
    """A customer tapping 'Request plus load' in the app writes one of these.
    Your office/dispatch dashboard reads them — this is the feed-back-to-office link."""
    id: Optional[int] = Field(default=None, primary_key=True)
    order_id: int = Field(foreign_key="order.id")
    created_at: datetime = Field(default_factory=datetime.utcnow)
    note: str = ""
    handled: bool = False


class Load(SQLModel, table=True):
    """One truck-load of a continuous pour (orders over 10 yd³ are split into ~10-yd
    loads). Each load tracks its own truck, driver, status and batch ticket so a big
    pour is one card on the board with the loads tucked inside."""
    id: Optional[int] = Field(default=None, primary_key=True)
    order_id: int = Field(foreign_key="order.id")
    seq: int                                     # load number within the pour (1,2,3…)
    qty: str                                     # yards on this load, e.g. "10" or "5"
    truck_id: Optional[int] = Field(default=None, foreign_key="truck.id")
    driver: Optional[str] = None
    status: str = "scheduled"                    # same stages as an order
    progress: float = 0.0
    batch_ticket: Optional[str] = None           # this load's branded ticket filename
    batch_data: Optional[str] = None             # parsed protocol weights (JSON) for the silo tracker
    batch_status: Optional[str] = None           # "branding" | "ready" | "failed" (see Order.batch_status)
    # Per-load proof of delivery — the customer signs off each truck as it's poured.
    signed_by: Optional[str] = None              # printed name of who signed for this load
    signature: Optional[str] = None              # stored signature image filename
    signed_at: Optional[str] = None              # ISO timestamp of the sign-off
    water_added: Optional[str] = None            # gallons of water added on site for this load
    # TxDOT temp-rise pair for THIS load's truck (en route + pouring). Same idea as
    # the Order fields; used on the per-load pour ticket. Only a temp-probe truck
    # (RTS 7329) populates them.
    mixer_temp_enroute_f: Optional[float] = None
    mixer_temp_pour_f: Optional[float] = None
    # On-site clock for standby billing (this truck/load): stamped on -> onsite
    # and -> returning/complete.
    onsite_at: Optional[datetime] = None
    departed_at: Optional[datetime] = None


class FuelTransaction(SQLModel, table=True):
    """One fuel/fluid dispense pulled from FluidSecure (Graco). De-duplicated on
    `external_id` so re-pulling the rolling window never double-counts a fill.
    Matched to a Truck by FluidSecure vehicle number (Truck.fluidsecure_vehicle_id);
    `truck_id` stays None for a vehicle no truck is mapped to yet."""
    id: Optional[int] = Field(default=None, primary_key=True)
    external_id: str = Field(index=True, unique=True)   # FluidSecure transaction id, or a synthesized key
    truck_id: Optional[int] = Field(default=None, foreign_key="truck.id")
    vehicle_no: Optional[str] = None                    # FluidSecure vehicle number as reported
    gallons: Optional[float] = None                     # quantity dispensed
    fuel_type: Optional[str] = None                     # e.g. "Diesel", "DEF"
    odometer: Optional[float] = None                    # odometer/hours entered at the pump
    odometer_gps: Optional[float] = None                # the truck's GPS odometer at the time of the fill (baseline + GPS miles)
    # Sanity check on the typed odometer: None = fine; "out_of_sequence" = lower than
    # the previous fill; "jump" = implausibly far past the previous fill; "off_gps" =
    # more than 5% away from the GPS odometer. Set when logged/edited and by the
    # startup re-check, so old bad entries surface on the Fuel screen.
    odometer_flag: Optional[str] = None
    driver: Optional[str] = None                        # driver/operator name on the transaction
    pin: Optional[str] = None                           # operator PIN on the transaction (if reported)
    occurred_at: Optional[datetime] = None              # when the fill happened (FluidSecure time)
    raw: Optional[str] = None                           # original record as JSON, for audit/unknown fields
    created_at: datetime = Field(default_factory=datetime.utcnow)


class Doc(SQLModel, table=True):
    """A Knowledge Center document — a shared-library PDF the office uploads.
    Every logged-in user (workers, admins, customers) can list and view them."""
    id: Optional[int] = Field(default=None, primary_key=True)
    title: str
    filename: str = ""                 # stored file on the persistent disk (knowledge/{id}.pdf)
    uploaded_at: str = ""              # ISO date for display/sort


class Material(SQLModel, table=True):
    """A tracked raw material. Cementitious ones (Portland, Slag) are kept in silos
    with on-hand = opening balance + tons received − tons used, counted from
    `counted_on`; the fill gauge + reorder alert read off that. Aggregates and
    admixtures (Gravel, Sand, Mac Matrix Fiber, Masterset Delvo, Water Reducer) set
    `track_inventory=False` and are tracked by actual batched usage + cost only.
    Usage cost = actual amount used × `cost_rate` ($ per `unit`)."""
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True)   # "Portland" | "Slag" | "Gravel" | ...
    unit: str = "ton"                            # display/cost unit: "ton" | "lb" | "oz"
    cost_rate: float = 0.0                       # $ per unit, for usage-based cost (editable)
    # Default hauling rate ($/ton) paid to bring this material in from the pit —
    # pre-fills the haul cost on an aggregate weight ticket (staff can override per ticket).
    haul_rate: float = 0.0
    # The last RATE_REVISION (see main.py) applied to this material, as its effective
    # ISO date. A revision is applied once; edits made on screen afterwards stick.
    rates_revision: Optional[str] = None
    track_inventory: bool = True                 # True = silo with on-hand draw-down; False = usage + cost only
    capacity_tons: float = 0.0                   # silo capacity (tons) — for the fill gauge
    reorder_tons: float = 0.0                    # alert when on-hand falls to/below this
    opening_tons: float = 0.0                    # silo content when counting started
    counted_on: Optional[str] = None             # ISO date the opening balance was taken (usage/receipts count from here)


class MaterialReceipt(SQLModel, table=True):
    """One incoming load of cement/slag received from a supplier — the record you
    reconcile against the supplier's invoice."""
    id: Optional[int] = Field(default=None, primary_key=True)
    material_id: int = Field(foreign_key="material.id")
    received_on: str                             # ISO date received
    supplier: Optional[str] = None
    tons: float = 0.0
    ticket_no: Optional[str] = None              # scale/delivery ticket number
    invoice_no: Optional[str] = None             # supplier invoice number
    unit_cost: Optional[float] = None            # $/ton (optional)
    total_cost: Optional[float] = None           # invoice line total (optional)
    invoice_matched: bool = False                # reconciled against the supplier invoice
    notes: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)
    # The cement/slag PO this delivery fills, if any (set when received against a PO).
    po_id: Optional[int] = Field(default=None, foreign_key="purchaseorder.id", index=True)


class PurchaseOrder(SQLModel, table=True):
    """A cement/slag purchase order to a supplier. Its deliveries are
    MaterialReceipts linked by po_id; received tons, status (Open/Partial/Received)
    and invoice-match all roll up from those receipts."""
    id: Optional[int] = Field(default=None, primary_key=True)
    po_number: str = Field(index=True, unique=True)   # auto, e.g. "AB-CEM-0001"
    vendor: str
    material_id: Optional[int] = Field(default=None, foreign_key="material.id")   # silo/material ordered
    tons_ordered: float = 0.0
    fob_price: Optional[float] = None                 # $/ton (FOB plant)
    freight_terms: Optional[str] = None               # "Vendor Delivered" | "Self Pickup"
    freight_cost: Optional[float] = None              # $/ton, when vendor-delivered
    expected: Optional[str] = None                    # ISO date wanted
    dest: Optional[str] = None                        # silo / destination
    notes: Optional[str] = None
    status: str = "open"                              # open | closed | cancelled (manual override)
    created_at: datetime = Field(default_factory=datetime.utcnow)


class MixDesign(SQLModel, table=True):
    """Cementitious content per cubic yard for a mix — drives the silo draw-down
    (tons used = order yards × lb/yd ÷ 2000). Editable by the office; a mix with no
    row here simply contributes 0 to usage (surfaced as 'unmapped' in the UI)."""
    id: Optional[int] = Field(default=None, primary_key=True)
    mix: str = Field(index=True, unique=True)    # e.g. "3500 PSI"
    cement_lb_yd: float = 0.0                    # Portland cement, lb per cubic yard
    slag_lb_yd: float = 0.0                      # slag, lb per cubic yard


class MixerReading(SQLModel, table=True):
    """One load's telemetry from a truck's mixer-drum sensor (revolutions,
    pressure, temperature…). Posted by the on-truck device to /api/mixer/load.
    Standalone: it never touches the Order/Load/Truck flow — it's best-effort
    linked to a Truck by label for display, but stands on its own otherwise."""
    id: Optional[int] = Field(default=None, primary_key=True)
    load_uid: str = Field(index=True, unique=True)     # device-assigned id; dedupes resends
    truck_label: Optional[str] = None                  # the truck_id the device reported (matched to Truck.label)
    truck_id: Optional[int] = Field(default=None, foreign_key="truck.id")   # linked Truck, if one matched
    started_at: Optional[datetime] = None              # load start (from device epoch seconds)
    ended_at: Optional[datetime] = None                # load end (from device epoch seconds)
    gallons: Optional[float] = None                    # water added
    total_revs: Optional[int] = None                   # drum revolutions over the load
    charge_revs: Optional[int] = None                  # revolutions while charging
    discharge_revs: Optional[int] = None               # revolutions while discharging
    max_rpm: Optional[float] = None
    avg_rpm: Optional[float] = None
    dir: Optional[str] = None                          # current drum direction: "charge"|"discharge"|"idle"
    pressure_idx_avg: Optional[float] = None           # hydraulic pressure index (slump proxy)
    pressure_idx_max: Optional[float] = None
    mix_temp_c: Optional[float] = None
    mix_temp_f: Optional[float] = None
    batt_pct: Optional[float] = None                   # drum sensor battery state-of-charge %
    batt_v: Optional[float] = None                     # drum sensor battery voltage
    fw: Optional[str] = None                           # device firmware version
    received_at: datetime = Field(default_factory=datetime.utcnow)   # when the server stored it
    # Set to an Order.ref once this reading is claimed by a completed order (so its
    # water is totalled into exactly one job's ticket and never double-counted).
    order_ref: Optional[str] = Field(default=None, index=True)


class MixerWaterTemp(SQLModel, table=True):
    """Latest batch-water-tank temperature for one station (e.g. the plant's batch
    water tank), posted by a standalone DS18B20 water-temp node over WiFi. NOT tied
    to a load or truck — it's a live reading. One row per station label, upserted on
    each post so the dashboard shows the current tank temp. Auto-created via
    create_all — no migration needed."""
    id: Optional[int] = Field(default=None, primary_key=True)
    station: str = Field(index=True, unique=True)       # the device's station id, e.g. "Batch Plant"
    temp_c: Optional[float] = None
    temp_f: Optional[float] = None
    fw: Optional[str] = None                             # device firmware version
    received_at: datetime = Field(default_factory=datetime.utcnow)   # when the server stored it


class WaterValveState(SQLModel, table=True):
    """Live state of a 120V water fill solenoid valve, as reported by an ESP32
    reading the float switch through the relay module. The relay system switches
    the valve on its own (float NO continuity -> solenoid energized -> valve OPEN,
    filling; float continuity -> solenoid off -> valve CLOSED); the ESP32 only
    watches and reports. One row per station, upserted. Auto-created via
    create_all — no migration needed."""
    id: Optional[int] = Field(default=None, primary_key=True)
    station: str = Field(index=True, unique=True)       # e.g. "Water Fill"
    valve_open: bool = False                             # True = solenoid energized, filling
    changed_at: Optional[datetime] = None                # when it last flipped (server time)
    device_id: Optional[str] = None
    fw: Optional[str] = None
    received_at: datetime = Field(default_factory=datetime.utcnow)


class MixerReset(SQLModel, table=True):
    """A staff-pressed 'zero the totals' marker for one truck's mixer display.
    Display-only: the readings endpoint shows 0 for the metric on any reading
    received at/before `reset_at`, so the Mixer panel reads 0 until the next load
    posts. It never deletes readings or changes a ticket's captured water — those
    stay accurate for billing. One row per (truck_label, metric); metric is
    'water' (gallons) or 'drum' (revolutions)."""
    id: Optional[int] = Field(default=None, primary_key=True)
    truck_label: str = Field(index=True)
    metric: str = Field(index=True)                                 # "water" | "drum"
    reset_at: datetime = Field(default_factory=datetime.utcnow)     # readings up to here read 0


class Driver(SQLModel, table=True):
    """A name-only driver roster entry — a driver who can be ASSIGNED to orders/loads
    (shows in the dispatch dropdowns) but has no login/email. Drivers WITH a tablet
    login are User rows (role='driver'); GET /drivers merges both lists by name."""
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True)                                   # matches Order.driver


class Employee(SQLModel, table=True):
    """An hourly employee who punches the plant time clock (batch-plant operators,
    yard crew). No app login — identified at the kiosk by a short PIN. Kept separate
    from User (logins) and Driver (assignable names)."""
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    pin: str = Field(index=True)                  # short digits typed at the kiosk; unique among active employees
    kind: str = "yard"                            # "plant" | "yard" (label/grouping)
    active: bool = True                           # inactive = hidden from the kiosk, kept for history
    created_at: datetime = Field(default_factory=datetime.utcnow)


class TimeEntry(SQLModel, table=True):
    """One shift punched at the plant time clock: a clock-in and (once closed) a
    clock-out, with the GPS location of each punch (the kiosk only accepts punches
    inside the yard geofence). `lunch_minutes` is set at clock-out from the bilingual
    prompt: 30 or 60 (deducted from paid hours) or 0 = worked through lunch (nothing
    deducted, flagged for the office). None until clocked out / not asked."""
    id: Optional[int] = Field(default=None, primary_key=True)
    employee_id: int = Field(foreign_key="employee.id", index=True)
    clock_in: datetime
    clock_out: Optional[datetime] = None
    lunch_minutes: Optional[int] = None           # None=open; else minutes deducted (0=no lunch, 30/60/custom)
    # Clock-out asks "leaving for the day?" — True = end of shift (a 0-min lunch here
    # means worked through), False = clocked out mid-day for another reason (stepping
    # out / leaving early — no lunch, NOT flagged as worked-through), None = legacy.
    end_of_day: Optional[bool] = None
    in_lat: Optional[float] = None
    in_lng: Optional[float] = None
    out_lat: Optional[float] = None
    out_lng: Optional[float] = None
    source: str = "kiosk"                          # "kiosk" | "office" (manually added/edited)
    note: Optional[str] = None                    # office note (e.g. reason for a manual fix)
    edited_by: Optional[str] = None               # staff email who last added/edited it by hand
    created_at: datetime = Field(default_factory=datetime.utcnow)


class PlantChecklist(SQLModel, table=True):
    """One batch-plant operator's daily checklist submission. The ticked items and
    write-in readings live in `data` (a JSON blob); the columns exist only so the
    office can list/filter submissions by day, operator, and flagged issues."""
    id: Optional[int] = Field(default=None, primary_key=True)
    date: str = Field(index=True)                                   # local plant date "YYYY-MM-DD"
    operator: str = ""                                              # who filled it out
    submitted_at: datetime = Field(default_factory=datetime.utcnow)
    issues: int = 0                                                 # count of items flagged "issue"
    data: str = ""                                                  # JSON: {ambient_temp, weather, items, readings, notes}


class WeightTicket(SQLModel, table=True):
    """One quarry/pit scale (weight) ticket for a load of aggregate (rock, sand…)
    hauled in by one of our aggregate trucks. The driver snaps the ticket on the
    tablet as they pick up; the office reviews it on the dispatch board. Two costs
    roll up from it: the AGGREGATE cost (net tons × $/ton paid to the pit) and the
    HAULING cost (net tons × $/ton haul rate). Rates are snapshotted onto the ticket
    when it's logged (from the material's defaults) so past tickets don't move when
    a rate changes; staff can correct any figure on review. Photos/PDFs live on the
    persistent disk under weight_tickets/{id}/."""
    id: Optional[int] = Field(default=None, primary_key=True)
    ticket_date: str                                          # ISO date the load was weighed
    material_id: Optional[int] = Field(default=None, foreign_key="material.id", index=True)
    material: Optional[str] = None                            # material name as logged ("Gravel", "Sand", or a pit product)
    supplier: Optional[str] = None                            # pit / quarry the load came from
    ticket_no: Optional[str] = None                           # scale ticket number
    truck_id: Optional[int] = Field(default=None, foreign_key="truck.id")
    truck_label: Optional[str] = None                         # truck as logged (kept even if the truck row goes)
    driver: Optional[str] = None                              # driver name (User.company for a driver login)
    gross_lb: Optional[float] = None                          # scale gross weight (lb), if on the ticket
    tare_lb: Optional[float] = None                           # scale tare weight (lb), if on the ticket
    net_tons: Optional[float] = None                          # net weight in tons — what the costs use
    material_rate: Optional[float] = None                     # $/ton paid to the pit (snapshot)
    haul_rate: Optional[float] = None                         # $/ton hauling (snapshot)
    notes: Optional[str] = None
    uploaded_by: Optional[str] = None                         # login email/name of whoever logged it
    source: str = "driver"                                    # "driver" (tablet) | "staff" (board)
    reviewed: bool = False                                    # office has checked the figures against the photo
    # Auto-read of the ticket photo (Claude vision): "pending" | "done" | "skipped" | "failed".
    read_status: Optional[str] = None
    read_data: Optional[str] = None                           # JSON of what the reader saw (for audit)
    created_at: datetime = Field(default_factory=datetime.utcnow)


class IncentiveDay(SQLModel, table=True):
    """Office record for one day of the daily yardage bonus: whether it has been
    paid out, and (optionally) who gets it when the automatic list — the drivers
    who hauled concrete that day plus the plant operators — needs a correction.
    people=None means "use the automatic list"."""
    id: Optional[int] = Field(default=None, primary_key=True)
    date: str = Field(index=True, unique=True)     # ISO date
    paid: bool = False
    paid_at: Optional[datetime] = None
    people: Optional[str] = None                   # JSON list of names, or None = automatic
    notes: Optional[str] = None


class IncentivePayout(SQLModel, table=True):
    """One bonus payout: on `paid_on` the office paid every bonus day from
    `from_day` through `through` (inclusive). `amount` is what those days added
    up to when it was recorded, for the audit trail."""
    id: Optional[int] = Field(default=None, primary_key=True)
    paid_on: str = Field(index=True)               # ISO date the money went out
    from_day: str                                  # first bonus day covered
    through: str = Field(index=True)               # last bonus day covered
    amount: float = 0.0
    days: int = 0                                  # bonus days covered
    notes: Optional[str] = None
    created_by: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)


class IncentiveExclusion(SQLModel, table=True):
    """A name that never gets the daily bonus — e.g. a P&L Concrete driver who
    shows up on our loads but isn't our employee. Matched case-insensitively
    against the full name on the load, or its first word."""
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True)
    kind: str = "person"                           # "person" (never gets the bonus) | "customer" (their yards don't count)
    note: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)
