# No Pay Yet

**Before you pay for land, drop the seller's papers into Box; your Sprite
agent draws the plot from the survey coordinates and stamps DO NOT PAY if
it sits on ground already in your archive, the names don't chain, or a
paper is missing.**

Land is the investment Nigerians trust most and the one where they lose
the most in a single afternoon: the same plot sold to two buyers, family
land sold by one relative without the family, a survey plan whose
coordinates describe different ground than the one you were shown, a deed
signed by a man who is not the name on the title. The papers exist. They
just never get compared — not against each other, and not against the
last plot you checked.

No Pay Yet does the comparing. Every plot file you have ever checked
lives in Box. A new seller's bundle lands in the same folder, the agent
on the Sprite syncs it through the Box connector, draws every plot to
scale from its beacon coordinates, and stamps one of three verdicts:

- **DO NOT PAY** — overlap with a plot already in your archive (double
  sale until proven otherwise), title number already seen on another
  plot, deed seller who is not the title holder, family land with no
  family consent, missing survey/deed/title paper, claimed size that
  does not match the coordinates, deed dated before the title, or a
  paper recycled byte-for-byte from another plot's file.
- **CHECK FIRST** — papers agree, but something is thin: no seller ID,
  no registered surveyor number, no price in writing.
- **PAPERS IN ORDER** — and the stamp still says: now do the Lands
  Registry search, your own surveyor charting the beacons, and a lawyer.
  It never says "safe to buy", because no agent can search the registry.

Seeded demo (clearly labelled, all fictional): the banner reads
"SEEDED DEMO ARCHIVE: fictional sample papers, not your Box archive
and not a Lands Registry search. Nothing here is registry-verified."
In live mode it reads "YOUR BOX ARCHIVE: plot papers you checked
before... This is not a Lands Registry search and nothing here is
registry-verified." The archive is the buyer's own earlier plot files,
never the registry, and `/api/evidence` always reports
`registry_verified: false`. AJAH-C7 is already in the
archive, papers complete. A new seller offers SANGOTEDO-12 for
₦38,000,000. Drawn from its own survey coordinates it sits **60%
(360 sqm) on top of AJAH-C7**, the deed seller (Musa Danjuma) is not the
title holder (Bello Family), and there is no family consent for family
land. Stamp: **DO NOT PAY**, three reasons, red ground on the map.
Paste the clean bundle in `samples/clean-plot-bundle.csv` and LEKKI-4
stamps PAPERS IN ORDER instead.

Integrated **Last Price market module**: before paying, haggle the
seeded plot's ₦38,000,000 asking price with Mama Last Price in the
"Haggle the land price with Mama Last Price before paying" page
(`/haggle`).
Argue well (papers risk, a cheaper plot elsewhere, cash ready) and the
price drops; press **DEAL** to lock the agreed price. The agreed price
is then shown beside the verdict — price vs papers, side by side — and
carried in the DO NOT PAY packet JSON as `agreed_price`. It never
changes the stamp: a good price does not fix bad papers.

## Why Box + Sprite are essential, not plumbing

- **Box is the archive, and the archive is the product.** A double sale
  is only visible against history: the plot you checked in March is the
  evidence against the seller in December. Without the Box folder of
  every plot file ever checked, this is a form validator. With it, the
  agent catches the same ground being sold under a new plot name. The
  stamped verdict (HTML + JSON) is uploaded back into Box next to the
  papers it judged, so the next check inherits it.
- **The Box token never touches the Sprite.** All Box calls go through
  the Sprites connector gateway
  (`http://sprite.internal/v1/gateway/box/<connection_id>/<box path>`),
  which attaches the OAuth credential. This app sends **no**
  `Authorization` header and stores no Box token. Land papers are the
  most sensitive files a family owns; the agent that reads them should
  not hold the keys to them.
- **The agent persists on the Sprite.** Papers, verdicts and the last
  Box call live in `state.json` on the Sprite's disk and survive sleeps.
  Land buying takes weeks of back-and-forth; wake the Sprite when the
  seller finally sends the consent paper and the earlier flags are still
  there, waiting to clear or convict.

Buildable without Box? No — remove Box and the cross-time, cross-seller
archive that catches double sales is gone.

## How a check works

0. **Haggle first (Last Price module):** argue with Mama Last Price
   over the ₦38,000,000 asking price and press **DEAL** to lock an
   agreed price, or skip straight to the papers. Price is negotiable;
   the stamp is not.
1. Seller's papers go into the Box folder (`.txt` / `.csv` / `.json`
   transcriptions of survey plan, deed, C of O / Governor's Consent /
   gazette / allocation letter, family consent, seller ID, receipt;
   photos/PDFs are hashed as evidence). `samples/box-demo/` has the
   seeded bundles ready to drop in; `samples/clean-plot-bundle.csv` is
   a clean one.
2. **Sync papers from Box** → every plot is drawn on the hero map at
   the top of the home screen from its beacon coordinates, overlaps
   shaded red, verdict card overlapping the map below it.
3. Pick the plot → stamp, reasons in plain language, next step.
4. **Build stamped verdict** → printable page + JSON packet with
   per-paper SHA-256 hashes and, when a deal was locked, `agreed_price`
   beside the stamp. **Save verdict to Box** files it beside the papers.

Checks are deterministic geometry and name/paper rules — no model, same
papers, same stamp, every flag traceable to a paper or a coordinate.
The gate is code-enforced with no override endpoint: any fired rule
stamps DO NOT PAY. The ten rules (`missing_survey`, `missing_deed`,
`missing_title`, `missing_family_consent`, `name_chain_break`,
`deed_before_title`, `area_mismatch`, `archive_overlap`,
`duplicate_title_no`, `recycled_paper`) are listed in every verdict
under `gate.rules`, with `gate.rules_fired`, a `papers_fingerprint`
and a `verdict_fingerprint` that are identical for the same papers in
any ingest order (tests prove both).

**Judge tamper flip:** the "Judge tamper test" controls (or
`POST /api/tamper`) re-run the gate on a tampered copy — move the
survey coordinates onto or clear of an archive plot, type your own
beacons, change the deed seller, delete the family consent, or fix all
three seeded faults at once — and the stamp flips live. The archive
itself is never mutated (`archive_mutated: false`).

## Last Price market module (integrated)

The haggle engine is adapted from the shared Last Price engine
(`haggle-auntie/haggle.py`) and embedded in `app.py`, trimmed to the
land sale, so this repo stays self-contained (stdlib only, one file).
Deterministic keyword-scored arguments with diminishing returns on
repeats, a patience meter, walk-away and rude-talk handling, and named
offers met part-way. Mama's floor is guarded in code: every price passes
through one guard function, so no argument, offer or plea can take the
price below it, and the floor value is server-side only — never stored
in state and never sent to the client in any view, verdict, packet or
evidence payload (tests assert this).

- `POST /api/haggle` `{text}` — one typed round; Mama replies, price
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
SweaterDuty), auntie promise/thank-you trackers (Auntie Tinsel, Auntie
Acrylic), security/leak gates (Unshakeable, Memory Customs, AgentPatch
Gate), GitHub briefs (North Pole Post, Samb Sprite Brief), deadline/
quota guards (Deadline Shepherd, Shepherd Night Patrol), research
airlocks (ZeroTrust ReproLab, Bulkhead), receipt organisers (Receipt
Elf, KotakAjaib) and Shelf Elf's book finder. Searches for Hack-mas
entries about land, property, title, deed, survey, plot, landlord or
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
The twist: not enterprise accounts payable — the biggest personal
payment most Nigerians ever make, where the "approved record" is your
own Box archive of plot files and the hold is a stamp a buyer can show
the seller. The problem is massive and documented: double sales, forged
titles and family-land fraud are the standard ways buyers lose land
money (https://lease.ng/avoid-real-estate-scams-nigeria/ ,
http://ragenthomes.com/blog/buying-land-nigeria-checks-omo-onile-fake-c-of-o).

Inspiration mix: recent — agent state as a visible spatial map instead
of a chat log (the Dec 2026 Civ-style agent-UI wave); nostalgic — the
paper land file and beacon pillars, which is why the verdict is still
a stamp, not a score.

## Design reference

Home screen layout copied from a Pinterest real-estate app design:
https://fr.pinterest.com/pin/803751864791924776/ (Real Estate App
design — clean white home screen, map prominent at the top, featured
listing card overlapping the map, smart search/filter bar, minimal
bottom navigation, trustworthy minimal style). Layout, hierarchy,
spacing and component style only, recreated in CSS/SVG; no images or
assets copied from the reference.

What was copied, and how it maps onto No Pay Yet:

- **Clean white, phone-first column** (600px max, system sans, one
  deep-green accent) instead of the old cream survey-sheet look.
- **Map prominent at the top** — the survey plot map is the hero,
  full-bleed, drawn from beacon coordinates with plain map blocks and
  roads; red ground still marks the overlap.
- **Featured listing card overlapping the map** — the verdict card
  sits over the map's bottom edge with the overlap headline, the
  DO NOT PAY / CHECK FIRST / PAPERS IN ORDER stamp, and listing-style
  detail rows (plot, location, seller, price, drawn size, papers
  checked), then the reasons and next step.
- **Smart search/filter bar** above the map — search by plot, place
  or stamp, with the plot picker directly under it.
- **Listing detail rows** — the paper checklist (survey, deed, title
  paper, family consent, seller ID, receipt) reads as detail rows:
  present or not in bundle, with the file name when present.
- **Minimal bottom navigation** — Map / Papers / Price / Verdict /
  Evidence, fixed, icon plus label.

It is a real multi-page website, not one long page: `/` (Home/Map),
`/papers`, `/haggle`, `/verdict` and `/evidence` are separate pages
with their own titles, meta/OG tags and active nav state; the selected
plot carries across pages (`?plot=`). A drawn logo mark doubles as the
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
python3 -m unittest discover -s tests -v    # 60 tests, no network
```

On a Sprite the service command is `./start.sh` (or `python3 app.py`),
port `8080`.

### Connector setup (Box on Sprites)

1. Deploy this folder to the Sprite, start the service (`./start.sh`),
   confirm `/api/evidence` shows `"mode": "seeded-demo"`, an
   `archive_label` starting "SEEDED DEMO ARCHIVE",
   `registry_verified: false`, and SANGOTEDO-12 in `do_not_pay`.
2. Add the **Box connector** to the Sprite in the Sprites dashboard,
   complete Box OAuth, copy the **connection id**.
3. Set `BOX_CONNECTION_ID=<connection id>` in the service environment.
   Leave `GATEWAY_BASE` unset inside the Sprite (defaults to
   `http://sprite.internal/v1/gateway/box`); outside the Sprite network
   use `https://api.sprites.dev/v1/gateway/box`. Set `BOX_FOLDER_ID`
   if the plot papers live in a folder other than the Box root.
4. Put plot papers in that Box folder (`samples/box-demo/` to rehearse).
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
| `BOX_FOLDER_ID` | no | `0` (Box root) | Folder holding plot papers; verdicts upload here too. |
| `BUYER_NAME` | no | — | Printed on verdict reports. |
| `PORT` / `HOST` | no | `8080` / `0.0.0.0` | Listen address. |
| `STATE_PATH` | no | `./state.json` | Papers/verdicts on disk; point at durable Sprite disk. |

## API

| Route | What it does |
|---|---|
| `GET /` | Home/Map page: search bar, hero plot map, overlapping verdict card |
| `GET /papers` | Papers page: bundle checklist, add a paper (paste/file/sample), demo reset |
| `GET /haggle` | Haggle page: Mama Last Price, patience meter, chips, history, DEAL |
| `GET /verdict` | Verdict page: stamp, reasons, packet build/save, judge tamper test |
| `GET /evidence` | Evidence page: gate rules, stamps, fingerprints (JSON at `/api/evidence`) |
| `GET /favicon.svg` · `/og.png` | Logo-mark favicon and generated social card |
| `GET /api/health` | `{ok, app, mode}` |
| `GET /api/plots` | Every archive plot: drawn size, papers, stamp |
| `GET /api/plot/<plot_id>` | Full verdict: flags, warnings, overlaps, papers + hashes |
| `GET /api/evidence` | Mode, honest `archive_label`, `registry_verified: false`, deterministic gate rules + papers fingerprint, `last_price` module state, Box status, stamps, `do_not_pay` list, last Box call |
| `GET /api/haggle` | Last Price haggle state: asking/current/agreed price, status, Mama's reply (never the floor) |
| `POST /api/haggle` | One typed haggle round with Mama Last Price: `{text}` (typed demo fallback; Deepgram voice when the connector is live) |
| `POST /api/haggle/deal` | DEAL: lock the agreed price (persisted; feeds verdict + packet `agreed_price`) |
| `POST /api/haggle/reset` | Start the haggle again at the ₦38,000,000 asking price |
| `POST /api/tamper` | Judge tamper test on a copy: `{plot_id, action: move_onto_archive\|move_clear}` or `{coordinates}`, `{seller}`, `{remove_doc_type}`, `{add_family_consent}`; returns before/after stamps, `flipped`, `archive_mutated: false` |
| `POST /api/papers` | Add a paper: `{filename, content_text}` or `{filename, content_base64}` |
| `POST /api/sync/box` | List + download + ingest plot papers from Box (409 in seeded mode) |
| `POST /api/report` | Build stamped verdict packet: `{plot_id}`; JSON includes `agreed_price` when a Last Price deal is locked |
| `GET /report/<id>` | Printable verdict page |
| `GET /api/report/<id>` | Verdict JSON incl. `report_sha256` |
| `POST /api/report/<id>/upload-box` | Upload verdict HTML + JSON back to Box |
| `POST /api/seed` · `POST /api/reset` | Reset the seeded demo archive + haggle (demo only, 409 live) |

## 60-second demo script

Full script in `DEMO_SCRIPT.md`. Order matters: overlap map first,
document checking second.

- **0–10s** — Open on the map (the page selects the worst-overlap plot
  itself): red ground, "OVERLAP: 60% of SANGOTEDO-12 (360 sqm) sits on
  AJAH-C7". One line on the honest archive label: seeded demo or your
  Box archive, never the Lands Registry.
- **10–22s** — DO NOT PAY stamp, three reasons: overlap, deed seller
  Musa Danjuma is not title holder Bello Family, no family consent.
  ₦38 million stays put. (Live mode: **Sync papers from Box** first.)
- **22–34s** — Haggle with Mama Last Price (typed demo fallback;
  Deepgram voice when the connector is live): papers-risk argument,
  price drops, press **DEAL**. Agreed price appears beside the stamp —
  price vs papers — and the stamp still says DO NOT PAY.
- **34–46s** — Judge tamper flip: "move clear + fix seller + add
  consent" flips DO NOT PAY to CHECK FIRST live; tampering a clean
  plot's coordinates onto the archive flips it the other way.
- **46–54s** — **Build stamped verdict** (packet JSON carries
  `agreed_price`), **Save verdict to Box**; the Box token never touches
  the Sprite, the connector gateway attaches it.
- **54–60s** — Clean bundle stamps PAPERS IN ORDER, and it still will
  not say safe: registry search, own surveyor, lawyer. No Pay Yet.

Seeded fallback: same script from the sample papers; the banner says
seeded demo archive, sync honestly explains the connector step.

## Honest limitations

- Papers are read as **text transcriptions** (`.txt`, `.csv`, `.json`).
  Photos/PDFs are hashed as evidence but not OCR'd — type the key fields
  (plot, seller, title holder, coordinates) into a text paper beside
  the scan. Coordinates are metres on a local grid as transcribed from
  the survey plan; real plans use national-grid eastings/northings,
  which work the same way once transcribed consistently.
- It **cannot search the Lands Registry**, verify a stamp/seal, or chart
  beacons on the ground. PAPERS IN ORDER means the bundle agrees with
  itself and your archive — the registry search, independent surveyor
  and lawyer are still owed, and every verdict says so.
- Name chaining is exact-or-subset matching; a seller trading under a
  genuinely different name will flag until the connecting paper is added.
  That is the safe direction to be wrong.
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
tests/test_app.py               60 stdlib unittest tests
samples/box-demo/               seeded bundles as files, ready for a Box folder
samples/clean-plot-bundle.csv   a clean plot that stamps PAPERS IN ORDER
state.json                      created at runtime
```
