"""Turn an uploaded batch ticket into the branded Aussieblock ticket.

Routing:
  • PDF  -> dornerBatch "Total batch protocol" -> read_protocol (AI, full data) ->
            generator.render_ticket  (the complete branded Total Batch Protocol)
  • image (photo) -> handwritten field ticket -> read_ticket -> delivery_ticket

Needs ANTHROPIC_API_KEY in the env; if it's absent, available() is False and the
caller keeps the original upload as-is.
"""
import os
import io
import re
import json
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))


def available() -> bool:
    """True when we can brand a ticket (the vision key is configured)."""
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def _cfg() -> dict:
    cfg = json.load(open(os.path.join(HERE, "ticket_config.json"), encoding="utf-8"))
    cfg["anthropic_api_key"] = os.environ.get("ANTHROPIC_API_KEY", "")
    return cfg


def _is_pdf(data: bytes, filename: str) -> bool:
    return (filename or "").lower().endswith(".pdf") or data[:5] == b"%PDF-"


_MAX_PX = 1600   # longest side sent to the vision reader (plenty for typed text)


def _downscale_to_jpeg(img_bytes: bytes, out_path: str) -> bool:
    """Open an image's bytes and save a downscaled JPEG using PIL 'draft' mode,
    which decodes large JPEGs at reduced resolution -> low memory. Returns False
    if PIL can't open it."""
    from PIL import Image
    try:
        im = Image.open(io.BytesIO(img_bytes))
        im.draft("RGB", (_MAX_PX, _MAX_PX))   # cheap partial decode for big JPEGs
        im = im.convert("RGB")
        im.thumbnail((_MAX_PX, _MAX_PX))
        im.save(out_path, "JPEG", quality=85)
        im.close()
        return True
    except Exception:
        return False


_MAX_PAGES = 4   # a plant protocol is 1 page, sometimes 2; cap so a stray big PDF can't run away


def _pdf_page_to_jpeg(doc, page, out_path: str) -> None:
    """One PDF page -> a modest JPEG at out_path, low-memory: a scanned page is
    usually ONE big embedded image, so pull that out and downscale it cheaply
    instead of rendering the whole page at high res; a vector/text page (small)
    is rendered instead."""
    done = False
    try:
        imgs = page.get_images(full=True)
        if imgs:
            xref = max(imgs, key=lambda im: (im[2] or 0) * (im[3] or 0))[0]
            ext = doc.extract_image(xref)
            if ext and ext.get("image"):
                done = _downscale_to_jpeg(ext["image"], out_path)
    except Exception:
        done = False
    if not done:
        pix = page.get_pixmap(dpi=170)   # vector/text PDF (small) — readable render
        pix.save(out_path)
        pix = None


def _to_image_files(data: bytes, filename: str) -> list:
    """Write the ticket out as modest JPEGs for the vision reader — ONE PER PAGE
    for a PDF (the batch plant sometimes prints a long protocol on two pages, and
    reading only the first lost the rest of the material rows, the totals and the
    process block), a single JPEG for a photo. Low-memory path so big scans don't
    blow up the worker. Returns the temp file paths, in page order."""
    import gc
    paths = []
    if _is_pdf(data, filename):
        import fitz  # PyMuPDF
        doc = fitz.open(stream=data, filetype="pdf")
        try:
            for i in range(min(len(doc), _MAX_PAGES)):
                tmp = tempfile.NamedTemporaryFile(delete=False, suffix=f"_p{i + 1}.jpg")
                tmp.close()
                _pdf_page_to_jpeg(doc, doc[i], tmp.name)
                paths.append(tmp.name)
        finally:
            doc.close()
            doc = None
    else:
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".jpg")
        tmp.close()
        _downscale_to_jpeg(data, tmp.name)
        paths.append(tmp.name)
    gc.collect()
    return paths


def _to_image_file(data: bytes, filename: str) -> str:
    """Back-compat: just the first page/image."""
    return _to_image_files(data, filename)[0]


def _mix_design_from(materials) -> dict:
    """Collapse the protocol's material rows into the app's mix-design grid, keeping
    Portland cement and slag as SEPARATE rows so the materials tracker can read each
    one's actual batched weight. 'Slag Cement' counts as slag (checked before cement).
    Aggregates (rock/sand) and admixtures (fiber/retarder/water reducer) carry
    their actual too — the tracker draws usage + cost off these. Admixture cells keep
    a 'unit' (lb for fiber, oz for liquids) since their cost rate is per that unit."""
    md = {k: {"design": "", "target": "", "actual": ""}
          for k in ["rock", "sand", "cement", "slag", "air", "water",
                    "fiber", "retarder", "water_reducer", "e5_lfa", "masterset_534"]}
    cem = [0.0, 0.0, 0.0]   # recipe / target / actual lb
    slag = [0.0, 0.0, 0.0]
    for row in materials or []:
        try:
            name, unit, dens, rec, sv, av, lim, lab = row
        except (ValueError, TypeError):
            continue
        n = str(name).lower()
        cell = {"design": f"{rec:g}", "target": f"{sv:,.0f}", "actual": f"{av:,.0f}"}
        adx = {**cell, "unit": str(unit or "").strip() or "lb"}
        if "gravel" in n or "agg1" in n:
            md["rock"] = cell
        elif "sand" in n or "agg2" in n:
            md["sand"] = cell
        elif "slag" in n:
            slag[0] += rec; slag[1] += sv; slag[2] += av
        elif "cem" in n or "portland" in n:
            cem[0] += rec; cem[1] += sv; cem[2] += av
        elif "fiber" in n or "matrix" in n:
            md["fiber"] = adx
        # E5 Liquid Fly Ash — match before plain "water" (some sheets print "liquid
        # fly ash"; "fly ash" alone also counts).
        elif re.search(r"\be5\b|liquid\s*fly\s*ash|\blfa\b|fly\s*ash", n):
            md["e5_lfa"] = adx
        # Water reducer must be checked BEFORE plain water (the name contains "water").
        # "Master/Macier X-Seed 66" is this plant's water reducer (read off the ticket
        # either way), so match the distinctive "x-seed" token regardless of prefix.
        elif re.search(r"reduc|glenium|polyheed|pozzolith|wrda|daracem|\bwr\b|\badva\b|plastol|mira|x[\s-]*seed", n):
            md["water_reducer"] = adx
        # MasterSet 534 — its own row (billed per gallon). Checked before the
        # retarder match so a "MasterSet ..." name never lands on Delvo.
        elif re.search(r"\b534\b", n):
            md["masterset_534"] = adx
        # Set retarder — this plant uses "MasterSet DELVO" (a Type D retarder); also
        # catch generic retarder/stabilizer names.
        elif re.search(r"delvo|retard|stabiliz|recover|\bdtd\b", n):
            md["retarder"] = adx
        # Air-entrainer — this plant uses "MasterAir AE90"; also catch other common
        # air-entraining admixture names/brands.
        elif re.search(r"masterair|air\s*entrain|\bae\s*90\b|daravair|darex\s*a|micro-?air|eucon\s*aea", n):
            md["air"] = adx
        elif "water" in n:
            md["water"] = cell
    if cem[1] or cem[2]:
        md["cement"] = {"design": f"{cem[0]:g}", "target": f"{cem[1]:,.0f}", "actual": f"{cem[2]:,.0f}"}
    if slag[1] or slag[2]:
        md["slag"] = {"design": f"{slag[0]:g}", "target": f"{slag[1]:,.0f}", "actual": f"{slag[2]:,.0f}"}
    return md


def _batch_data_from(d: dict) -> dict:
    """The app's nested batch_data from a parsed typed protocol (powers the silo
    tracker's actual-usage draw-down and the in-app ticket view)."""
    o = d.get("order") or {}
    return {
        "date": d.get("report_date", ""), "cash_charge": "", "customer_phone": "",
        "product_name": o.get("recipe", ""), "plant": o.get("plant", ""), "air": "",
        "load": o.get("load_no", ""), "ordered": o.get("qty", ""), "delivered": o.get("qty", ""),
        "water_reducer": "", "retarder": "",
        "times": {"left_plant": "", "a_train_pr": "", "left_job": "", "return_plant": ""},
        "inspector": "", "received_by": "",
        "mix_design": _mix_design_from(d.get("materials") or []),
        "pricing": {"unit_price": "", "extended": "", "subtotal": "", "tax1": "", "tax2": "",
                    "total": "", "job_running_total": ""},
        "_kind": "typed protocol",
    }


def _qty_num(v):
    """First number in a quantity string ("6.858 yd³" -> 6.858, ".5" -> 0.5). None
    when there isn't one — a protocol with no quantity renders as "-"."""
    if v is None:
        return None
    m = re.search(r"\d*\.?\d+", str(v).replace(",", ""))
    return float(m.group()) if m else None


def _ticket_qty(d: dict, typed: bool):
    """The yardage the branded ticket itself reports — the plant's batched quantity
    for a typed protocol, the delivered figure off a handwritten field ticket. This
    is the number printed in the ticket's Quantity row, so the caller can hold the
    dispatcher's entered yardage to it. None when the ticket carries no quantity."""
    if typed:
        return _qty_num((d.get("order") or {}).get("qty"))
    return _qty_num(d.get("delivered_qty") or d.get("delivered")
                    or d.get("ordered_qty") or d.get("ordered"))


def convert(data: bytes, filename: str, customer_name: str = None, site: str = None,
            order_mix: str = None, order_qty=None, price_sheet: dict = None,
            order_admixtures: str = "", return_data: bool = False, load_label: str = None,
            mixer_water=None, mixer_temp_enroute=None, mixer_temp_pour=None, truck: str = None,
            mixer_total_revs=None, prior_yards=None, pour_ordered=None):
    """Read the uploaded ticket and render the branded PDF. Returns PDF bytes, or
    (pdf_bytes, batch_data, ticket_qty) when return_data=True — batch_data is the
    parsed nested record for a typed protocol (with cement & slag actuals), else
    None, and ticket_qty is the yardage printed on the ticket as a float (None when
    the ticket carries none).
    Raises on any failure (the caller falls back to the original)."""
    cfg = _cfg()
    # context the reader uses to compute the ticket's pricing block
    cfg["_pricing"] = {"sheet": price_sheet, "mix": order_mix,
                       "customer": customer_name, "order_qty": order_qty,
                       "order_admixtures": order_admixtures}
    cfg["_mixer_water"] = mixer_water   # gal of on-site water from the mixer sensor (or None)
    cfg["_mixer_temp_enroute"] = mixer_temp_enroute   # concrete temp (°F) when the truck went en route
    cfg["_mixer_temp_pour"] = mixer_temp_pour         # concrete temp (°F) when it started pouring
    cfg["_mixer_total_revs"] = mixer_total_revs       # total drum revolutions for the load (TxDOT), or None
    imgs = _to_image_files(data, filename)   # one JPEG per page
    out = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
    out.close()
    batch_data = None
    ticket_qty = None
    try:
        if _is_pdf(data, filename):
            # Typed dornerBatch "Total batch protocol" — full materials/batches/water.
            from . import read_protocol, generator
            d = read_protocol.read_protocol(imgs, cfg)   # every page goes to the reader
            if isinstance(d.get("order"), dict):
                if customer_name:
                    d["order"]["customer"] = customer_name   # order is authoritative for who it's for
                if site:
                    d["order"]["site_addr"] = site           # …and for the job-site address
                if truck:
                    # …and for which truck ran it. The batch plant's protocol carries
                    # whatever vehicle was selected in dornerBatch, which is wrong when
                    # the load is re-assigned (or the operator picked the wrong truck).
                    # Dispatch knows what actually hauled it, so that wins.
                    d["order"]["vrn"] = truck
                if load_label:
                    d["order"]["load_no"] = load_label       # "3 of 6" — which load of the pour
            # Running volume on a pour: yards on earlier loads + this ticket's yards,
            # shown top-right so the crew can see where the pour stands.
            if prior_yards is not None:
                this_qty = _ticket_qty(d, typed=True) or _qty_num(order_qty) or 0.0
                d["running"] = {"total": float(prior_yards) + this_qty,
                                "ordered": _qty_num(pour_ordered), "load": load_label or ""}
            generator.render_ticket(d, out.name)
            ticket_qty = _ticket_qty(d, typed=True)
            try:
                batch_data = _batch_data_from(d)   # cement & slag actuals for the silo tracker
            except Exception as e:
                print("batch_data extract failed:", e)
        else:
            # Handwritten field-ticket photo — summary delivery ticket.
            from . import read_ticket, delivery_ticket
            d = read_ticket.read_ticket(imgs[0], cfg)
            if customer_name:
                d["customer"] = customer_name
            if site:
                # The address on the order card is authoritative — override whatever
                # was read off the paper (handwriting is easy to misread).
                d["job_address"] = site
                d["site"] = site
            if load_label:
                d["load"] = load_label        # "3 of 6" — which load of the pour
            delivery_ticket.render_delivery_ticket(d, out.name)
            ticket_qty = _ticket_qty(d, typed=False)
        with open(out.name, "rb") as fh:
            pdf = fh.read()
        return (pdf, batch_data, ticket_qty) if return_data else pdf
    finally:
        for p in (*imgs, out.name):
            try:
                os.remove(p)
            except OSError:
                pass
