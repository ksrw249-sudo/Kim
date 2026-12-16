"""Import a HARNESS snapshot (folder or ZIP) into the engine.

The snapshot is checked against its manifest.json first; if any listed file is
missing or altered, nothing is imported. Only metadata is loaded (units,
policy, gates, lanes). Code inside the snapshot is never executed.
"""
import hashlib
import json
import zipfile
from pathlib import Path, PurePosixPath

from . import states as S
from .engine import HarnessError, lane_group

OPERATING = "config/operating_rules.json"
REGISTRY = "originals/HARNESS_BUSINESS_INTEGRATION_V3_20261216.json"
LANES = "originals/HARNESS_22_LANE_REGISTER_20261213_1800.json"


def read_snapshot(source):
    """Return {relative_path: bytes} from a snapshot folder or ZIP."""
    p = Path(source)
    files = {}
    if p.is_dir():
        root = p.resolve(strict=True)
        for f in root.rglob("*"):
            if f.is_file() and not f.is_symlink() and "__pycache__" not in f.parts:
                files[f.relative_to(root).as_posix()] = f.read_bytes()
    elif zipfile.is_zipfile(p):
        with zipfile.ZipFile(p) as z:
            if z.testzip() is not None:
                raise HarnessError("ZIP CRC check failed")
            names = [n for n in z.namelist() if not n.endswith("/")]
            for n in names:
                if n.startswith("/") or ".." in PurePosixPath(n).parts:
                    raise HarnessError(f"unsafe path in ZIP: {n}")
            roots = {n.split("/")[0] for n in names}
            prefix = roots.pop() + "/" if len(roots) == 1 and all("/" in n for n in names) else ""
            files = {n[len(prefix):]: z.read(n) for n in names}
    else:
        raise HarnessError(f"not a folder or ZIP: {source}")
    # A folder extracted with an extra top-level directory (common on Windows).
    if "manifest.json" not in files:
        tops = {k.split("/")[0] for k in files}
        if len(tops) == 1 and all("/" in k for k in files):
            prefix = tops.pop() + "/"
            files = {k[len(prefix):]: v for k, v in files.items()}
    return files


def verify_manifest(files):
    if "manifest.json" not in files:
        raise HarnessError("manifest.json not found")
    try:
        manifest = json.loads(files["manifest.json"].decode("utf-8"))
    except ValueError as exc:  # includes UnicodeDecodeError
        raise HarnessError(f"manifest.json is not valid JSON: {exc}")
    listed = manifest.get("files") if isinstance(manifest, dict) else None
    # A received manifest is untrusted: check its shape before reading it.
    if not isinstance(listed, dict) or not all(
            isinstance(m, dict) and isinstance(m.get("sha256"), str) and isinstance(m.get("bytes"), int)
            for m in listed.values()):
        raise HarnessError('manifest.json must hold {"files": {path: {"sha256": text, "bytes": number}}}')
    bad = sorted(n for n, m in listed.items()
                 if n not in files or hashlib.sha256(files[n]).hexdigest() != m["sha256"] or len(files[n]) != m["bytes"])
    unlisted = sorted(set(files) - set(listed) - {"manifest.json"})
    return {"checked": len(listed), "failing": bad, "unlisted": unlisted,
            "manifest_sha256": hashlib.sha256(files["manifest.json"]).hexdigest(),
            "ok": not bad and not unlisted}


def build_registry(files):
    """Normalise snapshot metadata into the engine's registry format."""
    J = lambda n: json.loads(files[n].decode("utf-8"))
    op, reg = J(OPERATING), J(REGISTRY)
    units = [{"id": u["id"], "name": u["name"], "kind": "unit", "scope": u.get("scope"),
              "route": u.get("route"), "external_connection": u.get("external_connection")} for u in reg["units"]]
    units += [{"id": e["id"], "name": e["name"], "kind": "extension",
               "scope": e.get("scope") or e.get("status"), "route": None,
               "external_connection": "not_tested"} for e in reg.get("portfolio_extensions", [])]
    return {"mode": op.get("mode"), "policy": op.get("policy", {}), "state_model": op.get("state_model"),
            "release_gates": op.get("release_gates"), "units": units}


def import_snapshot(harness, source, actor, with_lanes=False):
    files = read_snapshot(source)
    check = verify_manifest(files)
    if not check["ok"]:
        raise HarnessError(f"snapshot integrity failed; nothing imported: {check}")
    registry = build_registry(files)
    lanes = []
    if with_lanes:
        # Check the lanes before anything is written, so a bad lane file leaves the database as it was.
        lanes = json.loads(files[LANES].decode("utf-8"))["lanes"]
        if not registry["units"]:
            raise HarnessError("snapshot has no units to attach lanes to; nothing imported")
        seen = set()
        for lane in lanes:
            lid = lane.get("lane_id") if isinstance(lane, dict) else None
            if not isinstance(lid, str) or not lid.strip():
                raise HarnessError(f"lane needs a lane_id as text; nothing imported: {lane!r}")
            if lid in seen:
                raise HarnessError(f"duplicate lane_id {lid}; nothing imported")
            if lane.get("task") is not None and not isinstance(lane["task"], str):
                raise HarnessError(f"lane {lid}: task must be text; nothing imported")
            seen.add(lid)
    lanes_added = 0
    with harness._write():  # registry and lanes in one transaction: all of it or nothing
        harness.load_registry(registry, actor=actor, source_sha256=check["manifest_sha256"])
        if with_lanes:
            ids = [u["id"] for u in registry["units"]]
            central = "H01" if "H01" in ids else ids[0]
            known = {t["key"] for t in harness.tasks()}
            for lane in lanes:
                key = f"lane:{lane['lane_id']}"
                if key in known:
                    continue
                # Reported states are not treated as verified: lanes enter as UNKNOWN.
                harness.add_task(central, key, lane.get("task") or lane["lane_id"], actor, state=S.UNKNOWN,
                                 reason=f"imported; reported state {lane.get('state')!r} not independently verified",
                                 group=lane_group(lane["lane_id"]))
                lanes_added += 1
    return {"manifest": check, "units": len(registry["units"]), "lanes_added": lanes_added}
