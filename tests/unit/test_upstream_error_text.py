"""Upstream error text is cut short wherever the broker keeps it.

An upstream can answer with a whole page. The log and the status snapshot keep
the first part of it and say how long it was, so one bad answer cannot fill a
log line or the snapshot on disk.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from mcp_broker.config import UpstreamConfig
from mcp_broker.error_text import ERROR_TEXT_CHARS, bounded_error_text
from mcp_broker.upstream_http import HttpUpstreamClient, HttpUpstreamError
from mcp_broker.upstream_stdio import StdioUpstreamError, StdioUpstreamProcess
from tests.unit.test_upstream_http_contract_part01 import FakeMcpHttpServer

pytestmark = pytest.mark.unit


def _is_cut(text: object, full_length: int) -> bool:
    return (
        isinstance(text, str)
        and len(text) < full_length
        and text.endswith(f"... [{full_length} chars]")
    )


def test_text_at_the_limit_is_kept_whole_and_longer_text_is_cut() -> None:
    at_limit = "a" * ERROR_TEXT_CHARS
    longer = "b" * (ERROR_TEXT_CHARS + 1)

    assert bounded_error_text(at_limit) == at_limit
    assert bounded_error_text(ValueError(longer)) == (
        f"{'b' * ERROR_TEXT_CHARS}... [{ERROR_TEXT_CHARS + 1} chars]"
    )


def test_an_http_upstream_keeps_its_own_failure_text_out_of_its_snapshot() -> None:
    # The upstream's page goes to the caller; the snapshot keeps the broker's words.
    page = "<html>" + "sign in " * 400 + "</html>"
    with FakeMcpHttpServer(call_error_message=page) as server:
        client = HttpUpstreamClient(
            UpstreamConfig(name="remote", command=server.url, transport="http"),
            environ={},
        )
        with pytest.raises(HttpUpstreamError, match="sign in") as raised:
            client.call_tool("search", {}, timeout_seconds=10)

    assert raised.value.log_text == "upstream returned error: remote"
    assert client.health_snapshot()["last_error"] == "upstream returned error: remote"


def test_a_long_failure_the_broker_wrote_is_cut_short() -> None:
    error = HttpUpstreamError("upstream timed out: " + "remote " * 200)

    assert _is_cut(bounded_error_text(error), len(str(error)))


def test_a_stdio_upstream_keeps_a_long_start_failure_cut_short(tmp_path: Path) -> None:
    # No file name can be this long, so the path is made of many directories.
    command = tmp_path.joinpath(*(["d" * 200] * 6), "absent")
    client = StdioUpstreamProcess(
        UpstreamConfig(name="fake", command=str(command)),
        runtime_state_dir=tmp_path / "state",
    )

    with pytest.raises(StdioUpstreamError) as raised:
        client.ensure_running()

    assert _is_cut(client.health_snapshot()["last_error"], len(str(raised.value)))


# No module keeps or logs an exception's whole text.
#
# The scan reads every module under src/mcp_broker and reports a place where an
# exception's text (str, repr or format of it, "..." % exc, "...".format(exc),
# exc.args, an f-string holding exc, or a slice of any of these) is
#   - assigned to a `_last_error` attribute,
#   - the value of any key in a dict literal or dict(...) call handed to a log
#     or event call, or of an "error" or "last_error" key built inside a
#     health or snapshot function,
#   - passed as any argument or keyword to a log or event call,
#   - in a dict, built whole or key by key, bound to a name that is then handed
#     to a log or event call.
# A local name that was assigned such text counts the same as the text, and so
# do the exception itself as a dict value or a stdlib logger argument, its
# .message, text added to it ("x: " + str(exc)), a
# conditional with such text in a branch, and a method called on such text
# (str(exc).strip()). Another attribute of the exception (exc.errno,
# type(exc).__name__) is not its text. A log call is one whose name holds log or
# event, or a stdlib level method (info, warning, ..., log) on a receiver named
# log, logger or logging, on logging.getLogger(...), or on any name or attribute
# the module binds to a getLogger(...) call. On a stdlib logger, .exception(...)
# and an exc_info= that is not False or None write the active exception's whole
# text, whatever the message says, so each is reported too.
# An exception is a name bound by `except ... as`, or a parameter named exc,
# error, err or exception that is unannotated or annotated with an Exception or
# Error type.
# Not seen, and absent from src/mcp_broker today: an exception under any other
# name, text built with +=, str.join, tuple unpacking or traceback.format_exc,
# a dict filled through .update(...), a logger handed in as a parameter or
# reached through another module's attribute, and a dict holding the exception
# that is built first and handed on by name.
# A broker log helper is judged by its body, except one that takes **fields.
#
# Left alone on purpose, because the caller is owed the whole message:
#   - _broker_error(...) and BrokerToolError messages (daemon_upstreams.py),
#   - JsonRpcResponse.error(...) and {"error": {"code", "message"}} replies,
#   - catalog skipped_upstreams and the unavailable catalog entry (catalog.py),
#   - text the command line tools write to stderr,
#   - an exception raised from another's text (raise X(str(error))).
# None of those is a log call, an event call or a status snapshot, so the scan
# never reaches them and no file or line is exempted by name.
# Also left alone: a `_last_error` f-string that holds no exception, such as
# f"upstream timed out: {self.upstream.name}", which the broker words itself.

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src" / "mcp_broker"
ERROR_KEYS = frozenset({"error", "last_error"})
LOG_CALL_WORDS = frozenset({"log", "logger", "event", "events"})
SNAPSHOT_FUNCTION_WORDS = frozenset({"health", "snapshot"})
EXCEPTION_PARAMETER_NAMES = frozenset({"exc", "error", "err", "exception"})
# Calls that turn an exception into its whole text.
TEXT_FUNCTIONS = frozenset({"str", "repr", "format"})
LOG_LEVEL_METHODS = frozenset(
    {"debug", "info", "warning", "error", "exception", "critical", "log"}
)
LOGGER_NAMES = frozenset({"log", "logger", "logging", "getlogger"})
# Methods of text that return text, so the whole of it stays in the answer.
TEXT_METHODS = frozenset(
    {"strip", "lstrip", "rstrip", "lower", "upper", "casefold", "replace", "split", "splitlines", "partition", "rpartition"}
)
EXCEPTION_TYPE_WORDS = re.compile(r"Exception|Error")

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


def _name_words(name: str) -> set[str]:
    return {word for word in name.lower().split("_") if word}


def _callee_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _receiver_name(call: ast.Call) -> str:
    func = call.func
    if not isinstance(func, ast.Attribute):
        return ""
    receiver = func.value
    if isinstance(receiver, ast.Attribute):
        return receiver.attr
    if isinstance(receiver, ast.Name):
        return receiver.id
    if isinstance(receiver, ast.Call):
        # logging.getLogger(__name__).debug(...)
        return _callee_name(receiver)
    return ""


def _is_stdlib_log_call(call: ast.Call, aliases: frozenset[str] = frozenset()) -> bool:
    # logger.warning(...), self._log.info(...): the stdlib logging levels.
    if _callee_name(call) not in LOG_LEVEL_METHODS:
        return False
    receiver = _receiver_name(call)
    return receiver in aliases or bool(_name_words(receiver) & LOGGER_NAMES)


def _is_log_call(call: ast.Call, aliases: frozenset[str] = frozenset()) -> bool:
    return bool(_name_words(_callee_name(call)) & LOG_CALL_WORDS) or _is_stdlib_log_call(
        call, aliases
    )


def _logger_aliases(tree: ast.AST) -> frozenset[str]:
    """Names and attributes the module binds to a getLogger(...) call."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if not (isinstance(value, ast.Call) and _callee_name(value).lower() == "getlogger"):
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                names.add(target.id)
            elif isinstance(target, ast.Attribute):
                names.add(target.attr)
    return frozenset(names)


def _is_off(value: ast.expr) -> bool:
    return isinstance(value, ast.Constant) and value.value in (False, None)


def _exception_parameters(function: FunctionNode) -> set[str]:
    names: set[str] = set()
    arguments = function.args
    for argument in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]:
        if argument.arg not in EXCEPTION_PARAMETER_NAMES:
            continue
        annotation = argument.annotation
        # Annotated, it is an exception only when the annotation names one.
        if annotation is not None and not EXCEPTION_TYPE_WORDS.search(ast.unparse(annotation)):
            continue
        names.add(argument.arg)
    return names


def _is_dict_call(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict"
    )


class _WholeErrorTextScan(ast.NodeVisitor):
    def __init__(self, label: str, logger_aliases: frozenset[str] = frozenset()) -> None:
        self.label = label
        self.logger_aliases = logger_aliases
        self.findings: list[str] = []
        self._exception_names: list[set[str]] = [set()]
        self._whole_text_names: list[set[str]] = [set()]
        # Names bound to a dict literal that holds an exception's whole text.
        self._whole_dict_names: list[set[str]] = [set()]
        self._function_names: list[str] = []
        self._log_call_depth = 0

    def _is_exception(self, value: ast.expr) -> bool:
        # The exception itself, exc.args or exc.args[n]; not another attribute.
        if isinstance(value, ast.Subscript):
            value = value.value
        if isinstance(value, ast.Attribute) and value.attr == "args":
            value = value.value
        return isinstance(value, ast.Name) and value.id in self._exception_names[-1]

    def _is_text_source(self, value: ast.expr) -> bool:
        # What turns into an exception's whole text once it is formatted.
        return self._is_exception(value) or self._is_whole_text(value)

    def _is_whole_text(self, value: ast.expr) -> bool:
        if isinstance(value, ast.Name):
            return value.id in self._whole_text_names[-1]
        if isinstance(value, ast.Attribute):
            if value.attr == "message":
                return self._is_exception(value.value)
            return self._is_exception(value)
        if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
            return self._is_text_source(value.left) or self._is_text_source(value.right)
        if isinstance(value, ast.IfExp):
            return self._is_whole_text(value.body) or self._is_whole_text(value.orelse)
        if isinstance(value, ast.Subscript):
            # A slice of the text, such as str(exc)[:5000], is as unbounded.
            return self._is_exception(value) or self._is_whole_text(value.value)
        if isinstance(value, ast.Call):
            func = value.func
            if isinstance(func, ast.Name) and func.id in TEXT_FUNCTIONS and value.args:
                return self._is_text_source(value.args[0])
            if isinstance(func, ast.Attribute) and func.attr == "format":
                handed = [*value.args, *(keyword.value for keyword in value.keywords)]
                return any(self._is_text_source(item) for item in handed)
            # A method of the text, such as str(exc).strip(), keeps it whole.
            if isinstance(func, ast.Attribute) and func.attr in TEXT_METHODS:
                if isinstance(func.value, ast.Name):
                    # A method of the exception itself is not its text.
                    return func.value.id in self._whole_text_names[-1]
                return self._is_whole_text(func.value)
            return False
        if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Mod):
            right = value.right
            items = right.elts if isinstance(right, ast.Tuple) else [right]
            return any(self._is_text_source(item) for item in items)
        if isinstance(value, ast.JoinedStr):
            for part in value.values:
                if isinstance(part, ast.FormattedValue) and self._is_text_source(part.value):
                    return True
        return False

    def _report(self, node: ast.AST, what: str) -> None:
        self.findings.append(f"{self.label}:{getattr(node, 'lineno', 0)}: {what}")

    def _visit_function(self, node: FunctionNode) -> None:
        self._exception_names.append(self._exception_names[-1] | _exception_parameters(node))
        self._whole_text_names.append(set())
        self._whole_dict_names.append(set())
        self._function_names.append(node.name)
        self.generic_visit(node)
        self._function_names.pop()
        self._whole_dict_names.pop()
        self._whole_text_names.pop()
        self._exception_names.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name is None:
            self.generic_visit(node)
            return
        self._exception_names.append(self._exception_names[-1] | {node.name})
        self.generic_visit(node)
        self._exception_names.pop()

    def _visit_assignment(self, node: ast.AST, targets: list[ast.expr], value: ast.expr) -> None:
        whole = self._is_whole_text(value)
        for target in targets:
            if isinstance(target, ast.Attribute) and target.attr == "_last_error" and whole:
                self._report(node, "an exception's whole text is kept in _last_error")
            if isinstance(target, ast.Name):
                if whole:
                    self._whole_text_names[-1].add(target.id)
                else:
                    self._whole_text_names[-1].discard(target.id)
                if self._holds_whole_text(value):
                    self._whole_dict_names[-1].add(target.id)
                else:
                    self._whole_dict_names[-1].discard(target.id)
            # fields["error"] = str(exc) fills a dict key by key.
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name)
                and whole
            ):
                self._whole_dict_names[-1].add(target.value.id)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        self._visit_assignment(node, node.targets, node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is None:
            self.generic_visit(node)
            return
        self._visit_assignment(node, [node.target], node.value)

    def _holds_whole_text(self, value: ast.expr) -> bool:
        if isinstance(value, ast.Dict):
            return any(self._is_whole_text(item) for item in value.values)
        if _is_dict_call(value):
            return any(self._is_whole_text(keyword.value) for keyword in value.keywords)
        return False

    def visit_Call(self, node: ast.Call) -> None:
        is_log_call = _is_log_call(node, self.logger_aliases)
        if is_log_call:
            callee = _callee_name(node)
            stdlib = _is_stdlib_log_call(node, self.logger_aliases)
            judge = self._is_handed_whole if stdlib else self._is_whole_text
            if stdlib and callee == "exception":
                self._report(node, "the active exception's whole text is logged by exception")
            for keyword in node.keywords:
                if (
                    stdlib
                    and keyword.arg == "exc_info"
                    and not _is_off(keyword.value)
                    and not judge(keyword.value)
                ):
                    self._report(
                        keyword.value,
                        f"the active exception's whole text is logged through exc_info= by {callee}",
                    )
            for argument in node.args:
                if judge(argument):
                    self._report(
                        argument,
                        f"an exception's whole text is logged as an argument by {callee}",
                    )
            for keyword in node.keywords:
                if keyword.arg is not None and judge(keyword.value):
                    self._report(
                        keyword.value,
                        f"an exception's whole text is logged as {keyword.arg}= by {callee}",
                    )
            handed = [*node.args, *(keyword.value for keyword in node.keywords)]
            for argument in handed:
                if isinstance(argument, ast.Name) and argument.id in self._whole_dict_names[-1]:
                    self._report(
                        argument,
                        f"an exception's whole text is logged through {argument.id} by {callee}",
                    )
            self._log_call_depth += 1
        if _is_dict_call(node):
            for keyword in node.keywords:
                if keyword.arg is not None:
                    self._check_entry(keyword.value, keyword.arg)
        self.generic_visit(node)
        if is_log_call:
            self._log_call_depth -= 1

    def _in_snapshot_function(self) -> bool:
        for name in self._function_names:
            if _name_words(name) & SNAPSHOT_FUNCTION_WORDS:
                return True
        return False

    def _is_handed_whole(self, value: ast.expr) -> bool:
        # The exception itself, as data: whatever writes it out turns it into its
        # whole text. Handed to a function of the broker, it is judged there.
        return self._is_whole_text(value) or (
            isinstance(value, ast.Name) and self._is_exception(value)
        )

    def _check_entry(self, value: ast.expr, key: object) -> None:
        if not self._is_handed_whole(value):
            return
        if self._log_call_depth > 0:
            self._report(value, f'an exception\'s whole text is logged under "{key}"')
        elif key == "last_error" or (key in ERROR_KEYS and self._in_snapshot_function()):
            self._report(value, f'an exception\'s whole text is kept in a snapshot under "{key}"')

    def visit_Dict(self, node: ast.Dict) -> None:
        for key, value in zip(node.keys, node.values):
            if isinstance(key, ast.Constant):
                self._check_entry(value, key.value)
        self.generic_visit(node)


def _scan_source(source: str, label: str) -> list[str]:
    tree = ast.parse(source)
    scan = _WholeErrorTextScan(label, _logger_aliases(tree))
    scan.visit(tree)
    return scan.findings


def test_no_module_keeps_or_logs_an_exceptions_whole_text() -> None:
    findings: list[str] = []
    paths = sorted(SOURCE_ROOT.rglob("*.py"))
    for path in paths:
        findings.extend(
            _scan_source(path.read_text(encoding="utf-8"), str(path.relative_to(SOURCE_ROOT)))
        )

    assert len(paths) > 20
    assert findings == []


FLAGGED_SOURCE = """
class Client:
    def call(self):
        try:
            run()
        except OSError as exc:
            self._last_error = str(exc)

    def reconnect(self):
        try:
            run()
        except OSError as exc:
            self._last_error = f"reconnect failed: {exc}"

    def log_dict(self):
        try:
            run()
        except OSError as exc:
            self._write_upstream_event("upstream.error", "name", {"error": str(exc)})

    def log_keyword(self, error: Exception):
        self._write_log("upstream.stop_error", error=str(error))

    def log_through_a_name(self):
        try:
            run()
        except OSError as exc:
            text = f"{exc}"
            self._event_logger("upstream.error", {"method": "tools/call", "error": text})

    def health_snapshot(self):
        try:
            run()
        except OSError as exc:
            return {"state": "backoff", "last_error": str(exc)}

    def merged(self, snapshot):
        try:
            run()
        except OSError as exc:
            return snapshot | {"last_error": f"{exc}"}

    def log_a_named_dict(self):
        try:
            run()
        except OSError as exc:
            fields = {"error": str(exc)}
            self._log_event("upstream.error", fields)

    def log_another_keyword(self, error: Exception):
        self._write_log("upstream.stop_error", reason=str(error))

    def keep_the_arguments(self):
        try:
            run()
        except OSError as exc:
            self._last_error = exc.args[0]

    def keep_the_repr(self):
        try:
            run()
        except OSError as exc:
            self._last_error = repr(exc)

    def log_positional(self):
        try:
            run()
        except OSError as exc:
            self._write_log("upstream.error", str(exc))

    def log_a_filled_dict(self):
        try:
            run()
        except OSError as exc:
            fields = {}
            fields["error"] = str(exc)
            self._log_event("upstream.error", fields)

    def log_a_dict_call(self):
        try:
            run()
        except OSError as exc:
            self._log_event("upstream.error", dict(error=str(exc)))

    def keep_formatted(self):
        try:
            run()
        except OSError as exc:
            self._last_error = "failed: {}".format(exc)
            self._last_error = "failed: %s" % exc
            self._last_error = str(exc)[:5000]

    def log_concatenated(self):
        try:
            run()
        except OSError as exc:
            self._write_log("upstream.error", error="failed: " + str(exc))

    def log_either(self):
        try:
            run()
        except OSError as exc:
            self._write_log("upstream.error", error=exc.message if exc.args else str(exc))

    def log_with_the_stdlib(self):
        try:
            run()
        except OSError as exc:
            logger.warning("fetch failed: %s", str(exc))

    def log_the_exception_itself(self):
        try:
            run()
        except OSError as exc:
            self._log_event("upstream.error", {"error": exc})

    def keep_stripped(self):
        try:
            run()
        except OSError as exc:
            self._last_error = str(exc).strip()

    def log_through_get_logger(self):
        try:
            run()
        except OSError as exc:
            logging.getLogger(__name__).debug("%s", str(exc))

    def log_the_traceback(self):
        try:
            run()
        except OSError:
            logger.exception("call failed")

    def log_with_exc_info(self):
        try:
            run()
        except OSError:
            logger.warning("call failed", exc_info=True)

    def log_through_an_alias(self):
        self._audit = logging.getLogger("audit")
        try:
            run()
        except OSError as exc:
            self._audit.info("%s", str(exc))
"""

ALLOWED_SOURCE = """
class Client:
    def call(self, tool_name):
        try:
            run()
        except OSError as exc:
            self._last_error = bounded_error_text(exc)
            self._write_upstream_event(
                "upstream.error", "name", {"error": bounded_error_text(exc)}
            )
            self._write_log("upstream.stop_error", error=bounded_error_text(exc))
            raise _broker_error("name", tool_name, str(exc)) from exc

    def timed_out(self):
        self._last_error = f"upstream timed out: {self.upstream.name}"

    def reply(self, request):
        try:
            run()
        except ValueError as exc:
            return {"id": request.id, "error": {"code": "invalid_params", "message": str(exc)}}

    def catalog(self, skipped, name):
        try:
            run()
        except Exception as exc:
            error = str(exc)
            skipped[name] = error
            return catalog_unavailable_entry_for_upstream(name, error)

    def command_line(self):
        try:
            run()
        except OSError as error:
            sys.stderr.write(f"mcp-broker: {error}\\n")

    def describe(self, error: str):
        self._write_log("daemon.note", error=str(error))

    def status_only(self):
        try:
            run()
        except OSError as exc:
            self._write_upstream_event(
                "upstream.error",
                "name",
                {"status": str(exc.errno), "kind": f"{type(exc).__name__}"},
            )

    def optional_text(self, error: str | None):
        self._write_log("daemon.note", error=str(error))

    def a_mapping(self, error: dict):
        self._write_log("daemon.note", error=str(error))

    def not_a_logger(self):
        try:
            run()
        except OSError as exc:
            self._catalog.error(str(exc))
            self._catalog.exception("not a logger")
            self._last_error = str(exc).startswith("timed out")

    def no_traceback(self):
        try:
            run()
        except OSError:
            logger.warning("call failed", exc_info=False)
"""


def test_the_scan_reports_each_way_an_exceptions_whole_text_is_kept_or_logged() -> None:
    findings = _scan_source(FLAGGED_SOURCE, "sample.py")

    assert findings == [
        "sample.py:7: an exception's whole text is kept in _last_error",
        "sample.py:13: an exception's whole text is kept in _last_error",
        'sample.py:19: an exception\'s whole text is logged under "error"',
        "sample.py:22: an exception's whole text is logged as error= by _write_log",
        'sample.py:29: an exception\'s whole text is logged under "error"',
        'sample.py:35: an exception\'s whole text is kept in a snapshot under "last_error"',
        'sample.py:41: an exception\'s whole text is kept in a snapshot under "last_error"',
        "sample.py:48: an exception's whole text is logged through fields by _log_event",
        "sample.py:51: an exception's whole text is logged as reason= by _write_log",
        "sample.py:57: an exception's whole text is kept in _last_error",
        "sample.py:63: an exception's whole text is kept in _last_error",
        "sample.py:69: an exception's whole text is logged as an argument by _write_log",
        "sample.py:77: an exception's whole text is logged through fields by _log_event",
        'sample.py:83: an exception\'s whole text is logged under "error"',
        "sample.py:89: an exception's whole text is kept in _last_error",
        "sample.py:90: an exception's whole text is kept in _last_error",
        "sample.py:91: an exception's whole text is kept in _last_error",
        "sample.py:97: an exception's whole text is logged as error= by _write_log",
        "sample.py:103: an exception's whole text is logged as error= by _write_log",
        "sample.py:109: an exception's whole text is logged as an argument by warning",
        'sample.py:115: an exception\'s whole text is logged under "error"',
        "sample.py:121: an exception's whole text is kept in _last_error",
        "sample.py:127: an exception's whole text is logged as an argument by debug",
        "sample.py:133: the active exception's whole text is logged by exception",
        "sample.py:139: the active exception's whole text is logged through exc_info= by warning",
        "sample.py:146: an exception's whole text is logged as an argument by info",
    ]


def test_the_scan_leaves_bounded_text_and_caller_facing_messages_alone() -> None:
    assert _scan_source(ALLOWED_SOURCE, "sample.py") == []
