# Hack-mas form answers: No Pay Yet

Fill the placeholders only with links that have been opened and
checked live. Stop before the final submit click for Fawaz's review.

- **Name:** Fawaz Ibrahim
- **Email:** fawazsibrahim@gmail.com
- **Agent name:** No Pay Yet
- **What it does (2 sentences):** Before you pay for land, haggle the
  price with Ms. Last Price (the integrated Last Price market module)
  and drop the seller's papers into Box, where your Sprite agent draws
  the lot from its survey coordinates against every lot file already
  in your Box archive. It stamps DO NOT PAY if the lot overlaps ground
  already in the archive, the deed seller is not the title holder, or a
  required paper like co-owner consent is missing — the agreed price is
  shown beside the stamp and carried in the verdict packet, but a good
  price never overrides bad papers, and it never claims a county
  records search it cannot do.
- **Connectors used:** Box, through the Sprites connector gateway. The
  Box OAuth token never enters the Sprite; the app sends no
  Authorization header and the gateway attaches the credential. The
  stamped verdict (HTML + JSON, including the Last Price `agreed_price`
  when a deal is locked) is uploaded back into the same Box folder
  next to the papers it judged. Haggling with Ms. Last Price is a
  clearly labelled typed demo fallback in this build; voice haggling
  runs through the Deepgram connector when it is live.
- **Repo link:** <REPO_URL>
- **Demo link:** <DEMO_URL>
- **X post link:** <X_POST_URL>

## Evidence check for judges

Open `<DEMO_URL>/api/evidence`. In seeded demo mode it must show
`"mode": "seeded-demo"`, an `archive_label` starting "SEEDED DEMO
ARCHIVE", `registry_verified: false`, and AUSTIN-12 in
`do_not_pay`. In live mode it must show `"mode": "live"`, an
`archive_label` starting "YOUR BOX ARCHIVE", `registry_verified:
false`, and `last_box_call.ok: true` after a sync.

Judge tamper test: on the home page, use the "Judge tamper test"
buttons, or `POST /api/tamper`. Tampering re-runs the deterministic
gate on a copy and flips the stamp live; the archive is never mutated.

Last Price check: `/api/evidence` also carries a `last_price` module
(asking $380,000 for the seeded AUSTIN-12, current/agreed price,
typed demo fallback labelling). `POST /api/haggle` with a good
argument drops the price (a strong first argument lands at about
$346,000), `POST /api/haggle/deal` locks the agreed price, and
the verdict packet JSON then includes `agreed_price` beside the
DO NOT PAY stamp. Ms. Last Price's floor is guarded in code and never sent to
the client.
