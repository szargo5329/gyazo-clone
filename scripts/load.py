"""Open-loop load generator for failure experiments (experiments/01-kill-pod, D-035).

    OWNER_API_KEY_FILE=<path> python scripts/load.py https://<host> [options] > run.csv
    python scripts/load.py https://<host> --target index --upload-interval 0 > run.csv

Sends requests on a fixed schedule (open loop: a slow or failed request never delays the
next one, so an outage shows up as failed rows instead of silently fewer rows) and writes
one CSV row per request to stdout. Summary lines at the end start with "# ".

Targets:
- ``view`` (default): uploads one seed image, then GETs ``/i/<seed id>`` (expects 302,
  redirects are not followed, so blob storage is not part of the measurement). Needs the
  owner key.
- ``index``: GETs ``/`` (the web UI served by the api, expects 200). Needs no key, so it
  can run from outside the cluster; combine with ``--upload-interval 0 --burst 0``.

Uploads (``--upload-interval``, ``--burst``) use the owner key from OWNER_API_KEY_FILE (read
and stripped; wins) or OWNER_API_KEY, as in scripts/smoke.py. After the load phase every
upload that got 201 is verified: its status must reach ``ready`` and ``/i/<id>`` must
return 302. That is the "no data loss" check.

Safety:
- The key is only ever put in the X-API-Key header. It is never printed, and errors are
  reported by exception class name only.
- Image IDs are never printed (``/i/<id>`` is a public capability URL); rows carry the
  upload's sequence number instead.
- Uploads are capped client-side at ``--max-uploads-per-minute`` (default 8, at most 9)
  in any rolling 60 s, below the gateway's 10/min per client IP (D-028). An upload over
  the cap is skipped and recorded as ``upload_skipped``, never sent.

Exit code: 0 if every 201 upload verified, 1 if any did not (data loss or stuck job), 2 for
a config error or a failed seed upload. Request errors during the load phase do not change
the exit code: they are the measurement.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import math
import os
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

GATEWAY_UPLOAD_LIMIT_PER_MIN = 10  # deploy/edge/policies.yaml, per client IP
CSV_FIELDS = ("ts", "t", "kind", "seq", "status", "error", "latency_ms", "ok", "detail")
SUMMARY_KINDS = (
    "seed",
    "view",
    "index",
    "upload",
    "upload_skipped",
    "verify_status",
    "verify_view",
)
EXPECTED = {"seed": 201, "upload": 201, "view": 302, "index": 200, "verify_view": 302}


def load_key() -> str:
    """OWNER_API_KEY_FILE (read and stripped) if set, else OWNER_API_KEY (as smoke.py)."""
    key_file = os.environ.get("OWNER_API_KEY_FILE")
    if key_file:
        return Path(key_file).read_text(encoding="utf-8").strip()
    return os.environ["OWNER_API_KEY"]


@dataclass
class Config:
    base_url: str
    duration: float = 480.0
    get_rps: float = 2.0
    target: str = "view"
    upload_interval: float = 10.0
    burst: int = 0
    image_px: int = 64
    timeout: float = 5.0
    verify_timeout: float = 180.0
    verify_poll: float = 2.0
    max_uploads_per_minute: int = 8

    @property
    def needs_key(self) -> bool:
        return self.target == "view" or self.upload_interval > 0 or self.burst > 0

    def validate(self) -> None:
        """Raise ValueError for settings that could break the gateway limit or make no sense."""
        if not self.base_url.startswith(("http://", "https://")):
            raise ValueError("base URL must start with http:// or https://")
        if self.target not in ("view", "index"):
            raise ValueError("target must be view or index")
        if self.duration <= 0 or self.get_rps < 0 or self.timeout <= 0:
            raise ValueError("duration and timeout must be > 0, get-rps >= 0")
        if not 1 <= self.max_uploads_per_minute < GATEWAY_UPLOAD_LIMIT_PER_MIN:
            raise ValueError(
                f"max-uploads-per-minute must be 1..{GATEWAY_UPLOAD_LIMIT_PER_MIN - 1}"
            )
        if self.upload_interval < 0 or self.burst < 0:
            raise ValueError("upload-interval and burst must be >= 0")
        if self.upload_interval and 60 / self.upload_interval > self.max_uploads_per_minute:
            raise ValueError(
                f"upload-interval {self.upload_interval}s exceeds "
                f"{self.max_uploads_per_minute} uploads/min"
            )
        seed = 1 if self.target == "view" else 0
        if seed + self.burst > self.max_uploads_per_minute:
            raise ValueError("seed + burst exceeds max-uploads-per-minute")
        if not 1 <= self.image_px <= 6000:
            raise ValueError("image-px must be 1..6000 (worker cap is 40 MP, D-020)")


class UploadLimiter:
    """Allows at most ``limit`` acquisitions in any rolling ``window`` seconds."""

    def __init__(self, limit: int, window: float = 60.0) -> None:
        self.limit = limit
        self.window = window
        self._times: deque[float] = deque()

    def try_acquire(self, now: float) -> bool:
        while self._times and now - self._times[0] >= self.window:
            self._times.popleft()
        if len(self._times) >= self.limit:
            return False
        self._times.append(now)
        return True


def make_png(seq: int, px: int) -> bytes:
    """A solid PNG whose colour depends on seq, so every upload is a distinct blob."""
    from PIL import Image  # only needed when uploading

    colour = ((seq * 53) % 256, (seq * 97) % 256, (seq * 151) % 256)
    buf = io.BytesIO()
    Image.new("RGB", (px, px), colour).save(buf, format="PNG")
    return buf.getvalue()


@dataclass
class Row:
    ts: str
    t: float
    kind: str
    seq: int
    status: int | None
    error: str
    latency_ms: float
    ok: bool
    detail: str = ""

    def as_csv(self) -> list[str]:
        return [
            self.ts,
            f"{self.t:.3f}",
            self.kind,
            str(self.seq),
            "" if self.status is None else str(self.status),
            self.error,
            f"{self.latency_ms:.1f}",
            "1" if self.ok else "0",
            self.detail,
        ]


@dataclass
class Uploaded:
    seq: int
    image_id: str  # kept in memory only, never written out
    t: float


@dataclass
class Runner:
    cfg: Config
    client: httpx.AsyncClient
    key: str | None
    emit: Callable[[Row], None]
    rows: list[Row] = field(default_factory=list)
    uploads: list[Uploaded] = field(default_factory=list)
    _t0: float = 0.0
    _upload_seq: int = 0

    def __post_init__(self) -> None:
        self._t0 = time.monotonic()
        self._limiter = UploadLimiter(self.cfg.max_uploads_per_minute)

    def now(self) -> float:
        return time.monotonic() - self._t0

    def _record(self, row: Row) -> None:
        self.rows.append(row)
        self.emit(row)

    async def _request(
        self, kind: str, seq: int, method: str, path: str, **kw: object
    ) -> httpx.Response | None:
        start_t = self.now()
        ts = datetime.now(UTC).isoformat(timespec="milliseconds")
        resp: httpx.Response | None = None
        error = ""
        try:
            resp = await self.client.request(method, path, **kw)  # type: ignore[arg-type]
        except httpx.HTTPError as e:
            error = type(e).__name__  # never str(e): keep request details out of the log
        latency = (self.now() - start_t) * 1000
        status = resp.status_code if resp is not None else None
        ok = status == EXPECTED.get(kind)
        self._record(Row(ts, start_t, kind, seq, status, error, latency, ok))
        return resp

    async def upload(self, kind: str = "upload") -> str | None:
        """POST /upload; returns the image ID on 201. Skips (records) over the client cap."""
        self._upload_seq += 1
        seq = self._upload_seq
        if not self._limiter.try_acquire(self.now()):
            ts = datetime.now(UTC).isoformat(timespec="milliseconds")
            self._record(Row(ts, self.now(), "upload_skipped", seq, None, "", 0.0, True))
            return None
        if self.key is None:
            raise RuntimeError("uploads need the owner key")
        t = self.now()
        resp = await self._request(
            kind,
            seq,
            "POST",
            "/upload",
            files={"file": (f"load-{seq}.png", make_png(seq, self.cfg.image_px))},
            headers={"X-API-Key": self.key},
        )
        if resp is None or resp.status_code != 201:
            return None
        try:
            image_id = str(resp.json()["id"])
        except (ValueError, KeyError, TypeError):
            return None
        self.uploads.append(Uploaded(seq, image_id, t))
        return image_id

    async def run(self) -> None:
        """Seed (view target), burst, then the open-loop schedule, then verification."""
        get_path = "/"
        if self.cfg.target == "view":
            seed_id = await self.upload("seed")
            if seed_id is None:
                raise RuntimeError("seed upload failed")
            get_path = f"/i/{seed_id}"
        for _ in range(self.cfg.burst):
            await self.upload()
        tasks: list[asyncio.Task] = []
        start = self.now()
        end = start + self.cfg.duration

        async def gets() -> None:
            if self.cfg.get_rps <= 0:
                return
            i = 0
            while (due := start + i / self.cfg.get_rps) < end:
                await asyncio.sleep(max(0.0, due - self.now()))
                kind = self.cfg.target
                tasks.append(asyncio.create_task(self._request(kind, i, "GET", get_path)))
                i += 1

        async def uploads() -> None:
            if self.cfg.upload_interval <= 0:
                return
            j = 1
            while (due := start + j * self.cfg.upload_interval) < end:
                await asyncio.sleep(max(0.0, due - self.now()))
                tasks.append(asyncio.create_task(self.upload()))
                j += 1

        await asyncio.gather(gets(), uploads())
        if tasks:
            await asyncio.gather(*tasks)
        await self.verify()

    async def verify(self) -> None:
        """Every 201 upload must reach status=ready and its view must return 302.

        One deadline for the whole phase (``verify_timeout`` from its start), so a dead
        worker costs at most that long, not that long per upload.
        """
        deadline = self.now() + self.cfg.verify_timeout
        for up in self.uploads:
            final = "timeout"
            status_code: int | None = None
            error = ""
            started = self.now()
            ts = datetime.now(UTC).isoformat(timespec="milliseconds")
            while True:
                error = ""
                try:
                    r = await self.client.get(f"/api/images/{up.image_id}")
                    status_code = r.status_code
                    if r.status_code == 200:
                        state = r.json().get("status")
                        if state != "pending":
                            final = str(state)
                            break
                except (httpx.HTTPError, ValueError) as e:
                    error = type(e).__name__
                if self.now() >= deadline:
                    break
                await asyncio.sleep(self.cfg.verify_poll)
            ready_after = self.now() - up.t
            self._record(
                Row(
                    ts,
                    started,
                    "verify_status",
                    up.seq,
                    status_code,
                    error,
                    (self.now() - started) * 1000,
                    final == "ready",
                    f"final={final} ready_after_s={ready_after:.1f}",
                )
            )
            await self._request("verify_view", up.seq, "GET", f"/i/{up.image_id}")


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile; None for an empty list."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(len(ordered) * p / 100))
    return ordered[rank - 1]


def failure_windows(rows: list[Row], kinds: tuple[str, ...]) -> list[tuple[float, float, int]]:
    """(start, end, failed) per window: from the first failed request to the next success.

    Rows are ordered by start time. A window still open at the end runs to the last row.
    ``end - start`` is the client-observed outage, accurate to one request interval.
    """
    windows: list[tuple[float, float, int]] = []
    open_start: float | None = None
    failed = 0
    last_t = 0.0
    for row in sorted((r for r in rows if r.kind in kinds), key=lambda r: r.t):
        last_t = row.t
        if not row.ok:
            if open_start is None:
                open_start = row.t
            failed += 1
        elif open_start is not None:
            windows.append((open_start, row.t, failed))
            open_start, failed = None, 0
    if open_start is not None:
        windows.append((open_start, last_t, failed))
    return windows


def summarize(rows: list[Row]) -> list[str]:
    """Human summary lines (each starts with '# ')."""
    lines = []
    for kind in SUMMARY_KINDS:
        sel = [r for r in rows if r.kind == kind]
        if not sel:
            continue
        ok = [r for r in sel if r.ok]
        by_outcome: dict[str, int] = {}
        for r in sel:
            key = str(r.status) if r.status is not None else (r.error or "none")
            by_outcome[key] = by_outcome.get(key, 0) + 1
        lat = [r.latency_ms for r in ok]
        p50, p95 = percentile(lat, 50), percentile(lat, 95)
        lat_txt = f" p50_ms={p50:.1f} p95_ms={p95:.1f} max_ms={max(lat):.1f}" if lat else ""
        outcomes = " ".join(f"{k}={v}" for k, v in sorted(by_outcome.items()))
        lines.append(f"# {kind}: total={len(sel)} ok={len(ok)} [{outcomes}]{lat_txt}")
    for start, end, failed in failure_windows(rows, ("view", "index", "upload")):
        lines.append(
            f"# failure window: t={start:.3f}..{end:.3f} duration_s={end - start:.3f} "
            f"failed_requests={failed}"
        )
    lost = [r for r in rows if r.kind in ("verify_status", "verify_view") and not r.ok]
    lines.append(f"# data check: {'PASS' if not lost else 'FAIL'} (failed verify rows={len(lost)})")
    return lines


def parse_args(argv: list[str]) -> Config:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("base_url", nargs="?", default=os.environ.get("PUBLIC_BASE_URL", ""))
    p.add_argument("--duration", type=float, default=float(os.environ.get("LOAD_DURATION", 480)))
    p.add_argument("--get-rps", type=float, default=float(os.environ.get("LOAD_GET_RPS", 2)))
    p.add_argument("--target", choices=("view", "index"), default="view")
    p.add_argument(
        "--upload-interval",
        type=float,
        default=float(os.environ.get("LOAD_UPLOAD_INTERVAL", 10)),
        help="seconds between steady uploads; 0 = none",
    )
    p.add_argument("--burst", type=int, default=0, help="uploads sent right after the seed")
    p.add_argument("--image-px", type=int, default=64, help="square PNG side, pixels")
    p.add_argument("--timeout", type=float, default=5.0)
    p.add_argument(
        "--verify-timeout", type=float, default=180.0, help="seconds for the whole verify phase"
    )
    p.add_argument("--max-uploads-per-minute", type=int, default=8)
    a = p.parse_args(argv)
    return Config(
        base_url=a.base_url.rstrip("/"),
        duration=a.duration,
        get_rps=a.get_rps,
        target=a.target,
        upload_interval=a.upload_interval,
        burst=a.burst,
        image_px=a.image_px,
        timeout=a.timeout,
        verify_timeout=a.verify_timeout,
        max_uploads_per_minute=a.max_uploads_per_minute,
    )


async def amain(cfg: Config, key: str | None, out=sys.stdout, transport=None) -> int:
    writer = csv.writer(out, lineterminator="\n")
    out.write(
        f"# load.py target={cfg.target} duration={cfg.duration} get_rps={cfg.get_rps} "
        f"upload_interval={cfg.upload_interval} burst={cfg.burst} image_px={cfg.image_px}\n"
    )
    writer.writerow(CSV_FIELDS)

    def emit(row: Row) -> None:
        writer.writerow(row.as_csv())
        out.flush()

    async with httpx.AsyncClient(
        base_url=cfg.base_url,
        timeout=cfg.timeout,
        follow_redirects=False,
        transport=transport,
    ) as client:
        runner = Runner(cfg, client, key, emit)
        try:
            await runner.run()
        except RuntimeError as e:
            out.write(f"# aborted: {e}\n")
            for line in summarize(runner.rows):
                out.write(line + "\n")
            return 2
    for line in summarize(runner.rows):
        out.write(line + "\n")
    lost = any(r.kind in ("verify_status", "verify_view") and not r.ok for r in runner.rows)
    return 1 if lost else 0


def main(argv: list[str] | None = None) -> int:
    cfg = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        cfg.validate()
    except ValueError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    key = None
    if cfg.needs_key:
        try:
            key = load_key()
        except (KeyError, OSError):
            print("config error: set OWNER_API_KEY_FILE or OWNER_API_KEY", file=sys.stderr)
            return 2
    return asyncio.run(amain(cfg, key))


if __name__ == "__main__":
    sys.exit(main())
