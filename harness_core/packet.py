"""Packets exchanged between AIs (for example GPT -> MASTER).

A packet is a folder or ZIP with a manifest.json in the same format as a
HARNESS snapshot: {"schema": ..., "files": {path: {"sha256": ..., "bytes": ...}}}.
Receiving a packet only reads it: files are hashed and scanned, never run,
and nothing is written to the engine database.
"""
import hashlib
import json
import re
from pathlib import Path

from .engine import HarnessError
from .snapshot import read_snapshot, verify_manifest

PACKET_SCHEMA = "harness.packet.v1"

# Shapes of common credentials. A hit is reported by file and pattern name only, never the value.
SECRET_PATTERNS = (
    ("private_key", re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("aws_access_key", re.compile(rb"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(rb"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{40,}")),
    ("openai_style_key", re.compile(rb"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}")),
    ("google_api_key", re.compile(rb"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack_token", re.compile(rb"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("password_assignment", re.compile(rb"(?i)(?:\b(?:password|passwd|pwd)|" + "비밀번호".encode("utf-8")
                                       + rb")\s*[:=]\s*\S{4,}")),
)


def scan_secrets(files):
    """Return [{"file", "pattern"}] for every file that looks like it holds a credential."""
    hits = []
    for name in sorted(files):
        for label, rx in SECRET_PATTERNS:
            if rx.search(files[name]):
                hits.append({"file": name, "pattern": label})
    return hits


def _skipped_in_folder(source):
    """Entries a folder read leaves out (symbolic links, __pycache__): they are neither hashed nor scanned."""
    root = Path(source)
    if not root.is_dir():
        return []
    root = root.resolve(strict=True)
    out = []
    for f in root.rglob("*"):
        rel = f.relative_to(root)
        if f.is_symlink() or ("__pycache__" in rel.parts and f.is_file()):
            out.append(rel.as_posix())
    return sorted(out)


def verify_packet(source):
    skipped = _skipped_in_folder(source)
    files = read_snapshot(source)
    check = verify_manifest(files)
    try:
        schema = json.loads(files["manifest.json"].decode("utf-8")).get("schema")
    except (ValueError, UnicodeDecodeError) as exc:
        raise HarnessError(f"manifest.json is not valid JSON: {exc}")
    secrets = scan_secrets(files)
    nested = sorted(n for n in files if n.lower().endswith(".zip"))
    return {"schema": schema, "files": check["checked"], "failing": check["failing"],
            "unlisted": check["unlisted"], "manifest_sha256": check["manifest_sha256"],
            "secret_like": secrets, "nested_zip_not_scanned": nested, "skipped_not_checked": skipped,
            "ok": check["ok"] and not secrets and not skipped}


def make_manifest(folder, schema=PACKET_SCHEMA, note=None, force=False):
    """Write manifest.json for every file in a folder (the sender's side)."""
    root = Path(folder)
    if not root.is_dir():
        raise HarnessError(f"not a folder: {folder}")
    target = root / "manifest.json"
    if target.exists() and not force:
        raise HarnessError("manifest.json already exists; use --force to replace it")
    listed = {}
    for f in sorted(root.rglob("*")):
        if f.is_symlink():
            raise HarnessError(f"symbolic links are not allowed in a packet: {f.relative_to(root)}")
        if "__pycache__" in f.relative_to(root).parts:
            # The receiver cannot check these, so a packet must not carry them.
            raise HarnessError(f"__pycache__ is not allowed in a packet; remove it: {f.relative_to(root)}")
        if f.is_file() and f != target:
            data = f.read_bytes()
            listed[f.relative_to(root).as_posix()] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    manifest = {"schema": schema, "files": listed}
    if note:
        manifest["note"] = note
    target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"manifest": str(target), "files": len(listed),
            "manifest_sha256": hashlib.sha256(target.read_bytes()).hexdigest()}
