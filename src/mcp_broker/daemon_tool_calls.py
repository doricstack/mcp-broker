"""Daemon JSON-RPC tools/call handling."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from mcp_broker.broker import BrokerToolError
from mcp_broker.call_guard import call_guard_scope
from mcp_broker.catalog import BrokerCatalogFacade
from mcp_broker.hybrid_router import HybridRoutingContext, HybridToolRouter
from mcp_broker.jsonrpc import JsonRpcRequest, JsonRpcResponse
from mcp_broker.request_metadata import (
    broker_request_metadata_scope,
    request_metadata_scope,
    result_budget_metadata,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    import threading

    from mcp_broker.config import BrokerConfig
    from mcp_broker.profiles import ToolExposureProfile
    from mcp_broker.shared_worker import SharedWorkerRuntime


class BrokerDaemonToolCallMixin:
    # Host members provided by the concrete BrokerDaemon; declared for the type
    # checker only (never executed at runtime).
    if TYPE_CHECKING:
        broker_config: BrokerConfig | None
        _upstream_call_locks: dict[str, threading.Lock]
        _shared_worker_runtime: SharedWorkerRuntime

        def _session_id_from_params(self, params: object) -> str | None: ...

        def _session_context_from_params(self, params: object) -> dict[str, str]: ...

        def _effective_profile(
            self, params: object, session_context: dict[str, str]
        ) -> ToolExposureProfile | None: ...

        def _call_upstream_for_session(
            self, session_id: str | None, session_context: dict[str, str] | None
        ) -> Callable[[str, str, dict[str, object], int], dict[str, object]]: ...

        def _list_upstream_for_session(
            self, session_id: str | None, session_context: dict[str, str] | None
        ) -> Callable[[str, int], list[dict[str, object]]]: ...

        def _upstream_health_for_status(
            self, visible_upstreams: set[str] | None
        ) -> dict[str, dict[str, object]]: ...

        def _shutdown_session_upstreams(self, session_id: str) -> dict[str, object]: ...

        def _inject_cwd_project_arg(
            self, name: str, arguments: dict[str, Any], session_context: dict[str, str]
        ) -> dict[str, Any]: ...

    def _handle_tools_call(self, request: JsonRpcRequest) -> JsonRpcResponse:
        try:
            with request_metadata_scope(request.params):
                return self._handle_tools_call_scoped(request)
        except ValueError as exc:
            return JsonRpcResponse.error(request.id, -32602, str(exc))

    def _handle_tools_call_scoped(self, request: JsonRpcRequest) -> JsonRpcResponse:
        if self.broker_config is None:
            return JsonRpcResponse.error(request.id, -32000, "broker config is not loaded")
        params = request.params
        if not isinstance(params, dict):
            return JsonRpcResponse.error(request.id, -32602, "tools/call params must be an object")
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return JsonRpcResponse.error(request.id, -32602, "tools/call name and arguments required")
        try:
            session_id = self._session_id_from_params(params)
            session_context = self._session_context_from_params(params)
            profile = self._effective_profile(params, session_context)
        except ValueError as exc:
            return JsonRpcResponse.error(request.id, -32602, str(exc))
        with (
            broker_request_metadata_scope(result_budget_metadata(profile)),
            call_guard_scope(None if profile is None else profile.name),
        ):
            return self._dispatch_tools_call(
                request=request,
                name=name,
                arguments=arguments,
                params=params,
                profile=profile,
                session_id=session_id,
                session_context=session_context,
            )

    def _dispatch_tools_call(
        self,
        *,
        request: JsonRpcRequest,
        name: str,
        arguments: dict[str, Any],
        params: dict[str, Any],
        profile: Any,
        session_id: str | None,
        session_context: dict[str, str],
    ) -> JsonRpcResponse:
        call_upstream = self._call_upstream_for_session(session_id, session_context)
        list_upstream = self._list_upstream_for_session(session_id, session_context)
        canonical_name = profile.canonical_broker_tool_name(name) if profile is not None else name
        if canonical_name.startswith("broker."):
            return self._handle_broker_catalog_tool_call(
                request_id=request.id,
                name=name,
                arguments=arguments,
                profile=profile,
                list_upstream=list_upstream,
                call_upstream=call_upstream,
                session_context=session_context,
                session_id=session_id,
            )
        return self._handle_upstream_tool_call(
            request_id=request.id,
            name=name,
            arguments=arguments,
            params=params,
            profile=profile,
            call_upstream=call_upstream,
            session_context=session_context,
        )

    def _handle_broker_catalog_tool_call(
        self,
        *,
        request_id: str | int | None,
        name: str,
        arguments: dict[str, Any],
        profile: Any,
        list_upstream: Any,
        call_upstream: Any,
        session_context: dict[str, str],
        session_id: str | None,
    ) -> JsonRpcResponse:
        assert self.broker_config is not None
        try:
            result = BrokerCatalogFacade(
                broker_config=self.broker_config,
                profile=profile,
                list_upstream=list_upstream,
                call_upstream=call_upstream,
                call_locks=self._upstream_call_locks,
                status_provider=self._upstream_health_for_status,
                client_cwd=session_context.get("client_cwd"),
                session_id=session_id,
                session_stopper=self._shutdown_session_upstreams,
            ).call_tool(name, arguments)
        except (BrokerToolError, ValueError) as exc:
            return JsonRpcResponse.error(request_id, -32000, str(exc))
        return JsonRpcResponse.result(request_id, result)

    def _handle_upstream_tool_call(
        self,
        *,
        request_id: str | int | None,
        name: str,
        arguments: dict[str, Any],
        params: dict[str, Any],
        profile: Any,
        call_upstream: Any,
        session_context: dict[str, str],
    ) -> JsonRpcResponse:
        assert self.broker_config is not None
        arguments = self._inject_cwd_project_arg(name, arguments, session_context)
        shared_context = HybridRoutingContext.from_params(params)
        try:
            result = HybridToolRouter(
                upstreams=self.broker_config.upstreams,
                settings=self.broker_config.broker,
                profile=profile,
                call_locks=self._upstream_call_locks,
                shared_worker=self._shared_worker_runtime,
            ).call_tool(
                advertised_name=name,
                arguments=arguments,
                edge_caller=call_upstream,
                tenant_context=shared_context.tenant_context,
                team_id=shared_context.team_id,
                quota_snapshot=shared_context.quota_snapshot,
            )
        except (BrokerToolError, ValueError) as exc:
            message = exc.message if isinstance(exc, BrokerToolError) else str(exc)
            return JsonRpcResponse.error(request_id, -32000, message)
        return JsonRpcResponse.result(request_id, result)
