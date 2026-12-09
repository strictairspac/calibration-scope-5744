import http.client
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from app import policies, releases, replay
from app.access import Actor
from app.domain.contracts import POLICY, RECORDS
from app.domain.engine import compile_records, evaluate_compiled
from app.errors import Conflict, Missing
from app.jsoncodec import digest, dump, load
from app.http_api import create_server
from app.service import CatalogService
from tests.support import CatalogCase, PUBLISHER, VIEWER

REPO_ROOT = Path(__file__).resolve().parents[1]
VIEW_TOKEN = "fixture-replay-viewer-token-0001"
EDIT_TOKEN = "fixture-replay-editor-token-0002"
PUB_TOKEN = "fixture-replay-publisher-token-0003"


def kpa_query():
    # 0.5 kPa == 500 Pa; the kPa decimal wording used to render margin as
    # "500.0" while the Pa entry rendered "500".
    return {"model": "DG20", "method": "pressure", "low": 0.5, "high": 19,
            "unit": "kPa", "due": "2027-03-01", "max_uncertainty": 40}


def pa_query():
    return {"model": "dg-20", "method": "pressure", "low": "500", "high": "19000",
            "unit": "Pa", "due": "2027-03-01", "max_uncertainty": 40}


def write_file(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


class ReplayLedgerTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.work = self.database.parent

    def run_replay_path(self, queries, name="replay.json", raw=None):
        path = self.work / name
        if raw is not None:
            path.write_text(raw, encoding="utf-8")
        else:
            write_file(path, queries)
        return self.catalog.replay_file(PUBLISHER, str(path))

    def ledger_rows(self, batch_id=None):
        with self.catalog.store.transaction() as db:
            if batch_id is None:
                rows = db.execute("SELECT * FROM replay_records ORDER BY ledger_no").fetchall()
            else:
                rows = db.execute("SELECT * FROM replay_records WHERE batch_id=? ORDER BY ledger_no",
                                  (batch_id,)).fetchall()
        return [dict(row) for row in rows]

    def verify_batch_against_generation(self, batch_id, generation):
        with self.catalog.store.transaction() as db:
            release = releases.get_release(db, generation)
            snapshot = releases.checked_snapshot(db, release)
            policy = policies.get(db, release["revision"])
            compiled = compile_records([body for _, _, body in snapshot])
            stored = db.execute(
                "SELECT canonical_query,result,result_digest FROM replay_records WHERE batch_id=?",
                (batch_id,)).fetchall()
            self.assertTrue(stored)
            for row in stored:
                canonical = load(row["canonical_query"])
                result = load(row["result"])
                fresh = evaluate_compiled(canonical, compiled, policy)
                self.assertEqual(digest(fresh), row["result_digest"])
                self.assertEqual(fresh, result)
        return len(stored)

    def test_equivalent_ranges_pa_and_kpa_share_one_verifiable_record(self):
        generation = self.seed()
        summary = self.run_replay_path([kpa_query(), pa_query()], "pairs.json")
        self.assertEqual(summary["generation"], generation)
        self.assertEqual((summary["total"], summary["inserted"], summary["reused"],
                          summary["failed"]), (2, 1, 1, 0))
        rows = self.ledger_rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["generation"], generation)
        result = load(row["result"])
        self.assertEqual(result["input_interval"], ["500", "19000"])
        self.assertEqual(result["items"][0]["id"], "MB-East")
        self.assertEqual(result["items"][0]["minimum_margin"], "500")
        # Canonical wording must never carry the exponent artifact.
        self.assertNotIn("0.0", json.dumps(result))
        # The stored ledger result is exactly what the live engine returns for
        # either unit wording.
        live_kpa = self.catalog.search(VIEWER, kpa_query())
        live_pa = self.catalog.search(VIEWER, pa_query())
        for live in (live_kpa, live_pa):
            self.assertEqual(live["input_interval"], result["input_interval"])
            self.assertEqual(live["items"], result["items"])
            self.assertEqual(live["excluded"], result["excluded"])
        verified = self.catalog.replay_verify(PUBLISHER, row["record_id"])
        self.assertTrue(verified["matches"], verified)

    def test_retry_with_equivalent_wordings_adds_no_second_record(self):
        self.seed()
        variants = [kpa_query(), pa_query(),
                    {"model": "DG20", "method": "pressure", "low": "0.50", "high": "19.0",
                     "unit": "KPA", "due": "2027-03-01", "max_uncertainty": 40}]
        first = self.run_replay_path(variants, "variants.jsonl")
        self.assertEqual((first["inserted"], first["reused"]), (1, 2))
        second = self.run_replay_path(variants, "variants.jsonl")
        self.assertEqual((second["inserted"], second["reused"]), (0, 3))
        # An in-process retry with yet another equivalent shape still dedupes.
        inline = self.catalog.replay(VIEWER, {"queries": [
            {"model": "dg 20", "method": "pressure", "low": 500, "high": 19000,
             "unit": "pa", "due": "2027-03-01", "max_uncertainty": 40}]})
        self.assertEqual((inline["inserted"], inline["reused"]), (0, 1))
        self.assertEqual(len(self.ledger_rows()), 1)

    def test_same_inquiry_in_new_generation_gets_a_new_traceable_record(self):
        first_generation = self.seed()
        self.run_replay_path([kpa_query(), pa_query()], "gen1.json")
        self.assertEqual(len(self.ledger_rows()), 1)

        # Publish a new certificate generation that pauses MB-East.
        paused = {**RECORDS[0], "paused": True}
        self.edit("ingest", {"events": [{"id": RECORDS[0]["id"], "sequence": 2,
                                         "record": paused}]}, "pause-east")
        staged = self.edit("stage", {"policy": {**POLICY, "replay_generation_marker": True}},
                           "marker-policy")
        published = self.edit("publish", {"revision": staged["revision"],
                                          "expected_generation": first_generation}, "publish-gen2")
        second_generation = published["generation"]
        self.assertGreater(second_generation, first_generation)

        summary = self.run_replay_path([kpa_query(), pa_query()], "gen2.json")
        self.assertEqual(summary["generation"], second_generation)
        self.assertEqual(summary["inserted"], 1)
        rows = self.ledger_rows()
        self.assertEqual({row["generation"] for row in rows},
                         {first_generation, second_generation})
        by_generation = {row["generation"]: load(row["result"]) for row in rows}
        self.assertEqual(by_generation[first_generation]["items"][0]["id"], "MB-East")
        self.assertEqual(by_generation[second_generation]["items"][0]["id"], "MB-North")
        self.assertIn("paused", by_generation[second_generation]["excluded"])
        for row in rows:
            self.assertTrue(self.catalog.replay_verify(PUBLISHER, row["record_id"])["matches"])

    def test_already_posted_history_is_left_untouched(self):
        generation = self.seed()
        key, canonical = replay.canonical_inquiry(kpa_query(), POLICY)
        legacy_result = {"items": [{"id": "MB-East", "minimum_margin": "500.0",
                                    "scope": ["0", "25000.0"]}],
                         "excluded": {}, "input_interval": ["500.0", "19000.0"],
                         "method": "pressure", "policy_revision": 1}
        legacy_text = json.dumps(legacy_result, ensure_ascii=False, sort_keys=True)
        with self.catalog.store.transaction(write=True) as db:
            db.execute("INSERT INTO replay_batches(batch_id,actor,generation,revision,source) "
                       "VALUES (?,?,?,?,?)",
                       ("legacy-batch", "old-desk", generation, 1, "historical-ledger"))
            db.execute(
                "INSERT INTO replay_records(record_id,batch_id,actor,generation,inquiry_key,"
                "canonical_query,result,result_digest) VALUES (?,?,?,?,?,?,?,?)",
                ("legacy-record-0001", "legacy-batch", "old-desk", generation, key,
                 dump(canonical), legacy_text, digest(legacy_result)))
        summary = self.catalog.replay(PUBLISHER, {"queries": [pa_query()]})
        self.assertEqual(summary["inserted"], 0)
        self.assertEqual(summary["reused"], 1)
        with self.catalog.store.transaction() as db:
            row = db.execute("SELECT * FROM replay_records WHERE record_id=?",
                             ("legacy-record-0001",)).fetchone()
            count = db.execute("SELECT COUNT(*) FROM replay_records WHERE inquiry_key=?",
                                (key,)).fetchone()[0]
        self.assertEqual(count, 1)
        self.assertEqual(row["actor"], "old-desk")
        self.assertEqual(row["batch_id"], "legacy-batch")
        self.assertEqual(row["result"], legacy_text)
        self.assertIn("500.0", row["result"])

    def test_streaming_reader_accepts_array_object_and_jsonl(self):
        entries = [kpa_query(), pa_query()]
        array_path = self.work / "array.json"
        write_file(array_path, entries)
        self.assertEqual(len(list(replay.iter_replay_path(str(array_path)))), 2)

        object_path = self.work / "object.json"
        write_file(object_path, {"batch": "x", "queries": entries})
        self.assertEqual(len(list(replay.iter_replay_path(str(object_path)))), 2)

        jsonl_path = self.work / "lines.jsonl"
        jsonl_path.write_text(
            "\n".join(json.dumps(q) for q in entries) + "\n"
            + json.dumps({"query": kpa_query()}) + "\n", encoding="utf-8")
        yielded = list(replay.iter_replay_path(str(jsonl_path)))
        self.assertEqual(len(yielded), 3)
        self.assertEqual(yielded[2]["method"], "pressure")

        pretty_path = self.work / "pretty.json"
        pretty_path.write_text(json.dumps(entries, indent=2), encoding="utf-8")
        self.assertEqual(len(list(replay.iter_replay_path(str(pretty_path)))), 2)

    def test_batch_key_caches_retry_and_rejects_changed_content(self):
        self.seed()
        payload = {"queries": [kpa_query(), pa_query()]}
        first = self.catalog.replay(PUBLISHER, payload, key="replay-batch-key")
        second = self.catalog.replay(PUBLISHER, payload, key="replay-batch-key")
        self.assertEqual(second["batch_id"], first["batch_id"])
        self.assertTrue(second.get("reused_batch_key"))
        changed = {"queries": [{"method": "pressure", "low": 1, "high": 2, "unit": "pa",
                                "due": "2027-03-01", "max_uncertainty": 10}]}
        with self.assertRaises(Conflict):
            self.catalog.replay(PUBLISHER, changed, key="replay-batch-key")
        self.assertEqual(len(self.ledger_rows()), 1)

    def test_invalid_entries_are_counted_and_batch_continues(self):
        self.seed()
        bad = {"method": "pressure", "low": 10, "high": 1, "unit": "kPa",
               "due": "2027-03-01", "max_uncertainty": 40}
        summary = self.catalog.replay(PUBLISHER, {"queries": [bad, kpa_query()]})
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["inserted"], 1)
        self.assertTrue(summary["errors"])
        self.assertEqual(len(self.ledger_rows()), 1)

    def test_replay_requires_published_catalog(self):
        fresh_db = self.work / "fresh.sqlite3"
        fresh_service = CatalogService(fresh_db)
        with self.assertRaises(Missing):
            fresh_service.replay(PUBLISHER, {"queries": [kpa_query()]})

    def test_concurrent_publish_during_replay_pins_one_generation(self):
        generation = self.seed()
        # Deterministic varied batch large enough to overlap the publish loop.
        queries = []
        for i in range(24000):
            base = (i * 137) % 12000
            queries.append({"model": f"DG{ i % 5 }" if i % 3 else "Manometer",
                            "method": "pressure", "low": base,
                            "high": base + 1500 + (i % 6000),
                            "unit": "kPa" if i % 2 else "Pa",
                            "due": "2027-06-01", "max_uncertainty": 50,
                            **({"prior_lab": f"lab-{i % 4}"} if i % 5 == 0 else {})})
        outcome = {}
        errors = []

        def worker():
            try:
                outcome["summary"] = self.catalog.replay(PUBLISHER, {"queries": queries})
            except BaseException as error:  # surface from the joining test
                errors.append(error)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with self.catalog.store.transaction() as db:
                batches = db.execute("SELECT COUNT(*) FROM replay_batches").fetchone()[0]
            if batches:
                break
            time.sleep(0.01)
        self.assertTrue(batches, "replay batch did not start")

        expected = generation
        for cycle in range(5):
            record = {**RECORDS[0], "paused": cycle % 2 == 0}
            self.edit("ingest", {"events": [{"id": RECORDS[0]["id"], "sequence": 2 + cycle,
                                             "record": record}]}, f"conc-ingest-{cycle}")
            staged = self.edit("stage", {"policy": {**POLICY, f"concurrency_{cycle}": True}},
                               f"conc-stage-{cycle}")
            published = self.edit("publish",
                                  {"revision": staged["revision"], "expected_generation": expected},
                                  f"conc-publish-{cycle}")
            expected = published["generation"]
            time.sleep(0.05)

        thread.join(timeout=120)
        self.assertFalse(thread.is_alive(), "replay worker did not finish")
        self.assertEqual(errors, [])
        summary = outcome["summary"]
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["generation"], generation)
        current = self.catalog.status()["generation"]
        self.assertGreater(current, generation)

        rows = self.ledger_rows(batch_id=summary["batch_id"])
        self.assertTrue(rows)
        self.assertEqual({row["generation"] for row in rows}, {generation})
        recomputed = self.verify_batch_against_generation(summary["batch_id"], generation)
        self.assertEqual(recomputed, len(rows))


class ReplayCliTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.work = self.database.parent

    def run_cli(self, *args, input_text=None, timeout=90):
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        return subprocess.run([sys.executable, "-m", "app", "--db", str(self.database), *args],
                              input=input_text, capture_output=True, text=True,
                              timeout=timeout, cwd=str(REPO_ROOT), env=env)

    def test_cli_replay_streams_dedupes_and_verifies(self):
        self.seed()
        path = self.work / "cli-pairs.json"
        write_file(path, {"queries": [kpa_query(), pa_query()]})
        first = self.run_cli("replay", str(path))
        self.assertEqual(first.returncode, 0, first.stderr)
        report = json.loads(first.stdout)
        self.assertEqual((report["total"], report["inserted"], report["reused"]), (2, 1, 1))

        second = self.run_cli("replay", str(path))
        self.assertEqual(second.returncode, 0, second.stderr)
        again = json.loads(second.stdout)
        self.assertEqual((again["inserted"], again["reused"]), (0, 2))

        listed = self.run_cli("replay-ledger", "--limit", "10")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        ledger = json.loads(listed.stdout)
        self.assertEqual(len(ledger["records"]), 1)
        record_id = ledger["records"][0]["record_id"]

        verified = self.run_cli("replay-verify", record_id)
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertTrue(json.loads(verified.stdout)["matches"])

        generation = self.run_cli("replay-generation", "1")
        self.assertEqual(generation.returncode, 0, generation.stderr)
        self.assertEqual(json.loads(generation.stdout)["records"], 1)

        # stdin streaming works and hits the same canonical key.
        stdin_run = self.run_cli("replay", "-", input_text=json.dumps([kpa_query()]))
        self.assertEqual(stdin_run.returncode, 0, stdin_run.stderr)
        self.assertEqual(json.loads(stdin_run.stdout)["reused"], 1)


class ReplayHttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.generation = self.seed()
        tokens = {VIEW_TOKEN: VIEWER, EDIT_TOKEN: Actor("http-editor", "editor"),
                  PUB_TOKEN: PUBLISHER}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            client.request(verb, path, json.dumps(body) if body is not None else None, headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_http_replay_ledger_and_verify(self):
        status, body = self.request("POST", "/v1/replay", None, {"queries": [kpa_query()]})
        self.assertEqual(status, 401)
        status, report = self.request("POST", "/v1/replay", VIEW_TOKEN,
                                      {"queries": [kpa_query(), pa_query()]})
        self.assertEqual(status, 200, report)
        self.assertEqual(report["inserted"], 1)
        self.assertEqual(report["generation"], self.generation)
        status, listing = self.request("GET", "/v1/replays?limit=10", VIEW_TOKEN)
        self.assertEqual(status, 200, listing)
        self.assertEqual(listing["total"], 1)
        record_id = listing["records"][0]["record_id"]
        status, verified = self.request("GET", f"/v1/replays/{record_id}", VIEW_TOKEN)
        self.assertEqual(status, 200, verified)
        self.assertTrue(verified["matches"])
