#!/usr/bin/env python3
"""Load test against the SLOs (docs/01 §3, NFR-1). Results: docs/reviews/*-load-test.md.

Phases, against one API replica:

1. Burst: `--upload-concurrency` clients (default 50) upload `--uploads` PyPDF batches,
   one file each; every fifth is the 117-page 5 MB sample, the rest the 4-page one.
   Judges the upload acknowledgement SLO.
2. Reads: `--read-concurrency` readers (default 500) each read one batch or document
   status every `--poll-interval` seconds for `--read-seconds`, while the worker drains
   the burst. Open loop: a reader keeps its schedule however slow the answers are, so a
   slow API shows up as latency, not as fewer requests. Judges the read SLOs.
3. Drain: waits for every burst document to finish (stress figures, no SLO).
4. Nominal: uploads at `--nominal-per-minute` for `--nominal-minutes` with the same mix
   and waits for them. Judges the PyPDF SLO, which docs/01 defines at nominal load:
   time from upload to parsed, from the server's own timestamps, for documents ≤ 100 pages.
5. Saturation: 64 readers with no pause for `--saturation-seconds`: the read ceiling.

With `--metrics-url` (the API's /metrics) the latency SLOs are judged as docs/01 defines
them, server-side, from the API's own histogram, whose buckets include every SLO
threshold, so "p95 < 100 ms" is checked exactly as "≥ 95 % within 100 ms". Client-side
times are printed too; on a machine shared with the API they include the load
generator's own queueing. The run also fails if the generator couldn't offer the
intended read rate, so an overloaded generator can't pass for a fast API.

    uv run --project backend python scripts/loadtest.py \\
        --base http://127.0.0.1:8000/api/v1 --metrics-url http://127.0.0.1:8000/metrics

Run the stack with a high upload rate limit for the test (API_UPLOADS_PER_MINUTE=100000):
the per-key default (30/min) would throttle the burst. Exits 1 if an SLO is missed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import httpx

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
SMALL = SAMPLES / "latex-4-pages.pdf"
LARGE = SAMPLES / "geotopo-thesis-117-pages.pdf"
TERMINAL = {"completed", "failed", "cancelled"}
READ_ROUTES = ("/api/v1/batches/{batch_id}", "/api/v1/documents/{document_id}")
UPLOAD_ROUTES = ("/api/v1/documents",)

SLO_READ_P95 = 0.100
SLO_READ_P99 = 0.300
SLO_UPLOAD_P95 = 1.5
SLO_PYPDF_P95 = 30.0
PYPDF_SLO_MAX_PAGES = 100


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile."""
    if not values:
        return float("nan")
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * q // 100))  # ceil(n * q / 100)
    return ordered[int(rank) - 1]


@dataclass
class Run:
    """What one group of uploads produced."""

    batches: list[str] = field(default_factory=list)
    documents: list[str] = field(default_factory=list)
    upload_latency: list[float] = field(default_factory=list)
    upload_errors: dict[str, int] = field(default_factory=dict)
    parse_seconds: list[float] = field(default_factory=list)  # ≤ 100 pages
    end_to_end_seconds: list[float] = field(default_factory=list)
    statuses: dict[str, int] = field(default_factory=dict)
    wall_seconds: float = 0.0
    drain_seconds: float = 0.0


@dataclass
class Results:
    burst: Run = field(default_factory=Run)
    nominal: Run = field(default_factory=Run)
    read_latency: list[float] = field(default_factory=list)
    read_errors: dict[str, int] = field(default_factory=dict)
    reads_offered: int = 0
    generator_lag: int = 0
    read_wall: float = 0.0
    server_reads: dict[str, float] = field(default_factory=dict)
    server_uploads: dict[str, float] = field(default_factory=dict)
    saturation_reads: int = 0


def count(counter: dict[str, int], key: str) -> None:
    counter[key] = counter.get(key, 0) + 1


# --- server-side histogram -------------------------------------------------------------

Buckets = dict[float, float]  # upper bound -> cumulative count


async def scrape(
    client: httpx.AsyncClient, url: str | None, method: str, routes: tuple[str, ...]
) -> Buckets:
    """The API's `http_request_duration_seconds` buckets, summed over these routes."""
    if not url:
        return {}
    totals: Buckets = {}
    for line in (await client.get(url)).text.splitlines():
        if not line.startswith("http_request_duration_seconds_bucket{"):
            continue
        labels, _, value = line.rpartition(" ")
        fields = {}
        for part in labels[labels.index("{") + 1 : -1].split(","):
            key, _, raw = part.partition("=")
            fields[key] = raw.strip('"')
        if fields.get("method") == method and fields.get("route") in routes:
            le = float(fields["le"])
            totals[le] = totals.get(le, 0.0) + float(value)
    return totals


def shares(before: Buckets, after: Buckets, thresholds: tuple[float, ...]) -> dict[str, float]:
    """Requests between two scrapes and the share within each threshold (exact, since
    every threshold is a bucket boundary)."""
    total = after.get(float("inf"), 0.0) - before.get(float("inf"), 0.0)
    out = {"n": total}
    for t in thresholds:
        under = after.get(t, 0.0) - before.get(t, 0.0)
        out[f"le_{t:g}"] = under / total if total else float("nan")
    return out


# --- a lean GET client ------------------------------------------------------------------


class RawGet:
    """One keep-alive HTTP/1.1 connection issuing GETs, for the read phases.

    httpx costs about a millisecond of CPU per request, so on a machine shared with the
    API it can't offer 500 reads/s on schedule; this costs a fraction of that. Plain HTTP
    only (point `--base` at the API or the edge's HTTP port). The response body is read
    and discarded.
    """

    def __init__(self, base: str, headers: dict[str, str]) -> None:
        url = httpx.URL(base)
        if url.scheme != "http":
            raise SystemExit("the read phases need a plain http:// --base")
        self.host, self.port = url.host, url.port or 80
        self.prefix = url.path.rstrip("/")
        extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        self.head = f"Host: {self.host}:{self.port}\r\n{extra}\r\n"
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None

    async def get(self, path: str) -> int:
        if self.writer is None or self.writer.is_closing():
            self.reader, self.writer = await asyncio.open_connection(self.host, self.port)
        assert self.reader is not None
        self.writer.write(f"GET {self.prefix}{path} HTTP/1.1\r\n{self.head}".encode())
        try:
            status_line = await self.reader.readuntil(b"\r\n")
            headers = await self.reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, ConnectionError):
            await self.close()
            raise
        length, closing = 0, False
        for line in headers.split(b"\r\n"):
            name, _, value = line.partition(b":")
            name = name.strip().lower()
            if name == b"content-length":
                length = int(value)
            elif name == b"connection":
                closing = value.strip().lower() == b"close"
        if length:
            await self.reader.readexactly(length)
        if closing:
            await self.close()
        return int(status_line.split(b" ", 2)[1])

    async def close(self) -> None:
        if self.writer is not None:
            self.writer.close()
            self.writer = None


# --- phases ----------------------------------------------------------------------------


async def upload_one(
    client: httpx.AsyncClient, run: Run, key: str, large: bool, payload: tuple[bytes, bytes]
) -> None:
    name, data = ("large.pdf", payload[1]) if large else ("small.pdf", payload[0])
    started = time.perf_counter()
    try:
        response = await client.post(
            "/documents",
            data={"parser": "pypdf"},
            files={"files": (name, data, "application/pdf")},
            headers={"Idempotency-Key": key},
        )
    except httpx.HTTPError as exc:
        count(run.upload_errors, type(exc).__name__)
        return
    if response.status_code != 202:
        count(run.upload_errors, str(response.status_code))
        return
    run.upload_latency.append(time.perf_counter() - started)
    body = response.json()
    run.batches.append(body["batch_id"])
    run.documents += [doc["id"] for doc in body["documents"]]


async def burst_phase(
    client: httpx.AsyncClient, args: argparse.Namespace, run: Run, payload: tuple[bytes, bytes]
) -> None:
    pending = iter(range(args.uploads))

    async def uploader() -> None:
        for i in pending:  # a shared iterator: each upload is taken once
            await upload_one(client, run, f"load-{args.run_id}-b{i}", i % 5 == 4, payload)

    started = time.perf_counter()
    await asyncio.gather(*(uploader() for _ in range(args.upload_concurrency)))
    run.wall_seconds = time.perf_counter() - started


async def read_phase(
    args: argparse.Namespace, headers: dict[str, str], r: Results, targets: list[str]
) -> None:
    loop = asyncio.get_running_loop()
    start = loop.time() + 1.0
    deadline = start + args.read_seconds

    async def reader(n: int) -> None:
        due = start + args.poll_interval * n / args.read_concurrency  # spread over one interval
        i = n
        conn = RawGet(args.base, headers)
        while due < deadline:
            await asyncio.sleep(max(0.0, due - loop.time()))
            r.reads_offered += 1
            if loop.time() - due > 0.05:
                r.generator_lag += 1
            path = targets[i % len(targets)]
            i += 1
            started = time.perf_counter()
            try:
                status = await conn.get(path)
            except (OSError, asyncio.IncompleteReadError) as exc:
                count(r.read_errors, type(exc).__name__)
            else:
                if status == 200:
                    r.read_latency.append(time.perf_counter() - started)
                else:
                    count(r.read_errors, str(status))
            due += args.poll_interval
        await conn.close()
        r.read_wall = max(r.read_wall, loop.time() - start)

    await asyncio.gather(*(reader(n) for n in range(args.read_concurrency)))


def parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


async def wait_for(client: httpx.AsyncClient, run: Run, limit_seconds: float) -> None:
    """Wait until every document of the run is terminal; record the server's timings."""
    started = time.perf_counter()
    pending = set(run.batches)
    while pending and time.perf_counter() - started < limit_seconds:
        for batch_id in list(pending):
            response = await client.get(f"/batches/{batch_id}")
            if response.status_code != 200:
                continue
            docs = response.json()["documents"]
            if not all(d["status"] in TERMINAL for d in docs):
                continue
            pending.discard(batch_id)
            for d in docs:
                count(run.statuses, d["status"])
                timings = d.get("timings") or {}
                created = parse_time(timings.get("created_at"))
                parsed = parse_time(timings.get("parse_finished_at"))
                finished = parse_time(timings.get("finished_at"))
                if created and parsed and (d.get("page_count") or 0) <= PYPDF_SLO_MAX_PAGES:
                    run.parse_seconds.append((parsed - created).total_seconds())
                if created and finished:
                    run.end_to_end_seconds.append((finished - created).total_seconds())
        if pending:
            await asyncio.sleep(1)
    run.drain_seconds = time.perf_counter() - started
    if pending:
        run.statuses["not_finished"] = len(pending)


async def nominal_phase(
    client: httpx.AsyncClient, args: argparse.Namespace, run: Run, payload: tuple[bytes, bytes]
) -> None:
    total = round(args.nominal_per_minute * args.nominal_minutes)
    interval = 60 / args.nominal_per_minute
    started = time.perf_counter()
    tasks = []
    for i in range(total):
        await asyncio.sleep(max(0.0, started + i * interval - time.perf_counter()))
        tasks.append(
            asyncio.create_task(
                upload_one(client, run, f"load-{args.run_id}-n{i}", i % 5 == 4, payload)
            )
        )
    await asyncio.gather(*tasks)
    run.wall_seconds = time.perf_counter() - started


async def saturation_phase(
    args: argparse.Namespace, headers: dict[str, str], r: Results, targets: list[str]
) -> None:
    deadline = time.perf_counter() + args.saturation_seconds

    async def reader(offset: int) -> None:
        i = offset
        conn = RawGet(args.base, headers)
        while time.perf_counter() < deadline:
            i += 1
            try:
                status = await conn.get(targets[i % len(targets)])
            except (OSError, asyncio.IncompleteReadError):
                continue
            if status == 200:
                r.saturation_reads += 1
        await conn.close()

    await asyncio.gather(*(reader(n) for n in range(64)))


# --- report ----------------------------------------------------------------------------


def fmt_ms(v: float) -> str:
    return f"{v * 1000:.0f} ms"


def fmt_s(v: float) -> str:
    return f"{v:.1f} s"


def row(name: str, values: list[float], fmt: Callable[[float], str], note: str) -> str:
    p50, p95, p99 = (percentile(values, q) for q in (50, 95, 99))
    return f"| {name} | {len(values)} | {fmt(p50)} | {fmt(p95)} | {fmt(p99)} | {note} |"


def report(args: argparse.Namespace, r: Results) -> dict[str, bool]:
    server = bool(args.metrics_url)
    b, n = r.burst, r.nominal
    if server:
        read_p95 = r.server_reads["le_0.1"] >= 0.95
        read_p99 = r.server_reads["le_0.3"] >= 0.99
        upload_p95 = r.server_uploads["le_1.5"] >= 0.95
    else:
        read_p95 = percentile(r.read_latency, 95) < SLO_READ_P95
        read_p99 = percentile(r.read_latency, 99) < SLO_READ_P99
        upload_p95 = percentile(b.upload_latency, 95) < SLO_UPLOAD_P95
    intended = args.read_concurrency * args.read_seconds / args.poll_interval
    checks = {
        "read_p95": read_p95,
        "read_p99": read_p99,
        "upload_p95": upload_p95,
        "pypdf_p95_nominal": percentile(n.parse_seconds, 95) < SLO_PYPDF_P95,
        "all_completed": all(
            run.documents and run.statuses.get("completed", 0) == len(run.documents)
            for run in (b, n)
        ),
        "no_errors": not (b.upload_errors or n.upload_errors or r.read_errors),
        # The generator must have offered the load on schedule (≤ 1 % late starts).
        "read_load_offered": r.reads_offered >= 0.98 * intended
        and r.generator_lag <= 0.01 * max(1, r.reads_offered),
    }

    def verdict(ok: bool) -> str:
        return "pass" if ok else "**FAIL**"

    print(
        f"\n## Profile\n\n- Burst: {len(b.batches)} uploads in {b.wall_seconds:.1f} s, "
        f"{args.upload_concurrency} concurrent."
    )
    print(
        f"- Reads: {args.read_concurrency} readers, one read every {args.poll_interval:g} s "
        "each, for "
        f"{args.read_seconds:g} s: {r.reads_offered} offered of {intended:.0f} intended "
        f"({r.reads_offered / max(r.read_wall, 1e-9):.0f}/s achieved), "
        f"{r.generator_lag} started more than 50 ms late."
    )
    print(f"- Nominal: {len(n.batches)} uploads at {args.nominal_per_minute:g}/min.")
    print("\n## SLOs\n")
    print("| SLO | Measured | Target | Result |")
    print("|---|---|---|---|")
    if server:
        sr, su = r.server_reads, r.server_uploads
        print(
            f"| Reads, server-side ({sr['n']:.0f}) | {sr['le_0.1']:.2%} ≤ 100 ms, "
            f"{sr['le_0.3']:.2%} ≤ 300 ms "
            f"| ≥ 95 % ≤ 100 ms, ≥ 99 % ≤ 300 ms | {verdict(read_p95 and read_p99)} |"
        )
        print(
            f"| Upload acknowledgement, server-side ({su['n']:.0f}) | {su['le_1.5']:.2%} ≤ 1.5 s "
            f"| ≥ 95 % ≤ 1.5 s | {verdict(upload_p95)} |"
        )
    else:
        print(
            f"| Reads, client-side | p95 {fmt_ms(percentile(r.read_latency, 95))}, "
            f"p99 {fmt_ms(percentile(r.read_latency, 99))} "
            f"| p95 < 100 ms, p99 < 300 ms | {verdict(read_p95 and read_p99)} |"
        )
        print(
            "| Upload acknowledgement, client-side | "
            f"p95 {fmt_ms(percentile(b.upload_latency, 95))} "
            f"| p95 < 1.5 s | {verdict(upload_p95)} |"
        )
    print(
        "| PyPDF upload → parsed at nominal load, ≤ 100 pages | "
        f"p95 {fmt_s(percentile(n.parse_seconds, 95))} "
        f"| p95 < 30 s | {verdict(checks['pypdf_p95_nominal'])} |"
    )
    print(
        f"| No lost work | {json.dumps(b.statuses)} burst, {json.dumps(n.statuses)} nominal "
        f"| all completed | {verdict(checks['all_completed'])} |"
    )
    print("\n## Detail (client-side and stress figures)\n")
    print("| Measure | n | p50 | p95 | p99 | Note |")
    print("|---|---|---|---|---|---|")
    print(row("Read, client-side", r.read_latency, fmt_ms, "includes the generator's own queueing"))
    print(row("Upload acknowledgement, client-side", b.upload_latency, fmt_ms, "burst"))
    print(
        row(
            "Upload → parsed, ≤ 100 pages, burst",
            b.parse_seconds,
            fmt_s,
            "queue wait while draining the burst",
        )
    )
    print(
        row(
            "Upload → completed, burst",
            b.end_to_end_seconds,
            fmt_s,
            f"burst drained in {b.drain_seconds:.0f} s after the reads",
        )
    )
    print(row("Upload → parsed, ≤ 100 pages, nominal", n.parse_seconds, fmt_s, "the SLO measure"))
    print(row("Upload → completed, nominal", n.end_to_end_seconds, fmt_s, ""))
    if args.saturation_seconds > 0:
        ceiling = r.saturation_reads / args.saturation_seconds
        print(f"\nRead ceiling (64 readers, no pause, idle worker): {ceiling:.0f} reads/s.")
    upload_errors = json.dumps({**b.upload_errors, **n.upload_errors})
    print(f"Errors: uploads {upload_errors}, reads {json.dumps(r.read_errors)}.")
    failed = [name for name, ok in checks.items() if not ok]
    print(
        "\n**Result:** "
        + ("all checks pass." if not failed else "failed: " + ", ".join(failed) + ".")
    )
    return checks


async def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--base", default=os.environ.get("API_BASE", "http://localhost:8080/api/v1")
    )
    parser.add_argument("--key", default=os.environ.get("API_KEY", ""))
    parser.add_argument("--metrics-url", default=os.environ.get("METRICS_URL"))
    parser.add_argument("--uploads", type=int, default=200)
    parser.add_argument("--upload-concurrency", type=int, default=50)
    parser.add_argument("--read-concurrency", type=int, default=500)
    parser.add_argument("--poll-interval", type=float, default=1.0)
    parser.add_argument("--read-seconds", type=float, default=60)
    parser.add_argument("--nominal-per-minute", type=float, default=20)
    parser.add_argument("--nominal-minutes", type=float, default=3)
    parser.add_argument("--saturation-seconds", type=float, default=15)
    parser.add_argument(
        "--timeout", type=float, default=900, help="per wait for documents to finish"
    )
    parser.add_argument("--json", type=Path, help="also write the raw results here")
    args = parser.parse_args()
    args.run_id = int(time.time())

    payload = (SMALL.read_bytes(), LARGE.read_bytes())
    pool = args.read_concurrency + args.upload_concurrency + 10
    limits = httpx.Limits(max_connections=pool, max_keepalive_connections=pool)
    headers = {"Authorization": f"Bearer {args.key}"} if args.key else {}
    r = Results()
    async with httpx.AsyncClient(
        base_url=args.base, headers=headers, limits=limits, timeout=60
    ) as client:
        before = await scrape(client, args.metrics_url, "POST", UPLOAD_ROUTES)
        await burst_phase(client, args, r.burst, payload)
        after = await scrape(client, args.metrics_url, "POST", UPLOAD_ROUTES)
        r.server_uploads = shares(before, after, (SLO_UPLOAD_P95,))

        targets = [f"/batches/{b}" for b in r.burst.batches] + [
            f"/documents/{d}" for d in r.burst.documents
        ]
        if targets:
            before = await scrape(client, args.metrics_url, "GET", READ_ROUTES)
            await read_phase(args, headers, r, targets)
            after = await scrape(client, args.metrics_url, "GET", READ_ROUTES)
            r.server_reads = shares(before, after, (SLO_READ_P95, SLO_READ_P99))

        await wait_for(client, r.burst, args.timeout)
        await nominal_phase(client, args, r.nominal, payload)
        await wait_for(client, r.nominal, args.timeout)
        if targets and args.saturation_seconds > 0:
            await saturation_phase(args, headers, r, targets)

    checks = report(args, r)
    if args.json:
        args.json.write_text(
            json.dumps(
                {"checks": checks, "args": {k: str(v) for k, v in vars(args).items()}, **asdict(r)}
            )
        )
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
