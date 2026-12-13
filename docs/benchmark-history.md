# Benchmark history

One row per tagged version of the code, written by `make history` from the
batches that version ran. Rows are only ever produced from batches whose
`meta.json` shows the benchmarked code (`incidentpilot/`, `infra/`, `faults/`;
the report formatting code excepted) was exactly that tag, so a number here always belongs to
a version you can check out.

**Rules for comparing rows** (docs/eval.md, "Versions"):

- Same model, split, faults, repeats and controls; only the code differs.
- Changes between versions come from **dev** faults. The test faults are only
  ever run, never read, so a test improvement isn't memorised.
- With 4 test faults one fault is 25 points. A difference smaller than the
  ± spread across repeats is noise, not an improvement.
- Every "What changed" entry has a matching entry in `docs/failure-log.md`.

Columns: Top-1 is mean ± sd across repeats, per system; Fault type and Action ok
are for the LLM systems (P0 names no action); False alarms are over the no-fault
controls, all systems together; Gemini calls is the request count the batches used.
