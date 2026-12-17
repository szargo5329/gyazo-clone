"""Experiment 4 numbers from the archived data. Standard library only, read-only.

python analyze.py <data dir>     # timeline, then one line per hypothesis of plan.md section 1
"""

from __future__ import annotations

import csv
import json
import math
import sys
from datetime import UTC, datetime
from pathlib import Path

PICKUP_MAX, SYNC_TIMEOUT = 310, 420  # seconds, plan.md section 2
BAD_DIGEST = "sha256:" + "0" * 64
PHASES = ("good", "bad", "revert")


def epoch(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


def clock(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%H:%M:%S")


def read_states(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines() if path.is_file() else []:
        try:
            out.append(json.loads(line))
        except ValueError:  # a line cut off when the watcher was stopped
            continue
    return out


def read_merges(path: Path) -> dict[str, dict]:
    """phase -> commit, PR number, when the PR was opened and merged (epoch seconds)."""
    out = {}
    for row in csv.reader(path.read_text(encoding="utf-8").splitlines()) if path.is_file() else []:
        phase, sha, pr, opened, merged = row
        out[phase] = {
            "sha": sha,
            "pr": pr,
            "opened": float(opened) if opened else None,
            "merged": float(merged),
        }
    return out


def sync_of(states: list[dict], sha: str) -> dict | None:
    """The first full sync of a commit: start, end, result, as last seen."""
    ops = [s["op"] for s in states if s["op"]["rev"] == sha and not s["op"]["partial"]]
    if not ops:
        return None
    last = [o for o in ops if o["started"] == ops[0]["started"]][-1]
    return {
        "start": epoch(last["started"]),
        "end": epoch(last["finished"]) if last["finished"] else None,
        "phase": last["phase"],
        "retries": last["retries"],
        "message": last["message"],
    }


def http(d: Path) -> tuple[list[tuple[float, str]], list[tuple[float, str]]]:
    """(time, status) of every GET / and every lookup of an unknown image."""
    load, lookup = [], []
    if (d / "load.csv").is_file():
        lines = (d / "load.csv").read_text(encoding="utf-8").splitlines()
        for r in csv.DictReader(ln for ln in lines if ln and not ln.startswith("#")):
            if r.get("ok"):  # the last row can be cut off
                load.append((epoch(r["ts"]), r["status"] or r["error"]))
    if (d / "lookup.csv").is_file():
        for ln in (d / "lookup.csv").read_text(encoding="utf-8").splitlines():
            t, _, status = ln.partition(",")
            lookup.append((float(t), status))
    return load, lookup


def count(rows: list[tuple[float, str]], start: float, end: float) -> dict[str, int]:
    out: dict[str, int] = {}
    for t, status in rows:
        if start <= t <= end:
            out[status] = out.get(status, 0) + 1
    return out


def growth(path: Path) -> float | None:
    """Total growth of all counters in a query_range result, across restarts."""
    try:
        series = json.loads(path.read_text(encoding="utf-8"))["data"]["result"]
    except (OSError, ValueError, KeyError):
        return None
    total = 0.0
    for s in series:
        v = [float(x) for _, x in s["values"] if not math.isnan(float(x))]
        total += sum(b - a if b >= a else b for a, b in zip(v, v[1:], strict=False))
    return total


def log_times(d: Path, text: str) -> list[float]:
    """When the Argo CD controller logged a message that contains ``text``."""
    path = d / "argocd-controller.log"
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    return [epoch(ln.split('"')[1]) for ln in lines if text in ln and ln.startswith('time="')]


def verdict(name: str, ok: bool | None, detail: str) -> str:
    word = "INCONCLUSIVE" if ok is None else "confirmed" if ok else "REFUTED"
    return f"{name}: {word}: {detail}"


def report(d: Path) -> str:
    states = read_states(d / "state.jsonl")
    merges = read_merges(d / "merges.csv")
    if not states:
        return "no state data"
    load, lookup = http(d)
    out = [f"states {len(states)}, {clock(states[0]['t'])} to {clock(states[-1]['t'])} UTC"]
    gaps = [b["t"] - a["t"] for a, b in zip(states, states[1:], strict=False)]
    out.append(f"longest gap between two states: {max(gaps, default=0)} s")

    syncs = {p: sync_of(states, merges[p]["sha"]) for p in PHASES if p in merges}
    for p, s in syncs.items():
        m = merges[p]
        out.append(f"{p} (PR {m['pr'] or '?'}, {m['sha'][:7]}), seconds after the merge:")
        if m["opened"]:
            out.append(f"  PR opened: {m['opened'] - m['merged']:.0f}")
        if s:
            out.append(f"  sync started: {s['start'] - m['merged']:.0f}")
            if s["end"]:
                out.append(
                    f"  sync ended: {s['end'] - m['merged']:.0f} "
                    f"({s['phase']} after {s['end'] - s['start']:.0f} s, retries {s['retries']})"
                )
            out.append(f"  message: {s['message']}")
        else:
            out.append("  no sync seen")

    def bad_answers(start: float, end: float) -> tuple[bool | None, str]:
        a, b = count(load, start, end), count(lookup, start, end)
        if not a or not b:
            return None, "no requests in the window"
        return set(a) == {"200"} and set(b) == {"404"}, f"GET / {a}, unknown image {b}"

    good, bad, rev = (syncs.get(p) for p in PHASES)

    # H4.1 and H4.2: the good deploy
    ready = None
    if good:
        wanted = [s for s in states if s["op"]["rev"] == merges["good"]["sha"]]
        pods = [
            p
            for s in wanted
            for p in s["pods"]
            if p["digest"] == s["api"]["digest"]
            and p["ready"]["ok"]
            and epoch(p["created"]) >= good["start"]
        ]
        if pods:
            ready = epoch(pods[0]["ready"]["at"])
            out.append(
                f"good pod Ready, seconds after the merge: {ready - merges['good']['merged']:.0f}"
            )
    if good and good["end"] and ready:
        wait = good["start"] - merges["good"]["merged"]
        took = good["end"] - good["start"]
        ok = good["phase"] == "Succeeded" and wait <= PICKUP_MAX and took <= 90
        out.append(
            verdict("H4.1 good merge deployed", ok, f"picked up {wait:.0f} s, sync {took:.0f} s")
        )
        out.append(
            verdict("H4.2 no errors, good", *bad_answers(good["start"] - 10, good["end"] + 45))
        )
    else:
        out.append(verdict("H4.1 good merge deployed", None, "incomplete data"))

    # H4.3 to H4.6: the bad deploy and the revert
    if bad:
        end = rev["end"] if rev and rev["end"] else states[-1]["t"]
        window = [s for s in states if bad["start"] <= s["t"] <= end]
        new = [p for s in window for p in s["pods"] if p["digest"] == BAD_DIGEST]
        old = [
            [p for p in s["pods"] if p["digest"] != BAD_DIGEST and not p["deleting"]]
            for s in window
        ]
        names = {p["name"] for ps in old for p in ps}
        served = all(any(p["ready"]["ok"] for p in ps) for ps in old)
        restarts = {p["restarts"] for ps in old for p in ps}
        reasons = sorted({p["waiting"] for p in new if p["waiting"]})
        never = bool(new) and not any(p["ready"] and p["ready"]["ok"] for p in new)
        ok_http, text = bad_answers(merges["bad"]["merged"], end)
        out.append(
            verdict(
                "H4.3 bad deploy does no harm",
                None if ok_http is None else ok_http and served and never,
                f"new pod never Ready: {never} {reasons}, old pod always Ready: {served}, {text}",
            )
        )
        smokes = {
            s["smoke"]["uid"]
            for s in window
            if s["smoke"]
            and s["op"]["rev"] == merges["bad"]["sha"]
            and epoch(s["smoke"]["created"]) >= bad["start"]
        }
        # The revert's sync can replace the record within a second, so the log is the main source.
        stops = [t for t in log_times(d, "Terminating in-progress") if t >= bad["start"]]
        stopped = stops[0] if stops else bad["end"]
        if stopped:
            took = stopped - bad["start"]
            again = [t for t in log_times(d, "Retrying operation") if t >= bad["start"]]
            ok = SYNC_TIMEOUT <= took <= SYNC_TIMEOUT + 15 and not again and not smokes
            detail = f"stopped after {took:.0f} s, retries {len(again)}, smoke Jobs {len(smokes)}"
            out.append(verdict("H4.4 sync timeout", ok, detail))
        else:
            out.append(verdict("H4.4 sync timeout", None, "no end in the state or the log"))
        out.append(
            verdict(
                "H4.6 the revert needs no new pod",
                (len(names) == 1 and restarts == {0}) if rev else None,
                f"pods on the good digest: {len(names)}, restarts {sorted(restarts)}",
            )
        )
    if rev and (d / "prediction.csv").is_file():
        row = (d / "prediction.csv").read_text(encoding="utf-8").strip().split(",")
        _, merged, start_from, start_to, done_by = map(float, row)
        ok = start_from - 2 <= rev["start"] <= start_to
        ok = ok and rev["phase"] == "Succeeded" and bool(rev["end"]) and rev["end"] <= done_by
        out.append(
            verdict(
                "H4.5 revert timing",
                ok,
                f"sync started {rev['start'] - merged:.0f} s after the merge, "
                f"predicted {start_from - merged:.0f} to {start_to - merged:.0f}",
            )
        )

    # H4.7: alerts
    alerts = d / "alerts.tsv"
    fired = alerts.read_text(encoding="utf-8").splitlines() if alerts.is_file() else None
    out.append(
        verdict(
            "H4.7 nobody is alerted",
            None if fired is None else not fired,
            f"alerts that started during the run: {fired}",
        )
    )

    # H4.8: self-heal
    partial = [s for s in states if s["op"]["partial"]]
    if partial and rev and rev["end"]:
        op = partial[-1]["op"]
        before = [s for s in states if s["t"] < epoch(op["started"])][-1]
        after = states[-1]
        same_smoke = (before["smoke"] or {}).get("uid") == (after["smoke"] or {}).get("uid")
        same_pod = {p["name"] for p in before["pods"]} == {p["name"] for p in after["pods"]}
        repaired = after["api"]["history_limit"] == 3 and op["phase"] == "Succeeded"
        # The first change of the api Deployment after the revert settled is the drift.
        changes = log_times(d, "Requesting app refresh caused by object update")
        drift = [t for t in changes if rev["end"] + 30 < t <= epoch(op["started"]) + 1]
        took = epoch(op["finished"]) - drift[0] if drift and op["finished"] else math.nan
        fast = None if math.isnan(took) else took <= 10
        out.append(
            verdict(
                "H4.8 self-heal",
                fast and repaired and same_smoke and same_pod,
                f"repaired {took:.0f} s after the drift, no new smoke Job: {same_smoke}, "
                f"same pod: {same_pod}",
            )
        )
    else:
        out.append(verdict("H4.8 self-heal", None, "no partial sync seen"))

    # H4.9: model spend
    first = states[0]["smoke"]["uid"] if states[0]["smoke"] else None
    runs = {s["smoke"]["uid"] for s in states if s["smoke"]} - {first}
    cost = growth(d / "promql-cost.json")
    out.append(
        verdict(
            "H4.9 model spend",
            None if cost is None or not rev else len(runs) == 2 and cost <= 0.002,
            f"smoke Jobs {len(runs)}, cost ${cost if cost is not None else math.nan:.5f}",
        )
    )
    return "\n".join(out)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    print(report(Path(sys.argv[1])))
