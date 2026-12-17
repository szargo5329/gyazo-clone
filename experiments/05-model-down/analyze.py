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


def series(path: Path) -> list[tuple[dict, list[float]]]:
    """(labels, values) per series of a saved query_range response. NaN samples are dropped."""
    result = json.loads(path.read_text(encoding="utf-8"))["data"]["result"]
    out = []
    for s in result:
        values = [float(v) for _, v in s["values"]]
        out.append((s["metric"], [v for v in values if not math.isnan(v)]))
    return out


def increase(values: list[float]) -> float:
    """Counter growth inside the window, across restarts. The first sample is the base."""
    return sum(b - a if b >= a else b for a, b in zip(values, values[1:], strict=False))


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
