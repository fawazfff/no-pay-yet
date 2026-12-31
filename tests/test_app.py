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
            "Document: Registered Survey Plan\nPlot: X-1\n"
            "Coordinates: (0,0) (30,0) (30,20) (0,20)\nArea: 600 sqm\n",
            "x-survey.txt")
        self.assertEqual(p["doc_type"], "survey_plan")
        self.assertEqual(len(p["coordinates"]), 4)
        self.assertEqual(p["claimed_area_sqm"], "600.00")

    def test_cofo_and_family(self):
        p = npy.parse_paper_text(
            "Document: Certificate of Occupancy\nPlot: X-1\n"
            "Title Holder: Bello Family\nTitle No: LAG/1\n"
            "Land Type: family\nFamily: Bello\nDate: 2019-06-02\n")
        self.assertEqual(p["doc_type"], "c_of_o")
        self.assertEqual(p["title_holder"], "Bello Family")

    def test_csv_bundle(self):
        path = os.path.join(os.path.dirname(__file__), "..", "samples",
                            "clean-plot-bundle.csv")
        with open(path, "rb") as fh:
            papers = npy.extract_papers("clean-plot-bundle.csv", fh.read())
        self.assertEqual(len(papers), 6)
        self.assertEqual({p["plot_id"] for p in papers}, {"LEKKI-4"})

    def test_names_chain_middle_names(self):
        self.assertTrue(npy.names_chain("Bello Family", "Bello Family"))
        self.assertTrue(npy.names_chain("Adaeze Okafor",
                                        "Adaeze Mary Okafor"))
        self.assertFalse(npy.names_chain("Bello Family", "Musa Danjuma"))
        self.assertIsNone(npy.names_chain("", "Musa Danjuma"))


class VerdictTests(unittest.TestCase):
    def test_seeded_double_sale_stamps_do_not_pay(self):
        store, _ = seeded_store()
        v = store.verdict("SANGOTEDO-12")
        self.assertEqual(v["stamp"], "DO NOT PAY")
        text = " ".join(v["hard_flags"])
        self.assertIn("60%", text)
        self.assertIn("Names do not chain", text)
        self.assertIn("family consent", text)
        self.assertEqual(v["overlaps"][0]["overlap_sqm"], 360)

    def test_archive_plot_not_flagged_for_itself(self):
        store, _ = seeded_store()
        v = store.verdict("AJAH-C7")
        # It overlaps the new seller's plot, so it is flagged too — the
        # archive protects both directions. Its own papers are complete.
        self.assertNotIn("family consent", " ".join(v["hard_flags"]))
        self.assertNotIn("Names do not chain", " ".join(v["hard_flags"]))

    def test_clean_bundle_papers_in_order(self):
        store, _ = seeded_store()
        path = os.path.join(os.path.dirname(__file__), "..", "samples",
                            "clean-plot-bundle.csv")
        with open(path, "rb") as fh:
            store.ingest("clean-plot-bundle.csv", fh.read(), origin="upload")
        v = store.verdict("LEKKI-4")
        self.assertEqual(v["stamp"], "PAPERS IN ORDER")
        self.assertIn("Registry search", v["next_step"])

    def test_missing_papers_hard_flag(self):
        store, _ = seeded_store()
        store.ingest("lonely-deed.txt",
                     b"Document: Deed of Assignment\nPlot: LONELY-1\n"
                     b"Seller: Someone\nPrice: NGN 10,000,000\n",
                     origin="upload")
        v = store.verdict("LONELY-1")
        self.assertEqual(v["stamp"], "DO NOT PAY")
        self.assertIn("No survey plan", " ".join(v["hard_flags"]))

    def test_area_mismatch_flagged(self):
        store, _ = seeded_store()
        bundle = (
            "doc_type,plot_id,coordinates,area_sqm,doc_date\n"
            'survey_plan,BIG-1,"(100,0) (130,0) (130,20) (100,20)",900,'
            "2026-01-01\n")
        store.ingest("big.csv", bundle.encode(), origin="upload")
        v = store.verdict("BIG-1")
        self.assertIn("Size does not match", " ".join(v["hard_flags"]))

    def test_same_title_number_flagged(self):
        store, _ = seeded_store()
        store.ingest("copy-cofo.txt",
                     b"Document: Certificate of Occupancy\nPlot: COPY-1\n"
                     b"Title Holder: Bello Family\n"
                     b"Title No: LAG/CofO/2019/4417\nDate: 2019-06-02\n",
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
            "sangotedo-plot-12-deed.txt"))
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
        self.assertIn("SANGOTEDO-12", ev["do_not_pay"])

    def test_plot_verdict_endpoint(self):
        status, body = self.get("/api/plot/SANGOTEDO-12")
        v = json.loads(body)
        self.assertEqual(v["stamp"], "DO NOT PAY")

    def test_sync_409_in_seeded_mode(self):
        status, body = self.post("/api/sync/box")
        self.assertEqual(status, 409)
        self.assertIn("BOX_CONNECTION_ID", body["error"])

    def test_report_flow_and_upload_409(self):
        status, report = self.post("/api/report",
                                   {"plot_id": "SANGOTEDO-12"})
        self.assertEqual(status, 200)
        status, body = self.get(f"/report/{report['report_id']}")
        self.assertIn("DO NOT PAY", body)
        status, body = self.post(
            f"/api/report/{report['report_id']}/upload-box")
        self.assertEqual(status, 409)

    def test_add_paper_endpoint(self):
        status, body = self.post("/api/papers", {
            "filename": "new-survey.txt",
            "content_text": "Document: Registered Survey Plan\n"
                            "Plot: NEW-1\n"
                            "Coordinates: (200,0) (230,0) (230,20) (200,20)\n"
                            "Area: 600 sqm\n"})
        self.assertEqual(status, 200)
        self.assertEqual(body["papers"][0]["plot_id"], "NEW-1")


class DeterministicGateTests(unittest.TestCase):
    def test_same_papers_same_verdict_and_fingerprint(self):
        store, _ = seeded_store()
        a = store.verdict("SANGOTEDO-12")
        b = store.verdict("SANGOTEDO-12")
        self.assertEqual(a, b)
        self.assertTrue(a["gate"]["deterministic"])
        self.assertFalse(a["gate"]["model_used"])
        self.assertFalse(a["gate"]["override_available"])

    def test_paper_order_does_not_change_verdict(self):
        store, _ = seeded_store()
        papers = list(store.state["papers"])
        forward = npy.check_plot("SANGOTEDO-12", papers, papers)
        backward = npy.check_plot("SANGOTEDO-12",
                                  list(reversed(papers)),
                                  list(reversed(papers)))
        self.assertEqual(forward["stamp"], backward["stamp"])
        self.assertEqual(forward["hard_flags"], backward["hard_flags"])
        self.assertEqual(forward["gate"]["verdict_fingerprint"],
                         backward["gate"]["verdict_fingerprint"])

    def test_seeded_rules_fired_are_the_three_faults(self):
        store, _ = seeded_store()
        v = store.verdict("SANGOTEDO-12")
        self.assertEqual(
            set(v["gate"]["rules_fired"]),
            {"missing_family_consent", "name_chain_break",
             "archive_overlap"})
        for rule in v["gate"]["rules_fired"]:
            self.assertIn(rule, {r["id"] for r in npy.GATE_RULES})

    def test_honest_archive_label_never_registry_verified(self):
        store, _ = seeded_store()
        v = store.verdict("SANGOTEDO-12")
        self.assertIn("SEEDED DEMO ARCHIVE", v["archive_label"])
        self.assertIn("not a Lands Registry search", v["archive_label"])
        self.assertFalse(v["registry_verified"])
        self.assertIn("never claims registry verification",
                      v["registry_disclaimer"])
        live = npy.archive_label("live")
        self.assertIn("YOUR BOX ARCHIVE", live)
        self.assertIn("not a Lands Registry search", live)


class TamperTests(unittest.TestCase):
    def _with_clean(self):
        store, _ = seeded_store()
        path = os.path.join(os.path.dirname(__file__), "..", "samples",
                            "clean-plot-bundle.csv")
        with open(path, "rb") as fh:
            store.ingest("clean-plot-bundle.csv", fh.read(),
                         origin="upload")
        return store

    def test_tamper_coordinates_flip_clean_to_do_not_pay(self):
        store = self._with_clean()
        self.assertEqual(store.verdict("LEKKI-4")["stamp"],
                         "PAPERS IN ORDER")
        result = store.tamper("LEKKI-4", {"action": "move_onto_archive"})
        self.assertEqual(result["before"]["stamp"], "PAPERS IN ORDER")
        self.assertEqual(result["after"]["stamp"], "DO NOT PAY")
        self.assertTrue(result["flipped"])
        self.assertIn("archive_overlap", result["after"]["rules_fired"])
        self.assertGreater(result["after"]["overlaps"][0]
                           ["overlap_pct_of_this_plot"], 0)

    def test_tamper_custom_coordinates_and_seller_flip(self):
        store = self._with_clean()
        result = store.tamper("LEKKI-4", {
            "coordinates": [[0, 0], [30, 0], [30, 20], [0, 20]]})
        self.assertEqual(result["after"]["stamp"], "DO NOT PAY")
        result = store.tamper("LEKKI-4", {"seller": "A Stranger"})
        self.assertEqual(result["after"]["stamp"], "DO NOT PAY")
        self.assertIn("name_chain_break", result["after"]["rules_fired"])

    def test_tamper_delete_consent_flips_clean(self):
        store = self._with_clean()
        result = store.tamper("LEKKI-4",
                              {"remove_doc_type": "family_consent"})
        self.assertEqual(result["after"]["stamp"], "DO NOT PAY")
        self.assertIn("missing_family_consent",
                      result["after"]["rules_fired"])

    def test_tamper_fixing_seeded_faults_flips_off_do_not_pay(self):
        store, _ = seeded_store()
        result = store.tamper("SANGOTEDO-12", {
            "action": "move_clear", "seller": "Bello Family",
            "add_family_consent": True})
        self.assertEqual(result["before"]["stamp"], "DO NOT PAY")
        self.assertEqual(result["after"]["stamp"], "CHECK FIRST")
        self.assertTrue(result["flipped"])
        self.assertEqual(result["after"]["rules_fired"], [])

    def test_tamper_never_mutates_archive(self):
        store = self._with_clean()
        before = npy.papers_fingerprint(store.state["papers"])
        store.tamper("LEKKI-4", {"action": "move_onto_archive"})
        store.tamper("SANGOTEDO-12", {"action": "move_clear",
                                      "seller": "Bello Family",
                                      "add_family_consent": True})
        self.assertEqual(before,
                         npy.papers_fingerprint(store.state["papers"]))
        self.assertEqual(store.verdict("LEKKI-4")["stamp"],
                         "PAPERS IN ORDER")
        self.assertEqual(store.verdict("SANGOTEDO-12")["stamp"],
                         "DO NOT PAY")

    def test_tamper_rejects_empty_and_bad_input(self):
        store, _ = seeded_store()
        with self.assertRaises(ValueError):
            store.tamper("SANGOTEDO-12", {})
        with self.assertRaises(ValueError):
            store.tamper("SANGOTEDO-12",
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
            "plot_id": "SANGOTEDO-12", "action": "move_clear",
            "seller": "Bello Family", "add_family_consent": True})
        self.assertEqual(status, 200)
        self.assertTrue(body["flipped"])
        self.assertFalse(body["archive_mutated"])
        status, body = self.post("/api/tamper",
                                 {"plot_id": "SANGOTEDO-12"})
        self.assertEqual(status, 400)
        status, body = self.post("/api/tamper", {
            "plot_id": "NOPE-1", "action": "move_clear"})
        self.assertEqual(status, 404)


GOOD_ARGUMENT = ("Mama abeg, the papers get overlap risk, no family "
                 "consent, other plot cheaper and my cash is ready to "
                 "pay today")


class LastPriceTests(unittest.TestCase):
    def test_seeded_asking_price_and_no_floor_sent_to_client(self):
        store, _ = seeded_store()
        view = store.last_price_view()
        self.assertEqual(view["module"], "Last Price market module")
        self.assertTrue(view["present"])
        self.assertEqual(view["plot_id"], "SANGOTEDO-12")
        self.assertEqual(view["asking_price"], 38_000_000)
        self.assertEqual(view["current_price"], 38_000_000)
        self.assertIsNone(view["agreed_price"])
        self.assertEqual(view["input_mode"], "typed demo fallback")
        self.assertIn("Deepgram", view["voice_note"])
        blob = json.dumps(view)
        self.assertNotIn("floor", blob.lower())
        self.assertNotIn(str(npy._LAST_PRICE_FLOOR), blob)
        self.assertNotIn(f"{npy._LAST_PRICE_FLOOR:,}", blob)

    def test_good_argument_drops_price_and_mama_replies(self):
        store, _ = seeded_store()
        result = store.haggle(GOOD_ARGUMENT)
        self.assertTrue(result["ok"])
        self.assertLess(result["price"], 38_000_000)
        self.assertGreater(result["drop"], 0)
        self.assertIn("drop am", result["reply"])
        self.assertEqual(store.last_price_view()["current_price"],
                         result["price"])

    def test_weak_and_rude_talk_do_not_drop_price(self):
        store, _ = seeded_store()
        weak = store.haggle("too expensive")
        self.assertEqual(weak["price"], 38_000_000)
        rude = store.haggle("Mama you be thief, abeg drop am")
        self.assertEqual(rude["price"], 38_000_000)
        insult = store.haggle("Mama abeg, I go pay 10 million, cash ready")
        self.assertEqual(insult["price"], 38_000_000)

    def test_floor_is_guarded_against_every_argument_and_offer(self):
        store, _ = seeded_store()
        lines = [
            GOOD_ARGUMENT,
            "Mama, survey papers risk, another plot cheaper, full "
            "payment today, I be regular customer",
            "Mama abeg student, first land, no road, no water, "
            "I go buy two plots, bring another buyer",
            "Mama, deed and title holder no chain, registry risk, "
            "competitor cheaper elsewhere, money ready",
            "Mama abeg, I offer 25 million, cash ready, pay today",
            "Mama, papers overlap risk, other plot cheaper, "
            "I offer 20 million",
            "Mama please help me, children, salary never come, "
            "market price lower, transfer today",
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
        self.assertLess(agreed, 38_000_000)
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
        self.assertEqual(view["current_price"], 38_000_000)
        self.assertIsNone(view["agreed_price"])

    def test_agreed_price_feeds_verdict_and_packet(self):
        store, _ = seeded_store()
        # Before a deal: asking shown, nothing agreed, stamp unchanged.
        before = store.verdict("SANGOTEDO-12")
        self.assertIsNone(before["agreed_price"])
        self.assertEqual(before["asking_price"], 38_000_000)
        self.assertIn("DO NOT PAY", before["price_vs_papers"])
        store.haggle(GOOD_ARGUMENT)
        agreed = store.haggle_deal()["agreed_price"]
        verdict = store.verdict("SANGOTEDO-12")
        self.assertEqual(verdict["stamp"], "DO NOT PAY")
        self.assertEqual(verdict["agreed_price"], agreed)
        self.assertEqual(verdict["last_price"]["agreed_price"], agreed)
        self.assertIn("does not fix bad papers",
                      verdict["price_vs_papers"])
        # DO NOT PAY packet JSON carries agreed_price at the top level
        # and inside the verdict; printable packet shows it by the stamp.
        packet = store.build_report("SANGOTEDO-12")
        self.assertEqual(packet["agreed_price"], agreed)
        self.assertEqual(packet["verdict"]["agreed_price"], agreed)
        self.assertEqual(packet["last_price"]["module"],
                         "Last Price market module")
        page = npy.render_report_html(packet)
        self.assertIn("Price vs papers", page)
        self.assertIn(f"₦{agreed:,}", page)
        self.assertIn("DO NOT PAY", page)
        blob = json.dumps(packet)
        self.assertNotIn(str(npy._LAST_PRICE_FLOOR), blob)
        self.assertNotIn("floor", blob.lower())

    def test_agreed_price_not_attached_to_other_plots(self):
        store, _ = seeded_store()
        store.haggle(GOOD_ARGUMENT)
        store.haggle_deal()
        other = store.verdict("AJAH-C7")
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
        self.assertIn("Haggle the land price with Mama Last Price "
                      "before paying", body)
        self.assertIn("₦38,000,000", body)
        self.assertIn("typed demo fallback", body.lower())
        self.assertIn("Deepgram", body)
        self.assertIn("haggle-deal", body)
        self.assertIn("DEAL", body)
        self.assertNotIn(f"{npy._LAST_PRICE_FLOOR:,}", body)
        self.assertNotIn(str(npy._LAST_PRICE_FLOOR), body)

    def test_haggle_deal_packet_and_evidence_flow(self):
        status, state = self.get("/api/haggle")
        state = json.loads(state)
        self.assertEqual(state["asking_price"], 38_000_000)
        status, result = self.post("/api/haggle",
                                   {"text": GOOD_ARGUMENT})
        self.assertEqual(status, 200)
        self.assertLess(result["price"], 38_000_000)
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
        status, body = self.get("/api/plot/SANGOTEDO-12")
        verdict = json.loads(body)
        self.assertEqual(verdict["stamp"], "DO NOT PAY")
        self.assertEqual(verdict["agreed_price"], agreed)
        status, packet = self.post("/api/report",
                                   {"plot_id": "SANGOTEDO-12"})
        self.assertEqual(status, 200)
        self.assertEqual(packet["agreed_price"], agreed)
        self.assertEqual(packet["verdict"]["agreed_price"], agreed)
        status, page = self.get(f"/report/{packet['report_id']}")
        self.assertIn(f"₦{agreed:,}", page)
        # Reset returns to asking; empty haggle is rejected.
        status, reset = self.post("/api/haggle/reset")
        self.assertEqual(status, 200)
        self.assertEqual(reset["last_price"]["current_price"],
                         38_000_000)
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
            "title_no,title_kind,family_name,signatories,surveyor,"
            "surveyor_reg,coordinates,area_sqm,price_ngn,doc_date\n"
            'survey_plan,DEGEN-1,"Ibeju, Plot 1",,,,,,,,A Bello,'
            'SURCON 1,"(200,200) (230,200) (260,200)",600,,2026-01-01\n'
            "c_of_o,DEGEN-1,,,,Adaeze Okafor,LAG/1,private,,,,,,,"
            "2020-01-01\n"
            "deed_of_assignment,DEGEN-1,,Adaeze Okafor,Buyer,,,,,,,,,"
            "30000000,2026-02-01\n"
            "seller_id,DEGEN-1,,Adaeze Okafor,,,,,,,,,,,2026-02-01\n"
            "purchase_receipt,DEGEN-1,,Adaeze Okafor,Buyer,,,,,,,,,"
            "30000000,2026-02-01\n")
        store.ingest("degen.csv", bundle.encode(), origin="upload")
        verdict = store.verdict("DEGEN-1")
        self.assertEqual(verdict["stamp"], "DO NOT PAY")
        self.assertIn("missing_survey", verdict["gate"]["rules_fired"])
        self.assertFalse(npy.polygon_is_valid(
            [(0, 0), (30, 20), (30, 0), (0, 20)]))  # bow-tie

    def test_multi_plot_bundle_is_not_recycled(self):
        store, _ = seeded_store()
        path = os.path.join(os.path.dirname(__file__), "..", "samples",
                            "clean-plot-bundle.csv")
        with open(path, encoding="utf-8") as fh:
            clean = fh.read()
        rows = clean.splitlines()
        other = [r.replace("LEKKI-4", "LEKKI-9")
                 .replace("(60,0) (90,0) (90,20) (60,20)",
                          "(160,0) (190,0) (190,20) (160,20)")
                 .replace("LAG/CofO/2020/7712", "LAG/CofO/2020/9999")
                 for r in rows[1:]]
        store.ingest("multi.csv",
                     ("\n".join(rows + other) + "\n").encode(),
                     origin="upload")
        for plot_id in ("LEKKI-4", "LEKKI-9"):
            verdict = store.verdict(plot_id)
            self.assertNotIn("recycled_paper",
                             verdict["gate"]["rules_fired"], plot_id)
            self.assertEqual(verdict["stamp"], "PAPERS IN ORDER")

    def test_realistic_paper_fields(self):
        deed = npy.parse_paper_text(
            "Document: Deed of Assignment\nPlot: real-1\n"
            "Vendor's Name: Chief Emeka Nwosu\nPurchaser: Femi Ade\n"
            "Consideration: NGN 38 million\nExecuted: 2nd June 2019",
            "deed.txt")
        self.assertEqual(deed["plot_id"], "REAL-1")
        self.assertEqual(deed["seller"], "Chief Emeka Nwosu")
        self.assertEqual(deed["price_ngn"], "38000000.00")
        self.assertEqual(deed["doc_date"], "2019-06-02")
        cofo = npy.parse_paper_text(
            "Certificate of Occupancy\nPlot: REAL-1\n"
            "Registered Owner: Emeka Nwosu\n"
            "Certificate No: LAG/CofO/2018/123\nDate: June 2 2018",
            "cofo.txt")
        self.assertEqual(cofo["title_holder"], "Emeka Nwosu")
        self.assertEqual(cofo["title_no"], "LAG/CofO/2018/123")
        self.assertEqual(cofo["doc_date"], "2018-06-02")
        consent = npy.parse_paper_text(
            "Document: Family Consent\nPlot: REAL-1\nFamily: Nwosu\n"
            "Signatories: Chief Emeka Nwosu, Mrs Ngozi Nwosu and "
            "Mr Chidi Nwosu", "consent.txt")
        self.assertEqual(len(consent["signatories"]), 3)
        self.assertEqual(npy._amount("1 plot (600 sqm)"), "600.00")
        self.assertEqual(npy._amount("60x100ft"), "557.42")
        self.assertIsNone(npy._date("2025-02-30"))
        self.assertFalse(npy.names_chain("Family", "Bello Family"))
        self.assertTrue(npy.names_chain("E. Nwosu", "Emeka Nwosu"))
        self.assertTrue(npy.names_chain("Chief Emeka Nwosu",
                                        "Emeka Nwosu"))

    def test_bom_csv_and_bare_coordinates(self):
        papers = npy.extract_papers(
            "bom.csv", ("\ufeffdoc_type,plot_id,seller\n"
                        "deed_of_assignment,BOM-1,Adaeze\n").encode())
        self.assertEqual(papers[0]["doc_type"], "deed_of_assignment")
        self.assertEqual(
            npy.parse_coordinates("Coordinates: 0,0; 30,0; 30,20; 0,20"),
            [(0.0, 0.0), (30.0, 0.0), (30.0, 20.0), (0.0, 20.0)])
        latlng = npy.parse_coordinates(
            "Coordinates: (3.5852,6.4698) (3.5855,6.4698) "
            "(3.5855,6.4700) (3.5852,6.4700)")
        self.assertGreater(npy.polygon_area(latlng), 100)

    def test_second_survey_cannot_hide_overlap(self):
        store, _ = seeded_store()
        path = os.path.join(os.path.dirname(__file__), "..", "samples",
                            "clean-plot-bundle.csv")
        with open(path, "rb") as fh:
            store.ingest("clean.csv", fh.read(), origin="upload")
        self.assertEqual(store.verdict("LEKKI-4")["stamp"],
                         "PAPERS IN ORDER")
        store.ingest("zzz-survey.txt", (
            "Document: Registered Survey Plan\nPlot: lekki-4\n"
            "Coordinates: (0,0) (30,0) (30,20) (0,20)\n"
            "Area: 600 sqm\nSurveyor Reg: SURCON 9\n").encode(),
            origin="upload")
        verdict = store.verdict("LEKKI-4")
        self.assertEqual(verdict["stamp"], "DO NOT PAY")
        self.assertIn("archive_overlap", verdict["gate"]["rules_fired"])

    def test_no_deal_does_not_lock_a_deal(self):
        store, _ = seeded_store()
        store.haggle(GOOD_ARGUMENT)
        result = store.haggle("Mama, no deal o, I no agree at all")
        self.assertNotEqual(result["status"], "deal")
        self.assertIsNone(store.last_price_view()["agreed_price"])
        result = store.haggle("you be thief, deal")
        self.assertNotEqual(result["status"], "deal")
        self.assertEqual(npy.extract_land_offer(
            "thirty million naira last"), 30_000_000)

    def test_tamper_rejects_nan_bool_and_huge(self):
        store, _ = seeded_store()
        for coords in ([[float("nan"), 0], [30, 0], [30, 20]],
                       [[True, 0], [30, 0], [30, 20]],
                       [[1e308, 0], [30, 0], [30, 20]],
                       [[i, i % 7] for i in range(5000)]):
            with self.assertRaises(ValueError):
                store.tamper("SANGOTEDO-12", {"coordinates": coords})
        with self.assertRaises(ValueError):
            store.tamper("SANGOTEDO-12", {"seller": {"x": 1}})

    def test_demo_reset_and_corrupt_state(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "state.json")
        cfg = npy.Config(env={"STATE_PATH": path})
        store = npy.Store(cfg)
        store.ingest("junk.txt", b"Document: Deed\nPlot: JUNK-1\n",
                     origin="upload")
        store.haggle(GOOD_ARGUMENT)
        store.haggle_deal()
        plots = store.reset_demo()
        self.assertEqual({p["plot_id"] for p in plots},
                         {"AJAH-C7", "SANGOTEDO-12"})
        self.assertIsNone(store.last_price_view()["agreed_price"])
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"papers": "oops", "reports": [],
                       "last_price": {"history": "x",
                                      "current_price": "y"}}, fh)
        recovered = npy.Store(cfg)
        self.assertEqual({p["plot_id"] for p in recovered.plots()},
                         {"AJAH-C7", "SANGOTEDO-12"})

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
