"""Tests for the HARNESS central control engine. Synthetic data only."""
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path

from harness_core import Harness, HarnessError
from harness_core.cli import run
from harness_core.dashboard import collect, render_html
from harness_core.packet import make_manifest, verify_packet
from harness_core.snapshot import import_snapshot

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = json.loads((ROOT / "examples/registry.example.json").read_text(encoding="utf-8"))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.h = Harness(self.dir / "h.sqlite3")
        self.h.load_registry(EXAMPLE)

    def tearDown(self):
        self.h.close()
        self.tmp.cleanup()

    def file(self, name, text):
        p = self.dir / name
        p.write_text(text, encoding="utf-8")
        return p

    def run_live(self, task, actor="dot", run_id="run-1", out_text="result", **kw):
        return self.h.add_evidence(task, "live", actor, run_id=run_id, exit_code=0,
                                   input_path=self.file("in.txt", "input"),
                                   output_path=self.file(f"out-{run_id}.txt", out_text), **kw)


class Registry(Base):
    def test_units_loaded(self):
        self.assertEqual([u["id"] for u in self.h.units()], ["U01", "U02", "X01"])
        self.assertEqual(self.h.get_meta("mode"), "HOLD_READ_ONLY")

    def test_mismatched_state_model_rejected(self):
        bad = dict(EXAMPLE, state_model=["PREPARED", "DONE"])
        with self.assertRaises(HarnessError):
            self.h.load_registry(bad)


class Tasks(Base):
    def test_unknown_unit_and_duplicate_key(self):
        with self.assertRaises(HarnessError):
            self.h.add_task("NOPE", "k1", "t", "master")
        self.h.add_task("U01", "k1", "t", "master")
        with self.assertRaises(HarnessError):
            self.h.add_task("U02", "k1", "other", "master")

    def test_cannot_skip_states(self):
        t = self.h.add_task("U02", "k1", "t", "master")
        with self.assertRaises(HarnessError):
            self.h.move(t, "VERIFIED", "master")
        with self.assertRaises(HarnessError):
            self.h.move(t, "EXECUTED", "master")

    def test_synthetic_requires_passing_evidence(self):
        t = self.h.add_task("U02", "k1", "t", "master")
        self.h.add_evidence(t, "synthetic", "dot", exit_code=1)
        with self.assertRaises(HarnessError):
            self.h.move(t, "TESTED_SYNTHETIC", "dot")
        self.h.add_evidence(t, "synthetic", "dot", exit_code=0)
        self.assertEqual(self.h.move(t, "TESTED_SYNTHETIC", "dot")["to"], "TESTED_SYNTHETIC")

    def test_verified_needs_independent_review(self):
        t = self.h.add_task("U02", "k1", "t", "master")
        self.h.add_evidence(t, "synthetic", "dot", exit_code=0)
        self.h.move(t, "TESTED_SYNTHETIC", "dot")
        self.run_live(t)
        self.h.move(t, "EXECUTED", "dot")
        self.h.add_evidence(t, "review", "dot", verdict="pass")  # self-review does not count
        with self.assertRaises(HarnessError):
            self.h.move(t, "VERIFIED", "dot")
        self.h.add_evidence(t, "review", "reviewer", verdict="pass")
        self.assertEqual(self.h.move(t, "VERIFIED", "reviewer")["to"], "VERIFIED")

    def test_reason_required_for_block(self):
        t = self.h.add_task("U02", "k1", "t", "master")
        with self.assertRaises(HarnessError):
            self.h.move(t, "BLOCKED", "master")
        self.h.move(t, "BLOCKED", "master", reason="waiting for owner")
        self.assertEqual(self.h.task(t)["reason"], "waiting for owner")


class AssignAndImport(Base):
    ITEMS = [
        {"unit": "U01", "key": "a", "title": "A", "assignee": "MASTER"},
        {"unit": "U02", "key": "b", "title": "B", "assignee": "DOT", "state": "UNKNOWN", "reason": "status not verified"},
        {"unit": "X01", "key": "c", "title": "C"},
    ]

    def test_import_and_skip_existing(self):
        self.assertEqual(self.h.import_tasks(self.ITEMS, "master"), {"added": 3, "skipped_existing": 0})
        self.assertEqual(self.h.import_tasks(self.ITEMS, "master"), {"added": 0, "skipped_existing": 3})
        self.assertEqual([t["key"] for t in self.h.tasks(assignee="DOT")], ["b"])
        self.assertEqual(self.h.status()["by_assignee"], {"MASTER": 1, "DOT": 1, "UNASSIGNED": 1})

    def test_import_is_all_or_nothing(self):
        bad = self.ITEMS + [{"unit": "NOPE", "key": "d", "title": "D"},
                            {"unit": "U01", "key": "a", "title": "dup in file"},
                            {"unit": "U01", "key": "e", "title": "E", "state": "VERIFIED"},
                            {"unit": "U01", "key": "f", "title": "F", "state": "UNKNOWN"}]
        with self.assertRaises(HarnessError) as cm:
            self.h.import_tasks(bad, "master")
        for frag in ("unknown unit NOPE", "duplicate key in file a", "start as PREPARED or UNKNOWN", "UNKNOWN needs"):
            self.assertIn(frag, str(cm.exception))
        self.assertEqual(self.h.tasks(), [])

    def test_assign_is_logged_and_replayed(self):
        self.h.import_tasks(self.ITEMS, "master")
        r = self.h.assign(3, "GPT", "master")
        self.assertEqual((r["from"], r["to"]), (None, "GPT"))
        self.assertTrue(self.h.audit_verify()["ok"])
        con = sqlite3.connect(self.dir / "h.sqlite3")
        con.execute("UPDATE tasks SET assignee = 'EVE' WHERE id = 3"); con.commit(); con.close()
        self.assertIn("tasks 3 differs from the event log", self.h.audit_verify()["mismatches"])


class Groups(Base):
    LANES = [
        {"unit": "U01", "key": "lane:central-a", "title": "A", "state": "UNKNOWN", "reason": "r"},
        {"unit": "U01", "key": "lane:central-b", "title": "B", "state": "UNKNOWN", "reason": "r"},
        {"unit": "U01", "key": "lane:lotto-a", "title": "C", "state": "UNKNOWN", "reason": "r"},
        {"unit": "U01", "key": "plain-task", "title": "D"},
    ]

    def test_group_lanes_by_name_only(self):
        self.h.import_tasks(self.LANES, "master")
        self.assertEqual(self.h.group_lanes_by_name("master"), {"groups": {"central": 2, "lotto": 1}})
        self.assertEqual([t["key"] for t in self.h.tasks(group="central")], ["lane:central-a", "lane:central-b"])
        self.assertIsNone(self.h.task(4)["group_name"])
        self.assertEqual(self.h.group_lanes_by_name("master"), {"groups": {}})
        self.assertTrue(self.h.audit_verify()["ok"])

    def test_hand_set_group_is_kept_and_replayed(self):
        self.h.import_tasks(self.LANES, "master")
        r = self.h.set_group([3, 4], "special", "master")
        self.assertEqual(len(r["changed"]), 2)
        self.assertEqual(self.h.group_lanes_by_name("master"), {"groups": {"central": 2}})
        self.assertEqual(self.h.task(3)["group_name"], "special")
        self.assertEqual(self.h.set_group([3], "special", "master")["unchanged"], 1)
        self.h.set_group([4], None, "master")
        self.assertIsNone(self.h.task(4)["group_name"])
        self.assertEqual(self.h.status()["by_group"],
                         {"central": {"tasks": 2, "by_assignee": {"UNASSIGNED": 2}},
                          "special": {"tasks": 1, "by_assignee": {"UNASSIGNED": 1}}})
        self.assertTrue(self.h.audit_verify()["ok"])
        con = sqlite3.connect(self.dir / "h.sqlite3")
        con.execute("UPDATE tasks SET group_name = 'lotto' WHERE id = 3"); con.commit(); con.close()
        self.assertIn("tasks 3 differs from the event log", self.h.audit_verify()["mismatches"])

    def test_bulk_assign_and_group_are_all_or_nothing(self):
        self.h.import_tasks(self.LANES, "master")
        for call in (lambda: self.h.assign_many([1, 99], "GPT", "master"),
                     lambda: self.h.set_group([1, 99], "g", "master")):
            with self.assertRaises(HarnessError):
                call()
        self.assertEqual({(t["assignee"], t["group_name"]) for t in self.h.tasks()}, {(None, None)})
        with self.assertRaises(HarnessError):
            self.h.set_group([1], "  ", "master")
        self.assertEqual(len(self.h.assign_many([1, 2], "GPT", "master")), 2)
        self.assertEqual([t["id"] for t in self.h.tasks(assignee="GPT")], [1, 2])

    def test_v02_database_is_upgraded_without_audit_break(self):
        self.h.import_tasks(self.LANES, "master")
        self.h.close()
        con = sqlite3.connect(self.dir / "h.sqlite3")
        con.execute("ALTER TABLE tasks DROP COLUMN group_name"); con.commit(); con.close()
        self.h = Harness(self.dir / "h.sqlite3")
        self.assertTrue(self.h.audit_verify()["ok"])
        self.h.group_lanes_by_name("master")
        self.assertTrue(self.h.audit_verify()["ok"])


class Dashboard(Base):
    EVIL = '</script><script>alert(1)</script><img src=x onerror=alert(2)>'

    def _data_from_html(self, html):
        start = html.index('<script type="application/json" id="harness-data">') + len('<script type="application/json" id="harness-data">')
        return json.loads(html[start:html.index("</script>", start)])

    def test_collect_counts_evidence_gates_and_events(self):
        a = self.h.add_task("U01", "a", "A", "master", assignee="GPT", group="g1")
        self.h.add_task("U02", "b", "B", "master")
        self.h.add_evidence(a, "synthetic", "dot", exit_code=0)
        self.run_live(a)
        d = collect(self.h, generated_at="2026-12-16T00:00:00+00:00")
        t = {x["key"]: x for x in d["tasks"]}
        self.assertEqual((t["a"]["evidence"], t["a"]["group"], t["a"]["assignee"]), (2, "g1", "GPT"))
        self.assertGreaterEqual(t["a"]["gates_ok"], 1)
        self.assertEqual((t["b"]["evidence"], t["b"]["gates_ok"], t["b"]["release_ready"]), (0, 0, False))
        self.assertTrue(d["audit"]["ok"])
        self.assertFalse(d["live_check_performed"])
        self.assertEqual(d["events"][0]["kind"], "evidence.add")
        self.assertEqual(len(d["gates"]), 7)

    def test_html_cannot_be_broken_by_task_text_and_loads_nothing(self):
        self.h.add_task("U01", "evil", self.EVIL, "master", assignee="<b>x</b>")
        html = render_html(collect(self.h))
        self.assertNotIn("<script>alert", html)
        self.assertNotIn("<img src=x", html)
        self.assertEqual(html.count("</script>"), 2)
        self.assertIn("default-src 'none'", html)
        self.assertNotRegex(html, r"(src|href)\s*=\s*[\"']?https?:")
        self.assertEqual(self._data_from_html(html)["tasks"][0]["title"], self.EVIL)

    def test_cli_dashboard_is_read_only(self):
        self.h.add_task("U01", "a", "A", "master")
        self.h.close()
        db = self.dir / "h.sqlite3"
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        out = self.dir / "out" / "dash.html"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(run(["--db", str(db), "dashboard", "--out", str(out)]), 0)
        self.assertEqual(hashlib.sha256(db.read_bytes()).hexdigest(), before)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["h.sqlite3", "out"])
        self.assertEqual(self._data_from_html(out.read_text(encoding="utf-8"))["tasks"][0]["key"], "a")
        self.h = Harness(db)

    def test_cli_dashboard_refuses_missing_or_old_database(self):
        self.h.close()
        missing = self.dir / "none" / "x.sqlite3"
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(run(["--db", str(missing), "dashboard", "--out", str(self.dir / "d.html")]), 2)
        self.assertFalse(missing.parent.exists())
        db = self.dir / "h.sqlite3"
        con = sqlite3.connect(db)
        con.execute("ALTER TABLE tasks DROP COLUMN group_name"); con.commit(); con.close()
        before = db.read_bytes()
        with redirect_stdout(buf):
            self.assertEqual(run(["--db", str(db), "dashboard", "--out", str(self.dir / "d.html")]), 2)
        self.assertEqual(db.read_bytes(), before)
        self.assertIn("not a HARNESS v0.3 database", buf.getvalue())
        self.assertFalse((self.dir / "d.html").exists())
        self.h = Harness(db)


class Ledger(Base):
    METRICS = [
        {"unit": "U01", "key": "posts", "name": "발행 글", "measure": "건", "kind": "count", "direction": "up",
         "aggregation": "flow"},
        {"unit": "U01", "key": "followers", "name": "팔로워", "measure": "명", "kind": "count", "direction": "up",
         "aggregation": "snapshot"},
        {"unit": "U01", "key": "errors", "name": "오류 페이지", "measure": "건", "kind": "count", "direction": "down",
         "aggregation": "snapshot"},
        {"unit": "U02", "key": "revenue_krw", "name": "매출", "measure": "원", "kind": "money", "direction": "up",
         "aggregation": "flow"},
        {"unit": "U02", "key": "cost_krw", "name": "지출", "measure": "원", "kind": "money", "direction": "down",
         "aggregation": "flow"},
    ]

    def setUp(self):
        super().setUp()
        self.h.import_metrics(self.METRICS, "master")
        self.ev = self.file("proof.txt", "screenshot hash source")

    def test_import_is_all_or_nothing_and_skips_existing(self):
        self.assertEqual(self.h.import_metrics(self.METRICS, "master"), {"added": 0, "skipped_existing": 5})
        bad = [{"unit": "U01", "key": "x", "name": "X", "measure": "건", "kind": "count", "direction": "up",
                "aggregation": "flow"},
               {"unit": "NOPE", "key": "y", "name": "Y", "measure": "건", "kind": "count", "direction": "up",
                "aggregation": "flow"},
               {"unit": "U01", "key": "z", "name": "Z", "measure": "건", "kind": "pieces", "direction": "up",
                "aggregation": "flow"}]
        with self.assertRaises(HarnessError) as cm:
            self.h.import_metrics(bad, "master")
        self.assertIn("unknown unit", str(cm.exception))
        self.assertIn("kind must be one of", str(cm.exception))
        self.assertEqual(len(self.h.metrics()), 5)

    def test_evidence_level_rules(self):
        refuse = [
            dict(metric_ref="U01:posts", basis="actual", period_end="2026-12-01", value=3),          # no evidence
            dict(metric_ref="U01:posts", basis="actual", period_end="2026-12-01", value=3, source="blog"),
            dict(metric_ref="U01:posts", basis="actual", period_end="2026-12-01", source="blog", run_id="r1"),  # null
            dict(metric_ref="U01:posts", basis="reported", period_end="2026-12-01"),                # null, no note
            dict(metric_ref="U01:posts", basis="reported", period_end="2026-12-01", value=2.5),     # not whole
            dict(metric_ref="U01:posts", basis="reported", period_end="2026-12-01", value=-1),
            dict(metric_ref="U01:posts", basis="reported", period_end="2026-13-01", value=1),       # bad date
            dict(metric_ref="U01:posts", basis="reported", period_end="2026-12-01", period_start="2026-12-05", value=1),
            dict(metric_ref="U01:followers", basis="reported", period_end="2026-12-05", period_start="2026-12-01",
                 value=1),                                                                          # snapshot range
            dict(metric_ref="U01:posts", basis="settled", period_end="2026-12-01", value=1, source="s", run_id="r"),
            dict(metric_ref="U01:posts", basis="guess", period_end="2026-12-01", value=1),
            dict(metric_ref="U01:nope", basis="reported", period_end="2026-12-01", value=1),
        ]
        for kw in refuse:
            with self.subTest(kw=kw), self.assertRaises(HarnessError):
                self.h.observe(actor="gpt", **kw)
        self.assertEqual(self.h.observations(), [])
        self.h.observe("U01:posts", "gpt", "actual", "2026-12-07", value=3, period_start="2026-12-01",
                       source="blog admin", evidence_path=self.ev)
        self.h.observe("U01:posts", "gpt", "reported", "2026-12-07", period_start="2026-12-01", note="확인 불가")
        self.h.observe("U02:revenue_krw", "gpt", "settled", "2026-12-31", value=12000, period_start="2026-12-01",
                       source="bank statement", evidence_path=self.ev)
        o = self.h.observations()
        self.assertEqual([x["basis"] for x in o], ["actual", "reported", "settled"])
        self.assertIsNone(o[1]["value"])
        self.assertEqual(len(o[0]["evidence_sha256"]), 64)

    def test_duplicates_need_supersedes(self):
        a = self.h.observe("U01:followers", "gpt", "reported", "2026-12-01", value=100)
        with self.assertRaises(HarnessError):
            self.h.observe("U01:followers", "gpt", "reported", "2026-12-01", value=101)
        b = self.h.observe("U01:followers", "gpt", "reported", "2026-12-01", value=101, supersedes=a)
        with self.assertRaises(HarnessError):
            self.h.observe("U01:followers", "gpt", "reported", "2026-12-01", value=102, supersedes=a)
        with self.assertRaises(HarnessError):
            self.h.observe("U01:errors", "gpt", "reported", "2026-12-01", value=1, supersedes=b)
        self.assertEqual([x["id"] for x in self.h.observations()], [b])
        self.assertEqual(len(self.h.observations(include_superseded=True)), 2)

    def test_ledger_counts_only_results_and_keeps_weak_values_apart(self):
        kw = dict(source="insights", evidence_path=self.ev)
        self.h.observe("U01:followers", "gpt", "actual", "2026-12-01", value=100, **kw)
        self.h.observe("U01:followers", "gpt", "actual", "2026-12-08", value=130, **kw)
        self.h.observe("U01:followers", "gpt", "reported", "2026-12-10", value=999)
        self.h.observe("U01:followers", "gpt", "estimate", "2026-12-31", value=200)
        self.h.observe("U01:errors", "gpt", "actual", "2026-12-01", value=9, **kw)
        self.h.observe("U01:errors", "gpt", "actual", "2026-12-08", value=4, **kw)
        rows = {r["key"]: r for r in self.h.ledger()}
        f = rows["followers"]
        self.assertEqual((f["latest"]["value"], f["previous"]["value"], f["change"], f["better"]), (130, 100, 30, True))
        self.assertEqual((f["latest_reported"]["value"], f["latest_estimate"]["value"]), (999, 200))
        self.assertEqual([t["value"] for t in f["trend"]], [100, 130])
        self.assertEqual((rows["errors"]["change"], rows["errors"]["better"]), (-5, True))
        self.assertIsNone(rows["posts"]["latest"])
        self.assertEqual([r["key"] for r in self.h.ledger("U02")], ["revenue_krw", "cost_krw"])

    def test_spend_check_flags_any_cost_above_zero(self):
        self.h.observe("U02:cost_krw", "gpt", "actual", "2026-12-07", value=0, period_start="2026-12-01",
                       source="card statement", evidence_path=self.ev)
        self.h.observe("U02:cost_krw", "gpt", "estimate", "2026-12-31", value=9900, period_start="2026-12-01")
        self.assertTrue(self.h.spend_check()["ok"])
        self.h.observe("U02:cost_krw", "gpt", "reported", "2026-12-14", value=5000, period_start="2026-12-08")
        r = self.h.spend_check()
        self.assertFalse(r["ok"])
        self.assertEqual([(c["metric"], c["value"]) for c in r["costs_above_zero"]], [("U02:cost_krw", 5000)])

    def test_audit_replays_ledger_and_detects_edits(self):
        self.h.observe("U01:followers", "gpt", "actual", "2026-12-01", value=100, source="s", evidence_path=self.ev)
        self.assertTrue(self.h.audit_verify()["ok"])
        con = sqlite3.connect(self.dir / "h.sqlite3")
        con.execute("UPDATE observations SET value = 1000 WHERE id = 1"); con.commit()
        self.assertIn("observations 1 differs from the event log", self.h.audit_verify()["mismatches"])
        con.execute("UPDATE observations SET value = 100 WHERE id = 1")
        con.execute("INSERT INTO metrics (unit_id, key, name, measure, kind, direction, aggregation, created_at) "
                    "VALUES ('U01', 'fake', 'F', '건', 'count', 'up', 'flow', 'x')"); con.commit(); con.close()
        self.assertEqual(self.h.audit_verify()["mismatches"], ["metrics 6 differs from the event log"])

    def test_read_only_on_a_database_without_ledger_tables(self):
        self.h.close()
        db = self.dir / "old.sqlite3"
        old = Harness(db)
        old.load_registry(EXAMPLE)
        old.add_task("U01", "a", "A", "master")
        old.db.executescript("DROP TABLE observations; DROP TABLE metrics;")
        old.close()
        ro = Harness(db, readonly=True)
        self.assertEqual((ro.ledger(), ro.spend_check()["ok"]), ([], True))
        self.assertTrue(ro.audit_verify()["ok"])
        self.assertEqual(collect(ro)["ledger"], [])
        ro.close()
        self.h = Harness(self.dir / "h.sqlite3")

    def test_cli(self):
        self.h.close()
        db = str(self.dir / "h.sqlite3")
        mfile = self.file("m.json", json.dumps(self.METRICS + [
            {"unit": "X01", "key": "orders", "name": "주문", "measure": "건", "kind": "count", "direction": "up",
             "aggregation": "flow"}], ensure_ascii=False))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(run(["--db", db, "import-metrics", str(mfile)]), 0)
            self.assertEqual(run(["--db", db, "observe", "--metric", "X01:orders", "--basis", "actual", "--date",
                                  "2026-12-07", "--from", "2026-12-01", "--value", "4", "--source", "store",
                                  "--run-id", "R-1"]), 0)
            self.assertEqual(run(["--db", db, "observe", "--metric", "X01:orders", "--basis", "reported", "--date",
                                  "2026-12-14", "--unknown", "--note", "확인 불가"]), 0)
            self.assertEqual(run(["--db", db, "observe", "--metric", "X01:orders", "--basis", "actual", "--date",
                                  "2026-12-14", "--value", "1"]), 2)
            self.assertEqual(run(["--db", db, "metric", "list", "--unit", "X01"]), 0)
            self.assertEqual(run(["--db", db, "ledger", "--unit", "X01"]), 0)
            self.assertEqual(run(["--db", db, "audit"]), 0)
        self.assertIn("needs a source and an evidence file or run id", out.getvalue())
        self.h = Harness(db)


class Evidence(Base):
    def test_live_needs_run_id_and_exit_code(self):
        t = self.h.add_task("U02", "k1", "t", "master")
        with self.assertRaises(HarnessError):
            self.h.add_evidence(t, "live", "dot", exit_code=0)
        with self.assertRaises(HarnessError):
            self.h.add_evidence(t, "live", "dot", run_id="r")

    def test_run_id_unique(self):
        t1 = self.h.add_task("U02", "k1", "t", "master")
        t2 = self.h.add_task("U02", "k2", "t", "master")
        self.run_live(t1, run_id="same")
        with self.assertRaises(HarnessError):
            self.run_live(t2, run_id="same")

    def test_files_hashed_not_copied(self):
        t = self.h.add_task("U02", "k1", "t", "master")
        e = self.run_live(t, out_text="secret-ish content")
        row = self.h.evidence(t)[0]
        self.assertEqual(row["id"], e)
        self.assertEqual(row["output_sha256"], hashlib.sha256(b"secret-ish content").hexdigest())
        raw = (self.dir / "h.sqlite3").read_bytes()
        self.assertNotIn(b"secret-ish content", raw)

    def test_supersede_hides_old_evidence(self):
        t = self.h.add_task("U02", "k1", "t", "master")
        old = self.h.add_evidence(t, "synthetic", "dot", exit_code=0)
        self.h.add_evidence(t, "synthetic", "dot", exit_code=1, supersedes=old, note="rerun failed")
        with self.assertRaises(HarnessError):
            self.h.move(t, "TESTED_SYNTHETIC", "dot")
        self.assertEqual(len(self.h.evidence(t, include_superseded=True)), 2)


class GatesAndPolicy(Base):
    def full_task(self):
        t = self.h.add_task("U02", "k1", "t", "master")
        self.h.add_evidence(t, "synthetic", "dot", exit_code=0)
        self.h.move(t, "TESTED_SYNTHETIC", "dot")
        self.run_live(t, route="local-offline", manifest_sha256="a" * 64, cost_usd=0.0)
        self.h.move(t, "EXECUTED", "dot")
        self.h.add_evidence(t, "review", "reviewer", verdict="pass")
        self.h.move(t, "VERIFIED", "reviewer")
        return t

    def test_gates_progressively(self):
        t = self.full_task()
        g = {x["id"]: x["ok"] for x in self.h.gates(t)["gates"]}
        self.assertTrue(g["G1"] and g["G2"] and g["G3"] and g["G5"])
        self.assertFalse(g["G4"] or g["G6"] or g["G7"])
        self.assertFalse(self.h.gates(t)["release_ready"])
        self.h.approve(t, "account", "owner", "owner")
        self.h.add_evidence(t, "rollback", "dot", note="backup at local/backup-1")
        self.h.approve(t, "release", "owner", "owner")
        self.assertTrue(self.h.gates(t)["release_ready"])

    def test_release_approval_must_come_from_owner(self):
        t = self.full_task()
        self.h.approve(t, "account", "owner", "owner")
        self.h.add_evidence(t, "rollback", "dot")
        self.h.approve(t, "release", "dot", "operator")
        self.assertFalse(self.h.gates(t)["release_ready"])

    def test_duplicate_output_fails_g5(self):
        t1 = self.h.add_task("U02", "k1", "t", "master")
        t2 = self.h.add_task("U02", "k2", "t", "master")
        self.run_live(t1, run_id="r1", out_text="same output")
        self.run_live(t2, run_id="r2", out_text="same output")
        g = {x["id"]: x["ok"] for x in self.h.gates(t2)["gates"]}
        self.assertFalse(g["G5"])

    def test_policy_denies_and_owner_can_unlock(self):
        t = self.h.add_task("U02", "k1", "t", "master")
        r = self.h.check_action(t, ["paid", "publish"])
        self.assertFalse(r["allowed"])
        self.assertEqual({d["tag"] for d in r["denied"]}, {"paid", "publish"})
        self.h.approve(t, "action:paid", "dot", "operator")  # not an owner
        self.assertFalse(self.h.check_action(t, ["paid"])["allowed"])
        self.h.approve(t, "action:paid", "owner", "owner")
        self.assertTrue(self.h.check_action(t, ["paid"])["allowed"])

    def test_credential_collection_never_allowed(self):
        t = self.h.add_task("U02", "k1", "t", "master")
        self.h.approve(t, "action:credential", "owner", "owner")
        self.assertFalse(self.h.check_action(t, ["credential"])["allowed"])

    def test_unrecognized_tags_reported(self):
        t = self.h.add_task("U02", "k1", "t", "master")
        self.assertEqual(self.h.check_action(t, ["teleport"])["unrecognized_tags"], ["teleport"])


class Audit(Base):
    def tamper(self, sql):
        con = sqlite3.connect(self.dir / "h.sqlite3")
        changed = con.execute(sql).rowcount
        con.commit(); con.close()
        self.assertEqual(changed, 1, "tamper statement must change exactly one row")

    def setup_records(self):
        t = self.h.add_task("U02", "k1", "t", "master")
        self.h.add_evidence(t, "synthetic", "dot", exit_code=0)
        self.h.move(t, "TESTED_SYNTHETIC", "dot")
        self.h.approve(t, "account", "owner", "owner")
        self.assertTrue(self.h.audit_verify()["ok"])
        return t

    def test_edited_event_breaks_chain(self):
        self.setup_records()
        self.tamper("UPDATE events SET payload = replace(payload, '\"exit_code\":0', '\"exit_code\":1') "
                    "WHERE kind = 'evidence.add'")
        r = self.h.audit_verify()
        self.assertFalse(r["ok"])
        self.assertIn("broken_at_event", r)

    def test_edited_tables_detected_by_replay(self):
        t = self.setup_records()
        self.tamper(f"UPDATE tasks SET state = 'VERIFIED' WHERE id = {t}")
        self.assertIn(f"tasks {t} differs from the event log", self.h.audit_verify()["mismatches"])

    def test_inserted_approval_detected(self):
        t = self.setup_records()
        self.tamper(f"INSERT INTO approvals (task_id, scope, approver, role, created_at) "
                    f"VALUES ({t}, 'release', 'owner', 'owner', 'x')")
        self.assertFalse(self.h.audit_verify()["ok"])

    def test_edited_policy_detected(self):
        self.setup_records()
        self.tamper("UPDATE meta SET value = '{}' WHERE key = 'policy'")
        self.assertIn("meta differs from the event log", self.h.audit_verify()["mismatches"])

    def test_failed_request_leaves_no_event(self):
        before = self.h.audit_verify()["events"]
        with self.assertRaises(HarnessError):
            self.h.add_task("NOPE", "k", "t", "master")
        self.assertEqual(self.h.audit_verify()["events"], before)


def make_fake_snapshot(base, tamper=False, nest=False):
    """Write a small snapshot with the same layout as the real one."""
    files = {
        "config/operating_rules.json": {
            "mode": "HOLD_READ_ONLY", "policy": EXAMPLE["policy"], "state_model": EXAMPLE["state_model"],
            "release_gates": EXAMPLE["release_gates"]},
        "originals/HARNESS_BUSINESS_INTEGRATION_V3_20261216.json": {
            "units": [{"id": "H01", "name": "Fake Central", "scope": "s", "route": "r", "external_connection": "not_tested"},
                      {"id": "H02", "name": "Fake Unit", "scope": "s", "route": None, "external_connection": "not_tested"}],
            "portfolio_extensions": [{"id": "EXT", "name": "Fake Ext", "status": "offline"}]},
        "originals/HARNESS_22_LANE_REGISTER_20261213_1800.json": {
            "lanes": [{"lane_id": "lane-a", "task": "A", "state": "verified_complete"},
                      {"lane_id": "lane-b", "task": "B", "state": "recovery_due"}]},
    }
    root = base / ("outer/snap" if nest else "snap")
    manifest = {"schema": "fake", "files": {}}
    for rel, obj in files.items():
        data = json.dumps(obj).encode()
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
        manifest["files"][rel] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    (root / "manifest.json").write_text(json.dumps(manifest))
    if tamper:
        p = root / "config/operating_rules.json"
        p.write_bytes(p.read_bytes() + b" ")
    return base / "outer" if nest else root


class Snapshot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.h = Harness(self.base / "h.sqlite3")

    def tearDown(self):
        self.h.close()
        self.tmp.cleanup()

    def test_import_folder_with_lanes_as_unknown(self):
        r = import_snapshot(self.h, make_fake_snapshot(self.base), "master", with_lanes=True)
        self.assertEqual((r["units"], r["lanes_added"]), (3, 2))
        self.assertEqual({t["state"] for t in self.h.tasks()}, {"UNKNOWN"})
        self.assertEqual({t["unit_id"] for t in self.h.tasks()}, {"H01"})
        self.assertTrue(all(t["group_name"] for t in self.h.tasks()))
        again = import_snapshot(self.h, make_fake_snapshot(self.base / "x"), "master", with_lanes=True)
        self.assertEqual(again["lanes_added"], 0)

    def test_import_zip_and_nested_folder(self):
        root = make_fake_snapshot(self.base)
        zpath = self.base / "snap.zip"
        with zipfile.ZipFile(zpath, "w") as z:
            for f in root.rglob("*"):
                if f.is_file():
                    z.write(f, "SNAP/" + f.relative_to(root).as_posix())
        self.assertEqual(import_snapshot(self.h, zpath, "master")["units"], 3)
        self.assertEqual(import_snapshot(self.h, make_fake_snapshot(self.base / "n", nest=True), "master")["units"], 3)

    def test_tampered_snapshot_imports_nothing(self):
        with self.assertRaises(HarnessError):
            import_snapshot(self.h, make_fake_snapshot(self.base, tamper=True), "master")
        self.assertEqual(self.h.units(), [])
        self.assertEqual(self.h.audit_verify()["events"], 0)


class Packet(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.pk = self.base / "20261217-report"
        (self.pk / "data").mkdir(parents=True)
        (self.pk / "report.md").write_text("# 보고\n결과 요약", encoding="utf-8")
        (self.pk / "data" / "rows.json").write_text("[1, 2, 3]", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip_and_tamper(self):
        self.assertEqual(make_manifest(self.pk, note="gpt")["files"], 2)
        r = verify_packet(self.pk)
        self.assertTrue(r["ok"])
        self.assertEqual((r["schema"], r["files"]), ("harness.packet.v1", 2))
        with self.assertRaises(HarnessError):
            make_manifest(self.pk)
        (self.pk / "data" / "rows.json").write_text("[1, 2, 4]", encoding="utf-8")
        (self.pk / "extra.txt").write_text("x", encoding="utf-8")
        r = verify_packet(self.pk)
        self.assertEqual((r["ok"], r["failing"], r["unlisted"]), (False, ["data/rows.json"], ["extra.txt"]))

    def test_secret_like_text_blocks_without_printing_it(self):
        (self.pk / "notes.txt").write_text("비밀번호: hunter2xyz\nkey AKIAABCDEFGHIJKLMNOP", encoding="utf-8")
        make_manifest(self.pk)
        r = verify_packet(self.pk)
        self.assertFalse(r["ok"])
        self.assertEqual({(h["file"], h["pattern"]) for h in r["secret_like"]},
                         {("notes.txt", "password_assignment"), ("notes.txt", "aws_access_key")})
        self.assertNotIn("hunter2xyz", json.dumps(r, ensure_ascii=False))

    def test_cli_exit_codes_and_no_database(self):
        db = self.base / "never" / "h.sqlite3"
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(run(["--db", str(db), "make-manifest", str(self.pk)]), 0)
            self.assertEqual(run(["--db", str(db), "verify-packet", str(self.pk)]), 0)
            (self.pk / "report.md").write_text("changed", encoding="utf-8")
            self.assertEqual(run(["--db", str(db), "verify-packet", str(self.pk)]), 1)
            self.assertEqual(run(["--db", str(db), "verify-packet", str(self.base / "missing")]), 2)
        self.assertFalse(db.parent.exists())


class Cli(unittest.TestCase):
    def test_end_to_end(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "c.sqlite3")
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(run(["--db", db, "import-registry", str(ROOT / "examples/registry.example.json")]), 0)
                self.assertEqual(run(["--db", db, "task", "add", "--unit", "U02", "--key", "k", "--title", "t"]), 0)
                self.assertEqual(run(["--db", db, "move", "--task", "1", "--to", "VERIFIED"]), 2)
                self.assertEqual(run(["--db", db, "check-action", "--task", "1", "--tags", "paid"]), 0)
                self.assertEqual(run(["--db", db, "task", "add", "--unit", "U02", "--key", "lane:x-1", "--title", "t"]), 0)
                self.assertEqual(run(["--db", db, "task", "group-lanes"]), 0)
                self.assertEqual(run(["--db", db, "task", "assign", "1", "2", "--to", "GPT"]), 0)
                self.assertEqual(run(["--db", db, "task", "group", "1", "--to", "misc"]), 0)
                self.assertEqual(run(["--db", db, "task", "assign", "1", "99", "--to", "DOT"]), 2)
                self.assertEqual(run(["--db", db, "audit"]), 0)
            self.assertIn("not an allowed transition", out.getvalue())


if __name__ == "__main__":
    unittest.main()
