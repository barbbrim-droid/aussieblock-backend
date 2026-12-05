"""Configuration loaded from environment variables (.env file)."""
import os
from dotenv import load_dotenv

load_dotenv()

# ── On-disk state location ──
# Where the SQLite database and the rotating QuickBooks token file live. Empty
# (the default) means the current working directory — exactly how local dev has
# always worked. In production set DATA_DIR to a PERSISTENT disk mount (e.g.
# "/data" on Render) so the database and the QuickBooks refresh token survive
# redeploys/restarts. Losing the token file would break the QuickBooks link.
DATA_DIR = os.getenv("DATA_DIR", "").strip()


def data_path(filename: str) -> str:
    """Path to an on-disk state file, placed under DATA_DIR when one is set."""
    return os.path.join(DATA_DIR, filename) if DATA_DIR else filename

ONESTEP_API_KEY = os.getenv("ONESTEP_API_KEY", "").strip()
ONESTEP_API_BASE = os.getenv("ONESTEP_API_BASE", "https://track.onestepgps.com/v3/api/public").strip()
GPS_POLL_SECONDS = int(os.getenv("GPS_POLL_SECONDS", "10"))
# Google key used server-side to geocode job-site addresses, so live route progress
# (truck's distance to the site) can be computed. Same key the app already uses.
# Without it, enroute progress just stays at its initial value.
GEOCODE_API_KEY = os.getenv("GEOCODE_API_KEY", "").strip()

# When there's no API key, run in mock mode so the app still works end-to-end.
USE_MOCK_GPS = not bool(ONESTEP_API_KEY)

# How long a mixer-sensor temperature/battery reading stays on the fleet card
# and the driver app after it arrived. Past this the card drops it, so a probe
# that has died or been removed doesn't sit there as "sensor down?" for weeks.
MIXER_SHOW_HOURS = int(os.getenv("MIXER_SHOW_HOURS", "48"))

# ── Fleet ──
# Trucks that must be on the board: each label is added on deploy if no truck
# carries that number yet ("RTS 5964" and "RTS5964" are the same truck). Trucks
# added by hand in Manage trucks are never touched.
FLEET_TRUCKS = os.getenv("FLEET_TRUCKS", "RTS 5964").strip()
# One Step units whose name doesn't carry the truck number, so the poller can't
# link them on its own — "unit name=truck label" pairs, comma separated. The unit
# is linked the first time it's seen, as long as the truck has no unit yet.
GPS_DEVICE_TRUCKS = os.getenv("GPS_DEVICE_TRUCKS", "2015 Freightliner=RTS 5964").strip()

# ── FluidSecure (Graco) fuel tracking ──
# Pulls fuel/fluid dispense transactions from FluidSecure's Export Transactions
# API and attaches each fill to the matching truck (by its FluidSecure vehicle
# number, Truck.fluidsecure_vehicle_id). The token is a bearer token you request
# from FluidSecure support; CompanyName must match your name in the platform.
# Leave either blank to run in MOCK mode (no external calls — nothing is pulled).
FLUIDSECURE_TOKEN = os.getenv("FLUIDSECURE_TOKEN", "").strip()
FLUIDSECURE_COMPANY = os.getenv("FLUIDSECURE_COMPANY", "").strip()
FLUIDSECURE_API_BASE = os.getenv("FLUIDSECURE_API_BASE", "https://www.fluidsecure.net/api").strip()
# ── Daily yardage incentive ──
# Ready-mix drivers and the batch plant operator earn a bonus when the plant
# pours past a daily yardage: "yards:dollars" pairs, lowest first. Shown as a
# progress bar on the driver app and the dispatch board.
INCENTIVE_TIERS = os.getenv("INCENTIVE_TIERS", "100:25,150:50").strip()
# The day the program started (YYYY-MM-DD). Days before it show their yards but
# no bonus, so the history doesn't imply money was owed before the deal began.
INCENTIVE_START = os.getenv("INCENTIVE_START", "2026-09-14").strip()
# People who never get the bonus even when they're named on a load — third-party
# hauler drivers (P&L Concrete). Seeds the list the office manages on the Bonus
# screen; only used when that list is empty.
INCENTIVE_EXCLUDE = os.getenv("INCENTIVE_EXCLUDE", "Allen,Edgar").strip()
# Customers whose yardage never counts toward the daily goal — concrete sold to
# P&L Concrete is hauled by their crew, not ours. Seeds the list on the Bonus
# screen; only used when it's empty. Matched loosely ("P&L", "PL", "P & L").
INCENTIVE_EXCLUDE_CUSTOMERS = os.getenv("INCENTIVE_EXCLUDE_CUSTOMERS", "P&L Concrete").strip()

# How often (seconds) to pull new fuel transactions. 3600 = hourly — fuel data
# doesn't change minute-to-minute the way GPS positions do.
FUEL_POLL_SECONDS = int(os.getenv("FUEL_POLL_SECONDS", "3600"))
# How many days back to re-pull each cycle (a rolling window; dedup on external_id
# keeps re-pulls idempotent so overlap never double-counts).
FUEL_LOOKBACK_DAYS = int(os.getenv("FUEL_LOOKBACK_DAYS", "7"))
# Live only when both the token and company are set; otherwise mock (no calls).
USE_FLUIDSECURE = bool(FLUIDSECURE_TOKEN and FLUIDSECURE_COMPANY)

# ── FluidSecure fuel via EMAIL (no API token needed) ──
# FluidSecure can email a scheduled transaction CSV. When the API token isn't
# available, point that export at a mailbox and set these so the backend reads
# the inbox over IMAP, ingests each CSV attachment, and marks the mail seen.
# aussie-block.com is Google Workspace → host imap.gmail.com, user the address,
# password a Google App Password (not the normal login). Leave blank to disable.
FUEL_IMAP_HOST = os.getenv("FUEL_IMAP_HOST", "imap.gmail.com").strip()
FUEL_IMAP_USER = os.getenv("FUEL_IMAP_USER", "").strip()
FUEL_IMAP_PASSWORD = os.getenv("FUEL_IMAP_PASSWORD", "").strip()
FUEL_IMAP_FOLDER = os.getenv("FUEL_IMAP_FOLDER", "INBOX").strip()
# Only ingest mail whose From contains this (case-insensitive) — guards against
# picking up unrelated CSVs. Blank = accept any sender with a .csv attachment.
FUEL_IMAP_FROM = os.getenv("FUEL_IMAP_FROM", "fluidsecure").strip().lower()
# How often (seconds) to check the mailbox.
FUEL_EMAIL_POLL_SECONDS = int(os.getenv("FUEL_EMAIL_POLL_SECONDS", "900"))
# Live only when host + user + password are all set; otherwise idle (no IMAP).
USE_FUEL_EMAIL = bool(FUEL_IMAP_HOST and FUEL_IMAP_USER and FUEL_IMAP_PASSWORD)

# ── Authentication ──
# Secret used to sign login tokens. A built-in default lets you run instantly,
# but set a long random SECRET_KEY in .env before going anywhere near production
# (anyone who knows it can forge logins). Generate one with:
#   python -c "import secrets; print(secrets.token_urlsafe(48))"
SECRET_KEY = os.getenv("SECRET_KEY", "").strip() or "dev-insecure-change-me"
# How long a login stays valid (minutes). 720 = 12 hours.
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "720"))

# ── Demo data seeding ──
# On startup the app can seed demo customers/orders/invoices and demo logins so a
# fresh checkout works instantly. Turn this OFF in production (SEED_DEMO=false in
# .env) so the public demo logins (tindol/reece) and fake data never reappear
# after a restart.
SEED_DEMO = os.getenv("SEED_DEMO", "true").strip().lower() not in ("false", "0", "no", "off")

# ── QuickBooks Online A/R sync ──
# Four OAuth values authorize the backend's always-on connection to a company's
# QuickBooks. Leave any blank to run in MOCK mode (billing serves the local
# Invoice table); fill all four to switch to LIVE sync. See integrations/quickbooks.py.
QBO_CLIENT_ID = os.getenv("QBO_CLIENT_ID", "").strip()
QBO_CLIENT_SECRET = os.getenv("QBO_CLIENT_SECRET", "").strip()
QBO_REFRESH_TOKEN = os.getenv("QBO_REFRESH_TOKEN", "").strip()
QBO_REALM_ID = os.getenv("QBO_REALM_ID", "").strip()
# "production" (real company data) or "sandbox" (Intuit's test company).
QBO_ENVIRONMENT = os.getenv("QBO_ENVIRONMENT", "production").strip().lower()
# How often (seconds) the background loop re-pulls A/R. 900 = 15 minutes.
QBO_SYNC_SECONDS = int(os.getenv("QBO_SYNC_SECONDS", "900"))
QBO_MINOR_VERSION = os.getenv("QBO_MINOR_VERSION", "65").strip()

# Live only when all four OAuth values are present; otherwise mock.
USE_MOCK_QBO = not all([QBO_CLIENT_ID, QBO_CLIENT_SECRET, QBO_REFRESH_TOKEN, QBO_REALM_ID])

# Intuit endpoints. The token endpoint is the same for both environments; the
# Accounting API base differs between sandbox and production.
QBO_TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
QBO_API_BASE = (
    "https://sandbox-quickbooks.api.intuit.com" if QBO_ENVIRONMENT == "sandbox"
    else "https://quickbooks.api.intuit.com"
)

# ── Twilio SMS (automated customer texting) ──
# Set all three to enable the app to SEND texts itself (the "Send text" button).
# Leave any blank and the app falls back to opening the staff phone's messaging
# app via an sms: link. Get these from https://console.twilio.com after signing
# up, buying a number, and completing A2P 10DLC registration.
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
TWILIO_FROM_NUMBER = os.getenv("TWILIO_FROM_NUMBER", "").strip()   # e.g. +13255551234
USE_TWILIO = all([TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER])

# ── New-order staff alerts ──
# When a customer places an order, alert staff by text and/or email. Set these to
# the staff phone number(s) / email(s) (comma-separated). SMS uses the Twilio
# creds above; email uses the SMTP settings below. Leave blank to disable.
# Dispatch recipients are baked in as defaults; override with env vars if needed.
NOTIFY_SMS = [s.strip() for s in os.getenv("NOTIFY_SMS", "+19405777475").split(",") if s.strip()]
NOTIFY_EMAIL = [s.strip() for s in os.getenv("NOTIFY_EMAIL", "dispatch@aussie-block.com").split(",") if s.strip()]

# ── Outbound email (SMTP) ──
# Enable order-alert emails (and any future email). Works with any SMTP provider,
# e.g. SendGrid (host smtp.sendgrid.net, user "apikey", pass = the API key) or
# Gmail (host smtp.gmail.com, user the address, pass an app password).
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASS = os.getenv("SMTP_PASS", "").strip()
SMTP_FROM = os.getenv("SMTP_FROM", "").strip() or SMTP_USER
USE_EMAIL = all([SMTP_HOST, SMTP_USER, SMTP_PASS])

# Aussieblock yard: 2951 E FM 2105, San Angelo, TX (exact pin) — origin for mock
# truck routes and the map's yard marker / geofence center.
PLANT_LAT = 31.523310
PLANT_LNG = -100.394094
# Yard geofence radius (meters) around PLANT_LAT/LNG. A "batched" order stays
# loading-at-the-yard until its truck crosses this fence, then it auto-flips to
# "enroute". Parked trucks sit ~120–165 m out, so the default leaves margin.
YARD_GEOFENCE_M = float(os.getenv("YARD_GEOFENCE_M", "500"))
# Arrival detection: an en-route truck that sits within ARRIVAL_MOVE_M of one spot
# for ARRIVAL_DWELL_SECONDS (and away from the yard) is flagged as "looks parked at
# the job" so dispatch can confirm "On site". This ignores the (imprecise) delivery
# address entirely — it keys off the truck actually stopping.
ARRIVAL_DWELL_SECONDS = int(os.getenv("ARRIVAL_DWELL_SECONDS", "300"))   # 5 minutes parked
ARRIVAL_MOVE_M = float(os.getenv("ARRIVAL_MOVE_M", "75"))                # movement under this = "stopped"
# Employee time clock: a kiosk punch (clock in/out) is only accepted when the
# tablet's GPS is within this many meters of the yard (PLANT_LAT/LNG). Generous by
# default so anywhere on the plant/yard counts; tighten via env if needed.
TIMECLOCK_GEOFENCE_M = float(os.getenv("TIMECLOCK_GEOFENCE_M", "500"))
# Once an order is On site, the job location is pinned (the geocoded site centre).
# When the truck then moves more than this from the job, the order flips to
# "returning"; when it re-enters the yard geofence it auto-completes. MUST be larger
# than JOB_GEOFENCE_M so the truck's final drive-in to park (anywhere inside the
# arrival geofence) is never mistaken for leaving — i.e. enter at the geofence
# radius, only count as left once it's this far out (hysteresis).
RETURN_LEAVE_SITE_M = float(os.getenv("RETURN_LEAVE_SITE_M", "3600"))
# Job-site geofence radius (meters). An en-route truck that stays within this
# distance of the geocoded job address for SITE_ARRIVAL_DWELL_SECONDS auto-advances
# the order to "On site". 3219 m ≈ 2 miles — a wide radius, so the dwell time below
# is what actually keeps a truck merely passing nearby from tripping it.
JOB_GEOFENCE_M = float(os.getenv("JOB_GEOFENCE_M", "3219"))
# A truck must STAY inside the job geofence this long (continuous presence, moving or
# parked) before it auto-advances to "On site" — so a truck merely DRIVING PAST the
# job leaves before the timer elapses and no longer trips it. 180 s = 3 minutes.
SITE_ARRIVAL_DWELL_SECONDS = int(os.getenv("SITE_ARRIVAL_DWELL_SECONDS", "180"))
# Once On site this long (and still at the job), the order auto-advances to "pouring".
POUR_DELAY_SECONDS = int(os.getenv("POUR_DELAY_SECONDS", "300"))   # 5 minutes on site
