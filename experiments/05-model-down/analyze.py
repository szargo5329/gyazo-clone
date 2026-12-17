"""Experiment 5 numbers from the archived data. Standard library only, read-only.

python analyze.py gate <phase.csv> --expect ready --min 22    # exit 0 if the phase is healthy
python analyze.py report <data dir>                           # tables + threshold verdict
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from collections import Counter
from pathlib import Path

PHASES = ("baseline", "fault", "recovery")
SLOWER_THRESHOLD_S = 3.0  # plan.md section 2: fault p95 minus baseline p95
Row = dict[str, str]


def read_phase(path: Path) -> tuple[list[Row], bool]:
    """Rows of one probe CSV, and whether its last line says the probe finished."""
    lines = path.read_text(encoding="utf-8").splitlines()
    rows = list(csv.DictReader(ln for ln in lines if ln and not ln.startswith("#")))
    finished = any(ln.startswith("# done ") and "stopped_early=0" in ln for ln in lines[-1:])
    return rows, finished


def percentile(values: list[float], p: float) -> float | None:
    """Nearest rank, as in scripts/load.py."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(1, math.ceil(len(ordered) * p / 100)) - 1]


def summarize(rows: list[Row]) -> dict:
    uploads = [r for r in rows if r["kind"] == "upload"]
    views = [r for r in rows if r["kind"] == "view"]
    thumbs = [float(r["thumb_s"]) for r in uploads if r["thumb_s"]]
    gaps = [
        float(r["overview_s"]) - float(r["thumb_s"])
        for r in uploads
        if r["thumb_s"] and r["overview_s"]
    ]
    return {
        "uploads": len(uploads),
        "uploads_201": sum(r["http_status"] == "201" for r in uploads),
        "thumb_ready": len(thumbs),
        "thumb_p50": percentile(thumbs, 50),
        "thumb_p95": percentile(thumbs, 95),
        "thumb_max": max(thumbs, default=None),
        "overview_step_p50": percentile(gaps, 50),
        "overview_step_max": max(gaps, default=None),
        "overview": dict(Counter(r["overview_status"] or "none" for r in uploads)),
        "page_200": sum(r["page_status"] == "200" for r in uploads),
        "image_302": sum(r["view_status"] == "302" for r in uploads),
        "views": len(views),
        "views_302": sum(r["http_status"] == "302" for r in views),
    }


def healthy(rows: list[Row], finished: bool, expect: str, minimum: int) -> bool:
    """Everything served and thumbnailed, and at least ``minimum`` overviews == ``expect``."""
    s = summarize(rows)
    return (
        finished
        and s["uploads"] > 0
        and s["uploads"] == s["uploads_201"] == s["thumb_ready"]
        and s["overview"].get(expect, 0) >= minimum
    )


def slower(baseline: dict, fault: dict) -> tuple[str, str]:
    """The decision rule. A missing thumbnail counts as slower; missing data is no verdict."""
    if baseline["thumb_p95"] is None or not fault["uploads_201"]:
        return "INCONCLUSIVE", "no baseline thumbnails or no accepted fault uploads"
    if fault["thumb_ready"] < fault["uploads_201"]:
        return "CROSSED", "an accepted fault upload never got its thumbnail"
    delta = fault["thumb_p95"] - baseline["thumb_p95"]
    verdict = "CROSSED" if delta > SLOWER_THRESHOLD_S else "NOT CROSSED"
    return verdict, f"fault p95 - baseline p95 = {delta:+.2f} s (limit +{SLOWER_THRESHOLD_S:.0f} s)"


def samples(path: Path) -> list[tuple[dict, list[tuple[float, float]]]]:
    """(labels, [(time, value)]) per series of a query_range response, without NaN samples."""
    result = json.loads(path.read_text(encoding="utf-8"))["data"]["result"]
    return [
        (s["metric"], [(float(t), float(v)) for t, v in s["values"] if not math.isnan(float(v))])
        for s in result
    ]


def series(path: Path) -> list[tuple[dict, list[float]]]:
    return [(labels, [v for _, v in values]) for labels, values in samples(path)]


def increase(values: list[float]) -> float:
    """Counter growth inside the window, across restarts. The first sample is the base."""
    return sum(b - a if b >= a else b for a, b in zip(values, values[1:], strict=False))


def growth(samples: list[tuple[float, float]], start: float, end: float) -> float:
    """Counter growth in [start, end], across restarts.

    The base is the last sample at or before ``start``. A counter first seen later began at 0,
    because a new worker process exports every counter at 0.
    """
    base = [v for t, v in samples if t <= start][-1:] or [0.0]
    return increase(base + [v for t, v in samples if start < t <= end])


def read_epochs(path: Path) -> dict[str, float]:
    """Times that run.sh recorded. The first entry per name counts."""
    out: dict[str, float] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").split():
            name, _, value = line.partition(",")
            out.setdefault(name, float(value))
    return out


def fault_cost(d: Path, uploads: int) -> list[str]:
    """H5.5: tokens, cost and failed overviews while the fault was active.

    Zero tokens only counts as a result if the same scrapes show the failed overviews.
    """
    t = read_epochs(d / "epochs.csv")
    if not {"fault_active", "fault_probe_end", "fault_until"} <= t.keys():
        return ["H5.5 tokens during the fault: INCONCLUSIVE: the fault phase did not finish"]
    start, end = t["fault_active"], min(t["fault_until"], t.get("undo_started", math.inf))
    grown = {}
    for name, keep in (("tokens", {}), ("cost", {}), ("overviews", {"result": "failed"})):
        path = d / f"promql-{name}.json"
        if not path.is_file() or not path.stat().st_size:
            return [f"H5.5 tokens during the fault: INCONCLUSIVE: no data in {path.name}"]
        found = [s for s in samples(path) if keep.items() <= s[0].items()]
        if not any(start < at <= end for _, values in found for at, _ in values):
            return [f"H5.5 tokens during the fault: INCONCLUSIVE: no {name} samples in the window"]
        grown[name] = sum(growth(values, start, end) for _, values in found)
    if grown["tokens"] > 0 or grown["cost"] > 0:
        verdict = "REFUTED"
    elif not uploads or round(grown["overviews"]) < uploads:
        verdict = "INCONCLUSIVE (the scrapes do not show every failed overview)"
    else:
        verdict = "CONFIRMED"
    return [
        f"H5.5 tokens during the fault: {verdict}: tokens {grown['tokens']:g}, "
        f"cost ${grown['cost']:g}, failed overviews {grown['overviews']:g} of {uploads} uploads",
        f"  window {start:.0f}..{end:.0f} (fault active to its end), "
        f"fault probe ended at {t['fault_probe_end']:.0f}",
    ]


def report(d: Path) -> str:
    lines, found, complete = [], {}, True
    for phase in PHASES:
        path = d / f"{phase}.csv"
        if not path.is_file():
            lines.append(f"{phase}: no data")
            continue
        rows, finished = read_phase(path)
        found[phase] = summarize(rows)
        complete = complete and (finished or phase == "recovery")
        lines.append(f"{phase} (probe finished: {finished}):")
        for k, v in found[phase].items():
            lines.append(f"  {k}: {v:.2f}" if isinstance(v, float) else f"  {k}: {v}")
    if "baseline" in found and "fault" in found:
        verdict, why = slower(found["baseline"], found["fault"])
        if not complete:
            verdict = f"INCONCLUSIVE (a probe did not finish; partial data says {verdict})"
        lines.append(f"thumbnails got slower: {verdict}: {why}")
        lines.append("  (covers a model that fails fast, not a slow or hanging one)")
    lines += fault_cost(d, found.get("fault", {}).get("uploads_201", 0))
    for name in ("max-dequeue", "hpa-desired", "worker-available"):
        path = d / f"promql-{name}.json"
        if path.is_file() and path.stat().st_size:
            values = [v for _, vs in series(path) for v in vs]
            lines.append(f"max {name}: {max(values, default=None)}")
    for name in ("jobs", "overviews", "tokens", "cost"):
        path = d / f"promql-{name}.json"
        if path.is_file() and path.stat().st_size:
            lines.append(f"{name} by pod (growth between the first and last scrape):")
            for labels, values in series(path):
                key = " ".join(f"{k}={v}" for k, v in sorted(labels.items()))
                lines.append(f"  {key}: {increase(values):.6g}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gate")
    g.add_argument("csv", type=Path)
    g.add_argument("--expect", choices=("ready", "failed"), required=True)
    g.add_argument("--min", type=int, required=True)
    r = sub.add_parser("report")
    r.add_argument("dir", type=Path)
    a = p.parse_args(argv)
    if a.cmd == "report":
        print(report(a.dir))
        return 0
    rows, finished = read_phase(a.csv)
    ok = healthy(rows, finished, a.expect, a.min)
    print(f"gate {a.csv.name}: {'pass' if ok else 'FAIL'} {summarize(rows)}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
