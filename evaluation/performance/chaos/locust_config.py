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

"""Native Locust ``.conf`` option registry and parser for PowerContext drills.

Preset files under ``configs/*.conf`` are standard Locust configuration files
understood directly by ``locust --config``. PowerContext knobs are declared as
native ``--pc-*`` Locust CLI arguments via ``events.init_command_line_parser``
so a preset works identically standalone or via ``python -m evaluation.performance.chaos``.
"""

from __future__ import annotations

import argparse
import configparser
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import DEFAULT_SEED, FAMILIES
from .fault import FAULT_PROFILES
from .provider import PROVIDER_MODES, SYNTHETIC_DEPTHS

CONFIGS_DIR = Path(__file__).resolve().parent / "configs"

AUTH_MODES = ("disabled", "enforced")
ATOMIC_MODES = ("per_candidate", "one_pass")
FLUSH_MODES = ("window", "never", "per-source")
ROLE_MODES = ("all", "split")


@dataclass(frozen=True, slots=True)
class LocustOption:
    """One ``--pc-*`` option registered on Locust's native argument parser."""

    flag: str
    kind: str  # "int" | "float" | "str" | "bool"
    default: Any
    help: str
    choices: tuple[str, ...] | None = None

    @property
    def key(self) -> str:
        return self.flag.lstrip("-")

    @property
    def attr(self) -> str:
        return self.key.replace("-", "_")


PC_OPTIONS: tuple[LocustOption, ...] = (
    LocustOption("--pc-seed", "int", DEFAULT_SEED, "Deterministic RNG seed for seeding and user traffic"),
    LocustOption("--pc-seed-scopes", "int", 16, "Total pre-seeded scopes (hot + clean background scopes)"),
    LocustOption("--pc-hot-scopes", "int", 4, "Active hot scopes receiving memories, tags, and live traffic"),
    LocustOption("--pc-seed-memories-per-hot-scope", "int", 20, "Pre-seeded atomic memories per hot scope"),
    LocustOption("--pc-seed-tags-per-memory", "int", 4, "Tags attached to each pre-seeded memory"),
    LocustOption("--pc-references-per-scope", "int", 2, "Cross-scope context_references per hot scope"),
    LocustOption("--pc-auth-mode", "str", "disabled", "Server Access mode", choices=AUTH_MODES),
    LocustOption("--pc-identities", "int", 8, "Multi-Bearer worker identities when auth is enforced"),
    LocustOption("--pc-seed-authz-bindings", "int", 16, "Extra Authz bindings seeded when auth is enforced"),
    LocustOption("--pc-families", "str", ",".join(FAMILIES), "Comma-separated artifact processing families"),
    LocustOption("--pc-workers", "int", 4, "Max processing workers per artifact family"),
    LocustOption("--pc-window-size", "int", 8, "Source window limit for memory and topic-memory processing"),
    LocustOption("--pc-atomic-mode", "str", "per_candidate", "Atomic memory processing mode", choices=ATOMIC_MODES),
    LocustOption("--pc-flush-mode", "str", "window", "Flush policy: window, never, or per-source", choices=FLUSH_MODES),
    LocustOption("--pc-provider-mode", "str", "synthetic", "Provider mode", choices=PROVIDER_MODES),
    LocustOption("--pc-provider-depth", "str", "deep", "Synthetic provider depth", choices=SYNTHETIC_DEPTHS),
    LocustOption("--pc-cassette-path", "str", "", "Cassette JSONL path for record/replay provider modes"),
    LocustOption("--pc-upstream-url", "str", "", "Upstream OpenAI base URL when pc-provider-mode = record"),
    LocustOption("--pc-embedding-dimension", "int", 384, "Synthetic embedding vector dimension"),
    LocustOption("--pc-provider-llm-ms", "float", 0.0, "Synthetic baseline LLM response latency in milliseconds"),
    LocustOption("--pc-provider-embed-ms", "float", 0.0, "Synthetic baseline embedding latency in milliseconds"),
    LocustOption("--pc-candidates-per-window", "int", 2, "Synthetic atomic candidates emitted per window"),
    LocustOption("--pc-topics-per-window", "int", 2, "Synthetic disjoint topic probes/plans per window"),
    LocustOption("--pc-fault-profile", "str", "none", "Optional HTTP fault profile", choices=FAULT_PROFILES),
    LocustOption("--pc-kill-worker", "bool", False, "SIGKILL one spawned Server worker during steady load"),
    LocustOption("--pc-db-latency-ms", "int", 0, "Optional DB latency in ms via Toxiproxy during steady load"),
    LocustOption("--pc-toxiproxy-url", "str", "", "Toxiproxy admin API URL when pc-db-latency-ms > 0"),
    LocustOption("--pc-toxiproxy-name", "str", "powercontext", "Toxiproxy proxy name for DB latency injection"),
    LocustOption("--pc-dream-enabled", "bool", True, "Enable Dream processing and live Dream trigger tasks"),
    LocustOption("--pc-role-mode", "str", "all", "Server deployment role mode", choices=ROLE_MODES),
    LocustOption("--pc-drain-timeout-seconds", "float", 60.0, "Seconds to wait for hot scopes to drain after Locust"),
    LocustOption("--pc-manifest", "str", "", "Path to seed_manifest.json generated by the seeder"),
    LocustOption("--pc-token-file", "str", "", "Path to 0600 tokens.json when Multi-Bearer auth is enforced"),
    LocustOption("--pc-phase-file", "str", "", "Path to the runner's atomic phase file"),
    LocustOption("--pc-output-dir", "str", "", "Directory where Locust users write sidecar JSONL telemetry"),
    LocustOption("--pc-background-url", "str", "", "Optional split-role background metrics URL"),
)

_OPTIONS_BY_KEY: dict[str, LocustOption] = {opt.key: opt for opt in PC_OPTIONS}
_LOCUST_CLI_FLAGS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("--users", {"type": int, "help": "override Locust --users"}),
    ("--spawn-rate", {"type": float, "help": "override Locust --spawn-rate"}),
    ("--run-time", {"type": str, "help": "override Locust --run-time (e.g. 30s)"}),
    ("--tags", {"nargs": "+", "help": "override Locust --tags"}),
    ("--exclude-tags", {"nargs": "+", "help": "override Locust --exclude-tags"}),
)


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"invalid boolean value: {value!r}")  # noqa: TRY003


_CONVERTERS = {"bool": _parse_bool, "int": int, "float": float, "str": str}


def register_locust_options(parser: Any, *, suppress_defaults: bool = False) -> None:
    """Register all ``--pc-*`` options on Locust's parser or the runner's CLI parser."""
    for opt in PC_OPTIONS:
        kwargs: dict[str, Any] = {
            "type": _CONVERTERS[opt.kind],
            "default": argparse.SUPPRESS if suppress_defaults else opt.default,
            "help": opt.help,
        }
        if opt.choices is not None:
            kwargs["choices"] = opt.choices
        parser.add_argument(opt.flag, **kwargs)


def register_locust_override_flags(parser: argparse.ArgumentParser) -> None:
    """Register standard Locust runtime override flags (``--users``, ``--tags``, etc.)."""
    for flag, spec in _LOCUST_CLI_FLAGS:
        parser.add_argument(flag, default=argparse.SUPPRESS, **spec)


def available_locust_configs() -> tuple[str, ...]:
    """Return sorted preset names under ``configs/``."""
    return tuple(sorted(p.stem for p in CONFIGS_DIR.glob("*.conf")))


def resolve_locust_config(ref: str | Path) -> Path:
    """Resolve a preset name in ``configs/`` or an explicit ``.conf`` file path."""
    path = Path(ref)
    if path.is_file():
        return path.resolve()
    name = path.name if path.suffix == ".conf" else f"{ref}.conf"
    candidate = CONFIGS_DIR / name
    if candidate.is_file():
        return candidate.resolve()
    available = ", ".join(available_locust_configs())
    raise FileNotFoundError(f"Locust config not found: {ref} (available presets: {available})")  # noqa: TRY003


def _unquote(raw: str) -> str:
    text = raw.strip()
    return text[1:-1] if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'} else text


def _decode_conf_value(raw: str) -> Any:
    text = raw.strip()
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        return [_unquote(item) for item in inner.split(",") if item.strip()] if inner else []
    return _unquote(text)


def _coerce_option(source: str | Path, opt: LocustOption, value: Any) -> Any:
    coerced = _CONVERTERS[opt.kind](value)
    if opt.choices is not None and coerced not in opt.choices:
        raise ValueError(f"{source}: invalid value {coerced!r} for {opt.key} (choices: {opt.choices})")  # noqa: TRY003
    return coerced


def _validate_parsed(source: str | Path, parsed: dict[str, Any]) -> dict[str, Any]:
    families = tuple(f.strip() for f in str(parsed["pc_families"]).split(",") if f.strip())
    if not families or any(f not in FAMILIES for f in families) or len(set(families)) != len(families):
        raise ValueError(f"{source}: pc-families must list unique supported families from {FAMILIES}")  # noqa: TRY003
    parsed["families"] = families
    if parsed["pc_seed_scopes"] < 1 or parsed["pc_hot_scopes"] < 1:
        raise ValueError(f"{source}: pc-seed-scopes and pc-hot-scopes must be >= 1")  # noqa: TRY003
    if parsed["pc_hot_scopes"] > parsed["pc_seed_scopes"]:
        raise ValueError(f"{source}: pc-hot-scopes cannot exceed pc-seed-scopes")  # noqa: TRY003
    if parsed["pc_workers"] < 1 or parsed["pc_window_size"] < 1:
        raise ValueError(f"{source}: pc-workers and pc-window-size must be >= 1")  # noqa: TRY003
    if parsed["pc_provider_mode"] in {"record", "replay"} and not str(parsed["pc_cassette_path"]).strip():
        raise ValueError(f"{source}: pc-provider-mode={parsed['pc_provider_mode']} requires pc-cassette-path")  # noqa: TRY003
    if parsed["pc_provider_mode"] == "record" and not str(parsed["pc_upstream_url"]).strip():
        raise ValueError(f"{source}: pc-provider-mode=record requires pc-upstream-url")  # noqa: TRY003
    if parsed["pc_db_latency_ms"] < 0:
        raise ValueError(f"{source}: pc-db-latency-ms must be >= 0")  # noqa: TRY003
    if parsed["pc_db_latency_ms"] > 0 and not str(parsed["pc_toxiproxy_url"]).strip():
        raise ValueError(f"{source}: pc-db-latency-ms > 0 requires pc-toxiproxy-url")  # noqa: TRY003
    return parsed


def parse_locust_conf(path: Path) -> dict[str, Any]:
    """Parse a standard Locust ``.conf`` file into typed ``pc_*`` defaults and Locust keys."""
    cp = configparser.ConfigParser(inline_comment_prefixes=("#", ";"), interpolation=None)
    try:
        cp.read_string("[DEFAULT]\n" + path.read_text(encoding="utf-8"))
    except configparser.Error as error:
        raise ValueError(f"{path}: invalid Locust .conf syntax: {error}") from error  # noqa: TRY003

    raw_values = {key.strip().lstrip("-"): _decode_conf_value(val) for key, val in cp["DEFAULT"].items()}
    parsed: dict[str, Any] = {opt.attr: opt.default for opt in PC_OPTIONS}
    parsed["locust"] = {key: value for key, value in raw_values.items() if key not in _OPTIONS_BY_KEY}
    for key, value in raw_values.items():
        if (opt := _OPTIONS_BY_KEY.get(key)) is not None:
            parsed[opt.attr] = _coerce_option(path, opt, value)
    return _validate_parsed(path, parsed)


def _override_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    register_locust_override_flags(parser)
    register_locust_options(parser, suppress_defaults=True)
    return parser


def apply_cli_overrides(
    parsed: dict[str, Any],
    extra_args: list[str] | tuple[str, ...],
    *,
    explicit_overrides: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Resolve effective ``--pc-*`` and native Locust CLI overrides once for Server and Locust."""
    effective = dict(parsed)
    effective["locust"] = dict(parsed.get("locust", {}))
    forwarded = list(extra_args)

    if forwarded:
        try:
            ns, _ = _override_parser().parse_known_args(forwarded)
        except argparse.ArgumentError as error:
            raise ValueError(str(error)) from error
        for attr, value in vars(ns).items():
            key = attr.replace("_", "-")
            if key in _OPTIONS_BY_KEY:
                effective[attr] = value
            else:
                effective["locust"][key] = value if isinstance(value, list) else str(value)

    for attr, value in (explicit_overrides or {}).items():
        if value is None:
            continue
        key = attr.replace("_", "-")
        if (opt := _OPTIONS_BY_KEY.get(key)) is not None:
            coerced = _coerce_option("cli", opt, value)
            effective[attr] = coerced
            flag_str = str(coerced).lower() if opt.kind == "bool" else str(coerced)
            forwarded.extend([opt.flag, flag_str])
        else:
            effective[attr] = value

    return _validate_parsed("cli", effective), forwarded
