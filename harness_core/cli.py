"""Command line for the HARNESS central control engine.

Database location: --db, else the HARNESS_DB environment variable, else
local/harness.sqlite3 (the local/ folder is git-ignored so business data stays
out of the repository).
"""
import argparse
import json
import os
import sqlite3
import sys

from .dashboard import write_dashboard
from .engine import Harness, HarnessError
from .packet import make_manifest, verify_packet
from .snapshot import import_snapshot
from .states import BASES, METRIC_AGGREGATIONS, METRIC_DIRECTIONS, METRIC_KINDS, STATES


def _out(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def build_parser():
    p = argparse.ArgumentParser(prog="python -m harness_core", description="HARNESS central control engine")
    p.add_argument("--db", default=os.environ.get("HARNESS_DB", "local/harness.sqlite3"))
    p.add_argument("--actor", default=os.environ.get("HARNESS_ACTOR", "master"), help="who is acting")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create the database")
    r = sub.add_parser("import-registry", help="load a registry JSON file")
    r.add_argument("file")
    s = sub.add_parser("import-snapshot", help="verify and load a HARNESS snapshot folder or ZIP")
    s.add_argument("source")
    s.add_argument("--with-lanes", action="store_true", help="also add lanes as UNKNOWN tasks")
    sub.add_parser("units", help="list units")
    it = sub.add_parser("import-tasks", help="add tasks from a JSON list (existing keys skipped)")
    it.add_argument("file")

    t = sub.add_parser("task", help="task commands")
    ts = t.add_subparsers(dest="sub", required=True)
    a = ts.add_parser("add"); a.add_argument("--unit", required=True); a.add_argument("--key", required=True)
    a.add_argument("--title", required=True); a.add_argument("--assignee"); a.add_argument("--group")
    ls = ts.add_parser("list"); ls.add_argument("--unit"); ls.add_argument("--state", choices=STATES)
    ls.add_argument("--assignee"); ls.add_argument("--group")
    asg = ts.add_parser("assign", help="assign one or more tasks")
    asg.add_argument("id", type=int, nargs="+"); asg.add_argument("--to", required=True)
    gr = ts.add_parser("group", help="put one or more tasks in a group")
    gr.add_argument("id", type=int, nargs="+")
    grx = gr.add_mutually_exclusive_group(required=True)
    grx.add_argument("--to"); grx.add_argument("--clear", action="store_true", help="remove from any group")
    ts.add_parser("group-lanes", help="group lanes that share a name (lane:central-* -> central)")
    sh = ts.add_parser("show"); sh.add_argument("id", type=int)

    e = sub.add_parser("evidence", help="record evidence for a task (files are hashed, not copied)")
    e.add_argument("--task", type=int, required=True)
    e.add_argument("--kind", required=True, choices=["synthetic", "report", "live", "review", "rollback"])
    e.add_argument("--run-id"); e.add_argument("--exit-code", type=int)
    e.add_argument("--input", dest="input_path"); e.add_argument("--output", dest="output_path")
    e.add_argument("--route"); e.add_argument("--manifest-sha256"); e.add_argument("--cost-usd", type=float)
    e.add_argument("--verdict", choices=["pass", "fail"]); e.add_argument("--note")
    e.add_argument("--supersedes", type=int)

    ap = sub.add_parser("approve", help="record an approval")
    ap.add_argument("--task", type=int, required=True); ap.add_argument("--scope", required=True)
    ap.add_argument("--role", required=True); ap.add_argument("--note")

    m = sub.add_parser("move", help="change a task's state (evidence rules apply)")
    m.add_argument("--task", type=int, required=True); m.add_argument("--to", required=True, choices=STATES)
    m.add_argument("--reason")

    g = sub.add_parser("gates", help="check the seven release gates for a task")
    g.add_argument("--task", type=int, required=True)
    c = sub.add_parser("check-action", help="check an action against the policy")
    c.add_argument("--task", type=int, required=True)
    c.add_argument("--tags", required=True, help="comma separated, e.g. paid,publish")

    im = sub.add_parser("import-metrics", help="add metric definitions from a JSON list (existing unit:key skipped)")
    im.add_argument("file")
    mt = sub.add_parser("metric", help="growth ledger metric definitions")
    mts = mt.add_subparsers(dest="sub", required=True)
    ma = mts.add_parser("add")
    ma.add_argument("--unit", required=True); ma.add_argument("--key", required=True); ma.add_argument("--name", required=True)
    ma.add_argument("--measure", required=True, help="unit of measure, e.g. 원, 건, 명")
    ma.add_argument("--kind", required=True, choices=METRIC_KINDS)
    ma.add_argument("--direction", required=True, choices=METRIC_DIRECTIONS, help="which way is better")
    ma.add_argument("--aggregation", required=True, choices=METRIC_AGGREGATIONS,
                    help="snapshot: value at a date; flow: total over a period")
    ma.add_argument("--note")
    ml = mts.add_parser("list"); ml.add_argument("--unit")
    ob = sub.add_parser("observe", help="record a metric value (results need evidence)")
    ob.add_argument("--metric", required=True, help="metric id or UNIT:key")
    ob.add_argument("--basis", required=True, choices=BASES)
    ob.add_argument("--date", required=True, help="period end, or the date of a snapshot (YYYY-MM-DD)")
    ob.add_argument("--from", dest="period_start", help="period start for flow metrics (YYYY-MM-DD)")
    vg = ob.add_mutually_exclusive_group(required=True)
    vg.add_argument("--value", type=float); vg.add_argument("--unknown", action="store_true", help="value not known (null)")
    ob.add_argument("--source"); ob.add_argument("--evidence", dest="evidence_path"); ob.add_argument("--run-id")
    ob.add_argument("--note"); ob.add_argument("--supersedes", type=int)
    lg = sub.add_parser("ledger", help="growth ledger: latest result and change per metric")
    lg.add_argument("--unit")
    sub.add_parser("status", help="summary by state and unit")
    vp = sub.add_parser("verify-packet", help="check a received packet (folder or ZIP) against its manifest")
    vp.add_argument("source")
    mm = sub.add_parser("make-manifest", help="write manifest.json for a packet folder (sender side)")
    mm.add_argument("folder"); mm.add_argument("--note"); mm.add_argument("--force", action="store_true")
    dash = sub.add_parser("dashboard", help="write the read-only HTML control dashboard")
    dash.add_argument("--out", default="local/dashboard.html", help="output HTML file")
    c = sub.add_parser("audit", help="verify the hash-chained event log")
    c.add_argument("--expect-head", help="a head hash kept outside the DB (from an earlier audit or report); "
                                         "the audit fails if it is no longer in the log")
    return p


def run(argv=None):
    args = build_parser().parse_args(argv)
    if args.cmd in ("verify-packet", "make-manifest"):
        # Packets never touch the database.
        try:
            if args.cmd == "verify-packet":
                res = verify_packet(args.source)
                _out(res)
                return 0 if res["ok"] else 1
            _out(make_manifest(args.folder, note=args.note, force=args.force))
            return 0
        except (HarnessError, OSError, ValueError, KeyError) as exc:
            _out({"ok": False, "error": type(exc).__name__, "message": str(exc)})
            return 2
    if args.cmd not in ("init", "import-registry", "import-snapshot") and not os.path.isfile(args.db):
        # A mistyped --db must not create an empty database that then audits as "ok".
        _out({"ok": False, "error": "HarnessError",
              "message": f"no database at {args.db}; create it with `init` or an import first"})
        return 2
    try:
        # The dashboard only reads: open the database read-only so it cannot change anything.
        h = Harness(args.db, readonly=args.cmd in ("dashboard", "audit"))
    except (HarnessError, OSError, sqlite3.Error) as exc:
        _out({"ok": False, "error": type(exc).__name__, "message": str(exc)})
        return 2
    try:
        if args.cmd == "init":
            _out({"db": str(h.path), "ok": True})
        elif args.cmd == "import-registry":
            with open(args.file, encoding="utf-8") as f:
                _out(h.load_registry(json.load(f), actor=args.actor))
        elif args.cmd == "import-snapshot":
            _out(import_snapshot(h, args.source, args.actor, with_lanes=args.with_lanes))
        elif args.cmd == "units":
            _out(h.units())
        elif args.cmd == "import-tasks":
            with open(args.file, encoding="utf-8") as f:
                _out(h.import_tasks(json.load(f), args.actor))
        elif args.cmd == "task":
            if args.sub == "add":
                _out({"task": h.add_task(args.unit, args.key, args.title, args.actor, assignee=args.assignee,
                                         group=args.group)})
            elif args.sub == "list":
                _out(h.tasks(args.unit, args.state, args.assignee, args.group))
            elif args.sub == "assign":
                _out(h.assign_many(args.id, args.to, args.actor))
            elif args.sub == "group":
                _out(h.set_group(args.id, None if args.clear else args.to, args.actor))
            elif args.sub == "group-lanes":
                _out(h.group_lanes_by_name(args.actor))
            else:
                _out({"task": h.task(args.id), "evidence": h.evidence(args.id, include_superseded=True),
                      "approvals": h.approvals(args.id)})
        elif args.cmd == "evidence":
            fields = {k: getattr(args, k) for k in ("run_id", "exit_code", "input_path", "output_path", "route",
                                                     "manifest_sha256", "cost_usd", "verdict", "note", "supersedes")}
            _out({"evidence": h.add_evidence(args.task, args.kind, args.actor, **fields)})
        elif args.cmd == "approve":
            _out({"approval": h.approve(args.task, args.scope, args.actor, args.role, args.note)})
        elif args.cmd == "move":
            _out(h.move(args.task, args.to, args.actor, args.reason))
        elif args.cmd == "gates":
            _out(h.gates(args.task))
        elif args.cmd == "check-action":
            res = h.check_action(args.task, [t.strip() for t in args.tags.split(",") if t.strip()])
            _out(res)
            return 0 if res["allowed"] else 1  # fail closed for scripts that only look at the exit code
        elif args.cmd == "import-metrics":
            with open(args.file, encoding="utf-8") as f:
                _out(h.import_metrics(json.load(f), args.actor))
        elif args.cmd == "metric":
            if args.sub == "add":
                _out({"metric": h.add_metric(args.unit, args.key, args.name, args.measure, args.kind, args.direction,
                                             args.aggregation, args.actor, note=args.note)})
            else:
                _out(h.metrics(args.unit))
        elif args.cmd == "observe":
            _out({"observation": h.observe(args.metric, args.actor, args.basis, args.date,
                                           value=None if args.unknown else args.value, period_start=args.period_start,
                                           source=args.source, evidence_path=args.evidence_path, run_id=args.run_id,
                                           note=args.note, supersedes=args.supersedes)})
        elif args.cmd == "ledger":
            _out({"metrics": h.ledger(args.unit), "spend_check": h.spend_check()})
        elif args.cmd == "status":
            _out(h.status())
        elif args.cmd == "dashboard":
            _out(write_dashboard(h, args.out))
        elif args.cmd == "audit":
            res = h.audit_verify(expect_head=args.expect_head)
            _out(res)
            return 0 if res["ok"] else 1
        return 0
    except (HarnessError, OSError, ValueError, KeyError, sqlite3.Error) as exc:
        _out({"ok": False, "error": type(exc).__name__, "message": str(exc)})
        return 2
    finally:
        h.close()


def main():
    sys.exit(run())
