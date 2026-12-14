"""SQLite database setup. SQLite is just a file on disk — nothing to install."""
import os

from sqlmodel import SQLModel, create_engine, Session
from sqlalchemy import event, text

from . import config

# In production DATA_DIR points at a persistent disk (e.g. /data); locally it's
# empty, so this stays "aussieblock.db" in the working directory as before.
DB_PATH = config.data_path("aussieblock.db")
DB_URL = f"sqlite:///{DB_PATH}"
# check_same_thread=False lets the background GPS poller share the connection.
engine = create_engine(DB_URL, echo=False, connect_args={"check_same_thread": False})


# SQLite concurrency: by default a write locks the whole database and blocks
# readers, so a burst of writes (e.g. the Costs screen pricing many orders at
# once, each caching its mileage) would make the dispatch board's read poll fail
# with "database is locked". WAL lets readers keep reading during a write, and
# busy_timeout makes a blocked writer wait instead of erroring out immediately.
@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_conn, _record):
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA busy_timeout=10000")   # ms — wait up to 10s for a lock
    cur.execute("PRAGMA synchronous=NORMAL")    # safe with WAL, much faster writes
    cur.close()


def init_db() -> None:
    if config.DATA_DIR:
        os.makedirs(config.DATA_DIR, exist_ok=True)   # ensure the disk mount exists
    SQLModel.metadata.create_all(engine)   # creates any missing tables
    _run_migrations()                      # adds any missing columns


# New columns added to existing models go here. create_all() makes new tables
# but never alters existing ones, so a database created before a column was added
# needs the column backfilled. Each step is idempotent and safe to re-run.
_COLUMN_MIGRATIONS = {
    "incentiveexclusion": {"kind": "VARCHAR DEFAULT 'person'"},
    "customer": {"qbo_id": "VARCHAR", "cod": "BOOLEAN DEFAULT 0", "email": "VARCHAR"},
    "user": {"phone": "VARCHAR", "company": "VARCHAR", "project": "VARCHAR", "login_pin": "VARCHAR"},
    "truck": {"notes": "VARCHAR", "fluidsecure_vehicle_id": "VARCHAR", "kind": "VARCHAR DEFAULT 'mixer'",
              "odo_baseline": "FLOAT", "odo_baseline_at": "DATETIME", "gps_miles": "FLOAT DEFAULT 0",
              "gps_odometer_reported": "FLOAT"},   # GPS odometer (baseline + miles seen by the tracker)
    "fueltransaction": {"driver": "VARCHAR", "odometer_gps": "FLOAT", "odometer_flag": "VARCHAR"},
    "invoice": {"qbo_invoice_id": "VARCHAR"},   # for the "Make a payment" link
    # Materials gained a unit, a flat cost rate ($/unit), and an inventory flag so
    # gravel/sand/admixtures can be tracked by actual usage + cost without a silo.
    "material": {"unit": "VARCHAR DEFAULT 'ton'", "cost_rate": "FLOAT DEFAULT 0", "track_inventory": "BOOLEAN DEFAULT 1",
                 "haul_rate": "FLOAT DEFAULT 0",    # default $/ton hauling, pre-fills aggregate weight tickets
                 "rates_revision": "VARCHAR"},      # last dated rate revision applied (main.RATE_REVISIONS)
    # A pour's batch tickets live on its loads — keep each load's parsed weights so
    # the silo tracker can draw cement/slag/admixtures down from real ticket actuals.
    "load": {"batch_data": "VARCHAR", "signed_by": "VARCHAR", "signature": "VARCHAR",
             "signed_at": "VARCHAR", "water_added": "VARCHAR",
             "onsite_at": "DATETIME", "departed_at": "DATETIME",
             "batch_status": "VARCHAR",
             "mixer_temp_enroute_f": "FLOAT", "mixer_temp_pour_f": "FLOAT"},
    "order": {
        "notes": "VARCHAR", "slump": "VARCHAR", "admixtures": "VARCHAR", "use_for": "VARCHAR", "project": "VARCHAR", "batch_ticket": "VARCHAR", "batch_data": "VARCHAR", "batch_ticket_print": "VARCHAR", "archived": "BOOLEAN DEFAULT 0", "driver": "VARCHAR",
        "hauler": "VARCHAR", "mileage": "FLOAT", "price_override": "FLOAT", "fiber_rate": "FLOAT",
        "prepay_required": "BOOLEAN DEFAULT 0", "prepay_amount": "FLOAT",
        "prepay_invoice_id": "VARCHAR", "prepaid": "BOOLEAN DEFAULT 0",
        "signed_by": "VARCHAR", "signature": "VARCHAR", "signed_at": "VARCHAR", "water_added": "VARCHAR",
        "site_lat": "FLOAT", "site_lng": "FLOAT", "completed_at": "VARCHAR", "driver_notes": "VARCHAR",
        "mixer_water_gal": "FLOAT", "mixer_temp_f": "FLOAT",
        "mixer_temp_enroute_f": "FLOAT", "mixer_temp_pour_f": "FLOAT",
        "mixer_total_revs": "INTEGER",
        "onsite_at": "DATETIME", "departed_at": "DATETIME",
        "batch_status": "VARCHAR",
    },
    "mixerreading": {"order_ref": "VARCHAR", "batt_pct": "FLOAT", "batt_v": "FLOAT", "dir": "VARCHAR"},
    "materialreceipt": {"po_id": "INTEGER"},   # links a delivery to its cement PO
    "message": {"image": "VARCHAR"},           # photo attachment on a chat message
    "timeentry": {"end_of_day": "BOOLEAN"},    # clock-out: was the employee leaving for the day
}


def _run_migrations() -> None:
    # Identifiers are quoted because some table names ("order") are SQL keywords.
    with engine.connect() as conn:
        for table, columns in _COLUMN_MIGRATIONS.items():
            existing = {row[1] for row in conn.execute(text(f'PRAGMA table_info("{table}")'))}
            for col, coltype in columns.items():
                if col not in existing:
                    conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{col}" {coltype}'))
        conn.commit()


def get_session():
    with Session(engine) as session:
        yield session
