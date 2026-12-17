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
