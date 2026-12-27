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

"""OpenBLAS defaults for processes PowerContext owns."""

import os


def set_default_openblas_threads() -> None:
    """Use one OpenBLAS thread unless the operator configured its thread count."""
    # OpenBLAS also accepts these settings; a more specific default could mask them.
    if not any(name in os.environ for name in ("OPENBLAS_DEFAULT_NUM_THREADS", "GOTO_NUM_THREADS", "OMP_NUM_THREADS")):
        os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
