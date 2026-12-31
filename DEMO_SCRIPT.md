# No Pay Yet: 60-second demo script

Rule for the whole video: overlap map first, document checking second.
Open on the app already loaded (seeded demo or live Box sync done), with
AUSTIN-12 selected. The page opens on the worst-overlap lot by
itself, so the red ground is on screen in the first frame.

## 0-10s: the overlap, before anything else

Screen: the survey map, red ground, headline "OVERLAP: 60% of
AUSTIN-12 (3,900 sq ft) sits on AUSTIN-C7".

Say: "Same lot, two sellers. This is how buyers lose land money in
one afternoon. The red ground is where the new seller's Austin lot
sits on a lot already in my archive, drawn from his own survey
coordinates."

Point at the banner, one line: "Seeded demo archive, fictional papers.
In live mode this archive is my Box folder. Either way it is not the
county records, and it never claims to be."

## 10-25s: the stamp and the three reasons

Screen: scroll a little to the DO NOT PAY stamp and flags. In live
mode, press **Sync papers from Box** first and let the map redraw.

Say: "Stamp: DO NOT PAY. Three reasons, all from the papers. The 60%
overlap. The deed seller, Daniel Brooks, is not the title holder, the
Miller Family. And it is co-owned land with no co-owner consent. The
$380,000 stays in my account."

## 25-40s: judge tamper flip

Screen: **Judge tamper test** section. Press "Tamper: move clear + fix
seller + add consent".

Say: "Do not take my word for the gate. Tamper with it yourself. Move
the coordinates clear, put the real title holder on the deed, add the
co-owner consent, and the stamp flips live to CHECK FIRST. The gate is
deterministic code, no model. Same papers, same stamp, every time.
Tampering runs on a copy, the archive is never changed."

If time allows, select the clean AUSTIN-4 lot (paste
`samples/clean-lot-bundle.csv` first if it is not there) and press
"Tamper: move coordinates onto archive lot": PAPERS IN ORDER flips to
DO NOT PAY.

## 40-52s: verdict filed back to Box

Screen: **Build stamped verdict**, open it, then **Save verdict to
Box** in live mode. In seeded mode show the verdict page and say the
save step needs the connector.

Say: "The stamped verdict files itself back into Box next to the
seller's papers, hashes and all, so the next lot he offers gets
checked against this one too. The Box login never touches the Sprite.
The Sprites connector gateway attaches it."

## 52-60s: the honest close

Screen: clean bundle stamp, PAPERS IN ORDER, or the "What the stamp
cannot do" section.

Say: "And when papers are clean it still will not say safe to buy.
County records search, my own surveyor, a title professional. It just
stops me paying
before those checks. No Pay Yet."

## Fallbacks

- Live Box sync fails on camera: stay on the seeded demo, say so
  plainly, show `/api/evidence` with `"mode": "seeded-demo"`, the
  archive label, `registry_verified: false` and AUSTIN-12 in
  `do_not_pay`. Do not claim a live Box connection that is not there.
- Never say "verified", "county records checked" or "safe to buy".
