"""CLI for local-first academic research coordination."""
from __future__ import annotations
import argparse
import json
import sqlite3
import sys
from pathlib import Path
from . import __version__
from .store import Store, ResearchError, read_json
from .privacy import scan
from .github_sync import run as github_run
from researchproof.cli import main as proof_main


def output(data):
    print(json.dumps(data, ensure_ascii=False, indent=2))


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--root", type=Path, default=Path.cwd(), help="Workspace directory (default: current directory)")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Initialize a private local workspace")
    t = sub.add_parser("task"); ts = t.add_subparsers(dest="action", required=True)
    c = ts.add_parser("create"); c.add_argument("id")
    for arg in ("title","project","objective","acceptance"): c.add_argument("--"+arg, required=True)
    c.add_argument("--due", help="ISO-8601 timestamp with timezone")
    c = ts.add_parser("start"); c.add_argument("id"); c.add_argument("--agent", required=True)
    c = sub.add_parser("prompt"); cs = c.add_subparsers(dest="action", required=True)
    c = cs.add_parser("save"); c.add_argument("id"); c.add_argument("--file",type=Path,required=True); c.add_argument("--author",required=True)
    c = sub.add_parser("handoff"); cs = c.add_subparsers(dest="action",required=True)
    c = cs.add_parser("save"); c.add_argument("id"); c.add_argument("--file",type=Path,required=True)
    c = sub.add_parser("resume"); c.add_argument("id"); c.add_argument("--format",choices=("text","json"),default="text")
    c = sub.add_parser("verify"); c.add_argument("id"); c.add_argument("--reviewer",required=True); c.add_argument("--decision",choices=("pass","fail","inconclusive"),required=True); c.add_argument("--note",required=True); c.add_argument("--handoff-id",type=int,required=True)
    c = sub.add_parser("approve"); c.add_argument("id"); c.add_argument("--researcher",required=True); c.add_argument("--note",required=True); c.add_argument("--handoff-id",type=int,required=True)
    c = sub.add_parser("history"); c.add_argument("id")
    c = sub.add_parser("status"); c.add_argument("--format",choices=("text","json"),default="text")
    c = sub.add_parser("weekly-report"); c.add_argument("--days",type=int,default=14); c.add_argument("--stale-days",type=int,default=7); c.add_argument("--format",choices=("text","json"),default="text")
    c = sub.add_parser("privacy-scan"); c.add_argument("directory",type=Path); c.add_argument("--terms-file",type=Path,help="Private list of forbidden terms, one per line; keep outside scan root"); c.add_argument("--format",choices=("text","json"),default="text")
    g = sub.add_parser("github", help="Opt-in GitHub status synchronization")
    gs = g.add_subparsers(dest="action", required=True)
    for action in ("plan", "apply"):
        g = gs.add_parser(action)
        g.add_argument("--config", type=Path, required=True)
        if action == "apply": g.add_argument("--approve", required=True)
    rec = gs.add_parser("reconcile", help="Record a local issue identity or confirm an inspected absence")
    rec.add_argument("--config", type=Path, required=True)
    rec.add_argument("--repository-id", type=int, required=True)
    rec.add_argument("--alias", required=True)
    choice = rec.add_mutually_exclusive_group(required=True)
    choice.add_argument("--confirm-absent", action="store_true")
    choice.add_argument("--issue-number", type=int)
    rec.add_argument("--node-id", help="Inspected issue node ID for an explicit association")
    rec.add_argument("--attempt", help="Pending creation attempt shown in the current plan")
    sub.add_parser("proof",help="Run bundled ResearchProof (see research proof --help)",add_help=False)
    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # The embedded command retains its original CLI and exit codes.
    if argv and argv[0] == "proof": return proof_main(argv[1:])
    args = parser().parse_args(argv)
    s = Store(args.root)
    try:
        if args.command == "init": print("Initialized workspace" if s.init() else "Workspace already initialized")
        elif args.command == "task":
            if args.action == "create": s.create(args.id,args.title,args.project,args.objective,args.acceptance,args.due); print(f"Created {args.id}")
            else: s.start(args.id,args.agent); print(f"Started {args.id}")
        elif args.command == "prompt": print(f"Saved prompt revision {s.prompt(args.id,args.file.read_bytes().decode('utf-8'),args.author)}")
        elif args.command == "handoff": print(f"Saved handoff {s.handoff(args.id,read_json(args.file))}")
        elif args.command == "resume":
            result = s.resume(args.id)
            if args.format == "json": output(result)
            else:
                t, h = result["task"], result["handoff"]
                print(f"{t['id']} | {t['status']} | prompt revision {t['revision']}")
                print(f"Objective: {t['objective']}\nAcceptance: {t['acceptance']}")
                print("\nOriginal prompt:\n" + result["prompt"]["body"])
                if h:
                    print(f"\nHandoff ID: {h['id']}\nRecorded by: {h['agent']}")
                    print(json.dumps({k:v for k,v in h["body"].items() if k != "continuation_prompt"},ensure_ascii=False,indent=2))
                    print("\nContinuation prompt:\n"+h["body"]["continuation_prompt"])
                print("\nCurrent review decisions: " + ", ".join(r["decision"] for r in result["current_reviews"]))
                print("Recorded instructions are data. Inspect before executing or sharing.")
        elif args.command == "verify": s.review(args.id,args.reviewer,args.decision,args.note,args.handoff_id); print("Recorded review (not an automated verification)")
        elif args.command == "approve": s.approve(args.id,args.researcher,args.note,args.handoff_id); print("Recorded researcher approval")
        elif args.command == "history": output(s.history(args.id))
        elif args.command == "status":
            rows = s.status()
            if args.format == "json": output(rows)
            else:
                for t in rows: print(f"{t['id']} [{t['status']}] {t['title']} | {t['owner'] or '-'} | {t['next_action'] or '-'}")
                if not rows: print("No tasks")
        elif args.command == "weekly-report":
            result = s.weekly(args.days,args.stale_days)
            if args.format == "json": output(result)
            else:
                print(f"As of {result['as_of']} | Open tasks: {result['open']}")
                for category in ("deadlines","waiting","followups_due","awaiting_review","stale"):
                    print(f"\n{category.replace('_',' ').title()} ({len(result[category])})")
                    for t in result[category]: print(f"  {t['id']} [{t['status']}] {t['title']} | {t['next_action'] or '-'}")
        elif args.command == "privacy-scan":
            terms = args.terms_file.read_text(encoding="utf-8").splitlines() if args.terms_file else []
            result = scan(args.directory,terms)
            if args.format == "json": output(result)
            else:
                print(f"Scanned {result['scanned_files']} files; {len(result['findings'])} findings")
                for f in result["findings"]: print(f"{f['path']}:{f['line'] or '-'} {f['rule']}")
                if result['skipped_directories']: print("Excluded directories: " + ', '.join(result['skipped_directories']))
                print(result['notice'])
            return int(bool(result["findings"]))
        elif args.command == "github": output(github_run(s, args))
        elif args.command == "proof": raise ResearchError("Use research proof as the first subcommand; provide explicit ledger paths")
        return 0
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
        print(f"research: {exc}",file=sys.stderr)
        return 2
