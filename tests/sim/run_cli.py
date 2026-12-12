"""Run a real IncidentPilot CLI against the simulated cluster with stand-in models.

  python tests/sim/run_cli.py <script.py | -m module> [args...]

Before the CLI is imported: sleeps are shortened (polling loops finish in
seconds, not minutes), the Gemini model factory and google.genai.Client are
replaced by the stand-ins in oracle.py. Nothing else is patched: the CLI's
own argument parsing, settings, HTTP clients, kubectl calls and storage run
as they would for real.
"""

import runpy
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).parent))

_real_sleep = time.sleep
time.sleep = lambda s: _real_sleep(min(s, 0.02))  # noqa: E731  (bound into default args at import)

import google.genai  # noqa: E402
import oracle  # noqa: E402

google.genai.Client = oracle.FakeGenai
import incidentpilot.agents.single as single  # noqa: E402

single.default_model = lambda name: oracle.OracleLlm(model=name)

target, *rest = sys.argv[1:]
if target == "-m":
    module, *rest = rest
    sys.argv = [module, *rest]
    runpy.run_module(module, run_name="__main__", alter_sys=True)
else:
    sys.argv = [target, *rest]
    runpy.run_path(str(ROOT / target), run_name="__main__")
