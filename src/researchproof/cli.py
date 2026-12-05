"""Dependency-free, local research evidence audit CLI."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath


class LedgerError(ValueError):
    """Invalid ledger or unsafe file path."""


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def evidence_path(root: Path, name: str) -> Path:
    p = PurePosixPath(name)
    # Device names, alternate streams and trailing dots/spaces have special
    # semantics on Windows even when the path looks relative on POSIX.
    for part in p.parts:
        if (re.search(r'[<>:"|?*\x00-\x1f]', part) or part.endswith((" ", "."))
                or re.fullmatch(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])(?:\..*)?",
                                part, flags=re.IGNORECASE)):
            raise LedgerError("Evidence path contains a nonportable filename")
    if (not name or p.is_absolute() or PureWindowsPath(name).drive
            or ".." in p.parts or "\\" in name or name != p.as_posix() or name == "."):
        raise LedgerError(f"Unsafe or noncanonical evidence path: {name!r}")
    target = root / name
    if not target.resolve().is_relative_to(root.resolve()):
        raise LedgerError(f"Evidence path escapes root: {name!r}")
    # Disallow symlinks even when they currently point inside root.
    for parent in [target, *target.parents]:
        if parent == root:
            break
        if parent.is_symlink():
            raise LedgerError(f"Symlink evidence path: {name!r}")
    return target


def require_text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise LedgerError(f"{field} must be nonempty text")


def require_hash(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise LedgerError("Invalid SHA-256 fingerprint")


def load(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise LedgerError("Expected a regular ledger file")
    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise LedgerError(f"Duplicate JSON key: {k}")
            result[k] = v
        return result
    d = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    if not isinstance(d, dict) or type(d.get("schema")) is not int or d["schema"] != 1 or not isinstance(d.get("claims"), list) or not d["claims"]:
        raise LedgerError("Expected schema 1 and a nonempty claims array")
    ids = set()
    for c in d["claims"]:
        if not isinstance(c, dict):
            raise LedgerError("Each claim must be an object")
        for field in ("id", "statement"):
            require_text(c.get(field), field)
        if c["id"] in ids:
            raise LedgerError(f"Duplicate claim ID: {c['id']}")
        ids.add(c["id"])
        files = c.get("evidence")
        if not isinstance(files, list) or not files:
            raise LedgerError(f"Claim {c['id']} needs evidence paths")
        evidence_files = set()
        for f in files:
            require_text(f, "evidence path")
            target = evidence_path(path.parent.resolve(), f)
            if target.is_file():
                if target.samefile(path):
                    raise LedgerError("The ledger cannot be its own evidence")
                stat = target.stat()
                key = (stat.st_dev, stat.st_ino)
                if key in evidence_files:
                    raise LedgerError("Duplicate evidence file in claim")
                evidence_files.add(key)
        if len(files) != len(set(files)):
            raise LedgerError(f"Duplicate evidence in {c['id']}")
        reviews = c.get("reviews", [])
        if not isinstance(reviews, list):
            raise LedgerError("reviews must be an array")
        for r in reviews:
            if not isinstance(r, dict):
                raise LedgerError("Review must be an object")
            for field in ("reviewer", "note", "recorded_at"):
                require_text(r.get(field), field)
            if r.get("kind") not in ("human", "ai") or r.get("decision") not in ("pass", "fail", "inconclusive"):
                raise LedgerError("Invalid review kind or decision")
            require_hash(r.get("claim_hash"))
            hashes = r.get("evidence_hashes")
            if not isinstance(hashes, dict) or not hashes:
                raise LedgerError("Review needs evidence fingerprints")
            for f, h in hashes.items():
                require_text(f, "review evidence path")
                require_hash(h)
    return d


def claim_hash(claim: dict) -> str:
    canonical = json.dumps({"id": claim["id"], "statement": claim["statement"],
                            "evidence": sorted(claim["evidence"])}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def fingerprints(root: Path, claim: dict) -> tuple[dict, list]:
    hashes, missing = {}, []
    for name in claim["evidence"]:
        p = evidence_path(root, name)
        if not p.is_file():
            missing.append(name)
        else:
            hashes[name] = digest(p)
    return hashes, missing


def audit(path: Path, ledger: dict, require_human: bool = False) -> dict:
    results = []
    for c in ledger["claims"]:
        hashes, missing = fingerprints(path.parent.resolve(), c)
        h = claim_hash(c)
        current = [r for r in c.get("reviews", []) if not missing and
                   r["claim_hash"] == h and r["evidence_hashes"] == hashes]
        # A later review from the same named reviewer supersedes that reviewer's earlier decision.
        latest = {(r["kind"], r["reviewer"]): r for r in current}
        active = list(latest.values())
        if missing:
            status = "missing"
        elif not current:
            status = "stale" if c.get("reviews") else "unreviewed"
        elif any(r["decision"] == "fail" for r in active):
            status = "failed"
        elif any(r["decision"] == "inconclusive" for r in active):
            status = "inconclusive"
        elif require_human and not any(r["kind"] == "human" and r["decision"] == "pass" for r in active):
            status = "human-review-required"
        else:
            status = "current-pass"
        results.append({"id": c["id"], "statement": c["statement"], "status": status,
                        "missing": missing, "current_evidence_hashes": hashes,
                        "current_reviews": [{k: r[k] for k in ("reviewer", "kind", "decision", "note", "recorded_at")} for r in active],
                        "stale_review_count": len(c.get("reviews", [])) - len(current)})
    return {"schema": 1, "require_human": require_human, "all_current_pass": all(r["status"] == "current-pass" for r in results), "claims": results}


def record(path: Path, ledger: dict, claim_id: str, reviewer: str, kind: str, decision: str, note: str):
    lock = path.with_name("." + path.name + ".researchproof-lock")
    try:
        guard = lock.open("x")
    except FileExistsError:
        raise LedgerError("Another review writer holds the ledger lock; inspect before retrying") from None
    try:
        with guard:
            if ledger != load(path):
                raise LedgerError("Ledger changed since inspection; reload before recording")
            updated = copy.deepcopy(ledger)
            _record(path, updated, claim_id, reviewer, kind, decision, note)
            ledger.update(updated)
    finally:
        lock.unlink()


def _record(path, ledger, claim_id, reviewer, kind, decision, note):
    require_text(reviewer, "reviewer")
    require_text(note, "note")
    if kind not in ("human", "ai") or decision not in ("pass", "fail", "inconclusive"):
        raise LedgerError("Invalid review kind or decision")
    c = next((c for c in ledger["claims"] if c["id"] == claim_id), None)
    if c is None:
        raise LedgerError(f"Unknown claim: {claim_id}")
    hashes, missing = fingerprints(path.parent.resolve(), c)
    if missing:
        raise LedgerError(f"Missing evidence: {', '.join(missing)}")
    c.setdefault("reviews", []).append({"reviewer": reviewer, "kind": kind, "decision": decision,
        "note": note, "recorded_at": datetime.now(timezone.utc).isoformat(),
        "claim_hash": claim_hash(c), "evidence_hashes": hashes})
    # The caller holds the per-ledger writer lock until replacement finishes.
    fd, name = tempfile.mkstemp(prefix=".researchproof-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(ledger, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("audit", help="Check review freshness and recorded decisions")
    p.add_argument("ledger", type=Path)
    p.add_argument("--require-human", action="store_true")
    p.add_argument("--format", choices=["text", "json"], default="text")
    p = sub.add_parser("record", help="Record an existing review decision; does not perform a review")
    p.add_argument("ledger", type=Path)
    p.add_argument("claim_id")
    p.add_argument("--reviewer", required=True)
    p.add_argument("--kind", choices=["human", "ai"], required=True)
    p.add_argument("--decision", choices=["pass", "fail", "inconclusive"], required=True)
    p.add_argument("--note", required=True)
    args = parser.parse_args(argv)
    try:
        path = args.ledger.absolute()
        ledger = load(path)
        if args.command == "record":
            record(path, ledger, args.claim_id, args.reviewer, args.kind, args.decision, args.note)
            print(f"Recorded {args.decision} for {args.claim_id} (not an automated proof).")
            return 0
        report = audit(path, ledger, args.require_human)
        if args.format == "json":
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            for c in report["claims"]:
                print(f"{c['status']:23} {c['id']}: {c['statement']}")
                for name in c["missing"]:
                    print(f"  Missing: {name}")
            print("Current-pass means a recorded passing review matches the current files, not that a claim is proven.")
        return 0 if report["all_current_pass"] else 1
    except (OSError, ValueError, RuntimeError) as e:
        print(f"researchproof: {e}", file=sys.stderr)
        return 2
