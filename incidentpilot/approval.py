"""Approval CLI.

  python -m incidentpilot.approval list [--all]
  python -m incidentpilot.approval show <id>
  python -m incidentpilot.approval approve <id> [--as NAME]   # asks you to type the hash prefix
  python -m incidentpilot.approval reject <id> --reason TEXT [--as NAME]

Approving only marks the proposal approved. Running it is a separate step:
  python -m incidentpilot.executor <id> [--live]
"""

from __future__ import annotations

import argparse
import getpass
import sys

from .remediation import ApprovalError, Store, Stored


def show(p: Stored) -> str:
    d = p.diagnosis
    lines = [
        f"{p.id}  [{p.status}]  created {p.created_at}  source {p.source}",
        f"  diagnosis: {d.get('status')}: {d.get('root_cause_service')} / {d.get('fault_type')} "
        f"(confidence {d.get('confidence')})",
        f"  summary:   {d.get('summary', '')[:300]}",
        f"  ACTION:    {p.action.describe()}",
        f"  exact:     {p.action_json}",
        f"  sha256:    {p.action_hash}",
    ]
    if p.approved_by:
        lines.append(f"  approved by {p.approved_by} at {p.approved_at}")
    if p.result:
        lines.append(f"  result:    {p.result[:300]}")
    return "\n".join(lines)


def main(argv: list[str] | None = None, store: Store | None = None, prompt=input) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true")
    sh = sub.add_parser("show")
    sh.add_argument("id")
    ap = sub.add_parser("approve")
    ap.add_argument("id")
    ap.add_argument("--as", dest="actor", default=getpass.getuser())
    rj = sub.add_parser("reject")
    rj.add_argument("id")
    rj.add_argument("--reason", required=True)
    rj.add_argument("--as", dest="actor", default=getpass.getuser())
    args = parser.parse_args(argv)
    store = store or Store()

    try:
        if args.cmd == "list":
            items = store.list(None if args.all else "pending")
            if not items:
                print("no pending proposals" if not args.all else "no proposals")
            for p in items:
                print(f"{p.id}  {p.status:<9} {p.created_at}  {p.action.describe()}")
        elif args.cmd == "show":
            p = store.get(args.id)
            print(show(p))
            for entry in store.audit_log(p.id):
                print(f"  audit {entry['at']} {entry['event']:<9} by {entry['actor']}: {entry['detail'][:120]}")
        elif args.cmd == "approve":
            p = store.get(args.id)
            print(show(p))
            typed = prompt(f"\nApproving as {args.actor}. Type the first 8 characters of the sha256 to approve: ")
            p = store.approve(args.id, args.actor, typed)
            print(f"approved. Dry run: python -m incidentpilot.executor {p.id}   "
                  f"Execute: python -m incidentpilot.executor {p.id} --live")
        elif args.cmd == "reject":
            store.reject(args.id, args.actor, args.reason)
            print("rejected")
    except ApprovalError as exc:
        print(f"error: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

