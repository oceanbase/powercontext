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

"""Print interpreter identity for the Unicode compatibility matrix."""

import hashlib
import platform
import sys
import sysconfig

print("executable:", sys.executable)
print("version:", sys.version.replace("\n", " "))
print("version_info:", sys.version_info[:])
print("implementation:", sys.implementation.name)
print("platform:", platform.platform())
print("sysconfig_platform:", sysconfig.get_platform())
print("maxunicode:", sys.maxunicode)
try:
    import unicodedata

    print("unicodedata_version:", unicodedata.unidata_version)
except Exception as exc:  # pragma: no cover - defensive
    print("unicodedata_error:", type(exc).__name__, str(exc))
print("byteorder:", sys.byteorder)
print("abi_flags:", getattr(sys, "abiflags", None))
with open(sys.executable, "rb") as handle:
    print("exe_sha256:", hashlib.sha256(handle.read()).hexdigest())
