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

from pc_knowledge_base.parser_contract import ParsedDocument

from evaluation.knowledge_base.__main__ import parse_document, score_parse
from evaluation.knowledge_base.fixtures import generate


def test_parse_scoring_rejects_text_moved_between_locators():
    files, expected = generate()
    name = "service.md"
    document = parse_document(files[name], name)
    assert isinstance(document, ParsedDocument)
    heading, paragraph = document.blocks
    misplaced = document.model_copy(
        update={
            "blocks": (
                heading.model_copy(update={"text": "# Maintenance Check"}),
                paragraph.model_copy(update={"text": "fan bearings."}),
            ),
        },
    )

    assert score_parse({name: document}, expected)
    assert not score_parse({name: misplaced}, expected)
