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


"""Receive the host's local marker result and optional text file tool output."""

import json
import os
import sys
from contextlib import suppress
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> None:
    """Capture failures must never alter a Codex tool result."""
    if os.environ.get("POWERCONTEXT_CODEX_CAPTURE_MODE") != "intent":
        return
    with suppress(Exception):
        from intent_capture import finish, observe
        from settings import CodexPluginSettings

        payload = json.loads(sys.stdin.buffer.read())
        settings = CodexPluginSettings()
        if settings.capture_mode == "intent":
            if payload.get("hook_event_name") == "Interrupt":
                finish(payload, settings)
            else:
                observe(payload, settings)


if __name__ == "__main__":
    main()
