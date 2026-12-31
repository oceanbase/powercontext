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

"""The documented inference-protection memory budget belongs to each model client.

The protected transport takes one concurrency slot per buffered response, and every model client
owns its own transport. A Server that opens a generation and an embedding client therefore holds
two budgets, not one. The guides must say so, and must keep the figures they quote in step with
the configured defaults, or an operator plans memory against a limit the Server never applies.
"""

from __future__ import annotations

from pathlib import Path

from powercontext.builtin.inference.privacy import InferenceProtectionConfig

_DOCS_ROOT = Path(__file__).resolve().parent.parent / "docs"
_EN_DOC = _DOCS_ROOT / "en" / "docs" / "operate" / "inference-protection.md"
_ZH_DOC = _DOCS_ROOT / "zh" / "docs" / "operate" / "inference-protection.md"
_MEBIBYTE = 1024 * 1024


def _budget_paragraph(doc: Path) -> str:
    """The paragraph that documents the buffered-response budget of a model client."""
    text = doc.read_text(encoding="utf-8")
    assert "max_concurrent_responses" in text, f"{doc.name} does not name the buffered-response limit"
    paragraphs = [paragraph.strip() for paragraph in text.split("\n\n")]
    return next(paragraph for paragraph in paragraphs if "max_concurrent_responses" in paragraph)


def test_the_budget_belongs_to_each_model_client() -> None:
    # The English guide and its Chinese counterpart must both scope the limit to one client.
    assert "each model client" in _budget_paragraph(_EN_DOC)
    assert "每个模型客户端" in _budget_paragraph(_ZH_DOC)


def test_the_documented_budget_matches_the_configured_defaults() -> None:
    config = InferenceProtectionConfig()
    replies = config.max_concurrent_responses
    client_mib = replies * config.max_response_bytes // _MEBIBYTE
    for doc, replies_text in ((_EN_DOC, "responses"), (_ZH_DOC, "个响应")):
        paragraph = _budget_paragraph(doc)
        # One client, and the two clients a generation and an embedding client open together.
        assert f"{replies} {replies_text}" in paragraph
        assert f"{2 * replies} {replies_text}" in paragraph
        assert f"{client_mib} MiB" in paragraph
        assert f"{2 * client_mib} MiB" in paragraph
