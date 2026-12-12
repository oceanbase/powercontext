# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Paired OceanBase Atomic Memory write measurements with post-write readback.

Two separately initialized real Servers remain open. Only one side is loaded at
once. Each pair has equal accumulated database size and fresh workload Scopes.
Bootstrap resamples pairs, never individual requests, to avoid pseudo-replication.
"""

# Process setup and result persistence are outside timed HTTP intervals.
# ruff: noqa: ASYNC221, S603, S607, TRY003

import argparse
import asyncio
import hashlib
import json
import math
import os
import platform
import random
import statistics
import subprocess
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

import httpx
import psutil
from compare_branches import (  # ty: ignore[unresolved-import] -- sibling CLI module
    ZH,
    disposable_database,
    percentile,
    write_json,
)


def content(number):
    return {"kind": "fact", "text": f"lexicalmarker{number:06d} " + (ZH * 15)[:512]}


@contextmanager
def server(checkout, directory, database_url):
    directory.mkdir()
    script = Path(__file__).with_name("compare_branches.py").resolve()
    with (directory / "server.log").open("w") as log:
        process = subprocess.Popen(
            [str(checkout / ".venv/bin/python"), str(script), "--serve", str(directory / "server.db")],
            cwd=checkout,
            stdout=subprocess.PIPE,
            stderr=log,
            text=True,
            env={**os.environ, "PC_LEXICAL_BENCH_DATABASE_URL": database_url},
        )
        try:
            yield process
        finally:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


async def ready(process):
    if process.stdout is None:
        raise RuntimeError("Missing Server port pipe")
    port = await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), timeout=300)
    if not port.strip().isdigit():
        raise RuntimeError("Server failed to initialize; inspect its log")
    url = f"http://127.0.0.1:{port.strip()}"
    async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=5) as client:
        for _ in range(600):
            if process.poll() is not None:
                raise RuntimeError("Server exited during readiness")
            try:
                if (await client.get("/health/ready")).status_code == 200:
                    return url
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.1)
    raise RuntimeError("Server readiness deadline exceeded")


async def scope(client, key):
    response = await client.post("/v1/scopes", json={"title": key, "summary": key, "idempotency_key": key})
    response.raise_for_status()
    return response.json()["scope_id"]


async def write_batch(client, process, key, count, concurrency):
    identity = await scope(client, key)
    base = f"/v1/scopes/{identity}/artifacts"

    async def insert(number):
        response = await client.post(base, json={"family": "atomic-memory", "content": content(number)})
        response.raise_for_status()
        result = response.json()
        if result["revision"] != 1:
            raise RuntimeError("New write did not return revision one")
        return result["artifact_id"]

    # Match the original workload's untimed first write for each Scope.
    await insert(count)
    latencies, failures, written = [], [], []
    indices = iter(range(count))
    metrics = psutil.Process(process.pid)
    before = metrics.cpu_times()
    load_before = os.getloadavg()
    host_before = psutil.cpu_times()._asdict()

    async def worker():
        for number in indices:
            start = time.perf_counter()
            try:
                artifact = await insert(number)
                written.append((number, artifact))
            except Exception as error:
                failures.append({"number": number, "error": type(error).__name__})
            latencies.append((time.perf_counter() - start) * 1000)

    started = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(concurrency)))
    elapsed = time.perf_counter() - started
    after = metrics.cpu_times()
    host_after = psutil.cpu_times()._asdict()
    # Check every persisted body and exact identity outside the measurement.
    for number, artifact in written:
        response = await client.get(f"{base}/atomic-memory/{artifact}")
        response.raise_for_status()
        result = response.json()
        if (
            result["artifact_id"] != artifact
            or any(result["content"].get(key) != value for key, value in content(number).items())
            or result["revision"] != 1
        ):
            raise RuntimeError("Persisted revision or content changed")
    for number, artifact in written[:: max(1, count // 8)]:
        response = await client.post(
            f"{base}/atomic-memory/search", json={"query": f"lexicalmarker{number:06d}", "mode": "text", "limit": 10}
        )
        response.raise_for_status()
        if response.json()["results"][0]["artifact_id"] != artifact:
            raise RuntimeError("Persisted write was not searchable")
    return {
        "count": count,
        "concurrency": concurrency,
        "elapsed_s": elapsed,
        "rps": len(written) / elapsed,
        "p50_ms": statistics.median(latencies),
        "p95_ms": percentile(latencies, 0.95),
        "p99_ms": percentile(latencies, 0.99),
        "server_cpu_s": after.user + after.system - before.user - before.system,
        "rss_mib": metrics.memory_info().rss / 1048576,
        "load_before": load_before,
        "host_cpu_delta_s": {k: host_after[k] - v for k, v in host_before.items()},
        "latencies_ms": latencies,
        "errors": failures,
        "readbacks": len(written),
    }


def summarize(rows):
    result = []
    for concurrency in sorted({row["concurrency"] for row in rows}):
        selected = [row for row in rows if row["concurrency"] == concurrency]
        pairs = []
        for number in sorted({row["round"] for row in selected}):
            pair = {row["side"]: row for row in selected if row["round"] == number}
            pairs.append({
                "round": number,
                "order": pair["master"]["order"],
                "rps_ratio": pair["rust"]["rps"] / pair["master"]["rps"],
                "cpu_ratio": pair["rust"]["server_cpu_s"] / pair["master"]["server_cpu_s"],
            })
        logs = [math.log(pair["rps_ratio"]) for pair in pairs]
        rng = random.Random(2735)  # noqa: S311 -- reproducible statistical resampling
        bootstrap = [math.exp(statistics.mean(rng.choices(logs, k=len(logs)))) for _ in range(10000)]
        result.append({
            "concurrency": concurrency,
            "pairs": pairs,
            "geometric_mean_ratio": math.exp(statistics.mean(logs)),
            "paired_bootstrap_95pct": [percentile(bootstrap, 0.025), percentile(bootstrap, 0.975)],
            "median_ratio": statistics.median(pair["rps_ratio"] for pair in pairs),
            "medians": {
                side: {
                    metric: statistics.median(row[metric] for row in selected if row["side"] == side)
                    for metric in ["rps", "p50_ms", "p95_ms", "p99_ms", "server_cpu_s"]
                }
                for side in ["master", "rust"]
            },
        })
    return result


async def run_fresh(args, output, checkouts):
    rows = []
    for number in range(args.rounds):
        order = ["master", "rust"] if number % 2 == 0 else ["rust", "master"]
        for side in order:
            with ExitStack() as resources:
                print(f"Initializing fresh pair {number + 1} {side}", flush=True)
                url = resources.enter_context(disposable_database(args.database_env_file))
                process = resources.enter_context(server(checkouts[side], output / f"round-{number + 1}-{side}", url))
                endpoint = await ready(process)
                async with httpx.AsyncClient(base_url=endpoint, trust_env=False, timeout=60) as client:
                    for concurrency in args.concurrency:
                        row = await write_batch(
                            client, process, f"pair-{number + 1}-c{concurrency}", args.count, concurrency
                        )
                        row.update({"round": number + 1, "side": side, "order": order})
                        rows.append(row)
                        write_json(output / "rows.json", rows)
                        print(
                            f"fresh pair {number + 1} c{concurrency} {side}: {row['rps']:.2f} req/s, p95 {row['p95_ms']:.1f} ms, CPU {row['server_cpu_s']:.2f}s, errors {len(row['errors'])}",
                            flush=True,
                        )
                        if row["errors"]:
                            raise RuntimeError("Write correctness gate failed")
    write_json(output / "summary.json", summarize(rows))
    return


async def run(args):
    output = args.output.resolve()
    output.mkdir(parents=True)
    checkouts = {"master": args.baseline.resolve(), "rust": args.candidate.resolve()}
    metadata = {
        "platform": platform.platform(),
        "affinity": sorted(os.sched_getaffinity(0)),
        "rounds": args.rounds,
        "fresh_servers_each_pair": args.fresh,
        "count": args.count,
        "concurrency": args.concurrency,
        "corpus_sha256": hashlib.sha256(json.dumps(content(0), ensure_ascii=False).encode()).hexdigest(),
        "checkouts": {
            side: {
                "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip(),
                "tracked_diff_sha256": hashlib.sha256(
                    subprocess.check_output(["git", "diff", "HEAD"], cwd=root)
                ).hexdigest(),
            }
            for side, root in checkouts.items()
        },
    }
    write_json(output / "metadata.json", metadata)
    rows = []
    if args.fresh:
        await run_fresh(args, output, checkouts)
        return
    with ExitStack() as resources:
        clients, processes = {}, {}
        for side, root in checkouts.items():
            print(f"Initializing {side}", flush=True)
            url = resources.enter_context(disposable_database(args.database_env_file))
            process = resources.enter_context(server(root, output / side, url))
            endpoint = await ready(process)
            processes[side] = process
            clients[side] = httpx.AsyncClient(
                base_url=endpoint, trust_env=False, timeout=60, limits=httpx.Limits(max_connections=32)
            )
            print(f"Ready {side}", flush=True)
        try:
            for side in checkouts:
                await write_batch(clients[side], processes[side], "warmup", 32, 1)
            for number in range(args.rounds):
                order = ["master", "rust"] if number % 4 in {0, 3} else ["rust", "master"]
                for concurrency in args.concurrency:
                    for side in order:
                        row = await write_batch(
                            clients[side], processes[side], f"pair-{number + 1}-c{concurrency}", args.count, concurrency
                        )
                        row.update({"round": number + 1, "side": side, "order": order})
                        rows.append(row)
                        write_json(output / "rows.json", rows)
                        print(
                            f"pair {number + 1} c{concurrency} {side}: {row['rps']:.2f} req/s, p95 {row['p95_ms']:.1f} ms, CPU {row['server_cpu_s']:.2f}s, errors {len(row['errors'])}",
                            flush=True,
                        )
                        if row["errors"]:
                            raise RuntimeError("Write correctness gate failed")
            write_json(output / "summary.json", summarize(rows))
        finally:
            for client in clients.values():
                await client.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--database-env-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--fresh", action="store_true", help="Recreate each Server and database; use only one untimed write per Scope"
    )
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--count", type=int, default=128)
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 8])
    args = parser.parse_args()
    if args.rounds < 2 or args.count < 1 or min(args.concurrency) < 1:
        parser.error("Need at least two rounds and positive counts/concurrency")
    asyncio.run(run(args))
