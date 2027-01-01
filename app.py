#!/usr/bin/env python3
"""
No Pay Yet — before you pay for land, drop the seller's papers into Box.
Your Sprite agent draws the lot from the survey coordinates and stamps
DO NOT PAY if it overlaps a lot already in your Box archive, the names
on the papers do not chain together, or a required paper is missing.

Land is where buyers can lose the most money in one afternoon: the same
lot sold twice, co-owned land sold by one owner without the others,
a survey whose coordinates describe different ground than the one
you were shown. The papers exist. They just never get compared against
each other, or against the last lot you checked.

Box is the archive that makes the comparison possible: every lot file
you have ever checked lives there, the agent reads the new seller's
bundle from there, and the stamped verdict is uploaded back next to the
papers. The Box token never enters the Sprite; calls go through the
Sprites connector gateway, which attaches the credential.

Honest limit, printed on every verdict: this checks the papers against
each other and against your archive. It cannot search county records.
A clean stamp means "papers in order, now do the county records
search with a title professional and your own surveyor" — never
"safe to buy".

Integrated Last Price market module: before paying, haggle the seeded
lot's asking price with Ms. Last Price and lock an agreed price with
the DEAL button. The agreed price is shown beside the verdict and
carried in the verdict packet JSON as agreed_price — price vs papers,
side by side, because a good price never overrides a DO NOT PAY stamp.
Haggling is a clearly labelled typed demo fallback in this build;
voice haggling runs through the Deepgram connector when it is live.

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
import math
import struct
import threading
import unicodedata
import zlib
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 15 * 1024 * 1024
MAX_PAPERS = 500
MAX_RECORDS_PER_FILE = 200
MAX_COORDS = 200
MAX_HAGGLE_TEXT = 2000
MAX_REPORTS = 50
MAX_BOX_FILE = 10 * 1024 * 1024
TEXT_EXTS = {".txt", ".md", ".csv", ".json"}
SYNC_EXTS = TEXT_EXTS | {".pdf", ".png", ".jpg", ".jpeg"}


def is_verdict_packet_name(name):
    """Our own stamped verdicts live beside the papers in Box; a later
    sync must not re-ingest the packet JSON as a bogus paper."""
    name = os.path.basename(str(name or "")).lower()
    return name.startswith("no-pay-yet-") and \
        os.path.splitext(name)[1] in (".html", ".json")

# Papers a buyer should see before money moves. Title can be any one of
# TITLE_TYPES; survey + deed are always required; co-owned land also
# needs written co-owner consent.
TITLE_TYPES = {"title_policy", "title_commitment", "county_record", "ownership_certificate"}
DOC_TYPES = TITLE_TYPES | {"survey_plan", "deed",
                           "co_owner_consent", "purchase_receipt",
                           "seller_id", "other"}

# Honest archive labelling. The archive is the buyer's own earlier plot
# files (or, in seeded mode, fictional samples). It is never the
# county records, and no verdict is ever verified against them.
SEEDED_ARCHIVE_LABEL = (
    "SEEDED DEMO ARCHIVE: fictional sample papers, not your Box archive "
    "and not a county records search. Nothing here is verified against "
    "county records.")
LIVE_ARCHIVE_LABEL = (
    "YOUR BOX ARCHIVE: lot papers you checked before, synced through "
    "the Sprites Box connector. This is not a county records search and "
    "nothing here is verified against county records.")
REGISTRY_DISCLAIMER = (
    "No Pay Yet never searches county records and never claims "
    "county-records verification. It only compares the seller's papers "
    "each other and against the archive labelled above.")

# The deterministic gate. Every DO NOT PAY rule is code below, in
# check_plot; there is no model, no randomness and no override endpoint.
# Same papers + same archive => same stamp, same flags, same
# verdict_fingerprint, in any paper order.
GATE_RULES = (
    {"id": "missing_survey", "stamp": "DO NOT PAY",
     "rule": "No survey, or no readable boundary coordinates."},
    {"id": "missing_deed", "stamp": "DO NOT PAY",
     "rule": "No deed in the bundle."},
    {"id": "missing_title", "stamp": "DO NOT PAY",
     "rule": "No title paper (title policy, title commitment, county "
             "record or ownership certificate)."},
    {"id": "missing_co_owner_consent", "stamp": "DO NOT PAY",
     "rule": "Co-owned land with no written co-owner consent, or consent "
             "with fewer than two signatories."},
    {"id": "name_chain_break", "stamp": "DO NOT PAY",
     "rule": "Deed seller is not the title holder."},
    {"id": "deed_before_title", "stamp": "DO NOT PAY",
     "rule": "Deed dated before the title paper."},
    {"id": "area_mismatch", "stamp": "DO NOT PAY",
     "rule": "Claimed size differs from the coordinate-drawn size by "
             "more than 10%."},
    {"id": "archive_overlap", "stamp": "DO NOT PAY",
     "rule": "Coordinates overlap a lot already in the archive by "
             "1% or more of this lot."},
    {"id": "duplicate_title_no", "stamp": "DO NOT PAY",
     "rule": "Title number already appears on another archive lot."},
    {"id": "recycled_paper", "stamp": "DO NOT PAY",
     "rule": "A paper is byte-for-byte identical to a paper in another "
             "lot's file."},
)


def archive_label(mode):
    return LIVE_ARCHIVE_LABEL if mode == "live" else SEEDED_ARCHIVE_LABEL


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


APP_DIR = os.path.dirname(os.path.abspath(__file__))
# Real, licence-safe photographs, self-hosted (credits in footer/README).
PHOTO_ASSETS = {
    "/assets/photos/land-plots.webp": "land-plots.webp",
    "/assets/photos/signing-papers.webp": "signing-papers.webp",
    "/assets/photos/surveyor.webp": "surveyor.webp",
}


def photo_bytes(path):
    name = PHOTO_ASSETS.get(path)
    if not name:
        return None
    try:
        with open(os.path.join(APP_DIR, "assets", "photos", name),
                  "rb") as fh:
            return fh.read()
    except OSError:
        pass
    try:  # text-only hosts: same photo, base64 fallback copy
        from assets.photos_data import PHOTOS_B64
        return base64.b64decode(PHOTOS_B64[name])
    except Exception:
        return None


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        try:
            self.port = int(env.get("PORT", "8080"))
            if not 1 <= self.port <= 65535:
                raise ValueError
        except (TypeError, ValueError):
            self.port = 8080
        self.host = env.get("HOST", "0.0.0.0")
        self.box_connection_id = (env.get("BOX_CONNECTION_ID") or "").strip()
        # A placeholder left in the service env is not a connection.
        if any(tok in self.box_connection_id.lower() for tok in
               ("{{", "}}", "replace", "placeholder", "your-", "xxx",
                "<", ">")):
            self.box_connection_id = ""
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
    (r"co-?owner consent|consent of.*co-?owners?|^\s*consent\s*$",
     "co_owner_consent"),
    (r"title commitment|commitment for title", "title_commitment"),
    (r"title (?:insurance )?policy|title insurance|^\s*title\s*$",
     "title_policy"),
    (r"county record|recorded (?:deed|instrument)", "county_record"),
    (r"ownership certificate|certificate of ownership",
     "ownership_certificate"),
    (r"survey|\bplat\b", "survey_plan"),
    (r"deed", "deed"),
    (r"receipt", "purchase_receipt"),
    (r"\bid\b|identity|passport|driver", "seller_id"),
]


def doc_type_from(text, filename=""):
    hay = f"{text or ''} {filename or ''}".lower().replace("\ufeff", "")
    # An explicit "Document: ..." line wins over words in the body.
    m = re.search(r"document(?:\s*type)?\s*[:\-]\s*([^;\n]+)", hay)
    scopes = [m.group(1)] if m else []
    # Then the opening lines only, one at a time: a receipt that merely
    # mentions a deed further down is still a receipt. The file name is
    # last: a buyer who leaves the default file name in place while
    # pasting a deed must not turn every paper into a survey.
    scopes += [ln.strip().lower() for ln in
               str(text or "").replace("\ufeff", "").splitlines()[:5]
               if ln.strip()]
    scopes.append(os.path.basename(filename or "").lower())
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


_COORD_RE = re.compile(
    r"\(\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?)\s*,\s*"
    r"([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?)\s*\)")
_BARE_PAIR_RE = re.compile(
    r"([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*,\s*"
    r"([+-]?(?:\d+(?:\.\d+)?|\.\d+))")


def _clean_coords(pts, lat_first=False):
    out = []
    for x, y in pts[:MAX_COORDS]:
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        if abs(x) > 1e7 or abs(y) > 1e7:
            continue
        if not out or out[-1] != (x, y):
            out.append((x, y))
    if len(out) > 3 and out[0] == out[-1]:
        out.pop()
    if len(out) < 3:
        return []
    # Google-Maps order (lat, lng): latitude first. East-coast US
    # longitude (-80 in Charlotte) is inside +/-90, so "second value
    # beyond 90" alone misses it and draws the lot a quarter of its
    # real size. A GPS/lat label, or the Americas sign pattern
    # (positive latitude, negative longitude), also means lat first.
    fractional = any(x != int(x) or y != int(y) for x, y in out)
    if fractional and all(abs(x) <= 90 for x, y in out) and (
            all(90 < abs(y) <= 180 for x, y in out)
            or (lat_first and all(abs(y) <= 180 for x, y in out))
            or (all(0 < x <= 90 for x, y in out)
                and all(-180 <= y < 0 for x, y in out))):
        out = [(y, x) for x, y in out]
    # Latitude/longitude boundary markers (small fractional degrees, tiny span)
    # are converted to local feet so area/overlap mean something.
    xs = [c[0] for c in out]
    ys = [c[1] for c in out]
    if (all(abs(x) <= 180 for x in xs) and all(abs(y) <= 90 for y in ys)
            and max(xs) - min(xs) < 2 and max(ys) - min(ys) < 2
            and any(x != int(x) or y != int(y) for x, y in out)
            and max(max(xs) - min(xs), max(ys) - min(ys)) < 0.5):
        lat0 = sum(ys) / len(ys)
        kx = 365228.0 * max(0.2, math.cos(math.radians(lat0)))
        # Keep absolute position: subtracting the first marker made two
        # lat/lng lots in different cities both start at (0,0) and
        # falsely overlap. Same ground still overlaps; far ground does not.
        out = [(x * kx, y * 362538.0) for x, y in out]
    return out


def parse_coordinates(text):
    """Boundary coordinates: (0,0) (100,0) ... or a labelled bare list
    0,0; 100,0; 100,65. Feet on a local grid, or lat/lng degrees."""
    if not text:
        return []
    text = str(text).replace("\ufeff", "")
    for line in text.splitlines():
        if re.search(r"coordinate|boundary|corners?|markers?|gps|"
                     r"lat(?:itude)?|boundary points", line, re.I):
            pts = [(float(x), float(y))
                   for x, y in _COORD_RE.findall(line)]
            if len(pts) < 3:
                pts = [(float(x), float(y))
                       for x, y in _BARE_PAIR_RE.findall(line)]
            pts = _clean_coords(pts, lat_first=bool(re.search(
                r"gps|lat", line, re.I)))
            if len(pts) >= 3:
                return pts
    return _clean_coords([(float(x), float(y))
                          for x, y in _COORD_RE.findall(text)])


def _amount(raw):
    """A money/area amount as written on the papers: '$380,000',
    '380 thousand', '6,500 sq ft', '1 lot (6,500 sq ft)', '100x65ft',
    '0.15 acres'. Areas come back in square feet. Never concatenates
    separate numbers."""
    if raw is None:
        return None
    text = str(raw).strip().lower().replace("\ufeff", "")
    if not text or len(text) > 200:
        return None
    if re.search(r"(?:^|[\s:$\u00a3\u20ac(])-[\s$\u00a3\u20ac]*\d", text):
        return None  # a negative price/area is no price/area, not positive
    try:
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:'|ft|feet|m|metres?|"
                      r"meters?)?\s*(?:x|by)\s*(\d+(?:\.\d+)?)"
                      r"\s*('|ft|feet|m|metres?|meters?)\b", text)
        if m:
            area = float(m.group(1)) * float(m.group(2))
            if m.group(3) not in ("'", "ft", "feet"):
                area *= 10.7639  # square metres -> square feet
            return str(Decimal(str(area)).quantize(Decimal("0.01")))
        m = re.search(r"([\d,]+(?:\.\d+)?)\s*(sq\.?\s*ft|"
                      r"square\s*feet|sq\.?\s*m|square\s*metres?)\b",
                      text)
        if m:
            raw_num = m.group(1)
            # European thousands: 6.500 sq ft is 6500, not 6.5.
            if re.fullmatch(r"\d{1,3}\.\d{3}", raw_num):
                raw_num = raw_num.replace(".", "")
            value = float(raw_num.replace(",", ""))
            if "m" in m.group(2):
                value *= 10.7639
            return str(Decimal(str(value)).quantize(Decimal("0.01")))
        m = re.search(r"([\d,]+(?:\.\d+)?)\s*(hectares?|ha|acres?)\b",
                      text)
        if m:
            factor = 107639.0 if m.group(2).startswith(("hect", "ha")) \
                else 43560.0
            return str(Decimal(str(float(m.group(1).replace(",", ""))
                                   * factor)).quantize(Decimal("0.01")))
        m = re.search(r"([\d,]+(?:\.\d+)?)\s*(million|billion|"
                      r"thousand|m|k)\b", text)
        if m and (m.group(2) in ("million", "billion", "thousand")
                  or float(m.group(1).replace(",", "")) < 10000):
            factor = {"million": 1_000_000, "m": 1_000_000,
                      "billion": 1_000_000_000, "thousand": 1_000,
                      "k": 1_000}[m.group(2)]
            return str(Decimal(str(float(m.group(1).replace(",", ""))
                                   * factor)).quantize(Decimal("0.01")))
        m = re.search(r"\d[\d,]*(?:\.\d+)?", text)
        if not m or len(m.group(0)) > 18:
            return None
        return str(Decimal(m.group(0).replace(",", ""))
                   .quantize(Decimal("0.01")))
    except (InvalidOperation, ValueError, OverflowError):
        return None


def _date(raw):
    if not raw:
        return None
    raw = str(raw).strip().strip(" .")
    raw = re.sub(r"(\d)(?:st|nd|rd|th)\b", r"\1", raw, flags=re.I)
    # US papers write 12/18/2026 (month first); a day over 12 still
    # parses day-first, so 20/06/2021 from a UK buyer works too.
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%m-%d-%Y",
                "%d-%m-%Y", "%d %b %Y", "%d %B %Y", "%B %d, %Y",
                "%B %d %Y", "%m/%d/%y", "%d/%m/%y", "%d-%m-%y",
                "%Y/%m/%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    m = re.search(r"\d{4}-\d{2}-\d{2}", raw)
    if m:
        try:
            return datetime.strptime(m.group(0), "%Y-%m-%d") \
                .date().isoformat()
        except ValueError:
            return None
    return None


def normalize_plot_id(raw, fallback="unknown-plot"):
    pid = re.sub(r"\s+", " ", str(raw or "")).strip(" .")
    return pid.upper()[:120] if pid else fallback


def _split_signatories(raw):
    if not raw:
        return []
    parts = re.split(r"[;,&]|\band\b", str(raw), flags=re.I)
    seen, out = set(), []
    for part in parts:
        name = part.strip(" .")
        key = normalize_name(name)
        if name and key and key not in seen:
            seen.add(key)
            out.append(name)
    return out


def _inline_license(text):
    """'Surveyor: Dana Kim, License AZ-2211' on one line."""
    m = re.search(r"\b(?:license|licence|pls|registration)"
                  r"(?:\s*(?:no\.?|number|#))?\s*[:#]?\s*"
                  r"([A-Za-z]{0,4}[- ]?\d[\w-]*)", str(text or ""), re.I)
    return m.group(1) if m else None


def parse_paper_text(text, filename="paper.txt"):
    text = str(text or "").replace("\ufeff", "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    signatories = _split_signatories(_labelled(
        lines, [r"signatories", r"signed by", r"co-?owner signatories",
                r"signatory names?", r"signatures?", r"signed"]))
    area_raw = _labelled(lines, [r"area(?:\s*\(sq ft\))?", r"lot size",
                                 r"size of (?:the )?lot", r"size",
                                 r"land size"])
    stem = os.path.splitext(os.path.basename(filename or "paper"))[0]
    doc_type = doc_type_from(text, filename)
    seller = _labelled(lines, [
        r"sellers?(?:'s)?(?:\s+name)?", r"vendors?(?:'s)?(?:\s+name)?",
        r"assignors?(?:'s)?(?:\s+name)?",
        r"grantors?(?:'s)?(?:\s+name)?"])
    if not seller and doc_type == "seller_id":
        # A driver licence transcription just says "Name: ...".
        seller = _labelled(lines, [r"name"])
    return {
        "doc_type": doc_type,
        "plot_id": normalize_plot_id(
            _labelled(lines, [r"(?:lot|plot)(?:\s*(?:id|no\.?|number))?",
                              r"(?:lot|plot) name",
                              r"parcel(?:\s*(?:id|no\.?|number))?",
                              r"apn", r"tax parcel(?:\s*(?:id|no\.?))?",
                              r"property (?:id|no\.?|number)"]),
            fallback=normalize_plot_id(stem)),
        "location": _labelled(lines, [r"location", r"address",
                                      r"area name", r"situate(?:d)? at",
                                      r"situs(?: address)?",
                                      r"property (?:at|address)"]),
        "seller": seller,
        "buyer": _labelled(lines, [r"buyers?(?:'s)?(?:\s+name)?",
                                   r"assignees?(?:'s)?(?:\s+name)?",
                                   r"purchasers?(?:'s)?(?:\s+name)?",
                                   r"grantees?(?:'s)?(?:\s+name)?"]),
        "title_holder": _labelled(lines, [
            r"title holder(?:'s)?(?:\s+name)?",
            r"registered owner(?:'s)?(?:\s+name)?",
            r"holder(?:'s)?(?:\s+name)?",
            r"current owners?(?:'s)?(?:\s+name)?",
            r"owners?(?:'s)?(?:\s+name)?",
            r"insured(?: owner)?(?:'s)?(?:\s+name)?",
            r"vesting",
            r"name of (?:the )?(?:holder|owner)"]),
        "title_no": _labelled(lines, [
            r"title (?:no\.?|number)",
            r"policy (?:no\.?|number)",
            r"certificate (?:no\.?|number)",
            r"instrument (?:no\.?|number)",
            r"recording (?:no\.?|number)", r"file (?:no\.?|number)",
            r"commitment (?:no\.?|number)",
            r"deed (?:no\.?|number)"]),
        "title_kind": (_labelled(lines, [r"ownership", r"land type",
                                         r"title type",
                                         r"tenure"]) or "").lower() or None,
        "co_owner_name": _labelled(lines, [r"co-?owners?", r"owner group"]),
        "signatories": signatories,
        "surveyor": _labelled(lines, [r"surveyor(?:'s)?(?:\s+name)?",
                                      r"prepared by", r"surveyed by"]),
        "surveyor_license": _labelled(lines, [
            r"surveyor (?:license|licence|reg(?:istration)?)"
            r"(?:\s*(?:no\.?|number))?",
            r"license (?:no\.?|number)", r"pls (?:no\.?|number)",
            r"reg(?:istration)? (?:no\.?|number)"])
            or _inline_license(text),
        "coordinates": parse_coordinates(text),
        "claimed_area_sqft": _amount(area_raw),
        "price_usd": _amount(_labelled(lines, [
            r"asking price", r"purchase price", r"price", r"amount",
            r"consideration", r"sum of"])),
        "doc_date": _date(_labelled(lines, [
            r"date of execution", r"date of issue", r"effective date",
            r"closing date", r"recorded(?: on| date)?", r"date",
            r"issued(?: on)?", r"dated", r"executed(?: on)?"])),
    }


def _field(row, *names):
    # Realtor spreadsheets say "Seller Name", "Parcel", "Boundary
    # Coordinates": normalise headers to snake_case before matching.
    lowered = {re.sub(r"[^a-z0-9]+", "_", str(k).strip().lower()).strip("_"): v
               for k, v in row.items() if k}
    for name in names:
        v = lowered.get(name)
        if v is not None and str(v).strip():
            return str(v).strip()
    return None


def _record_to_paper(row, filename):
    coords_raw = _field(row, "coordinates", "boundary",
                        "boundary_coordinates", "corners") or ""
    sig_raw = _field(row, "signatories", "signatory_names",
                     "signatures") or ""
    dtype = (_field(row, "doc_type", "document_type", "document",
                    "type") or "").lower()
    dtype = re.sub(r"[^a-z_]", "_", dtype).strip("_")
    if dtype not in DOC_TYPES:
        dtype = doc_type_from(dtype, filename)
    return {
        "doc_type": dtype,
        "plot_id": normalize_plot_id(_field(
            row, "plot_id", "lot_id", "lot", "plot", "parcel",
            "parcel_id", "apn", "property_id")),
        "location": _field(row, "location", "address",
                           "property_address"),
        "seller": _field(row, "seller", "seller_name", "vendor",
                         "assignor", "grantor"),
        "buyer": _field(row, "buyer", "buyer_name", "assignee",
                        "grantee", "purchaser"),
        "title_holder": _field(row, "title_holder", "holder", "owner",
                               "insured", "vesting", "current_owner"),
        "title_no": _field(row, "title_no", "title_number",
                           "policy_number", "policy_no",
                           "commitment_number", "registration_no"),
        "title_kind": (_field(row, "title_kind", "land_type",
                              "ownership") or "").lower() or None,
        "co_owner_name": _field(row, "co_owner_name", "co_owners"),
        "signatories": _split_signatories(sig_raw),
        "surveyor": _field(row, "surveyor", "surveyor_name"),
        "surveyor_license": _field(row, "surveyor_license",
                                   "license_no", "license_number"),
        "coordinates": parse_coordinates(coords_raw),
        "claimed_area_sqft": _amount(_field(
            row, "claimed_area_sqft", "area_sqft", "area_sq_ft",
            "area", "lot_size", "size")),
        "price_usd": _amount(_field(row, "price_usd", "price",
                                    "asking_price", "purchase_price",
                                    "amount")),
        "doc_date": _date(_field(row, "doc_date", "date", "issued",
                                 "effective_date", "date_issued")),
    }


_PAPER_HEADING_RE = re.compile(
    r"^\s*(?:document(?:\s*type)?\s*[:\-]\s*)?"
    r"(land survey|survey plan|survey|plat|"
    r"title insurance policy|title policy|title commitment|"
    r"commitment for title|county record|ownership certificate|"
    r"certificate of ownership|warranty deed|quitclaim deed|deed|"
    r"co-?owner consent|consent of co-?owners?|"
    r"driver'?s? licen[cs]e|seller id|identity document|"
    r"purchase receipt|receipt)\s*[:\-]?\s*$", re.I)


def _split_paper_bundle(text):
    """A seller often sends every paper in one message/file, each under
    its own heading. Split that into one paper per heading instead of
    reading the whole bundle as whichever paper came first (which
    stamped a complete Phoenix bundle DO NOT PAY for a 'missing' deed
    and title that were right there in the paste)."""
    lines = str(text or "").splitlines()
    starts = [i for i, ln in enumerate(lines)
              if _PAPER_HEADING_RE.match(ln.strip(" #*"))]
    if len(starts) < 2:
        return None
    sections = []
    for j, start in enumerate(starts):
        end = starts[j + 1] if j + 1 < len(starts) else len(lines)
        section = "\n".join(lines[start:end]).strip()
        # A real paper section names its lot/parcel; a heading merely
        # mentioned in prose does not start a new paper.
        if re.search(r"^\s*(?:lot|plot|parcel|apn|property)"
                     r"\b[^:\n]*[:\-]", section, re.I | re.M):
            sections.append(section)
    return sections if len(sections) >= 2 else None


def extract_papers(filename, data: bytes):
    """Papers in one file. Each paper carries _paper_sha256: for a
    single-paper file that is the file hash; for a CSV/JSON bundle it
    is the hash of that one record, so a multi-plot bundle does not
    make every plot look like it recycled the same file."""
    filename = str(filename or "paper.txt")
    ext = os.path.splitext(filename)[1].lower()
    file_digest = sha256_hex(data)
    if ext not in TEXT_EXTS:
        stem = os.path.splitext(os.path.basename(filename))[0]
        return [{"doc_type": doc_type_from("", filename),
                 "plot_id": normalize_plot_id(stem), "location": None,
                 "seller": None, "buyer": None, "title_holder": None,
                 "title_no": None, "title_kind": None, "co_owner_name": None,
                 "signatories": [], "surveyor": None, "surveyor_license": None,
                 "coordinates": [], "claimed_area_sqft": None,
                 "price_usd": None, "doc_date": None,
                 "_paper_sha256": file_digest}]
    text = data.decode("utf-8-sig", errors="replace")
    papers = None
    if ext == ".csv":
        reader = csv.DictReader(io.StringIO(text))
        if reader.fieldnames:
            reader.fieldnames = [str(f or "").replace("\ufeff", "")
                                 .strip() for f in reader.fieldnames]
        try:
            rows = [r for r in reader
                    if any(isinstance(v, str) and v.strip()
                           for v in r.values())][:MAX_RECORDS_PER_FILE]
        except csv.Error:
            raise ValueError(
                "that CSV has a field that is too large or malformed; "
                "paste the papers as smaller rows")
        if rows and reader.fieldnames and (
                {"plot_id", "plot", "doc_type", "document", "seller",
                 "document_type", "parcel", "parcel_id", "apn",
                 "seller_name", "lot", "property_id"}
                & {re.sub(r"[^a-z0-9]+", "_",
                          str(f).strip().lower()).strip("_")
                   for f in reader.fieldnames}):
            papers = []
            for row in rows:
                paper = _record_to_paper(row, filename)
                canonical = json.dumps(
                    {str(k): v for k, v in row.items() if k},
                    sort_keys=True, ensure_ascii=False, default=str)
                paper["_paper_sha256"] = sha256_hex(canonical.encode())
                papers.append(paper)
    elif ext == ".json":
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, dict):
            for key in ("papers", "documents", "records"):
                if isinstance(parsed.get(key), list):
                    parsed = parsed[key]
                    break
            else:
                parsed = [parsed]
        if isinstance(parsed, list) and parsed:
            papers = []
            for entry in parsed[:MAX_RECORDS_PER_FILE]:
                if isinstance(entry, dict):
                    paper = _record_to_paper(entry, filename)
                    canonical = json.dumps(entry, sort_keys=True,
                                           ensure_ascii=False,
                                           default=str)
                else:
                    paper = parse_paper_text(str(entry), filename)
                    canonical = str(entry)
                paper["_paper_sha256"] = sha256_hex(canonical.encode())
                papers.append(paper)
    if papers is None:
        sections = _split_paper_bundle(text)
        if sections:
            papers = []
            for section in sections:
                paper = parse_paper_text(section, filename)
                paper["_paper_sha256"] = sha256_hex(section.encode())
                papers.append(paper)
        else:
            paper = parse_paper_text(text, filename)
            paper["_paper_sha256"] = file_digest
            papers = [paper]
    return papers


# --------------------------------------------------------------------------
# Geometry: lot polygons from boundary coordinates (feet, local grid).
# --------------------------------------------------------------------------

def polygon_area(pts):
    if len(pts) < 3:
        return 0.0
    total = 0.0
    for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
        total += x1 * y2 - x2 * y1
    return abs(total) / 2.0


def _segments_cross(p1, p2, p3, p4):
    def orient(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
    d1, d2 = orient(p3, p4, p1), orient(p3, p4, p2)
    d3, d4 = orient(p1, p2, p3), orient(p1, p2, p4)
    return ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)) \
        and d1 and d2 and d3 and d4


def polygon_is_valid(pts):
    """A survey must draw real ground: at least 3 distinct boundary markers,
    non-zero area, and edges that do not cross (no bow-tie plots)."""
    if len(pts) < 3 or len(set(map(tuple, pts))) < 3:
        return False
    if polygon_area(pts) <= 0.5:
        return False
    n = len(pts)
    if n <= 64:  # crossing check is O(n^2); boundary markers are few in practice
        for i in range(n):
            for j in range(i + 2, n):
                if i == 0 and j == n - 1:
                    continue
                if _segments_cross(pts[i], pts[(i + 1) % n],
                                   pts[j], pts[(j + 1) % n]):
                    return False
    return True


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
    """Square feet where two lots sit on the same ground."""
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
# Nothing here ever stamps "safe": the county records search is still owed.
# --------------------------------------------------------------------------

def normalize_name(name):
    # Jose Garcia == José García, Mary-Jane == Mary Jane, O'Brien ==
    # OBrien: strip accents, hyphens become spaces, apostrophes vanish.
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower().replace("'", "").replace("\u2019", "")
    text = re.sub(r"[^a-z0-9 ]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


_TITLES = {"mr", "mrs", "miss", "ms", "dr", "hon", "rev", "the", "and",
           "of"}
_GENERIC_NAME_TOKENS = _TITLES | {"family", "estate", "company", "limited",
                                  "ltd", "llc", "inc", "corp", "trust",
                                  "sons", "brothers", "properties",
                                  "ventures", "unknown", "none"}


def _name_tokens(name):
    tokens = []
    for tok in normalize_name(name).split():
        if tok in _TITLES:
            continue
        if tok == "trustee":
            tok = "trust"
        tokens.append(tok)
    # Entity words do not identify a person: "Smith Family Trust"
    # chains to "John Smith, Trustee". A name that is ONLY entity
    # words ("Family") keeps them, so it still cannot chain.
    real = [t for t in tokens if t not in _GENERIC_NAME_TOKENS]
    return real or tokens


def names_chain(a, b):
    """Same person on two papers? Titles are ignored, middle names may
    come and go, and an initial matches its full name. A lone generic
    word ('Family') never chains to a real name."""
    ta, tb = _name_tokens(a), _name_tokens(b)
    if not ta or not tb:
        return None
    if ta == tb:
        return True
    if len(ta) == 1 and ta[0] in _GENERIC_NAME_TOKENS:
        return False
    if len(tb) == 1 and tb[0] in _GENERIC_NAME_TOKENS:
        return False
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    used = set()
    for tok in small:
        match = None
        for i, other in enumerate(big):
            if i in used:
                continue
            if tok == other or (len(tok) == 1 and other.startswith(tok)) \
                    or (len(other) == 1 and tok.startswith(other)):
                match = i
                break
        if match is None:
            return False
        used.add(match)
    return True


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
            "title_holder", "title_no", "title_kind", "co_owner_name",
            "signatories", "surveyor", "surveyor_license", "coordinates",
            "claimed_area_sqft", "price_usd", "doc_date", "source_sha256")})
    return sha256_hex(json.dumps(
        canonical, sort_keys=True, ensure_ascii=False).encode())


def group_plots(papers):
    plots = {}
    for paper in _sorted_papers(papers):
        plots.setdefault(paper["plot_id"], []).append(paper)
    return plots


def plot_summary(plot_id, papers):
    papers = _sorted_papers(papers)
    survey = next((p for p in papers if p["doc_type"] == "survey_plan"
                   and p["coordinates"]), None)
    coords = survey["coordinates"] if survey else []
    deed = next((p for p in papers
                 if p["doc_type"] == "deed"), None)
    title = next((p for p in papers if p["doc_type"] in TITLE_TYPES),
                 None)
    receipt = next((p for p in papers
                    if p["doc_type"] == "purchase_receipt"), None)

    def pick(key, *preferred):
        for paper in preferred:
            if paper and paper.get(key):
                return paper[key]
        return next((p[key] for p in papers if p.get(key)), None)
    return {
        "plot_id": plot_id,
        "location": pick("location", survey, title, deed),
        "seller": pick("seller", deed, receipt),
        "buyer": pick("buyer", deed, receipt),
        "title_holder": pick("title_holder", title),
        "title_no": pick("title_no", title),
        "title_kind": pick("title_kind", title),
        "co_owner_name": pick("co_owner_name", title),
        "price_usd": pick("price_usd", deed, receipt),
        "coordinates": [list(c) for c in coords],
        "computed_area_sqft": round(polygon_area(coords), 1) if coords else None,
        "claimed_area_sqft": pick("claimed_area_sqft", survey),
        "doc_types": sorted({p["doc_type"] for p in papers}),
        "paper_count": len(papers),
    }


_US_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT",
    "delaware": "DE", "florida": "FL", "georgia": "GA", "hawaii": "HI",
    "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME",
    "maryland": "MD", "massachusetts": "MA", "michigan": "MI",
    "minnesota": "MN", "mississippi": "MS", "missouri": "MO",
    "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND",
    "ohio": "OH", "oklahoma": "OK", "oregon": "OR",
    "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN",
    "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA",
    "washington": "WA", "west virginia": "WV", "wisconsin": "WI",
    "wyoming": "WY", "district of columbia": "DC",
}
_US_STATE_ABBRS = set(_US_STATES.values())


def _place_key(location):
    """(city, state) from a paper location, or (None, state)/(None, None).

    Survey coordinates on a local grid start near (0,0) in every city,
    so a Denver lot and an Austin lot 'overlap' on paper while sitting
    a thousand miles apart. The place on the papers is what tells a
    real double sale (same city) from two local grids (different city).
    """
    if not location:
        return (None, None)
    parts = [re.sub(r"\s+", " ", part).strip(" .")
             for part in str(location).split(",")]
    parts = [part for part in parts if part]
    if not parts:
        return (None, None)
    last = parts[-1].lower()
    # "Denver, CO 80211" / "Austin, Texas"
    last = re.sub(r"\s+\d{5}(?:-\d{4})?$", "", last).strip()
    state = _US_STATES.get(last)
    if state is None and last.upper() in _US_STATE_ABBRS:
        state = last.upper()
    if state is None:
        return (None, None)
    city = None
    for part in reversed(parts[:-1]):
        low = part.lower()
        if re.search(r"\b(lot|block|plot|unit|ste|suite)\b", low):
            continue
        if re.search(r"\d", part):  # street address, not a city
            continue
        city = low
        break
    return (city, state)


def _different_place(loc_a, loc_b):
    city_a, state_a = _place_key(loc_a)
    city_b, state_b = _place_key(loc_b)
    if not state_a or not state_b:
        return False
    if state_a != state_b:
        return True
    return bool(city_a and city_b and city_a != city_b)


def _holder_persons(holder):
    """Named people on a title: 'Bob & Sue Johnson' is two holders,
    'Smith & Sons LLC' / 'Miller Family' is one entity."""
    holder = str(holder or "").strip()
    if not re.search(r"&|\band\b", holder, re.I):
        return []
    if re.search(r"\b(llc|inc|corp|company|sons|brothers|family|"
                 r"trust|estate|properties|ventures|holdings)\b",
                 holder, re.I):
        return []
    parts = [p.strip(" .,") for p in
             re.split(r"&|\band\b", holder, flags=re.I) if p.strip()]
    if len(parts) < 2:
        return []
    # Shared surname: Bob & Sue Johnson -> Bob Johnson, Sue Johnson.
    surname = parts[-1].split()[-1] if parts[-1].split() else ""
    persons = []
    for part in parts:
        words = part.split()
        if len(words) == 1 and surname and words[0] != surname:
            part = f"{part} {surname}"
        persons.append(part)
    return persons


def check_plot(plot_id, papers, all_papers, mode="seeded-demo"):
    """Verdict for one plot against its own papers + the whole archive.

    Deterministic gate: pure function of the papers. Any fired
    GATE_RULES entry stamps DO NOT PAY; nothing can override that.
    Every survey, deed and title paper in the bundle is checked, so a
    second clean-looking paper cannot hide a bad first one.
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
    surveys = [p for p in mine if p["doc_type"] == "survey_plan"]
    deeds = [p for p in mine if p["doc_type"] == "deed"]
    titles = [p for p in mine if p["doc_type"] in TITLE_TYPES]
    valid_surveys = [p for p in surveys
                     if polygon_is_valid([tuple(c) for c in
                                          p["coordinates"]])]

    if not surveys:
        flag("missing_survey", "No survey in the bundle. Without boundary "
                    "coordinates nobody can say which ground is being sold.")
    elif not any(p["coordinates"] for p in surveys):
        flag("missing_survey", "Survey has no readable boundary coordinates, so "
                    "the lot cannot be drawn or compared.")
    elif not valid_surveys:
        flag("missing_survey", "Survey coordinates do not draw a real lot: "
                    "the boundary markers are in a line, repeat, or cross over "
                    "themselves, so the ground cannot be compared.")
    elif len(valid_surveys) < len([p for p in surveys if p["coordinates"]]):
        flag("missing_survey", "One survey in the bundle has boundary "
                    "coordinates that do not draw a real lot. Every "
                    "survey in the file has to describe real ground.")
    if not deeds:
        flag("missing_deed", "No deed in the bundle.")
    if not titles:
        flag("missing_title", "No title paper at all: no title policy, title "
                    "commitment, county record or ownership certificate.")
    # Co-owned land is decided by the title paper, not by a stray consent.
    # Two named holders ("Bob & Sue Johnson"), husband-and-wife and
    # tenancy-by-the-entirety count too: one spouse selling alone with
    # no consent stamped PAPERS IN ORDER before this.
    holder_persons = []
    for title in titles:
        holder_persons += _holder_persons(title.get("title_holder"))
    is_co_owned = len(holder_persons) >= 2
    for title in titles:
        kind = (title.get("title_kind") or "").lower()
        owners = normalize_name(title.get("co_owner_name"))
        if any(term in kind for term in (
                "co-owned", "co owned", "heirs", "joint tenant",
                "tenants in common", "community property",
                "tenancy in common", "husband and wife", "entirety",
                "married couple", "spouses", "joint ownership",
                "multiple owners")) or \
                (owners and owners not in ("none", "no", "na", "n a")):
            is_co_owned = True
    # A deed signed by every named holder needs no separate consent.
    deed_covers_all = bool(holder_persons) and any(
        all(names_chain(person, deed.get("seller"))
            for person in holder_persons)
        for deed in deeds if deed.get("seller"))
    if is_co_owned and not deed_covers_all:
        consents = [p for p in mine if p["doc_type"] == "co_owner_consent"]
        best = max((len(_split_signatories("; ".join(
            p.get("signatories") or []))) for p in consents), default=0)
        if not consents:
            flag("missing_co_owner_consent", "This is co-owned land but there is no written "
                        "co-owner consent. One co-owner cannot sell the "
                        "whole lot alone.")
        elif best < 2:
            flag("missing_co_owner_consent", "Co-owner consent carries fewer than two "
                        "different signatories. At least two co-owners "
                        "should sign.")

    # Name chain: every deed seller against every title holder.
    for deed in deeds:
        for title in titles:
            holder, seller = title.get("title_holder"), deed.get("seller")
            if holder and seller and names_chain(holder, seller) is False:
                flag("name_chain_break", f"Names do not chain: title is held by {holder}, but "
                            f"the deed seller is {seller}. Ask for the paper that "
                            f"connects them before any money moves.")
            if deed.get("doc_date") and title.get("doc_date") and \
                    deed["doc_date"] < title["doc_date"]:
                flag("deed_before_title", f"Deed is dated {deed['doc_date']}, before the title "
                            f"paper dated {title['doc_date']}. Papers out of "
                            f"order usually means papers made up later.")

    # Claimed size vs the ground each survey actually describes.
    for survey in valid_surveys:
        computed = polygon_area([tuple(c) for c in survey["coordinates"]])
        claimed_raw = survey.get("claimed_area_sqft") or \
            summary["claimed_area_sqft"]
        if claimed_raw:
            try:
                claimed = float(claimed_raw)
            except (TypeError, ValueError):
                claimed = 0
            if claimed and math.isfinite(claimed) and \
                    abs(claimed - computed) / claimed > 0.10:
                flag("area_mismatch", f"Size does not match the survey: papers claim "
                            f"{claimed:,.0f} sq ft, the boundary coordinates draw "
                            f"{computed:,.0f} sq ft.")

    # Archive checks: every other plot file ever checked is compared,
    # survey against survey, not just the first paper of each.
    others = group_plots([p for p in all_papers if p["plot_id"] != plot_id])
    overlaps = []
    cross_place_warned = False
    my_title_nos = {normalize_name(t["title_no"]) for t in titles
                    if t.get("title_no")}
    for other_id, other_papers in sorted(others.items()):
        other = plot_summary(other_id, other_papers)
        best = None
        for survey in valid_surveys:
            mine_pts = [tuple(c) for c in survey["coordinates"]]
            own = polygon_area(mine_pts)
            for other_survey in other_papers:
                if other_survey["doc_type"] != "survey_plan" or \
                        not polygon_is_valid(
                            [tuple(c) for c in
                             other_survey["coordinates"]]):
                    continue
                shared = overlap_area(
                    mine_pts,
                    [tuple(c) for c in other_survey["coordinates"]])
                if shared > 0.5 and own and \
                        (best is None or shared / own > best[0] / best[1]):
                    best = (shared, own)
        if best:
            shared, own = best
            pct_exact = 100 * shared / own
            pct = round(pct_exact) if pct_exact >= 1 else \
                round(pct_exact, 1)
            if pct_exact >= 1 and _different_place(
                    summary["location"], other["location"]):
                # Two local survey grids in different cities both start
                # near (0,0). That is not a double sale; say so plainly
                # instead of stamping DO NOT PAY on a clean lot.
                note = (f"Survey coordinates overlap {other_id} "
                        f"({other['location']}), but this lot is at "
                        f"{summary['location']}. Local survey grids "
                        f"start at different origins, so that overlap "
                        f"was not counted. If both lots are really in "
                        f"the same place, fix the location or use "
                        f"coordinates on one shared grid.")
                if not cross_place_warned:
                    warn.append(note)
                    cross_place_warned = True
                best = None
            else:
                overlaps.append({"plot_id": other_id,
                                 "location": other["location"],
                                 "overlap_sqft": round(shared, 1),
                                 "overlap_pct_of_this_plot": pct})
            if best and pct_exact >= 1:
                flag(
                    "archive_overlap",
                    f"This lot sits on ground already in your archive: "
                    f"{shared:,.0f} sq ft ({pct}% of this lot) overlaps "
                    f"{other_id}"
                    f"{' at ' + other['location'] if other['location'] else ''}. "
                    f"Same ground, second seller — that is a double sale "
                    f"until proven otherwise.")
        other_title_nos = {normalize_name(p["title_no"])
                           for p in other_papers
                           if p["doc_type"] in TITLE_TYPES
                           and p.get("title_no")}
        dup = my_title_nos & other_title_nos
        if dup:
            shown = next(t["title_no"] for t in titles
                         if normalize_name(t.get("title_no")) in dup)
            flag("duplicate_title_no", f"Title number {shown} already "
                        f"appears in your archive on {other_id}. One title "
                        f"cannot cover two different lots.")
    my_hashes = {p["source_sha256"] for p in mine}
    for p in _sorted_papers(all_papers):
        if p["plot_id"] != plot_id and p["source_sha256"] in my_hashes:
            flag("recycled_paper", f"One paper in this bundle is byte-for-byte the "
                        f"same file as a paper for {p['plot_id']} "
                        f"({p['source_name']}). Recycled papers, new lot name.")
            break

    for deed in deeds:
        seller_text = (deed.get("seller") or "").lower()
        role = next((r for r in ("executor", "executrix",
                                 "administrator", "personal representative",
                                 "trustee", "manager", "managing member",
                                 "officer", "president",
                                 "attorney-in-fact", "power of attorney",
                                 "guardian") if r in seller_text), None)
        if role:
            warn.append(
                f"Deed is signed by "
                f"{'an' if role[0] in 'aeiou' else 'a'} {role}. "
                f"Ask for the paper that "
                f"gives them authority to sell (probate letters, LLC "
                f"authority, trust or power-of-attorney paper) and "
                f"have your title professional check it.")
            break
    if "seller_id" not in types:
        warn.append("No seller ID in the bundle. See the original and "
                    "match the name to the deed yourself.")
    else:
        id_names = [p["seller"] for p in mine
                    if p["doc_type"] == "seller_id" and p.get("seller")]
        deed_sellers = [d["seller"] for d in deeds if d.get("seller")]
        if id_names and deed_sellers and not any(
                names_chain(i, d) for i in id_names for d in deed_sellers):
            warn.append("Seller ID name does not match the deed seller. "
                        "Match the original ID to the deed yourself "
                        "before paying.")
    if "purchase_receipt" not in types:
        warn.append("No purchase receipt yet — normal before payment, but "
                    "do not pay without one being issued.")
    if surveys and not any(p.get("surveyor_license") for p in surveys):
        warn.append("Survey names no licensed surveyor number. "
                    "Your own surveyor should verify this lot anyway.")
    elif surveys and not any(re.search(r"\d", p.get("surveyor_license") or "")
                             for p in surveys):
        warn.append("Surveyor license on the survey carries no number. "
                    "Your own surveyor should verify this lot anyway.")
    if not summary["price_usd"]:
        warn.append("No price on the papers. Get the full price, including "
                    "closing costs and fees, in writing.")

    if hard:
        stamp = "DO NOT PAY"
    elif warn:
        stamp = "CHECK FIRST"
    else:
        stamp = "PAPERS IN ORDER"
    fingerprint = papers_fingerprint(all_papers)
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
            "papers_fingerprint": fingerprint,
            "verdict_fingerprint": sha256_hex(json.dumps({
                "plot_id": plot_id, "stamp": stamp, "hard_flags": hard,
                "warnings": warn, "overlaps": overlaps,
                "papers_fingerprint": fingerprint,
            }, sort_keys=True, ensure_ascii=False).encode()),
        },
        "next_step": ("Do not transfer anything. Put these flags to the "
                      "seller and your title professional first." if hard else
                      "Papers agree with each other and your archive. Now "
                      "the part no agent can do: county records search, "
                      "your own surveyor verifying the boundary markers, and a "
                      "title professional before payment."),
        "papers": [{k: p.get(k) for k in
                    ("id", "doc_type", "source_name", "source_sha256",
                     "source_origin", "box_file_id", "doc_date")}
                   for p in mine],
    }


# --------------------------------------------------------------------------
# Last Price market module (adapted from the shared haggle engine,
# trimmed to the land sale and embedded here so
# this repo stays self-contained). Deterministic, no network, no model.
#
# The floor rule lives in code, not in a prompt: Ms. Last Price has a
# secret floor for the seeded plot and every price the engine sets passes
# through _guard_last_price(), so no argument, offer or plea — however
# good — can take the price below it. The floor value is server-side
# only: it is never stored in state and never included in any view,
# verdict, packet or evidence payload sent to the client.
#
# Input honesty: this build takes typed arguments, labelled in the UI as
# a demo fallback. Voice haggling runs through the Deepgram connector
# when it is live; until then nothing here claims to be voice.
# --------------------------------------------------------------------------

LAST_PRICE_PLOT_ID = "AUSTIN-12"
LAST_PRICE_ASKING = 380_000  # seeded deed price for AUSTIN-12
_LAST_PRICE_FLOOR = 318_000  # server-side only, never sent to client
LAST_PRICE_INPUT_MODE = "typed demo fallback"
LAST_PRICE_VOICE_NOTE = ("Voice haggling runs through the Deepgram "
                         "connector when it is live; until then the "
                         "typed box is the labelled demo fallback.")

# category -> (points, patterns, the seller's acknowledgement)
_LAST_PRICE_ARGUMENTS = [
    ("papers_risk", 28,
     [r"overlap", r"double sale", r"co-?owner consent", r"no consent",
      r"name.{0,20}chain", r"title holder", r"survey", r"\bpapers?\b",
      r"\bdeed\b", r"county records", r"title", r"risk",
      r"\bpapeles\b", r"riesgo"],
     "you have checked the papers carefully"),
    ("competitor", 22,
     [r"other (lot|plot)", r"another (lot|plot|seller|land)",
      r"cheaper (elsewhere|there)", r"next (lot|street)",
      r"market price", r"competitor", r"comparable", r"\bcomps?\b",
      r"appraisal (came in )?low", r"appraised (at|for) less",
      r"otro lote", r"mas barato"],
     "you have compared other lots"),
    ("cash_ready", 20,
     [r"cash (is )?ready", r"pay (today|now)", r"wire today",
      r"money (is )?ready", r"full payment", r"funds (are )?ready",
      r"pre-?approved", r"close (on )?(friday|monday|this week|fast|quick)",
      r"quick close", r"dinero listo", r"pagar hoy",
      r"tengo el dinero"],
     "your funds are ready"),
    ("regular", 18,
     [r"regular customer", r"\bregular\b", r"loyal", r"referral",
      r"bought .{0,20}before", r"repeat buyer", r"your customer"],
     "you are a repeat buyer"),
    ("bulk", 15,
     [r"two (lots|plots)", r"buy (two|three|\d+)", r"another buyer",
      r"bring .{0,20}buyer", r"\bbulk\b"],
     "you may bring more business"),
    ("pity", 12,
     [r"student", r"tight budget", r"\bbroke\b", r"please",
      r"fixed income", r"retired", r"pension", r"all my savings",
      r"first-time buyer", r"wiggle room", r"any flexibility",
      r"meet (us|me) at", r"come down", r"best (you can|price)",
      r"children|kids", r"help me", r"first (lot|home|land)"],
     "you asked politely"),
    ("quality", 12,
     [r"poor road|bad road|no road access", r"no (water|utilities|sewer)",
      r"flood", r"too far", r"no fence", r"undeveloped",
      r"no development", r"closing costs", r"property taxes",
      r"\bhoa\b", r"interest rates?", r"inspection (found|showed)"],
     "you are right about the lot"),
    ("complaint", 5,
     [r"too expensive", r"price (is )?(high|too much)",
      r"costs? too much", r"too much", r"muy caro", r"way over"],
     "the price is a stretch for you"),
]

_LAST_PRICE_GREETING = [r"\bhello\b", r"\bhi\b", r"\bhola\b",
                        r"ms\.? last price",
                        r"good (morning|afternoon|evening)"]
_LAST_PRICE_WALK_AWAY = [r"i (will|am going to) (go|leave|walk away)",
                         r"forget it", r"i'?ll walk", r"walk away",
                         r"last chance", r"or i (go|leave)"]
_LAST_PRICE_RUDE = [r"\bstupid\b", r"\bthief\b", r"\bfool\b",
                    r"shut up", r"\bscammer\b", r"\bidiot\b"]
_LAST_PRICE_DEAL = [r"\bdeal\b", r"agreed|i agree", r"i'?ll (buy|take) it",
                    r"\bsold\b", r"i accept"]
_LAST_PRICE_NO_DEAL = [r"\bno deal\b", r"not (a |the )?deal",
                       r"don'?t agree", r"do not agree",
                       r"not agreed", r"never (agree|deal)",
                       r"not sold", r"do not accept"]


def _guard_last_price(current, proposed):
    """The code-guarded floor. The ONLY way a haggle price is ever set:
    a haggle can hold or drop the price, never raise it, and never —
    for any argument, offer, threat or plea — go below Ms. Last Price's floor."""
    return max(_LAST_PRICE_FLOOR, min(current, int(proposed)))


def _usd(amount):
    return f"${int(amount):,}"


def new_last_price_state():
    """Fresh haggle for the seeded plot. No floor in here: state is
    persisted and views are built from it, so the floor stays a
    server-side constant only."""
    return {
        "plot_id": LAST_PRICE_PLOT_ID,
        "asking_price": LAST_PRICE_ASKING,
        "current_price": LAST_PRICE_ASKING,
        "agreed_price": None,
        "status": "haggling",  # haggling | deal | closed
        "round": 0,
        "patience": 100,
        "used_categories": {},
        "reply": (f"Hello, I am Ms. Last Price. The {LAST_PRICE_PLOT_ID} "
                  f"lot is listed at {_usd(LAST_PRICE_ASKING)}. Make "
                  f"your case and the price may drop. But even if we "
                  f"agree on price, check the papers stamp before "
                  f"you pay anyone."),
        "history": [],
    }


def last_price_view(state):
    """Client-safe copy of the haggle. Deliberately no floor field and
    no floor value; the client only ever sees asking/current/agreed."""
    return {
        "module": "Last Price market module",
        "present": True,
        "seller_name": "Ms. Last Price",
        "plot_id": state["plot_id"],
        "asking_price": state["asking_price"],
        "current_price": state["current_price"],
        "agreed_price": state["agreed_price"],
        "status": state["status"],
        "round": state["round"],
        "patience": state["patience"],
        "saved_vs_asking": (state["asking_price"] - state["agreed_price"]
                            if state["agreed_price"] else 0),
        "reply": state["reply"],
        "history": [dict(h) for h in state["history"][-20:]],
        "input_mode": LAST_PRICE_INPUT_MODE,
        "voice_note": LAST_PRICE_VOICE_NOTE,
    }


def _lp_hits(patterns, text):
    folded = "".join(c for c in unicodedata.normalize("NFKD", text)
                     if not unicodedata.combining(c))
    return any(re.search(p, folded) for p in patterns)


def extract_land_offer(text):
    """A dollar amount the buyer named: '$300,000', '300k',
    '300 thousand', 'three hundred thousand dollars', '300000'.
    Returns None when no plausible land offer is named."""
    t = (text or "").lower()
    m = re.search(r"(\d+(?:\.\d+)?)\s*(million|thousand|k)\b", t)
    if m:
        factor = 1_000_000 if m.group(2) == "million" else 1_000
        return int(float(m.group(1)) * factor)
    ones = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
            "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
            "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
            "fifteen": 15, "sixteen": 16, "seventeen": 17,
            "eighteen": 18, "nineteen": 19}
    tens = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
            "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
    m = re.search(
        r"\b(" + "|".join(ones) + r")\s+hundred"
        r"(?:\s+(?:and\s+)?(" + "|".join(tens) + r")"
        r"(?:[-\s](" + "|".join(ones) + r"))?)?"
        r"\s+(thousand|million)\b", t)
    if m:
        value = ones[m.group(1)] * 100
        if m.group(2):
            value += tens[m.group(2)]
        if m.group(3):
            value += ones[m.group(3)]
        return value * (1_000_000 if m.group(4) == "million" else 1_000)
    m = re.search(r"(?:\$|usd\s*)?(\d{1,3}(?:,\d{3})+|\d{5,9})\b", t)
    if m:
        try:
            return int(m.group(1).replace(",", ""))
        except ValueError:
            return None
    # Normal shorthand on a six-figure lot: "can you do 340?",
    # "335?", "my max is 350". Three digits means thousands here.
    m = re.search(r"\b(?:do|take|offer|budget|max|at)\s*\$?\s*"
                  r"(\d{3})\b", t) or \
        re.search(r"\$(\d{3})\b(?!\d|,)", t) or \
        re.search(r"\b(\d{3})\s*\?\s*$", t.strip())
    if m:
        return int(m.group(1)) * 1000
    return None


def _score_land_argument(text, state):
    """(score, reasons, categories); repeats earn diminishing returns."""
    t = text.lower()
    score, reasons, cats = 0, [], []
    if _lp_hits(_LAST_PRICE_GREETING, t):
        score += 5
        reasons.append("respectful greeting (+5)")
        cats.append("greeting")
    for cat, points, patterns, _ack in _LAST_PRICE_ARGUMENTS:
        if _lp_hits(patterns, t):
            used = state["used_categories"].get(cat, 0)
            pts = points if used == 0 else (points // 2 if used == 1 else 0)
            score += pts
            cats.append(cat)
            reasons.append(f"{cat} argument (+{pts})"
                           + (" — already raised" if used else ""))
    return score, reasons, cats


def _round500(n):
    return int(round(n / 500.0) * 500)


def _lp_result(state, ok, reply, previous, drop, score, reasons, text=""):
    return {
        "ok": ok,
        "transcript": text,
        "reply": reply,
        "previous_price": previous,
        "price": state["current_price"],
        "current_price": state["current_price"],
        "asking_price": state["asking_price"],
        "agreed_price": state["agreed_price"],
        "drop": drop,
        "score": score,
        "reasons": reasons,
        "patience": state["patience"],
        "round": state["round"],
        "status": state["status"],
        "plot_id": state["plot_id"],
        "last_price": last_price_view(state),
    }


def _close_last_price_deal(state, previous, text):
    state["status"] = "deal"
    state["agreed_price"] = state["current_price"]
    saved = state["asking_price"] - state["agreed_price"]
    reply = (f"Deal. Agreed price is {_usd(state['agreed_price'])} for "
             f"{state['plot_id']}"
             + (f", saving you {_usd(saved)} from asking" if saved else "")
             + ". That price is locked. But do not pay yet: an agreed "
               "price is not clean papers. Check the stamp beside "
               "this price first.")
    state["reply"] = reply
    state["history"].append({"round": state["round"], "said": text,
                              "reply": reply,
                              "price": state["current_price"], "drop": 0})
    state["history"] = state["history"][-50:]
    return _lp_result(state, True, reply, previous, 0, 0,
                      ["deal accepted"], text)


def haggle_last_price(state, text):
    """Mutate the haggle state one typed round. Returns a JSON-ready
    result; the floor never appears in it."""
    text = str(text or "").strip()[:MAX_HAGGLE_TEXT]
    if not text:
        return {"ok": False, "error": "Say something first.",
                "status": state["status"],
                "last_price": last_price_view(state)}
    if state["status"] != "haggling":
        return {"ok": False,
                "error": ("This haggle is finished. The agreed price is "
                          "locked." if state["status"] == "deal" else
                          "The seller has closed this haggle. Start again."),
                "status": state["status"],
                "agreed_price": state["agreed_price"],
                "last_price": last_price_view(state)}

    t = text.lower()
    previous = state["current_price"]
    state["round"] += 1

    if _lp_hits(_LAST_PRICE_DEAL, t) and state["round"] > 1 and \
            not _lp_hits(_LAST_PRICE_NO_DEAL, t) and \
            not _lp_hits(_LAST_PRICE_RUDE, t):
        return _close_last_price_deal(state, previous, text)

    rude = _lp_hits(_LAST_PRICE_RUDE, t)
    walk = _lp_hits(_LAST_PRICE_WALK_AWAY, t)
    score, reasons, cats = _score_land_argument(text, state)
    offer = extract_land_offer(t)

    patience_delta = -8
    if "greeting" in cats:
        patience_delta += 5
    if rude:
        patience_delta -= 30
        score = 0
        reasons = ["rude talk — no drop"]
    if walk:
        patience_delta -= 18
        score += 15
        reasons.append("walk-away threat (+15, but patience drops fast)")

    margin = state["current_price"] - _LAST_PRICE_FLOOR
    if rude or score < 8 or margin <= 0:
        drop = 0
    elif score >= 35:
        drop = _round500(margin * 0.55)
    elif score >= 25:
        drop = _round500(margin * 0.40)
    elif score >= 15:
        drop = _round500(margin * 0.25)
    else:
        drop = _round500(margin * 0.12)

    if offer is not None and not rude:
        if offer < _LAST_PRICE_FLOOR * 0.7:
            patience_delta -= 15
            drop = 0
            reasons.append(f"offer of {_usd(offer)} is an insult — no drop")
        elif offer < state["current_price"]:
            target = max(_LAST_PRICE_FLOOR, offer)
            meet = _round500((state["current_price"] - target) * 0.7)
            drop = max(drop, meet)
            reasons.append(f"you named {_usd(offer)} — she meets "
                           f"you part-way")

    # A real drop that lands within $2,500 of the floor snaps to it:
    # that is Ms. Last Price's last price, not another round of small change.
    if drop > 0 and 0 < margin - drop <= 2_500:
        drop = margin
    state["current_price"] = _guard_last_price(
        state["current_price"], state["current_price"] - drop)
    actual_drop = previous - state["current_price"]
    state["patience"] = max(0, min(100, state["patience"] + patience_delta))
    for c in cats:
        if c != "greeting":
            state["used_categories"][c] = \
                state["used_categories"].get(c, 0) + 1

    if state["patience"] <= 0:
        state["status"] = "closed"
        reply = ("That is enough. This haggle is closed, with no "
                 "agreed price. Start again and make a fair case, "
                 "and still check the papers before any payment.")
    elif rude:
        reply = (f"Please keep it civil. The price is still "
                 f"{_usd(state['current_price'])}. Make a fair case "
                 f"and I will listen.")
    elif actual_drop == 0 and score >= 8 and \
            state["current_price"] <= _LAST_PRICE_FLOOR:
        reply = ("That is a fair case, but I cannot go lower than "
                 "the price shown. Press DEAL to lock it, then check "
                 "the papers stamp before you pay.")
    elif actual_drop > 0:
        acks = [ack for cat, _, _, ack in _LAST_PRICE_ARGUMENTS
                if cat in cats]
        lead = "Fair point: " + "; ".join(acks[:2]) + ". " if acks \
            else "That is a fair case. "
        reply = (f"{lead}I will drop the price from "
                 f"{_usd(previous)} to {_usd(state['current_price'])}. "
                 f"Press DEAL to lock it, or keep haggling.")
    else:
        reply = (f"That does not move me. The price is still "
                 f"{_usd(state['current_price'])}. Tell me why it "
                 f"should drop: is there a papers risk, a cheaper "
                 f"lot nearby, or are your funds ready?")

    state["reply"] = reply
    state["history"].append({"round": state["round"], "said": text,
                              "reply": reply,
                              "price": state["current_price"],
                              "drop": actual_drop, "score": score})
    state["history"] = state["history"][-50:]
    return _lp_result(state, True, reply, previous, actual_drop, score,
                      reasons, text)


def accept_last_price_deal(state):
    """DEAL button: lock the current price as the agreed price.
    Idempotent once locked, so a double tap cannot change the price."""
    if state["status"] == "deal":
        result = _lp_result(state, True, state["reply"],
                            state["current_price"], 0, 0,
                            ["deal already locked"], "(pressed DEAL)")
        result["already_locked"] = True
        return result
    if state["status"] != "haggling":
        return {"ok": False,
                "error": "The seller has closed this haggle. Start again "
                         "before pressing DEAL.",
                "status": state["status"],
                "agreed_price": state["agreed_price"],
                "last_price": last_price_view(state)}
    state["round"] += 1
    return _close_last_price_deal(state, state["current_price"],
                                  "(pressed DEAL)")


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
            "limit": "1000"})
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
        # Box uploads go to the upload host, which the Sprites gateway
        # routes as upload/files/content (verified live 2026-12-31:
        # 201); list/download stay on 2.0/... . Attributes part first.
        _, resp_body = self.request(
            "POST", "upload/files/content", data=body,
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
# and no co-owner consent for co-owned land.
SEED_PAPERS = [
    ("austin-block-c-lot-7-survey.txt",
     "Document: Land Survey\n"
     "Lot: AUSTIN-C7\n"
     "Location: Zilker, Block C Lot 7, Austin, Texas\n"
     "Surveyor: J. Alvarez\n"
     "Surveyor License: TX-1184\n"
     "Coordinates: (0,0) (100,0) (100,65) (0,65)\n"
     "Area: 6,500 sq ft\n"
     "Date: 2025-03-11\n"),
    ("austin-block-c-lot-7-title-policy.txt",
     "Document: Title Policy\n"
     "Lot: AUSTIN-C7\n"
     "Location: Zilker, Block C Lot 7, Austin, Texas\n"
     "Title Holder: Miller Family\n"
     "Title No: TRAVIS-2019-4417\n"
     "Ownership: co-owned\n"
     "Co-owners: Miller\n"
     "Date: 2019-06-02\n"),
    ("austin-block-c-lot-7-deed.txt",
     "Document: Warranty Deed\n"
     "Lot: AUSTIN-C7\n"
     "Seller: Miller Family\n"
     "Buyer: Sarah Chen\n"
     "Price: $450,000\n"
     "Date: 2025-04-01\n"),
    ("austin-block-c-lot-7-co-owner-consent.txt",
     "Document: Co-Owner Consent\n"
     "Lot: AUSTIN-C7\n"
     "Co-owners: Miller\n"
     "Signatories: Mr S. Miller; Mrs R. Miller; Mr K. Miller\n"
     "Date: 2025-03-28\n"),
    ("austin-block-c-lot-7-seller-id.txt",
     "Document: Seller ID\n"
     "Lot: AUSTIN-C7\n"
     "Seller: Miller Family\n"
     "Date: 2025-03-28\n"),
    ("austin-block-c-lot-7-receipt.txt",
     "Document: Purchase Receipt\n"
     "Lot: AUSTIN-C7\n"
     "Seller: Miller Family\n"
     "Buyer: Sarah Chen\n"
     "Amount: $450,000\n"
     "Date: 2025-04-01\n"),
    # The new seller. Different plot name, mostly the same ground.
    ("austin-lot-12-survey.txt",
     "Document: Land Survey\n"
     "Lot: AUSTIN-12\n"
     "Location: Mueller, Lot 12, Austin, Texas\n"
     "Surveyor: R. Nguyen\n"
     "Coordinates: (40,0) (140,0) (140,65) (40,65)\n"
     "Area: 6,500 sq ft\n"
     "Date: 2026-12-18\n"),
    ("austin-lot-12-title-policy.txt",
     "Document: Title Policy\n"
     "Lot: AUSTIN-12\n"
     "Location: Mueller, Lot 12, Austin, Texas\n"
     "Title Holder: Miller Family\n"
     "Title No: TRAVIS-2021-9020\n"
     "Ownership: co-owned\n"
     "Co-owners: Miller\n"
     "Date: 2021-09-14\n"),
    ("austin-lot-12-deed.txt",
     "Document: Warranty Deed\n"
     "Lot: AUSTIN-12\n"
     "Seller: Daniel Brooks\n"
     "Buyer: To Be Completed\n"
     "Price: $380,000\n"
     "Date: 2026-12-20\n"),
]


class Store:
    def __init__(self, config):
        self.config = config
        self.lock = threading.Lock()
        self.state = {"papers": [], "reports": {}, "last_box_call": None,
                      "seeded": False,
                      "last_price": new_last_price_state()}
        self._load()
        self._sanitize()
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

    def _sanitize(self):
        """A corrupt or hand-edited state file must never wedge the
        app: keep only well-formed papers/reports/haggle fields."""
        papers = []
        for paper in self.state.get("papers") or []:
            if not isinstance(paper, dict) or \
                    not paper.get("plot_id") or \
                    paper.get("doc_type") not in DOC_TYPES:
                continue
            paper = dict(paper)
            paper["plot_id"] = normalize_plot_id(paper["plot_id"])
            coords = []
            for c in paper.get("coordinates") or []:
                if isinstance(c, (list, tuple)) and len(c) == 2 and \
                        all(isinstance(n, (int, float)) and
                            not isinstance(n, bool) and
                            math.isfinite(n) for n in c):
                    coords.append([float(c[0]), float(c[1])])
            paper["coordinates"] = coords[:MAX_COORDS]
            if not isinstance(paper.get("signatories"), list):
                paper["signatories"] = []
            paper["signatories"] = [str(x) for x in
                                    paper["signatories"]][:20]
            for key in ("location", "seller", "buyer", "title_holder",
                        "title_no", "title_kind", "co_owner_name",
                        "surveyor", "surveyor_license", "claimed_area_sqft",
                        "price_usd", "doc_date", "source_name",
                        "source_sha256", "source_origin", "box_file_id",
                        "added_at", "id"):
                if paper.get(key) is not None and \
                        not isinstance(paper[key], str):
                    paper[key] = str(paper[key])
            paper.setdefault("id", "pap-" + sha256_hex(json.dumps(
                paper, sort_keys=True, default=str).encode())[:12])
            paper.setdefault("source_name", "paper")
            paper.setdefault("source_sha256", sha256_hex(
                paper["id"].encode()))
            paper.setdefault("source_origin", "upload")
            papers.append(paper)
        self.state["papers"] = papers[:MAX_PAPERS]
        reports = self.state.get("reports")
        self.state["reports"] = {
            k: v for k, v in reports.items()
            if isinstance(v, dict) and isinstance(v.get("verdict"), dict)
        } if isinstance(reports, dict) else {}
        if not isinstance(self.state.get("last_box_call"), (dict, type(None))):
            self.state["last_box_call"] = None
        saved = self.state.get("last_price")
        merged = new_last_price_state()
        if isinstance(saved, dict):
            merged.update({k: v for k, v in saved.items()
                           if k in merged})
        for key in ("asking_price", "current_price", "round", "patience"):
            if not isinstance(merged.get(key), (int, float)) or \
                    isinstance(merged.get(key), bool):
                merged[key] = new_last_price_state()[key]
        if merged.get("agreed_price") is not None and \
                not isinstance(merged["agreed_price"], (int, float)):
            merged["agreed_price"] = None
        if merged.get("status") not in ("haggling", "deal", "closed"):
            merged["status"] = "haggling"
            merged["agreed_price"] = None
        if not isinstance(merged.get("history"), list):
            merged["history"] = []
        merged["history"] = [h for h in merged["history"]
                             if isinstance(h, dict)][-50:]
        if not isinstance(merged.get("used_categories"), dict):
            merged["used_categories"] = {}
        if not isinstance(merged.get("reply"), str):
            merged["reply"] = new_last_price_state()["reply"]
        merged["plot_id"] = LAST_PRICE_PLOT_ID
        merged["asking_price"] = LAST_PRICE_ASKING
        merged["current_price"] = _guard_last_price(
            LAST_PRICE_ASKING, int(merged["current_price"]))
        if merged["agreed_price"] is not None:
            merged["agreed_price"] = _guard_last_price(
                LAST_PRICE_ASKING, int(merged["agreed_price"]))
        self.state["last_price"] = merged

    def save(self):
        path = self.config.state_path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, path)

    def ingest(self, filename, data: bytes, origin, box_file_id=None):
        filename = str(filename or "paper.txt")[:200]
        fields_list = extract_papers(filename, data)
        file_digest = sha256_hex(data)
        created, out = 0, []
        with self.lock:
            for fields in fields_list:
                if len(self.state["papers"]) >= MAX_PAPERS:
                    break
                digest = fields.pop("_paper_sha256", file_digest)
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
                    "source_file_sha256": file_digest,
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

    def reset_demo(self):
        """Seeded-demo reset: back to the fictional archive, fresh
        haggle, no leftover reports. Never available in live mode."""
        with self.lock:
            self.state = {"papers": [], "reports": {},
                          "last_box_call": None, "seeded": False,
                          "last_price": new_last_price_state()}
            self.save()
        self.seed()
        return self.plots()

    def record_box_call(self, last_call):
        with self.lock:
            self.state["last_box_call"] = last_call
            self.save()

    # -- Last Price market module: haggle state persists in state.json
    # alongside the papers, so an agreed price survives sleeps. The
    # floor is a server-side constant and is never persisted or sent.

    def last_price_view(self):
        return last_price_view(self.state["last_price"])

    def haggle(self, text):
        with self.lock:
            result = haggle_last_price(self.state["last_price"], text)
            if result.get("ok"):
                self.save()
            return result

    def haggle_deal(self):
        with self.lock:
            result = accept_last_price_deal(self.state["last_price"])
            if result.get("ok"):
                self.save()
            return result

    def haggle_reset(self):
        with self.lock:
            self.state["last_price"] = new_last_price_state()
            self.save()
            return self.last_price_view()

    def verdict(self, plot_id):
        plot_id = normalize_plot_id(plot_id, fallback="")
        papers = list(self.state["papers"])
        if plot_id not in group_plots(papers):
            return None
        verdict = check_plot(plot_id, papers, papers,
                             mode=self.config.mode)
        # Price vs papers, side by side: the Last Price state rides on
        # every verdict, and the agreed price is attached only to the
        # plot it was haggled for. It never changes the stamp.
        view = self.last_price_view()
        verdict["last_price"] = view
        if view["plot_id"] == plot_id:
            verdict["agreed_price"] = view["agreed_price"]
            verdict["asking_price"] = view["asking_price"]
            if view["agreed_price"]:
                verdict["price_vs_papers"] = (
                    f"Agreed price {_usd(view['agreed_price'])} locked "
                    f"with Ms. Last Price (asking "
                    f"{_usd(view['asking_price'])}), but the papers "
                    f"stamp {verdict['stamp']}. A good price does not "
                    f"fix bad papers — do not pay on price alone.")
            else:
                verdict["price_vs_papers"] = (
                    f"Asking {_usd(view['asking_price'])}; no agreed "
                    f"Last Price locked yet. Whatever price you agree, "
                    f"the papers stamp {verdict['stamp']} decides "
                    f"whether money moves.")
        else:
            verdict["agreed_price"] = None
            verdict["asking_price"] = None
            verdict["price_vs_papers"] = None
        return verdict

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
        seller, delete a paper, or add a co-owner consent, and watch the
        stamp flip live. Returns before/after verdicts.
        """
        plot_id = normalize_plot_id(plot_id, fallback="")
        papers = list(self.state["papers"])
        if plot_id not in group_plots(papers):
            return None
        before = check_plot(plot_id, papers, papers, mode=self.config.mode)
        tampered = copy.deepcopy(papers)
        mine = [p for p in tampered if p["plot_id"] == plot_id]
        applied = []

        coords = changes.get("coordinates")
        action = changes.get("action")
        if action is not None and action not in (
                "move_onto_archive", "move_clear"):
            raise ValueError(f"unknown tamper action {action!r}")
        if action in ("move_onto_archive", "move_clear") and not coords:
            survey = next((p for p in mine
                           if p["doc_type"] == "survey_plan"
                           and p["coordinates"]), None)
            if survey is None:
                raise ValueError("this lot has no survey coordinates "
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
                    raise ValueError("no other archive lot to move onto")
                target = _sorted_papers(others)[0]["coordinates"]
                dx = min(c[0] for c in target) - \
                    min(c[0] for c in survey["coordinates"])
                dy = min(c[1] for c in target) - \
                    min(c[1] for c in survey["coordinates"])
                coords = [[x + dx, y + dy]
                          for x, y in survey["coordinates"]]
        if coords is not None:
            if (not isinstance(coords, list) or
                    not 3 <= len(coords) <= MAX_COORDS or
                    any(not isinstance(c, (list, tuple)) or len(c) != 2 or
                        not all(isinstance(n, (int, float)) and
                                not isinstance(n, bool) and
                                math.isfinite(n) and abs(n) <= 1e8
                                for n in c) for c in coords)):
                raise ValueError("coordinates must be 3 to 200 [x, y] "
                                 "finite number pairs")
            survey = next((p for p in mine
                           if p["doc_type"] == "survey_plan"), None)
            if survey is None:
                raise ValueError("this lot has no survey to tamper")
            survey["coordinates"] = [[float(x), float(y)]
                                     for x, y in coords]
            applied.append("survey coordinates replaced with "
                           + " ".join(f"({x:g},{y:g})"
                                      for x, y in survey["coordinates"]))

        seller = changes.get("seller")
        if seller is not None and not isinstance(seller, str):
            raise ValueError("seller must be a name")
        seller = (seller or "").strip()[:200]
        if seller:
            deed = next((p for p in mine
                         if p["doc_type"] == "deed"), None)
            if deed is None:
                raise ValueError("this lot has no deed to tamper")
            applied.append(f"deed seller changed from "
                           f"{deed.get('seller') or 'unnamed'} to {seller}")
            deed["seller"] = seller

        remove = changes.get("remove_doc_type")
        if remove:
            if remove not in DOC_TYPES:
                raise ValueError(f"unknown doc_type {remove!r}")
            kept = [p for p in tampered
                    if not (p["plot_id"] == plot_id
                            and p["doc_type"] == remove)]
            if len(kept) == len(tampered):
                raise ValueError(f"this lot has no {remove} paper")
            tampered = kept
            applied.append(f"{remove.replace('_', ' ')} paper deleted")

        if changes.get("add_co_owner_consent") is True:
            template = {k: None for k in (
                "location", "seller", "buyer", "title_holder", "title_no",
                "title_kind", "co_owner_name", "surveyor", "surveyor_license",
                "claimed_area_sqft", "price_usd", "doc_date")}
            template.update({
                "id": "pap-tamper-consent", "doc_type": "co_owner_consent",
                "plot_id": plot_id,
                "co_owner_name": before["plot"].get("co_owner_name"),
                "signatories": ["Tamper Signatory One",
                                "Tamper Signatory Two"],
                "coordinates": [], "source_name": "tamper-consent.txt",
                "source_sha256": sha256_hex(
                    f"tamper-consent|{plot_id}".encode()),
                "source_size": 0, "source_origin": "tamper-demo",
                "box_file_id": None, "added_at": now_iso()})
            tampered.append(template)
            applied.append("co-owner consent paper added (2 signatories)")

        if not applied:
            raise ValueError("nothing to tamper: send coordinates, "
                             "action, seller, remove_doc_type or "
                             "add_co_owner_consent")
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
            # DO NOT PAY packet: agreed Last Price beside the verdict,
            # so whoever reads the packet sees price vs papers together.
            "agreed_price": verdict.get("agreed_price"),
            "asking_price": verdict.get("asking_price"),
            "price_vs_papers": verdict.get("price_vs_papers"),
            "last_price": verdict.get("last_price"),
            "verdict": verdict,
            "box_uploads": [],
        }
        canonical = json.dumps(report, sort_keys=True, ensure_ascii=False)
        report["report_sha256"] = sha256_hex(canonical.encode())
        with self.lock:
            self.state["reports"][report["report_id"]] = report
            while len(self.state["reports"]) > MAX_REPORTS:
                self.state["reports"].pop(
                    next(iter(self.state["reports"])))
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
    price = (f"${Decimal(plot['price_usd']):,.0f}"
             if plot.get("price_usd") else "not on papers")
    agreed = report.get("agreed_price", v.get("agreed_price"))
    price_vs_papers = report.get("price_vs_papers") or \
        v.get("price_vs_papers")
    agreed_block = ""
    if agreed:
        agreed_block = (
            f"<p><strong>Price vs papers:</strong> agreed price "
            f"{_esc(_usd(agreed))} locked with Ms. Last Price — "
            f"shown beside the stamp because an agreed price never "
            f"overrides it. {_esc(price_vs_papers or '')}</p>")
    elif price_vs_papers:
        agreed_block = (f"<p><strong>Price vs papers:</strong> "
                        f"{_esc(price_vs_papers)}</p>")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>No Pay Yet — {_esc(plot['plot_id'])}: {_esc(v['stamp'])}</title>
<meta name="description" content="Stamped land-papers verdict for {_esc(plot['plot_id'])}: {_esc(v['stamp'])}. Not verified against county records.">
<meta name="theme-color" content="#171310">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<meta property="og:title" content="No Pay Yet — {_esc(plot['plot_id'])}: {_esc(v['stamp'])}">
<meta property="og:description" content="Price vs papers, side by side. Nothing here is verified against county records.">
<meta property="og:image" content="/og.png">
<style>
 body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
 color:#221a10;max-width:780px;margin:0 auto;padding:24px 18px 48px;
 line-height:1.5;background:#e8dcbf}}
 h1{{font-size:26px;margin:0 0 4px}} h2{{font-size:18px;margin:30px 0 8px;
 border-bottom:2px solid #221a10;padding-bottom:4px}}
 .stamp{{display:inline-block;font-family:ui-monospace,monospace;font-weight:700;
 font-size:34px;letter-spacing:2px;padding:8px 18px;border:4.5px solid;outline:1.5px solid currentColor;outline-offset:-9px;
 border-radius:6px;transform:rotate(-2deg);margin:16px 0}}
 .bad{{color:#8f1a10;border-color:#8f1a10}} .warn{{color:#92580a;border-color:#92580a}}
 .ok{{color:#1e5c3a;border-color:#1e5c3a}}
 table{{width:100%;border-collapse:collapse;font-size:14px}}
 th,td{{text-align:left;padding:7px 8px;border-bottom:1.5px dotted #b3a077}}
 .hash{{font-family:ui-monospace,monospace;font-size:12px;word-break:break-all}}
 .note{{background:#f4ecd8;border:1.5px dashed #7a6a4c;padding:10px 14px}}
 button{{font:inherit;font-weight:600;padding:10px 18px;border-radius:12px;
 border:1.5px solid #221a10;background:#221a10;color:#f4ecd8;cursor:pointer;min-height:48px}}
 @media print{{button{{display:none}}}}
</style></head><body>
<h1>{_esc(plot['plot_id'])}{(' — ' + _esc(plot['location'])) if plot.get('location') else ''}</h1>
<p>Verdict {_esc(report['report_id'])} · {_esc(report['created_at'])} ·
seller {_esc(plot.get('seller') or 'not named')} · price {_esc(price)} ·
drawn size {_esc(plot.get('computed_area_sqft') or '—')} sq ft</p>
{seeded}
<div class="stamp {stamp_class}">{_esc(v['stamp'])}</div>
{agreed_block}
<p><strong>Next step:</strong> {_esc(v['next_step'])}</p>
<button onclick="window.print()">Print / save as PDF</button>
<p><a href="/verdict?plot={_esc(plot['plot_id'])}">Back to verdict</a> ·
<a href="/">Map</a> · <a href="/papers?plot={_esc(plot['plot_id'])}">Papers</a> ·
<a href="/haggle?plot={_esc(plot['plot_id'])}">Haggle</a> ·
<a href="/evidence">Evidence</a></p>
<h2>Why</h2><ul>{flags}</ul>
<h2>Warnings</h2><ul>{warns}</ul>
<h2>Papers checked</h2>
<table><thead><tr><th>Paper</th><th>File</th><th>From</th><th>SHA-256</th></tr></thead>
<tbody>{papers}</tbody></table>
<h2>What this cannot do</h2>
<p>No Pay Yet compares the seller's papers against each other and against
every lot file in your Box archive. It cannot search county records,
verify boundary markers on the ground, or prove a stamp is genuine.
Whatever the stamp says, finish with a county records search, your own
licensed surveyor, and a title professional, before payment.</p>
<p class="hash">Report SHA-256: {_esc(report['report_sha256'])}</p>
</body></html>"""


# --------------------------------------------------------------------------
# Web UI: a real multi-page site (Home/Map, Papers, Haggle, Verdict,
# Evidence) dressed as a county-clerk stamp desk: manila folder tabs,
# survey plat sheet with hatched overlap, rubber-stamp verdict in red
# ink, typewriter labels, paper texture. Problem first, plat map and
# stamp are the first-screen wow, bottom navigation on phones.
# CSS/SVG only, no external assets.
# --------------------------------------------------------------------------

LOGO_SVG = (
    '<svg class="logo" viewBox="0 0 48 48" role="img" '
    'aria-label="No Pay Yet logo">'
    '<rect x="2" y="2" width="44" height="44" fill="#171310"/>'
    '<rect x="5.5" y="5.5" width="37" height="37" fill="none" '
    'stroke="#f4ecd8" stroke-width="1.4"/>'
    '<polygon points="11,35 11,13 28,13 28,35" fill="none" '
    'stroke="#f4ecd8" stroke-width="2.6" stroke-linejoin="round"/>'
    '<polygon points="21,35 21,20 38,20 38,35" fill="#c0271a" '
    'fill-opacity="0.92" stroke="#f4ecd8" stroke-width="2.6" '
    'stroke-linejoin="round"/>'
    '<circle cx="11" cy="13" r="2.4" fill="#f4ecd8"/>'
    '<circle cx="38" cy="35" r="2.4" fill="#f4ecd8"/></svg>')

FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48">'
    '<rect x="2" y="2" width="44" height="44" fill="#171310"/>'
    '<rect x="5.5" y="5.5" width="37" height="37" fill="none" '
    'stroke="#f4ecd8" stroke-width="1.4"/>'
    '<polygon points="11,35 11,13 28,13 28,35" fill="none" '
    'stroke="#f4ecd8" stroke-width="2.6" stroke-linejoin="round"/>'
    '<polygon points="21,35 21,20 38,20 38,35" fill="#c0271a" '
    'fill-opacity="0.92" stroke="#f4ecd8" stroke-width="2.6" '
    'stroke-linejoin="round"/>'
    '<circle cx="11" cy="13" r="2.4" fill="#f4ecd8"/>'
    '<circle cx="38" cy="35" r="2.4" fill="#f4ecd8"/></svg>')


def og_png():
    """1200x630 social card drawn in code: ink-navy ground, cream plot
    outline, red overlap. No external image asset to go stale."""
    width, height = 1200, 630
    green, white, red, cream = (23, 19, 16), (244, 236, 216), \
        (192, 39, 26), (232, 220, 191)
    rows = []
    for y in range(height):
        row = bytearray()
        for x in range(width):
            px = green
            if 180 <= x < 1020 and 110 <= y < 520:
                px = cream
            if 300 <= x < 760 and 190 <= y < 470:
                px = white
            if 560 <= x < 920 and 270 <= y < 470:
                px = red
            if (300 <= x < 760 and y in range(190, 206)) or \
                    (300 <= x < 316 and 190 <= y < 470):
                px = green
            row += bytes(px)
        rows.append(b"\x00" + bytes(row))
    raw = b"".join(rows)

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height,
                                         8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))


PAGES = {
    "/": ("map", "No Pay Yet — check the land papers before you pay",
          "Haggle the price, then draw the lot from its survey "
          "coordinates and stamp DO NOT PAY if it overlaps your "
          "archive, the names do not chain, or a paper is missing."),
    "/papers": ("papers", "Papers — No Pay Yet",
                "Paper by paper: survey, deed, title, co-owner consent, "
                "seller ID and receipt. Add a seller paper and check "
                "it against the archive."),
    "/haggle": ("haggle", "Haggle with Ms. Last Price — No Pay Yet",
                "Argue the asking price down with Ms. Last Price and "
                "lock an agreed price with DEAL. A good price never "
                "overrides bad papers."),
    "/verdict": ("verdict", "Verdict — No Pay Yet",
                 "The stamp, the reasons in plain language, the next "
                 "step, the stamped verdict packet and the judge "
                 "tamper test."),
    "/evidence": ("evidence", "Evidence — No Pay Yet",
                  "How the deterministic gate works, every rule, the "
                  "archive label, fingerprints and what this cannot "
                  "do. Nothing here is verified against county records."),
}
NAV_ITEMS = [
    ("/", "map", "Map",
     '<path d="M9 4 3 6v14l6-2 6 2 6-2V4l-6 2-6-2Z"/>'
     '<path d="M9 4v14M15 6v14"/>'),
    ("/papers", "papers", "Papers",
     '<path d="M7 3h7l4 4v14H7z"/><path d="M14 3v4h4M10 12h5M10 16h5"/>'),
    ("/haggle", "haggle", "Price",
     '<path d="M12 3v18M7 7.5c0-1.4 2.2-2.5 5-2.5s5 1.1 5 2.5'
     '-2.2 2.5-5 2.5-5 1.1-5 2.5 2.2 2.5 5 2.5 5-1.1 5-2.5"/>'),
    ("/verdict", "verdict", "Verdict",
     '<path d="m5 12.5 4.5 4.5L19 7.5"/>'),
    ("/evidence", "evidence", "Evidence",
     '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.8-3.8"/>'),
]

APP_CSS = r'''/* Hallmark · genre: editorial · macrostructure: plat-sheet hero, Swiss strip below
   theme: custom (Basis Karte plat + aged deed + rubber stamps + Swiss red block)
   critique: P5 H5 E4 S5 R5 V5 */
*{box-sizing:border-box}
:root{
 --ground:#171310;--ground-2:#241d15;--sheet:#e8dcbf;--sheet-2:#dccda6;
 --paper:#f4ecd8;--ink:#221a10;--ink-soft:#4c402c;--pencil:#7a6a4c;
 --line:#b3a077;--red:#c0271a;--red-dark:#8f1a10;--blue:#274b82;
 --ok:#256b45;--warn:#9a5b08;--on-dark:#f4ecd8;--muted-dark:#c8b58d;
 --shadow:rgba(0,0,0,.45);--shadow-soft:rgba(34,26,16,.28);
 --engrave:rgba(76,64,44,.09);--engrave-2:rgba(76,64,44,.05);
 --scrim:rgba(23,19,16,.82);--scrim-soft:rgba(23,19,16,.45);--scrim-none:rgba(23,19,16,0);
 --display:'Fraunces',Georgia,'Times New Roman',serif;
 --mono:'IBM Plex Mono',ui-monospace,Menlo,Consolas,monospace;
 --sans:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
html{scroll-behavior:smooth;overflow-x:clip}
body{margin:0;padding-bottom:84px;background:var(--ground);color:var(--on-dark);
 font-family:var(--sans);font-size:16px;line-height:1.55;overflow-x:clip}
@view-transition{navigation:auto}
::view-transition-old(root){animation:page-out .16s ease both}
::view-transition-new(root){animation:page-in .26s cubic-bezier(.2,.8,.3,1) both}
@keyframes page-out{to{opacity:0;transform:translateY(-5px)}}
@keyframes page-in{from{opacity:0;transform:translateY(9px)}}
.app{max-width:1440px;margin:0 auto;min-height:100vh;
 border-left:1px solid var(--ground-2);border-right:1px solid var(--ground-2)}
a{color:inherit;text-underline-offset:3px}
a:hover{color:var(--red)}
:focus-visible{outline:3px solid var(--red);outline-offset:2px}
.small{font-size:13.5px;color:var(--pencil)}
/* header: a ruled masthead on the dark ground, nav as plain words */
header{display:flex;align-items:center;gap:20px;flex-wrap:wrap;
 padding:16px 36px 14px;border-bottom:4px double var(--muted-dark)}
.title-row{display:flex;align-items:center;gap:14px}
a.brand{display:flex;align-items:center;gap:13px;text-decoration:none;color:var(--on-dark)}
a.brand:hover{color:var(--on-dark)}
.logo{width:46px;height:46px;flex:0 0 auto;transition:transform .25s cubic-bezier(.2,1.4,.4,1)}
a.brand:hover .logo{transform:rotate(-5deg)}
h1{margin:0;font-family:var(--display);font-weight:900;font-size:30px;
 line-height:1;letter-spacing:-.01em}
.desk-label{display:block;font-family:var(--mono);font-size:12px;
 color:var(--muted-dark);margin-top:3px}
.where{font-family:var(--mono);font-size:12px;color:var(--muted-dark);line-height:1.6}
.where strong{color:var(--on-dark);font-weight:600}
.top-nav{display:flex;gap:2px;flex-wrap:wrap;margin-left:auto}
.top-nav a{padding:10px 15px;min-height:44px;display:inline-flex;align-items:center;
 color:var(--muted-dark);text-decoration:none;font-family:var(--mono);font-size:13.5px;
 transition:background .15s ease,color .15s ease}
.top-nav a:hover{color:var(--on-dark);background:var(--ground-2)}
.top-nav a.active{background:var(--red);color:var(--paper);font-weight:700}
header.compact .problem,header.compact .hero-actions{display:none}
header.compact .where{order:2}
header.compact .top-nav{order:3}
header.compact .pitch{order:4;flex-basis:100%;margin:0;font-size:14.5px;color:var(--muted-dark);max-width:72em}
header.compact #mode{order:5;flex-basis:100%;margin-top:8px}
main{padding:0}
section{padding:30px 36px}
/* subpages sit on one aged sheet with a double rule, like the deed */
.page-papers section,.page-haggle section,.page-verdict section,
.page-evidence section{margin:26px 36px 36px;background:var(--sheet);color:var(--ink);
 border:2.5px solid var(--ink);
 box-shadow:inset 0 0 0 6px var(--sheet),inset 0 0 0 7.5px var(--ink),10px 10px 0 var(--shadow);
 padding:38px 42px 42px}
h2{margin:0 0 10px;font-family:var(--display);font-weight:900;
 font-size:clamp(28px,3.4vw,42px);line-height:1.05;letter-spacing:-.015em;
 overflow-wrap:break-word;min-width:0}
h3{margin:30px 0 8px;font-family:var(--display);font-weight:700;font-size:20px}
/* hero: words in a narrow left column, the plat sheet takes the room */
.hero-grid{display:grid;gap:26px 40px;padding:34px 36px 10px;align-items:start;
 grid-template-columns:minmax(330px,4fr) minmax(0,8fr);
 grid-template-areas:"intro plat" "picker plat" "verdict verdict"}
.hero-grid>*{min-width:0}
.hero-grid{position:relative;isolation:isolate}
.hero-photo{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;
 z-index:-2;filter:saturate(.8) brightness(.58)}
.hero-grid::before{content:"";position:absolute;inset:0;z-index:-1;
 background:linear-gradient(to right,var(--scrim) 0,var(--scrim-soft) 46%,var(--scrim-none) 78%),
 linear-gradient(to top,var(--ground) 0,var(--scrim-none) 26%)}
.hero-photo-credit{position:absolute;top:10px;right:36px;margin:0;z-index:1;
 font-family:var(--mono);font-size:11px;color:var(--on-dark);
 background:var(--scrim-soft);padding:3px 8px}
/* filed photograph plates on the sheet pages */
.photo-plate{margin:22px 0 0;border:2.5px solid var(--ink);background:var(--paper);
 padding:8px 8px 0;box-shadow:8px 8px 0 var(--shadow-soft);transform:rotate(.4deg)}
.photo-plate img{display:block;width:100%;height:auto;object-fit:cover;aspect-ratio:4/3}
.photo-plate figcaption{font-family:var(--mono);font-size:11.5px;line-height:1.55;
 color:var(--ink-soft);padding:8px 2px 9px}
.photo-plate.signing img{filter:sepia(.28) saturate(.82);aspect-ratio:16/10}
.photo-plate.surveyor{transform:rotate(-.4deg);margin-top:28px}
.photo-plate.surveyor img{aspect-ratio:3/2}
.photo-credits{font-size:12px;line-height:1.7}
.hero-intro{grid-area:intro;padding-top:10px}
.picker-wrap{grid-area:picker}
.plat-wrap{grid-area:plat}
.verdict-card{grid-area:verdict}
.problem{font-family:var(--display);font-weight:900;letter-spacing:-.02em;
 font-size:clamp(38px,4.4vw,60px);line-height:1.02;margin:0;max-width:9.5em;
 overflow-wrap:break-word;min-width:0}
.pitch{margin:18px 0 0;font-size:16.5px;line-height:1.55;color:var(--muted-dark);max-width:34em}
.pitch strong{color:var(--on-dark)}
.pitch-short{display:none}
.hero-actions{display:flex;gap:10px;flex-wrap:wrap;margin-top:22px}
#mode{font-family:var(--mono);font-size:11.5px;line-height:1.65;
 margin:20px 0 0;padding:2px 0 2px 14px;border-left:4px solid var(--red);
 color:var(--muted-dark)}
/* the plat sheet itself: engraved, double-ruled, slightly askew */
.plat-sheet{position:relative;background:var(--sheet);color:var(--ink);
 border:2.5px solid var(--ink);padding:20px 22px 14px;transform:rotate(-.35deg);
 box-shadow:inset 0 0 0 6px var(--sheet),inset 0 0 0 7.5px var(--ink),
  14px 16px 0 var(--shadow);
 background-image:repeating-linear-gradient(to bottom,transparent 0 5px,var(--engrave-2) 5px 6px),
  repeating-linear-gradient(to right,transparent 0 5px,var(--engrave-2) 5px 6px)}
.plat-head{display:flex;justify-content:space-between;gap:16px;align-items:baseline;
 padding:2px 2px 10px;border-bottom:1px solid var(--ink-soft)}
.plat-head span:first-child{font-family:var(--display);font-style:italic;
 font-size:19px;font-weight:600}
.plat-head strong{font-family:var(--mono);font-size:12.5px;font-weight:600;color:var(--red-dark)}
#map{display:block;width:100%;height:auto;animation:map-in .5s ease both}
@keyframes map-in{from{opacity:0}}
.map-caption{margin:0;padding:10px 2px 4px;font-size:13px;color:var(--ink-soft);
 border-top:1px solid var(--line);max-width:62em}
.compass{position:absolute;top:64px;right:26px;width:96px;height:96px;
 pointer-events:none;opacity:.92}
.cartouche{position:absolute;right:26px;bottom:58px;width:252px;
 background:var(--sheet);border:2px solid var(--ink);padding:14px 16px 12px;
 box-shadow:inset 0 0 0 4px var(--sheet),inset 0 0 0 5px var(--ink)}
.cartouche .cart-title{font-family:var(--display);font-weight:900;font-size:21px;
 line-height:1.1;margin:0 0 6px}
.cartouche p{margin:0;font-family:var(--mono);font-size:12px;line-height:1.7;color:var(--ink-soft)}
.cartouche .cart-price{font-family:var(--display);font-weight:900;font-size:26px;
 color:var(--ink);line-height:1.15;margin-top:6px}
/* the signature: the stamp slams onto the plat */
.stamp{display:inline-block;font-family:var(--mono);font-weight:700;
 font-size:clamp(30px,4.6vw,46px);letter-spacing:.03em;line-height:1.05;
 padding:10px 20px 8px;border:5px solid;border-radius:3px;
 outline:2px solid currentColor;outline-offset:-11px;
 mix-blend-mode:multiply;filter:url(#ink-rough);
 animation:stamp-in .55s cubic-bezier(.2,1.4,.35,1) both}
@keyframes stamp-in{0%{opacity:0;transform:rotate(-13deg) scale(2.1)}
 55%{opacity:1;transform:rotate(-5deg) scale(.94)}
 75%{transform:rotate(-7.5deg) scale(1.03)}
 100%{opacity:.96;transform:rotate(-6.5deg) scale(1)}}
.plat-stamp{position:absolute;left:3.5%;bottom:31%;z-index:3;pointer-events:none;
 font-size:clamp(32px,4.4vw,58px);padding:13px 24px 10px}
.bad{color:var(--red-dark);border-color:var(--red-dark)}
.warn{color:var(--warn);border-color:var(--warn)}
.ok{color:var(--ok);border-color:var(--ok)}
/* lot picker: a dark ledger slip beside the sheet */
.searchbar{background:var(--ground-2);border:1.5px solid var(--muted-dark);
 padding:18px;box-shadow:8px 8px 0 var(--shadow)}
.searchbar label{font-family:var(--mono);font-size:13px;color:var(--muted-dark);
 display:block;margin:0 0 8px}
.searchbar label.small{margin-top:14px}
.search-field{display:flex;align-items:center;gap:9px;border:1.5px solid var(--ink);
 padding:0 12px;background:var(--paper);color:var(--ink)}
.search-field:focus-within{outline:3px solid var(--red);outline-offset:2px}
.search-field svg{flex:0 0 auto;color:var(--pencil)}
.search-field{overflow:hidden}
.search-field input[type=text]{border:0;min-height:0;background:transparent;padding:13px 0;width:auto;
 min-width:0;flex:1;font:inherit;font-size:15px;outline:none;color:var(--ink)}
select,textarea,input[type=text],input[type=file]{font:inherit;width:100%;padding:12px;
 border:1.5px solid var(--ink);border-radius:0;background:var(--paper);
 color:var(--ink);min-height:48px}
select{font-family:var(--mono);font-weight:600;font-size:15px;cursor:pointer}
select:focus,textarea:focus,input[type=text]:focus{outline:3px solid var(--red);outline-offset:1px}
textarea{min-height:150px;font-family:var(--mono);font-size:13px;line-height:1.6}
label{font-size:14.5px;font-weight:600;display:block;margin:16px 0 6px}
/* verdict strip under the plat: Swiss block, huge overlap line */
.verdict-card,.card{background:var(--paper);color:var(--ink);
 border:2.5px solid var(--ink);box-shadow:10px 10px 0 var(--shadow);
 padding:28px 32px;position:relative}
.verdict-card.checking #verdict,.verdict-card.checking #overlap-headline{opacity:.35}
#verdict,#overlap-headline{transition:opacity .2s ease}
#overlap-headline{font-family:var(--display);font-weight:900;letter-spacing:-.015em;
 font-size:clamp(24px,3vw,38px);line-height:1.12;margin:0 0 6px;overflow-wrap:anywhere}
#overlap-headline strong{color:var(--red)}
.hero-grid .verdict-card .stamp{display:none}
.detail-rows{margin:18px 0 4px}
.detail-row{display:flex;justify-content:space-between;gap:18px;padding:9px 0;
 border-bottom:1.5px dotted var(--line);font-size:15px}
.detail-row .k{font-family:var(--mono);font-size:12.5px;color:var(--pencil);flex:0 0 auto;padding-top:2px}
.detail-row .v{font-weight:600;text-align:right;overflow-wrap:anywhere;min-width:0}
.flags{margin:14px 0;padding:0;list-style:none}
.flags li{margin:0;padding:10px 0 10px 28px;position:relative;overflow-wrap:anywhere;
 border-bottom:1.5px dotted var(--line);font-size:15.5px}
.flags li::before{content:"×";position:absolute;left:2px;top:5px;
 font-family:var(--mono);font-weight:700;font-size:20px;color:var(--red)}
.flags.warn-list li::before{content:"!";color:var(--warn);left:6px}
.next-step{background:var(--sheet-2);border-left:6px solid var(--red);
 padding:13px 16px;margin:18px 0 0;font-size:15.5px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:stretch;margin-top:20px}
button,.btn{font-family:var(--mono);font-size:13.5px;font-weight:600;
 padding:13px 18px;min-height:50px;border-radius:0;border:1.5px solid var(--ink);
 background:var(--ink);color:var(--paper);cursor:pointer;flex:1 1 160px;
 text-align:center;text-decoration:none;display:inline-flex;align-items:center;
 justify-content:center;gap:8px;box-shadow:4px 4px 0 var(--shadow-soft);
 transition:transform .12s ease,box-shadow .12s ease,background .15s ease,opacity .15s ease}
button:hover,.btn:hover{background:var(--red-dark);color:var(--paper);
 transform:translate(-1px,-1px);box-shadow:5px 5px 0 var(--shadow-soft)}
button:active,.btn:active{transform:translate(3px,3px);box-shadow:0 0 0 var(--shadow-soft)}
button.secondary,.btn.secondary{background:var(--paper);color:var(--ink)}
button.secondary:hover,.btn.secondary:hover{background:var(--sheet-2);color:var(--ink)}
.hero-actions .btn{flex:0 1 auto;background:var(--red);border-color:var(--red-dark)}
.hero-actions .btn.secondary{background:transparent;color:var(--on-dark);border-color:var(--muted-dark)}
.hero-actions .btn.secondary:hover{background:var(--ground-2);color:var(--on-dark)}
button:disabled{opacity:.42;cursor:default;transform:none}
button.is-busy{opacity:.75;cursor:wait}
button.is-busy::after{content:"";width:15px;height:15px;flex:0 0 auto;border-radius:50%;
 border:2.5px dashed currentColor;animation:spin .7s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
#status,.status{white-space:pre-wrap;font-family:var(--mono);font-size:13px;
 line-height:1.6;margin:14px 0 0;overflow-wrap:anywhere}
#status:not(:empty),.status:not(:empty){border:1.5px dashed var(--pencil);
 padding:10px 13px}
#status:empty,.status:empty{margin:0}
.skeleton{padding:6px 0}
.sk-line{height:15px;background:var(--sheet-2);margin:11px 0;
 animation:sk-pulse 1.1s ease-in-out infinite alternate}
.sk-line.short{width:46%}.sk-line.mid{width:72%}
.sk-stamp{width:240px;max-width:80%;height:58px;border:5px solid var(--line);
 margin:16px 0;transform:rotate(-6deg);animation:sk-pulse 1.1s ease-in-out infinite alternate}
@keyframes sk-pulse{from{opacity:.35}to{opacity:.8}}
.sk-note{font-family:var(--mono);font-size:12.5px;color:var(--pencil)}
.paper-row{display:flex;gap:14px;align-items:flex-start;padding:14px 2px;
 border-bottom:1.5px dotted var(--line)}
.paper-row:first-child{border-top:1.5px dotted var(--line);margin-top:14px}
.paper-mark{flex:0 0 auto;width:32px;height:32px;border:2.5px solid;display:flex;
 align-items:center;justify-content:center;font-family:var(--mono);font-size:18px;
 font-weight:700;margin-top:1px;transform:rotate(-4deg);mix-blend-mode:multiply;
 filter:url(#ink-rough)}
.paper-mark.yes{color:var(--blue);border-color:var(--blue)}
.paper-mark.no{color:var(--red-dark);border-color:var(--red-dark)}
.paper-main{flex:1;min-width:0}
.paper-name{font-weight:700;font-size:16px;overflow-wrap:anywhere}
.paper-file{font-family:var(--mono);font-size:12px;color:var(--pencil);overflow-wrap:anywhere}
.paper-state{font-family:var(--mono);font-size:12.5px;font-weight:600;
 white-space:nowrap;padding-top:5px;transform:rotate(-2deg)}
.paper-state.yes{color:var(--blue)}.paper-state.no{color:var(--red-dark)}
.haggle-card{border:2.5px solid var(--ink);padding:28px;background:var(--paper);
 box-shadow:8px 8px 0 var(--shadow-soft);position:relative}
.haggle-prices{display:flex;gap:26px;flex-wrap:wrap;margin:8px 0 4px}
.haggle-prices .hp{flex:1 1 180px;min-width:0;border-bottom:1.5px dotted var(--line);padding-bottom:10px}
.haggle-prices .k{font-family:var(--mono);font-size:12.5px;color:var(--pencil)}
.haggle-prices .v{font-family:var(--display);font-weight:900;font-size:clamp(38px,5vw,58px);
 letter-spacing:-.02em;line-height:1.05;overflow-wrap:anywhere}
#haggle-price{color:var(--red)}
#haggle-reply{background:var(--sheet-2);border-left:6px solid var(--ink);
 padding:14px 16px;margin:18px 0 0;font-size:16px;overflow-wrap:anywhere}
.price-vs-papers{background:var(--sheet-2);border:1.5px dashed var(--pencil);
 padding:12px 15px;margin:16px 0 0;font-size:15px;overflow-wrap:anywhere}
#haggle-deal{background:var(--red);border-color:var(--red-dark);font-size:15px}
#haggle-deal:hover{background:var(--red-dark)}
.meter{height:14px;border:1.5px solid var(--ink);background:var(--paper);overflow:hidden;margin:8px 0 2px}
.meter-fill{height:100%;background:var(--blue);width:100%;transform-origin:left;
 transition:transform .6s cubic-bezier(.2,.8,.3,1),background .3s ease}
.meter-fill.low{background:var(--red)}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
.chip{flex:0 1 auto;min-height:44px;padding:9px 14px;background:var(--paper);
 color:var(--ink);border:1.5px solid var(--ink);font-size:12.5px;
 box-shadow:3px 3px 0 var(--shadow-soft)}
.chip:hover{background:var(--sheet-2);color:var(--ink)}
.history{margin:14px 0 0;padding:0;list-style:none}
.history li{border-top:1.5px dotted var(--line);padding:11px 0;font-size:15px;overflow-wrap:anywhere}
.history .said{font-family:var(--mono);font-size:12px;color:var(--pencil)}
.tamper-row{display:flex;flex-direction:column;gap:10px;margin-top:14px}
.tamper-row button{text-align:left;justify-content:flex-start;flex:none}
#tamper-result{white-space:pre-wrap;font-size:15px;overflow-wrap:anywhere}
#tamper-result:not(:empty){border:1.5px dashed var(--pencil);padding:13px 15px;margin-top:16px}
/* below the plat: three ruled entries, the first a red block */
.link-cards{display:grid;gap:0;margin-top:22px;border:2px solid var(--muted-dark)}
.link-card{display:block;padding:26px;text-decoration:none;color:var(--on-dark);
 border-top:1px solid var(--muted-dark);position:relative;
 transition:background .15s ease,color .15s ease}
.link-card:first-child{border-top:0;background:var(--red);color:var(--paper)}
.link-card:hover{background:var(--ground-2);color:var(--on-dark)}
.link-card:first-child:hover{background:var(--red-dark);color:var(--paper)}
.link-card strong{display:block;font-family:var(--display);font-weight:900;
 font-size:26px;line-height:1.1;margin-bottom:8px}
.link-card strong .no{font-family:var(--display);font-weight:900;font-size:52px;
 line-height:1;display:block;margin-bottom:14px}
.link-card span{font-size:14.5px;color:inherit;opacity:.88}
@media (min-width:900px){
 .link-cards{grid-template-columns:5fr 4fr 4fr}
 .link-card{border-top:0;border-left:1px solid var(--muted-dark)}
 .link-card:first-child{border-left:0}}
table{width:100%;border-collapse:collapse;font-size:14.5px}
th{font-family:var(--mono);font-size:12.5px;font-weight:600;color:var(--pencil)}
th,td{text-align:left;padding:10px 8px;border-bottom:1.5px dotted var(--line);
 vertical-align:top;overflow-wrap:anywhere}
.hash{font-family:var(--mono);font-size:12px;word-break:break-all}
.cannot{border-top:4px double var(--muted-dark);color:var(--muted-dark)}
.cannot h2{color:var(--on-dark)}
footer{padding:20px 36px 34px;font-size:13.5px;color:var(--muted-dark);
 border-top:4px double var(--muted-dark);margin-top:16px}
.bottom-nav{position:fixed;left:50%;transform:translateX(-50%);bottom:0;width:100%;
 max-width:1440px;background:var(--ground);border-top:2.5px solid var(--muted-dark);
 display:flex;z-index:10;padding-bottom:env(safe-area-inset-bottom)}
.bottom-nav a{flex:1;display:flex;flex-direction:column;align-items:center;gap:3px;
 min-height:58px;justify-content:center;padding:8px 2px 7px;color:var(--muted-dark);
 text-decoration:none;font-family:var(--mono);font-size:11.5px;position:relative;
 transition:color .15s ease,transform .13s ease}
.bottom-nav a:active{transform:scale(.93)}
.bottom-nav a.active{color:var(--paper);background:var(--red)}
.bottom-nav svg{display:block}
@media (min-width:760px){
 body{padding-bottom:0}
 .bottom-nav{display:none}
 #paper-checklist{display:grid;grid-template-columns:1fr 1fr;gap:0 30px}
 .add-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.4fr);gap:0 30px;align-items:start}
 .add-grid textarea{min-height:210px}
 .tamper-row{display:grid;grid-template-columns:1fr 1fr}}
@media (min-width:1100px){
 .papers-head{display:grid;grid-template-columns:minmax(280px,4fr) minmax(0,4fr) minmax(0,5fr);
  gap:10px 36px;align-items:start}
 .papers-head .photo-plate{margin:0}
 .papers-picker{max-width:620px;margin-top:26px}
 #paper-checklist{grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;margin-top:24px}
 #paper-checklist .paper-row{border:1.5px solid var(--line);position:relative;
  background:var(--paper);padding:18px;min-height:112px}
 #paper-checklist .paper-row:first-child{margin-top:0}
 #paper-checklist .paper-main{padding-right:82px}
 #paper-checklist .paper-state{position:absolute;top:18px;right:16px;
  white-space:normal;text-align:right;max-width:92px}
 .add-grid{grid-template-columns:minmax(300px,5fr) minmax(0,7fr);gap:0 40px}
 .haggle-card{display:grid;grid-template-columns:minmax(430px,7fr) minmax(0,5fr);
  gap:6px 44px;padding:34px}
 .haggle-side{border-left:1.5px dotted var(--line);padding-left:34px}
 .haggle-side h3{margin-top:6px}
 .verdict-layout{display:grid;grid-template-columns:minmax(460px,7fr) minmax(0,5fr);
  gap:10px 44px;align-items:start}
 .verdict-layout .card .detail-rows{display:grid;
  grid-template-columns:1fr 1fr;gap:0 30px}
 .tamper-col h3{margin-top:6px}
 .tamper-col .tamper-row{grid-template-columns:1fr}
 #evidence-body{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);
  gap:8px 44px;align-items:start}
 #evidence-body>*{min-width:0}
 #evidence-body .ev-wide{grid-column:1/-1}}
@media (max-width:1099px) and (min-width:760px){
 header{padding:14px 24px}
 .hero-grid{grid-template-columns:minmax(280px,4fr) minmax(0,7fr);
  gap:22px 26px;padding:26px 24px 8px}
 .problem{font-size:42px}
 section{padding:26px 24px}
 .page-papers section,.page-haggle section,.page-verdict section,
 .page-evidence section{margin:20px 24px 28px;padding:30px}
 .cartouche{position:static;width:auto;margin:8px 0 4px;display:flex;flex-wrap:wrap;gap:2px 16px;align-items:baseline}
 .cartouche .cart-price{margin:0 0 0 auto}
 .plat-stamp{bottom:auto;top:46%;font-size:36px}
 .compass{width:74px;height:74px;top:58px}}
@media (max-width:759px){
 .top-nav{display:none}
 header{padding:13px 16px 12px;gap:12px}
 h1{font-size:24px}.logo{width:40px;height:40px}
 .where{display:none}
 .hero-grid{grid-template-columns:minmax(0,1fr);padding:22px 14px 4px;gap:20px;
  grid-template-areas:"intro" "plat" "verdict" "picker"}
 .hero-intro{padding:0 2px}
 .hero-photo-credit{display:none}
 .problem{font-size:37px;max-width:10em}
 .pitch{font-size:15px;margin-top:13px}
 .pitch .haggle-note,.pitch-detail{display:none}
 .pitch-short{display:inline}
 .hero-actions{margin-top:16px}
 .hero-actions .btn{flex:1 1 140px}
 #mode{font-size:10.5px;margin-top:15px}
 .plat-sheet{padding:14px 12px 8px;transform:rotate(-.25deg);
  box-shadow:inset 0 0 0 4px var(--sheet),inset 0 0 0 5px var(--ink),8px 9px 0 var(--shadow)}
 .plat-head span:first-child{font-size:15px}
 .plat-head strong{font-size:10.5px;text-align:right}
 .map-caption{display:none}
 .compass{width:56px;height:56px;top:52px;right:14px}
 .cartouche{position:static;width:auto;margin:8px 0 4px;padding:10px 13px 9px;
  display:flex;flex-wrap:wrap;gap:2px 16px;align-items:baseline}
 .cartouche .cart-title{font-size:17px;margin:0}
 .cartouche p{font-size:11px;line-height:1.55}
 .cartouche .cart-price{font-size:21px;margin:0 0 0 auto}
 .plat-stamp{left:3%;bottom:auto;top:57%;font-size:clamp(25px,8.4vw,34px);
  padding:9px 14px 7px;border-width:4px;outline-offset:-8px}
 .verdict-card,.card{padding:20px 18px}
 section{padding:24px 16px}
 .page-papers section,.page-haggle section,.page-verdict section,
 .page-evidence section{margin:16px 12px 24px;padding:26px 18px 30px;
  box-shadow:inset 0 0 0 4px var(--sheet),inset 0 0 0 5px var(--ink),7px 8px 0 var(--shadow)}
 .stamp{font-size:31px}
 .paper-state{white-space:normal;text-align:right}
 .row button,.row .btn{flex:1 1 100%}
 .chips .chip{flex:1 1 auto}
 footer{padding:18px 16px 28px}}
@media (prefers-reduced-motion:reduce){
 *,*::before,*::after{animation:none!important;transition:none!important;
 scroll-behavior:auto!important}
 ::view-transition-old(root),::view-transition-new(root){animation:none!important}}
'''

def _plot_picker(search=False):
    search_html = ""
    if search:
        search_html = (
            '<div class="search-field">'
            '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" '
            'stroke="currentColor" stroke-width="2" stroke-linecap="round" '
            'aria-hidden="true"><circle cx="11" cy="11" r="7"/>'
            '<path d="m20 20-3.8-3.8"/></svg>'
            '<input id="plot-search" type="text" '
            'placeholder="Search lot, place, seller or stamp" '
            'autocomplete="off"></div>')
    return ('<div class="searchbar"><label for="plot">'
            'Which lot are you checking?</label>' + search_html +
            '<label for="plot" class="small" style="margin-top:12px">'
            'Lot to check</label><select id="plot"></select></div>')


def _actions():
    return ('<div class="row">'
            '<button id="sync" type="button">Sync papers from Box</button>'
            '<button id="report" type="button" class="secondary">'
            'Build stamped verdict</button>'
            '<button id="upload" type="button" class="secondary" disabled>'
            'Save verdict to Box</button></div>'
            '<p id="status" role="status" aria-live="polite"></p>')


COMPASS_SVG = (
    '<svg class="compass" viewBox="0 -16 100 116" aria-hidden="true">''<g stroke="#221a10" stroke-width="1.1">''<polygon points="50,2 56,44 50,50 44,44" fill="#221a10"/>''<polygon points="50,98 56,56 50,50 44,56" fill="#e8dcbf"/>''<polygon points="2,50 44,44 50,50 44,56" fill="#e8dcbf"/>''<polygon points="98,50 56,56 50,50 56,44" fill="#221a10"/>''<polygon points="18,18 46,40 50,50 40,46" fill="#c0271a"/>''<polygon points="82,82 54,60 50,50 60,54" fill="#e8dcbf"/>''<polygon points="82,18 60,46 50,50 54,40" fill="#e8dcbf"/>''<polygon points="18,82 40,54 50,50 46,60" fill="#c0271a"/>''</g><circle cx="50" cy="50" r="4.5" fill="#e8dcbf" stroke="#221a10"/>''<text x="50" y="-4" text-anchor="middle" font-size="11" font-family="IBM Plex Mono,monospace" font-weight="700" fill="#221a10">N</text></svg>')

HOME_BODY = (
    '<div class="hero-grid">'
    '<img class="hero-photo" src="/assets/photos/land-plots.webp" '
    'width="1440" height="900" fetchpriority="high" '
    'alt="Aerial view of farmland divided into rectangular plots, '
    'each rectangle a separate piece of ground">'
    '<p class="hero-photo-credit">Real plots from above: Minnesota '
    'farmland, NASA Earth Observatory (public domain)</p>'
    '%%INTRO%%'
    '<div class="picker-wrap">' + _plot_picker(search=True) + '</div>'
    '<div class="plat-wrap"><div class="plat-sheet">'
    '<div class="plat-head"><span>Survey plat, drawn from the '
    'boundary coordinates</span><strong>Red ground is claimed '
    'twice</strong></div>'
    '<svg id="map" viewBox="0 0 100 62" role="img" '
    'aria-label="Lot map drawn from survey boundary coordinates"></svg>'
    + COMPASS_SVG +
    '<div class="plat-stamp stamp bad" id="plat-stamp" '
    'aria-hidden="true">DO NOT PAY</div>'
    '<div class="cartouche"><p class="cart-title">Plat of '
    '<span id="cart-lot">AUSTIN-12</span></p>'
    '<p id="cart-loc">Mueller, Lot 12, Austin, Texas</p>'
    '<p>Scale: grid in feet<br>Archive: your earlier lot files</p>'
    '<p class="cart-price" id="cart-price">$380,000</p></div>'
    '<p class="map-caption">Every lot in the archive, drawn to scale '
    'from its boundary coordinates, in feet. Hatched red ground is '
    'where two lots claim the same land. The archive is your earlier '
    'lot files, never the county records.</p>'
    '</div></div>'
    '<div class="verdict-card" id="verdict-card">'
    '<p id="overlap-headline">Drawing every lot from its survey '
    'coordinates…</p>'
    '<div id="verdict"><div class="skeleton" aria-hidden="true">'
    '<div class="sk-stamp"></div><div class="sk-line mid"></div>'
    '<div class="sk-line"></div><div class="sk-line short"></div></div>'
    '<p class="sk-note">Checking papers against the archive…</p></div>'
    + _actions() + '</div>'
    '</div>'
    '<section><h2>Before money moves</h2>'
    '<div class="link-cards">'
    '<a class="link-card" data-plot-link href="/haggle"><strong>'
    '<span class="no">01</span>Haggle the price</strong><span>Argue '
    'with Ms. Last Price, press DEAL to lock the agreed price.</span></a>'
    '<a class="link-card" data-plot-link href="/papers"><strong>'
    '<span class="no">02</span>Check the papers</strong><span>Survey, '
    'deed, title, co-owner consent, seller ID, receipt, and what is '
    'missing.</span></a>'
    '<a class="link-card" data-plot-link href="/verdict"><strong>'
    '<span class="no">03</span>Read the stamp</strong><span>DO NOT '
    'PAY, CHECK FIRST or PAPERS IN ORDER, with reasons and the next '
    'step.</span></a>'
    '</div></section>'
    '<section class="cannot"><h2>What the stamp cannot do</h2><div>'
    '<p>It compares papers against each other and your archive. It '
    'cannot search county records or verify boundary markers on the ground. '
    'Whatever the stamp says: county records search, your own surveyor, '
    'and a title professional, before payment.</p>'
    '<p class="small">Judges: <a href="/evidence">evidence page</a> · '
    '<a href="/api/evidence">/api/evidence</a> JSON.</p></div></section>')

PAPERS_BODY = (
    '<section><div class="papers-head"><h2>Papers in this bundle</h2>'
    '<p class="small">What the seller has handed over so far, paper by '
    'paper. A missing paper is not a detail. It is a reason the stamp '
    'says DO NOT PAY.</p>'
    '<figure class="photo-plate signing">'
    '<img src="/assets/photos/signing-papers.webp" width="1200" '
    'height="900" loading="lazy" decoding="async" '
    'alt="A fountain pen resting on a contract beside blank '
    'signature lines">'
    '<figcaption>The signature line is where the money moves. '
    'Check whose name belongs there first.</figcaption></figure></div>'
    '<div class="papers-picker">' + _plot_picker() + '</div>'
    '<div id="paper-checklist"><p class="sk-note" style="margin-top:16px">Pulling the lot file…</p></div>'
    '<h3>Add a seller\'s paper</h3>'
    '<p class="small">Paste one paper (survey, deed, title policy, '
    'co-owner consent) or the whole bundle in one paste with each '
    'paper under its own heading, choose a .txt/.csv/.json file, or '
    'drop it into the Box folder and sync from the map page. '
    'a CSV/JSON bundle can carry the whole file. PDFs and photos '
    'cannot be read here yet: type the key fields (lot or parcel, '
    'seller, title holder, coordinates) as text.</p>'
    '<div class="add-grid"><div class="add-fields">'
    '<label for="paper-file">Paper file (optional)</label>'
    '<input id="paper-file" type="file" accept=".txt,.md,.csv,.json">'
    '<label for="fname">File name</label>'
    '<input id="fname" type="text" value="paper.txt" '
    'maxlength="200"></div>'
    '<div class="add-text">'
    '<label for="paper">Paper text</label>'
    '<textarea id="paper" placeholder="Document: Land Survey'
    '&#10;Lot: AUSTIN-4&#10;Location: Hyde Park, Lot 4, Austin, Texas'
    '&#10;Coordinates: (200,0) (300,0) (300,65) (200,65)'
    '&#10;Area: 6,500 sq ft"></textarea></div></div>'
    '<div class="row"><button id="add" type="button">Check this paper'
    '</button>'
    '<button id="sample-clean" type="button" class="secondary">'
    'Load clean AUSTIN-4 sample bundle</button></div>'
    '<p id="add-status" class="status" role="status" aria-live="polite">'
    '</p>'
    '%%RESET_BLOCK%%</section>')

HAGGLE_BODY = (
    '<section id="haggle-section">'
    '<h2>Haggle the land price with Ms. Last Price before paying</h2>'
    '<p class="small haggle-intro">Last Price market module, integrated: argue well '
    'and the price drops. Press <strong>DEAL</strong> to lock the '
    'agreed price — it is then shown beside the verdict and carried '
    'in the DO NOT PAY packet, because price vs papers is the whole '
    'decision. Even a low price does not fix a DO NOT PAY stamp. '
    'This haggle is for the AUSTIN-12 lot only; checking a '
    'different lot on the map does not change the lot being '
    'haggled here.</p>'
    '<div class="haggle-card"><div class="haggle-main">'
    '<div class="haggle-prices">'
    '<div class="hp"><div class="k">Asking price · AUSTIN-12</div>'
    '<div class="v" id="haggle-asking">$380,000</div></div>'
    '<div class="hp"><div class="k" id="haggle-price-label">'
    'Her price now</div>'
    '<div class="v" id="haggle-price">$380,000</div></div></div>'
    '<p class="small" id="haggle-status">Haggling — no agreed price '
    'locked yet.</p>'
    '<div class="small">Ms. Last Price\'s patience</div>'
    '<div class="meter" role="progressbar" aria-label="Seller patience" '
    'aria-valuemin="0" aria-valuemax="100" aria-valuenow="100" '
    'id="patience-meter"><div class="meter-fill" id="patience-fill">'
    '</div></div>'
    '<p id="haggle-reply" aria-live="polite">Hello, I am Ms. Last '
    'Price. Make your case and the price may drop.</p>'
    '<label for="haggle-input">Your argument (typed demo '
    'fallback)</label>'
    '<input id="haggle-input" type="text" autocomplete="off" '
    'maxlength="2000" placeholder="Hello, the papers show overlap '
    'risk and my funds are ready">'
    '<div class="chips">'
    '<button type="button" class="chip" data-chip="Hello, the papers '
    'show overlap risk and there is no co-owner consent">Papers risk</button>'
    '<button type="button" class="chip" data-chip="Hello, another lot '
    'is cheaper elsewhere and the market price is lower">Cheaper elsewhere'
    '</button>'
    '<button type="button" class="chip" data-chip="Hello, my funds are '
    'ready for full payment today if the price drops">Cash ready</button>'
    '<button type="button" class="chip" data-chip="Hello, I offer $300,000">Offer $300,000</button></div>'
    '<p class="small">Typed demo fallback: type your argument here. '
    'Voice haggling runs through the Deepgram connector when it is '
    'live; until then this typed box is the demo fallback, not voice.'
    '</p>'
    '<div class="row">'
    '<button id="haggle-send" type="button">Talk to her</button>'
    '<button id="haggle-deal" type="button">DEAL — lock agreed price'
    '</button>'
    '<button id="haggle-reset" type="button" class="secondary">'
    'Start haggle again</button></div>'
    '</div><div class="haggle-side">'
    '<p class="price-vs-papers" id="haggle-agreed" hidden></p>'
    '<div id="haggle-verdict"></div>'
    '<h3>Haggle so far</h3><ul class="history" id="haggle-history">'
    '<li class="small">No rounds yet. Say hello and argue well.</li>'
    '</ul></div></div>'
    '<p class="small" style="margin-top:14px">Locked a price? '
    '<a data-plot-link href="/verdict">Read the papers stamp</a> '
    'before paying anyone.</p></section>')

VERDICT_BODY = (
    '<section><div class="verdict-layout"><div class="verdict-main"><h2>The stamp</h2>'
    '<p class="small">Deterministic gate, no model, no override: any '
    'fired rule stamps DO NOT PAY. PAPERS IN ORDER still means do the '
    'county records search, your own surveyor and a title professional.</p>'
    + _plot_picker() +
    '<div class="card" id="verdict-card" style="margin-top:14px">'
    '<p id="overlap-headline">Checking the archive…</p>'
    '<div id="verdict" data-full="1"><div class="skeleton" '
    'aria-hidden="true"><div class="sk-stamp"></div>'
    '<div class="sk-line mid"></div><div class="sk-line"></div></div>'
    '<p class="sk-note">Checking papers against the archive…</p></div>'
    + _actions() + '</div></div><div class="tamper-col">'
    '<h3>Judge tamper test: change a paper, watch the stamp flip</h3>'
    '<p class="small">Tampering runs the same deterministic gate on a '
    'copy. The archive itself is never changed. Try it on a clean '
    'lot: move its coordinates onto an archive lot, or put a '
    'stranger\'s name on the deed, and PAPERS IN ORDER flips to '
    'DO NOT PAY. On AUSTIN-12, use the last button to '
    'fix all three faults at once.</p>'
    '<div class="tamper-row">'
    '<button id="tamper-onto" type="button" class="secondary">Tamper: '
    'move coordinates onto archive lot</button>'
    '<button id="tamper-seller" type="button" class="secondary">'
    'Tamper: deed seller becomes a stranger</button>'
    '<button id="tamper-consent" type="button" class="secondary">'
    'Tamper: delete co-owner consent</button>'
    '<button id="tamper-fix" type="button" class="secondary">Tamper: '
    'move clear + fix seller + add consent</button></div>'
    '<label for="tamper-coords">Or type your own boundary coordinates '
    '(feet)</label>'
    '<input id="tamper-coords" type="text" '
    'placeholder="(0,0) (100,0) (100,65) (0,65)">'
    '<div class="row"><button id="tamper-custom" type="button" '
    'class="secondary">Tamper with these coordinates</button></div>'
    '<p id="tamper-result" aria-live="polite"></p>'
    '<figure class="photo-plate surveyor">'
    '<img src="/assets/photos/surveyor.webp" width="900" height="624" '
    'loading="lazy" decoding="async" '
    'alt="A land surveyor looking through a total station on a '
    'tripod in brush">'
    '<figcaption>Papers in order still means your own surveyor on '
    'the ground, checking the boundary markers before payment.'
    '</figcaption></figure></div></div></section>')

EVIDENCE_BODY = (
    '<section><h2>Evidence for judges</h2>'
    '<p class="small">The same facts the JSON endpoint reports, '
    'readable on a phone. Raw JSON: <a href="/api/evidence">'
    '/api/evidence</a>.</p>'
    '<div id="evidence-body"><div class="skeleton" aria-hidden="true">'
    '<div class="sk-line mid"></div><div class="sk-line"></div>'
    '<div class="sk-line short"></div></div>'
    '<p class="sk-note">Pulling the evidence file…</p></div>'
    '%%RESET_BLOCK%%</section>')

PAGE_BODIES = {"/": HOME_BODY, "/papers": PAPERS_BODY,
               "/haggle": HAGGLE_BODY, "/verdict": VERDICT_BODY,
               "/evidence": EVIDENCE_BODY}


def _reset_block(mode):
    # No dead button in live Box mode: there is nothing to reset.
    if mode == "live":
        return ('<h3>Archive</h3><p class="small">Live Box mode: '
                'papers come from your Box folder and are not reset '
                'from here.</p>')
    return ('<h3>Demo archive</h3>'
            '<p class="small">The seeded demo is fictional. Resetting '
            'clears papers you added, reports and the haggle, and '
            'restores the two seeded lots.</p>'
            '<div class="row"><button type="button" class="secondary '
            'reset-demo">Reset seeded demo</button></div>'
            '<p class="status reset-status" role="status" '
            'aria-live="polite"></p>')


def _base_url(host):
    host = (host or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9.-]+(?::\d{1,5})?", host):
        host = "no-pay-yet-cav23.sprites.app"
    scheme = "http" if host.startswith(("localhost", "127.")) else "https"
    return f"{scheme}://{host}"


def render_page(path, host="", mode="seeded-demo"):
    key, title, description = PAGES[path]
    base = _base_url(host)
    canonical = base + path
    top_nav = "".join(
        f'<a href="{href}" data-plot-link'
        f'{" class=active aria-current=page" if item_key == key else ""}'
        f'>{label}</a>'
        for href, item_key, label, _icon in NAV_ITEMS)
    bottom_nav = "".join(
        f'<a href="{href}" data-plot-link'
        f'{" class=active aria-current=page" if item_key == key else ""}>'
        f'<svg width="22" height="22" viewBox="0 0 24 24" fill="none" '
        f'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
        f'stroke-linejoin="round" aria-hidden="true">{icon}</svg>'
        f'{label}</a>'
        for href, item_key, label, icon in NAV_ITEMS)
    intro = f"""<p class="problem">People pay for land that was
 already sold to someone else.</p>
 <p class="pitch">Before you pay, drop the seller's papers into Box.
 Your agent draws the lot from its survey coordinates<span
 class="pitch-detail">, compares it with every lot you have checked
 before, and stamps it <strong>DO NOT PAY</strong> if it sits on
 ground already in your archive, the names don't chain, or a paper
 is missing</span><span class="pitch-short"> and stamps it
 <strong>DO NOT PAY</strong> if that ground is already in your
 archive</span>. <span class="haggle-note">Haggle the
 price with Ms. Last Price too \u2014 a good price never overrides bad
 papers.</span></p>
 <div class="hero-actions"><a class="btn" data-plot-link
 href="/papers">Check the papers</a><a class="btn secondary"
 data-plot-link href="/haggle">Haggle the price</a></div>
 <div id="mode">{_esc(archive_label(mode))}</div>"""
    # Home: problem text sits in the hero grid beside the plat/stamp.
    # Inner pages keep the compact pitch in the header.
    header_intro = "" if path == "/" else intro
    body = (PAGE_BODIES[path]
            .replace("%%INTRO%%", f'<div class="hero-intro">{intro}</div>')
            .replace("%%RESET_BLOCK%%", _reset_block(mode)))
    return f'''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)}</title>
<meta name="description" content="{_esc(description)}">
<link rel="canonical" href="{_esc(canonical)}">
<meta name="theme-color" content="#171310">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="apple-touch-icon" href="/favicon.svg">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Fraunces:ital,opsz,wght@0,9..144,600;0,9..144,900;1,9..144,600&family=IBM+Plex+Mono:wght@400;600;700&display=swap" rel="stylesheet">
<meta property="og:type" content="website">
<meta property="og:site_name" content="No Pay Yet">
<meta property="og:title" content="{_esc(title)}">
<meta property="og:description" content="{_esc(description)}">
<meta property="og:url" content="{_esc(canonical)}">
<meta property="og:image" content="{_esc(base + '/og.png')}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{_esc(title)}">
<meta name="twitter:description" content="{_esc(description)}">
<meta name="twitter:image" content="{_esc(base + '/og.png')}">
<link rel="stylesheet" href="/assets/app.css?v=6">
</head><body class="page-{key}">
<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs><filter id="ink-rough"><feTurbulence type="fractalNoise" baseFrequency="0.9" numOctaves="2" result="n"/><feDisplacementMap in="SourceGraphic" in2="n" scale="1.6"/></filter></defs></svg>
<div class="app">
<header{" class=compact" if path != "/" else ""}>
 <div class="title-row">
  <a class="brand" href="/" data-plot-link>{LOGO_SVG}<span><h1>No Pay Yet</h1>
  <span class="desk-label">Land papers desk</span></span></a>
  <span class="where"><strong>Austin, Texas</strong><br>
  Survey · Deed · Title · Stamp</span>
 </div>
 {header_intro}
 <nav class="top-nav" aria-label="Main">{top_nav}</nav>
</header>
<main>{body}</main>
<footer><p>No Pay Yet compares papers against each other and your archive.
It never searches county records and nothing here is verified against
them. County records search, your own surveyor, and a title
professional, before payment.</p>
<p class="photo-credits">Photographs, via Wikimedia Commons:
<a href="https://commons.wikimedia.org/wiki/File:Precision_Farming_in_Minnesota_-_Natural_Colour.jpg">Minnesota farmland plots</a>
by NASA Earth Observatory, Jesse Allen (public domain);
<a href="https://commons.wikimedia.org/wiki/File:Legal_Contract_%26_Signature_-_Warm_Tones.jpg">contract and pen</a>
by Blogtrepreneur (<a href="https://creativecommons.org/licenses/by/2.0">CC BY 2.0</a>);
<a href="https://commons.wikimedia.org/wiki/File:Land_Surveyor.jpg">land surveyor</a>
by Random Guy of the Century (<a href="https://creativecommons.org/licenses/by-sa/3.0">CC BY-SA 3.0</a>).</p></footer>
</div>
<nav class="bottom-nav" aria-label="Main">{bottom_nav}</nav>
<script src="/assets/app.js?v=6" defer></script>
</body></html>'''


def render_404(host=""):
    base = _base_url(host)
    nav = "".join(
        f'<a class="link-card" href="{href}"><strong>{label}</strong>'
        f'</a>' for href, _k, label, _i in NAV_ITEMS)
    return f'''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Page not found — No Pay Yet</title>
<meta name="description" content="That page is not in the archive.">
<meta name="theme-color" content="#171310">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<meta property="og:title" content="Page not found — No Pay Yet">
<meta property="og:image" content="{_esc(base + '/og.png')}">
<link rel="stylesheet" href="/assets/app.css?v=6">
</head><body class="page-404"><svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs><filter id="ink-rough"><feTurbulence type="fractalNoise" baseFrequency="0.9" numOctaves="2" result="n"/><feDisplacementMap in="SourceGraphic" in2="n" scale="1.6"/></filter></defs></svg><div class="app">
<header><div class="title-row">
<a class="brand" href="/">{LOGO_SVG}<h1>No Pay Yet</h1></a>
<span class="where"><strong>Austin, Texas</strong><br>Survey · Deed · Title · Stamp</span></div></header>
<main><section><div class="stamp bad">DO NOT PAY</div>
<h2 style="margin-top:14px">That page is not in the archive</h2>
<p>The page you asked for does not exist here. Same rule as land:
if the paper is not in the file, do not pay for it.</p>
<div class="link-cards">{nav}</div>
</section></main></div>
<script src="/assets/app.js?v=6" defer></script>
</body></html>'''


APP_JS = r'''
const $=id=>document.getElementById(id);
let plots=[],currentReport=null,lastPrice=null,currentVerdict=null;
const params=new URLSearchParams(location.search);
let selectedPlot=params.get('plot')||sessionStorage.getItem('npy-plot')||'';
function fmtUSD(n){return '$'+Number(n||0).toLocaleString('en-US')}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function api(path,opts){
 const isGet=!opts||!opts.method||opts.method==='GET';
 for(let attempt=0;;attempt++){
  try{const r=await fetch(path,opts);
   const d=await r.json().catch(()=>({}));
   if(!r.ok)throw new Error(d.error||('HTTP '+r.status));return d}
  catch(e){if(!isGet||attempt>=1||e.message.startsWith('HTTP'))throw e;
   await new Promise(res=>setTimeout(res,800))}}}
function setStatus(msg){const el=$('status');if(el)el.textContent=msg}
function syncPlotLinks(){
 document.querySelectorAll('[data-plot-link]').forEach(a=>{
  const url=new URL(a.getAttribute('href'),location.origin);
  if(selectedPlot)url.searchParams.set('plot',selectedPlot);
  a.href=url.pathname+url.search})}
function renderHaggle(lp){
 if(!lp)return;lastPrice=lp;
 if(!$('haggle-price'))return;
 $('haggle-asking').textContent=fmtUSD(lp.asking_price);
 const locked=lp.status==='deal'&&lp.agreed_price;
 $('haggle-price-label').textContent=locked?'Agreed price (locked)':"Her price now";
 $('haggle-price').textContent=fmtUSD(locked?lp.agreed_price:lp.current_price);
 $('haggle-status').textContent=locked
  ?`DEAL locked at ${fmtUSD(lp.agreed_price)} — saved ${fmtUSD(lp.saved_vs_asking)} from asking. Now check the papers stamp before paying.`
  :lp.status==='closed'
   ?'The seller has closed this haggle. Start again and make a fair case.'
   :`Haggling, round ${lp.round} — no agreed price locked yet. Argue well, then press DEAL.`;
 if(lp.reply)$('haggle-reply').textContent=lp.reply;
 const fill=$('patience-fill');
 if(fill){fill.style.transform='scaleX('+(Math.max(0,Math.min(100,lp.patience))/100)+')';
  fill.classList.toggle('low',lp.patience<=30);
  $('patience-meter').setAttribute('aria-valuenow',lp.patience)}
 const agreed=$('haggle-agreed');
 if(agreed){if(locked){agreed.hidden=false;
   agreed.innerHTML=`<strong>Price vs papers:</strong> agreed ${esc(fmtUSD(lp.agreed_price))} with Ms. Last Price. The verdict still decides whether money moves — a good price does not fix bad papers.`}
  else agreed.hidden=true}
 const hist=$('haggle-history');
 if(hist){hist.innerHTML=(lp.history&&lp.history.length)
  ?lp.history.map(h=>`<li><span class="said">You:</span> ${esc(h.said)}<br><span class="said">Ms. Last Price:</span> ${esc(h.reply)}<br><span class="small">Price after round ${esc(h.round)}: ${esc(fmtUSD(h.price))}</span></li>`).join('')
  :'<li class="small">No rounds yet. Say hello and argue well.</li>'}
 $('haggle-send').disabled=lp.status!=='haggling';
 $('haggle-input').disabled=lp.status!=='haggling';
 $('haggle-deal').disabled=lp.status!=='haggling';
}
function clipPoly(subject,clip){
 const signed=clip.reduce((a,c,i)=>a+c[0]*clip[(i+1)%clip.length][1]-clip[(i+1)%clip.length][0]*c[1],0);
 const cp=signed<0?[...clip].reverse():clip;
 const inside=(p,a,b)=>(b[0]-a[0])*(p[1]-a[1])-(b[1]-a[1])*(p[0]-a[0])>=0;
 const cross=(p,q,a,b)=>{const dx=q[0]-p[0],dy=q[1]-p[1],ex=b[0]-a[0],ey=b[1]-a[1];
  const den=dx*ey-dy*ex;if(!den)return q;
  const t=((a[0]-p[0])*ey-(a[1]-p[1])*ex)/den;return[p[0]+t*dx,p[1]+t*dy]};
 let out=[...subject];
 for(let i=0;i<cp.length;i++){const a=cp[i],b=cp[(i+1)%cp.length];
  const inp=out;out=[];if(!inp.length)break;
  let prev=inp[inp.length-1];
  for(const cur of inp){
   if(inside(cur,a,b)){if(!inside(prev,a,b))out.push(cross(prev,cur,a,b));out.push(cur)}
   else if(inside(prev,a,b))out.push(cross(prev,cur,a,b));
   prev=cur}}
 return out}
function drawMap(selected){
 const map=$('map');if(!map)return;
 const all=plots.filter(p=>p.coordinates&&p.coordinates.length);
 if(!all.length){map.innerHTML='<text x="50" y="30" text-anchor="middle" font-size="4" font-family="Fraunces,Georgia,serif" font-weight="900" fill="#4c402c">No survey coordinates</text><text x="50" y="36" text-anchor="middle" font-size="3.2" font-family="IBM Plex Mono,monospace" fill="#7a6a4c">in the archive yet — add a survey paper</text>';return}
 let minx=1e9,miny=1e9,maxx=-1e9,maxy=-1e9;
 all.forEach(p=>p.coordinates.forEach(([x,y])=>{minx=Math.min(minx,x);miny=Math.min(miny,y);
  maxx=Math.max(maxx,x);maxy=Math.max(maxy,y)}));
 const pad=Math.max(6,(maxx-minx)*0.1),sx=100/(maxx-minx+pad*2),sy=62/(maxy-miny+pad*2),sc=Math.min(sx,sy);
 const X=x=>((x-minx+pad)*sc).toFixed(1),Y=y=>(62-(y-miny+pad)*sc).toFixed(1);
 let svg='<defs><pattern id="hatch" width="2.4" height="2.4" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="2.4" height="2.4" fill="rgba(192,39,26,.30)"/><line x1="0" y1="0" x2="0" y2="2.4" stroke="#8f1a10" stroke-width="1"/></pattern></defs>';
 // engraved contour lines, copied from the old plat sheets
 for(let i=0;i<7;i++){const y0=4+i*9;
  svg+=`<path d="M-2 ${y0} C 18 ${y0-5}, 34 ${y0+5}, 52 ${y0-2} S 84 ${y0+4}, 102 ${y0-4}" fill="none" stroke="rgba(76,64,44,.20)" stroke-width="0.35"/>`}
 for(let gx=10;gx<100;gx+=10)svg+=`<line x1="${gx}" y1="0" x2="${gx}" y2="62" stroke="rgba(76,64,44,.14)" stroke-width="0.3"/>`;
 for(let gy=10;gy<62;gy+=10)svg+=`<line x1="0" y1="${gy}" x2="100" y2="${gy}" stroke="rgba(76,64,44,.14)" stroke-width="0.3"/>`;
 // north arrow + scale note, like a filed plat
 // scale bar, bottom left, like the deed's chain scale
 svg+='<g font-family="IBM Plex Mono,monospace" fill="#4c402c">';
 for(let i=0;i<5;i++)svg+=`<rect x="${2.5+i*4}" y="57.6" width="4" height="1.5" fill="${i%2?'none':'#221a10'}" stroke="#221a10" stroke-width="0.35"/>`;
 svg+='<text x="2.5" y="56.2" font-size="2.7">0</text><text x="20.5" y="56.2" font-size="2.7">feet, from the survey</text></g>';
 // archive lots first (dashed), selected lot on top (solid ink)
 const ordered=[...all].sort((a,b)=>(a.plot_id===selected)-(b.plot_id===selected));
 ordered.forEach(p=>{
  const pts=p.coordinates.map(([x,y])=>X(x)+','+Y(y)).join(' ');
  const sel=p.plot_id===selected;
  svg+=`<polygon points="${pts}" fill="${sel?'rgba(39,75,130,.10)':'rgba(122,106,76,.10)'}" stroke="${sel?'#221a10':'#7a6a4c'}" stroke-width="${sel?1.5:0.8}" ${sel?'':'stroke-dasharray="2.6 1.7"'} stroke-linejoin="round"><title>${esc(p.plot_id)} — ${esc(p.stamp)}</title></polygon>`;
  if(sel)svg+=`<polygon points="${pts}" fill="none" stroke="#274b82" stroke-width="0.45" transform="translate(0.7,0.7)" stroke-linejoin="round" opacity="0.65"/>`});
 // hatched overlap + big % callout: the wow, on the plat itself
 all.forEach(p=>{if(p.plot_id!==selected)return;
  (p._overlaps||[]).forEach(o=>{const q=all.find(z=>z.plot_id===o.plot_id);
   if(!q)return;
   const inter=clipPoly(p.coordinates,q.coordinates);
   if(inter.length>=3){
    svg+=`<polygon points="${inter.map(([x,y])=>X(x)+','+Y(y)).join(' ')}" fill="url(#hatch)" stroke="#8f1a10" stroke-width="1.2"><title>Overlap with ${esc(o.plot_id)}</title></polygon>`;
    if(o.overlap_pct_of_this_plot>=1){
     const cx=inter.reduce((a,c)=>a+c[0],0)/inter.length;
     const cy=inter.reduce((a,c)=>a+c[1],0)/inter.length;
     svg+=`<g text-anchor="middle" style="paint-order:stroke" stroke="#e8dcbf" stroke-width="1.8"><text x="${X(cx)}" y="${(parseFloat(Y(cy))-2.5).toFixed(1)}" font-size="12" font-weight="900" font-family="Fraunces,Georgia,serif" fill="#c0271a">${esc(o.overlap_pct_of_this_plot)}%</text><text x="${X(cx)}" y="${(parseFloat(Y(cy))+2.2).toFixed(1)}" font-size="3" font-family="IBM Plex Mono,monospace" fill="#8f1a10">same ground</text></g>`}}})});
 ordered.forEach((p,idx)=>{
  p.coordinates.forEach(([x,y])=>{svg+=`<rect x="${(parseFloat(X(x))-1).toFixed(1)}" y="${(parseFloat(Y(y))-1).toFixed(1)}" width="2" height="2" fill="#e8dcbf" stroke="#221a10" stroke-width="0.6"/>`});
  const cx=p.coordinates.reduce((a,c)=>a+c[0],0)/p.coordinates.length;
  const cy=p.coordinates.reduce((a,c)=>a+c[1],0)/p.coordinates.length;
  const sel=p.plot_id===selected;
  // keep labels off the hatched middle: selected lot label sits high,
  // archive lot label sits low
  const ly=parseFloat(Y(cy))+(sel?-12.5:14.5);
  const lx=parseFloat(X(cx))+(sel?5:-9);
  svg+=`<text x="${lx.toFixed(1)}" y="${ly.toFixed(1)}" text-anchor="middle" font-size="4.3" font-weight="900" font-family="Fraunces,Georgia,serif" fill="${sel?'#221a10':'#7a6a4c'}" stroke="#e8dcbf" stroke-width="1.2" paint-order="stroke">${esc(p.plot_id)}${sel?' — this lot':' — in archive'}</text>`});
 map.innerHTML=svg;
}
const PAPER_ROWS=[
 ['survey_plan','Land survey','Boundary coordinates that draw the lot'],
 ['deed','Deed','Who is selling, and to whom'],
 ['__title__','Title paper','Title policy, title commitment, county record or ownership certificate'],
 ['co_owner_consent','Co-owner consent','Needed when the land is co-owned'],
 ['seller_id','Seller ID','Name on the ID must match the deed'],
 ['purchase_receipt','Purchase receipt','Issued when money moves, not before']];
const TITLE_TYPES=['title_policy','title_commitment','county_record','ownership_certificate'];
function paperChecklist(v){
 const el=$('paper-checklist');if(!el)return;
 const byType={};
 v.papers.forEach(p=>{if(!byType[p.doc_type])byType[p.doc_type]=p});
 const title=v.papers.find(p=>TITLE_TYPES.includes(p.doc_type));
 el.innerHTML=PAPER_ROWS.map(([type,name,why])=>{
  const paper=type==='__title__'?title:byType[type];
  const label=type==='__title__'&&paper
   ?'Title paper ('+paper.doc_type.replaceAll('_',' ')+')':name;
  const kind=(v.plot.title_kind||'').toLowerCase();
  const coOwned=/co-?owned|joint tenant|tenants in common|community property|heirs/.test(kind)||!!v.plot.co_owner_name;
  const notNeeded=!paper&&((type==='co_owner_consent'&&title&&!coOwned)||type==='purchase_receipt');
  const state=paper?'In bundle':notNeeded?(type==='purchase_receipt'?'Issued at payment':'Not needed — sole owner'):'Not in bundle';
  const whyText=notNeeded&&type==='co_owner_consent'?'Title paper shows a sole owner':why;
  return `<div class="paper-row">`+
   `<span class="paper-mark ${paper||notNeeded?'yes':'no'}" aria-hidden="true">${paper?'\u2713':notNeeded?'\u2013':'\u00d7'}</span>`+
   `<span class="paper-main"><span class="paper-name">${esc(label)}</span><br>`+
   `<span class="paper-file">${paper?esc(paper.source_name):esc(whyText)}</span></span>`+
   `<span class="paper-state ${paper||notNeeded?'yes':'no'}">${state}</span></div>`;
 }).join('');
}
async function showVerdict(){
 const sel=$('plot');
 const id=(sel&&sel.value)||selectedPlot;
 if(!id){if($('overlap-headline'))$('overlap-headline').textContent='No lot in the archive yet. Add a seller paper first.';return}
 selectedPlot=id;sessionStorage.setItem('npy-plot',id);syncPlotLinks();
 const card=$('verdict-card');if(card)card.classList.add('checking');
 let v;try{v=await api('/api/plot/'+encodeURIComponent(id))}
 finally{if(card)card.classList.remove('checking')}
 currentVerdict=v;
 const p=plots.find(z=>z.plot_id===id);if(p)p._overlaps=v.overlaps;
 drawMap(id);
 const bigOverlaps=v.overlaps.filter(o=>o.overlap_pct_of_this_plot>=1);
 const tinyOverlaps=v.overlaps.filter(o=>o.overlap_pct_of_this_plot<1);
 if($('overlap-headline'))$('overlap-headline').innerHTML=bigOverlaps.length
  ?bigOverlaps.map(o=>`<strong>Overlap: ${esc(o.overlap_pct_of_this_plot)}% of ${esc(id)} (${esc(o.overlap_sqft)} sq ft) sits on ${esc(o.plot_id)}</strong> already in the archive. Same ground, second seller.`).join('<br>')
  :tinyOverlaps.length
   ?`<strong>No real overlap:</strong> ${esc(id)} touches ${tinyOverlaps.map(o=>esc(o.plot_id)+' by '+esc(o.overlap_sqft)+' sq ft ('+esc(o.overlap_pct_of_this_plot)+'%)').join(', ')} — under 1%, likely a survey rounding edge. Your surveyor should confirm the boundary markers.`
   :`<strong>No overlap:</strong> ${esc(id)} does not sit on any lot already in the archive.`;
 const cls=v.stamp==='DO NOT PAY'?'bad':v.stamp==='CHECK FIRST'?'warn':'ok';
 const ps=$('plat-stamp');
 if(ps){ps.textContent=v.stamp;ps.className='plat-stamp stamp '+cls;
  ps.style.animation='none';void ps.offsetWidth;ps.style.animation=''}
 if($('cart-lot'))$('cart-lot').textContent=id;
 if($('cart-loc'))$('cart-loc').textContent=v.plot.location||'Location not on papers';
 if($('cart-price'))$('cart-price').textContent=v.plot.price_usd?fmtUSD(v.plot.price_usd):'No price on papers';
 const price=v.plot.price_usd?'$'+Number(v.plot.price_usd).toLocaleString('en-US'):'Not on papers';
 if(v.last_price)renderHaggle(v.last_price);
 const hv=$('haggle-verdict');
 if(hv)hv.innerHTML=`<p class="price-vs-papers"><strong>Papers stamp for ${esc(id)}:</strong> <span class="${cls}"><strong>${esc(v.stamp)}</strong></span>${v.hard_flags.length?' — '+esc(v.hard_flags[0]):''} <a data-plot-link href="/verdict?plot=${encodeURIComponent(id)}">Full verdict</a></p>`;
 paperChecklist(v);
 const consentBtn=$('tamper-consent');
 if(consentBtn)consentBtn.disabled=!v.papers.some(p=>p.doc_type==='co_owner_consent');
 const ontoBtn=$('tamper-onto');
 if(ontoBtn)ontoBtn.disabled=plots.length<2||!v.plot.coordinates.length;
 const box=$('verdict');if(!box)return;
 const full=box.dataset.full==='1';
 const agreedRow=v.agreed_price
  ?`<div class="detail-row"><span class="k">Agreed price (Last Price)</span><span class="v">${esc(fmtUSD(v.agreed_price))}</span></div>`:'';
 const priceVsPapers=v.price_vs_papers
  ?`<p class="price-vs-papers"><strong>Price vs papers:</strong> ${esc(v.price_vs_papers)}</p>`:'';
 box.innerHTML=
  `<div class="stamp ${cls}">${esc(v.stamp)}</div>`+
  priceVsPapers+
  `<div class="detail-rows">`+
  `<div class="detail-row"><span class="k">Lot</span><span class="v">${esc(id)}</span></div>`+
  `<div class="detail-row"><span class="k">Location</span><span class="v">${esc(v.plot.location||'Not on papers')}</span></div>`+
  `<div class="detail-row"><span class="k">Seller</span><span class="v">${esc(v.plot.seller||'Not named')}</span></div>`+
  `<div class="detail-row"><span class="k">Asking price</span><span class="v">${esc(price)}</span></div>`+
  agreedRow+
  `<div class="detail-row"><span class="k">Drawn size</span><span class="v">${esc(v.plot.computed_area_sqft??'—')} sq ft</span></div>`+
  `<div class="detail-row"><span class="k">Papers checked</span><span class="v">${v.papers.length}</span></div>`+
  `</div>`+
  (v.hard_flags.length?'<ul class="flags">'+(full?v.hard_flags:v.hard_flags.slice(0,3)).map(f=>'<li>'+esc(f)+'</li>').join('')+'</ul>':'')+
  (!full&&v.hard_flags.length>3?`<p class="small">+${v.hard_flags.length-3} more reasons on the <a href="/verdict?plot=${encodeURIComponent(id)}">verdict page</a>.</p>`:'')+
  (v.warnings.length?'<p class="small">'+(full?'Warnings:':'Check first because:')+'</p><ul class="flags">'+v.warnings.map(f=>'<li>'+esc(f)+'</li>').join('')+'</ul>':'')+
  `<p class="next-step"><strong>Next step:</strong> ${esc(v.next_step)}</p>`+
  (full?'':`<div class="row"><a class="btn secondary" href="/verdict?plot=${encodeURIComponent(id)}">Full verdict</a><a class="btn secondary" href="/papers?plot=${encodeURIComponent(id)}">Papers</a><a class="btn secondary" href="/haggle?plot=${encodeURIComponent(id)}">Haggle price</a></div>`);
}
function renderPlotOptions(filter){
 const sel=$('plot');if(!sel)return plots;
 const q=(filter||'').trim().toLowerCase();
 const shown=plots.filter(p=>!q||[p.plot_id,p.location||'',p.stamp,p.seller||'']
  .join(' ').toLowerCase().includes(q));
 const prev=sel.value||selectedPlot;
 sel.innerHTML=shown.length
  ?shown.map(p=>`<option value="${esc(p.plot_id)}">${esc(p.plot_id)} — ${esc(p.stamp)}</option>`).join('')
  :'<option value="">No lot matches that search</option>';
 if(shown.some(p=>p.plot_id===prev))sel.value=prev;
 return shown;
}
async function refresh(keep){
 const ev=await api('/api/evidence');
 if($('mode'))$('mode').textContent=ev.archive_label+(ev.mode==='live'
  ?' Box token never enters this Sprite: the Sprites connector gateway attaches it.'
  :' Set BOX_CONNECTION_ID on the Sprite for live Box mode.');
 if(ev.last_price)renderHaggle(ev.last_price);
 plots=await api('/api/plots');
 const sel=$('plot');
 renderPlotOptions($('plot-search')?$('plot-search').value:'');
 const want=keep||selectedPlot;
 if(sel){
  if(plots.some(p=>p.plot_id===want)&&[...sel.options].some(o=>o.value===want))sel.value=want;
  else if(sel.value){
   const ranked=[...plots].sort((a,b)=>(b.max_overlap_pct-a.max_overlap_pct)
    ||(b.hard_flag_count-a.hard_flag_count)
    ||a.plot_id.localeCompare(b.plot_id));
   if(ranked.length&&[...sel.options].some(o=>o.value===ranked[0].plot_id))sel.value=ranked[0].plot_id;}
  selectedPlot=sel.value||selectedPlot;
 }else if(!plots.some(p=>p.plot_id===selectedPlot)&&plots.length){
  selectedPlot=[...plots].sort((a,b)=>(b.max_overlap_pct-a.max_overlap_pct)
   ||(b.hard_flag_count-a.hard_flag_count))[0].plot_id}
 syncPlotLinks();
 await showVerdict();
 if($('evidence-body'))await loadEvidence(ev);
}
async function loadEvidence(ev){
 ev=ev||await api('/api/evidence');
 const stamps=Object.entries(ev.stamps||{});
 $('evidence-body').innerHTML=
  `<div class="card"><p><strong>Mode:</strong> ${esc(ev.mode)}<br>`+
  `<strong>Archive:</strong> ${esc(ev.archive_label)}<br>`+
  `<strong>Verified against county records:</strong> ${ev.registry_verified?'yes':'no, never'}<br>`+
  `<strong>Box connected:</strong> ${ev.box_connected?'yes, through the Sprites gateway':'no, seeded demo'}<br>`+
  `<strong>Authorization header sent by app:</strong> ${ev.authorization_header_sent_by_app?'yes':'no'}<br>`+
  `<strong>Lots / papers:</strong> ${esc(ev.archive_plot_count)} / ${esc(ev.paper_count)}</p>`+
  `<p class="hash">Papers fingerprint: ${esc(ev.deterministic_gate.papers_fingerprint)}</p></div>`+
  `<div class="ev-block"><h3>Stamps in the archive</h3><table><thead><tr><th>Lot</th><th>Stamp</th></tr></thead><tbody>`+
  stamps.map(([id,stamp])=>`<tr><td><a href="/verdict?plot=${encodeURIComponent(id)}">${esc(id)}</a></td><td><strong>${esc(stamp)}</strong></td></tr>`).join('')+
  `</tbody></table></div>`+
  `<div class="ev-block ev-wide"><h3>The deterministic gate</h3><p class="small">Deterministic: ${ev.deterministic_gate.deterministic?'yes':'no'} · Model used: ${ev.deterministic_gate.model_used?'yes':'no'} · Override available: ${ev.deterministic_gate.override_available?'yes':'no'}</p>`+
  `<table><thead><tr><th>Rule</th><th>Stamp</th><th>What fires it</th></tr></thead><tbody>`+
  ev.deterministic_gate.rules.map(r=>`<tr><td>${esc(r.id)}</td><td>${esc(r.stamp)}</td><td>${esc(r.rule)}</td></tr>`).join('')+
  `</tbody></table></div>`+
  `<div class="ev-block"><h3>Last Price module</h3><p>Asking ${esc(fmtUSD(ev.last_price.asking_price))} · now ${esc(fmtUSD(ev.last_price.current_price))}`+
  (ev.last_price.agreed_price?` · agreed <strong>${esc(fmtUSD(ev.last_price.agreed_price))}</strong>`:' · no agreed price locked')+
  `<br><span class="small">${esc(ev.last_price.input_mode)} — ${esc(ev.last_price.voice_note)}</span></p>`+
  `<h3>Judge tamper test</h3><p class="small">${esc(ev.judge_tamper)}. Try it on the <a href="/verdict">verdict page</a>.</p>`+
  `<p class="small">${esc(ev.registry_disclaimer)}</p></div>`;
}
function busy(btn,fn){return async(...args)=>{
 if(btn.disabled)return;btn.disabled=true;btn.classList.add('is-busy');
 btn.setAttribute('aria-busy','true');
 try{await fn(...args)}finally{btn.classList.remove('is-busy');
  btn.removeAttribute('aria-busy');
  btn.disabled=btn.id.startsWith('haggle-')&&lastPrice&&lastPrice.status!=='haggling'}}}
const CLEAN_BUNDLE=[
'doc_type,plot_id,location,seller,buyer,title_holder,title_no,title_kind,co_owner_name,signatories,surveyor,surveyor_license,coordinates,area_sqft,price_usd,doc_date',
'survey_plan,AUSTIN-4,"Hyde Park, Lot 4, Austin, Texas",,,,,,,,K. Patel,TX-2041,"(200,0) (300,0) (300,65) (200,65)",6500,,2026-11-02',
'title_policy,AUSTIN-4,"Hyde Park, Lot 4, Austin, Texas",,,Thompson Family,TRAVIS-2020-7712,co-owned,Thompson,,,,,,,2020-05-19',
'deed,AUSTIN-4,,Thompson Family,To Be Completed,,,,,,,,,,520000,2026-12-01',
'co_owner_consent,AUSTIN-4,,,,,,,Thompson,"Mr J. Thompson; Mrs L. Thompson; Mr M. Thompson",,,,,,2026-11-28',
'seller_id,AUSTIN-4,,Thompson Family,,,,,,,,,,,,2026-11-28',
'purchase_receipt,AUSTIN-4,,Thompson Family,To Be Completed,,,,,,,,,,520000,2026-12-01'].join('\n');
function bind(){
 const sel=$('plot');
 if(sel)sel.onchange=()=>{currentReport=null;
  if($('upload'))$('upload').disabled=true;setStatus('');
  showVerdict().catch(e=>setStatus(e.message))};
 const search=$('plot-search');
 if(search)search.oninput=()=>{
  const shown=renderPlotOptions(search.value);
  if(shown.length)showVerdict().catch(e=>setStatus(e.message));
  else{if($('overlap-headline'))$('overlap-headline').innerHTML='<strong>No lot matches that search.</strong> Clear it to see every lot.';
   if($('verdict'))$('verdict').innerHTML='';setStatus('No lot matches that search.')}};
 if($('sync'))$('sync').onclick=busy($('sync'),async()=>{
  setStatus('Syncing from Box…');
  try{const d=await api('/api/sync/box',{method:'POST'});
   setStatus(`Synced: ${d.files_seen} files seen, ${d.papers_created} new papers.`);
   await refresh()}catch(e){setStatus(e.message)}});
 if($('add'))$('add').onclick=busy($('add'),async()=>{
  const st=$('add-status');
  try{
   if(!$('paper').value.trim()){st.textContent='Paste the paper text first, or load the clean sample bundle.';return}
   const d=await api('/api/papers',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({filename:$('fname').value,content_text:$('paper').value})});
   const plotId=d.papers[0]&&d.papers[0].plot_id;
   if(!d.created){st.textContent='That exact paper is already in the archive — nothing new added. Opening its verdict…'}
   else st.textContent=`Added ${d.created} paper(s). Checking against the archive…`;
   sessionStorage.setItem('npy-plot',plotId||'');
   location.href='/verdict?plot='+encodeURIComponent(plotId||'');
  }catch(e){st.textContent=e.message}});
 if($('sample-clean'))$('sample-clean').onclick=()=>{
  $('fname').value='clean-lot-bundle.csv';$('paper').value=CLEAN_BUNDLE;
  $('add-status').textContent='Clean AUSTIN-4 sample loaded. Press “Check this paper”.'};
 const file=$('paper-file');
 if(file)file.onchange=async()=>{
  const f=file.files[0];if(!f)return;
  if(!/\.(txt|md|csv|json)$/i.test(f.name)){$('add-status').textContent='That file type cannot be read here yet. Type the key fields from it (lot or parcel, seller, title holder, coordinates) into the paper text box, or drop it in the Box folder and sync.';file.value='';return}
  if(f.size>2*1024*1024){$('add-status').textContent='That file is over 2 MB. Paste the paper text instead.';return}
  $('fname').value=f.name;$('paper').value=await f.text();
  $('add-status').textContent=`Loaded ${f.name}. Press “Check this paper”.`};
 if($('report'))$('report').onclick=busy($('report'),async()=>{try{
   const d=await api('/api/report',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({plot_id:$('plot').value})});
   currentReport=d.report_id;$('upload').disabled=false;
   $('status').innerHTML='Verdict built: <a href="/report/'+esc(d.report_id)+'">open the stamped verdict</a> · <a href="/api/report/'+esc(d.report_id)+'">packet JSON</a>';
  }catch(e){setStatus(e.message)}});
 if($('upload'))$('upload').onclick=busy($('upload'),async()=>{
  if(!currentReport){setStatus('Build the stamped verdict first.');return}
  try{const d=await api('/api/report/'+currentReport+'/upload-box',{method:'POST'});
   setStatus('Saved to Box: '+d.box_uploads.map(u=>u.filename).join(', '));
  }catch(e){setStatus(e.message)}});
 document.querySelectorAll('.reset-demo').forEach(btn=>{
  btn.onclick=busy(btn,async()=>{
   if(!confirm('Reset the seeded demo? Added papers, reports and the haggle will be cleared.'))return;
   const st=document.querySelector('.reset-status');
   try{await api('/api/reset',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    sessionStorage.removeItem('npy-plot');selectedPlot='';
    if(st)st.textContent='Demo reset to the seeded archive.';
    await refresh()}catch(e){if(st)st.textContent=e.message}})});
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
 if($('tamper-onto'))$('tamper-onto').onclick=()=>tamper({action:'move_onto_archive'});
 if($('tamper-seller'))$('tamper-seller').onclick=()=>tamper({seller:'A Stranger With No Paper Trail'});
 if($('tamper-consent'))$('tamper-consent').onclick=()=>tamper({remove_doc_type:'co_owner_consent'});
 if($('tamper-fix'))$('tamper-fix').onclick=async()=>{
  const v=currentVerdict||await api('/api/plot/'+encodeURIComponent($('plot').value));
  tamper({action:'move_clear',
   seller:v.plot.title_holder||v.plot.seller||'Miller Family',
   add_co_owner_consent:true})};
 if($('tamper-custom'))$('tamper-custom').onclick=()=>{
  const pts=[...$('tamper-coords').value.matchAll(/\(\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*\)/g)]
   .map(m=>[parseFloat(m[1]),parseFloat(m[2])])
   .filter(([x,y])=>Number.isFinite(x)&&Number.isFinite(y));
  if(pts.length<3){$('tamper-result').textContent='Type at least 3 corners like (0,0) (100,0) (100,65) (0,65).';return}
  tamper({coordinates:pts})};
 async function hagglePost(path,payload){
  const d=await api(path,{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify(payload||{})});
  if(d.last_price)renderHaggle(d.last_price);
  else if(d.module)renderHaggle(d);
  await showVerdict().catch(()=>{});
  return d}
 if($('haggle-send'))$('haggle-send').onclick=busy($('haggle-send'),async()=>{
  const text=$('haggle-input').value.trim();
  if(!text){$('haggle-reply').textContent='Say something first.';return}
  try{await hagglePost('/api/haggle',{text});$('haggle-input').value=''}
  catch(e){$('haggle-reply').textContent=e.message}});
 if($('haggle-input'))$('haggle-input').addEventListener('keydown',e=>{
  if(e.key==='Enter'){e.preventDefault();$('haggle-send').click()}});
 if($('haggle-deal'))$('haggle-deal').onclick=busy($('haggle-deal'),async()=>{
  try{await hagglePost('/api/haggle/deal',{})}
  catch(e){$('haggle-reply').textContent=e.message}});
 if($('haggle-reset'))$('haggle-reset').onclick=busy($('haggle-reset'),async()=>{
  try{await hagglePost('/api/haggle/reset',{});$('haggle-input').value=''}
  catch(e){$('haggle-reply').textContent=e.message}});
 document.querySelectorAll('[data-chip]').forEach(chip=>{
  chip.onclick=()=>{$('haggle-input').value=chip.dataset.chip;
   $('haggle-input').focus()}});
}
bind();
syncPlotLinks();
refresh().catch(e=>{setStatus(e.message);
 const ev=$('evidence-body');if(ev)ev.innerHTML='<p>'+esc(e.message)+'</p>'});
'''


# --------------------------------------------------------------------------
# HTTP handler
# --------------------------------------------------------------------------

def make_handler(store, box):
    config = store.config

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        _head = False

        def log_message(self, *args):
            pass

        def _send(self, status, body, content_type="application/json",
                  extra_headers=None):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False,
                                  allow_nan=False).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(status)
            self.send_header("Connection", "close")
            self.close_connection = True
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self' 'unsafe-inline' "
                "https://fonts.googleapis.com; "
                "font-src https://fonts.gstatic.com; "
                "script-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                "base-uri 'none'; frame-ancestors 'none'")
            if content_type.startswith(("text/html", "application/json")):
                self.send_header("Cache-Control", "no-store")
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if not self._head:
                self.wfile.write(body)
                self.wfile.flush()

        def _redirect(self, location):
            self.send_response(301)
            self.send_header("Connection", "close")
            self.close_connection = True
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _json_body(self):
            raw_length = self.headers.get("Content-Length")
            try:
                length = int(raw_length) if raw_length else 0
            except ValueError:
                raise ValueError("bad Content-Length")
            if length < 0:
                raise ValueError("bad Content-Length")
            if length > MAX_BODY:
                raise ValueError("request too large")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                raise ValueError("request body must be valid JSON")
            if not isinstance(body, dict):
                raise ValueError("request body must be a JSON object")
            return body

        def do_HEAD(self):
            self._head = True
            self.do_GET()

        def _method_not_allowed(self):
            return self._send(405, {"error": "method not allowed"},
                              extra_headers={"Allow": "GET, HEAD, POST"})

        do_PUT = _method_not_allowed
        do_DELETE = _method_not_allowed
        do_PATCH = _method_not_allowed
        do_OPTIONS = _method_not_allowed

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            host = self.headers.get("Host", "")
            try:
                if path != "/" and path.endswith("/") and \
                        path.rstrip("/") in PAGES:
                    return self._redirect(path.rstrip("/"))
                if path in PAGES:
                    return self._send(
                        200, render_page(path, host, config.mode),
                                      "text/html; charset=utf-8")
                if path == "/assets/app.css":
                    return self._send(
                        200, APP_CSS, "text/css; charset=utf-8",
                        {"Cache-Control": "public, max-age=3600"})
                if path in PHOTO_ASSETS:
                    data = photo_bytes(path)
                    if data is None:
                        return self._send(404, {"error": "not found"})
                    return self._send(
                        200, data, "image/webp",
                        {"Cache-Control": "public, max-age=86400"})
                if path == "/assets/app.js":
                    return self._send(
                        200, APP_JS, "text/javascript; charset=utf-8",
                        {"Cache-Control": "public, max-age=3600"})
                if path in ("/favicon.svg", "/favicon.ico"):
                    return self._send(200, FAVICON_SVG, "image/svg+xml",
                                      {"Cache-Control":
                                       "public, max-age=86400"})
                if path == "/og.png":
                    return self._send(200, og_png(), "image/png",
                                      {"Cache-Control":
                                       "public, max-age=86400"})
                if path == "/robots.txt":
                    return self._send(
                        200, "User-agent: *\nAllow: /\n"
                        f"Sitemap: {_base_url(host)}/sitemap.xml\n",
                        "text/plain; charset=utf-8")
                if path == "/sitemap.xml":
                    base = _base_url(host)
                    urls = "".join(
                        f"<url><loc>{_esc(base + page)}</loc></url>"
                        for page in PAGES)
                    return self._send(
                        200, '<?xml version="1.0" encoding="UTF-8"?>'
                        '<urlset xmlns="http://www.sitemaps.org/schemas/'
                        f'sitemap/0.9">{urls}</urlset>',
                        "application/xml; charset=utf-8")
                if path == "/api/health":
                    return self._send(200, {
                        "ok": True, "app": "No Pay Yet",
                        "mode": config.mode,
                        "pages": list(PAGES),
                        "archive_label": archive_label(config.mode),
                        "registry_verified": False})
                if path == "/api/plots":
                    return self._send(200, store.plots())
                if path == "/api/haggle":
                    return self._send(200, store.last_price_view())
                if path.startswith("/api/plot/"):
                    plot_id = urllib.parse.unquote(path[len("/api/plot/"):])
                    verdict = store.verdict(plot_id)
                    if verdict is None:
                        return self._send(404, {"error": "unknown lot"})
                    return self._send(200, verdict)
                if path == "/api/evidence":
                    plots = store.plots()
                    return self._send(200, {
                        "app": "No Pay Yet",
                        "mode": config.mode,
                        "seeded_demo": config.mode != "live",
                        "demo_reset_available": config.mode != "live",
                        "pages": list(PAGES),
                        "archive_label": archive_label(config.mode),
                        "registry_verified": False,
                        "registry_disclaimer": REGISTRY_DISCLAIMER,
                        "deterministic_gate": {
                            "deterministic": True, "model_used": False,
                            "override_available": False,
                            "rules": list(GATE_RULES),
                            "papers_fingerprint": papers_fingerprint(
                                store.state["papers"])},
                        "last_price": {
                            **store.last_price_view(),
                            "endpoints": {
                                "haggle": "POST /api/haggle {text}",
                                "deal": "POST /api/haggle/deal",
                                "reset": "POST /api/haggle/reset",
                                "state": "GET /api/haggle"},
                            "floor_sent_to_client": False,
                            "agreed_price_in_packet": True},
                        "judge_tamper": "POST /api/tamper {plot_id, "
                                        "action|coordinates|seller|"
                                        "remove_doc_type|"
                                        "add_co_owner_consent} re-runs "
                                        "the gate on a copy; the "
                                        "archive is never mutated",
                        "box_connected": config.live,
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
                        return self._send(404, render_404(host),
                                          "text/html; charset=utf-8")
                    return self._send(200, render_report_html(report),
                                      "text/html; charset=utf-8")
                if path.startswith("/api/report/"):
                    report = store.state["reports"].get(
                        path[len("/api/report/"):])
                    if not report:
                        return self._send(404, {"error": "unknown report"})
                    return self._send(200, report)
                if path.startswith("/api/"):
                    return self._send(404, {"error": "not found"})
                return self._send(404, render_404(host),
                                  "text/html; charset=utf-8")
            except Exception:
                return self._send(500, {"error": "internal error"})

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            try:
                if path == "/api/papers":
                    body = self._json_body()
                    filename = body.get("filename") or "paper.txt"
                    if not isinstance(filename, str):
                        raise ValueError("filename must be text")
                    filename = filename[:200]
                    if body.get("content_base64") is not None:
                        encoded = body["content_base64"]
                        if not isinstance(encoded, str):
                            raise ValueError(
                                "content_base64 must be text")
                        try:
                            data = base64.b64decode(encoded,
                                                    validate=True)
                        except ValueError:
                            raise ValueError(
                                "content_base64 is not valid base64")
                    else:
                        text = body.get("content_text") or ""
                        if not isinstance(text, str):
                            raise ValueError("content_text must be text")
                        data = text.encode()
                    if not data:
                        return self._send(400, {"error": "no paper content"})
                    if len(data) > MAX_BOX_FILE:
                        return self._send(413, {
                            "error": "paper is over 10 MB; paste the "
                                     "paper text instead"})
                    papers, created = store.ingest(filename, data,
                                                   origin="upload")
                    if not papers:
                        return self._send(409, {
                            "error": "archive is full for this demo; "
                                     "reset the seeded demo first"})
                    return self._send(200, {"papers": papers,
                                            "created": created})
                if path == "/api/haggle":
                    body = self._json_body()
                    text = (body.get("text") or body.get("message")
                            or body.get("transcript") or "")
                    if not isinstance(text, str):
                        raise ValueError("text must be text")
                    if len(text) > MAX_HAGGLE_TEXT:
                        return self._send(400, {
                            "error": "That argument is too long. "
                                     "Keep it under 2000 "
                                     "characters.",
                            "last_price": store.last_price_view()})
                    if not text.strip():
                        return self._send(400, {
                            "error": "Say something first.",
                            "last_price": store.last_price_view()})
                    result = store.haggle(text)
                    if not result.get("ok"):
                        return self._send(409, result)
                    return self._send(200, result)
                if path == "/api/haggle/deal":
                    self._json_body()
                    result = store.haggle_deal()
                    if not result.get("ok"):
                        return self._send(409, result)
                    return self._send(200, result)
                if path == "/api/haggle/reset":
                    self._json_body()
                    return self._send(200, {
                        "ok": True,
                        "last_price": store.haggle_reset()})
                if path == "/api/tamper":
                    body = self._json_body()
                    if not isinstance(body.get("plot_id") or "", str):
                        raise ValueError("plot_id must be text")
                    try:
                        result = store.tamper(body.get("plot_id") or "",
                                              body)
                    except ValueError as exc:
                        return self._send(400, {"error": str(exc)})
                    if result is None:
                        return self._send(404, {"error": "unknown lot"})
                    return self._send(200, result)
                if path == "/api/sync/box":
                    self._json_body()
                    if not config.live:
                        return self._send(409, {
                            "error": "Box is not connected. Add the Box "
                                     "connector to the Sprite and set "
                                     "BOX_CONNECTION_ID; seeded demo "
                                     "papers are shown until then."})
                    seen, created, skipped = 0, 0, []
                    queue = [(config.box_folder_id, 0)]
                    visited = set()
                    while queue and seen < 500:
                        folder_id, depth = queue.pop(0)
                        if folder_id in visited or depth > 4:
                            continue
                        visited.add(folder_id)
                        listing = box.list_folder(folder_id)
                        entries = listing.get("entries", []) \
                            if isinstance(listing, dict) else []
                        for entry in entries:
                            if not isinstance(entry, dict):
                                continue
                            if entry.get("type") == "folder" and \
                                    entry.get("id"):
                                queue.append((str(entry["id"]),
                                              depth + 1))
                                continue
                            if entry.get("type") != "file" or \
                                    not entry.get("id"):
                                continue
                            name = str(entry.get("name") or "")
                            ext = os.path.splitext(name)[1].lower()
                            if is_verdict_packet_name(name) or \
                                    ext not in SYNC_EXTS or \
                                    (entry.get("size") or 0) > MAX_BOX_FILE:
                                skipped.append(name)
                                continue
                            data = box.download(entry["id"])
                            if len(data) > MAX_BOX_FILE:
                                skipped.append(name)
                                continue
                            _, n = store.ingest(
                                name, data, origin="box",
                                box_file_id=str(entry["id"]))
                            seen += 1
                            created += n
                    return self._send(200, {"files_seen": seen,
                                            "papers_created": created,
                                            "skipped": skipped,
                                            "plots": store.plots()})
                if path == "/api/report":
                    body = self._json_body()
                    if not isinstance(body.get("plot_id") or "", str):
                        raise ValueError("plot_id must be text")
                    report = store.build_report(body.get("plot_id") or "")
                    if report is None:
                        return self._send(404, {"error": "unknown lot"})
                    return self._send(200, report)
                if path.startswith("/api/report/") and \
                        path.endswith("/upload-box"):
                    self._json_body()
                    report_id = path[len("/api/report/"):-len("/upload-box")]
                    report = store.state["reports"].get(report_id)
                    if not report:
                        return self._send(404, {"error": "unknown report"})
                    if not config.live:
                        return self._send(409, {
                            "error": "Box is not connected, so the verdict "
                                     "cannot be saved back yet. The "
                                     "verdict link still works."})
                    existing = report.get("box_uploads") or []
                    if len(existing) >= 2 and all(
                            u.get("box_file_id") for u in existing):
                        # Already filed; Box would 409 on the same name.
                        return self._send(200, {"box_uploads": existing,
                                                "already_saved": True})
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
                        entry = (result.get("entries") or [{}])[0] \
                            if isinstance(result, dict) else {}
                        uploads.append({"filename": filename,
                                        "box_file_id": entry.get("id")})
                    with store.lock:
                        report["box_uploads"] = uploads
                        store.save()
                    return self._send(200, {"box_uploads": uploads})
                if path in ("/api/seed", "/api/reset"):
                    self._json_body()
                    if config.live:
                        return self._send(409, {
                            "error": "live mode does not reset the "
                                     "Box archive"})
                    return self._send(200, {
                        "ok": True, "plots": store.reset_demo(),
                        "last_price": store.last_price_view()})
                return self._send(404, {"error": "not found"})
            except BoxError as exc:
                return self._send(502, {"error": str(exc)})
            except ValueError as exc:
                return self._send(400, {"error": str(exc)})
            except Exception:
                return self._send(500, {"error": "internal error"})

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
