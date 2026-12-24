#!/bin/bash
set -euo pipefail

# shellcheck source=scripts/mutation_source_archive.sh
source "$(dirname "${BASH_SOURCE[0]}")/mutation_source_archive.sh"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${MCP_BROKER_MUTATION_IMAGE:-python:3.11-bookworm}"
DEFAULT_MAX_CHILDREN=4
if [[ "$(uname -s)" == "Darwin" ]]; then
  DEFAULT_MAX_CHILDREN=1
fi
MAX_CHILDREN="${MCP_BROKER_MUTATION_MAX_CHILDREN:-$DEFAULT_MAX_CHILDREN}"
MUTATION_ARGS_VALUE="${MCP_BROKER_MUTATION_ARGS:-}"
MUTATION_DEBUG="${MCP_BROKER_MUTATION_DEBUG:?MCP_BROKER_MUTATION_DEBUG is required}"
MUTATION_PATHS_TO_MUTATE="${MCP_BROKER_MUTATION_PATHS_TO_MUTATE:-}"
MUTATION_TESTS_TO_RUN="${MCP_BROKER_MUTATION_TESTS_TO_RUN:-}"
WORK_DIR="${MCP_BROKER_MUTATION_WORK_DIR:-}"
LOG_PATH="${MCP_BROKER_MUTATION_LOG:-$ROOT/var/quality/mutation-linux.log}"
MUTANTS_EXPORT_DIR="${MCP_BROKER_MUTATION_MUTANTS_DIR:-$ROOT/var/quality/mutants-linux}"
# Where make writes the run's report, and therefore where this script has to
# look for it. The gate names the path for one measurement; the default is the
# path `make mutation` writes in a plain checkout.
STATS_PATH="${MUTATION_STATS_JSON:-$ROOT/var/quality/mutation_stats.json}"
if [[ "$STATS_PATH" != /* ]]; then
  STATS_PATH="$ROOT/$STATS_PATH"
fi
STATS_DIR="$(dirname "$STATS_PATH")"
STATS_NAME="$(basename "$STATS_PATH")"
CONTAINER_STATS="/output/$STATS_NAME"
WORK_DIR_CREATED=0

usage() {
  cat <<'USAGE'
usage: linux-mutation.sh [--help]

Runs the mutation gate inside a Linux container from a public-safe source
archive. The host receives only var/quality/mutation_stats.json.

Environment:
  MCP_BROKER_MUTATION_IMAGE         Container image, default: python:3.11-bookworm
  MCP_BROKER_MUTATION_MAX_CHILDREN  mutmut worker count, default: 1 on macOS, 4 elsewhere
  MCP_BROKER_MUTATION_ARGS          Optional mutant selector
  MCP_BROKER_MUTATION_DEBUG         Mutmut debug flag, true or false
  MCP_BROKER_MUTATION_PATHS_TO_MUTATE Optional whitespace-separated source paths
  MCP_BROKER_MUTATION_TESTS_TO_RUN  Optional whitespace-separated affected test paths
  MCP_BROKER_MUTATION_WORK_DIR      Optional existing work directory
  MCP_BROKER_MUTATION_LOG           Host log path, default: var/quality/mutation-linux.log
  MCP_BROKER_MUTATION_MUTANTS_DIR   Host mutants export dir, default: var/quality/mutants-linux
USAGE
}

for arg in "$@"; do
  case "$arg" in
    --help|-h)
      usage
      exit 0
      ;;
    *)
      printf "unknown argument: %s\n" "$arg" >&2
      usage >&2
      exit 2
      ;;
  esac
done

command -v docker >/dev/null 2>&1 || {
  printf "docker is required for linux-mutation\n" >&2
  exit 2
}

QOS_PREFIX=()
if [[ "$(uname -s)" == "Darwin" ]] && command -v taskpolicy >/dev/null 2>&1; then
  QOS_PREFIX=(taskpolicy -b)
fi

if [[ -z "$WORK_DIR" ]]; then
  WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/mcp-broker-linux-mutation.XXXXXX")"
  WORK_DIR_CREATED=1
fi

cleanup() {
  if [[ "$WORK_DIR_CREATED" == "1" ]]; then
    rm -rf "$WORK_DIR"
  fi
}
trap cleanup EXIT

ARCHIVE_PATH="$WORK_DIR/source.tar"
mutation_source_archive_build "$ROOT" "$ARCHIVE_PATH"

mkdir -p "$STATS_DIR"
mkdir -p "$(dirname "$LOG_PATH")"
rm -f "$LOG_PATH"
rm -rf "$MUTANTS_EXPORT_DIR"
mkdir -p "$MUTANTS_EXPORT_DIR"

HOST_UID="$(id -u)"
HOST_GID="$(id -g)"

set +e
"${QOS_PREFIX[@]}" docker run --rm \
  -e MCP_BROKER_MUTATION_MAX_CHILDREN="$MAX_CHILDREN" \
  -e MCP_BROKER_MUTATION_ARGS="$MUTATION_ARGS_VALUE" \
  -e MCP_BROKER_MUTATION_DEBUG="$MUTATION_DEBUG" \
  -e MCP_BROKER_MUTATION_PATHS_TO_MUTATE="$MUTATION_PATHS_TO_MUTATE" \
  -e MCP_BROKER_MUTATION_TESTS_TO_RUN="$MUTATION_TESTS_TO_RUN" \
  -e MCP_BROKER_CONTAINER_STATS="$CONTAINER_STATS" \
  -e HOST_UID="$HOST_UID" \
  -e HOST_GID="$HOST_GID" \
  -v "$ARCHIVE_PATH:/tmp/source.tar:ro" \
  -v "$STATS_DIR:/output" \
  -v "$MUTANTS_EXPORT_DIR:/mutants-output" \
  "$IMAGE" \
  bash -lc '
    set -euo pipefail
    copy_mutants() {
      local mutants_uid=""
      if [[ "$(id -u)" == "0" && -n "${HOST_UID:-}" && "$HOST_UID" != "0" && -d /mutants-output ]]; then
        mutants_uid="$(stat -c "%u" /mutants-output)"
      fi
      if [[ -d /workspace/mutants ]]; then
        mkdir -p /mutants-output
        rm -rf /mutants-output/*
        # The workspace is where the suite runs, so a killed mutant can leave a
        # socket there: the daemon binds whatever path the mutant computes, and
        # the fixture can only remove paths it created. cp -a cannot preserve
        # times on a socket and exits nonzero, which aborts this copy and makes
        # make report a failed gate after a gate that passed. Residue only:
        # drop special files, keep every regular one.
        find /workspace/mutants \( -type s -o -type p \) -delete
        cp -a /workspace/mutants/. /mutants-output/
      fi
      if [[ "$(id -u)" == "0" && -n "${HOST_UID:-}" && -n "${HOST_GID:-}" && "$HOST_UID" != "0" ]]; then
        if [[ -d /mutants-output && "$mutants_uid" == "$HOST_UID" ]]; then
          chown -R "$HOST_UID:$HOST_GID" /mutants-output
        fi
        if [[ -n "${MCP_BROKER_CONTAINER_STATS:-}" && -e "$MCP_BROKER_CONTAINER_STATS" && -d /output && "$(stat -c "%u" /output)" == "$HOST_UID" ]]; then
          chown "$HOST_UID:$HOST_GID" "$MCP_BROKER_CONTAINER_STATS"
        fi
      fi
    }
    rewrite_mutation_scope() {
      python3 - <<'"'"'PY'"'"'
import configparser
import os

paths = os.environ.get("MCP_BROKER_MUTATION_PATHS_TO_MUTATE", "").split()
tests = os.environ.get("MCP_BROKER_MUTATION_TESTS_TO_RUN", "").split()
debug = os.environ["MCP_BROKER_MUTATION_DEBUG"]
if not paths:
    raise SystemExit(0)

parser = configparser.ConfigParser()
read_files = parser.read("setup.cfg")
if not read_files or not parser.has_section("mutmut"):
    raise SystemExit("setup.cfg has no mutmut section")

value = "\n" + "\n".join(f"    {path}" for path in paths)
parser.set("mutmut", "paths_to_mutate", value)
if tests:
    tests_value = "\n" + "\n".join(f"    {path}" for path in tests)
    parser.set("mutmut", "tests_dir", tests_value)
    parser.set("mutmut", "debug", debug)
also_copy = []
if parser.has_option("mutmut", "also_copy"):
    also_copy = [
        line.strip()
        for line in parser.get("mutmut", "also_copy").splitlines()
        if line.strip()
    ]
if "src" not in also_copy:
    also_copy.append("src")
also_copy_value = "\n" + "\n".join(f"    {path}" for path in also_copy)
parser.set("mutmut", "also_copy", also_copy_value)
with open("setup.cfg", "w", encoding="utf-8") as handle:
    parser.write(handle)
PY
    }
    trap copy_mutants EXIT
    apt-get update
    apt-get install -y --no-install-recommends make
    mkdir -p /workspace /tmp/home /tmp/runtime
    tar -xf /tmp/source.tar -C /workspace
    cd /workspace
    rewrite_mutation_scope
    set +e
    HOME=/tmp/home MCP_BROKER_MUTATION_WORKSPACE=1 make mutation \
      RUNTIME_ROOT=/tmp/runtime \
      PYTHON_BIN=python3 \
      VENV_DIR=/tmp/venv-mcp-broker \
      PYTHON=/tmp/venv-mcp-broker/bin/python \
      PIP=/tmp/venv-mcp-broker/bin/pip \
      MUTMUT=/tmp/venv-mcp-broker/bin/mutmut \
      MUTATION_MAX_CHILDREN="$MCP_BROKER_MUTATION_MAX_CHILDREN" \
      MUTATION_ARGS="$MCP_BROKER_MUTATION_ARGS" \
      MUTATION_STATS_JSON="$MCP_BROKER_CONTAINER_STATS" 2>&1 | tee /tmp/run.log
    # One array assignment: reading PIPESTATUS after any other assignment sees
    # the status of that assignment, not of the pipeline.
    statuses=("${PIPESTATUS[@]}")
    run_status=${statuses[0]}
    log_status=${statuses[1]}
    set -e
    if [[ "$log_status" -ne 0 ]]; then
      # The log is the evidence settlement reads. A run whose log could not be
      # written has no evidence, whatever the make status says.
      echo "the container could not write /tmp/run.log" >&2
      exit "$log_status"
    fi
    if [[ "$run_status" -ne 0 ]]; then
      settle_status=0
      python3 scripts/empty_mutant_slice.py settle \
        --mutants /workspace/mutants \
        --workspace /workspace \
        --run-log /tmp/run.log \
        --run-status "$run_status" \
        --stats-out "$MCP_BROKER_CONTAINER_STATS" \
        --selector "$MCP_BROKER_MUTATION_ARGS" || settle_status=$?
      exit "$settle_status"
    fi
  ' 2>&1 | if [[ -n "$MUTATION_ARGS_VALUE" ]]; then
    tee "$LOG_PATH" >/dev/null
  else
    tee "$LOG_PATH"
  fi
pipeline_status=("${PIPESTATUS[@]}")
container_status=${pipeline_status[0]}
log_status=${pipeline_status[1]}
set -e

# A slice whose module has nothing to mutate is settled in the container, where
# mutmut's metadata, its console log and the source are first hand: the container
# writes the zero report itself, only when no module's two maps hold a mutant and
# no module declares a function, since mutmut mutates functions and none was
# generated. A module that declares one and produced no mutant was not exercised
# by the selected tests, and stays a failure. Nothing here judges an empty slice
# from what did or did not reach the host.
if [[ "$container_status" -ne 0 || "$log_status" -ne 0 ]]; then
  if [[ -n "$MUTATION_ARGS_VALUE" ]]; then
    tail -n 80 "$LOG_PATH" >&2
  fi
  if [[ "$container_status" -ne 0 ]]; then
    exit "$container_status"
  fi
  exit "$log_status"
fi

printf "linux_mutation=true image=%s stats=%s log=%s\n" "$IMAGE" "$STATS_PATH" "$LOG_PATH"
