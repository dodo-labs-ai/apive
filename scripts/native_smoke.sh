#!/usr/bin/env bash
# Exercise one release wheel in its own tool, data and user-service namespaces.
set -euo pipefail
[[ $# == 1 && -f $1 && $1 == *.whl ]] || { echo "Usage: $0 path/to/apive.whl" >&2; exit 2; }
wheel="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
helper="$(cd "$(dirname "$0")" && pwd)/compose_smoke.py"
scratch=$(mktemp -d "${TMPDIR:-/tmp}/apive-native.XXXXXXXX")
pid=
stop_web() {
    if [[ -n $pid ]]; then
        kill "$pid" 2>/dev/null || true
        wait "$pid" || true
        pid=
    fi
}
cleanup() {
    if [[ $? != 0 && -f "$scratch/web.log" ]]; then tail -60 "$scratch/web.log" >&2; fi
    stop_web
    rm -rf "$scratch"
}
trap cleanup EXIT
trap 'exit 1' INT TERM
uv_bin=$(command -v uv)
for variable in $(compgen -e); do
    case "$variable" in APIVE_*|NODE_*|PYTHONPATH|VIRTUAL_ENV) unset "$variable" ;; esac
done
export UV_TOOL_DIR="$scratch/tools" UV_TOOL_BIN_DIR="$scratch/bin"
export APIVE_HOME="$scratch/data" APIVE_SERVICE_NAMESPACE="smoke-$$" APIVE_SECRET_KEY_STORAGE=file
export LITELLM_LOCAL_MODEL_COST_MAP=True
cd "$scratch"
"$uv_bin" tool install --python 3.12 "$wheel"
export PATH="$UV_TOOL_BIN_DIR:/usr/bin:/bin:/usr/sbin:/sbin"
if command -v node >/dev/null; then echo "Node must be absent from the smoke PATH" >&2; exit 1; fi
python="$UV_TOOL_DIR/apive/bin/python"
apive paths --json
port=$("$python" "$helper" free-ports 1)
export APIVE_API_URL="http://127.0.0.1:$port"
check() {
    local action=$1
    shift
    "$python" "$helper" "$action" --api "$APIVE_API_URL" --state "$scratch/state.json" "$@"
}
start_web() {
    apive web --port "$port" --no-open "$@" >>"$scratch/web.log" 2>&1 &
    pid=$!
    for ((i=0; i<120; i++)); do
        kill -0 "$pid" || return 1
        if curl -fs --noproxy '*' --max-time 2 "$APIVE_API_URL/api/v1/health" >/dev/null; then
            check probe --ui "$APIVE_API_URL"
            return
        fi
        sleep 0.5
    done
    return 1
}
start_web
if apive init >"$scratch/conflict" 2>&1; then echo "Second writer admitted" >&2; exit 1; fi
grep -qi "another Apive process" "$scratch/conflict"
mkdir sample
echo 'The Kestrel job queue uses durable SQLite storage.' > sample/kestrel.md
check source --root "$scratch/sample"
check sync
apive adapter daemon once
check wait-sync --timeout 120
check search
stop_web
start_web
check persisted
stop_web
point=$(apive backup create)
apive restore --check "$point"
apive restore --yes "$point"
apive reindex --check
apive backup export --output "$scratch/export"
grep -q Kestrel "$scratch/export/source_passages.jsonl"
start_web --safe-mode
check search
for route in v1/sources cloud/local-agent/jobs/lease; do
    code=$(curl --noproxy '*' -sS -o "$scratch/refused" -w '%{http_code}' -X POST "$APIVE_API_URL/api/$route")
    [[ $code == 503 ]] && grep -q safe_mode_active "$scratch/refused" || exit 1
done
stop_web
# Browser support is an optional extra. A bare wheel must report it as a warning in strict mode.
status=0
apive doctor --strict --json > doctor.json || status=$?
"$python" - "$status" <<'PY'
import json, sys
checks = json.load(open("doctor.json"))
issues = {name: check["status"] for name, check in checks.items() if check["status"] != "ok"}
assert issues in ({}, {"browser_auth": "warn"}), checks
assert int(sys.argv[1]) == int(bool(issues)), checks
PY
printf 'test credential index\n' > "$APIVE_HOME/device-credentials.json"
apive uninstall --yes
test -s "$APIVE_HOME/db/apive.db"
grep -q 'test credential index' "$APIVE_HOME/device-credentials.json"
apive backup list
