"""The MCP server: each call's input built into its contract class, its output checked against its own.

NanoAgent sends the calls of one model reply at once, in any order. The tools run one at a time, in a
worker thread under one lock, so no two of them touch the checkout together and the call log's order is
the order they ran. Calls that would race each other on the test files (write_test with judge, run_tests
or another write_test of the same file) may not share a reply: the later one to arrive while the other
is still in flight is refused with what to do instead."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from slimconfig import build_output, output_schema, plain_output

from contract import TOOLS, Tool
from plugin import judge, list_files, pin_instance, read_file, run_tests, search, start_instance, write_test

server = Server("issue-repro")
RUN_LOCK = threading.Lock()  # the tools run one at a time
IN_FLIGHT: list[tuple[Tool, str]] = []  # (tool, path written) of each call received and not yet answered
# Calls that may not share a model reply: each would see the test files before or after the other's write.
CLASHES = {
    Tool.WRITE_TEST: (Tool.JUDGE, Tool.RUN_TESTS, Tool.WRITE_TEST),
    Tool.JUDGE: (Tool.WRITE_TEST,),
    Tool.RUN_TESTS: (Tool.WRITE_TEST,),
}
# NanoAgent names the one folder this plugin may write to.
WORKSPACE_ENV = "NANOAGENT_WORKSPACE"
# Each tool's implementation: (its input, the workspace) -> its output, as contract.TOOLS types them.
IMPLEMENTATIONS = {
    Tool.PIN_INSTANCE: pin_instance,
    Tool.START_INSTANCE: start_instance,
    Tool.LIST_FILES: list_files,
    Tool.READ_FILE: read_file,
    Tool.SEARCH: search,
    Tool.WRITE_TEST: write_test,
    Tool.RUN_TESTS: run_tests,
    Tool.JUDGE: judge,
}


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(name=tool.value, inputSchema=output_schema(given), outputSchema=output_schema(made))
        for tool, (given, made) in TOOLS.items()
    ]


def written_path(tool: Tool, arguments: dict[str, Any]) -> str:
    return str(arguments.get("path", "")).strip().strip("/") if tool is Tool.WRITE_TEST else ""


def clash(tool: Tool, path: str) -> str | None:
    """Why ``tool`` may not run beside a call still in flight (one sent in the same model reply), or None."""
    for other, other_path in IN_FLIGHT:
        if other not in CLASHES.get(tool, ()) or (tool is other is Tool.WRITE_TEST and path != other_path):
            continue
        if tool is Tool.WRITE_TEST and other is Tool.WRITE_TEST:
            return f"two write_test calls for {path} came in one reply and would race: write the file once, with all it needs."
        if tool is Tool.WRITE_TEST:
            return (
                f"write_test came in the same reply as {other.value}, which uses the test files as they are, so the two would "
                f"race. Call write_test on its own; then run_tests and judge in the reply after it answers."
            )
        return f"{tool.value} came in the same reply as write_test, which is still writing: call {tool.value} in your next reply, after write_test answers."
    return None


def run_one(tool: Tool, arguments: dict[str, Any]) -> Any:
    given, made = TOOLS[tool]
    with RUN_LOCK:
        output = IMPLEMENTATIONS[tool](build_output(arguments, given), Path(os.environ[WORKSPACE_ENV]))
    if not isinstance(output, made):
        raise TypeError(f"{tool.value} returned {type(output).__name__}, not {made.__name__}")
    return output


@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    # A failure raises; the MCP server returns it as an error result.
    tool = Tool(name)
    path = written_path(tool, arguments)
    refused = clash(tool, path)
    if refused:
        raise RuntimeError(refused)
    entry = (tool, path)
    IN_FLIGHT.append(entry)
    try:
        output = await anyio.to_thread.run_sync(run_one, tool, arguments)
    finally:
        IN_FLIGHT.remove(entry)
    return plain_output(output)


def main() -> None:
    if WORKSPACE_ENV not in os.environ:
        raise SystemExit(f"{WORKSPACE_ENV} is not set: NanoAgent passes the plugin's workspace folder")
    if set(IMPLEMENTATIONS) != set(Tool):
        raise SystemExit("IMPLEMENTATIONS must implement every contract.Tool")

    async def run() -> None:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    anyio.run(run)


if __name__ == "__main__":
    main()
