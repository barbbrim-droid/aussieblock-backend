"""
generator.py  -- Aussieblock branded batch ticket renderer (100% offline)

Pure-Python PDF generation via fpdf2. No native libraries, no internet.
Bundles cleanly into a single Windows .exe with PyInstaller.

Input:  a `data` dict (produced by parser.py from a dornerBatch protocol)
Output: a branded one-page PDF identical in layout to the Aussieblock ticket.
"""
import os, sys
from fpdf import FPDF

# ---- brand palette ----
INK   = (31, 42, 55)     # dark navy header bars
ORANGE = (231, 115, 42)
GREEN = (21, 128, 61)
RED   = (220, 38, 38)
SHADE = (239, 237, 232)  # light label shading
GREY  = (107, 114, 128)
WATER_LB_PER_GAL = 8.345
MIN_MATERIAL_ROWS = 8   # reserve blank rows so an added admixture has room

def _res(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)
HERE = os.path.dirname(os.path.abspath(__file__))
LOGO = _res("ab_logo.png")


def _pct(sv, av):
    return 0.0 if not sv else (av - sv) / sv * 100.0


def _max_water(binder_lb, wc_eq, max_wc):
    lb = max(0.0, (max_wc - wc_eq) * binder_lb)
    return lb, lb / WATER_LB_PER_GAL


class Ticket(FPDF):
    def header(self):
        pass

    def footer(self):
        pass


def render_ticket(data, out_path):
    d = data
    pdf = Ticket(orientation="P", unit="mm", format="Letter")
    pdf.set_auto_page_break(False)
    pdf.set_margins(10, 9, 10)
    pdf.add_font("DejaVu","",_res("DejaVuSans.ttf"))
    pdf.add_font("DejaVu","B",_res("DejaVuSans-Bold.ttf"))
    pdf.add_page()
    W = pdf.w - 20  # usable width ~ 195.9mm
    BAR = 5.6       # section header bar height
    GAP = 2.2       # gap before each section

    # ---- fit-to-one-page: ease the data row height down on a tall ticket ----
    # Auto page-break is off and the whole ticket is laid out top-down on one Letter
    # sheet. A TxDOT ticket adds the MPL block, which on a full mix pushes the
    # signature + terms + caustic warning off the bottom (the disclaimer got clipped).
    # Count the rows whose height scales with RH and, if the roomy 4.6 mm default
    # would overflow, shrink RH (to a 3.5 mm floor) so everything — disclaimer
    # included — fits. Tickets that already fit keep the full 4.6 mm. The terms block
    # below also pins to the page bottom and self-shrinks as a final backstop.
    _rcp = (d.get("order", {}).get("recipe", "") or "").lower()
    _is_txdot = "txdot" in _rcp or "class " in _rcp
    _mpl_rows = ((len(d.get("mpl") or []) + 1) // 2) if (d.get("mpl") and _is_txdot) else 0
    _scaled_rows = (8                                              # ORDER INFORMATION
                    + 5                                            # BATCHES (header + 4)
                    + max(len(d.get("materials") or []), MIN_MATERIAL_ROWS)  # BATCH INFORMATION
                    + 1 + max(len(d.get("totals") or {}), len(d.get("process") or {}))  # totals/process
                    + _mpl_rows)                                   # MPL (TxDOT only)
    _fixed = 113.0 if _mpl_rows else 105.0          # non-row furniture (header, bars, sig box…) — measured off real renders
    _target_bottom = pdf.h - 6.0 - 34.0             # page minus bottom margin minus terms+warning block (the 2026-10 terms run ~9 lines)
    RH = max(3.5, min(4.6, (_target_bottom - _fixed) / max(_scaled_rows, 1)))   # 3.5 mm floor still clears the 6.9 pt row text

    # ---------- top band: logo (left) / company / weather ----------
    top_y = pdf.get_y()
    c = d["company"]
    # logo top-left (not centered)
    logo_w = 26
    try:
        pdf.image(LOGO, x=10, y=top_y, w=logo_w)
    except Exception:
        pass
    # company block to the right of the logo
    cx = 10 + logo_w + 5
    pdf.set_xy(cx, top_y)
    pdf.set_text_color(*INK); pdf.set_font("DejaVu", "B", 12)
    pdf.cell(95, 5, c["name"])
    yy = top_y + 6
    pdf.set_font("DejaVu", "", 7.5); pdf.set_text_color(55, 65, 81)
    for line in [c["addr"], c["city"], c["phone"], c["emails"]]:
        pdf.set_xy(cx, yy); pdf.cell(95, 3.6, line); yy += 3.6

    # running volume on a pour — top right, big, so it's seen at a glance
    rv = d.get("running")
    if rv:
        def _yd(v):
            return f"{round(float(v), 2):g}"
        bw, bh = 58, 21
        rx = 10 + W - bw
        pdf.set_draw_color(*ORANGE); pdf.set_line_width(0.6)
        pdf.rect(rx, top_y, bw, bh)
        pdf.set_xy(rx, top_y + 1.2); pdf.set_font("DejaVu", "B", 7); pdf.set_text_color(*ORANGE)
        pdf.cell(bw, 3.5, "RUNNING VOLUME", align="C")
        pdf.set_xy(rx, top_y + 5.2); pdf.set_font("DejaVu", "B", 18); pdf.set_text_color(*INK)
        pdf.cell(bw, 8, f"{_yd(rv['total'])} yd³", align="C")
        sub = []
        if rv.get("ordered"):
            sub.append(f"of {_yd(rv['ordered'])} yd³ ordered")
        if rv.get("load"):
            sub.append(f"Load {rv['load']}")
        if sub:
            pdf.set_xy(rx, top_y + 14.2); pdf.set_font("DejaVu", "", 7); pdf.set_text_color(55, 65, 81)
            pdf.cell(bw, 3.5, "  ·  ".join(sub), align="C")
        pdf.set_line_width(0.2)

    pdf.set_y(top_y + 22)
    pdf.ln(1)
    # orange rule
    pdf.set_draw_color(*ORANGE); pdf.set_line_width(0.6)
    y = pdf.get_y(); pdf.line(10, y, 10 + W, y); pdf.ln(2)

    # ---------- title bar ----------
    ty = pdf.get_y()
    # report date box pinned at far right
    bx = 10 + W - 40
    pdf.set_draw_color(150, 150, 150); pdf.set_line_width(0.2)
    pdf.set_xy(bx, ty)
    pdf.set_font("DejaVu", "", 6); pdf.set_text_color(*GREY)
    pdf.cell(40, 3.2, "Report Date", border="LTR", align="C")
    pdf.set_xy(bx, ty + 3.2); pdf.set_font("DejaVu", "B", 12); pdf.set_text_color(*INK)
    pdf.cell(40, 5, d["report_date"], border="LRB", align="C")
    # title centered across the full page width
    pdf.set_xy(10, ty)
    pdf.set_text_color(*INK); pdf.set_font("DejaVu", "B", 19)
    pdf.cell(W, 8, "Total Batch Protocol", align="C")
    pdf.set_y(ty + 9)

    def section(title):
        pdf.ln(GAP)
        pdf.set_fill_color(*INK); pdf.set_text_color(255, 255, 255)
        pdf.set_font("DejaVu", "B", 10)
        pdf.cell(W, BAR, "  " + title, ln=1, fill=True)

    def kv_row(k, v, kw=0.30):
        pdf.set_draw_color(201, 205, 211); pdf.set_line_width(0.2)
        pdf.set_font("DejaVu", "B", 8); pdf.set_text_color(*INK)
        pdf.set_fill_color(*SHADE)
        pdf.cell(W * kw, RH, "  " + k, border=1, fill=True)
        pdf.set_font("DejaVu", "", 8)
        pdf.cell(W * (1 - kw), RH, "  " + str(v), border=1, ln=1)

    # ---------- ORDER INFORMATION ----------
    section("ORDER INFORMATION")
    o = d["order"]
    for k, v in [
        ("Plant", o["plant"]), ("Recipe no. / Name", o["recipe"]),
        ("Customer no. / Name", o["customer"]),
        ("Construction site no. / Name", o["site_no"]),
        ("Construction Site Address", o["site_addr"]),
        ("Vehicle no. / VRN", o["vrn"]),
        ("Quantity", o["qty"]),
        ("Load Number", o["load_no"]),
    ]:
        kv_row(k, v)

    # ---------- BATCHES ----------
    # Two columns side by side → always room for up to 8 batches in 4 rows
    # (keeps the page on one sheet alongside the materials + MPL block). Batches
    # fill the left column top-to-bottom (1-4), then the right column (5-8).
    section("BATCHES")
    pdf.set_draw_color(201, 205, 211); pdf.set_line_width(0.2)
    bhalf = W / 2
    cwb = [bhalf * 0.28, bhalf * 0.44, bhalf * 0.28]
    pdf.set_fill_color(*INK); pdf.set_text_color(255, 255, 255); pdf.set_font("DejaVu", "B", 7.0)
    for _ in range(2):
        pdf.cell(cwb[0], RH, "Batch no.", border=1, align="C", fill=True)
        pdf.cell(cwb[1], RH, "Prod. time", border=1, align="C", fill=True)
        pdf.cell(cwb[2], RH, "Batch qty", border=1, align="C", fill=True)
    pdf.ln(RH)
    pdf.set_text_color(*INK); pdf.set_font("DejaVu", "", 7.6)
    SLOTS, BROWS = 8, 4
    bl = list(d["batches"])[:SLOTS]
    for r in range(BROWS):
        for col in range(2):
            idx = col * BROWS + r          # column-major: 1-4 left, 5-8 right
            n, ts, q = bl[idx] if idx < len(bl) else ("", "", "")
            pdf.cell(cwb[0], RH, n, border=1, align="C")
            pdf.cell(cwb[1], RH, ts, border=1, align="C")
            pdf.cell(cwb[2], RH, q, border=1, align="C")
        pdf.ln(RH)

    # ---------- BATCH INFORMATION ----------
    section("BATCH INFORMATION")
    # widths sum to W
    cw = [w * W / 193.0 for w in [46, 12, 16, 20, 22, 22, 20, 18, 17]]
    heads = [("Material name / Silo name", "L"), ("Unit", "C"), ("Density\n(lb/ft³)", "C"),
             ("Recipe\n(SV)", "C"), ("Set value\n(SV)", "C"), ("Actual value\n(AV)", "C"),
             ("Diff.\nAV - SV", "C"), ("% Diff.", "C"), ("Allowable\nASTM C94", "C")]
    pdf.set_font("DejaVu", "B", 6.8)
    hy = pdf.get_y()
    HH, lh = 8.0, 2.9
    pdf.set_fill_color(*INK)
    pdf.rect(10, hy, W, HH, style="F")          # one even dark band
    pdf.set_text_color(255, 255, 255)
    x = 10
    for (txt, al), wd in zip(heads, cw):
        nlines = txt.count("\n") + 1
        pdf.set_xy(x, hy + (HH - nlines * lh) / 2)   # vertically centered
        pdf.multi_cell(wd, lh, txt, border=0, align=al,
                       new_x="RIGHT", new_y="TOP", max_line_height=lh)
        x += wd
    pdf.set_xy(10, hy + HH)
    pdf.set_text_color(*INK); pdf.set_draw_color(201, 205, 211); pdf.set_font("DejaVu", "", 6.9)
    for name, unit, dens, recipe, sv, av, lim, lab in d["materials"]:
        diff = av - sv
        p = _pct(sv, av)
        ok = abs(p) <= lim
        # The value columns follow the material's OWN unit, not a fixed "lb":
        # solids (cement/aggregate/water) and Mac Matrix Fiber read in lb, while
        # liquid admixtures read in oz / fl oz exactly as the protocol reports them.
        u = (unit or "lb").strip() or "lb"
        cells = [
            (" " + name, "L", INK), (unit, "C", INK), (f"{dens:g}" if dens else "", "C", INK),
            (f"{recipe:g} {u}", "C", INK), (f"{sv:,.2f} {u}", "C", INK),
            (f"{av:,.2f} {u}", "C", INK), (f"{diff:+,.2f} {u}", "C", INK),
            (f"{p:+.2f}%", "C", GREEN if ok else RED), (lab, "C", INK),
        ]
        bold = [False, False, False, False, False, True, False, True, False]
        for (val, al, col), wd, b in zip(cells, cw, bold):
            pdf.set_text_color(*col); pdf.set_font("DejaVu", "B" if b else "", 6.9)
            pdf.cell(wd, RH, val, border=1, align=al)
        pdf.ln(RH)
    # always leave a few blank rows under the last material for extra admixtures
    pdf.set_text_color(*INK); pdf.set_font("DejaVu", "", 6.9)
    for _ in range(max(0, MIN_MATERIAL_ROWS - len(d["materials"]))):
        for wd in cw:
            pdf.cell(wd, RH, "", border=1)
        pdf.ln(RH)

    # ---------- two-column: totals + process ----------
    pdf.ln(GAP)
    twy = pdf.get_y()
    half = (W - 4) / 2
    # left: totals
    pdf.set_xy(10, twy)
    pdf.set_fill_color(*INK); pdf.set_text_color(255, 255, 255); pdf.set_font("DejaVu", "B", 7.8)
    pdf.cell(half * 0.42, RH, "", fill=True)
    pdf.cell(half * 0.25, RH, "Σ", align="C", fill=True)
    pdf.cell(half * 0.33, RH, "Σ / yd³", align="C", fill=True, ln=2)
    pdf.set_x(10); pdf.set_text_color(*INK); pdf.set_draw_color(201, 205, 211)
    for k, (a, b) in d["totals"].items():
        is_total = k == "Total weight"
        pdf.set_font("DejaVu", "B", 7.8)
        pdf.cell(half * 0.42, RH, "  " + k, border=1)
        pdf.set_font("DejaVu", "B" if is_total else "", 7.8)
        pdf.cell(half * 0.25, RH, f"{a:,.2f} lb", border=1, align="C")
        pdf.cell(half * 0.33, RH, f"{b:,.2f} lb/yd³", border=1, align="C", ln=2)
        pdf.set_x(10)
    left_end = pdf.get_y()

    # right: process key-values
    pdf.set_xy(10 + half + 4, twy)
    rx = 10 + half + 4
    pdf.set_draw_color(201, 205, 211)
    for k, v in d["process"].items():
        pdf.set_x(rx)
        pdf.set_font("DejaVu", "B", 7.8); pdf.set_fill_color(*SHADE); pdf.set_text_color(*INK)
        pdf.cell(half * 0.62, RH, "  " + k, border=1, fill=True)
        pdf.set_font("DejaVu", "B", 7.8)
        pdf.cell(half * 0.38, RH, str(v) + "  ", border=1, align="R", ln=2)
    right_end = pdf.get_y()

    # ---------- approved materials (TxDOT MPL) ----------
    # Fixed per-material producer + Material Producer List code, configured in
    # ticket_config.json. Sits below the totals as a certification block; a blank
    # code prints "pending" so a not-yet-listed producer is obvious.
    # TxDOT ONLY — the MPL certification block is a TxDOT requirement, so it's
    # shown only when the recipe is a TxDOT class (e.g. "Class A … TxDOT");
    # commercial/PSI mixes get a clean ticket without it.
    rcp = (d.get("order", {}).get("recipe", "") or "").lower()
    is_txdot = "txdot" in rcp or "class " in rcp
    mpl = d.get("mpl") or []
    if mpl and is_txdot:
        pdf.set_y(max(left_end, right_end) + GAP)
        my = pdf.get_y()
        pdf.set_fill_color(*INK); pdf.rect(10, my, W, BAR, style="F")
        pdf.set_xy(10, my + (BAR - 3) / 2); pdf.set_text_color(255, 255, 255)
        pdf.set_font("DejaVu", "B", 7.2)
        pdf.cell(W, 3, "  Approved Materials — TxDOT Material Producer List (MPL)", align="L")
        pdf.set_y(my + BAR)
        pdf.set_draw_color(201, 205, 211); pdf.set_text_color(*INK)
        colw = W / 2
        rows = (len(mpl) + 1) // 2
        for r in range(rows):
            for j in range(2):
                idx = r * 2 + j
                if idx < len(mpl):
                    m = mpl[idx]
                    parts = [m.get("source", ""), m.get("dms", "")]
                    if m.get("mpl"):
                        parts.append(f"#{m['mpl']}")
                    elif not m.get("dms"):
                        parts.append("pending approval")
                    detail = "  ·  ".join(p for p in parts if p) + " "
                    pdf.set_font("DejaVu", "B", 6.6)
                    pdf.cell(colw * 0.42, RH, "  " + m.get("material", ""), border="LTB")
                    pdf.set_font("DejaVu", "", 6.4)
                    pdf.cell(colw * 0.58, RH, detail, border="RTB", align="R")
                else:
                    pdf.cell(colw, RH, "", border=0)
            pdf.ln(RH)
        right_end = pdf.get_y()
        left_end = pdf.get_y()

    # ---------- footer: signature + max water ----------
    pdf.set_y(max(left_end, right_end) + 2)
    fy = pdf.get_y()
    mw_lb, mw_gal = _max_water(d["binder_lb"], d["wc_eq"], d["max_wc"])
    box_h = 28
    # signature box
    pdf.set_draw_color(201, 205, 211); pdf.set_line_width(0.2)
    pdf.rect(10, fy, half, box_h)
    pdf.set_xy(12, fy + 4)
    pdf.set_font("DejaVu", "B", 8); pdf.set_text_color(*INK)
    pdf.cell(half - 4, 4, "Total water added at construction site:")
    pdf.line(12, fy + 12, 10 + half - 24, fy + 12)             # fill-in line
    pdf.set_xy(10 + half - 22, fy + 8.5); pdf.set_font("DejaVu", "", 7.5); pdf.set_text_color(*GREY)
    pdf.cell(20, 4, "gallons")
    pdf.set_xy(12, fy + 16); pdf.set_font("DejaVu", "B", 8); pdf.set_text_color(*INK)
    pdf.cell(half - 4, 4, "Customer / Contractor Signature:")
    pdf.line(12, fy + 26, 10 + half - 3, fy + 26)              # signature line (room to sign above)
    # max water box (red)
    pdf.set_draw_color(*RED); pdf.set_line_width(0.4)
    pdf.rect(10 + half + 4, fy, half, box_h)
    pdf.set_xy(10 + half + 6, fy + 7)
    pdf.set_text_color(*RED); pdf.set_font("DejaVu", "B", 11)
    pdf.cell(half - 4, 5, "Max Water Allowed to Add:")
    pdf.set_xy(10 + half + 4, fy + 16)
    pdf.set_font("DejaVu", "B", 18)
    pdf.cell(half - 3, 8, f"{mw_gal:.1f} gal", align="R")
    pdf.set_xy(10 + half + 4, fy + 25)
    pdf.set_font("DejaVu", "", 6.5); pdf.set_text_color(*GREY)
    pdf.cell(half - 3, 3, f"({mw_lb:.1f} lb  -  at max w/c {d['max_wc']})", align="R")

    # ---------- terms & conditions + caustic warning ----------
    # Auto page-break is off, so this block has no bottom anchor: on a tall ticket
    # (extra material rows, a long MPL list) it flowed off the page and the caustic
    # warning got clipped. Pin it to the bottom of the sheet instead, and if the
    # content above crowds it, shrink the terms line-height to fit — so the warning
    # always prints in full and never overlaps the signature boxes.
    from fpdf.enums import MethodReturnValue
    try:
        from .delivery_ticket import TERMS, WARNING
    except ImportError:                       # standalone (PyInstaller) context
        from delivery_ticket import TERMS, WARNING

    BOT_MARGIN = 6.0                       # clear space kept at the very bottom edge
    HDR_H, GAP_H, WARN_LH = 3.0, 2.0, 3.0
    content_bottom = fy + box_h + 2        # where the signature / max-water boxes end

    def _block_h(term_lh):
        pdf.set_font("DejaVu", "", 5.2)
        th = pdf.multi_cell(W, term_lh, TERMS, align="J", dry_run=True, output=MethodReturnValue.HEIGHT)
        pdf.set_font("DejaVu", "B", 6.4)
        wh = pdf.multi_cell(W, WARN_LH, WARNING, dry_run=True, output=MethodReturnValue.HEIGHT)
        return HDR_H + th + GAP_H + wh, th, wh

    term_lh = 2.3
    block_h, th, wh = _block_h(term_lh)
    avail = pdf.h - BOT_MARGIN - content_bottom
    if block_h > avail and avail > 0:      # too tight — compress the (tall) terms text
        term_lh = max(1.8, (avail - (HDR_H + GAP_H + wh)) / max(th / term_lh, 0.1))
        block_h, th, wh = _block_h(term_lh)

    if os.environ.get("TICKET_DEBUG"):
        print(f"ticket fit: RH={RH:.2f} rows={_scaled_rows} mpl_rows={_mpl_rows} fixed={_fixed} target={_target_bottom:.1f} content_bottom={content_bottom:.1f} avail={avail:.1f} block_h={block_h:.1f} term_lh={term_lh:.2f}")
    top = max(content_bottom, pdf.h - BOT_MARGIN - block_h)   # pin to page bottom
    pdf.set_y(top)
    pdf.set_x(10); pdf.set_font("DejaVu", "B", 6); pdf.set_text_color(*INK)
    pdf.cell(W, HDR_H, "TERMS & CONDITIONS", ln=1)
    pdf.set_x(10); pdf.set_font("DejaVu", "", 5.2); pdf.set_text_color(*GREY)
    pdf.multi_cell(W, term_lh, TERMS, align="J")
    pdf.ln(GAP_H)
    pdf.set_draw_color(*RED); pdf.set_line_width(0.4); pdf.set_fill_color(252, 232, 230)
    pdf.set_x(10); pdf.set_font("DejaVu", "B", 6.4); pdf.set_text_color(*RED)
    pdf.multi_cell(W, WARN_LH, WARNING, border=1, align="C", fill=True)

    pdf.output(out_path)
    return out_path


if __name__ == "__main__":
    from sample_data import TICKET
    out = os.path.join(HERE, "sample_out.pdf")
    render_ticket(TICKET, out)
    print("wrote", out)
