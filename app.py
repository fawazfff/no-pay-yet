#!/usr/bin/env python3
"""
No Pay Yet — before you pay for land, drop the seller's papers into Box.
Your Sprite agent draws the plot from the survey coordinates and stamps
DO NOT PAY if it overlaps a plot already in your Box archive, the names
on the papers do not chain together, or a required paper is missing.

Land is where Nigerians lose the most money in one afternoon: the same
plot sold twice, family land sold by one relative without the family,
a survey plan whose coordinates describe different ground than the one
you were shown. The papers exist. They just never get compared against
each other, or against the last plot you checked.

Box is the archive that makes the comparison possible: every plot file
you have ever checked lives there, the agent reads the new seller's
bundle from there, and the stamped verdict is uploaded back next to the
papers. The Box token never enters the Sprite; calls go through the
Sprites connector gateway, which attaches the credential.

Honest limit, printed on every verdict: this checks the papers against
each other and against your archive. It cannot search the state Lands
Registry. A clean stamp means "papers in order, now do the registry
search with a lawyer and your own surveyor" — never "safe to buy".

Python standard library only. One service, port 8080 by default.
Modes: live (BOX_CONNECTION_ID set) or clearly labelled seeded demo.
"""

import base64
import copy
import csv
import hashlib
import html
import io
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 15 * 1024 * 1024
MAX_BOX_FILE = 10 * 1024 * 1024
TEXT_EXTS = {".txt", ".md", ".csv", ".json"}
SYNC_EXTS = TEXT_EXTS | {".pdf", ".png", ".jpg", ".jpeg"}

# Papers a buyer should see before money moves. Title can be any one of
# TITLE_TYPES; survey + deed are always required; family land also needs
# the family's written consent.
TITLE_TYPES = {"c_of_o", "governor_consent", "gazette", "allocation_letter"}
DOC_TYPES = TITLE_TYPES | {"survey_plan", "deed_of_assignment",
                           "family_consent", "purchase_receipt",
                           "seller_id", "other"}

# Honest archive labelling. The archive is the buyer's own earlier plot
# files (or, in seeded mode, fictional samples). It is never the state
# Lands Registry, and no verdict is ever registry-verified.
SEEDED_ARCHIVE_LABEL = (
    "SEEDED DEMO ARCHIVE: fictional sample papers, not your Box archive "
    "and not a Lands Registry search. Nothing here is registry-verified.")
LIVE_ARCHIVE_LABEL = (
    "YOUR BOX ARCHIVE: plot papers you checked before, synced through "
    "the Sprites Box connector. This is not a Lands Registry search and "
    "nothing here is registry-verified.")
REGISTRY_DISCLAIMER = (
    "No Pay Yet never searches the Lands Registry and never claims "
    "registry verification. It only compares the seller's papers against "
    "each other and against the archive labelled above.")

# The deterministic gate. Every DO NOT PAY rule is code below, in
# check_plot; there is no model, no randomness and no override endpoint.
# Same papers + same archive => same stamp, same flags, same
# verdict_fingerprint, in any paper order.
GATE_RULES = (
    {"id": "missing_survey", "stamp": "DO NOT PAY",
     "rule": "No survey plan, or no readable beacon coordinates."},
    {"id": "missing_deed", "stamp": "DO NOT PAY",
     "rule": "No deed of assignment in the bundle."},
    {"id": "missing_title", "stamp": "DO NOT PAY",
     "rule": "No title paper (C of O, Governor's Consent, gazette or "
             "allocation letter)."},
    {"id": "missing_family_consent", "stamp": "DO NOT PAY",
     "rule": "Family land with no written family consent, or consent "
             "with fewer than two signatories."},
    {"id": "name_chain_break", "stamp": "DO NOT PAY",
     "rule": "Deed seller is not the title holder."},
    {"id": "deed_before_title", "stamp": "DO NOT PAY",
     "rule": "Deed dated before the title paper."},
    {"id": "area_mismatch", "stamp": "DO NOT PAY",
     "rule": "Claimed size differs from the coordinate-drawn size by "
             "more than 10%."},
    {"id": "archive_overlap", "stamp": "DO NOT PAY",
     "rule": "Coordinates overlap a plot already in the archive by "
             "1% or more of this plot."},
    {"id": "duplicate_title_no", "stamp": "DO NOT PAY",
     "rule": "Title number already appears on another archive plot."},
    {"id": "recycled_paper", "stamp": "DO NOT PAY",
     "rule": "A paper is byte-for-byte identical to a paper in another "
             "plot's file."},
)


def archive_label(mode):
    return LIVE_ARCHIVE_LABEL if mode == "live" else SEEDED_ARCHIVE_LABEL


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.port = int(env.get("PORT", "8080"))
        self.host = env.get("HOST", "0.0.0.0")
        self.box_connection_id = (env.get("BOX_CONNECTION_ID") or "").strip()
        self.gateway_base = (env.get("GATEWAY_BASE")
                             or "http://sprite.internal/v1/gateway/box").rstrip("/")
        self.box_folder_id = (env.get("BOX_FOLDER_ID") or "0").strip() or "0"
        self.state_path = env.get("STATE_PATH") or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "state.json")
        self.buyer_name = (env.get("BUYER_NAME") or "").strip()

    @property
    def live(self):
        return bool(self.box_connection_id)

    @property
    def mode(self):
        return "live" if self.live else "seeded-demo"


# --------------------------------------------------------------------------
# Parsing land papers (txt / csv / json). Deterministic: same paper,
# same fields. Photos/PDFs are hashed as evidence; there is no OCR.
# --------------------------------------------------------------------------

_TYPE_ALIASES = [
    (r"c\.?\s*of\s*o|certificate of occupancy", "c_of_o"),
    (r"governor'?s consent", "governor_consent"),
    (r"gazette|excision", "gazette"),
    (r"allocation", "allocation_letter"),
    (r"survey", "survey_plan"),
    (r"deed", "deed_of_assignment"),
    (r"family consent|consent of.*family", "family_consent"),
    (r"receipt", "purchase_receipt"),
    (r"\bid\b|identity|nin|passport|driver", "seller_id"),
]


def doc_type_from(text, filename=""):
    hay = f"{text or ''} {filename or ''}".lower()
    # An explicit "Document: ..." line wins over words in the body.
    m = re.search(r"document(?:\s*type)?\s*[:\-]\s*(.+)", hay)
    scopes = [m.group(1)] if m else []
    scopes += [os.path.basename(filename or "").lower(), hay[:400]]
    for scope in scopes:
        for pattern, dtype in _TYPE_ALIASES:
            if re.search(pattern, scope):
                return dtype
    return "other"


def _labelled(lines, labels):
    for line in lines:
        for label in labels:
            m = re.match(rf"\s*{label}\s*[:\-]\s*(.+?)\s*$", line, re.I)
            if m and m.group(1):
                return m.group(1).strip(" .")
    return None


_COORD_RE = re.compile(r"\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)")


def parse_coordinates(text):
    """Beacon coordinates in metres on a local grid: (0,0) (30,0) ..."""
    if not text:
        return []
    # Prefer a labelled coordinates/beacons line; fall back to whole text.
    for line in str(text).splitlines():
        if re.search(r"coordinate|beacon|boundary", line, re.I):
            pts = [(float(x), float(y)) for x, y in _COORD_RE.findall(line)]
            if len(pts) >= 3:
                return pts
    pts = [(float(x), float(y)) for x, y in _COORD_RE.findall(str(text))]
    return pts if len(pts) >= 3 else []


def _amount(raw):
    if raw is None:
        return None
    cleaned = re.sub(r"[^0-9.]", "", str(raw).replace(",", ""))
    try:
        return str(Decimal(cleaned).quantize(Decimal("0.01"))) if cleaned else None
    except (InvalidOperation, ValueError):
        return None


def _date(raw):
    if not raw:
        return None
    raw = str(raw).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d %b %Y",
                "%d %B %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    m = re.search(r"\d{4}-\d{2}-\d{2}", raw)
    return m.group(0) if m else None


def parse_paper_text(text, filename="paper.txt"):
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    signatories_raw = _labelled(lines, [r"signatories", r"signed by",
                                        r"family signatories"])
    signatories = ([s.strip() for s in re.split(r"[;]", signatories_raw)
                    if s.strip()] if signatories_raw else [])
    area_raw = _labelled(lines, [r"area(?:\s*\(sqm\))?", r"size",
                                 r"plot size"])
    return {
        "doc_type": doc_type_from(text, filename),
        "plot_id": (_labelled(lines, [r"plot(?:\s*id)?", r"plot no\.?"])
                    or "unknown-plot"),
        "location": _labelled(lines, [r"location", r"address", r"area name",
                                      r"situate(?:d)? at"]),
        "seller": _labelled(lines, [r"seller", r"vendor", r"assignor",
                                    r"grantor"]),
        "buyer": _labelled(lines, [r"buyer", r"assignee", r"purchaser"]),
        "title_holder": _labelled(lines, [r"title holder", r"holder",
                                          r"owner", r"occupier"]),
        "title_no": _labelled(lines, [r"title no\.?", r"c\.? of o\.? no\.?",
                                      r"registration no\.?", r"file no\.?"]),
        "title_kind": (_labelled(lines, [r"land type", r"title type",
                                         r"tenure"]) or "").lower() or None,
        "family_name": _labelled(lines, [r"family", r"family name"]),
        "signatories": signatories,
        "surveyor": _labelled(lines, [r"surveyor"]),
        "surveyor_reg": _labelled(lines, [r"surveyor reg(?:istration)?(?: no\.?)?",
                                          r"surcon(?: no\.?)?"]),
        "coordinates": parse_coordinates(text),
        "claimed_area_sqm": _amount(area_raw),
        "price_ngn": _amount(_labelled(lines, [r"price", r"amount",
                                               r"consideration"])),
        "doc_date": _date(_labelled(lines, [r"date", r"issued",
                                            r"dated", r"executed"])),
    }


def _field(row, *names):
    lowered = {str(k).strip().lower(): v for k, v in row.items() if k}
    for name in names:
        v = lowered.get(name)
        if v is not None and str(v).strip():
            return str(v).strip()
    return None


def _record_to_paper(row, filename):
    coords_raw = _field(row, "coordinates", "beacons") or ""
    sig_raw = _field(row, "signatories") or ""
    dtype = (_field(row, "doc_type", "document", "type") or "").lower()
    dtype = re.sub(r"[^a-z_]", "_", dtype).strip("_")
    if dtype not in DOC_TYPES:
        dtype = doc_type_from(dtype, filename)
    return {
        "doc_type": dtype,
        "plot_id": _field(row, "plot_id", "plot") or "unknown-plot",
        "location": _field(row, "location", "address"),
        "seller": _field(row, "seller", "vendor", "assignor"),
        "buyer": _field(row, "buyer", "assignee"),
        "title_holder": _field(row, "title_holder", "holder", "owner"),
        "title_no": _field(row, "title_no", "registration_no"),
        "title_kind": (_field(row, "title_kind", "land_type") or "").lower() or None,
        "family_name": _field(row, "family_name", "family"),
        "signatories": [s.strip() for s in sig_raw.split(";") if s.strip()],
        "surveyor": _field(row, "surveyor"),
        "surveyor_reg": _field(row, "surveyor_reg", "surcon"),
        "coordinates": parse_coordinates(coords_raw),
        "claimed_area_sqm": _amount(_field(row, "claimed_area_sqm", "area_sqm", "area")),
        "price_ngn": _amount(_field(row, "price_ngn", "price", "amount")),
        "doc_date": _date(_field(row, "doc_date", "date", "issued")),
    }


def extract_papers(filename, data: bytes):
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in TEXT_EXTS:
        # Photo/PDF: hashed evidence only, fields unknown until typed in.
        stem = os.path.splitext(os.path.basename(filename or "paper"))[0]
        return [{"doc_type": doc_type_from("", filename),
                 "plot_id": stem or "unknown-plot", "location": None,
                 "seller": None, "buyer": None, "title_holder": None,
                 "title_no": None, "title_kind": None, "family_name": None,
                 "signatories": [], "surveyor": None, "surveyor_reg": None,
                 "coordinates": [], "claimed_area_sqm": None,
                 "price_ngn": None, "doc_date": None}]
    text = data.decode("utf-8", errors="replace")
    if ext == ".csv":
        reader = csv.DictReader(io.StringIO(text))
        rows = [r for r in reader if any((v or "").strip() for v in r.values()
                                         if isinstance(v, str))]
        if rows and reader.fieldnames and (
                {"plot_id", "plot", "doc_type", "document", "seller"}
                & {str(f).strip().lower() for f in reader.fieldnames}):
            return [_record_to_paper(r, filename) for r in rows]
        return [parse_paper_text(text, filename)]
    if ext == ".json":
        try:
            parsed = json.loads(text)
        except ValueError:
            return [parse_paper_text(text, filename)]
        if isinstance(parsed, dict):
            for key in ("papers", "documents", "records"):
                if isinstance(parsed.get(key), list):
                    parsed = parsed[key]
                    break
            else:
                parsed = [parsed]
        if isinstance(parsed, list) and parsed:
            return [_record_to_paper(e, filename) if isinstance(e, dict)
                    else parse_paper_text(str(e), filename) for e in parsed]
        return [parse_paper_text(text, filename)]
    return [parse_paper_text(text, filename)]


# --------------------------------------------------------------------------
# Geometry: plot polygons from beacon coordinates (metres, local grid).
# --------------------------------------------------------------------------

def polygon_area(pts):
    if len(pts) < 3:
        return 0.0
    total = 0.0
    for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
        total += x1 * y2 - x2 * y1
    return abs(total) / 2.0


def _is_convex(pts):
    if len(pts) < 3:
        return False
    signs = set()
    for i in range(len(pts)):
        x1, y1 = pts[i - 1]
        x2, y2 = pts[i]
        x3, y3 = pts[(i + 1) % len(pts)]
        cross = (x2 - x1) * (y3 - y2) - (y2 - y1) * (x3 - x2)
        if cross:
            signs.add(1 if cross > 0 else -1)
    return len(signs) <= 1


def _clip(subject, clip):
    """Sutherland-Hodgman; clip polygon must be convex."""
    def inside(p, a, b):
        return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0]) >= 0
    # Ensure clip winds counter-clockwise so 'inside' is consistent.
    signed = sum((clip[i][0] * clip[(i + 1) % len(clip)][1]
                  - clip[(i + 1) % len(clip)][0] * clip[i][1])
                 for i in range(len(clip)))
    if signed < 0:
        clip = list(reversed(clip))
    out = list(subject)
    for i in range(len(clip)):
        a, b = clip[i], clip[(i + 1) % len(clip)]
        inp, out = out, []
        if not inp:
            break
        prev = inp[-1]
        for cur in inp:
            if inside(cur, a, b):
                if not inside(prev, a, b):
                    out.append(_edge_cross(prev, cur, a, b))
                out.append(cur)
            elif inside(prev, a, b):
                out.append(_edge_cross(prev, cur, a, b))
            prev = cur
    return out


def _edge_cross(p, q, a, b):
    dx, dy = q[0] - p[0], q[1] - p[1]
    ex, ey = b[0] - a[0], b[1] - a[1]
    denom = dx * ey - dy * ex
    if not denom:
        return q
    t = ((a[0] - p[0]) * ey - (a[1] - p[1]) * ex) / denom
    return (p[0] + t * dx, p[1] + t * dy)


def _point_in(pt, poly):
    x, y = pt
    inside = False
    for (x1, y1), (x2, y2) in zip(poly, poly[1:] + poly[:1]):
        if (y1 > y) != (y2 > y):
            if x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                inside = not inside
    return inside


def overlap_area(a, b):
    """Square metres where two plots sit on the same ground."""
    if len(a) < 3 or len(b) < 3:
        return 0.0
    if _is_convex(b):
        return polygon_area(_clip(a, b))
    if _is_convex(a):
        return polygon_area(_clip(b, a))
    # Both irregular: deterministic grid estimate over the shared bbox.
    minx = max(min(p[0] for p in a), min(p[0] for p in b))
    maxx = min(max(p[0] for p in a), max(p[0] for p in b))
    miny = max(min(p[1] for p in a), min(p[1] for p in b))
    maxy = min(max(p[1] for p in a), max(p[1] for p in b))
    if maxx <= minx or maxy <= miny:
        return 0.0
    steps = 120
    cell = (maxx - minx) * (maxy - miny) / (steps * steps)
    hits = 0
    for i in range(steps):
        for j in range(steps):
            pt = (minx + (i + 0.5) * (maxx - minx) / steps,
                  miny + (j + 0.5) * (maxy - miny) / steps)
            if _point_in(pt, a) and _point_in(pt, b):
                hits += 1
    return hits * cell


# --------------------------------------------------------------------------
# The checks. Hard flags stamp DO NOT PAY. Warnings stamp CHECK FIRST.
# Nothing here ever stamps "safe": the registry search is still owed.
# --------------------------------------------------------------------------

def normalize_name(name):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", "",
                                      str(name or "").lower())).strip()


def names_chain(a, b):
    """Same person on two papers? Exact, or one contains the other's
    full set of name parts (middle names come and go on Nigerian papers)."""
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return None
    if na == nb:
        return True
    pa, pb = set(na.split()), set(nb.split())
    return pa <= pb or pb <= pa


def _sorted_papers(papers):
    """Canonical paper order, so verdicts do not depend on ingest order."""
    return sorted(papers, key=lambda p: (
        p.get("plot_id") or "", p.get("doc_type") or "",
        p.get("source_name") or "", p.get("source_sha256") or "",
        p.get("id") or ""))


def papers_fingerprint(papers):
    """Hash of the paper contents a verdict was computed from.

    Timestamps and ingest order are excluded: the same papers always
    produce the same fingerprint, and tampering with any field that
    matters changes it.
    """
    canonical = []
    for p in _sorted_papers(papers):
        canonical.append({k: p.get(k) for k in (
            "plot_id", "doc_type", "location", "seller", "buyer",
            "title_holder", "title_no", "title_kind", "family_name",
            "signatories", "surveyor", "surveyor_reg", "coordinates",
            "claimed_area_sqm", "price_ngn", "doc_date", "source_sha256")})
    return sha256_hex(json.dumps(
        canonical, sort_keys=True, ensure_ascii=False).encode())


def group_plots(papers):
    plots = {}
    for paper in _sorted_papers(papers):
        plots.setdefault(paper["plot_id"], []).append(paper)
    return plots


def plot_summary(plot_id, papers):
    survey = next((p for p in papers if p["doc_type"] == "survey_plan"
                   and p["coordinates"]), None)
    coords = survey["coordinates"] if survey else []
    first = lambda key: next((p[key] for p in papers if p.get(key)), None)
    return {
        "plot_id": plot_id,
        "location": first("location"),
        "seller": first("seller"),
        "buyer": first("buyer"),
        "title_holder": first("title_holder"),
        "title_no": first("title_no"),
        "title_kind": first("title_kind"),
        "family_name": first("family_name"),
        "price_ngn": first("price_ngn"),
        "coordinates": [list(c) for c in coords],
        "computed_area_sqm": round(polygon_area(coords), 1) if coords else None,
        "claimed_area_sqm": first("claimed_area_sqm"),
        "doc_types": sorted({p["doc_type"] for p in papers}),
        "paper_count": len(papers),
    }


def check_plot(plot_id, papers, all_papers, mode="seeded-demo"):
    """Verdict for one plot against its own papers + the whole archive.

    Deterministic gate: pure function of the papers. Any fired
    GATE_RULES entry stamps DO NOT PAY; nothing can override that.
    """
    mine = _sorted_papers([p for p in papers if p["plot_id"] == plot_id])
    summary = plot_summary(plot_id, mine)
    hard, warn, rules_fired = [], [], []

    def flag(rule_id, message):
        if message not in hard:
            hard.append(message)
        if rule_id not in rules_fired:
            rules_fired.append(rule_id)
    types = {p["doc_type"] for p in mine}

    if "survey_plan" not in types:
        flag("missing_survey", "No survey plan in the bundle. Without beacon "
                    "coordinates nobody can say which ground is being sold.")
    elif not summary["coordinates"]:
        flag("missing_survey", "Survey plan has no readable beacon coordinates, so "
                    "the plot cannot be drawn or compared.")
    if "deed_of_assignment" not in types:
        flag("missing_deed", "No deed of assignment in the bundle.")
    if not (types & TITLE_TYPES):
        flag("missing_title", "No title paper at all: no C of O, Governor's Consent, "
                    "gazette or allocation letter.")
    is_family = (summary["title_kind"] and "family" in summary["title_kind"]) \
        or bool(summary["family_name"])
    if is_family:
        consent = next((p for p in mine
                        if p["doc_type"] == "family_consent"), None)
        if not consent:
            flag("missing_family_consent", "This is family land but there is no written family "
                        "consent. One relative cannot sell family land alone.")
        elif len(consent["signatories"]) < 2:
            flag("missing_family_consent", "Family consent carries fewer than two signatories. "
                        "The head of family and principal members should sign.")

    # Name chain: who holds title vs who is selling to you.
    deed = next((p for p in mine if p["doc_type"] == "deed_of_assignment"), None)
    title_paper = next((p for p in mine if p["doc_type"] in TITLE_TYPES), None)
    holder = (title_paper or {}).get("title_holder") or summary["title_holder"]
    seller = (deed or {}).get("seller") or summary["seller"]
    if holder and seller and names_chain(holder, seller) is False:
        flag("name_chain_break", f"Names do not chain: title is held by {holder}, but "
                    f"the deed seller is {seller}. Ask for the paper that "
                    f"connects them before any money moves.")
    if deed and title_paper and deed.get("doc_date") and \
            title_paper.get("doc_date") and \
            deed["doc_date"] < title_paper["doc_date"]:
        flag("deed_before_title", f"Deed is dated {deed['doc_date']}, before the title "
                    f"paper dated {title_paper['doc_date']}. Papers out of "
                    f"order usually means papers made up later.")

    # Claimed size vs the ground the coordinates actually describe.
    if summary["computed_area_sqm"] and summary["claimed_area_sqm"]:
        claimed = float(summary["claimed_area_sqm"])
        computed = summary["computed_area_sqm"]
        if claimed and abs(claimed - computed) / claimed > 0.10:
            flag("area_mismatch", f"Size does not match the survey: papers claim "
                        f"{claimed:,.0f} sqm, the beacon coordinates draw "
                        f"{computed:,.0f} sqm.")

    # Archive checks: the reason Box matters. Every other plot file ever
    # checked is compared, not just this seller's bundle.
    others = group_plots([p for p in all_papers if p["plot_id"] != plot_id])
    overlaps = []
    for other_id, other_papers in sorted(others.items()):
        other = plot_summary(other_id, other_papers)
        if summary["coordinates"] and other["coordinates"]:
            shared = overlap_area([tuple(c) for c in summary["coordinates"]],
                                  [tuple(c) for c in other["coordinates"]])
            own = summary["computed_area_sqm"] or 0
            if shared > 0.5 and own:
                pct = round(100 * shared / own)
                overlaps.append({"plot_id": other_id,
                                 "location": other["location"],
                                 "overlap_sqm": round(shared, 1),
                                 "overlap_pct_of_this_plot": pct})
                if pct >= 1:
                    flag(
                        "archive_overlap",
                        f"This plot sits on ground already in your archive: "
                        f"{shared:,.0f} sqm ({pct}% of this plot) overlaps "
                        f"{other_id}"
                        f"{' at ' + other['location'] if other['location'] else ''}. "
                        f"Same ground, second seller — that is a double sale "
                        f"until proven otherwise.")
        if summary["title_no"] and other["title_no"] and \
                normalize_name(summary["title_no"]) == \
                normalize_name(other["title_no"]):
            flag("duplicate_title_no", f"Title number {summary['title_no']} already "
                        f"appears in your archive on {other_id}. One title "
                        f"cannot cover two different plots.")
    my_hashes = {p["source_sha256"] for p in mine}
    for p in _sorted_papers(all_papers):
        if p["plot_id"] != plot_id and p["source_sha256"] in my_hashes:
            flag("recycled_paper", f"One paper in this bundle is byte-for-byte the "
                        f"same file as a paper for {p['plot_id']} "
                        f"({p['source_name']}). Recycled papers, new plot name.")
            break

    if "seller_id" not in types:
        warn.append("No seller ID in the bundle. See the original and "
                    "match the name to the deed yourself.")
    if "purchase_receipt" not in types:
        warn.append("No purchase receipt yet — normal before payment, but "
                    "do not pay without one being issued.")
    survey = next((p for p in mine if p["doc_type"] == "survey_plan"), None)
    if survey and not survey.get("surveyor_reg"):
        warn.append("Survey plan names no registered surveyor number. "
                    "Your own surveyor should chart this plot anyway.")
    if not summary["price_ngn"]:
        warn.append("No price on the papers. Get the full price, including "
                    "development and documentation fees, in writing.")

    if hard:
        stamp = "DO NOT PAY"
    elif warn:
        stamp = "CHECK FIRST"
    else:
        stamp = "PAPERS IN ORDER"
    return {
        "plot": summary,
        "stamp": stamp,
        "hard_flags": hard,
        "warnings": warn,
        "overlaps": overlaps,
        "archive_label": archive_label(mode),
        "registry_verified": False,
        "registry_disclaimer": REGISTRY_DISCLAIMER,
        "gate": {
            "deterministic": True,
            "model_used": False,
            "override_available": False,
            "rules_fired": rules_fired,
            "rules": list(GATE_RULES),
            "papers_fingerprint": papers_fingerprint(all_papers),
            "verdict_fingerprint": sha256_hex(json.dumps({
                "plot_id": plot_id, "stamp": stamp, "hard_flags": hard,
                "warnings": warn, "overlaps": overlaps,
                "papers_fingerprint": papers_fingerprint(all_papers),
            }, sort_keys=True, ensure_ascii=False).encode()),
        },
        "next_step": ("Do not transfer anything. Put these flags to the "
                      "seller and your lawyer first." if hard else
                      "Papers agree with each other and your archive. Now "
                      "the part no agent can do: Lands Registry search, "
                      "your own surveyor charting the beacons, and a "
                      "lawyer before payment."),
        "papers": [{k: p.get(k) for k in
                    ("id", "doc_type", "source_name", "source_sha256",
                     "source_origin", "box_file_id", "doc_date")}
                   for p in mine],
    }


# --------------------------------------------------------------------------
# Box via the Sprites connector gateway. No Authorization header is ever
# set here: the gateway attaches the credential, so the Box OAuth token
# never lives on the Sprite.
# --------------------------------------------------------------------------

class BoxError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class BoxClient:
    def __init__(self, config, opener=None, on_call=None):
        self.config = config
        self.opener = opener or urllib.request.urlopen
        self.on_call = on_call
        self.last_call = None

    def url_for(self, path):
        base = self.config.gateway_base
        if base.endswith("/gateway"):
            base += "/box"
        if "{connection_id}" in base:
            return base.replace(
                "{connection_id}",
                urllib.parse.quote(self.config.box_connection_id, safe="")
            ) + "/" + path.lstrip("/")
        return (f"{base}/"
                f"{urllib.parse.quote(self.config.box_connection_id, safe='')}"
                f"/{path.lstrip('/')}")

    def _record(self, method, path, status, ok, error=None, nbytes=None):
        self.last_call = {"method": method, "path": path, "status": status,
                          "ok": ok, "error": error, "bytes": nbytes,
                          "at": now_iso(), "via": self.config.gateway_base}
        if self.on_call:
            self.on_call(self.last_call)
        return self.last_call

    def request(self, method, path, data=None, content_type=None):
        if not self.config.live:
            raise BoxError("BOX_CONNECTION_ID is not set (seeded demo mode)")
        headers = {"Accept": "application/json"}
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(self.url_for(path), data=data,
                                     headers=headers, method=method)
        try:
            with self.opener(req, timeout=30) as resp:
                body = resp.read()
                status = getattr(resp, "status", 200)
            self._record(method, path, status, True, nbytes=len(body))
            return status, body
        except urllib.error.HTTPError as exc:
            body = exc.read() if hasattr(exc, "read") else b""
            detail = body[:300].decode("utf-8", "replace")
            self._record(method, path, exc.code, False,
                         error=detail or str(exc), nbytes=len(body))
            raise BoxError(f"Box gateway {method} {path} -> HTTP {exc.code}: "
                           f"{detail}", status=exc.code)
        except Exception as exc:
            self._record(method, path, None, False, error=str(exc))
            raise BoxError(f"Box gateway unreachable ({method} {path}): {exc}")

    def list_folder(self, folder_id=None):
        folder_id = folder_id or self.config.box_folder_id
        query = urllib.parse.urlencode({
            "fields": "id,name,type,size,sha1,created_at,modified_at,extension",
            "limit": "100"})
        _, body = self.request(
            "GET",
            f"2.0/folders/{urllib.parse.quote(str(folder_id))}/items?{query}")
        return json.loads(body.decode("utf-8"))

    def download(self, file_id):
        _, body = self.request(
            "GET", f"2.0/files/{urllib.parse.quote(str(file_id))}/content")
        return body

    def upload(self, filename, data: bytes, folder_id=None,
               content_type="application/octet-stream"):
        folder_id = folder_id or self.config.box_folder_id
        boundary = "nopayyet-" + uuid.uuid4().hex
        attributes = json.dumps({"name": filename,
                                 "parent": {"id": str(folder_id)}})
        body = b"".join([
            f"--{boundary}\r\n".encode(),
            b'Content-Disposition: form-data; name="attributes"\r\n\r\n',
            attributes.encode(), b"\r\n",
            f"--{boundary}\r\n".encode(),
            (f'Content-Disposition: form-data; name="file"; '
             f'filename="{filename}"\r\n').encode(),
            f"Content-Type: {content_type}\r\n\r\n".encode(),
            data, b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ])
        _, resp_body = self.request(
            "POST", "2.0/files/content", data=body,
            content_type=f"multipart/form-data; boundary={boundary}")
        try:
            return json.loads(resp_body.decode("utf-8"))
        except ValueError:
            return {"raw": resp_body[:500].decode("utf-8", "replace")}


# --------------------------------------------------------------------------
# Store (state.json on the Sprite disk — the archive survives sleeps)
# --------------------------------------------------------------------------

# Seeded demo, clearly labelled, all fictional: one plot already checked
# and sitting in the archive, then a new seller whose "different" plot
# draws 60% on top of it, with a deed seller who is not the title holder
# and no family consent for family land.
SEED_PAPERS = [
    ("ajah-block-c-plot-7-survey.txt",
     "Document: Registered Survey Plan\n"
     "Plot: AJAH-C7\n"
     "Location: Ajah, Block C Plot 7, Lagos\n"
     "Surveyor: T. Adeyemi\n"
     "Surveyor Reg: SURCON 1184\n"
     "Coordinates: (0,0) (30,0) (30,20) (0,20)\n"
     "Area: 600 sqm\n"
     "Date: 2025-03-11\n"),
    ("ajah-block-c-plot-7-cofo.txt",
     "Document: Certificate of Occupancy\n"
     "Plot: AJAH-C7\n"
     "Location: Ajah, Block C Plot 7, Lagos\n"
     "Title Holder: Bello Family\n"
     "Title No: LAG/CofO/2019/4417\n"
     "Land Type: family\n"
     "Family: Bello\n"
     "Date: 2019-06-02\n"),
    ("ajah-block-c-plot-7-deed.txt",
     "Document: Deed of Assignment\n"
     "Plot: AJAH-C7\n"
     "Seller: Bello Family\n"
     "Buyer: Chiamaka Obi\n"
     "Price: NGN 45,000,000\n"
     "Date: 2025-04-01\n"),
    ("ajah-block-c-plot-7-family-consent.txt",
     "Document: Family Consent\n"
     "Plot: AJAH-C7\n"
     "Family: Bello\n"
     "Signatories: Alhaji S. Bello; Mrs R. Bello; Mr K. Bello\n"
     "Date: 2025-03-28\n"),
    ("ajah-block-c-plot-7-seller-id.txt",
     "Document: Seller ID\n"
     "Plot: AJAH-C7\n"
     "Seller: Bello Family\n"
     "Date: 2025-03-28\n"),
    ("ajah-block-c-plot-7-receipt.txt",
     "Document: Purchase Receipt\n"
     "Plot: AJAH-C7\n"
     "Seller: Bello Family\n"
     "Buyer: Chiamaka Obi\n"
     "Amount: NGN 45,000,000\n"
     "Date: 2025-04-01\n"),
    # The new seller. Different plot name, mostly the same ground.
    ("sangotedo-plot-12-survey.txt",
     "Document: Registered Survey Plan\n"
     "Plot: SANGOTEDO-12\n"
     "Location: Sangotedo, Plot 12, Lagos\n"
     "Surveyor: P. Okonkwo\n"
     "Coordinates: (12,0) (42,0) (42,20) (12,20)\n"
     "Area: 600 sqm\n"
     "Date: 2026-12-18\n"),
    ("sangotedo-plot-12-cofo.txt",
     "Document: Certificate of Occupancy\n"
     "Plot: SANGOTEDO-12\n"
     "Location: Sangotedo, Plot 12, Lagos\n"
     "Title Holder: Bello Family\n"
     "Title No: LAG/CofO/2021/9020\n"
     "Land Type: family\n"
     "Family: Bello\n"
     "Date: 2021-09-14\n"),
    ("sangotedo-plot-12-deed.txt",
     "Document: Deed of Assignment\n"
     "Plot: SANGOTEDO-12\n"
     "Seller: Musa Danjuma\n"
     "Buyer: To Be Completed\n"
     "Price: NGN 38,000,000\n"
     "Date: 2026-12-20\n"),
]


class Store:
    def __init__(self, config):
        self.config = config
        self.lock = threading.Lock()
        self.state = {"papers": [], "reports": {}, "last_box_call": None,
                      "seeded": False}
        self._load()
        if not self.state["papers"] and not config.live:
            self.seed()

    def _load(self):
        try:
            with open(self.config.state_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                self.state.update(loaded)
        except (OSError, ValueError):
            pass

    def save(self):
        path = self.config.state_path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, path)

    def ingest(self, filename, data: bytes, origin, box_file_id=None):
        fields_list = extract_papers(filename, data)
        digest = sha256_hex(data)
        created, out = 0, []
        with self.lock:
            for fields in fields_list:
                paper_id = "pap-" + sha256_hex(
                    f"{digest}|{fields['plot_id']}|{fields['doc_type']}"
                    .encode())[:12]
                existing = next((p for p in self.state["papers"]
                                 if p["id"] == paper_id), None)
                if existing:
                    out.append(existing)
                    continue
                paper = dict(fields)
                paper.update({
                    "id": paper_id,
                    "coordinates": [list(c) for c in fields["coordinates"]],
                    "source_name": os.path.basename(filename or "paper"),
                    "source_sha256": digest,
                    "source_size": len(data),
                    "source_origin": origin,
                    "box_file_id": box_file_id,
                    "added_at": now_iso(),
                })
                self.state["papers"].append(paper)
                out.append(paper)
                created += 1
            if created:
                self.save()
        return out, created

    def seed(self):
        for filename, text in SEED_PAPERS:
            self.ingest(filename, text.encode(), origin="seed")
        with self.lock:
            self.state["seeded"] = True
            self.save()

    def record_box_call(self, last_call):
        with self.lock:
            self.state["last_box_call"] = last_call
            self.save()

    def verdict(self, plot_id):
        papers = list(self.state["papers"])
        if plot_id not in group_plots(papers):
            return None
        return check_plot(plot_id, papers, papers, mode=self.config.mode)

    def plots(self):
        papers = list(self.state["papers"])
        out = []
        for plot_id in sorted(group_plots(papers)):
            v = check_plot(plot_id, papers, papers, mode=self.config.mode)
            out.append({**v["plot"], "stamp": v["stamp"],
                        "hard_flag_count": len(v["hard_flags"]),
                        "warning_count": len(v["warnings"]),
                        "overlaps": v["overlaps"],
                        "max_overlap_pct": max(
                            (o["overlap_pct_of_this_plot"]
                             for o in v["overlaps"]), default=0),
                        "archive_label": v["archive_label"],
                        "registry_verified": False,
                        "verdict_fingerprint":
                            v["gate"]["verdict_fingerprint"]})
        return out

    def tamper(self, plot_id, changes):
        """Judge tamper test: re-run the gate on a tampered COPY.

        The archive is never mutated. A judge can move the survey
        coordinates onto (or clear of) an archive plot, change the deed
        seller, delete a paper, or add a family consent, and watch the
        stamp flip live. Returns before/after verdicts.
        """
        papers = list(self.state["papers"])
        if plot_id not in group_plots(papers):
            return None
        before = check_plot(plot_id, papers, papers, mode=self.config.mode)
        tampered = copy.deepcopy(papers)
        mine = [p for p in tampered if p["plot_id"] == plot_id]
        applied = []

        coords = changes.get("coordinates")
        action = changes.get("action")
        if action in ("move_onto_archive", "move_clear") and not coords:
            survey = next((p for p in mine
                           if p["doc_type"] == "survey_plan"
                           and p["coordinates"]), None)
            if survey is None:
                raise ValueError("this plot has no survey coordinates "
                                 "to move")
            if action == "move_clear":
                coords = [[x + 1000, y + 1000]
                          for x, y in survey["coordinates"]]
            else:
                others = [p for p in tampered
                          if p["plot_id"] != plot_id
                          and p["doc_type"] == "survey_plan"
                          and p["coordinates"]]
                if not others:
                    raise ValueError("no other archive plot to move onto")
                target = _sorted_papers(others)[0]["coordinates"]
                dx = min(c[0] for c in target) - \
                    min(c[0] for c in survey["coordinates"])
                dy = min(c[1] for c in target) - \
                    min(c[1] for c in survey["coordinates"])
                coords = [[x + dx, y + dy]
                          for x, y in survey["coordinates"]]
        if coords is not None:
            if (not isinstance(coords, list) or len(coords) < 3 or
                    any(not isinstance(c, (list, tuple)) or len(c) != 2 or
                        not all(isinstance(n, (int, float))
                                for n in c) for c in coords)):
                raise ValueError("coordinates must be at least 3 [x, y] "
                                 "number pairs")
            survey = next((p for p in mine
                           if p["doc_type"] == "survey_plan"), None)
            if survey is None:
                raise ValueError("this plot has no survey plan to tamper")
            survey["coordinates"] = [[float(x), float(y)]
                                     for x, y in coords]
            applied.append("survey coordinates replaced with "
                           + " ".join(f"({x:g},{y:g})"
                                      for x, y in survey["coordinates"]))

        seller = changes.get("seller")
        if seller:
            deed = next((p for p in mine
                         if p["doc_type"] == "deed_of_assignment"), None)
            if deed is None:
                raise ValueError("this plot has no deed to tamper")
            applied.append(f"deed seller changed from "
                           f"{deed.get('seller') or 'unnamed'} to {seller}")
            deed["seller"] = str(seller)

        remove = changes.get("remove_doc_type")
        if remove:
            if remove not in DOC_TYPES:
                raise ValueError(f"unknown doc_type {remove!r}")
            kept = [p for p in tampered
                    if not (p["plot_id"] == plot_id
                            and p["doc_type"] == remove)]
            if len(kept) == len(tampered):
                raise ValueError(f"this plot has no {remove} paper")
            tampered = kept
            applied.append(f"{remove.replace('_', ' ')} paper deleted")

        if changes.get("add_family_consent"):
            template = {k: None for k in (
                "location", "seller", "buyer", "title_holder", "title_no",
                "title_kind", "family_name", "surveyor", "surveyor_reg",
                "claimed_area_sqm", "price_ngn", "doc_date")}
            template.update({
                "id": "pap-tamper-consent", "doc_type": "family_consent",
                "plot_id": plot_id,
                "family_name": before["plot"].get("family_name"),
                "signatories": ["Tamper Signatory One",
                                "Tamper Signatory Two"],
                "coordinates": [], "source_name": "tamper-consent.txt",
                "source_sha256": sha256_hex(
                    f"tamper-consent|{plot_id}".encode()),
                "source_size": 0, "source_origin": "tamper-demo",
                "box_file_id": None, "added_at": now_iso()})
            tampered.append(template)
            applied.append("family consent paper added (2 signatories)")

        if not applied:
            raise ValueError("nothing to tamper: send coordinates, "
                             "action, seller, remove_doc_type or "
                             "add_family_consent")
        after = check_plot(plot_id, tampered, tampered,
                           mode=self.config.mode)
        return {
            "plot_id": plot_id,
            "applied": applied,
            "archive_mutated": False,
            "archive_label": archive_label(self.config.mode),
            "registry_verified": False,
            "before": {"stamp": before["stamp"],
                       "hard_flags": before["hard_flags"],
                       "overlaps": before["overlaps"],
                       "verdict_fingerprint":
                           before["gate"]["verdict_fingerprint"]},
            "after": {"stamp": after["stamp"],
                      "hard_flags": after["hard_flags"],
                      "warnings": after["warnings"],
                      "overlaps": after["overlaps"],
                      "rules_fired": after["gate"]["rules_fired"],
                      "verdict_fingerprint":
                          after["gate"]["verdict_fingerprint"]},
            "flipped": before["stamp"] != after["stamp"],
        }

    def build_report(self, plot_id):
        verdict = self.verdict(plot_id)
        if verdict is None:
            return None
        report = {
            "report_id": "npy-" + uuid.uuid4().hex[:10],
            "created_at": now_iso(),
            "app": "No Pay Yet",
            "mode": self.config.mode,
            "buyer": self.config.buyer_name or None,
            "verdict": verdict,
            "box_uploads": [],
        }
        canonical = json.dumps(report, sort_keys=True, ensure_ascii=False)
        report["report_sha256"] = sha256_hex(canonical.encode())
        with self.lock:
            self.state["reports"][report["report_id"]] = report
            self.save()
        return report


# --------------------------------------------------------------------------
# Printable verdict report
# --------------------------------------------------------------------------

def _esc(v):
    return html.escape("" if v is None else str(v))


def render_report_html(report):
    v = report["verdict"]
    plot = v["plot"]
    stamp_class = {"DO NOT PAY": "bad", "CHECK FIRST": "warn",
                   "PAPERS IN ORDER": "ok"}[v["stamp"]]
    flags = "\n".join(f"<li>{_esc(f)}</li>" for f in v["hard_flags"]) or \
        "<li>No hard flags.</li>"
    warns = "\n".join(f"<li>{_esc(f)}</li>" for f in v["warnings"]) or \
        "<li>None.</li>"
    papers = "\n".join(
        f"<tr><td>{_esc(p['doc_type'].replace('_', ' '))}</td>"
        f"<td>{_esc(p['source_name'])}</td><td>{_esc(p['source_origin'])}</td>"
        f"<td class='hash'>{_esc(p['source_sha256'][:24])}…</td></tr>"
        for p in v["papers"])
    seeded = (f"<p class='note'>{_esc(archive_label(report['mode']))} "
              f"{_esc(REGISTRY_DISCLAIMER)}</p>")
    price = (f"₦{Decimal(plot['price_ngn']):,.0f}"
             if plot.get("price_ngn") else "not on papers")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>No Pay Yet — {_esc(plot['plot_id'])}: {_esc(v['stamp'])}</title>
<style>
 body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
 color:#17211b;max-width:780px;margin:0 auto;padding:24px 18px 48px;
 line-height:1.5;background:#fff}}
 h1{{font-size:26px;margin:0 0 4px}} h2{{font-size:18px;margin:30px 0 8px;
 border-bottom:2px solid #17211b;padding-bottom:4px}}
 .stamp{{display:inline-block;font-family:ui-monospace,monospace;font-weight:700;
 font-size:30px;letter-spacing:2px;padding:8px 18px;border:4px solid;
 border-radius:6px;transform:rotate(-2deg);margin:16px 0}}
 .bad{{color:#9b1c1c;border-color:#9b1c1c}} .warn{{color:#92580a;border-color:#92580a}}
 .ok{{color:#14532d;border-color:#14532d}}
 table{{width:100%;border-collapse:collapse;font-size:14px}}
 th,td{{text-align:left;padding:7px 8px;border-bottom:1px solid #e2e8e2}}
 .hash{{font-family:ui-monospace,monospace;font-size:12px;word-break:break-all}}
 .note{{background:#fffaf0;border:1px solid #e5d9ae;border-radius:12px;padding:10px 14px}}
 button{{font:inherit;font-weight:600;padding:10px 18px;border-radius:12px;
 border:1px solid #14532d;background:#14532d;color:#fff;cursor:pointer;min-height:44px}}
 @media print{{button{{display:none}}}}
</style></head><body>
<h1>{_esc(plot['plot_id'])}{(' — ' + _esc(plot['location'])) if plot.get('location') else ''}</h1>
<p>Verdict {_esc(report['report_id'])} · {_esc(report['created_at'])} ·
seller {_esc(plot.get('seller') or 'not named')} · price {_esc(price)} ·
drawn size {_esc(plot.get('computed_area_sqm') or '—')} sqm</p>
{seeded}
<div class="stamp {stamp_class}">{_esc(v['stamp'])}</div>
<p><strong>Next step:</strong> {_esc(v['next_step'])}</p>
<button onclick="window.print()">Print / save as PDF</button>
<h2>Why</h2><ul>{flags}</ul>
<h2>Warnings</h2><ul>{warns}</ul>
<h2>Papers checked</h2>
<table><thead><tr><th>Paper</th><th>File</th><th>From</th><th>SHA-256</th></tr></thead>
<tbody>{papers}</tbody></table>
<h2>What this cannot do</h2>
<p>No Pay Yet compares the seller's papers against each other and against
every plot file in your Box archive. It cannot search the state Lands
Registry, chart beacons on the ground, or prove a stamp is genuine.
Whatever the stamp says, finish with a registry search, your own
registered surveyor, and a lawyer — before payment, not after.</p>
<p class="hash">Report SHA-256: {_esc(report['report_sha256'])}</p>
</body></html>"""


# --------------------------------------------------------------------------
# Web UI: clean white, phone-first, modelled on a real-estate app home
# screen (see README design reference). Survey map is the hero, the
# verdict card overlaps it like a featured listing, papers are detail
# rows, Map/Papers/Verdict bottom navigation. CSS/SVG only, no images.
# --------------------------------------------------------------------------

INDEX_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>No Pay Yet — check the land papers before you pay</title>
<style>
 *{box-sizing:border-box}
 html{scroll-behavior:smooth}
 body{margin:0;padding-bottom:88px;background:#eef1ee;color:#17211b;
 font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
 font-size:16px;line-height:1.45}
 .app{max-width:600px;margin:0 auto;background:#fff;min-height:100vh;
 box-shadow:0 0 0 1px #dde3dd}
 header{padding:20px 20px 14px;background:#fff}
 .title-row{display:flex;align-items:baseline;justify-content:space-between;gap:12px}
 h1{margin:0;font-size:28px;line-height:1.1;letter-spacing:-.02em;font-weight:800}
 .where{font-size:13px;color:#5c6a60;white-space:nowrap}
 .pitch{margin:8px 0 0;font-size:15px;color:#33413a;max-width:34em}
 #mode{font-size:12.5px;line-height:1.45;margin-top:14px;padding:10px 12px;
 border:1px solid #e5d9ae;border-radius:12px;background:#fffaf0;color:#5a4b16}
 main{padding:0 0 8px}
 section{padding:18px 20px}
 h2{margin:0 0 6px;font-size:20px;letter-spacing:-.01em}
 h3{margin:22px 0 6px;font-size:17px}
 .small{font-size:13px;color:#5c6a60}
 /* Search / filter bar, like a property search */
 .searchbar{background:#fff;border:1px solid #dfe5df;border-radius:16px;
 padding:12px;box-shadow:0 6px 20px rgba(23,33,27,.08);position:relative;z-index:3}
 .searchbar label{font-size:13px;font-weight:600;color:#33413a;display:block;margin:0 0 8px}
 .search-field{display:flex;align-items:center;gap:8px;border:1px solid #d7ded7;
 border-radius:12px;padding:0 12px;background:#fbfcfb}
 .search-field svg{flex:0 0 auto;color:#7a877e}
 .search-field input{border:0;background:transparent;padding:12px 0;width:100%;
 font:inherit;font-size:15px;outline:none;color:#17211b}
 .searchbar select{margin-top:8px}
 select,textarea,input[type=text]{font:inherit;width:100%;padding:12px;
 border:1px solid #d7ded7;border-radius:12px;background:#fbfcfb;color:#17211b}
 textarea{min-height:130px;font-family:ui-monospace,Menlo,monospace;font-size:13px}
 label{font-size:14px;font-weight:600;display:block;margin:14px 0 6px}
 /* Hero map */
 .hero{padding:4px 0 0}
 .hero .searchbar{margin:0 20px}
 .map-wrap{margin-top:14px}
 #map{display:block;width:100%;height:auto;background:#e9efe8}
 .map-caption{margin:0;padding:12px 20px 0;font-size:13px;color:#5c6a60}
 /* Verdict card overlapping the map, like a featured listing card */
 .verdict-card{position:relative;z-index:2;margin:-34px 16px 4px;background:#fff;
 border:1px solid #e2e8e2;border-radius:20px;padding:18px;
 box-shadow:0 14px 34px rgba(23,33,27,.14)}
 #overlap-headline{font-size:16px;margin:0 0 6px;line-height:1.4}
 .stamp{display:inline-block;font-weight:800;font-size:25px;letter-spacing:.06em;
 padding:6px 14px;border:3px solid;border-radius:10px;transform:rotate(-1.5deg);margin:10px 0 4px}
 .bad{color:#9b1c1c;border-color:#9b1c1c}.warn{color:#92580a;border-color:#92580a}
 .ok{color:#14532d;border-color:#14532d}
 .detail-rows{margin:14px 0 4px;border-top:1px solid #edf0ed}
 .detail-row{display:flex;justify-content:space-between;gap:16px;padding:10px 0;
 border-bottom:1px solid #edf0ed;font-size:14.5px}
 .detail-row .k{color:#5c6a60}
 .detail-row .v{font-weight:600;text-align:right}
 .flags{margin:12px 0;padding-left:20px}
 .flags li{margin:7px 0}
 .next-step{background:#f3f7f3;border-radius:12px;padding:12px 14px;margin:14px 0 0}
 .row{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:16px}
 button{font:inherit;font-weight:600;padding:12px 16px;min-height:48px;border-radius:12px;
 border:1px solid #14532d;background:#14532d;color:#fff;cursor:pointer;flex:1 1 auto}
 button.secondary{background:#fff;color:#17211b;border-color:#cfd8cf}
 button:disabled{opacity:.45;cursor:default}
 #status{white-space:pre-wrap;font-size:14px;margin:12px 0 0}
 #status:empty{margin:0}
 /* Paper checklist as listing detail rows */
 .paper-row{display:flex;gap:12px;align-items:flex-start;padding:12px 0;
 border-bottom:1px solid #edf0ed}
 .paper-row:first-child{border-top:1px solid #edf0ed;margin-top:12px}
 .paper-mark{flex:0 0 auto;width:26px;height:26px;border-radius:50%;display:flex;
 align-items:center;justify-content:center;font-size:14px;font-weight:800;margin-top:1px}
 .paper-mark.yes{background:#e3efe4;color:#14532d}
 .paper-mark.no{background:#f9e7e7;color:#9b1c1c}
 .paper-main{flex:1;min-width:0}
 .paper-name{font-weight:600;font-size:15px}
 .paper-file{font-size:12.5px;color:#5c6a60;word-break:break-all}
 .paper-state{font-size:13px;font-weight:600;white-space:nowrap;padding-top:3px}
 .paper-state.yes{color:#14532d}.paper-state.no{color:#9b1c1c}
 .tamper-row{display:flex;flex-direction:column;gap:10px;margin-top:14px}
 .tamper-row button{text-align:left}
 #tamper-result{white-space:pre-wrap;font-size:14.5px}
 a{color:#14532d}
 /* Minimal bottom navigation */
 .bottom-nav{position:fixed;left:50%;transform:translateX(-50%);bottom:0;width:100%;
 max-width:600px;background:#fff;border-top:1px solid #e2e8e2;display:flex;z-index:10;
 padding-bottom:env(safe-area-inset-bottom)}
 .bottom-nav a{flex:1;display:flex;flex-direction:column;align-items:center;gap:3px;
 padding:10px 4px 9px;color:#5c6a60;text-decoration:none;font-size:12.5px;font-weight:600}
 .bottom-nav a.active{color:#14532d}
 .bottom-nav svg{display:block}
 @media (max-width:420px){
  h1{font-size:25px}.stamp{font-size:22px}
  .verdict-card{margin-left:12px;margin-right:12px}
  section{padding-left:16px;padding-right:16px}
  .hero .searchbar{margin:0 16px}.map-caption{padding-left:16px;padding-right:16px}
 }
</style></head><body>
<div class="app">
<header>
 <div class="title-row"><h1>No Pay Yet</h1><span class="where">Land papers, checked</span></div>
 <p class="pitch">Before you pay for land, drop the seller's papers into Box.
 Your agent draws the plot from the survey coordinates and stamps
 <strong>DO NOT PAY</strong> if it sits on ground already in your archive,
 the names don't chain, or a paper is missing.</p>
 <div id="mode">SEEDED DEMO ARCHIVE: fictional sample papers, not your
 Box archive and not a Lands Registry search. Nothing here is
 registry-verified.</div>
</header>
<main>
 <div class="hero" id="map-section">
  <div class="searchbar">
   <label for="plot-search">Which plot are you checking?</label>
   <div class="search-field">
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.8-3.8"/></svg>
    <input id="plot-search" type="text" placeholder="Search plot, place or stamp" autocomplete="off">
   </div>
   <label for="plot" class="small" style="margin-top:12px">Plot to check</label>
   <select id="plot"></select>
  </div>
  <div class="map-wrap">
   <svg id="map" viewBox="0 0 100 62" role="img"
        aria-label="Plot map drawn from survey beacon coordinates"></svg>
  </div>
 </div>

 <div class="verdict-card" id="verdict-card">
  <p id="overlap-headline">Drawing every plot from its survey coordinates…</p>
  <div id="verdict"></div>
  <div class="row">
   <button id="sync">Sync papers from Box</button>
   <button id="report" class="secondary">Build stamped verdict</button>
   <button id="upload" class="secondary" disabled>Save verdict to Box</button>
  </div>
  <p id="status"></p>
 </div>
 <p class="map-caption">Every plot in the archive, drawn to scale from its
 beacon coordinates. Red ground is where two plots claim the same land.
 The archive is your earlier plot files, never the Lands Registry.</p>

 <section id="papers-section">
  <h2>Papers in this bundle</h2>
  <p class="small">What the seller has handed over so far, paper by paper.
  A missing paper is not a detail. It is a reason the stamp says
  DO NOT PAY.</p>
  <div id="paper-checklist"></div>

  <h3>Add a seller's paper</h3>
  <p class="small">Paste one paper (survey, deed, C of O, family consent…)
  or drop the file into the Box folder and sync. One paper per paste.</p>
  <label for="fname">File name</label>
  <input id="fname" type="text" value="new-plot-survey.txt">
  <label for="paper">Paper text</label>
  <textarea id="paper" placeholder="Document: Registered Survey Plan&#10;Plot: LEKKI-4&#10;Location: Lekki, Plot 4&#10;Coordinates: (60,0) (90,0) (90,20) (60,20)&#10;Area: 600 sqm"></textarea>
  <div class="row">
   <button id="add">Check this paper</button>
  </div>
 </section>

 <section id="tamper-section">
  <h2>Judge tamper test: change a paper, watch the stamp flip</h2>
  <p class="small">Tampering runs the same deterministic gate on a copy.
  The archive itself is never changed. Try it on a clean plot: move its
  coordinates onto an archive plot, or put a stranger's name on the deed,
  and PAPERS IN ORDER flips to DO NOT PAY. On the seeded SANGOTEDO-12,
  use the last button to fix all three faults at once.</p>
  <div class="tamper-row">
   <button id="tamper-onto" class="secondary">Tamper: move coordinates onto archive plot</button>
   <button id="tamper-seller" class="secondary">Tamper: deed seller becomes a stranger</button>
   <button id="tamper-consent" class="secondary">Tamper: delete family consent</button>
   <button id="tamper-fix" class="secondary">Tamper: move clear + fix seller + add consent</button>
  </div>
  <label for="tamper-coords">Or type your own beacon coordinates (metres)</label>
  <input id="tamper-coords" type="text" placeholder="(0,0) (30,0) (30,20) (0,20)">
  <div class="row">
   <button id="tamper-custom" class="secondary">Tamper with these coordinates</button>
  </div>
  <p id="tamper-result"></p>
 </section>

 <section>
  <h2>What the stamp cannot do</h2>
  <p>It compares papers against each other and your archive. It cannot
  search the Lands Registry or chart beacons on the ground. Whatever the
  stamp says: registry search, your own surveyor, a lawyer — before
  payment.</p>
  <p class="small">Evidence for judges: <a href="/api/evidence">/api/evidence</a></p>
 </section>
</main>
</div>

<nav class="bottom-nav" aria-label="Main">
 <a href="#map-section" class="active" data-nav="map-section">
  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><path d="M9 4 3 6v14l6-2 6 2 6-2V4l-6 2-6-2Z"/><path d="M9 4v14M15 6v14"/></svg>
  Map</a>
 <a href="#papers-section" data-nav="papers-section">
  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><path d="M7 3h7l4 4v14H7z"/><path d="M14 3v4h4M10 12h5M10 16h5"/></svg>
  Papers</a>
 <a href="#verdict-card" data-nav="verdict-card">
  <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5"/></svg>
  Verdict</a>
</nav>

<script>
const $=id=>document.getElementById(id);
let plots=[],currentReport=null;
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function api(path,opts){const r=await fetch(path,opts);const d=await r.json().catch(()=>({}));
 if(!r.ok)throw new Error(d.error||('HTTP '+r.status));return d}
function drawMap(selected){
 const all=plots.filter(p=>p.coordinates.length);
 if(!all.length){$('map').innerHTML='';return}
 let minx=1e9,miny=1e9,maxx=-1e9,maxy=-1e9;
 all.forEach(p=>p.coordinates.forEach(([x,y])=>{minx=Math.min(minx,x);miny=Math.min(miny,y);
  maxx=Math.max(maxx,x);maxy=Math.max(maxy,y)}));
 const pad=4,sx=100/(maxx-minx+pad*2),sy=62/(maxy-miny+pad*2),s=Math.min(sx,sy);
 const X=x=>((x-minx+pad)*s).toFixed(1),Y=y=>(62-(y-miny+pad)*s).toFixed(1);
 // Plain map ground: light blocks and white roads, drawn not copied.
 let svg='<rect x="0" y="0" width="100" height="62" fill="#e9efe8"/>';
 for(let gx=10;gx<100;gx+=10)svg+=`<line x1="${gx}" y1="0" x2="${gx}" y2="62" stroke="#dbe4da" stroke-width="0.35"/>`;
 for(let gy=10;gy<62;gy+=10)svg+=`<line x1="0" y1="${gy}" x2="100" y2="${gy}" stroke="#dbe4da" stroke-width="0.35"/>`;
 svg+='<path d="M0 46 C 30 40, 62 50, 100 38" fill="none" stroke="#ffffff" stroke-width="3.2"/>';
 svg+='<path d="M22 62 C 28 40, 24 18, 34 0" fill="none" stroke="#ffffff" stroke-width="2.4"/>';
 // overlap ground first, in red
 all.forEach(p=>{if(p.plot_id!==selected)return;
  (p._overlaps||[]).forEach(o=>{const q=all.find(z=>z.plot_id===o.plot_id);
   if(!q)return;
   const ix1=Math.max(Math.min(...p.coordinates.map(c=>c[0])),Math.min(...q.coordinates.map(c=>c[0])));
   const ix2=Math.min(Math.max(...p.coordinates.map(c=>c[0])),Math.max(...q.coordinates.map(c=>c[0])));
   const iy1=Math.max(Math.min(...p.coordinates.map(c=>c[1])),Math.min(...q.coordinates.map(c=>c[1])));
   const iy2=Math.min(Math.max(...p.coordinates.map(c=>c[1])),Math.max(...q.coordinates.map(c=>c[1])));
   if(ix2>ix1&&iy2>iy1)svg+=`<rect x="${X(ix1)}" y="${Y(iy2)}" width="${((ix2-ix1)*s).toFixed(1)}" height="${((iy2-iy1)*s).toFixed(1)}" fill="#9b1c1c" opacity="0.5"/>`})});
 all.forEach(p=>{
  const pts=p.coordinates.map(([x,y])=>X(x)+','+Y(y)).join(' ');
  const sel=p.plot_id===selected;
  svg+=`<polygon points="${pts}" fill="${sel?'#14532d':'#8fa393'}" fill-opacity="${sel?0.22:0.16}" stroke="${sel?'#14532d':'#5c6a60'}" stroke-width="${sel?0.8:0.45}" stroke-linejoin="round"/>`;
  p.coordinates.forEach(([x,y])=>{svg+=`<circle cx="${X(x)}" cy="${Y(y)}" r="1" fill="#17211b" stroke="#ffffff" stroke-width="0.35"/>`});
  const cx=p.coordinates.reduce((a,c)=>a+c[0],0)/p.coordinates.length;
  const cy=p.coordinates.reduce((a,c)=>a+c[1],0)/p.coordinates.length;
  svg+=`<text x="${X(cx)}" y="${Y(cy)}" text-anchor="middle" font-size="3.4" font-weight="700" font-family="-apple-system,sans-serif" fill="#17211b" stroke="#ffffff" stroke-width="0.7" paint-order="stroke">${esc(p.plot_id)}</text>`});
 $('map').innerHTML=svg;
}
const PAPER_ROWS=[
 ['survey_plan','Survey plan','Beacon coordinates that draw the plot'],
 ['deed_of_assignment','Deed of assignment','Who is selling, and to whom'],
 ['__title__','Title paper','C of O, Governor\u2019s Consent, gazette or allocation letter'],
 ['family_consent','Family consent','Needed when the land is family land'],
 ['seller_id','Seller ID','Name on the ID must match the deed'],
 ['purchase_receipt','Purchase receipt','Issued when money moves, not before']];
const TITLE_TYPES=['c_of_o','governor_consent','gazette','allocation_letter'];
function paperChecklist(v){
 const byType={};
 v.papers.forEach(p=>{if(!byType[p.doc_type])byType[p.doc_type]=p});
 const title=v.papers.find(p=>TITLE_TYPES.includes(p.doc_type));
 $('paper-checklist').innerHTML=PAPER_ROWS.map(([type,name,why])=>{
  const paper=type==='__title__'?title:byType[type];
  const label=type==='__title__'&&paper
   ?'Title paper ('+paper.doc_type.replaceAll('_',' ')+')':name;
  return `<div class="paper-row">`+
   `<span class="paper-mark ${paper?'yes':'no'}" aria-hidden="true">${paper?'\u2713':'\u00d7'}</span>`+
   `<span class="paper-main"><span class="paper-name">${esc(label)}</span><br>`+
   `<span class="paper-file">${paper?esc(paper.source_name):esc(why)}</span></span>`+
   `<span class="paper-state ${paper?'yes':'no'}">${paper?'In bundle':'Not in bundle'}</span></div>`;
 }).join('');
}
async function showVerdict(){
 const id=$('plot').value;if(!id)return;
 const v=await api('/api/plot/'+encodeURIComponent(id));
 const p=plots.find(z=>z.plot_id===id);if(p)p._overlaps=v.overlaps;
 drawMap(id);
 $('overlap-headline').innerHTML=v.overlaps.length
  ?v.overlaps.map(o=>`<strong style="color:#9b1c1c">OVERLAP: ${esc(o.overlap_pct_of_this_plot)}% of ${esc(id)} (${esc(o.overlap_sqm)} sqm) sits on ${esc(o.plot_id)}</strong> already in the archive. Same ground, second seller.`).join('<br>')
  :`<strong>No overlap:</strong> ${esc(id)} does not sit on any plot already in the archive.`;
 const cls=v.stamp==='DO NOT PAY'?'bad':v.stamp==='CHECK FIRST'?'warn':'ok';
 const price=v.plot.price_ngn?'₦'+Number(v.plot.price_ngn).toLocaleString('en-NG'):'Not on papers';
 $('verdict').innerHTML=
  `<div class="stamp ${cls}">${esc(v.stamp)}</div>`+
  `<div class="detail-rows">`+
  `<div class="detail-row"><span class="k">Plot</span><span class="v">${esc(id)}</span></div>`+
  `<div class="detail-row"><span class="k">Location</span><span class="v">${esc(v.plot.location||'Not on papers')}</span></div>`+
  `<div class="detail-row"><span class="k">Seller</span><span class="v">${esc(v.plot.seller||'Not named')}</span></div>`+
  `<div class="detail-row"><span class="k">Price</span><span class="v">${esc(price)}</span></div>`+
  `<div class="detail-row"><span class="k">Drawn size</span><span class="v">${esc(v.plot.computed_area_sqm??'—')} sqm</span></div>`+
  `<div class="detail-row"><span class="k">Papers checked</span><span class="v">${v.papers.length}</span></div>`+
  `</div>`+
  (v.hard_flags.length?'<ul class="flags">'+v.hard_flags.map(f=>'<li>'+esc(f)+'</li>').join('')+'</ul>':'')+
  (v.warnings.length?'<p class="small">Warnings:</p><ul class="flags">'+v.warnings.map(f=>'<li>'+esc(f)+'</li>').join('')+'</ul>':'')+
  `<p class="next-step"><strong>Next step:</strong> ${esc(v.next_step)}</p>`;
 paperChecklist(v);
}
function renderPlotOptions(filter){
 const q=(filter||'').trim().toLowerCase();
 const shown=plots.filter(p=>!q||[p.plot_id,p.location||'',p.stamp,p.seller||'']
  .join(' ').toLowerCase().includes(q));
 const sel=$('plot');const prev=sel.value;
 sel.innerHTML=shown.length
  ?shown.map(p=>`<option value="${esc(p.plot_id)}">${esc(p.plot_id)} — ${esc(p.stamp)}</option>`).join('')
  :'<option value="">No plot matches that search</option>';
 if(shown.some(p=>p.plot_id===prev))sel.value=prev;
 return shown;
}
async function refresh(keep){
 const ev=await api('/api/evidence');
 $('mode').textContent=ev.archive_label+(ev.mode==='live'
  ?' Box token never enters this Sprite: the Sprites connector gateway attaches it.'
  :' Set BOX_CONNECTION_ID on the Sprite for live Box mode.');
 plots=await api('/api/plots');
 const sel=$('plot');const prev=keep||sel.value;
 renderPlotOptions($('plot-search').value);
 if(plots.some(p=>p.plot_id===prev)&&[...sel.options].some(o=>o.value===prev))sel.value=prev;
 else if(sel.value){
  // Overlap first: open on the plot with the worst archive overlap.
  const ranked=[...plots].sort((a,b)=>(b.max_overlap_pct-a.max_overlap_pct)
   ||a.plot_id.localeCompare(b.plot_id));
  if([...sel.options].some(o=>o.value===ranked[0].plot_id))sel.value=ranked[0].plot_id;}
 await showVerdict();
}
$('plot').onchange=()=>showVerdict().catch(e=>$('status').textContent=e.message);
$('plot-search').oninput=()=>{
 const shown=renderPlotOptions($('plot-search').value);
 if(shown.length)showVerdict().catch(e=>$('status').textContent=e.message);
 else $('status').textContent='No plot matches that search. Clear it to see every plot.'};
document.querySelectorAll('.bottom-nav a').forEach(a=>{
 a.onclick=()=>{document.querySelectorAll('.bottom-nav a')
  .forEach(x=>x.classList.toggle('active',x===a))}});
$('sync').onclick=async()=>{$('status').textContent='Syncing from Box…';
 try{const d=await api('/api/sync/box',{method:'POST'});
  $('status').textContent=`Synced: ${d.files_seen} files seen, ${d.papers_created} new papers.`;
  await refresh()}catch(e){$('status').textContent=e.message}};
$('add').onclick=async()=>{try{
  const d=await api('/api/papers',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({filename:$('fname').value,content_text:$('paper').value})});
  $('status').textContent='Paper added. Checking it against the archive…';
  $('plot-search').value='';
  await refresh(d.papers[0]&&d.papers[0].plot_id);
  document.getElementById('verdict-card').scrollIntoView({behavior:'smooth'})}
 catch(e){$('status').textContent=e.message}};
$('report').onclick=async()=>{try{
  const d=await api('/api/report',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({plot_id:$('plot').value})});
  currentReport=d.report_id;$('upload').disabled=false;
  $('status').innerHTML='Verdict built: <a href="/report/'+esc(d.report_id)+'">open the stamped verdict</a>';
 }catch(e){$('status').textContent=e.message}};
$('upload').onclick=async()=>{if(!currentReport)return;
 try{const d=await api('/api/report/'+currentReport+'/upload-box',{method:'POST'});
  $('status').textContent='Saved to Box: '+d.box_uploads.map(u=>u.filename).join(', ');
 }catch(e){$('status').textContent=e.message}};
async function tamper(changes){
 const id=$('plot').value;
 try{
  const d=await api('/api/tamper',{method:'POST',
   headers:{'Content-Type':'application/json'},
   body:JSON.stringify({plot_id:id,...changes})});
  $('tamper-result').innerHTML=
   `Tampered copy of ${esc(id)}: ${esc(d.applied.join('; '))}.<br>`+
   `<strong>${esc(d.before.stamp)} → ${esc(d.after.stamp)}</strong>`+
   (d.flipped?' — stamp flipped live.':' — stamp held.')+
   (d.after.hard_flags.length?'<br>'+d.after.hard_flags.map(esc).join('<br>'):'')+
   '<br><span class="small">Archive unchanged; this was a copy. Same papers, same stamp, every time.</span>';
 }catch(e){$('tamper-result').textContent=e.message}}
$('tamper-onto').onclick=()=>tamper({action:'move_onto_archive'});
$('tamper-seller').onclick=()=>tamper({seller:'A Stranger With No Paper Trail'});
$('tamper-consent').onclick=()=>tamper({remove_doc_type:'family_consent'});
$('tamper-fix').onclick=async()=>{
 const v=await api('/api/plot/'+encodeURIComponent($('plot').value));
 tamper({action:'move_clear',seller:v.plot.title_holder||'Bello Family',
  add_family_consent:true})};
$('tamper-custom').onclick=()=>{
 const pts=[...$('tamper-coords').value.matchAll(/\\(\\s*(-?[\\d.]+)\\s*,\\s*(-?[\\d.]+)\\s*\\)/g)]
  .map(m=>[parseFloat(m[1]),parseFloat(m[2])]);
 if(pts.length<3){$('tamper-result').textContent='Type at least 3 beacons like (0,0) (30,0) (30,20) (0,20).';return}
 tamper({coordinates:pts})};
refresh().catch(e=>$('status').textContent=e.message);
</script></body></html>"""


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------

def make_handler(store, box):
    config = store.config

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body, content_type="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json_body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise ValueError("request too large")
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            try:
                if path == "/":
                    return self._send(200, INDEX_HTML, "text/html; charset=utf-8")
                if path == "/api/health":
                    return self._send(200, {
                        "ok": True, "app": "No Pay Yet",
                        "mode": config.mode,
                        "archive_label": archive_label(config.mode),
                        "registry_verified": False})
                if path == "/api/plots":
                    return self._send(200, store.plots())
                if path.startswith("/api/plot/"):
                    plot_id = urllib.parse.unquote(path[len("/api/plot/"):])
                    verdict = store.verdict(plot_id)
                    if verdict is None:
                        return self._send(404, {"error": "unknown plot"})
                    return self._send(200, verdict)
                if path == "/api/evidence":
                    plots = store.plots()
                    return self._send(200, {
                        "app": "No Pay Yet",
                        "mode": config.mode,
                        "seeded_demo": config.mode != "live",
                        "archive_label": archive_label(config.mode),
                        "registry_verified": False,
                        "registry_disclaimer": REGISTRY_DISCLAIMER,
                        "deterministic_gate": {
                            "deterministic": True, "model_used": False,
                            "override_available": False,
                            "rules": list(GATE_RULES),
                            "papers_fingerprint": papers_fingerprint(
                                store.state["papers"])},
                        "judge_tamper": "POST /api/tamper {plot_id, "
                                        "action|coordinates|seller|"
                                        "remove_doc_type|"
                                        "add_family_consent} re-runs "
                                        "the gate on a copy; the "
                                        "archive is never mutated",
                        "box_connected": config.live,
                        "gateway_base": config.gateway_base,
                        "box_folder_id": config.box_folder_id,
                        "authorization_header_sent_by_app": False,
                        "archive_plot_count": len(plots),
                        "paper_count": len(store.state["papers"]),
                        "stamps": {p["plot_id"]: p["stamp"] for p in plots},
                        "do_not_pay": [p["plot_id"] for p in plots
                                       if p["stamp"] == "DO NOT PAY"],
                        "last_box_call": store.state.get("last_box_call"),
                    })
                if path.startswith("/report/"):
                    report = store.state["reports"].get(
                        path[len("/report/"):])
                    if not report:
                        return self._send(404, {"error": "unknown report"})
                    return self._send(200, render_report_html(report),
                                      "text/html; charset=utf-8")
                if path.startswith("/api/report/"):
                    report = store.state["reports"].get(
                        path[len("/api/report/"):])
                    if not report:
                        return self._send(404, {"error": "unknown report"})
                    return self._send(200, report)
                return self._send(404, {"error": "not found"})
            except Exception as exc:
                return self._send(500, {"error": str(exc)})

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            try:
                if path == "/api/papers":
                    body = self._json_body()
                    filename = body.get("filename") or "paper.txt"
                    if body.get("content_base64"):
                        data = base64.b64decode(body["content_base64"])
                    else:
                        data = (body.get("content_text") or "").encode()
                    if not data:
                        return self._send(400, {"error": "no paper content"})
                    papers, created = store.ingest(filename, data,
                                                   origin="upload")
                    return self._send(200, {"papers": papers,
                                            "created": created})
                if path == "/api/tamper":
                    body = self._json_body()
                    try:
                        result = store.tamper(body.get("plot_id") or "",
                                              body)
                    except ValueError as exc:
                        return self._send(400, {"error": str(exc)})
                    if result is None:
                        return self._send(404, {"error": "unknown plot"})
                    return self._send(200, result)
                if path == "/api/sync/box":
                    if not config.live:
                        return self._send(409, {
                            "error": "Box is not connected. Add the Box "
                                     "connector to the Sprite and set "
                                     "BOX_CONNECTION_ID; seeded demo "
                                     "papers are shown until then."})
                    listing = box.list_folder()
                    entries = listing.get("entries", [])
                    seen, created, skipped = 0, 0, []
                    for entry in entries:
                        if entry.get("type") != "file":
                            continue
                        name = entry.get("name") or ""
                        ext = os.path.splitext(name)[1].lower()
                        if ext not in SYNC_EXTS or \
                                (entry.get("size") or 0) > MAX_BOX_FILE:
                            skipped.append(name)
                            continue
                        data = box.download(entry["id"])
                        _, n = store.ingest(name, data, origin="box",
                                            box_file_id=str(entry["id"]))
                        seen += 1
                        created += n
                    return self._send(200, {"files_seen": seen,
                                            "papers_created": created,
                                            "skipped": skipped,
                                            "plots": store.plots()})
                if path == "/api/report":
                    body = self._json_body()
                    report = store.build_report(body.get("plot_id") or "")
                    if report is None:
                        return self._send(404, {"error": "unknown plot"})
                    return self._send(200, report)
                if path.startswith("/api/report/") and \
                        path.endswith("/upload-box"):
                    report_id = path[len("/api/report/"):-len("/upload-box")]
                    report = store.state["reports"].get(report_id)
                    if not report:
                        return self._send(404, {"error": "unknown report"})
                    if not config.live:
                        return self._send(409, {
                            "error": "Box is not connected, so the verdict "
                                     "cannot be saved back yet. The "
                                     "verdict link still works."})
                    uploads = []
                    for filename, data, ctype in (
                            (f"no-pay-yet-{report_id}.html",
                             render_report_html(report).encode(),
                             "text/html"),
                            (f"no-pay-yet-{report_id}.json",
                             json.dumps(report, indent=2,
                                        ensure_ascii=False).encode(),
                             "application/json")):
                        result = box.upload(filename, data,
                                            content_type=ctype)
                        entry = (result.get("entries") or [{}])[0]
                        uploads.append({"filename": filename,
                                        "box_file_id": entry.get("id")})
                    with store.lock:
                        report["box_uploads"] = uploads
                        store.save()
                    return self._send(200, {"box_uploads": uploads})
                if path == "/api/seed":
                    if config.live:
                        return self._send(409, {"error": "live mode does "
                                                        "not seed samples"})
                    store.seed()
                    return self._send(200, {"plots": store.plots()})
                return self._send(404, {"error": "not found"})
            except BoxError as exc:
                return self._send(502, {"error": str(exc)})
            except Exception as exc:
                return self._send(500, {"error": str(exc)})

    return Handler


def main():
    config = Config()
    store = Store(config)
    box = BoxClient(config, on_call=store.record_box_call)
    server = ThreadingHTTPServer((config.host, config.port),
                                 make_handler(store, box))
    print(f"No Pay Yet on http://{config.host}:{config.port} "
          f"({config.mode} mode)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
