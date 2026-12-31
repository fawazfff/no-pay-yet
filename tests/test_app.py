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
            "%2Ccreated_at%2Cmodified_at%2Cextension&limit=100")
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
        self.assertTrue(seen["url"].endswith("/2.0/files/content"))
        self.assertIn(b'name="attributes"', seen["data"])
        self.assertEqual(result["entries"][0]["id"], "999")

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
                        body.index("Add a seller's paper"))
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


if __name__ == "__main__":
    unittest.main()
