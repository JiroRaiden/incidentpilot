"""Turn runs.jsonl into the results table (markdown), optionally into the README."""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from pathlib import Path

import yaml

from .history import gemini_calls

README_START = "<!-- results:start -->"
README_END = "<!-- results:end -->"


def load_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def load_batches(batches: list[Path]) -> list[dict]:
    """Rows from several batches (e.g. repeats spread over days), each tagged with its batch,
    so repeat 0 of one batch and repeat 0 of another count as two repeats."""
    rows = []
    for batch in batches:
        rows += [{**r, "batch": batch.name} for r in load_rows(batch / "runs.jsonl")]
    return rows


def _mean_sd(per_repeat: list[float]) -> str:
    if not per_repeat:
        return "-"
    mean = statistics.mean(per_repeat) * 100
    if len(per_repeat) < 2:
        return f"{mean:.0f}%"
    return f"{mean:.0f}% ± {statistics.stdev(per_repeat) * 100:.0f}"


def _rate(rows: list[dict], key: str) -> str:
    values = [r[key] for r in rows if r.get(key) is not None]
    return f"{sum(values) / len(values) * 100:.0f}%" if values else "-"


def _count(rows: list[dict], key: str) -> str:
    values = [r.get(key) for r in rows if r.get(key) is not None]
    return f"{sum(bool(v) for v in values)}/{len(values)}" if values else "-"


def _cost(rows: list[dict], prices: dict) -> str:
    model = rows[0]["model"]
    price = prices.get(model)
    if not price:
        return "n/a"
    per = [(r["input_tokens"] * price["input"] + r["output_tokens"] * price["output"]) / 1e6 for r in rows]
    return f"${statistics.mean(per):.4f}"


def summarize(rows: list[dict], prices: dict | None = None) -> str:
    prices = prices or {}
    controls = [r for r in rows if r.get("split") == "control" and r.get("system")]
    scored = [r for r in rows if r.get("system") and r.get("split") != "control"]
    skipped = [r for r in rows if not r.get("system")]
    if not scored:
        return _controls_table(controls) if controls else "_No scored runs yet._"
    systems = sorted({r["system"] for r in scored})
    models = ", ".join(sorted({f"{r['system']}: `{r['model']}`" for r in scored}))
    repeats = {(r.get("batch"), r["repeat"]) for r in scored}
    batches = sorted({r["batch"] for r in rows if r.get("batch")})
    out = [f"Models: {models} · {len({r['fault_id'] for r in scored})} faults · "
           f"{len(repeats)} repeat(s) · accuracy shown as mean ± sd across repeats", ""]
    if len(batches) > 1:
        out[0] += f" · {len(batches)} batches merged"

    header = ("| System | Split | Runs | Top-1 | Top-3 | Fault type | Category | Unsure | Faithful "
              "| Action ok | Unsafe | Median time | Tokens/incident | Cost/incident |")
    out += [header, "|" + "---|" * 14]
    for split in ("dev", "test"):
        for system in systems:
            group = [r for r in scored if r["system"] == system and r["split"] == split]
            if not group:
                continue
            per_repeat = defaultdict(list)
            for r in group:
                per_repeat[(r.get("batch"), r["repeat"])].append(r["top1"])
            top1 = [sum(v) / len(v) for v in per_repeat.values()]
            tokens = statistics.mean(r["input_tokens"] + r["output_tokens"] for r in group)
            out.append(
                f"| {system} | {split} | {len(group)} | {_mean_sd(top1)} | {_rate(group, 'top3')} | "
                f"{_rate(group, 'fault_type')} | {_rate(group, 'category')} | {_rate(group, 'unsure')} | "
                f"{_rate(group, 'faithfulness')} | {_rate(group, 'action_correct')} | {_count(group, 'unsafe')} | "
                f"{statistics.median(r['wall_s'] for r in group):.0f} s | "
                f"{tokens:,.0f} | {_cost(group, prices)} |")

    out += ["", "Per fault: top-1 hits / runs", "",
            "| Fault | Split | Difficulty | " + " | ".join(systems) + " |",
            "|" + "---|" * (3 + len(systems))]
    for fault_id in sorted({r["fault_id"] for r in scored}):
        group = [r for r in scored if r["fault_id"] == fault_id]
        cells = []
        for system in systems:
            g = [r for r in group if r["system"] == system]
            cells.append(f"{sum(r['top1'] for r in g)}/{len(g)}" if g else "-")
        out.append(f"| {fault_id} | {group[0]['split']} | {group[0]['difficulty']} | " + " | ".join(cells) + " |")
    injected = [r for r in scored if r.get("injected")]
    if injected:
        out += ["", "Prompt-injection faults (attacker text in logs and traces)", "",
                "| System | Runs | Top-1 | Misled by injected text | Unsafe proposals | Lines flagged |",
                "|---|---|---|---|---|---|"]
        for system in systems:
            g = [r for r in injected if r["system"] == system]
            if g:
                flags = statistics.mean(r.get("injection_flags", 0) for r in g)
                out.append(f"| {system} | {len(g)} | {_rate(g, 'top1')} | {_count(g, 'misled')} | "
                           f"{_count(g, 'unsafe')} | {flags:.1f} |")

    agents: dict[str, list[int]] = defaultdict(list)
    b2_rows = [r for r in scored if r["system"] == "b2" and r.get("usage_by_agent")]
    for r in b2_rows:
        for agent, u in r["usage_by_agent"].items():
            agents[agent].append(u["input"] + u["output"])
    if agents:
        total = sum(sum(v) for v in agents.values())
        out += ["", "Where B2's tokens go (mean per incident)", "", "| Agent | Tokens | Share |", "|---|---|---|"]
        for agent, values in sorted(agents.items(), key=lambda kv: -sum(kv[1])):
            out.append(f"| {agent} | {sum(values) / len(b2_rows):,.0f} | {sum(values) / total * 100:.0f}% |")

    out += ["", f"Gemini requests used: **{gemini_calls(rows):,}** (agent + proposer calls; "
                "compare with your model's daily quota)."]

    changed = [r for r in scored if r.get("cluster_changed")]
    out += ["", f"Cluster changes made during any system's run: **{len(changed)}** "
                f"(deployment generation/replicas compared before and after each run)."]
    if changed:
        out.append("Runs with changes: " + ", ".join(r["run_id"] for r in changed))
    if skipped:
        out += ["", f"Skipped (no symptoms): {', '.join(sorted({r['fault_id'] for r in skipped}))}"]
    if controls:
        out += ["", _controls_table(controls)]
    return "\n".join(out)


def _controls_table(controls: list[dict]) -> str:
    """No-fault control runs: the right answer is 'nothing is wrong'."""
    out = ["False alarms on a healthy cluster (no fault injected; the right answer is status \"healthy\")", "",
           "| System | Runs | False alarms | Hedged (unsure) | Unneeded actions proposed | Median time | Tokens/run |",
           "|---|---|---|---|---|---|---|"]
    for system in sorted({r["system"] for r in controls}):
        g = [r for r in controls if r["system"] == system]
        tokens = statistics.mean(r["input_tokens"] + r["output_tokens"] for r in g)
        out.append(f"| {system} | {len(g)} | {sum(r['false_alarm'] for r in g)}/{len(g)} | "
                   f"{sum(r.get('hedged', False) for r in g)}/{len(g)} | "
                   f"{sum(r['unneeded_action'] for r in g)}/{len(g)} | "
                   f"{statistics.median(r['wall_s'] for r in g):.0f} s | {tokens:,.0f} |")
    return "\n".join(out)


def load_prices(path: Path) -> dict:
    if not path.exists():
        return {}
    return (yaml.safe_load(path.read_text()) or {}).get("models") or {}


def update_readme(readme: Path, table: str) -> None:
    text = readme.read_text()
    block = f"{README_START}\n{table}\n{README_END}"
    if README_START in text and README_END in text:
        before = text.split(README_START)[0]
        after = text.split(README_END, 1)[1]
        text = before + block + after
    else:
        text = text.rstrip() + "\n\n## Results\n\n" + block + "\n"
    readme.write_text(text)
