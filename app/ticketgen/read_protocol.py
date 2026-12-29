"""
read_protocol.py -- AI vision reader for a photographed dornerBatch
"Total batch protocol" (the TYPED plant printout). Returns the full data dict
that generator.render_ticket() renders into the branded Total Batch Protocol.

Typed text => reliable reads (unlike the handwritten field tickets).
"""
import os, io, re, base64, json
import anthropic
from PIL import Image, ImageOps

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_DIM = 1568


def _b64(path):
    im = Image.open(path)
    im = ImageOps.exif_transpose(im).convert("RGB")
    im.thumbnail((MAX_DIM, MAX_DIM))
    buf = io.BytesIO(); im.save(buf, "JPEG", quality=88)
    return base64.standard_b64encode(buf.getvalue()).decode()


def _num(s):
    """'17,753.10 lb' -> 17753.10 ; '+32.97' -> 32.97 ; '' -> 0.0"""
    if s is None:
        return 0.0
    m = re.search(r"-?\d[\d,]*\.?\d*", str(s).replace(",", ""))
    return float(m.group()) if m else 0.0


def _lim(s):
    """'+/-2%' -> 2.0 ; '+1%' -> 1.0"""
    m = re.search(r"\d+\.?\d*", str(s or ""))
    return float(m.group()) if m else 0.0


def _astm(name, unit, cfg):
    """ASTM C94 batching tolerance by material type (the protocol leaves this
    column blank, so derive it like the example sheet). Returns (pct, label)."""
    t = cfg.get("astm_tolerance_pct", {})
    n = (name or "").lower(); u = (unit or "").lower()
    if "water" in n:
        pct = t.get("water", 1)
    elif any(k in n for k in ["cem", "slag", "portland", "binder", "fly ash", "ash"]):
        pct = t.get("cement", 1)
    elif "fl" in u or "oz" in u or any(k in n for k in ["add", "lfa", "seed", "admix",
                                                        "plast", "retard", "reduc", "fiber", "matrix",
                                                        "masterlife", "300d"]):
        pct = t.get("admixture", 3)
    else:
        pct = t.get("aggregate", 2)   # gravel / sand / aggregate
    return float(pct), f"+/-{pct:g}%"


def _fix_ones(v):
    """dornerBatch prints "!" as a manual-intervention flag before any value an
    operator keyed in by hand (the legend reads: ! in the field [Actual value] ->
    Manual Intervention).  The vision reader picks that up as part of the string,
    e.g. "!543.74" for slag actual.

    Separately, the OCR sometimes misreads the printed digit "1" as "!" —
    e.g. "!7,753.!0 lb" should be "17,753.10 lb".

    Rule:
      "!" NOT sandwiched between two digits is a manual-intervention flag or a
      trailing flag — STRIP it.  ("!543.74" -> "543.74", "300!" -> "300")
      "!" between two digits (like "2!0") is a misread 1 — REPLACE with "1".
    Walks the whole reader output and must run BEFORE any number is parsed."""
    if isinstance(v, str):
        # First strip "!" that is NOT between two digits (manual-intervention flags).
        # (?<!\d)! matches "!" not preceded by a digit; !(?!\d) matches "!" not
        # followed by a digit.  Together they catch leading, trailing, and isolated.
        v = re.sub(r"(?<!\d)!|!(?!\d)", "", v)
        # Then replace any remaining "!" (sandwiched between digits) with "1".
        v = v.replace("!", "1")
        return v
    if isinstance(v, list):
        return [_fix_ones(x) for x in v]
    if isinstance(v, dict):
        return {k: _fix_ones(x) for k, x in v.items()}
    return v


TOOL = {
    "name": "emit_protocol",
    "description": "Return every field read off the Total Batch Protocol.",
    "input_schema": {
        "type": "object",
        "properties": {
            "report_date": {"type": "string"},
            "order": {"type": "object", "properties": {
                "plant": {"type": "string"}, "recipe": {"type": "string"},
                "customer": {"type": "string"}, "site_no": {"type": "string"},
                "site_addr": {"type": "string"}, "vrn": {"type": "string"},
                "qty": {"type": "string"}, "load_no": {"type": "string"},
            }},
            "batches": {"type": "array", "items": {"type": "object", "properties": {
                "no": {"type": "string"}, "time": {"type": "string"}, "qty": {"type": "string"}}}},
            "materials": {"type": "array", "items": {"type": "object", "properties": {
                "name": {"type": "string"}, "unit": {"type": "string"},
                "density": {"type": "string"}, "recipe_sv": {"type": "string"},
                "set_value": {"type": "string"}, "actual_value": {"type": "string"},
                "allowable": {"type": "string"}}}},
            "totals": {"type": "object", "properties": {
                "water_sum": {"type": "string"}, "water_per": {"type": "string"},
                "binder_sum": {"type": "string"}, "binder_per": {"type": "string"},
                "agg_sum": {"type": "string"}, "agg_per": {"type": "string"},
                "total_sum": {"type": "string"}, "total_per": {"type": "string"}}},
            "process": {"type": "object", "properties": {
                "total_mixing_time": {"type": "string"}, "avg_mixing_time": {"type": "string"},
                "avg_mixer_load": {"type": "string"}, "slump": {"type": "string"},
                "slump_set": {"type": "string"},
                "water_correction": {"type": "string"}, "wc": {"type": "string"},
                "wc_eq": {"type": "string"}, "max_wc": {"type": "string"}}},
        },
        "required": ["order", "materials"],
    },
}

PROMPT = (
    "This is a photo of a dornerBatch 'Total batch protocol' (a machine-PRINTED "
    "concrete batch report, not handwritten). Transcribe it exactly via "
    "emit_protocol.\n"
    "- If more than one image is attached, they are the PAGES of ONE protocol in "
    "order (the plant printed it on two sheets). Read them as a single document: "
    "a table that starts on page 1 continues on page 2 — keep every row from both "
    "pages, in order, and don't repeat a row that appears on both (a repeated "
    "table header on page 2 is not a new row).\n"
    "- ORDER INFORMATION: plant, recipe no./name, customer no./name, construction "
    "site no./name and address, vehicle no./VRN, quantity, load/delivery number.\n"
    "- BATCHES: each row's protocol no., production time, batch quantity.\n"
    "- BATCH INFORMATION: each material row — material/silo name, unit, density, "
    "Recipe(SV), Set value(SV), Actual value(AV), and the Allowable ASTM C94 "
    "column (e.g. '+/-2%'). Copy numbers exactly including decimals.\n"
    "- The Σ totals block: Water / Binder / Aggregate / Total weight (sum and per-yd³).\n"
    "- The process block: total & average mixing time, mixer load, concrete slump, "
    "water correction, w/c, w/c eq., max w/c.\n"
    "- In the Consistency block the 'Set value' is the REQUESTED/target slump — "
    "return it as slump_set (just the number, e.g. '5'). The 'Actual value' is slump.\n"
    "- An exclamation mark '!' before a number (like '!543.74') is a manual-"
    "intervention flag — copy it as-is including the '!', do NOT replace it with "
    "the digit 1. A character that looks like '!' INSIDE a run of digits (like "
    "'2!0' where it cannot be a flag) is the digit 1.\n"
    "Leave anything not present blank."
)


def read_protocol(paths, cfg):
    """`paths` is one JPEG path, or a list of them — one per page of the plant's
    printout, in order. All pages go to the reader in ONE request so a table split
    across two sheets is read as one table."""
    if isinstance(paths, (str, bytes, os.PathLike)):
        paths = [paths]
    paths = [p for p in paths if p]
    if not paths:
        raise ValueError("No ticket image to read")
    key = cfg.get("anthropic_api_key") or os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("No Anthropic API key in config.json.")
    # Extra retries (with the SDK's exponential backoff) ride out transient
    # 529 "Overloaded" responses, which large/dense scans hit far more often.
    client = anthropic.Anthropic(api_key=key, max_retries=6)
    content = []
    for i, p in enumerate(paths):
        if len(paths) > 1:
            content.append({"type": "text", "text": f"Page {i + 1} of {len(paths)}:"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": _b64(p)}})
    content.append({"type": "text", "text": PROMPT})
    msg = client.messages.create(
        model=cfg.get("vision_model", "claude-sonnet-4-6"),
        # A two-page protocol carries more material/batch rows; give the tool
        # call room so the JSON is never cut off mid-table.
        max_tokens=4096, tools=[TOOL],
        tool_choice={"type": "tool", "name": "emit_protocol"},
        messages=[{"role": "user", "content": content}],
    )
    out = {}
    for b in msg.content:
        if b.type == "tool_use":
            out = b.input
            break
    return _to_generator_data(_fix_ones(out), cfg)


def _uk_to_us_date(s: str) -> str:
    """dornerBatch prints dates DD/MM/YYYY; rewrite them US-style MM/DD/YYYY.
    Only swaps full DD/MM/YYYY patterns (times like 12:14:19 are untouched)."""
    return re.sub(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", lambda m: f"{m.group(2)}/{m.group(1)}/{m.group(3)}", s or "")


def _with_gallons(s: str) -> str:
    """Append the gallon equivalent to a water value in pounds (water: 8.345 lb/gal).
    '392.5 lb' -> '392.5 lb (47.0 gal)'. Left as-is if there's no number."""
    m = re.search(r"-?[\d,]*\.?\d+", s or "")
    if not m:
        return (s or "-")
    try:
        lb = float(m.group().replace(",", ""))
    except ValueError:
        return (s or "-")
    return f"{(s or '').strip()} ({lb / 8.345:.1f} gal)"


_BINDER_RE = re.compile(r"cem|portland|slag|binder", re.I)
# Liquids/powders that carry "water" or "ash" in their name but are NOT batch water
# or binder (water reducer, liquid fly ash) — skipped when summing water/binder.
_NOT_WATER_RE = re.compile(r"reduc|glenium|polyheed|pozzolith|wrda|daracem|\badva\b|plastol|mira|"
                           r"x[\s-]*seed|\be5\b|fly\s*ash|\blfa\b", re.I)


def _batched_wc(mats, totals, cfg=None):
    """Water/cement ratio COMPUTED from the batch weights instead of transcribed from
    the printout's process block (the printed w/c is unreliable when the plant splits
    the protocol over two sheets).

    Water = the water batched PLUS the free moisture the wet sand and rock carried
    in. That moisture is NOT taken from the plant's Σ Water (the batch computer's
    sand setting runs high); it's an average set in ticket_config.json —
    `sand_moisture_pct` (default 2.0) and `rock_moisture_pct` (default 0.3) —
    applied to each aggregate's weighed (wet) actual: wet × m / (1 + m).
    With no aggregate rows read, falls back to the Σ Water total.
    Binder = Portland cement + slag actuals (else the Σ Binder).
    Returns (wc or None, water_lb, binder_lb)."""
    cfg = cfg or {}
    m_sand = _num(cfg.get("sand_moisture_pct", 2.0)) / 100.0
    m_rock = _num(cfg.get("rock_moisture_pct", 0.3)) / 100.0
    water = binder = moisture = 0.0
    saw_agg = False
    for row in mats or []:
        try:
            name, unit, _dens, _rec, _sv, av, _lim, _lab = row
        except (ValueError, TypeError):
            continue
        n = str(name or ""); u = str(unit or "lb").strip().lower()
        if u not in ("", "lb", "lbs", "kg"):      # oz / fl oz admixtures are not water or binder
            continue
        nl = n.lower(); av = float(av or 0)
        if re.search(r"sand|\bfine\s*agg|agg\s*2|agg2", nl):
            moisture += av * m_sand / (1 + m_sand); saw_agg = True
            continue
        if re.search(r"\bagg|gravel|rock|stone", nl):
            moisture += av * m_rock / (1 + m_rock); saw_agg = True
            continue
        if _NOT_WATER_RE.search(n):
            continue
        if "water" in nl:
            water += av
        elif _BINDER_RE.search(n):
            binder += av
    t = totals or {}
    if saw_agg:
        water += moisture
    elif _num(t.get("water_sum")) > water:
        water = _num(t.get("water_sum"))
    if binder <= 0:
        binder = _num(t.get("binder_sum"))
    wc = (water / binder) if (water > 0 and binder > 0) else None
    return wc, water, binder


def _rule_max_wc(recipe: str) -> float:
    """Locked maximum water/cement ratio by mix design:
    Flowable fill = 2.50, TxDOT Class A & B = 0.60, Class C = 0.45,
    every other (non-TxDOT) mix = 0.70.
    Enforced here regardless of what the protocol prints."""
    n = (recipe or "").lower()
    if re.search(r"flow(able)?\s*fill", n):
        return 2.50
    if re.search(r"class\s*c\b", n):
        return 0.45
    if re.search(r"class\s*[ab]\b", n):
        return 0.60
    return 0.70


def _to_generator_data(p, cfg):
    o = p.get("order", {}) or {}
    # Check both the order's mix name AND the plant's recipe for the max w/c rule
    # (same pattern as the slump logic below — either can identify flowable fill).
    _wc_mixes = f"{(cfg.get('_pricing') or {}).get('mix') or ''} | {o.get('recipe') or ''}"
    rule_wc = _rule_max_wc(_wc_mixes)
    # dornerBatch prints dates DD/MM/YYYY; show them US-style MM/DD/YYYY.
    batches = [(b.get("no", ""), _uk_to_us_date(b.get("time", "")), b.get("qty", "")) for b in (p.get("batches") or [])]
    # Report date should match the PRODUCTION date (the batch prod time), not the
    # header text the read sometimes garbles.
    prod_date = batches[0][1].split()[0] if (batches and batches[0][1]) else ""
    dens_over = cfg.get("density_override") or {}
    mats = []
    for m in (p.get("materials") or []):
        nm = m.get("name", ""); un = m.get("unit", "lb")
        lim, lab = _astm(nm, un, cfg)        # ASTM tolerance by material type
        # dornerBatch prints aggregate density in kg/m³; use the correct lb/ft³
        # value from density_override (matched by material name) when configured.
        dens = _num(m.get("density"))
        for key, val in dens_over.items():
            if key.lower() in nm.lower():
                dens = float(val)
                break
        mats.append((
            nm, un, dens, _num(m.get("recipe_sv")),
            _num(m.get("set_value")), _num(m.get("actual_value")), lim, lab,
        ))
    t = p.get("totals", {}) or {}
    pr = p.get("process", {}) or {}
    # w/c and binder weight come from the batched material rows, NOT the printed
    # process/totals blocks (see _batched_wc) — the printed w/c is mis-read on
    # two-page protocols.
    wc_calc, water_lb, binder_calc = _batched_wc(mats, t, cfg)
    # No aggregate rows and no Σ block read → the moisture is unknown and wc_calc
    # counts only the added water (too low). Never go below the printed w/c then.
    if not any(re.search(r"sand|agg|gravel|rock|stone", str(m[0] or ""), re.I) for m in mats) \
            and not _num(t.get("water_sum")):
        printed = max(_num(pr.get("wc_eq")), _num(pr.get("wc")))
        if printed > 0 and (wc_calc is None or printed > wc_calc):
            wc_calc = printed
    binder_lb = binder_calc if binder_calc > 0 else _num(t.get("binder_sum"))
    # Concrete slump shown on the ticket = the yard's standard target slump and
    # tolerance from ticket_config.json (slump_in / slump_tol_in, default 5" +/- 1"),
    # not the plant's set or measured value. Flowable fill has its own target
    # (slump_flowable_in, default 8"), told by the order's mix or the plant's recipe.
    mixes = f"{(cfg.get('_pricing') or {}).get('mix') or ''} | {o.get('recipe') or ''}"
    flowable = re.search(r"flow(able)?\s*fill", mixes, re.I)
    req = f"{_num(cfg.get('slump_flowable_in', 8) if flowable else cfg.get('slump_in', 5)):g}"
    tol = f"{_num(cfg.get('slump_tol_in', 1)):g}"
    req_slump = f"{req} in"
    concrete_slump = f"{req} in (+/- {tol} in)"
    qty = o.get("qty", "") or ""
    yards = _num(qty) or _num((cfg.get("_pricing") or {}).get("order_qty")) or 0
    # TxDOT: MasterFiber MAC 330 is dosed per the ORDER, not the dornerBatch
    # protocol, so the read materials won't include it. When the order carries it
    # (and the protocol didn't already list a fiber), add it as a materials row —
    # dosage (lbs/yd) × yards — so the certified ticket reflects it. Hand-added to
    # the batch at spec, so set == actual (0% variance).
    order_adx = (cfg.get("_pricing") or {}).get("order_admixtures", "") or ""
    has_fiber_row = any("fiber" in (mm[0] or "").lower() or "matrix" in (mm[0] or "").lower() for mm in mats)
    chosen_fiber = None
    if not has_fiber_row and yards:
        for part in order_adx.split(","):
            if not re.search(r"fiber|matrix|mac\s*3\d0|masterfiber", part, re.I):
                continue
            # Which fiber product the order selected -> ticket name + standard dose.
            # Default to MAC 330 (the TxDOT standard); use Mac Matrix 360 only when
            # the order explicitly names "360" / "Matrix".
            is360 = bool(re.search(r"360|matrix", part, re.I))
            chosen_fiber = "Mac Matrix 360" if is360 else "MasterFiber MAC 330"
            std = 4.5 if is360 else 4.0            # MacMatrix 360 = 4.5 lb/yd; MAC 330 = 4 lb/yd
            # Dose from the order segment if given (digit-safe: skips the 330/360 in
            # the name), else the product's standard.
            dm = re.search(r"([\d.]+)\s*lb", part, re.I)
            dose = float(dm.group(1)) if dm else std
            lim, lab = _astm(chosen_fiber, "lb", cfg)
            total = dose * yards
            # density = SG 0.91 x 62.4 = 56.8 lb/ft³ (macro-synthetic fiber)
            mats.append((chosen_fiber, "lb", 56.8, dose, total, total, lim, lab))
            break
    # MasterAir AE90 (air-entrainer) is added at the TRUCK, not batched at the
    # plant, so the dornerBatch protocol never lists it either. Same treatment as
    # fiber above: when the order carries it, add it as a materials row — dosage
    # (oz/yd) x yards — so the certified ticket reflects it. Hand-added at spec,
    # so set == actual (0% variance).
    has_air_row = any(re.search(r"masterair|air\s*entrain|\bae\s*90\b|daravair|darex\s*a|micro-?air|eucon\s*aea",
                                mm[0] or "", re.I) for mm in mats)
    if not has_air_row and yards:
        for part in order_adx.split(","):
            if not re.search(r"masterair|air\s*entrain|\bae\s*90\b|daravair|darex\s*a|micro-?air|eucon\s*aea", part, re.I):
                continue
            dm = re.search(r"([\d.]+)\s*oz", part, re.I)
            if not dm:
                break
            dose = float(dm.group(1))
            lim, lab = _astm("MasterAir AE90", "oz", cfg)
            total = dose * yards
            # density = SG ~1.01 x 62.4 = 63.0 lb/ft³ (typical for an air-entraining
            # admixture — swap in the exact figure from the product's TDS/COA if needed)
            mats.append(("MasterAir AE90", "oz", 63.0, dose, total, total, lim, lab))
            break
    # MasterLife 300D (specialty durability admixture) is likewise added at the
    # truck/plant and not listed by the dornerBatch protocol. Same treatment as
    # fiber/air above: when the order carries it, add a materials row — dose
    # (lbs/yd) x yards — so the certified ticket reflects it. Hand-added at spec,
    # so set == actual (0% variance). Standard dose 9.5 lb/yd when none is given.
    has_life_row = any(re.search(r"masterlife|\b300\s*d\b", mm[0] or "", re.I) for mm in mats)
    if not has_life_row and yards:
        for part in order_adx.split(","):
            if not re.search(r"masterlife|\b300\s*d\b", part, re.I):
                continue
            dm = re.search(r"([\d.]+)\s*lb", part, re.I)
            dose = float(dm.group(1)) if dm else 9.5
            lim, lab = _astm("MasterLife 300D", "lb", cfg)
            total = dose * yards
            # density ~ SG 1.1 x 62.4 = 68.6 lb/ft³ (typical for this admixture —
            # swap in the exact figure from the product's TDS/COA if needed)
            mats.append(("MasterLife 300D", "lb", 68.6, dose, total, total, lim, lab))
            break
    # MPL materials table reflects the fiber product actually used on this ticket.
    mpl = [dict(r) for r in (cfg.get("material_mpl", []) or [])]
    if chosen_fiber:
        for r in mpl:
            if "fiber" in (str(r.get("material", "")) + str(r.get("source", ""))).lower():
                r["source"] = chosen_fiber
                break
    data = {
        "report_date": prod_date or _uk_to_us_date(p.get("report_date", "")) or "",
        "sales_tax_pct": cfg.get("sales_tax_pct", 8.25),
        "company": cfg["company"],
        "weather": {"time": "-", "cond": "-", "temp": "-", "humidity": "-", "wind": "-", "pressure": "-", "vis": "-"},
        "order": {
            "plant": o.get("plant", "") or "-",
            "recipe": o.get("recipe", "") or "-",
            "customer": o.get("customer", "") or "-",
            "cust_phone": "-",
            "site_no": o.get("site_no", "") or "-",
            "site_addr": o.get("site_addr", "") or "-",
            "mileage": "-", "drive_time": "-",
            "vrn": o.get("vrn", "") or "-",
            "driver": "-",
            "qty": qty or "-",
            "ordered": qty or "-",
            "load_no": o.get("load_no", "") or "-",
            "user": "-", "sales_rep": "-",
        },
        "batches": batches,
        "materials": mats,
        "mpl": mpl,
        "totals": {
            "Water": (_num(t.get("water_sum")), _num(t.get("water_per"))),
            "Binder": (binder_lb, _num(t.get("binder_per"))),
            "Aggregate (Dry weight)": (_num(t.get("agg_sum")), _num(t.get("agg_per"))),
            "Total weight": (_num(t.get("total_sum")), _num(t.get("total_per"))),
        },
        "process": {
            "Total mixing time": pr.get("total_mixing_time", "") or "-",
            "Ø Mixing time": pr.get("avg_mixing_time", "") or "-",
            "Ø Mixer load": pr.get("avg_mixer_load", "") or "-",
            "Concrete slump": concrete_slump,
            "Water correction": _with_gallons(pr.get("water_correction", "")),
            "w/c (total water ÷ binder)": f"{wc_calc:.2f}" if wc_calc is not None else "-",
            "max w/c": f"{rule_wc:.2f}",
        },
        "binder_lb": binder_lb,
        # Drives the "Max Water Allowed to Add" box: computed ratio, never the printed one.
        "wc_eq": wc_calc if wc_calc is not None else 0.0,
        "water_lb": water_lb,
        "max_wc": rule_wc,
        "yards": yards,
        "req_slump": req_slump,
    }
    # Water added on site, measured by the truck's mixer sensor (Job Complete
    # button). Shown as its own line in the process block. None = no reading.
    mw = cfg.get("_mixer_water")
    if mw is not None:
        try:
            data["process"]["Water added (mixer)"] = f"{float(mw):.1f} gal"
        except (TypeError, ValueError):
            pass
    # TxDOT concrete-temperature rise: the temp when the truck went EN ROUTE and again
    # when it started POURING, each its own process-block line (like the water line),
    # plus the rise between them. None = that reading wasn't captured.
    te = cfg.get("_mixer_temp_enroute")
    tp = cfg.get("_mixer_temp_pour")
    try:
        if te is not None:
            data["process"]["Concrete temp (en route)"] = f"{float(te):.0f} °F"
        if tp is not None:
            data["process"]["Concrete temp (at pour)"] = f"{float(tp):.0f} °F"
        if te is not None and tp is not None:
            data["process"]["Concrete temp rise"] = f"+{float(tp) - float(te):.0f} °F"
    except (TypeError, ValueError):
        pass
    # Total drum revolutions for the load, from the truck's drum-rotation sensor (TxDOT).
    # Its own process-block line, like the water/temp lines. None = no reading.
    dr = cfg.get("_mixer_total_revs")
    if dr is not None:
        try:
            data["process"]["Drum revolutions"] = f"{int(round(float(dr))):,}"
        except (TypeError, ValueError):
            pass

    # Pricing block, from the price sheet + order context (set by convert()).
    px = cfg.get("_pricing") or {}
    if px.get("sheet"):
        try:
            from ..pricing import compute_pricing
            data["pricing"] = compute_pricing(
                px.get("sheet"), px.get("mix") or o.get("recipe", ""),
                px.get("customer") or o.get("customer", ""),
                px.get("order_qty"), qty,
                materials=mats, order_admixtures=px.get("order_admixtures", ""))
        except Exception as e:
            print("pricing compute failed:", e)
    return data


if __name__ == "__main__":
    import sys, generator
    cfg = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
    data = read_protocol(sys.argv[1], cfg)
    out = os.path.join(HERE, "PROTOCOL_out.pdf")
    generator.render_ticket(data, out)
    print("customer:", data["order"]["customer"])
    print("recipe  :", data["order"]["recipe"])
    print("load    :", data["order"]["load_no"], "| qty:", data["order"]["qty"])
    print("materials:", len(data["materials"]), "| batches:", len(data["batches"]))
    print("wrote", out)
