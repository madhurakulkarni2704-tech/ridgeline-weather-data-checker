"""Builds report.pdf (one A4 page) from flags.csv plus the hand-written findings below.
Run from the project root:  python tools/make_report.py
The week-by-week strip is computed from flags.csv; the wording is written by hand from the findings."""
import sys
from pathlib import Path
import pandas as pd
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph

FONT_DIR = Path("/usr/share/fonts/truetype/crosextra")
if (FONT_DIR / "Carlito-Regular.ttf").exists():
    pdfmetrics.registerFont(TTFont("Body", str(FONT_DIR / "Carlito-Regular.ttf")))
    pdfmetrics.registerFont(TTFont("Body-B", str(FONT_DIR / "Carlito-Bold.ttf")))
    pdfmetrics.registerFont(TTFont("Body-I", str(FONT_DIR / "Carlito-Italic.ttf")))
    pdfmetrics.registerFontFamily("Body", normal="Body", bold="Body-B", italic="Body-I", boldItalic="Body-B")
    F, FB = "Body", "Body-B"
else:
    F, FB = "Helvetica", "Helvetica-Bold"

INK = colors.HexColor("#1f2a30")
MUTED = colors.HexColor("#5d6b73")
RULE = colors.HexColor("#c9d1d6")
GREEN, AMBER, RED = colors.HexColor("#4f9d69"), colors.HexColor("#e0a93b"), colors.HexColor("#c8553d")
PALE = colors.HexColor("#f3f5f6")
ACCENT = colors.HexColor("#1d4e5f")

CHANNELS = ["temp_c", "rh_pct", "pressure_hpa", "wind_kmh", "wind_dir_deg", "rain_mm", "ghi_wm2"]


def weekly_status(flags):
    slots = pd.date_range("2025-03-01 00:10", "2025-04-11 23:50", freq="10min")
    wk = (slots - pd.Timestamp("2025-03-01")).days // 7
    out = {}
    for s in sorted(flags.station_id.unique().tolist() + [x for x in ["S01"] if x not in flags.station_id.values]):
        ex = pd.DataFrame(False, index=slots, columns=CHANNELS)
        co = ex.copy()
        for _, r in flags[flags.station_id == s].iterrows():
            cols = CHANNELS if r.channel == "all" else ([r.channel] if r.channel in CHANNELS else [])
            if r.action == "exclude":
                ex.loc[r.start_utc:r.end_utc, cols] = True
            elif r.action == "correct":
                co.loc[r.start_utc:r.end_utc, cols] = True
        cells = []
        for w in range(6):
            m = wk == w
            e, c = ex[m].mean().max(), co[m].mean().max()
            cells.append(RED if e >= .25 else (AMBER if (c >= .25 or e >= .02) else GREEN))
        out[s] = cells
    return out


def ps(size, leading=None, color=INK, font=None, align=0):
    return ParagraphStyle("x", fontName=font or F, fontSize=size, leading=leading or size * 1.22, textColor=color, alignment=align)


def para(c, text, x, ytop, width, style):
    p = Paragraph(text, style)
    w, h = p.wrap(width, 1000)
    p.drawOn(c, x, ytop - h)
    return h


STATIONS = [
    ("S01", "Saddle Ridge Hut", "USE", GREEN,
     "No faults found. Very cold, windy and snowy, but the other stations confirm the same storms, so it is real weather.",
     "Use everything. Call its 'rain' <b>precipitation</b>: 50 of 80 mm fell below freezing (probably snow)."),
    ("S02", "North Mesa School", "USE WITH CORRECTION", AMBER,
     "From 21 Mar (about 11:20 local) the replacement pressure board reads <b>6.7 hPa too high</b>. The log says it was swapped and not calibrated.",
     "Subtract 6.7 hPa from pressure after 21 Mar 17:20 UTC. Everything else is fine."),
    ("S03", "Valley Library", "USE", GREEN,
     "Temperature <b>froze at 6.5 &deg;C for 80 hours</b> (18-21 Mar) and 4 single readings were error codes (-40 / 85 &deg;C). The log says 'all good': nobody noticed.",
     "Drop those readings only. Expect the temperature sensor to fail again."),
    ("S04", "Foothills Community Garden", "PARTLY USABLE", RED,
     "<b>Temperature:</b> sunny-hour readings drift warmer than neighbours, up to 6 &deg;C warmer by 11 Apr; nights are fine. It began after the shield post was repainted (15 Mar). <b>Rain gauge:</b> blocked 29 Mar-2 Apr (0 mm in the big storm), then 33.4 mm released at once when cleaned.",
     "Leave out temperature from 20 Mar. Use the 33.4 mm only as a 5-day storm total, not daily rain. Other sensors fine."),
    ("S05", "Eastside Rec Centre", "USE", GREEN,
     "Humidity <b>stuck above 100 %</b> from 7 Mar noon to 11 Mar midnight (the children spotted it). The install sheet's latitude is a typo: 39.57, but the GPS says 39.754 (20 km off).",
     "Leave out those 3.5 days of humidity. Fix the latitude. The 30 Mar readings of 100 % are real fog."),
    ("S06", "South Hills Fire Station", "USE WITH CORRECTION", AMBER,
     "After the battery swap (24 Mar) the logger clock ran <b>6 hours behind</b>. The GPS and the daily sunrise-to-sunset pattern both agree. The weather values themselves are fine.",
     "Add 6 h to every time from 24 Mar 16:10 UTC onward. Nothing is lost."),
    ("S07", "Riverbend Farm", "USE WITH CORRECTION", AMBER,
     "The new anemometer fitted 26 Mar reads about <b>3.5 times too low</b> (2 km/h average vs 8 at neighbours) but follows the same gusts.",
     "Multiply wind by 3.5 from 26 Mar 16:00 UTC and mark it 'estimated'."),
    ("S08", "Plains Grange Hall", "USE", GREEN,
     "<b>No data for 36 hours</b> (16-18 Mar, SIM data plan ran out). The day 5 Apr appears twice in the file, identical.",
     "Do not fill the gap. Delete the second copy of 5 Apr. All else fine."),
]


def build(out_path, flags_path):
    flags = pd.read_csv(flags_path, parse_dates=["start_utc", "end_utc"])
    strip = weekly_status(flags)
    W, H = A4
    c = canvas.Canvas(str(out_path), pagesize=A4)
    c.setTitle("Ridgeline network - data health check")
    c.setAuthor("Pranjali Tupat")
    M = 34
    cw = W - 2 * M
    y = H - M

    # header
    c.setFillColor(ACCENT)
    c.rect(0, H - 58, W, 58, stroke=0, fill=1)
    c.setFillColor(colors.white)
    c.setFont(FB, 18)
    c.drawString(M, H - 30, "Ridgeline Weather Network: data health check")
    c.setFont(F, 9.5)
    c.drawString(M, H - 46, "1 March - 11 April 2025  |  8 stations  |  for Monday's decisions")
    y = H - 58 - 12

    # two answers
    gap = 10
    bw = (cw - gap) / 2
    box_h = 66
    for i, (title, body) in enumerate([
        ("1. Which data is good enough for the spring summary?",
         "<b>Use as it is:</b> S01, S03, S05, S08 (after removing the marked readings). <b>Use after a simple correction:</b> S02, S06, S07. "
         "<b>Use only partly:</b> S04, which cannot supply temperature after 20 March."),
        ("2. Where should the technician go?",
         "<b>S04 Foothills Community Garden.</b> Its temperature sensor is the only fault that cannot be repaired from the office, it is getting "
         "worse every sunny day, and its rain gauge has already clogged once. Plan for the hour is below."),
    ]):
        x = M + i * (bw + gap)
        c.setFillColor(PALE)
        c.setStrokeColor(RULE)
        c.roundRect(x, y - box_h, bw, box_h, 4, stroke=1, fill=1)
        c.setFillColor(ACCENT)
        c.rect(x, y - box_h, 3, box_h, stroke=0, fill=1)
        c.setFillColor(ACCENT)
        c.setFont(FB, 9.6)
        c.drawString(x + 10, y - 14, title)
        para(c, body, x + 10, y - 20, bw - 18, ps(8.8, 11))
    y -= box_h + 10

    # table header
    cols = {"id": M, "strip": M + 104, "verdict": M + 104 + 52, "found": M + 104 + 52 + 70}
    found_w = 178
    act_x = cols["found"] + found_w + 10
    act_w = M + cw - act_x
    c.setFont(FB, 7.8)
    c.setFillColor(MUTED)
    for label, x in (("STATION", cols["id"]), ("WEEKS 1-6", cols["strip"]), ("VERDICT", cols["verdict"]),
                     ("WHAT WE FOUND", cols["found"]), ("WHAT TO DO WITH THE DATA", act_x)):
        c.drawString(x, y - 8, label)
    y -= 12
    c.setStrokeColor(RULE)
    c.line(M, y, M + cw, y)

    for sid, name, verdict, vcol, found, action in STATIONS:
        pf = Paragraph(found, ps(7.7, 9.1))
        pa = Paragraph(action, ps(7.7, 9.1))
        _, hf = pf.wrap(found_w, 500)
        _, ha = pa.wrap(act_w, 500)
        row_h = max(hf, ha, 22) + 8
        top = y - 4
        c.setFillColor(INK)
        c.setFont(FB, 9.4)
        c.drawString(cols["id"], top - 9, sid)
        c.setFont(F, 7.3)
        c.setFillColor(MUTED)
        nm = Paragraph(name, ps(7.3, 8.4, MUTED))
        _, nm.height = nm.wrap(96, 40)
        nm.drawOn(c, cols["id"], top - 13 - nm.height)
        for k, col in enumerate(strip.get(sid, [GREEN] * 6)):
            c.setFillColor(col)
            c.rect(cols["strip"] + k * 8, top - 12, 7, 11, stroke=0, fill=1)
        c.setFillColor(vcol)
        c.circle(cols["verdict"] + 3, top - 6, 3, stroke=0, fill=1)
        vp = Paragraph("<b>%s</b>" % verdict, ps(6.9, 8, INK))
        _, vp.height = vp.wrap(64, 30)
        vp.drawOn(c, cols["verdict"] + 9, top - 4 - vp.height)
        pf.drawOn(c, cols["found"], top - hf)
        pa.drawOn(c, act_x, top - ha)
        y -= row_h
        c.setStrokeColor(RULE)
        c.setLineWidth(0.4)
        c.line(M, y, M + cw, y)
    y -= 5
    # legend
    c.setFont(F, 7.2)
    lx = M
    for col, txt in ((GREEN, "week fine"), (AMBER, "week usable after a correction or small gap"), (RED, "a sensor's readings mostly unusable that week")):
        c.setFillColor(col)
        c.rect(lx, y - 7, 7, 7, stroke=0, fill=1)
        c.setFillColor(MUTED)
        c.drawString(lx + 10, y - 6.5, txt)
        lx += 14 + c.stringWidth(txt, F, 7.2) + 10
    y -= 18

    # bottom: visit plan + why S04
    left_w = 300
    right_x = M + left_w + 14
    right_w = cw - left_w - 14
    c.setFillColor(ACCENT)
    c.setFont(FB, 10)
    c.drawString(M, y - 9, "The one-hour visit to S04")
    c.drawString(right_x, y - 9, "Why S04 and not the runner-up (S07)")
    ytop = y - 15
    steps = [
        "<b>0-10 min, temperature first.</b> At midday on a sunny, calm spell, hold a second thermometer in shade beside the shield at the same height. Write down both readings. A gap of more than 2 &deg;C confirms the fault.",
        "<b>10-30 min, find the cause.</b> Check whether the new paint blocks the vents or is glossy or dark inside, whether the white fence or post throws sunlight onto the shield, and whether the shield is fixed level. Fix what is fixable, then compare again.",
        "<b>30-45 min, rain gauge.</b> Check the funnel and the tipping spoon are clear and free. Pour a measured amount of water and count the tips against the gauge's stated size.",
        "<b>45-60 min, record.</b> Photos of the shield and gauge, both thermometer readings, the logger's own time next to a phone clock, and the exact time (say whether local or UTC).",
    ]
    h = 0
    for s_ in steps:
        h += para(c, s_, M, ytop - h, left_w, ps(8, 9.6)) + 3
    why = [
        "<b>S04's loss cannot be recovered.</b> Three weeks of temperature, the headline number of a climate summary, are already unusable and the error grows daily (up to 6 &deg;C by 11 April).",
        "<b>S07's loss can be.</b> Its wind error is a steady x3.5 that we can correct on paper. A visit would only confirm the factor, which can wait.",
        "<b>S04's gauge has already clogged once</b> (29 Mar to 2 Apr) and may do so again.",
        "<b>Do not need the technician:</b> ask the S06 volunteer to set the logger clock to UTC (GPS confirms the error); correct S05's latitude in the install sheet; top up S08's SIM plan before it runs out again.",
    ]
    h2 = 0
    for s_ in why:
        h2 += para(c, s_, right_x, ytop - h2, right_w, ps(8, 9.6)) + 3
    y = ytop - max(h, h2) - 6

    # footer
    c.setStrokeColor(RULE)
    c.line(M, 42, M + cw, 42)
    para(c, "How we know: an automated checker compared every station with the GPS clock, with its seven neighbours and with the volunteers' notes. "
            "Volunteer notes are in local time (about 6 hours behind UTC); all times above are UTC unless stated. "
            "Full list of 17 findings with evidence: flags.csv. Prepared by Pranjali Tupat.",
         M, 38, cw, ps(7, 8.4, MUTED))
    c.showPage()
    c.save()
    return y


if __name__ == "__main__":
    final_y = build(Path("report.pdf"), Path("flags.csv"))
    print("report.pdf written; content ended at y=%.0f pt (footer line at 42)" % final_y)
