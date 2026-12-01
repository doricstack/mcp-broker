"""How long Codex waits on the broker entry, rendered into Codex's config.

Codex gives up on an MCP tool call after `tool_timeout_sec`, 60 seconds when the
server table sets none. The broker owns the `mcp_servers` tables in Codex's
config, so an upstream that runs longer needs the broker to render the value.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

from mcp_broker.config import BrokerConfig
from mcp_broker.config_render import main, render_client_config
from mcp_broker.config_validate import validate_config_file


def _write_config(tmp_path: Path, client_block: str, *, fmt: str = "codex-toml") -> Path:
    config_path = tmp_path / "broker.yaml"
    target = tmp_path / ("codex.toml" if fmt == "codex-toml" else "client.json")
    config_path.write_text(
        f"""
runtime:
  root: {tmp_path}/runtime
clients:
  codex:
    format: {fmt}
    config_path: {target}
    entry_name: mcp-broker
    command: mcp-broker-client
    args: ["--profile", "codex"]
{client_block}
upstreams: {{}}
""".strip(),
        encoding="utf-8",
    )
    return config_path


def _render(config_path: Path) -> str:
    result = render_client_config(BrokerConfig.from_file(config_path), client_name="codex", dry_run=True)
    return result.rendered_path.read_text(encoding="utf-8")


def test_codex_render_writes_the_wait_on_the_server_table(tmp_path: Path) -> None:
    config_path = _write_config(
        tmp_path,
        "    tool_timeout_sec: 900\n    tool_output_token_limits:\n      broker_call_tool: 40000\n",
    )

    server = tomllib.loads(_render(config_path))["mcp_servers"]["mcp-broker"]

    assert server["tool_timeout_sec"] == 900
    assert server["tools"] == {"broker_call_tool": {"output_token_limit": 40000}}


def test_codex_render_without_a_wait_writes_none(tmp_path: Path) -> None:
    rendered = _render(_write_config(tmp_path, ""))

    assert "tool_timeout_sec" not in tomllib.loads(rendered)["mcp_servers"]["mcp-broker"]


def test_codex_rerender_replaces_the_old_wait(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, "    tool_timeout_sec: 900\n")
    (tmp_path / "codex.toml").write_text(
        'model = "x"\n\n[mcp_servers."mcp-broker"]\ncommand = "old"\nargs = []\ntool_timeout_sec = 5\n',
        encoding="utf-8",
    )

    rendered = _render(config_path)

    assert tomllib.loads(rendered)["mcp_servers"]["mcp-broker"]["tool_timeout_sec"] == 900
    assert rendered.count("tool_timeout_sec") == 1


@pytest.mark.parametrize("value", ["0", "-1", "true", "1.5", '"900"'])
def test_a_wait_that_is_not_a_positive_integer_is_refused(tmp_path: Path, value: str) -> None:
    config_path = _write_config(tmp_path, f"    tool_timeout_sec: {value}\n")

    with pytest.raises(ValueError, match=r"clients\.codex\.tool_timeout_sec must be a positive integer"):
        BrokerConfig.from_file(config_path)


def test_a_wait_over_a_day_is_refused(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, "    tool_timeout_sec: 86401\n")

    with pytest.raises(ValueError, match=r"clients\.codex\.tool_timeout_sec must be at most 86400"):
        BrokerConfig.from_file(config_path)


def test_the_longest_wait_is_a_day(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, "    tool_timeout_sec: 86400\n")
    schema = Path(__file__).resolve().parents[2] / "config" / "broker.schema.json"

    server = tomllib.loads(_render(config_path))["mcp_servers"]["mcp-broker"]

    assert server["tool_timeout_sec"] == 86400
    validate_config_file(config_path, schema)


def test_the_public_schema_refuses_a_wait_over_a_day(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, "    tool_timeout_sec: 86401\n")
    schema = Path(__file__).resolve().parents[2] / "config" / "broker.schema.json"

    # The schema alone: the loader has its own bound and would mask this one.
    validator = Draft202012Validator(json.loads(schema.read_text(encoding="utf-8")))
    errors = validator.iter_errors(yaml.safe_load(config_path.read_text(encoding="utf-8")))

    assert [error.message for error in errors] == ["86401 is greater than the maximum of 86400"]


def test_codex_rerender_drops_a_wait_that_is_no_longer_set(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, "")
    (tmp_path / "codex.toml").write_text(
        '[mcp_servers."mcp-broker"]\ncommand = "old"\nargs = []\ntool_timeout_sec = 5\n',
        encoding="utf-8",
    )

    assert "tool_timeout_sec" not in _render(config_path)


def test_the_smallest_wait_is_one_second(tmp_path: Path) -> None:
    server = tomllib.loads(_render(_write_config(tmp_path, "    tool_timeout_sec: 1\n")))

    assert server["mcp_servers"]["mcp-broker"]["tool_timeout_sec"] == 1


@pytest.mark.parametrize("fmt", ["claude-json", "mcp-settings-json"])
def test_a_wait_on_another_client_format_is_refused(tmp_path: Path, fmt: str) -> None:
    config_path = _write_config(tmp_path, "    tool_timeout_sec: 900\n", fmt=fmt)

    with pytest.raises(ValueError, match=r"clients\.codex\.tool_timeout_sec applies only to a codex-toml client"):
        BrokerConfig.from_file(config_path)


def test_the_public_schema_accepts_the_wait(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path, "    tool_timeout_sec: 900\n")
    schema = Path(__file__).resolve().parents[2] / "config" / "broker.schema.json"

    validate_config_file(config_path, schema)


UNSET = "clients.codex.tool_timeout_sec is unset, so Codex applies its default of 60 seconds"


def _write_exposure_config(
    tmp_path: Path,
    wait: int | None,
    upstreams: dict[str, dict[str, object]],
    *,
    args: tuple[str, ...] = ("--profile", "codex"),
    fmt: str = "codex-toml",
) -> Path:
    client: dict[str, object] = {
        "format": fmt,
        "config_path": str(tmp_path / "client.out"),
        "args": list(args),
    }
    if wait is not None:
        client["tool_timeout_sec"] = wait
    config = {
        "runtime": {"root": str(tmp_path / "runtime")},
        "clients": {"codex": client},
        "profiles": {
            "codex": {"max_tools": 10},
            "other": {"max_tools": 10},
            "routed": {
                "max_tools": 10,
                "client_root_match": {"parent": str(tmp_path), "name_prefix": "routed-"},
            },
        },
        "upstreams": {
            name: {"command": "worker", "profiles": ["codex"], **settings}
            for name, settings in upstreams.items()
        },
    }
    config_path = tmp_path / "broker.yaml"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return config_path


def _warnings(config_path: Path) -> tuple[str, ...]:
    config = BrokerConfig.from_file(config_path)
    return render_client_config(config, client_name="codex", dry_run=True).warnings


def _allows(seconds: int, **settings: object) -> dict[str, object]:
    """An upstream with one tool that may run that long, beside the default 60."""
    return {"tool_timeouts": {"crawl": seconds}, **settings}


def test_an_unset_wait_is_warned_about_even_with_nothing_exposed(tmp_path: Path) -> None:
    assert _warnings(_write_exposure_config(tmp_path, None, {})) == (UNSET,)


def test_an_unset_wait_names_the_longest_exposed_upstream(tmp_path: Path) -> None:
    config_path = _write_exposure_config(
        tmp_path, None, {"quick": _allows(30), "slow": _allows(120)}
    )

    assert _warnings(config_path) == (
        f"{UNSET}; upstream slow allows a call 120 seconds",
    )


def test_an_upstream_allowing_one_second_is_still_named(tmp_path: Path) -> None:
    config_path = _write_exposure_config(
        tmp_path, None, {"brief": {"health": {"call_timeout_seconds": 1}}}
    )

    assert _warnings(config_path) == (f"{UNSET}; upstream brief allows a call 1 seconds",)


def test_the_first_name_is_reported_when_two_upstreams_allow_the_same_time(tmp_path: Path) -> None:
    config_path = _write_exposure_config(
        tmp_path, None, {"beta": _allows(120), "alpha": _allows(120)}
    )

    assert _warnings(config_path) == (f"{UNSET}; upstream alpha allows a call 120 seconds",)


@pytest.mark.parametrize("off", [{"enabled": False}, {"mode": "disabled"}], ids=["switched-off", "disabled-mode"])
def test_an_unreachable_upstream_does_not_hide_the_ones_after_it(
    tmp_path: Path, off: dict[str, object]
) -> None:
    config_path = _write_exposure_config(
        tmp_path, 100, {"a-off": _allows(6000, **off), "b-reached": _allows(200)}
    )

    assert "upstream b-reached allows a call" in _warnings(config_path)[0]


@pytest.mark.parametrize(
    "settings",
    [
        {"health": {"call_timeout_seconds": 250}, "tool_timeouts": {"peek": 5}},
        {"tool_timeouts": {"crawl": 250, "peek": 5}},
    ],
    ids=["call-timeout", "tool-timeout"],
)
def test_a_wait_below_the_longest_exposed_timeout_is_warned_about(
    tmp_path: Path, settings: dict[str, object]
) -> None:
    config_path = _write_exposure_config(tmp_path, 249, {"slow": settings})

    assert _warnings(config_path) == (
        "clients.codex.tool_timeout_sec is 249 seconds, below the 250 seconds "
        "upstream slow allows a call; Codex gives up first",
    )


@pytest.mark.parametrize("wait", [900, 901])
def test_a_wait_that_covers_the_longest_exposed_timeout_is_not_warned_about(
    tmp_path: Path, wait: int
) -> None:
    config_path = _write_exposure_config(tmp_path, wait, {"slow": _allows(900)})

    assert _warnings(config_path) == ()


def test_only_the_upstreams_the_client_can_reach_count(tmp_path: Path) -> None:
    config_path = _write_exposure_config(
        tmp_path,
        100,
        {
            "reached": _allows(100),
            "elsewhere": _allows(5000, profiles=["other"]),
            "switched-off": _allows(6000, enabled=False),
            "disabled-mode": _allows(7000, mode="disabled"),
        },
    )

    assert _warnings(config_path) == ()


def test_a_profile_a_working_directory_routes_to_counts(tmp_path: Path) -> None:
    config_path = _write_exposure_config(
        tmp_path, 100, {"by-cwd": _allows(200, profiles=["routed"])}
    )

    assert "upstream by-cwd allows a call" in _warnings(config_path)[0]


@pytest.mark.parametrize(
    "args, counted",
    [
        (("--profile=other",), "theirs"),
        (("--profile", "codex", "--profile", "other"), "theirs"),
        ((), "ours"),
        (("--profile", "other", "--log-level", "debug"), "theirs"),
        (("--profile", "other", "--profile"), "theirs"),
    ],
    ids=["joined", "last-wins", "no-profile-reaches-all", "later-arguments", "trailing-flag"],
)
def test_the_profile_comes_from_the_client_arguments(
    tmp_path: Path, args: tuple[str, ...], counted: str
) -> None:
    upstreams = {
        "ours": _allows(300 if not args else 5000),
        "theirs": _allows(200, profiles=["other"]),
    }
    config_path = _write_exposure_config(tmp_path, 100, upstreams, args=args)

    assert f"upstream {counted} allows a call" in _warnings(config_path)[0]


def test_another_client_format_is_not_warned_about(tmp_path: Path) -> None:
    config_path = _write_exposure_config(
        tmp_path, None, {"slow": _allows(900)}, fmt="claude-json"
    )

    assert _warnings(config_path) == ()


def test_the_render_command_warns_and_still_writes_the_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = _write_exposure_config(tmp_path, 5, {"slow": _allows(900)})

    status = main(["render", "--config", str(config_path), "--client", "codex", "--apply"])

    out, err = capsys.readouterr()
    assert status == 0
    warning = json.loads(out)["warnings"][0]
    assert err == f"warning: {warning}\n"
    written = tomllib.loads((tmp_path / "client.out").read_text(encoding="utf-8"))
    assert written["mcp_servers"]["mcp-broker"]["tool_timeout_sec"] == 5
