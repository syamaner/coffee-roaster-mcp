"""Tests for the client-facing MCP tool definitions."""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.types import Tool

from coffee_roaster_mcp import tool_definitions
from coffee_roaster_mcp.hottop_simulation import HottopSimulationComposition
from coffee_roaster_mcp.mcp_server import (
    create_hottop_simulation_mcp_server,
    create_mcp_server,
)

SIMULATION_ONLY = {"get_hottop_reception_evidence"}

# readOnly, destructive, idempotent, openWorld. A new tool must be added here.
EXPECTED_HINTS: dict[str, tuple[bool, bool | None, bool | None, bool]] = {
    "get_server_info": (True, None, None, False),
    "get_runtime_config": (True, None, None, False),
    "get_capture_evidence": (True, None, None, False),
    "get_timing_evidence": (False, False, False, False),
    "get_hottop_reception_evidence": (False, False, False, False),
    "get_roast_state": (False, False, False, False),
    "start_roast_session": (False, False, False, True),
    "finalise_cold_characterisation_session": (False, True, True, False),
    "set_heat": (False, True, True, False),
    "set_fan": (False, True, True, False),
    "contain_heat_fixed_zero": (False, True, True, False),
    "mark_beans_added": (False, False, True, False),
    "mark_first_crack": (False, False, True, False),
    "drop_beans": (False, True, True, False),
    "drop_beans_exact_session": (False, True, True, False),
    "start_cooling": (False, True, False, False),
    "stop_cooling": (False, True, True, False),
    "export_roast_log": (False, False, True, False),
    "emergency_stop": (False, True, False, False),
    "set_recording_metadata": (False, False, True, False),
}


def _tools(server: FastMCP) -> dict[str, Tool]:
    return {tool.name: tool for tool in asyncio.run(server.list_tools())}


def _parameters(schema: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Return every parameter, including those inside ``oneOf`` variants."""
    found = list(cast(dict[str, dict[str, Any]], schema.get("properties", {})).items())
    for variant in cast(list[dict[str, Any]], schema.get("oneOf", [])):
        found.extend(_parameters(variant))
    return found


@pytest.fixture
def normal_tools() -> dict[str, Tool]:
    return _tools(create_mcp_server())


@pytest.fixture
def simulation_tools() -> dict[str, Tool]:
    return _tools(
        create_hottop_simulation_mcp_server(
            config_path="not-read-for-discovery.yaml",
            composition=HottopSimulationComposition(
                clock=lambda: 0.0, receipt_age_bound_seconds=1.0
            ),
        )
    )


def test_every_tool_has_the_expected_hints(
    normal_tools: dict[str, Tool], simulation_tools: dict[str, Tool]
) -> None:
    """Hints are reviewed per tool, so a new tool cannot be added without them."""
    assert normal_tools.keys() == EXPECTED_HINTS.keys() - SIMULATION_ONLY
    assert simulation_tools.keys() == EXPECTED_HINTS.keys()
    assert tool_definitions.TOOL_ANNOTATIONS.keys() == EXPECTED_HINTS.keys()
    for tools in (normal_tools, simulation_tools):
        for name, tool in tools.items():
            hints = tool.annotations
            assert hints is not None, name
            assert (
                hints.readOnlyHint,
                hints.destructiveHint,
                hints.idempotentHint,
                hints.openWorldHint,
            ) == EXPECTED_HINTS[name], name


def test_every_parameter_is_described(
    normal_tools: dict[str, Tool], simulation_tools: dict[str, Tool]
) -> None:
    """Every published parameter explains itself, including in ``oneOf`` variants."""
    for tools in (normal_tools, simulation_tools):
        for name, tool in tools.items():
            for parameter, schema in _parameters(tool.inputSchema):
                assert schema.get("description", "").strip(), f"{name}.{parameter}"


def test_every_tool_publishes_its_reviewed_description(
    simulation_tools: dict[str, Tool],
) -> None:
    """Published text comes from the reviewed table; only one tool keeps its docstring."""
    assert tool_definitions.TOOL_DESCRIPTIONS.keys() == EXPECTED_HINTS.keys() - {
        "set_recording_metadata"
    }
    for name, description in tool_definitions.TOOL_DESCRIPTIONS.items():
        assert simulation_tools[name].description == description


def test_descriptions_name_only_real_tools(simulation_tools: dict[str, Tool]) -> None:
    """A renamed tool must not leave a stale pointer in another tool's description."""
    prefixes = ("get_", "set_", "mark_", "drop_", "start_", "stop_", "contain_", "export_")
    text = " ".join(
        [tool_definitions.SERVER_INSTRUCTIONS, *tool_definitions.TOOL_DESCRIPTIONS.values()]
    )
    words = {word.strip(".,;:()'\"") for word in text.split()}
    mentioned = {word for word in words if word.startswith(prefixes) and "_" in word}
    assert mentioned <= simulation_tools.keys()


@pytest.mark.parametrize(
    "name", ["contain_heat_fixed_zero", "get_timing_evidence", "drop_beans_exact_session"]
)
def test_agent_discovered_schemas_add_only_descriptions(
    normal_tools: dict[str, Tool], name: str
) -> None:
    """RoastPilot Agent rejects these tools if a schema gains any other keyword."""
    schema = normal_tools[name].inputSchema
    assert schema.keys() == {
        "additionalProperties",
        "description",
        "properties",
        "required",
        "title",
        "type",
    }
    allowed = {"title", "description", "type", "const", "pattern"} | {
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
    }
    for parameter, parameter_schema in _parameters(schema):
        assert parameter_schema.keys() <= allowed, parameter
