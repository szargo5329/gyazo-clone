"""In-cluster probe for experiment 5 (model endpoint down): time-to-thumbnail per upload.

    OWNER_API_KEY_FILE=<path> python probe.py https://<host> --phase=fault --run=<id> --bursts=6

Runs in the gyazo-smoke image (httpx + pillow), mounted from a ConfigMap, so no image build is
needed. Every ``--period`` seconds it uploads ``--burst`` images at once, then polls
``GET /api/images/<id>`` per upload from its 201 until the overview has a final status. It also
GETs ``/i/<first image>`` once a second (expects 302) and ``/v/<id>`` once per upload.

Why bursts: one worker handles jobs one after another, so a thumbnail is only delayed by the
overviews of the jobs in front of it. Evenly spaced uploads would never queue.

Why every image is unique: the worker caches overviews by SHA-256 of the bytes. An image that an
earlier phase already sent would be a cache hit and never reach the (broken) model endpoint.

Safety: the key only goes into the X-API-Key header. Keys, image IDs, URLs and overview text are
never printed; errors are printed as class names. At most MAX_PER_MINUTE uploads start in any
60 s (the gateway allows 10 per client IP).

Output: one CSV row per upload and per view on stdout, then a "# done" line.
Exit code: 0 finished, 2 config error, 3 stopped early (too many failed uploads), 4 crashed.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import os
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

MAX_PER_MINUTE = 8
MAX_FAILED_UPLOADS = 4
FIELDS = (
    "kind",  # upload | view
    "phase",
    "seq",
    "epoch",  # when the request was sent, cluster clock
    "http_status",
    "error",
    "latency_ms",
    "thumb_s",  # 201 -> status=ready, empty if it never got there
    "image_status",
    "overview_s",  # 201 -> final overview_status
    "overview_status",
    "page_status",  # GET /v/<id> after the overview is final
    "view_status",  # GET /i/<id> after the overview is final
)


def make_image(run: str, phase: str, seq: int) -> bytes:
    """A small synthetic "screenshot". The label makes the bytes unique per upload."""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (800, 500), "#f4f5f7")
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, 800, 48), fill="#24446b")
    d.text((20, 12), "Build monitor", fill="white", font=ImageFont.load_default(size=22))
    body = ImageFont.load_default(size=26)
    for i, line in enumerate(
        (f"Job {phase} number {seq}", f"Run {run}", "Result: finished", "Tests passed: 42")
    ):
        d.text((40, 100 + i * 60), line, fill="#20242a", font=body)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def check_config(a: argparse.Namespace) -> None:
    if not a.base_url.startswith(("http://", "https://")):
        raise ValueError("base URL must start with http:// or https://")
    if a.bursts < 1 or a.burst < 1 or a.period <= 0 or a.track_timeout <= 0:
        raise ValueError("bursts, burst, period and track-timeout must be positive")
    if not re.fullmatch(r"[0-9A-Za-z-]{1,40}", a.run) or not re.fullmatch(r"[a-z]{1,12}", a.phase):
        raise ValueError("run or phase has unexpected characters")
    # Bursts start at 0, period, 2*period...: this many can start inside any 60 s.
    in_a_minute = min(a.bursts, int(60 // a.period) + 1) * a.burst
    if in_a_minute > MAX_PER_MINUTE:
        raise ValueError(f"{in_a_minute} uploads in 60 s is over the cap of {MAX_PER_MINUTE}")


class Probe:
    def __init__(self, a: argparse.Namespace, client: httpx.AsyncClient, key: str, out) -> None:
        self.a, self.client, self.key, self.out = a, client, key, out
        self.writer = csv.DictWriter(out, FIELDS, lineterminator="\n")
        self.first_id: str | None = None
        self.failed = 0
        self.sent = 0

    def emit(self, **row: object) -> None:
        self.writer.writerow({"phase": self.a.phase, **row})
        self.out.flush()

    async def get(self, path: str) -> tuple[httpx.Response | None, str]:
        try:
            return await self.client.get(path), ""
        except httpx.HTTPError as e:
            return None, type(e).__name__

    async def upload(self, seq: int, image: bytes) -> dict[str, object]:
        self.sent += 1
        row: dict[str, object] = {"kind": "upload", "seq": seq, "epoch": f"{time.time():.3f}"}
        start = time.monotonic()
        image_id = None
        try:
            r = await self.client.post(
                "/upload",
                files={"file": (f"probe-{seq}.png", image)},
                headers={"X-API-Key": self.key},
            )
            row["http_status"] = r.status_code
            if r.status_code == 201:
                image_id = str(r.json()["id"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            row["error"] = type(e).__name__
        done = time.monotonic()
        row["latency_ms"] = f"{(done - start) * 1000:.0f}"
        if image_id is None:
            self.failed += 1
            return row
        self.first_id = self.first_id or image_id
        await self.track(image_id, done, row)
        return row

    async def track(self, image_id: str, created: float, row: dict[str, object]) -> None:
        while (elapsed := time.monotonic() - created) < self.a.track_timeout:
            r, _ = await self.get(f"/api/images/{image_id}")
            if r is not None and r.status_code == 200:
                elapsed = time.monotonic() - created
                state = r.json()
                row["image_status"] = state.get("status")
                row["overview_status"] = state.get("overview_status") or ""
                if state.get("status") == "ready" and "thumb_s" not in row:
                    row["thumb_s"] = f"{elapsed:.2f}"
                if state.get("status") == "failed":
                    break
                if state.get("overview_status") in ("ready", "failed"):
                    row["overview_s"] = f"{elapsed:.2f}"
                    break
            await asyncio.sleep(self.a.poll)
        for column, path in (("page_status", "/v/"), ("view_status", "/i/")):
            r, error = await self.get(path + image_id)
            row[column] = r.status_code if r is not None else error

    async def views(self) -> None:
        seq = 0
        while True:
            if self.first_id:
                seq += 1
                epoch, start = time.time(), time.monotonic()
                r, error = await self.get(f"/i/{self.first_id}")
                self.emit(
                    kind="view",
                    seq=seq,
                    epoch=f"{epoch:.3f}",
                    http_status=r.status_code if r is not None else "",
                    error=error,
                    latency_ms=f"{(time.monotonic() - start) * 1000:.0f}",
                )
            await asyncio.sleep(1)

    async def upload_and_emit(self, seq: int, image: bytes) -> None:
        self.emit(**await self.upload(seq, image))

    async def run(self) -> int:
        a = self.a
        self.writer.writeheader()
        total = a.bursts * a.burst
        images = [make_image(a.run, a.phase, n) for n in range(1, total + 1)]
        views = asyncio.create_task(self.views())
        tasks: list[asyncio.Task] = []
        start = time.monotonic()
        for b in range(a.bursts):
            await asyncio.sleep(max(0.0, start + b * a.period - time.monotonic()))
            if self.failed >= MAX_FAILED_UPLOADS:
                break
            for n in range(b * a.burst, (b + 1) * a.burst):
                tasks.append(asyncio.create_task(self.upload_and_emit(n + 1, images[n])))
        await asyncio.gather(*tasks)
        views.cancel()
        stopped = self.failed >= MAX_FAILED_UPLOADS
        self.out.write(
            f"# done phase={a.phase} sent={self.sent} planned={total} "
            f"failed_uploads={self.failed} stopped_early={int(stopped)} "
            f"at={datetime.now(UTC).isoformat(timespec='seconds')}\n"
        )
        self.out.flush()
        return 3 if stopped else 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("base_url")
    p.add_argument("--phase", required=True)
    p.add_argument("--run", required=True)
    p.add_argument("--bursts", type=int, required=True)
    p.add_argument("--burst", type=int, default=4)
    p.add_argument("--period", type=float, default=40.0)
    p.add_argument("--poll", type=float, default=0.5)
    p.add_argument("--track-timeout", type=float, default=120.0)
    return p.parse_args(argv)


async def amain(a: argparse.Namespace, key: str, out=sys.stdout, transport=None) -> int:
    async with httpx.AsyncClient(
        base_url=a.base_url.rstrip("/"), timeout=10, follow_redirects=False, transport=transport
    ) as client:
        return await Probe(a, client, key, out).run()


def main(argv: list[str] | None = None) -> int:
    a = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        check_config(a)
        key = Path(os.environ["OWNER_API_KEY_FILE"]).read_text(encoding="utf-8").strip()
    except (ValueError, KeyError, OSError) as e:
        print(f"config error: {e if type(e) is ValueError else type(e).__name__}", file=sys.stderr)
        return 2
    try:
        return asyncio.run(amain(a, key))
    except Exception as e:  # a traceback could quote a URL, i.e. an image ID
        print(f"# crashed: {type(e).__name__}")
        return 4


if __name__ == "__main__":
    sys.exit(main())
