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

"""Independent workload, provider, fault, and phase axes and named experiments."""

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from . import DEFAULT_SEED, POISON_MARKER

FAMILIES = ("topic-memory", "memory", "experience", "profile")
PROVIDER_MODES = ("synthetic", "record", "replay")
SYNTHETIC_DEPTHS = ("deep", "shallow")
FAULT_PROFILES = (
    "none",
    "output_truncated",
    "malformed_json",
    "slow_rt_by_input_size",
    "burst_429_503",
    "mixed_poison_pill",
)
WORKLOAD_MODES = ("locust", "scripted")


def _integer(name: str, value: int, *, minimum: int | None = None, maximum: int | None = None) -> None:
    if type(value) is not int or (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
        raise ValueError(f"invalid integer: {name}")  # noqa: TRY003


def _number(name: str, value: float, *, minimum: float = 0, maximum: float = float("inf")) -> None:
    if type(value) not in (float, int) or not minimum <= value <= maximum or value == float("inf"):
        raise ValueError(f"invalid number: {name}")  # noqa: TRY003


def _positive(name: str, value: float) -> None:
    _number(name, value)
    if value == 0:
        raise ValueError(f"{name} must be positive")  # noqa: TRY003


def _text(name: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be nonempty text")  # noqa: TRY003


def _boolean(name: str, value: bool) -> None:
    if type(value) is not bool:
        raise ValueError(f"{name} must be boolean")  # noqa: TRY003


def _optional_path(name: str, value: Path | None) -> None:
    if value is not None and not isinstance(value, Path):
        raise ValueError(f"{name} must be a Path")  # noqa: TRY003


def _http_url(name: str, value: str) -> None:
    _text(name, value)
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not url.hostname or url.username is not None or url.query or url.fragment:
        raise ValueError(f"{name} must be an HTTP(S) base URL without credentials, query, or fragment")  # noqa: TRY003


@dataclass(frozen=True, slots=True)
class WorkloadSpec:
    mode: Literal["locust", "scripted"] = "locust"
    seed: int = DEFAULT_SEED
    agents: int = 2
    scopes_per_agent: int = 2
    sources_per_scope: int = 4
    spawn_rate: float = 20.0
    workers: int = 2
    window_size: int = 4
    families: tuple[str, ...] = FAMILIES
    poison_ratio: float = 0.0
    poison_marker: str = POISON_MARKER
    corpus_dir: Path | None = None
    seed_tasks: bool = False

    def __post_init__(self) -> None:
        if self.mode not in WORKLOAD_MODES:
            raise ValueError("unknown workload mode")  # noqa: TRY003
        _integer("seed", self.seed)
        for name in ("agents", "scopes_per_agent", "sources_per_scope", "workers", "window_size"):
            _integer(name, getattr(self, name), minimum=1)
        _positive("spawn_rate", self.spawn_rate)
        _number("poison_ratio", self.poison_ratio, maximum=1)
        _text("poison_marker", self.poison_marker)
        _optional_path("corpus_dir", self.corpus_dir)
        _boolean("seed_tasks", self.seed_tasks)
        if (
            not isinstance(self.families, tuple)
            or not self.families
            or not all(isinstance(family, str) and family in FAMILIES for family in self.families)
            or len(set(self.families)) != len(self.families)
        ):
            raise ValueError("families must be a nonempty tuple of unique supported artifact families")  # noqa: TRY003


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    mode: Literal["synthetic", "record", "replay"] = "synthetic"
    depth: Literal["deep", "shallow"] = "deep"
    cassette_path: Path | None = None
    upstream_url: str | None = field(default=None, repr=False)
    embedding_dimension: int = 384

    def __post_init__(self) -> None:
        if self.mode not in PROVIDER_MODES or self.depth not in SYNTHETIC_DEPTHS:
            raise ValueError("unknown provider mode or synthetic depth")  # noqa: TRY003
        _optional_path("cassette_path", self.cassette_path)
        if self.upstream_url is not None:
            _http_url("upstream_url", self.upstream_url)
        if self.mode in ("record", "replay") and self.cassette_path is None:
            raise ValueError("record and replay require a cassette path")  # noqa: TRY003
        if self.mode == "record" and self.upstream_url is None:
            raise ValueError("record requires an upstream URL")  # noqa: TRY003
        _integer("embedding_dimension", self.embedding_dimension, minimum=1, maximum=8192)


@dataclass(frozen=True, slots=True)
class _HTTPFaultSpec:
    profile: Literal[
        "none", "output_truncated", "malformed_json", "slow_rt_by_input_size", "burst_429_503", "mixed_poison_pill"
    ] = "none"
    truncate_above_bytes: int = 0
    slow_ms_per_kib: float = 20.0
    slow_max_ms: float = 1_000.0
    burst_every: int = 10
    burst_length: int = 3
    poison_marker: str = POISON_MARKER

    def __post_init__(self) -> None:
        if self.profile not in FAULT_PROFILES:
            raise ValueError("unknown fault profile")  # noqa: TRY003
        _integer("truncate_above_bytes", self.truncate_above_bytes, minimum=0)
        _number("slow_ms_per_kib", self.slow_ms_per_kib)
        _number("slow_max_ms", self.slow_max_ms)
        _integer("burst_every", self.burst_every, minimum=1)
        _integer("burst_length", self.burst_length, minimum=1, maximum=self.burst_every)
        _text("poison_marker", self.poison_marker)


@dataclass(frozen=True, slots=True)
class FaultSpec(_HTTPFaultSpec):
    kill_worker: bool = False
    db_latency_ms: int = 0
    toxiproxy_url: str | None = None
    toxiproxy_name: str = "powercontext"

    def __post_init__(self) -> None:
        super(FaultSpec, self).__post_init__()
        _boolean("kill_worker", self.kill_worker)
        _integer("db_latency_ms", self.db_latency_ms, minimum=0)
        if self.toxiproxy_url is not None:
            _http_url("toxiproxy_url", self.toxiproxy_url)
        _text("toxiproxy_name", self.toxiproxy_name)


@dataclass(frozen=True, slots=True)
class PhaseSpec:
    warmup_seconds: float = 10.0
    fault_seconds: float = 12.0
    drain_timeout_seconds: float = 35.0
    drain_poll_interval_seconds: float = 1.0

    def __post_init__(self) -> None:
        for name in ("warmup_seconds", "fault_seconds", "drain_timeout_seconds", "drain_poll_interval_seconds"):
            _positive(name, getattr(self, name))


@dataclass(frozen=True, slots=True)
class OracleSpec:
    expect_ready_200: bool = True
    expect_drain: bool = True
    expect_searchable: bool = True
    expect_fault_observed: bool = True
    allow_fault_http_503: bool = True

    def __post_init__(self) -> None:
        for name in (
            "expect_ready_200",
            "expect_drain",
            "expect_searchable",
            "expect_fault_observed",
            "allow_fault_http_503",
        ):
            _boolean(name, getattr(self, name))


@dataclass(frozen=True, slots=True)
class ExperimentSpec:
    name: str = "control"
    workload: WorkloadSpec = field(default_factory=WorkloadSpec)
    provider: ProviderSpec = field(default_factory=ProviderSpec)
    fault: FaultSpec = field(default_factory=FaultSpec)
    phases: PhaseSpec = field(default_factory=PhaseSpec)
    oracle: OracleSpec = field(default_factory=OracleSpec)
    role_mode: Literal["all", "split"] = "all"
    database_url: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        _text("name", self.name)
        for name, spec_type in (
            ("workload", WorkloadSpec),
            ("provider", ProviderSpec),
            ("fault", FaultSpec),
            ("phases", PhaseSpec),
            ("oracle", OracleSpec),
        ):
            if not isinstance(getattr(self, name), spec_type):
                raise TypeError(f"invalid experiment axis: {name}")  # noqa: TRY003
        if self.role_mode not in ("all", "split"):
            raise ValueError("unknown Server role mode")  # noqa: TRY003
        if self.database_url is not None:
            _text("database_url", self.database_url)
        if self.role_mode == "split" and not self.database_url:
            raise ValueError("split roles require a database URL")  # noqa: TRY003
        if self.fault.db_latency_ms > 0 and not (self.fault.toxiproxy_url and self.database_url):
            raise ValueError("DB latency requires both a Toxiproxy URL and a database URL")  # noqa: TRY003


_CONTROL = ExperimentSpec(oracle=OracleSpec(expect_fault_observed=False))
_WINDOW_10 = ExperimentSpec(
    name="scale-window10-60w",
    workload=WorkloadSpec(
        agents=30,
        scopes_per_agent=5,
        sources_per_scope=6,
        workers=60,
        window_size=10,
        families=("topic-memory", "memory"),
    ),
    fault=FaultSpec(
        profile="slow_rt_by_input_size", truncate_above_bytes=9000, slow_ms_per_kib=40.0, slow_max_ms=15000.0
    ),
)
PRESETS: dict[str, ExperimentSpec] = {
    "control": _CONTROL,
    "truncation": ExperimentSpec(name="truncation", fault=FaultSpec(profile="output_truncated")),
    "malformed": ExperimentSpec(name="malformed", fault=FaultSpec(profile="malformed_json")),
    "slow-input": ExperimentSpec(name="slow-input", fault=FaultSpec(profile="slow_rt_by_input_size")),
    "burst-429-503": ExperimentSpec(name="burst-429-503", fault=FaultSpec(profile="burst_429_503")),
    "poison-pill": ExperimentSpec(
        name="poison-pill", workload=WorkloadSpec(poison_ratio=0.3), fault=FaultSpec(profile="mixed_poison_pill")
    ),
    "kill-worker": ExperimentSpec(name="kill-worker", fault=FaultSpec(kill_worker=True)),
    # Supply a recorded cassette here or override this path for the run.
    "replay-regression": replace(
        _CONTROL,
        name="replay-regression",
        workload=WorkloadSpec(mode="scripted", agents=1, scopes_per_agent=1, sources_per_scope=2),
        provider=ProviderSpec(mode="replay", cassette_path=Path("regression.jsonl")),
    ),
    "scale-topic-60w": ExperimentSpec(
        name="scale-topic-60w",
        workload=WorkloadSpec(
            agents=40, scopes_per_agent=5, sources_per_scope=6, workers=60, window_size=10, families=("topic-memory",)
        ),
        fault=FaultSpec(profile="output_truncated"),
    ),
    "scale-window10-60w": _WINDOW_10,
    "scale-window1-60w": replace(
        _WINDOW_10, name="scale-window1-60w", workload=replace(_WINDOW_10.workload, window_size=1)
    ),
    "scale-multi-family-poison": ExperimentSpec(
        name="scale-multi-family-poison",
        workload=WorkloadSpec(
            agents=25, scopes_per_agent=5, sources_per_scope=4, workers=20, window_size=4, poison_ratio=0.3
        ),
        fault=FaultSpec(profile="mixed_poison_pill"),
    ),
}
DEFAULT_ABLATION_SUITE: tuple[ExperimentSpec, ...] = tuple(
    PRESETS[name] for name in ("control", "truncation", "slow-input", "poison-pill", "burst-429-503", "kill-worker")
)
