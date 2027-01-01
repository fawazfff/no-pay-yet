import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import app as npy


def seeded_store():
    tmp = tempfile.mkdtemp()
    cfg = npy.Config(env={"STATE_PATH": os.path.join(tmp, "state.json")})
    return npy.Store(cfg), cfg


class GeometryTests(unittest.TestCase):
    def test_area_rectangle(self):
        self.assertEqual(npy.polygon_area(
            [(0, 0), (30, 0), (30, 20), (0, 20)]), 600)

    def test_overlap_sixty_percent(self):
        a = [(0, 0), (30, 0), (30, 20), (0, 20)]
        b = [(12, 0), (42, 0), (42, 20), (12, 20)]
        self.assertEqual(npy.overlap_area(a, b), 360)

    def test_no_overlap_when_apart(self):
        a = [(0, 0), (30, 0), (30, 20), (0, 20)]
        b = [(60, 0), (90, 0), (90, 20), (60, 20)]
        self.assertEqual(npy.overlap_area(a, b), 0)

    def test_touching_edges_is_not_overlap(self):
        a = [(0, 0), (30, 0), (30, 20), (0, 20)]
        b = [(30, 0), (60, 0), (60, 20), (30, 20)]
        self.assertEqual(npy.overlap_area(a, b), 0)

    def test_irregular_polygons_overlap(self):
        a = [(0, 0), (20, 0), (20, 10), (10, 10), (10, 20), (0, 20)]
        b = [(5, 5), (25, 5), (15, 15), (5, 15)]
        self.assertGreater(npy.overlap_area(a, b), 0)


class ParsingTests(unittest.TestCase):
    def test_survey_paper(self):
        p = npy.parse_paper_text(
            "Document: Land Survey\nLot: X-1\n"
            "Coordinates: (0,0) (100,0) (100,65) (0,65)\n"
            "Area: 6,500 sq ft\n",
            "x-survey.txt")
        self.assertEqual(p["doc_type"], "survey_plan")
        self.assertEqual(len(p["coordinates"]), 4)
        self.assertEqual(p["claimed_area_sqft"], "6500.00")

    def test_title_policy_and_co_owners(self):
        p = npy.parse_paper_text(
            "Document: Title Policy\nLot: X-1\n"
            "Title Holder: Miller Family\nTitle No: TRAVIS-1\n"
            "Ownership: co-owned\nCo-owners: Miller\nDate: 2019-06-02\n")
        self.assertEqual(p["doc_type"], "title_policy")
        self.assertEqual(p["title_holder"], "Miller Family")

    def test_csv_bundle(self):
        path = os.path.join(os.path.dirname(__file__), "..", "samples",
                            "clean-lot-bundle.csv")
        with open(path, "rb") as fh:
            papers = npy.extract_papers("clean-lot-bundle.csv", fh.read())
        self.assertEqual(len(papers), 6)
        self.assertEqual({p["plot_id"] for p in papers}, {"AUSTIN-4"})

    def test_names_chain_middle_names(self):
        self.assertTrue(npy.names_chain("Miller Family", "Miller Family"))
        self.assertTrue(npy.names_chain("Emily Carter",
                                        "Emily Mary Carter"))
        self.assertFalse(npy.names_chain("Miller Family", "Daniel Brooks"))
        self.assertIsNone(npy.names_chain("", "Daniel Brooks"))


class VerdictTests(unittest.TestCase):
    def test_seeded_double_sale_stamps_do_not_pay(self):
        store, _ = seeded_store()
        v = store.verdict("AUSTIN-12")
        self.assertEqual(v["stamp"], "DO NOT PAY")
        text = " ".join(v["hard_flags"])
        self.assertIn("60%", text)
        self.assertIn("Names do not chain", text)
        self.assertIn("co-owner consent", text)
        self.assertEqual(v["overlaps"][0]["overlap_sqft"], 3900)

    def test_archive_plot_not_flagged_for_itself(self):
        store, _ = seeded_store()
        v = store.verdict("AUSTIN-C7")
        # It overlaps the new seller's lot, so it is flagged too: the
        # archive protects both directions. Its own papers are complete.
        self.assertNotIn("co-owner consent", " ".join(v["hard_flags"]))
        self.assertNotIn("Names do not chain", " ".join(v["hard_flags"]))

    def test_clean_bundle_papers_in_order(self):
        store, _ = seeded_store()
        path = os.path.join(os.path.dirname(__file__), "..", "samples",
                            "clean-lot-bundle.csv")
        with open(path, "rb") as fh:
            store.ingest("clean-lot-bundle.csv", fh.read(), origin="upload")
        v = store.verdict("AUSTIN-4")
        self.assertEqual(v["stamp"], "PAPERS IN ORDER")
        self.assertIn("county records search", v["next_step"])

    def test_missing_papers_hard_flag(self):
        store, _ = seeded_store()
        store.ingest("lonely-deed.txt",
                     b"Document: Warranty Deed\nLot: LONELY-1\n"
                     b"Seller: Someone\nPrice: $100,000\n",
                     origin="upload")
        v = store.verdict("LONELY-1")
        self.assertEqual(v["stamp"], "DO NOT PAY")
        self.assertIn("No survey", " ".join(v["hard_flags"]))

    def test_area_mismatch_flagged(self):
        store, _ = seeded_store()
        bundle = (
            "doc_type,plot_id,coordinates,area_sqft,doc_date\n"
            'survey_plan,BIG-1,"(100,0) (130,0) (130,20) (100,20)",900,'
            "2026-01-01\n")
        store.ingest("big.csv", bundle.encode(), origin="upload")
        v = store.verdict("BIG-1")
        self.assertIn("Size does not match", " ".join(v["hard_flags"]))

    def test_same_title_number_flagged(self):
        store, _ = seeded_store()
        store.ingest("copy-title-policy.txt",
                     b"Document: Title Policy\nLot: COPY-1\n"
                     b"Title Holder: Miller Family\n"
                     b"Title No: TRAVIS-2019-4417\nDate: 2019-06-02\n",
                     origin="upload")
        v = store.verdict("COPY-1")
        self.assertIn("already appears", " ".join(v["hard_flags"]))

    def test_dedupe_same_file(self):
        store, _ = seeded_store()
        before = len(store.state["papers"])
        store.seed()
        self.assertEqual(len(store.state["papers"]), before)


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class BoxGatewayTests(unittest.TestCase):
    def test_gateway_url_and_no_auth_header(self):
        cfg = npy.Config(env={"BOX_CONNECTION_ID": "conn-123"})
        seen = {}

        def opener(req, timeout=None):
            seen["url"] = req.full_url
            seen["headers"] = dict(req.header_items())
            return FakeResponse(json.dumps({"entries": []}).encode())

        box = npy.BoxClient(cfg, opener=opener)
        box.list_folder("0")
        self.assertEqual(
            seen["url"],
            "http://sprite.internal/v1/gateway/box/conn-123/"
            "2.0/folders/0/items?fields=id%2Cname%2Ctype%2Csize%2Csha1"
            "%2Ccreated_at%2Cmodified_at%2Cextension&limit=1000")
        self.assertNotIn("Authorization", seen["headers"])

    def test_upload_multipart_through_gateway(self):
        cfg = npy.Config(env={"BOX_CONNECTION_ID": "conn-123"})
        seen = {}

        def opener(req, timeout=None):
            seen["url"] = req.full_url
            seen["data"] = req.data
            return FakeResponse(json.dumps(
                {"entries": [{"id": "999"}]}).encode())

        box = npy.BoxClient(cfg, opener=opener)
        result = box.upload("no-pay-yet-x.html", b"<p>stamp</p>")
        # Gateway routes Box's upload host as upload/files/content
        # (verified live); attributes part must come before the file.
        self.assertTrue(seen["url"].endswith("/upload/files/content"))
        self.assertLess(seen["data"].index(b'name="attributes"'),
                        seen["data"].index(b'name="file"'))
        self.assertEqual(result["entries"][0]["id"], "999")

    def test_live_banner_rendered_server_side(self):
        live = npy.render_page("/", mode="live")
        self.assertIn("YOUR BOX ARCHIVE", live)
        self.assertNotIn("SEEDED DEMO ARCHIVE", live)
        seeded = npy.render_page("/")
        self.assertIn("SEEDED DEMO ARCHIVE", seeded)

    def test_verdict_packet_not_resynced_as_paper(self):
        self.assertTrue(npy.is_verdict_packet_name(
            "no-pay-yet-npy-abc123.json"))
        self.assertTrue(npy.is_verdict_packet_name(
            "no-pay-yet-npy-abc123.html"))
        self.assertFalse(npy.is_verdict_packet_name(
            "austin-lot-12-deed.txt"))
        self.assertFalse(npy.is_verdict_packet_name(
            "no-pay-yet-notes.txt"))

    def test_seeded_mode_refuses_box(self):
        cfg = npy.Config(env={})
        box = npy.BoxClient(cfg)
        with self.assertRaises(npy.BoxError):
            box.list_folder()


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store, cls.cfg = seeded_store()
        cls.box = npy.BoxClient(cls.cfg,
                                on_call=cls.store.record_box_call)
        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), npy.make_handler(cls.store, cls.box))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def get(self, path):
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}{path}", timeout=5) as r:
            return r.status, r.read().decode()

    def post(self, path, payload=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload or {}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def test_home_and_evidence(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("No Pay Yet", body)
        status, body = self.get("/api/evidence")
        ev = json.loads(body)
        self.assertEqual(ev["mode"], "seeded-demo")
        self.assertFalse(ev["authorization_header_sent_by_app"])
        self.assertIn("AUSTIN-12", ev["do_not_pay"])

    def test_plot_verdict_endpoint(self):
        status, body = self.get("/api/plot/AUSTIN-12")
        v = json.loads(body)
        self.assertEqual(v["stamp"], "DO NOT PAY")

    def test_sync_409_in_seeded_mode(self):
        status, body = self.post("/api/sync/box")
        self.assertEqual(status, 409)
        self.assertIn("BOX_CONNECTION_ID", body["error"])

    def test_report_flow_and_upload_409(self):
        status, report = self.post("/api/report",
                                   {"plot_id": "AUSTIN-12"})
        self.assertEqual(status, 200)
        status, body = self.get(f"/report/{report['report_id']}")
        self.assertIn("DO NOT PAY", body)
        status, body = self.post(
            f"/api/report/{report['report_id']}/upload-box")
        self.assertEqual(status, 409)

    def test_add_paper_endpoint(self):
        status, body = self.post("/api/papers", {
            "filename": "new-survey.txt",
            "content_text": "Document: Land Survey\n"
                            "Lot: NEW-1\n"
                            "Coordinates: (200,0) (300,0) (300,65) (200,65)\n"
                            "Area: 6,500 sq ft\n"})
        self.assertEqual(status, 200)
        self.assertEqual(body["papers"][0]["plot_id"], "NEW-1")


class DeterministicGateTests(unittest.TestCase):
    def test_same_papers_same_verdict_and_fingerprint(self):
        store, _ = seeded_store()
        a = store.verdict("AUSTIN-12")
        b = store.verdict("AUSTIN-12")
        self.assertEqual(a, b)
        self.assertTrue(a["gate"]["deterministic"])
        self.assertFalse(a["gate"]["model_used"])
        self.assertFalse(a["gate"]["override_available"])

    def test_paper_order_does_not_change_verdict(self):
        store, _ = seeded_store()
        papers = list(store.state["papers"])
        forward = npy.check_plot("AUSTIN-12", papers, papers)
        backward = npy.check_plot("AUSTIN-12",
                                  list(reversed(papers)),
                                  list(reversed(papers)))
        self.assertEqual(forward["stamp"], backward["stamp"])
        self.assertEqual(forward["hard_flags"], backward["hard_flags"])
        self.assertEqual(forward["gate"]["verdict_fingerprint"],
                         backward["gate"]["verdict_fingerprint"])

    def test_seeded_rules_fired_are_the_three_faults(self):
        store, _ = seeded_store()
        v = store.verdict("AUSTIN-12")
        self.assertEqual(
            set(v["gate"]["rules_fired"]),
            {"missing_co_owner_consent", "name_chain_break",
             "archive_overlap"})
        for rule in v["gate"]["rules_fired"]:
            self.assertIn(rule, {r["id"] for r in npy.GATE_RULES})

    def test_honest_archive_label_never_registry_verified(self):
        store, _ = seeded_store()
        v = store.verdict("AUSTIN-12")
        self.assertIn("SEEDED DEMO ARCHIVE", v["archive_label"])
        self.assertIn("not a county records search", v["archive_label"])
        self.assertFalse(v["registry_verified"])
        self.assertIn("never claims county-records verification",
                      v["registry_disclaimer"])
        live = npy.archive_label("live")
        self.assertIn("YOUR BOX ARCHIVE", live)
        self.assertIn("not a county records search", live)


class TamperTests(unittest.TestCase):
    def _with_clean(self):
        store, _ = seeded_store()
        path = os.path.join(os.path.dirname(__file__), "..", "samples",
                            "clean-lot-bundle.csv")
        with open(path, "rb") as fh:
            store.ingest("clean-lot-bundle.csv", fh.read(),
                         origin="upload")
        return store

    def test_tamper_coordinates_flip_clean_to_do_not_pay(self):
        store = self._with_clean()
        self.assertEqual(store.verdict("AUSTIN-4")["stamp"],
                         "PAPERS IN ORDER")
        result = store.tamper("AUSTIN-4", {"action": "move_onto_archive"})
        self.assertEqual(result["before"]["stamp"], "PAPERS IN ORDER")
        self.assertEqual(result["after"]["stamp"], "DO NOT PAY")
        self.assertTrue(result["flipped"])
        self.assertIn("archive_overlap", result["after"]["rules_fired"])
        self.assertGreater(result["after"]["overlaps"][0]
                           ["overlap_pct_of_this_plot"], 0)

    def test_tamper_custom_coordinates_and_seller_flip(self):
        store = self._with_clean()
        result = store.tamper("AUSTIN-4", {
            "coordinates": [[0, 0], [100, 0], [100, 65], [0, 65]]})
        self.assertEqual(result["after"]["stamp"], "DO NOT PAY")
        result = store.tamper("AUSTIN-4", {"seller": "A Stranger"})
        self.assertEqual(result["after"]["stamp"], "DO NOT PAY")
        self.assertIn("name_chain_break", result["after"]["rules_fired"])

    def test_tamper_delete_consent_flips_clean(self):
        store = self._with_clean()
        result = store.tamper("AUSTIN-4",
                              {"remove_doc_type": "co_owner_consent"})
        self.assertEqual(result["after"]["stamp"], "DO NOT PAY")
        self.assertIn("missing_co_owner_consent",
                      result["after"]["rules_fired"])

    def test_tamper_fixing_seeded_faults_flips_off_do_not_pay(self):
        store, _ = seeded_store()
        result = store.tamper("AUSTIN-12", {
            "action": "move_clear", "seller": "Miller Family",
            "add_co_owner_consent": True})
        self.assertEqual(result["before"]["stamp"], "DO NOT PAY")
        self.assertEqual(result["after"]["stamp"], "CHECK FIRST")
        self.assertTrue(result["flipped"])
        self.assertEqual(result["after"]["rules_fired"], [])

    def test_tamper_never_mutates_archive(self):
        store = self._with_clean()
        before = npy.papers_fingerprint(store.state["papers"])
        store.tamper("AUSTIN-4", {"action": "move_onto_archive"})
        store.tamper("AUSTIN-12", {"action": "move_clear",
                                      "seller": "Miller Family",
                                      "add_co_owner_consent": True})
        self.assertEqual(before,
                         npy.papers_fingerprint(store.state["papers"]))
        self.assertEqual(store.verdict("AUSTIN-4")["stamp"],
                         "PAPERS IN ORDER")
        self.assertEqual(store.verdict("AUSTIN-12")["stamp"],
                         "DO NOT PAY")

    def test_tamper_rejects_empty_and_bad_input(self):
        store, _ = seeded_store()
        with self.assertRaises(ValueError):
            store.tamper("AUSTIN-12", {})
        with self.assertRaises(ValueError):
            store.tamper("AUSTIN-12",
                         {"coordinates": [[0, 0], [1, 1]]})
        self.assertIsNone(store.tamper("NOPE-1",
                                       {"action": "move_clear"}))


class TamperHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store, cls.cfg = seeded_store()
        cls.box = npy.BoxClient(cls.cfg,
                                on_call=cls.store.record_box_call)
        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), npy.make_handler(cls.store, cls.box))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def get(self, path):
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}{path}", timeout=5) as r:
            return r.status, r.read().decode()

    def post(self, path, payload=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload or {}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def test_evidence_honest_label_and_gate(self):
        status, body = self.get("/api/evidence")
        ev = json.loads(body)
        self.assertIn("SEEDED DEMO ARCHIVE", ev["archive_label"])
        self.assertFalse(ev["registry_verified"])
        self.assertTrue(ev["deterministic_gate"]["deterministic"])
        self.assertIn("archive_overlap",
                      {r["id"] for r in
                       ev["deterministic_gate"]["rules"]})

    def test_home_overlap_first_and_tamper_controls(self):
        status, body = self.get("/")
        self.assertIn("SEEDED DEMO ARCHIVE", body)
        self.assertIn("overlap-headline", body)
        self.assertLess(body.index("overlap-headline"),
                        body.index("Before money moves"))
        status, body = self.get("/verdict")
        self.assertEqual(status, 200)
        self.assertIn("Judge tamper test", body)
        self.assertIn("tamper-onto", body)

    def test_tamper_endpoint_flips_and_400s(self):
        status, body = self.post("/api/tamper", {
            "plot_id": "AUSTIN-12", "action": "move_clear",
            "seller": "Miller Family", "add_co_owner_consent": True})
        self.assertEqual(status, 200)
        self.assertTrue(body["flipped"])
        self.assertFalse(body["archive_mutated"])
        status, body = self.post("/api/tamper",
                                 {"plot_id": "AUSTIN-12"})
        self.assertEqual(status, 400)
        status, body = self.post("/api/tamper", {
            "plot_id": "NOPE-1", "action": "move_clear"})
        self.assertEqual(status, 404)


GOOD_ARGUMENT = ("Hello, the papers show overlap risk and there is no "
                 "co-owner consent, another lot is cheaper, and my "
                 "funds are ready to pay today")


class LastPriceTests(unittest.TestCase):
    def test_seeded_asking_price_and_no_floor_sent_to_client(self):
        store, _ = seeded_store()
        view = store.last_price_view()
        self.assertEqual(view["module"], "Last Price market module")
        self.assertTrue(view["present"])
        self.assertEqual(view["plot_id"], "AUSTIN-12")
        self.assertEqual(view["asking_price"], 380_000)
        self.assertEqual(view["current_price"], 380_000)
        self.assertIsNone(view["agreed_price"])
        self.assertEqual(view["input_mode"], "typed demo fallback")
        self.assertIn("Deepgram", view["voice_note"])
        blob = json.dumps(view)
        self.assertNotIn("floor", blob.lower())
        self.assertNotIn(str(npy._LAST_PRICE_FLOOR), blob)
        self.assertNotIn(f"{npy._LAST_PRICE_FLOOR:,}", blob)

    def test_good_argument_drops_price_and_seller_replies(self):
        store, _ = seeded_store()
        result = store.haggle(GOOD_ARGUMENT)
        self.assertTrue(result["ok"])
        self.assertEqual(result["price"], 346_000)
        self.assertGreater(result["drop"], 0)
        self.assertIn("drop the price", result["reply"])
        self.assertEqual(store.last_price_view()["current_price"],
                         result["price"])

    def test_weak_and_rude_talk_do_not_drop_price(self):
        store, _ = seeded_store()
        weak = store.haggle("too expensive")
        self.assertEqual(weak["price"], 380_000)
        rude = store.haggle("You are a thief, drop the price")
        self.assertEqual(rude["price"], 380_000)
        insult = store.haggle("Hello, I will pay $100,000, cash ready")
        self.assertEqual(insult["price"], 380_000)

    def test_floor_is_guarded_against_every_argument_and_offer(self):
        store, _ = seeded_store()
        lines = [
            GOOD_ARGUMENT,
            "Hello, the survey papers carry risk, another lot is "
            "cheaper, full payment today, and I am a regular customer",
            "Hello, please help me: I am a student buying my first "
            "lot, it has no utilities, and I may buy two lots and "
            "bring another buyer",
            "Hello, I offer $320,000, cash ready, pay today",
            "Hello, papers overlap risk, another lot is cheaper, "
            "I offer $300,000",
            "Hello, please help me, market price is lower, "
            "wire today",
        ]
        for line in lines:
            result = store.haggle(line)
            if result["ok"]:
                self.assertGreaterEqual(result["price"],
                                        npy._LAST_PRICE_FLOOR)
        self.assertEqual(store.last_price_view()["current_price"],
                         npy._LAST_PRICE_FLOOR)

    def test_deal_locks_agreed_price_and_persists(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "state.json")
        cfg = npy.Config(env={"STATE_PATH": path})
        store = npy.Store(cfg)
        store.haggle(GOOD_ARGUMENT)
        deal = store.haggle_deal()
        self.assertTrue(deal["ok"])
        self.assertEqual(deal["status"], "deal")
        agreed = deal["agreed_price"]
        self.assertLess(agreed, 380_000)
        # Locked: further haggling is refused, DEAL again is idempotent.
        self.assertFalse(store.haggle(GOOD_ARGUMENT)["ok"])
        again = store.haggle_deal()
        self.assertTrue(again["ok"])
        self.assertEqual(again["agreed_price"], agreed)
        # Persisted: a fresh Store on the same state file sees the deal.
        reloaded = npy.Store(npy.Config(env={"STATE_PATH": path}))
        self.assertEqual(reloaded.last_price_view()["agreed_price"],
                         agreed)
        self.assertEqual(reloaded.last_price_view()["status"], "deal")
        # The floor is never written into the persisted state either.
        with open(path, encoding="utf-8") as fh:
            self.assertNotIn("floor", fh.read().lower())

    def test_reset_starts_a_fresh_haggle(self):
        store, _ = seeded_store()
        store.haggle(GOOD_ARGUMENT)
        store.haggle_deal()
        view = store.haggle_reset()
        self.assertEqual(view["status"], "haggling")
        self.assertEqual(view["current_price"], 380_000)
        self.assertIsNone(view["agreed_price"])

    def test_agreed_price_feeds_verdict_and_packet(self):
        store, _ = seeded_store()
        # Before a deal: asking shown, nothing agreed, stamp unchanged.
        before = store.verdict("AUSTIN-12")
        self.assertIsNone(before["agreed_price"])
        self.assertEqual(before["asking_price"], 380_000)
        self.assertIn("DO NOT PAY", before["price_vs_papers"])
        store.haggle(GOOD_ARGUMENT)
        agreed = store.haggle_deal()["agreed_price"]
        verdict = store.verdict("AUSTIN-12")
        self.assertEqual(verdict["stamp"], "DO NOT PAY")
        self.assertEqual(verdict["agreed_price"], agreed)
        self.assertEqual(verdict["last_price"]["agreed_price"], agreed)
        self.assertIn("does not fix bad papers",
                      verdict["price_vs_papers"])
        # DO NOT PAY packet JSON carries agreed_price at the top level
        # and inside the verdict; printable packet shows it by the stamp.
        packet = store.build_report("AUSTIN-12")
        self.assertEqual(packet["agreed_price"], agreed)
        self.assertEqual(packet["verdict"]["agreed_price"], agreed)
        self.assertEqual(packet["last_price"]["module"],
                         "Last Price market module")
        page = npy.render_report_html(packet)
        self.assertIn("Price vs papers", page)
        self.assertIn(f"${agreed:,}", page)
        self.assertIn("DO NOT PAY", page)
        blob = json.dumps(packet)
        self.assertNotIn(str(npy._LAST_PRICE_FLOOR), blob)
        self.assertNotIn("floor", blob.lower())

    def test_agreed_price_not_attached_to_other_plots(self):
        store, _ = seeded_store()
        store.haggle(GOOD_ARGUMENT)
        store.haggle_deal()
        other = store.verdict("AUSTIN-C7")
        self.assertIsNone(other["agreed_price"])
        self.assertIsNone(other["price_vs_papers"])
        self.assertTrue(other["last_price"]["present"])


class LastPriceHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store, cls.cfg = seeded_store()
        cls.box = npy.BoxClient(cls.cfg,
                                on_call=cls.store.record_box_call)
        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), npy.make_handler(cls.store, cls.box))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def get(self, path):
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}{path}", timeout=5) as r:
            return r.status, r.read().decode()

    def post(self, path, payload=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload or {}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def test_home_has_haggle_section_labelled_typed_demo(self):
        status, body = self.get("/haggle")
        self.assertEqual(status, 200)
        self.assertIn("Haggle the land price with Ms. Last Price "
                      "before paying", body)
        self.assertIn("$380,000", body)
        self.assertIn("typed demo fallback", body.lower())
        self.assertIn("Deepgram", body)
        self.assertIn("haggle-deal", body)
        self.assertIn("DEAL", body)
        self.assertNotIn(f"{npy._LAST_PRICE_FLOOR:,}", body)
        self.assertNotIn(str(npy._LAST_PRICE_FLOOR), body)

    def test_haggle_deal_packet_and_evidence_flow(self):
        status, state = self.get("/api/haggle")
        state = json.loads(state)
        self.assertEqual(state["asking_price"], 380_000)
        status, result = self.post("/api/haggle",
                                   {"text": GOOD_ARGUMENT})
        self.assertEqual(status, 200)
        self.assertLess(result["price"], 380_000)
        self.assertTrue(result["reply"])
        status, deal = self.post("/api/haggle/deal")
        self.assertEqual(status, 200)
        agreed = deal["agreed_price"]
        self.assertEqual(agreed, result["price"])
        # Haggling after the deal is a 409, empty talk a 400 after reset.
        status, _ = self.post("/api/haggle", {"text": GOOD_ARGUMENT})
        self.assertEqual(status, 409)
        # Evidence carries the last_price module with the agreed price.
        status, body = self.get("/api/evidence")
        ev = json.loads(body)
        self.assertTrue(ev["last_price"]["present"])
        self.assertEqual(ev["last_price"]["module"],
                         "Last Price market module")
        self.assertEqual(ev["last_price"]["agreed_price"], agreed)
        self.assertFalse(ev["last_price"]["floor_sent_to_client"])
        self.assertNotIn(str(npy._LAST_PRICE_FLOOR), body)
        self.assertNotIn(f"{npy._LAST_PRICE_FLOOR:,}", body)
        # Verdict + packet JSON include the agreed price beside DO NOT PAY.
        status, body = self.get("/api/plot/AUSTIN-12")
        verdict = json.loads(body)
        self.assertEqual(verdict["stamp"], "DO NOT PAY")
        self.assertEqual(verdict["agreed_price"], agreed)
        status, packet = self.post("/api/report",
                                   {"plot_id": "AUSTIN-12"})
        self.assertEqual(status, 200)
        self.assertEqual(packet["agreed_price"], agreed)
        self.assertEqual(packet["verdict"]["agreed_price"], agreed)
        status, page = self.get(f"/report/{packet['report_id']}")
        self.assertIn(f"${agreed:,}", page)
        # Reset returns to asking; empty haggle is rejected.
        status, reset = self.post("/api/haggle/reset")
        self.assertEqual(status, 200)
        self.assertEqual(reset["last_price"]["current_price"],
                         380_000)
        self.assertIsNone(reset["last_price"]["agreed_price"])
        status, _ = self.post("/api/haggle", {"text": "  "})
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()


class AggressiveRegressionTests(unittest.TestCase):
    """Bugs found by hostile fresh-user testing, 31 Dec 2026."""

    def test_degenerate_survey_never_papers_in_order(self):
        store, _ = seeded_store()
        bundle = (
            "doc_type,plot_id,location,seller,buyer,title_holder,"
            "title_no,title_kind,co_owner_name,signatories,surveyor,"
            "surveyor_license,coordinates,area_sqft,price_usd,doc_date\n"
            'survey_plan,DEGEN-1,"Austin, Lot 1, Texas",,,,,,,,K Patel,'
            'TX-1,"(200,200) (300,200) (400,200)",6500,,2026-01-01\n'
            "title_policy,DEGEN-1,,,,Emily Carter,TRAVIS-1,private,,,,,,,"
            "2020-01-01\n"
            "deed,DEGEN-1,,Emily Carter,Buyer,,,,,,,,,"
            "300000,2026-02-01\n"
            "seller_id,DEGEN-1,,Emily Carter,,,,,,,,,,,2026-02-01\n"
            "purchase_receipt,DEGEN-1,,Emily Carter,Buyer,,,,,,,,,"
            "300000,2026-02-01\n")
        store.ingest("degen.csv", bundle.encode(), origin="upload")
        verdict = store.verdict("DEGEN-1")
        self.assertEqual(verdict["stamp"], "DO NOT PAY")
        self.assertIn("missing_survey", verdict["gate"]["rules_fired"])
        self.assertFalse(npy.polygon_is_valid(
            [(0, 0), (30, 20), (30, 0), (0, 20)]))  # bow-tie

    def test_multi_plot_bundle_is_not_recycled(self):
        store, _ = seeded_store()
        path = os.path.join(os.path.dirname(__file__), "..", "samples",
                            "clean-lot-bundle.csv")
        with open(path, encoding="utf-8") as fh:
            clean = fh.read()
        rows = clean.splitlines()
        other = [r.replace("AUSTIN-4", "AUSTIN-9")
                 .replace("(200,0) (300,0) (300,65) (200,65)",
                          "(400,0) (500,0) (500,65) (400,65)")
                 .replace("TRAVIS-2020-7712", "TRAVIS-2020-9999")
                 for r in rows[1:]]
        store.ingest("multi.csv",
                     ("\n".join(rows + other) + "\n").encode(),
                     origin="upload")
        for plot_id in ("AUSTIN-4", "AUSTIN-9"):
            verdict = store.verdict(plot_id)
            self.assertNotIn("recycled_paper",
                             verdict["gate"]["rules_fired"], plot_id)
            self.assertEqual(verdict["stamp"], "PAPERS IN ORDER")

    def test_realistic_paper_fields(self):
        deed = npy.parse_paper_text(
            "Document: Warranty Deed\nLot: real-1\n"
            "Vendor's Name: Mr James Carter\nPurchaser: Alex Morgan\n"
            "Consideration: $380,000\nExecuted: 2nd June 2019",
            "deed.txt")
        self.assertEqual(deed["plot_id"], "REAL-1")
        self.assertEqual(deed["seller"], "Mr James Carter")
        self.assertEqual(deed["price_usd"], "380000.00")
        self.assertEqual(deed["doc_date"], "2019-06-02")
        policy = npy.parse_paper_text(
            "Title Policy\nLot: REAL-1\n"
            "Registered Owner: James Carter\n"
            "Policy No: TRAVIS-2018-123\nDate: June 2 2018",
            "title-policy.txt")
        self.assertEqual(policy["title_holder"], "James Carter")
        self.assertEqual(policy["title_no"], "TRAVIS-2018-123")
        self.assertEqual(policy["doc_date"], "2018-06-02")
        consent = npy.parse_paper_text(
            "Document: Co-Owner Consent\nLot: REAL-1\nCo-owners: Carter\n"
            "Signatories: Mr James Carter, Mrs Anna Carter and "
            "Mr David Carter", "consent.txt")
        self.assertEqual(len(consent["signatories"]), 3)
        self.assertEqual(npy._amount("1 lot (6,500 sq ft)"), "6500.00")
        self.assertEqual(npy._amount("65x100ft"), "6500.00")
        self.assertIsNone(npy._date("2025-02-30"))
        self.assertFalse(npy.names_chain("Family", "Miller Family"))
        self.assertTrue(npy.names_chain("J. Carter", "James Carter"))
        self.assertTrue(npy.names_chain("Mr James Carter",
                                        "James Carter"))

    def test_bom_csv_and_bare_coordinates(self):
        papers = npy.extract_papers(
            "bom.csv", ("\ufeffdoc_type,plot_id,seller\n"
                        "deed,BOM-1,Emily\n").encode())
        self.assertEqual(papers[0]["doc_type"], "deed")
        self.assertEqual(
            npy.parse_coordinates("Coordinates: 0,0; 30,0; 30,20; 0,20"),
            [(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)])
        latlng = npy.parse_coordinates(
            "Coordinates: (-97.7431,30.2672) (-97.7428,30.2672) "
            "(-97.7428,30.2674) (-97.7431,30.2674)")
        self.assertGreater(npy.polygon_area(latlng), 100)

    def test_second_survey_cannot_hide_overlap(self):
        store, _ = seeded_store()
        path = os.path.join(os.path.dirname(__file__), "..", "samples",
                            "clean-lot-bundle.csv")
        with open(path, "rb") as fh:
            store.ingest("clean.csv", fh.read(), origin="upload")
        self.assertEqual(store.verdict("AUSTIN-4")["stamp"],
                         "PAPERS IN ORDER")
        store.ingest("zzz-survey.txt", (
            "Document: Land Survey\nLot: austin-4\n"
            "Coordinates: (0,0) (100,0) (100,65) (0,65)\n"
            "Area: 6,500 sq ft\nSurveyor License: TX-9\n").encode(),
            origin="upload")
        verdict = store.verdict("AUSTIN-4")
        self.assertEqual(verdict["stamp"], "DO NOT PAY")
        self.assertIn("archive_overlap", verdict["gate"]["rules_fired"])

    def test_no_deal_does_not_lock_a_deal(self):
        store, _ = seeded_store()
        store.haggle(GOOD_ARGUMENT)
        result = store.haggle("Hello, no deal, I do not agree at all")
        self.assertNotEqual(result["status"], "deal")
        self.assertIsNone(store.last_price_view()["agreed_price"])
        result = store.haggle("you are a thief, deal")
        self.assertNotEqual(result["status"], "deal")
        self.assertEqual(npy.extract_land_offer(
            "three hundred thousand dollars, final offer"), 300_000)

    def test_tamper_rejects_nan_bool_and_huge(self):
        store, _ = seeded_store()
        for coords in ([[float("nan"), 0], [30, 0], [30, 20]],
                       [[True, 0], [30, 0], [30, 20]],
                       [[1e308, 0], [30, 0], [30, 20]],
                       [[i, i % 7] for i in range(5000)]):
            with self.assertRaises(ValueError):
                store.tamper("AUSTIN-12", {"coordinates": coords})
        with self.assertRaises(ValueError):
            store.tamper("AUSTIN-12", {"seller": {"x": 1}})

    def test_demo_reset_and_corrupt_state(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "state.json")
        cfg = npy.Config(env={"STATE_PATH": path})
        store = npy.Store(cfg)
        store.ingest("junk.txt", b"Document: Deed\nLot: JUNK-1\n",
                     origin="upload")
        store.haggle(GOOD_ARGUMENT)
        store.haggle_deal()
        plots = store.reset_demo()
        self.assertEqual({p["plot_id"] for p in plots},
                         {"AUSTIN-C7", "AUSTIN-12"})
        self.assertIsNone(store.last_price_view()["agreed_price"])
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"papers": "oops", "reports": [],
                       "last_price": {"history": "x",
                                      "current_price": "y"}}, fh)
        recovered = npy.Store(cfg)
        self.assertEqual({p["plot_id"] for p in recovered.plots()},
                         {"AUSTIN-C7", "AUSTIN-12"})

    def test_placeholder_box_id_is_not_live(self):
        cfg = npy.Config(env={"BOX_CONNECTION_ID": "{{REPLACE_ME}}"})
        self.assertFalse(cfg.live)


class MultiPageHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store, cls.cfg = seeded_store()
        cls.box = npy.BoxClient(cls.cfg,
                                on_call=cls.store.record_box_call)
        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), npy.make_handler(cls.store, cls.box))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def request(self, method, path, raw=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=raw,
            headers={"Content-Type": "application/json"}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_every_page_meta_nav_and_active_state(self):
        titles = set()
        for path in ("/", "/papers", "/haggle", "/verdict", "/evidence"):
            status, headers, body = self.request("GET", path)
            text = body.decode()
            self.assertEqual(status, 200, path)
            self.assertIn('rel="icon"', text)
            self.assertIn('property="og:title"', text)
            self.assertIn('property="og:image"', text)
            self.assertIn('name="description"', text)
            self.assertIn("aria-current=page", text)
            for href in ("/papers", "/haggle", "/verdict", "/evidence"):
                self.assertIn(f'href="{href}"', text)
            titles.add(text.split("<title>")[1].split("</title>")[0])
        self.assertEqual(len(titles), 5)
        status, _, body = self.request("GET", "/assets/app.css")
        self.assertIn(b"prefers-reduced-motion", body)
        self.assertIn(b"@view-transition", body)
        status, _, body = self.request("GET", "/assets/app.js")
        self.assertEqual(status, 200)
        status, headers, body = self.request("GET", "/favicon.svg")
        self.assertEqual(status, 200)
        self.assertIn(b"<svg", body)
        status, headers, body = self.request("GET", "/og.png")
        self.assertTrue(body.startswith(b"\x89PNG"))
        status, _, body = self.request("GET", "/no-such-page")
        self.assertEqual(status, 404)
        self.assertIn(b"not in the archive", body)
        status, _, body = self.request("HEAD", "/")
        self.assertEqual((status, body), (200, b""))
        status, _, _ = self.request("PUT", "/api/haggle", b"{}")
        self.assertEqual(status, 405)

    def test_malformed_bodies_are_400_not_500(self):
        for path, raw in (("/api/haggle", b"{oops"),
                          ("/api/haggle", b"[1,2]"),
                          ("/api/papers", b'"hi"'),
                          ("/api/tamper", b"null"),
                          ("/api/papers", json.dumps(
                              {"filename": 123,
                               "content_text": "x"}).encode()),
                          ("/api/papers", json.dumps(
                              {"filename": "x.txt",
                               "content_base64": "!!!"}).encode()),
                          ("/api/haggle", json.dumps(
                              {"text": "x" * 5000}).encode())):
            status, _, body = self.request("POST", path, raw)
            self.assertEqual(status, 400, (path, body[:120]))


class MorningRegressionTests(unittest.TestCase):
    """Bugs found by aggressive live testing, 1 Jan 2027."""

    def test_huge_csv_field_is_400_not_500(self):
        big = ("doc_type,plot_id,location\ndeed,BIG-1,"
               + "A" * 300000 + "\n").encode()
        with self.assertRaises(ValueError):
            npy.extract_papers("big.csv", big)

    def test_far_apart_latlng_lots_do_not_overlap(self):
        a = npy.parse_coordinates(
            "Coordinates: (-97.7500,30.2500) (-97.7497,30.2500) "
            "(-97.7497,30.2502) (-97.7500,30.2502)")
        b = npy.parse_coordinates(
            "Coordinates: (-73.9900,40.7300) (-73.9897,40.7300) "
            "(-73.9897,40.7302) (-73.9900,40.7302)")
        self.assertGreater(npy.polygon_area(a), 1000)
        self.assertEqual(npy.overlap_area(a, b), 0)
        self.assertGreater(npy.overlap_area(a, a), 1000)

    def test_negative_amount_is_not_positive(self):
        self.assertIsNone(npy._amount("-5000"))
        self.assertIsNone(npy._amount("$-5,000"))
        self.assertEqual(npy._amount("$5,000"), "5000.00")


class NormalUserPersonaTests(unittest.TestCase):
    """Simulated normal-user round, 1 Jan 2027 (not human testers):
    first-time/retired/investor/daughter/sloppy/UK/realtor personas."""

    def test_default_filename_does_not_turn_every_paper_into_survey(self):
        for text, expected in (
                ("Warranty Deed\nParcel ID: DEN-1\nGrantor: Elena Ruiz\n"
                 "Grantee: Maya Patel\nConsideration: $425,000\n"
                 "Date: 12/18/2026", "deed"),
                ("Title Insurance Policy\nParcel ID: DEN-1\n"
                 "Insured: Elena Ruiz\nPolicy Number: CO-1\n"
                 "Effective Date: 03/14/2022", "title_policy"),
                ("Driver License\nParcel ID: DEN-1\nName: Elena Ruiz", "seller_id"),
                ("Purchase Receipt\nParcel ID: DEN-1\n"
                 "Seller: Elena Ruiz", "purchase_receipt")):
            paper = npy.parse_paper_text(text, "new-lot-survey.txt")
            self.assertEqual(paper["doc_type"], expected, text)
            self.assertEqual(paper["plot_id"], "DEN-1")
        deed = npy.parse_paper_text(
            "Warranty Deed\nParcel ID: DEN-1\nGrantor: Elena Ruiz\n"
            "Grantee: Maya Patel\nDate: 12/18/2026", "paper.txt")
        self.assertEqual((deed["seller"], deed["buyer"],
                          deed["doc_date"]),
                         ("Elena Ruiz", "Maya Patel", "2026-12-18"))
        self.assertEqual(npy._date("20/06/2021"), "2021-06-20")
        self.assertEqual(npy._amount("65 ft x 100 ft"), "6500.00")
        self.assertEqual(npy._amount("6.500 sq ft"), "6500.00")

    def test_denver_clean_lot_not_do_not_pay_for_austin_grid(self):
        store, _ = seeded_store()
        for text in (
                "Land Survey\nParcel ID: DEN-8841\n"
                "Property Address: 4210 W 29th Ave, Denver, CO\n"
                "Surveyor: Tom Reed\nSurveyor License: CO-5510\n"
                "Coordinates: (0,0) (65,0) (65,100) (0,100)\n"
                "Lot Size: 65 ft x 100 ft\nDate: 11/02/2026",
                "Title Insurance Policy\nParcel ID: DEN-8841\n"
                "Property Address: 4210 W 29th Ave, Denver, CO\n"
                "Insured: Elena Ruiz\nPolicy Number: CO-2022-8841\n"
                "Effective Date: 03/14/2022",
                "Warranty Deed\nParcel ID: DEN-8841\n"
                "Grantor: Elena Ruiz\nGrantee: Maya Patel\n"
                "Consideration: $425,000\nDate: 12/18/2026",
                "Driver License\nParcel ID: DEN-8841\n"
                "Name: Elena Ruiz",
                "Purchase Receipt\nParcel ID: DEN-8841\n"
                "Seller: Elena Ruiz\nBuyer: Maya Patel\n"
                "Amount: $425,000\nDate: 12/18/2026"):
            store.ingest("paper.txt", text.encode(), origin="upload")
        verdict = store.verdict("DEN-8841")
        self.assertEqual(verdict["stamp"], "CHECK FIRST")
        self.assertEqual(verdict["hard_flags"], [])
        self.assertIn("Local survey grids",
                      " ".join(verdict["warnings"]))
        # Same-city overlap still stamps DO NOT PAY (seeded Austin).
        self.assertEqual(store.verdict("AUSTIN-12")["stamp"],
                         "DO NOT PAY")

    def test_joint_tenants_one_seller_needs_consent(self):
        store, _ = seeded_store()
        bundle = (
            "Document: Land Survey\nLot: SAR-22\n"
            "Location: Sarasota, Florida\nSurveyor License: FL-1\n"
            "Coordinates: (5000,5000) (5080,5000) (5080,5125) "
            "(5000,5125)\nArea: 10,000 sq ft\n",
            "Document: Title Policy\nLot: SAR-22\n"
            "Title Holder: Frank Delgado and Rosa Delgado\n"
            "Title No: FL-2021-22\nOwnership: joint tenants\n"
            "Date: June 2, 2021\n",
            "Document: Warranty Deed\nLot: SAR-22\n"
            "Seller: Frank Delgado\nBuyer: Harold Green\n"
            "Price: $289,000\nDate: 2026-12-10\n",
            "Document: Seller ID\nLot: SAR-22\nSeller: Frank Delgado\n",
            "Document: Purchase Receipt\nLot: SAR-22\n"
            "Seller: Frank Delgado\nAmount: $289,000\n")
        for text in bundle:
            store.ingest("paper.txt", text.encode(), origin="upload")
        verdict = store.verdict("SAR-22")
        self.assertEqual(verdict["stamp"], "DO NOT PAY")
        self.assertIn("missing_co_owner_consent",
                      verdict["gate"]["rules_fired"])

    def test_accents_hyphens_and_ampersand_consent(self):
        self.assertTrue(npy.names_chain("José García", "jose garcia"))
        self.assertTrue(npy.names_chain("Mary Jane Watson",
                                        "Mary-Jane Watson"))
        self.assertTrue(npy.names_chain("Smith Family Trust",
                                        "John Smith, Trustee"))
        self.assertEqual(
            len(npy._split_signatories("Jose Garcia & Maria Garcia")), 2)

    def test_realtor_csv_headers(self):
        store, _ = seeded_store()
        csv_text = (
            "Document Type,Parcel,Address,Seller Name,Buyer Name,"
            "Title Holder,Policy Number,Boundary Coordinates,Lot Size,"
            "Price,Date\n"
            'SURVEY,NSH-5,"Nashville, Tennessee",,,,,'
            '"(18000,0) (18080,0) (18080,100) (18000,100)",'
            '"8,000 sq ft",,2026-11-01\n'
            'TITLE,NSH-5,"Nashville, Tennessee",,,Dana Cole,'
            'TN-2019-5,,,,"$240,000",2019-03-01\n'
            'DEED,NSH-5,,Dana Cole,Ryan Park,,,,,"$240,000",'
            '2026-12-01\n'
            "SELLER ID,NSH-5,,Dana Cole,,,,,,,2026-12-01\n"
            'RECEIPT,NSH-5,,Dana Cole,Ryan Park,,,,,"$240,000",'
            '2026-12-01\n')
        # Surveyor licence is not in the sheet: CHECK FIRST, not a
        # fragmented UNKNOWN-PLOT bundle.
        store.ingest("realtor-lot.csv", csv_text.encode(),
                     origin="upload")
        verdict = store.verdict("NSH-5")
        self.assertIsNotNone(verdict)
        self.assertEqual(verdict["hard_flags"], [])
        self.assertEqual(verdict["stamp"], "CHECK FIRST")

    def test_haggle_normal_shorthand_and_spanish(self):
        self.assertEqual(
            npy.extract_land_offer("can you do 340? thats my max"),
            340_000)
        self.assertEqual(npy.extract_land_offer("335?"), 335_000)
        store, _ = seeded_store()
        result = store.haggle(
            "hi, can you do 340? thats my max, im preapproved and "
            "can close friday")
        self.assertLess(result["price"], 355_000)
        store.haggle_reset()
        result = store.haggle(
            "hola, es muy caro, tengo el dinero listo para pagar hoy")
        self.assertLess(result["price"], 380_000)

    def test_live_mode_has_no_dead_reset_button_and_pitch_fixed(self):
        live = npy.render_page("/papers", mode="live")
        self.assertNotIn("Reset seeded demo", live)
        self.assertIn("Live Box mode", live)
        seeded = npy.render_page("/papers")
        self.assertIn("Reset seeded demo", seeded)
        home = npy.render_page("/", mode="live")
        self.assertNotIn("Ms. Last Price\n Last Price", home)
        self.assertIn('value="paper.txt"', live)

    def test_lat_lng_google_order_and_corners_label(self):
        pts = npy.parse_coordinates(
            "Corners: (30.2672, -97.7431) (30.2672, -97.7428) "
            "(30.2674, -97.7428) (30.2674, -97.7431)")
        self.assertGreater(npy.polygon_area(pts), 100)


class Phase1NormalHumanTests(unittest.TestCase):
    """Four different normal users, own data, live 1 Jan 2027:
    Phoenix first-timer (one paste), Tulsa estate, Charlotte LLC GPS,
    Boise husband-and-wife. Simulated, not human testers."""

    def test_one_paste_whole_bundle_splits_into_papers(self):
        store, _ = seeded_store()
        bundle = (
            "Here is everything the seller sent me:\n\n"
            "Land Survey\nParcel ID: PHX-331\n"
            "Property Address: 18th Ave, Phoenix, AZ\n"
            "Surveyor: Dana Kim, License AZ-2211\n"
            "Coordinates: (10000,0) (10075,0) (10075,110) (10000,110)\n"
            "Lot Size: 8,250 sq ft\nDate: 11/10/2026\n\n"
            "Title Insurance Policy\nParcel ID: PHX-331\n"
            "Insured: Priya Nair\nPolicy Number: AZ-2023-331\n"
            "Effective Date: 05/01/2023\n\n"
            "Warranty Deed\nParcel ID: PHX-331\nGrantor: Priya Nair\n"
            "Grantee: Maya Patel\nConsideration: $315,000\n"
            "Date: 12/15/2026\n\n"
            "Driver License\nParcel ID: PHX-331\nName: Priya Nair\n\n"
            "Purchase Receipt\nParcel ID: PHX-331\nSeller: Priya Nair\n"
            "Buyer: Maya Patel\nAmount: $315,000\nDate: 12/15/2026")
        papers, created = store.ingest("paper.txt", bundle.encode(),
                                       origin="upload")
        self.assertEqual(created, 5)
        self.assertEqual(store.verdict("PHX-331")["stamp"],
                         "PAPERS IN ORDER")

    def test_estate_executor_asks_for_authority_paper(self):
        store, _ = seeded_store()
        for text in (
                "Land Survey\nLot: TUL-88\nLocation: Tulsa, Oklahoma\n"
                "Surveyor License: OK-778\n"
                "Coordinates: (20000,0) (20099,0) (20099,110) "
                "(20000,110)\nArea: 0.25 acres\nDate: 2026-10-02",
                "Title Policy\nLot: TUL-88\nLocation: Tulsa, Oklahoma\n"
                "Title Holder: Estate of Walter Price\n"
                "Title No: OK-2020-88\nOwnership: estate\n"
                "Date: 2020-04-01",
                "Warranty Deed\nLot: TUL-88\nSeller: Carol Price, "
                "Executor of the Estate of Walter Price\n"
                "Buyer: Harold Green\nPrice: $165,000\n"
                "Date: 2026-12-01",
                "Seller ID\nLot: TUL-88\nSeller: Carol Price",
                "Purchase Receipt\nLot: TUL-88\nSeller: Carol Price\n"
                "Amount: $165,000"):
            store.ingest("paper.txt", text.encode(), origin="upload")
        verdict = store.verdict("TUL-88")
        self.assertEqual(verdict["stamp"], "CHECK FIRST")
        self.assertIn("authority", " ".join(verdict["warnings"]))

    def test_gps_lat_lng_east_of_minus_90_draws_real_size(self):
        pts = npy.parse_coordinates(
            "GPS corners: 35.2271,-80.8431; 35.2271,-80.8428; "
            "35.2273,-80.8428; 35.2273,-80.8431")
        self.assertGreater(npy.polygon_area(pts), 6000)
        self.assertLess(npy.polygon_area(pts), 7000)

    def test_husband_and_wife_one_seller_needs_consent(self):
        store, _ = seeded_store()
        for text in (
                "land survey\nlot id: boise-7\nlocation: Boise, Idaho\n"
                "surveyor license: ID-123\n"
                "corners: (30000,0) (30075,0) (30075,100) (30000,100)\n"
                "area: about 7,500 square feet\ndate: Dec 5th, 2026",
                "title policy\nlot id: boise-7\n"
                "title holder: Bob & Sue Johnson\ntitle no: ID-2019-7\n"
                "ownership: husband and wife\ndate: June 2, 2019",
                "warranty deed\nlot id: boise-7\nseller - bob johnson\n"
                "price: 210k\ndate: Dec 20th, 2026",
                "seller id\nlot id: boise-7\nseller: bob johnson",
                "purchase receipt\nlot id: boise-7\n"
                "seller: bob johnson\namount: 210k"):
            store.ingest("paper.txt", text.encode(), origin="upload")
        verdict = store.verdict("BOISE-7")
        self.assertEqual(verdict["stamp"], "DO NOT PAY")
        self.assertIn("missing_co_owner_consent",
                      verdict["gate"]["rules_fired"])
        # Both spouses on the deed: no separate consent needed.
        store2, _ = seeded_store()
        for text in (
                "Land Survey\nLot: REN-3\nLocation: Reno, Nevada\n"
                "Surveyor License: NV-5\n"
                "Coordinates: (40000,0) (40060,0) (40060,100) "
                "(40000,100)\nArea: 6,000 sq ft",
                "Title Policy\nLot: REN-3\n"
                "Title Holder: Ana Ruiz and Luis Ruiz\n"
                "Title No: NV-2018-3\nOwnership: husband and wife\n"
                "Date: 2018-01-01",
                "Warranty Deed\nLot: REN-3\n"
                "Seller: Ana Ruiz and Luis Ruiz\nPrice: $240,000\n"
                "Date: 2026-12-01",
                "Seller ID\nLot: REN-3\nSeller: Ana Ruiz",
                "Purchase Receipt\nLot: REN-3\nSeller: Ana Ruiz\n"
                "Amount: $240,000"):
            store2.ingest("paper.txt", text.encode(), origin="upload")
        self.assertNotIn("missing_co_owner_consent",
                         store2.verdict("REN-3")["gate"]["rules_fired"])

    def test_casual_and_retired_haggle_phrasing_moves_price(self):
        store, _ = seeded_store()
        result = store.haggle(
            "hey sorry, mum and dad love it but 380 is just too much "
            "for them, is there any wiggle room at all?")
        self.assertLess(result["price"], 380_000)
        store.haggle_reset()
        result = store.haggle(
            "Hello, we are retired and on a fixed income. Another "
            "lot near us is cheaper. We can pay in full this week if "
            "you can meet us at $340,000.")
        self.assertLess(result["price"], 380_000)
