"""DaemonServer._route dispatches through a table; every row must resolve.

The router used to be a 52-branch if/elif chain (cyclomatic complexity 51).
A table is only safer if a typo in it cannot ship: a row naming a missing
method would surface as {"error": "... has no attribute ..."} at request time.
"""

from unittest import mock

from toolrecall.daemon import DaemonServer


def test_every_route_names_a_real_method():
    missing = {
        cmd: name for cmd, name in DaemonServer._ROUTES.items() if not hasattr(DaemonServer, name)
    }
    assert not missing, missing


def test_counted_routes_are_routes():
    assert DaemonServer._COUNTED_ROUTES <= DaemonServer._ROUTES.keys()


def _server():
    srv = DaemonServer.__new__(DaemonServer)
    srv._context = mock.Mock()
    srv._context.is_armed.return_value = True
    return srv


def test_dispatch_calls_the_named_handler_with_the_request():
    srv = _server()
    srv._handle_ping = mock.Mock(return_value={"pong": True})
    assert srv._route({"cmd": "ping"}) == {"pong": True}
    srv._handle_ping.assert_called_once_with({"cmd": "ping"})


def test_unknown_command_and_handler_errors_become_error_dicts():
    srv = _server()
    assert srv._route({"cmd": "nope"}) == {"error": "Unknown command: nope"}
    srv._handle_ping = mock.Mock(side_effect=RuntimeError("boom"))
    assert srv._route({"cmd": "ping"}) == {"error": "boom"}


def test_shutdown_keeps_its_reply():
    srv = _server()
    srv._handle_shutdown = mock.Mock()
    assert srv._route({"cmd": "shutdown"}) == {"result": "Shutting down"}
    srv._handle_shutdown.assert_called_once_with()


def test_counted_commands_go_through_the_tool_counter():
    srv = _server()
    srv._handle_docs_search = mock.Mock(return_value={"result": "x"})
    with mock.patch("toolrecall.daemon._count_tool_call", wraps=lambda c, f, r: f(r)) as counter:
        assert srv._route({"cmd": "docs_search", "query": "q"}) == {"result": "x"}
    counter.assert_called_once()
    assert counter.call_args.args[0] == "docs_search"


def test_agent_id_arms_the_context_flow():
    srv = _server()
    srv._context.is_armed.return_value = False
    srv._handle_ping = mock.Mock(return_value={"pong": True})
    srv._route({"cmd": "ping", "agent_id": "hermes"})
    srv._context.arm.assert_called_once_with(source="ping")
