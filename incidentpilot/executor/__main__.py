"""python -m incidentpilot.executor <proposal-id> [--live] [--as NAME]"""

from __future__ import annotations

import argparse
import getpass
import os
import sys

from ..remediation import Store
from . import ExecutionRefused, KubeWriter, execute


def main() -> int:
    parser = argparse.ArgumentParser(description="Execute an approved proposal (dry run unless --live).")
    parser.add_argument("proposal_id")
    parser.add_argument("--live", action="store_true", help="actually send the requests")
    parser.add_argument("--as", dest="actor", default=os.environ.get("EXECUTOR_ACTOR") or getpass.getuser())
    args = parser.parse_args()
    try:
        print(execute(args.proposal_id, Store(), KubeWriter.from_kubeconfig(), live=args.live, actor=args.actor))
    except ExecutionRefused as exc:
        print(f"REFUSED: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
