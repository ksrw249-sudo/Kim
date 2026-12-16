"""Central control engine: units, tasks, evidence, approvals, gates, audit log.

Everything is stored in one SQLite file. Evidence and approvals are
append-only; a correction is a new record that supersedes the old one. Every
change is also written to a hash-chained event log so that later edits made
outside the engine can be detected with `audit_verify`.
"""
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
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
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, kind TEXT NOT NULL,
  payload TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
"""
GENESIS = "0" * 64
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

    # ---------- audit log ----------
    def _log(self, actor, kind, payload, at=None):
        row = self.db.execute("SELECT hash FROM events ORDER BY id DESC LIMIT 1").fetchone()
        prev = row["hash"] if row else GENESIS
        at, body = at or self._clock(), _canon(payload)
        self.db.execute(
            "INSERT INTO events (at, actor, kind, payload, prev_hash, hash) VALUES (?,?,?,?,?,?)",
            (at, actor, kind, body, prev, _event_hash(prev, at, actor, kind, body)))
        return at

    def audit_verify(self):
        """Check the hash chain, then replay it and compare with the tables."""
        prev, events = GENESIS, []
        for r in self.db.execute("SELECT * FROM events ORDER BY id"):
            if r["prev_hash"] != prev or r["hash"] != _event_hash(prev, r["at"], r["actor"], r["kind"], r["payload"]):
                return {"ok": False, "events": len(events) + 1, "broken_at_event": r["id"], "mismatches": []}
            prev = r["hash"]
            events.append(r)
        mismatches = self._replay_mismatches(events)
        return {"ok": not mismatches, "events": len(events), "head": prev, "mismatches": mismatches}

    def _replay_mismatches(self, events):
        units, meta, tasks, evidence, approvals = {}, {}, {}, {}, {}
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
            elif e["kind"] == "approval.add":
                approvals[p["id"]] = {"id": p["id"], "task_id": p["task"], "scope": p["scope"], "approver": e["actor"],
                                      "role": p["role"], "note": p["note"], "created_at": e["at"]}
        out = []
        for name, expected, sql in (
                ("units", units, "SELECT * FROM units"), ("tasks", tasks, "SELECT * FROM tasks"),
                ("evidence", evidence, "SELECT * FROM evidence"), ("approvals", approvals, "SELECT * FROM approvals")):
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
        if registry.get("state_model") and list(registry["state_model"]) != list(S.STATES):
            raise HarnessError("registry state_model differs from the engine's state model")
        with self.db:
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
    def add_task(self, unit_id, key, title, actor, state=S.PREPARED, reason=None, assignee=None, group=None):
        if state not in (S.PREPARED, S.UNKNOWN):
            raise HarnessError("new tasks start as PREPARED or UNKNOWN")
        if state == S.UNKNOWN and not reason:
            raise HarnessError("an UNKNOWN task needs a reason")
        if not self.db.execute("SELECT 1 FROM units WHERE id = ?", (unit_id,)).fetchone():
            raise HarnessError(f"unknown unit: {unit_id}")
        if self.db.execute("SELECT 1 FROM tasks WHERE key = ?", (key,)).fetchone():
            raise HarnessError(f"duplicate task key: {key}")
        at = self._clock()
        with self.db:
            cur = self.db.execute(
                "INSERT INTO tasks (key, unit_id, title, assignee, state, reason, created_at, updated_at, group_name) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (key, unit_id, title, assignee, state, reason, at, at, group))
            payload = {"id": cur.lastrowid, "key": key, "unit": unit_id, "title": title,
                       "assignee": assignee, "state": state, "reason": reason}
            if group is not None:
                payload["group"] = group
            self._log(actor, "task.add", payload, at=at)
        return cur.lastrowid

    def assign(self, task_id, assignee, actor):
        t = self.task(task_id)
        at = self._clock()
        with self.db:
            self.db.execute("UPDATE tasks SET assignee = ?, updated_at = ? WHERE id = ?", (assignee, at, task_id))
            self._log(actor, "task.assign", {"task": task_id, "from": t["assignee"], "to": assignee}, at=at)
        return {"task": task_id, "from": t["assignee"], "to": assignee}

    def assign_many(self, task_ids, assignee, actor):
        """Assign several tasks in one transaction; an unknown id changes nothing."""
        rows = [self.task(i) for i in task_ids]
        at, out = self._clock(), []
        with self.db:
            for t in rows:
                self.db.execute("UPDATE tasks SET assignee = ?, updated_at = ? WHERE id = ?", (assignee, at, t["id"]))
                self._log(actor, "task.assign", {"task": t["id"], "from": t["assignee"], "to": assignee}, at=at)
                out.append({"task": t["id"], "from": t["assignee"], "to": assignee})
        return out

    def set_group(self, task_ids, group, actor):
        """Put several tasks into one group (None removes them); an unknown id changes nothing."""
        if group is not None and not str(group).strip():
            raise HarnessError("group name is empty")
        rows = [self.task(i) for i in task_ids]
        at, out = self._clock(), []
        with self.db:
            for t in rows:
                if t["group_name"] == group:
                    continue
                self.db.execute("UPDATE tasks SET group_name = ?, updated_at = ? WHERE id = ?", (group, at, t["id"]))
                self._log(actor, "task.group", {"task": t["id"], "from": t["group_name"], "to": group}, at=at)
                out.append({"task": t["id"], "from": t["group_name"], "to": group})
        return {"changed": out, "unchanged": len(rows) - len(out)}

    def group_lanes_by_name(self, actor):
        """Group lane tasks that share a name: `lane:central-x` and `lane:central-y` go to `central`.

        Only lanes without a group are touched, so a group set by hand is kept.
        """
        by_name = {}
        for t in self.tasks():
            name = lane_group(t["key"][5:]) if t["key"].startswith("lane:") else None
            if name and t["group_name"] is None:
                by_name.setdefault(name, []).append(t["id"])
        if not by_name:
            return {"groups": {}}
        at = self._clock()
        with self.db:
            for name, ids in by_name.items():
                for i in ids:
                    self.db.execute("UPDATE tasks SET group_name = ?, updated_at = ? WHERE id = ?", (name, at, i))
                    self._log(actor, "task.group", {"task": i, "from": None, "to": name}, at=at)
        return {"groups": {name: len(ids) for name, ids in sorted(by_name.items())}}

    def import_tasks(self, items, actor):
        """Add many tasks at once. Everything is checked first; existing keys are skipped."""
        existing = {t["key"] for t in self.tasks()}
        units = {u["id"] for u in self.units()}
        seen, errors = set(), []
        for i, it in enumerate(items):
            key = it.get("key")
            if not key or not it.get("title") or not it.get("unit"):
                errors.append(f"item {i}: needs unit, key and title")
            elif it["unit"] not in units:
                errors.append(f"item {i}: unknown unit {it['unit']}")
            elif key in seen:
                errors.append(f"item {i}: duplicate key in file {key}")
            elif it.get("state", S.PREPARED) not in (S.PREPARED, S.UNKNOWN):
                errors.append(f"item {i}: new tasks start as PREPARED or UNKNOWN")
            elif it.get("state") == S.UNKNOWN and not it.get("reason"):
                errors.append(f"item {i}: UNKNOWN needs a reason")
            seen.add(key)
        if errors:
            raise HarnessError("nothing imported; " + "; ".join(errors))
        added = [self.add_task(it["unit"], it["key"], it["title"], actor, state=it.get("state", S.PREPARED),
                               reason=it.get("reason"), assignee=it.get("assignee"), group=it.get("group"))
                 for it in items if it["key"] not in existing]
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
        self.task(task_id)
        if kind not in S.EVIDENCE_KINDS:
            raise HarnessError(f"evidence kind must be one of {S.EVIDENCE_KINDS}")
        if kind == "live" and (not run_id or exit_code is None):
            raise HarnessError("live evidence needs run_id and exit_code")
        if kind == "synthetic" and exit_code is None:
            raise HarnessError("synthetic evidence needs exit_code")
        if kind == "review" and verdict not in ("pass", "fail"):
            raise HarnessError("review evidence needs verdict pass or fail")
        if kind == "live" and self.db.execute(
                "SELECT 1 FROM evidence WHERE kind = 'live' AND run_id = ?", (run_id,)).fetchone():
            raise HarnessError(f"run_id already used: {run_id}")
        if supersedes is not None:
            old = self.db.execute("SELECT task_id FROM evidence WHERE id = ?", (supersedes,)).fetchone()
            if not old or old["task_id"] != task_id:
                raise HarnessError("supersedes must name evidence of the same task")
        in_sha = sha256_file(input_path) if input_path else None
        out_sha = sha256_file(output_path) if output_path else None
        rec = {"task": task_id, "kind": kind, "run_id": run_id, "exit_code": exit_code, "input_sha256": in_sha,
               "output_sha256": out_sha, "route": route, "manifest_sha256": manifest_sha256,
               "cost_usd": cost_usd, "verdict": verdict, "note": note, "supersedes": supersedes}
        at = self._clock()
        with self.db:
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
        self.task(task_id)
        if not scope or not approver or not role:
            raise HarnessError("approval needs scope, approver and role")
        at = self._clock()
        with self.db:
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
            reviews = [e for e in ev if e["kind"] == "review" and e["verdict"] == "pass" and e["actor"] not in runners]
            return [] if reviews else ["passing review by someone other than the executor"]
        return []

    def move(self, task_id, target, actor, reason=None):
        t = self.task(task_id)
        if target not in S.STATES:
            raise HarnessError(f"unknown state: {target}")
        if target not in S.TRANSITIONS[t["state"]]:
            raise HarnessError(f"{t['state']} -> {target} is not an allowed transition")
        if target in S.REASON_REQUIRED and not reason:
            raise HarnessError(f"moving to {target} needs a reason")
        missing = self._missing_for(task_id, target)
        if missing:
            raise HarnessError(f"cannot move to {target}; missing: {', '.join(missing)}")
        with self.db:
            at = self._log(actor, "task.move", {"task": task_id, "from": t["state"], "to": target, "reason": reason})
            self.db.execute("UPDATE tasks SET state = ?, reason = ?, updated_at = ? WHERE id = ?",
                            (target, reason, at, task_id))
        return {"task": task_id, "from": t["state"], "to": target}

    # ---------- policy and release gates ----------
    def check_action(self, task_id, tags):
        """Is an action carrying these tags allowed for this task under the policy?"""
        self.task(task_id)
        policy = self.get_meta("policy", {})
        denied = []
        for flag, tag in S.POLICY_TAGS.items():
            if tag in tags and policy.get(flag, True):
                if tag in S.HARD_DENY_TAGS or not self._approved(task_id, f"action:{tag}", role="owner"):
                    denied.append({"tag": tag, "policy": flag,
                                   "unlock": None if tag in S.HARD_DENY_TAGS else f"owner approval scope action:{tag}"})
        unknown = sorted(set(tags) - set(S.POLICY_TAGS.values()))
        return {"allowed": not denied, "denied": denied, "unrecognized_tags": unknown}

    def gates(self, task_id):
        t = self.task(task_id)
        ev = self.evidence(task_id)
        lives = [e for e in ev if e["kind"] == "live" and e["exit_code"] == 0]
        live = lives[-1] if lives else None
        res = {}
        res["G1"] = bool(live and live["run_id"] and live["input_sha256"] and live["output_sha256"])
        res["G2"] = bool(live) and any(e["kind"] == "review" and e["verdict"] == "pass" and e["actor"] != live["actor"]
                                       for e in ev)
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
