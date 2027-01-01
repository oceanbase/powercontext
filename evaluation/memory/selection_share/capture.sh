#!/usr/bin/env bash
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

# Regenerate the local-server fixture: start a disposable SQLite Server, write synthetic Atomic Memory, save
# two windows of prepare receipts, check them against the Server's diagnostics records, stop the Server,
# and write the rows with aliased IDs to OUTPUT_DIR. Requires uv, curl, jq and sqlite3.
set -euo pipefail

output=${1:?usage: capture.sh OUTPUT_DIR}
port=${PORT:-18361}
url="http://127.0.0.1:$port"
work="$(mktemp -d "${TMPDIR:-/tmp}/selection-share.XXXXXX")"
server=""
cleanup() {
  if [[ -n "$server" ]]; then kill "$server" 2>/dev/null || true; wait "$server" 2>/dev/null || true; fi
  rm -rf "$work"
}
trap cleanup EXIT

# Exported configuration, such as an Embedding provider, would change recall and could incur charges.
for name in $(compgen -e POWERCONTEXT_); do unset "$name"; done
# Refuse to write synthetic data into a Server that already listens on the port.
if curl -fsS "$url/health/live" > /dev/null 2>&1; then echo "capture.sh: port $port is already in use" >&2; exit 1; fi
POWERCONTEXT_HOME="$work/home" POWERCONTEXT_SERVER_DATABASE_KIND=sqlite \
  POWERCONTEXT_SERVER_DATABASE_URL="sqlite+aiosqlite:///$work/server.db" \
  POWERCONTEXT_SERVER_MCP_ENABLED=false POWERCONTEXT_SERVER_METRICS_ENABLED=false \
  uv run --frozen powercontext server run --no-env-file --host 127.0.0.1 --port "$port" > "$work/server.log" 2>&1 &
server=$!
for _ in $(seq 60); do curl -fsS "$url/health/live" > /dev/null 2>&1 && break; sleep 1; done
curl -fsS "$url/health/live" > /dev/null
kill -0 "$server"

post() { curl --fail-with-body -sS -H 'Content-Type: application/json' --data "$2" "$url$1"; }
scope=$(post /v1/scopes '{"title":"Synthetic release notes","summary":"Synthetic memories","idempotency_key":"selection-share"}' | jq -r .scope_id)
remember() {
  post /v1/memory/remember "$(jq -nc --arg s "$scope" --arg t "$1" '{scope_id: $s, kind: "decision", text: $t, reason: "synthetic"}')" \
    | jq -r '.records[0].artifact.artifact_id'
}
remember "Release checklist: $(printf 'verify the signed release artifact checksum against the published manifest; %.0s' {1..12})" > /dev/null
lint=$(remember "Release builds run the lint gate before packaging the release archive.")
remember "Release notes list breaking changes first, then fixes." > /dev/null
remember "Deploy windows close at 18:00 UTC on Fridays for release deployments." > /dev/null

# The documented filter: one row per successful prepare response.
row='{scope_id: $scope, receipt: ((.context // .).receipt | if . == null then null else
  {receipt_id, selected: [.selected[] | select(.kind == "atomic-memory") | {kind, artifact_address, rendered_bytes, truncated}]}
end)}'
prepare() {
  post /v1/context/prepare "$(jq -nc --arg s "$scope" --arg q "$2" --argjson b "${3:-4000}" \
    '{scope_id: $s, query: $q, max_bytes: $b, include_receipt: true}')" | jq -c --arg scope "$scope" "$row" >> "$work/window-$1.jsonl"
}
prepare 1 "release"
prepare 1 "release"
prepare 1 "release notes breaking changes"
prepare 1 "release checklist" 900
prepare 1 "zebra quantum"
artifact="$url/v1/scopes/$scope/artifacts/atomic-memory/$lint"
etag=$(curl -fsS -D - -o /dev/null "$artifact" | awk 'tolower($1) == "etag:" {print $2}' | tr -d '\r')
curl --fail-with-body -sS -X PUT -H 'Content-Type: application/json' -H "If-Match: $etag" -o /dev/null --data \
  '{"content":{"kind":"decision","text":"Release builds run the lint gate and the license check before packaging the release archive."}}' \
  "$artifact"
prepare 2 "release"
prepare 2 "deploy windows Friday release"
prepare 2 "zebra quantum"

kill "$server"; wait "$server" 2>/dev/null || true; server=""

# The documented diagnostics projection yields the same rows from the Server's own records.
sqlite3 -json "$work/server.db" 'SELECT scope_id, status, receipt_payload FROM pc_context_prepare_diagnostics' \
  | jq -c '.[] | select(.status == "ready" or .status == "empty") | {scope_id, receipt: (.receipt_payload
      | if type == "string" then (try fromjson catch "unreadable") else . end | if type == "object" then
      {receipt_id, selected: (.selected | if type == "array" then map(if type != "object" then .
        elif .kind == "atomic-memory" then {kind, artifact_address, rendered_bytes, truncated} else empty end)
      else . end)}
    else . end)}' | jq -cS . | sort > "$work/diagnostics.jsonl"
cat "$work/window-1.jsonl" "$work/window-2.jsonl" | jq -cS . | sort | cmp - "$work/diagnostics.jsonl"

alias='def names($prefix; $ids): reduce $ids[] as $id ({}; if has($id) then . else .[$id] = "\($prefix)-\(length + 1)" end);
  ($w1 + $w2) as $rows
  | names("scope"; [$rows[] | .scope_id, (.receipt.selected[]?.artifact_address.scope_id)]) as $s
  | names("artifact"; [$rows[] | .receipt.selected[]?.artifact_address.artifact.artifact_id]) as $a
  | names("receipt"; [$rows[] | .receipt.receipt_id? // empty]) as $r
  | (if $n == "1" then $w1 else $w2 end)[]
  | .scope_id |= $s[.]
  | .receipt |= (if . == null then null else .receipt_id |= $r[.] | .selected |= map(
      .artifact_address.scope_id |= $s[.] | .artifact_address.artifact.artifact_id |= $a[.]) end)'
mkdir -p "$output"
for n in 1 2; do
  jq -nc --arg n "$n" --slurpfile w1 "$work/window-1.jsonl" --slurpfile w2 "$work/window-2.jsonl" "$alias" \
    > "$output/local-server-window-$n.jsonl"
done
