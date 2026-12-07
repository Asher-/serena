"""Tests for the mcp.py module in serena."""

import asyncio
import dataclasses
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

import psutil
import pytest
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.server import MCPServer as FastMCP
from mcp.server.mcpserver.tools.base import Tool as MCPTool

from serena.agent import Tool, ToolRegistry
from serena.config.context_mode import SerenaAgentContext
from serena.mcp import SerenaMCPFactory, _ToolTimeFile
from serena.repl.facade import ApiScope
from serena.repl.repl import SerenaRepl
from serena.util.logging import AppendingLogHandler
from solidlsp.util.elected_slot import ElectedSlot

make_tool = SerenaMCPFactory.make_mcp_tool


@pytest.fixture(autouse=True)
def restored_switch_interval() -> Iterator[None]:
    """Restores the interpreter's switch interval, which a factory's serving sets, once each test has ended."""
    interval = sys.getswitchinterval()
    yield
    sys.setswitchinterval(interval)


# Create a mock agent for tool initialization
class MockAgent:
    def __init__(self):
        self.project_config = None
        self.serena_config = None

    @staticmethod
    def get_context() -> SerenaAgentContext:
        return SerenaAgentContext.load_default()

    @staticmethod
    def get_repl() -> SerenaRepl:
        return SerenaRepl([], ApiScope())

    @staticmethod
    def is_single_project() -> bool:
        return False


class BaseMockTool(Tool):
    """A mock Tool class for testing."""

    def __init__(self):
        super().__init__(MockAgent())


class BasicTool(BaseMockTool):
    """A mock Tool class for testing."""

    def apply(self, name: str, age: int = 0) -> str:
        """This is a test function.

        :param name: The person's name
        :param age: The person's age
        :return: A greeting message
        """
        return f"Hello {name}, you are {age} years old!"

    def apply_ex(
        self,
        log_call: bool = True,
        catch_exceptions: bool = True,
        mcp_ctx: Context | None = None,
        **kwargs,
    ) -> str:
        """Mock implementation of apply_ex."""
        return self.apply(**kwargs)

    async def apply_ex_async(
        self,
        log_call: bool = True,
        catch_exceptions: bool = True,
        **kwargs,
    ) -> str:
        """Mock implementation of apply_ex_async."""
        return self.apply(**kwargs)


def test_make_tool_basic() -> None:
    """Test that make_tool correctly creates an MCP tool from a Tool object."""
    mock_tool = BasicTool()

    mcp_tool = make_tool(mock_tool)

    # Test that the MCP tool has the correct properties
    assert isinstance(mcp_tool, MCPTool)
    assert mcp_tool.name == "basic"
    assert "This is a test function. Returns A greeting message." in mcp_tool.description

    # Test that the parameters were correctly processed
    parameters = mcp_tool.parameters
    assert "properties" in parameters
    assert "name" in parameters["properties"]
    assert "age" in parameters["properties"]
    assert parameters["properties"]["name"]["description"] == "The person's name."
    assert parameters["properties"]["age"]["description"] == "The person's age."


def test_make_tool_execution() -> None:
    """Test that the execution function created by make_tool works correctly."""
    mock_tool = BasicTool()
    mcp_tool = make_tool(mock_tool)

    # Execute the MCP tool function, a coroutine function the server awaits on its event loop
    result = asyncio.run(mcp_tool.fn(name="Alice", age=30))

    assert result == "Hello Alice, you are 30 years old!"


class SlowTool(BasicTool):
    """A mock tool whose call takes a known time on the event loop."""

    CALL_SECONDS = 0.05

    async def apply_ex_async(self, log_call: bool = True, catch_exceptions: bool = True, **kwargs) -> str:
        """Mock implementation of apply_ex_async, taking :attr:`CALL_SECONDS` before it returns."""
        await asyncio.sleep(self.CALL_SECONDS)
        return self.apply(**kwargs)


class BlockedTool(BasicTool):
    """A mock tool whose call ends only when it is cancelled."""

    async def apply_ex_async(self, log_call: bool = True, catch_exceptions: bool = True, **kwargs) -> str:
        """Mock implementation of apply_ex_async, awaiting an event that is never set."""
        await asyncio.Event().wait()
        return self.apply(**kwargs)


def read_timing_records(timing_file: Path) -> list[list[str]]:
    """
    :return: the records of the timing file, one list of tab-separated fields per line
    """
    return [line.split("\t") for line in timing_file.read_text().splitlines()]


def test_each_tool_call_appends_its_tool_name_and_server_side_time_to_the_named_timing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    timing_file = tmp_path / "tool_time.tsv"
    monkeypatch.setenv("SERENA_TOOL_TIME_FILE", str(timing_file))
    time_file = _ToolTimeFile()
    mcp_tool = make_tool(SlowTool(), time_file=time_file)

    async def call_twice() -> None:
        await mcp_tool.fn(name="Alice", age=30)
        await mcp_tool.fn(name="Bob", age=40)

    asyncio.run(call_twice())
    time_file.close()

    records = read_timing_records(timing_file)
    assert [name for name, _ in records] == [mcp_tool.name, mcp_tool.name]
    assert all(float(milliseconds) >= SlowTool.CALL_SECONDS * 1000 for _, milliseconds in records)


def test_a_tool_call_returns_once_its_line_is_in_the_named_timing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    timing_file = tmp_path / "tool_time.tsv"
    monkeypatch.setenv("SERENA_TOOL_TIME_FILE", str(timing_file))
    opening, released, to_file = threading.Event(), threading.Event(), AppendingLogHandler.to_file

    def held_open(path: Path) -> AppendingLogHandler:
        opening.set()
        released.wait(1)
        return to_file(path)

    monkeypatch.setattr(AppendingLogHandler, "to_file", held_open)
    time_file = _ToolTimeFile()
    mcp_tool = make_tool(BasicTool(), time_file=time_file)

    async def call_while_its_line_is_held() -> bool:
        call = asyncio.create_task(mcp_tool.fn(name="Alice", age=30))
        await asyncio.get_running_loop().run_in_executor(None, opening.wait, 1)
        answered_before_written = call.done()
        released.set()
        await call
        return answered_before_written

    assert asyncio.run(call_while_its_line_is_held()) is False
    time_file.close()


def test_a_cancelled_tool_call_appends_its_tool_name_to_the_named_timing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    timing_file = tmp_path / "tool_time.tsv"
    monkeypatch.setenv("SERENA_TOOL_TIME_FILE", str(timing_file))
    time_file = _ToolTimeFile()
    mcp_tool = make_tool(BlockedTool(), time_file=time_file)

    async def call_and_cancel() -> None:
        call = asyncio.create_task(mcp_tool.fn(name="Alice", age=30))
        # the call begins and awaits the tool before it is cancelled
        await asyncio.sleep(0)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    asyncio.run(call_and_cancel())
    time_file.close()

    assert [name for name, _ in read_timing_records(timing_file)] == [mcp_tool.name]


def test_a_tool_call_writes_no_timing_file_while_no_file_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SERENA_TOOL_TIME_FILE", raising=False)
    monkeypatch.chdir(tmp_path)
    time_file = _ToolTimeFile()
    mcp_tool = make_tool(BasicTool(), time_file=time_file)

    async def call_twice() -> None:
        await mcp_tool.fn(name="Alice", age=30)
        await mcp_tool.fn(name="Bob", age=40)

    asyncio.run(call_twice())
    time_file.close()

    assert list(tmp_path.iterdir()) == []


def test_a_tool_call_is_answered_and_the_failure_logged_when_the_named_timing_file_cannot_be_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("SERENA_TOOL_TIME_FILE", str(tmp_path / "missing" / "tool_time.tsv"))
    time_file = _ToolTimeFile()

    result = asyncio.run(make_tool(BasicTool(), time_file=time_file).fn(name="Alice", age=30))
    time_file.close()

    assert result == "Hello Alice, you are 30 years old!"
    assert "cannot be opened" in caplog.text


def test_appends_racing_the_first_open_are_written_to_one_opened_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    timing_file = tmp_path / "tool_time.tsv"
    monkeypatch.setenv("SERENA_TOOL_TIME_FILE", str(timing_file))
    opened, both_found_it_empty, held, to_file = [], threading.Barrier(2), ElectedSlot.held, AppendingLogHandler.to_file

    def racing_held(slot: ElectedSlot) -> object:
        found = held(slot)
        if threading.current_thread() in appends:
            both_found_it_empty.wait(1)
        return found

    monkeypatch.setattr(ElectedSlot, "held", racing_held)
    monkeypatch.setattr(AppendingLogHandler, "to_file", lambda path: opened.append(path) or to_file(path))
    time_file = _ToolTimeFile()
    appends = [threading.Thread(target=time_file._append, args=(name, 0.0, 0.001)) for name in ("first", "second")]
    for append in appends:
        append.start()
    for append in appends:
        append.join(1)
    time_file.close()

    assert sorted(name for name, _ in read_timing_records(timing_file)) == ["first", "second"]
    assert opened == [timing_file]


def test_the_tools_a_factory_publishes_append_to_the_named_timing_file_until_its_serving_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    timing_file = tmp_path / "tool_time.tsv"
    monkeypatch.setenv("SERENA_TOOL_TIME_FILE", str(timing_file))
    factory = SerenaMCPFactory("stdio")
    monkeypatch.setattr(factory, "_iter_tools", lambda: iter([SlowTool()]))
    server = MagicMock()

    factory._set_mcp_tools(server, openai_tool_compatible=True, structured_output=None)
    asyncio.run(factory.serve(server._tool_manager._tools["slow"].fn(name="Alice", age=30)))

    assert [name for name, _ in read_timing_records(timing_file)] == ["slow"]


def test_a_factory_closes_its_timing_file_off_the_main_thread_once_its_serving_has_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    timing_file = tmp_path / "tool_time.tsv"
    monkeypatch.setenv("SERENA_TOOL_TIME_FILE", str(timing_file))
    closing_threads: list[threading.Thread] = []
    close = AppendingLogHandler.close

    def observed_close(handler: AppendingLogHandler) -> None:
        closing_threads.append(threading.current_thread())
        close(handler)

    monkeypatch.setattr(AppendingLogHandler, "close", observed_close)
    factory = SerenaMCPFactory("stdio")
    monkeypatch.setattr(factory, "_iter_tools", lambda: iter([SlowTool()]))
    server = MagicMock()

    factory._set_mcp_tools(server, openai_tool_compatible=True, structured_output=None)
    asyncio.run(factory.serve(server._tool_manager._tools["slow"].fn(name="Alice", age=30)))

    assert [thread is threading.main_thread() for thread in closing_threads] == [False]
    assert timing_file.resolve() not in [Path(file.path).resolve() for file in psutil.Process().open_files()]


def test_a_factory_closes_its_timing_file_once_its_serving_has_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    timing_file = tmp_path / "tool_time.tsv"
    monkeypatch.setenv("SERENA_TOOL_TIME_FILE", str(timing_file))
    factory = SerenaMCPFactory("stdio")
    monkeypatch.setattr(factory, "_iter_tools", lambda: iter([SlowTool()]))
    server = MagicMock()
    factory._set_mcp_tools(server, openai_tool_compatible=True, structured_output=None)

    async def failing_serving() -> None:
        await server._tool_manager._tools["slow"].fn(name="Alice", age=30)
        raise OSError("the listener failed")

    with pytest.raises(OSError, match="the listener failed"):
        asyncio.run(factory.serve(failing_serving()))

    assert [name for name, _ in read_timing_records(timing_file)] == ["slow"]
    assert timing_file.resolve() not in [Path(file.path).resolve() for file in psutil.Process().open_files()]


def test_a_factory_opens_its_timing_file_off_the_main_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERENA_TOOL_TIME_FILE", str(tmp_path / "tool_time.tsv"))
    opening_threads: list[threading.Thread] = []
    to_file = AppendingLogHandler.to_file

    def observed_open(path: Path) -> AppendingLogHandler:
        opening_threads.append(threading.current_thread())
        return to_file(path)

    monkeypatch.setattr(AppendingLogHandler, "to_file", observed_open)
    factory = SerenaMCPFactory("stdio")
    monkeypatch.setattr(factory, "_iter_tools", lambda: iter([SlowTool()]))
    server = MagicMock()

    factory._set_mcp_tools(server, openai_tool_compatible=True, structured_output=None)
    asyncio.run(factory.serve(server._tool_manager._tools["slow"].fn(name="Alice", age=30)))

    assert len(opening_threads) == 1
    assert opening_threads[0] is not threading.main_thread()


def test_a_factory_with_no_server_to_publish_to_runs_its_serving_to_its_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERENA_TOOL_TIME_FILE", str(tmp_path / "tool_time.tsv"))
    factory = SerenaMCPFactory("stdio")
    served: list[str] = []

    async def serving() -> None:
        served.append("served")

    factory._set_mcp_tools(cast(FastMCP, None), openai_tool_compatible=True, structured_output=None)
    asyncio.run(factory.serve(serving()))

    assert served == ["served"]


def test_a_factory_serves_with_a_switch_interval_of_half_a_millisecond() -> None:
    factory = SerenaMCPFactory("stdio")
    intervals: list[float] = []

    async def serving() -> None:
        intervals.append(sys.getswitchinterval())

    asyncio.run(factory.serve(serving()))

    assert intervals == [0.0005]


def test_a_factory_sets_its_switch_interval_off_the_main_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    setting_threads: list[threading.Thread] = []
    setswitchinterval = sys.setswitchinterval

    def observed_set(interval: float) -> None:
        setting_threads.append(threading.current_thread())
        setswitchinterval(interval)

    monkeypatch.setattr(sys, "setswitchinterval", observed_set)
    factory = SerenaMCPFactory("stdio")

    async def serving() -> None:
        pass

    asyncio.run(factory.serve(serving()))

    assert [thread is threading.main_thread() for thread in setting_threads] == [False]


def test_make_tool_no_params() -> None:
    """Test make_tool with a function that has no parameters."""

    class NoParamsTool(BaseMockTool):
        def apply(self) -> str:
            """This is a test function with no parameters.

            :return: A simple result
            """
            return "Simple result"

        def apply_ex(self, *args, **kwargs) -> str:
            return self.apply()

    tool = NoParamsTool()
    mcp_tool = make_tool(tool)

    assert mcp_tool.name == "no_params"
    assert "This is a test function with no parameters. Returns A simple result." in mcp_tool.description
    # a tool with no parameters publishes only the reserved session-id argument (task://session_identity.5)
    assert list(mcp_tool.parameters["properties"]) == ["_serena_session_id"]


def test_make_tool_no_return_description() -> None:
    """Test make_tool with a function that has no return description."""

    class NoReturnTool(BaseMockTool):
        def apply(self, param: str) -> str:
            """This is a test function.

            :param param: The parameter
            """
            return f"Processed: {param}"

        def apply_ex(self, *args, **kwargs) -> str:
            return self.apply(**kwargs)

    tool = NoReturnTool()
    mcp_tool = make_tool(tool)

    assert mcp_tool.name == "no_return"
    assert mcp_tool.description == "This is a test function."
    assert mcp_tool.parameters["properties"]["param"]["description"] == "The parameter."


def test_make_tool_parameter_not_in_docstring() -> None:
    """Test make_tool when a parameter in properties is not in the docstring."""

    class MissingParamTool(BaseMockTool):
        def apply(self, name: str, missing_param: str = "") -> str:
            """This is a test function.

            :param name: The person's name
            """
            return f"Hello {name}! Missing param: {missing_param}"

        def apply_ex(self, *args, **kwargs) -> str:
            return self.apply(**kwargs)

    tool = MissingParamTool()
    mcp_tool = make_tool(tool)

    assert "name" in mcp_tool.parameters["properties"]
    assert "missing_param" in mcp_tool.parameters["properties"]
    assert mcp_tool.parameters["properties"]["name"]["description"] == "The person's name."
    assert "description" not in mcp_tool.parameters["properties"]["missing_param"]


def test_make_tool_multiline_docstring() -> None:
    """Test make_tool with a complex multi-line docstring."""

    class ComplexDocTool(BaseMockTool):
        def apply(self, project_file_path: str, host: str, port: int) -> str:
            """Create an MCP server.

            This function creates and configures a Model Context Protocol server
            with the specified settings.

            :param project_file_path: The path to the project file, or None
            :param host: The host to bind to
            :param port: The port to bind to
            :return: A configured FastMCP server instance
            """
            return f"Server config: {project_file_path}, {host}:{port}"

        def apply_ex(self, *args, **kwargs) -> str:
            return self.apply(**kwargs)

    tool = ComplexDocTool()
    mcp_tool = make_tool(tool)

    assert "Create an MCP server" in mcp_tool.description
    assert "Returns A configured FastMCP server instance" in mcp_tool.description
    assert mcp_tool.parameters["properties"]["project_file_path"]["description"] == "The path to the project file, or None."
    assert mcp_tool.parameters["properties"]["host"]["description"] == "The host to bind to."
    assert mcp_tool.parameters["properties"]["port"]["description"] == "The port to bind to."


def test_make_tool_capitalization_and_periods() -> None:
    """Test that make_tool properly handles capitalization and periods in descriptions."""

    class FormatTool(BaseMockTool):
        def apply(self, param1: str, param2: str, param3: str) -> str:
            """Test function.

            :param param1: lowercase description
            :param param2: description with period.
            :param param3: description with Capitalized word.
            """
            return f"Formatted: {param1}, {param2}, {param3}"

        def apply_ex(self, *args, **kwargs) -> str:
            return self.apply(**kwargs)

    tool = FormatTool()
    mcp_tool = make_tool(tool)

    assert mcp_tool.parameters["properties"]["param1"]["description"] == "Lowercase description."
    assert mcp_tool.parameters["properties"]["param2"]["description"] == "Description with period."
    assert mcp_tool.parameters["properties"]["param3"]["description"] == "Description with Capitalized word."


def test_make_tool_missing_apply() -> None:
    """Test make_tool with a tool that doesn't have an apply method."""

    class BadTool(BaseMockTool):
        pass

    tool = BadTool()

    with pytest.raises(AttributeError):
        make_tool(tool)


@pytest.mark.parametrize(
    "docstring, expected_description",
    [
        (
            """This is a test function.

            :param param: The parameter
            :return: A result
            """,
            "This is a test function. Returns A result.",
        ),
        (
            """
            :param param: The parameter
            :return: A result
            """,
            "Returns A result.",
        ),
        (
            """
            :param param: The parameter
            """,
            "",
        ),
        ("Description without params.", "Description without params."),
    ],
)
def test_make_tool_descriptions(docstring, expected_description) -> None:
    """Test make_tool with various docstring formats."""

    class TestTool(BaseMockTool):
        def apply(self, param: str) -> str:
            return f"Result: {param}"

        def apply_ex(self, *args, **kwargs) -> str:
            return self.apply(**kwargs)

    # Dynamically set the docstring
    TestTool.apply.__doc__ = docstring

    tool = TestTool()
    mcp_tool = make_tool(tool)

    assert mcp_tool.name == "test"
    assert mcp_tool.description == expected_description


def test_make_tool_without_openai_sanitizing() -> None:
    """Test that make_tool publishes the argument model's schema unsanitized when OpenAI compatibility is off."""
    sanitized = make_tool(BasicTool())
    unsanitized = make_tool(BasicTool(), openai_tool_compatible=False)

    # the OpenAI sanitizing turns an integer into a number restricted to multiples of 1; without it the int parameter
    # keeps the type the argument model emits
    assert sanitized.parameters["properties"]["age"]["type"] == "number"
    assert unsanitized.parameters["properties"]["age"]["type"] == "integer"
    assert "multipleOf" not in unsanitized.parameters["properties"]["age"]


def test_make_tool_description_override() -> None:
    """Test that make_tool publishes the context's description override for a tool in place of its docstring's description."""

    class OverridingAgent(MockAgent):
        @staticmethod
        def get_context() -> SerenaAgentContext:
            return dataclasses.replace(
                SerenaAgentContext.load_default(), tool_description_overrides={"basic": "The overriding description"}
            )

    tool = BasicTool()
    tool.agent = OverridingAgent()  # type: ignore

    mcp_tool = make_tool(tool)

    assert mcp_tool.description == "The overriding description. Returns A greeting message."
    assert "This is a test function" not in mcp_tool.description


def is_test_mock_class(tool_class: type) -> bool:
    """Check if a class is a test mock class."""
    # Check if the class is defined in a test module
    module_name = tool_class.__module__
    return (
        module_name.startswith(("test.", "tests."))
        or "test_" in module_name
        or tool_class.__name__
        in [
            "BaseMockTool",
            "BasicTool",
            "BadTool",
            "NoParamsTool",
            "NoReturnTool",
            "MissingParamTool",
            "ComplexDocTool",
            "FormatTool",
            "NoDescriptionTool",
        ]
    )


@pytest.mark.parametrize("tool_class", ToolRegistry().get_all_tool_classes())
def test_make_tool_all_tools(tool_class) -> None:
    """Test that make_tool works for all tools in the codebase."""
    # Create an instance of the tool
    tool_instance = tool_class(MockAgent())

    # Try to create an MCP tool from it
    mcp_tool = make_tool(tool_instance)

    # Basic validation
    assert isinstance(mcp_tool, MCPTool)
    assert mcp_tool.name == tool_class.get_name_from_cls()

    # The description should be a string (either from docstring or default)
    assert isinstance(mcp_tool.description, str)
