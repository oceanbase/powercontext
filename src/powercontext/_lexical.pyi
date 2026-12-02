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

UNICODE_VERSION: str

def analyze_text(value: str) -> str: ...
def analyze_terms(value: str) -> list[tuple[str, int, int]]: ...
def normalize_text(value: str) -> str: ...
def normalize_with_spans(value: str) -> tuple[str, list[tuple[int, int]]]: ...
