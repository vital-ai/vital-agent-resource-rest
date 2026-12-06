#!/usr/bin/env bash
# The agents' tool functions' zip (planning_chat.ai 20 §2a.3 in vital-collab): the library at this commit, the handler,
# and their dependencies for Lambda's arm64 Python 3.12, nothing else (no boto3: the runtime has it).
#
#   scripts/build_tools_lambda.sh [out.zip]       # default dist/vital-agent-tools-lambda.zip
#
# Pinned to the versions the offline tests run against (override with HTTPX_VERSION / PYDANTIC_VERSION after testing).
# vital-saas-deploy uploads it to vital-agent-tools-fast-<env> (and -slow-<env> when images come).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-$ROOT/dist/vital-agent-tools-lambda.zip}"
PY="${PYTHON:-python3}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

"$PY" -m pip install --quiet --target "$WORK/pkg" --platform manylinux2014_aarch64 --implementation cp \
  --python-version 3.12 --only-binary=:all: "httpx==${HTTPX_VERSION:-0.28.1}" "pydantic==${PYDANTIC_VERSION:-2.9.1}"
cp -R "$ROOT/vital_agent_resource_tools" "$ROOT/vital_agent_tools_lambda" "$WORK/pkg/"
find "$WORK/pkg" -name "__pycache__" -type d -prune -exec rm -rf {} +
find "$WORK/pkg" -name "*.dist-info" -type d -prune -exec sh -c 'rm -f "$1"/RECORD' _ {} \;
rm -rf "$WORK/pkg/vital_agent_resource_tools/github"          # the GitHub tools aren't the agents'; their deps aren't in

mkdir -p "$(dirname "$OUT")"
rm -f "$OUT"
(cd "$WORK/pkg" && zip -q -r -X "$OUT" .)
echo "built $OUT ($(du -h "$OUT" | cut -f1))"
