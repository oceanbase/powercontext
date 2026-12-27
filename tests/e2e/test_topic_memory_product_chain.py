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

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from tests.e2e.topic_memory_product import harness
from tests.e2e.topic_memory_product.common import (
    FakeInference,
    run_e0,
    start_loopback_server,
)


def test_r8_e0_runs_the_complete_hermetic_topic_product_chain(tmp_path: Path) -> None:
    report = run_e0(tmp_path / "r8-e0")

    assert report["status"] == "PASS"
    assert report["worker_failures"] == []
    chain = cast(dict[str, Any], report["chain"])
    assert isinstance(chain, dict)
    assert chain["flush"]["returned_before_generation_completed"] is True
    assert chain["search"]["mode"] == "hybrid"
    assert chain["prepared_context"]["full_detail_absent"] is True
    assert chain["mcp"]["tools"] == ["search_topic_memory", "get_topic_memory"]
    cleanup = cast(dict[str, Any], report["cleanup"])
    assert cleanup == {
        "powercontext_port_closed": True,
        "fake_provider_port_closed": True,
        "temporary_runtime_removed": True,
    }
    assert not any(path.name.startswith(".runtime-") for path in (tmp_path / "r8-e0").iterdir())


def test_e2_configured_provider_runs_hybrid_and_controlled_fallback(
    tmp_path: Path,
) -> None:
    provider = start_loopback_server(FakeInference().app())
    try:
        config, unavailable = harness._real_embedding_config({
            "POWERCONTEXT_R8_EMBEDDING_MODEL": "openai:r8-configured-embedding",
            "POWERCONTEXT_R8_EMBEDDING_PROFILE_ID": "r8-configured-embedding-4-unit",
            "POWERCONTEXT_R8_EMBEDDING_DIMENSION": "4",
            "POWERCONTEXT_R8_EMBEDDING_BASE_URL": f"{provider.base_url}/v1",
            "POWERCONTEXT_R8_EMBEDDING_HEADERS_JSON": '{"Authorization":"Bearer r8-test"}',
        })
        assert unavailable is None
        assert config is not None

        report = harness.run_e2(
            tmp_path / "r8-e2",
            config=config,
            e1_status="PASS",
            # This covers cold worker startup and publication; the provider
            # request retains its separate 10-second deadline in run_e2.
            generation_timeout=60,
        )
    finally:
        provider.stop()

    assert report["status"] == "PASS"
    hybrid = cast(dict[str, Any], report["hybrid_chain"])
    assert hybrid["search"]["mode"] == "hybrid"
    fallback = cast(dict[str, Any], report["controlled_fallback"])
    assert fallback["search_mode"] == "fts"
    assert fallback["exact_ref"] == hybrid["search"]["exact_ref"]
    assert fallback["signal"] == {
        "event": "topic_memory.search.embedding_fallback",
        "mode": "fts",
        "error_code": "inference_unavailable",
    }
