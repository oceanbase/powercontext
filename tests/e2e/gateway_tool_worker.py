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

"""Disposable receipt claimant. Read test credentials only from the controller pipe."""

import hashlib
import http.client
import json
import os
import socket
import sys
from pathlib import Path


class Connection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(15)
        self.sock.connect(sys.argv[1])


def main():
    # Distinct Linux kernel boot identities detect two SSH aliases for the same OS.
    boot = Path("/proc/sys/kernel/random/boot_id")
    print(hashlib.sha256(boot.read_bytes()).hexdigest() if boot.exists() else "local", flush=True)
    request = json.loads(sys.stdin.readline())
    client = Connection("localhost", timeout=15)
    try:
        client.request("POST", request["path"], json.dumps(request["body"]), request["headers"])
        response = client.getresponse()
        assert response.status == 200
        receipt = json.loads(response.read())
        if receipt["state"] == "completed" and receipt.get("result") != {"success": True, "value": "durable"}:
            sys.exit(1)
        if receipt["state"] != "claimed" and "owner" in receipt:
            sys.exit(1)
        print(receipt["state"], flush=True)
        if receipt["state"] == "claimed":
            # Stop before sending any completion. Only the winner receives a token.
            command = sys.stdin.readline().strip()
            if command == "crash":
                os._exit(71)
            if command != "complete":
                sys.exit(1)
            body = {**request["body"], "owner": receipt["owner"], "result": {"success": True, "value": "durable"}}
            client.request(
                "POST", request["path"].removesuffix("claim") + "complete", json.dumps(body), request["headers"]
            )
            if client.getresponse().status != 200:
                sys.exit(1)
            # No result reaches the caller after this point.
            os._exit(72)
    finally:
        client.close()


if __name__ == "__main__":
    main()
