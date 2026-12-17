"""Experiment 4 (experiments/04-bad-deploy): verdicts, tripwire and the guards in run.sh.
No network: the data folder is made up here."""

import importlib.util
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

EXP = Path(__file__).resolve().parents[2] / "experiments" / "04-bad-deploy"
_spec = importlib.util.spec_from_file_location("exp04_analyze", EXP / "analyze.py")
analyze = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(analyze)

T0 = 1_797_500_000
OLD, GOOD, BAD = "sha256:" + "a" * 64, "sha256:" + "b" * 64, analyze.BAD_DIGEST
# Seconds after T0: bad sync starts at 400, is stopped at 825; the revert is merged at 640.
BAD_START, STOP, REVERT, HEAL = 400, 825, 640, 950


def iso(t):
    return datetime.fromtimestamp(T0 + t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def pod(name, digest, created, ready=True, waiting=None):
    return {
        "name": name, "digest": digest, "created": iso(created), "deleting": False,
        "ready": {"ok": ready, "at": iso(created + 5)}, "waiting": waiting, "restarts": 0,
    }  # fmt: skip


def state(t, rev, start, end, phase, pods, smoke, retries=0, partial=False):
    op = {
        "rev": rev, "phase": phase, "started": iso(start), "retries": retries, "message": "",
        "finished": None if end is None else iso(end), "partial": partial,
    }  # fmt: skip
    return {
        "t": T0 + t, "op": op, "pods": pods, "api": {"digest": pods[-1]["digest"],
        "history_limit": 3}, "smoke": {"uid": smoke, "created": iso(start + 5)},
    }  # fmt: skip


def write(d, *, waiting="ImagePullBackOff", retries=0, log=True, prediction=True, bad=True,
          status="200"):  # fmt: skip
    old, good = pod("old", OLD, -900), pod("good", GOOD, 101)
    stuck = pod("stuck", BAD, 401, ready=False, waiting=waiting)
    states = [state(0, "r0", -900, -880, "Succeeded", [old], "s0")]
    states += [state(120, "g", 100, 120, "Succeeded", [good], "s1")]
    merges = [f"good,g,1,{T0 - 100},{T0 + 50}"]
    lines = []
    if bad:
        merges += [f"bad,b,2,{T0 + 200},{T0 + 350}", f"revert,r,3,{T0 + 450},{T0 + REVERT}"]
        # The smoke Job still is the good deploy's.
        blocked = state(0, "b", BAD_START, None, "Running", [good, stuck], "s1", retries)
        blocked["smoke"]["created"] = iso(105)
        states += [blocked | {"t": T0 + t} for t in range(BAD_START, STOP, 5)]
        states += [state(850, "r", STOP + 1, 845, "Succeeded", [good], "s2")]
        states += [state(HEAL + 5, "r", HEAL, HEAL + 1, "Succeeded", [good], "s2", partial=True)]
        lines += [(STOP, "Terminating in-progress operation due to timeout.")]
        lines += [(HEAL, "Requesting app refresh caused by object update")]
    if prediction:
        start = T0 + BAD_START
        (d / "prediction.csv").write_text(
            f"{start},{T0 + REVERT},{start + 420},{start + 435},{start + 495}\n"
        )
    (d / "state.jsonl").write_text("".join(json.dumps(s) + "\n" for s in states))
    (d / "merges.csv").write_text("\n".join(merges) + "\n")
    if log:
        (d / "argocd-controller.log").write_text(
            "".join(f'time="{iso(t)}" level=info msg="{m}"\n' for t, m in lines)
        )
    rows = [
        f"{iso(t)},{t},index,{t},{status if t == 500 else 200},"
        f"{'ConnectError' if t == 500 and not status else ''},1.0,1,"
        for t in range(0, 960, 10)
    ]
    (d / "load.csv").write_text("ts,t,kind,seq,status,error,latency_ms,ok,detail\n"
                                + "\n".join(rows) + "\n")  # fmt: skip
    (d / "lookup.csv").write_text("".join(f"{T0 + t},404\n" for t in range(0, 960, 10)))
    (d / "alerts.tsv").write_text("")
    cost = {"data": {"result": [{"metric": {}, "values": [[T0, "0"], [T0 + 900, "0"]]}]}}
    (d / "promql-cost.json").write_text(json.dumps(cost))


def verdicts(d):
    """{"H4.1": "confirmed", ...}; every hypothesis must be there exactly once."""
    lines = [ln.split(": ") for ln in analyze.report(d).splitlines() if ln.startswith("H4.")]
    out = {ln[0].split()[0]: ln[1] for ln in lines}
    assert list(out) == list(analyze.HYPOTHESES) and len(lines) == len(out)
    return out


def test_expected_run_confirms_everything(tmp_path):
    write(tmp_path)
    assert set(verdicts(tmp_path).values()) == {"confirmed"}


@pytest.mark.parametrize(
    ("changes", "hypothesis", "expected"),
    [
        ({"waiting": "ErrImagePull"}, "H4.3", "confirmed"),
        ({"waiting": None}, "H4.3", "INCONCLUSIVE"),
        ({"waiting": "ContainerCreating"}, "H4.3", "INCONCLUSIVE"),
        ({"waiting": "Unschedulable"}, "H4.3", "REFUTED"),
        ({"waiting": "InvalidImageName"}, "H4.3", "REFUTED"),
        ({"waiting": "CrashLoopBackOff"}, "H4.3", "REFUTED"),
        ({"status": "503"}, "H4.3", "REFUTED"),
        ({"status": ""}, "H4.3", "INCONCLUSIVE"),  # connection error on our side
        ({"retries": 1}, "H4.4", "REFUTED"),
        ({"log": False}, "H4.4", "INCONCLUSIVE"),
        ({"log": False}, "H4.8", "INCONCLUSIVE"),
        ({"prediction": False}, "H4.5", "INCONCLUSIVE"),
    ],
)
def test_one_deviation(tmp_path, changes, hypothesis, expected):
    write(tmp_path, **changes)
    assert verdicts(tmp_path)[hypothesis] == expected


def test_no_bad_phase(tmp_path):
    write(tmp_path, bad=False, prediction=False)
    result = verdicts(tmp_path)
    assert result.pop("H4.1") == result.pop("H4.2") == "confirmed"
    assert set(result.values()) == {"INCONCLUSIVE"}


def test_no_data_at_all(tmp_path):
    assert set(verdicts(tmp_path).values()) == {"INCONCLUSIVE"}


def trip(d, *, load, ready=True, phase="bad", now=100):
    """``load``: the answer to GET / every 10 s, the last one at ``now``."""
    s = state(now, "b", 0, None, "Running", [pod("good", GOOD, 0, ready=ready)], "s")
    (d / "state.jsonl").write_text(json.dumps(s) + "\n")
    first = now - 10 * (len(load) - 1)
    rows = [f"{iso(first + 10 * i)},0,index,{i},{a if a.isdigit() else ''},"
            f"{'' if a.isdigit() else a},1.0,1," for i, a in enumerate(load)]  # fmt: skip
    (d / "load.csv").write_text("ts,t,kind,seq,status,error,latency_ms,ok,detail\n"
                                + "\n".join(rows) + "\n")  # fmt: skip
    (d / "lookup.csv").write_text(f"{T0 + now},404\n")
    return analyze.tripwire(d, phase, T0 + now + 1)


def test_tripwire(tmp_path):
    met = "ABORT CRITERION MET: merge the revert now"
    assert trip(tmp_path, load=["200", "200"]) == ""
    assert trip(tmp_path, load=["200", "503", "503", "503"]) == ""  # 21 s
    assert trip(tmp_path, load=["200", *["503"] * 4]).startswith(met)  # 31 s
    assert trip(tmp_path, load=[*["503"] * 4, "200"]) == ""  # recovered
    assert trip(tmp_path, load=["200"], ready=False).startswith(met)
    assert "do not merge the bad PR" in trip(tmp_path, load=["503"] * 5, phase="ready2")
    local = trip(tmp_path, load=["200", *["ConnectError"] * 4])
    assert "check the network first" in local and "CRITERION MET" not in local
    assert trip(tmp_path, load=["200"]) == ""
    assert analyze.tripwire(tmp_path, "bad", T0 + 200).startswith("BLIND")  # nothing new since 100


BASH = shutil.which("bash")
if BASH and "system32" in BASH.lower():  # WSL's launcher, not a shell with our tools
    BASH = None
# In CI a missing tool must fail, not skip.
needs_bash = pytest.mark.skipif(
    not os.environ.get("CI") and not (BASH and shutil.which("jq")), reason="needs bash and jq"
)


def bash(tmp_path, script):
    return subprocess.run(  # noqa: S603 - our own script
        [
            BASH,
            "-c",
            f'source "{(EXP / "run.sh").as_posix()}"; D="{tmp_path.as_posix()}"\n{script}',
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )


@needs_bash
def test_no_prediction_if_the_bad_sync_was_not_seen(tmp_path):
    r = bash(tmp_path, f"predict_revert 0 {T0}")
    assert r.returncode == 0 and "no prediction: bad sync not seen" in r.stdout
    assert not (tmp_path / "prediction.csv").exists()
    # S+300 and S+301: the edge between the first two windows of H4.5
    for merged, width in ((300, 15), (301, 310), (421, 310)):
        assert bash(tmp_path, f"predict_revert {T0} {T0 + merged}").returncode == 0
        row = [int(x) for x in (tmp_path / "prediction.csv").read_text().split(",")]
        assert row[3] - row[2] == width


@needs_bash
@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        ("time_left() { echo 3599; }", "min to the nightly stop"),
        ('time_left() { echo 9999; }; touch "$D/tripped"', "abort criterion"),
        ("time_left() { echo 9999; }", ""),
    ],
)
def test_reasons_not_to_merge_the_bad_pr(tmp_path, setup, reason):
    r = bash(tmp_path, f"{setup}\nwhy_not")
    assert r.returncode == 0
    assert reason in r.stdout if reason else r.stdout == ""


@needs_bash
def test_watchers_stop_at_the_deadline(tmp_path):
    script = "snapshot() { echo '{}'; }; curl() { :; }; START=$(($(date +%s) - MAX_RUN))"
    r = bash(tmp_path, f"{script}\nwatch_state; watch_lookup; watch_abort; echo stopped")
    assert r.stdout.strip() == "stopped", r.stderr


@pytest.mark.parametrize(
    "series", [[], [{"metric": {}, "values": []}], [{"metric": {}, "values": [[T0, "0"]]}]]
)
def test_missing_cost_data_is_not_a_confirmed_cost(tmp_path, series):
    write(tmp_path)
    (tmp_path / "promql-cost.json").write_text(json.dumps({"data": {"result": series}}))
    assert verdicts(tmp_path)["H4.9"] == "INCONCLUSIVE"
