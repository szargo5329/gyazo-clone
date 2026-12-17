"""Experiment 5 (experiments/05-model-down): probe, self-expiring fault, analysis, patches.
No network: HTTP goes to an httpx.MockTransport, and the worker is a stub script."""

import asyncio
import importlib.util
import io
import itertools
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

EXP = Path(__file__).resolve().parents[2] / "experiments" / "05-model-down"
KEY = "fake" * 5  # obviously fake, low entropy: not a secret


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


probe = _load("exp05_probe", EXP / "manifests" / "probe.py")
analyze = _load("exp05_analyze", EXP / "analyze.py")


# --- probe ---


def args(*extra):
    base = ["https://h", "--phase=fault", "--run=5-x", "--bursts=2", "--burst=2"]
    return probe.parse_args([*base, "--period=60", "--poll=0.001", *extra])


def fake_api(final="failed", upload_status=201):
    """An api whose images go pending -> thumbnail ready -> final overview status."""
    ids = (f"{n:022d}" for n in itertools.count())
    polls, uploads = {}, []

    def handler(request):
        path = request.url.path
        if path == "/upload":
            uploads.append(request)
            if upload_status != 201:
                return httpx.Response(upload_status)
            return httpx.Response(201, json={"id": next(ids)})
        if path.startswith("/api/images/"):
            n = polls[path] = polls.get(path, 0) + 1
            if n == 1:
                return httpx.Response(200, json={"status": "pending", "overview_status": None})
            return httpx.Response(
                200, json={"status": "ready", "overview_status": "pending" if n == 2 else final}
            )
        return httpx.Response(302 if path.startswith("/i/") else 200)

    return handler, uploads


def run_probe(a, handler, monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(probe.asyncio, "sleep", lambda s: real_sleep(min(s, 0.001)))
    out = io.StringIO()
    code = asyncio.run(probe.amain(a, KEY, out=out, transport=httpx.MockTransport(handler)))
    return code, out.getvalue()


def test_probe_records_both_times_and_hides_ids_and_key(monkeypatch, tmp_path):
    handler, uploads = fake_api()
    code, text = run_probe(args(), handler, monkeypatch)
    assert code == 0
    assert len(uploads) == 4 and all(r.headers["x-api-key"] == KEY for r in uploads)
    assert KEY not in text and "0" * 18 not in text  # the fake IDs are 22 digits
    assert text.splitlines()[-1].startswith("# done phase=fault sent=4 planned=4 failed_uploads=0")
    csv = tmp_path / "fault.csv"
    csv.write_text(text, encoding="utf-8")
    rows, finished = analyze.read_phase(csv)
    s = analyze.summarize(rows)
    assert finished and s["uploads_201"] == s["thumb_ready"] == s["page_200"] == s["image_302"] == 4
    assert s["overview"] == {"failed": 4}
    ups = [r for r in rows if r["kind"] == "upload"]
    assert all(0 <= float(r["thumb_s"]) <= float(r["overview_s"]) for r in ups)


def test_probe_stops_after_four_failed_uploads(monkeypatch):
    handler, uploads = fake_api(upload_status=500)
    code, text = run_probe(args("--bursts=5"), handler, monkeypatch)
    assert code == 3 and "stopped_early=1" in text
    assert 4 <= len(uploads) < 10


def test_images_are_unique_per_run_phase_and_number():
    # A repeated image would be an overview cache hit and never reach the broken endpoint.
    keys = [("r1", "baseline", 1), ("r1", "baseline", 2), ("r1", "fault", 1), ("r2", "fault", 1)]
    assert len({probe.make_image(*k) for k in keys}) == len(keys)


@pytest.mark.parametrize(
    ("extra", "ok"),
    [
        (["--bursts=6", "--burst=4", "--period=40"], True),  # what run.sh uses: 8 in 60 s
        (["--bursts=6", "--burst=4", "--period=30"], False),  # 12 in 60 s
        (["--bursts=1", "--burst=9"], False),
        (["--bursts=0"], False),  # the template's own arguments
        (["--phase=../x"], False),
    ],
)
def test_probe_config_stays_under_the_upload_limit(extra, ok):
    if ok:
        probe.check_config(args(*extra))
    else:
        with pytest.raises(ValueError):
            probe.check_config(args(*extra))


# --- fault.sh: the part that has to work when nobody is watching ---

SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(
    not (SH and shutil.which("timeout")), reason="needs sh and GNU timeout"
)


def start_fault(tmp_path, until):
    stub = tmp_path / "python"
    stub.write_text('#!/bin/sh\necho "endpoint=$AZURE_OPENAI_ENDPOINT args=$*"\nsleep "$STUB"\n')
    stub.chmod(0o755)
    script = (EXP / "fault.sh").read_text(encoding="utf-8").replace("__FAULT_UNTIL__", str(until))
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "AZURE_OPENAI_ENDPOINT": "https://real.example/",
        "STUB": "20" if until > time.time() and until < time.time() + 600 else "0",
    }
    start = time.monotonic()
    r = subprocess.run(  # noqa: S603
        [SH, "-c", script], env=env, capture_output=True, text=True, timeout=30, check=False
    )
    return r, time.monotonic() - start


@needs_sh
def test_fault_overrides_the_endpoint_and_stops_the_worker_at_the_deadline(tmp_path):
    r, took = start_fault(tmp_path, int(time.time()) + 4)
    assert "endpoint=https://model-down.invalid/ args=-m gyazo_worker.worker" in r.stdout
    assert "model endpoint overridden" in r.stdout
    assert r.returncode == 124  # timeout's "I stopped it": the kubelet then restarts it
    assert took < 15


@needs_sh
@pytest.mark.parametrize("offset", [-5, 3600])  # expired, or a wrong clock
def test_fault_starts_the_worker_normally_outside_its_window(tmp_path, offset):
    r, _ = start_fault(tmp_path, int(time.time()) + offset)
    assert "fault expired" in r.stdout
    assert "endpoint=https://real.example/ args=-m gyazo_worker.worker" in r.stdout
    assert r.returncode == 0


# --- run.sh: fault, undo and abort, against a stub kubectl ---

BASH = shutil.which("bash")
if BASH and "system32" in BASH.lower():  # WSL's launcher, not a shell with our tools
    BASH = None
# In CI a missing tool must fail, not skip: these are the tests of the undo.
needs_bash = pytest.mark.skipif(
    not os.environ.get("CI") and not (BASH and shutil.which("jq") and shutil.which("timeout")),
    reason="needs bash, jq and GNU timeout",
)

# Keeps the worker's state in files and logs every call. $MODES switches on failures.
STUB_KUBECTL = r"""#!/usr/bin/env bash
args="$*"
printf '%s\n' "$(tr '\n' ' ' <<<"$args")" >>"$T/calls.log"
on() { [[ " $MODES " == *" $1 "* ]]; }
csv() { # phase count overview
  echo "kind,phase,seq,epoch,http_status,error,latency_ms,thumb_s,image_status,\
overview_s,overview_status,page_status,view_status"
  for i in $(seq "$2"); do echo "upload,$1,$i,1000,201,,50,2.0,ready,3.0,$3,200,302"; done
  echo "# done phase=$1 stopped_early=0"
}
case "$args" in
  *'"command":null'*)
    n=$(($(cat "$T/undos" 2>/dev/null || echo 0) + 1)); echo $n >"$T/undos"
    if on first-undo-fails && [ $n = 1 ]; then exit 1; fi
    echo null >"$T/command" ;;
  *" patch deploy worker "*)
    echo '["sh"]' >"$T/command"
    if on term-after-patch; then kill -TERM "$RUN_PID"; fi
    if on patch-answer-lost; then exit 1; fi ;;
  *" get deploy worker -o json")
    echo '{"metadata":{"generation":1},
      "spec":{"replicas":1,"template":{"spec":{"containers":[
        {"command":'"$(cat "$T/command")"'}]}}},
      "status":{"observedGeneration":1,"replicas":1,"updatedReplicas":1,"availableReplicas":1}}' ;;
  *" get pods "*)
    echo '{"items":[{"metadata":{"name":"w1"},"status":{"containerStatuses":[{}],
      "conditions":[{"type":"Ready","status":"True"}]}}]}' ;;
  *" get rs "*)
    if [ "$(cat "$T/command")" = null ]; then rs=worker-a; else rs=worker-b; fi
    echo '{"items":[{"metadata":{"name":"'$rs'"},"spec":{"replicas":1}}]}' ;;
  *" get cronjob model-probe -o json")
    echo '{"spec":{"jobTemplate":{"metadata":{"labels":{}},
      "spec":{"template":{"spec":{"containers":[{}]}}}}}}' ;;
  *" get job "*) echo '{"status":{"conditions":[{"type":"Complete","status":"True"}]}}' ;;
  *" create -f -") cat >/dev/null ;;
  *" logs job/model-probe-baseline") csv baseline 24 ready ;;
  *" logs job/model-probe-fault") touch "$T/expired"; csv fault 24 failed ;;
  *" logs job/model-probe-recovery") csv recovery 8 ready ;;
  *" logs w1")
    if [ -e "$T/expired" ]; then echo "exp5: fault expired, starting normally"
    else echo "exp5: model endpoint overridden for 500s"; fi ;;
esac
"""

# az is stubbed too, so a test can never reach the real Azure account.
STUB_AZ = """#!/usr/bin/env bash
if [ "$1" = rest ]; then echo '{"data":{"result":[]}}'; else echo http://stub.invalid; fi
"""

HARNESS = """
source "$RUN_SH"
preflight() { :; }
git() { :; }
D=$T/data POLL=0.1 UNDO_PAUSE=0 WATCH_PAUSE=1 SCRAPE_GAP=0 UPLOAD_GAP=0 OWNER_APPROVAL=test
export RUN_PID=$$
"""


def bash(tmp_path, script, modes=""):
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    for name, body in (("kubectl", STUB_KUBECTL), ("az", STUB_AZ)):
        (stubs / name).write_text(body, encoding="utf-8", newline="\n")
        (stubs / name).chmod(0o755)
    (tmp_path / "command").write_text("null")
    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "T": tmp_path.as_posix(),
        "MODES": modes,
        "RUN_SH": (EXP / "run.sh").as_posix(),
    }
    return subprocess.run(  # noqa: S603
        [BASH, "-c", HARNESS + script],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )


def changes(tmp_path):
    """The calls that change the cluster, shortened, in order."""
    out = []
    for line in (tmp_path / "calls.log").read_text(encoding="utf-8").splitlines():
        verb = line.split("--request-timeout=30s ", 1)[-1]
        if '"command":null' in verb:
            out.append("undo")
        elif verb.startswith("patch "):
            out.append("fault")
        elif verb.startswith(("apply ", "create ", "delete ")):
            out.append(" ".join(verb.split()[:2]))
    return out


CLEAN_UP = ["delete job", "delete -k"]


@needs_bash
def test_normal_run_changes_only_what_the_plan_lists(tmp_path):
    r = bash(tmp_path, "run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert changes(tmp_path) == [
        *("apply -k", "create -f", "fault", "create -f", "create -f", "undo"),
        *CLEAN_UP,
    ]
    epochs = analyze.read_epochs(tmp_path / "data" / "epochs.csv")
    assert epochs["fault_active"] <= epochs["fault_probe_end"] <= epochs["fault_until"]
    assert epochs["undo_started"] >= epochs["fault_probe_end"]


@needs_bash
@pytest.mark.parametrize(
    ("modes", "code", "undos"),
    [
        ("term-after-patch", 130, 1),
        ("patch-answer-lost", 1, 1),  # applied on the server, error on the client
        ("term-after-patch first-undo-fails", 130, 2),
    ],
)
def test_an_interrupted_fault_is_undone(tmp_path, modes, code, undos):
    r = bash(tmp_path, "run", modes)
    assert r.returncode == code, r.stdout + r.stderr
    assert changes(tmp_path) == ["apply -k", "create -f", "fault", *["undo"] * undos, *CLEAN_UP]
    assert (tmp_path / "command").read_text().strip() == "null"


@needs_bash
def test_fault_patch_is_valid_json_with_the_time_filled_in(tmp_path):
    source = (EXP / "fault.sh").read_text(encoding="utf-8")
    assert source.count("__FAULT_UNTIL__") == 1
    r = bash(tmp_path, "fault_patch 1797480000")
    assert r.returncode == 0, r.stderr
    (container,) = json.loads(r.stdout)["spec"]["template"]["spec"]["containers"]
    assert container.keys() == {"name", "command"} and container["name"] == "worker"
    shell, flag, script = container["command"]
    assert (shell, flag) == ("sh", "-c")
    assert "\r" not in script
    assert script == source.replace("__FAULT_UNTIL__", "1797480000")


def deployment(**status):
    good = {"observedGeneration": 2, "replicas": 1, "updatedReplicas": 1, "availableReplicas": 1}
    return {"metadata": {"generation": 2}, "spec": {"replicas": 1}, "status": {**good, **status}}


def pod(ready="True", deleting=None):
    return {
        "metadata": {"name": "w", "deletionTimestamp": deleting},
        "status": {"conditions": [{"type": "Ready", "status": ready}]},
    }


@needs_bash
def test_worker_settled(tmp_path):
    cases = [
        (deployment(), [pod()], "yes"),
        (deployment(), [pod(), pod(deleting="2026-12-17T00:00:00Z")], "no"),
        (deployment(), [pod(deleting="2026-12-17T00:00:00Z")], "no"),
        (deployment(observedGeneration=1), [pod()], "no"),  # the patch isn't seen yet
        (deployment(updatedReplicas=0), [pod()], "no"),
        (deployment(), [pod(ready="False")], "no"),
        (deployment(), [], "no"),
    ]
    for n, (deploy, pods, _) in enumerate(cases):
        (tmp_path / f"deploy{n}").write_text(json.dumps(deploy))
        (tmp_path / f"pods{n}").write_text(json.dumps({"items": pods}))
    r = bash(
        tmp_path,
        f"""k() {{ cat "$T/$2$n"; }}
        for n in $(seq 0 {len(cases) - 1}); do
          if worker_settled; then echo yes; else echo no; fi
        done""",
    )
    assert r.stdout.split() == [want for _, _, want in cases], r.stderr


@needs_bash
def test_job_ended(tmp_path):
    def job(*types, status="True"):
        return {"status": {"conditions": [{"type": t, "status": status} for t in types]}}

    cases = [
        ({"status": {}}, "no"),
        (job("SuccessCriteriaMet"), "no"),  # pods may still be finishing
        (job("SuccessCriteriaMet", "Complete"), "yes"),
        (job("FailureTarget"), "no"),
        (job("FailureTarget", "Failed"), "yes"),
        (job("Complete", status="False"), "no"),
    ]
    for n, (data, _) in enumerate(cases):
        (tmp_path / f"job{n}").write_text(json.dumps(data))
    r = bash(
        tmp_path,
        f"""k() {{ cat "$T/job$n"; }}
        for n in $(seq 0 {len(cases) - 1}); do
          if job_ended x; then echo yes; else echo no; fi
        done""",
    )
    assert r.stdout.split() == [want for _, want in cases], r.stderr


# --- analysis ---


def phase(thumbs, missing=0):
    rows = [
        {
            "kind": "upload",
            "http_status": "201",
            "thumb_s": str(t),
            "overview_s": str(t + 1),
            "overview_status": "failed",
            "page_status": "200",
            "view_status": "302",
        }
        for t in thumbs
    ]
    rows += [{**rows[0], "thumb_s": "", "overview_s": ""} for _ in range(missing)]
    return analyze.summarize(rows)


def test_decision_rule():
    base = phase([2.0, 4.0, 6.0, 8.0])
    assert base["thumb_p50"] == 4.0 and base["thumb_p95"] == 8.0
    assert analyze.slower(base, phase([2.0, 4.0, 6.0, 11.0]))[0] == "NOT CROSSED"  # exactly +3 s
    assert analyze.slower(base, phase([2.0, 4.0, 6.0, 11.1]))[0] == "CROSSED"
    assert analyze.slower(base, phase([1.0], missing=1))[0] == "CROSSED"
    assert analyze.slower(analyze.summarize([]), phase([1.0]))[0] == "INCONCLUSIVE"


def test_gate_fails_on_an_unfinished_probe(tmp_path):
    header = ",".join(probe.FIELDS)
    row = "upload,baseline,1,1.0,201,,50,2.0,ready,4.0,ready,200,302"
    done = "# done phase=baseline sent=1 planned=1 failed_uploads=0 stopped_early=0 at=x"
    p = tmp_path / "baseline.csv"
    gate = ["gate", str(p), "--expect", "ready", "--min", "1"]
    p.write_text(f"{header}\n{row}\n{done}\n", encoding="utf-8")
    assert analyze.main(gate) == 0
    p.write_text(f"{header}\n{row}\n", encoding="utf-8")
    assert analyze.main(gate) == 1


def test_report_gives_no_verdict_on_an_interrupted_phase(tmp_path):
    header = ",".join(probe.FIELDS)
    row = "upload,x,1,1.0,201,,50,2.0,ready,4.0,ready,200,302"
    done = "# done phase=x stopped_early=0"
    (tmp_path / "baseline.csv").write_text(f"{header}\n{row}\n{done}\n", encoding="utf-8")
    fault = tmp_path / "fault.csv"
    fault.write_text(f"{header}\n{row}\n{done}\n", encoding="utf-8")
    assert "got slower: NOT CROSSED" in analyze.report(tmp_path)
    fault.write_text(f"{header}\n{row}\n", encoding="utf-8")
    assert "got slower: INCONCLUSIVE" in analyze.report(tmp_path)


def test_report_reads_prometheus_files(tmp_path):
    def save(name, *values, **labels):
        result = [{"metric": labels, "values": [[i, v] for i, v in enumerate(values)]}]
        (tmp_path / f"promql-{name}.json").write_text(json.dumps({"data": {"result": result}}))

    save("max-dequeue", "NaN", "0", "1")
    save("tokens", "100", "150", "0", "30", pod="worker-a", kind="in")  # restart after 150
    (tmp_path / "promql-cost.json").write_text("")  # a failed capture leaves an empty file
    text = analyze.report(tmp_path)
    assert "max max-dequeue: 1.0" in text
    assert "kind=in pod=worker-a: 80" in text


# H5.5: the fault is active from 100 to 400.


def fault_window(tmp_path, tokens, failed, cost=None, undo=None):
    def save(name, data):
        result = [{"metric": labels, "values": values} for labels, values in data]
        (tmp_path / f"promql-{name}.json").write_text(json.dumps({"data": {"result": result}}))

    epochs = "fault_active,100\nfault_until,400\nfault_probe_end,300\n"
    if undo:
        epochs += f"undo_started,{undo}\n"
    (tmp_path / "epochs.csv").write_text(epochs)
    save("tokens", tokens)
    save("cost", cost or [({"pod": "b"}, [[130, "0"], [390, "0"]])])
    save("overviews", [({"pod": "b", "result": "failed"}, failed)])
    return analyze.fault_cost(tmp_path, 24)[0]


FAILED = [[130, "0"], [160, "8"], [310, "24"], [390, "24"], [430, "0"]]


def test_tokens_outside_the_fault_do_not_count(tmp_path):
    tokens = [
        ({"pod": "a", "kind": "in"}, [[40, "9000"], [70, "21000"], [100, "21000"]]),  # baseline
        # The faulted pod appears after the window opens and restarts when the fault ends.
        ({"pod": "b", "kind": "in"}, [[130, "0"], [390, "0"], [430, "0"], [460, "900"]]),
    ]
    assert "CONFIRMED: tokens 0, cost $0, failed overviews 24" in fault_window(
        tmp_path, tokens, FAILED
    )


def test_tokens_inside_the_fault_refute_it(tmp_path):
    # First seen inside the window: a counter that didn't exist yet started at 0, so all 70 count.
    assert "REFUTED: tokens 70" in fault_window(tmp_path, [({}, [[130, "70"]])], FAILED)
    # 50 before a restart inside the window, 20 after it.
    reset = [({}, [[90, "100"], [130, "150"], [160, "20"]])]
    assert "REFUTED: tokens 70" in fault_window(tmp_path, reset, FAILED)


def test_no_tokens_is_no_proof_without_the_failed_overviews(tmp_path):
    none = [({}, [[130, "0"], [390, "0"]])]
    few = [[130, "0"], [390, "20"]]
    assert "INCONCLUSIVE" in fault_window(tmp_path, none, few)
    assert "no tokens samples" in fault_window(tmp_path, [], FAILED)
    # An early undo ends the window: what the healthy worker spends later doesn't count.
    late = [({}, [[130, "0"], [340, "0"], [370, "500"]])]
    assert "CONFIRMED" in fault_window(tmp_path, late, FAILED, undo=350)
    (tmp_path / "promql-tokens.json").write_text("")
    assert "INCONCLUSIVE" in analyze.fault_cost(tmp_path, 24)[0]
    (tmp_path / "epochs.csv").write_text("fault_active,100\n")
    assert "did not finish" in analyze.fault_cost(tmp_path, 24)[0]
