# No Pay Yet

**Before you pay for land, drop the seller's papers into Box; your Sprite
agent draws the lot from the survey coordinates and stamps DO NOT PAY if
it sits on ground already in your archive, the names don't chain, or a
paper is missing.**

Land is an investment many buyers trust and one where they can lose
the most in a single afternoon: the same lot sold to two buyers,
co-owned land sold by one owner without the others, a survey whose
coordinates describe different ground than the one you were shown, a
deed signed by someone who is not the name on the title. The papers
exist. They just never get compared, not against each other, and not
against the last lot you checked. The seeded demo lots are in Austin,
Texas; the checks themselves are generic deed, title, survey and
county-records language that applies anywhere.

No Pay Yet does the comparing. Every lot file you have ever checked
lives in Box. A new seller's bundle lands in the same folder, the agent
on the Sprite syncs it through the Box connector, draws every lot to
scale from its boundary coordinates, and stamps one of three verdicts:

- **DO NOT PAY** — overlap with a lot already in your archive (double
  sale until proven otherwise), title number already seen on another
  lot, deed seller who is not the title holder, co-owned land with no
  co-owner consent, missing survey/deed/title paper, claimed size that
  does not match the coordinates, deed dated before the title, or a
  paper recycled byte-for-byte from another lot's file.
- **CHECK FIRST** — papers agree, but something is thin: no seller ID,
  no licensed surveyor number, no price in writing.
- **PAPERS IN ORDER** — and the stamp still says: now do the county
  records search, your own surveyor verifying the boundary markers,
  and a title professional. It never says "safe to buy", because no
  agent can search county records.

Seeded demo (clearly labelled, all fictional): the banner reads
"SEEDED DEMO ARCHIVE: fictional sample papers, not your Box archive
and not a county records search. Nothing here is verified against
county records."
In live mode it reads "YOUR BOX ARCHIVE: lot papers you checked
before... This is not a county records search and nothing here is
verified against county records." The archive is the buyer's own
earlier lot files, never the county records, and `/api/evidence`
always reports
`registry_verified: false`. AUSTIN-C7 is already in the
archive (Zilker, Block C Lot 7, Austin, Texas), papers complete. A
new seller offers AUSTIN-12 (Mueller, Lot 12, Austin, Texas) for
$380,000. Drawn from its own survey coordinates it sits **60%
(3,900 sq ft) on top of AUSTIN-C7**, the deed seller (Daniel Brooks) is not the
title holder (Miller Family), and there is no co-owner consent for
co-owned land. Stamp: **DO NOT PAY**, three reasons, red ground on the map.
Paste the clean bundle in `samples/clean-lot-bundle.csv` and AUSTIN-4
stamps PAPERS IN ORDER instead.

Integrated **Last Price market module**: before paying, haggle the
seeded lot's $380,000 asking price with Ms. Last Price in the
"Haggle the land price with Ms. Last Price before paying" page
(`/haggle`).
Argue well (papers risk, a cheaper lot elsewhere, funds ready) and
the price drops (a strong first argument lands at about $346,000); press **DEAL** to lock the agreed price. The agreed price
is then shown beside the verdict — price vs papers, side by side — and
carried in the DO NOT PAY packet JSON as `agreed_price`. It never
changes the stamp: a good price does not fix bad papers.

## Why Box + Sprite are essential, not plumbing

- **Box is the archive, and the archive is the product.** A double sale
  is only visible against history: the lot you checked in March is the
  evidence against the seller in December. Without the Box folder of
  every lot file ever checked, this is a form validator. With it, the
  agent catches the same ground being sold under a new lot name. The
  stamped verdict (HTML + JSON) is uploaded back into Box next to the
  papers it judged, so the next check inherits it.
- **The Box token never touches the Sprite.** All Box calls go through
  the Sprites connector gateway
  (`http://sprite.internal/v1/gateway/box/<connection_id>/<box path>`),
  which attaches the OAuth credential. This app sends **no**
  `Authorization` header and stores no Box token. Land papers are the
  most sensitive files a buyer owns; the agent that reads them should
  not hold the keys to them.
- **The agent persists on the Sprite.** Papers, verdicts and the last
  Box call live in `state.json` on the Sprite's disk and survive sleeps.
  Land buying takes weeks of back-and-forth; wake the Sprite when the
  seller finally sends the consent paper and the earlier flags are still
  there, waiting to clear or convict.

Buildable without Box? No — remove Box and the cross-time, cross-seller
archive that catches double sales is gone.

## How a check works

0. **Haggle first (Last Price module):** argue with Ms. Last Price
   over the $380,000 asking price and press **DEAL** to lock an
   agreed price, or skip straight to the papers. Price is negotiable;
   the stamp is not.
1. Seller's papers go into the Box folder (`.txt` / `.csv` / `.json`
   transcriptions of survey, deed, title policy / title commitment /
   county record / ownership certificate, co-owner consent, seller
   ID, receipt;
   photos/PDFs are hashed as evidence). `samples/box-demo/` has the
   seeded bundles ready to drop in; `samples/clean-lot-bundle.csv` is
   a clean one.
2. **Sync papers from Box** → every lot is drawn on the hero map at
   the top of the home screen from its boundary coordinates, overlaps
   shaded red, verdict card overlapping the map below it.
3. Pick the lot → stamp, reasons in plain language, next step.
4. **Build stamped verdict** → printable page + JSON packet with
   per-paper SHA-256 hashes and, when a deal was locked, `agreed_price`
   beside the stamp. **Save verdict to Box** files it beside the papers.

Checks are deterministic geometry and name/paper rules — no model, same
papers, same stamp, every flag traceable to a paper or a coordinate.
The gate is code-enforced with no override endpoint: any fired rule
stamps DO NOT PAY. The ten rules (`missing_survey`, `missing_deed`,
`missing_title`, `missing_co_owner_consent`, `name_chain_break`,
`deed_before_title`, `area_mismatch`, `archive_overlap`,
`duplicate_title_no`, `recycled_paper`) are listed in every verdict
under `gate.rules`, with `gate.rules_fired`, a `papers_fingerprint`
and a `verdict_fingerprint` that are identical for the same papers in
any ingest order (tests prove both).

**Judge tamper flip:** the "Judge tamper test" controls (or
`POST /api/tamper`) re-run the gate on a tampered copy — move the
survey coordinates onto or clear of an archive lot, type your own
boundary coordinates, change the deed seller, delete the co-owner consent, or fix all
three seeded faults at once — and the stamp flips live. The archive
itself is never mutated (`archive_mutated: false`).

## Last Price market module (integrated)

The haggle engine is adapted from the shared Last Price engine and
embedded in `app.py`, trimmed to the
land sale, so this repo stays self-contained (stdlib only, one file).
Deterministic keyword-scored arguments with diminishing returns on
repeats, a patience meter, walk-away and rude-talk handling, and named
offers met part-way. Ms. Last Price's floor is guarded in code: every price passes
through one guard function, so no argument, offer or plea can take the
price below it, and the floor value is server-side only — never stored
in state and never sent to the client in any view, verdict, packet or
evidence payload (tests assert this).

- `POST /api/haggle` `{text}` — one typed round; Ms. Last Price replies, price
  drops on a good argument.
- `POST /api/haggle/deal` — DEAL button; locks `agreed_price`
  (idempotent, persisted in `state.json` with the papers).
- `POST /api/haggle/reset` — start the haggle again at asking price.
- `GET /api/haggle` — current haggle state; the same state is in
  `/api/evidence` under `last_price`, and on every verdict.
- The agreed price feeds the verdict area (price vs papers beside the
  stamp) and the DO NOT PAY packet: top-level `agreed_price` plus
  `verdict.agreed_price` in the JSON, and a price-vs-papers line beside
  the stamp on the printable page. It is attached only to the plot it
  was haggled for and never overrides the gate.

Honest input labelling: haggling in this build is a **typed demo
fallback**, labelled as such in the UI. Voice haggling runs through the
**Deepgram connector when it is live**; until then nothing here claims
to be voice. The locked price is a negotiation record inside the app,
not a contract binding a real seller.

## Why this can win the Box slot

Field check (community.fly.io Show & Tell + GitHub, searched 31 Dec
2026): the crowded lanes are sweater knitting (Ugly Sweater Oracle,
SweaterDuty), promise/thank-you trackers, security/leak gates (Unshakeable, Memory Customs, AgentPatch
Gate), GitHub briefs (North Pole Post, Samb Sprite Brief), deadline/
quota guards (Deadline Shepherd, Shepherd Night Patrol), research
airlocks (ZeroTrust ReproLab, Bulkhead), receipt organisers (Receipt
Elf, KotakAjaib) and Shelf Elf's book finder. Searches for Hack-mas
entries about land, property, title, deed, survey, lot, landlord or
tenant returned **no entry in that lane** — the nearest neighbours are
Tinfoil Butler (hostile bills → briefing) and Bus Factor (family folder
drills), neither of which checks a purchase against an archive.

Winner pattern adapted: **verify before money moves, with a code-enforced
hold.** Bursar won Creao Best Team Empowerment and Best Use of CRS API
at Cal Hacks 13.0 by verifying every invoice
before payment and blocking payment without verified evidence
(https://shresthk.netlify.app/); Nightclerk placed at Agentware 2026 by
paying only invoices matching an approved order and holding the rest
(https://www.raptors.dev/project/agentware-2026-build-an-agent-you-can-walk-away-from).
The twist: not enterprise accounts payable, but one of the biggest
personal payments a buyer ever makes, where the "approved record" is
your own Box archive of lot files and the hold is a stamp a buyer can
show the seller. Double sales, forged title papers and co-owner
disputes are standard ways buyers lose land money, in Texas and
everywhere else land is sold on paper.

Inspiration mix: recent — agent state as a visible spatial map instead
of a chat log (the Dec 2026 Civ-style agent-UI wave); nostalgic — the
paper land file and boundary markers, which is why the verdict is still
a stamp, not a score.

## Design reference

The interface copies old plat sheets, not a SaaS dashboard: the
engraved survey plat (double-rule border, compass rose, cartouche
title block bottom-right, chain scale bar, contour lines) takes most
of the first screen on a near-black ground, the overlap is hatched in
red ink under a huge "60%" numeral, and the DO NOT PAY rubber stamp
slams onto the plat itself, rotated with rough ink edges. A Swiss
red block carries the first next step. Fraunces headlines, IBM Plex
Mono labels, system sans body; aged sheet only where paper would be,
never cream everywhere. No gradients-as-decoration, no emoji icons.

The first screen pitches the problem before the solution — "People
pay for land that was already sold to someone else." — then the plat
and the DO NOT PAY stamp are visible without scrolling, on desktop
(two columns: lot file + verdict beside the plat) and on a phone
(problem, plat, stamp, then the lot picker; bottom navigation,
tap targets at least 44px). Subpages use a compact header so their
own content leads. Buttons press like a stamp (offset shadow
collapses), sync/check actions show a busy spinner and skeleton
states, and motion respects `prefers-reduced-motion`.

It is a real multi-page website, not one long page: `/` (Home/Map),
`/papers`, `/haggle`, `/verdict` and `/evidence` are separate pages
with their own titles, meta/OG tags and active nav state; the selected
lot carries across pages (`?plot=`). A drawn logo mark doubles as the
favicon, `/og.png` is generated in code, unknown pages get a DO NOT
PAY 404, and page/stamp/meter motion (view transitions, stamp-in,
patience meter, hover/press) respects `prefers-reduced-motion`. The
seeded demo can be reset from the Papers or Evidence page
(`POST /api/reset`, seeded mode only) so a judge's added papers never
pollute the next run. Honest archive labelling, the DO NOT PAY gate
and the judge tamper flip are unchanged.

## Run it

```sh
cd no-pay-yet
python3 app.py            # http://localhost:8080, seeded demo
python3 -m unittest discover -s tests -v    # 76 tests, no network
```

On a Sprite the service command is `./start.sh` (or `python3 app.py`),
port `8080`.

### Connector setup (Box on Sprites)

1. Deploy this folder to the Sprite, start the service (`./start.sh`),
   confirm `/api/evidence` shows `"mode": "seeded-demo"`, an
   `archive_label` starting "SEEDED DEMO ARCHIVE",
   `registry_verified: false`, and AUSTIN-12 in `do_not_pay`.
2. Add the **Box connector** to the Sprite in the Sprites dashboard,
   complete Box OAuth, copy the **connection id**.
3. Set `BOX_CONNECTION_ID=<connection id>` in the service environment.
   Leave `GATEWAY_BASE` unset inside the Sprite (defaults to
   `http://sprite.internal/v1/gateway/box`); outside the Sprite network
   use `https://api.sprites.dev/v1/gateway/box`. Set `BOX_FOLDER_ID`
   if the lot papers live in a folder other than the Box root.
4. Put lot papers in that Box folder (`samples/box-demo/` to rehearse).
   If the Sprite previously ran seeded, delete `state.json` first so
   only real Box papers show; live mode never seeds on a fresh disk.
5. Restart, press **Sync papers from Box**, verify `/api/evidence`:
   `"mode": "live"`, `archive_label` starting "YOUR BOX ARCHIVE",
   `registry_verified: false`, `last_box_call.ok: true`. Build a
   verdict, **Save verdict to Box**, confirm `no-pay-yet-<id>.html` / `.json` appear in
   the folder.

## Environment variables

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `BOX_CONNECTION_ID` | for live mode | — | Box connector connection id. Setting it switches seeded → live. |
| `GATEWAY_BASE` | no | `http://sprite.internal/v1/gateway/box` | Connector gateway base; with/without trailing `/box` both work, `{connection_id}` placeholder honoured. |
| `BOX_FOLDER_ID` | no | `0` (Box root) | Folder holding lot papers; verdicts upload here too. |
| `BUYER_NAME` | no | — | Printed on verdict reports. |
| `PORT` / `HOST` | no | `8080` / `0.0.0.0` | Listen address. |
| `STATE_PATH` | no | `./state.json` | Papers/verdicts on disk; point at durable Sprite disk. |

## API

| Route | What it does |
|---|---|
| `GET /` | Home/Map page: search bar, hero lot map, overlapping verdict card |
| `GET /papers` | Papers page: bundle checklist, add a paper (paste/file/sample), demo reset |
| `GET /haggle` | Haggle page: Ms. Last Price, patience meter, chips, history, DEAL |
| `GET /verdict` | Verdict page: stamp, reasons, packet build/save, judge tamper test |
| `GET /evidence` | Evidence page: gate rules, stamps, fingerprints (JSON at `/api/evidence`) |
| `GET /favicon.svg` · `/og.png` | Logo-mark favicon and generated social card |
| `GET /api/health` | `{ok, app, mode}` |
| `GET /api/plots` | Every archive lot: drawn size, papers, stamp |
| `GET /api/plot/<plot_id>` | Full verdict: flags, warnings, overlaps, papers + hashes |
| `GET /api/evidence` | Mode, honest `archive_label`, `registry_verified: false`, deterministic gate rules + papers fingerprint, `last_price` module state, Box status, stamps, `do_not_pay` list, last Box call |
| `GET /api/haggle` | Last Price haggle state: asking/current/agreed price, status, Ms. Last Price's reply (never the floor) |
| `POST /api/haggle` | One typed haggle round with Ms. Last Price: `{text}` (typed demo fallback; Deepgram voice when the connector is live) |
| `POST /api/haggle/deal` | DEAL: lock the agreed price (persisted; feeds verdict + packet `agreed_price`) |
| `POST /api/haggle/reset` | Start the haggle again at the $380,000 asking price |
| `POST /api/tamper` | Judge tamper test on a copy: `{plot_id, action: move_onto_archive\|move_clear}` or `{coordinates}`, `{seller}`, `{remove_doc_type}`, `{add_co_owner_consent}`; returns before/after stamps, `flipped`, `archive_mutated: false` |
| `POST /api/papers` | Add a paper: `{filename, content_text}` or `{filename, content_base64}` |
| `POST /api/sync/box` | List + download + ingest lot papers from Box (409 in seeded mode) |
| `POST /api/report` | Build stamped verdict packet: `{plot_id}`; JSON includes `agreed_price` when a Last Price deal is locked |
| `GET /report/<id>` | Printable verdict page |
| `GET /api/report/<id>` | Verdict JSON incl. `report_sha256` |
| `POST /api/report/<id>/upload-box` | Upload verdict HTML + JSON back to Box |
| `POST /api/seed` · `POST /api/reset` | Reset the seeded demo archive + haggle (demo only, 409 live) |

## 60-second demo script

Full script in `DEMO_SCRIPT.md`. Order matters: overlap map first,
document checking second.

- **0–10s** — Open on the map (the page selects the worst-overlap lot
  itself): red ground, "OVERLAP: 60% of AUSTIN-12 (3,900 sq ft) sits on
  AUSTIN-C7". One line on the honest archive label: seeded demo or your
  Box archive, never the county records.
- **10–22s** — DO NOT PAY stamp, three reasons: overlap, deed seller
  Daniel Brooks is not title holder Miller Family, no co-owner consent.
  $380,000 stays put. (Live mode: **Sync papers from Box** first.)
- **22–34s** — Haggle with Ms. Last Price (typed demo fallback;
  Deepgram voice when the connector is live): papers-risk argument,
  price drops to about $346,000, press **DEAL**. Agreed price appears beside the stamp —
  price vs papers — and the stamp still says DO NOT PAY.
- **34–46s** — Judge tamper flip: "move clear + fix seller + add
  consent" flips DO NOT PAY to CHECK FIRST live; tampering a clean
  lot's coordinates onto the archive flips it the other way.
- **46–54s** — **Build stamped verdict** (packet JSON carries
  `agreed_price`), **Save verdict to Box**; the Box token never touches
  the Sprite, the connector gateway attaches it.
- **54–60s** — Clean bundle stamps PAPERS IN ORDER, and it still will
  not say safe: county records search, own surveyor, title
  professional. No Pay Yet.

Seeded fallback: same script from the sample papers; the banner says
seeded demo archive, sync honestly explains the connector step.

## Honest limitations

- Papers are read as **text transcriptions** (`.txt`, `.csv`, `.json`).
  Photos/PDFs are hashed as evidence but not OCR'd — type the key fields
  (plot, seller, title holder, coordinates) into a text paper beside
  the scan. Coordinates are feet on a local grid as transcribed from
  the survey; real surveys may use state-plane or GPS coordinates,
  which work the same way once transcribed consistently (lat/lng
  corners are converted to local feet).
- It **cannot search county records**, verify a stamp/seal, or check
  boundary markers on the ground. PAPERS IN ORDER means the bundle
  agrees with itself and your archive: the county records search,
  independent surveyor and title professional are still owed, and
  every verdict says so.
- Name chaining is exact-or-subset matching (accents, hyphens and
  entity words like Family/Trust/LLC are normalised; joint tenants,
  tenants in common and community property count as co-owned); a
  seller trading under a genuinely different name will flag until the
  connecting paper is added. That is the safe direction to be wrong.
- Papers may use normal labels (Parcel ID/APN, Grantor/Grantee,
  Insured, Effective Date, US month-first dates) and realtor CSV
  headers (Document Type, Parcel, Seller Name, Boundary Coordinates).
  The whole bundle can be pasted in one go with each paper under its
  own heading (Land Survey / Title Insurance Policy / Warranty Deed /
  Driver License / Purchase Receipt) and is split into papers. GPS
  corners in Google lat,lng order work east of -90 longitude too
  (Charlotte, not just Austin). Two named title holders, husband-and-
  wife and tenancy-by-the-entirety count as co-owned: one spouse
  selling alone with no consent stamps DO NOT PAY, a deed signed by
  both holders needs no separate consent. A deed signed by an
  executor, trustee, LLC manager or attorney-in-fact stamps CHECK
  FIRST until the authority paper (probate/LLC/trust/POA) is checked.
  Survey coordinates on a local grid in a different city/state from an
  archive lot are not counted as an overlap (every local grid starts
  near 0,0); the verdict says so as a warning instead. Same-city
  overlap still stamps DO NOT PAY.
- Haggling is a **typed demo fallback** in this build, labelled in the
  UI; voice runs through the Deepgram connector only when it is live.
  The haggle scoring is deterministic keywords, not a model, and a
  locked agreed price is an in-app negotiation record, not a contract
  with a real seller. It never changes the papers stamp.
- Sync walks the Box folder (subfolders to depth 4, up to 500 files,
  ≤ 10 MB each) and skips its own `no-pay-yet-*.html/.json` verdict
  packets so they are never re-ingested as papers. Box upload uses
  `upload/files/content` through the gateway (Box's upload host;
  list/download use `2.0/...`), attributes part before the file part —
  verified live 31 Dec 2026: sample papers uploaded to the Box root,
  synced back, verdict packet saved back and confirmed in the listing,
  `/api/evidence` `mode: live`, `last_box_call.ok: true`. Any gateway
  error still appears verbatim in `last_box_call`.

## Files

```
app.py                          whole service (UI, API, Box client, geometry, checks, Last Price haggle module)
start.sh                        service entry point (executable)
DEMO_SCRIPT.md                  60-second demo, overlap first, tamper flip
X_POST.md                       X post draft tagging @flydotio (placeholders)
FORM_ANSWERS.md                 Hack-mas form answers (placeholders)
tests/test_app.py               76 stdlib unittest tests
samples/box-demo/               seeded bundles as files, ready for a Box folder
samples/clean-lot-bundle.csv    a clean lot that stamps PAPERS IN ORDER
assets/photos/*.webp            real photographs, self-hosted (see credits)
state.json                      created at runtime
```


## Photograph credits

Real photographs are mixed into the plat-and-stamp design and
self-hosted under `assets/photos/` (no hotlinks):

- Hero, behind the plat: "Precision Farming in Minnesota" aerial
  farmland plots by NASA Earth Observatory, Jesse Allen, public
  domain. Source:
  https://commons.wikimedia.org/wiki/File:Precision_Farming_in_Minnesota_-_Natural_Colour.jpg
- Papers page: "Legal Contract & Signature - Warm Tones" by
  Blogtrepreneur, CC BY 2.0
  (https://creativecommons.org/licenses/by/2.0). Source:
  https://commons.wikimedia.org/wiki/File:Legal_Contract_%26_Signature_-_Warm_Tones.jpg
- Verdict page: "Land Surveyor" by Random Guy of the Century,
  CC BY-SA 3.0 (https://creativecommons.org/licenses/by-sa/3.0).
  Source: https://commons.wikimedia.org/wiki/File:Land_Surveyor.jpg

Images were cropped/resized/compressed to WebP for the web; the
surveyor photograph is shared under the same CC BY-SA 3.0 licence.
