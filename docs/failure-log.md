# Failure log

Everything that didn't work, and what you changed. Keep entries short and
honest; this file is where your best interview stories come from.

Template:

```
## YYYY-MM-DD · short title
**Expected:** what you thought would happen
**Happened:** what actually happened (paste the error)
**Cause:** why, once you knew
**Fix:** what you changed (commit or file)
**Lesson:** one line
```

---

## 2026-12-12 · `make rbac-check` would have failed on a real cluster

**Expected:** `kubectl auth can-i get pods/log` asks about the log subresource.
**Happened:** found while testing the script against an emulator of `kubectl auth can-i`:
kubectl reads `pods/log` as *the pod named "log"*. The reader may get pods, so the
"can't read logs" check would have answered yes and failed. `deployments.apps/scale`
passed for the wrong reason (a deployment named "scale").
**Cause:** `resource/name` syntax, not `resource/subresource`.
**Fix:** subresources moved to their own column and passed as `--subresource=...`
(`scripts/sa-kubeconfig.sh`).
**Lesson:** a check that passes for the wrong reason is worse than no check; test checks too.

## 2026-12-12 · The pre-filter couldn't see a fault younger than a minute

**Expected:** `make fault-inject` then `make diagnose` shows the fault in `get_anomalies`.
**Happened:** in the offline simulation, P0 found *no* anomalies right after injection.
**Cause:** "now" was the median of the last 2 minutes; until the fault is over a minute
old, most of that window is still healthy, so the median doesn't move.
**Fix:** "now" = median of the last minute (`prefilter/metrics.py`). A fault ~30 s old dominates it.
**Lesson:** robust statistics trade reaction time for stability; pick the window for how
soon after onset the agent actually runs.

## 2026-12-12 · The pre-filter was blind to a deployment scaled to zero

**Expected:** redis-cart scaled to 0 appears among the anomalies.
**Happened:** the anomalies showed only the symptoms (frontend, checkout, cart errors).
**Cause:** when pods disappear, their series disappear too, and "no series" looks like
"no change" to every pod-level signal.
**Fix:** a tenth signal, available replicas per deployment, scored for *drops*
(`direction="down"`). redis-cart now appears in the ranking; P0 still ranks the loud
symptoms first, which is the honest statistics-only baseline.
**Lesson:** absence of data is a signal; ask what a fault makes disappear, not only what it makes spike.
