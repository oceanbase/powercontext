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

"""Compare two installed checkouts through their actual analyzer and loopback HTTP Server.

Run with a checkout's .venv/bin/python. Each checkout needs the builtin/server extras.
All databases and logs are disposable and retained below --output. No model is mocked:
these are lexical-only deployments with automatic processing disabled.
"""

# This standalone sequential experiment driver performs process/file setup outside
# timed request intervals. Commands execute only explicitly selected local checkouts.
# ruff: noqa: ASYNC220, ASYNC240, C901, S603, S607, TRY003

import argparse
import asyncio
import hashlib
import inspect
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ZH = "数据库查询需要保留原始记录，优化检索性能并验证恢复后的结果。南京市长江大桥与中文分词测试。"  # noqa: RUF001
EN = "Database retrieval preserves original records and validates search performance after recovery. "
MIXED = "PowerContext 数据库 latency p95 café Straße don't rollback ABC123. "


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def percentile(values, fraction):
    return sorted(values)[min(len(values) - 1, int((len(values) - 1) * fraction))]


def micro():
    import resource

    started = time.perf_counter()
    from powercontext.builtin.artifacts import search

    imported = time.perf_counter() - started
    started = time.perf_counter()
    search.analyze_text(ZH)
    cold = time.perf_counter() - started
    workloads = {
        "zh_4k": [(ZH * 100)[:4096]] * 32,
        "en_4k": [(EN * 100)[:4096]] * 32,
        "mixed_4k": [(MIXED * 100)[:4096]] * 32,
        "zh_64k": [(ZH * 1600)[:65536]] * 2,
        "query": ["数据库查询 rollback 恢复记录"] * 1000,
        "spans_4k": [(MIXED * 100)[:4096]] * 16,
    }
    rows = []
    for name, texts in workloads.items():
        function = search.analyze_text_with_spans if name.startswith("spans") else search.analyze_text
        expected = [function(text) for text in texts]
        samples = []
        for _ in range(7):
            start = time.perf_counter()
            actual = [function(text) for text in texts]
            samples.append((time.perf_counter() - start) * 1000)
            if actual != expected:
                raise RuntimeError("Nondeterministic analyzer output")
        rows.append({
            "name": name,
            "calls": len(texts),
            "characters": sum(map(len, texts)),
            "samples_ms": samples,
            "median_ms": statistics.median(samples),
            "output_sha256": hashlib.sha256(json.dumps(expected, ensure_ascii=False).encode()).hexdigest(),
        })
    print(
        json.dumps({
            "native": inspect.isbuiltin(search.analyze_text),
            "module": search.__file__,
            "analyzer_version": search.TEXT_ANALYZER_VERSION,
            "python": sys.version,
            "import_ms": imported * 1000,
            "first_call_ms": cold * 1000,
            "max_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "rows": rows,
        })
    )


def serve(database):
    import uvicorn

    from powercontext.builtin.persistence.sqlite import SQLiteConfig
    from powercontext.builtin.runtime import RuntimeConfig
    from powercontext.server.factory import create_server_app
    from powercontext.server.settings import AccessControlConfig, BearerAuthConfig, McpConfig, ServerSettings

    selected = SQLiteConfig(url=f"sqlite+aiosqlite:///{database}")
    if os.environ.get("PC_LEXICAL_BENCH_DATABASE_URL"):
        from pydantic import SecretStr

        from powercontext.builtin.persistence.oceanbase import OceanBaseConfig

        selected = OceanBaseConfig(url=SecretStr(os.environ["PC_LEXICAL_BENCH_DATABASE_URL"]))
    settings = ServerSettings(
        database=selected,
        runtime=RuntimeConfig(artifact_processing_families=()),
        auth=BearerAuthConfig(enabled=False),
        access=AccessControlConfig(mode="disabled"),
        mcp=McpConfig(enabled=False),
    )
    if os.environ.get("PC_LEXICAL_BENCH_DATABASE_URL"):
        from powercontext.builtin.persistence.migrations.deployment import deployment_runner

        # Remote deployments require explicit maintenance before Server startup.
        runner = deployment_runner(
            settings, evidence_dir=database.parent / "migration-evidence", lock_coordination="single-host"
        )
        runner.apply(plan_id=runner.plan().plan_id, accepted=True, maintenance_confirmed=True)
    app = create_server_app(settings=settings)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        print(listener.getsockname()[1], flush=True)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        asyncio.run(server.serve(sockets=[listener]))


async def http_run(python, output, documents, requests, database_url=None):
    import httpx
    import psutil

    script = Path(__file__).resolve()
    database = output / "server.db"
    log = (output / "server.log").open("w")
    process = subprocess.Popen(
        [str(python), str(script), "--serve", str(database)],
        stdout=subprocess.PIPE,
        stderr=log,
        text=True,
        cwd=python.parents[2],
        env={**os.environ, "PC_LEXICAL_BENCH_DATABASE_URL": database_url or ""},
    )
    metrics = psutil.Process(process.pid)
    try:
        if process.stdout is None:
            raise RuntimeError("Missing Server port pipe")
        port = await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), timeout=300)
        if not port.strip().isdigit():
            raise RuntimeError(f"Server startup failed; inspect {output / 'server.log'}")
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port.strip()}",
            trust_env=False,
            timeout=60,
            limits=httpx.Limits(max_connections=64),
        ) as client:
            for _ in range(600):
                if process.poll() is not None:
                    raise RuntimeError("Server exited before readiness")
                try:
                    response = await client.get("/health/ready")
                    if response.status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.1)
            else:
                raise RuntimeError("Server readiness deadline exceeded")
            response = await client.post(
                "/v1/scopes",
                json={"title": "Lexical load", "summary": "Disposable benchmark", "idempotency_key": "lexical-load"},
            )
            response.raise_for_status()
            scope = response.json()["scope_id"]
            base = f"/v1/scopes/{scope}/artifacts"
            expected = {}
            rows = []

            async def measure(name, concurrency, count, operation):
                latencies, failures = [], []
                index = iter(range(count))
                before = metrics.cpu_times()
                rss = [metrics.memory_info().rss]
                running = True

                async def sample():
                    while running:
                        rss.append(metrics.memory_info().rss)
                        await asyncio.sleep(0.05)

                async def worker():
                    for i in index:
                        start = time.perf_counter()
                        try:
                            await operation(i)
                        except Exception as error:
                            failures.append({"index": i, "error": str(error)[:300]})
                        latencies.append((time.perf_counter() - start) * 1000)

                sampler = asyncio.create_task(sample())
                start = time.perf_counter()
                try:
                    await asyncio.gather(*(worker() for _ in range(concurrency)))
                    elapsed = time.perf_counter() - start
                finally:
                    running = False
                    await sampler
                after = metrics.cpu_times()
                row = {
                    "name": name,
                    "concurrency": concurrency,
                    "requests": count,
                    "elapsed_s": elapsed,
                    "successful_rps": (count - len(failures)) / elapsed,
                    "p50_ms": statistics.median(latencies),
                    "p95_ms": percentile(latencies, 0.95),
                    "p99_ms": percentile(latencies, 0.99),
                    "server_cpu_s": after.user + after.system - before.user - before.system,
                    "server_peak_rss_mib": max(rss) / 1048576,
                    "errors": failures,
                    "latencies_ms": latencies,
                }
                rows.append(row)
                write_json(
                    output / "http.json",
                    {"rows": rows, "database_bytes": database.stat().st_size if database.exists() else None},
                )
                print(
                    f"{output.name} {name}: {row['successful_rps']:.1f} req/s, p95 {row['p95_ms']:.1f} ms, errors {len(failures)}",
                    flush=True,
                )
                if failures:
                    raise RuntimeError(f"Correctness gate failed in {name}")

            for family in ("atomic-memory", "topic-memory"):

                async def insert(i, family=family):
                    marker = f"lexicalmarker{i:06d}"
                    if family == "atomic-memory":
                        content = {"kind": "fact", "text": marker + " " + (ZH * 15)[:512]}
                    else:
                        content = {"title": marker, "summary": ZH, "detail": marker + "\n" + (ZH * 100)[:4096]}
                    response = await client.post(base, json={"family": family, "content": content})
                    response.raise_for_status()
                    expected[family, i] = response.json()["artifact_id"]

                await insert(documents)  # Untimed first-use initialization for this family.
                await measure(f"{family}_write", 1, documents, insert)

            for family in ("atomic-memory", "topic-memory"):

                async def search(i, family=family):
                    number = i % documents
                    response = await client.post(
                        f"{base}/{family}/search",
                        json={"query": f"lexicalmarker{number:06d}", "mode": "text", "limit": 10},
                    )
                    response.raise_for_status()
                    results = response.json()["results"]
                    if not results or results[0]["artifact_id"] != expected[family, number]:
                        raise RuntimeError("Search did not return the exact stored marker")

                # Warm each path before measuring; every timed response is also checked.
                await search(0)
                for concurrency in (1, 8, 32):
                    await measure(f"{family}_search_c{concurrency}", concurrency, requests, search)

            for family in ("atomic-memory", "topic-memory"):
                known = {identifier for (kind, _), identifier in expected.items() if kind == family}

                async def broad_search(_i, family=family, known=known):
                    response = await client.post(
                        f"{base}/{family}/search", json={"query": "数据库查询", "mode": "text", "limit": 10}
                    )
                    response.raise_for_status()
                    found = [item["artifact_id"] for item in response.json()["results"]]
                    if len(found) != min(10, documents + 1) or len(set(found)) != len(found) or not set(found) <= known:
                        raise RuntimeError("Broad Chinese search returned missing or unexpected records")

                await broad_search(0)
                await measure(f"{family}_broad_chinese_c8", 8, requests, broad_search)

            write_json(
                output / "identities.json",
                {
                    "scope": scope,
                    "artifacts": [
                        {"family": family, "number": number, "artifact_id": identifier}
                        for (family, number), identifier in expected.items()
                    ],
                },
            )

            async def mixed(i):
                if i % 5:
                    response = await client.post(
                        f"{base}/atomic-memory/search",
                        json={"query": f"lexicalmarker{i % documents:06d}", "mode": "text", "limit": 10},
                    )
                    response.raise_for_status()
                    if response.json()["results"][0]["artifact_id"] != expected["atomic-memory", i % documents]:
                        raise RuntimeError("Mixed search identity mismatch")
                else:
                    response = await client.post(
                        base,
                        json={
                            "family": "atomic-memory",
                            "content": {"kind": "fact", "text": f"mixedmarker{i:06d} " + ZH * 10},
                        },
                    )
                    response.raise_for_status()

            await measure("atomic_mixed_80read_20write_c8", 8, requests, mixed)
            return {"rows": rows, "database_bytes": database.stat().st_size if database.exists() else None}
    finally:
        process.terminate()
        try:
            await asyncio.to_thread(process.wait, timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        log.close()


@contextmanager
def disposable_database(env_file):
    if env_file is None:
        yield None
        return
    from dotenv import dotenv_values
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    values = dotenv_values(env_file)
    url = values.get("POWERCONTEXT_SERVER_DATABASE_URL")
    if not url:
        raise ValueError("Configuration must supply POWERCONTEXT_SERVER_DATABASE_URL")
    source = make_url(url)
    name = "pc_lexical_bench_" + uuid.uuid4().hex[:16]
    engine = create_engine(
        source.set(drivername="mysql+pymysql", database=None),
        isolation_level="AUTOCOMMIT",
        connect_args={"connect_timeout": 10},
    )
    created = False
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4")
        created = True
        yield source.set(database=name).render_as_string(hide_password=False)
    finally:
        if created:
            with engine.connect() as connection:
                connection.exec_driver_sql(f"DROP DATABASE `{name}`")
        engine.dispose()


def compare(args):
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    checkouts = {"master": args.baseline.resolve(), "rust": args.candidate.resolve()}
    metadata = {
        "platform": platform.platform(),
        "load_average_at_start": os.getloadavg(),
        "backend": "oceanbase" if args.database_env_file else "sqlite",
        "cpu_affinity": sorted(os.sched_getaffinity(0)),
        "rounds": args.rounds,
        "documents_per_family": args.documents,
        "requests_per_scenario": args.requests,
        "corpus_sha256": hashlib.sha256((ZH + EN + MIXED).encode()).hexdigest(),
        "checkouts": {},
    }
    for label, root in checkouts.items():
        metadata["checkouts"][label] = {
            "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip(),
            "diff_sha256": hashlib.sha256(subprocess.check_output(["git", "diff", "HEAD"], cwd=root)).hexdigest(),
        }
    write_json(output / "metadata.json", metadata)
    results: list[dict[str, Any]] = []
    for round_number in range(args.rounds):
        labels = ("master", "rust") if round_number % 2 == 0 else ("rust", "master")
        for label in labels:
            directory = output / f"round-{round_number + 1}-{label}"
            directory.mkdir()
            python = checkouts[label] / ".venv/bin/python"
            completed = subprocess.run(
                [str(python), str(Path(__file__).resolve()), "--micro"],
                cwd=checkouts[label],
                text=True,
                capture_output=True,
                check=True,
            )
            (directory / "micro.stderr").write_text(completed.stderr)
            micro_result = json.loads(completed.stdout)
            write_json(directory / "micro.json", micro_result)
            with disposable_database(args.database_env_file) as database_url:
                http_result = asyncio.run(http_run(python, directory, args.documents, args.requests, database_url))
            results.append({"round": round_number + 1, "side": label, "micro": micro_result, "http": http_result})
            write_json(output / "results.json", results)
    baseline = [row for row in results if row["side"] == "master"]
    candidate = [row for row in results if row["side"] == "rust"]
    for left, right in zip(baseline, candidate, strict=True):
        for old, new in zip(left["micro"]["rows"], right["micro"]["rows"], strict=True):
            if old["output_sha256"] != new["output_sha256"]:
                raise RuntimeError(f"Cross-branch output mismatch: {old['name']}")
    summary = []
    for kind, metric in (("micro", "median_ms"), ("http", "successful_rps")):
        for i, row in enumerate(baseline[0][kind]["rows"]):
            old = statistics.median(r[kind]["rows"][i][metric] for r in baseline)
            new = statistics.median(r[kind]["rows"][i][metric] for r in candidate)
            summary.append({
                "kind": kind,
                "name": row["name"],
                "metric": metric,
                "master": old,
                "rust": new,
                "speedup": old / new if kind == "micro" else new / old,
            })
    write_json(output / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database-env-file", type=Path, help="Use a disposable OceanBase database from this configuration"
    )
    parser.add_argument("--micro", action="store_true")
    parser.add_argument("--serve", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--documents", type=int, default=128)
    parser.add_argument("--requests", type=int, default=240)
    arguments = parser.parse_args()
    if arguments.micro:
        micro()
    elif arguments.serve:
        serve(arguments.serve)
    else:
        if not all((arguments.baseline, arguments.candidate, arguments.output)):
            parser.error("--baseline, --candidate and --output are required")
        if min(arguments.rounds, arguments.documents, arguments.requests) < 1:
            parser.error("rounds, documents and requests must be positive")
        compare(arguments)
