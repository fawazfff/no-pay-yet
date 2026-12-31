# Hack-mas form answers: No Pay Yet

Fill the placeholders only with links that have been opened and
checked live. Stop before the final submit click for Fawaz's review.

- **Name:** Fawaz Ibrahim
- **Email:** fawazsibrahim@gmail.com
- **Agent name:** No Pay Yet
- **What it does (2 sentences):** Before you pay for land, drop the
  seller's papers into Box and your Sprite agent draws the plot from
  its survey coordinates against every plot file already in your Box
  archive. It stamps DO NOT PAY if the plot overlaps ground already in
  the archive, the deed seller is not the title holder, or a required
  paper like family consent is missing, and it never claims a Lands
  Registry search it cannot do.
- **Connectors used:** Box, through the Sprites connector gateway. The
  Box OAuth token never enters the Sprite; the app sends no
  Authorization header and the gateway attaches the credential. The
  stamped verdict (HTML + JSON) is uploaded back into the same Box
  folder next to the papers it judged.
- **Repo link:** <REPO_URL>
- **Demo link:** <DEMO_URL>
- **X post link:** <X_POST_URL>

## Evidence check for judges

Open `<DEMO_URL>/api/evidence`. In seeded demo mode it must show
`"mode": "seeded-demo"`, an `archive_label` starting "SEEDED DEMO
ARCHIVE", `registry_verified: false`, and SANGOTEDO-12 in
`do_not_pay`. In live mode it must show `"mode": "live"`, an
`archive_label` starting "YOUR BOX ARCHIVE", `registry_verified:
false`, and `last_box_call.ok: true` after a sync.

Judge tamper test: on the home page, use the "Judge tamper test"
buttons, or `POST /api/tamper`. Tampering re-runs the deterministic
gate on a copy and flips the stamp live; the archive is never mutated.
