"""Central control engine: units, tasks, evidence, approvals, gates, audit log.

Everything is stored in one SQLite file. Evidence and approvals are
append-only; a correction is a new record that supersedes the old one. Every
change is also written to a hash-chained event log so that later edits made
outside the engine can be detected with `audit_verify`.
"""
import hashlib
import json
import math
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

from . import states as S

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS units (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
  scope TEXT, route TEXT, external_connection TEXT);
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE,
  unit_id TEXT NOT NULL REFERENCES units(id), title TEXT NOT NULL, assignee TEXT,
  state TEXT NOT NULL, reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  group_name TEXT);
CREATE TABLE IF NOT EXISTS evidence (
  id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
  kind TEXT NOT NULL, actor TEXT NOT NULL, run_id TEXT, exit_code INTEGER,
  input_sha256 TEXT, output_sha256 TEXT, route TEXT, manifest_sha256 TEXT,
  cost_usd REAL, verdict TEXT, note TEXT,
  supersedes INTEGER REFERENCES evidence(id), created_at TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS live_run_unique ON evidence(run_id) WHERE kind = 'live';
CREATE TABLE IF NOT EXISTS approvals (
  id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
  scope TEXT NOT NULL, approver TEXT NOT NULL, role TEXT NOT NULL,
  note TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS metrics (
  id INTEGER PRIMARY KEY, unit_id TEXT NOT NULL REFERENCES units(id), key TEXT NOT NULL,
  name TEXT NOT NULL, measure TEXT NOT NULL, kind TEXT NOT NULL, direction TEXT NOT NULL,
  aggregation TEXT NOT NULL, note TEXT, created_at TEXT NOT NULL, UNIQUE (unit_id, key));
CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY, metric_id INTEGER NOT NULL REFERENCES metrics(id),
  period_start TEXT NOT NULL, period_end TEXT NOT NULL, value REAL, basis TEXT NOT NULL,
  source TEXT, evidence_sha256 TEXT, run_id TEXT, actor TEXT NOT NULL, note TEXT,
  supersedes INTEGER REFERENCES observations(id), created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, kind TEXT NOT NULL,
  payload TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
"""
GENESIS = "0" * 64
_OBSERVATION_FIELDS = ("period_start", "period_end", "value", "basis", "source", "evidence_sha256", "run_id",
                       "note", "supersedes")
_EVIDENCE_FIELDS = ("run_id", "exit_code", "input_sha256", "output_sha256", "route", "manifest_sha256",
                    "cost_usd", "verdict", "note", "supersedes")


class HarnessError(Exception):
    """A request the rules do not allow; nothing was changed."""


def sha256_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _canon(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def lane_group(lane_id):
    """The shared name a lane starts with: `central-morning-0800` -> `central`."""
    head, sep, _ = str(lane_id).partition("-")
    return head if sep and head else None


def _check_text(**fields):
    """Optional text fields must be str: SQLite would store 5 as '5' while the event log keeps 5."""
    for name, v in fields.items():
        if v is not None and not isinstance(v, str):
            raise HarnessError(f"{name} must be text")


def _check_int(**fields):
    """Optional whole-number fields must be int (not bool, not text) for the same reason."""
    for name, v in fields.items():
        if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
            raise HarnessError(f"{name} must be a whole number")


def _event_hash(prev, at, actor, kind, payload):
    return hashlib.sha256("|".join((prev, at, actor, kind, payload)).encode("utf-8")).hexdigest()


class Harness:
    def __init__(self, db_path, clock=None, readonly=False):
        """Open (or create) the database. With readonly=True nothing is created or changed."""
        self.path = Path(db_path)
        self.readonly = readonly
        if readonly:
            if not self.path.is_file():
                raise HarnessError(f"no database at {self.path}")
            self.db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        columns = {r["name"] for r in self.db.execute("PRAGMA table_info(tasks)")}
        self._tables = None
        self._write_depth = 0
        if readonly:
            if "group_name" not in columns:
                self.db.close()
                raise HarnessError("not a HARNESS v0.3 database; open it once without read-only "
                                   "(for example with `status`) to create or upgrade it")
        else:
            self.db.executescript(SCHEMA)
            # v0.2 databases have no group column; adding it changes no existing row.
            if columns and "group_name" not in columns:
                self.db.execute("ALTER TABLE tasks ADD COLUMN group_name TEXT")
                self.db.commit()
        self._clock = clock or (lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def close(self):
        self.db.close()

    def _has_table(self, name):
        if self._tables is None:
            self._tables = {r["name"] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        return name in self._tables

    @contextmanager
    def _write(self):
        """One write transaction that takes SQLite's write lock before anything is read.

        Checks made inside it cannot go stale and the log's previous hash cannot be read by two
        writers at once, so two processes sharing the database cannot fork the hash chain.
        Nested use joins the outer transaction. Any error rolls everything back.
        """
        if self._write_depth:
            self._write_depth += 1
            try:
                yield
            finally:
                self._write_depth -= 1
            return
        self.db.execute("BEGIN IMMEDIATE")
        self._write_depth = 1
        try:
            yield
        except BaseException:
            self.db.rollback()
            raise
        else:
            self.db.commit()
        finally:
            self._write_depth = 0

    # ---------- audit log ----------
    def _log(self, actor, kind, payload, at=None):
        row = self.db.execute("SELECT hash FROM events ORDER BY id DESC LIMIT 1").fetchone()
        prev = row["hash"] if row else GENESIS
        at, body = at or self._clock(), _canon(payload)
        self.db.execute(
            "INSERT INTO events (at, actor, kind, payload, prev_hash, hash) VALUES (?,?,?,?,?,?)",
            (at, actor, kind, body, prev, _event_hash(prev, at, actor, kind, body)))
        return at

    def audit_verify(self, expect_head=None):
        """Check the hash chain, then replay it and compare with the tables.

        The chain alone cannot show that the newest records were cut off (what is left is still a
        valid chain). Pass a head hash kept outside the database, such as one from an earlier
        report, as expect_head: it must still be in the log, or the audit fails.
        """
        prev, events = GENESIS, []
        for r in self.db.execute("SELECT * FROM events ORDER BY id"):
            if r["prev_hash"] != prev or r["hash"] != _event_hash(prev, r["at"], r["actor"], r["kind"], r["payload"]):
                return {"ok": False, "events": len(events) + 1, "broken_at_event": r["id"], "mismatches": []}
            prev = r["hash"]
            events.append(r)
        mismatches = self._replay_mismatches(events)
        res = {"ok": not mismatches, "events": len(events), "head": prev, "mismatches": mismatches}
        if expect_head is not None:
            found = any(r["hash"] == expect_head for r in events)
            res["expected_head_found"] = found
            if not found:
                res["ok"] = False
                mismatches.append("the expected head hash is not in the log: newer records may have been removed")
        return res

    def _replay_mismatches(self, events):
        units, meta, tasks, evidence, approvals, metrics, observations = {}, {}, {}, {}, {}, {}, {}
        for e in events:
            p = json.loads(e["payload"])
            if e["kind"] == "registry.load":
                for u in p["registry"].get("units", []):
                    units[u["id"]] = {"id": u["id"], "name": u["name"], "kind": u.get("kind", "unit"),
                                      "scope": u.get("scope"), "route": u.get("route"),
                                      "external_connection": u.get("external_connection")}
                for key in ("policy", "release_gates", "mode"):
                    if key in p["registry"]:
                        meta[key] = _canon(p["registry"][key])
            elif e["kind"] == "task.add":
                tasks[p["id"]] = {"id": p["id"], "key": p["key"], "unit_id": p["unit"], "title": p["title"],
                                  "assignee": p.get("assignee"), "state": p["state"], "reason": p["reason"], "created_at": e["at"],
                                  "updated_at": e["at"], "group_name": p.get("group")}
            elif e["kind"] == "task.move":
                t = tasks.get(p["task"])
                if t is None or t["state"] != p["from"]:
                    return [f"event {e['id']}: move from a state the log does not show"]
                t.update(state=p["to"], reason=p["reason"], updated_at=e["at"])
            elif e["kind"] == "task.assign":
                t = tasks.get(p["task"])
                if t is None:
                    return [f"event {e['id']}: assign for a task the log does not show"]
                t.update(assignee=p["to"], updated_at=e["at"])
            elif e["kind"] == "task.group":
                t = tasks.get(p["task"])
                if t is None or t["group_name"] != p["from"]:
                    return [f"event {e['id']}: group change the log does not show"]
                t.update(group_name=p["to"], updated_at=e["at"])
            elif e["kind"] == "evidence.add":
                evidence[p["id"]] = {"id": p["id"], "task_id": p["task"], "kind": p["kind"], "actor": e["actor"],
                                     **{k: p[k] for k in _EVIDENCE_FIELDS}, "created_at": e["at"]}
            elif e["kind"] == "metric.add":
                metrics[p["id"]] = {"id": p["id"], "unit_id": p["unit"], "key": p["key"], "name": p["name"],
                                    "measure": p["measure"], "kind": p["kind"], "direction": p["direction"],
                                    "aggregation": p["aggregation"], "note": p["note"], "created_at": e["at"]}
            elif e["kind"] == "observation.add":
                observations[p["id"]] = {"id": p["id"], "metric_id": p["metric"], "actor": e["actor"],
                                         **{k: p[k] for k in _OBSERVATION_FIELDS}, "created_at": e["at"]}
            elif e["kind"] == "approval.add":
                approvals[p["id"]] = {"id": p["id"], "task_id": p["task"], "scope": p["scope"], "approver": e["actor"],
                                      "role": p["role"], "note": p["note"], "created_at": e["at"]}
        out = []
        tables = [("units", units), ("tasks", tasks), ("evidence", evidence), ("approvals", approvals)]
        if self._has_table("metrics"):
            tables += [("metrics", metrics), ("observations", observations)]
        elif metrics or observations:
            out.append("ledger events exist but the ledger tables do not")
        for name, expected in tables:
            sql = f"SELECT * FROM {name}"
            actual = {r["id"]: dict(r) for r in self.db.execute(sql)}
            for k in sorted(set(expected) | set(actual), key=str):
                if expected.get(k) != actual.get(k):
                    out.append(f"{name} {k} differs from the event log")
        actual_meta = {r["key"]: r["value"] for r in self.db.execute("SELECT * FROM meta")}
        if actual_meta != meta:
            out.append("meta differs from the event log")
        return out

    # ---------- registry ----------
    def get_meta(self, key, default=None):
        r = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(r["value"]) if r else default

    def load_registry(self, registry, actor="system", source_sha256=None):
        """Load units, policy, state model and gates. Existing units are updated, not deleted."""
        units = registry.get("units", [])
        for u in units:
            if not u.get("id") or not u.get("name"):
                raise HarnessError(f"unit needs id and name: {u}")
            # Text columns only take text: SQLite would store 5 as '5' and the audit replay would differ.
            if not isinstance(u["id"], str) or not isinstance(u["name"], str) or any(
                    u.get(k) is not None and not isinstance(u.get(k), str)
                    for k in ("kind", "scope", "route", "external_connection")):
                raise HarnessError(f"unit id, name, kind, scope, route and external_connection must be text: {u}")
        if registry.get("state_model") and list(registry["state_model"]) != list(S.STATES):
            raise HarnessError("registry state_model differs from the engine's state model")
        with self._write():
            for u in units:
                self.db.execute(
                    "INSERT INTO units (id, name, kind, scope, route, external_connection) VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET name=excluded.name, kind=excluded.kind, scope=excluded.scope, "
                    "route=excluded.route, external_connection=excluded.external_connection",
                    (u["id"], u["name"], u.get("kind", "unit"), u.get("scope"), u.get("route"),
                     u.get("external_connection")))
            for key in ("policy", "release_gates", "mode"):
                if key in registry:
                    self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, _canon(registry[key])))
            kept = {k: registry[k] for k in ("units", "policy", "release_gates", "mode") if k in registry}
            self._log(actor, "registry.load", {"registry": kept, "source_sha256": source_sha256})
        return {"units": len(units)}

    def units(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM units ORDER BY id")]

    # ---------- tasks ----------
    @staticmethod
    def _task_field_errors(unit_id, key, title, state, reason, assignee, group):
        """Problems with a new task's fields. Text columns must get str: SQLite would turn 5 into '5'
        while the event log keeps 5, and the audit replay would then report a mismatch."""
        for name, v in (("unit", unit_id), ("key", key), ("title", title)):
            if not isinstance(v, str) or not v.strip():
                return f"{name} must be non-empty text"
        for name, v in (("reason", reason), ("assignee", assignee), ("group", group)):
            if v is not None and not isinstance(v, str):
                return f"{name} must be text"
        if group is not None and not group.strip():
            return "group name is empty"
        if state not in (S.PREPARED, S.UNKNOWN):
            return "new tasks start as PREPARED or UNKNOWN"
        if state == S.UNKNOWN and not reason:
            return "UNKNOWN needs a reason"
        return None

    def _insert_task(self, unit_id, key, title, actor, state, reason, assignee, group, at):
        """INSERT and log one task; the caller holds the transaction."""
        cur = self.db.execute(
            "INSERT INTO tasks (key, unit_id, title, assignee, state, reason, created_at, updated_at, group_name) "
            "VALUES (?,?,?,?,?,?,?,?,?)", (key, unit_id, title, assignee, state, reason, at, at, group))
        payload = {"id": cur.lastrowid, "key": key, "unit": unit_id, "title": title,
                   "assignee": assignee, "state": state, "reason": reason}
        if group is not None:
            payload["group"] = group
        self._log(actor, "task.add", payload, at=at)
        return cur.lastrowid

    def add_task(self, unit_id, key, title, actor, state=S.PREPARED, reason=None, assignee=None, group=None):
        problem = self._task_field_errors(unit_id, key, title, state, reason, assignee, group)
        if problem:
            raise HarnessError(problem)
        with self._write():
            if not self.db.execute("SELECT 1 FROM units WHERE id = ?", (unit_id,)).fetchone():
                raise HarnessError(f"unknown unit: {unit_id}")
            if self.db.execute("SELECT 1 FROM tasks WHERE key = ?", (key,)).fetchone():
                raise HarnessError(f"duplicate task key: {key}")
            return self._insert_task(unit_id, key, title, actor, state, reason, assignee, group, self._clock())

    def assign(self, task_id, assignee, actor):
        if assignee is not None and not isinstance(assignee, str):
            raise HarnessError("assignee must be text")
        at = self._clock()
        with self._write():
            t = self.task(task_id)
            self.db.execute("UPDATE tasks SET assignee = ?, updated_at = ? WHERE id = ?", (assignee, at, task_id))
            self._log(actor, "task.assign", {"task": task_id, "from": t["assignee"], "to": assignee}, at=at)
        return {"task": task_id, "from": t["assignee"], "to": assignee}

    def assign_many(self, task_ids, assignee, actor):
        """Assign several tasks in one transaction; an unknown id changes nothing."""
        if assignee is not None and not isinstance(assignee, str):
            raise HarnessError("assignee must be text")
        at, out = self._clock(), []
        with self._write():
            rows = [self.task(i) for i in dict.fromkeys(task_ids)]  # a repeated id is handled once
            for t in rows:
                self.db.execute("UPDATE tasks SET assignee = ?, updated_at = ? WHERE id = ?", (assignee, at, t["id"]))
                self._log(actor, "task.assign", {"task": t["id"], "from": t["assignee"], "to": assignee}, at=at)
                out.append({"task": t["id"], "from": t["assignee"], "to": assignee})
        return out

    def set_group(self, task_ids, group, actor):
        """Put several tasks into one group (None removes them); an unknown id changes nothing."""
        if group is not None and (not isinstance(group, str) or not group.strip()):
            raise HarnessError("group name is empty")
        at, out = self._clock(), []
        with self._write():
            # A repeated id is handled once: a second pass would log a `from` the replay no longer sees.
            rows = [self.task(i) for i in dict.fromkeys(task_ids)]
            for t in rows:
                if t["group_name"] == group:
                    continue
                cur = self.db.execute("UPDATE tasks SET group_name = ?, updated_at = ? WHERE id = ? AND group_name IS ?",
                                      (group, at, t["id"], t["group_name"]))
                if cur.rowcount != 1:
                    raise HarnessError(f"task {t['id']} changed while grouping; nothing changed, try again")
                self._log(actor, "task.group", {"task": t["id"], "from": t["group_name"], "to": group}, at=at)
                out.append({"task": t["id"], "from": t["group_name"], "to": group})
        return {"changed": out, "unchanged": len(rows) - len(out)}

    def group_lanes_by_name(self, actor):
        """Group lane tasks that share a name: `lane:central-x` and `lane:central-y` go to `central`.

        Only lanes without a group are touched, so a group set by hand is kept.
        """
        at = self._clock()
        with self._write():
            by_name = {}
            for t in self.tasks():
                name = lane_group(t["key"][5:]) if t["key"].startswith("lane:") else None
                if name and t["group_name"] is None:
                    by_name.setdefault(name, []).append(t["id"])
            for name, ids in by_name.items():
                for i in ids:
                    cur = self.db.execute("UPDATE tasks SET group_name = ?, updated_at = ? "
                                          "WHERE id = ? AND group_name IS NULL", (name, at, i))
                    if cur.rowcount != 1:
                        raise HarnessError(f"task {i} changed while grouping; nothing changed, try again")
                    self._log(actor, "task.group", {"task": i, "from": None, "to": name}, at=at)
        return {"groups": {name: len(ids) for name, ids in sorted(by_name.items())}}

    def import_tasks(self, items, actor):
        """Add many tasks at once. Everything is checked first; existing keys are skipped."""
        if not isinstance(items, list):
            raise HarnessError("nothing imported; the file must hold a JSON list of tasks")
        at, added = self._clock(), []
        with self._write():  # one transaction: a failure part-way imports nothing
            existing = {t["key"] for t in self.tasks()}
            units = {u["id"] for u in self.units()}
            seen, errors = set(), []
            for i, it in enumerate(items):
                if not isinstance(it, dict):
                    errors.append(f"item {i}: must be an object")
                    continue
                key = it.get("key")
                if not key or not it.get("title") or not it.get("unit"):
                    errors.append(f"item {i}: needs unit, key and title")
                    continue
                problem = self._task_field_errors(it["unit"], key, it["title"], it.get("state", S.PREPARED),
                                                  it.get("reason"), it.get("assignee"), it.get("group"))
                if problem:
                    errors.append(f"item {i}: {problem}")
                    continue  # the key may not even be text, so stop here
                if it["unit"] not in units:
                    errors.append(f"item {i}: unknown unit {it['unit']}")
                elif key in seen:
                    errors.append(f"item {i}: duplicate key in file {key}")
                seen.add(key)
            if errors:
                raise HarnessError("nothing imported; " + "; ".join(errors))
            for it in items:
                if it["key"] not in existing:
                    added.append(self._insert_task(it["unit"], it["key"], it["title"], actor,
                                                   it.get("state", S.PREPARED), it.get("reason"),
                                                   it.get("assignee"), it.get("group"), at))
        return {"added": len(added), "skipped_existing": len(items) - len(added)}

    def task(self, task_id):
        r = self.db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not r:
            raise HarnessError(f"no task {task_id}")
        return dict(r)

    def tasks(self, unit_id=None, state=None, assignee=None, group=None):
        q, args = "SELECT * FROM tasks WHERE 1=1", []
        if unit_id:
            q += " AND unit_id = ?"; args.append(unit_id)
        if state:
            q += " AND state = ?"; args.append(state)
        if assignee:
            q += " AND assignee = ?"; args.append(assignee)
        if group:
            q += " AND group_name = ?"; args.append(group)
        return [dict(r) for r in self.db.execute(q + " ORDER BY id", args)]

    # ---------- evidence ----------
    def add_evidence(self, task_id, kind, actor, run_id=None, exit_code=None, input_path=None,
                     output_path=None, route=None, manifest_sha256=None, cost_usd=None,
                     verdict=None, note=None, supersedes=None):
        """Record evidence. Files are hashed, never copied."""
        if kind not in S.EVIDENCE_KINDS:
            raise HarnessError(f"evidence kind must be one of {S.EVIDENCE_KINDS}")
        if kind == "live" and (not run_id or exit_code is None):
            raise HarnessError("live evidence needs run_id and exit_code")
        if kind == "synthetic" and exit_code is None:
            raise HarnessError("synthetic evidence needs exit_code")
        if kind == "review" and verdict not in ("pass", "fail"):
            raise HarnessError("review evidence needs verdict pass or fail")
        if cost_usd is not None:
            # SQLite stores NaN as NULL while the event log keeps NaN, which would break the audit for good.
            if isinstance(cost_usd, bool) or not isinstance(cost_usd, (int, float)) \
                    or not math.isfinite(cost_usd) or cost_usd < 0:
                raise HarnessError("cost_usd must be a finite number, 0 or more")
        # Text columns only take text and exit_code only a whole number, or the audit replay would differ.
        _check_text(run_id=run_id, route=route, manifest_sha256=manifest_sha256, verdict=verdict, note=note)
        _check_int(exit_code=exit_code, supersedes=supersedes)
        in_sha = sha256_file(input_path) if input_path else None
        out_sha = sha256_file(output_path) if output_path else None
        rec = {"task": task_id, "kind": kind, "run_id": run_id, "exit_code": exit_code, "input_sha256": in_sha,
               "output_sha256": out_sha, "route": route, "manifest_sha256": manifest_sha256,
               "cost_usd": cost_usd, "verdict": verdict, "note": note, "supersedes": supersedes}
        at = self._clock()
        with self._write():
            self.task(task_id)
            if kind == "live" and self.db.execute(
                    "SELECT 1 FROM evidence WHERE kind = 'live' AND run_id = ?", (run_id,)).fetchone():
                raise HarnessError(f"run_id already used: {run_id}")
            if supersedes is not None:
                old = self.db.execute("SELECT task_id FROM evidence WHERE id = ?", (supersedes,)).fetchone()
                if not old or old["task_id"] != task_id:
                    raise HarnessError("supersedes must name evidence of the same task")
                if self.db.execute("SELECT 1 FROM evidence WHERE supersedes = ?", (supersedes,)).fetchone():
                    raise HarnessError(f"evidence {supersedes} is already superseded")
            cur = self.db.execute(
                "INSERT INTO evidence (task_id, kind, actor, run_id, exit_code, input_sha256, output_sha256, route, "
                "manifest_sha256, cost_usd, verdict, note, supersedes, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, kind, actor, run_id, exit_code, in_sha, out_sha, route, manifest_sha256, cost_usd,
                 verdict, note, supersedes, at))
            self._log(actor, "evidence.add", {"id": cur.lastrowid, **rec}, at=at)
        return cur.lastrowid

    def evidence(self, task_id, include_superseded=False):
        rows = [dict(r) for r in self.db.execute("SELECT * FROM evidence WHERE task_id = ? ORDER BY id", (task_id,))]
        if include_superseded:
            return rows
        gone = {r["supersedes"] for r in rows if r["supersedes"] is not None}
        return [r for r in rows if r["id"] not in gone]

    # ---------- approvals ----------
    def approve(self, task_id, scope, approver, role, note=None):
        if not scope or not approver or not role:
            raise HarnessError("approval needs scope, approver and role")
        _check_text(scope=scope, approver=approver, role=role, note=note)
        at = self._clock()
        with self._write():
            self.task(task_id)
            cur = self.db.execute(
                "INSERT INTO approvals (task_id, scope, approver, role, note, created_at) VALUES (?,?,?,?,?,?)",
                (task_id, scope, approver, role, note, at))
            self._log(approver, "approval.add", {"id": cur.lastrowid, "task": task_id, "scope": scope, "role": role,
                                                 "note": note}, at=at)
        return cur.lastrowid

    def approvals(self, task_id):
        return [dict(r) for r in self.db.execute("SELECT * FROM approvals WHERE task_id = ? ORDER BY id", (task_id,))]

    def _approved(self, task_id, scope, role=None):
        return any(a["scope"] == scope and (role is None or a["role"] == role) for a in self.approvals(task_id))

    # ---------- state transitions ----------
    def _missing_for(self, task_id, target):
        ev = self.evidence(task_id)
        if target == S.TESTED_SYNTHETIC:
            ok = any(e["kind"] == "synthetic" and e["exit_code"] == 0 for e in ev)
            return [] if ok else ["synthetic evidence with exit_code 0"]
        if target == S.INSTALLED_REPORTED:
            return [] if any(e["kind"] == "report" for e in ev) else ["installation report evidence"]
        if target == S.EXECUTED:
            return [] if any(e["kind"] == "live" for e in ev) else ["live evidence with run_id and exit_code"]
        if target == S.VERIFIED:
            lives = [e for e in ev if e["kind"] == "live" and e["exit_code"] == 0]
            if not lives:
                return ["live evidence with exit_code 0"]
            runners = {e["actor"] for e in lives}
            # The review must come after the latest passing run, so it covers what is being verified.
            reviews = [e for e in ev if e["kind"] == "review" and e["verdict"] == "pass" and e["actor"] not in runners
                       and e["id"] > lives[-1]["id"]]
            return [] if reviews else ["passing review, after the latest run, by someone other than the executor"]
        return []

    def move(self, task_id, target, actor, reason=None):
        if target not in S.STATES:
            raise HarnessError(f"unknown state: {target}")
        _check_text(reason=reason)
        at = self._clock()
        with self._write():  # the checks below hold until the move is written
            t = self.task(task_id)
            if target not in S.TRANSITIONS[t["state"]]:
                raise HarnessError(f"{t['state']} -> {target} is not an allowed transition")
            if target in S.REASON_REQUIRED and not reason:
                raise HarnessError(f"moving to {target} needs a reason")
            missing = self._missing_for(task_id, target)
            if missing:
                raise HarnessError(f"cannot move to {target}; missing: {', '.join(missing)}")
            cur = self.db.execute("UPDATE tasks SET state = ?, reason = ?, updated_at = ? WHERE id = ? AND state = ?",
                                  (target, reason, at, task_id, t["state"]))
            if cur.rowcount != 1:
                raise HarnessError(f"task {task_id} changed while moving; nothing changed, try again")
            self._log(actor, "task.move", {"task": task_id, "from": t["state"], "to": target, "reason": reason}, at=at)
        return {"task": task_id, "from": t["state"], "to": target}

    # ---------- policy and release gates ----------
    def check_action(self, task_id, tags):
        """Is an action carrying these tags allowed for this task under the policy?"""
        self.task(task_id)
        policy = self.get_meta("policy", {})
        denied = []
        for flag, tag in S.POLICY_TAGS.items():
            if tag not in tags:
                continue
            # Hard-deny tags stay denied even if an imported policy turns their flag off.
            if tag in S.HARD_DENY_TAGS:
                denied.append({"tag": tag, "policy": flag, "unlock": None})
            elif policy.get(flag, True) and not self._approved(task_id, f"action:{tag}", role="owner"):
                denied.append({"tag": tag, "policy": flag, "unlock": f"owner approval scope action:{tag}"})
        unknown = sorted(set(tags) - set(S.POLICY_TAGS.values()))
        # Fail closed: a tag the policy does not know (a typo, wrong case) is not proof the action is safe.
        return {"allowed": not denied and not unknown, "denied": denied, "unrecognized_tags": unknown}

    def gates(self, task_id):
        t = self.task(task_id)
        ev = self.evidence(task_id)
        lives = [e for e in ev if e["kind"] == "live" and e["exit_code"] == 0]
        live = lives[-1] if lives else None
        res = {}
        res["G1"] = bool(live and live["run_id"] and live["input_sha256"] and live["output_sha256"])
        res["G2"] = bool(live) and any(e["kind"] == "review" and e["verdict"] == "pass" and e["actor"] != live["actor"]
                                       and e["id"] > live["id"] for e in ev)
        res["G3"] = bool(live and live["route"] and live["manifest_sha256"])
        res["G4"] = bool(live and live["cost_usd"] == 0 and self._approved(task_id, "account"))
        dup = False
        if live and live["output_sha256"]:
            dup = bool(self.db.execute(
                "SELECT 1 FROM evidence WHERE kind = 'live' AND output_sha256 = ? AND task_id != ?",
                (live["output_sha256"], task_id)).fetchone())
        res["G5"] = bool(live) and not dup
        res["G6"] = any(e["kind"] == "rollback" for e in ev)
        res["G7"] = self._approved(task_id, "release", role="owner")
        gates = [{"id": gid, "name": name, "rule": rule, "ok": res[gid]} for gid, name, rule in S.GATES]
        return {"task": task_id, "state": t["state"], "gates": gates,
                "release_ready": t["state"] == S.VERIFIED and all(res.values())}

    # ---------- growth ledger ----------
    def add_metric(self, unit_id, key, name, measure, kind, direction, aggregation, actor, note=None):
        at = self._clock()
        with self._write():
            self._check_metric({"unit": unit_id, "key": key, "name": name, "measure": measure, "kind": kind,
                                "direction": direction, "aggregation": aggregation, "note": note})
            if self.db.execute("SELECT 1 FROM metrics WHERE unit_id = ? AND key = ?", (unit_id, key)).fetchone():
                raise HarnessError(f"metric already exists: {unit_id}:{key}")
            cur = self.db.execute(
                "INSERT INTO metrics (unit_id, key, name, measure, kind, direction, aggregation, note, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (unit_id, key, name, measure, kind, direction, aggregation, note, at))
            self._log(actor, "metric.add", {"id": cur.lastrowid, "unit": unit_id, "key": key, "name": name,
                                            "measure": measure, "kind": kind, "direction": direction,
                                            "aggregation": aggregation, "note": note}, at=at)
        return cur.lastrowid

    def _check_metric(self, m):
        for field in ("unit", "key", "name", "measure"):
            v = m.get(field)
            if not isinstance(v, str) or not v.strip():
                raise HarnessError(f"metric needs {field} as text")
        if m.get("note") is not None and not isinstance(m["note"], str):
            raise HarnessError("metric note must be text")
        if ":" in m["key"]:
            raise HarnessError("metric key cannot contain ':'")
        if not self.db.execute("SELECT 1 FROM units WHERE id = ?", (m["unit"],)).fetchone():
            raise HarnessError(f"unknown unit: {m['unit']}")
        for field, allowed in (("kind", S.METRIC_KINDS), ("direction", S.METRIC_DIRECTIONS),
                               ("aggregation", S.METRIC_AGGREGATIONS)):
            if m.get(field) not in allowed:
                raise HarnessError(f"metric {field} must be one of {allowed}")

    def import_metrics(self, items, actor):
        """Add metric definitions; everything is checked first, existing unit:key pairs are skipped."""
        if not isinstance(items, list):
            raise HarnessError("nothing imported; the file must hold a JSON list of metrics")
        with self._write():  # one transaction: a failure part-way imports nothing
            existing = {(m["unit_id"], m["key"]) for m in self.metrics()}
            seen, errors = set(), []
            for i, it in enumerate(items):
                if not isinstance(it, dict):
                    errors.append(f"item {i}: must be an object")
                    continue
                try:
                    self._check_metric(it)
                except HarnessError as exc:
                    errors.append(f"item {i}: {exc}")
                    continue
                if (it["unit"], it["key"]) in seen:
                    errors.append(f"item {i}: duplicate in file {it['unit']}:{it['key']}")
                seen.add((it["unit"], it["key"]))
            if errors:
                raise HarnessError("nothing imported; " + "; ".join(errors))
            added = [self.add_metric(it["unit"], it["key"], it["name"], it["measure"], it["kind"], it["direction"],
                                     it["aggregation"], actor, note=it.get("note"))
                     for it in items if (it["unit"], it["key"]) not in existing]
        return {"added": len(added), "skipped_existing": len(items) - len(added)}

    def metrics(self, unit_id=None):
        if not self._has_table("metrics"):
            return []
        q, args = "SELECT * FROM metrics", []
        if unit_id:
            q += " WHERE unit_id = ?"; args.append(unit_id)
        return [dict(r) for r in self.db.execute(q + " ORDER BY unit_id, id", args)]

    def metric(self, ref):
        """A metric by id or by 'UNIT:key'."""
        if isinstance(ref, int) or str(ref).isdigit():
            r = self.db.execute("SELECT * FROM metrics WHERE id = ?", (int(ref),)).fetchone()
        else:
            unit_id, _, key = str(ref).partition(":")
            r = self.db.execute("SELECT * FROM metrics WHERE unit_id = ? AND key = ?", (unit_id, key)).fetchone()
        if not r:
            raise HarnessError(f"no metric {ref}")
        return dict(r)

    def observe(self, metric_ref, actor, basis, period_end, value=None, period_start=None, source=None,
                evidence_path=None, run_id=None, note=None, supersedes=None):
        """Record one value of a metric. Weak values are kept apart from results (see states.BASES)."""
        if basis not in S.BASES:
            raise HarnessError(f"basis must be one of {S.BASES}")
        try:
            end = date.fromisoformat(str(period_end))
            start = date.fromisoformat(str(period_start)) if period_start else end
        except ValueError:
            raise HarnessError("periods are dates written as YYYY-MM-DD")
        if start > end:
            raise HarnessError("period_start is after period_end")
        if value is None:
            if basis in S.PERFORMANCE_BASES:
                raise HarnessError(f"{basis} needs a value; record an unknown value as reported with a note")
            if not note:
                raise HarnessError("an unknown (null) value needs a note saying why")
        else:
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise HarnessError("value must be a number")
            if not math.isfinite(value) or value < 0:
                raise HarnessError("value must be a finite number, 0 or more")
        if basis in S.PERFORMANCE_BASES and not (source and (evidence_path or run_id)):
            raise HarnessError(f"{basis} needs a source and an evidence file or run id")
        _check_text(source=source, run_id=run_id, note=note)
        _check_int(supersedes=supersedes)
        evidence_sha = sha256_file(evidence_path) if evidence_path else None
        at = self._clock()
        with self._write():
            return self._insert_observation(metric_ref, actor, basis, start, end, value, source, evidence_sha,
                                            run_id, note, supersedes, at)

    def _insert_observation(self, metric_ref, actor, basis, start, end, value, source, evidence_sha, run_id,
                            note, supersedes, at):
        """Checks that need the database, then the INSERT; the caller holds the write lock."""
        m = self.metric(metric_ref)
        if m["aggregation"] == "snapshot" and start != end:
            raise HarnessError("a snapshot metric is measured at one date; give only period_end")
        if value is not None and m["kind"] == "count" and value != int(value):
            raise HarnessError("a count is a whole number")
        if basis == "settled" and m["kind"] != "money":
            raise HarnessError("settled is only for money metrics")
        if supersedes is not None:
            old = self.db.execute("SELECT metric_id FROM observations WHERE id = ?", (supersedes,)).fetchone()
            if not old or old["metric_id"] != m["id"]:
                raise HarnessError("supersedes must name an observation of the same metric")
            if self.db.execute("SELECT 1 FROM observations WHERE supersedes = ?", (supersedes,)).fetchone():
                raise HarnessError(f"observation {supersedes} is already superseded")
        else:
            for o in self.observations(m["id"]):
                if (o["period_start"], o["period_end"], o["basis"]) == (start.isoformat(), end.isoformat(), basis):
                    raise HarnessError(f"observation {o['id']} already covers this period and basis; "
                                       "use supersedes to correct it")
        rec = {"metric": m["id"], "period_start": start.isoformat(), "period_end": end.isoformat(), "value": value,
               "basis": basis, "source": source, "evidence_sha256": evidence_sha,
               "run_id": run_id, "note": note, "supersedes": supersedes}
        cur = self.db.execute(
            "INSERT INTO observations (metric_id, period_start, period_end, value, basis, source, evidence_sha256, "
            "run_id, actor, note, supersedes, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (m["id"], rec["period_start"], rec["period_end"], value, basis, source, rec["evidence_sha256"],
             run_id, actor, note, supersedes, at))
        self._log(actor, "observation.add", {"id": cur.lastrowid, **rec}, at=at)
        return cur.lastrowid

    def observations(self, metric_id=None, include_superseded=False):
        if not self._has_table("observations"):
            return []
        q, args = "SELECT * FROM observations", []
        if metric_id is not None:
            q += " WHERE metric_id = ?"; args.append(metric_id)
        rows = [dict(r) for r in self.db.execute(q + " ORDER BY period_end, period_start, id", args)]
        if include_superseded:
            return rows
        gone = {r["supersedes"] for r in self.db.execute("SELECT supersedes FROM observations WHERE supersedes IS NOT NULL")}
        return [r for r in rows if r["id"] not in gone]

    def ledger(self, unit_id=None):
        """Per metric: the latest result and the change from the one before; weaker values listed apart."""
        out = []
        for m in self.metrics(unit_id):
            obs = self.observations(m["id"])
            # One result per period: settled outranks actual, then the latest record wins.
            by_period = {}
            for o in obs:
                if o["basis"] not in S.PERFORMANCE_BASES:
                    continue
                k = (o["period_start"], o["period_end"])
                cur = by_period.get(k)
                if cur is None or S.BASES.index(o["basis"]) >= S.BASES.index(cur["basis"]):
                    by_period[k] = o
            perf = sorted(by_period.values(), key=lambda o: (o["period_end"], o["period_start"], o["id"]))
            pick = lambda basis: ([o for o in obs if o["basis"] == basis] or [None])[-1]
            latest = perf[-1] if perf else None
            previous = perf[-2] if len(perf) > 1 else None
            change = latest["value"] - previous["value"] if latest and previous else None
            out.append({**{k: m[k] for k in ("id", "unit_id", "key", "name", "measure", "kind", "direction",
                                              "aggregation", "note")},
                        "latest": latest, "previous": previous, "change": change,
                        "better": None if change in (None, 0) else (change > 0) == (m["direction"] == "up"),
                        "trend": [{"period_end": o["period_end"], "value": o["value"]} for o in perf[-12:]],
                        "latest_reported": pick("reported"), "latest_estimate": pick("estimate"),
                        "observations": len(obs)})
        return out

    def spend_check(self):
        """Owner rule: zero extra spending. List every recorded cost above 0."""
        hits = []
        for m in self.metrics():
            if m["kind"] == "money" and m["direction"] == "down":
                for o in self.observations(m["id"]):
                    if o["basis"] != "estimate" and o["value"] is not None and o["value"] > 0:
                        hits.append({"metric": f"{m['unit_id']}:{m['key']}", "observation": o["id"], "value": o["value"],
                                     "basis": o["basis"], "period_end": o["period_end"]})
        return {"ok": not hits, "costs_above_zero": hits}

    # ---------- reporting ----------
    def status(self):
        by_unit = {}
        for r in self.db.execute("SELECT unit_id, state, COUNT(*) n FROM tasks GROUP BY unit_id, state"):
            by_unit.setdefault(r["unit_id"], {})[r["state"]] = r["n"]
        totals = {s: 0 for s in S.STATES}
        for counts in by_unit.values():
            for s, n in counts.items():
                totals[s] += n
        by_assignee = {r["a"] or "UNASSIGNED": r["n"] for r in self.db.execute(
            "SELECT assignee a, COUNT(*) n FROM tasks GROUP BY assignee")}
        by_group = {}
        for r in self.db.execute("SELECT group_name g, assignee a, COUNT(*) n FROM tasks "
                                 "WHERE group_name IS NOT NULL GROUP BY group_name, assignee"):
            g = by_group.setdefault(r["g"], {"tasks": 0, "by_assignee": {}})
            g["tasks"] += r["n"]
            g["by_assignee"][r["a"] or "UNASSIGNED"] = r["n"]
        return {"mode": self.get_meta("mode"), "units": len(self.units()), "tasks": sum(totals.values()),
                "by_state": totals, "by_unit": by_unit, "by_assignee": by_assignee, "by_group": by_group,
                "audit": self.audit_verify(),
                "live_check_performed": False}
