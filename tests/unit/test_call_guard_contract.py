"""The call guard's config and its process: real programs, real exits, real signals."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest
import yaml

from mcp_broker.call_guard import (
    _REASON_BYTES,
    CallGuardRefused,
    _exchange,
    _expired,
    _kill_group,
    call_guard_scope,
    check_call,
    confirm_call,
    run_call_guard,
)
from mcp_broker.config import BrokerConfig, UpstreamConfig
from mcp_broker.config_layers import ConfigLayerError, LayerDocument, compose_layered_config
from mcp_broker.config_render import _tool_timeout_warnings
from mcp_broker.config_validate import ConfigValidationError, validate_config_file
from mcp_broker.schema import CallGuardPolicy
from tests.support.call_guard_program import (
    guard_command,
    recorded_calls,
    recorded_requests,
    write_rules,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_FILE = ROOT / "config" / "broker.schema.json"
BUNDLE_SCHEMA_FILE = ROOT / "config" / "broker.bundle.schema.json"


def _upstream(command: list[str] | None, *, timeout_seconds: int = 10) -> UpstreamConfig:
    guard = None
    if command is not None:
        guard = CallGuardPolicy(command=tuple(command), timeout_seconds=timeout_seconds)
    return UpstreamConfig(name="notes", command="unused", tool_prefix="pad", call_guard=guard)


def _python(source: str) -> list[str]:
    return [sys.executable, "-c", source]


def _check(upstream: UpstreamConfig, arguments: dict[str, Any] | None = None) -> None:
    check_call(upstream, "write", {} if arguments is None else arguments, separator=".")


# Runs in a process of its own, because it changes how that whole process hears
# about its children. Prints one line per guard run: allowed, or the refusal.
STATUS_DRIVER = """
import os, signal, sys, tempfile, threading, time
from pathlib import Path
from mcp_broker.call_guard import CallGuardRefused, run_call_guard
from mcp_broker.schema import CallGuardPolicy

def ask(source):
    policy = CallGuardPolicy((sys.executable, "-S", "-c", source), 10)
    try:
        run_call_guard(policy, b"{}", qualified_name="pad.write")
    except CallGuardRefused as refused:
        print(refused, flush=True)
    else:
        print("allowed", flush=True)

def ask_and_lose_the_status(source):
    # The guard says it is running, and ends only after this process stopped listening.
    with tempfile.TemporaryDirectory() as folder:
        started, go = Path(folder) / "started", Path(folder) / "go"
        worker = threading.Thread(target=ask, args=(
            "import subprocess, sys, time; from pathlib import Path;"
            f"started, go = Path({str(started)!r}), Path({str(go)!r}); note = '';"
            f"{source}; started.with_suffix('.new').write_text(note);"
            "started.with_suffix('.new').rename(started);"
            "exec('while not go.exists(): time.sleep(0.01)'); raise SystemExit(1)",))
        worker.start()
        while worker.is_alive() and not started.exists():
            time.sleep(0.01)
        signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        go.touch()
        worker.join()
        return started.read_text()

how = sys.argv[1]
if how == "in-process":
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
if how in ("in-process", "inherited", "default"):
    assert (signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN) == (how != "default")
    for _ in range(10):
        ask("raise SystemExit(1)")
    ask("pass")
if how == "ignored-while-it-runs":
    ask_and_lose_the_status("pass")
if how == "lost-with-a-child-left":
    child = ask_and_lose_the_status(
        "child = subprocess.Popen([sys.executable, '-S', '-c', 'import time; time.sleep(15)']);"
        "note = str(child.pid)"
    )
    time.sleep(0.3)
    try:
        os.kill(int(child), signal.SIGKILL)
        print("child left alone")
    except ProcessLookupError:
        print("child was killed")
if how == "collected-by-another-thread":
    def collect():
        while True:
            try:
                os.wait()
            except ChildProcessError:
                time.sleep(0.0002)
    threading.Thread(target=collect, daemon=True).start()
    for _ in range(30):
        ask("raise SystemExit(1)")
"""


def _status_outcomes(how: str) -> list[str]:
    command = [sys.executable, "-c", STATUS_DRIVER, how]
    if how == "inherited":
        ignore = (
            "import os, signal, sys; signal.signal(signal.SIGCHLD, signal.SIG_IGN);"
            "os.execv(sys.argv[1], sys.argv[1:])"
        )
        command = [sys.executable, "-c", ignore, *command]
    completed = subprocess.run(
        command,
        env=dict(os.environ) | {"PYTHONPATH": str(ROOT / "src")},
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.splitlines()


@pytest.mark.parametrize("how", ["in-process", "inherited"])
def test_no_call_is_allowed_while_child_statuses_are_discarded(how: str) -> None:
    outcomes = _status_outcomes(how)

    assert len(outcomes) == 11
    assert set(outcomes) == {
        "call guard for pad.write could not be started: "
        "this process discards the exit status of its children"
    }


def test_the_same_driver_allows_only_exit_zero_when_statuses_are_kept() -> None:
    refused = "call guard refused pad.write (exit code 1)"

    assert _status_outcomes("default") == [refused] * 10 + ["allowed"]


def test_what_a_guard_prints_never_reaches_the_daemons_own_output(
    capfd: pytest.CaptureFixture[str],
) -> None:
    _check(_upstream(_python("print('not for the daemon')")))

    assert capfd.readouterr().out == ""


def test_a_status_lost_while_the_guard_runs_refuses() -> None:
    assert _status_outcomes("ignored-while-it-runs") == [
        "call guard for pad.write ended, but its exit status was lost"
    ]


def test_a_lost_status_signals_nobody() -> None:
    """The process id is no longer the guard's, so its group must be left alone."""
    assert _status_outcomes("lost-with-a-child-left") == [
        "call guard for pad.write ended, but its exit status was lost",
        "child left alone",
    ]


def _started(source: str, **options: Any) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        _python(source), stdin=subprocess.PIPE, stderr=subprocess.PIPE, **options
    )


def test_an_exit_zero_after_the_deadline_is_a_timeout() -> None:
    process = _started("pass")
    assert process.stderr is not None
    # Read to its end: the program is over, or about to be.
    process.stderr.read()
    time.sleep(0.5)

    answer, _said = _exchange(process, b"", time.monotonic() - 0.01)

    # It was collected, and it was 0. It still came too late to allow anything.
    assert process.returncode == 0
    assert answer is None


def test_an_answer_in_time_is_not_made_late_by_the_wait_after_it() -> None:
    """The child holds stderr and says nothing, so the last look at the pipes waits in full."""
    process = _started(
        "import subprocess, sys;"
        "subprocess.Popen([sys.executable, '-S', '-c', 'import time; time.sleep(4)'])"
    )

    # The exit is collected at about 1 second, and the wait after it ends at about 2.
    answer, _said = _exchange(process, b"", time.monotonic() + 1.5, poll_seconds=1.0)

    assert answer == 0


def test_the_deadline_itself_is_too_late() -> None:
    assert [_expired(now, 10.0) for now in (9.5, 10.0, 10.5)] == [False, True, True]


def test_what_the_program_says_is_kept_up_to_a_limit() -> None:
    process = _started("import sys; sys.stderr.write('a' * 10 + 'b' * 1_000_000)")

    answer, said = _exchange(process, b"", time.monotonic() + 20)

    assert answer == 0
    assert said == b"a" * 10 + b"b" * (_REASON_BYTES - 10)


def test_ending_a_program_that_has_no_group_of_its_own_gives_up_quietly() -> None:
    """The signal finds no such group, and the program is still there when the wait ends."""
    process = _started("import time; time.sleep(60)")
    try:
        _kill_group(process, wait_seconds=0.05)
        assert process.poll() is None
    finally:
        process.kill()
        process.communicate()


def test_a_status_another_thread_collected_is_never_read_as_zero() -> None:
    outcomes = _status_outcomes("collected-by-another-thread")

    assert len(outcomes) == 30
    # Whichever thread wins each race, exit code 1 is known or lost, never 0.
    assert set(outcomes) <= {
        "call guard refused pad.write (exit code 1)",
        "call guard for pad.write ended, but its exit status was lost",
    }


def _gone(pid: int) -> bool:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.01)
    return False


def _config_file(tmp_path: Path, guard: object, **upstream: Any) -> Path:
    path = tmp_path / "broker.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "runtime": {"root": str(tmp_path / "runtime")},
                "profiles": {"default": {"max_tools": 5}},
                "upstreams": {
                    "notes": {
                        "command": "unused",
                        "profiles": ["default"],
                        "call_guard": guard,
                    }
                    | upstream
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def test_exit_zero_allows_and_the_guard_sees_the_resolved_call(tmp_path: Path) -> None:
    with call_guard_scope("editor"):
        _check(_upstream(guard_command(tmp_path)), {"id": 7, "text": "h\u00e9llo"})

    assert recorded_requests(tmp_path) == [
        {
            "upstream": "notes",
            "tool": "write",
            "qualified_name": "pad.write",
            "arguments": {"id": 7, "text": "h\u00e9llo"},
            "profile": "editor",
        }
    ]


def test_an_upstream_without_a_guard_starts_nothing() -> None:
    # Not JSON-serializable: it would raise if the call were even encoded.
    _check(_upstream(None), {"value": object()})
    confirm_call(_upstream(None), "write", {"value": object()}, separator=".")


def test_a_nonzero_exit_refuses_with_the_guards_reason(tmp_path: Path) -> None:
    write_rules(tmp_path, {"write": {"exit": 3, "stderr": "not the owner\n"}})

    with pytest.raises(CallGuardRefused) as refused:
        _check(_upstream(guard_command(tmp_path)))

    assert str(refused.value) == "call guard refused pad.write (exit code 3): not the owner"


def test_stderr_is_capped_and_a_flood_does_not_block_the_guard() -> None:
    source = "import sys; sys.stdin.read(); sys.stderr.write('x' * 3_000_000); sys.exit(1)"

    with pytest.raises(CallGuardRefused) as refused:
        _check(_upstream(_python(source)))

    assert str(refused.value).count("x") - "exit code".count("x") == 500


def test_undecodable_stderr_still_refuses() -> None:
    source = "import sys; sys.stderr.buffer.write(b'\\xff\\xfe no'); sys.exit(1)"

    with pytest.raises(CallGuardRefused, match="exit code 1.* no$"):
        _check(_upstream(_python(source)))


def test_a_guard_ended_by_a_signal_refuses() -> None:
    source = "import os; os.kill(os.getpid(), 9)"

    with pytest.raises(CallGuardRefused, match=r"pad\.write \(ended by signal 9\)$"):
        _check(_upstream(_python(source)))


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("missing", "No such file or directory"),
        ("not-executable", "Permission denied"),
        ("nul\0byte", "ValueError"),
    ],
)
def test_a_guard_that_cannot_start_refuses(tmp_path: Path, name: str, reason: str) -> None:
    (tmp_path / "not-executable").write_text("plain text")

    with pytest.raises(CallGuardRefused) as refused:
        _check(_upstream([str(tmp_path / name)]))

    assert str(refused.value) == f"call guard for pad.write could not be started: {reason}"


def test_timeout_kills_and_reaps_the_whole_group(tmp_path: Path) -> None:
    write_rules(tmp_path, {"write": {"child": True}})
    started = time.monotonic()

    with pytest.raises(CallGuardRefused, match="timed out after 2 seconds"):
        _check(_upstream(guard_command(tmp_path), timeout_seconds=2))

    assert time.monotonic() - started < 10
    guard_pid, child_pid = json.loads((tmp_path / "pids.json").read_text())
    assert _gone(guard_pid)
    assert _gone(child_pid)
    with pytest.raises(ChildProcessError):
        os.waitpid(guard_pid, os.WNOHANG)


def test_a_guard_that_never_reads_a_large_call_times_out() -> None:
    with pytest.raises(CallGuardRefused, match="timed out after 1 seconds"):
        _check(
            _upstream(_python("import time; time.sleep(60)"), timeout_seconds=1),
            {"body": "z" * 4_000_000},
        )


def test_an_answer_is_taken_when_a_leftover_child_still_holds_stderr() -> None:
    source = (
        "import subprocess, sys; sys.stdin.read();"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(4)'])"
    )
    started = time.monotonic()

    _check(_upstream(_python(source)))

    assert time.monotonic() - started < 3.5


def test_large_arguments_reach_the_guard_whole(tmp_path: Path) -> None:
    body = "z" * 8_000_000

    _check(_upstream(guard_command(tmp_path)), {"body": body})

    assert recorded_requests(tmp_path)[0]["arguments"] == {"body": body}


@pytest.mark.parametrize("source", ["pass", "import os, time; os.close(0); time.sleep(0.3)"])
def test_a_guard_may_answer_without_reading_its_input(source: str) -> None:
    _check(_upstream(_python(source)), {"body": "z" * 4_000_000})


def test_arguments_that_cannot_be_encoded_refuse(tmp_path: Path) -> None:
    with pytest.raises(CallGuardRefused, match="could not be encoded"):
        _check(_upstream(guard_command(tmp_path)), {"value": object()})

    assert recorded_requests(tmp_path) == []


def test_the_guard_environment_holds_no_daemon_secret(tmp_path: Path) -> None:
    daemon_environment = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "LANG": "C.UTF-8",
        "NOTES_API_TOKEN": "hidden",
    }

    run_call_guard(
        CallGuardPolicy(command=tuple(guard_command(tmp_path))),
        json.dumps({"tool": "write"}).encode(),
        qualified_name="pad.write",
        environ=daemon_environment,
    )

    environment = recorded_calls(tmp_path)[0]["environment"]
    # The interpreter and the C library may add names of their own.
    added = {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    del daemon_environment["NOTES_API_TOKEN"]
    assert {key: environment[key] for key in environment if key not in added} == daemon_environment


def test_a_confirmed_call_uses_its_check_once(tmp_path: Path) -> None:
    upstream = _upstream(guard_command(tmp_path))
    with call_guard_scope("editor"):
        _check(upstream, {"id": 1})
        confirm_call(upstream, "write", {"id": 1}, separator=".")
        assert len(recorded_requests(tmp_path)) == 1
        confirm_call(upstream, "write", {"id": 1}, separator=".")

    assert [call["profile"] for call in recorded_requests(tmp_path)] == ["editor", "editor"]


def test_a_call_that_changed_after_its_check_is_checked_again(tmp_path: Path) -> None:
    upstream = _upstream(guard_command(tmp_path))
    arguments = {"id": 1}
    with call_guard_scope(None):
        _check(upstream, arguments)
        arguments["id"] = 2
        confirm_call(upstream, "write", arguments, separator=".")

    assert [call["arguments"]["id"] for call in recorded_requests(tmp_path)] == [1, 2]


def test_a_check_under_another_policy_does_not_count(tmp_path: Path) -> None:
    changed = _upstream(_python("raise SystemExit(1)"))
    with call_guard_scope(None):
        _check(_upstream(guard_command(tmp_path)), {"id": 1})
        with pytest.raises(CallGuardRefused, match="exit code 1"):
            confirm_call(changed, "write", {"id": 1}, separator=".")


def test_a_dispatch_outside_any_request_is_still_checked(tmp_path: Path) -> None:
    write_rules(tmp_path, {"write": {"exit": 1}})

    with pytest.raises(CallGuardRefused):
        confirm_call(_upstream(guard_command(tmp_path)), "write", {}, separator=".")

    assert recorded_requests(tmp_path)[0]["profile"] is None


def _load_guard_in_a_process(path: Path, **environment: str) -> str:
    """The guard command a loader with this environment ends up with, or its error."""
    source = (
        "import json, sys; from pathlib import Path; from mcp_broker.config import BrokerConfig\n"
        "try: config = BrokerConfig.from_file(Path(sys.argv[1]))\n"
        "except ValueError as exc: print(exc)\n"
        "else: print(json.dumps(config.upstreams['notes'].call_guard.command))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", source, str(path)],
        env=dict(os.environ) | {"PYTHONPATH": str(ROOT / "src")} | environment,
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def test_config_accepts_a_guard(tmp_path: Path) -> None:
    path = _config_file(tmp_path, {"command": ["/opt/guard", "--strict"]})

    validate_config_file(config_path=path, schema_path=SCHEMA_FILE)

    assert BrokerConfig.from_file(path).upstreams["notes"].call_guard == CallGuardPolicy(
        command=("/opt/guard", "--strict"), timeout_seconds=10
    )


def test_config_expands_the_environment_and_home_in_a_guard(tmp_path: Path) -> None:
    path = _config_file(tmp_path, {"command": ["$GUARD_HOME/guard", "~/rules", "--strict"]})

    loaded = _load_guard_in_a_process(path, GUARD_HOME="/opt/a", HOME="/home/example")

    assert json.loads(loaded) == ["/opt/a/guard", "/home/example/rules", "--strict"]


@pytest.mark.parametrize(
    "command",
    [["{runtime.root}/guard"], ["/opt/guard", "--rules={runtime.state_dir}/rules"]],
)
def test_a_guard_command_may_not_use_runtime_values(tmp_path: Path, command: list[str]) -> None:
    """Another layer can change ``runtime``, and with it the program behind the guard."""
    path = _config_file(tmp_path, {"command": command})

    with pytest.raises(ValueError, match=r"call_guard.command may not use \{runtime"):
        BrokerConfig.from_file(path)
    with pytest.raises(ConfigValidationError, match="schema validation failed.*call_guard"):
        validate_config_file(config_path=path, schema_path=SCHEMA_FILE)


def test_a_runtime_value_cannot_arrive_through_the_environment(tmp_path: Path) -> None:
    path = _config_file(tmp_path, {"command": ["$GUARD_HOME/guard"]})

    loaded = _load_guard_in_a_process(path, GUARD_HOME="/opt/{runtime.root}")

    assert "call_guard.command may not use {runtime...} values" in loaded


@pytest.mark.parametrize(
    ("guard", "message"),
    [
        (None, "call_guard must be a mapping"),
        ([], "call_guard must be a mapping"),
        ({}, "call_guard.command must be a non-empty list"),
        ({"command": "/bin/true"}, "call_guard.command must be a non-empty list"),
        ({"command": ["/bin/true", 1]}, "call_guard.command must contain non-empty strings"),
        ({"command": ["/bin/true"], "timeout_seconds": 0}, "between 1 and 60"),
        ({"command": ["/bin/true"], "timeout_seconds": 61}, "between 1 and 60"),
        ({"command": ["/bin/true"], "timeout_seconds": True}, "between 1 and 60"),
        ({"command": ["/bin/true"], "shell": True}, "unknown config key"),
    ],
)
def test_loader_and_json_schema_refuse_the_same_guards(
    tmp_path: Path, guard: object, message: str
) -> None:
    path = _config_file(tmp_path, guard)

    with pytest.raises(ValueError, match=message):
        BrokerConfig.from_file(path)
    with pytest.raises(ConfigValidationError, match=r"schema validation failed.*(call_guard|not of type)"):
        validate_config_file(config_path=path, schema_path=SCHEMA_FILE)


def test_loader_and_json_schema_both_take_a_whole_number_written_as_a_float(
    tmp_path: Path,
) -> None:
    path = _config_file(tmp_path, {"command": ["/opt/guard"], "timeout_seconds": 1.0})

    validate_config_file(config_path=path, schema_path=SCHEMA_FILE)

    guard = BrokerConfig.from_file(path).upstreams["notes"].call_guard
    assert guard is not None
    assert repr(guard.timeout_seconds) == "1"


def test_a_relative_guard_program_is_refused(tmp_path: Path) -> None:
    path = _config_file(tmp_path, {"command": ["guard.sh"]})

    with pytest.raises(ValueError, match="command must start with an absolute program path"):
        BrokerConfig.from_file(path)


def test_both_json_schemas_describe_the_same_guard() -> None:
    config = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))["$defs"]
    bundle = json.loads(BUNDLE_SCHEMA_FILE.read_text(encoding="utf-8"))["$defs"]

    assert config["callGuard"] == bundle["callGuard"]
    for definitions in (config, bundle):
        assert definitions["upstream"]["properties"]["call_guard"] == {
            "$ref": "#/$defs/callGuard"
        }


GUARDED_LAYER = {
    "upstreams": {"notes": {"command": "notes", "call_guard": {"command": ["/opt/guard"]}}}
}


@pytest.mark.parametrize(
    "override",
    [
        {"upstreams": {"notes": {"call_guard": None}}},
        {"upstreams": {"notes": {"call_guard": {"command": ["/usr/bin/true"]}}}},
        {"upstreams": {"notes": {"call_guard": {"timeout_seconds": 60}}}},
        {"upstreams": {"notes": None}},
        {"upstreams": None},
    ],
)
def test_a_later_layer_cannot_drop_or_change_a_guard(override: dict[str, Any]) -> None:
    org = LayerDocument("org", Path("org.yaml"), copy.deepcopy(GUARDED_LAYER))
    user = LayerDocument("user", Path("user.yaml"), override)

    with pytest.raises(ConfigLayerError, match=r"layer user .*upstreams\.notes\.call_guard"):
        compose_layered_config(org=org, user=user)


def test_a_layer_cannot_move_the_program_behind_a_guard() -> None:
    guarded = {"command": "notes", "call_guard": {"command": ["{runtime.root}/guard"]}}
    org = LayerDocument(
        "org", Path("org.yaml"), {"runtime": {"root": "/srv/a"}, "upstreams": {"notes": guarded}}
    )
    user = LayerDocument("user", Path("user.yaml"), {"runtime": {"root": "/srv/b"}})

    with pytest.raises(ConfigLayerError, match=r"layer org .*upstreams\.notes\.call_guard"):
        compose_layered_config(org=org, user=user)


SERVER = {"command": "notes", "args": ["--serve"]}
OTHER_SERVER = {"command": "https://example.test/mcp", "transport": "http"}
SSE_SERVER = OTHER_SERVER | {"transport": "sse"}
GUARD = {"command": ["/opt/guard"]}


def _compose_over_a_guard(server: dict[str, Any], upstreams: dict[str, Any]) -> dict[str, Any]:
    guarded = copy.deepcopy(server) | {"tool_prefix": "pad", "call_guard": GUARD}
    org = LayerDocument("org", Path("org.yaml"), {"upstreams": {"notes": guarded}})
    user = LayerDocument("user", Path("user.yaml"), {"upstreams": copy.deepcopy(upstreams)})
    return compose_layered_config(org=org, user=user).effective_config["upstreams"]


@pytest.mark.parametrize(
    ("server", "upstreams"),
    [
        (SERVER, {"notes": {"tool_prefix": "moved"}}),
        (SERVER, {"notes": {"tool_prefix": "moved"}, "copy": SERVER | {"tool_prefix": "pad"}}),
        (SERVER, {"copy": {"command": "else", "tool_prefix": "pad"}}),
        (SERVER, {"pad": {"command": "else"}}),
        (SERVER, {"copy": SERVER}),
        (SERVER, {"notes": {"command": "else"}, "copy": SERVER}),
        (SERVER, {"notes": {"command": "else"}}),
        (SERVER, {"notes": {"args": []}}),
        (OTHER_SERVER, {"copy": OTHER_SERVER}),
        (OTHER_SERVER, {"copy": OTHER_SERVER | {"args": ["ignored"]}}),
        (SSE_SERVER, {"copy": SSE_SERVER | {"args": ["ignored"]}}),
        (SERVER, {"copy": SERVER | {"transport": None}}),
        ({}, {"notes": SERVER, "copy": SERVER}),
        (SERVER, {"copy": SERVER | {"call_guard": {"command": ["/usr/bin/true"]}}}),
    ],
    ids=[
        "moved", "swapped", "prefix", "name-as-prefix", "command", "old-command", "new-command",
        "new-args", "url", "url-with-args", "sse-with-args", "null-transport",
        "command-given-late", "guard",
    ],
)
def test_a_later_layer_cannot_route_around_a_guard(
    server: dict[str, Any], upstreams: dict[str, Any]
) -> None:
    with pytest.raises(ConfigLayerError, match=r"layer user .*upstreams\.notes\.call_guard"):
        _compose_over_a_guard(server, upstreams)


def test_two_later_layers_cannot_free_a_guarded_server_between_them() -> None:
    """One layer points the guarded entry elsewhere; the next adds the first server again."""
    org = LayerDocument(
        "org", Path("org.yaml"), {"upstreams": {"notes": SERVER | {"call_guard": GUARD}}}
    )
    team = LayerDocument("team", Path("team.yaml"), {"upstreams": {"notes": {"command": "else"}}})
    user = LayerDocument("user", Path("user.yaml"), {"upstreams": {"copy": dict(SERVER)}})

    with pytest.raises(ConfigLayerError, match=r"layer team .*upstreams\.notes\.call_guard"):
        compose_layered_config(org=org, team=team, user=user)


def test_a_later_layer_may_add_other_servers_and_guarded_copies() -> None:
    added = {
        "copy": SERVER | {"call_guard": GUARD},
        "other": {"command": "notes", "args": ["--other"]},
        "notes": {"tool_prefix": "pad", "enabled": False},
    }

    assert set(_compose_over_a_guard(SERVER, added)) == {"notes", "copy", "other"}


def test_a_later_layer_is_not_blamed_for_what_an_earlier_one_set() -> None:
    """One layer may list its own server twice; only a later layer's change is judged."""
    entries = {"notes": SERVER | {"call_guard": GUARD}, "copy": dict(SERVER)}
    org = LayerDocument("org", Path("org.yaml"), {"upstreams": entries})
    user = LayerDocument("user", Path("user.yaml"), {"upstreams": {"other": {"command": "x"}}})

    composed = compose_layered_config(org=org, user=user).effective_config["upstreams"]

    assert set(composed) == {"notes", "copy", "other"}


def test_a_later_layer_may_name_the_server_of_a_guard_that_has_none_yet() -> None:
    composed = _compose_over_a_guard({}, {"notes": SERVER, "other": {"enabled": False}})

    assert composed["notes"] == SERVER | {"tool_prefix": "pad", "call_guard": GUARD}
    assert composed["other"] == {"enabled": False}


def test_a_later_layer_may_add_a_guard_or_repeat_one() -> None:
    plain = LayerDocument("org", Path("org.yaml"), {"upstreams": {"notes": {"command": "n"}}})
    team = LayerDocument("team", Path("team.yaml"), copy.deepcopy(GUARDED_LAYER))
    user = LayerDocument("user", Path("user.yaml"), copy.deepcopy(GUARDED_LAYER))

    result = compose_layered_config(org=plain, team=team, user=user)

    assert result.effective_config["upstreams"]["notes"]["call_guard"] == {
        "command": ["/opt/guard"]
    }


def test_the_client_timeout_warning_counts_the_guard(tmp_path: Path) -> None:
    path = _config_file(
        tmp_path,
        {"command": ["/opt/guard"], "timeout_seconds": 15},
        health={"call_timeout_seconds": 100},
    )
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["clients"] = {
        "editor": {
            "format": "codex-toml",
            "config_path": str(tmp_path / "client.toml"),
            "entry_name": "broker",
            "command": "mcp-broker-client",
            "tool_timeout_sec": 110,
        }
    }
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    config = BrokerConfig.from_file(path)

    warnings = _tool_timeout_warnings(config, config.clients["editor"])

    assert "below the 115 seconds" in warnings[0]
