"""scripts/load.py (D-035): rate cap, config checks, outage windows, data check. No network:
every HTTP call goes to an httpx.MockTransport."""

import asyncio
import csv
import importlib.util
import io
import itertools
import sys
from pathlib import Path

import httpx
import pytest

_spec = importlib.util.spec_from_file_location(
    "load", Path(__file__).resolve().parents[1] / "load.py"
)
load = importlib.util.module_from_spec(_spec)
sys.modules["load"] = load  # dataclasses look the module up while the class is built
_spec.loader.exec_module(load)

KEY = "fake" * 5  # obviously fake, low entropy: not a secret (same as app/api/tests/test_api.py)
IMAGE_ID = "A" * 22


def fake_api(*, view_status=lambda n: 302, image_state="ready", upload_status=201):
    """MockTransport handler emulating the api; counts calls per kind."""
    calls = {"upload": 0, "view": 0, "status": 0, "keys": set()}
    ids = (f"{n:022d}" for n in itertools.count())

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/upload":
            calls["upload"] += 1
            calls["keys"].add(request.headers.get("x-api-key"))
            status = upload_status(calls["upload"]) if callable(upload_status) else upload_status
            if status != 201:
                return httpx.Response(status)
            return httpx.Response(201, json={"id": next(ids), "url": "https://h/i/x"})
        if path.startswith("/i/"):
            calls["view"] += 1
            return httpx.Response(view_status(calls["view"]), headers={"location": "https://b"})
        if path.startswith("/api/images/"):
            calls["status"] += 1
            return httpx.Response(200, json={"status": image_state})
        if path == "/":
            return httpx.Response(200, text="<html></html>")
        return httpx.Response(404)

    return handler, calls


def run(cfg, handler, key=KEY):
    out = io.StringIO()
    code = asyncio.run(load.amain(cfg, key, out=out, transport=httpx.MockTransport(handler)))
    return code, out.getvalue()


def data_rows(text):
    lines = [ln for ln in text.splitlines() if not ln.startswith("# ")]
    return list(csv.DictReader(lines))


def quick_cfg(**kw):
    base = dict(base_url="https://test", duration=0.3, get_rps=20, upload_interval=0, timeout=1)
    base.update(kw)
    cfg = load.Config(**base)
    cfg.verify_poll = 0.01
    return cfg


# --- rate cap -------------------------------------------------------------------------


def test_limiter_caps_rolling_window():
    lim = load.UploadLimiter(limit=8, window=60)
    assert all(lim.try_acquire(t) for t in range(8))
    assert not lim.try_acquire(30)
    assert lim.try_acquire(60)  # the t=0 slot has left the window
    assert not lim.try_acquire(60.5)


@pytest.mark.parametrize(
    "kw",
    [
        {"upload_interval": 5},  # 12/min > 8
        {"max_uploads_per_minute": 10},  # must stay below the gateway's 10/min
        {"burst": 8},  # seed + 8 > 8
        {"base_url": "gyazo.example"},
        {"target": "other"},
        {"image_px": 7000},  # over the worker's 40 MP cap
    ],
)
def test_validate_rejects(kw):
    cfg = load.Config(base_url="https://h", **{k: v for k, v in kw.items() if k != "base_url"})
    if "base_url" in kw:
        cfg.base_url = kw["base_url"]
    with pytest.raises(ValueError):
        cfg.validate()


def test_validate_accepts_defaults_and_worker_variant():
    load.Config(base_url="https://h").validate()
    load.Config(base_url="https://h", upload_interval=0, burst=7, image_px=6000).validate()
    load.Config(base_url="https://h", target="index", upload_interval=0).validate()


def test_index_target_without_uploads_needs_no_key():
    assert not load.Config(base_url="https://h", target="index", upload_interval=0).needs_key
    assert load.Config(base_url="https://h").needs_key


def test_uploads_over_cap_are_skipped_not_sent():
    handler, calls = fake_api()
    # 0.05 s interval would be 1200/min; the limiter must hold it to 8 (seed included).
    cfg = quick_cfg(upload_interval=0.05, duration=0.5, get_rps=0)
    code, text = run(cfg, handler)
    rows = data_rows(text)
    assert calls["upload"] == 8
    assert any(r["kind"] == "upload_skipped" for r in rows)
    assert code == 0


# --- summary helpers ------------------------------------------------------------------


def row(t, ok, kind="view"):
    return load.Row("ts", t, kind, 0, 302 if ok else 503, "", 1.0, ok)


def test_failure_windows():
    rows = [row(0, True), row(1, False), row(1.5, False), row(2, True), row(3, False)]
    assert load.failure_windows(rows, ("view",)) == [(1, 2, 2), (3, 3, 1)]
    assert load.failure_windows([row(0, True)], ("view",)) == []


def test_percentile():
    assert load.percentile([], 95) is None
    assert load.percentile([5.0], 95) == 5.0
    assert load.percentile([float(v) for v in range(1, 101)], 95) == 95.0


# --- end to end against the mock ------------------------------------------------------


def test_happy_path_csv_and_no_secrets_in_output():
    handler, calls = fake_api()
    code, text = run(quick_cfg(), handler)
    rows = data_rows(text)
    assert code == 0
    assert rows[0]["kind"] == "seed" and rows[0]["ok"] == "1"
    views = [r for r in rows if r["kind"] == "view"]
    assert len(views) >= 5 and all(r["status"] == "302" for r in views)
    assert {r["kind"] for r in rows} >= {"seed", "view", "verify_status", "verify_view"}
    assert "# data check: PASS" in text
    assert calls["keys"] == {KEY}  # the key is sent ...
    assert KEY not in text  # ... but never written out
    assert "0" * 22 not in text  # nor the image ID


def test_outage_window_is_reported_and_data_still_verified():
    handler, _ = fake_api(view_status=lambda n: 503 if 3 <= n <= 6 else 302)
    code, text = run(quick_cfg(duration=0.5), handler)
    assert code == 0  # request errors are the measurement, not a failure
    assert "# failure window:" in text and "failed_requests=4" in text


def test_stuck_job_fails_data_check():
    handler, _ = fake_api(image_state="pending")
    cfg = quick_cfg(verify_timeout=0.05)
    code, text = run(cfg, handler)
    assert code == 1
    assert "final=timeout" in text and "# data check: FAIL" in text


def test_seed_failure_aborts():
    handler, _ = fake_api(upload_status=503)
    code, text = run(quick_cfg(), handler)
    assert code == 2 and "# aborted: seed upload failed" in text


@pytest.mark.parametrize("status", [429, 503])
def test_rejected_upload_is_failed_not_verified(status):
    # Upload 1 is the seed (201); the two burst uploads are answered 429 / 503.
    handler, calls = fake_api(upload_status=lambda n: 201 if n == 1 else status)
    code, text = run(quick_cfg(burst=2, get_rps=0), handler)
    rows = data_rows(text)
    uploads = [r for r in rows if r["kind"] == "upload"]
    assert calls["upload"] == 3
    assert [(r["status"], r["ok"]) for r in uploads] == [(str(status), "0")] * 2
    # Only the seed is in the verified set: one status check, one verify view.
    assert [r["seq"] for r in rows if r["kind"] == "verify_status"] == ["1"]
    assert sum(r["kind"] == "verify_view" for r in rows) == 1
    assert code == 0 and "# data check: PASS" in text


def test_connection_error_recorded_by_class_name_only():
    def handler(request):
        raise httpx.ConnectError("boom with secret detail", request=request)

    code, text = run(quick_cfg(target="index"), handler, key=None)
    rows = data_rows(text)
    assert code == 0
    assert rows and all(r["error"] == "ConnectError" and r["ok"] == "0" for r in rows)
    assert "secret detail" not in text


def test_main_missing_key_is_config_error(monkeypatch, capsys):
    monkeypatch.delenv("OWNER_API_KEY_FILE", raising=False)
    monkeypatch.delenv("OWNER_API_KEY", raising=False)
    assert load.main(["https://h"]) == 2
    assert "OWNER_API_KEY" in capsys.readouterr().err


def test_main_rejects_unsafe_rate_before_reading_key(monkeypatch, capsys):
    monkeypatch.setenv("OWNER_API_KEY", KEY)
    assert load.main(["https://h", "--upload-interval", "1"]) == 2
    captured = capsys.readouterr()
    assert "uploads/min" in captured.err and KEY not in captured.err + captured.out


def test_load_key_file_wins_and_is_stripped(monkeypatch, tmp_path):
    key_file = tmp_path / "owner-api-key"
    key_file.write_text(f"  {KEY}\n", encoding="utf-8")
    monkeypatch.setenv("OWNER_API_KEY_FILE", str(key_file))
    monkeypatch.setenv("OWNER_API_KEY", "env-key-should-lose")
    assert load.load_key() == KEY


def test_load_key_falls_back_to_env(monkeypatch):
    monkeypatch.delenv("OWNER_API_KEY_FILE", raising=False)
    monkeypatch.setenv("OWNER_API_KEY", KEY)
    assert load.load_key() == KEY
