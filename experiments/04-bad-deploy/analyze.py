"""Experiment 4 numbers from the archived data. Standard library only, read-only.

python analyze.py <data dir>                    # timeline, then one line per hypothesis
python analyze.py tripwire <data dir> <phase>   # one line if the abort criterion is met, else none
"""

from __future__ import annotations

import csv
import json
import math
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

PICKUP_MAX, SYNC_TIMEOUT = 310, 420  # seconds, plan.md section 2
BAD_DIGEST = "sha256:" + "0" * 64
PHASES = ("good", "bad", "revert")
PULL_ERRORS = {"ErrImagePull", "ImagePullBackOff"}
NORMAL_START = {"ContainerCreating"}
HYPOTHESES = {
    "H4.1": "good merge deployed",
    "H4.2": "nobody notices the good deploy",
    "H4.3": "bad deploy does no harm",
    "H4.4": "sync stopped by the timeout",
    "H4.5": "revert timing",
    "H4.6": "the revert needs no new pod",
    "H4.7": "nobody is alerted",
    "H4.8": "self-heal",
    "H4.9": "model spend",
}
FAILING_S, BLIND_S = 30, 60  # plan.md section 6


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


def is_http(status: str) -> bool:
    """False for connection errors: load.csv has the exception name, curl writes 000."""
    return status.isdigit() and status != "000"


def judge_http(load: dict[str, int], lookup: dict[str, int]) -> tuple[bool | None, str]:
    """A wrong HTTP answer refutes. Connection errors alone can be our own network: no verdict."""
    text = f"GET / {load}, unknown image {lookup}"
    if not load or not lookup:
        return None, f"too few requests: {text}"
    wrong = (set(load) - {"200"}) | (set(lookup) - {"404"})
    if any(is_http(s) for s in wrong):
        return False, text
    if wrong:
        return None, f"connection errors, check our own network: {text}"
    return True, text


def failing(rows: list[tuple[float, str]], expected: str, now: float) -> list[str]:
    """The answers since the last good one, if that is more than FAILING_S ago."""
    tail: list[tuple[float, str]] = []
    for t, status in sorted(rows, reverse=True):
        if status == expected:
            break
        tail.append((t, status))
    return [s for _, s in tail] if tail and now - tail[-1][0] > FAILING_S else []


def tripwire(d: Path, phase: str, now: float) -> str:
    """The abort criterion: the site fails for over 30 s, or no api pod is Ready."""
    todo = {
        "bad": "merge the revert now",
        "revert": "the revert is merged; if it doesn't recover, see plan.md section 6, emergency",
        "after": "stop and look at the api",
    }.get(phase, "do not merge the bad PR (if it is already merged: merge the revert now)")
    states = read_states(d / "state.jsonl")
    load, lookup = http(d)
    if states and not any(p["ready"]["ok"] and not p["deleting"] for p in states[-1]["pods"]):
        return f"ABORT CRITERION MET: {todo} (no api pod is Ready)"
    answers = failing(load, "200", now) + failing(lookup, "404", now)
    if any(is_http(a) for a in answers):
        return f"ABORT CRITERION MET: {todo} (the site has failed for over {FAILING_S} s)"
    if answers:
        return (
            f"POSSIBLE ABORT: check the network first, no connection for over {FAILING_S} s. "
            f"If the network is fine: {todo}"
        )
    begin = states[0]["t"] if states else now  # nothing written yet is fine at first
    newest = [max((t for t, _ in rows), default=begin) for rows in (load, lookup)]
    newest.append(states[-1]["t"] if states else now)
    if now - min(newest) > BLIND_S:
        return "BLIND: a watcher has written nothing for over a minute, look at the site yourself"
    return ""


def growth(path: Path) -> float | None:
    """Total growth of all counters in a query_range result, across restarts. None without data."""
    try:
        series = json.loads(path.read_text(encoding="utf-8"))["data"]["result"]
    except (OSError, ValueError, KeyError):
        return None
    total, measured = 0.0, False
    for s in series:
        v = [float(x) for _, x in s["values"] if not math.isnan(float(x))]
        measured = measured or len(v) > 1
        total += sum(b - a if b >= a else b for a, b in zip(v, v[1:], strict=False))
    return total if measured else None


def log_times(d: Path, text: str) -> list[float]:
    """When the Argo CD controller logged a message that contains ``text``."""
    path = d / "argocd-controller.log"
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    return [epoch(ln.split('"')[1]) for ln in lines if text in ln and ln.startswith('time="')]


def judge_bad(reasons: set[str], never: bool, served: bool, http_ok: bool | None) -> bool | None:
    """H4.3. Another reason for not starting means another fault than the planned one."""
    if not never or not served or http_ok is False:
        return False
    if reasons - PULL_ERRORS - NORMAL_START:
        return False
    return None if http_ok is None or not reasons & PULL_ERRORS else True


def verdicts(found: dict[str, tuple[bool | None, str]]) -> list[str]:
    """One line per hypothesis, also for those without data."""
    out = []
    for h, name in HYPOTHESES.items():
        ok, detail = found.get(h, (None, "no data"))
        word = "INCONCLUSIVE" if ok is None else "confirmed" if ok else "REFUTED"
        out.append(f"{h} {name}: {word}: {detail}")
    return out


def report(d: Path) -> str:
    states = read_states(d / "state.jsonl")
    merges = read_merges(d / "merges.csv")
    found: dict[str, tuple[bool | None, str]] = {}  # hypothesis -> verdict, details
    if not states:
        return "\n".join(["no state data", *verdicts(found)])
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

    def answers(start: float, end: float) -> tuple[bool | None, str]:
        return judge_http(count(load, start, end), count(lookup, start, end))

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
        found["H4.1"] = ok, f"picked up {wait:.0f} s, sync {took:.0f} s"
        found["H4.2"] = answers(good["start"] - 10, good["end"] + 45)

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
        served = bool(old) and all(any(p["ready"]["ok"] for p in ps) for ps in old)
        restarts = {p["restarts"] for ps in old for p in ps}
        reasons = {p["waiting"] for p in new if p["waiting"]}
        never = not any(p["ready"]["ok"] for p in new)
        http_ok, text = answers(merges["bad"]["merged"], end)
        found["H4.3"] = (
            judge_bad(reasons, never, served, http_ok),
            f"new pod waited in {sorted(reasons)}, never Ready: {never}, "
            f"old pod always Ready: {served}, {text}",
        )
        smokes = {
            s["smoke"]["uid"]
            for s in window
            if s["smoke"]
            and s["op"]["rev"] == merges["bad"]["sha"]
            and epoch(s["smoke"]["created"]) >= bad["start"]
        }
        # Only the log says that the timeout ended it: the revert's sync can replace the record
        # within a second, and a sync that failed by itself would look the same.
        until = rev["start"] + 1 if rev else math.inf
        stops, again = (
            [t for t in log_times(d, text) if bad["start"] <= t <= until]
            for text in ("Terminating in-progress", "Retrying operation")
        )
        if stops:
            took = stops[0] - bad["start"]
            ok = SYNC_TIMEOUT <= took <= SYNC_TIMEOUT + 15
            ok = ok and bad["retries"] == 0 and not again and not smokes
            found["H4.4"] = (
                ok,
                f"stopped after {took:.0f} s, retries {bad['retries']} (log: {len(again)}), "
                f"smoke Jobs {len(smokes)}",
            )
        else:
            found["H4.4"] = None, "no stop line in argocd-controller.log"
        if rev:
            found["H4.6"] = (
                len(names) == 1 and restarts == {0},
                f"pods on the good digest: {len(names)}, restarts {sorted(restarts)}",
            )
    if not (d / "prediction.csv").is_file():
        found["H4.5"] = None, "no prediction: no revert, or the bad sync was not seen"
    elif rev:
        row = (d / "prediction.csv").read_text(encoding="utf-8").strip().split(",")
        _, merged, start_from, start_to, done_by = map(float, row)
        ok = start_from - 2 <= rev["start"] <= start_to
        ok = ok and rev["phase"] == "Succeeded" and bool(rev["end"]) and rev["end"] <= done_by
        found["H4.5"] = (
            ok,
            f"sync started {rev['start'] - merged:.0f} s after the merge, "
            f"predicted {start_from - merged:.0f} to {start_to - merged:.0f}",
        )

    # H4.7: alerts
    alerts = d / "alerts.tsv"
    if bad and alerts.is_file():
        fired = alerts.read_text(encoding="utf-8").splitlines()
        found["H4.7"] = not fired, f"alerts during the run, read once at its end: {fired}"

    # H4.8: self-heal
    partial = [s for s in states if s["op"]["partial"]]
    earlier = [s for s in states if partial and s["t"] < epoch(partial[-1]["op"]["started"])]
    if earlier and rev and rev["end"]:
        op, before = partial[-1]["op"], earlier[-1]
        after = states[-1]
        same_smoke = (before["smoke"] or {}).get("uid") == (after["smoke"] or {}).get("uid")
        same_pod = {p["name"] for p in before["pods"]} == {p["name"] for p in after["pods"]}
        repaired = after["api"]["history_limit"] == 3 and op["phase"] == "Succeeded"
        # The first change of the api Deployment after the revert settled is the drift.
        changes = log_times(d, "Requesting app refresh caused by object update")
        drift = [t for t in changes if rev["end"] + 30 < t <= epoch(op["started"]) + 1]
        took = epoch(op["finished"]) - drift[0] if drift and op["finished"] else math.nan
        ok = repaired and same_smoke and same_pod
        if math.isnan(took):
            text = "time of the drift not in argocd-controller.log"
            ok = None if ok else False
        else:
            text = f"repaired {took:.0f} s after the drift"
            ok = ok and took <= 10
        found["H4.8"] = (
            ok,
            f"{text}, value restored: {repaired}, no new smoke Job: {same_smoke}, "
            f"same pod: {same_pod}",
        )

    # H4.9: model spend
    first = states[0]["smoke"]["uid"] if states[0]["smoke"] else None
    runs = {s["smoke"]["uid"] for s in states if s["smoke"]} - {first}
    cost = growth(d / "promql-cost.json")
    if cost is not None and rev and rev["end"]:
        ok = len(runs) == 2 and cost <= 0.002
        found["H4.9"] = ok, f"smoke Jobs {len(runs)}, cost ${cost:.5f}"
    return "\n".join(out + verdicts(found))


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[0] == "tripwire":
        line = tripwire(Path(argv[1]), argv[2], time.time())
        if line:
            print(line)
        return 0
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    print(report(Path(argv[0])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
