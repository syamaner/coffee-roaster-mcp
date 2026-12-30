"""In-process MCP tool coverage for RoastPilot."""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import errno
import inspect
import json
import logging
import os
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import Future
from pathlib import Path
from threading import Event, Lock, Thread, get_ident
from types import SimpleNamespace, TracebackType
from typing import Any, Never, TypeVar, cast

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase, FuncMetadata
from pydantic import BaseModel, ConfigDict

import coffee_roaster_mcp.mcp_server as mcp_server
import coffee_roaster_mcp.session as session_module
from coffee_roaster_mcp import tool_definitions
from coffee_roaster_mcp.ambient_runtime import AmbientRuntimeSnapshot, AmbientRuntimeState
from coffee_roaster_mcp.artifacts import ResolvedArtifact, ResolvedDetectorArtifacts
from coffee_roaster_mcp.audio import AudioCaptureSnapshot, AudioWindow
from coffee_roaster_mcp.cold_temperature import (
    COLD_TEMPERATURE_NOT_ELIGIBLE,
    ColdTemperatureProjection,
)
from coffee_roaster_mcp.config import (
    AppConfig,
    ConfigError,
    FirstCrackConfig,
    RecordingConfig,
    RoasterConfig,
)
from coffee_roaster_mcp.detector import (
    FirstCrackDetectorOutput,
    build_first_crack_detector_adapter,
)
from coffee_roaster_mcp.drivers import (
    HOTTOP_DRIVER_NAME,
    HOTTOP_PACKET_LENGTH,
    HOTTOP_PACKET_PREFIX,
    DriverLifecycleEvidence,
    EmergencyStopResult,
    ExactDropArbitration,
    FixedZeroCommandedState,
    HottopReceiptObservation,
    HottopRoasterDriver,
    HottopStartPhase,
    MockRoasterDriver,
    RoasterCapabilities,
    RoasterDriver,
    RoasterState,
    build_hottop_command_packet,
    calculate_hottop_packet_checksum,
)
from coffee_roaster_mcp.first_crack_runtime import (
    FirstCrackRuntimeSnapshot,
    FirstCrackRuntimeState,
    FirstCrackSessionRuntime,
    RecordingArtifactPlan,
)
from coffee_roaster_mcp.hottop_simulation import HottopSimulationComposition
from coffee_roaster_mcp.mcp_server import (
    SDK_REQUEST_LOGGER_NAME,
    ColdCharacterisationObservation,
    DriverEvidenceRead,
    RoasterDeviceState,
    SamplerFinalisationEvidence,
    ServerContext,
    _disconnect_finalisation,  # pyright: ignore[reportPrivateUsage]
    _evidence_admission_rejection,  # pyright: ignore[reportPrivateUsage]
    _fail_closed_after_stale_driver_command,  # pyright: ignore[reportPrivateUsage]
    _fault_active_session_after_sampler_failure,  # pyright: ignore[reportPrivateUsage]
    _finalise_cold_characterisation_session,  # pyright: ignore[reportPrivateUsage]
    _process_ambient_runtime_for_active_session,  # pyright: ignore[reportPrivateUsage]
    _process_auto_t0_for_active_session,  # pyright: ignore[reportPrivateUsage]
    _process_first_crack_runtime_for_active_session,  # pyright: ignore[reportPrivateUsage]
    _read_driver_lifecycle_evidence,  # pyright: ignore[reportPrivateUsage]
    _recording_evidence,  # pyright: ignore[reportPrivateUsage]
    _run_normal_drop_exact_session,  # pyright: ignore[reportPrivateUsage]
    _sample_active_session_telemetry,  # pyright: ignore[reportPrivateUsage]
    _serialize_first_crack_status,  # pyright: ignore[reportPrivateUsage]
    _TelemetrySampler,  # pyright: ignore[reportPrivateUsage]
    build_server_context,
    create_hottop_simulation_mcp_server,
    create_mcp_server,
    quiet_sdk_per_request_log,
)
from coffee_roaster_mcp.session import (
    DriverCommandReservation,
    DriverDropReservation,
    EventLogRecordingError,
    EventPayloadValue,
    MockDropPersistenceTicket,
    NormalDropAdmission,
    NormalDropIdentity,
    NormalDropSettlement,
    RoastEvent,
    RoastSession,
    RoastSessionStore,
    SessionLifecycleError,
    SessionPurpose,
)

_T = TypeVar("_T")


class _AdapterOriginalArguments(ArgModelBase):
    """Minimal source argument model for fixed-zero adapter mechanism tests."""

    marker: str


class _AdapterOutput(BaseModel):
    """Retained structured output model for the metadata-copy witness."""

    marker: str


class _ExtendedFuncMetadata(FuncMetadata):
    """SDK-shaped metadata with one future field the adapter must retain."""

    synthetic_metadata: str


class _MinimalMetadataProbe(BaseModel):
    """Local metadata-shaped Pydantic probe without structured-output attributes."""

    arg_model: type[ArgModelBase]
    marker: str


class _DynamicArgModelMetadataProbe(BaseModel):
    """Metadata probe whose dynamic attribute is not a declared Pydantic field."""

    model_config = ConfigDict(extra="allow")

    marker: str


class _IgnoringCopyMetadataProbe(BaseModel):
    """Metadata probe that returns itself rather than applying model-copy updates."""

    arg_model: type[ArgModelBase]
    marker: str

    def model_copy(
        self, *, update: Mapping[str, Any] | None = None, deep: bool = False
    ) -> _IgnoringCopyMetadataProbe:
        """Intentionally ignore the requested update for the fail-closed mechanism probe."""
        _ = update, deep
        return self


def test_sdk_request_logger_name_matches_installed_sdk() -> None:
    """The pinned SDK logger name must match the SDK we suppress, or the guard misses."""
    import mcp.server.lowlevel.server as sdk_server

    assert sdk_server.logger.name == SDK_REQUEST_LOGGER_NAME


def test_stdio_fixed_zero_schema_is_exactly_two_closed_fields(
    tmp_path: Path,
) -> None:
    """Real stdio exposes exactly the two closed fixed-zero request fields."""
    asyncio.run(_assert_stdio_fixed_zero_schema(tmp_path))


def test_stdio_fixed_zero_rejects_malformed_raw_arguments_before_counted_driver(
    tmp_path: Path,
) -> None:
    """Raw malformed requests fail before the child driver is ever invoked."""
    asyncio.run(_assert_stdio_fixed_zero_raw_boundary(tmp_path))


def test_stdio_fixed_zero_local_cancel_does_not_claim_remote_preemption(tmp_path: Path) -> None:
    """A cancelled local wait can lose its response while the bounded child settles once."""
    asyncio.run(_assert_stdio_fixed_zero_cancel_semantics(tmp_path))


def test_fixed_zero_postcommit_response_conversion_failure_keeps_domain_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An outer serialization failure cannot roll back or relabel committed containment."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session()
    driver = _CountingFixedZeroDriver()
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    tool = server._tool_manager.get_tool("contain_heat_fixed_zero")  # pyright: ignore[reportPrivateUsage]
    assert tool is not None

    def fail_conversion(_metadata: object, _result: object) -> object:
        raise RuntimeError("synthetic response serialization failure")

    monkeypatch.setattr(type(tool.fn_metadata), "convert_result", fail_conversion)
    with pytest.raises(ToolError, match="serialization failure"):
        asyncio.run(
            tool.run(
                {"expected_session_id": session.id, "containment_protocol": "fixed_zero/v1"},
                _ctx(context),
                convert_result=True,
            )
        )

    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.heat_level_percent == 0
    assert snapshot.pending_driver_command_token is None
    assert driver.fixed_zero_calls == 1
    assert driver.emergency_stop_calls == 0


def test_fixed_zero_success_commits_only_heat_clears_reservation_and_admits_control(
    tmp_path: Path,
) -> None:
    """A confirmed command changes heat alone, clears its token, and admits later control."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session()
    context.session_store.record_event(session, "beans_added")
    context.session_store.apply_driver_control_state(
        session,
        heat_level_percent=55,
        fan_level_percent=67,
        cooling_on=True,
    )
    reservation_seen_by_driver: list[tuple[str | None, str | None]] = []

    def record_reservation_before_completion() -> None:
        reservation_seen_by_driver.append(
            (session.pending_driver_command_token, session.pending_driver_command_kind)
        )

    driver = _CountingFixedZeroDriver(on_fixed_zero=record_reservation_before_completion)
    driver.start_cooling()
    driver.set_heat(heat_level_percent=55)
    driver.set_fan(fan_level_percent=67)
    object.__setattr__(context, "roaster_driver", driver)
    events_before = tuple(session.event_timeline)
    server = create_mcp_server()

    result = _call_tool(
        server,
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )

    assert result.outcome == "command_state_returned"
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    driver_state = driver.read_state()
    assert driver_state.heat_level_percent == snapshot.heat_level_percent == 0
    assert snapshot.fan_level_percent == 67
    assert snapshot.cooling_on is True
    assert snapshot.phase == "roasting"
    assert tuple(snapshot.event_timeline) == events_before
    assert snapshot.pending_driver_command_token is None
    assert snapshot.pending_driver_command_kind is None
    assert len(reservation_seen_by_driver) == 1
    assert reservation_seen_by_driver[0][0] is not None
    assert reservation_seen_by_driver[0][1] == "heat_containment"
    assert driver.fixed_zero_calls == 1

    next_control = _call_tool(server, "set_heat", _ctx(context), heat_level_percent=42)
    assert next_control.heat_level_percent == 42
    assert (
        context.session_store.get_session_snapshot(session_id=session.id).heat_level_percent == 42
    )
    assert driver.fixed_zero_calls == 1


def _fixed_zero_stdio_child(
    tmp_path: Path, *, blocked: bool
) -> tuple[StdioServerParameters, Path, Path]:
    """Create a test-only counted mock subprocess without altering production wiring."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text("{}\n", encoding="utf-8")
    count_path = tmp_path / "containment-calls.txt"
    barrier_dir = tmp_path / "barriers"
    barrier_dir.mkdir()
    child_path = tmp_path / "counted_fixed_zero_child.py"
    child_path.write_text(
        """
from __future__ import annotations

import sys
import time
from pathlib import Path

from coffee_roaster_mcp import mcp_server
from coffee_roaster_mcp.drivers import MockRoasterDriver


config_path = Path(sys.argv[1])
count_path = Path(sys.argv[2])
barrier_dir = Path(sys.argv[3])
blocked = sys.argv[4] == "blocked"


class CountedMockDriver(MockRoasterDriver):
    def contain_heat_fixed_zero(self):
        with count_path.open("a", encoding="utf-8") as output:
            output.write("contain\\n")
        if blocked:
            (barrier_dir / "entered").write_text("entered", encoding="utf-8")
            deadline = time.monotonic() + 10
            while not (barrier_dir / "release").exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError("test containment barrier timed out")
                time.sleep(0.01)
        result = super().contain_heat_fixed_zero()
        (barrier_dir / "settled").write_text("settled", encoding="utf-8")
        return result


mcp_server.create_roaster_driver = lambda *_args, **_kwargs: CountedMockDriver()
mcp_server.create_mcp_server(config_path=config_path).run(transport="stdio")
""".lstrip(),
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[1]
    env = {"PYTHONPATH": str(root / "src")}
    return (
        StdioServerParameters(
            command=sys.executable,
            args=[
                str(child_path),
                str(config_path),
                str(count_path),
                str(barrier_dir),
                "blocked" if blocked else "plain",
            ],
            env=env,
            cwd=tmp_path,
        ),
        count_path,
        barrier_dir,
    )


async def _wait_for_test_file(path: Path) -> None:
    """Wait for a controlled child barrier, failing only if the test fixture stalls."""
    deadline = time.monotonic() + 5
    while not path.exists():
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for test barrier {path.name}.")
        await asyncio.sleep(0.01)


async def _call_with_timeout(awaitable: Awaitable[_T], timeout_seconds: float = 5.0) -> _T:
    """Bound one real-stdio await so a stalled test child fails deterministically."""
    return await asyncio.wait_for(awaitable, timeout=timeout_seconds)


async def _assert_stdio_fixed_zero_schema(tmp_path: Path) -> None:
    """Read the concrete fixed-zero stdio schema without dispatching a command."""
    params, count_path, _ = _fixed_zero_stdio_child(tmp_path, blocked=False)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await _call_with_timeout(client.initialize())
        tools = cast(Any, await _call_with_timeout(client.list_tools()))
        schema = next(
            tool.inputSchema for tool in tools.tools if tool.name == "contain_heat_fixed_zero"
        )
        assert schema == {
            "additionalProperties": False,
            "description": "Strict raw SDK-boundary arguments for the fixed-zero containment tool.",
            "properties": {
                "expected_session_id": {
                    "description": tool_definitions.EXACT_SESSION_ID_DESCRIPTION,
                    "maxLength": 128,
                    "minLength": 1,
                    "title": "Expected Session Id",
                    "type": "string",
                },
                "containment_protocol": {
                    "description": tool_definitions.CONTAINMENT_PROTOCOL_DESCRIPTION,
                    "const": "fixed_zero/v1",
                    "title": "Containment Protocol",
                    "type": "string",
                },
            },
            "required": ["expected_session_id", "containment_protocol"],
            "title": "_FixedZeroContainmentArguments",
            "type": "object",
        }

        assert not count_path.exists()


async def _assert_stdio_fixed_zero_raw_boundary(tmp_path: Path) -> None:
    """Send malformed requests and one valid dispatch through the real stdio transport."""
    params, count_path, _ = _fixed_zero_stdio_child(tmp_path, blocked=False)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await _call_with_timeout(client.initialize())
        started = cast(Any, await _call_with_timeout(client.call_tool("start_roast_session", {})))
        session_id = started.structuredContent["session"]["session_id"]
        malformed: list[dict[str, object]] = [
            {},
            {"expected_session_id": session_id},
            {"containment_protocol": "fixed_zero/v1"},
            {"expected_session_id": "", "containment_protocol": "fixed_zero/v1"},
            {"expected_session_id": False, "containment_protocol": "fixed_zero/v1"},
            {"expected_session_id": 0, "containment_protocol": "fixed_zero/v1"},
            {"expected_session_id": 0.0, "containment_protocol": "fixed_zero/v1"},
            {"expected_session_id": None, "containment_protocol": "fixed_zero/v1"},
            {"expected_session_id": session_id, "containment_protocol": False},
            {"expected_session_id": session_id, "containment_protocol": "fixed_zero/v2"},
            {
                "expected_session_id": session_id,
                "containment_protocol": "fixed_zero/v1",
                "unknown": True,
            },
        ]
        for value in (0, 1, False, 0.0, "0", None):
            malformed.append(
                {
                    "expected_session_id": session_id,
                    "containment_protocol": "fixed_zero/v1",
                    "target_heat_level_percent": value,
                }
            )
        for arguments in malformed:
            result = cast(
                Any,
                await _call_with_timeout(client.call_tool("contain_heat_fixed_zero", arguments)),
            )
            assert result.isError
            assert not count_path.exists()

        contained = cast(
            Any,
            await _call_with_timeout(
                client.call_tool(
                    "contain_heat_fixed_zero",
                    {"expected_session_id": session_id, "containment_protocol": "fixed_zero/v1"},
                )
            ),
        )
        assert not contained.isError
        result = contained.structuredContent
        assert result["outcome"] == "command_state_returned"
        assert result["request_dispatch"] == "invoked"
        assert result["commanded_state"] == {
            "driver": "mock",
            "capability_version": 1,
            "heat_level_percent": 0,
            "roast_fan_level_percent": 0,
            "main_fan_level_percent": 0,
            "drum_motor_on": False,
            "cooling_motor_on": False,
            "solenoid_open": False,
        }
        assert count_path.read_text(encoding="utf-8").splitlines() == ["contain"]
        state = cast(
            Any,
            await _call_with_timeout(
                client.call_tool("get_roast_state", {"session_id": session_id})
            ),
        )
        assert state.structuredContent["heat_level_percent"] == 0
        assert state.structuredContent["fan_level_percent"] == 0
        assert state.structuredContent["cooling_on"] is False


async def _assert_stdio_fixed_zero_cancel_semantics(tmp_path: Path) -> None:
    """Cancel only the client wait, then release the server-owned fake command once."""
    params, count_path, barrier_dir = _fixed_zero_stdio_child(tmp_path, blocked=True)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await _call_with_timeout(client.initialize())
        started = cast(Any, await _call_with_timeout(client.call_tool("start_roast_session", {})))
        session_id = started.structuredContent["session"]["session_id"]
        heated = cast(
            Any,
            await _call_with_timeout(client.call_tool("set_heat", {"heat_level_percent": 55})),
        )
        assert not heated.isError
        assert heated.structuredContent["heat_level_percent"] == 55
        pending = asyncio.create_task(
            client.call_tool(
                "contain_heat_fixed_zero",
                {"expected_session_id": session_id, "containment_protocol": "fixed_zero/v1"},
            )
        )
        await _wait_for_test_file(barrier_dir / "entered")
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        (barrier_dir / "release").write_text("release", encoding="utf-8")
        await _wait_for_test_file(barrier_dir / "settled")
        settled = cast(
            Any,
            await _call_with_timeout(
                client.call_tool("get_roast_state", {"session_id": session_id})
            ),
        )
        assert settled.structuredContent["heat_level_percent"] == 0
        assert count_path.read_text(encoding="utf-8").splitlines() == ["contain"]


def test_fixed_zero_registered_tool_rejects_raw_invalid_arguments_before_driver(
    tmp_path: Path,
) -> None:
    """The SDK adapter rejects coercion and extras before fixed-zero dispatch."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session()
    driver = _CountingFixedZeroDriver()
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    tool = server._tool_manager.get_tool("contain_heat_fixed_zero")  # pyright: ignore[reportPrivateUsage]
    assert tool is not None
    assert tool.parameters["additionalProperties"] is False

    invalid_arguments: tuple[dict[str, object], ...] = (
        {},
        {"expected_session_id": "", "containment_protocol": "fixed_zero/v1"},
        {"expected_session_id": False, "containment_protocol": "fixed_zero/v1"},
        {"expected_session_id": 1, "containment_protocol": "fixed_zero/v1"},
        {"expected_session_id": session.id, "containment_protocol": "wrong/v1"},
        {
            "expected_session_id": session.id,
            "containment_protocol": "fixed_zero/v1",
            "target_heat_level_percent": 0,
        },
    )
    for arguments in invalid_arguments:
        with pytest.raises(ToolError):
            asyncio.run(tool.run(arguments, _ctx(context)))
    assert driver.fixed_zero_calls == 0

    result = asyncio.run(
        tool.run(
            {"expected_session_id": session.id, "containment_protocol": "fixed_zero/v1"},
            _ctx(context),
        )
    )
    assert result.outcome == "command_state_returned"
    assert result.commanded_state.heat_level_percent == 0
    assert driver.fixed_zero_calls == 1


@pytest.mark.parametrize(
    "raw_session_id",
    ("true", "false", "null", "{}", "[1]", '"quoted"', "123", "0.0"),
)
def test_fixed_zero_sdk_preparse_preserves_json_looking_string_session_ids(
    tmp_path: Path, raw_session_id: str
) -> None:
    """SDK metadata keeps strict string identities raw before model validation."""
    context = _cold_finalisation_context(tmp_path)
    server = create_mcp_server()
    tool = server._tool_manager.get_tool("contain_heat_fixed_zero")  # pyright: ignore[reportPrivateUsage]
    assert tool is not None
    raw_arguments = {
        "expected_session_id": raw_session_id,
        "containment_protocol": "fixed_zero/v1",
    }

    pre_parsed = tool.fn_metadata.pre_parse_json(raw_arguments)
    assert pre_parsed == raw_arguments
    assert pre_parsed["expected_session_id"] == raw_session_id

    result = asyncio.run(tool.run(raw_arguments, _ctx(context)))
    assert (result.outcome, result.reason_code) == ("refused_identity", "unknown_session")
    assert result.requested_session_id == raw_session_id


def test_fixed_zero_argument_adapter_copies_extended_metadata_without_field_selection() -> None:
    """The new tool replaces only arguments and retains opaque metadata fields."""
    original = _ExtendedFuncMetadata(
        arg_model=_AdapterOriginalArguments,
        output_schema={"type": "object", "title": "retained"},
        output_model=_AdapterOutput,
        wrap_output=True,
        synthetic_metadata="retain-me",
    )
    fixed_zero_tool = SimpleNamespace(fn_metadata=original, parameters={"old": "parameters"})
    other_metadata = FuncMetadata(arg_model=_AdapterOriginalArguments)
    other_tool = SimpleNamespace(fn_metadata=other_metadata, parameters={"other": "parameters"})
    mcp = _metadata_adapter_test_mcp(fixed_zero_tool, other_tool)

    mcp_server._install_fixed_zero_argument_adapter(mcp)  # pyright: ignore[reportPrivateUsage]

    adapted = fixed_zero_tool.fn_metadata
    assert isinstance(adapted, _ExtendedFuncMetadata)
    assert adapted is not original
    assert original.arg_model is _AdapterOriginalArguments
    assert adapted.arg_model is mcp_server._FixedZeroContainmentArguments  # pyright: ignore[reportPrivateUsage]
    assert adapted.output_schema == {"type": "object", "title": "retained"}
    assert adapted.output_model is _AdapterOutput
    assert adapted.wrap_output is True
    assert adapted.synthetic_metadata == "retain-me"
    assert fixed_zero_tool.parameters == (
        mcp_server._FixedZeroContainmentArguments.model_json_schema(by_alias=True)  # pyright: ignore[reportPrivateUsage]
    )
    assert other_tool.fn_metadata is other_metadata
    assert other_tool.parameters == {"other": "parameters"}


def test_fixed_zero_argument_adapter_minimal_metadata_probe_uses_only_model_copy() -> None:
    """Local mechanism probe, not old-SDK compatibility: no output attributes are read."""
    original = _MinimalMetadataProbe(
        arg_model=_AdapterOriginalArguments,
        marker="minimal-metadata-probe",
    )
    fixed_zero_tool = SimpleNamespace(fn_metadata=original, parameters={})
    other_tool = SimpleNamespace(fn_metadata=FuncMetadata(arg_model=_AdapterOriginalArguments))
    mcp = _metadata_adapter_test_mcp(fixed_zero_tool, other_tool)

    mcp_server._install_fixed_zero_argument_adapter(mcp)  # pyright: ignore[reportPrivateUsage]

    adapted = fixed_zero_tool.fn_metadata
    assert isinstance(adapted, _MinimalMetadataProbe)
    assert adapted.marker == "minimal-metadata-probe"
    assert original.arg_model is _AdapterOriginalArguments
    assert adapted.arg_model is mcp_server._FixedZeroContainmentArguments  # pyright: ignore[reportPrivateUsage]
    assert not hasattr(adapted, "output_schema")
    assert not hasattr(adapted, "output_model")
    assert not hasattr(adapted, "wrap_output")


def test_fixed_zero_argument_adapter_fails_closed_for_dynamic_undeclared_binding() -> None:
    """A dynamic extra can copy correctly but is never an accepted declared binding."""
    metadata = _DynamicArgModelMetadataProbe.model_validate(
        {"marker": "dynamic-only", "arg_model": _AdapterOriginalArguments}
    )
    assert "arg_model" not in type(metadata).model_fields
    copied = metadata.model_copy(
        update={"arg_model": mcp_server._FixedZeroContainmentArguments}  # pyright: ignore[reportPrivateUsage]
    )
    assert copied.model_extra is not None
    assert copied.model_extra["arg_model"] is mcp_server._FixedZeroContainmentArguments  # pyright: ignore[reportPrivateUsage]

    original_parameters = {"old": "parameters"}
    fixed_zero_tool = SimpleNamespace(fn_metadata=metadata, parameters=original_parameters)
    other_tool = SimpleNamespace(fn_metadata=FuncMetadata(arg_model=_AdapterOriginalArguments))
    mcp = _metadata_adapter_test_mcp(fixed_zero_tool, other_tool)

    with pytest.raises(RuntimeError, match="argument adapter is unsupported"):
        mcp_server._install_fixed_zero_argument_adapter(mcp)  # pyright: ignore[reportPrivateUsage]

    assert fixed_zero_tool.fn_metadata is metadata
    assert fixed_zero_tool.parameters is original_parameters


def test_fixed_zero_argument_adapter_fails_closed_when_copy_ignores_binding() -> None:
    """A declared binding whose copy ignores replacement fails before tool assignment."""
    metadata = _IgnoringCopyMetadataProbe(
        arg_model=_AdapterOriginalArguments,
        marker="ignores-update",
    )
    original_parameters = {"old": "parameters"}
    fixed_zero_tool = SimpleNamespace(fn_metadata=metadata, parameters=original_parameters)
    other_tool = SimpleNamespace(fn_metadata=FuncMetadata(arg_model=_AdapterOriginalArguments))
    mcp = _metadata_adapter_test_mcp(fixed_zero_tool, other_tool)

    with pytest.raises(RuntimeError, match="argument adapter is unsupported"):
        mcp_server._install_fixed_zero_argument_adapter(mcp)  # pyright: ignore[reportPrivateUsage]

    assert fixed_zero_tool.fn_metadata is metadata
    assert fixed_zero_tool.parameters is original_parameters


def _metadata_adapter_test_mcp(
    fixed_zero_tool: SimpleNamespace, other_tool: SimpleNamespace
) -> FastMCP:
    """Build the smallest private-manager shape needed to exercise the adapter."""
    tools = {"contain_heat_fixed_zero": fixed_zero_tool, "unaffected": other_tool}

    def get_tool(name: str) -> SimpleNamespace | None:
        return tools.get(name)

    return cast(FastMCP, SimpleNamespace(_tool_manager=SimpleNamespace(get_tool=get_tool)))


def test_fixed_zero_unknown_driver_result_retains_only_matching_reservation(tmp_path: Path) -> None:
    """A raised command result blocks ordinary retries without a cleanup fallback."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session()
    driver = _CountingFixedZeroDriver(raise_on_fixed_zero=True)
    object.__setattr__(context, "roaster_driver", driver)
    result = _call_tool(
        create_mcp_server(),
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )
    assert result.outcome == "unknown_driver_result"
    assert result.reason_code == "driver_raised"
    assert result.commanded_state is None
    assert result.session_projection == "unknown"
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.pending_driver_command_kind == "heat_containment"
    retry = _call_tool(
        create_mcp_server(),
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )
    assert retry.outcome == "refused_busy"
    assert retry.reason_code == "command_in_progress"
    assert driver.fixed_zero_calls == 1


def test_fixed_zero_typed_malformed_driver_evidence_is_unknown_without_cleanup(
    tmp_path: Path,
) -> None:
    """A malformed instance of the typed driver value is not trusted by its class alone."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session()
    driver = _CountingFixedZeroDriver(fixed_zero_outcome="typed_malformed")
    object.__setattr__(context, "roaster_driver", driver)
    result = _call_tool(
        create_mcp_server(),
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )
    assert (result.outcome, result.reason_code) == (
        "unknown_driver_result",
        "driver_result_invalid",
    )
    assert result.commanded_state is None
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.pending_driver_command_kind == "heat_containment"
    assert driver.fixed_zero_calls == 1
    assert driver.emergency_stop_calls == 0


def test_fixed_zero_valid_but_different_driver_identity_is_unknown_without_cleanup(
    tmp_path: Path,
) -> None:
    """A typed zero-state from another valid driver never settles mock ownership."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session()
    driver = _CountingFixedZeroDriver(fixed_zero_outcome="driver_identity_mismatch")
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()

    result = _call_tool(
        server,
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )

    assert (result.outcome, result.reason_code) == (
        "unknown_driver_result",
        "driver_result_invalid",
    )
    assert result.commanded_state is None
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.pending_driver_command_token is not None
    assert snapshot.pending_driver_command_kind == "heat_containment"
    assert driver.fixed_zero_calls == 1
    assert driver.emergency_stop_calls == 0
    retry = _call_tool(
        server,
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )
    assert (retry.outcome, retry.reason_code) == ("refused_busy", "command_in_progress")
    assert driver.fixed_zero_calls == 1


def test_fixed_zero_stale_completion_uses_existing_fail_closed_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid result with lifecycle loss preserves the existing stale fallback."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session()
    driver = _CountingFixedZeroDriver()
    object.__setattr__(context, "roaster_driver", driver)

    def stale_completion(*_args: object, **_kwargs: object) -> RoastSession:
        raise SessionLifecycleError("synthetic ownership changed")

    monkeypatch.setattr(
        context.session_store, "complete_fixed_zero_containment_snapshot", stale_completion
    )
    result = _call_tool(
        create_mcp_server(),
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )
    assert result.outcome == "unknown_completion"
    assert result.reason_code == "projection_unconfirmed"
    assert result.commanded_state is not None
    assert driver.emergency_stop_calls == 1


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    (("containment_version", 1.0), ("containment_version", True), ("automatic_retry_permitted", 0)),
)
def test_fixed_zero_result_rejects_coercible_closed_literals(
    field: str, invalid_value: object
) -> None:
    """Closed result literals reject values Pydantic Literal would otherwise coerce."""
    payload: dict[str, object] = {
        "containment_protocol": "fixed_zero/v1",
        "containment_version": 1,
        "outcome": "command_state_returned",
        "request_dispatch": "invoked",
        "automatic_retry_permitted": False,
        "requested_session_id": "session",
        "validated_session_id": "session",
        "commanded_state": {
            "driver": "mock",
            "capability_version": 1,
            "heat_level_percent": 0,
            "roast_fan_level_percent": 0,
            "main_fan_level_percent": 0,
            "drum_motor_on": False,
            "cooling_motor_on": False,
            "solenoid_open": False,
        },
        "session_projection": "recorded_in_memory",
        "durability": "not_provided_by_this_tool",
        "reason_code": None,
    }
    payload[field] = invalid_value
    with pytest.raises(ValueError):
        mcp_server.FixedZeroContainmentResult.model_validate(payload)


@pytest.mark.parametrize("invalid_driver", ("!mock!", "mock\\n", "Mock"))
def test_fixed_zero_result_requires_full_ascii_driver_identity(invalid_driver: str) -> None:
    """Driver identity is full-match ASCII grammar, never a substring search."""
    with pytest.raises(ValueError, match="full ASCII"):
        mcp_server.FixedZeroCommandedStateResult.model_validate(
            {
                "driver": invalid_driver,
                "capability_version": 1,
                "heat_level_percent": 0,
                "roast_fan_level_percent": 0,
                "main_fan_level_percent": 0,
                "drum_motor_on": False,
                "cooling_motor_on": False,
                "solenoid_open": False,
            }
        )


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    (("capability_version", 1.0), ("capability_version", True), ("heat_level_percent", False)),
)
def test_fixed_zero_wire_state_rejects_coercible_literals(
    field: str, invalid_value: object
) -> None:
    """Nested closed evidence rejects coercible version and fixed-zero literals."""
    payload: dict[str, object] = {
        "driver": "mock",
        "capability_version": 1,
        "heat_level_percent": 0,
        "roast_fan_level_percent": 0,
        "main_fan_level_percent": 0,
        "drum_motor_on": False,
        "cooling_motor_on": False,
        "solenoid_open": False,
    }
    payload[field] = invalid_value
    with pytest.raises(ValueError):
        mcp_server.FixedZeroCommandedStateResult.model_validate(payload)


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    (
        ("roast_fan_level_percent", -1),
        ("roast_fan_level_percent", 101),
        ("main_fan_level_percent", -1),
        ("main_fan_level_percent", 101),
    ),
)
def test_fixed_zero_wire_state_rejects_out_of_range_fan_percent(
    field: str, invalid_value: int
) -> None:
    """G: both fan evidence fields reject bounded values outside 0 through 100."""
    payload = _fixed_zero_evidence_payload()
    payload[field] = invalid_value
    with pytest.raises(ValueError):
        mcp_server.FixedZeroCommandedStateResult.model_validate(payload)


def test_fixed_zero_result_rejects_nonmapping_business_value() -> None:
    """G: the outer closed business result must be a mapping before row validation."""
    with pytest.raises(TypeError, match="result must be a mapping"):
        mcp_server.FixedZeroContainmentResult.model_validate([])


def test_fixed_zero_result_rejects_unequal_requested_and_validated_ids() -> None:
    """G: a valid row still refuses a validated identity from another session."""
    payload = _fixed_zero_result_payload("refused_capability", "capability_absent")
    payload["validated_session_id"] = "different-session"
    with pytest.raises(ValueError, match="must equal requested_session_id"):
        mcp_server.FixedZeroContainmentResult.model_validate(payload)


@pytest.mark.parametrize(
    ("outcome", "valid_reason", "inappropriate_reason", "message"),
    (
        ("refused_identity", "unknown_session", None, "invalid reason code"),
        ("refused_capability", "capability_absent", "driver_raised", "invalid reason code"),
        ("refused_busy", "command_in_progress", None, "invalid reason code"),
        ("command_state_returned", None, "driver_raised", "Successful fixed-zero result"),
        ("unknown_driver_result", "driver_raised", None, "invalid reason code"),
        ("unknown_completion", "projection_unconfirmed", "driver_raised", "invalid reason code"),
    ),
)
def test_fixed_zero_result_rejects_inappropriate_or_null_reason_in_each_row(
    outcome: str,
    valid_reason: str | None,
    inappropriate_reason: str | None,
    message: str,
) -> None:
    """G: each otherwise-valid outcome row requires exactly its permitted reason shape."""
    payload = _fixed_zero_result_payload(outcome, valid_reason)
    payload["reason_code"] = inappropriate_reason
    with pytest.raises(ValueError, match=message):
        mcp_server.FixedZeroContainmentResult.model_validate(payload)


@pytest.mark.parametrize("mutation", ("missing", "extra", "not_mapping"))
def test_fixed_zero_wire_state_rejects_closed_shape(mutation: str) -> None:
    """The eight-key evidence DTO rejects missing/extra keys and non-mappings."""
    payload: object = _fixed_zero_evidence_payload()
    if mutation == "missing":
        assert isinstance(payload, dict)
        del payload["solenoid_open"]
    elif mutation == "extra":
        assert isinstance(payload, dict)
        payload["unexpected"] = True
    else:
        payload = []
    with pytest.raises((TypeError, ValueError)):
        mcp_server.FixedZeroCommandedStateResult.model_validate(payload)


@pytest.mark.parametrize("driver_outcome", ("raise", "missing", "malformed"))
def test_fixed_zero_invalid_evidence_precedes_independent_emergency_supersession(
    tmp_path: Path, driver_outcome: str
) -> None:
    """F2: public emergency completes while a driver result is intentionally blocked."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session()
    server = create_mcp_server()
    entered = Event()
    release = Event()

    def block_driver_result() -> None:
        entered.set()
        assert release.wait(timeout=1.0)

    driver = _CountingFixedZeroDriver(
        fixed_zero_outcome=driver_outcome,
        on_fixed_zero=block_driver_result,
    )
    object.__setattr__(context, "roaster_driver", driver)
    results: list[object] = []
    errors: list[BaseException] = []
    containment = Thread(
        target=_record_tool_result,
        args=(results, errors, server, "contain_heat_fixed_zero", _ctx(context)),
        kwargs={
            "expected_session_id": session.id,
            "containment_protocol": "fixed_zero/v1",
        },
    )
    containment.start()
    try:
        assert entered.wait(timeout=1.0)
        emergency = _call_tool(
            server,
            "emergency_stop",
            _ctx(context),
            reason="F2 independent emergency",
        )
        assert emergency.event.kind == "fault"
    finally:
        release.set()
        containment.join(timeout=1.0)

    assert not containment.is_alive()
    assert errors == [] and len(results) == 1
    result = cast(Any, results[0])
    assert result.outcome == "unknown_driver_result"
    assert result.commanded_state is None
    assert result.session_projection == "unknown"
    assert (
        result.reason_code
        == {
            "raise": "driver_raised",
            "missing": "driver_result_missing",
            "malformed": "driver_result_invalid",
        }[driver_outcome]
    )
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.pending_driver_command_token is None
    assert context.session_store.get_latest_session() is session
    assert session.active is False
    assert driver.fixed_zero_calls == 1
    assert driver.emergency_stop_calls == 1


@pytest.mark.parametrize("driver_outcome", ("raise", "missing", "malformed"))
def test_fixed_zero_invalid_evidence_precedes_controlled_replacement_ownership(
    tmp_path: Path, driver_outcome: str
) -> None:
    """F2 controlled fault injection: new ownership cannot rewrite invalid evidence."""
    context = _cold_finalisation_context(tmp_path)
    old_session = context.session_store.start_session()
    server = create_mcp_server()

    def replace_session_for_controlled_fault_injection() -> None:
        context.session_store.stop_session()
        context.session_store.start_session()

    driver = _CountingFixedZeroDriver(
        fixed_zero_outcome=driver_outcome,
        on_fixed_zero=replace_session_for_controlled_fault_injection,
    )
    object.__setattr__(context, "roaster_driver", driver)
    result = _call_tool(
        server,
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=old_session.id,
        containment_protocol="fixed_zero/v1",
    )

    assert result.outcome == "unknown_driver_result"
    assert result.commanded_state is None
    assert result.session_projection == "unknown"
    old_snapshot = context.session_store.get_session_snapshot(session_id=old_session.id)
    new_session = context.session_store.get_active_session()
    assert new_session is not None and new_session.id != old_session.id
    assert old_snapshot.pending_driver_command_kind == "heat_containment"
    assert new_session.pending_driver_command_token is None
    assert driver.emergency_stop_calls == 0


def test_fixed_zero_valid_evidence_with_controlled_replacement_is_unknown_completion(
    tmp_path: Path,
) -> None:
    """F2 controlled fault injection: valid evidence plus ownership loss is distinct."""
    context = _cold_finalisation_context(tmp_path)
    old_session = context.session_store.start_session()
    server = create_mcp_server()

    def replace_session_for_controlled_fault_injection() -> None:
        context.session_store.stop_session()
        context.session_store.start_session()

    driver = _CountingFixedZeroDriver(
        on_fixed_zero=replace_session_for_controlled_fault_injection,
    )
    object.__setattr__(context, "roaster_driver", driver)
    result = _call_tool(
        server,
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=old_session.id,
        containment_protocol="fixed_zero/v1",
    )

    assert result.outcome == "unknown_completion"
    assert result.reason_code == "completion_ownership_changed"
    assert result.commanded_state is not None
    assert result.session_projection == "unknown"
    new_session = context.session_store.get_active_session()
    assert new_session is not None and new_session.id != old_session.id
    assert new_session.pending_driver_command_token is None
    assert driver.emergency_stop_calls == 0


@pytest.mark.parametrize("partial_projection", (False, True))
def test_fixed_zero_matching_projection_failure_retains_exact_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, partial_projection: bool
) -> None:
    """Matching-owner projection failure never clears, retries, or calls stale fallback."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session()
    context.session_store.set_heat(session, heat_level_percent=55)
    driver = _CountingFixedZeroDriver()
    driver.set_heat(heat_level_percent=55)
    object.__setattr__(context, "roaster_driver", driver)

    def fail_projection(
        supplied_session: RoastSession, *, reservation: DriverCommandReservation
    ) -> RoastSession:
        assert supplied_session is session
        assert reservation.kind == "heat_containment"
        if partial_projection:
            session.heat_level_percent = 0
        raise RuntimeError("synthetic projection failure")

    monkeypatch.setattr(
        context.session_store, "complete_fixed_zero_containment_snapshot", fail_projection
    )
    server = create_mcp_server()
    result = _call_tool(
        server,
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )

    assert result.outcome == "unknown_completion"
    assert result.reason_code == "projection_unconfirmed"
    assert result.commanded_state is not None
    assert result.session_projection == "unknown"
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.pending_driver_command_kind == "heat_containment"
    assert snapshot.heat_level_percent == (0 if partial_projection else 55)
    assert driver.fixed_zero_calls == 1
    assert driver.emergency_stop_calls == 0
    retry = _call_tool(
        server,
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )
    assert retry.outcome == "refused_busy"
    assert driver.fixed_zero_calls == 1


def test_fixed_zero_unresolved_reservation_blocks_real_public_session_replacement(
    tmp_path: Path,
) -> None:
    """The public lifecycle refuses replacement while matching uncertainty remains."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session()
    driver = _CountingFixedZeroDriver(fixed_zero_outcome="raise")
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    _call_tool(
        server,
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )
    with pytest.raises(SessionLifecycleError, match="active roast session"):
        _call_tool(server, "start_roast_session", _ctx(context))
    assert context.session_store.get_active_session() is session
    assert session.pending_driver_command_kind == "heat_containment"


@pytest.mark.parametrize(
    ("setup", "expected_reason"),
    (
        ("none", "unknown_session"),
        ("unknown", "unknown_session"),
        ("older", "not_latest_session"),
        ("stopped", "session_not_active"),
        ("faulted", "session_faulted"),
    ),
)
def test_fixed_zero_identity_refusals_never_invoke_driver(
    tmp_path: Path, setup: str, expected_reason: str
) -> None:
    """A/B: every current-identity rejection is a zero-driver refusal."""
    context = _cold_finalisation_context(tmp_path)
    driver = _CountingFixedZeroDriver()
    object.__setattr__(context, "roaster_driver", driver)
    expected_session_id = "unknown"
    if setup != "none":
        selected = context.session_store.start_session()
        expected_session_id = selected.id if setup != "unknown" else "unknown"
        if setup == "older":
            context.session_store.stop_session()
            context.session_store.start_session()
        elif setup == "stopped":
            context.session_store.stop_session()
        elif setup == "faulted":
            context.session_store.record_event(selected, "fault")
    result = _call_tool(
        create_mcp_server(),
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=expected_session_id,
        containment_protocol="fixed_zero/v1",
    )
    assert result.outcome == "refused_identity"
    assert result.reason_code == expected_reason
    assert result.validated_session_id is None
    assert result.commanded_state is None
    assert driver.fixed_zero_calls == driver.emergency_stop_calls == 0


def test_fixed_zero_revalidates_identity_at_reservation_without_driver_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B: replacement after initial identity inspection remains a refusal."""
    context = _cold_finalisation_context(tmp_path)
    old_session = context.session_store.start_session()
    driver = _CountingFixedZeroDriver()
    object.__setattr__(context, "roaster_driver", driver)
    inspect_identity = context.session_store.inspect_fixed_zero_containment_identity

    def replace_after_inspection(expected_session_id: str) -> str | None:
        result = inspect_identity(expected_session_id)
        context.session_store.stop_session()
        context.session_store.start_session()
        return result

    monkeypatch.setattr(
        context.session_store,
        "inspect_fixed_zero_containment_identity",
        replace_after_inspection,
    )
    result = _call_tool(
        create_mcp_server(),
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=old_session.id,
        containment_protocol="fixed_zero/v1",
    )
    assert (result.outcome, result.reason_code) == ("refused_identity", "not_latest_session")
    assert driver.fixed_zero_calls == driver.emergency_stop_calls == 0


def test_fixed_zero_finalisation_conflict_is_busy_without_driver_call(tmp_path: Path) -> None:
    """B: finalisation owns admission before containment can dispatch."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session(purpose="cold_characterisation")
    admitted, rejection, _ = context.session_store.begin_finalisation(session.id)
    assert admitted is session and rejection is None
    driver = _CountingFixedZeroDriver()
    object.__setattr__(context, "roaster_driver", driver)
    result = _call_tool(
        create_mcp_server(),
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )
    assert (result.outcome, result.reason_code) == ("refused_busy", "finalisation_in_progress")
    assert driver.fixed_zero_calls == driver.emergency_stop_calls == 0


def test_fixed_zero_control_conflict_release_never_resends_without_new_request(
    tmp_path: Path,
) -> None:
    """Releasing one real control token does not implicitly dispatch containment."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session()
    driver = _CountingFixedZeroDriver()
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    control_reservation = context.session_store.reserve_driver_command(session, kind="control")

    refused = _call_tool(
        server,
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )

    assert (refused.outcome, refused.reason_code) == ("refused_busy", "command_in_progress")
    assert refused.request_dispatch == "not_invoked"
    assert refused.commanded_state is None
    held = context.session_store.get_session_snapshot(session_id=session.id)
    assert held.pending_driver_command_token == control_reservation.token
    assert held.pending_driver_command_kind == "control"
    assert driver.fixed_zero_calls == 0

    context.session_store.clear_driver_command_reservation(session, control_reservation)
    _call_tool(server, "get_roast_state", _ctx(context), session_id=session.id)
    released = context.session_store.get_session_snapshot(session_id=session.id)
    assert released.pending_driver_command_token is None
    assert released.pending_driver_command_kind is None
    assert driver.fixed_zero_calls == 0

    explicit = _call_tool(
        server,
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )
    assert explicit.outcome == "command_state_returned"
    assert driver.fixed_zero_calls == 1


@pytest.mark.parametrize(
    ("capability", "port", "expected_reason"),
    (
        ("absent", "present", "capability_absent"),
        ("unsupported", "present", "capability_version_unsupported"),
        ("wrong_version_type", "present", "capability_malformed"),
        ("boolean_version", "present", "capability_malformed"),
        ("wrong_declaration", "present", "capability_malformed"),
        ("unreadable", "present", "capability_unreadable"),
        ("identity_mismatch", "present", "capability_malformed"),
        ("invalid_matching_identifier", "present", "capability_malformed"),
        ("supported", "missing", "capability_port_missing"),
        ("supported", "unreadable", "capability_unreadable"),
    ),
)
def test_fixed_zero_capability_refusals_are_zero_driver_paths(
    tmp_path: Path, capability: str, port: str, expected_reason: str
) -> None:
    """C: declaration/port variants fail closed before containment or fallback."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session()
    driver = _ConfigurableFixedZeroDriver(capability_mode=capability, port_mode=port)
    object.__setattr__(context, "roaster_driver", driver)
    result = _call_tool(
        create_mcp_server(),
        "contain_heat_fixed_zero",
        _ctx(context),
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )
    assert (result.outcome, result.reason_code) == ("refused_capability", expected_reason)
    assert result.validated_session_id == session.id
    assert result.commanded_state is None
    assert driver.fixed_zero_calls == driver.emergency_stop_calls == 0
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.pending_driver_command_token is None
    assert snapshot.heat_level_percent == 0


def _fixed_zero_result_payload(outcome: str, reason_code: str | None) -> dict[str, object]:
    """Build one valid result-matrix row for closed-wire validation tests."""
    invoked = outcome in {"command_state_returned", "unknown_driver_result", "unknown_completion"}
    evidence_required = outcome in {"command_state_returned", "unknown_completion"}
    return {
        "containment_protocol": "fixed_zero/v1",
        "containment_version": 1,
        "outcome": outcome,
        "request_dispatch": "invoked" if invoked else "not_invoked",
        "automatic_retry_permitted": False,
        "requested_session_id": "session",
        "validated_session_id": None if outcome == "refused_identity" else "session",
        "commanded_state": _fixed_zero_evidence_payload() if evidence_required else None,
        "session_projection": (
            "recorded_in_memory"
            if outcome == "command_state_returned"
            else "unknown"
            if invoked
            else "not_changed"
        ),
        "durability": "not_provided_by_this_tool",
        "reason_code": reason_code,
    }


def _fixed_zero_evidence_payload() -> dict[str, object]:
    """Build the one valid eight-field fixed-zero evidence value."""
    return {
        "driver": "mock",
        "capability_version": 1,
        "heat_level_percent": 0,
        "roast_fan_level_percent": 0,
        "main_fan_level_percent": 0,
        "drum_motor_on": False,
        "cooling_motor_on": False,
        "solenoid_open": False,
    }


@pytest.mark.parametrize(
    ("outcome", "reason_code"),
    (
        ("refused_identity", "unknown_session"),
        ("refused_identity", "not_latest_session"),
        ("refused_identity", "session_not_active"),
        ("refused_identity", "session_faulted"),
        ("refused_capability", "capability_absent"),
        ("refused_capability", "capability_version_unsupported"),
        ("refused_capability", "capability_malformed"),
        ("refused_capability", "capability_unreadable"),
        ("refused_capability", "capability_port_missing"),
        ("refused_busy", "finalisation_in_progress"),
        ("refused_busy", "command_in_progress"),
        ("command_state_returned", None),
        ("unknown_driver_result", "driver_raised"),
        ("unknown_driver_result", "driver_result_missing"),
        ("unknown_driver_result", "driver_result_invalid"),
        ("unknown_completion", "completion_ownership_changed"),
        ("unknown_completion", "projection_unconfirmed"),
    ),
)
def test_fixed_zero_result_accepts_every_closed_matrix_row(
    outcome: str, reason_code: str | None
) -> None:
    """G: each allowed outcome/reason row is accepted without coercion."""
    result = mcp_server.FixedZeroContainmentResult.model_validate(
        _fixed_zero_result_payload(outcome, reason_code)
    )
    assert result.outcome == outcome
    assert result.reason_code == reason_code


@pytest.mark.parametrize(
    ("outcome", "field", "value"),
    (
        ("refused_identity", "request_dispatch", "invoked"),
        ("refused_capability", "validated_session_id", None),
        ("refused_busy", "commanded_state", _fixed_zero_evidence_payload()),
        ("command_state_returned", "reason_code", "driver_raised"),
        ("unknown_driver_result", "commanded_state", _fixed_zero_evidence_payload()),
        ("unknown_completion", "session_projection", "recorded_in_memory"),
    ),
)
def test_fixed_zero_result_rejects_cross_outcome_combinations(
    outcome: str, field: str, value: object
) -> None:
    """G: each outcome row rejects a causal impossible wire combination."""
    reasons = {
        "refused_identity": "unknown_session",
        "refused_capability": "capability_absent",
        "refused_busy": "command_in_progress",
        "command_state_returned": None,
        "unknown_driver_result": "driver_raised",
        "unknown_completion": "projection_unconfirmed",
    }
    payload = _fixed_zero_result_payload(outcome, reasons[outcome])
    payload[field] = value
    with pytest.raises(ValueError):
        mcp_server.FixedZeroContainmentResult.model_validate(payload)


@pytest.mark.parametrize("mutation", ("missing", "extra", "blank_id", "long_id"))
def test_fixed_zero_result_rejects_missing_extra_and_invalid_session_grammar(mutation: str) -> None:
    """G: result keys and bounded request identity stay closed."""
    payload = _fixed_zero_result_payload("command_state_returned", None)
    if mutation == "missing":
        del payload["durability"]
    elif mutation == "extra":
        payload["unexpected"] = "value"
    else:
        payload["requested_session_id"] = "" if mutation == "blank_id" else "x" * 129
    with pytest.raises(ValueError):
        mcp_server.FixedZeroContainmentResult.model_validate(payload)


class _CountingFixedZeroDriver(MockRoasterDriver):
    """Mock-safe containment double with explicit invocation evidence."""

    def __init__(
        self,
        *,
        raise_on_fixed_zero: bool = False,
        fixed_zero_outcome: str = "valid",
        on_fixed_zero: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self.fixed_zero_calls = 0
        self.emergency_stop_calls = 0
        self.raise_on_fixed_zero = raise_on_fixed_zero
        self.fixed_zero_outcome = "raise" if raise_on_fixed_zero else fixed_zero_outcome
        self.on_fixed_zero = on_fixed_zero

    def contain_heat_fixed_zero(self) -> FixedZeroCommandedState:
        """Count one fixed-zero invocation before returning or raising."""
        self.fixed_zero_calls += 1
        if self.on_fixed_zero is not None:
            self.on_fixed_zero()
        if self.fixed_zero_outcome == "raise":
            raise RuntimeError("synthetic fixed-zero result loss")
        if self.fixed_zero_outcome == "missing":
            return cast(FixedZeroCommandedState, None)
        if self.fixed_zero_outcome == "malformed":
            return cast(FixedZeroCommandedState, object())
        if self.fixed_zero_outcome == "typed_malformed":
            evidence = object.__new__(FixedZeroCommandedState)
            object.__setattr__(evidence, "driver", "mock")
            object.__setattr__(evidence, "capability_version", 1)
            object.__setattr__(evidence, "heat_level_percent", 1)
            object.__setattr__(evidence, "roast_fan_level_percent", 0)
            object.__setattr__(evidence, "main_fan_level_percent", 0)
            object.__setattr__(evidence, "drum_motor_on", False)
            object.__setattr__(evidence, "cooling_motor_on", False)
            object.__setattr__(evidence, "solenoid_open", False)
            return evidence
        if self.fixed_zero_outcome == "driver_identity_mismatch":
            return FixedZeroCommandedState(
                driver="other_driver",
                capability_version=1,
                heat_level_percent=0,
                roast_fan_level_percent=0,
                main_fan_level_percent=0,
                drum_motor_on=False,
                cooling_motor_on=False,
                solenoid_open=False,
            )
        return super().contain_heat_fixed_zero()

    def emergency_stop(self, *, reason: str) -> EmergencyStopResult:
        """Count use of the existing stale-completion containment fallback."""
        self.emergency_stop_calls += 1
        return super().emergency_stop(reason=reason)


class _ConfigurableFixedZeroDriver:
    """Capability declaration double for fixed-zero pre-dispatch refusal tests."""

    def __init__(self, *, capability_mode: str, port_mode: str) -> None:
        self.name = "bad!" if capability_mode == "invalid_matching_identifier" else "mock"
        self.fixed_zero_calls = 0
        self.emergency_stop_calls = 0
        self._capability_mode = capability_mode
        self._port_mode = port_mode
        base = MockRoasterDriver().capabilities
        self._declared_capabilities: object = {
            "absent": dataclasses.replace(base, heat_containment_version=None),
            "unsupported": dataclasses.replace(base, heat_containment_version=2),
            "wrong_version_type": dataclasses.replace(base, heat_containment_version="1"),
            "boolean_version": dataclasses.replace(base, heat_containment_version=True),
            "wrong_declaration": object(),
            "identity_mismatch": dataclasses.replace(base, driver="another-driver"),
            "invalid_matching_identifier": dataclasses.replace(base, driver=self.name),
        }.get(capability_mode, base)

    @property
    def capabilities(self) -> object:
        """Return a selected declaration or fail before any containment dispatch."""
        if self._capability_mode == "unreadable":
            raise RuntimeError("synthetic unreadable capability")
        return self._declared_capabilities

    def __getattribute__(self, name: str) -> object:
        """Expose, omit, or fail the optional port without performing I/O."""
        if name == "contain_heat_fixed_zero":
            port_mode = object.__getattribute__(self, "_port_mode")
            if port_mode == "unreadable":
                raise RuntimeError("synthetic unreadable containment port")
            if port_mode == "missing":
                return None
            return object.__getattribute__(self, "_contain_heat_fixed_zero")
        return object.__getattribute__(self, name)

    def _contain_heat_fixed_zero(self) -> FixedZeroCommandedState:
        """Provide valid command evidence when the optional port is present."""
        self.fixed_zero_calls += 1
        return FixedZeroCommandedState(
            driver="mock",
            capability_version=1,
            heat_level_percent=0,
            roast_fan_level_percent=0,
            main_fan_level_percent=0,
            drum_motor_on=False,
            cooling_motor_on=False,
            solenoid_open=False,
        )

    def emergency_stop(self, *, reason: str) -> EmergencyStopResult:
        """Count forbidden fallback dispatches in capability-refusal cases."""
        _ = reason
        self.emergency_stop_calls += 1
        return EmergencyStopResult(
            driver="mock",
            safety_method="emergency_stop",
            heat_level_percent=0,
            fan_level_percent=100,
            cooling_on=True,
        )


def test_cold_characterisation_finalisation_is_clean_and_idempotent(tmp_path: Path) -> None:
    """A safe mock cold session tears down without issuing an actuator command."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text("logging:\n  sample_interval_seconds: 0.01\n", encoding="utf-8")
    context = build_server_context(config_path=config_path)
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()
    context.telemetry_sampler.start_for_session(session.id)

    result = _finalise_cold_characterisation_session(context, session.id)

    assert result.status == "clean"
    assert result.clean is True
    assert result.session_purpose == "cold_characterisation"
    assert result.final_driver_evidence is not None
    assert result.final_driver_evidence.evidence is not None
    assert result.final_driver_evidence.evidence.connected is False
    assert context.session_store.get_session_snapshot(session_id=session.id).active is False
    assert _finalise_cold_characterisation_session(context, session.id) == result


def test_terminal_finalisation_of_a_does_not_disturb_later_active_b(tmp_path: Path) -> None:
    """N13: retained terminal A remains idempotent after a separate active B starts."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    first = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()
    terminal = _finalise_cold_characterisation_session(context, first.id)
    second = context.session_store.start_session()
    actions_before = list(driver.actions)

    assert _finalise_cold_characterisation_session(context, first.id) == terminal
    assert context.session_store.get_active_session() is second
    assert driver.actions == actions_before


def test_initial_finalisation_construction_error_releases_fresh_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error before record attach releases only the fresh finalisation admission."""
    import coffee_roaster_mcp.mcp_server as server_module

    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()
    restarted: list[str] = []
    monkeypatch.setattr(context.telemetry_sampler, "start_for_session", restarted.append)

    def fail_initial(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("initial result failed")

    monkeypatch.setattr(server_module, "_initial_finalisation_result", fail_initial)
    with pytest.raises(RuntimeError, match="initial result failed"):
        _finalise_cold_characterisation_session(context, session.id)
    assert session.pending_driver_command_token is None
    assert session.pending_driver_command_kind is None
    assert session.finalisation is None
    assert session.id not in context.session_store._finalisation_in_progress  # pyright: ignore[reportPrivateUsage]
    assert restarted == [session.id]


def test_confirmed_disconnect_with_nonzero_final_evidence_is_not_clean(tmp_path: Path) -> None:
    """Disconnect confirmation still records unsafe final driver evidence."""
    context = _cold_finalisation_context(tmp_path)

    class UnsafeAfterDisconnectDriver(LifecycleRecordingDriver):
        def disconnect(self) -> None:
            super().disconnect()
            self.non_zero_dimension = "drum_motor_on"

    driver = UnsafeAfterDisconnectDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()

    result = _finalise_cold_characterisation_session(context, session.id)

    assert result.status == "completed_not_clean"
    assert result.disconnect.connected_false_confirmed is True
    assert result.stages[3].status == "failed"
    assert result.failures[-1].code == "final_driver_not_safe_zero"


def test_safe_recording_failure_terminal_ignores_late_sampler_fault(tmp_path: Path) -> None:
    """A safe disconnected completed-not-clean record is not faulted a second time."""
    context = _cold_finalisation_context(tmp_path)
    runtime = RecordingFailureRuntime(tmp_path, "not_started")
    _set_first_crack_runtime(context, runtime)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()

    result = _finalise_cold_characterisation_session(context, session.id)
    phase_before = context.session_store.get_session_snapshot(session_id=session.id).phase
    _fault_active_session_after_sampler_failure(
        context, session=session, error=RuntimeError("late sampler callback")
    )

    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert result.status == "completed_not_clean"
    assert result.final_driver_evidence is not None
    assert result.final_driver_evidence.evidence is not None
    assert result.final_driver_evidence.evidence.safe_zero is True
    assert driver.actions == ["connect", "disconnect"]
    assert snapshot.phase == phase_before
    assert cast(Any, snapshot.finalisation).status == "completed_not_clean"


def test_unsafe_terminal_evidence_still_fails_closed_on_late_sampler_fault(tmp_path: Path) -> None:
    """Unsafe final evidence remains an emergency-stop path even after disconnect."""
    context = _cold_finalisation_context(tmp_path)

    class UnsafeAfterDisconnectDriver(LifecycleRecordingDriver):
        def disconnect(self) -> None:
            super().disconnect()
            self.non_zero_dimension = "drum_motor_on"

    driver = UnsafeAfterDisconnectDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()
    result = _finalise_cold_characterisation_session(context, session.id)

    _fault_active_session_after_sampler_failure(
        context, session=session, error=RuntimeError("late sampler callback")
    )

    assert result.status == "completed_not_clean"
    assert driver.actions[-1].startswith("emergency_stop:")
    assert context.session_store.get_session_snapshot(session_id=session.id).phase == "fault"


def test_normal_roast_sampler_failure_still_fails_closed(tmp_path: Path) -> None:
    """A normal session's sampler failure remains an emergency-stop path."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session()
    driver.connect()

    _fault_active_session_after_sampler_failure(
        context, session=session, error=RuntimeError("lost")
    )

    assert driver.actions[-1].startswith("emergency_stop:")
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.phase == "fault"


def test_stale_sampler_failure_handles_store_snapshot_rejection(tmp_path: Path) -> None:
    """A stale callback remains fail-closed without mutating the newer active session."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    stale = context.session_store.start_session()
    driver.connect()
    context.session_store.stop_session()
    current = context.session_store.start_session()

    _fault_active_session_after_sampler_failure(
        context, session=stale, error=RuntimeError("stale sampler callback")
    )

    assert driver.actions[-1].startswith("emergency_stop:")
    assert context.session_store.get_active_session() is current


def test_registered_finalisation_tool_runs_in_process_wrapper(tmp_path: Path) -> None:
    """The registered async tool delegates cold finalisation to its worker thread."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()
    server = create_mcp_server()
    result = _call_tool(
        server, "finalise_cold_characterisation_session", _ctx(context), session_id=session.id
    )
    assert result.status == "clean"


def test_lifecycle_evidence_conversion_and_impossible_none_fail_closed() -> None:
    """Malformed lifecycle values and absent read evidence remain non-admissible."""

    class CorruptEvidence(DriverLifecycleEvidence):
        poisoned = False

        def __getattribute__(self, name: str) -> object:
            if name == "connected" and type(self).poisoned:
                raise ValueError("corrupt lifecycle evidence")
            return super().__getattribute__(name)

    raw = CorruptEvidence(
        driver="mock",
        connected=True,
        command_streaming_required=False,
        command_loop_running=None,
        serial_open=None,
        heat_level_percent=0,
        roast_fan_level_percent=0,
        main_fan_level_percent=0,
        drum_motor_on=False,
        cooling_motor_on=False,
        solenoid_open=False,
        command_send_attempts=None,
        command_write_count=None,
        last_command_write_size=None,
        command_loop_error_count=None,
        status_packet_count=None,
        status_read_error_count=None,
    )
    CorruptEvidence.poisoned = True

    class CorruptDriver:
        def read_lifecycle_evidence(self) -> DriverLifecycleEvidence:
            return raw

    driver = CorruptDriver()
    context = SimpleNamespace(roaster_driver=driver)
    assert _read_driver_lifecycle_evidence(cast(ServerContext, context)).outcome == "malformed"
    assert (
        _evidence_admission_rejection(DriverEvidenceRead("now", "read", None, None))
        == "driver_state_malformed"
    )


def test_unexpected_evidence_property_error_releases_finalisation_admission(tmp_path: Path) -> None:
    """A property failure is typed malformed evidence, never a leaked reservation."""

    class ExplodingEvidence(DriverLifecycleEvidence):
        poisoned = False

        def __getattribute__(self, name: str) -> object:
            if name == "heat_level_percent" and type(self).poisoned:
                raise RuntimeError("property failed")
            return super().__getattribute__(name)

    evidence = ExplodingEvidence(
        driver="mock",
        connected=True,
        command_streaming_required=False,
        command_loop_running=None,
        serial_open=None,
        heat_level_percent=0,
        roast_fan_level_percent=0,
        main_fan_level_percent=0,
        drum_motor_on=False,
        cooling_motor_on=False,
        solenoid_open=False,
        command_send_attempts=None,
        command_write_count=None,
        last_command_write_size=None,
        command_loop_error_count=None,
        status_packet_count=None,
        status_read_error_count=None,
    )
    ExplodingEvidence.poisoned = True

    class ExplodingDriver:
        def read_lifecycle_evidence(self) -> DriverLifecycleEvidence:
            return evidence

    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "roaster_driver", ExplodingDriver())
    session = context.session_store.start_session(purpose="cold_characterisation")
    result = _finalise_cold_characterisation_session(context, session.id)

    assert result.rejection_reason == "driver_state_malformed"
    assert session.pending_driver_command_token is None
    context.session_store.record_event(session, "beans_added")


@pytest.mark.parametrize("stage_index", (0, 1, 2))
def test_emergency_abort_retains_each_persisted_finalisation_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage_index: int
) -> None:
    """An abort after a stage persist retains that stage's evidence and status."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()
    runtime = FakeFirstCrackRuntime()
    runtime.finalise_for_session = lambda _session_id: (  # type: ignore[method-assign]
        "not_active",
        None,
        False,
    )
    runtime.recording_for_session = lambda _session_id: (None, None)  # type: ignore[method-assign]
    if stage_index == 2:
        primary, sidecar, annotation = (tmp_path / name for name in ("p.wav", "r.json", "a.json"))
        primary.write_bytes(b"x" * 45)
        sidecar.write_text("{}", encoding="utf-8")
        annotation.write_text("{}", encoding="utf-8")
        runtime.recording_for_session = lambda _session_id: (  # type: ignore[method-assign]
            SimpleNamespace(started_monotonic_seconds=1.0),
            RecordingArtifactPlan(primary, sidecar, annotation, ()),
        )
    _set_first_crack_runtime(context, runtime)
    tripped = False
    original = context.session_store.persist_finalisation

    def persist_then_abort(live_session: RoastSession, record: object) -> object:
        nonlocal tripped
        persisted = original(live_session, record)
        stages = cast(Any, persisted).stages
        if not tripped and stages[stage_index].status in ("completed", "not_applicable", "failed"):
            tripped = True
            context.session_store.emergency_stop(live_session, reason="stage race")
        return persisted

    monkeypatch.setattr(context.session_store, "persist_finalisation", persist_then_abort)
    result = _finalise_cold_characterisation_session(context, session.id)

    assert result.status == "aborted"
    assert result.stages[stage_index].status in ("completed", "not_applicable", "failed")


def test_recording_evidence_includes_additional_wavs(tmp_path: Path) -> None:
    """Every planned additional WAV is retained in final recording evidence."""
    paths = [
        tmp_path / name for name in ("main.wav", "recording.json", "annotation.json", "extra.wav")
    ]
    for path in paths:
        path.write_bytes(b"x" * 45)
    plan = RecordingArtifactPlan(paths[0], paths[1], paths[2], (paths[3],))
    recorder = SimpleNamespace(started_monotonic_seconds=1.0)
    evidence = _recording_evidence(plan, recorder)
    assert evidence.outcome == "finalised"
    assert [item.role for item in evidence.artifacts] == [
        "primary_wav",
        "recording_sidecar",
        "annotation_session_sidecar",
        "additional_wav",
    ]


def test_additional_wav_metadata_error_is_retained_as_missing_artifact(tmp_path: Path) -> None:
    """A failed additional-WAV metadata read becomes terminal recording evidence."""

    class UnreadablePath:
        name = "extra.wav"

        def is_file(self) -> bool:
            raise OSError("unreadable")

        def stat(self) -> object:
            raise OSError("unreadable")

        def __str__(self) -> str:
            return "extra.wav"

    primary, sidecar, annotation = (tmp_path / name for name in ("p.wav", "r.json", "a.json"))
    for path in (primary, sidecar, annotation):
        path.write_bytes(b"x" * 44)
    plan = RecordingArtifactPlan(primary, sidecar, annotation, (cast(Path, UnreadablePath()),))
    evidence = _recording_evidence(plan, SimpleNamespace(started_monotonic_seconds=1.0))
    assert evidence.outcome == "failed"
    assert evidence.artifacts[-1].exists is False
    assert evidence.artifacts[-1].size_bytes is None


def test_recording_evidence_rejects_header_only_primary_wav(tmp_path: Path) -> None:
    """A valid but zero-frame WAV header is not recording completion evidence."""
    primary, sidecar, annotation = (tmp_path / name for name in ("p.wav", "r.json", "a.json"))
    primary.write_bytes(b"R" * 44)
    sidecar.write_text("{}", encoding="utf-8")
    annotation.write_text("{}", encoding="utf-8")

    evidence = _recording_evidence(
        RecordingArtifactPlan(primary, sidecar, annotation, ()),
        SimpleNamespace(started_monotonic_seconds=1.0),
    )

    assert evidence.outcome == "failed"
    assert evidence.artifacts[0].size_bytes == 44


@pytest.mark.parametrize("size, expected", ((44, "failed"), (45, "finalised")))
def test_recording_evidence_uses_the_wav_threshold_for_every_wav(
    tmp_path: Path, size: int, expected: str
) -> None:
    """Primary and additional WAVs require at least one frame beyond the header."""
    primary, sidecar, annotation, additional = (
        tmp_path / name for name in ("p.wav", "r.json", "a.json", "extra.wav")
    )
    primary.write_bytes(b"x" * size)
    additional.write_bytes(b"x" * size)
    sidecar.write_text("{}", encoding="utf-8")
    annotation.write_text("{}", encoding="utf-8")

    evidence = _recording_evidence(
        RecordingArtifactPlan(primary, sidecar, annotation, (additional,)),
        SimpleNamespace(started_monotonic_seconds=1.0),
    )

    assert evidence.outcome == expected


def test_failed_capture_start_finalises_not_clean_without_a_retry(tmp_path: Path) -> None:
    """No-resource capture startup failure is terminal evidence, not a partial retry."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()
    runtime = FakeFirstCrackRuntime()
    runtime.finalise_for_session = lambda _session_id: (  # type: ignore[method-assign]
        "stop_failed",
        "Audio capture did not start.",
        False,
    )
    runtime.recording_for_session = lambda _session_id: (None, None)  # type: ignore[method-assign]
    _set_first_crack_runtime(context, runtime)

    result = _finalise_cold_characterisation_session(context, session.id)

    assert result.status == "completed_not_clean"
    assert result.stages[1].status == "failed"
    assert result.disconnect.attempt_count == 1
    assert session.pending_driver_command_token is None
    assert _finalise_cold_characterisation_session(context, session.id) == result


def test_invalid_finalisation_reservation_returns_its_retained_abort(tmp_path: Path) -> None:
    """A later invocation returns the aborted retained result without disconnecting."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    _, rejection, generation = context.session_store.begin_finalisation(session.id)
    assert rejection is None and generation is not None
    record = SimpleNamespace(status="partial", reservation_generation=generation, retained=False)
    context.session_store.attach_finalisation(session, record)
    session.pending_driver_command_token = None
    session.pending_driver_command_kind = None
    context.session_store.finish_finalisation_invocation(session)
    returned = _finalise_cold_characterisation_session(context, session.id)
    assert returned is not record and returned.status == record.status == "aborted"
    assert driver.actions == []


def test_recording_metadata_filesystem_error_is_terminal_and_disconnects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unreadable recording metadata is retained as a terminal recording failure."""
    context = _cold_finalisation_context(tmp_path)
    _set_first_crack_runtime(context, RecordingFailureRuntime(tmp_path, "recording_sidecar"))
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()

    def unreadable_path(_self: Path) -> bool:
        raise OSError("metadata unavailable")

    monkeypatch.setattr(Path, "is_file", unreadable_path)
    result = _finalise_cold_characterisation_session(context, session.id)
    assert result.status == "completed_not_clean"
    assert result.stages[2].status == "failed"
    assert result.disconnect.connected_false_confirmed is True


def test_pre_disconnect_unreadable_evidence_retains_partial_result(tmp_path: Path) -> None:
    """A failed revalidation never starts disconnect and remains resumable."""

    class UnreadableBeforeDisconnectDriver(LifecycleRecordingDriver):
        def __init__(self) -> None:
            super().__init__()
            self.reads = 0

        def read_lifecycle_evidence(self) -> DriverLifecycleEvidence:
            self.reads += 1
            if self.reads > 1:
                raise RuntimeError("unreadable before disconnect")
            return super().read_lifecycle_evidence()

    context = _cold_finalisation_context(tmp_path)
    driver = UnreadableBeforeDisconnectDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()
    result = _finalise_cold_characterisation_session(context, session.id)
    assert result.status == "partial"
    assert result.failures[-1].code == "driver_state_unreadable"
    assert driver.actions == ["connect"]


def test_disconnect_exception_is_retained_for_disconnect_only_retry(tmp_path: Path) -> None:
    """An exception after a committed disconnect attempt is confirmation-indeterminate."""

    class RaisingDisconnectDriver(LifecycleRecordingDriver):
        def disconnect(self) -> None:
            self.actions.append("disconnect")
            raise RuntimeError("disconnect failed")

    context = _cold_finalisation_context(tmp_path)
    driver = RaisingDisconnectDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()
    result = _finalise_cold_characterisation_session(context, session.id)
    assert result.status == "disconnect_indeterminate"
    assert result.disconnect.last_error == "RuntimeError: disconnect failed"


def test_persisted_pre_disconnect_abort_returns_without_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The final checkpoint is rebound before any disconnect driver call."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()
    original = context.session_store.persist_finalisation

    def abort_committed_disconnect(live_session: RoastSession, record: object) -> object:
        persisted = original(live_session, record)
        if getattr(getattr(persisted, "disconnect", None), "attempt_count", 0) == 1:
            return dataclasses.replace(cast(Any, persisted), status="aborted")
        return persisted

    monkeypatch.setattr(context.session_store, "persist_finalisation", abort_committed_disconnect)
    result = _finalise_cold_characterisation_session(context, session.id)

    assert result.status == "aborted"
    assert driver.actions == ["connect"]


def test_resume_returns_retained_abort_when_revalidation_invalidates_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An emergency-path invalidation between admission and work returns its retained abort."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()
    aborted = SimpleNamespace(status="aborted", abort_reason="session_or_reservation_changed")

    def return_aborted(_session: RoastSession, _generation: int | None) -> object:
        return aborted

    monkeypatch.setattr(
        context.session_store,
        "abort_finalisation_if_invalid",
        return_aborted,
    )
    assert _finalise_cold_characterisation_session(context, session.id) is aborted


def test_normal_session_finalisation_is_rejected_without_disconnect(tmp_path: Path) -> None:
    """Normal roast sessions are not eligible for cold-characterisation teardown."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session()
    driver.connect()
    context.telemetry_sampler.start_for_session(session.id)
    try:
        result = _finalise_cold_characterisation_session(context, session.id)

        assert result.status == "rejected"
        assert result.rejection_reason == "session_purpose_not_eligible"
        assert result.session_active_after is True
        assert result.session_phase_after == session.phase
        assert driver.actions == ["connect"]
        assert context.telemetry_sampler.active_session_id == session.id
    finally:
        context.telemetry_sampler.stop_for_session(session.id, reason="test teardown")


@pytest.mark.parametrize(
    "dimension",
    (
        "heat_level_percent",
        "roast_fan_level_percent",
        "main_fan_level_percent",
        "drum_motor_on",
        "cooling_motor_on",
        "solenoid_open",
    ),
)
def test_cold_finalisation_rejects_each_nonzero_lifecycle_dimension(
    tmp_path: Path, dimension: str
) -> None:
    """N1-N6: every non-zero command dimension fails admission without teardown."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver(non_zero_dimension=dimension)
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()

    result = _finalise_cold_characterisation_session(context, session.id)

    assert result.status == "rejected"
    assert result.rejection_reason == "driver_state_not_safe_zero"
    assert result.admission_driver_evidence is None
    assert driver.actions == ["connect"]
    assert context.session_store.get_session_snapshot(session_id=session.id).active is True


@pytest.mark.parametrize(
    ("driver_kind", "reason"),
    (
        ("unsupported", "driver_lifecycle_evidence_unsupported"),
        ("unreadable", "driver_state_unreadable"),
        ("malformed", "driver_state_malformed"),
        ("disconnected", "driver_not_connected"),
    ),
)
def test_cold_finalisation_rejects_unadmissible_driver_evidence(
    tmp_path: Path, driver_kind: str, reason: str
) -> None:
    """N7-N10: unsupported, unreadable, malformed, and disconnected evidence fails closed."""
    context = _cold_finalisation_context(tmp_path)
    driver: object
    if driver_kind == "unsupported":
        driver = RecordingRoasterDriver()
    elif driver_kind == "unreadable":
        driver = BrokenLifecycleDriver("raise")
    elif driver_kind == "malformed":
        driver = BrokenLifecycleDriver("malformed")
    else:
        driver = LifecycleRecordingDriver(initially_connected=False)
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    if hasattr(driver, "connect") and not isinstance(driver, LifecycleRecordingDriver):
        cast(Any, driver).connect()

    result = _finalise_cold_characterisation_session(context, session.id)

    assert result.status == "rejected"
    assert result.rejection_reason == reason
    assert context.session_store.get_session_snapshot(session_id=session.id).active is True


def test_rejected_admission_restarts_sampler_without_fencing_commands(tmp_path: Path) -> None:
    """Evidence rejection restores a cold session sampler after reservation cleanup."""

    class RestartTrackingSampler:
        def __init__(self) -> None:
            self.started: list[str] = []

        def start_for_session(self, session_id: str) -> None:
            self.started.append(session_id)

    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver(non_zero_dimension="drum_motor_on")
    sampler = RestartTrackingSampler()
    object.__setattr__(context, "roaster_driver", driver)
    object.__setattr__(context, "telemetry_sampler", sampler)
    session = context.session_store.start_session(purpose="cold_characterisation")
    sampler.start_for_session(session.id)
    driver.connect()
    result = _finalise_cold_characterisation_session(context, session.id)
    assert result.status == "rejected"
    assert sampler.started == [session.id, session.id]
    assert context.session_store.reserve_driver_command(session, kind="control").kind == "control"


def test_finalisation_reservation_fences_ordinary_commands_and_events(tmp_path: Path) -> None:
    """N11: a retained finalisation reservation excludes normal command and event mutation."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()
    reserved, rejection, _ = context.session_store.begin_finalisation(session.id)

    assert reserved is session
    assert rejection is None
    with pytest.raises(SessionLifecycleError, match="Another driver command"):
        context.session_store.reserve_driver_command(session, kind="control")
    with pytest.raises(SessionLifecycleError, match="finalisation"):
        context.session_store.record_event_snapshot(session, "beans_added")
    with pytest.raises(SessionLifecycleError, match="finalisation"):
        context.session_store.record_telemetry_sample(
            session,
            bean_temp_c=20.0,
            env_temp_c=20.0,
            heat_level_percent=0,
            fan_level_percent=0,
            cooling_on=False,
        )
    context.session_store.abandon_finalisation_admission(session)


def test_finalisation_result_has_exact_safe_request_and_terminal_schema(tmp_path: Path) -> None:
    """N12: the registered stdio tool takes only a session id and returns terminal evidence."""
    context = _cold_finalisation_context(tmp_path)
    server = create_mcp_server()
    tool = server._tool_manager.get_tool("finalise_cold_characterisation_session")  # pyright: ignore[reportPrivateUsage]
    assert tool is not None
    assert set(tool.parameters["properties"]) == {"session_id"}
    assert tool.parameters["required"] == ["session_id"]
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()

    result = _finalise_cold_characterisation_session(context, session.id)

    assert result.status == "clean"
    assert result.disconnect.connected_false_confirmed is True
    assert tuple(stage.stage for stage in result.stages) == (
        "telemetry_sampler",
        "first_crack_runtime",
        "recording",
        "driver_disconnect",
    )


def test_finalisation_path_has_no_forbidden_actuator_calls() -> None:
    """N13: static proof keeps cold finalisation non-actuating except disconnect."""
    import coffee_roaster_mcp.mcp_server as server_module

    module = cast(Any, server_module)
    helpers = (
        _finalise_cold_characterisation_session,
        _disconnect_finalisation,
        module._read_driver_lifecycle_evidence,
        module._evidence_admission_rejection,
        module._initial_finalisation_result,
        _recording_evidence,
        module._rejected_finalisation,
        module._with_stage,
        module._append_finalisation_failure,
        module._persist_partial,
        FirstCrackSessionRuntime.finalise_for_session,
    )
    tree = ast.parse("".join(inspect.getsource(helper) for helper in helpers))
    forbidden = {
        "set_heat",
        "set_fan",
        "drop_beans",
        "start_cooling",
        "stop_cooling",
        "emergency_stop",
        "connect",
    }
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert not attributes & forbidden


def test_finalisation_admission_fences_background_work_before_record_attach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The admission reservation prevents sampler and runtime work before record attach."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session(purpose="cold_characterisation")
    _, rejection, _ = context.session_store.begin_finalisation(session.id)
    assert rejection is None

    def forbidden_read() -> RoasterState:
        raise AssertionError("fenced sampler read the driver")

    monkeypatch.setattr(context.roaster_driver, "read_state", forbidden_read)
    assert _sample_active_session_telemetry(context, session_id=session.id) is False
    _process_first_crack_runtime_for_active_session(context, session_id=session.id)
    _process_ambient_runtime_for_active_session(context, session_id=session.id)


def test_auto_t0_skips_when_finalisation_reservation_is_active(tmp_path: Path) -> None:
    """Automatic T0 cannot mutate a cold session held for finalisation."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text("session:\n  auto_t0_detection_enabled: true\n", encoding="utf-8")
    context = build_server_context(config_path=config_path)
    session = context.session_store.start_session(purpose="cold_characterisation")
    _, rejection, _ = context.session_store.begin_finalisation(session.id)
    assert rejection is None
    device = RoasterDeviceState("mock", True, 100.0, None, 0, 0, False, {})
    assert (
        _process_auto_t0_for_active_session(context, session_id=session.id, device_state=device)
        is False
    )
    assert session.auto_t0_preheat_sample_count == 0


def test_get_roast_state_remains_readable_without_mutation_while_finalisation_reserved(
    tmp_path: Path,
) -> None:
    """N4: a reserved cold session remains observable but its poll side effects are fenced."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text("session:\n  auto_t0_detection_enabled: true\n", encoding="utf-8")
    context = build_server_context(config_path=config_path)
    server = create_mcp_server(config_path=config_path)
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()
    _, rejection, _ = context.session_store.begin_finalisation(session.id)
    assert rejection is None
    before = (
        len(session.telemetry_buffer),
        session.auto_t0_preheat_sample_count,
        tuple(session.event_timeline),
    )

    state = _call_tool(server, "get_roast_state", _ctx(context), session_id=session.id)

    assert state.session_id == session.id
    assert (
        len(session.telemetry_buffer),
        session.auto_t0_preheat_sample_count,
        tuple(session.event_timeline),
    ) == before
    context.session_store.abandon_finalisation_admission(session)


def test_stale_command_for_different_active_session_skips_driver_stop(tmp_path: Path) -> None:
    """A stale command cannot emergency-stop a newer session owner."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    old = context.session_store.start_session(purpose="cold_characterisation")
    old.monotonic_stop = old.monotonic_start
    current = context.session_store.start_session(purpose="cold_characterisation")
    _fail_closed_after_stale_driver_command(
        context,
        reservation=DriverCommandReservation(old.id, "stale", "control"),
    )
    assert context.session_store.get_active_session() is current
    assert driver.actions == []


def test_lifecycle_evidence_serializes_safe_zero_and_streaming_transitions(tmp_path: Path) -> None:
    """N14: evidence reports all safe-zero fields before and after a disconnect."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver(streaming=True)
    object.__setattr__(context, "roaster_driver", driver)
    driver.connect()
    before = _read_driver_lifecycle_evidence(context)
    driver.disconnect()
    after = _read_driver_lifecycle_evidence(context)

    assert before.outcome == "read"
    assert before.evidence is not None and before.evidence.safe_zero is True
    assert before.evidence.command_loop_running is True
    assert before.evidence.serial_open is True
    assert after.evidence is not None and after.evidence.connected is False
    assert after.evidence.command_loop_running is False
    assert after.evidence.serial_open is False


def test_emergency_stop_during_finalisation_prevents_later_disconnect(tmp_path: Path) -> None:
    """N5/N12: an emergency stop during teardown must fence the later disconnect commit."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    runtime = BlockingFinalisationRuntime()
    _set_first_crack_runtime(context, runtime)
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()
    results: list[object] = []
    errors: list[BaseException] = []
    thread = Thread(
        target=lambda: _record_finalisation_result(results, errors, context, session.id)
    )
    thread.start()
    assert runtime.finalise_started.wait(timeout=1.0)

    context.session_store.emergency_stop(session, reason="test race")
    runtime.release_finalise.set()
    thread.join(timeout=1.0)

    assert not thread.is_alive()
    assert not errors
    assert driver.actions == ["connect"]
    assert results and cast(Any, results[0]).status == "aborted"
    assert cast(Any, results[0]).abort_reason == "emergency_stop"
    assert (
        cast(Any, results[0]).emergency_stop_ordering == "emergency_stop_before_disconnect_commit"
    )
    assert session.pending_driver_command_token is None


def test_nonterminal_finalisation_cannot_resume_after_a_later_session_starts(
    tmp_path: Path,
) -> None:
    """N12/N13: an old retained result must not bypass latest-session admission."""
    context = _cold_finalisation_context(tmp_path)
    old = context.session_store.start_session(purpose="cold_characterisation")
    old.finalisation = SimpleNamespace(reservation_generation=7, status="partial")
    old.monotonic_stop = old.monotonic_start
    context.session_store.start_session(purpose="cold_characterisation")

    session, rejection, generation = context.session_store.begin_finalisation(old.id)

    assert session is old
    assert rejection == "not_latest_session"
    assert generation is None


def test_finalisation_reservation_fences_first_crack_and_auto_t0_mutation(tmp_path: Path) -> None:
    """All inference and automatic-T0 mutation paths stop at a finalisation reservation."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session(purpose="cold_characterisation")
    _, rejection, _ = context.session_store.begin_finalisation(session.id)

    assert rejection is None
    with pytest.raises(SessionLifecycleError, match="finalisation"):
        context.session_store.record_first_crack_window_observation(
            session,
            window_sequence_number=1,
            confidence=0.5,
            positive_window_count=1,
            confirmed=False,
            fc_status="listening",
        )
    with pytest.raises(SessionLifecycleError, match="finalisation"):
        context.session_store.record_first_crack_detection_snapshot(
            session, detected_at_monotonic_seconds=session.monotonic_start
        )
    event, snapshot = context.session_store.process_auto_t0_reading_snapshot(
        session, bean_temp_c=100.0, drop_threshold_c=25.0
    )
    assert event is None
    assert snapshot.auto_t0_preheat_sample_count == 0
    context.session_store.abandon_finalisation_admission(session)


@pytest.mark.parametrize(
    "kind",
    ("unknown", "stopped", "faulted", "held"),
)
def test_finalisation_store_rejects_ineligible_sessions(tmp_path: Path, kind: str) -> None:
    """Unknown, stopped, faulted, and held sessions cannot start finalisation."""
    context = _cold_finalisation_context(tmp_path)
    if kind == "unknown":
        session, rejection, _ = context.session_store.begin_finalisation("missing")
        assert session is None and rejection == "unknown_session"
        return
    session = context.session_store.start_session(purpose="cold_characterisation")
    if kind == "stopped":
        session.monotonic_stop = session.monotonic_start
    elif kind == "faulted":
        context.session_store.emergency_stop(session, reason="test")
    else:
        context.session_store.reserve_driver_command(session, kind="control")

    _, rejection, _ = context.session_store.begin_finalisation(session.id)

    assert rejection in {"session_not_active", "session_faulted", "command_in_progress"}


def test_disconnect_indeterminate_retries_only_disconnect_for_same_session(tmp_path: Path) -> None:
    """A failed confirmation retains stages and retries only the bounded disconnect step."""
    context = _cold_finalisation_context(tmp_path)
    driver = RetryLifecycleDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()

    first = _finalise_cold_characterisation_session(context, session.id)
    assert first.status == "disconnect_indeterminate"
    assert first.recovered_after_failure is False
    assert first.disconnect.attempt_count == 1
    assert [stage.status for stage in first.stages[:3]] == [
        "completed",
        "not_applicable",
        "not_applicable",
    ]
    driver.confirm_disconnect = True

    second = _finalise_cold_characterisation_session(context, session.id)
    assert second.status == "clean"
    assert second.recovered_after_failure is True
    assert second.disconnect.attempt_count == 2
    assert second.stages[3].status == "completed"
    assert driver.actions == ["connect", "disconnect", "disconnect"]


@pytest.mark.parametrize("evidence_outcome", ("unreadable", "malformed"))
def test_disconnect_indeterminate_retry_with_bad_evidence_only_disconnects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evidence_outcome: str
) -> None:
    """N11: retry evidence failure cannot rerun already completed teardown stages."""
    context = _cold_finalisation_context(tmp_path)
    driver = RetryLifecycleDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()

    first = _finalise_cold_characterisation_session(context, session.id)
    assert first.status == "disconnect_indeterminate"
    completed_stages = first.stages[:3]
    driver.confirm_disconnect = True
    if evidence_outcome == "unreadable":

        def bad_evidence() -> DriverLifecycleEvidence:
            raise RuntimeError("evidence unavailable")
    else:

        def bad_evidence() -> DriverLifecycleEvidence:
            return cast(DriverLifecycleEvidence, object())

    monkeypatch.setattr(driver, "read_lifecycle_evidence", bad_evidence)

    retry = _finalise_cold_characterisation_session(context, session.id)

    assert retry.status == "disconnect_indeterminate"
    assert retry.disconnect.attempt_count == 2
    assert retry.stages[:3] == completed_stages
    assert driver.actions == ["connect", "disconnect", "disconnect"]


def test_returned_indeterminate_result_is_detached_from_later_emergency_abort(
    tmp_path: Path,
) -> None:
    """Finalisation callers retain a stable copy when the store record later aborts."""
    context = _cold_finalisation_context(tmp_path)
    driver = RetryLifecycleDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()
    returned = _finalise_cold_characterisation_session(context, session.id)
    assert returned.status == "disconnect_indeterminate"
    context.session_store.emergency_stop(session, reason="test")
    assert returned.status == "disconnect_indeterminate"
    aborted = _finalise_cold_characterisation_session(context, session.id)
    assert aborted.status == "aborted"
    assert aborted.emergency_stop_ordering == "emergency_stop_after_disconnect_attempt"


def test_not_applicable_first_crack_stage_is_not_rerun_on_disconnect_retry(tmp_path: Path) -> None:
    """A retained not-applicable stage keeps its original completion evidence."""

    class NotApplicableRuntime(FakeFirstCrackRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.finalise_calls = 0

        def finalise_for_session(self, session_id: str) -> tuple[str, str | None, bool]:
            del session_id
            self.finalise_calls += 1
            return "not_active", None, False

        def recording_for_session(self, session_id: str) -> tuple[None, None]:
            del session_id
            return None, None

    context = _cold_finalisation_context(tmp_path)
    driver = RetryLifecycleDriver()
    runtime = NotApplicableRuntime()
    object.__setattr__(context, "roaster_driver", driver)
    _set_first_crack_runtime(context, runtime)
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()
    first = _finalise_cold_characterisation_session(context, session.id)
    stage = first.stages[1]
    assert stage.status == "not_applicable"
    driver.confirm_disconnect = True
    second = _finalise_cold_characterisation_session(context, session.id)
    assert second.status == "clean"
    assert runtime.finalise_calls == 1
    assert second.stages[1].completed_at_utc == stage.completed_at_utc
    assert second.stages[1].completed_in_attempt == stage.completed_in_attempt


def test_sampler_join_timeout_resumes_only_the_sampler_stage(tmp_path: Path) -> None:
    """A bounded sampler timeout retains partial finalisation and resumes cleanly."""
    context = _cold_finalisation_context(tmp_path)
    sampler = RetryFinalisationSampler()
    object.__setattr__(context, "telemetry_sampler", sampler)
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()

    partial = _finalise_cold_characterisation_session(context, session.id)
    assert partial.status == "partial"
    assert partial.recovered_after_failure is False
    assert partial.stages[0].status == "incomplete"
    completed = _finalise_cold_characterisation_session(context, session.id)

    assert completed.status == "clean"
    assert completed.recovered_after_failure is True
    assert sampler.calls == 2


@pytest.mark.parametrize("outcome", ("partial", "disconnect_indeterminate"))
def test_nonterminal_finalisation_blocks_registered_start_session(
    tmp_path: Path, outcome: str
) -> None:
    """N13: a retained nonterminal finalisation prevents a second live session."""
    context = _cold_finalisation_context(tmp_path)
    server = create_mcp_server()
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()
    if outcome == "partial":
        object.__setattr__(context, "telemetry_sampler", RetryFinalisationSampler())
    else:

        class RaisingDisconnectDriver(LifecycleRecordingDriver):
            def disconnect(self) -> None:
                self.actions.append("disconnect")
                raise RuntimeError("disconnect failed")

        driver = RaisingDisconnectDriver()
        object.__setattr__(context, "roaster_driver", driver)
        driver.connect()

    result = _finalise_cold_characterisation_session(context, session.id)
    assert result.status == outcome
    with pytest.raises(SessionLifecycleError):
        _call_tool(server, "start_roast_session", _ctx(context))
    assert context.session_store.get_latest_session() is session


def test_real_sampler_retains_thread_owner_until_timeout_retry_joins() -> None:
    """A stopped callback returning false clears its own retained dead handle."""
    entered = Event()
    release = Event()

    def block_sample(_session_id: str) -> bool:
        entered.set()
        assert release.wait(timeout=2.0)
        return False

    sampler = _TelemetrySampler(interval_seconds=0.01, sample_callback=block_sample)
    sampler.start_for_session("cold-session")
    assert entered.wait(timeout=1.0)
    worker = sampler._thread  # pyright: ignore[reportPrivateUsage]
    assert worker is not None
    first = sampler.stop_and_join_for_finalisation("cold-session")
    assert first.owned_by_session_before_stop is True
    assert first.thread_alive_after_join is True
    release.set()
    worker.join(timeout=4.0)
    assert not worker.is_alive()
    second = sampler.stop_and_join_for_finalisation("cold-session")
    assert second.owned_by_session_before_stop is False
    assert second.thread_alive_after_join is False


def test_registered_finalisation_keeps_replacement_sampler_until_its_callback_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disconnected refusal cannot let its displaced sampler clear a replacement."""
    first_entered = Event()
    replacement_entered = Event()
    release_first = Event()
    release_replacement = Event()
    callback_lock = Lock()
    callback_count = 0
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver(initially_connected=False)
    object.__setattr__(context, "roaster_driver", driver)
    monkeypatch.setattr(context.telemetry_sampler, "_interval_seconds", 0.01)

    def held_callback(_session_id: str) -> bool:
        nonlocal callback_count
        with callback_lock:
            callback_count += 1
            callback_number = callback_count
        if callback_number == 1:
            first_entered.set()
            assert release_first.wait(timeout=4.0)
            return False
        assert callback_number == 2
        replacement_entered.set()
        assert release_replacement.wait(timeout=4.0)
        return False

    monkeypatch.setattr(context.telemetry_sampler, "_sample_callback", held_callback)
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.telemetry_sampler.start_for_session(session.id)
    first = context.telemetry_sampler._thread  # pyright: ignore[reportPrivateUsage]
    assert first is not None and first_entered.wait(timeout=4.0)
    server = create_mcp_server()
    try:
        refusal = _call_tool(
            server,
            "finalise_cold_characterisation_session",
            _ctx(context),
            session_id=session.id,
        )
        assert refusal.rejection_reason == "driver_not_connected"
        assert replacement_entered.wait(timeout=4.0)
        replacement = context.telemetry_sampler._thread  # pyright: ignore[reportPrivateUsage]
        assert replacement is not None and replacement is not first

        release_first.set()
        first.join(timeout=4.0)
        assert not first.is_alive()
        assert context.telemetry_sampler._thread is replacement  # pyright: ignore[reportPrivateUsage]

        driver.connect()
        driver.actions.clear()
        partial = _call_tool(
            server,
            "finalise_cold_characterisation_session",
            _ctx(context),
            session_id=session.id,
        )
        assert partial.status == "partial"
        assert partial.stages[0].status == "incomplete"
        assert partial.sampler.owned_by_session_before_stop is True
        assert partial.sampler.thread_alive_after_join is True
        assert driver.actions == []

        release_replacement.set()
        replacement.join(timeout=4.0)
        assert not replacement.is_alive()
        completed = _call_tool(
            server,
            "finalise_cold_characterisation_session",
            _ctx(context),
            session_id=session.id,
        )
        assert completed.status == "clean"
        assert completed.clean is True
        assert driver.actions == ["disconnect"]
    finally:
        release_first.set()
        release_replacement.set()
        first.join(timeout=4.0)
        context.telemetry_sampler.shutdown()


def test_registered_finalisation_retry_reports_owned_dead_sampler_after_callback_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry retains its pre-join ownership observation when the callback then exits."""
    callback_entered = Event()
    release_callback = Event()
    join_entered = Event()
    release_join = Event()
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    monkeypatch.setattr(context.telemetry_sampler, "_interval_seconds", 0.01)

    def held_callback(_session_id: str) -> bool:
        callback_entered.set()
        assert release_callback.wait(timeout=4.0)
        return False

    monkeypatch.setattr(context.telemetry_sampler, "_sample_callback", held_callback)
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.telemetry_sampler.start_for_session(session.id)
    sampler_thread = context.telemetry_sampler._thread  # pyright: ignore[reportPrivateUsage]
    assert sampler_thread is not None and callback_entered.wait(timeout=4.0)
    server = create_mcp_server()
    original_join = context.telemetry_sampler._join_thread  # pyright: ignore[reportPrivateUsage]
    try:
        partial = _call_tool(
            server,
            "finalise_cold_characterisation_session",
            _ctx(context),
            session_id=session.id,
        )
        assert partial.status == "partial"

        def hold_retry_join(thread: Thread | None) -> None:
            assert thread is sampler_thread
            join_entered.set()
            assert release_join.wait(timeout=4.0)
            original_join(thread)

        monkeypatch.setattr(context.telemetry_sampler, "_join_thread", hold_retry_join)
        results: list[object] = []
        errors: list[BaseException] = []

        def retry() -> None:
            try:
                results.append(
                    _call_tool(
                        server,
                        "finalise_cold_characterisation_session",
                        _ctx(context),
                        session_id=session.id,
                    )
                )
            except BaseException as exc:  # noqa: BLE001 - report thread failure exactly.
                errors.append(exc)

        retry_thread = Thread(target=retry)
        retry_thread.start()
        assert join_entered.wait(timeout=4.0)
        release_callback.set()
        sampler_thread.join(timeout=4.0)
        assert not sampler_thread.is_alive()
        release_join.set()
        retry_thread.join(timeout=4.0)
        assert not retry_thread.is_alive() and errors == []
        retry_result = cast(Any, results[0])
        assert retry_result.sampler.owned_by_session_before_stop is True
        assert retry_result.sampler.thread_alive_after_join is False
        assert retry_result.status == "clean"
    finally:
        release_callback.set()
        release_join.set()
        sampler_thread.join(timeout=4.0)
        monkeypatch.setattr(context.telemetry_sampler, "_join_thread", original_join)
        context.telemetry_sampler.shutdown()


def test_first_crack_stop_failure_resumes_without_rerunning_sampler(tmp_path: Path) -> None:
    """Capture-stop failure is partial and retries only the first-crack stage."""
    context = _cold_finalisation_context(tmp_path)
    runtime = RetryFinalisationRuntime()
    sampler = RetryFinalisationSampler(alive_on_first=False)
    _set_first_crack_runtime(context, runtime)
    object.__setattr__(context, "telemetry_sampler", sampler)
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()

    partial = _finalise_cold_characterisation_session(context, session.id)
    assert partial.status == "partial"
    assert partial.recovered_after_failure is False
    assert partial.stages[1].status == "incomplete"
    completed = _finalise_cold_characterisation_session(context, session.id)

    assert completed.status == "clean"
    assert completed.recovered_after_failure is True
    assert runtime.calls == 2
    assert sampler.calls == 1


@pytest.mark.parametrize("failure", ("not_started", "recording_sidecar", "annotation_sidecar"))
def test_recording_failure_is_terminal_not_clean_and_idempotent(
    tmp_path: Path, failure: str
) -> None:
    """Every recording failure still disconnects and retains one terminal result."""
    context = _cold_finalisation_context(tmp_path)
    runtime = RecordingFailureRuntime(tmp_path, failure)
    _set_first_crack_runtime(context, runtime)
    session = context.session_store.start_session(purpose="cold_characterisation")
    context.roaster_driver.connect()

    result = _finalise_cold_characterisation_session(context, session.id)

    assert result.status == "completed_not_clean"
    assert result.clean is False and result.retained is True
    assert result.recovered_after_failure is False
    assert result.stages[2].status == "failed"
    assert result.disconnect.connected_false_confirmed is True
    assert result.failures[-1].stage == "recording"
    assert _finalise_cold_characterisation_session(context, session.id) == result


def test_disconnect_commit_wins_over_waiting_emergency_stop(tmp_path: Path) -> None:
    """An emergency request cannot interleave after finalisation commits disconnect."""
    context = _cold_finalisation_context(tmp_path)
    driver = BlockingDisconnectDriver()
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()
    results: list[object] = []
    errors: list[BaseException] = []
    finaliser = Thread(
        target=lambda: _record_finalisation_result(results, errors, context, session.id)
    )
    finaliser.start()
    assert driver.disconnect_started.wait(timeout=1.0)
    emergency = Thread(
        target=lambda: _record_tool_error(errors, server, "emergency_stop", _ctx(context))
    )
    emergency.start()
    driver.release_disconnect.set()
    finaliser.join(timeout=1.0)
    emergency.join(timeout=1.0)
    assert not finaliser.is_alive() and not emergency.is_alive()
    assert (
        results and cast(Any, results[0]).emergency_stop_ordering == "finalisation_committed_first"
    )
    assert driver.actions == ["connect", "disconnect"]
    assert len(errors) == 1 and isinstance(errors[0], ValueError)


def test_sampler_fault_waits_for_committed_disconnect_without_corrupting_result(
    tmp_path: Path,
) -> None:
    """A sampler fault cannot interleave its driver stop with committed disconnect."""
    context = _cold_finalisation_context(tmp_path)
    driver = BlockingDisconnectDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()
    results: list[object] = []
    errors: list[BaseException] = []
    finaliser = Thread(
        target=lambda: _record_finalisation_result(results, errors, context, session.id)
    )
    finaliser.start()
    assert driver.disconnect_started.wait(timeout=1.0)
    fault_started = Event()

    def fault() -> None:
        fault_started.set()
        _fault_active_session_after_sampler_failure(
            context, session=session, error=RuntimeError("sampler")
        )

    fault_thread = Thread(target=fault)
    fault_thread.start()
    assert fault_started.wait(timeout=1.0)
    assert driver.actions == ["connect", "disconnect"]
    driver.release_disconnect.set()
    finaliser.join(timeout=1.0)
    fault_thread.join(timeout=1.0)
    assert not finaliser.is_alive() and not fault_thread.is_alive()
    assert not errors
    assert cast(Any, results[0]).status == "clean"
    assert driver.actions == ["connect", "disconnect"]
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.phase != "fault" and cast(Any, snapshot.finalisation).status == "clean"


def test_quiet_sdk_per_request_log_suppresses_info_keeps_warning() -> None:
    """Quieting raises the SDK per-request logger to WARNING without touching others."""
    sdk_logger = logging.getLogger(SDK_REQUEST_LOGGER_NAME)
    project_logger = logging.getLogger("coffee_roaster_mcp.audio")
    original_sdk_level = sdk_logger.level
    original_project_level = project_logger.level
    sdk_logger.setLevel(logging.INFO)
    project_logger.setLevel(logging.INFO)
    try:
        quiet_sdk_per_request_log()

        assert sdk_logger.level == logging.WARNING
        assert sdk_logger.isEnabledFor(logging.WARNING)
        assert not sdk_logger.isEnabledFor(logging.INFO)
        # The project's own INFO logging (e.g. mic-overflow recovery) is untouched.
        assert project_logger.level == logging.INFO
    finally:
        sdk_logger.setLevel(original_sdk_level)
        project_logger.setLevel(original_project_level)


def test_quiet_sdk_per_request_log_only_raises_never_lowers() -> None:
    """A stricter user/config level (e.g. ERROR) is preserved, not trampled to WARNING."""
    sdk_logger = logging.getLogger(SDK_REQUEST_LOGGER_NAME)
    original_sdk_level = sdk_logger.level
    sdk_logger.setLevel(logging.ERROR)
    try:
        quiet_sdk_per_request_log()

        assert sdk_logger.level == logging.ERROR
    finally:
        sdk_logger.setLevel(original_sdk_level)


def test_quiet_sdk_per_request_log_pins_warning_before_logging_configured() -> None:
    """Regression (#162): the production order is quiet() THEN the SDK's .run() configures
    INFO. At the quiet call the effective level is the inherited default WARNING; the guard
    (`<= WARNING`, vs the old `<`) pins an EXPLICIT WARNING so it survives the later root INFO
    config — fixing the flood."""
    sdk_logger = logging.getLogger(SDK_REQUEST_LOGGER_NAME)
    root = logging.getLogger()
    original_sdk_level = sdk_logger.level
    original_root_level = root.level
    sdk_logger.setLevel(logging.NOTSET)  # the real startup state — no explicit level
    root.setLevel(logging.WARNING)  # nothing has configured INFO yet
    try:
        quiet_sdk_per_request_log()

        assert sdk_logger.level == logging.WARNING  # explicit, set despite inherited WARNING
        # the SDK's .run() configures INFO on the root afterwards; the explicit WARNING wins.
        root.setLevel(logging.INFO)
        assert sdk_logger.getEffectiveLevel() == logging.WARNING
        assert not sdk_logger.isEnabledFor(logging.INFO)
    finally:
        sdk_logger.setLevel(original_sdk_level)
        root.setLevel(original_root_level)


def test_quiet_sdk_per_request_log_preserves_inherited_stricter_level() -> None:
    """Augment #182: a NOTSET SDK logger under a STRICTER root (e.g. ERROR) must be left
    alone — pinning WARNING there would LOWER the effective threshold, breaking "only raises".
    Keying off getEffectiveLevel() (not .level) preserves the inherited ERROR."""
    sdk_logger = logging.getLogger(SDK_REQUEST_LOGGER_NAME)
    root = logging.getLogger()
    original_sdk_level = sdk_logger.level
    original_root_level = root.level
    sdk_logger.setLevel(logging.NOTSET)
    root.setLevel(logging.ERROR)
    try:
        quiet_sdk_per_request_log()

        assert sdk_logger.level == logging.NOTSET  # untouched
        assert sdk_logger.getEffectiveLevel() == logging.ERROR  # inherited ERROR preserved
    finally:
        sdk_logger.setLevel(original_sdk_level)
        root.setLevel(original_root_level)


def test_in_process_mcp_tools_cover_mock_roast_and_export(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    server_info = _call_tool(server, "get_server_info", ctx)
    assert server_info.bootstrap_safe is True
    assert "export_roast_log" in server_info.available_bootstrap_tools

    runtime_config = _call_tool(server, "get_runtime_config", ctx)
    assert runtime_config.config_source == str(config_path)
    assert runtime_config.first_crack_mode == "disabled"

    start_result = _call_tool(server, "start_roast_session", ctx)
    session_id = start_result.session.session_id
    assert start_result.session.phase == "pre_roast"
    assert start_result.session.log_dir is not None

    heat_result = _call_tool(server, "set_heat", ctx, heat_level_percent=70)
    fan_result = _call_tool(server, "set_fan", ctx, fan_level_percent=40)
    assert heat_result.heat_level_percent == 70
    assert fan_result.fan_level_percent == 40

    beans_added = _call_tool(server, "mark_beans_added", ctx)
    first_crack = _call_tool(server, "mark_first_crack", ctx)
    drop = _call_tool(server, "drop_beans", ctx)
    cooling = _call_tool(server, "start_cooling", ctx)
    complete = _call_tool(server, "stop_cooling", ctx)
    assert beans_added.event.kind == "beans_added"
    assert first_crack.event.kind == "first_crack_detected"
    assert drop.phase == "cooling"
    assert cooling.phase == "cooling"
    assert complete.phase == "complete"

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.session_id == session_id
    assert state.active is False
    assert state.phase == "complete"
    assert [event.kind for event in state.events] == [
        "beans_added",
        "first_crack_detected",
        "beans_dropped",
        "cooling_started",
        "cooling_stopped",
    ]
    assert state.first_crack_at_utc is not None
    assert state.development_time_seconds is not None

    export = _call_tool(server, "export_roast_log", ctx, session_id=session_id)
    assert export.ready is True
    assert export.session_id == session_id
    assert Path(export.jsonl_path).exists()
    assert Path(export.csv_path).exists()
    assert Path(export.summary_path).exists()

    rows = [json.loads(line) for line in Path(export.jsonl_path).read_text().splitlines()]
    events = [row for row in rows if row["type"] == "event"]
    assert [event["kind"] for event in events] == [
        "beans_added",
        "first_crack_detected",
        "beans_dropped",
        "cooling_started",
        "cooling_stopped",
    ]


def test_set_recording_metadata_tool_stores_and_echoes(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    # The tool is registered and listed as a bootstrap-safe tool.
    server_info = _call_tool(server, "get_server_info", ctx)
    assert "set_recording_metadata" in server_info.available_bootstrap_tools

    result = _call_tool(server, "set_recording_metadata", ctx, origin="brazil", roast_num=7)
    assert result.origin == "brazil"
    assert result.roast_num == 7

    # The metadata reached the runtime, so the recorder it builds for a roast
    # names the WAV for the annotation pipeline.
    from dataclasses import replace

    from coffee_roaster_mcp.audio import RoastAudioRecorder
    from coffee_roaster_mcp.config import RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import build_session_recorder

    recording_config = replace(
        server_context.config,
        recording=RecordingConfig(enabled=True, autocapture=True, export_location=tmp_path),
    )
    session = server_context.session_store.start_session()
    metadata = server_context.first_crack_runtime.set_recording_metadata(
        origin="brazil", roast_num=7
    )
    recorder = build_session_recorder(recording_config, session, metadata=metadata)
    assert isinstance(recorder, RoastAudioRecorder)
    assert recorder.wav_path.name == "mic1-brazil-roast7.wav"

    # Invalid input is rejected.
    with pytest.raises(ValueError, match="origin must not be blank"):
        _call_tool(server, "set_recording_metadata", ctx, origin="  ", roast_num=1)


def test_in_process_mcp_tools_surface_errors_and_audio_bootstrap_state(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "first_crack:",
                "  mode: audio",
                "  allow_manual_override: false",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    _set_first_crack_runtime(server_context, FakeFirstCrackRuntime())
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    server_info = _call_tool(server, "get_server_info", ctx)
    runtime_config = _call_tool(server, "get_runtime_config", ctx)
    assert server_info.first_crack_mode == "audio"
    assert server_info.bootstrap_safe is False
    assert runtime_config.allow_manual_override is False

    with pytest.raises(ValueError, match="No active roast session"):
        _call_tool(server, "set_heat", ctx, heat_level_percent=10)

    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    with pytest.raises(ValueError, match="Manual first-crack override is disabled"):
        _call_tool(server, "mark_first_crack", ctx)

    with pytest.raises(ValueError, match="Unknown session_id"):
        _call_tool(server, "get_roast_state", ctx, session_id="missing-session")


def test_mcp_roast_controls_call_configured_driver_boundary(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver()
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    _call_tool(server, "start_roast_session", ctx)
    heat = _call_tool(server, "set_heat", ctx, heat_level_percent=65)
    fan = _call_tool(server, "set_fan", ctx, fan_level_percent=45)
    _call_tool(server, "mark_beans_added", ctx)
    drop = _call_tool(server, "drop_beans", ctx)
    repeated_drop = _call_tool(server, "drop_beans", ctx)
    cooling = _call_tool(server, "start_cooling", ctx)
    complete = _call_tool(server, "stop_cooling", ctx)

    assert driver.actions == [
        "connect",
        "set_heat:65",
        "set_fan:45",
        "drop_beans",
        "stop_cooling",
    ]
    assert heat.heat_level_percent == 65
    assert fan.fan_level_percent == 45
    assert drop.event.kind == "beans_dropped"
    assert drop.phase == "cooling"
    assert repeated_drop.event.kind == "beans_dropped"
    assert repeated_drop.phase == "cooling"
    assert cooling.event.kind == "cooling_started"
    assert complete.phase == "complete"


@pytest.mark.parametrize("authority", ["automatic", "manual"])
def test_registered_drop_call_order_preserves_semantic_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """The registered Drop route retains its live and saved ownership inputs."""
    config_path = tmp_path / f"{authority}.yaml"
    config_lines = [f"logging:\n  log_dir: {tmp_path / f'logs-{authority}'}"]
    if authority == "manual":
        config_lines.extend(
            [
                "first_crack:",
                "  mode: audio",
                "  event_authority: manual",
                "  allow_manual_override: true",
                "recording:",
                "  enabled: true",
                "  autocapture: true",
            ]
        )
    config_path.write_text("\n".join(config_lines), encoding="utf-8")
    context = build_server_context(config_path=config_path)
    runtime = FakeFirstCrackRuntime()
    _set_first_crack_runtime(context, runtime)
    server = create_mcp_server()
    ctx = _ctx(context)
    start_kwargs = {"first_crack_observer_ack": "manual/v1"} if authority == "manual" else {}
    _call_tool(server, "start_roast_session", ctx, **start_kwargs)
    driver = RecordingRoasterDriver()
    object.__setattr__(context, "roaster_driver", driver)
    _call_tool(server, "mark_beans_added", ctx)
    live_session = context.session_store.get_active_session()
    assert live_session is not None

    order: list[str] = []
    ticket = object()
    resolved: list[tuple[RoastSession, object | None, float]] = []
    original_complete = context.session_store.complete_reserved_driver_drop_snapshot
    original_drop = driver.drop_beans
    lifecycle_cleanup: list[str] = []

    def complete(
        target: RoastSession,
        *,
        reservation: DriverCommandReservation,
        heat_level_percent: int,
        fan_level_percent: int,
        cooling_on: bool,
    ) -> tuple[RoastEvent, RoastSession]:
        order.append("store.complete")
        return original_complete(
            target,
            reservation=reservation,
            heat_level_percent=heat_level_percent,
            fan_level_percent=fan_level_percent,
            cooling_on=cooling_on,
        )

    def process(
        *, session_store: RoastSessionStore, session: RoastSession
    ) -> FirstCrackRuntimeSnapshot:
        assert session_store is context.session_store and session is live_session
        assert session.beans_dropped_monotonic_seconds is not None
        order.append("first-crack.process")
        return runtime.snapshot()

    def stop(session_id: str, *, reason: str) -> FirstCrackRuntimeSnapshot:
        assert session_id == live_session.id and reason == "beans dropped"
        order.append("first-crack.stop")
        return runtime.snapshot()

    monkeypatch.setattr(context.session_store, "complete_reserved_driver_drop_snapshot", complete)
    monkeypatch.setattr(runtime, "process_pending_windows_after_drop", process)
    monkeypatch.setattr(runtime, "stop_for_session", stop)

    def drop() -> RoasterState:
        order.append("driver.drop")
        return original_drop()

    def stop_telemetry(_session_id: str, *, reason: str) -> None:
        lifecycle_cleanup.append(f"telemetry:{reason}")

    def stop_ambient(_session_id: str, *, reason: str) -> AmbientRuntimeSnapshot:
        lifecycle_cleanup.append(f"ambient:{reason}")
        return context.ambient_runtime.snapshot()

    monkeypatch.setattr(driver, "drop_beans", drop)
    monkeypatch.setattr(context.telemetry_sampler, "stop_for_session", stop_telemetry)
    monkeypatch.setattr(context.ambient_runtime, "stop_for_session", stop_ambient)

    if authority == "manual":

        def begin(session: RoastSession, *, reason: str) -> object:
            assert session is live_session and reason == "beans_dropped"
            order.append("recording.begin")
            return ticket

        def resolve(
            session: RoastSession,
            observed_ticket: object | None,
            *,
            cutoff_monotonic_seconds: float,
        ) -> None:
            order.append("recording.resolve")
            resolved.append((session, observed_ticket, cutoff_monotonic_seconds))

        monkeypatch.setattr(runtime, "begin_observation_boundary", begin)
        monkeypatch.setattr(runtime, "resolve_observation_boundary", resolve)

    _call_tool(server, "drop_beans", ctx)
    _call_tool(server, "drop_beans", ctx)

    assert lifecycle_cleanup == []
    if authority == "automatic":
        assert order == [
            "driver.drop",
            "store.complete",
            "first-crack.process",
            "first-crack.stop",
            "first-crack.process",
            "first-crack.stop",
        ]
    else:
        saved_event = next(
            event for event in live_session.event_timeline if event.kind == "beans_dropped"
        )
        assert order == ["driver.drop", "recording.begin", "store.complete", "recording.resolve"]
        assert resolved == [
            (live_session, ticket, live_session.monotonic_start + saved_event.monotonic_seconds)
        ]


def test_drop_cleanup_uses_inactive_snapshot_in_established_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inactive saved Drop snapshots stop first-crack, telemetry, then ambient."""
    context = _cold_finalisation_context(tmp_path)
    session = context.session_store.start_session()
    snapshot = dataclasses.replace(session, monotonic_stop=time.monotonic())
    order: list[str] = []

    def stop_telemetry(_session_id: str, *, reason: str) -> None:
        order.append(f"telemetry:{reason}")

    def stop_first_crack(_session_id: str, *, reason: str) -> FirstCrackRuntimeSnapshot:
        order.append(f"first-crack:{reason}")
        return context.first_crack_runtime.snapshot()

    def stop_ambient(_session_id: str, *, reason: str) -> AmbientRuntimeSnapshot:
        order.append(f"ambient:{reason}")
        return context.ambient_runtime.snapshot()

    monkeypatch.setattr(context.first_crack_runtime, "stop_for_session", stop_first_crack)
    monkeypatch.setattr(context.telemetry_sampler, "stop_for_session", stop_telemetry)
    monkeypatch.setattr(context.ambient_runtime, "stop_for_session", stop_ambient)

    mcp_server._stop_runtimes_after_drop(  # pyright: ignore[reportPrivateUsage]
        context, session=session, snapshot=snapshot
    )
    assert order == [
        "first-crack:beans dropped",
        "telemetry:beans dropped",
        "ambient:beans dropped",
    ]


@pytest.mark.parametrize(
    ("route", "freeze_reason"),
    [("ordinary", "drop_recording_failed"), ("guarded", "fault_recovery_incomplete")],
)
def test_registered_manual_drop_freezes_same_ticket_after_rejected_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    freeze_reason: str,
) -> None:
    """Each registered manual Drop route contains rejected persistence with its ticket."""
    runtime = FakeFirstCrackRuntime()
    if route == "ordinary":
        config_path = tmp_path / "manual.yaml"
        config_path.write_text(
            "first_crack:\n  mode: audio\n  event_authority: manual\n"
            "  allow_manual_override: true\n"
            "recording:\n  enabled: true\n  autocapture: true\n"
            f"logging:\n  log_dir: {tmp_path / 'logs'}\n",
            encoding="utf-8",
        )
        context = build_server_context(config_path=config_path)
        _set_first_crack_runtime(context, runtime)
        server = create_mcp_server()
        ctx = _ctx(context)
        _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")
        _call_tool(server, "mark_beans_added", ctx)
        expected_session_id: str | None = None
    else:
        server, ctx, _, recovered_session_id = _faulted_recovery_server(tmp_path, beans_added=True)
        context = ctx.request_context.lifespan_context
        object.__setattr__(
            context,
            "config",
            dataclasses.replace(
                context.config,
                first_crack=dataclasses.replace(
                    context.config.first_crack, event_authority="manual"
                ),
            ),
        )
        expected_session_id = recovered_session_id

        _set_first_crack_runtime(context, runtime)
    driver = RecordingRoasterDriver()
    object.__setattr__(context, "roaster_driver", driver)
    trace: list[str] = []
    ticket = object()
    frozen: list[tuple[object | None, str]] = []
    original_emergency_stop = driver.emergency_stop

    def drop() -> RoasterState:
        trace.append("driver.drop")
        return RecordingRoasterDriver.drop_beans(driver)

    def begin(session: RoastSession, *, reason: str) -> object:
        assert reason == "beans_dropped"
        trace.append("recording.begin")
        return ticket

    def freeze(session: RoastSession, observed_ticket: object | None, *, reason: str) -> None:
        trace.append("recording.freeze")
        frozen.append((observed_ticket, reason))

    def emergency(*, reason: str) -> EmergencyStopResult:
        trace.append("emergency.dispatch")
        return original_emergency_stop(reason=reason)

    monkeypatch.setattr(driver, "drop_beans", drop)
    monkeypatch.setattr(driver, "emergency_stop", emergency)
    monkeypatch.setattr(runtime, "begin_observation_boundary", begin)
    monkeypatch.setattr(runtime, "freeze_observation_boundary", freeze)

    if route == "ordinary":

        def reject_ordinary(*_args: object, **_kwargs: object) -> tuple[RoastEvent, RoastSession]:
            trace.append("store.rejected")
            raise SessionLifecycleError("synthetic rejected persistence")

        monkeypatch.setattr(
            context.session_store, "complete_reserved_driver_drop_snapshot", reject_ordinary
        )
    else:

        def reject_guarded(*_args: object, **_kwargs: object) -> tuple[RoastEvent, RoastSession]:
            trace.append("store.rejected")
            raise SessionLifecycleError("synthetic rejected persistence")

        monkeypatch.setattr(
            context.session_store,
            "complete_reserved_driver_fault_recovery_snapshot",
            reject_guarded,
        )

    with pytest.raises(SessionLifecycleError, match="synthetic rejected persistence"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=expected_session_id)

    assert trace == [
        "driver.drop",
        "recording.begin",
        "store.rejected",
        "emergency.dispatch",
        "recording.freeze",
    ]
    assert frozen == [(ticket, freeze_reason)]


@pytest.mark.parametrize(
    "order",
    [
        pytest.param("before_driver_return", id="emergency-before-driver-result"),
        pytest.param("after_driver_return", id="emergency-after-verified-driver-result"),
    ],
)
def test_ordinary_mock_drop_distinguishes_driver_interruption_from_superseded_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    """Only a post-return, durable Drop avoids a redundant protective dispatch."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    entered = Event()
    release = Event()
    emergency_reached = Event()
    errors: list[BaseException] = []
    original_drop = driver.drop_beans
    original_emergency = driver.emergency_stop

    def record_emergency(*, reason: str) -> EmergencyStopResult:
        emergency_reached.set()
        return original_emergency(reason=reason)

    monkeypatch.setattr(driver, "emergency_stop", record_emergency)
    if order == "before_driver_return":

        def held_drop(*, exact_drop: ExactDropArbitration | None = None) -> RoasterState:
            entered.set()
            assert release.wait(timeout=1.0)
            return original_drop(exact_drop=exact_drop)

        monkeypatch.setattr(driver, "drop_beans", held_drop)
    else:
        writer = session.canonical_writer
        assert writer is not None
        original_append = writer._append_verified  # pyright: ignore[reportPrivateUsage]

        def held_drop_row(frame: bytes) -> None:
            if b'"beans_dropped"' in frame and not entered.is_set():
                entered.set()
                assert release.wait(timeout=1.0)
            original_append(frame)

        monkeypatch.setattr(writer, "_append_verified", held_drop_row)

    drop_thread = Thread(target=_record_tool_error, args=(errors, server, "drop_beans", ctx))
    drop_thread.start()
    assert entered.wait(timeout=1.0)

    emergency_errors: list[BaseException] = []
    emergency_thread = Thread(
        target=_record_tool_error,
        args=(emergency_errors, server, "emergency_stop", ctx),
        kwargs={"reason": order},
    )
    emergency_thread.start()
    assert emergency_reached.wait(timeout=1.0)
    release.set()
    drop_thread.join(timeout=1.0)
    emergency_thread.join(timeout=1.0)

    assert not drop_thread.is_alive() and not emergency_thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], SessionLifecycleError)
    if order == "after_driver_return":
        assert str(errors[0]) == (
            "Drop command was accepted by the driver, but roast log history is incomplete "
            "or unsettled."
        )
    assert emergency_errors == []
    assert driver.drop_transition_count == 1
    assert driver.emergency_count == (2 if order == "before_driver_return" else 1)
    with pytest.raises((SessionLifecycleError, ValueError)):
        _call_tool(server, "drop_beans", ctx)
    assert driver.drop_transition_count == 1


def test_get_roast_state_exposes_current_driver_state_and_event_timestamps(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(
        bean_temp_c=151.25,
        env_temp_c=204.5,
        raw_vendor_data={"status_packet_count": 7, "vendor_note": "ready"},
    )
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "set_heat", ctx, heat_level_percent=55)
    _call_tool(server, "set_fan", ctx, fan_level_percent=35)
    beans_added = _call_tool(server, "mark_beans_added", ctx)

    state = _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)

    assert state.device_state is not None
    assert state.device_state.driver == "recording"
    assert state.device_state.connected is True
    assert state.device_state.bean_temp_c == 151.25
    assert state.device_state.env_temp_c == 204.5
    assert state.device_state.heat_level_percent == 55
    assert state.device_state.fan_level_percent == 35
    assert state.device_state.cooling_on is False
    assert state.device_state.raw_vendor_data == {
        "status_packet_count": 7,
        "vendor_note": "ready",
    }
    assert state.beans_added_at_utc == beans_added.event.recorded_at_utc
    assert state.beans_added_monotonic_seconds == beans_added.event.monotonic_seconds
    assert state.first_crack_status.status == "disabled"
    assert state.first_crack_status.mode == "disabled"
    assert state.first_crack_status.detected_at_utc is None
    assert state.first_crack_status.detected_monotonic_seconds is None
    assert state.t0_status.status == "detected"
    assert state.t0_status.auto_detection_enabled is False


def test_registered_session_state_uses_the_store_operational_clock(
    tmp_path: Path,
) -> None:
    """A registered state projection shares the stepped session-event clock."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    context = build_server_context(config_path=config_path)
    clock = [100.0]
    object.__setattr__(
        context,
        "session_store",
        RoastSessionStore(
            default_log_dir=context.config.logging.log_dir / "roasts",
            telemetry_log_interval_seconds=context.config.logging.sample_interval_seconds,
            monotonic_now=lambda: clock[0],
        ),
    )
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(context)

    started = _call_tool(server, "start_roast_session", ctx)
    context.telemetry_sampler.stop_for_session(started.session.session_id, reason="stepped clock")
    assert started.session.elapsed_monotonic_seconds == 0.0

    clock[0] = 110.0
    _call_tool(server, "mark_beans_added", ctx)
    before_first_crack = _call_tool(
        server, "get_roast_state", ctx, session_id=started.session.session_id
    )
    assert before_first_crack.development_time_seconds is None
    assert before_first_crack.development_percent is None

    clock[0] = 170.0
    _call_tool(server, "mark_first_crack", ctx)
    clock[0] = 180.0
    state = _call_tool(server, "get_roast_state", ctx, session_id=started.session.session_id)

    assert state.elapsed_monotonic_seconds == 80.0
    assert state.roast_elapsed_seconds == 70.0
    assert state.development_time_seconds == 10.0
    assert state.development_percent == 14.286


def test_get_roast_state_appends_normalized_driver_telemetry_samples(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(bean_temp_c=151.25, env_temp_c=204.5)
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)
    driver.bean_temp_c = 152.0
    driver.env_temp_c = 205.25
    driver.heat_level_percent = 45
    driver.fan_level_percent = 25
    driver.cooling_on = True
    _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)

    session = server_context.session_store.get_session_snapshot(
        session_id=start_result.session.session_id
    )
    samples = list(session.telemetry_buffer)
    assert len(samples) == 2
    assert [sample.bean_temp_c for sample in samples] == [151.25, 152.0]
    assert [sample.env_temp_c for sample in samples] == [204.5, 205.25]
    assert samples[1].heat_level_percent == 45
    assert samples[1].fan_level_percent == 25
    assert samples[1].cooling_on is True
    assert samples[0].monotonic_seconds <= samples[1].monotonic_seconds


def test_registered_mock_state_and_background_sampling_keep_coherent_samples(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Overlapped registered polling and sampling retain their own mock samples."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    context = build_server_context(config_path=config_path)
    assert type(context.roaster_driver) is MockRoasterDriver
    driver = context.roaster_driver
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(context)
    start = _call_tool(server, "start_roast_session", ctx)
    context.telemetry_sampler.stop_for_session(start.session.session_id, reason="controlled sample")
    _call_tool(server, "set_heat", ctx, heat_level_percent=100)
    foreground_assembly_entered = Event()
    release_foreground_assembly = Event()
    sampler_completed = Event()
    reads: list[RoasterState] = []
    registered_results: list[object] = []
    registered_errors: list[BaseException] = []
    sampler_results: list[bool] = []
    sampler_errors: list[BaseException] = []
    original_snapshot = driver._state_snapshot  # pyright: ignore[reportPrivateUsage]
    original_read = driver.read_state

    def hold_foreground_assembly(thermal_sample: object = None) -> RoasterState:
        if getattr(thermal_sample, "index", None) == 1:
            foreground_assembly_entered.set()
            assert release_foreground_assembly.wait(timeout=1.0)
        return original_snapshot(thermal_sample)  # type: ignore[arg-type]

    def observe_read() -> RoasterState:
        state = original_read()
        reads.append(state)
        return state

    def sample_into_result() -> None:
        try:
            sampler_results.append(
                _sample_active_session_telemetry(context, session_id=start.session.session_id)
            )
        except BaseException as exc:  # noqa: BLE001 - report the background witness failure.
            sampler_errors.append(exc)
        finally:
            sampler_completed.set()

    monkeypatch.setattr(driver, "_state_snapshot", hold_foreground_assembly)
    monkeypatch.setattr(driver, "read_state", observe_read)
    registered_thread = Thread(
        target=_record_tool_result,
        args=(registered_results, registered_errors, server, "get_roast_state", ctx),
        kwargs={"session_id": start.session.session_id},
    )
    sampler_thread = Thread(target=sample_into_result)
    sampler_thread_started = False
    registered_thread.start()
    try:
        assert foreground_assembly_entered.wait(timeout=1.0)
        sampler_thread.start()
        sampler_thread_started = True
        assert sampler_completed.wait(timeout=1.0)
        assert not sampler_errors
        assert sampler_results == [True]
    finally:
        release_foreground_assembly.set()
        registered_thread.join(timeout=1.0)
        if sampler_thread_started:
            sampler_thread.join(timeout=1.0)

    assert not registered_thread.is_alive()
    assert sampler_thread_started and not sampler_thread.is_alive()
    assert not registered_errors
    assert len(registered_results) == 1
    registered = registered_results[0]
    assert isinstance(registered, mcp_server.RoastSessionState)
    snapshot = context.session_store.get_session_snapshot(session_id=start.session.session_id)
    assert registered.device_state is not None
    registered_sample_index = registered.device_state.raw_vendor_data["sample_index"]
    assert type(registered_sample_index) is int
    assert (
        registered_sample_index,
        registered.device_state.bean_temp_c,
        registered.device_state.env_temp_c,
    ) == (1, 20.2, 22.0)
    read_samples: list[tuple[int, float, float]] = []
    for state in reads:
        sample_index = state.raw_vendor_data["sample_index"]
        bean_temp_c = state.bean_temp_c
        env_temp_c = state.env_temp_c
        assert type(sample_index) is int
        assert bean_temp_c is not None
        assert env_temp_c is not None
        read_samples.append((sample_index, bean_temp_c, env_temp_c))
    assert sorted(read_samples) == [(1, 20.2, 22.0), (2, 20.6, 24.0)]
    assert sorted(
        (sample.bean_temp_c, sample.env_temp_c) for sample in snapshot.telemetry_buffer
    ) == [
        (20.2, 22.0),
        (20.6, 24.0),
    ]


def test_registered_mock_emergency_dispatches_while_a_thermal_read_is_held(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The #249 emergency route reaches the real mock before a held read releases."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    context = build_server_context(config_path=config_path)
    assert type(context.roaster_driver) is MockRoasterDriver
    driver = context.roaster_driver
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(context)
    start = _call_tool(server, "start_roast_session", ctx)
    context.telemetry_sampler.stop_for_session(
        start.session.session_id, reason="controlled emergency"
    )
    _call_tool(server, "set_heat", ctx, heat_level_percent=100)
    thermal_compute_entered = Event()
    release_thermal_compute = Event()
    driver_dispatched = Event()
    read_results: list[object] = []
    read_errors: list[BaseException] = []
    emergency_results: list[EmergencyStopResult] = []
    original_delta = driver._environment_delta_c  # pyright: ignore[reportPrivateUsage]
    original_emergency_stop = driver.emergency_stop

    def hold_thermal_compute() -> float:
        thermal_compute_entered.set()
        assert release_thermal_compute.wait(timeout=1.0)
        return original_delta()

    def observe_emergency_stop(*, reason: str) -> EmergencyStopResult:
        result = original_emergency_stop(reason=reason)
        emergency_results.append(result)
        driver_dispatched.set()
        return result

    monkeypatch.setattr(driver, "_environment_delta_c", hold_thermal_compute)
    monkeypatch.setattr(driver, "emergency_stop", observe_emergency_stop)
    reader = Thread(
        target=_record_tool_result,
        args=(read_results, read_errors, server, "get_roast_state", ctx),
        kwargs={"session_id": start.session.session_id},
    )
    reader.start()
    try:
        assert thermal_compute_entered.wait(timeout=1.0)
        emergency = _call_tool(
            server,
            "emergency_stop",
            ctx,
            reason="held coherent mock sample",
        )
        assert driver_dispatched.is_set()
        assert emergency_results == [
            EmergencyStopResult(
                driver="mock",
                safety_method="emergency_stop",
                heat_level_percent=0,
                fan_level_percent=100,
                cooling_on=True,
            )
        ]
        assert emergency.event.kind == "fault"
    finally:
        release_thermal_compute.set()
        reader.join(timeout=1.0)

    assert not reader.is_alive()
    assert not read_errors
    assert len(read_results) == 1
    evidence = driver.read_lifecycle_evidence()
    assert evidence.heat_level_percent == 0
    assert evidence.main_fan_level_percent == 100
    assert evidence.cooling_motor_on is True


def test_get_roast_state_driver_read_failure_does_not_mutate_session(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(fail_read=True)
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)

    with pytest.raises(RuntimeError, match="Could not read current roaster state"):
        _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)

    driver.fail_read = False
    state = _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)
    assert [event.kind for event in state.events] == ["beans_added"]
    assert state.phase == "roasting"


def test_get_roast_state_auto_t0_driver_read_failure_does_not_mutate_session(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "session:",
                "  auto_t0_detection_enabled: true",
                f"logging:\n  log_dir: {tmp_path / 'logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(fail_read=True, bean_temp_c=170.0)
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    with pytest.raises(RuntimeError, match="Could not read current roaster state"):
        _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)

    driver.fail_read = False
    driver.bean_temp_c = 145.0
    state = _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)
    assert state.phase == "pre_roast"
    assert state.events == ()
    assert state.t0_status.status == "pending"
    assert state.t0_status.charge_temperature_c == 145.0
    assert state.t0_status.current_drop_c == 0.0


def test_get_roast_state_records_automatic_t0_after_configured_drop(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "session:",
                "  auto_t0_detection_enabled: true",
                "  auto_t0_drop_threshold_c: 25",
                f"logging:\n  log_dir: {tmp_path / 'logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(bean_temp_c=170.0)
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    first_state = _call_tool(server, "get_roast_state", ctx)
    assert first_state.phase == "pre_roast"
    assert first_state.beans_added_at_utc is None
    assert first_state.t0_status.status == "pending"
    assert first_state.t0_status.charge_temperature_c == 170.0
    assert first_state.t0_status.current_drop_c == 0.0

    driver.bean_temp_c = 145.0
    threshold_state = _call_tool(
        server,
        "get_roast_state",
        ctx,
        session_id=start_result.session.session_id,
    )
    assert threshold_state.phase == "roasting"
    assert threshold_state.beans_added_at_utc is not None
    assert threshold_state.t0_status.status == "detected"
    assert threshold_state.t0_status.auto_detection_enabled is True
    assert threshold_state.t0_status.charge_temperature_c == 170.0
    assert threshold_state.t0_status.current_drop_c == 25.0
    assert threshold_state.t0_status.drop_threshold_c == 25.0
    assert threshold_state.t0_status.detected_bean_temperature_c == 145.0
    assert [event.kind for event in threshold_state.events] == ["beans_added"]
    t0_payload = threshold_state.events[0].payload
    assert t0_payload["source"] == "auto_t0"
    assert t0_payload["charge_temperature_c"] == 170.0
    assert t0_payload["detected_bean_temperature_c"] == 145.0
    assert t0_payload["drop_c"] == 25.0
    assert t0_payload["drop_threshold_c"] == 25.0
    # T0 is backdated to the candidate turning point (the 170 °C local max),
    # while the raw confirmation timestamp stays available (#167).
    assert "turning_point_monotonic_seconds" in t0_payload
    assert "confirmed_at_monotonic_seconds" in t0_payload
    assert "confirmed_at_utc" in t0_payload
    assert cast(float, t0_payload["turning_point_monotonic_seconds"]) <= cast(
        float, t0_payload["confirmed_at_monotonic_seconds"]
    )


def test_get_roast_state_implicit_poll_successor_during_sync_read_does_not_charge_successor(
    tmp_path: Path,
) -> None:
    """An implicit state read cannot apply its predecessor sample to a successor."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "session:",
                "  auto_t0_detection_enabled: true",
                "  auto_t0_drop_threshold_c: 25",
                f"logging:\n  log_dir: {tmp_path / 'logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(bean_temp_c=170.0)
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    predecessor = _call_tool(server, "start_roast_session", ctx).session
    _call_tool(server, "get_roast_state", ctx)
    driver.bean_temp_c = 145.0
    original_read = driver.read_state

    def replace_session_during_read() -> RoasterState:
        store = server_context.session_store
        active = store.get_active_session()
        assert active is not None and active.id == predecessor.session_id
        store.record_event(active, "beans_added")
        store.record_event(active, "beans_dropped")
        store.start_cooling(active)
        store.stop_cooling(active)
        successor = store.start_session()
        store.process_auto_t0_reading_snapshot(successor, bean_temp_c=170.0, drop_threshold_c=25.0)
        return original_read()

    driver.read_state = replace_session_during_read
    reply = _call_tool(server, "get_roast_state", ctx)

    successor = server_context.session_store.get_active_session()
    assert successor is not None and successor.id != predecessor.session_id
    successor_snapshot = server_context.session_store.get_session_snapshot(session_id=successor.id)
    assert reply.device_state is not None
    assert successor_snapshot.event_timeline == []
    assert successor_snapshot.auto_t0_charge_temperature_c == 170.0
    assert successor_snapshot.auto_t0_current_drop_c == 0.0


def test_registered_manual_mock_implicit_poll_does_not_seed_successor_auto_t0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An off-loop implicit poll cannot carry an old sample into a new roast."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        "session:\n  auto_t0_detection_enabled: true\n  auto_t0_drop_threshold_c: 25\n"
        f"logging:\n  log_dir: {tmp_path / 'logs'}\n",
        encoding="utf-8",
    )
    context = build_server_context(config_path=config_path)
    runtime = FakeFirstCrackRuntime()
    _set_first_crack_runtime(context, runtime)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(context)
    started = _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")
    predecessor = started.session
    context.telemetry_sampler.stop_for_session(predecessor.session_id, reason="controlled poll")
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    driver._thermal_sample = dataclasses.replace(  # pyright: ignore[reportPrivateUsage]
        driver._thermal_sample,  # pyright: ignore[reportPrivateUsage]
        bean_temp_c=200.0,
        env_temp_c=200.0,
    )
    entered = Event()
    release = Event()
    responses: list[object] = []
    errors: list[BaseException] = []
    original_process = mcp_server._process_auto_t0_for_active_session  # pyright: ignore[reportPrivateUsage]
    hold_armed = False

    def hold_predecessor_observation(
        server_context: ServerContext,
        *,
        session_id: str | None,
        device_state: RoasterDeviceState,
        defer_canonical_settlement: bool = False,
    ) -> bool:
        nonlocal hold_armed
        if not hold_armed:
            hold_armed = True
            entered.set()
            assert release.wait(timeout=1.0)
        return original_process(
            server_context,
            session_id=session_id,
            device_state=device_state,
            defer_canonical_settlement=defer_canonical_settlement,
        )

    monkeypatch.setattr(
        mcp_server, "_process_auto_t0_for_active_session", hold_predecessor_observation
    )
    request = Thread(
        target=_record_tool_result,
        args=(responses, errors, server, "get_roast_state", ctx),
    )
    request.start()
    try:
        assert entered.wait(timeout=1.0)
        active = context.session_store.get_active_session()
        assert active is not None and active.id == predecessor.session_id
        context.session_store.record_event(active, "beans_added")
        context.session_store.record_event(active, "beans_dropped")
        context.session_store.start_cooling(active)
        context.session_store.stop_cooling(active)
        successor = context.session_store.start_session()
        release.set()
        request.join(timeout=1.0)
        assert not request.is_alive() and errors == [] and len(responses) == 1

        # The released old 200 °C observation must not charge or seed the new
        # implicit session. Its own first 145 °C observation remains a baseline.
        driver._thermal_sample = dataclasses.replace(  # pyright: ignore[reportPrivateUsage]
            driver._thermal_sample,  # pyright: ignore[reportPrivateUsage]
            bean_temp_c=145.0,
            env_temp_c=145.0,
        )
        first_successor_state = _call_tool(server, "get_roast_state", ctx)
        assert first_successor_state.session_id == successor.id
        first_snapshot = context.session_store.get_session_snapshot(session_id=successor.id)
        assert first_snapshot.event_timeline == []
        assert first_snapshot.auto_t0_charge_temperature_c == 145.0
        assert runtime.discarded_sessions == []

        # A stable successor still takes the real automatic-T0 path using only
        # its own sufficient fall.
        driver._thermal_sample = dataclasses.replace(  # pyright: ignore[reportPrivateUsage]
            driver._thermal_sample,  # pyright: ignore[reportPrivateUsage]
            bean_temp_c=200.0,
            env_temp_c=200.0,
        )
        _call_tool(server, "get_roast_state", ctx)
        driver._thermal_sample = dataclasses.replace(  # pyright: ignore[reportPrivateUsage]
            driver._thermal_sample,  # pyright: ignore[reportPrivateUsage]
            bean_temp_c=145.0,
            env_temp_c=145.0,
        )
        charged = _call_tool(server, "get_roast_state", ctx)
        assert [event.kind for event in charged.events] == ["beans_added"]
        assert charged.t0_status.charge_temperature_c == 200.0
        assert runtime.discarded_sessions == [successor.id]
        assert driver.emergency_count == 0
    finally:
        release.set()
        request.join(timeout=1.0)


def test_mock_replay_publisher_prunes_completed_cache_for_evicted_session() -> None:
    """A later admitted request removes completed replay cache entries evicted by the store."""
    store = RoastSessionStore(session_history_limit=1)
    evicted = store.start_session()
    store.record_event(evicted, "beans_added")
    store.record_event(evicted, "beans_dropped")
    store.start_cooling(evicted)
    store.stop_cooling(evicted)
    retained = store.start_session()
    publisher = mcp_server._MockReplayPublisher()  # pyright: ignore[reportPrivateUsage]
    evicted_key = (evicted.id, evicted.capture_ownership_sequence)
    retained_key = (retained.id, retained.capture_ownership_sequence)
    completed: Future[object] = Future()
    completed.set_result(None)
    pending: Future[object] = Future()
    publisher._sealed[evicted_key] = cast(Any, object())  # pyright: ignore[reportPrivateUsage]
    publisher._outcomes[evicted_key] = cast(Any, completed)  # pyright: ignore[reportPrivateUsage]
    publisher._outcomes[retained_key] = cast(Any, pending)  # pyright: ignore[reportPrivateUsage]

    assert (
        publisher.request(
            store=store,
            session_id=retained.id,
            observation=lambda _session_id: None,
            config=cast(AppConfig, None),
            deadline_monotonic_seconds=0.0,
        )
        is pending
    )
    assert evicted_key not in publisher._sealed  # pyright: ignore[reportPrivateUsage]
    assert evicted_key not in publisher._outcomes  # pyright: ignore[reportPrivateUsage]
    publisher._executor.shutdown(wait=True)  # pyright: ignore[reportPrivateUsage]


def test_mock_replay_publisher_retains_newer_cache_after_out_of_order_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale snapshot cannot evict a completed newer replay publication."""
    store = RoastSessionStore(session_history_limit=2)
    older = store.start_session()
    store.record_event(older, "beans_added")
    store.record_event(older, "beans_dropped")
    store.start_cooling(older)
    store.stop_cooling(older)
    publisher = mcp_server._MockReplayPublisher()  # pyright: ignore[reportPrivateUsage]
    older_key = (older.id, older.capture_ownership_sequence)
    older_snapshot_taken = Event()
    resume_older = Event()
    older_published = Event()
    newer_published = Event()
    release_publication: dict[str, Event] = {older.id: Event()}
    request_thread_id: int | None = None
    original_retained_keys = store.get_retained_capture_ownership_keys

    def retained_keys() -> tuple[tuple[str, int], ...]:
        keys = original_retained_keys()
        if get_ident() == request_thread_id:
            assert keys == (older_key,)
            older_snapshot_taken.set()
            assert resume_older.wait(timeout=1)
        return keys

    sealed_by_session: dict[str, object] = {older.id: object()}
    publication_callbacks = {
        id(sealed_by_session[older.id]): older_published,
    }
    original_add_done_callback: Callable[
        [Future[object], Callable[[Future[object]], object]], None
    ] = Future[object].add_done_callback

    def observe_publication_callback(
        future: Future[object], callback: Callable[[Future[object]], object]
    ) -> None:
        if callback.__name__ != "retire_temporary_refusal":
            original_add_done_callback(future, callback)
            return

        def observed(completion: Future[object]) -> None:
            callback(completion)
            published = publication_callbacks.get(id(completion.result()))
            if published is not None:
                published.set()

        original_add_done_callback(future, observed)

    def publish(*_args: object) -> object:
        session_id = cast(str, _args[1])
        if session_id in release_publication:
            assert release_publication[session_id].wait(timeout=1.0)
        return sealed_by_session[session_id]

    monkeypatch.setattr(store, "get_retained_capture_ownership_keys", retained_keys)
    monkeypatch.setattr(publisher, "_publish", publish)
    monkeypatch.setattr(Future, "add_done_callback", observe_publication_callback)
    older_request: dict[str, Future[object]] = {}

    def request_older() -> None:
        nonlocal request_thread_id
        request_thread_id = get_ident()
        older_request["future"] = cast(
            Future[object],
            publisher.request(
                store=store,
                session_id=older.id,
                observation=lambda _session_id: None,
                config=cast(AppConfig, None),
                deadline_monotonic_seconds=time.monotonic() + 1,
            ),
        )

    request_thread = Thread(target=request_older)
    request_thread.start()
    try:
        assert older_snapshot_taken.wait(timeout=1)

        newer = store.start_session()
        store.record_event(newer, "beans_added")
        store.record_event(newer, "beans_dropped")
        store.start_cooling(newer)
        store.stop_cooling(newer)
        newer_key = (newer.id, newer.capture_ownership_sequence)
        sealed_by_session[newer.id] = object()
        publication_callbacks[id(sealed_by_session[newer.id])] = newer_published
        newer_future = cast(
            Future[object],
            publisher.request(
                store=store,
                session_id=newer.id,
                observation=lambda _session_id: None,
                config=cast(AppConfig, None),
                deadline_monotonic_seconds=time.monotonic() + 1,
            ),
        )
        # Wait for the publisher's registered callback itself, rather than a
        # test callback or Future.result(), before observing its cache effects.
        assert newer_published.wait(timeout=1)
        assert publisher._sealed[newer_key] is sealed_by_session[newer.id]  # pyright: ignore[reportPrivateUsage]
        assert publisher._outcomes[newer_key] is newer_future  # pyright: ignore[reportPrivateUsage]

        resume_older.set()
        deadline = time.monotonic() + 1.0
        while "future" not in older_request and time.monotonic() < deadline:
            time.sleep(0.001)
        assert "future" in older_request
        older_future = older_request["future"]
        assert not older_future.done() and not older_future.cancelled()

        # Advance retention while the old publication is running. It remains
        # owned until settlement, but cannot restore a sealed entry afterwards.
        newest = store.start_session()
        store.record_event(newest, "beans_added")
        store.record_event(newest, "beans_dropped")
        store.start_cooling(newest)
        store.stop_cooling(newest)
        sealed_by_session[newest.id] = object()
        publisher.request(
            store=store,
            session_id=newest.id,
            observation=lambda _session_id: None,
            config=cast(AppConfig, None),
            deadline_monotonic_seconds=time.monotonic() + 1,
        )
        assert publisher._outcomes[older_key] is older_future  # pyright: ignore[reportPrivateUsage]
        assert not older_future.cancelled()

        release_publication[older.id].set()
        request_thread.join(timeout=1)
        assert not request_thread.is_alive()
        assert older_future.result(timeout=1) is sealed_by_session[older.id]
        assert older_published.wait(timeout=1)
        assert older_key not in publisher._sealed  # pyright: ignore[reportPrivateUsage]
        assert publisher._sealed[newer_key] is sealed_by_session[newer.id]  # pyright: ignore[reportPrivateUsage]
        # The next admitted request removes the now-completed old outcome.
        publisher.request(
            store=store,
            session_id=newest.id,
            observation=lambda _session_id: None,
            config=cast(AppConfig, None),
            deadline_monotonic_seconds=time.monotonic() + 1,
        )
        assert older_key not in publisher._outcomes  # pyright: ignore[reportPrivateUsage]
        assert publisher._outcomes[newer_key] is newer_future  # pyright: ignore[reportPrivateUsage]
    finally:
        resume_older.set()
        request_thread.join(timeout=1)
        publisher._executor.shutdown(wait=True)  # pyright: ignore[reportPrivateUsage]


def test_get_roast_state_discards_queued_first_crack_windows_after_auto_t0(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "first_crack:",
                "  mode: audio",
                "session:",
                "  auto_t0_detection_enabled: true",
                "  auto_t0_drop_threshold_c: 25",
                f"logging:\n  log_dir: {tmp_path / 'logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(bean_temp_c=170.0)
    runtime = FakeFirstCrackRuntime(record_first_crack_on_process=True)
    object.__setattr__(server_context, "roaster_driver", driver)
    _set_first_crack_runtime(server_context, runtime)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "get_roast_state", ctx)
    driver.bean_temp_c = 145.0
    state = _call_tool(server, "get_roast_state", ctx)

    assert state.phase == "development"
    assert [event.kind for event in state.events] == [
        "beans_added",
        "first_crack_detected",
    ]
    assert runtime.discarded_sessions == [state.session_id]
    assert runtime.processed_sessions == [state.session_id, state.session_id]


def test_get_roast_state_auto_t0_uses_max_preheat_and_ignores_small_drops(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "session:",
                "  auto_t0_detection_enabled: true",
                "  auto_t0_drop_threshold_c: 30",
                f"logging:\n  log_dir: {tmp_path / 'logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(bean_temp_c=160.0)
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "get_roast_state", ctx)
    driver.bean_temp_c = 175.0
    _call_tool(server, "get_roast_state", ctx)
    driver.bean_temp_c = 150.1
    small_drop_state = _call_tool(server, "get_roast_state", ctx)
    assert small_drop_state.phase == "pre_roast"
    assert small_drop_state.t0_status.status == "pending"
    assert small_drop_state.t0_status.charge_temperature_c == 175.0
    assert small_drop_state.t0_status.current_drop_c is not None
    assert abs(small_drop_state.t0_status.current_drop_c - 24.9) < 0.000001

    driver.bean_temp_c = 144.9
    detected_state = _call_tool(server, "get_roast_state", ctx)
    assert detected_state.phase == "roasting"
    assert detected_state.t0_status.status == "detected"
    assert detected_state.t0_status.charge_temperature_c == 175.0
    assert detected_state.t0_status.current_drop_c is not None
    assert abs(detected_state.t0_status.current_drop_c - 30.1) < 0.000001


def test_get_roast_state_auto_t0_ignores_disconnected_driver_readings(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "session:",
                "  auto_t0_detection_enabled: true",
                "  auto_t0_drop_threshold_c: 25",
                f"logging:\n  log_dir: {tmp_path / 'logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(bean_temp_c=170.0)
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "get_roast_state", ctx)
    driver.connected = False
    driver.bean_temp_c = 140.0
    disconnected_state = _call_tool(server, "get_roast_state", ctx)

    assert disconnected_state.phase == "pre_roast"
    assert disconnected_state.events == ()
    assert disconnected_state.device_state is not None
    assert disconnected_state.device_state.connected is False
    assert disconnected_state.t0_status.status == "pending"
    assert disconnected_state.t0_status.charge_temperature_c == 170.0
    assert disconnected_state.t0_status.current_drop_c == 0.0


def test_get_roast_state_auto_t0_pending_drop_does_not_round_to_threshold(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "session:",
                "  auto_t0_detection_enabled: true",
                "  auto_t0_drop_threshold_c: 25",
                f"logging:\n  log_dir: {tmp_path / 'logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(bean_temp_c=170.0)
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "get_roast_state", ctx)
    driver.bean_temp_c = 145.0004
    state = _call_tool(server, "get_roast_state", ctx)

    assert state.phase == "pre_roast"
    assert state.t0_status.status == "pending"
    assert state.t0_status.current_drop_c is not None
    assert abs(state.t0_status.current_drop_c - 24.9996) < 0.000001
    assert state.t0_status.current_drop_c < state.t0_status.drop_threshold_c


def test_get_roast_state_auto_t0_waits_for_valid_baseline(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "session:",
                "  auto_t0_detection_enabled: true",
                f"logging:\n  log_dir: {tmp_path / 'logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(bean_temp_c=None)
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    _call_tool(server, "start_roast_session", ctx)
    no_temp_state = _call_tool(server, "get_roast_state", ctx)
    assert no_temp_state.phase == "pre_roast"
    assert no_temp_state.t0_status.status == "pending"
    assert no_temp_state.t0_status.charge_temperature_c is None

    driver.bean_temp_c = 125.0
    first_temp_state = _call_tool(server, "get_roast_state", ctx)
    assert first_temp_state.phase == "pre_roast"
    assert first_temp_state.t0_status.status == "pending"
    assert first_temp_state.t0_status.charge_temperature_c == 125.0
    assert first_temp_state.t0_status.current_drop_c == 0.0


def test_get_roast_state_reads_driver_before_detector_side_effects(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "first_crack:",
                "  mode: audio",
                f"logging:\n  log_dir: {tmp_path / 'logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(fail_read=True)
    runtime = FakeFirstCrackRuntime(record_first_crack_on_process=False)
    object.__setattr__(server_context, "roaster_driver", driver)
    _set_first_crack_runtime(server_context, runtime)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    runtime.record_first_crack_on_process = True

    with pytest.raises(RuntimeError, match="Could not read current roaster state"):
        _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)

    failed_read_snapshot = server_context.session_store.get_session_snapshot(
        session_id=start_result.session.session_id
    )
    assert failed_read_snapshot.first_crack_at_utc is None
    assert runtime.processed_sessions == [start_result.session.session_id]

    driver.fail_read = False
    state = _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)

    assert state.phase == "development"
    assert state.first_crack_at_utc is not None
    assert [event.kind for event in state.events] == [
        "beans_added",
        "first_crack_detected",
    ]


def test_cold_roast_fan_observation_is_narrow_and_normal_roasts_skip_it(tmp_path: Path) -> None:
    """Expose only commanded roast fan for eligible cold sessions."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver(non_zero_dimension="roast_fan_level_percent")
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    ctx = _ctx(context)

    normal = context.session_store.start_session()
    normal_state = _call_tool(server, "get_roast_state", ctx, session_id=normal.id)
    assert normal_state.cold_characterisation_observation is None
    assert driver.lifecycle_evidence_calls == 0
    assert normal_state.device_state is not None
    assert set(dataclasses.asdict(normal_state.device_state)) == {
        "bean_temp_c",
        "connected",
        "cooling_on",
        "driver",
        "env_temp_c",
        "fan_level_percent",
        "heat_level_percent",
        "raw_vendor_data",
    }

    normal.monotonic_stop = normal.monotonic_start
    cold = context.session_store.start_session(purpose="cold_characterisation")
    cold_state = _call_tool(server, "get_roast_state", ctx, session_id=cold.id)
    assert cold_state.cold_characterisation_observation is not None
    assert dataclasses.asdict(cold_state.cold_characterisation_observation) == {
        "outcome": "observed",
        "roast_fan_level_percent": 1,
    }
    assert driver.actions == []
    assert cold_state.events == ()
    assert cold_state.active is True


@pytest.mark.parametrize(
    "non_zero_dimension",
    (
        "heat_level_percent",
        "main_fan_level_percent",
        "drum_motor_on",
        "cooling_motor_on",
        "solenoid_open",
    ),
)
def test_cold_roast_fan_observation_does_not_duplicate_other_dimensions(
    tmp_path: Path,
    non_zero_dimension: str,
) -> None:
    """Keep every finalisation-only dimension out of the per-poll observation."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver(non_zero_dimension=non_zero_dimension)
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")

    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context), session_id=session.id)

    assert state.cold_characterisation_observation is not None
    assert dataclasses.asdict(state.cold_characterisation_observation) == {
        "outcome": "observed",
        "roast_fan_level_percent": 0,
    }


def test_cold_roast_fan_observation_has_closed_failure_outcomes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail closed without serial, exception, or malformed-value text in output."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    server = create_mcp_server()
    ctx = _ctx(context)

    driver.lifecycle_evidence_error = RuntimeError("SENTINEL-/dev/cu.leak-9f3")
    unreadable = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    assert unreadable.cold_characterisation_observation is not None
    assert dataclasses.asdict(unreadable.cold_characterisation_observation) == {
        "outcome": "unreadable",
        "roast_fan_level_percent": None,
    }
    serialised = json.dumps(dataclasses.asdict(unreadable), sort_keys=True)
    assert all(
        value not in serialised for value in ("SENTINEL", "/dev/cu", "RuntimeError", "Traceback")
    )

    driver.lifecycle_evidence_error = None
    bad_values: list[object] = [object()]
    valid = _valid_lifecycle_evidence(driver.name)
    subclass = _LifecycleEvidenceSubclass(
        driver=valid.driver,
        connected=valid.connected,
        command_streaming_required=valid.command_streaming_required,
        command_loop_running=valid.command_loop_running,
        serial_open=valid.serial_open,
        heat_level_percent=valid.heat_level_percent,
        roast_fan_level_percent=valid.roast_fan_level_percent,
        main_fan_level_percent=valid.main_fan_level_percent,
        drum_motor_on=valid.drum_motor_on,
        cooling_motor_on=valid.cooling_motor_on,
        solenoid_open=valid.solenoid_open,
        command_send_attempts=valid.command_send_attempts,
        command_write_count=valid.command_write_count,
        last_command_write_size=valid.last_command_write_size,
        command_loop_error_count=valid.command_loop_error_count,
        status_packet_count=valid.status_packet_count,
        status_read_error_count=valid.status_read_error_count,
    )
    bad_values.append(subclass)
    mismatch = _valid_lifecycle_evidence("other")
    bad_values.append(mismatch)
    non_string_driver = _valid_lifecycle_evidence(driver.name)
    object.__setattr__(non_string_driver, "driver", 7)
    bad_values.append(non_string_driver)
    for value in (101, -1, True, 1.0, "0"):
        evidence = _valid_lifecycle_evidence(driver.name)
        object.__setattr__(evidence, "roast_fan_level_percent", value)
        bad_values.append(evidence)
    for bad_value in bad_values:
        driver.lifecycle_evidence_override = bad_value
        malformed = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
        assert malformed.cold_characterisation_observation is not None
        assert dataclasses.asdict(malformed.cold_characterisation_observation) == {
            "outcome": "malformed",
            "roast_fan_level_percent": None,
        }

    valid = _valid_lifecycle_evidence(driver.name)

    def explode_roast_fan_read(instance: object, name: str) -> object:
        """Simulate one malformed evidence property accessor."""
        if name == "roast_fan_level_percent":
            raise RuntimeError("malformed evidence property")
        return object.__getattribute__(instance, name)

    monkeypatch.setattr(DriverLifecycleEvidence, "__getattribute__", explode_roast_fan_read)
    driver.lifecycle_evidence_override = valid
    malformed_property = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    assert malformed_property.cold_characterisation_observation is not None
    assert dataclasses.asdict(malformed_property.cold_characterisation_observation) == {
        "outcome": "malformed",
        "roast_fan_level_percent": None,
    }

    object.__setattr__(context, "roaster_driver", RecordingRoasterDriver())
    unsupported = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    assert unsupported.cold_characterisation_observation is not None
    assert dataclasses.asdict(unsupported.cold_characterisation_observation) == {
        "outcome": "unsupported",
        "roast_fan_level_percent": None,
    }


def test_cold_roast_fan_observation_skips_ineligible_sessions_and_finalisation_fence(
    tmp_path: Path,
) -> None:
    """Read eligible cold sessions without fencing on finalisation reservations."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    first = context.session_store.start_session(purpose="cold_characterisation")
    driver.connect()
    assert _finalise_cold_characterisation_session(context, first.id).status == "clean"
    lifecycle_calls_after_finalisation = driver.lifecycle_evidence_calls

    inactive = _call_tool(server, "get_roast_state", _ctx(context), session_id=first.id)
    assert inactive.cold_characterisation_observation is not None
    assert inactive.cold_characterisation_observation.outcome == "not_eligible"
    assert driver.lifecycle_evidence_calls == lifecycle_calls_after_finalisation

    latest = context.session_store.start_session(purpose="cold_characterisation")
    older = _call_tool(server, "get_roast_state", _ctx(context), session_id=first.id)
    assert older.cold_characterisation_observation is not None
    assert older.cold_characterisation_observation.outcome == "not_eligible"
    assert driver.lifecycle_evidence_calls == lifecycle_calls_after_finalisation

    _, rejection, _ = context.session_store.begin_finalisation(latest.id)
    assert rejection is None
    before = (
        len(latest.telemetry_buffer),
        latest.auto_t0_preheat_sample_count,
        tuple(latest.event_timeline),
    )
    reserved = _call_tool(server, "get_roast_state", _ctx(context), session_id=latest.id)
    assert reserved.cold_characterisation_observation is not None
    assert reserved.cold_characterisation_observation.outcome == "observed"
    assert driver.lifecycle_evidence_calls == lifecycle_calls_after_finalisation + 1
    assert (
        len(latest.telemetry_buffer),
        latest.auto_t0_preheat_sample_count,
        tuple(latest.event_timeline),
    ) == before
    context.session_store.abandon_finalisation_admission(latest)


@pytest.mark.parametrize(
    ("initial_purpose", "replacement_purpose", "expected_outcome"),
    (
        ("cold_characterisation", None, "not_eligible"),
        ("cold_characterisation", "cold_characterisation", "not_eligible"),
        ("cold_characterisation", "roast", None),
        ("roast", "cold_characterisation", "not_eligible"),
    ),
)
def test_cold_roast_fan_observation_reconciles_final_session_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    initial_purpose: SessionPurpose,
    replacement_purpose: SessionPurpose | None,
    expected_outcome: str | None,
) -> None:
    """Fail closed when the session changes after the lifecycle evidence read."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    initial = context.session_store.start_session(purpose=initial_purpose)
    original_observe = mcp_server._observe_cold_characterisation_roast_fan  # pyright: ignore[reportPrivateUsage]

    def observe_then_transition(
        server_context: ServerContext,
        *,
        session: RoastSession,
        driver_state: RoasterState,
    ) -> ColdCharacterisationObservation | None:
        """Stop the observed session and optionally replace it after observation."""
        observation = original_observe(
            server_context,
            session=session,
            driver_state=driver_state,
        )
        initial.monotonic_stop = initial.monotonic_start
        if replacement_purpose is not None:
            context.session_store.start_session(purpose=replacement_purpose)
        return observation

    monkeypatch.setattr(
        mcp_server,
        "_observe_cold_characterisation_roast_fan",
        observe_then_transition,
    )
    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context))

    if expected_outcome is None:
        assert state.cold_characterisation_observation is None
    else:
        assert state.cold_characterisation_observation is not None
        assert state.cold_characterisation_observation.outcome == expected_outcome
        assert state.cold_characterisation_observation.roast_fan_level_percent is None
    expected_lifecycle_calls = 1 if initial_purpose == "cold_characterisation" else 0
    assert driver.lifecycle_evidence_calls == expected_lifecycle_calls


def test_cold_roast_fan_observation_preserves_stable_closed_outcomes(
    tmp_path: Path,
) -> None:
    """Retain stable observed and unreadable outcomes without a second driver read."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    server = create_mcp_server()
    ctx = _ctx(context)

    observed = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    assert observed.cold_characterisation_observation == ColdCharacterisationObservation(
        "observed", 0
    )

    driver.lifecycle_evidence_error = RuntimeError("unreadable")
    unreadable = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    assert unreadable.cold_characterisation_observation == ColdCharacterisationObservation(
        "unreadable", None
    )
    assert driver.lifecycle_evidence_calls == 2


def test_cold_roast_fan_observation_schema_is_closed() -> None:
    """Publish the closed two-property observation schema and outcome enum."""
    tool = create_mcp_server()._tool_manager.get_tool("get_roast_state")  # pyright: ignore[reportPrivateUsage]
    assert tool is not None
    schema = cast(dict[str, object], tool.output_schema)
    definitions = cast(dict[str, object], schema["$defs"])
    observation = cast(dict[str, object], definitions["ColdCharacterisationObservation"])
    properties = cast(dict[str, object], observation["properties"])
    outcome = cast(dict[str, object], properties["outcome"])
    assert set(properties) == {"outcome", "roast_fan_level_percent"}
    assert outcome["enum"] == [
        "observed",
        "not_eligible",
        "unsupported",
        "unreadable",
        "malformed",
    ]


def test_cold_roast_fan_observation_precedes_poll_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read lifecycle evidence directly after driver state and before poll mutation."""
    order: list[str] = []

    class OrderedDriver(LifecycleRecordingDriver):
        """Lifecycle double that retains read ordering."""

        def read_state(self) -> RoasterState:
            """Record the ordinary driver-state read."""
            order.append("read_state")
            return super().read_state()

        def read_lifecycle_evidence(self) -> DriverLifecycleEvidence:
            """Record the read-only lifecycle evidence call."""
            order.append("read_lifecycle_evidence")
            return super().read_lifecycle_evidence()

    context = _cold_finalisation_context(tmp_path)
    driver = OrderedDriver()
    runtime = FakeFirstCrackRuntime()
    object.__setattr__(context, "roaster_driver", driver)
    _set_first_crack_runtime(context, runtime)
    session = context.session_store.start_session(purpose="cold_characterisation")
    original_telemetry = context.session_store.record_active_telemetry_sample
    original_detector = runtime.process_available_windows

    def record_telemetry(*args: object, **kwargs: object) -> RoastSession | None:
        """Record telemetry side-effect position while preserving store behaviour."""
        order.append("telemetry")
        return original_telemetry(*args, **kwargs)

    def process_detector(*args: object, **kwargs: object) -> FirstCrackRuntimeSnapshot:
        """Record detector side-effect position while preserving fake behaviour."""
        order.append("detector")
        return original_detector(*args, **kwargs)

    monkeypatch.setattr(context.session_store, "record_active_telemetry_sample", record_telemetry)
    monkeypatch.setattr(runtime, "process_available_windows", process_detector)

    _call_tool(create_mcp_server(), "get_roast_state", _ctx(context), session_id=session.id)

    assert order == ["read_state", "read_lifecycle_evidence", "telemetry", "detector"]


def test_autonomous_sampler_never_reads_cold_lifecycle_evidence(tmp_path: Path) -> None:
    """Keep the lifecycle-evidence read exclusively on explicit state polling."""
    context = _cold_finalisation_context(tmp_path)
    driver = LifecycleRecordingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")

    assert _sample_active_session_telemetry(context, session_id=session.id) is True
    assert driver.lifecycle_evidence_calls == 0


def test_hottop_fake_serial_cold_observation_keeps_roast_fan_separate(tmp_path: Path) -> None:
    """Read Hottop commanded roast fan through a fake serial transport only."""
    transport = _ObservationFakeSerialTransport()
    driver = HottopRoasterDriver(
        port="/dev/fake-roast-fan-observation",
        command_interval_seconds=1.0,
        serial_factory=lambda *_args, **_kwargs: transport,
    )
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")
    server = create_mcp_server()
    ctx = _ctx(context)
    driver.connect()
    try:
        _call_tool(server, "set_heat", ctx, heat_level_percent=40)
        _call_tool(server, "set_fan", ctx, fan_level_percent=50)
        state = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    finally:
        driver.disconnect()

    assert state.device_state is not None
    assert state.device_state.heat_level_percent == 40
    assert state.device_state.fan_level_percent == 50
    assert state.cold_characterisation_observation is not None
    assert dataclasses.asdict(state.cold_characterisation_observation) == {
        "outcome": "observed",
        "roast_fan_level_percent": 0,
    }


def test_mark_beans_added_returns_snapshot_after_immediate_detector_confirmation(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "first_crack:",
                "  mode: audio",
                f"logging:\n  log_dir: {tmp_path / 'logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    _set_first_crack_runtime(
        server_context,
        FakeFirstCrackRuntime(record_first_crack_on_process=True),
    )
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    _call_tool(server, "start_roast_session", ctx)
    beans_added = _call_tool(server, "mark_beans_added", ctx)

    assert beans_added.event.kind == "beans_added"
    assert beans_added.phase == "development"
    assert beans_added.event_count == 2


def test_get_roast_state_exposes_first_crack_statuses(tmp_path: Path) -> None:
    manual_config_path = tmp_path / "manual.yaml"
    manual_config_path.write_text(
        "\n".join(
            [
                "first_crack:",
                "  mode: manual",
                f"logging:\n  log_dir: {tmp_path / 'manual-logs'}",
            ]
        ),
        encoding="utf-8",
    )
    manual_context = build_server_context(config_path=manual_config_path)
    manual_server = create_mcp_server(config_path=manual_config_path)
    manual_ctx = _ctx(manual_context)
    manual_start = _call_tool(manual_server, "start_roast_session", manual_ctx)
    manual_state = _call_tool(
        manual_server,
        "get_roast_state",
        manual_ctx,
        session_id=manual_start.session.session_id,
    )
    assert manual_state.first_crack_status.status == "manual"
    assert manual_state.first_crack_status.allow_manual_override is True
    assert manual_state.first_crack_status.max_consecutive_overflow_count == 0
    assert manual_state.first_crack_status.last_inference_duration_ms == 0.0
    assert manual_state.first_crack_status.max_inference_duration_ms == 0.0
    assert manual_state.first_crack_status.inference_overrun_count == 0

    manual_unavailable_config_path = tmp_path / "manual-unavailable.yaml"
    manual_unavailable_config_path.write_text(
        "\n".join(
            [
                "first_crack:",
                "  mode: manual",
                "  allow_manual_override: false",
                f"logging:\n  log_dir: {tmp_path / 'manual-unavailable-logs'}",
            ]
        ),
        encoding="utf-8",
    )
    manual_unavailable_context = build_server_context(config_path=manual_unavailable_config_path)
    manual_unavailable_server = create_mcp_server(config_path=manual_unavailable_config_path)
    manual_unavailable_ctx = _ctx(manual_unavailable_context)
    manual_unavailable_start = _call_tool(
        manual_unavailable_server,
        "start_roast_session",
        manual_unavailable_ctx,
    )
    manual_unavailable_state = _call_tool(
        manual_unavailable_server,
        "get_roast_state",
        manual_unavailable_ctx,
        session_id=manual_unavailable_start.session.session_id,
    )
    assert manual_unavailable_state.first_crack_status.status == "unavailable"
    assert manual_unavailable_state.first_crack_status.allow_manual_override is False
    assert (
        manual_unavailable_state.first_crack_status.reason
        == "Manual first-crack mode is configured, but manual override is disabled."
    )
    assert manual_unavailable_state.first_crack_status.max_consecutive_overflow_count == 0
    assert manual_unavailable_state.first_crack_status.last_inference_duration_ms == 0.0
    assert manual_unavailable_state.first_crack_status.max_inference_duration_ms == 0.0
    assert manual_unavailable_state.first_crack_status.inference_overrun_count == 0

    audio_config_path = tmp_path / "audio.yaml"
    audio_config_path.write_text(
        "\n".join(
            [
                "first_crack:",
                "  mode: audio",
                f"logging:\n  log_dir: {tmp_path / 'audio-logs'}",
            ]
        ),
        encoding="utf-8",
    )
    audio_context = build_server_context(config_path=audio_config_path)
    audio_runtime = FakeFirstCrackRuntime()
    _set_first_crack_runtime(audio_context, audio_runtime)
    audio_server = create_mcp_server(config_path=audio_config_path)
    audio_ctx = _ctx(audio_context)
    audio_start = _call_tool(audio_server, "start_roast_session", audio_ctx)
    audio_state = _call_tool(
        audio_server,
        "get_roast_state",
        audio_ctx,
        session_id=audio_start.session.session_id,
    )
    assert audio_state.first_crack_status.status == "pending"

    _call_tool(audio_server, "mark_beans_added", audio_ctx)
    detected = _call_tool(audio_server, "mark_first_crack", audio_ctx)
    detected_state = _call_tool(
        audio_server,
        "get_roast_state",
        audio_ctx,
        session_id=audio_start.session.session_id,
    )
    assert detected_state.first_crack_status.status == "detected"
    assert detected_state.first_crack_status.detected_at_utc == detected.event.recorded_at_utc
    assert (
        detected_state.first_crack_status.detected_monotonic_seconds
        == detected.event.monotonic_seconds
    )
    # #269: an operator mark must not stop capture or recording; the runtime
    # keeps scoring as evidence until the session's normal stop.
    assert audio_runtime.stopped_sessions == []
    assert audio_runtime.operator_marked_sessions == [audio_start.session.session_id]

    audio_unavailable_config_path = tmp_path / "audio-unavailable.yaml"
    audio_unavailable_config_path.write_text(
        "\n".join(
            [
                "first_crack:",
                "  mode: audio",
                f"logging:\n  log_dir: {tmp_path / 'audio-unavailable-logs'}",
            ]
        ),
        encoding="utf-8",
    )
    audio_unavailable_context = build_server_context(config_path=audio_unavailable_config_path)
    _set_first_crack_runtime(
        audio_unavailable_context,
        FakeFirstCrackRuntime(status="unavailable", reason="missing detector artifacts"),
    )
    audio_unavailable_server = create_mcp_server(config_path=audio_unavailable_config_path)
    audio_unavailable_ctx = _ctx(audio_unavailable_context)
    audio_unavailable_start = _call_tool(
        audio_unavailable_server,
        "start_roast_session",
        audio_unavailable_ctx,
    )
    audio_unavailable_state = _call_tool(
        audio_unavailable_server,
        "get_roast_state",
        audio_unavailable_ctx,
        session_id=audio_unavailable_start.session.session_id,
    )
    assert audio_unavailable_state.first_crack_status.status == "unavailable"
    assert audio_unavailable_state.first_crack_status.reason == "missing detector artifacts"

    fault_config_path = tmp_path / "fault.yaml"
    fault_config_path.write_text(
        "\n".join(
            [
                "first_crack:",
                "  mode: audio",
                f"logging:\n  log_dir: {tmp_path / 'fault-logs'}",
            ]
        ),
        encoding="utf-8",
    )
    fault_context = build_server_context(config_path=fault_config_path)
    _set_first_crack_runtime(fault_context, FakeFirstCrackRuntime())
    fault_server = create_mcp_server(config_path=fault_config_path)
    fault_ctx = _ctx(fault_context)
    fault_start = _call_tool(fault_server, "start_roast_session", fault_ctx)
    _call_tool(fault_server, "emergency_stop", fault_ctx, reason="unit-test")
    fault_state = _call_tool(
        fault_server,
        "get_roast_state",
        fault_ctx,
        session_id=fault_start.session.session_id,
    )
    assert fault_state.first_crack_status.status == "faulted"


def test_get_roast_state_exposes_ambient_status_disabled_by_default(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    assert start_result.session.ambient_status.status == "disabled"
    assert start_result.session.ambient_status.mode == "disabled"
    assert start_result.session.ambient_status.temperature_c is None

    state = _call_tool(
        server,
        "get_roast_state",
        ctx,
        session_id=start_result.session.session_id,
    )

    assert state.ambient_status.status == "disabled"
    assert state.ambient_status.ambient_running is False
    assert state.ambient_status.reason == "Ambient sensing is disabled by configuration."


def test_get_roast_state_exposes_ambient_status_unavailable_when_probe_missing(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "ambient:",
                "  mode: yoctopuce",
                f"logging:\n  log_dir: {tmp_path / 'logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    _set_ambient_runtime(
        server_context,
        FakeAmbientRuntime(status="unavailable", reason="No Yocto-Meteo device found."),
    )
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)

    assert start_result.session.ambient_status.status == "unavailable"
    assert start_result.session.ambient_status.mode == "yoctopuce"
    assert start_result.session.ambient_status.reason == "No Yocto-Meteo device found."
    assert start_result.session.ambient_status.temperature_c is None


def test_get_roast_state_exposes_ambient_status_ok_with_readings(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "ambient:",
                "  mode: yoctopuce",
                f"logging:\n  log_dir: {tmp_path / 'logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    _set_ambient_runtime(
        server_context,
        FakeAmbientRuntime(
            status="ok",
            ambient_running=True,
            temperature_c=21.4,
            humidity_percent=42.0,
            pressure_hpa=1012.3,
            last_reading_monotonic_seconds=123.0,
        ),
    )
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    state = _call_tool(
        server,
        "get_roast_state",
        ctx,
        session_id=start_result.session.session_id,
    )

    assert state.ambient_status.status == "ok"
    assert state.ambient_status.ambient_running is True
    assert state.ambient_status.temperature_c == 21.4
    assert state.ambient_status.humidity_percent == 42.0
    assert state.ambient_status.pressure_hpa == 1012.3
    assert state.ambient_status.last_reading_monotonic_seconds == 123.0


def test_ambient_runtime_stops_on_terminal_session_transitions(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "ambient:",
                "  mode: yoctopuce",
                f"logging:\n  log_dir: {tmp_path / 'logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    fake_ambient = FakeAmbientRuntime(status="ok", ambient_running=True)
    _set_ambient_runtime(server_context, fake_ambient)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    assert fake_ambient.started_sessions == [start_result.session.session_id]

    _call_tool(server, "mark_beans_added", ctx)
    _call_tool(server, "drop_beans", ctx)
    assert fake_ambient.stopped_sessions == []

    _call_tool(server, "stop_cooling", ctx)

    assert fake_ambient.stopped_sessions == [start_result.session.session_id]


def test_get_roast_state_scopes_runtime_metrics_to_requested_session(tmp_path: Path) -> None:
    config_path = tmp_path / "audio.yaml"
    config_path.write_text(
        "\n".join(
            [
                "first_crack:",
                "  mode: audio",
                f"logging:\n  log_dir: {tmp_path / 'audio-logs'}",
            ]
        ),
        encoding="utf-8",
    )
    server_context = build_server_context(config_path=config_path)
    _set_first_crack_runtime(
        server_context,
        FakeFirstCrackRuntime(
            audio_running=True,
            queued_window_count=2,
            emitted_window_count=3,
            dropped_window_count=4,
            processed_window_count=5,
            mic_peak_dbfs=-6.02,
            mic_rms_dbfs=-9.03,
            max_consecutive_overflow_count=8,
            last_inference_duration_ms=125.0,
            max_inference_duration_ms=250.0,
            inference_overrun_count=3,
        ),
    )
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    first_start = _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    _call_tool(server, "mark_first_crack", ctx)
    _call_tool(server, "drop_beans", ctx)
    _call_tool(server, "start_cooling", ctx)
    _call_tool(server, "stop_cooling", ctx)
    second_start = _call_tool(server, "start_roast_session", ctx)
    first_state = _call_tool(
        server,
        "get_roast_state",
        ctx,
        session_id=first_start.session.session_id,
    )

    assert first_state.first_crack_status.status == "detected"
    assert first_state.first_crack_status.audio_running is False
    assert first_state.first_crack_status.queued_window_count == 0
    assert first_state.first_crack_status.emitted_window_count == 0
    assert first_state.first_crack_status.dropped_window_count == 0
    assert first_state.first_crack_status.processed_window_count == 0
    # The inactive session reports no live mic levels (#178).
    assert first_state.first_crack_status.mic_peak_dbfs is None
    assert first_state.first_crack_status.mic_rms_dbfs is None

    second_state = _call_tool(
        server,
        "get_roast_state",
        ctx,
        session_id=second_start.session.session_id,
    )
    assert second_state.first_crack_status.status == "pending"
    assert second_state.first_crack_status.audio_running is True
    assert second_state.first_crack_status.queued_window_count == 2
    assert second_state.first_crack_status.emitted_window_count == 3
    assert second_state.first_crack_status.dropped_window_count == 4
    assert second_state.first_crack_status.processed_window_count == 5
    # The live mic levels surface in the runtime readout (#178) so a mis-gained
    # or dead mic is visible under real conditions.
    assert second_state.first_crack_status.mic_peak_dbfs == -6.02
    assert second_state.first_crack_status.mic_rms_dbfs == -9.03
    assert second_state.first_crack_status.max_consecutive_overflow_count == 8
    assert second_state.first_crack_status.last_inference_duration_ms == 125.0
    assert second_state.first_crack_status.max_inference_duration_ms == 250.0
    assert second_state.first_crack_status.inference_overrun_count == 3

    # Runtime-bearing paths retain the additive fields; inactive/manual
    # defaults remain wire-compatible zero values.
    assert first_state.first_crack_status.max_consecutive_overflow_count == 0
    assert first_state.first_crack_status.last_inference_duration_ms == 0.0
    assert first_state.first_crack_status.max_inference_duration_ms == 0.0
    assert first_state.first_crack_status.inference_overrun_count == 0


@pytest.mark.parametrize("runtime_status", ["faulted", "unavailable"])
def test_first_crack_status_runtime_branches_preserve_instrumentation_sentinels(
    runtime_status: FirstCrackRuntimeState,
) -> None:
    """Every runtime-bearing status branch propagates non-default sentinels."""
    config = AppConfig(first_crack=FirstCrackConfig(mode="audio"))
    max_consecutive_overflow_count = 17
    last_inference_duration_ms = 123.5
    max_inference_duration_ms = 456.75
    inference_overrun_count = 8

    def runtime_for(
        session_id: str,
        *,
        status: FirstCrackRuntimeState,
    ) -> FirstCrackRuntimeSnapshot:
        return FirstCrackRuntimeSnapshot(
            status=status,
            active_session_id=session_id,
            active=True,
            max_consecutive_overflow_count=max_consecutive_overflow_count,
            last_inference_duration_ms=last_inference_duration_ms,
            max_inference_duration_ms=max_inference_duration_ms,
            inference_overrun_count=inference_overrun_count,
        )

    detected_store = RoastSessionStore()
    detected_session = detected_store.start_session()
    detected_store.record_event(detected_session, "beans_added")
    detected_store.record_event(detected_session, "first_crack_detected")
    detected = _serialize_first_crack_status(
        detected_session,
        config=config,
        first_crack_runtime=runtime_for(detected_session.id, status="detected"),
    )

    session_fault_store = RoastSessionStore()
    session_fault = session_fault_store.start_session()
    session_fault_store.record_event(session_fault, "fault", payload={"reason": "test"})
    faulted_before_fc = _serialize_first_crack_status(
        session_fault,
        config=config,
        first_crack_runtime=runtime_for(session_fault.id, status="pending"),
    )

    runtime_fault_store = RoastSessionStore()
    runtime_fault = runtime_fault_store.start_session()
    runtime_faulted = _serialize_first_crack_status(
        runtime_fault,
        config=config,
        first_crack_runtime=runtime_for(runtime_fault.id, status=runtime_status),
    )

    pending_store = RoastSessionStore()
    pending_session = pending_store.start_session()
    pending = _serialize_first_crack_status(
        pending_session,
        config=config,
        first_crack_runtime=runtime_for(pending_session.id, status="pending"),
    )

    for status in (detected, faulted_before_fc, runtime_faulted, pending):
        assert status.max_consecutive_overflow_count == max_consecutive_overflow_count
        assert status.last_inference_duration_ms == last_inference_duration_ms
        assert status.max_inference_duration_ms == max_inference_duration_ms
        assert status.inference_overrun_count == inference_overrun_count


def test_driver_command_failure_does_not_mutate_session_state(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(fail_heat=True)
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    with pytest.raises(RuntimeError, match="heat command failed"):
        _call_tool(server, "set_heat", ctx, heat_level_percent=65)

    state = _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)
    assert driver.actions == ["connect", "set_heat:65"]
    assert state.heat_level_percent == 0
    assert state.fan_level_percent == 0
    assert state.cooling_on is False
    assert state.events == ()


def test_invalid_event_phase_blocks_driver_command(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver()
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    _call_tool(server, "start_roast_session", ctx)
    with pytest.raises(SessionLifecycleError, match="roasting, development"):
        _call_tool(server, "drop_beans", ctx)
    with pytest.raises(
        SessionLifecycleError, match="Cooling can only start after beans are dropped"
    ):
        _call_tool(server, "start_cooling", ctx)
    with pytest.raises(SessionLifecycleError, match="Cooling cannot stop before beans are dropped"):
        _call_tool(server, "stop_cooling", ctx)

    assert driver.actions == ["connect"]


def test_driver_connect_failure_prevents_session_creation(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    object.__setattr__(server_context, "roaster_driver", RecordingRoasterDriver(fail_connect=True))
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    with pytest.raises(RuntimeError, match="connect failed"):
        _call_tool(server, "start_roast_session", ctx)
    with pytest.raises(ValueError, match="No roast session exists"):
        _call_tool(server, "get_roast_state", ctx)


def test_concurrent_session_start_reserves_before_driver_connect(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    connect_started = Event()
    release_connect = Event()
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(block_connect=(connect_started, release_connect))
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)
    results: list[object] = []
    errors: list[BaseException] = []

    start_thread = Thread(
        target=_record_tool_result,
        args=(results, errors, server, "start_roast_session", ctx),
    )
    start_thread.start()
    assert connect_started.wait(timeout=1.0)

    with pytest.raises(SessionLifecycleError, match="start is already in progress"):
        _call_tool(server, "start_roast_session", ctx)

    release_connect.set()
    start_thread.join(timeout=1.0)

    assert not start_thread.is_alive()
    assert errors == []
    assert len(results) == 1
    assert driver.actions == ["connect"]


def test_server_info_session_presence_is_atomic_during_mock_start_and_fresh_context(
    tmp_path: Path,
) -> None:
    """The public read-only field distinguishes mock start states and a fresh server."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    connect_started = Event()
    release_connect = Event()
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(block_connect=(connect_started, release_connect))
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)
    results: list[object] = []
    errors: list[BaseException] = []

    assert _call_tool(server, "get_server_info", ctx).session_presence == "none"

    start_thread = Thread(
        target=_record_tool_result,
        args=(results, errors, server, "start_roast_session", ctx),
    )
    start_thread.start()
    assert connect_started.wait(timeout=1.0)
    assert _call_tool(server, "get_server_info", ctx).session_presence == "starting"

    release_connect.set()
    start_thread.join(timeout=1.0)
    assert not start_thread.is_alive()
    assert errors == []
    assert len(results) == 1
    assert _call_tool(server, "get_server_info", ctx).session_presence == "active"

    server_context.session_store.stop_session()
    assert _call_tool(server, "get_server_info", ctx).session_presence == "stopped"

    fresh_context = build_server_context(config_path=config_path)
    fresh_server = create_mcp_server(config_path=config_path)
    assert (
        _call_tool(fresh_server, "get_server_info", _ctx(fresh_context)).session_presence == "none"
    )


def test_fresh_mock_server_process_reports_no_session_presence(tmp_path: Path) -> None:
    """A new mock stdio process reports no in-process session history."""
    asyncio.run(_assert_fresh_mock_server_process_presence(tmp_path))


async def _assert_fresh_mock_server_process_presence(tmp_path: Path) -> None:
    """Call the public server-info tool through a fresh mock stdio process."""
    repository_root = Path(__file__).resolve().parents[1]
    pythonpath_parts = [str(repository_root / "src")]
    existing_pythonpath = os.environ.get("PYTHONPATH")
    if existing_pythonpath:
        pythonpath_parts.append(existing_pythonpath)
    environment = {"PYTHONPATH": os.pathsep.join(pythonpath_parts)}
    for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT"):
        value = os.environ.get(key)
        if value is not None:
            environment[key] = value

    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "coffee_roaster_mcp.cli", "serve"],
        env=environment,
        cwd=tmp_path,
    )
    async with stdio_client(server_params) as (read, write), ClientSession(read, write) as session:
        await asyncio.wait_for(session.initialize(), timeout=5.0)
        server_info = await asyncio.wait_for(session.call_tool("get_server_info", {}), timeout=5.0)

    assert server_info.structuredContent is not None
    assert server_info.structuredContent["session_presence"] == "none"


def test_guarded_emergency_stop_cancels_blocked_new_session_start(tmp_path: Path) -> None:
    """Exact fault e-stop contains a blocked connect before it can create a session."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    connect_started = Event()
    release_connect = Event()
    driver.block_connect = (connect_started, release_connect)
    results: list[object] = []
    errors: list[BaseException] = []
    start_thread = Thread(
        target=_record_tool_result,
        args=(results, errors, server, "start_roast_session", ctx),
    )

    start_thread.start()
    assert connect_started.wait(timeout=1.0)

    emergency = _call_tool(
        server,
        "emergency_stop",
        ctx,
        reason="cancel blocked start",
        expected_session_id=session_id,
    )

    assert emergency.session_id == session_id
    assert start_thread.is_alive()
    assert driver.actions == [
        "connect",
        "emergency_stop:setup-fault",
        "stop_cooling",
        "connect",
        "emergency_stop:cancel blocked start",
    ]
    with pytest.raises(ValueError, match="start is in progress"):
        _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)

    release_connect.set()
    start_thread.join(timeout=1.0)

    assert not start_thread.is_alive()
    assert results == []
    assert len(errors) == 1
    assert isinstance(errors[0], SessionLifecycleError)
    latest = ctx.request_context.lifespan_context.session_store.get_latest_session()
    assert latest is not None and latest.id == session_id and latest.active is False


def test_guarded_emergency_stop_serializes_start_completion_after_connect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed connect cannot commit a new session during guarded e-stop admission."""

    class FinishRaceBarrier:
        """Signal the start thread just before its completion lock acquisition."""

        def __init__(self) -> None:
            self._lock = Lock()
            self.start_thread_id: int | None = None
            self.start_entries = 0
            self.finish_attempted = Event()

        def __enter__(self) -> FinishRaceBarrier:
            if get_ident() == self.start_thread_id:
                self.start_entries += 1
                if self.start_entries == 2:
                    self.finish_attempted.set()
            self._lock.acquire()
            return self

        def __exit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            traceback: TracebackType | None,
        ) -> None:
            self._lock.release()

    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    barrier = FinishRaceBarrier()
    server_context = ctx.request_context.lifespan_context
    object.__setattr__(server_context, "lifecycle_barrier", barrier)
    connect_started = Event()
    release_connect = Event()
    cancellation_entered = Event()
    release_cancellation = Event()
    driver.block_connect = (connect_started, release_connect)
    original_cancel = server_context.session_store.cancel_session_start_for_emergency_stop

    def pause_cancellation() -> None:
        cancellation_entered.set()
        assert release_cancellation.wait(timeout=1.0)
        original_cancel()

    monkeypatch.setattr(
        server_context.session_store,
        "cancel_session_start_for_emergency_stop",
        pause_cancellation,
    )
    start_results: list[object] = []
    start_errors: list[BaseException] = []
    emergency_results: list[object] = []
    emergency_errors: list[BaseException] = []

    def start_session() -> None:
        barrier.start_thread_id = get_ident()
        _record_tool_result(start_results, start_errors, server, "start_roast_session", ctx)

    def emergency_stop() -> None:
        try:
            emergency_results.append(
                _call_tool(
                    server,
                    "emergency_stop",
                    ctx,
                    reason="serialize finish race",
                    expected_session_id=session_id,
                )
            )
        except BaseException as exc:  # noqa: BLE001 - retain thread failure for assertion.
            emergency_errors.append(exc)

    start_thread = Thread(target=start_session)
    start_thread.start()
    assert connect_started.wait(timeout=1.0)
    emergency_thread = Thread(target=emergency_stop)
    emergency_thread.start()
    assert cancellation_entered.wait(timeout=1.0)

    release_connect.set()
    assert barrier.finish_attempted.wait(timeout=1.0)
    assert emergency_thread.is_alive()
    release_cancellation.set()
    emergency_thread.join(timeout=1.0)
    start_thread.join(timeout=1.0)

    assert not emergency_thread.is_alive() and not start_thread.is_alive()
    assert emergency_errors == [] and len(emergency_results) == 1
    assert start_results == [] and len(start_errors) == 1
    assert isinstance(start_errors[0], SessionLifecycleError)
    latest = server_context.session_store.get_latest_session()
    assert latest is not None and latest.id == session_id and latest.active is False


def test_stale_heat_command_fails_closed_after_emergency_stop(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    command_started = Event()
    release_command = Event()
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(block_heat=(command_started, release_command))
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)
    errors: list[BaseException] = []

    _call_tool(server, "start_roast_session", ctx)
    heat_thread = Thread(
        target=_record_tool_error,
        args=(errors, server, "set_heat", ctx),
        kwargs={"heat_level_percent": 65},
    )
    heat_thread.start()
    assert command_started.wait(timeout=1.0)

    emergency = _call_tool(server, "emergency_stop", ctx, reason="unit-test")
    release_command.set()
    heat_thread.join(timeout=1.0)

    assert not heat_thread.is_alive()
    assert isinstance(errors[0], SessionLifecycleError)
    assert emergency.event.kind == "fault"
    assert driver.heat_level_percent == 0
    assert driver.fan_level_percent == 100
    assert driver.cooling_on is True
    assert driver.actions == [
        "connect",
        "set_heat:65",
        "emergency_stop:unit-test",
        "emergency_stop:stale driver command after session state changed",
    ]


def test_pending_post_fault_cooling_blocks_newer_active_session(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    command_started = Event()
    release_command = Event()
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(block_heat=(command_started, release_command))
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)
    errors: list[BaseException] = []

    first_start = _call_tool(server, "start_roast_session", ctx)
    heat_thread = Thread(
        target=_record_tool_error,
        args=(errors, server, "set_heat", ctx),
        kwargs={"heat_level_percent": 65},
    )
    heat_thread.start()
    assert command_started.wait(timeout=1.0)

    _call_tool(server, "emergency_stop", ctx, reason="unit-test")
    with pytest.raises(SessionLifecycleError, match="post-fault cooling recovery"):
        _call_tool(server, "start_roast_session", ctx)
    release_command.set()
    heat_thread.join(timeout=1.0)

    assert not heat_thread.is_alive()
    assert isinstance(errors[0], SessionLifecycleError)
    state = _call_tool(
        server,
        "get_roast_state",
        ctx,
        session_id=first_start.session.session_id,
    )
    assert state.active is False
    assert state.phase == "fault"
    assert state.cooling_on is True
    assert driver.actions == [
        "connect",
        "set_heat:65",
        "emergency_stop:unit-test",
        "emergency_stop:stale driver command after session state changed",
    ]


def test_blocked_drop_command_does_not_block_emergency_stop(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    command_started = Event()
    release_command = Event()
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(block_drop=(command_started, release_command))
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)
    errors: list[BaseException] = []

    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    drop_thread = Thread(
        target=_record_tool_error,
        args=(errors, server, "drop_beans", ctx),
    )
    drop_thread.start()
    assert command_started.wait(timeout=1.0)

    emergency = _call_tool(server, "emergency_stop", ctx, reason="unit-test")
    release_command.set()
    drop_thread.join(timeout=1.0)

    assert not drop_thread.is_alive()
    assert isinstance(errors[0], SessionLifecycleError)
    assert emergency.event.kind == "fault"
    assert driver.actions == [
        "connect",
        "drop_beans",
        "emergency_stop:unit-test",
        "emergency_stop:stale driver command after session state changed",
    ]


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    (
        ("set_heat", {"heat_level_percent": 0}),
        ("set_heat", {"heat_level_percent": 65}),
        ("set_fan", {"fan_level_percent": 0}),
        ("set_fan", {"fan_level_percent": 45}),
    ),
)
@pytest.mark.parametrize(
    ("fence_state", "refusal"),
    (
        ("pending", "Another driver command is already in progress."),
        ("unknown", "A normal bean-drop operation is unresolved."),
    ),
)
def test_mcp_ordinary_controls_do_not_dispatch_during_exact_unresolved_normal_drop(
    tmp_path: Path,
    tool_name: str,
    arguments: dict[str, int],
    fence_state: str,
    refusal: str,
) -> None:
    """Ordinary controls retain normal-Drop and pending-token fences before dispatch."""
    context = _cold_finalisation_context(tmp_path)
    driver = RecordingRoasterDriver()
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    ctx = _ctx(context)

    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    session.timing_evidence_sequence = 1
    admission = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert admission.reservation is not None
    if fence_state == "unknown":
        assert (
            context.session_store.retain_normal_drop_unknown(
                session, reservation=admission.reservation
            ).outcome
            == "unknown"
        )

    with pytest.raises(SessionLifecycleError, match=refusal):
        _call_tool(server, tool_name, ctx, **arguments)

    assert driver.actions == ["connect"]


def test_mcp_control_succeeds_after_exact_normal_drop_cancellation_and_in_new_session(
    tmp_path: Path,
) -> None:
    """A proved cancellation clears only its exact fence and leaves later sessions unaffected."""
    context = _cold_finalisation_context(tmp_path)
    driver = RecordingRoasterDriver()
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    ctx = _ctx(context)

    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    session.timing_evidence_sequence = 1
    admission = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert admission.reservation is not None
    proof = session_module.NormalDropNonDispatchProof(
        reservation=admission.reservation,
        zero_actuation=True,
    )
    assert (
        context.session_store.settle_normal_drop_cancelled(
            session, reservation=admission.reservation, proof=proof
        ).outcome
        == "cancelled"
    )

    _call_tool(server, "set_heat", ctx, heat_level_percent=0)
    context.session_store.stop_session()
    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "set_fan", ctx, fan_level_percent=0)

    assert driver.actions == ["connect", "set_heat:0", "connect", "set_fan:0"]


def test_mcp_start_cooling_after_partial_normal_drop_append_is_not_indefinitely_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A finished torn Drop turn permits the separately persisted cooling audit."""
    context = _cold_finalisation_context(tmp_path)
    driver = RecordingRoasterDriver()
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    ctx = _ctx(context)

    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    session.timing_evidence_sequence = 1
    assert session.log_writer is not None
    log_path = session.log_writer.log_dir / "roast.jsonl"
    log_path.write_bytes(log_path.read_bytes() + b'{"synthetic":0}\n' * 131072)

    original_read_text = Path.read_text

    def fail_whole_log_read(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("append recovery must not read the whole roast log")

    monkeypatch.setattr(Path, "read_text", fail_whole_log_read)
    original_append = session_module._append_event_log_row  # pyright: ignore[reportPrivateUsage]
    cooling_append_failed = False

    def fail_exact_drop_cooling_append(current: RoastSession, event: RoastEvent) -> None:
        nonlocal cooling_append_failed
        if event.kind == "cooling_started" and not cooling_append_failed:
            cooling_append_failed = True
            raise OSError("exact Drop cooling row unavailable")
        original_append(current, event)

    monkeypatch.setattr(session_module, "_append_event_log_row", fail_exact_drop_cooling_append)
    admission = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert admission.reservation is not None
    driver_state = driver.drop_beans()
    settlement = context.session_store.complete_normal_drop_success(
        session,
        reservation=admission.reservation,
        heat_level_percent=driver_state.heat_level_percent,
        fan_level_percent=driver_state.fan_level_percent,
        cooling_on=driver_state.cooling_on,
    )

    assert settlement.outcome == "unknown"
    assert not context.session_store.normal_drop_persistence_is_torn(session)
    assert session.phase == "dropped"
    monkeypatch.setattr(Path, "read_text", original_read_text)
    assert _call_tool(server, "export_roast_log", ctx, session_id=session.id).ready is True
    telemetry = context.session_store.record_active_telemetry_sample(
        session_id=session.id,
        bean_temp_c=None,
        env_temp_c=None,
        heat_level_percent=0,
        fan_level_percent=100,
        cooling_on=True,
    )
    cooling = _call_tool(server, "start_cooling", ctx)

    assert telemetry is not None
    assert cooling.event.kind == "cooling_started"
    assert cooling.phase == "cooling"
    assert driver.actions == ["connect", "drop_beans", "start_cooling"]


def test_mcp_fixed_zero_and_emergency_remain_eligible_after_unknown_normal_drop(
    tmp_path: Path,
) -> None:
    """The ordinary-control fence does not replace dedicated containment or emergency paths."""
    context = _cold_finalisation_context(tmp_path)
    driver = _CountingFixedZeroDriver()
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    ctx = _ctx(context)

    started = _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    session.timing_evidence_sequence = 1
    admission = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert admission.reservation is not None
    assert (
        context.session_store.retain_normal_drop_unknown(
            session, reservation=admission.reservation
        ).outcome
        == "unknown"
    )

    containment = _call_tool(
        server,
        "contain_heat_fixed_zero",
        ctx,
        expected_session_id=started.session.session_id,
        containment_protocol="fixed_zero/v1",
    )
    emergency = _call_tool(server, "emergency_stop", ctx, reason="unit-test")

    assert containment.outcome == "command_state_returned"
    assert driver.fixed_zero_calls == 1
    assert emergency.event.kind == "fault"
    assert driver.emergency_stop_calls == 1


def test_exact_drop_writer_reservation_rejects_direct_fault_without_file_mutation(
    tmp_path: Path,
) -> None:
    """A competing direct fault cannot append while an exact Drop owns the log."""
    context = _cold_finalisation_context(tmp_path)
    server = create_mcp_server()
    ctx = _ctx(context)
    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    session.timing_evidence_sequence = 1
    admission = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert admission.reservation is not None
    assert session.log_writer is not None
    log_path = session.log_writer.log_dir / "roast.jsonl"
    before = log_path.read_bytes()

    with pytest.raises(SessionLifecycleError, match="normal bean-drop operation is unresolved"):
        context.session_store.record_event(session, "fault", payload={"reason": "test"})

    assert log_path.read_bytes() == before
    assert session.faulted_at_utc is None


@pytest.mark.parametrize(
    ("paused_kind", "fail_paused_cooling"),
    (("beans_dropped", False), ("cooling_started", False), ("cooling_started", True)),
)
def test_mock_emergency_reaches_driver_while_exact_drop_endpoint_append_is_paused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    paused_kind: str,
    fail_paused_cooling: bool,
) -> None:
    """A stalled P2 endpoint cannot delay the actual MCP emergency dispatch."""
    context = _cold_finalisation_context(tmp_path)
    reached_driver = Event()
    second_reached_driver = Event()

    driver = MockRoasterDriver()
    original_emergency_stop = driver.emergency_stop

    def record_emergency_stop(*, reason: str) -> EmergencyStopResult:
        """Expose exact mock dispatch without treating a subclass as evidence."""
        if reason == "second-paused-exact-drop":
            second_reached_driver.set()
        else:
            reached_driver.set()
        return original_emergency_stop(reason=reason)

    monkeypatch.setattr(driver, "emergency_stop", record_emergency_stop)
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    ctx = _ctx(context)
    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    session.timing_evidence_sequence = 1
    append_entered = Event()
    release_append = Event()
    first_fault_append_entered = Event()
    release_first_fault_append = Event()
    fault_prepared = Event()
    append_name = "_append_event_log_row"
    original_append = getattr(session_module, append_name)
    original_prepare_fault = context.session_store.prepare_mock_drop_emergency_stop

    def record_prepared_fault(
        session_to_prepare: RoastSession,
        *,
        reason: str,
        safety_payload: Mapping[str, EventPayloadValue],
        allow_stopped_latest: bool,
    ) -> tuple[RoastEvent, MockDropPersistenceTicket]:
        prepared = original_prepare_fault(
            session_to_prepare,
            reason=reason,
            safety_payload=safety_payload,
            allow_stopped_latest=allow_stopped_latest,
        )
        fault_prepared.set()
        return prepared

    def pause_endpoint(current: RoastSession, event: RoastEvent) -> None:
        if event.kind == paused_kind and not append_entered.is_set():
            append_entered.set()
            assert release_append.wait(timeout=1.0)
            if fail_paused_cooling:
                raise OSError("paused exact Drop cooling row unavailable")
        if event.kind == "fault" and not first_fault_append_entered.is_set():
            first_fault_append_entered.set()
            assert release_first_fault_append.wait(timeout=1.0)
        original_append(current, event)

    monkeypatch.setattr(session_module, append_name, pause_endpoint)
    monkeypatch.setattr(
        context.session_store,
        "prepare_mock_drop_emergency_stop",
        record_prepared_fault,
    )
    admission = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert admission.reservation is not None
    release_snapshots: list[RoastSession] = []
    if fail_paused_cooling:
        drop_ticket = context.session_store._normal_drop_persistence_drop_ticket  # pyright: ignore[reportPrivateUsage]
        assert drop_ticket is not None
        original_completion = drop_ticket.completion

        class DropTurnReleaseWitness:
            """Capture the settlement projection immediately before turn release."""

            def wait(self, timeout: float | None = None) -> bool:
                """Delegate predecessor ordering to the original completion event."""
                return original_completion.wait(timeout)

            def set(self) -> None:
                """Snapshot the settled Drop before its queued successor can run."""
                release_snapshots.append(context.session_store.get_session_snapshot())
                original_completion.set()

        object.__setattr__(drop_ticket, "completion", DropTurnReleaseWitness())
    driver_state = driver.drop_beans()
    drop_results: list[NormalDropSettlement] = []
    drop_errors: list[BaseException] = []

    def call_drop() -> None:
        """Settle the explicitly admitted exact mock Drop store entry."""
        try:
            drop_results.append(
                context.session_store.complete_normal_drop_success(
                    session,
                    reservation=admission.reservation,
                    heat_level_percent=driver_state.heat_level_percent,
                    fan_level_percent=driver_state.fan_level_percent,
                    cooling_on=driver_state.cooling_on,
                )
            )
        except BaseException as exc:  # noqa: BLE001 - test captures the route result.
            drop_errors.append(exc)

    drop_thread = Thread(
        target=call_drop,
    )
    emergency_results: list[object] = []
    emergency_errors: list[BaseException] = []

    def call_emergency() -> None:
        """Keep the thread's tool exception available for the assertion."""
        try:
            emergency_results.append(
                _call_tool(server, "emergency_stop", ctx, reason="paused-exact-drop")
            )
        except BaseException as exc:  # noqa: BLE001 - test captures the route result.
            emergency_errors.append(exc)

    emergency_thread = Thread(target=call_emergency)
    second_emergency_results: list[object] = []
    second_emergency_errors: list[BaseException] = []

    def call_second_emergency() -> None:
        """Run a separately admitted guarded emergency during the first save."""
        try:
            second_emergency_results.append(
                _call_tool(
                    server,
                    "emergency_stop",
                    ctx,
                    reason="second-paused-exact-drop",
                    expected_session_id=session.id,
                )
            )
        except BaseException as exc:  # noqa: BLE001 - test captures the route result.
            second_emergency_errors.append(exc)

    second_emergency_thread = Thread(target=call_second_emergency)

    drop_thread.start()
    assert append_entered.wait(timeout=1.0)
    with pytest.raises(SessionLifecycleError, match="normal bean-drop operation is unresolved"):
        _call_tool(server, "mark_first_crack", ctx)
    exported_while_paused = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    paused_summary = json.loads(Path(exported_while_paused.summary_path).read_text())
    assert paused_summary["beans_dropped_at_utc"] is None
    assert paused_summary["cooling_started_at_utc"] is None
    emergency_thread.start()
    assert reached_driver.wait(timeout=1.0)
    assert fault_prepared.wait(timeout=1.0)
    assert emergency_thread.is_alive()
    context.session_store.assert_guarded_fault_recovery_admission(session)
    pending_fault_export = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    assert pending_fault_export.ready is False
    assert "persistence is incomplete" in pending_fault_export.note
    if not fail_paused_cooling:
        second_emergency_thread.start()
        assert second_reached_driver.wait(timeout=1.0)
        assert emergency_thread.is_alive()
    release_append.set()
    if not fail_paused_cooling:
        assert first_fault_append_entered.wait(timeout=1.0)
        release_first_fault_append.set()
    drop_thread.join(timeout=1.0)
    emergency_thread.join(timeout=1.0)
    if not fail_paused_cooling:
        second_emergency_thread.join(timeout=1.0)

    assert not drop_thread.is_alive() and not emergency_thread.is_alive()
    assert not second_emergency_thread.is_alive()
    assert drop_errors == [] and len(drop_results) == 1
    assert drop_results[0].outcome == "unknown"
    snapshot = context.session_store.get_session_snapshot()
    assert snapshot.phase == "fault" and snapshot.faulted_at_utc is not None
    assert snapshot.active is False
    assert (snapshot.heat_level_percent, snapshot.fan_level_percent, snapshot.cooling_on) == (
        0,
        100,
        True,
    )
    assert snapshot.beans_dropped_at_utc is not None
    assert snapshot.beans_dropped_monotonic_seconds is not None
    drop_events = [event for event in snapshot.event_timeline if event.kind == "beans_dropped"]
    assert len(drop_events) == 1
    assert drop_events[0].payload == {
        "heat_level_percent": 0,
        "fan_level_percent": 100,
        "cooling_on": True,
    }
    assert drop_events[0].recorded_at_utc == snapshot.beans_dropped_at_utc
    if fail_paused_cooling:
        assert len(release_snapshots) == 1
        released = release_snapshots[0]
        assert released.phase == "fault" and released.faulted_at_utc is not None
        assert released.active is False
        assert (released.heat_level_percent, released.fan_level_percent, released.cooling_on) == (
            0,
            100,
            True,
        )
        assert [event.kind for event in released.event_timeline][-1:] == ["beans_dropped"]
        assert released.beans_dropped_at_utc == drop_events[0].recorded_at_utc
        assert released.beans_dropped_monotonic_seconds == drop_events[0].monotonic_seconds
    assert snapshot.log_writer is not None
    rows = [
        json.loads(line)
        for line in (snapshot.log_writer.log_dir / "roast.jsonl").read_text().splitlines()
    ]
    reasons = [row["payload"].get("reason") for row in rows if row.get("kind") == "fault"]
    endpoint_kinds = ["beans_dropped"]
    if paused_kind == "cooling_started" and not fail_paused_cooling:
        endpoint_kinds.append("cooling_started")
    expected_kinds = [*endpoint_kinds]
    if not fail_paused_cooling:
        assert emergency_errors == [] and len(emergency_results) == 1
        assert second_emergency_errors == [] and len(second_emergency_results) == 1
        assert reasons == ["paused-exact-drop", "second-paused-exact-drop"]
        expected_kinds.extend(("fault", "fault"))
        fault_events = [event for event in snapshot.event_timeline if event.kind == "fault"]
        assert fault_events[0].recorded_at_utc == snapshot.faulted_at_utc
    else:
        assert len(emergency_errors) == 1
        assert second_emergency_errors == []
        assert all(
            isinstance(error, SessionLifecycleError) and "fault recording failed" in str(error)
            for error in emergency_errors
        )
        assert reasons == []
        assert snapshot.cooling_started_at_utc is None
        assert snapshot.cooling_started_monotonic_seconds is None
    assert [row["kind"] for row in rows if row["type"] == "event"][-len(expected_kinds) :] == (
        expected_kinds
    )
    assert [event.kind for event in snapshot.event_timeline][-len(expected_kinds) :] == (
        expected_kinds
    )


def test_torn_deferred_mock_fault_append_fences_log_and_rejects_later_fault_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deferred fault's partial bytes fail closed without replaying either fault."""
    context = _cold_finalisation_context(tmp_path)
    driver = MockRoasterDriver()
    first_fault_dispatched = Event()
    emergency_reasons: list[str] = []
    drop_calls = 0
    original_drop_beans = driver.drop_beans
    original_emergency_stop = driver.emergency_stop

    def record_drop_beans() -> RoasterState:
        nonlocal drop_calls
        drop_calls += 1
        return original_drop_beans()

    def record_first_fault_dispatch(*, reason: str) -> EmergencyStopResult:
        emergency_reasons.append(reason)
        if reason == "first-torn-fault":
            first_fault_dispatched.set()
        return original_emergency_stop(reason=reason)

    monkeypatch.setattr(driver, "drop_beans", record_drop_beans)
    monkeypatch.setattr(driver, "emergency_stop", record_first_fault_dispatch)
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    ctx = _ctx(context)
    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    session.timing_evidence_sequence = 1
    endpoint_entered = Event()
    release_endpoint = Event()
    original_append = session_module._append_event_log_row  # pyright: ignore[reportPrivateUsage]
    fault_append_count = 0

    def pause_endpoint_then_tear_fault(current: RoastSession, event: RoastEvent) -> None:
        nonlocal fault_append_count
        if event.kind == "beans_dropped":
            endpoint_entered.set()
            assert release_endpoint.wait(timeout=1.0)
        if event.kind == "fault":
            fault_append_count += 1
            assert current.log_writer is not None
            with (current.log_writer.log_dir / "roast.jsonl").open("ab") as log:
                log.write(b'{"partial_fault":')
                log.flush()
            raise OSError("torn deferred mock fault row")
        original_append(current, event)

    monkeypatch.setattr(session_module, "_append_event_log_row", pause_endpoint_then_tear_fault)
    admission = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert admission.reservation is not None
    driver_state = driver.drop_beans()
    drop_results: list[NormalDropSettlement] = []

    def settle_drop() -> None:
        drop_results.append(
            context.session_store.complete_normal_drop_success(
                session,
                reservation=admission.reservation,
                heat_level_percent=driver_state.heat_level_percent,
                fan_level_percent=driver_state.fan_level_percent,
                cooling_on=driver_state.cooling_on,
            )
        )

    drop_thread = Thread(target=settle_drop)
    first_fault_errors: list[BaseException] = []
    second_fault_errors: list[BaseException] = []
    drop_thread.start()
    assert endpoint_entered.wait(timeout=1.0)
    first_fault_thread = Thread(
        target=_record_tool_error,
        args=(first_fault_errors, server, "emergency_stop", ctx),
        kwargs={"reason": "first-torn-fault"},
    )
    second_fault_thread = Thread(
        target=_record_tool_error,
        args=(second_fault_errors, server, "emergency_stop", ctx),
        kwargs={"reason": "second-torn-fault", "expected_session_id": session.id},
    )
    first_fault_thread.start()
    assert first_fault_dispatched.wait(timeout=1.0)
    second_fault_thread.start()
    release_endpoint.set()
    drop_thread.join(timeout=1.0)
    first_fault_thread.join(timeout=1.0)
    second_fault_thread.join(timeout=1.0)

    assert not drop_thread.is_alive()
    assert not first_fault_thread.is_alive() and not second_fault_thread.is_alive()
    assert drop_results[0].outcome == "unknown"
    assert len(first_fault_errors) == len(second_fault_errors) == 1
    assert all(
        isinstance(error, SessionLifecycleError) and "fault recording failed" in str(error)
        for error in [*first_fault_errors, *second_fault_errors]
    )
    assert drop_calls == 1
    assert emergency_reasons == ["first-torn-fault", "second-torn-fault"]
    assert session.log_writer is not None
    log_path = session.log_writer.log_dir / "roast.jsonl"
    torn_bytes = log_path.read_bytes()
    assert torn_bytes.endswith(b'{"partial_fault":')
    assert fault_append_count == 1
    assert context.session_store.normal_drop_persistence_is_torn(session)
    exported = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    assert exported.ready is False
    assert "recording is unavailable" in exported.note
    assert log_path.read_bytes() == torn_bytes


@pytest.mark.parametrize("tear_log", [False, True])
def test_sampler_deferred_mock_fault_row_fails_closed_without_escape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tear_log: bool,
) -> None:
    """The sampler absorbs its own deferred fault-row storage failure."""
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "roaster_driver", MockRoasterDriver())
    server = create_mcp_server()
    ctx = _ctx(context)
    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    session.timing_evidence_sequence = 1
    endpoint_entered = Event()
    release_endpoint = Event()
    original_append = session_module._append_event_log_row  # pyright: ignore[reportPrivateUsage]
    fault_append_count = 0
    prepared_fault_count = 0
    fault_prepared = Event()

    def pause_drop_then_fail_fault(current: RoastSession, event: RoastEvent) -> None:
        nonlocal fault_append_count
        if event.kind == "beans_dropped":
            endpoint_entered.set()
            assert release_endpoint.wait(timeout=1.0)
        if event.kind == "fault":
            fault_append_count += 1
            if tear_log:
                assert current.log_writer is not None
                with (current.log_writer.log_dir / "roast.jsonl").open("ab") as log:
                    log.write(b'{"partial_fault":')
                    log.flush()
            raise OSError("sampler fault row unavailable")
        original_append(current, event)

    monkeypatch.setattr(session_module, "_append_event_log_row", pause_drop_then_fail_fault)

    def fail_telemetry_sample(**_kwargs: object) -> RoastSession:
        raise RuntimeError("synthetic sampler failure")

    monkeypatch.setattr(
        context.session_store,
        "record_active_telemetry_sample",
        fail_telemetry_sample,
    )
    original_prepare_fault = context.session_store.prepare_mock_drop_emergency_stop

    def count_prepared_fault(
        session_to_prepare: RoastSession,
        *,
        reason: str,
        safety_payload: Mapping[str, EventPayloadValue],
        allow_stopped_latest: bool,
    ) -> tuple[RoastEvent, MockDropPersistenceTicket]:
        nonlocal prepared_fault_count
        prepared_fault_count += 1
        prepared = original_prepare_fault(
            session_to_prepare,
            reason=reason,
            safety_payload=safety_payload,
            allow_stopped_latest=allow_stopped_latest,
        )
        fault_prepared.set()
        return prepared

    monkeypatch.setattr(
        context.session_store,
        "prepare_mock_drop_emergency_stop",
        count_prepared_fault,
    )
    admission = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert admission.reservation is not None
    driver_state = context.roaster_driver.drop_beans()
    settlements: list[NormalDropSettlement] = []

    def settle_drop() -> None:
        settlements.append(
            context.session_store.complete_normal_drop_success(
                session,
                reservation=admission.reservation,
                heat_level_percent=driver_state.heat_level_percent,
                fan_level_percent=driver_state.fan_level_percent,
                cooling_on=driver_state.cooling_on,
            )
        )

    drop_thread = Thread(target=settle_drop)
    drop_thread.start()
    assert endpoint_entered.wait(timeout=1.0)
    assert context.session_store.has_pending_normal_drop_persistence(session)
    assert type(context.roaster_driver) is MockRoasterDriver
    assert context.config.roaster.driver == "mock"

    sampler_results: list[bool] = []
    sampler_thread = Thread(
        target=lambda: sampler_results.append(
            _sample_active_session_telemetry(context, session_id=session.id)
        )
    )
    sampler_thread.start()
    assert fault_prepared.wait(timeout=1.0)
    release_endpoint.set()
    drop_thread.join(timeout=1.0)
    sampler_thread.join(timeout=1.0)

    assert not drop_thread.is_alive() and not sampler_thread.is_alive()
    assert sampler_results == [False]
    assert settlements[0].outcome == "unknown"
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.phase == "fault"
    assert prepared_fault_count == 1
    assert fault_append_count == 1
    assert snapshot.mock_log_torn is tear_log
    assert snapshot.unpersisted_mock_drop_fault_count == 1
    assert session.id in context.session_store._fault_recovery_admission_blocks  # pyright: ignore[reportPrivateUsage]
    if not tear_log:
        assert not context.session_store.has_pending_normal_drop_persistence(session)
    assert all(event.kind != "fault" for event in snapshot.event_timeline)
    exported = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    assert exported.ready is False
    assert "recording is unavailable" in exported.note


def test_sampler_subclassed_mock_does_not_admit_deferred_drop_fault_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mock subclass remains outside the exact-type deferred-write admission."""

    class SubclassedMockDriver(MockRoasterDriver):
        pass

    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "roaster_driver", SubclassedMockDriver())
    server = create_mcp_server()
    ctx = _ctx(context)
    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    session.timing_evidence_sequence = 1
    endpoint_entered = Event()
    release_endpoint = Event()
    original_append = session_module._append_event_log_row  # pyright: ignore[reportPrivateUsage]

    def pause_drop_row(current: RoastSession, event: RoastEvent) -> None:
        if event.kind == "beans_dropped":
            endpoint_entered.set()
            assert release_endpoint.wait(timeout=1.0)
        original_append(current, event)

    def fail_telemetry_sample(**_kwargs: object) -> RoastSession:
        raise RuntimeError("synthetic sampler failure")

    def forbid_deferred_admission(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("a mock subclass must not receive the deferred admission")

    monkeypatch.setattr(session_module, "_append_event_log_row", pause_drop_row)
    monkeypatch.setattr(
        context.session_store,
        "record_active_telemetry_sample",
        fail_telemetry_sample,
    )
    monkeypatch.setattr(
        context.session_store,
        "prepare_mock_drop_emergency_stop",
        forbid_deferred_admission,
    )
    admission = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert admission.reservation is not None
    driver_state = context.roaster_driver.drop_beans()
    settlements: list[NormalDropSettlement] = []

    def settle_drop() -> None:
        settlements.append(
            context.session_store.complete_normal_drop_success(
                session,
                reservation=admission.reservation,
                heat_level_percent=driver_state.heat_level_percent,
                fan_level_percent=driver_state.fan_level_percent,
                cooling_on=driver_state.cooling_on,
            )
        )

    drop_thread = Thread(target=settle_drop)
    drop_thread.start()
    assert endpoint_entered.wait(timeout=1.0)
    assert context.session_store.has_pending_normal_drop_persistence(session)
    assert _sample_active_session_telemetry(context, session_id=session.id) is False
    release_endpoint.set()
    drop_thread.join(timeout=1.0)

    assert not drop_thread.is_alive()
    assert settlements[0].outcome == "unknown"


def test_exact_mock_drop_first_row_failure_has_no_recorded_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit exact settlement never reports or exports an unwritten Drop row."""
    context = _cold_finalisation_context(tmp_path)
    server = create_mcp_server()
    ctx = _ctx(context)
    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    session.timing_evidence_sequence = 1

    def fail_drop_row(_session: RoastSession, event: RoastEvent) -> None:
        if event.kind == "beans_dropped":
            raise OSError("torn first Drop row")

    monkeypatch.setattr(session_module, "_append_event_log_row", fail_drop_row)

    admission = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert admission.reservation is not None
    driver_state = context.roaster_driver.drop_beans()
    settlement = context.session_store.complete_normal_drop_success(
        session,
        reservation=admission.reservation,
        heat_level_percent=driver_state.heat_level_percent,
        fan_level_percent=driver_state.fan_level_percent,
        cooling_on=driver_state.cooling_on,
    )
    assert settlement.outcome == "unknown"

    snapshot = context.session_store.get_session_snapshot()
    assert snapshot.beans_dropped_at_utc is None
    assert all(event.kind != "beans_dropped" for event in snapshot.event_timeline)
    assert snapshot.log_writer is not None
    rows = [
        json.loads(line)
        for line in (snapshot.log_writer.log_dir / "roast.jsonl").read_text().splitlines()
    ]
    assert all(row.get("kind") != "beans_dropped" for row in rows)
    exported = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    summary = json.loads(Path(exported.summary_path).read_text())
    assert summary["beans_dropped_at_utc"] is None
    assert summary["cooling_started_at_utc"] is None
    repeated = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert repeated.outcome == "ambiguous"


def test_torn_exact_drop_cooling_row_preserves_known_cooling_without_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partial P2 endpoint remains unknown and cannot be glued to later evidence."""
    context = _cold_finalisation_context(tmp_path)
    driver = MockRoasterDriver()
    start_cooling_calls = 0
    emergency_stop_calls = 0
    original_start_cooling = driver.start_cooling
    original_emergency_stop = driver.emergency_stop

    def record_start_cooling() -> RoasterState:
        nonlocal start_cooling_calls
        start_cooling_calls += 1
        return original_start_cooling()

    def record_emergency_stop(*, reason: str) -> EmergencyStopResult:
        nonlocal emergency_stop_calls
        emergency_stop_calls += 1
        return original_emergency_stop(reason=reason)

    monkeypatch.setattr(driver, "start_cooling", record_start_cooling)
    monkeypatch.setattr(driver, "emergency_stop", record_emergency_stop)
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    ctx = _ctx(context)
    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    session.timing_evidence_sequence = 1
    original_append = session_module._append_event_log_row  # pyright: ignore[reportPrivateUsage]

    def tear_only_cooling_endpoint(current: RoastSession, event: RoastEvent) -> None:
        if event.kind != "cooling_started":
            original_append(current, event)
            return
        assert current.log_writer is not None
        with (current.log_writer.log_dir / "roast.jsonl").open("a", encoding="utf-8") as log:
            log.write('{"partial":')
            log.flush()
        raise OSError("torn exact Drop cooling row")

    monkeypatch.setattr(session_module, "_append_event_log_row", tear_only_cooling_endpoint)
    admission = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert admission.reservation is not None
    driver_state = driver.drop_beans()
    settlement = context.session_store.complete_normal_drop_success(
        session,
        reservation=admission.reservation,
        heat_level_percent=driver_state.heat_level_percent,
        fan_level_percent=driver_state.fan_level_percent,
        cooling_on=driver_state.cooling_on,
    )

    assert settlement.outcome == "unknown"
    assert context.session_store.normal_drop_persistence_is_torn(session)
    assert session.log_writer is not None
    log_path = session.log_writer.log_dir / "roast.jsonl"
    torn_bytes = log_path.read_bytes()
    assert torn_bytes.endswith(b'{"partial":')
    assert session.phase == "dropped"
    assert session.beans_dropped_at_utc is not None
    assert session.cooling_started_at_utc is None

    repeated = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert repeated.outcome == "ambiguous"
    assert repeated.existing_event is not None
    assert repeated.existing_event.kind == "beans_dropped"

    exported = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    assert exported.ready is False
    assert "recording is unavailable" in exported.note
    assert not Path(exported.summary_path).exists()

    with pytest.raises(SessionLifecycleError, match="recording is unavailable"):
        _call_tool(server, "start_cooling", ctx)
    assert start_cooling_calls == 1
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.cooling_on is True
    assert snapshot.cooling_started_at_utc is None
    assert [event.kind for event in snapshot.event_timeline].count("cooling_started") == 0

    with pytest.raises(SessionLifecycleError, match="recording is unavailable"):
        _call_tool(server, "start_cooling", ctx)
    assert start_cooling_calls == 1

    fixed_zero = _call_tool(
        server,
        "contain_heat_fixed_zero",
        ctx,
        expected_session_id=session.id,
        containment_protocol="fixed_zero/v1",
    )
    assert fixed_zero.outcome == "command_state_returned"

    with pytest.raises(SessionLifecycleError, match="uncertain tail"):
        _call_tool(server, "set_fan", ctx, fan_level_percent=0)

    with pytest.raises(SessionLifecycleError, match="fault recording failed"):
        _call_tool(server, "emergency_stop", ctx, reason="torn-drop-log")
    assert emergency_stop_calls == 1
    assert log_path.read_bytes() == torn_bytes
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.phase == "fault"
    assert snapshot.faulted_at_utc is not None


def test_ordinary_torn_start_cooling_rejects_disconnected_projection(tmp_path: Path) -> None:
    """A disconnected ordinary P2 result is contained without a cooling claim."""
    context = _cold_finalisation_context(tmp_path)
    server = create_mcp_server()
    ctx = _ctx(context)
    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    context.session_store.record_event(session, "beans_dropped")
    session.mock_log_torn = True
    context.session_store._normal_drop_persistence_torn = True  # pyright: ignore[reportPrivateUsage]
    driver = context.roaster_driver
    assert isinstance(driver, MockRoasterDriver)
    driver.disconnect()
    emergency_stop_calls = 0
    original_emergency_stop = driver.emergency_stop

    def count_emergency_stop(*, reason: str):
        nonlocal emergency_stop_calls
        emergency_stop_calls += 1
        return original_emergency_stop(reason=reason)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(driver, "emergency_stop", count_emergency_stop)
    try:
        with pytest.raises(SessionLifecycleError, match="Cooling could not be confirmed"):
            _call_tool(server, "start_cooling", ctx)

        snapshot = context.session_store.get_session_snapshot(session_id=session.id)
        assert snapshot.cooling_started_at_utc is None
        assert snapshot.cooling_on is False
        assert snapshot.torn_start_cooling_attempted is False
        assert snapshot.unconfirmed_torn_start_cooling_attempted is True
        assert snapshot.pending_driver_command_kind is None
        assert emergency_stop_calls == 1

        with pytest.raises(SessionLifecycleError, match="Cooling could not be confirmed"):
            _call_tool(server, "start_cooling", ctx)
        assert emergency_stop_calls == 1
    finally:
        monkeypatch.undo()


def test_ordinary_start_cooling_clears_reservation_after_invalid_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An invalid dispatched cooling reply cannot retain a command or cooling success."""
    context = _cold_finalisation_context(tmp_path)
    server = create_mcp_server()
    ctx = _ctx(context)
    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    context.session_store.record_event(session, "beans_dropped")
    driver = context.roaster_driver
    assert isinstance(driver, MockRoasterDriver)
    malformed_reply = driver.read_state()
    object.__setattr__(malformed_reply, "fan_level_percent", 101)
    object.__setattr__(malformed_reply, "cooling_on", True)
    start_cooling_calls = 0

    def return_malformed_reply() -> RoasterState:
        nonlocal start_cooling_calls
        start_cooling_calls += 1
        return malformed_reply

    monkeypatch.setattr(driver, "start_cooling", return_malformed_reply)

    with pytest.raises(ValueError, match=r"^fan_level_percent must be between 0 and 100\.$"):
        _call_tool(server, "start_cooling", ctx)

    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert start_cooling_calls == 1
    assert snapshot.pending_driver_command_token is None
    assert snapshot.pending_driver_command_kind is None
    assert snapshot.cooling_started_at_utc is None
    assert snapshot.cooling_on is False
    assert all(event.kind != "cooling_started" for event in snapshot.event_timeline)


class _QueuedWindowAudioPipeline:
    """Fake audio pipeline exposing detector windows queued after construction.

    Models the real race behind coffee-roaster-mcp#191: a first-crack-confirming
    window was already captured but the poll cadence has not drained it yet.
    Appends to a SHARED call-order log so a test can prove drain_windows runs
    strictly after the driver's drop_beans call, never before it.
    """

    def __init__(self, *, call_order: list[str]) -> None:
        self._windows: list[AudioWindow] = []
        self._call_order = call_order
        self.stopped = False

    def queue_window(self, window: AudioWindow) -> None:
        self._windows.append(window)

    def start(self) -> AudioCaptureSnapshot:
        return self.snapshot()

    def stop(self, *, timeout_seconds: float = 1.0) -> AudioCaptureSnapshot:
        self.stopped = True
        self._call_order.append("pipeline.stop")
        return self.snapshot()

    def drain_windows(self, *, max_windows: int | None = None) -> tuple[AudioWindow, ...]:
        self._call_order.append("pipeline.drain_windows")
        drained = tuple(self._windows)
        self._windows.clear()
        return drained

    def discard_pending_audio(self, *, timeout_seconds: float = 1.0) -> None:
        # This fake models the whole pipeline as one queued-window list (no
        # separate reader-backlog/sample-buffer stage), so discarding is
        # equivalent to draining everything (coffee-roaster-mcp#195).
        self._call_order.append("pipeline.discard_pending_audio")
        self._windows.clear()

    def snapshot(self) -> AudioCaptureSnapshot:
        return AudioCaptureSnapshot(
            running=not self.stopped,
            queued_window_count=len(self._windows),
            emitted_window_count=1,
            dropped_window_count=0,
            latest_error=None,
            peak_dbfs=None,
            rms_dbfs=None,
        )

    @property
    def shutdown_confirmed(self) -> bool:
        return self.stopped


class _OneShotDetectorBackend:
    """Backend double confirming first crack on the first window it sees."""

    def __init__(self, *, call_order: list[str]) -> None:
        self._call_order = call_order

    def detect(self, window: AudioWindow) -> FirstCrackDetectorOutput:  # noqa: ARG002
        self._call_order.append("detector.detect")
        return FirstCrackDetectorOutput(confirmed=True, confidence=0.97)


def _resolved_detector_artifacts_for_test() -> ResolvedDetectorArtifacts:
    return ResolvedDetectorArtifacts(
        onnx_model=ResolvedArtifact(
            repo_id="syamaner/coffee-first-crack-detection",
            revision="v0.1.0",
            filename="onnx/int8/model_quantized.onnx",
            local_path=Path("/tmp/model_quantized.onnx"),
        ),
        feature_extractor_config=ResolvedArtifact(
            repo_id="syamaner/coffee-first-crack-detection",
            revision="v0.1.0",
            filename="onnx/int8/preprocessor_config.json",
            local_path=Path("/tmp/preprocessor_config.json"),
        ),
    )


def test_drop_beans_never_delays_drop_and_never_writes_a_session_fc_event(
    tmp_path: Path,
) -> None:
    """Regression (coffee-roaster-mcp#191), option 1 per the safety review.

    Two properties, proved together against ONE shared call-order log:

    1. The driver's `drop_beans()` call happens BEFORE any detector inference
       runs — a confirming window queued pre-drop must never delay the
       hardware drop command itself (the naive pre-drop-drain fix traded a
       lost milestone for a delayed drop; that trade is rejected).
    2. The session event log stays untouched: NO first_crack_detected event
       is ever recorded for a window classified after the drop, by design —
       recovery happens only in the recording sidecar's milestone (see
       test_first_crack_runtime.py for that half, driven through the real
       recorder), never on the causal, phase-ordered control timeline.
    """
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)

    call_order: list[str] = []
    driver = RecordingRoasterDriver()
    driver.actions = call_order  # share the SAME list the pipeline/detector append to
    object.__setattr__(server_context, "roaster_driver", driver)

    pipeline = _QueuedWindowAudioPipeline(call_order=call_order)
    backend = _OneShotDetectorBackend(call_order=call_order)
    real_runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts_for_test(),
            backend,
        ),
    )
    object.__setattr__(server_context, "first_crack_runtime", real_runtime)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    call_order.clear()  # only the drop_beans call itself matters from here

    # Queue the confirming window AFTER beans_added (so it postdates session
    # start) and with a short duration ending comfortably before the drop
    # fires moments below — a genuinely complete pre-drop window that was
    # simply sitting undrained. No get_roast_state poll runs here: the poll
    # cadence has not drained it, matching the real #191 race.
    # A generous 1s safety margin absorbs real wall-clock overhead in the
    # drop_beans call itself (session-store locking, event validation, the
    # mock driver call) between "now" and when beans_dropped is actually
    # recorded, so the window's END is unambiguously before the drop cutoff.
    pipeline.queue_window(
        AudioWindow(
            sequence_number=1,
            input_device="fake-mic",
            sample_rate=16_000,
            started_at_monotonic_seconds=time.monotonic() - 1.0,
            duration_seconds=0.001,
            samples=(0.0,) * 16_000,
        )
    )
    drop_result = _call_tool(server, "drop_beans", ctx)

    # Property 1: the driver's drop_beans() ran BEFORE any inference/drain.
    assert "drop_beans" in call_order
    assert "detector.detect" in call_order
    assert call_order.index("drop_beans") < call_order.index("detector.detect")
    assert call_order.index("drop_beans") < call_order.index("pipeline.drain_windows")

    # Property 2: the session event log stays untouched — no post-drop
    # first_crack_detected, regardless of how confidently the classifier
    # confirmed the pre-drop window.
    state = _call_tool(server, "get_roast_state", ctx, session_id=drop_result.session_id)
    assert [event.kind for event in state.events] == [
        "beans_added",
        "beans_dropped",
        "cooling_started",
    ]
    assert state.first_crack_at_utc is None


def test_drop_beans_ignores_a_window_that_straddles_the_drop(tmp_path: Path) -> None:
    """A window whose capture END is at/after the drop is rejected, even
    though its START predates it (coffee-roaster-mcp#191): the drop itself is
    acoustically crack-like (cascading beans), so a straddling window's tail
    could contain drop clatter — a phantom milestone would poison the
    annotation dataset. Only a window that finished capturing strictly before
    the drop is eligible for the post-drop recovery.
    """
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)

    call_order: list[str] = []
    pipeline = _QueuedWindowAudioPipeline(call_order=call_order)
    backend = _OneShotDetectorBackend(call_order=call_order)
    real_runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts_for_test(),
            backend,
        ),
    )
    object.__setattr__(server_context, "first_crack_runtime", real_runtime)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)

    # Queue a window whose START is now (before the drop call below), but
    # whose 10s duration carries its END well past the drop — a straddler.
    pipeline.queue_window(
        AudioWindow(
            sequence_number=1,
            input_device="fake-mic",
            sample_rate=16_000,
            started_at_monotonic_seconds=time.monotonic(),
            duration_seconds=10.0,
            samples=(0.0,) * 16_000,
        )
    )
    drop_result = _call_tool(server, "drop_beans", ctx)

    assert "detector.detect" not in call_order
    state = _call_tool(server, "get_roast_state", ctx, session_id=drop_result.session_id)
    assert "first_crack_detected" not in [event.kind for event in state.events]
    assert state.first_crack_at_utc is None


def test_stop_cooling_uses_driver_cooling_state_before_completing(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(stop_cooling_stays_on=True)
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    _call_tool(server, "drop_beans", ctx)

    with pytest.raises(SessionLifecycleError, match="still reports cooling active"):
        _call_tool(server, "stop_cooling", ctx)

    state = _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)
    assert state.active is True
    assert state.phase == "cooling"
    assert state.cooling_on is True
    assert [event.kind for event in state.events] == [
        "beans_added",
        "beans_dropped",
        "cooling_started",
    ]
    assert driver.actions == [
        "connect",
        "drop_beans",
        "stop_cooling",
        "emergency_stop:stale driver command after session state changed",
    ]


def test_stop_cooling_recovers_after_emergency_stop_leaves_cooling_on(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver()
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    emergency = _call_tool(server, "emergency_stop", ctx, reason="unit-test")
    assert emergency.phase == "fault"
    emergency_state = _call_tool(
        server,
        "get_roast_state",
        ctx,
        session_id=start_result.session.session_id,
    )
    assert emergency_state.active is False
    assert emergency_state.cooling_on is True

    recovered = _call_tool(server, "stop_cooling", ctx)

    assert recovered.session_id == start_result.session.session_id
    assert recovered.event.kind == "cooling_stopped"
    assert recovered.event.payload["recovery_after_fault"] is True
    assert recovered.phase == "fault"
    state = _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)
    assert state.phase == "fault"
    assert state.cooling_on is False
    assert [event.kind for event in state.events] == ["fault", "cooling_stopped"]
    assert driver.actions == [
        "connect",
        "emergency_stop:unit-test",
        "stop_cooling",
    ]


def test_stop_cooling_recovery_keeps_fault_when_driver_reports_cooling_on(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(stop_cooling_stays_on=True)
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "emergency_stop", ctx, reason="unit-test")

    with pytest.raises(SessionLifecycleError, match="still reports cooling active"):
        _call_tool(server, "stop_cooling", ctx)

    state = _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)
    assert state.phase == "fault"
    assert state.active is False
    assert state.cooling_on is True
    assert [event.kind for event in state.events] == ["fault", "fault"]
    assert driver.actions == [
        "connect",
        "emergency_stop:unit-test",
        "stop_cooling",
        "emergency_stop:guarded fault recovery stop_cooling failed",
    ]


def test_stop_cooling_recovery_rejects_driver_heat_after_fault(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(stop_cooling_heat_level_percent=20)
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    start_result = _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "emergency_stop", ctx, reason="unit-test")

    with pytest.raises(SessionLifecycleError, match="Heat must be off"):
        _call_tool(server, "stop_cooling", ctx)

    state = _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)
    assert state.phase == "fault"
    assert state.active is False
    assert state.heat_level_percent == 0
    assert state.cooling_on is True
    assert [event.kind for event in state.events] == ["fault", "fault"]
    assert driver.actions == [
        "connect",
        "emergency_stop:unit-test",
        "stop_cooling",
        "emergency_stop:guarded fault recovery stop_cooling failed",
    ]


def test_stale_stop_cooling_recovery_fails_closed(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    command_started = Event()
    release_command = Event()
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver(block_stop_cooling=(command_started, release_command))
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)
    errors: list[BaseException] = []

    start_result = _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "emergency_stop", ctx, reason="unit-test")
    stop_thread = Thread(
        target=_record_tool_error,
        args=(errors, server, "stop_cooling", ctx),
    )
    stop_thread.start()
    assert command_started.wait(timeout=1.0)

    latest_session = server_context.session_store.get_latest_session()
    assert latest_session is not None
    server_context.session_store.cancel_nonfinalisation_driver_command(latest_session)
    release_command.set()
    stop_thread.join(timeout=1.0)

    assert not stop_thread.is_alive()
    assert isinstance(errors[0], SessionLifecycleError)
    state = _call_tool(server, "get_roast_state", ctx, session_id=start_result.session.session_id)
    assert state.phase == "fault"
    assert state.cooling_on is True
    assert driver.actions == [
        "connect",
        "emergency_stop:unit-test",
        "stop_cooling",
        "emergency_stop:guarded fault recovery stop_cooling failed",
    ]


def test_stop_cooling_still_rejects_completed_inactive_session(tmp_path: Path) -> None:
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver()
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)

    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    _call_tool(server, "drop_beans", ctx)
    _call_tool(server, "stop_cooling", ctx)

    with pytest.raises(ValueError, match="No active roast session exists"):
        _call_tool(server, "stop_cooling", ctx)


def _faulted_recovery_server(
    tmp_path: Path,
    *,
    beans_added: bool = False,
) -> tuple[FastMCP, Any, RecordingRoasterDriver, str]:
    """Build one stopped fault session for guarded recovery tests."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver()
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)
    started = _call_tool(server, "start_roast_session", ctx)
    if beans_added:
        _call_tool(server, "mark_beans_added", ctx)
    _call_tool(server, "emergency_stop", ctx, reason="setup-fault")
    return server, ctx, driver, started.session.session_id


def test_guarded_fault_recovery_commands_preserve_fault_and_exact_result(tmp_path: Path) -> None:
    """An exact stopped-fault ID admits each recovery command without heat."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path, beans_added=True)

    dropped = _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="only allowed before beans are dropped"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)
    started = _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)
    stopped = _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)

    assert dropped.session_id == started.session_id == stopped.session_id == session_id
    assert dropped.phase == started.phase == stopped.phase == "fault"
    assert dropped.event.kind == "beans_dropped"
    assert started.event.kind == "cooling_started"
    assert stopped.event.kind == "cooling_stopped"
    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.active is False
    assert state.phase == "fault"
    assert state.heat_level_percent == 0
    assert state.cooling_on is False
    replacement = _call_tool(server, "start_roast_session", ctx)
    assert replacement.session.session_id != session_id
    assert [event.kind for event in state.events] == [
        "beans_added",
        "fault",
        "beans_dropped",
        "cooling_started",
        "cooling_started",
        "cooling_stopped",
    ]
    assert driver.actions == [
        "connect",
        "emergency_stop:setup-fault",
        "drop_beans",
        "start_cooling",
        "stop_cooling",
        "connect",
    ]


def test_guarded_stop_cooling_keeps_known_state_when_exact_fault_log_is_torn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A torn row does not repeat an otherwise eligible stopped-fault cooling stop."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path, beans_added=True)
    _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)
    _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)
    store = ctx.request_context.lifespan_context.session_store
    session = store.get_latest_session()
    assert session is not None
    session.mock_log_torn = True
    store._normal_drop_persistence_torn = True  # pyright: ignore[reportPrivateUsage]

    append_attempts = 0

    def forbid_event_log_write(_session: RoastSession, _event: RoastEvent) -> None:
        nonlocal append_attempts
        append_attempts += 1
        raise AssertionError("torn recovery must not append an event-log row")

    monkeypatch.setattr(session_module, "_append_event_log_row", forbid_event_log_write)

    with pytest.raises(SessionLifecycleError, match="Cooling command completed"):
        _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.phase == "fault" and not state.active and not state.cooling_on
    assert driver.actions.count("stop_cooling") == 1
    assert [event.kind for event in state.events].count("cooling_stopped") == 0
    recorded_cooling_starts = [event.kind for event in state.events].count("cooling_started")
    with pytest.raises(SessionLifecycleError, match="Cooling command completed"):
        _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)
    recovered_state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert recovered_state.heat_level_percent == 0 and recovered_state.cooling_on is True
    assert [event.kind for event in recovered_state.events].count(
        "cooling_started"
    ) == recorded_cooling_starts
    assert driver.actions.count("start_cooling") == 2
    assert append_attempts == 0


def _manual_mock_incomplete_generation_context(
    tmp_path: Path,
) -> tuple[ServerContext, FastMCP, Any, RoastSession]:
    """Start the composed manual/mock route with a bound canonical generation."""
    return _manual_mock_incomplete_generation_context_without_charge(tmp_path, charge=True)


def _manual_mock_incomplete_generation_context_without_charge(
    tmp_path: Path,
    *,
    charge: bool = False,
) -> tuple[ServerContext, FastMCP, Any, RoastSession]:
    """Start the composed manual/mock route, optionally through its charge producer."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {tmp_path / 'logs'}\n",
        encoding="utf-8",
    )
    context = build_server_context(config_path=config_path)
    _set_first_crack_runtime(context, FakeFirstCrackRuntime())
    server = create_mcp_server()
    ctx = _ctx(context)
    started = _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")
    if charge:
        _call_tool(server, "mark_beans_added", ctx)
    context.telemetry_sampler.stop_for_session(started.session.session_id, reason="test setup")
    session = context.session_store.get_active_session()
    assert session is not None and session.canonical_writer is not None
    return context, server, ctx, session


def _fail_manual_mock_telemetry_generation(
    session: RoastSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    failure_mode: str,
) -> Event:
    """Make the next telemetry frame fail after the canonical identity is bound."""
    writer = session.canonical_writer
    log_writer = session.log_writer
    assert writer is not None and log_writer is not None
    original_append = writer._append_verified  # pyright: ignore[reportPrivateUsage]
    failed = Event()

    def fail_next_telemetry(frame: bytes) -> None:
        if not failed.is_set():
            failed.set()
            if failure_mode == "enospc":
                raise OSError(errno.ENOSPC, "synthetic no space")
            log_path = log_writer.log_dir / "roast.jsonl"
            log_path.rename(log_path.with_name("old-canonical-generation.jsonl"))
            log_path.touch()
        original_append(frame)

    monkeypatch.setattr(writer, "_append_verified", fail_next_telemetry)
    return failed


def _wait_for_incomplete_generation(session: RoastSession, failed: Event) -> None:
    """Wait for the owned telemetry turn to expose its incomplete-generation fact."""
    assert failed.wait(timeout=1.0)
    deadline = time.monotonic() + 1.0
    while not session.mock_log_torn and time.monotonic() < deadline:
        time.sleep(0.001)
    assert session.mock_log_torn


def test_manual_mock_async_telemetry_enospc_keeps_live_samples_without_emergency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settled canonical ENOSPC is incomplete recording, not sampler failure."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    failed = _fail_manual_mock_telemetry_generation(session, monkeypatch, failure_mode="enospc")

    first = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    _wait_for_incomplete_generation(session, failed)
    second = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    sampled = _sample_active_session_telemetry(context, session_id=session.id)

    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert first.device_state is not None and second.device_state is not None
    assert sampled is True
    assert snapshot.phase == "roasting" and snapshot.active
    assert len(snapshot.telemetry_buffer) == 3
    assert [sample.bean_temp_c for sample in snapshot.telemetry_buffer] == [20.0, 20.0, 20.0]
    assert [sample.env_temp_c for sample in snapshot.telemetry_buffer] == [20.0, 20.0, 20.0]
    assert session.mock_log_torn
    assert driver.emergency_count == 0


def test_manual_mock_telemetry_queue_overflow_keeps_live_samples_without_emergency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full canonical telemetry lane preserves live observation and driver state."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    writer = session.canonical_writer
    assert writer is not None
    append_entered, release_append = Event(), Event()
    original_append = writer._append_verified  # pyright: ignore[reportPrivateUsage]

    def hold_first_append(frame: bytes) -> None:
        append_entered.set()
        assert release_append.wait(timeout=1.0)
        original_append(frame)

    monkeypatch.setattr(writer, "_append_verified", hold_first_append)
    try:
        for index in range(64):
            writer.append_later({"type": "telemetry", "index": index}, lane="telemetry")
        assert append_entered.wait(timeout=1.0)
        with pytest.raises(EventLogRecordingError, match="capacity is exhausted"):
            writer.append_later({"type": "telemetry", "index": 64}, lane="telemetry")

        state = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
        snapshot = context.session_store.get_session_snapshot(session_id=session.id)
        assert state.device_state is not None
        assert snapshot.phase == "roasting" and snapshot.active
        assert len(snapshot.telemetry_buffer) == 1
        assert snapshot.telemetry_buffer[-1].bean_temp_c == 20.0
        assert snapshot.telemetry_buffer[-1].env_temp_c == 20.0
        assert session.mock_log_torn
        assert driver.emergency_count == 0
    finally:
        release_append.set()
        assert writer.wait_for_idle(timeout_seconds=1.0) is False


def test_manual_mock_telemetry_driver_read_error_still_dispatches_emergency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real telemetry driver-read error retains the autonomous fail-closed path."""
    context, _server, _ctx_value, session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver

    def fail_read() -> RoasterState:
        raise RuntimeError("synthetic driver read failure")

    monkeypatch.setattr(driver, "read_state", fail_read)
    assert _sample_active_session_telemetry(context, session_id=session.id) is False

    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.phase == "fault" and not snapshot.active
    assert driver.emergency_count == 1


def test_manual_mock_sampler_emergency_contains_after_fault_admission_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full writer cannot reopen control after a verified sampler stop."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    failed = _fail_manual_mock_telemetry_generation(session, monkeypatch, failure_mode="enospc")
    _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    _wait_for_incomplete_generation(session, failed)
    original_read = driver.read_state

    def fail_read() -> RoasterState:
        raise RuntimeError("synthetic driver read failure")

    monkeypatch.setattr(driver, "read_state", fail_read)
    assert _sample_active_session_telemetry(context, session_id=session.id) is False
    monkeypatch.setattr(driver, "read_state", original_read)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    assert state.phase == "fault" and state.active is False
    assert driver.emergency_count == 1
    assert driver.read_state().heat_level_percent == 0
    with pytest.raises(ValueError, match="No active roast session"):
        _call_tool(server, "set_heat", ctx, heat_level_percent=80)
    assert driver.read_state().heat_level_percent == 0


def test_manual_mock_sampler_emergency_revokes_held_first_crack_mark(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sampler containment revokes a pending mark before its driver stop enters."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    writer = session.canonical_writer
    assert writer is not None
    append_entered, release_append, emergency_entered = Event(), Event(), Event()
    original_append = writer._append_verified  # pyright: ignore[reportPrivateUsage]
    original_emergency = driver.emergency_stop

    def hold_first_crack(frame: bytes) -> None:
        append_entered.set()
        assert release_append.wait(timeout=1.0)
        original_append(frame)

    def record_emergency(*, reason: str) -> EmergencyStopResult:
        emergency_entered.set()
        return original_emergency(reason=reason)

    def fail_read() -> RoasterState:
        raise RuntimeError("synthetic driver read failure")

    monkeypatch.setattr(writer, "_append_verified", hold_first_crack)
    monkeypatch.setattr(driver, "emergency_stop", record_emergency)
    monkeypatch.setattr(driver, "read_state", fail_read)
    mark_errors: list[BaseException] = []
    mark = Thread(
        target=_record_tool_error,
        args=(mark_errors, server, "mark_first_crack", ctx),
    )
    sampler = Thread(
        target=lambda: _sample_active_session_telemetry(context, session_id=session.id)
    )
    mark.start()
    assert append_entered.wait(timeout=1.0)
    sampler.start()
    assert emergency_entered.wait(timeout=1.0)
    assert driver.emergency_count == 1
    release_append.set()
    mark.join(timeout=1.0)
    sampler.join(timeout=1.0)

    assert not mark.is_alive() and not sampler.is_alive()
    assert len(mark_errors) == 1 and isinstance(mark_errors[0], ValueError)
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.phase == "fault" and snapshot.first_crack_at_utc is None
    assert [event.kind for event in snapshot.event_timeline] == ["beans_added", "fault"]


def test_manual_mock_sampler_fault_after_registered_stop_cooling_reaches_driver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A captured sampler fault retains its emergency after the batch stops."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    _call_tool(server, "mark_first_crack", ctx)
    _call_tool(server, "drop_beans", ctx)
    sampler_entered, release_sampler = Event(), Event()

    def hold_then_fail_read() -> RoasterState:
        sampler_entered.set()
        assert release_sampler.wait(timeout=1.0)
        raise RuntimeError("synthetic delayed driver read failure")

    monkeypatch.setattr(driver, "read_state", hold_then_fail_read)
    sampler_result: list[bool] = []
    sampler = Thread(
        target=lambda: sampler_result.append(
            _sample_active_session_telemetry(context, session_id=session.id)
        )
    )
    sampler.start()
    assert sampler_entered.wait(timeout=1.0)
    _call_tool(server, "stop_cooling", ctx)
    premature = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    assert premature.ready is False
    assert premature.log_dir == str(context.unavailable_export_marker)
    release_sampler.set()
    sampler.join(timeout=1.0)

    assert not sampler.is_alive() and sampler_result == [False]
    assert driver.emergency_count == 1
    writer = session.canonical_writer
    assert writer is not None and writer.wait_for_idle(timeout_seconds=1.0)
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.phase == "fault" and snapshot.active is False
    refused = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    assert refused.ready is False
    assert [event.kind for event in snapshot.event_timeline] == [
        "beans_added",
        "first_crack_detected",
        "beans_dropped",
        "cooling_started",
        "cooling_stopped",
        "fault",
    ]


def test_manual_mock_held_sampler_settles_before_healthy_complete_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held admitted sampler blocks sealing, then releases a healthy complete bundle."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    _call_tool(server, "drop_beans", ctx)
    sampler_entered, release_sampler = Event(), Event()
    original_read = driver.read_state

    def hold_read() -> RoasterState:
        sampler_entered.set()
        assert release_sampler.wait(timeout=1.0)
        return original_read()

    monkeypatch.setattr(driver, "read_state", hold_read)
    sampler_result: list[bool] = []
    sampler = Thread(
        target=lambda: sampler_result.append(
            _sample_active_session_telemetry(context, session_id=session.id)
        )
    )
    sampler.start()
    assert sampler_entered.wait(timeout=1.0)
    _call_tool(server, "stop_cooling", ctx)
    premature = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    assert premature.ready is False
    assert premature.log_dir == str(context.unavailable_export_marker)
    before = context.session_store.get_session_snapshot(session_id=session.id)

    release_sampler.set()
    sampler.join(timeout=1.0)
    exported = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    after = context.session_store.get_session_snapshot(session_id=session.id)

    assert not sampler.is_alive() and sampler_result == [False]
    assert driver.emergency_count == 0
    assert exported.ready is True
    assert Path(exported.summary_path).is_file()
    assert after.event_timeline == before.event_timeline


def test_manual_mock_held_mark_survives_refused_exact_drop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A precondition refusal cannot displace a valid pending human mark."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path, include_first_crack=False)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    writer = session.canonical_writer
    assert writer is not None
    append_entered, release_append = Event(), Event()
    original_append = writer._append_verified  # pyright: ignore[reportPrivateUsage]

    def hold_mark(frame: bytes) -> None:
        append_entered.set()
        assert release_append.wait(timeout=1.0)
        original_append(frame)

    monkeypatch.setattr(writer, "_append_verified", hold_mark)
    mark_errors: list[BaseException] = []
    mark = Thread(target=_record_tool_error, args=(mark_errors, server, "mark_first_crack", ctx))
    mark.start()
    assert append_entered.wait(timeout=1.0)
    session.timing_evidence_sequence = 1
    identity = context.session_store.normal_drop_identity(session)

    refused = _call_tool(
        server,
        "drop_beans_exact_session",
        ctx,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )

    assert refused.outcome == "refused_precondition"
    assert refused.reason == "human_first_crack_missing"
    assert driver.drop_transition_count == 0
    release_append.set()
    mark.join(timeout=1.0)

    assert not mark.is_alive() and mark_errors == []
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.first_crack_source == "manual_mark"
    assert [event.kind for event in snapshot.event_timeline] == [
        "beans_added",
        "first_crack_detected",
    ]


@pytest.mark.parametrize("endpoint", ["drop_beans", "emergency_stop"])
def test_manual_mock_new_mark_cannot_enter_during_admitted_endpoint_driver_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
) -> None:
    """Endpoint admission closes new human marks before its driver call returns."""
    context, server, ctx, _session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    driver_entered, release_driver = Event(), Event()

    if endpoint == "drop_beans":
        original_drop = driver.drop_beans

        def hold_drop() -> RoasterState:
            driver_entered.set()
            assert release_driver.wait(timeout=1.0)
            return original_drop()

        monkeypatch.setattr(driver, "drop_beans", hold_drop)
    else:
        original_emergency = driver.emergency_stop

        def hold_emergency(*, reason: str) -> EmergencyStopResult:
            driver_entered.set()
            assert release_driver.wait(timeout=1.0)
            return original_emergency(reason=reason)

        monkeypatch.setattr(driver, "emergency_stop", hold_emergency)

    endpoint_errors: list[BaseException] = []
    endpoint_call = Thread(
        target=_record_tool_error,
        args=(endpoint_errors, server, endpoint, ctx),
    )
    endpoint_call.start()
    assert driver_entered.wait(timeout=1.0)
    with pytest.raises(SessionLifecycleError, match="lifecycle endpoint"):
        _call_tool(server, "mark_first_crack", ctx)
    release_driver.set()
    endpoint_call.join(timeout=1.0)

    assert not endpoint_call.is_alive() and endpoint_errors == []


@pytest.mark.parametrize("failure_mode", ("enospc", "replaced", "healthy"))
def test_manual_mock_verified_recovery_after_incomplete_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    """Verified commands retain their actual result without inventing old-log rows."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    calls: list[str] = []
    emergency_stop = driver.emergency_stop
    drop_beans = driver.drop_beans
    stop_cooling = driver.stop_cooling

    def count_emergency_stop(*, reason: str) -> EmergencyStopResult:
        calls.append("emergency_stop")
        return emergency_stop(reason=reason)

    def count_drop_beans() -> RoasterState:
        calls.append("drop_beans")
        return drop_beans()

    def count_stop_cooling() -> RoasterState:
        calls.append("stop_cooling")
        return stop_cooling()

    monkeypatch.setattr(driver, "emergency_stop", count_emergency_stop)
    monkeypatch.setattr(driver, "drop_beans", count_drop_beans)
    monkeypatch.setattr(driver, "stop_cooling", count_stop_cooling)

    if failure_mode != "healthy":
        failed = _fail_manual_mock_telemetry_generation(
            session, monkeypatch, failure_mode=failure_mode
        )
        _call_tool(server, "get_roast_state", ctx)
        _wait_for_incomplete_generation(session, failed)

        with pytest.raises(SessionLifecycleError, match="Emergency stop command was accepted"):
            _call_tool(server, "emergency_stop", ctx, reason="incomplete generation")
        after_emergency = context.session_store.get_session_snapshot(session_id=session.id)
        assert after_emergency.phase == "fault" and not after_emergency.active
        assert after_emergency.mock_log_torn
        assert [event.kind for event in after_emergency.event_timeline] == ["beans_added"]

        with pytest.raises(SessionLifecycleError, match="Bean drop command was accepted"):
            _call_tool(server, "drop_beans", ctx, expected_session_id=session.id)
        after_drop = context.session_store.get_session_snapshot(session_id=session.id)
        assert after_drop.cooling_on and after_drop.unrecorded_fault_recovery_drop_accepted
        assert all(event.kind != "beans_dropped" for event in after_drop.event_timeline)

        with pytest.raises(SessionLifecycleError, match="only allowed before beans are dropped"):
            _call_tool(server, "drop_beans", ctx, expected_session_id=session.id)

        with pytest.raises(SessionLifecycleError, match="Cooling stop command was accepted"):
            _call_tool(server, "stop_cooling", ctx, expected_session_id=session.id)
        after_stop = context.session_store.get_session_snapshot(session_id=session.id)
        assert not after_stop.cooling_on
        assert all(event.kind != "cooling_stopped" for event in after_stop.event_timeline)
    else:
        _call_tool(server, "get_roast_state", ctx)
        _call_tool(server, "emergency_stop", ctx, reason="incomplete generation")
        _call_tool(server, "drop_beans", ctx, expected_session_id=session.id)
        _call_tool(server, "stop_cooling", ctx, expected_session_id=session.id)

    replacement = _call_tool(
        server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1"
    )
    assert replacement.session.session_id != session.id
    assert replacement.session.beans_added_at_utc is None
    assert replacement.session.beans_dropped_at_utc is None
    assert replacement.session.cooling_started_at_utc is None
    assert replacement.session.cooling_stopped_at_utc is None
    assert replacement.session.faulted_at_utc is None
    assert calls == ["emergency_stop", "drop_beans", "stop_cooling"]
    context.telemetry_sampler.stop_for_session(
        replacement.session.session_id, reason="test cleanup"
    )


def test_manual_mock_incomplete_generation_keeps_unverified_containment_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer failure never turns an unverified emergency result into recovery authority."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    failed = _fail_manual_mock_telemetry_generation(session, monkeypatch, failure_mode="enospc")
    _call_tool(server, "get_roast_state", ctx)
    _wait_for_incomplete_generation(session, failed)
    drop_calls = 0

    def fail_emergency_stop(*, reason: str) -> EmergencyStopResult:
        del reason
        raise RuntimeError("synthetic unverified containment")

    def record_drop_beans() -> RoasterState:
        nonlocal drop_calls
        drop_calls += 1
        return MockRoasterDriver.drop_beans(driver)

    monkeypatch.setattr(driver, "emergency_stop", fail_emergency_stop)
    monkeypatch.setattr(driver, "drop_beans", record_drop_beans)

    with pytest.raises(SessionLifecycleError, match="containment is unverified"):
        _call_tool(server, "emergency_stop", ctx, reason="unverified incomplete generation")
    with pytest.raises(ValueError, match="verified emergency-stop containment"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session.id)
    assert drop_calls == 0


def test_manual_mock_observer_failure_after_saved_fault_keeps_recovery_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An observer failure cannot reclassify a saved fault as incomplete recording."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    drop_calls = 0
    fault_append_entered, release_fault_append, fault_timeline_settled = Event(), Event(), Event()
    writer = session.canonical_writer
    assert writer is not None
    original_append = writer._append_verified  # pyright: ignore[reportPrivateUsage]

    class _FaultTimeline(list[RoastEvent]):
        """Signal only when the deferred fault writer publishes its event."""

        def append(self, event: RoastEvent) -> None:
            super().append(event)
            if event.kind == "fault":
                fault_timeline_settled.set()

    session.event_timeline = _FaultTimeline(session.event_timeline)

    def hold_fault_append(frame: bytes) -> None:
        fault_append_entered.set()
        assert release_fault_append.wait(timeout=1.0)
        original_append(frame)

    def fail_resolution(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("synthetic observer failure")

    def count_drop_beans() -> RoasterState:
        nonlocal drop_calls
        drop_calls += 1
        return MockRoasterDriver.drop_beans(driver)

    monkeypatch.setattr(
        context.first_crack_runtime,
        "resolve_observation_boundary",
        fail_resolution,
    )
    monkeypatch.setattr(driver, "drop_beans", count_drop_beans)
    monkeypatch.setattr(writer, "_append_verified", hold_fault_append)

    with pytest.raises(SessionLifecycleError, match="fault recording failed"):
        _call_tool(server, "emergency_stop", ctx, reason="observer failure")

    assert fault_append_entered.wait(timeout=1.0)
    with pytest.raises(ValueError, match="verified emergency-stop containment"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session.id)
    assert drop_calls == 0

    release_fault_append.set()
    # This signals the deferred callback after its exact writer turn has
    # verified and published the fault row, rather than assuming writer idleness.
    assert fault_timeline_settled.wait(timeout=1.0)
    saved = context.session_store.get_session_snapshot(session_id=session.id)
    assert [event.kind for event in saved.event_timeline] == ["beans_added", "fault"]
    with pytest.raises(ValueError, match="verified emergency-stop containment"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session.id)
    assert drop_calls == 0


def test_guarded_torn_stop_cooling_disconnect_fails_closed(tmp_path: Path) -> None:
    """A disconnected result cannot settle the torn-log recovery as known."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path, beans_added=True)
    _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)
    _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)
    store = ctx.request_context.lifespan_context.session_store
    session = store.get_latest_session()
    assert session is not None
    session.mock_log_torn = True
    store._normal_drop_persistence_torn = True  # pyright: ignore[reportPrivateUsage]
    driver.connected = False

    with pytest.raises(SessionLifecycleError, match="disconnected during fault recovery"):
        _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.phase == "fault" and state.heat_level_percent == 0 and state.cooling_on is True
    assert driver.actions.count("stop_cooling") == 1
    assert driver.actions[-1] == "emergency_stop:guarded fault recovery stop_cooling failed"
    with pytest.raises(ValueError, match="verified emergency-stop containment"):
        _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)


def test_guarded_torn_start_cooling_disconnect_fails_closed(tmp_path: Path) -> None:
    """A disconnected result cannot settle the torn-log recovery as known."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path, beans_added=True)
    _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)
    store = ctx.request_context.lifespan_context.session_store
    session = store.get_latest_session()
    assert session is not None
    session.mock_log_torn = True
    store._normal_drop_persistence_torn = True  # pyright: ignore[reportPrivateUsage]
    driver.connected = False

    with pytest.raises(SessionLifecycleError, match="disconnected during fault recovery"):
        _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.phase == "fault" and state.heat_level_percent == 0 and state.cooling_on is True
    assert driver.actions.count("start_cooling") == 1
    assert driver.actions[-1] == "emergency_stop:guarded fault recovery start_cooling failed"
    with pytest.raises(ValueError, match="verified emergency-stop containment"):
        _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)


def test_guarded_torn_start_cooling_lost_ownership_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost recovery reservation cannot be recast as recording-only."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path, beans_added=True)
    _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)
    store = ctx.request_context.lifespan_context.session_store
    session = store.get_latest_session()
    assert session is not None
    session.mock_log_torn = True
    store._normal_drop_persistence_torn = True  # pyright: ignore[reportPrivateUsage]
    original_complete = store.complete_reserved_driver_fault_recovery_snapshot

    def lose_ownership(
        target: RoastSession,
        *,
        reservation: DriverCommandReservation,
        heat_level_percent: int,
        fan_level_percent: int,
        cooling_on: bool,
        connected: bool = True,
    ) -> tuple[RoastEvent, RoastSession]:
        store.clear_driver_command_reservation(target, reservation)
        return original_complete(
            target,
            reservation=reservation,
            heat_level_percent=heat_level_percent,
            fan_level_percent=fan_level_percent,
            cooling_on=cooling_on,
            connected=connected,
        )

    monkeypatch.setattr(store, "complete_reserved_driver_fault_recovery_snapshot", lose_ownership)

    with pytest.raises(SessionLifecycleError, match="reservation is no longer active"):
        _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)

    assert driver.actions.count("start_cooling") == 1
    assert driver.actions[-1] == "emergency_stop:guarded fault recovery start_cooling failed"


def test_guarded_drop_second_event_log_failure_preserves_recorded_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A persisted recovery drop is not reclassified as ambiguous when cooling logging fails."""
    server, ctx, _, session_id = _faulted_recovery_server(tmp_path, beans_added=True)
    original_append = session_module._append_event_log_row  # pyright: ignore[reportPrivateUsage]

    def fail_only_recovery_cooling(session: RoastSession, event: RoastEvent) -> None:
        if event.kind == "cooling_started" and event.payload.get("recovery_after_fault") is True:
            raise OSError("cooling row unavailable")
        original_append(session, event)

    monkeypatch.setattr(session_module, "_append_event_log_row", fail_only_recovery_cooling)
    with pytest.raises(OSError, match="cooling row unavailable"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)

    snapshot = ctx.request_context.lifespan_context.session_store.get_session_snapshot(
        session_id=session_id
    )
    assert [event.kind for event in snapshot.event_timeline] == [
        "beans_added",
        "fault",
        "beans_dropped",
        "fault",
    ]
    with pytest.raises(SessionLifecycleError, match="only allowed before beans are dropped"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    replacement = _call_tool(server, "start_roast_session", ctx)
    assert replacement.session.session_id != session_id


def test_charged_fault_rejects_cooling_stop_until_recovery_drop(tmp_path: Path) -> None:
    """A charged fault cannot clear cooling before bean-drop evidence exists."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path, beans_added=True)

    with pytest.raises(SessionLifecycleError, match="Cooling cannot stop before beans are dropped"):
        _call_tool(server, "stop_cooling", ctx)
    with pytest.raises(SessionLifecycleError, match="Cooling cannot stop before beans are dropped"):
        _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)

    assert driver.actions == ["connect", "emergency_stop:setup-fault"]
    _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)
    stopped = _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    assert stopped.event.kind == "cooling_stopped"


def test_guarded_fault_recovery_rejects_empty_drop_before_driver_call(tmp_path: Path) -> None:
    """An empty stopped fault session cannot actuate the bean-drop command."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)

    with pytest.raises(SessionLifecycleError, match="requires beans to be added"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)

    assert driver.actions == ["connect", "emergency_stop:setup-fault"]


@pytest.mark.parametrize(
    ("tool_name", "expected_session_id", "error"),
    [
        ("start_cooling", "missing", "not the latest roast session"),
        ("stop_cooling", "missing", "not the latest roast session"),
        ("emergency_stop", "missing", "not the latest roast session"),
    ],
)
def test_guarded_fault_recovery_rejects_wrong_id_before_driver_call(
    tmp_path: Path,
    tool_name: str,
    expected_session_id: str,
    error: str,
) -> None:
    """A stale or unknown recovery ID cannot select another session to actuate."""
    server, ctx, driver, _ = _faulted_recovery_server(tmp_path)

    with pytest.raises(ValueError, match=error):
        _call_tool(server, tool_name, ctx, expected_session_id=expected_session_id)

    assert driver.actions == ["connect", "emergency_stop:setup-fault"]


def test_guarded_fault_recovery_rejects_active_id_before_driver_call(tmp_path: Path) -> None:
    """The optional ID does not broaden active-session command admission."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver()
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)
    started = _call_tool(server, "start_roast_session", ctx)

    with pytest.raises(ValueError, match="not a stopped fault session"):
        _call_tool(
            server,
            "start_cooling",
            ctx,
            expected_session_id=started.session.session_id,
        )

    assert driver.actions == ["connect"]


def test_guarded_fault_recovery_repeats_emergency_stop_after_cooling_stops(
    tmp_path: Path,
) -> None:
    """A repeated guarded e-stop reasserts zero heat after cooling was stopped."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)

    repeated = _call_tool(
        server,
        "emergency_stop",
        ctx,
        reason="reassert-fault",
        expected_session_id=session_id,
    )

    assert repeated.session_id == session_id
    assert repeated.phase == "fault"
    assert repeated.event.kind == "fault"
    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.active is False and state.phase == "fault"
    assert state.heat_level_percent == 0 and state.cooling_on is True
    assert driver.actions == [
        "connect",
        "emergency_stop:setup-fault",
        "stop_cooling",
        "emergency_stop:reassert-fault",
    ]


def test_guarded_emergency_stop_rejects_nonzero_heat_report(tmp_path: Path) -> None:
    """A guarded e-stop blocks future starts if its driver reports heat on."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    driver.emergency_heat_level_percent = 10

    with pytest.raises(
        SessionLifecycleError,
        match="reported retained heat",
    ):
        _call_tool(server, "emergency_stop", ctx, expected_session_id=session_id)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.heat_level_percent == 10 and state.cooling_on is True
    assert state.events[-1].payload["reason"] == "guarded emergency stop reported retained heat"
    with pytest.raises(SessionLifecycleError, match="containment is verified"):
        _call_tool(server, "start_roast_session", ctx)

    with pytest.raises(
        SessionLifecycleError,
        match="reported retained heat",
    ):
        _call_tool(server, "emergency_stop", ctx, expected_session_id=session_id)
    driver.emergency_heat_level_percent = 0
    _call_tool(server, "emergency_stop", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="post-fault cooling recovery"):
        _call_tool(server, "start_roast_session", ctx)

    assert driver.actions == [
        "connect",
        "emergency_stop:setup-fault",
        "emergency_stop:manual emergency stop",
        "emergency_stop:manual emergency stop",
        "emergency_stop:manual emergency stop",
    ]


def test_guarded_emergency_stop_retains_block_when_fault_recording_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected guarded e-stop remains blocked if fault persistence also fails."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    driver.emergency_heat_level_percent = 10
    server_context = ctx.request_context.lifespan_context

    def fail_fault_recording(*_args: object, **_kwargs: object) -> object:
        raise OSError("log unavailable")

    monkeypatch.setattr(
        server_context.session_store,
        "emergency_stop_snapshot",
        fail_fault_recording,
    )

    with pytest.raises(
        SessionLifecycleError,
        match="reported retained heat",
    ):
        _call_tool(server, "emergency_stop", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="containment is verified"):
        _call_tool(server, "start_roast_session", ctx)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.heat_level_percent == 10 and state.cooling_on is True


def test_guarded_verified_emergency_stop_logging_failure_retains_admission_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A verified payload cannot clear admission before its fault event persists."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    original_append_event_log_row = session_module._append_event_log_row  # pyright: ignore[reportPrivateUsage]

    def verified_emergency_stop(*, reason: str) -> EmergencyStopResult:
        driver.actions.append(f"emergency_stop:{reason}")
        driver.heat_level_percent = 0
        driver.fan_level_percent = 100
        driver.cooling_on = True
        return EmergencyStopResult(
            driver=driver.name,
            safety_method="emergency_stop",
            heat_level_percent=0,
            fan_level_percent=100,
            cooling_on=True,
        )

    def fail_fault_recording(*_args: object, **_kwargs: object) -> object:
        raise OSError("log unavailable")

    monkeypatch.setattr(driver, "emergency_stop", verified_emergency_stop)
    monkeypatch.setattr(session_module, "_append_event_log_row", fail_fault_recording)

    with pytest.raises(OSError, match="log unavailable"):
        _call_tool(server, "emergency_stop", ctx, expected_session_id=session_id)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.phase == "fault" and state.active is False
    assert state.heat_level_percent == 0 and state.cooling_on is True
    actions_before_rejections = list(driver.actions)
    with pytest.raises(ValueError, match="verified emergency-stop containment"):
        _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="containment is verified"):
        _call_tool(server, "start_roast_session", ctx)
    assert driver.actions == actions_before_rejections

    monkeypatch.setattr(session_module, "_append_event_log_row", original_append_event_log_row)
    _call_tool(server, "emergency_stop", ctx, expected_session_id=session_id)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    replacement = _call_tool(server, "start_roast_session", ctx)
    assert replacement.session.session_id != session_id


@pytest.mark.parametrize(
    ("fan_level_percent", "cooling_on"),
    ((100, False), (99, True)),
    ids=("cooling-off", "fan-not-100"),
)
def test_guarded_emergency_stop_requires_complete_safe_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fan_level_percent: int,
    cooling_on: bool,
) -> None:
    """Missing cooling or full-fan evidence keeps guarded admission blocked."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)

    def incomplete_emergency_stop(*, reason: str) -> EmergencyStopResult:
        driver.actions.append(f"emergency_stop:{reason}")
        driver.heat_level_percent = 0
        driver.fan_level_percent = fan_level_percent
        driver.cooling_on = cooling_on
        return EmergencyStopResult(
            driver=driver.name,
            safety_method="emergency_stop",
            heat_level_percent=0,
            fan_level_percent=fan_level_percent,
            cooling_on=cooling_on,
        )

    monkeypatch.setattr(driver, "emergency_stop", incomplete_emergency_stop)
    with pytest.raises(
        SessionLifecycleError,
        match="did not report complete emergency containment",
    ):
        _call_tool(server, "emergency_stop", ctx, expected_session_id=session_id)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.fan_level_percent == fan_level_percent and state.cooling_on is cooling_on
    assert state.events[-1].payload["reason"] == (
        "guarded emergency stop reported incomplete containment"
    )
    actions_before_recovery = list(driver.actions)
    with pytest.raises(ValueError, match="verified emergency-stop containment"):
        _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)
    assert driver.actions == actions_before_recovery

    def verified_emergency_stop(*, reason: str) -> EmergencyStopResult:
        driver.actions.append(f"emergency_stop:{reason}")
        driver.heat_level_percent = 0
        driver.fan_level_percent = 100
        driver.cooling_on = True
        return EmergencyStopResult(
            driver=driver.name,
            safety_method="emergency_stop",
            heat_level_percent=0,
            fan_level_percent=100,
            cooling_on=True,
        )

    monkeypatch.setattr(driver, "emergency_stop", verified_emergency_stop)
    _call_tool(server, "emergency_stop", ctx, expected_session_id=session_id)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    replacement = _call_tool(server, "start_roast_session", ctx)
    assert replacement.session.session_id != session_id


def test_guarded_emergency_stop_driver_error_requires_verified_containment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A guarded e-stop driver error cannot be treated as verified zero heat."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)

    def fail_emergency_stop(*, reason: str) -> EmergencyStopResult:
        del reason
        raise RuntimeError("emergency stop unavailable")

    monkeypatch.setattr(driver, "emergency_stop", fail_emergency_stop)
    with pytest.raises(
        SessionLifecycleError,
        match="did not report complete emergency containment",
    ):
        _call_tool(server, "emergency_stop", ctx, expected_session_id=session_id)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.heat_level_percent == 0 and state.cooling_on is True
    with pytest.raises(SessionLifecycleError, match="verified emergency-stop containment"):
        _call_tool(server, "stop_cooling", ctx)
    with pytest.raises(SessionLifecycleError, match="containment is verified"):
        _call_tool(server, "start_roast_session", ctx)


def test_initial_emergency_stop_driver_error_blocks_fault_recovery_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unverified initial e-stop cannot admit any stopped-fault actuation."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver()
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)
    started = _call_tool(server, "start_roast_session", ctx)
    session_id = started.session.session_id
    _call_tool(server, "mark_beans_added", ctx)

    def fail_emergency_stop(*, reason: str) -> EmergencyStopResult:
        del reason
        raise RuntimeError("emergency stop unavailable")

    monkeypatch.setattr(driver, "emergency_stop", fail_emergency_stop)
    with pytest.raises(
        SessionLifecycleError,
        match="did not report verified emergency containment",
    ):
        _call_tool(server, "emergency_stop", ctx)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.phase == "fault" and state.active is False
    assert state.events[-1].payload["driver_safety_method_called"] is False

    for tool_name in ("drop_beans", "start_cooling", "stop_cooling"):
        with pytest.raises(ValueError, match="verified emergency-stop containment"):
            _call_tool(server, tool_name, ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="containment is verified"):
        _call_tool(server, "start_roast_session", ctx)
    assert driver.actions == ["connect"]


@pytest.mark.parametrize("guarded_fault", [False, True])
def test_ordinary_emergency_stop_pre_driver_admission_failure_stops_owned_runtimes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guarded_fault: bool,
) -> None:
    """An ordinary Stop keeps its selected session as the cleanup owner on admission failure."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver()
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)
    started = _call_tool(server, "start_roast_session", ctx)
    session_id = started.session.session_id
    expected_session_id: str | None = None
    if guarded_fault:
        _call_tool(server, "emergency_stop", ctx, reason="prepare guarded Stop")
        expected_session_id = session_id

    cleanup_calls: list[tuple[str, str, str]] = []

    def fail_admission(_session: RoastSession) -> None:
        """Reproduce the pre-driver cancellation admission failure."""
        raise SessionLifecycleError("synthetic admission rejection")

    def record_first_crack_cleanup(session_id: str, *, reason: str) -> object:
        """Record the first-crack cleanup owner without touching a runtime."""
        cleanup_calls.append(("first_crack", session_id, reason))
        return None

    def record_telemetry_cleanup(session_id: str, *, reason: str) -> None:
        """Record the telemetry cleanup owner without touching a runtime."""
        cleanup_calls.append(("telemetry", session_id, reason))

    def record_ambient_cleanup(session_id: str, *, reason: str) -> object:
        """Record the ambient cleanup owner without touching a runtime."""
        cleanup_calls.append(("ambient", session_id, reason))
        return None

    actions_before = list(driver.actions)
    monkeypatch.setattr(
        server_context.session_store,
        "cancel_nonfinalisation_driver_command",
        fail_admission,
    )
    monkeypatch.setattr(
        server_context.first_crack_runtime,
        "stop_for_session",
        record_first_crack_cleanup,
    )
    monkeypatch.setattr(
        server_context.telemetry_sampler,
        "stop_for_session",
        record_telemetry_cleanup,
    )
    monkeypatch.setattr(
        server_context.ambient_runtime,
        "stop_for_session",
        record_ambient_cleanup,
    )

    with pytest.raises(SessionLifecycleError, match="synthetic admission rejection"):
        _call_tool(
            server,
            "emergency_stop",
            ctx,
            expected_session_id=expected_session_id,
        )

    assert cleanup_calls == [
        ("first_crack", session_id, "emergency stop"),
        ("telemetry", session_id, "emergency stop"),
        ("ambient", session_id, "emergency stop"),
    ]
    assert driver.actions == actions_before


@pytest.mark.parametrize("authority", ["automatic", "manual"])
def test_active_emergency_stop_recording_failure_retains_in_memory_fault_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authority: str,
) -> None:
    """Driver and logging failures still close active hardware control admission."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(f"logging:\n  log_dir: {tmp_path / 'logs'}\n", encoding="utf-8")
    server_context = build_server_context(config_path=config_path)
    driver = RecordingRoasterDriver()
    object.__setattr__(server_context, "roaster_driver", driver)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(server_context)
    started = _call_tool(server, "start_roast_session", ctx, purpose="cold_characterisation")
    session_id = started.session.session_id
    original_config = server_context.config
    object.__setattr__(
        server_context,
        "config",
        dataclasses.replace(
            server_context.config,
            first_crack=dataclasses.replace(
                server_context.config.first_crack, event_authority=authority
            ),
        ),
    )
    session, rejection, generation = server_context.session_store.begin_finalisation(session_id)
    assert session is not None and rejection is None and generation is not None

    class FinalisationRecord:
        status = "partial"
        abort_reason: str | None = None
        retained = False
        emergency_stop_ordering = "not_reached"
        session_active_after = True
        session_phase_after: str | None = None

        def __init__(self) -> None:
            self.reservation_generation = generation

    record = FinalisationRecord()
    assert server_context.session_store.attach_finalisation(session, record) is record

    def fail_emergency_stop(*, reason: str) -> EmergencyStopResult:
        del reason
        raise RuntimeError("emergency stop unavailable")

    def fail_fault_recording(*_args: object, **_kwargs: object) -> object:
        raise OSError("log unavailable")

    cleanup_calls: list[tuple[str, str, str]] = []

    def fail_first_crack_cleanup(session_id: str, *, reason: str) -> object:
        cleanup_calls.append(("first_crack", session_id, reason))
        raise RuntimeError("first-crack cleanup unavailable")

    def record_telemetry_cleanup(session_id: str, *, reason: str) -> object:
        cleanup_calls.append(("telemetry", session_id, reason))
        return None

    def record_ambient_cleanup(session_id: str, *, reason: str) -> object:
        cleanup_calls.append(("ambient", session_id, reason))
        return None

    monkeypatch.setattr(driver, "emergency_stop", fail_emergency_stop)
    monkeypatch.setattr(session_module, "_append_event_log_row", fail_fault_recording)
    monkeypatch.setattr(
        server_context.first_crack_runtime,
        "stop_for_session",
        fail_first_crack_cleanup,
    )
    monkeypatch.setattr(
        server_context.telemetry_sampler,
        "stop_for_session",
        record_telemetry_cleanup,
    )
    monkeypatch.setattr(
        server_context.ambient_runtime,
        "stop_for_session",
        record_ambient_cleanup,
    )

    with pytest.raises(SessionLifecycleError, match="fault recording failed") as failure:
        _call_tool(server, "emergency_stop", ctx)
    object.__setattr__(server_context, "config", original_config)

    assert isinstance(failure.value.__cause__, OSError)
    assert cleanup_calls == [
        ("first_crack", session_id, "emergency stop"),
        ("telemetry", session_id, "emergency stop"),
        ("ambient", session_id, "emergency stop"),
    ]
    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.phase == "fault" and state.active is False
    assert state.heat_level_percent == 0 and state.cooling_on is True
    assert record.status == "aborted" and record.abort_reason == "emergency_stop"
    assert record.emergency_stop_ordering == "emergency_stop_before_disconnect_commit"
    assert record.retained is True
    assert record.session_active_after is False and record.session_phase_after == "fault"
    assert session.pending_driver_command_token is None
    assert session.pending_driver_command_kind is None
    with pytest.raises(ValueError, match="No active roast session exists"):
        _call_tool(server, "set_heat", ctx, heat_level_percent=100)
    with pytest.raises(ValueError, match="verified emergency-stop containment"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="containment is verified"):
        _call_tool(server, "start_roast_session", ctx)
    assert driver.actions == ["connect"]


def test_fault_recovery_ambiguous_drop_blocks_new_start_after_cooling_cycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unconfirmed drop keeps retry and new-session admission closed."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path, beans_added=True)

    def drop_without_cooling() -> RoasterState:
        driver.actions.append("drop_beans")
        driver.heat_level_percent = 0
        driver.fan_level_percent = 100
        driver.cooling_on = False
        return RoasterState(
            driver=driver.name,
            connected=driver.connected,
            bean_temp_c=driver.bean_temp_c,
            env_temp_c=driver.env_temp_c,
            heat_level_percent=driver.heat_level_percent,
            fan_level_percent=driver.fan_level_percent,
            cooling_on=driver.cooling_on,
            raw_vendor_data=driver.raw_vendor_data,
        )

    monkeypatch.setattr(driver, "drop_beans", drop_without_cooling)
    with pytest.raises(SessionLifecycleError, match="fan 100 and cooling active"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)

    session = ctx.request_context.lifespan_context.session_store.get_session_snapshot(
        session_id=session_id
    )
    assert all(event.kind != "beans_dropped" for event in session.event_timeline)
    with pytest.raises(SessionLifecycleError, match="Recovery bean drop is ambiguous"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="ambiguous bean drop"):
        _call_tool(server, "start_roast_session", ctx)

    _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="Cooling cannot stop before beans are dropped"):
        _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="Recovery bean drop is ambiguous"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="ambiguous bean drop"):
        _call_tool(server, "start_roast_session", ctx)


@pytest.mark.parametrize(
    ("tool_name", "driver_method", "event_kind", "beans_added"),
    (
        ("drop_beans", "drop_beans", "beans_dropped", True),
        ("start_cooling", "start_cooling", "cooling_started", False),
    ),
)
def test_guarded_recovery_rejects_partial_cooling_fan_before_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    driver_method: str,
    event_kind: str,
    beans_added: bool,
) -> None:
    """Guarded cooling recovery needs both cooling and the full main fan."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path, beans_added=beans_added)

    def partial_cooling() -> RoasterState:
        driver.actions.append(driver_method)
        driver.heat_level_percent = 0
        driver.fan_level_percent = 99
        driver.cooling_on = True
        return driver._state()  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(driver, driver_method, partial_cooling)
    with pytest.raises(SessionLifecycleError, match="fan 100 and cooling active"):
        _call_tool(server, tool_name, ctx, expected_session_id=session_id)

    session = ctx.request_context.lifespan_context.session_store.get_session_snapshot(
        session_id=session_id
    )
    assert not any(
        event.kind == event_kind and event.payload.get("recovery_after_fault") is True
        for event in session.event_timeline
    )
    assert session.phase == "fault"
    with pytest.raises(SessionLifecycleError, match="containment is verified"):
        _call_tool(server, "start_roast_session", ctx)


@pytest.mark.parametrize(
    ("tool_name", "driver_method", "event_kind", "beans_added", "cooling_on"),
    (
        ("drop_beans", "drop_beans", "beans_dropped", True, True),
        ("start_cooling", "start_cooling", "cooling_started", False, True),
        ("stop_cooling", "stop_cooling", "cooling_stopped", False, False),
    ),
)
def test_guarded_recovery_rejects_disconnected_driver_state_before_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    driver_method: str,
    event_kind: str,
    beans_added: bool,
    cooling_on: bool,
) -> None:
    """A disconnected result remains faulted and keeps admission closed."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path, beans_added=beans_added)

    def disconnected_result() -> RoasterState:
        driver.actions.append(driver_method)
        return RoasterState(
            driver=driver.name,
            connected=False,
            bean_temp_c=driver.bean_temp_c,
            env_temp_c=driver.env_temp_c,
            heat_level_percent=0,
            fan_level_percent=100,
            cooling_on=cooling_on,
            raw_vendor_data=driver.raw_vendor_data,
        )

    monkeypatch.setattr(driver, driver_method, disconnected_result)
    with pytest.raises(SessionLifecycleError, match="Driver disconnected during fault recovery"):
        _call_tool(server, tool_name, ctx, expected_session_id=session_id)

    session = ctx.request_context.lifespan_context.session_store.get_session_snapshot(
        session_id=session_id
    )
    assert session.phase == "fault"
    assert not any(
        event.kind == event_kind and event.payload.get("recovery_after_fault") is True
        for event in session.event_timeline
    )
    with pytest.raises(SessionLifecycleError, match="containment is verified"):
        _call_tool(server, "start_roast_session", ctx)


def test_guarded_fault_recovery_clears_failed_command_reservation(tmp_path: Path) -> None:
    """A driver failure leaves no reservation that blocks a later safe retry."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    driver.fail_start_cooling = True

    with pytest.raises(RuntimeError, match="start cooling failed"):
        _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)

    driver.fail_start_cooling = False
    recovered = _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)
    assert recovered.event.kind == "cooling_started"
    assert driver.actions == [
        "connect",
        "emergency_stop:setup-fault",
        "start_cooling",
        "emergency_stop:guarded fault recovery start_cooling failed",
        "start_cooling",
    ]


def test_guarded_fault_recovery_completion_failure_fails_closed_without_deadlock(
    tmp_path: Path,
) -> None:
    """A rejected guarded completion reasserts safety without reentering its lock."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    driver.start_cooling_stays_off = True
    errors: list[BaseException] = []
    thread = Thread(
        target=_record_tool_error,
        args=(errors, server, "start_cooling", ctx),
        kwargs={"expected_session_id": session_id},
    )

    thread.start()
    thread.join(timeout=1.0)

    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], SessionLifecycleError)
    assert driver.actions == [
        "connect",
        "emergency_stop:setup-fault",
        "start_cooling",
        "emergency_stop:guarded fault recovery start_cooling failed",
    ]
    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.phase == "fault" and state.active is False
    assert state.cooling_on is True and state.heat_level_percent == 0
    assert state.events[-1].payload["driver_safety_method_called"] is True


@pytest.mark.parametrize("tool_name", ["drop_beans", "start_cooling", "stop_cooling"])
def test_failed_guarded_recovery_retains_nonzero_emergency_heat_as_hard_block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
) -> None:
    """A failed recovery cannot hide a nonzero re-e-stop heat report."""
    server, ctx, driver, session_id = _faulted_recovery_server(
        tmp_path,
        beans_added=tool_name == "drop_beans",
    )
    driver.emergency_heat_level_percent = 10
    if tool_name == "drop_beans":

        def fail_drop() -> RoasterState:
            raise RuntimeError("drop failed")

        monkeypatch.setattr(driver, "drop_beans", fail_drop)
    elif tool_name == "start_cooling":
        driver.fail_start_cooling = True
    else:
        driver.stop_cooling_stays_on = True

    with pytest.raises((RuntimeError, SessionLifecycleError)):
        _call_tool(server, tool_name, ctx, expected_session_id=session_id)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.heat_level_percent == 10 and state.cooling_on is True
    with pytest.raises(ValueError, match="does not have zero heat"):
        _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="containment is verified"):
        _call_tool(server, "start_roast_session", ctx)


def test_failed_guarded_recovery_retains_nonzero_block_when_fault_recording_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed re-e-stop remains hard-blocked when its fault write also fails."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    driver.fail_start_cooling = True
    driver.emergency_heat_level_percent = 10
    server_context = ctx.request_context.lifespan_context

    def fail_fault_recording(*_args: object, **_kwargs: object) -> object:
        raise OSError("log unavailable")

    monkeypatch.setattr(
        server_context.session_store,
        "emergency_stop_snapshot",
        fail_fault_recording,
    )
    with pytest.raises(RuntimeError, match="start cooling failed"):
        _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.heat_level_percent == 10 and state.cooling_on is True
    with pytest.raises(SessionLifecycleError, match="containment is verified"):
        _call_tool(server, "start_roast_session", ctx)


def test_guarded_fault_recovery_partial_driver_failure_blocks_new_session(tmp_path: Path) -> None:
    """Partial recovery actuation is retained as blocked even when the call raises."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    driver.partial_start_cooling_failure = True

    with pytest.raises(RuntimeError, match="partial start cooling failure"):
        _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="post-fault cooling recovery"):
        _call_tool(server, "start_roast_session", ctx)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.phase == "fault" and state.active is False
    assert state.cooling_on is True and state.heat_level_percent == 0
    assert driver.actions == [
        "connect",
        "emergency_stop:setup-fault",
        "stop_cooling",
        "start_cooling",
        "emergency_stop:guarded fault recovery start_cooling failed",
    ]


def test_guarded_fault_recovery_retains_block_when_fault_recording_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An event-log failure cannot reopen admission after uncertain actuation."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    driver.partial_start_cooling_failure = True
    server_context = ctx.request_context.lifespan_context

    def fail_fault_recording(*_args: object, **_kwargs: object) -> object:
        raise OSError("log unavailable")

    monkeypatch.setattr(
        server_context.session_store,
        "emergency_stop_snapshot",
        fail_fault_recording,
    )
    with pytest.raises(RuntimeError, match="partial start cooling failure"):
        _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="containment is verified"):
        _call_tool(server, "start_roast_session", ctx)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.phase == "fault" and state.active is False
    assert state.cooling_on is True and state.heat_level_percent == 0


def test_guarded_fault_recovery_rejects_pending_new_session_before_actuation(
    tmp_path: Path,
) -> None:
    """A blocked new-session connect cannot race an old recovery command."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    connect_started = Event()
    release_connect = Event()
    driver.block_connect = (connect_started, release_connect)
    results: list[object] = []
    errors: list[BaseException] = []
    thread = Thread(
        target=_record_tool_result,
        args=(results, errors, server, "start_roast_session", ctx),
    )
    thread.start()
    assert connect_started.wait(timeout=1.0)

    with pytest.raises(ValueError, match="start is in progress"):
        _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)

    release_connect.set()
    thread.join(timeout=1.0)
    assert not thread.is_alive() and errors == [] and len(results) == 1
    assert driver.actions == [
        "connect",
        "emergency_stop:setup-fault",
        "stop_cooling",
        "connect",
    ]


def test_guarded_fault_recovery_allows_emergency_stop_during_blocked_driver_call(
    tmp_path: Path,
) -> None:
    """Emergency stop supersedes a blocked guarded recovery command promptly."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    started = Event()
    release = Event()
    driver.block_stop_cooling = (started, release)
    errors: list[BaseException] = []
    thread = Thread(
        target=_record_tool_error,
        args=(errors, server, "stop_cooling", ctx),
        kwargs={"expected_session_id": session_id},
    )

    thread.start()
    assert started.wait(timeout=1.0)

    _call_tool(
        server,
        "emergency_stop",
        ctx,
        reason="supersede blocked recovery",
        expected_session_id=session_id,
    )
    with pytest.raises(ValueError, match="in flight"):
        _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="earlier fault recovery command is in flight"):
        _call_tool(server, "stop_cooling", ctx)
    with pytest.raises(SessionLifecycleError, match="post-fault cooling recovery"):
        _call_tool(server, "start_roast_session", ctx)
    assert driver.actions == [
        "connect",
        "emergency_stop:setup-fault",
        "stop_cooling",
        "emergency_stop:supersede blocked recovery",
    ]

    release.set()
    thread.join(timeout=1.0)
    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], SessionLifecycleError)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.phase == "fault" and state.active is False
    assert state.heat_level_percent == 0 and state.cooling_on is True
    assert driver.actions[-1] == "emergency_stop:guarded fault recovery stop_cooling failed"


def test_guarded_recovery_containment_serializes_late_direct_emergency_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late direct e-stop cannot be overwritten by older recovery containment."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    driver.fail_start_cooling = True
    original_emergency_stop = driver.emergency_stop
    server_context = ctx.request_context.lifespan_context
    containment_started = Event()
    release_containment = Event()
    direct_barrier_attempted = Event()
    direct_thread_id: list[int] = []
    original_barrier = server_context.lifecycle_barrier

    class BarrierProbe:
        """Signal when the direct e-stop thread reaches the lifecycle barrier."""

        def __enter__(self) -> BarrierProbe:
            if direct_thread_id and get_ident() == direct_thread_id[0]:
                direct_barrier_attempted.set()
            original_barrier.acquire()
            return self

        def __exit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
        ) -> None:
            del exc_type, exc_value, traceback
            original_barrier.release()

    object.__setattr__(server_context, "lifecycle_barrier", BarrierProbe())

    def block_recovery_containment(*, reason: str) -> EmergencyStopResult:
        if reason == "guarded fault recovery start_cooling failed":
            containment_started.set()
            assert release_containment.wait(timeout=1.0)
            return EmergencyStopResult(
                driver=driver.name,
                safety_method="emergency_stop",
                heat_level_percent=0,
                fan_level_percent=100,
                cooling_on=True,
            )
        if reason == "manual emergency stop":
            return EmergencyStopResult(
                driver=driver.name,
                safety_method="emergency_stop",
                heat_level_percent=10,
                fan_level_percent=100,
                cooling_on=True,
            )
        return original_emergency_stop(reason=reason)

    monkeypatch.setattr(driver, "emergency_stop", block_recovery_containment)
    recovery_errors: list[BaseException] = []
    recovery_thread = Thread(
        target=_record_tool_error,
        args=(recovery_errors, server, "start_cooling", ctx),
        kwargs={"expected_session_id": session_id},
    )
    recovery_thread.start()
    assert containment_started.wait(timeout=1.0)

    direct_errors: list[BaseException] = []

    def call_direct_emergency_stop() -> None:
        direct_thread_id.append(get_ident())
        _record_tool_error(
            direct_errors,
            server,
            "emergency_stop",
            ctx,
            expected_session_id=session_id,
        )

    direct_thread = Thread(
        target=call_direct_emergency_stop,
    )
    direct_thread.start()
    assert direct_barrier_attempted.wait(timeout=1.0)
    assert direct_thread.is_alive()

    release_containment.set()
    recovery_thread.join(timeout=1.0)
    direct_thread.join(timeout=1.0)
    assert not recovery_thread.is_alive() and not direct_thread.is_alive()
    assert len(recovery_errors) == len(direct_errors) == 1
    assert isinstance(recovery_errors[0], RuntimeError)
    assert isinstance(direct_errors[0], SessionLifecycleError)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.heat_level_percent == 10 and state.cooling_on is True
    with pytest.raises(SessionLifecycleError, match="containment is verified"):
        _call_tool(server, "start_roast_session", ctx)


def test_legacy_fault_recovery_fences_blocked_driver_io_until_containment(
    tmp_path: Path,
) -> None:
    """Legacy cooling recovery cannot outlive a superseding guarded e-stop."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)
    started = Event()
    release = Event()
    driver.block_stop_cooling = (started, release)
    errors: list[BaseException] = []
    thread = Thread(
        target=_record_tool_error,
        args=(errors, server, "stop_cooling", ctx),
    )
    thread.start()
    assert started.wait(timeout=1.0)

    _call_tool(server, "emergency_stop", ctx, expected_session_id=session_id)
    with pytest.raises(SessionLifecycleError, match="earlier fault recovery command is in flight"):
        _call_tool(server, "stop_cooling", ctx)
    with pytest.raises(SessionLifecycleError, match="post-fault cooling recovery"):
        _call_tool(server, "start_roast_session", ctx)

    release.set()
    thread.join(timeout=1.0)
    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], SessionLifecycleError)
    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert state.heat_level_percent == 0 and state.cooling_on is True
    assert driver.actions[-1] == "emergency_stop:guarded fault recovery stop_cooling failed"


def test_guarded_start_cooling_records_each_reasserted_actuation(tmp_path: Path) -> None:
    """Each actual guarded cooling start has a distinct recovery event/result."""
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path)

    first = _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session_id)
    second = _call_tool(server, "start_cooling", ctx, expected_session_id=session_id)

    assert first.event.kind == second.event.kind == "cooling_started"
    state = _call_tool(server, "get_roast_state", ctx, session_id=session_id)
    assert [event.kind for event in state.events] == [
        "fault",
        "cooling_started",
        "cooling_stopped",
        "cooling_started",
    ]
    assert driver.actions == [
        "connect",
        "emergency_stop:setup-fault",
        "start_cooling",
        "stop_cooling",
        "start_cooling",
    ]


class RecordingRoasterDriver:
    """Driver double that records MCP boundary calls."""

    name = "recording"

    def __init__(
        self,
        *,
        fail_connect: bool = False,
        fail_heat: bool = False,
        fail_start_cooling: bool = False,
        start_cooling_stays_off: bool = False,
        partial_start_cooling_failure: bool = False,
        emergency_heat_level_percent: int = 0,
        fail_read: bool = False,
        block_connect: tuple[Event, Event] | None = None,
        block_heat: tuple[Event, Event] | None = None,
        block_drop: tuple[Event, Event] | None = None,
        block_stop_cooling: tuple[Event, Event] | None = None,
        stop_cooling_stays_on: bool = False,
        stop_cooling_heat_level_percent: int = 0,
        bean_temp_c: float | None = None,
        env_temp_c: float | None = None,
        raw_vendor_data: dict[str, str | int | float | bool | None] | None = None,
    ) -> None:
        """Initialize a deterministic recording driver."""
        self.actions: list[str] = []
        self.fail_connect = fail_connect
        self.fail_heat = fail_heat
        self.fail_start_cooling = fail_start_cooling
        self.start_cooling_stays_off = start_cooling_stays_off
        self.partial_start_cooling_failure = partial_start_cooling_failure
        self.emergency_heat_level_percent = emergency_heat_level_percent
        self.fail_read = fail_read
        self.block_connect = block_connect
        self.block_heat = block_heat
        self.block_drop = block_drop
        self.block_stop_cooling = block_stop_cooling
        self.stop_cooling_stays_on = stop_cooling_stays_on
        self.stop_cooling_heat_level_percent = stop_cooling_heat_level_percent
        self.connected = False
        self.heat_level_percent = 0
        self.fan_level_percent = 0
        self.cooling_on = False
        self.bean_temp_c = bean_temp_c
        self.env_temp_c = env_temp_c
        self.raw_vendor_data = {} if raw_vendor_data is None else dict(raw_vendor_data)

    @property
    def capabilities(self) -> object:
        """Return mock-compatible capabilities for tests."""
        return MockRoasterDriver().capabilities

    def connect(self) -> None:
        """Record connect calls."""
        self.actions.append("connect")
        if self.block_connect is not None:
            started, release = self.block_connect
            started.set()
            assert release.wait(timeout=1.0)
        if self.fail_connect:
            raise RuntimeError("connect failed")
        self.connected = True

    def disconnect(self) -> None:
        """Record disconnect calls."""
        self.actions.append("disconnect")
        self.connected = False

    def read_state(self) -> RoasterState:
        """Return the current test state."""
        if self.fail_read:
            raise RuntimeError("read failed")
        return self._state()

    def set_heat(self, *, heat_level_percent: int) -> RoasterState:
        """Record heat commands."""
        self.actions.append(f"set_heat:{heat_level_percent}")
        if self.fail_heat:
            raise RuntimeError("heat command failed")
        if self.block_heat is not None:
            started, release = self.block_heat
            started.set()
            assert release.wait(timeout=1.0)
        self.heat_level_percent = heat_level_percent
        return self._state()

    def set_fan(self, *, fan_level_percent: int) -> RoasterState:
        """Record fan commands."""
        self.actions.append(f"set_fan:{fan_level_percent}")
        self.fan_level_percent = fan_level_percent
        return self._state()

    def drop_beans(self) -> RoasterState:
        """Record drop commands and enter cooling."""
        self.actions.append("drop_beans")
        if self.block_drop is not None:
            started, release = self.block_drop
            started.set()
            assert release.wait(timeout=1.0)
        self.heat_level_percent = 0
        self.fan_level_percent = 100
        self.cooling_on = True
        return self._state()

    def start_cooling(self) -> RoasterState:
        """Record cooling-start commands."""
        self.actions.append("start_cooling")
        if self.fail_start_cooling:
            raise RuntimeError("start cooling failed")
        self.cooling_on = not self.start_cooling_stays_off
        if self.partial_start_cooling_failure:
            raise RuntimeError("partial start cooling failure")
        return self._state()

    def stop_cooling(self) -> RoasterState:
        """Record cooling-stop commands."""
        self.actions.append("stop_cooling")
        if self.block_stop_cooling is not None:
            started, release = self.block_stop_cooling
            started.set()
            assert release.wait(timeout=1.0)
        self.cooling_on = self.stop_cooling_stays_on
        self.heat_level_percent = self.stop_cooling_heat_level_percent
        return self._state()

    def emergency_stop(self, *, reason: str) -> EmergencyStopResult:
        """Record emergency-stop commands."""
        self.actions.append(f"emergency_stop:{reason}")
        self.heat_level_percent = self.emergency_heat_level_percent
        self.fan_level_percent = 100
        self.cooling_on = True
        return EmergencyStopResult(
            driver=self.name,
            safety_method="emergency_stop",
            heat_level_percent=self.heat_level_percent,
            fan_level_percent=self.fan_level_percent,
            cooling_on=self.cooling_on,
        )

    def _state(self) -> RoasterState:
        return RoasterState(
            driver=self.name,
            connected=self.connected,
            bean_temp_c=self.bean_temp_c,
            env_temp_c=self.env_temp_c,
            heat_level_percent=self.heat_level_percent,
            fan_level_percent=self.fan_level_percent,
            cooling_on=self.cooling_on,
            raw_vendor_data=self.raw_vendor_data,
        )


class FakeFirstCrackRuntime:
    """Runtime double that keeps audio-mode MCP tests network-free."""

    def __init__(
        self,
        *,
        status: str = "pending",
        reason: str | None = None,
        record_first_crack_on_process: bool = False,
        audio_running: bool = False,
        queued_window_count: int = 0,
        emitted_window_count: int = 0,
        dropped_window_count: int = 0,
        processed_window_count: int = 0,
        mic_peak_dbfs: float | None = None,
        mic_rms_dbfs: float | None = None,
        overflow_count_last_minute: int = 0,
        estimated_lost_audio_ms_last_minute: float = 0.0,
        total_overflow_count: int = 0,
        max_consecutive_overflow_count: int = 0,
        last_inference_duration_ms: float = 0.0,
        max_inference_duration_ms: float = 0.0,
        inference_overrun_count: int = 0,
    ) -> None:
        self.status = status
        self.reason = reason
        self.record_first_crack_on_process = record_first_crack_on_process
        self.audio_running = audio_running
        self.queued_window_count = queued_window_count
        self.emitted_window_count = emitted_window_count
        self.dropped_window_count = dropped_window_count
        self.processed_window_count = processed_window_count
        self.mic_peak_dbfs = mic_peak_dbfs
        self.mic_rms_dbfs = mic_rms_dbfs
        self.overflow_count_last_minute = overflow_count_last_minute
        self.estimated_lost_audio_ms_last_minute = estimated_lost_audio_ms_last_minute
        self.total_overflow_count = total_overflow_count
        self.max_consecutive_overflow_count = max_consecutive_overflow_count
        self.last_inference_duration_ms = last_inference_duration_ms
        self.max_inference_duration_ms = max_inference_duration_ms
        self.inference_overrun_count = inference_overrun_count
        self.active_session_id: str | None = None
        self.human_mark_session_ids: list[str] = []
        self._human_mark_publications: dict[object, str] = {}
        self.started_sessions: list[str] = []
        self.started_session_objects: list[RoastSession] = []
        self.processed_sessions: list[str] = []
        self.processed_after_drop_sessions: list[bool] = []
        self.stopped_sessions: list[str] = []
        self.operator_marked_sessions: list[str] = []
        self.discarded_sessions: list[str] = []

    def start_for_session(self, session: RoastSession) -> FirstCrackRuntimeSnapshot:
        self.active_session_id = session.id
        self.started_sessions.append(session.id)
        self.started_session_objects.append(session)
        return self.snapshot()

    def process_available_windows(
        self,
        *,
        session_store: RoastSessionStore,
        session: RoastSession,
    ) -> FirstCrackRuntimeSnapshot:
        self.processed_sessions.append(session.id)
        if (
            self.record_first_crack_on_process
            and session.phase == "roasting"
            and session.first_crack_at_utc is None
        ):
            session_store.record_event_snapshot(session, "first_crack_detected")
            self.status = "detected"
        return self.snapshot()

    def process_pending_windows_after_drop(
        self,
        *,
        session_store: RoastSessionStore,
        session: RoastSession,
    ) -> FirstCrackRuntimeSnapshot:
        """No-op double for the coffee-roaster-mcp#191 post-drop drain.

        Real callers never write a session event here (that's the whole
        point — see FirstCrackSessionRuntime.process_pending_windows_after_drop),
        so this fake simply records the call and returns the current snapshot.
        """
        del session_store, session
        self.processed_after_drop_sessions.append(True)
        return self.snapshot()

    def begin_observation_boundary(self, session: RoastSession, *, reason: str) -> object | None:
        """Provide the manual-boundary port required by Drop sequencing tests."""
        del session, reason
        return object()

    def resolve_observation_boundary(
        self, session: RoastSession, ticket: object | None, *, cutoff_monotonic_seconds: float
    ) -> None:
        """Accept a synthetic manual-boundary resolution for server tests."""
        del session, ticket, cutoff_monotonic_seconds

    def freeze_observation_boundary(
        self, session: RoastSession, ticket: object | None, *, reason: str
    ) -> None:
        """Accept a synthetic manual-boundary freeze for server tests."""
        del session, ticket, reason

    def observation_for_session(self, session_id: str) -> None:
        """Automatic-path double has no manual observations to retain."""
        return None

    def capture_human_mark_publication(self, session: RoastSession) -> object | None:
        """Capture the fake runtime's exact manual publication claim."""
        if self.active_session_id != session.id:
            return None
        token = object()
        self._human_mark_publications[token] = session.id
        return token

    def discard_human_mark_publication(self, publication_token: object | None) -> None:
        """Discard one unused fake publication claim."""
        if publication_token is not None:
            self._human_mark_publications.pop(publication_token, None)

    def revoke_human_mark_publication(self, session: RoastSession) -> None:
        """Revoke pending fake claims for an accepted lifecycle endpoint."""
        self._human_mark_publications = {
            token: session_id
            for token, session_id in self._human_mark_publications.items()
            if session_id != session.id
        }

    def notify_human_mark(
        self, session: RoastSession, *, publication_token: object | None = None
    ) -> FirstCrackRuntimeSnapshot:
        """Accept the registered manual mark without starting an audio capture."""
        if (
            publication_token is not None
            and self._human_mark_publications.pop(publication_token, None) != session.id
        ):
            return self.snapshot()
        self.active_session_id = session.id
        self.human_mark_session_ids.append(session.id)
        return self.snapshot()

    def stop_for_session(self, session_id: str, *, reason: str) -> FirstCrackRuntimeSnapshot:
        self.stopped_sessions.append(session_id)
        self.reason = reason
        return self.snapshot()

    def note_operator_first_crack(self, session_id: str) -> FirstCrackRuntimeSnapshot:
        """Model the #269 port: an operator mark keeps capture and scoring running."""
        self.operator_marked_sessions.append(session_id)
        return self.snapshot()

    def stop_after_failed_start(self, session_id: str, *, reason: str) -> None:
        """Model the staged failed-Start cleanup port."""
        self.stop_for_session(session_id, reason=reason)

    def finalise_for_session(self, session_id: str) -> tuple[str, str | None, bool]:
        """Report the default fake as inactive with no capture to stop."""
        del session_id
        return "not_active", None, False

    def recording_for_session(
        self, session_id: str
    ) -> tuple[object | None, RecordingArtifactPlan | None]:
        """Report no configured recorder or artifact plan for this fake."""
        del session_id
        return None, None

    def discard_queued_windows_for_session(
        self,
        session_id: str,
        *,
        reason: str,
    ) -> FirstCrackRuntimeSnapshot:
        self.discarded_sessions.append(session_id)
        self.reason = reason
        return self.snapshot()

    def shutdown(self) -> FirstCrackRuntimeSnapshot:
        return self.snapshot()

    def snapshot(self) -> FirstCrackRuntimeSnapshot:
        return FirstCrackRuntimeSnapshot(
            status=cast(FirstCrackRuntimeState, self.status),
            active_session_id=self.active_session_id,
            active=self.active_session_id is not None,
            reason=self.reason,
            audio_running=self.audio_running,
            queued_window_count=self.queued_window_count,
            emitted_window_count=self.emitted_window_count,
            dropped_window_count=self.dropped_window_count,
            processed_window_count=self.processed_window_count,
            mic_peak_dbfs=self.mic_peak_dbfs,
            mic_rms_dbfs=self.mic_rms_dbfs,
            overflow_count_last_minute=self.overflow_count_last_minute,
            estimated_lost_audio_ms_last_minute=self.estimated_lost_audio_ms_last_minute,
            total_overflow_count=self.total_overflow_count,
            max_consecutive_overflow_count=self.max_consecutive_overflow_count,
            last_inference_duration_ms=self.last_inference_duration_ms,
            max_inference_duration_ms=self.max_inference_duration_ms,
            inference_overrun_count=self.inference_overrun_count,
        )


class FakeAmbientRuntime:
    """Runtime double that keeps ambient-mode MCP tests hardware-free (#185)."""

    def __init__(
        self,
        *,
        status: str = "unavailable",
        reason: str | None = None,
        ambient_running: bool = False,
        temperature_c: float | None = None,
        humidity_percent: float | None = None,
        pressure_hpa: float | None = None,
        last_reading_monotonic_seconds: float | None = None,
    ) -> None:
        self.status = status
        self.reason = reason
        self.ambient_running = ambient_running
        self.temperature_c = temperature_c
        self.humidity_percent = humidity_percent
        self.pressure_hpa = pressure_hpa
        self.last_reading_monotonic_seconds = last_reading_monotonic_seconds
        self.active_session_id: str | None = None
        self.started_sessions: list[str] = []
        self.started_session_objects: list[RoastSession] = []
        self.stopped_sessions: list[str] = []

    def start_for_session(self, session: RoastSession) -> AmbientRuntimeSnapshot:
        self.active_session_id = session.id
        self.started_sessions.append(session.id)
        self.started_session_objects.append(session)
        return self.snapshot()

    def poll(self) -> AmbientRuntimeSnapshot:
        return self.snapshot()

    def stop_for_session(self, session_id: str, *, reason: str) -> AmbientRuntimeSnapshot:
        self.stopped_sessions.append(session_id)
        self.reason = reason
        return self.snapshot()

    def shutdown(self) -> AmbientRuntimeSnapshot:
        return self.snapshot()

    def snapshot(self) -> AmbientRuntimeSnapshot:
        return AmbientRuntimeSnapshot(
            status=cast(AmbientRuntimeState, self.status),
            active_session_id=self.active_session_id,
            reason=self.reason,
            ambient_running=self.ambient_running,
            temperature_c=self.temperature_c,
            humidity_percent=self.humidity_percent,
            pressure_hpa=self.pressure_hpa,
            last_reading_monotonic_seconds=self.last_reading_monotonic_seconds,
        )


def _ctx(server_context: ServerContext) -> Any:
    """Build the minimal context shape used by FastMCP tool functions."""
    return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=server_context))


def _set_first_crack_runtime(
    server_context: ServerContext,
    runtime: FakeFirstCrackRuntime | FirstCrackSessionRuntime,
) -> None:
    object.__setattr__(server_context, "first_crack_runtime", runtime)


def _set_ambient_runtime(
    server_context: ServerContext,
    runtime: FakeAmbientRuntime,
) -> None:
    object.__setattr__(server_context, "ambient_runtime", runtime)


def _record_tool_error(
    errors: list[BaseException],
    server: FastMCP,
    tool_name: str,
    ctx: Any,
    **kwargs: object,
) -> None:
    """Run one tool in a background thread and record any exception."""
    try:
        _call_tool(server, tool_name, ctx, **kwargs)
    except BaseException as exc:
        errors.append(exc)


def _record_tool_result(
    results: list[object],
    errors: list[BaseException],
    server: FastMCP,
    tool_name: str,
    ctx: Any,
    **kwargs: object,
) -> None:
    """Run one tool in a background thread and record its result or exception."""
    try:
        results.append(_call_tool(server, tool_name, ctx, **kwargs))
    except BaseException as exc:
        errors.append(exc)


def _call_tool(server: FastMCP, tool_name: str, ctx: Any, **kwargs: object) -> Any:
    """Call one registered FastMCP tool function directly."""
    tool_manager = server._tool_manager  # pyright: ignore[reportPrivateUsage]
    tool = tool_manager.get_tool(tool_name)
    assert tool is not None
    result = tool.fn(ctx, **kwargs)
    if inspect.isawaitable(result):
        return asyncio.run(_await_direct_tool_result(result))
    return result


async def _await_direct_tool_result(result: Awaitable[Any]) -> Any:
    """Adapt an SDK tool awaitable for synchronous in-process test calls."""
    return await result


def _cold_finalisation_context(tmp_path: Path) -> ServerContext:
    """Build a hardware-free server context for one cold-finalisation test."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text("{}\n", encoding="utf-8")
    return build_server_context(config_path=config_path)


def _record_finalisation_result(
    results: list[object], errors: list[BaseException], context: ServerContext, session_id: str
) -> None:
    """Run finalisation in a test thread and retain its outcome."""
    try:
        results.append(_finalise_cold_characterisation_session(context, session_id))
    except BaseException as exc:  # noqa: BLE001 - test thread reports exact failure.
        errors.append(exc)


class LifecycleRecordingDriver(RecordingRoasterDriver):
    """Recording driver with controllable, read-only lifecycle evidence."""

    def __init__(
        self,
        *,
        non_zero_dimension: str | None = None,
        streaming: bool = False,
        initially_connected: bool = True,
    ) -> None:
        """Initialize a safe-zero evidence double with one optional non-zero dimension."""
        super().__init__()
        self.non_zero_dimension = non_zero_dimension
        self.streaming = streaming
        self.connected = initially_connected
        self.lifecycle_evidence_calls = 0
        self.lifecycle_evidence_override: object | None = None
        self.lifecycle_evidence_error: Exception | None = None

    def read_lifecycle_evidence(self) -> DriverLifecycleEvidence:
        """Return a complete, non-actuating evidence snapshot."""
        self.lifecycle_evidence_calls += 1
        if self.lifecycle_evidence_error is not None:
            raise self.lifecycle_evidence_error
        if self.lifecycle_evidence_override is not None:
            return cast(DriverLifecycleEvidence, self.lifecycle_evidence_override)
        values: dict[str, int | bool] = {
            "heat_level_percent": 0,
            "roast_fan_level_percent": 0,
            "main_fan_level_percent": 0,
            "drum_motor_on": False,
            "cooling_motor_on": False,
            "solenoid_open": False,
        }
        if self.non_zero_dimension is not None:
            values[self.non_zero_dimension] = (
                1 if self.non_zero_dimension.endswith("percent") else True
            )
        return DriverLifecycleEvidence(
            driver=self.name,
            connected=self.connected,
            command_streaming_required=self.streaming,
            command_loop_running=self.connected if self.streaming else None,
            serial_open=self.connected if self.streaming else None,
            heat_level_percent=cast(int, values["heat_level_percent"]),
            roast_fan_level_percent=cast(int, values["roast_fan_level_percent"]),
            main_fan_level_percent=cast(int, values["main_fan_level_percent"]),
            drum_motor_on=cast(bool, values["drum_motor_on"]),
            cooling_motor_on=cast(bool, values["cooling_motor_on"]),
            solenoid_open=cast(bool, values["solenoid_open"]),
            command_send_attempts=0 if self.streaming else None,
            command_write_count=0 if self.streaming else None,
            last_command_write_size=0 if self.streaming else None,
            command_loop_error_count=0 if self.streaming else None,
            status_packet_count=0 if self.streaming else None,
            status_read_error_count=0 if self.streaming else None,
        )


class BrokenLifecycleDriver:
    """Lifecycle-evidence double for fail-closed admission paths."""

    name = "broken"

    def __init__(self, outcome: str) -> None:
        """Initialize an unreadable or malformed evidence response."""
        self.outcome = outcome

    def read_lifecycle_evidence(self) -> DriverLifecycleEvidence:
        """Raise or return a deliberately invalid evidence result."""
        if self.outcome == "raise":
            raise RuntimeError("evidence unavailable")
        return cast(DriverLifecycleEvidence, object())


class _LifecycleEvidenceSubclass(DriverLifecycleEvidence):
    """Deliberate lifecycle-evidence subclass for exact-type boundary coverage."""


class _ObservationFakeSerialTransport:
    """Minimal in-memory Hottop transport for roast-fan observation coverage."""

    def __init__(self) -> None:
        """Initialize an open, no-input transport."""
        self.is_open = True

    @property
    def in_waiting(self) -> int:
        """Return no queued serial input."""
        return 0

    def close(self) -> None:
        """Close the in-memory transport."""
        self.is_open = False

    def read(self, size: int) -> bytes:
        """Return no serial input."""
        del size
        return b""

    def write(self, data: bytes) -> int:
        """Accept one command frame without external I/O."""
        return len(data)


def _valid_lifecycle_evidence(driver: str) -> DriverLifecycleEvidence:
    """Build valid non-streaming evidence for observation-malformation tests."""
    return DriverLifecycleEvidence(
        driver=driver,
        connected=True,
        command_streaming_required=False,
        command_loop_running=None,
        serial_open=None,
        heat_level_percent=0,
        roast_fan_level_percent=0,
        main_fan_level_percent=0,
        drum_motor_on=False,
        cooling_motor_on=False,
        solenoid_open=False,
        command_send_attempts=None,
        command_write_count=None,
        last_command_write_size=None,
        command_loop_error_count=None,
        status_packet_count=None,
        status_read_error_count=None,
    )


class RetryLifecycleDriver(LifecycleRecordingDriver):
    """Lifecycle driver that withholds disconnect confirmation until a retry."""

    def __init__(self) -> None:
        """Initialize with disconnect confirmation deliberately disabled."""
        super().__init__()
        self.confirm_disconnect = False

    def disconnect(self) -> None:
        """Record every disconnect attempt and confirm only when enabled."""
        self.actions.append("disconnect")
        if self.confirm_disconnect:
            self.connected = False


class BlockingDisconnectDriver(LifecycleRecordingDriver):
    """Driver double that pauses after disconnect commit."""

    def __init__(self) -> None:
        """Create commit and release rendezvous events."""
        super().__init__()
        self.disconnect_started = Event()
        self.release_disconnect = Event()

    def disconnect(self) -> None:
        """Hold the lifecycle barrier until the test releases confirmation."""
        self.actions.append("disconnect")
        self.disconnect_started.set()
        assert self.release_disconnect.wait(timeout=1.0)
        self.connected = False


class RetryFinalisationSampler:
    """Sampler double that reports one optional bounded join timeout."""

    def __init__(self, *, alive_on_first: bool = True) -> None:
        """Initialize the deterministic join sequence."""
        self.alive_on_first = alive_on_first
        self.calls = 0

    def stop_and_join_for_finalisation(self, session_id: str) -> SamplerFinalisationEvidence:
        """Return one timeout observation followed by a joined sampler."""
        del session_id
        self.calls += 1
        return SamplerFinalisationEvidence(
            owned_by_session_before_stop=True,
            thread_alive_after_join=self.alive_on_first and self.calls == 1,
            last_error=None,
        )


class RetryFinalisationRuntime(FakeFirstCrackRuntime):
    """Runtime double that fails its first bounded finalise call only."""

    def __init__(self) -> None:
        """Initialize the finalisation attempt counter."""
        super().__init__()
        self.calls = 0

    def finalise_for_session(self, session_id: str) -> tuple[str, str | None, bool]:
        """Report one stop failure followed by a clean stopped state."""
        del session_id
        self.calls += 1
        if self.calls == 1:
            return "stop_failed", "test stop failure", True
        return "not_active", None, False

    def recording_for_session(self, session_id: str) -> tuple[None, None]:
        """Keep recording out of this runtime-stage test."""
        del session_id
        return None, None


class RecordingFailureRuntime(FakeFirstCrackRuntime):
    """Runtime double with one generated recording artifact omitted."""

    def __init__(self, root: Path, failure: str) -> None:
        """Create a recording plan with a selected terminal failure."""
        super().__init__()
        primary, sidecar, annotation = root / "p.wav", root / "r.json", root / "a.json"
        primary.write_bytes(b"x" * 44)
        if failure != "recording_sidecar":
            sidecar.write_text("{}", encoding="utf-8")
        if failure != "annotation_sidecar":
            annotation.write_text("{}", encoding="utf-8")
        self.plan = RecordingArtifactPlan(primary, sidecar, annotation, ())
        self.recorder = SimpleNamespace(
            started_monotonic_seconds=None if failure == "not_started" else 1.0
        )

    def finalise_for_session(self, session_id: str) -> tuple[str, None, bool]:
        """Report a stopped capture without inference."""
        del session_id
        return "not_active", None, False

    def recording_for_session(self, session_id: str) -> tuple[object, RecordingArtifactPlan]:
        """Return the generated plan."""
        del session_id
        return self.recorder, self.plan


class BlockingFinalisationRuntime(FakeFirstCrackRuntime):
    """First-crack runtime double that exposes a deterministic teardown race."""

    def __init__(self) -> None:
        """Initialize stage-two rendezvous events."""
        super().__init__()
        self.finalise_started = Event()
        self.release_finalise = Event()

    def finalise_for_session(self, session_id: str) -> tuple[str, None, bool]:
        """Block after admission until the test applies an emergency stop."""
        assert session_id == self.active_session_id or self.active_session_id is None
        self.finalise_started.set()
        assert self.release_finalise.wait(timeout=1.0)
        return "not_active", None, False

    def recording_for_session(self, session_id: str) -> tuple[None, None]:
        """Return no recording plan for a disabled first-crack configuration."""
        del session_id
        return None, None


_COLD_TEMPERATURE_VENDOR: dict[str, str | int | float | bool | None] = {
    "temperature_unit": "celsius",
    "resolved_temperature_unit": "celsius",
    "raw_bean_temperature": 21,
    "raw_env_temperature": 22,
    "status_packet_count": 7,
    "ignored_temperature_packet_count": 2,
    "status_read_error_count": 1,
    "command_loop_error_count": 3,
}
_COLD_TEMPERATURE_OBSERVED = ColdTemperatureProjection(
    projection_version=1,
    outcome="observed",
    configured_temperature_unit="celsius",
    reported_temperature_unit="celsius",
    last_packet_valid=True,
    last_packet_bean_temp_c=21.0,
    last_packet_env_temp_c=22.0,
    retained_bean_temp_c=21.0,
    retained_env_temp_c=22.0,
    value_agreement="agree",
    status_packet_count=7,
    ignored_temperature_packet_count=2,
    status_read_error_count=1,
    command_loop_error_count=3,
)


class ColdTemperatureCountingDriver(LifecycleRecordingDriver):
    """Hottop-named lifecycle double that counts state reads and discriminates sources."""

    name = HOTTOP_DRIVER_NAME

    def __init__(self) -> None:
        """Initialize valid Celsius Hottop facts and a disagreeing lifecycle source."""
        super().__init__()
        self.bean_temp_c = 21.0
        self.env_temp_c = 22.0
        self.raw_vendor_data = dict(_COLD_TEMPERATURE_VENDOR)
        self.read_state_calls = 0
        evidence = _valid_lifecycle_evidence(HOTTOP_DRIVER_NAME)
        # Lifecycle counters deliberately disagree with the state snapshot.
        object.__setattr__(evidence, "status_packet_count", 99)
        object.__setattr__(evidence, "status_read_error_count", 98)
        object.__setattr__(evidence, "command_loop_error_count", 97)
        self.lifecycle_evidence_override = evidence

    def read_state(self) -> RoasterState:
        """Count every driver-state read."""
        self.read_state_calls += 1
        state = super().read_state()
        # Later reads would disagree, so any second read is visible in the projection.
        self.raw_vendor_data["status_packet_count"] = 8
        return state


class _ReceiptReportTransport:
    """In-memory serial transport used only to prepare cached receipt observations."""

    def __init__(self) -> None:
        """Initialize an open transport with an empty receive queue."""
        self.is_open = True
        self.read_calls = 0
        self.waiting_calls = 0
        self.write_calls = 0
        self.close_calls = 0
        self._queued = bytearray()

    @property
    def in_waiting(self) -> int:
        """Return the queued byte count and record the setup probe."""
        self.waiting_calls += 1
        return len(self._queued)

    def close(self) -> None:
        """Record a close without accessing a device."""
        self.close_calls += 1
        self.is_open = False

    def read(self, size: int) -> bytes:
        """Return up to ``size`` queued setup bytes."""
        self.read_calls += 1
        chunk = bytes(self._queued[:size])
        del self._queued[:size]
        return chunk

    def write(self, data: bytes) -> int:
        """Record a write without transmitting bytes."""
        self.write_calls += 1
        return len(data)

    def queue(self, data: bytes) -> None:
        """Append deterministic packet bytes for pre-request setup."""
        self._queued.extend(data)


class _ReceiptClock:
    """Deterministic receipt clock for the in-memory Hottop setup."""

    def __init__(self, value: float = 1.0) -> None:
        """Initialize the current host-clock value."""
        self.value = value

    def __call__(self) -> float:
        """Return the current deterministic host-clock value."""
        return self.value


class _ReceiptCountingHottopDriver(HottopRoasterDriver):
    """Real Hottop adapter with counters for the registered cold-read boundary."""

    def __init__(
        self,
        *,
        port: str,
        receipt_report: str,
        serial_factory: Callable[..., _ReceiptReportTransport],
        reception_clock: Callable[[], float],
    ) -> None:
        """Initialize the real adapter and snapshot-call counters."""
        super().__init__(
            port=port,
            receipt_report=cast(Any, receipt_report),
            serial_factory=serial_factory,
            reception_clock=reception_clock,
        )
        self.combined_reads = 0
        self.read_state_calls = 0
        self.lifecycle_evidence_calls = 0

    def read_state(self) -> RoasterState:
        """Count ordinary snapshot calls."""
        self.read_state_calls += 1
        return super().read_state()

    def read_state_and_receipt_observation(self) -> tuple[RoasterState, HottopReceiptObservation]:
        """Count atomic receipt snapshots while retaining the real implementation."""
        self.combined_reads += 1
        return super().read_state_and_receipt_observation()

    def read_lifecycle_evidence(self) -> DriverLifecycleEvidence:
        """Count the existing read-only lifecycle observation."""
        self.lifecycle_evidence_calls += 1
        return super().read_lifecycle_evidence()


def _receipt_status_packet(*, bean: int = 197, environment: int = 202) -> bytes:
    """Build one valid Celsius status packet for receipt-observer setup."""
    packet = bytearray(HOTTOP_PACKET_LENGTH)
    packet[: len(HOTTOP_PACKET_PREFIX)] = HOTTOP_PACKET_PREFIX
    packet[23] = environment // 256
    packet[24] = environment % 256
    packet[25] = bean // 256
    packet[26] = bean % 256
    packet[-1] = calculate_hottop_packet_checksum(packet)
    return bytes(packet)


def _receipt_reporting_context(
    tmp_path: Path,
) -> tuple[ServerContext, _ReceiptCountingHottopDriver, _ReceiptReportTransport, _ReceiptClock]:
    """Build one cold-read context around a real adapter and fake transport."""
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(
        context,
        "config",
        dataclasses.replace(
            context.config,
            roaster=RoasterConfig(
                driver=HOTTOP_DRIVER_NAME,
                port="fake",
                temperature_unit="celsius",
                temperature_unit_explicit=True,
                hottop_receipt_report="observe/v1",
            ),
        ),
    )
    transport = _ReceiptReportTransport()
    clock = _ReceiptClock()

    def serial_factory(*_args: object, **_kwargs: object) -> _ReceiptReportTransport:
        """Return the sole in-memory setup transport."""
        return transport

    driver = _ReceiptCountingHottopDriver(
        port="fake",
        receipt_report="observe/v1",
        serial_factory=serial_factory,
        reception_clock=clock,
    )
    with driver._state_lock:  # pyright: ignore[reportPrivateUsage]
        driver._serial = transport  # pyright: ignore[reportPrivateUsage]
        driver._connected = True  # pyright: ignore[reportPrivateUsage]
        driver._begin_receipt_report_handle()  # pyright: ignore[reportPrivateUsage]
    object.__setattr__(context, "roaster_driver", driver)
    return context, driver, transport, clock


def _prepare_receipt_read(
    driver: _ReceiptCountingHottopDriver,
    transport: _ReceiptReportTransport,
    clock: _ReceiptClock,
    data: bytes,
) -> None:
    """Record one drained floor then cache a receipt before the server request."""
    driver._read_status_packet_with_receipt_report(transport)  # pyright: ignore[reportPrivateUsage]
    clock.value += 1.0
    transport.queue(data)
    driver._read_status_packet_with_receipt_report(transport)  # pyright: ignore[reportPrivateUsage]


def test_registered_cold_read_flattens_one_cached_complete_receipt(tmp_path: Path) -> None:
    """An opted-in cold read adds the fixed receipt keys without request-time transport I/O."""
    context, driver, transport, clock = _receipt_reporting_context(tmp_path)
    _prepare_receipt_read(driver, transport, clock, _receipt_status_packet())
    session = context.session_store.start_session(purpose="cold_characterisation")
    base_state = driver.read_state()
    request_counts = (
        transport.read_calls,
        transport.waiting_calls,
        transport.write_calls,
        transport.close_calls,
    )

    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context), session_id=session.id)

    assert driver.combined_reads == 1
    assert driver.read_state_calls == 1  # The pre-request baseline only.
    assert driver.lifecycle_evidence_calls == 1
    assert (
        transport.read_calls,
        transport.waiting_calls,
        transport.write_calls,
        transport.close_calls,
    ) == request_counts
    assert state.device_state is not None
    raw = state.device_state.raw_vendor_data
    receipt_keys = {key for key in raw if key.startswith("hottop_receipt_v1_")}
    expected_receipt_keys = {
        f"hottop_receipt_v1_{field}"
        for field in mcp_server._COLD_RECEIPT_REPORT_FIELDS  # pyright: ignore[reportPrivateUsage]
    }
    assert receipt_keys == expected_receipt_keys
    assert raw["hottop_receipt_v1_outcome"] == "complete_celsius_packet_received"
    assert raw["hottop_receipt_v1_latest_bean_temp_c"] == 197.0
    assert raw["hottop_receipt_v1_latest_env_temp_c"] == 202.0
    assert raw["hottop_receipt_v1_defects"] == ""
    assert all(type(value) in (str, int, float, bool, type(None)) for value in raw.values())
    assert all(not isinstance(value, (dict, list, tuple)) for value in raw.values())
    assert not any(key.startswith("hottop_receipt_v1_") for key in base_state.raw_vendor_data)
    assert {key: raw[key] for key in base_state.raw_vendor_data} == base_state.raw_vendor_data
    assert state.device_state.bean_temp_c == base_state.bean_temp_c
    assert state.device_state.env_temp_c == base_state.env_temp_c
    receipt_json = json.dumps(
        {key: raw[key] for key in receipt_keys}, separators=(",", ":")
    ).encode()
    assert len(receipt_json) <= 2048
    assert len(json.dumps(raw, separators=(",", ":")).encode()) <= 8192


@pytest.mark.parametrize(
    ("data", "expected_defect"),
    (
        (_receipt_status_packet() + b"x" * 12, "parser_remainder"),
        (_receipt_status_packet() * 7, "backlog_visible"),
    ),
)
def test_registered_cold_read_retains_cached_partial_and_queued_receipt_distinctions(
    tmp_path: Path,
    data: bytes,
    expected_defect: str,
) -> None:
    """Cached parser and queue defects are exposed as one flat ordered diagnostic string."""
    context, driver, transport, clock = _receipt_reporting_context(tmp_path)
    _prepare_receipt_read(driver, transport, clock, data)
    session = context.session_store.start_session(purpose="cold_characterisation")

    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context), session_id=session.id)

    assert driver.combined_reads == 1
    assert driver.read_state_calls == 0
    assert state.device_state is not None
    raw = state.device_state.raw_vendor_data
    assert raw["hottop_receipt_v1_outcome"] == "receipt_unusable"
    assert expected_defect in cast(str, raw["hottop_receipt_v1_defects"]).split(",")
    assert raw["hottop_receipt_v1_latest_bean_temp_c"] is None
    assert raw["hottop_receipt_v1_latest_env_temp_c"] is None


def test_registered_cold_read_reports_no_receipt_from_one_cached_atomic_snapshot(
    tmp_path: Path,
) -> None:
    """A fresh opted-in cold session emits its fixed no-receipt map without transport I/O."""
    context, driver, transport, _clock = _receipt_reporting_context(tmp_path)
    session = context.session_store.start_session(purpose="cold_characterisation")
    request_counts = (
        transport.read_calls,
        transport.waiting_calls,
        transport.write_calls,
        transport.close_calls,
    )

    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context), session_id=session.id)

    assert driver.combined_reads == 1
    assert driver.read_state_calls == 0
    assert state.device_state is not None
    raw = state.device_state.raw_vendor_data
    assert raw["hottop_receipt_v1_outcome"] == "no_receipt"
    assert raw["hottop_receipt_v1_receipt_sequence"] == 0
    assert (
        transport.read_calls,
        transport.waiting_calls,
        transport.write_calls,
        transport.close_calls,
    ) == request_counts


def test_registered_cold_read_drops_receipt_after_final_session_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A receipt held for cold session A cannot decorate replacement session B."""
    context, driver, transport, clock = _receipt_reporting_context(tmp_path)
    _prepare_receipt_read(driver, transport, clock, _receipt_status_packet())
    initial = context.session_store.start_session(purpose="cold_characterisation")
    original_observe = mcp_server._observe_cold_characterisation_roast_fan  # pyright: ignore[reportPrivateUsage]

    def replace_after_observation(
        server_context: ServerContext,
        *,
        session: RoastSession,
        driver_state: RoasterState,
    ) -> ColdCharacterisationObservation | None:
        """Replace the source session after existing reconciliation work has started."""
        observation = original_observe(server_context, session=session, driver_state=driver_state)
        initial.monotonic_stop = initial.monotonic_start
        context.session_store.start_session(purpose="cold_characterisation")
        return observation

    monkeypatch.setattr(
        mcp_server,
        "_observe_cold_characterisation_roast_fan",
        replace_after_observation,
    )

    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context), session_id=initial.id)

    assert driver.combined_reads == 1
    assert state.session_id == initial.id and not state.active
    assert state.device_state is not None
    assert not any(
        key.startswith("hottop_receipt_v1_") for key in state.device_state.raw_vendor_data
    )


def test_registered_cold_read_uses_malformed_fixed_receipt_map_without_changing_legacy_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed report remains a non-fatal, fixed-key diagnostic response."""
    context, driver, transport, clock = _receipt_reporting_context(tmp_path)
    _prepare_receipt_read(driver, transport, clock, _receipt_status_packet())
    session = context.session_store.start_session(purpose="cold_characterisation")
    baseline = driver.read_state()

    def malformed_report(_observation: object) -> object:
        """Return a deliberately invalid projection boundary value."""
        return object()

    monkeypatch.setattr(mcp_server, "project_cold_receipt_report", malformed_report)

    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context), session_id=session.id)

    assert state.device_state is not None
    raw = state.device_state.raw_vendor_data
    assert raw["hottop_receipt_v1_outcome"] == "malformed"
    assert raw["hottop_receipt_v1_defects"] == ""
    assert {key: raw[key] for key in baseline.raw_vendor_data} == baseline.raw_vendor_data


@pytest.mark.parametrize(("purpose", "stop"), (("roast", False), ("cold_characterisation", True)))
def test_receipt_reporting_is_absent_outside_the_latest_active_cold_session(
    tmp_path: Path,
    purpose: SessionPurpose,
    stop: bool,
) -> None:
    """Opted receipt reporting does not broaden ordinary or historical state reads."""
    context, driver, transport, clock = _receipt_reporting_context(tmp_path)
    _prepare_receipt_read(driver, transport, clock, _receipt_status_packet())
    session = context.session_store.start_session(purpose=purpose)
    if stop:
        session.monotonic_stop = session.monotonic_start

    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context), session_id=session.id)

    assert driver.combined_reads == 0
    assert driver.read_state_calls == 1
    assert state.device_state is not None
    assert not any(
        key.startswith("hottop_receipt_v1_") for key in state.device_state.raw_vendor_data
    )
    assert transport.write_calls == 0


def test_flat_receipt_report_worst_case_values_remain_within_registered_size_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The closed 22-key receipt map remains below its measured compact JSON bound."""
    report = mcp_server.ColdReceiptReport(
        receipt_report_version=1,
        outcome="receipt_unusable",
        defects=tuple(sorted(mcp_server._COLD_RECEIPT_REPORT_DEFECTS)),  # pyright: ignore[reportPrivateUsage]
        same_handle_epoch=True,
        read_returned_age_seconds=1.7976931348623157e308,
        drained_floor_present=True,
        drained_floor_age_seconds=1.7976931348623157e308,
        queued_before_read=2**53 - 1,
        queued_after_read=2**53 - 1,
        requested_byte_count=2**53 - 1,
        returned_byte_count=2**53 - 1,
        packet_count=2**53 - 1,
        skipped_byte_count=2**53 - 1,
        prior_tail_length=2**53 - 1,
        tail_length=2**53 - 1,
        latest_bean_temp_c=1.7976931348623157e308,
        latest_env_temp_c=1.7976931348623157e308,
        receipt_sequence=2**53 - 1,
        observer_discard_count=2**53 - 1,
    )

    def worst_case_report(_observation: object) -> mcp_server.ColdReceiptReport:
        """Return the prebuilt bounded projection."""
        return report

    monkeypatch.setattr(mcp_server, "project_cold_receipt_report", worst_case_report)

    raw = mcp_server._flatten_cold_receipt_report(object())  # pyright: ignore[reportPrivateUsage]

    assert len(raw) == 22
    assert len(json.dumps(raw, separators=(",", ":")).encode()) <= 2048


def test_cold_temperature_projection_uses_single_state_snapshot(tmp_path: Path) -> None:
    """M7: one `read_state` and one lifecycle read; counters equal the same response."""
    context = _cold_finalisation_context(tmp_path)
    driver = ColdTemperatureCountingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")

    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context), session_id=session.id)

    assert driver.read_state_calls == 1
    assert driver.lifecycle_evidence_calls == 1
    assert state.cold_temperature_projection == _COLD_TEMPERATURE_OBSERVED
    assert state.cold_characterisation_observation == ColdCharacterisationObservation("observed", 0)
    raw = state.device_state.raw_vendor_data
    projection = state.cold_temperature_projection
    assert (
        projection.status_packet_count,
        projection.ignored_temperature_packet_count,
        projection.status_read_error_count,
        projection.command_loop_error_count,
    ) == (
        raw["status_packet_count"],
        raw["ignored_temperature_packet_count"],
        raw["status_read_error_count"],
        raw["command_loop_error_count"],
    )


def test_cold_temperature_projection_is_null_for_roast_sessions(tmp_path: Path) -> None:
    """A9: normal roasts get an outer `None` with no lifecycle read."""
    context = _cold_finalisation_context(tmp_path)
    driver = ColdTemperatureCountingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="roast")

    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context), session_id=session.id)

    assert state.cold_temperature_projection is None
    assert state.cold_characterisation_observation is None
    assert driver.read_state_calls == 1
    assert driver.lifecycle_evidence_calls == 0


def test_cold_temperature_projection_is_not_eligible_for_stale_or_inactive_sessions(
    tmp_path: Path,
) -> None:
    """Ineligible cold sessions project `not_eligible` with no lifecycle read."""
    context = _cold_finalisation_context(tmp_path)
    driver = ColdTemperatureCountingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    server = create_mcp_server()
    first = context.session_store.start_session(purpose="cold_characterisation")
    first.monotonic_stop = first.monotonic_start

    inactive = _call_tool(server, "get_roast_state", _ctx(context), session_id=first.id)
    context.session_store.start_session(purpose="cold_characterisation")
    older = _call_tool(server, "get_roast_state", _ctx(context), session_id=first.id)

    assert inactive.cold_temperature_projection == COLD_TEMPERATURE_NOT_ELIGIBLE
    assert older.cold_temperature_projection == COLD_TEMPERATURE_NOT_ELIGIBLE
    assert driver.read_state_calls == 2
    assert driver.lifecycle_evidence_calls == 0


def test_cold_temperature_projection_is_unsupported_for_non_hottop_driver(
    tmp_path: Path,
) -> None:
    """M10: a non-Hottop driver keeps the roast-fan observation and is unsupported."""
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "roaster_driver", LifecycleRecordingDriver())
    session = context.session_store.start_session(purpose="cold_characterisation")

    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context), session_id=session.id)

    assert state.cold_temperature_projection is not None
    assert state.cold_temperature_projection.outcome == "unsupported"
    assert state.cold_characterisation_observation == ColdCharacterisationObservation("observed", 0)


def test_cold_temperature_projection_is_malformed_without_breaking_polling(
    tmp_path: Path,
) -> None:
    """A malformed Hottop snapshot leaves the tool and roast-fan observation working."""
    context = _cold_finalisation_context(tmp_path)
    driver = ColdTemperatureCountingDriver()
    driver.raw_vendor_data["status_packet_count"] = True
    object.__setattr__(context, "roaster_driver", driver)
    session = context.session_store.start_session(purpose="cold_characterisation")

    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context), session_id=session.id)

    assert state.cold_temperature_projection is not None
    assert dataclasses.asdict(state.cold_temperature_projection) == dataclasses.asdict(
        ColdTemperatureProjection(projection_version=1, outcome="malformed")
    )
    assert state.cold_characterisation_observation == ColdCharacterisationObservation("observed", 0)


@pytest.mark.parametrize(
    ("initial_purpose", "replacement_purpose", "stop_initial", "expected"),
    (
        ("cold_characterisation", None, True, "not_eligible"),
        ("cold_characterisation", "cold_characterisation", True, "not_eligible"),
        ("cold_characterisation", "roast", True, None),
        ("roast", "cold_characterisation", True, "not_eligible"),
        ("roast", None, False, None),
        ("cold_characterisation", None, False, "observed"),
    ),
)
def test_cold_temperature_projection_reconciles_final_session_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    initial_purpose: SessionPurpose,
    replacement_purpose: SessionPurpose | None,
    stop_initial: bool,
    expected: str | None,
) -> None:
    """C4/M8: the projection re-admits against the final session with the shared predicate."""
    context = _cold_finalisation_context(tmp_path)
    driver = ColdTemperatureCountingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    initial = context.session_store.start_session(purpose=initial_purpose)
    original_observe = mcp_server._observe_cold_characterisation_roast_fan  # pyright: ignore[reportPrivateUsage]

    def observe_then_transition(
        server_context: ServerContext,
        *,
        session: RoastSession,
        driver_state: RoasterState,
    ) -> ColdCharacterisationObservation | None:
        """Finalise or replace the observed session after the projection is computed."""
        observation = original_observe(
            server_context,
            session=session,
            driver_state=driver_state,
        )
        if stop_initial:
            initial.monotonic_stop = initial.monotonic_start
        if replacement_purpose is not None:
            context.session_store.start_session(purpose=replacement_purpose)
        return observation

    monkeypatch.setattr(
        mcp_server,
        "_observe_cold_characterisation_roast_fan",
        observe_then_transition,
    )
    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context))

    if expected is None:
        assert state.cold_temperature_projection is None
    elif expected == "observed":
        assert state.cold_temperature_projection == _COLD_TEMPERATURE_OBSERVED
    else:
        assert state.cold_temperature_projection == COLD_TEMPERATURE_NOT_ELIGIBLE
    assert driver.read_state_calls == 1
    expected_lifecycle_calls = 1 if initial_purpose == "cold_characterisation" else 0
    assert driver.lifecycle_evidence_calls == expected_lifecycle_calls


def test_cold_temperature_projection_fails_closed_on_same_id_purpose_transition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C4: initial roast becoming the same-id final cold session is `not_eligible`."""
    context = _cold_finalisation_context(tmp_path)
    driver = ColdTemperatureCountingDriver()
    object.__setattr__(context, "roaster_driver", driver)
    initial = context.session_store.start_session(purpose="roast")
    original_observe = mcp_server._observe_cold_characterisation_roast_fan  # pyright: ignore[reportPrivateUsage]

    def observe_then_change_purpose(
        server_context: ServerContext,
        *,
        session: RoastSession,
        driver_state: RoasterState,
    ) -> ColdCharacterisationObservation | None:
        """Switch the same active, latest session to cold after the projection step."""
        observation = original_observe(
            server_context,
            session=session,
            driver_state=driver_state,
        )
        initial.purpose = "cold_characterisation"
        return observation

    monkeypatch.setattr(
        mcp_server,
        "_observe_cold_characterisation_roast_fan",
        observe_then_change_purpose,
    )
    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context))

    assert state.session_id == initial.id
    assert state.active is True
    assert state.session_purpose == "cold_characterisation"
    projection = state.cold_temperature_projection
    assert projection == COLD_TEMPERATURE_NOT_ELIGIBLE
    assert projection.projection_version == 1
    assert projection.outcome == "not_eligible"
    for field in dataclasses.fields(ColdTemperatureProjection):
        if field.name not in {"projection_version", "outcome"}:
            assert getattr(projection, field.name) is None, field.name
    assert driver.read_state_calls == 1
    assert driver.lifecycle_evidence_calls == 0


def test_cold_temperature_projection_keeps_roast_fan_ordering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M9: the projection adds no read and leaves the poll ordering unchanged."""
    order: list[str] = []

    class OrderedDriver(ColdTemperatureCountingDriver):
        """Counting double that retains read ordering."""

        def read_state(self) -> RoasterState:
            """Record the ordinary driver-state read."""
            order.append("read_state")
            return super().read_state()

        def read_lifecycle_evidence(self) -> DriverLifecycleEvidence:
            """Record the read-only lifecycle evidence call."""
            order.append("read_lifecycle_evidence")
            return super().read_lifecycle_evidence()

    context = _cold_finalisation_context(tmp_path)
    driver = OrderedDriver()
    runtime = FakeFirstCrackRuntime()
    object.__setattr__(context, "roaster_driver", driver)
    _set_first_crack_runtime(context, runtime)
    session = context.session_store.start_session(purpose="cold_characterisation")
    original_telemetry = context.session_store.record_active_telemetry_sample
    original_detector = runtime.process_available_windows

    def record_telemetry(*args: object, **kwargs: object) -> RoastSession | None:
        """Record telemetry side-effect position while preserving store behaviour."""
        order.append("telemetry")
        return original_telemetry(*args, **kwargs)

    def process_detector(*args: object, **kwargs: object) -> FirstCrackRuntimeSnapshot:
        """Record detector side-effect position while preserving fake behaviour."""
        order.append("detector")
        return original_detector(*args, **kwargs)

    monkeypatch.setattr(context.session_store, "record_active_telemetry_sample", record_telemetry)
    monkeypatch.setattr(runtime, "process_available_windows", process_detector)

    state = _call_tool(create_mcp_server(), "get_roast_state", _ctx(context), session_id=session.id)

    assert order == ["read_state", "read_lifecycle_evidence", "telemetry", "detector"]
    assert state.cold_temperature_projection == _COLD_TEMPERATURE_OBSERVED
    assert state.cold_characterisation_observation == ColdCharacterisationObservation("observed", 0)


def test_cold_temperature_projection_schema_is_additive_and_closed() -> None:
    """The output schema adds one optional projection with the closed outcome enum."""
    tool = create_mcp_server()._tool_manager.get_tool("get_roast_state")  # pyright: ignore[reportPrivateUsage]
    assert tool is not None
    schema = cast(dict[str, object], tool.output_schema)
    definitions = cast(dict[str, object], schema["$defs"])
    projection = cast(dict[str, object], definitions["ColdTemperatureProjection"])
    properties = cast(dict[str, object], projection["properties"])
    outcome = cast(dict[str, object], properties["outcome"])
    expected = {field.name for field in dataclasses.fields(ColdTemperatureProjection)}
    assert set(properties) == expected
    assert outcome["enum"] == [
        "observed",
        "awaiting_first_packet",
        "not_eligible",
        "unsupported",
        "malformed",
    ]
    assert "cold_temperature_projection" not in cast(list[str], schema.get("required", []))


def test_registered_hottop_reception_evidence_schema_preserves_frozen_shapes() -> None:
    """Keep the registered evidence row and settlement required lists wire-exact."""
    server = create_hottop_simulation_mcp_server(
        config_path="not-read-for-discovery.yaml",
        composition=HottopSimulationComposition(
            clock=lambda: 0.0,
            receipt_age_bound_seconds=1.0,
        ),
    )
    tool = server._tool_manager.get_tool(  # pyright: ignore[reportPrivateUsage]
        "get_hottop_reception_evidence"
    )
    assert tool is not None
    schema = cast(dict[str, object], tool.output_schema)
    assert schema["type"] == "object"
    evidence_row = cast(list[dict[str, object]], schema["oneOf"])[0]
    evidence_properties = cast(dict[str, object], evidence_row["properties"])
    assert evidence_properties["driver_read"] == {"const": "invoked"}

    record_schema = cast(dict[str, object], evidence_properties["record"])
    record_properties = cast(dict[str, object], record_schema["properties"])
    settlements = cast(dict[str, object], record_properties["command_settlements"])
    settlement_properties = cast(dict[str, object], settlements["properties"])
    expected_required = [
        "transition",
        "transition_seq",
        "result",
        "attempt_seq",
        "physical_effect",
    ]
    for name in ("drop", "emergency"):
        settlement_property = cast(dict[str, object], settlement_properties[name])
        settlement_options = cast(list[dict[str, object]], settlement_property["anyOf"])
        settlement_schema = settlement_options[0]
        assert settlement_schema["required"] == expected_required


def test_capture_evidence_real_stdio_has_closed_boundary_and_stopped_owner(tmp_path: Path) -> None:
    """The registered tool preserves legacy discovery and SDK-boundary semantics."""
    asyncio.run(_capture_evidence_real_stdio(tmp_path))


async def _capture_evidence_real_stdio(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    config = tmp_path / "capture-evidence.yaml"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {tmp_path / 'logs'}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "none",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )
    bootstrap = {"capture_protocol": "capture_evidence/v1", "intent": "bootstrap"}
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        tools = cast(Any, await asyncio.wait_for(client.list_tools(), 5))
        names = {tool.name for tool in tools.tools}
        assert {"get_capture_evidence", "get_server_info", "start_roast_session"} <= names
        schema = next(
            tool.inputSchema for tool in tools.tools if tool.name == "get_capture_evidence"
        )
        assert schema["type"] == "object"
        assert len(schema["oneOf"]) == 2

        malformed = await asyncio.wait_for(
            client.call_tool("get_capture_evidence", {**bootstrap, "extra": True}), 5
        )
        assert malformed.isError
        for malformed_request in (
            {"capture_protocol": None, "intent": "bootstrap"},
            {"capture_protocol": "capture_evidence/v1", "intent": "current_session"},
            {
                "capture_protocol": "capture_evidence/v1",
                "intent": "current_session",
                "expected_session_id": 7,
            },
        ):
            malformed = await asyncio.wait_for(
                client.call_tool("get_capture_evidence", malformed_request), 5
            )
            assert malformed.isError
        typed_empty = await asyncio.wait_for(
            client.call_tool(
                "get_capture_evidence",
                {
                    "capture_protocol": "capture_evidence/v1",
                    "intent": "current_session",
                    "expected_session_id": "unknown",
                },
            ),
            5,
        )
        assert typed_empty.structuredContent == {
            "result": {
                "capture_protocol": "capture_evidence/v1",
                "intent": "current_session",
                "outcome": "refused",
                "reason": "no_session",
                "session_id": None,
                "session_state": None,
                "recorder_generation": None,
                "publication_sequence": None,
                "age_seconds": None,
                "inputs": [],
            }
        }
        bootstrapped = await asyncio.wait_for(
            client.call_tool("get_capture_evidence", bootstrap), 5
        )
        assert bootstrapped.structuredContent == {
            "result": {
                "capture_protocol": "capture_evidence/v1",
                "intent": "bootstrap",
                "capability": "manual_mock_capture",
            }
        }
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert started.structuredContent is not None
        session_id = cast(str, started.structuredContent["session"]["session_id"])
        wrong = await asyncio.wait_for(
            client.call_tool(
                "get_capture_evidence",
                {
                    "capture_protocol": "capture_evidence/v1",
                    "intent": "current_session",
                    "expected_session_id": "other-session",
                },
            ),
            5,
        )
        assert wrong.structuredContent is not None
        assert wrong.structuredContent["result"]["reason"] == "wrong_session"
        assert wrong.structuredContent["result"]["session_id"] is None
        stopped = await asyncio.wait_for(client.call_tool("emergency_stop", {}), 5)
        assert not stopped.isError
        evidence = await asyncio.wait_for(
            client.call_tool(
                "get_capture_evidence",
                {
                    "capture_protocol": "capture_evidence/v1",
                    "intent": "current_session",
                    "expected_session_id": session_id,
                },
            ),
            5,
        )
        assert evidence.structuredContent is not None
        assert evidence.structuredContent["result"]["session_id"] == session_id
        assert evidence.structuredContent["result"]["session_state"] == "stopped"


def test_capture_evidence_argument_adapter_fails_closed_for_undeclared_or_ignored_binding() -> None:
    """The capture adapter accepts only a declared, copied SDK argument binding."""
    for metadata in (
        _DynamicArgModelMetadataProbe.model_validate(
            {"marker": "dynamic-only", "arg_model": _AdapterOriginalArguments}
        ),
        _IgnoringCopyMetadataProbe(
            arg_model=_AdapterOriginalArguments,
            marker="ignores-update",
        ),
    ):
        parameters = {"old": "parameters"}
        tool = SimpleNamespace(fn_metadata=metadata, parameters=parameters)

        def get_capture_tool(
            name: str, *, capture_tool: SimpleNamespace = tool
        ) -> SimpleNamespace | None:
            """Return only the bounded capture-evidence metadata probe."""
            return capture_tool if name == "get_capture_evidence" else None

        mcp = cast(
            FastMCP,
            SimpleNamespace(_tool_manager=SimpleNamespace(get_tool=get_capture_tool)),
        )
        with pytest.raises(RuntimeError, match="argument adapter is unsupported"):
            mcp_server._install_capture_evidence_argument_adapter(mcp)  # pyright: ignore[reportPrivateUsage]
        assert tool.fn_metadata is metadata
        assert tool.parameters is parameters


@pytest.mark.parametrize("stage", ["loader", "backend", "sink", "none"])
def test_manual_shadow_real_stdio_dispatch_survives_blocked_observer(
    tmp_path: Path, stage: str
) -> None:
    asyncio.run(_manual_shadow_blocked_stdio(tmp_path, stage))


async def _manual_shadow_blocked_stdio(tmp_path: Path, stage: str) -> None:
    root = Path(__file__).resolve().parents[1]
    config = tmp_path / "config.yaml"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "  observation_closing_timeout_seconds: 0.2\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {tmp_path / 'logs'}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            stage,
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        tools = cast(Any, await asyncio.wait_for(client.list_tools(), 5))
        mark_schema = next(
            tool.inputSchema for tool in tools.tools if tool.name == "mark_first_crack"
        )
        assert mark_schema["type"] == "object"
        assert mark_schema["properties"] == {}
        assert mark_schema["additionalProperties"] is False
        readback = await asyncio.wait_for(client.call_tool("get_runtime_config", {}), 5)
        assert readback.structuredContent is not None
        authority = readback.structuredContent
        assert authority["first_crack_event_authority"] == "manual"
        assert authority["first_crack_observer_protocol"] == "manual/v1"
        assert authority["roaster_driver"] == "mock"
        # Missing ack must leave no session, not just disable observations.
        rejected = await asyncio.wait_for(client.call_tool("start_roast_session", {}), 5)
        assert rejected.isError
        info = await asyncio.wait_for(client.call_tool("get_server_info", {}), 5)
        assert (
            info.structuredContent is not None
            and info.structuredContent["session_presence"] == "none"
        )
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert not started.isError
        await asyncio.wait_for(client.call_tool("mark_beans_added", {}), 5)
        (tmp_path / "charge-ready").write_text("ready", encoding="utf-8")

        async def wait_for_actual_blocker() -> dict[str, Any]:
            while True:
                state = await client.call_tool("get_roast_state", {})
                assert state.structuredContent is not None
                observation = state.structuredContent["first_crack_observation"]
                if (tmp_path / f"{stage}-entered").exists() or (
                    stage == "none" and observation["first_confirmation"]["value"] is not None
                ):
                    return state.structuredContent
                await asyncio.sleep(0)

        state = await asyncio.wait_for(wait_for_actual_blocker(), 5)
        assert state["first_crack_at_utc"] is None
        assert state["first_crack_status"]["status"] == "pending"
        assert state["first_crack_status"]["detected_at_utc"] is None
        assert state["first_crack_status"]["detected_monotonic_seconds"] is None
        if stage == "loader":
            assert state["first_crack_observation"]["identity"]["status"] == "pending"
        for malformed_arguments in (
            {"remaining_budget_ms": 0},
            {"timing": {"remaining_budget_ms": 0}},
            {"timing": None},
            {"unrelated": True},
        ):
            malformed = await asyncio.wait_for(
                client.call_tool("mark_first_crack", malformed_arguments), 5
            )
            assert malformed.isError
            untouched = await asyncio.wait_for(client.call_tool("get_roast_state", {}), 5)
            assert untouched.structuredContent is not None
            assert untouched.structuredContent["phase"] == "roasting"
            assert untouched.structuredContent["first_crack_at_utc"] is None
        marked = await asyncio.wait_for(client.call_tool("mark_first_crack", {}), 5)
        assert not marked.isError
        assert marked.structuredContent is not None
        canonical_event = marked.structuredContent["event"]
        duplicate = await asyncio.wait_for(client.call_tool("mark_first_crack", {}), 5)
        assert duplicate.structuredContent == marked.structuredContent
        after = await asyncio.wait_for(client.call_tool("get_roast_state", {}), 5)
        assert after.structuredContent is not None
        assert after.structuredContent["phase"] == "development"
        assert after.structuredContent["first_crack_at_utc"] == canonical_event["recorded_at_utc"]
        assert [event["kind"] for event in after.structuredContent["events"]].count(
            "first_crack_detected"
        ) == 1
        assert (
            after.structuredContent["first_crack_monotonic_seconds"]
            == canonical_event["monotonic_seconds"]
        )
        if stage == "none":
            assert after.structuredContent["first_crack_observation"]["observer_state"] in {
                "observing",
                "confirmed",
            }
            assert not (tmp_path / "capture-stopped").exists()
        dropped = await asyncio.wait_for(client.call_tool("drop_beans", {}), 5)
        assert not dropped.isError
        emergency = await asyncio.wait_for(
            client.call_tool("emergency_stop", {"reason": "synthetic protocol test"}), 5
        )
        assert not emergency.isError
        observed = await asyncio.wait_for(client.call_tool("get_roast_state", {}), 5)
        assert observed.structuredContent is not None
        assert (
            observed.structuredContent["first_crack_at_utc"]
            == after.structuredContent["first_crack_at_utc"]
        )
        (tmp_path / "release").write_text("release", encoding="utf-8")

        async def wait_for_reap() -> dict[str, Any]:
            while True:
                final = await client.call_tool("get_roast_state", {})
                assert final.structuredContent is not None
                if final.structuredContent["first_crack_observation"]["worker_reaped"]:
                    return final.structuredContent
                await asyncio.sleep(0)

        final_state = await asyncio.wait_for(wait_for_reap(), 5)
        summary = final_state["first_crack_observation"]["frozen_summary"]["value"]
        assert summary is not None
        human = summary["human_mark"]["value"]
        assert human is not None
        accepted_seconds = canonical_event["monotonic_seconds"]
        assert human["session_relative_seconds"]["value"] == pytest.approx(
            accepted_seconds, abs=1e-6
        )
        model_decision = summary["decision_available_at"]["value"]
        if model_decision is None:
            expected_order = "model_absent"
        else:
            delta = model_decision["session_relative_seconds"]["value"] - accepted_seconds
            expected_order = (
                "same_instant"
                if delta == 0
                else "model_before_human"
                if delta < 0
                else "human_before_model"
            )
        assert summary["order"] == expected_order


def test_manual_mock_charge_settlement_yields_sdk_loop_to_emergency_stop(tmp_path: Path) -> None:
    """A held charge row cannot delay an independent mock emergency dispatch."""
    asyncio.run(_manual_mock_charge_settlement_yields_sdk_loop(tmp_path))


async def _manual_mock_charge_settlement_yields_sdk_loop(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    config = tmp_path / "charge-settlement.yaml"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {tmp_path / 'logs'}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "charge",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert not started.isError and started.structuredContent is not None
        session_id = started.structuredContent["session"]["session_id"]

        async def until_exists(name: str) -> None:
            while not (tmp_path / name).exists():
                await asyncio.sleep(0)

        charge = asyncio.create_task(client.call_tool("mark_beans_added", {}))
        await asyncio.wait_for(until_exists("charge-entered"), 5)

        conflict = await asyncio.wait_for(client.call_tool("mark_beans_added", {}), 5)
        assert conflict.isError

        emergency = asyncio.create_task(client.call_tool("emergency_stop", {}))
        await asyncio.wait_for(until_exists("emergency-entered"), 5)
        assert not (tmp_path / "release").exists()

        held_state = await asyncio.wait_for(client.call_tool("get_roast_state", {}), 5)
        assert held_state.structuredContent is not None
        assert held_state.structuredContent["phase"] == "fault"
        assert held_state.structuredContent["beans_added_at_utc"] is None
        blocked_start = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}),
            5,
        )
        assert blocked_start.isError

        (tmp_path / "release").write_text("release", encoding="utf-8")
        stopped = await asyncio.wait_for(emergency, 5)
        assert not stopped.isError
        late_charge = await asyncio.wait_for(charge, 5)
        assert not late_charge.isError

        state = await asyncio.wait_for(client.call_tool("get_roast_state", {}), 5)
        assert state.structuredContent is not None
        assert state.structuredContent["phase"] == "fault"
        assert state.structuredContent["beans_added_at_utc"] is not None
        assert [event["kind"] for event in state.structuredContent["events"]] == [
            "beans_added",
            "fault",
        ]

        dropped = await asyncio.wait_for(
            client.call_tool("drop_beans", {"expected_session_id": session_id}), 5
        )
        assert not dropped.isError
        stopped_cooling = await asyncio.wait_for(
            client.call_tool("stop_cooling", {"expected_session_id": session_id}), 5
        )
        assert not stopped_cooling.isError
        successor = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}),
            5,
        )
        assert not successor.isError and successor.structuredContent is not None
        successor_id = successor.structuredContent["session"]["session_id"]
        assert successor_id != session_id

    rows = [
        row["kind"]
        for line in (tmp_path / "logs" / "roasts" / session_id / "roast.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if (row := json.loads(line))["type"] == "event"
    ]
    assert rows == [
        "beans_added",
        "fault",
        "beans_dropped",
        "cooling_started",
        "cooling_stopped",
    ]


@pytest.mark.parametrize("human_mark_first", [True, False])
def test_manual_mock_human_first_crack_and_emergency_share_canonical_order(
    tmp_path: Path, human_mark_first: bool
) -> None:
    """A held canonical turn preserves FC/fault order without blocking emergency entry."""
    asyncio.run(_manual_mock_human_first_crack_and_emergency_order(tmp_path, human_mark_first))


async def _manual_mock_human_first_crack_and_emergency_order(
    tmp_path: Path, human_mark_first: bool
) -> None:
    """Exercise both accepted-FC and prior-emergency orderings through stdio."""
    root = Path(__file__).resolve().parents[1]
    blocked_stage = "first-crack" if human_mark_first else "fault"
    config = tmp_path / "human-first-crack-order.yaml"
    logs = tmp_path / "logs"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {logs}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            blocked_stage,
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert not started.isError and started.structuredContent is not None
        session_id = started.structuredContent["session"]["session_id"]
        charged = await asyncio.wait_for(client.call_tool("mark_beans_added", {}), 5)
        assert not charged.isError

        async def until_exists(name: str) -> None:
            while not (tmp_path / name).exists():
                await asyncio.sleep(0)

        if human_mark_first:
            mark = asyncio.create_task(client.call_tool("mark_first_crack", {}))
            await asyncio.wait_for(until_exists("first-crack-entered"), 5)
            emergency = asyncio.create_task(client.call_tool("emergency_stop", {}))
            await asyncio.wait_for(until_exists("emergency-entered"), 5)
            late_mark = mark
            expected_rows = ["beans_added", "first_crack_detected", "fault"]
        else:
            emergency = asyncio.create_task(client.call_tool("emergency_stop", {}))
            await asyncio.wait_for(until_exists("fault-entered"), 5)
            await asyncio.wait_for(until_exists("emergency-entered"), 5)
            late_mark = asyncio.create_task(client.call_tool("mark_first_crack", {}))
            expected_rows = ["beans_added", "fault"]

        # The marker is written only after the mock emergency driver returns,
        # while the selected writer I/O turn remains held.
        assert not (tmp_path / "release").exists()
        if not human_mark_first:
            # The ordinary fault-only turn must not hold the store lock or the
            # registered SDK loop while its canonical append is blocked.
            held_state = await asyncio.wait_for(client.call_tool("get_roast_state", {}), 0.6)
            assert held_state.structuredContent is not None
            assert held_state.structuredContent["phase"] == "fault"
        (tmp_path / "release").write_text("release", encoding="utf-8")
        stopped = await asyncio.wait_for(emergency, 5)
        assert not stopped.isError
        mark_result = await asyncio.wait_for(late_mark, 5)
        assert mark_result.isError

        state = await asyncio.wait_for(client.call_tool("get_roast_state", {}), 5)
        assert state.structuredContent is not None
        assert state.structuredContent["phase"] == "fault"
        assert state.structuredContent["first_crack_at_utc"] is None
        assert [event["kind"] for event in state.structuredContent["events"]] == [
            "beans_added",
            "fault",
        ]

    rows = [
        json.loads(line)["kind"]
        for line in (logs / "roasts" / session_id / "roast.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert rows == expected_rows


def test_registered_manual_mock_recovery_drop_held_append_keeps_state_and_emergency_live(
    tmp_path: Path,
) -> None:
    """A held recovery Drop row cannot retain the SDK or store admission lock."""
    asyncio.run(_registered_manual_mock_recovery_drop_held_append(tmp_path))


def test_registered_manual_mock_superseded_ordinary_drop_cannot_repeat_dispatch(
    tmp_path: Path,
) -> None:
    """An emergency-superseded ordinary Drop retains ownership before driver return."""
    asyncio.run(_registered_manual_mock_superseded_ordinary_drop(tmp_path))


def test_registered_manual_mock_exact_drop_held_append_keeps_sdk_serving(
    tmp_path: Path,
) -> None:
    """A prepared emergency fault append cannot block the registered SDK loop."""
    asyncio.run(_registered_manual_mock_exact_drop_held_append(tmp_path))


def test_registered_manual_mock_lost_ordinary_return_refuses_exact_redispatch(
    tmp_path: Path,
) -> None:
    """An ordinary Drop with a lost return blocks exact driver re-entry."""
    asyncio.run(_registered_manual_mock_lost_ordinary_return(tmp_path))


async def _registered_manual_mock_lost_ordinary_return(tmp_path: Path) -> None:
    """Exercise ordinary-return uncertainty and exact refusal through stdio routes."""
    root = Path(__file__).resolve().parents[1]
    config = tmp_path / "lost-ordinary-return.yaml"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {tmp_path / 'logs'}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "lost-ordinary-return",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert started.structuredContent is not None
        session_id = started.structuredContent["session"]["session_id"]
        heated = await asyncio.wait_for(client.call_tool("set_heat", {"heat_level_percent": 42}), 5)
        fanned = await asyncio.wait_for(client.call_tool("set_fan", {"fan_level_percent": 34}), 5)
        assert not heated.isError and not fanned.isError
        assert not (await asyncio.wait_for(client.call_tool("mark_beans_added", {}), 5)).isError
        assert not (await asyncio.wait_for(client.call_tool("mark_first_crack", {}), 5)).isError
        timing = await asyncio.wait_for(
            client.call_tool(
                "get_timing_evidence",
                {"expected_session_id": session_id, "evidence_protocol": "timing_evidence/v1"},
            ),
            5,
        )
        assert timing.structuredContent is not None
        record = timing.structuredContent["record"]
        assert record is not None
        binding = {
            "session_id": record["session_id"],
            "clock_epoch_id": record["clock"]["epoch_id"],
            "ownership_sequence": record["session_ownership_sequence"],
            "timing_evidence_sequence": record["evidence_sequence"],
        }

        ordinary = await asyncio.wait_for(client.call_tool("drop_beans", {}), 5)
        assert ordinary.isError
        before_refused_controls = await asyncio.wait_for(
            client.call_tool("get_roast_state", {"session_id": session_id}), 5
        )
        assert before_refused_controls.structuredContent is not None
        refused_heat = await asyncio.wait_for(
            client.call_tool("set_heat", {"heat_level_percent": 42}), 5
        )
        refused_fan = await asyncio.wait_for(
            client.call_tool("set_fan", {"fan_level_percent": 34}), 5
        )
        assert refused_heat.isError and refused_fan.isError
        after_refused_controls = await asyncio.wait_for(
            client.call_tool("get_roast_state", {"session_id": session_id}), 5
        )
        assert after_refused_controls.structuredContent is not None
        assert (
            after_refused_controls.structuredContent["heat_level_percent"],
            after_refused_controls.structuredContent["fan_level_percent"],
            after_refused_controls.structuredContent["cooling_on"],
        ) == (
            before_refused_controls.structuredContent["heat_level_percent"],
            before_refused_controls.structuredContent["fan_level_percent"],
            before_refused_controls.structuredContent["cooling_on"],
        )
        emergency = await asyncio.wait_for(client.call_tool("emergency_stop", {}), 5)
        assert not emergency.isError
        exact = await asyncio.wait_for(client.call_tool("drop_beans_exact_session", binding), 5)
        assert exact.structuredContent is not None
        assert exact.structuredContent["outcome"] == "refused"
        assert exact.structuredContent["reason"] == "prior_drop_transition_unaccounted"
        assert exact.structuredContent["request_dispatch"] == "not_invoked"
        assert exact.structuredContent["this_request"] == "no_reservation"
        assert exact.structuredContent["prior_transition"] == "unaccounted"
        assert exact.structuredContent["retry"] == "forbidden"
        assert exact.structuredContent["fence"] == "not_applicable"

    assert (tmp_path / "lost-ordinary-return-driver-calls").read_text(
        encoding="utf-8"
    ).splitlines() == ["heat", "fan", "ordinary"]


async def _registered_manual_mock_exact_drop_held_append(tmp_path: Path) -> None:
    """Hold exact Drop persistence while one client observes emergency priority."""
    root = Path(__file__).resolve().parents[1]
    logs = tmp_path / "logs"
    config = tmp_path / "held-exact-drop.yaml"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {logs}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "exact-drop",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )

    async def until_exists(name: str) -> None:
        while not (tmp_path / name).exists():
            await asyncio.sleep(0)

    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert started.structuredContent is not None
        session_id = started.structuredContent["session"]["session_id"]
        assert not (await asyncio.wait_for(client.call_tool("mark_beans_added", {}), 5)).isError
        assert not (await asyncio.wait_for(client.call_tool("mark_first_crack", {}), 5)).isError
        timing = await asyncio.wait_for(
            client.call_tool(
                "get_timing_evidence",
                {"expected_session_id": session_id, "evidence_protocol": "timing_evidence/v1"},
            ),
            5,
        )
        assert timing.structuredContent is not None
        record = timing.structuredContent["record"]
        assert record is not None
        binding = {
            "session_id": record["session_id"],
            "clock_epoch_id": record["clock"]["epoch_id"],
            "ownership_sequence": record["session_ownership_sequence"],
            "timing_evidence_sequence": record["evidence_sequence"],
        }

        exact = asyncio.create_task(client.call_tool("drop_beans_exact_session", binding))
        await asyncio.wait_for(until_exists("exact-drop-entered"), 5)
        emergency = asyncio.create_task(client.call_tool("emergency_stop", {}))
        await asyncio.wait_for(until_exists("emergency-entered"), 5)
        assert (tmp_path / "exact-drop-driver-calls").read_text(encoding="utf-8").splitlines() == [
            "drop",
            "emergency",
        ]

        # The held append still owns both request results, but neither it nor
        # the prepared emergency turn occupies the SDK dispatch loop.
        state = await asyncio.wait_for(client.call_tool("get_roast_state", {}), 0.6)
        tools = await asyncio.wait_for(client.list_tools(), 0.6)
        assert state.structuredContent is not None
        assert state.structuredContent["phase"] == "fault"
        assert any(tool.name == "get_roast_state" for tool in tools.tools)
        assert not exact.done()
        assert not emergency.done()

        (tmp_path / "release").write_text("release", encoding="utf-8")
        exact_result = await asyncio.wait_for(exact, 5)
        emergency_result = await asyncio.wait_for(emergency, 5)
        assert exact_result.structuredContent is not None
        assert exact_result.structuredContent["outcome"] == "unknown"
        assert exact_result.structuredContent["fence"] == "retained"
        assert not emergency_result.isError

        state = await asyncio.wait_for(
            client.call_tool("get_roast_state", {"session_id": session_id}), 5
        )
        assert state.structuredContent is not None
        assert state.structuredContent["phase"] == "fault"

    assert (tmp_path / "exact-drop-driver-calls").read_text(encoding="utf-8").splitlines() == [
        "drop",
        "emergency",
    ]


async def _registered_manual_mock_superseded_ordinary_drop(tmp_path: Path) -> None:
    """Hold a registered ordinary Drop through emergency and recovery admission."""
    root = Path(__file__).resolve().parents[1]
    logs = tmp_path / "logs"
    config = tmp_path / "superseded-ordinary-drop.yaml"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {logs}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "ordinary-drop-driver",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )

    async def until_exists(name: str) -> None:
        while not (tmp_path / name).exists():
            await asyncio.sleep(0)

    driver_calls_path = tmp_path / "ordinary-drop-driver-calls"
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert started.structuredContent is not None
        session_id = started.structuredContent["session"]["session_id"]
        charged = await asyncio.wait_for(client.call_tool("mark_beans_added", {}), 5)
        assert not charged.isError

        ordinary = asyncio.create_task(client.call_tool("drop_beans", {}))
        await asyncio.wait_for(until_exists("ordinary-drop-driver-entered"), 5)
        assert driver_calls_path.read_text(encoding="utf-8").splitlines() == ["drop"]

        emergency = await asyncio.wait_for(client.call_tool("emergency_stop", {}), 5)
        assert not emergency.isError
        recovery = await asyncio.wait_for(
            client.call_tool("drop_beans", {"expected_session_id": session_id}), 5
        )
        assert recovery.isError
        assert driver_calls_path.read_text(encoding="utf-8").splitlines() == ["drop"]

        (tmp_path / "release").write_text("release", encoding="utf-8")
        ordinary_result = await asyncio.wait_for(ordinary, 5)
        assert ordinary_result.isError
        assert driver_calls_path.read_text(encoding="utf-8").splitlines() == ["drop"]

        state = await asyncio.wait_for(
            client.call_tool("get_roast_state", {"session_id": session_id}), 5
        )
        assert state.structuredContent is not None
        assert state.structuredContent["phase"] == "fault"
        assert [event["kind"] for event in state.structuredContent["events"]] == [
            "beans_added",
            "fault",
        ]
        replacement = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert replacement.isError


def test_registered_manual_mock_capacity_refusal_blocks_ordinary_drop_retry(tmp_path: Path) -> None:
    """A returned ordinary Drop with no coupled row cannot be replayed."""
    asyncio.run(
        _registered_manual_mock_capacity_refusal_blocks_drop_retry(tmp_path, recovery=False)
    )


def test_registered_manual_mock_capacity_refusal_blocks_recovery_drop_retry(tmp_path: Path) -> None:
    """A returned ordinary Drop also fences exact stopped-fault recovery."""
    asyncio.run(_registered_manual_mock_capacity_refusal_blocks_drop_retry(tmp_path, recovery=True))


def test_registered_manual_mock_known_zero_drop_allows_settled_cooling_and_fresh_start(
    tmp_path: Path,
) -> None:
    """Only the settled known-zero Drop path can discharge a faulted mock batch."""
    asyncio.run(_registered_manual_mock_known_zero_drop_discharge(tmp_path))


def test_ordinary_drop_return_fence_survives_executing_canonical_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed owned Drop write cannot clear the returned-driver containment fact."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context(tmp_path)
    writer = session.canonical_writer
    driver = context.roaster_driver
    assert writer is not None and type(driver) is MockRoasterDriver
    original_write = session_module.os.write

    def fail_drop_write(descriptor: int, frame: bytes) -> int:
        if b'"kind":"beans_dropped"' in frame:
            raise OSError(errno.ENOSPC, "synthetic no space")
        return original_write(descriptor, frame)

    monkeypatch.setattr(session_module.os, "write", fail_drop_write)
    with pytest.raises(
        SessionLifecycleError,
        match=(
            "^Drop command was accepted by the driver, but roast log history "
            "is incomplete or unsettled\\.$"
        ),
    ) as raised:
        _call_tool(server, "drop_beans", ctx)
    assert isinstance(raised.value.__cause__, EventLogRecordingError)
    assert isinstance(raised.value.__cause__.__cause__, OSError)
    assert raised.value.__cause__.__cause__.errno == errno.ENOSPC
    assert driver.drop_transition_count == 1
    assert driver.emergency_count == 0
    dropped_state = driver.read_state()
    assert dropped_state.heat_level_percent == 0
    assert dropped_state.fan_level_percent == 100
    assert dropped_state.cooling_on is True

    with pytest.raises(SessionLifecycleError):
        _call_tool(server, "emergency_stop", ctx)
    assert driver.emergency_count == 1
    with pytest.raises(SessionLifecycleError):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session.id)
    assert driver.drop_transition_count == 1
    assert not session.ordinary_drop_persistence_zero


def test_ordinary_drop_stale_reservation_cannot_dispatch_after_emergency_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reservation cancelled before dispatch cannot replay after recovery."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    reserved = Event()
    release = Event()
    original_reserve = context.session_store.reserve_driver_drop

    def pause_after_reserve(current: RoastSession) -> DriverDropReservation:
        result = original_reserve(current)
        reserved.set()
        assert release.wait(timeout=1.0)
        return result

    monkeypatch.setattr(context.session_store, "reserve_driver_drop", pause_after_reserve)
    ordinary_results: list[object] = []
    ordinary_errors: list[BaseException] = []
    ordinary = Thread(
        target=_record_tool_result,
        args=(ordinary_results, ordinary_errors, server, "drop_beans", ctx),
    )

    ordinary.start()
    assert reserved.wait(timeout=1.0)
    emergency = _call_tool(server, "emergency_stop", ctx, reason="stale-ordinary-reservation")
    recovered = _call_tool(server, "drop_beans", ctx, expected_session_id=session.id)
    release.set()
    ordinary.join(timeout=1.0)

    assert not ordinary.is_alive()
    assert ordinary_results == []
    assert len(ordinary_errors) == 1
    assert isinstance(ordinary_errors[0], SessionLifecycleError)
    assert emergency.event.kind == "fault"
    assert recovered.event.kind == "beans_dropped"
    assert driver.drop_transition_count == 1


def test_ordinary_drop_dispatch_owner_blocks_recovery_while_driver_has_entered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entered ordinary Drop retains exclusive recovery admission until it returns."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    entered = Event()
    release = Event()
    original_drop = driver.drop_beans

    def pause_driver_drop() -> RoasterState:
        entered.set()
        assert release.wait(timeout=1.0)
        return original_drop()

    monkeypatch.setattr(driver, "drop_beans", pause_driver_drop)
    ordinary_results: list[object] = []
    ordinary_errors: list[BaseException] = []
    ordinary = Thread(
        target=_record_tool_result,
        args=(ordinary_results, ordinary_errors, server, "drop_beans", ctx),
    )

    ordinary.start()
    assert entered.wait(timeout=1.0)
    emergency = _call_tool(server, "emergency_stop", ctx, reason="entered-ordinary-drop")
    with pytest.raises(SessionLifecycleError, match="prior bean-drop outcome is unresolved"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session.id)
    release.set()
    ordinary.join(timeout=1.0)

    assert not ordinary.is_alive()
    assert ordinary_results == []
    assert len(ordinary_errors) == 1
    assert isinstance(ordinary_errors[0], SessionLifecycleError)
    assert emergency.event.kind == "fault"
    assert driver.drop_transition_count == 1


def test_ordinary_drop_lost_driver_return_retains_recovery_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thrown ordinary Drop result cannot license a recovery retry."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver

    def lose_driver_return() -> RoasterState:
        raise RuntimeError("synthetic lost ordinary Drop return")

    monkeypatch.setattr(driver, "drop_beans", lose_driver_return)
    with pytest.raises(RuntimeError, match="synthetic lost ordinary Drop return"):
        _call_tool(server, "drop_beans", ctx)

    emergency = _call_tool(server, "emergency_stop", ctx, reason="lost-ordinary-return")
    with pytest.raises(SessionLifecycleError, match="prior bean-drop outcome is unresolved"):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session.id)

    assert emergency.event.kind == "fault"
    assert session.unrecorded_driver_drop
    assert not session.verified_ordinary_driver_drop
    assert driver.drop_transition_count == 0


def test_manual_mock_prefailed_telemetry_writer_drop_allows_settled_discharge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prefailed writer refuses Drop before submission but retains exact discharge."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    failed = _fail_manual_mock_telemetry_generation(session, monkeypatch, failure_mode="enospc")

    _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    _wait_for_incomplete_generation(session, failed)
    with pytest.raises(
        SessionLifecycleError,
        match=(
            "^Drop command was accepted by the driver, but roast log history "
            "is incomplete or unsettled\\.$"
        ),
    ) as raised:
        _call_tool(server, "drop_beans", ctx)

    assert driver.drop_transition_count == 1
    assert isinstance(raised.value.__cause__, EventLogRecordingError)
    assert session.verified_ordinary_driver_drop
    assert session.ordinary_drop_persistence_zero
    assert not session.unrecorded_driver_drop
    assert driver.emergency_count == 0
    dropped_state = driver.read_state()
    assert dropped_state.heat_level_percent == 0
    assert dropped_state.fan_level_percent == 100
    assert dropped_state.cooling_on is True

    with pytest.raises(SessionLifecycleError):
        _call_tool(server, "emergency_stop", ctx)
    assert driver.emergency_count == 1
    with pytest.raises(SessionLifecycleError):
        _call_tool(server, "stop_cooling", ctx, expected_session_id=session.id)

    successor = _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")
    assert successor.session.session_id != session.id
    assert successor.session.first_crack_at_utc is None
    assert driver.drop_transition_count == 1


def test_registered_manual_mock_recovery_drop_second_cooling_frame_enospc_is_recorder_only(
    tmp_path: Path,
) -> None:
    """A persisted recovery Drop with failed derived cooling stays recorder-only."""
    asyncio.run(_registered_manual_mock_recovery_drop_fsync_failure(tmp_path))


async def _registered_manual_mock_recovery_drop_fsync_failure(tmp_path: Path) -> None:
    """Run a real recovery-Drop write followed by a failed sync through stdio."""
    root = Path(__file__).resolve().parents[1]
    logs = tmp_path / "logs"
    config = tmp_path / "recovery-drop-fsync-enospc.yaml"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {logs}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "recovery-drop-fsync-enospc",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )

    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert started.structuredContent is not None
        session_id = started.structuredContent["session"]["session_id"]
        charged = await asyncio.wait_for(client.call_tool("mark_beans_added", {}), 5)
        assert not charged.isError
        stopped = await asyncio.wait_for(client.call_tool("emergency_stop", {}), 5)
        assert not stopped.isError

        recovery = await asyncio.wait_for(
            client.call_tool("drop_beans", {"expected_session_id": session_id}), 5
        )
        assert recovery.isError
        state = await asyncio.wait_for(
            client.call_tool("get_roast_state", {"session_id": session_id}), 5
        )
        assert state.structuredContent is not None
        assert state.structuredContent["phase"] == "fault"
        exported = await asyncio.wait_for(
            client.call_tool("export_roast_log", {"session_id": session_id}), 5
        )
        assert exported.structuredContent is not None
        assert exported.structuredContent["ready"] is False

    assert (tmp_path / "recovery-drop-driver-calls").read_text(encoding="utf-8").splitlines() == [
        "emergency",
        "drop",
    ]


def _automatic_charge_raw_write_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ServerContext, FastMCP, Any, MockRoasterDriver, RoastSession]:
    """Prepare one automatic-charge threshold crossing with a raw write failure."""
    config_path = tmp_path / "automatic-charge-enospc.yaml"
    config_path.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        "session:\n  auto_t0_detection_enabled: true\n  auto_t0_drop_threshold_c: 25\n"
        f"logging:\n  log_dir: {tmp_path / 'logs'}\n",
        encoding="utf-8",
    )
    context = build_server_context(config_path=config_path)
    _set_first_crack_runtime(context, FakeFirstCrackRuntime())
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(context)
    started = _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")
    context.telemetry_sampler.stop_for_session(started.session.session_id, reason="test setup")
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    driver._thermal_sample = dataclasses.replace(  # pyright: ignore[reportPrivateUsage]
        driver._thermal_sample,  # pyright: ignore[reportPrivateUsage]
        bean_temp_c=170.0,
        env_temp_c=170.0,
    )
    _call_tool(server, "get_roast_state", ctx, session_id=started.session.session_id)
    driver._thermal_sample = dataclasses.replace(  # pyright: ignore[reportPrivateUsage]
        driver._thermal_sample,  # pyright: ignore[reportPrivateUsage]
        bean_temp_c=145.0,
        env_temp_c=145.0,
    )
    original_write = session_module.os.write

    def fail_auto_charge_write(descriptor: int, frame: bytes) -> int:
        if b'"kind":"beans_added"' in frame and b'"source":"auto_t0"' in frame:
            raise OSError(errno.ENOSPC, "synthetic no space")
        return original_write(descriptor, frame)

    monkeypatch.setattr(session_module.os, "write", fail_auto_charge_write)
    session = context.session_store.get_active_session()
    assert session is not None
    return context, server, ctx, driver, session


def test_get_roast_state_survives_raw_automatic_charge_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A public state read keeps its valid driver observation after ENOSPC."""
    _context, server, ctx, driver, session = _automatic_charge_raw_write_context(
        tmp_path, monkeypatch
    )

    state = _call_tool(server, "get_roast_state", ctx, session_id=session.id)

    assert state.device_state is not None
    assert state.phase == "pre_roast" and state.events == ()
    assert session.mock_log_torn
    assert session.manual_charge_persistence_uncertain
    assert not session.manual_charge_persistence_zero
    assert driver.emergency_count == 0


def test_automatic_charge_write_uncertainty_is_not_retried_or_reclassified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second state read observes temperature without resubmitting failed T0."""
    _context, server, ctx, driver, session = _automatic_charge_raw_write_context(
        tmp_path, monkeypatch
    )
    write_count = 0
    original_write = session_module.os.write

    def count_failed_auto_charge_write(descriptor: int, frame: bytes) -> int:
        nonlocal write_count
        if b'"kind":"beans_added"' in frame and b'"source":"auto_t0"' in frame:
            write_count += 1
            raise OSError(errno.ENOSPC, "synthetic no space")
        return original_write(descriptor, frame)

    monkeypatch.setattr(session_module.os, "write", count_failed_auto_charge_write)
    first = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    second = _call_tool(server, "get_roast_state", ctx, session_id=session.id)

    assert first.device_state is not None and second.device_state is not None
    assert write_count == 1
    assert session.manual_charge_persistence_uncertain
    assert not session.manual_charge_persistence_zero
    assert driver.emergency_count == 0


def test_sampler_survives_raw_automatic_charge_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sampler keeps its valid driver observation after automatic-charge ENOSPC."""
    context, _server, _ctx_value, driver, session = _automatic_charge_raw_write_context(
        tmp_path, monkeypatch
    )

    assert _sample_active_session_telemetry(context, session_id=session.id) is True

    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert snapshot.phase == "pre_roast" and snapshot.active
    assert snapshot.event_timeline == []
    writer = session.canonical_writer
    assert writer is not None and writer.wait_for_idle(timeout_seconds=1.0) is False
    assert session.mock_log_torn
    assert session.manual_charge_persistence_uncertain
    assert not session.manual_charge_persistence_zero
    assert driver.emergency_count == 0


def test_real_sampler_keeps_fault_detection_live_while_automatic_charge_saves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held automatic charge does not suppress the sampler's next emergency."""
    config_path = tmp_path / "held-automatic-charge.yaml"
    config_path.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        "session:\n  auto_t0_detection_enabled: true\n  auto_t0_drop_threshold_c: 25\n"
        f"logging:\n  log_dir: {tmp_path / 'logs'}\n  sample_interval_seconds: 0.025\n",
        encoding="utf-8",
    )
    context = build_server_context(config_path=config_path)
    _set_first_crack_runtime(context, FakeFirstCrackRuntime())
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(context)
    started = _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")
    session = context.session_store.get_active_session()
    driver = context.roaster_driver
    assert session is not None and type(driver) is MockRoasterDriver
    context.telemetry_sampler.stop_for_session(started.session.session_id, reason="test setup")
    driver._thermal_sample = dataclasses.replace(  # pyright: ignore[reportPrivateUsage]
        driver._thermal_sample,  # pyright: ignore[reportPrivateUsage]
        bean_temp_c=170.0,
        env_temp_c=170.0,
    )
    writer = session.canonical_writer
    assert writer is not None
    append_entered, release_append = Event(), Event()
    failed_read, emergency_entered = Event(), Event()
    original_append = writer._append_verified  # pyright: ignore[reportPrivateUsage]
    original_read = driver.read_state
    original_emergency = driver.emergency_stop
    read_count = 0

    def hold_automatic_charge(frame: bytes) -> None:
        if b'"kind":"beans_added"' in frame and b'"source":"auto_t0"' in frame:
            append_entered.set()
            assert release_append.wait(timeout=1.0)
        original_append(frame)

    def read_until_failure() -> RoasterState:
        nonlocal read_count
        read_count += 1
        if read_count == 3:
            failed_read.set()
            raise RuntimeError("synthetic read failure after automatic charge admission")
        state = original_read()
        if read_count == 1:
            driver._thermal_sample = dataclasses.replace(  # pyright: ignore[reportPrivateUsage]
                driver._thermal_sample,  # pyright: ignore[reportPrivateUsage]
                bean_temp_c=145.0,
                env_temp_c=145.0,
            )
        return state

    def record_emergency(*, reason: str) -> EmergencyStopResult:
        emergency_entered.set()
        return original_emergency(reason=reason)

    monkeypatch.setattr(writer, "_append_verified", hold_automatic_charge)
    monkeypatch.setattr(driver, "read_state", read_until_failure)
    monkeypatch.setattr(driver, "emergency_stop", record_emergency)
    context.telemetry_sampler.start_for_session(session.id)
    assert append_entered.wait(timeout=1.0)
    assert failed_read.wait(timeout=0.4)
    assert emergency_entered.wait(timeout=0.4)
    assert read_count == 3 and driver.emergency_count == 1

    release_append.set()
    deadline = time.monotonic() + 1.0
    while context.telemetry_sampler.active_session_id is not None and time.monotonic() < deadline:
        time.sleep(0.005)
    assert context.telemetry_sampler.active_session_id is None
    assert writer.wait_for_idle(timeout_seconds=1.0)
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert [event.kind for event in snapshot.event_timeline] == ["beans_added", "fault"]
    assert snapshot.beans_added_source == "auto_t0"
    assert snapshot.phase == "fault" and not snapshot.active
    assert driver.emergency_count == 1


def test_automatic_charge_refused_before_writer_start_is_known_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused auto-charge turn blocks recovery without inventing a charge row."""
    _context, server, ctx, driver, session = _automatic_charge_raw_write_context(
        tmp_path, monkeypatch
    )
    writer = session.canonical_writer
    assert writer is not None
    writer._latch_incomplete()  # pyright: ignore[reportPrivateUsage]
    stop_cooling_calls = 0
    original_stop_cooling = driver.stop_cooling

    def count_stop_cooling() -> RoasterState:
        nonlocal stop_cooling_calls
        stop_cooling_calls += 1
        return original_stop_cooling()

    monkeypatch.setattr(driver, "stop_cooling", count_stop_cooling)

    state = _call_tool(server, "get_roast_state", ctx, session_id=session.id)

    assert state.phase == "pre_roast" and state.events == ()
    assert session.manual_charge_persistence_zero
    assert not session.manual_charge_persistence_uncertain

    # Known-zero is evidence about canonical bytes, not an empty drum. The
    # actual automatic producer attempted charge, so its exact stopped batch
    # cannot dispatch a recovery Drop or early cooling stop, or be retired.
    with pytest.raises(SessionLifecycleError, match="Emergency stop command was accepted"):
        _call_tool(server, "emergency_stop", ctx)
    with pytest.raises(SessionLifecycleError):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session.id)
    with pytest.raises(SessionLifecycleError):
        _call_tool(server, "stop_cooling", ctx, expected_session_id=session.id)
    with pytest.raises(SessionLifecycleError):
        _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")

    retained = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    assert retained.first_crack_at_utc is None
    assert driver.emergency_count == 1
    assert driver.drop_transition_count == 0
    assert stop_cooling_calls == 0


def test_manual_charge_refused_before_writer_start_blocks_fault_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The public human producer retains the same zero-byte containment fence."""
    context, server, ctx, session = _manual_mock_incomplete_generation_context_without_charge(
        tmp_path
    )
    writer = session.canonical_writer
    driver = context.roaster_driver
    assert writer is not None and type(driver) is MockRoasterDriver
    writer._latch_incomplete()  # pyright: ignore[reportPrivateUsage]
    stop_cooling_calls = 0
    original_stop_cooling = driver.stop_cooling

    def count_stop_cooling() -> RoasterState:
        nonlocal stop_cooling_calls
        stop_cooling_calls += 1
        return original_stop_cooling()

    monkeypatch.setattr(driver, "stop_cooling", count_stop_cooling)

    with pytest.raises(EventLogRecordingError, match="generation is incomplete"):
        _call_tool(server, "mark_beans_added", ctx)
    assert session.manual_charge_persistence_zero
    assert not session.manual_charge_persistence_uncertain

    with pytest.raises(SessionLifecycleError, match="Emergency stop command was accepted"):
        _call_tool(server, "emergency_stop", ctx)
    with pytest.raises(SessionLifecycleError):
        _call_tool(server, "drop_beans", ctx, expected_session_id=session.id)
    with pytest.raises(SessionLifecycleError):
        _call_tool(server, "stop_cooling", ctx, expected_session_id=session.id)
    with pytest.raises(SessionLifecycleError):
        _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")

    retained = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
    assert retained.first_crack_at_utc is None
    assert driver.emergency_count == 1
    assert driver.drop_transition_count == 0
    assert stop_cooling_calls == 0


def test_unattempted_charge_with_refused_writer_retains_empty_batch_recovery(
    tmp_path: Path,
) -> None:
    """A failed writer alone does not recast an uncharged batch as charged."""
    _context, server, ctx, session = _manual_mock_incomplete_generation_context_without_charge(
        tmp_path
    )
    writer = session.canonical_writer
    assert writer is not None
    writer._latch_incomplete()  # pyright: ignore[reportPrivateUsage]

    with pytest.raises(SessionLifecycleError, match="Emergency stop command was accepted"):
        _call_tool(server, "emergency_stop", ctx)
    with pytest.raises(SessionLifecycleError, match="roast log recording"):
        _call_tool(server, "stop_cooling", ctx, expected_session_id=session.id)

    successor = _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")
    assert successor.session.session_id != session.id
    assert successor.session.first_crack_at_utc is None
    assert not session.manual_charge_persistence_zero
    assert not session.manual_charge_persistence_uncertain


async def _registered_manual_mock_capacity_refusal_blocks_drop_retry(
    tmp_path: Path, *, recovery: bool
) -> None:
    """Exercise both Drop entry routes through one composed stdio client."""
    root = Path(__file__).resolve().parents[1]
    logs = tmp_path / "logs"
    config = tmp_path / "drop-capacity-one.yaml"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {logs}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "drop-capacity-one",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )

    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert started.structuredContent is not None
        session_id = started.structuredContent["session"]["session_id"]
        charged = await asyncio.wait_for(client.call_tool("mark_beans_added", {}), 5)
        assert not charged.isError

        first_drop = await asyncio.wait_for(client.call_tool("drop_beans", {}), 5)
        assert first_drop.isError
        assert (tmp_path / "drop-driver-calls").read_text(encoding="utf-8").splitlines() == ["drop"]

        # The returned ordinary Drop may already have moved beans. Both
        # registered control overrides use the shared reservation path and
        # must therefore refuse before their raw driver methods enter.
        heat = await asyncio.wait_for(client.call_tool("set_heat", {"heat_level_percent": 40}), 5)
        fan = await asyncio.wait_for(client.call_tool("set_fan", {"fan_level_percent": 30}), 5)
        assert heat.isError and fan.isError
        assert (tmp_path / "drop-driver-calls").read_text(encoding="utf-8").splitlines() == ["drop"]

        if recovery:
            await asyncio.wait_for(client.call_tool("emergency_stop", {}), 5)
            retry = await asyncio.wait_for(
                client.call_tool("drop_beans", {"expected_session_id": session_id}), 5
            )
        else:
            retry = await asyncio.wait_for(client.call_tool("drop_beans", {}), 5)
        assert retry.isError
        assert (tmp_path / "drop-driver-calls").read_text(encoding="utf-8").splitlines() == ["drop"]

        state = await asyncio.wait_for(
            client.call_tool("get_roast_state", {"session_id": session_id}), 5
        )
        assert state.structuredContent is not None
        assert [event["kind"] for event in state.structuredContent["events"]] == ["beans_added"]
        incomplete = await asyncio.wait_for(
            client.call_tool("export_roast_log", {"session_id": session_id}), 5
        )
        assert incomplete.structuredContent is not None
        assert incomplete.structuredContent["ready"] is False
        assert incomplete.structuredContent["note"] == (
            "Roast log recording is unavailable: JSONL persistence is incomplete."
        )

    assert [
        json.loads(line)["kind"]
        for line in (logs / "roasts" / session_id / "roast.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ] == ["beans_added"]


async def _registered_manual_mock_known_zero_drop_discharge(tmp_path: Path) -> None:
    """Prove the exact capacity refusal, cooling settlement, and successor order."""
    root = Path(__file__).resolve().parents[1]
    logs = tmp_path / "logs"
    config = tmp_path / "drop-capacity-discharge.yaml"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {logs}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "drop-capacity-discharge",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )

    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert started.structuredContent is not None
        session_id = started.structuredContent["session"]["session_id"]
        assert not (await asyncio.wait_for(client.call_tool("mark_beans_added", {}), 5)).isError
        assert (await asyncio.wait_for(client.call_tool("drop_beans", {}), 5)).isError
        # The full canonical generation may report fault-recording failure,
        # but the independently admitted mock emergency still reaches driver.
        emergency = await asyncio.wait_for(client.call_tool("emergency_stop", {}), 5)
        assert emergency.isError

        # Cooling has not yet settled, so a successor cannot retire this exact
        # failed generation or inherit its first-crack clock.
        early_start = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert early_start.isError
        contained = await asyncio.wait_for(
            client.call_tool("get_roast_state", {"session_id": session_id}), 5
        )
        assert contained.structuredContent is not None
        assert contained.structuredContent["device_state"] is not None
        assert contained.structuredContent["device_state"]["heat_level_percent"] == 0
        assert contained.structuredContent["device_state"]["fan_level_percent"] == 100
        assert contained.structuredContent["device_state"]["cooling_on"] is True
        cooling = await asyncio.wait_for(
            client.call_tool("stop_cooling", {"expected_session_id": session_id}), 5
        )
        assert cooling.isError
        state = await asyncio.wait_for(
            client.call_tool("get_roast_state", {"session_id": session_id}), 5
        )
        assert state.structuredContent is not None
        assert state.structuredContent["phase"] == "fault"
        assert state.structuredContent["device_state"] is not None
        assert state.structuredContent["device_state"]["heat_level_percent"] == 0
        assert state.structuredContent["device_state"]["fan_level_percent"] == 0
        assert state.structuredContent["device_state"]["cooling_on"] is False

        successor = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert successor.structuredContent is not None
        assert not successor.isError
        successor_id = successor.structuredContent["session"]["session_id"]
        assert successor_id != session_id
        successor_state = await asyncio.wait_for(
            client.call_tool("get_roast_state", {"session_id": successor_id}), 5
        )
        assert successor_state.structuredContent is not None
        assert successor_state.structuredContent["first_crack_at_utc"] is None
        replay = await asyncio.wait_for(
            client.call_tool("export_roast_log", {"session_id": session_id}), 5
        )
        assert replay.structuredContent is not None
        assert replay.structuredContent["ready"] is False

    assert (tmp_path / "drop-driver-calls").read_text(encoding="utf-8").splitlines() == [
        "drop",
        "emergency",
        "stop_cooling",
    ]
    assert [
        json.loads(line)["kind"]
        for line in (logs / "roasts" / session_id / "roast.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ] == ["beans_added"]


async def _registered_manual_mock_recovery_drop_held_append(tmp_path: Path) -> None:
    """Exercise the documented operator recovery route through one SDK client."""
    root = Path(__file__).resolve().parents[1]
    config = tmp_path / "held-recovery-drop.yaml"
    logs = tmp_path / "logs"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {logs}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "recovery-drop",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )

    async def until_exists(name: str) -> None:
        while not (tmp_path / name).exists():
            await asyncio.sleep(0)

    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert started.structuredContent is not None
        session_id = started.structuredContent["session"]["session_id"]
        charged = await asyncio.wait_for(client.call_tool("mark_beans_added", {}), 5)
        assert not charged.isError
        stopped = await asyncio.wait_for(client.call_tool("emergency_stop", {}), 5)
        assert not stopped.isError
        (tmp_path / "emergency-entered").unlink()

        recovery = asyncio.create_task(
            client.call_tool("drop_beans", {"expected_session_id": session_id})
        )
        await asyncio.wait_for(until_exists("recovery-drop-entered"), 5)

        # Both requests use this same registered client.  The read must finish
        # while the exact recovery frame is still owned by the writer.
        held_state = await asyncio.wait_for(
            client.call_tool("get_roast_state", {"session_id": session_id}), 0.6
        )
        assert held_state.structuredContent is not None
        assert held_state.structuredContent["phase"] == "fault"

        superseding_stop = asyncio.create_task(
            client.call_tool("emergency_stop", {"expected_session_id": session_id})
        )
        await asyncio.wait_for(until_exists("emergency-entered"), 0.6)
        assert not (tmp_path / "release").exists()
        (tmp_path / "release").write_text("release", encoding="utf-8")

        superseding = await asyncio.wait_for(superseding_stop, 5)
        assert not superseding.isError
        recovery_result = await asyncio.wait_for(recovery, 5)
        assert recovery_result.isError

        state = await asyncio.wait_for(
            client.call_tool("get_roast_state", {"session_id": session_id}), 5
        )
        assert state.structuredContent is not None
        assert state.structuredContent["phase"] == "fault"
        assert [event["kind"] for event in state.structuredContent["events"]] == [
            "beans_added",
            "fault",
            "beans_dropped",
            "fault",
        ]

        # The verified stale row is historical evidence: it blocks a repeat
        # exact discharge without projecting cooling or retiring the stopped
        # session for Start.
        repeated_drop = await asyncio.wait_for(
            client.call_tool("drop_beans", {"expected_session_id": session_id}), 5
        )
        assert repeated_drop.isError
        stopped_cooling = await asyncio.wait_for(
            client.call_tool("stop_cooling", {"expected_session_id": session_id}), 5
        )
        assert not stopped_cooling.isError
        replacement = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert replacement.isError

    # The verified pre-supersession Drop remains one exact historical fact,
    # while the refused duplicate makes no second driver/canonical Drop.  The
    # later cooling stop is independently verified recovery, not stale Drop
    # projection.
    assert [
        json.loads(line)["kind"]
        for line in (logs / "roasts" / session_id / "roast.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ] == ["beans_added", "fault", "beans_dropped", "fault", "cooling_stopped"]
    assert (tmp_path / "recovery-drop-driver-calls").read_text(encoding="utf-8").splitlines() == [
        "drop"
    ]


def test_registered_manual_mock_emergency_reports_failed_queued_fault_append(
    tmp_path: Path,
) -> None:
    """A confirmed mock stop never reports a durable fault when its turn fails."""
    asyncio.run(_registered_manual_mock_emergency_reports_failed_queued_fault_append(tmp_path))


async def _registered_manual_mock_emergency_reports_failed_queued_fault_append(
    tmp_path: Path,
) -> None:
    """Exercise the accepted-FC/failed-fault ordering through one stdio client."""
    root = Path(__file__).resolve().parents[1]
    config = tmp_path / "failed-queued-fault.yaml"
    logs = tmp_path / "logs"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {logs}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "first-crack-fault-fail",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert started.structuredContent is not None
        session_id = started.structuredContent["session"]["session_id"]
        assert not (await asyncio.wait_for(client.call_tool("mark_beans_added", {}), 5)).isError

        async def until_exists(name: str) -> None:
            while not (tmp_path / name).exists():
                await asyncio.sleep(0)

        mark = asyncio.create_task(client.call_tool("mark_first_crack", {}))
        await asyncio.wait_for(until_exists("first-crack-entered"), 5)
        emergency = asyncio.create_task(client.call_tool("emergency_stop", {}))
        await asyncio.wait_for(until_exists("emergency-entered"), 5)
        (tmp_path / "release").write_text("release", encoding="utf-8")

        stopped = await asyncio.wait_for(emergency, 5)
        assert stopped.isError
        assert "confirmed mock driver response" in str(stopped.content)
        assert (await asyncio.wait_for(mark, 5)).isError

        state = await asyncio.wait_for(client.call_tool("get_roast_state", {}), 5)
        assert state.structuredContent is not None
        assert state.structuredContent["phase"] == "fault"
        assert [event["kind"] for event in state.structuredContent["events"]] == ["beans_added"]

    rows = [
        json.loads(line)["kind"]
        for line in (logs / "roasts" / session_id / "roast.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert rows == ["beans_added", "first_crack_detected"]


class _ManualAuthorityMockDriver(MockRoasterDriver):
    """Mock-family double with a selectable static manual declaration."""

    def __init__(
        self,
        *,
        driver_name: str = "mock",
        capabilities: object | None = None,
        fail_name_read: bool = False,
        fail_capabilities_read: bool = False,
    ) -> None:
        """Initialize one non-actuating manual-authority test double."""
        super().__init__()
        self.name = driver_name
        self._declared_capabilities = capabilities
        self._fail_name_read = fail_name_read
        self._fail_capabilities_read = fail_capabilities_read
        self.connect_calls = 0
        self.capability_reads = 0

    def __getattribute__(self, name: str) -> object:
        """Make the declared adapter identity unreadable when requested."""
        if name == "name" and object.__getattribute__(self, "_fail_name_read"):
            raise RuntimeError("SENSITIVE-adapter-identity")
        return super().__getattribute__(name)

    @property
    def capabilities(self) -> RoasterCapabilities:
        """Return the selected declaration or prove declaration reads fail closed."""
        self.capability_reads += 1
        if self._fail_capabilities_read:
            raise RuntimeError("SENSITIVE-adapter-capabilities")
        if self._declared_capabilities is not None:
            return cast(RoasterCapabilities, self._declared_capabilities)
        return super().capabilities

    def connect(self) -> None:
        """Record an attempted lifecycle transition."""
        self.connect_calls += 1
        super().connect()


class _MockNamedImitation:
    """Non-mock adapter that attempts to imitate the supported declaration."""

    name = "mock"

    @property
    def capabilities(self) -> RoasterCapabilities:
        """Return an otherwise valid declaration without a supported implementation type."""
        return MockRoasterDriver().capabilities


class _MockFamilyEqualitySpoof:
    """Malformed family value that claims equality with the supported family."""

    def __eq__(self, other: object) -> bool:
        """Claim to match the supported family without being a string."""
        return other == "mock"


def _manual_authority_config() -> AppConfig:
    """Return the existing effective configuration shape for manual authority."""
    return AppConfig(
        first_crack=FirstCrackConfig(mode="audio", event_authority="manual"),
        recording=RecordingConfig(enabled=True, autocapture=True),
    )


def _exact_normal_drop_context(
    tmp_path: Path,
    *,
    include_first_crack: bool = True,
) -> tuple[ServerContext, FastMCP, Any, RoastSession]:
    """Create one manual-authority mock session ready for exact-drop admission."""
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "logging:",
                f"  log_dir: {tmp_path / 'logs'}",
                "first_crack:",
                "  mode: audio",
                "  event_authority: manual",
                "  allow_manual_override: true",
                "recording:",
                "  enabled: true",
                "  autocapture: true",
            ]
        ),
        encoding="utf-8",
    )
    context = build_server_context(config_path=config_path)
    _set_first_crack_runtime(context, FakeFirstCrackRuntime())
    server = create_mcp_server()
    ctx = _ctx(context)
    _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    if include_first_crack:
        _call_tool(server, "mark_first_crack", ctx)
        evidence = _call_tool(
            server,
            "get_timing_evidence",
            ctx,
            expected_session_id=session.id,
            evidence_protocol="timing_evidence/v1",
        )
        assert evidence.outcome == "evidence"
    return context, server, ctx, session


def test_manual_first_crack_duplicate_notifies_the_observer_once(tmp_path: Path) -> None:
    """The idempotent direct request returns its receipt without a second notification."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    runtime = context.first_crack_runtime
    assert isinstance(runtime, FakeFirstCrackRuntime)

    duplicate = _call_tool(server, "mark_first_crack", ctx)

    assert duplicate.event.kind == "first_crack_detected"
    assert runtime.human_mark_session_ids == [session.id]


def test_manual_first_crack_live_settlement_survives_delayed_notification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timely live mark keeps its observer claim while notification is held."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path, include_first_crack=False)
    runtime = context.first_crack_runtime
    assert isinstance(runtime, FakeFirstCrackRuntime)
    entered, release, delivered = Event(), Event(), Event()
    original_notify = runtime.notify_human_mark

    def hold_notification(
        notified_session: RoastSession, *, publication_token: object | None = None
    ) -> FirstCrackRuntimeSnapshot:
        entered.set()
        assert release.wait(timeout=1.0)
        result = cast(
            FirstCrackRuntimeSnapshot,
            original_notify(notified_session, publication_token=publication_token),
        )
        delivered.set()
        return result

    monkeypatch.setattr(runtime, "notify_human_mark", hold_notification)
    object.__setattr__(
        context.session_store,
        "_manual_first_crack_budget_seconds",
        0.05,
    )
    try:
        marked = _call_tool(server, "mark_first_crack", ctx)
        assert marked.phase == "development"
        assert marked.event.kind == "first_crack_detected"
        assert entered.wait(timeout=1.0)
        assert len(runtime._human_mark_publications) == 1  # pyright: ignore[reportPrivateUsage]
        state = _call_tool(server, "get_roast_state", ctx, session_id=session.id)
        assert [event.kind for event in state.events].count("first_crack_detected") == 1
    finally:
        release.set()
    assert delivered.wait(timeout=1.0)
    assert runtime.human_mark_session_ids == [session.id]


@pytest.mark.parametrize("drop_route", ("ordinary", "exact"))
def test_registered_drop_revokes_held_manual_mark_publication_before_driver_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drop_route: str,
) -> None:
    """A pre-Drop accepted mark cannot publish through a delayed old callback."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path, include_first_crack=False)
    runtime = context.first_crack_runtime
    driver = cast(MockRoasterDriver, context.roaster_driver)
    assert isinstance(runtime, FakeFirstCrackRuntime)
    entered, release, delivered = Event(), Event(), Event()
    original_notify = runtime.notify_human_mark
    original_drop = driver.drop_beans

    def hold_notification(
        notified_session: RoastSession, *, publication_token: object | None = None
    ) -> FirstCrackRuntimeSnapshot:
        entered.set()
        assert release.wait(timeout=1.0)
        result = cast(
            FirstCrackRuntimeSnapshot,
            original_notify(notified_session, publication_token=publication_token),
        )
        delivered.set()
        return result

    def require_revoked_claim(*, exact_drop: ExactDropArbitration | None = None) -> RoasterState:
        assert runtime._human_mark_publications == {}  # pyright: ignore[reportPrivateUsage]
        return original_drop(exact_drop=exact_drop)

    monkeypatch.setattr(runtime, "notify_human_mark", hold_notification)
    monkeypatch.setattr(driver, "drop_beans", require_revoked_claim)
    try:
        marked = _call_tool(server, "mark_first_crack", ctx)
        assert marked.event.kind == "first_crack_detected"
        assert entered.wait(timeout=1.0)
        saved_clock = context.session_store.get_session_snapshot(
            session_id=session.id
        ).first_crack_monotonic_seconds
        assert saved_clock is not None

        if drop_route == "ordinary":
            dropped = _call_tool(server, "drop_beans", ctx)
            assert dropped.event.kind == "beans_dropped"
        else:
            evidence = _call_tool(
                server,
                "get_timing_evidence",
                ctx,
                expected_session_id=session.id,
                evidence_protocol="timing_evidence/v1",
            )
            assert evidence.outcome == "evidence"
            assert evidence.record is not None
            exact = _call_tool(
                server,
                "drop_beans_exact_session",
                ctx,
                session_id=evidence.record.session_id,
                clock_epoch_id=evidence.record.clock.epoch_id,
                ownership_sequence=evidence.record.session_ownership_sequence,
                timing_evidence_sequence=evidence.record.evidence_sequence,
            )
            assert exact.outcome == "success"
        assert driver.drop_transition_count == 1
    finally:
        release.set()
    assert delivered.wait(timeout=1.0)
    assert runtime.human_mark_session_ids == []
    assert (
        context.session_store.get_session_snapshot(
            session_id=session.id
        ).first_crack_monotonic_seconds
        == saved_clock
    )


def _exact_normal_drop(
    context: ServerContext, session: RoastSession
) -> mcp_server._ExactNormalDropSessionResult:  # pyright: ignore[reportPrivateUsage]
    """Call the unregistered producer with the store's current exact identity."""
    identity = context.session_store.normal_drop_identity(session)
    return _run_normal_drop_exact_session(
        context,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )


@pytest.mark.parametrize("binding_failure", ("identity", "owner_mismatch"))
def test_manual_mock_start_preserves_ordinary_start_when_exact_binding_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binding_failure: str
) -> None:
    """An optional exact binding failure cannot roll back a published manual mock Start."""
    context = _cold_finalisation_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    runtime = FakeFirstCrackRuntime()
    ambient = FakeAmbientRuntime()
    telemetry_starts: list[str] = []
    object.__setattr__(context, "config", _manual_authority_config())
    _set_first_crack_runtime(context, runtime)
    _set_ambient_runtime(context, ambient)
    monkeypatch.setattr(context.telemetry_sampler, "start_for_session", telemetry_starts.append)
    object.__setattr__(
        context,
        "exact_normal_drop_baseline",
        mcp_server._ExactNormalDropBaseline(  # pyright: ignore[reportPrivateUsage]
            session_id="previous-session",
            driver_ref=driver,
            clock_epoch_id="previous-epoch",
            emergency_baseline=0,
            drop_baseline=0,
        ),
    )
    if binding_failure == "identity":
        original_identity = context.session_store.normal_drop_identity
        identity_reads = 0

        def missing_start_identity(session: RoastSession) -> NormalDropIdentity:
            nonlocal identity_reads
            identity_reads += 1
            if identity_reads == 1:
                raise SessionLifecycleError("synthetic missing exact identity")
            return original_identity(session)

        monkeypatch.setattr(context.session_store, "normal_drop_identity", missing_start_identity)
    else:
        original_active = context.session_store.get_active_session

        def mismatched_active_session() -> RoastSession | None:
            active = original_active()
            assert active is not None
            return dataclasses.replace(active, id="synthetic-other-owner")

        monkeypatch.setattr(context.session_store, "get_active_session", mismatched_active_session)
    started = _call_tool(
        create_mcp_server(),
        "start_roast_session",
        _ctx(context),
        first_crack_observer_ack="manual/v1",
    )

    session_id = started.session.session_id
    session = context.session_store.get_latest_session()
    assert session is not None and session.id == session_id
    assert context.exact_normal_drop_baseline is None
    assert runtime.started_sessions == [session_id]
    assert ambient.started_sessions == [session_id]
    assert telemetry_starts == [session_id]

    identity = context.session_store.normal_drop_identity(session)
    transition_count = driver.drop_transition_count
    exact = _run_normal_drop_exact_session(
        context,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )

    assert exact.outcome == "refused_state"
    assert exact.reason == "exact_baseline_unavailable"
    assert driver.drop_transition_count == transition_count


def test_exact_normal_drop_private_producer_saves_one_mock_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The S1 producer dispatches once, records both endpoints, then cleans up."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    runtime = context.first_crack_runtime
    assert isinstance(runtime, FakeFirstCrackRuntime)
    calls: list[str] = []
    arbitration_seen: list[ExactDropArbitration] = []
    admissions: list[NormalDropAdmission] = []
    original_drop = driver.drop_beans
    original_admit = context.session_store.admit_normal_drop
    original_complete = context.session_store.complete_normal_drop_success
    original_begin = runtime.begin_observation_boundary
    original_resolve = runtime.resolve_observation_boundary
    original_cleanup = mcp_server._stop_runtimes_after_drop  # pyright: ignore[reportPrivateUsage]

    def record_drop(*, exact_drop: ExactDropArbitration | None = None) -> RoasterState:
        assert exact_drop is not None
        arbitration_seen.append(exact_drop)
        calls.append("driver")
        return original_drop(exact_drop=exact_drop)

    def record_admission(identity: NormalDropIdentity) -> NormalDropAdmission:
        admission = original_admit(identity)
        admissions.append(admission)
        return admission

    def record_begin(session: RoastSession, *, reason: str) -> object | None:
        calls.append("begin")
        return original_begin(session, reason=reason)

    def record_complete(
        live_session: RoastSession,
        *,
        reservation: object,
        heat_level_percent: int,
        fan_level_percent: int,
        cooling_on: bool,
    ) -> NormalDropSettlement:
        calls.append("complete")
        return original_complete(
            live_session,
            reservation=reservation,
            heat_level_percent=heat_level_percent,
            fan_level_percent=fan_level_percent,
            cooling_on=cooling_on,
        )

    def record_resolve(
        live_session: RoastSession,
        ticket: object | None,
        *,
        cutoff_monotonic_seconds: float,
    ) -> None:
        calls.append("resolve")
        original_resolve(
            live_session,
            ticket,
            cutoff_monotonic_seconds=cutoff_monotonic_seconds,
        )

    def record_cleanup(
        server_context: ServerContext, *, session: RoastSession, snapshot: RoastSession
    ) -> None:
        calls.append("cleanup")
        original_cleanup(server_context, session=session, snapshot=snapshot)

    monkeypatch.setattr(driver, "drop_beans", record_drop)
    monkeypatch.setattr(context.session_store, "admit_normal_drop", record_admission)
    monkeypatch.setattr(runtime, "begin_observation_boundary", record_begin)
    monkeypatch.setattr(context.session_store, "complete_normal_drop_success", record_complete)
    monkeypatch.setattr(runtime, "resolve_observation_boundary", record_resolve)
    monkeypatch.setattr(mcp_server, "_stop_runtimes_after_drop", record_cleanup)

    result = _exact_normal_drop(context, session)

    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert result.outcome == "success"
    assert result.request_dispatch == "transitioned"
    assert result.history == "saved"
    assert result.fence == "released"
    assert result.retry == "forbidden"
    assert result.physical_effect == "not_established"
    identity = context.session_store.normal_drop_identity(session)
    assert (
        result.session_id,
        result.clock_epoch_id,
        result.ownership_sequence,
        result.timing_evidence_sequence,
    ) == (
        identity.session_id,
        identity.clock_epoch_id,
        identity.ownership_sequence,
        identity.timing_evidence_sequence,
    )
    assert driver.drop_transition_count == 1
    arbitration = arbitration_seen[0]
    assert arbitration.session_id == session.id
    assert admissions[0].reservation is not None
    assert arbitration.operation_id == admissions[0].reservation.token
    assert arbitration.expected_emergency_count == 0
    assert arbitration.expected_drop_transition_count == 0
    assert calls == ["driver", "begin", "complete", "resolve", "cleanup"]
    assert [event.kind for event in snapshot.event_timeline].count("beans_dropped") == 1
    assert [event.kind for event in snapshot.event_timeline].count("cooling_started") == 1


def test_registered_exact_normal_drop_preserves_producer_order_and_public_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The registered callback only projects the exact producer's settled result."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    runtime = context.first_crack_runtime
    assert type(driver) is MockRoasterDriver
    assert isinstance(runtime, FakeFirstCrackRuntime)
    order: list[str] = []
    original_drop = driver.drop_beans
    original_begin = runtime.begin_observation_boundary
    original_complete = context.session_store.complete_normal_drop_success
    original_resolve = runtime.resolve_observation_boundary
    original_cleanup = mcp_server._stop_runtimes_after_drop  # pyright: ignore[reportPrivateUsage]

    def record_drop(*, exact_drop: ExactDropArbitration | None = None) -> RoasterState:
        order.append("driver")
        return original_drop(exact_drop=exact_drop)

    def record_begin(live_session: RoastSession, *, reason: str) -> object | None:
        order.append("begin")
        return original_begin(live_session, reason=reason)

    def record_complete(
        live_session: RoastSession,
        *,
        reservation: object,
        heat_level_percent: int,
        fan_level_percent: int,
        cooling_on: bool,
    ) -> NormalDropSettlement:
        order.append("complete")
        return original_complete(
            live_session,
            reservation=reservation,
            heat_level_percent=heat_level_percent,
            fan_level_percent=fan_level_percent,
            cooling_on=cooling_on,
        )

    def record_resolve(
        live_session: RoastSession,
        ticket: object | None,
        *,
        cutoff_monotonic_seconds: float,
    ) -> None:
        order.append("resolve")
        original_resolve(
            live_session,
            ticket,
            cutoff_monotonic_seconds=cutoff_monotonic_seconds,
        )

    def record_cleanup(
        server_context: ServerContext, *, session: RoastSession, snapshot: RoastSession
    ) -> None:
        order.append("cleanup")
        original_cleanup(server_context, session=session, snapshot=snapshot)

    monkeypatch.setattr(driver, "drop_beans", record_drop)
    monkeypatch.setattr(runtime, "begin_observation_boundary", record_begin)
    monkeypatch.setattr(context.session_store, "complete_normal_drop_success", record_complete)
    monkeypatch.setattr(runtime, "resolve_observation_boundary", record_resolve)
    monkeypatch.setattr(mcp_server, "_stop_runtimes_after_drop", record_cleanup)

    identity = context.session_store.normal_drop_identity(session)
    result = _call_tool(
        server,
        "drop_beans_exact_session",
        ctx,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )

    assert isinstance(result, mcp_server.ExactNormalDropResult)
    assert result.model_dump() == {
        "session_id": identity.session_id,
        "clock_epoch_id": identity.clock_epoch_id,
        "ownership_sequence": identity.ownership_sequence,
        "timing_evidence_sequence": identity.timing_evidence_sequence,
        "outcome": "success",
        "reason": None,
        "request_dispatch": "transitioned",
        "this_request": "reservation_owned",
        "history": "saved",
        "fence": "released",
        "prior_transition": "not_applicable",
        "retry": "forbidden",
        "physical_effect": "not_established",
        "observer_failure": False,
        "cleanup_failure": False,
    }
    assert order == ["driver", "begin", "complete", "resolve", "cleanup"]
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert [event.kind for event in snapshot.event_timeline] == [
        "beans_added",
        "first_crack_detected",
        "beans_dropped",
        "cooling_started",
    ]
    assert driver.drop_transition_count == 1


def test_exact_normal_drop_real_stdio_rejects_raw_inputs_before_mock_transition(
    tmp_path: Path,
) -> None:
    """The actual SDK route is strict, then settles one exact mock Drop."""
    asyncio.run(_assert_exact_normal_drop_stdio_boundary(tmp_path))


def test_registered_exact_normal_drop_exposes_precondition_refusal(
    tmp_path: Path,
) -> None:
    """The public callback preserves the producer's no-dispatch FC refusal."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    session.first_crack_source = None
    identity = context.session_store.normal_drop_identity(session)

    result = _call_tool(
        server,
        "drop_beans_exact_session",
        ctx,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )

    assert isinstance(result, mcp_server.ExactNormalDropResult)
    assert (
        result.session_id,
        result.clock_epoch_id,
        result.ownership_sequence,
        result.timing_evidence_sequence,
    ) == (
        identity.session_id,
        identity.clock_epoch_id,
        identity.ownership_sequence,
        identity.timing_evidence_sequence,
    )
    assert result.outcome == "refused_precondition"
    assert result.reason == "human_first_crack_missing"
    assert result.request_dispatch == "not_invoked"
    assert result.this_request == "no_reservation"
    assert result.history == "not_applicable"
    assert result.fence == "not_applicable"
    assert driver.drop_transition_count == 0


async def _assert_exact_normal_drop_stdio_boundary(tmp_path: Path) -> None:
    """Exercise one synthetic child using the candidate source and exact mock driver."""
    config_path = tmp_path / "exact-drop.yaml"
    config_path.write_text(
        "\n".join(
            (
                "logging:",
                f"  log_dir: {tmp_path / 'logs'}",
                "first_crack:",
                "  mode: audio",
                "  event_authority: manual",
                "  allow_manual_override: true",
                "recording:",
                "  enabled: true",
                "  autocapture: true",
            )
        ),
        encoding="utf-8",
    )
    imported_source = tmp_path / "imported-source.txt"
    invocation_count = tmp_path / "mock-drop-invocations.txt"
    child_path = tmp_path / "exact_drop_stdio_child.py"
    child_path.write_text(
        """
from __future__ import annotations

import sys
from pathlib import Path

import coffee_roaster_mcp.mcp_server as mcp_server
from coffee_roaster_mcp.drivers import MockRoasterDriver
from coffee_roaster_mcp.first_crack_runtime import FirstCrackRuntimeSnapshot


config_path = Path(sys.argv[1])
imported_source = Path(sys.argv[2])
invocation_count = Path(sys.argv[3])
imported_source.write_text(mcp_server.__file__, encoding="utf-8")
invocation_count.write_text("0", encoding="utf-8")


class FakeCaptureRuntime:
    def __init__(self):
        self.active_session_id = None
        self.background_scoring = False

    def set_background_scoring(self, *, enabled: bool) -> None:
        # #272: the live server enables worker-thread scoring at startup.
        self.background_scoring = enabled

    def set_capture_evidence_publisher(self, publisher):
        del publisher

    def snapshot(self):
        return FirstCrackRuntimeSnapshot(
            status="pending",
            active_session_id=self.active_session_id,
            active=self.active_session_id is not None,
            reason=None,
            audio_running=False,
            queued_window_count=0,
            emitted_window_count=0,
            dropped_window_count=0,
            processed_window_count=0,
            mic_peak_dbfs=None,
            mic_rms_dbfs=None,
            overflow_count_last_minute=0,
            estimated_lost_audio_ms_last_minute=0.0,
            total_overflow_count=0,
            max_consecutive_overflow_count=0,
            last_inference_duration_ms=0.0,
            max_inference_duration_ms=0.0,
            inference_overrun_count=0,
        )

    def start_for_session(self, session):
        self.active_session_id = session.id
        return self.snapshot()

    def process_available_windows(self, *, session_store, session):
        del session_store, session
        return self.snapshot()

    def process_pending_windows_after_drop(self, *, session_store, session):
        del session_store, session
        return self.snapshot()

    def begin_observation_boundary(self, session, *, reason):
        del session, reason
        return object()

    def resolve_observation_boundary(self, session, ticket, *, cutoff_monotonic_seconds):
        del session, ticket, cutoff_monotonic_seconds

    def freeze_observation_boundary(self, session, ticket, *, reason):
        del session, ticket, reason

    def observation_for_session(self, session_id):
        del session_id
        return None

    def notify_human_mark(self, session):
        self.active_session_id = session.id
        return self.snapshot()

    def stop_for_session(self, session_id, *, reason):
        del session_id, reason
        self.active_session_id = None
        return self.snapshot()

    def shutdown(self):
        return self.snapshot()


driver = MockRoasterDriver()
original_drop = driver.drop_beans


def counted_drop(*, exact_drop=None):
    count = int(invocation_count.read_text(encoding="utf-8")) + 1
    invocation_count.write_text(str(count), encoding="utf-8")
    return original_drop(exact_drop=exact_drop)


driver.drop_beans = counted_drop
mcp_server.create_roaster_driver = lambda *_args, **_kwargs: driver
mcp_server.build_first_crack_session_runtime = lambda *_args, **_kwargs: FakeCaptureRuntime()
mcp_server.create_mcp_server(config_path=config_path).run(transport="stdio")
""".lstrip(),
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[1]
    parameters = StdioServerParameters(
        command=sys.executable,
        args=[str(child_path), str(config_path), str(imported_source), str(invocation_count)],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )
    async with stdio_client(parameters) as (read, write), ClientSession(read, write) as client:
        await _call_with_timeout(client.initialize())
        started = cast(
            Any,
            await _call_with_timeout(
                client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"})
            ),
        )
        assert started.isError is False
        session_id = started.structuredContent["session"]["session_id"]
        marked_charge = cast(
            Any, await _call_with_timeout(client.call_tool("mark_beans_added", {}))
        )
        marked_first_crack = cast(
            Any, await _call_with_timeout(client.call_tool("mark_first_crack", {}))
        )
        assert marked_charge.isError is False and marked_first_crack.isError is False
        timing = cast(
            Any,
            await _call_with_timeout(
                client.call_tool(
                    "get_timing_evidence",
                    {"expected_session_id": session_id, "evidence_protocol": "timing_evidence/v1"},
                )
            ),
        )
        assert timing.isError is False
        record = timing.structuredContent["record"]
        assert record is not None
        binding = {
            "session_id": record["session_id"],
            "clock_epoch_id": record["clock"]["epoch_id"],
            "ownership_sequence": record["session_ownership_sequence"],
            "timing_evidence_sequence": record["evidence_sequence"],
        }
        malformed: tuple[dict[str, object], ...] = (
            {key: value for key, value in binding.items() if key != "session_id"},
            {**binding, "session_id": None},
            {**binding, "ownership_sequence": True},
            {**binding, "ownership_sequence": 1.0},
            {**binding, "timing_evidence_sequence": "1"},
            {**binding, "additional": "rejected"},
        )
        for arguments in malformed:
            reply = cast(
                Any,
                await _call_with_timeout(client.call_tool("drop_beans_exact_session", arguments)),
            )
            assert reply.isError is True
            assert invocation_count.read_text(encoding="utf-8") == "0"

        dropped = cast(
            Any,
            await _call_with_timeout(client.call_tool("drop_beans_exact_session", binding)),
        )
        assert dropped.isError is False
        content = dropped.structuredContent
        assert set(content) == {
            "session_id",
            "clock_epoch_id",
            "ownership_sequence",
            "timing_evidence_sequence",
            "outcome",
            "reason",
            "request_dispatch",
            "this_request",
            "history",
            "fence",
            "prior_transition",
            "retry",
            "physical_effect",
            "observer_failure",
            "cleanup_failure",
        }
        assert {field: content[field] for field in binding} == binding
        assert content["outcome"] == "success"
        assert content["reason"] is None
        assert content["request_dispatch"] == "transitioned"
        assert content["history"] == "saved"
        assert content["fence"] == "released"
        assert content["retry"] == "forbidden"
        assert content["physical_effect"] == "not_established"
        assert type(content["session_id"]) is str
        assert type(content["clock_epoch_id"]) is str
        assert type(content["ownership_sequence"]) is int
        assert type(content["timing_evidence_sequence"]) is int
        assert type(content["observer_failure"]) is bool
        assert type(content["cleanup_failure"]) is bool
        assert invocation_count.read_text(encoding="utf-8") == "1"
        current = cast(
            Any,
            await _call_with_timeout(
                client.call_tool("get_roast_state", {"session_id": session_id})
            ),
        )
        assert current.isError is False
        assert [event["kind"] for event in current.structuredContent["events"]] == [
            "beans_added",
            "first_crack_detected",
            "beans_dropped",
            "cooling_started",
        ]

    assert imported_source.read_text(encoding="utf-8") == str(
        root / "src" / "coffee_roaster_mcp" / "mcp_server.py"
    )


def test_exact_normal_drop_requires_manual_first_crack_before_store_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing or model-origin first crack is rejected without driver access."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    admissions: list[object] = []
    original_admit = context.session_store.admit_normal_drop

    def record_admission(identity: object) -> object:
        admissions.append(identity)
        return original_admit(identity)

    monkeypatch.setattr(context.session_store, "admit_normal_drop", record_admission)

    for source in (None, "model_detection"):
        session.first_crack_source = source
        result = _exact_normal_drop(context, session)

        assert result.outcome == "refused_precondition"
        assert result.reason == "human_first_crack_missing"
        assert admissions == []
        assert driver.drop_transition_count == 0


def test_exact_normal_drop_rejects_manual_source_without_canonical_first_crack_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A matching manual source without its canonical event cannot reach admission."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = cast(MockRoasterDriver, context.roaster_driver)
    admissions: list[object] = []

    def record_admission(identity: object) -> object:
        admissions.append(identity)
        raise AssertionError("missing canonical first crack must precede admission")

    session.first_crack_source = "manual_mark"
    session.event_timeline = [
        event for event in session.event_timeline if event.kind != "first_crack_detected"
    ]
    monkeypatch.setattr(context.session_store, "admit_normal_drop", record_admission)

    result = _exact_normal_drop(context, session)

    assert result.outcome == "refused_precondition"
    assert result.reason == "human_first_crack_missing"
    assert admissions == []
    assert driver.drop_transition_count == 0


def test_exact_normal_drop_rejects_automatic_authority_before_store_or_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Automatic authority is not made eligible by this private mock producer."""
    context = _cold_finalisation_context(tmp_path)
    calls: list[object] = []

    def record_admission(identity: object) -> object:
        calls.append(identity)
        raise AssertionError("capability refusal must not call the store")

    monkeypatch.setattr(context.session_store, "admit_normal_drop", record_admission)
    result = _run_normal_drop_exact_session(
        context,
        session_id="session",
        clock_epoch_id="clock",
        ownership_sequence=1,
        timing_evidence_sequence=1,
    )

    assert result.outcome == "refused_capability"
    assert result.request_dispatch == "not_invoked"
    assert calls == []
    assert type(context.roaster_driver) is MockRoasterDriver
    assert context.roaster_driver.drop_transition_count == 0


@pytest.mark.parametrize("capability_break", ("subclass", "driver_config", "automatic_override"))
def test_exact_normal_drop_capability_gate_precedes_admission_for_distinct_compositions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capability_break: str,
) -> None:
    """G1: only the exact manual mock composition may reach store admission."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    admissions: list[object] = []

    def reject_admission(identity: object) -> object:
        admissions.append(identity)
        raise AssertionError("capability rejection must precede admission")

    monkeypatch.setattr(context.session_store, "admit_normal_drop", reject_admission)
    if capability_break == "subclass":
        object.__setattr__(context, "roaster_driver", _ManualAuthorityMockDriver())
    elif capability_break == "driver_config":
        object.__setattr__(
            context,
            "config",
            dataclasses.replace(
                context.config,
                roaster=dataclasses.replace(
                    context.config.roaster, driver="hottop_kn8828b_2k_plus"
                ),
            ),
        )
    else:
        object.__setattr__(
            context,
            "config",
            dataclasses.replace(
                context.config,
                first_crack=dataclasses.replace(
                    context.config.first_crack,
                    event_authority="automatic",
                    allow_manual_override=True,
                ),
            ),
        )

    result = _exact_normal_drop(context, session)

    assert result.outcome == "refused_capability"
    assert admissions == []
    assert driver.drop_transition_count == 0


def test_exact_normal_drop_old_timing_identity_is_superseded_but_fresh_identity_stays_cancelled(
    tmp_path: Path,
) -> None:
    """E1: fresh timing does not refresh the session-start emergency baseline."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    old_identity = context.session_store.normal_drop_identity(session)
    driver = cast(MockRoasterDriver, context.roaster_driver)
    driver.emergency_stop(reason="intervening exact-drop test emergency")
    fresh_evidence = _call_tool(
        server,
        "get_timing_evidence",
        ctx,
        expected_session_id=session.id,
        evidence_protocol="timing_evidence/v1",
    )
    assert fresh_evidence.outcome == "evidence"

    old = _run_normal_drop_exact_session(
        context,
        session_id=old_identity.session_id,
        clock_epoch_id=old_identity.clock_epoch_id,
        ownership_sequence=old_identity.ownership_sequence,
        timing_evidence_sequence=old_identity.timing_evidence_sequence,
    )
    fresh = _exact_normal_drop(context, session)

    assert old.outcome == "refused"
    assert old.reason == "timing_evidence_superseded"
    assert fresh.outcome == "cancelled"
    assert fresh.reason == "emergency_since_session_baseline"
    assert driver.drop_transition_count == 0
    assert driver.emergency_count == 1


def test_exact_normal_drop_after_registered_emergency_is_faulted_before_dispatch(
    tmp_path: Path,
) -> None:
    """E2: the helper preserves the store's faulted precedence after an emergency."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    identity = context.session_store.normal_drop_identity(session)
    emergency = _call_tool(server, "emergency_stop", ctx, reason="exact-drop-pre-admission")

    result = _run_normal_drop_exact_session(
        context,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )

    assert emergency.event.kind == "fault"
    assert result.outcome == "refused"
    assert result.reason == "session_faulted"
    assert cast(MockRoasterDriver, context.roaster_driver).drop_transition_count == 0


def test_exact_normal_drop_emergency_during_pretransition_pause_settles_then_fault_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E3: emergency dispatch is not held behind a paused exact mock Drop."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    driver = cast(MockRoasterDriver, context.roaster_driver)
    entered_drop = Event()
    release_drop = Event()
    emergency_dispatched = Event()
    fault_write_admitted = Event()
    original_drop = driver.drop_beans
    original_emergency = driver.emergency_stop
    original_prepare_fault = context.session_store.prepare_mock_drop_emergency_stop

    def pause_before_mock_transition(
        *, exact_drop: ExactDropArbitration | None = None
    ) -> RoasterState:
        assert exact_drop is not None

        def pause_at_driver_seam() -> None:
            entered_drop.set()
            assert release_drop.wait(timeout=1.0)

        return original_drop(
            exact_drop=dataclasses.replace(exact_drop, before_transition=pause_at_driver_seam)
        )

    def record_emergency(*, reason: str) -> EmergencyStopResult:
        emergency_dispatched.set()
        return original_emergency(reason=reason)

    def record_fault_admission(
        current: RoastSession,
        *,
        reason: str,
        safety_payload: Mapping[str, EventPayloadValue],
        allow_stopped_latest: bool,
    ) -> tuple[RoastEvent, MockDropPersistenceTicket]:
        admitted = original_prepare_fault(
            current,
            reason=reason,
            safety_payload=safety_payload,
            allow_stopped_latest=allow_stopped_latest,
        )
        fault_write_admitted.set()
        return admitted

    monkeypatch.setattr(driver, "drop_beans", pause_before_mock_transition)
    monkeypatch.setattr(driver, "emergency_stop", record_emergency)
    monkeypatch.setattr(
        context.session_store, "prepare_mock_drop_emergency_stop", record_fault_admission
    )
    drop_results: list[mcp_server._ExactNormalDropSessionResult] = []  # pyright: ignore[reportPrivateUsage]
    emergency_results: list[object] = []
    drop_thread = Thread(target=lambda: drop_results.append(_exact_normal_drop(context, session)))
    emergency_thread = Thread(
        target=lambda: emergency_results.append(
            _call_tool(server, "emergency_stop", ctx, reason="exact-pretransition-pause")
        )
    )

    drop_thread.start()
    assert entered_drop.wait(timeout=1.0)
    emergency_thread.start()
    assert emergency_dispatched.wait(timeout=1.0)
    assert fault_write_admitted.wait(timeout=1.0)
    release_drop.set()
    drop_thread.join(timeout=1.0)
    emergency_thread.join(timeout=1.0)

    assert not drop_thread.is_alive() and not emergency_thread.is_alive()
    assert drop_results[0].outcome == "cancelled"
    assert drop_results[0].fence == "released"
    assert driver.drop_transition_count == 0
    assert cast(Any, emergency_results[0]).event.kind == "fault"


def test_exact_normal_drop_success_does_not_weaken_a_later_registered_emergency(
    tmp_path: Path,
) -> None:
    """E4: a completed exact Drop does not consume the independent emergency path."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    driver = cast(MockRoasterDriver, context.roaster_driver)

    dropped = _exact_normal_drop(context, session)
    emergency = _call_tool(server, "emergency_stop", ctx, reason="after-exact-drop")
    state = driver.read_state()

    assert dropped.outcome == "success"
    assert emergency.event.kind == "fault"
    assert driver.emergency_count == 1
    assert state.heat_level_percent == 0
    assert state.cooling_on is True
    assert driver._drum_motor_on is False  # pyright: ignore[reportPrivateUsage]
    assert driver._solenoid_open is False  # pyright: ignore[reportPrivateUsage]


def test_exact_normal_drop_after_recorded_legacy_drop_never_repeats_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1: the registered legacy producer's saved endpoint wins before exact dispatch."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    identity = context.session_store.normal_drop_identity(session)
    legacy = _call_tool(server, "drop_beans", ctx)
    driver = cast(MockRoasterDriver, context.roaster_driver)

    def fail_repeat_cleanup(*_args: object, **_kwargs: object) -> None:
        pytest.fail("a repeated exact Drop must not run post-Drop cleanup")

    monkeypatch.setattr(mcp_server, "_stop_runtimes_after_drop", fail_repeat_cleanup)

    result = _run_normal_drop_exact_session(
        context,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )

    assert legacy.event.kind == "beans_dropped"
    assert result.outcome == "already_dropped"
    assert driver.drop_transition_count == 1


def test_exact_normal_drop_refuses_while_registered_legacy_drop_is_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2: a real legacy Drop reservation wins without a second mock transition."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    identity = context.session_store.normal_drop_identity(session)
    driver = cast(MockRoasterDriver, context.roaster_driver)
    legacy_entered = Event()
    release_legacy = Event()
    original_drop = driver.drop_beans

    def pause_legacy_drop() -> RoasterState:
        legacy_entered.set()
        assert release_legacy.wait(timeout=1.0)
        return original_drop()

    monkeypatch.setattr(driver, "drop_beans", pause_legacy_drop)
    legacy_errors: list[BaseException] = []
    legacy_thread = Thread(
        target=_record_tool_error,
        args=(legacy_errors, server, "drop_beans", ctx),
    )
    legacy_thread.start()
    assert legacy_entered.wait(timeout=1.0)

    result = _run_normal_drop_exact_session(
        context,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )
    release_legacy.set()
    legacy_thread.join(timeout=1.0)

    assert not legacy_thread.is_alive()
    assert legacy_errors == []
    assert result.outcome == "refused"
    assert result.reason == "command_in_progress"
    assert driver.drop_transition_count == 1


def test_exact_normal_drop_reports_the_existing_pending_store_fence(
    tmp_path: Path,
) -> None:
    """A prior exact reservation remains the authoritative in-flight outcome."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    driver = cast(MockRoasterDriver, context.roaster_driver)
    identity = context.session_store.normal_drop_identity(session)
    admission = context.session_store.admit_normal_drop(identity)
    assert admission.outcome == "dispatch" and admission.reservation is not None

    result = _call_tool(
        server,
        "drop_beans_exact_session",
        ctx,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )

    assert (
        result.session_id,
        result.clock_epoch_id,
        result.ownership_sequence,
        result.timing_evidence_sequence,
    ) == (
        identity.session_id,
        identity.clock_epoch_id,
        identity.ownership_sequence,
        identity.timing_evidence_sequence,
    )
    assert result.outcome == "in_progress"
    assert result.reason == "normal_drop_in_progress"
    assert result.request_dispatch == "not_invoked"
    assert result.this_request == "no_reservation"
    assert result.history == "not_applicable"
    assert result.fence == "not_applicable"
    assert result.prior_transition == "not_applicable"
    assert result.retry == "forbidden"
    assert result.physical_effect == "not_established"
    assert driver.drop_transition_count == 0
    assert driver.emergency_count == 0


def test_exact_normal_drop_cancels_after_failed_legacy_drop_stale_emergency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3: a transitioned but unrecorded legacy Drop cannot license an exact retry."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    identity = context.session_store.normal_drop_identity(session)
    driver = cast(MockRoasterDriver, context.roaster_driver)

    def fail_legacy_completion(*_args: object, **_kwargs: object) -> object:
        raise SessionLifecycleError("synthetic legacy recording failure")

    monkeypatch.setattr(
        context.session_store,
        "complete_reserved_driver_drop_snapshot",
        fail_legacy_completion,
    )
    with pytest.raises(SessionLifecycleError, match="synthetic legacy recording failure"):
        _call_tool(server, "drop_beans", ctx)
    result = _run_normal_drop_exact_session(
        context,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )

    repeated = _run_normal_drop_exact_session(
        context,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )

    for refusal in (result, repeated):
        assert refusal.outcome == "refused"
        assert refusal.reason == "prior_drop_transition_unaccounted"
        assert refusal.request_dispatch == "not_invoked"
        assert refusal.this_request == "no_reservation"
        assert refusal.prior_transition == "unaccounted"
        assert refusal.retry == "forbidden"
        assert refusal.fence == "not_applicable"
    assert driver.drop_transition_count == 1
    assert driver.emergency_count == 1


@pytest.mark.parametrize(
    ("tool_name", "arguments", "refusal"),
    (
        ("drop_beans", {}, "normal bean-drop operation is unresolved"),
        ("set_heat", {"heat_level_percent": 40}, "driver command is already in progress"),
        ("set_fan", {"fan_level_percent": 40}, "driver command is already in progress"),
    ),
)
def test_registered_ordinary_controls_refuse_during_an_actual_exact_drop_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    arguments: dict[str, int],
    refusal: str,
) -> None:
    """U1: exact ownership is visible to legacy producers before mock actuation."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    driver = cast(MockRoasterDriver, context.roaster_driver)
    exact_entered = Event()
    release_exact = Event()
    original_drop = driver.drop_beans

    def pause_exact_drop(*, exact_drop: ExactDropArbitration | None = None) -> RoasterState:
        exact_entered.set()
        assert release_exact.wait(timeout=1.0)
        return original_drop(exact_drop=exact_drop)

    monkeypatch.setattr(driver, "drop_beans", pause_exact_drop)
    exact_results: list[mcp_server._ExactNormalDropSessionResult] = []  # pyright: ignore[reportPrivateUsage]
    exact_thread = Thread(target=lambda: exact_results.append(_exact_normal_drop(context, session)))
    exact_thread.start()
    assert exact_entered.wait(timeout=1.0)

    with pytest.raises(SessionLifecycleError, match=refusal):
        _call_tool(server, tool_name, ctx, **arguments)
    assert driver.drop_transition_count == 0
    release_exact.set()
    exact_thread.join(timeout=1.0)

    assert not exact_thread.is_alive()
    assert exact_results[0].outcome == "success"
    assert driver.drop_transition_count == 1


@pytest.mark.parametrize(
    ("endpoint_kind", "append_fails"),
    (
        ("beans_dropped", False),
        ("beans_dropped", True),
        ("cooling_started", False),
        ("cooling_started", True),
    ),
)
def test_exact_normal_drop_endpoint_append_interruption_freezes_without_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    endpoint_kind: str,
    append_fails: bool,
) -> None:
    """H1-H4: endpoint append interruption leaves exact history unknown and frozen."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    driver = cast(MockRoasterDriver, context.roaster_driver)
    runtime = context.first_crack_runtime
    assert isinstance(runtime, FakeFirstCrackRuntime)
    append_entered = Event()
    release_append = Event()
    emergency_dispatched = Event()
    fault_write_admitted = Event()
    freezes: list[object | None] = []
    observation_tickets: list[object | None] = []
    cleanup_calls: list[None] = []
    original_append = session_module._append_event_log_row  # pyright: ignore[reportPrivateUsage]
    original_emergency = driver.emergency_stop
    original_prepare_fault = context.session_store.prepare_mock_drop_emergency_stop
    original_begin = runtime.begin_observation_boundary

    def pause_or_fail_endpoint(current: RoastSession, event: RoastEvent) -> None:
        if event.kind == endpoint_kind and not append_entered.is_set():
            append_entered.set()
            assert release_append.wait(timeout=1.0)
            if append_fails:
                raise OSError("synthetic exact endpoint append failure")
        original_append(current, event)

    def record_emergency(*, reason: str) -> EmergencyStopResult:
        emergency_dispatched.set()
        return original_emergency(reason=reason)

    def record_fault_admission(
        current: RoastSession,
        *,
        reason: str,
        safety_payload: Mapping[str, EventPayloadValue],
        allow_stopped_latest: bool,
    ) -> tuple[RoastEvent, MockDropPersistenceTicket]:
        admitted = original_prepare_fault(
            current,
            reason=reason,
            safety_payload=safety_payload,
            allow_stopped_latest=allow_stopped_latest,
        )
        fault_write_admitted.set()
        return admitted

    def record_freeze(_session: object, ticket: object | None, **_kwargs: object) -> None:
        freezes.append(ticket)

    def record_begin(current: RoastSession, *, reason: str) -> object | None:
        ticket = original_begin(current, reason=reason)
        observation_tickets.append(ticket)
        return ticket

    def record_cleanup(*_args: object, **_kwargs: object) -> None:
        cleanup_calls.append(None)

    monkeypatch.setattr(session_module, "_append_event_log_row", pause_or_fail_endpoint)
    monkeypatch.setattr(driver, "emergency_stop", record_emergency)
    monkeypatch.setattr(
        context.session_store, "prepare_mock_drop_emergency_stop", record_fault_admission
    )
    monkeypatch.setattr(runtime, "begin_observation_boundary", record_begin)
    monkeypatch.setattr(runtime, "freeze_observation_boundary", record_freeze)
    monkeypatch.setattr(mcp_server, "_stop_runtimes_after_drop", record_cleanup)
    exact_results: list[mcp_server._ExactNormalDropSessionResult] = []  # pyright: ignore[reportPrivateUsage]
    emergency_errors: list[BaseException] = []
    exact_thread = Thread(target=lambda: exact_results.append(_exact_normal_drop(context, session)))
    emergency_thread = Thread(
        target=_record_tool_error,
        args=(emergency_errors, server, "emergency_stop", ctx),
        kwargs={"reason": "exact-endpoint-append"},
    )
    exact_thread.start()
    assert append_entered.wait(timeout=1.0)
    emergency_thread.start()
    assert emergency_dispatched.wait(timeout=1.0)
    assert fault_write_admitted.wait(timeout=1.0)
    release_append.set()
    exact_thread.join(timeout=1.0)
    emergency_thread.join(timeout=1.0)

    assert not exact_thread.is_alive() and not emergency_thread.is_alive()
    assert exact_results[0].history == "unknown"
    assert exact_results[0].fence == "retained"
    assert exact_results[0].reason == "endpoint_history_unresolved"
    assert observation_tickets[0] is not None
    assert observation_tickets[0] in freezes
    assert cleanup_calls == []
    assert runtime.stopped_sessions == []
    if append_fails:
        assert len(emergency_errors) == 1
    else:
        assert emergency_errors == []
    assert driver.emergency_count == 1


def test_exact_normal_drop_never_refreshes_its_emergency_baseline(tmp_path: Path) -> None:
    """A later mock emergency proves zero actuation and releases the exact fence."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    driver.emergency_stop(reason="test emergency after session baseline")

    result = _exact_normal_drop(context, session)

    assert result.outcome == "cancelled"
    assert result.reason == "emergency_since_session_baseline"
    assert result.request_dispatch == "invoked_no_state_transition"
    assert result.fence == "released"
    assert driver.drop_transition_count == 0
    assert driver.emergency_count == 1


def test_exact_normal_drop_retains_unknown_after_prior_unaccounted_transition(
    tmp_path: Path,
) -> None:
    """A baseline transition mismatch retains the no-repeat fence without emergency."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    driver.drop_beans()

    result = _exact_normal_drop(context, session)
    repeated = _exact_normal_drop(context, session)

    assert result.outcome == "unknown"
    assert result.reason == "prior_drop_transition_unaccounted"
    assert result.fence == "retained"
    assert result.prior_transition == "unaccounted"
    assert repeated.outcome == "ambiguous"
    assert repeated.reason == "normal_drop_unresolved"
    assert repeated.request_dispatch == "not_invoked"
    assert repeated.history == "unknown"
    assert driver.drop_transition_count == 1
    assert driver.emergency_count == 0


def test_exact_normal_drop_refuses_verified_ordinary_drop_without_canonical_rows(
    tmp_path: Path,
) -> None:
    """Recipe eligibility cannot replay a returned ordinary Drop."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    reserved = context.session_store.reserve_driver_drop(session)
    assert reserved.reservation is not None
    context.session_store.admit_ordinary_driver_drop_dispatch(
        session, reservation=reserved.reservation
    )
    context.session_store.record_verified_ordinary_driver_drop(
        session, reservation=reserved.reservation
    )
    context.session_store.clear_driver_command_reservation(session, reserved.reservation)

    result = _exact_normal_drop(context, session)

    assert result.outcome == "refused"
    assert result.reason == "prior_drop_transition_unaccounted"
    assert result.request_dispatch == "not_invoked"
    assert driver.drop_transition_count == 0


def test_registered_exact_drop_refusal_reports_unaccounted_prior_transition(
    tmp_path: Path,
) -> None:
    """The public exact-Drop reply preserves its closed prior-transition fact."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    reserved = context.session_store.reserve_driver_drop(session)
    assert reserved.reservation is not None
    context.session_store.admit_ordinary_driver_drop_dispatch(
        session, reservation=reserved.reservation
    )
    context.session_store.record_verified_ordinary_driver_drop(
        session, reservation=reserved.reservation
    )
    context.session_store.clear_driver_command_reservation(session, reserved.reservation)
    identity = context.session_store.normal_drop_identity(session)

    result = _call_tool(
        server,
        "drop_beans_exact_session",
        ctx,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )

    assert result.outcome == "refused"
    assert result.reason == "prior_drop_transition_unaccounted"
    assert result.prior_transition == "unaccounted"
    assert result.this_request == "no_reservation"
    assert result.request_dispatch == "not_invoked"
    assert result.retry == "forbidden"


def test_exact_normal_drop_stale_cancellation_does_not_claim_a_released_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale cancellation settlement reports an unestablished fence."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    driver.emergency_stop(reason="test stale cancellation")

    def stale_settlement(*_args: object, **_kwargs: object) -> NormalDropSettlement:
        return NormalDropSettlement("stale")

    monkeypatch.setattr(context.session_store, "settle_normal_drop_cancelled", stale_settlement)
    result = _exact_normal_drop(context, session)

    assert result.outcome == "unknown"
    assert result.request_dispatch == "invoked_no_state_transition"
    assert result.reason == "settlement_stale"
    assert result.fence == "not_established"
    assert result.prior_transition == "unknown"
    assert driver.drop_transition_count == 0


def test_exact_normal_drop_refuses_a_dispatch_admission_without_a_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed dispatch outcome cannot reach the mock driver without ownership."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = cast(MockRoasterDriver, context.roaster_driver)

    def dispatch_without_reservation(_identity: NormalDropIdentity) -> NormalDropAdmission:
        return NormalDropAdmission("dispatch")

    monkeypatch.setattr(
        context.session_store,
        "admit_normal_drop",
        dispatch_without_reservation,
    )

    result = _exact_normal_drop(context, session)

    assert result.outcome == "refused_state"
    assert result.reason == "dispatch_reservation_unavailable"
    assert result.request_dispatch == "not_invoked"
    assert result.this_request == "no_reservation"
    assert driver.drop_transition_count == 0


@pytest.mark.parametrize(
    ("prior_state",),
    (
        ("emergency",),
        ("transition",),
    ),
)
def test_exact_normal_drop_stale_settlement_never_claims_a_fence_in_either_prior_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prior_state: str,
) -> None:
    """Stale settlement never projects affirmative prior-transition evidence."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    driver = cast(MockRoasterDriver, context.roaster_driver)
    if prior_state == "emergency":
        driver.emergency_stop(reason="stale emergency settlement")

        def stale_cancelled(*_args: object, **_kwargs: object) -> NormalDropSettlement:
            return NormalDropSettlement("stale")

        monkeypatch.setattr(context.session_store, "settle_normal_drop_cancelled", stale_cancelled)
    else:
        driver.drop_beans()

        def stale_retention(*_args: object, **_kwargs: object) -> NormalDropSettlement:
            return NormalDropSettlement("stale")

        monkeypatch.setattr(context.session_store, "retain_normal_drop_unknown", stale_retention)

    identity = context.session_store.normal_drop_identity(session)
    result = _call_tool(
        server,
        "drop_beans_exact_session",
        ctx,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )

    assert (
        result.session_id,
        result.clock_epoch_id,
        result.ownership_sequence,
        result.timing_evidence_sequence,
    ) == (
        identity.session_id,
        identity.clock_epoch_id,
        identity.ownership_sequence,
        identity.timing_evidence_sequence,
    )
    assert result.outcome == "unknown"
    assert result.request_dispatch == "invoked_no_state_transition"
    assert result.reason == "settlement_stale"
    assert result.this_request == "reservation_owned"
    assert result.history == "unknown"
    assert result.fence == "not_established"
    assert result.prior_transition == "unknown"
    assert result.retry == "forbidden"
    assert result.physical_effect == "not_established"
    assert driver.drop_transition_count == (0 if prior_state == "emergency" else 1)
    assert driver.emergency_count == (1 if prior_state == "emergency" else 0)


def test_exact_normal_drop_retains_unknown_when_the_mock_driver_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A driver exception has no emergency or post-drop runtime side effect."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    runtime = context.first_crack_runtime
    cleanup_calls: list[None] = []
    assert type(driver) is MockRoasterDriver
    assert isinstance(runtime, FakeFirstCrackRuntime)

    def fail_drop(*, exact_drop: object = None) -> RoasterState:
        del exact_drop
        raise RuntimeError("synthetic mock driver failure")

    def record_cleanup(*_args: object, **_kwargs: object) -> None:
        cleanup_calls.append(None)

    monkeypatch.setattr(driver, "drop_beans", fail_drop)
    monkeypatch.setattr(mcp_server, "_stop_runtimes_after_drop", record_cleanup)
    result = _exact_normal_drop(context, session)

    assert result.outcome == "unknown"
    assert result.reason == "driver_result_unavailable"
    assert result.request_dispatch == "unknown"
    assert result.fence == "retained"
    assert driver.drop_transition_count == 0
    assert driver.emergency_count == 0
    assert cleanup_calls == []
    assert runtime.stopped_sessions == []


def test_exact_normal_drop_reports_an_unavailable_retain_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed uncertainty retain does not masquerade as a stale settlement."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = cast(MockRoasterDriver, context.roaster_driver)

    def fail_drop(*, exact_drop: object = None) -> RoasterState:
        del exact_drop
        raise RuntimeError("synthetic mock driver failure")

    def fail_retain(*_args: object, **_kwargs: object) -> NormalDropSettlement:
        raise SessionLifecycleError("synthetic retain failure")

    monkeypatch.setattr(driver, "drop_beans", fail_drop)
    monkeypatch.setattr(context.session_store, "retain_normal_drop_unknown", fail_retain)

    result = _exact_normal_drop(context, session)

    assert result.outcome == "unknown"
    assert result.reason == "retain_unavailable"
    assert result.request_dispatch == "unknown"
    assert result.fence == "not_established"


@pytest.mark.parametrize(
    "completion_settlement",
    (
        pytest.param(None, id="completion-settlement-none"),
        pytest.param(
            NormalDropSettlement("success"),
            id="completion-settlement-success-without-event-or-snapshot",
        ),
    ),
)
def test_exact_normal_drop_retains_and_freezes_after_malformed_success_settlement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    completion_settlement: NormalDropSettlement | None,
) -> None:
    """A transition with no usable settlement remains unknown and freezes its ticket."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    runtime = context.first_crack_runtime
    assert isinstance(runtime, FakeFirstCrackRuntime)
    freezes: list[str] = []
    retain_calls = 0
    original_retain = context.session_store.retain_normal_drop_unknown

    def malformed_settlement(*_args: object, **_kwargs: object) -> NormalDropSettlement | None:
        return completion_settlement

    def count_retain(current: RoastSession, *, reservation: object) -> NormalDropSettlement:
        nonlocal retain_calls
        retain_calls += 1
        return original_retain(current, reservation=reservation)

    def record_freeze(*_args: object, reason: str, **_kwargs: object) -> None:
        freezes.append(reason)

    monkeypatch.setattr(context.session_store, "complete_normal_drop_success", malformed_settlement)
    monkeypatch.setattr(context.session_store, "retain_normal_drop_unknown", count_retain)
    monkeypatch.setattr(runtime, "freeze_observation_boundary", record_freeze)

    result = _exact_normal_drop(context, session)
    repeated = _exact_normal_drop(context, session)

    assert result.outcome == "unknown"
    assert result.history == "unknown"
    assert result.fence == "retained"
    assert freezes == ["exact_drop_settlement_unresolved"]
    assert retain_calls == 1
    assert not context.session_store.has_pending_normal_drop_persistence(session)
    assert repeated.outcome == "ambiguous"
    driver = cast(MockRoasterDriver, context.roaster_driver)
    assert driver.drop_transition_count == 1


@pytest.mark.parametrize(
    (
        "settlement_failure",
        "retention_available",
        "expected_fence",
        "expected_reason",
        "pending_after",
    ),
    (
        ("malformed", True, "retained", "emergency_since_session_baseline", False),
        ("malformed", False, "not_established", "retain_unavailable", True),
        ("raises", True, "retained", "emergency_since_session_baseline", False),
        ("raises", False, "not_established", "retain_unavailable", True),
    ),
)
def test_exact_normal_drop_rejects_unusable_cancelled_settlement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settlement_failure: str,
    retention_available: bool,
    expected_fence: str,
    expected_reason: str,
    pending_after: bool,
) -> None:
    """An unusable cancellation reply retains once without erasing emergency evidence."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = cast(MockRoasterDriver, context.roaster_driver)
    retain_calls = 0
    original_retain = context.session_store.retain_normal_drop_unknown

    def unusable_cancelled(*_args: object, **_kwargs: object) -> NormalDropSettlement:
        if settlement_failure == "raises":
            raise SessionLifecycleError("synthetic cancelled settlement failure")
        return NormalDropSettlement("success")

    def retain_or_fail(
        current: RoastSession, *, reservation: object
    ) -> NormalDropSettlement | None:
        nonlocal retain_calls
        retain_calls += 1
        if not retention_available:
            return None
        return original_retain(current, reservation=reservation)

    driver.emergency_stop(reason="force exact cancellation")
    monkeypatch.setattr(context.session_store, "settle_normal_drop_cancelled", unusable_cancelled)
    monkeypatch.setattr(context.session_store, "retain_normal_drop_unknown", retain_or_fail)

    result = _exact_normal_drop(context, session)

    assert result.outcome == "unknown"
    assert result.reason == expected_reason
    assert result.request_dispatch == "invoked_no_state_transition"
    assert result.history == "unknown"
    assert result.fence == expected_fence
    assert result.prior_transition == "not_established"
    assert retain_calls == 1
    assert driver.drop_transition_count == 0
    assert context.session_store.has_pending_normal_drop_persistence(session) is pending_after


def test_exact_normal_drop_releases_the_pending_writer_before_reraising_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted returned mock dispatch settles ownership before propagating."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    assert type(driver) is MockRoasterDriver
    original_drop = driver.drop_beans

    def interrupted_drop(*, exact_drop: object = None) -> RoasterState:
        original_drop(exact_drop=cast(ExactDropArbitration | None, exact_drop))
        raise KeyboardInterrupt()

    monkeypatch.setattr(driver, "drop_beans", interrupted_drop)

    identity = context.session_store.normal_drop_identity(session)
    with pytest.raises(KeyboardInterrupt):
        _call_tool(
            server,
            "drop_beans_exact_session",
            ctx,
            session_id=identity.session_id,
            clock_epoch_id=identity.clock_epoch_id,
            ownership_sequence=identity.ownership_sequence,
            timing_evidence_sequence=identity.timing_evidence_sequence,
        )

    assert driver.drop_transition_count == 1
    assert not context.session_store.has_pending_normal_drop_persistence(session)
    unresolved = _call_tool(
        server,
        "drop_beans_exact_session",
        ctx,
        session_id=identity.session_id,
        clock_epoch_id=identity.clock_epoch_id,
        ownership_sequence=identity.ownership_sequence,
        timing_evidence_sequence=identity.timing_evidence_sequence,
    )
    assert (
        unresolved.session_id,
        unresolved.clock_epoch_id,
        unresolved.ownership_sequence,
        unresolved.timing_evidence_sequence,
    ) == (
        identity.session_id,
        identity.clock_epoch_id,
        identity.ownership_sequence,
        identity.timing_evidence_sequence,
    )
    assert unresolved.outcome == "ambiguous"
    assert unresolved.reason == "normal_drop_unresolved"
    assert unresolved.request_dispatch == "not_invoked"
    assert unresolved.this_request == "no_reservation"
    assert unresolved.history == "unknown"
    assert unresolved.fence == "retained"
    assert unresolved.prior_transition == "unknown"
    assert unresolved.retry == "forbidden"
    assert unresolved.physical_effect == "not_established"
    assert driver.emergency_count == 0


def test_exact_normal_drop_retains_before_reraising_arbitration_construction_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted arbitration construction releases its writer for an explicit fault."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    retain_calls = 0
    original_retain = context.session_store.retain_normal_drop_unknown

    def interrupt_arbitration(**_kwargs: object) -> None:
        raise KeyboardInterrupt()

    def count_retain(current: RoastSession, *, reservation: object) -> NormalDropSettlement:
        nonlocal retain_calls
        retain_calls += 1
        return original_retain(current, reservation=reservation)

    monkeypatch.setattr(mcp_server, "ExactDropArbitration", interrupt_arbitration)
    monkeypatch.setattr(context.session_store, "retain_normal_drop_unknown", count_retain)

    with pytest.raises(KeyboardInterrupt):
        _exact_normal_drop(context, session)

    assert retain_calls == 1
    assert not context.session_store.has_pending_normal_drop_persistence(session)
    emergency = _call_tool(server, "emergency_stop", ctx, reason="after-arbitration-interrupt")
    assert emergency.event.kind == "fault"
    snapshot = context.session_store.get_session_snapshot()
    event_kinds = [event.kind for event in snapshot.event_timeline]
    assert event_kinds.count("fault") == 1


def test_exact_normal_drop_outer_ownership_boundary_settles_after_admission_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leaving admission after ownership cannot strand the next explicit emergency."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    driver = cast(MockRoasterDriver, context.roaster_driver)
    original_barrier = context.lifecycle_barrier
    original_retain = context.session_store.retain_normal_drop_unknown
    retain_calls = 0

    class InterruptAfterAdmissionBarrier:
        """Raise only after the real admission barrier has released."""

        def __enter__(self) -> InterruptAfterAdmissionBarrier:
            original_barrier.__enter__()
            return self

        def __exit__(
            self,
            exc_type: type[BaseException] | None,
            exc_value: BaseException | None,
            traceback: TracebackType | None,
        ) -> bool:
            original_barrier.__exit__(exc_type, exc_value, traceback)
            raise KeyboardInterrupt()

    def count_retain(current: RoastSession, *, reservation: object) -> NormalDropSettlement:
        nonlocal retain_calls
        retain_calls += 1
        return original_retain(current, reservation=reservation)

    object.__setattr__(context, "lifecycle_barrier", InterruptAfterAdmissionBarrier())
    monkeypatch.setattr(context.session_store, "retain_normal_drop_unknown", count_retain)

    with pytest.raises(KeyboardInterrupt):
        _exact_normal_drop(context, session)

    object.__setattr__(context, "lifecycle_barrier", original_barrier)
    assert retain_calls == 1
    assert driver.drop_transition_count == 0
    assert not context.session_store.has_pending_normal_drop_persistence(session)
    assert _exact_normal_drop(context, session).outcome == "ambiguous"
    assert driver.drop_transition_count == 0
    emergency = _call_tool(server, "emergency_stop", ctx, reason="after-admission-interrupt")
    assert emergency.event.kind == "fault"


def test_exact_normal_drop_does_not_repeat_an_interrupted_retention_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The outer boundary never retries a retention whose first attempt interrupted."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = cast(MockRoasterDriver, context.roaster_driver)
    retain_calls = 0

    def fail_drop(*, exact_drop: object = None) -> RoasterState:
        del exact_drop
        raise RuntimeError("synthetic driver failure")

    def interrupt_retain(*_args: object, **_kwargs: object) -> NormalDropSettlement:
        nonlocal retain_calls
        retain_calls += 1
        raise KeyboardInterrupt()

    monkeypatch.setattr(driver, "drop_beans", fail_drop)
    monkeypatch.setattr(context.session_store, "retain_normal_drop_unknown", interrupt_retain)

    with pytest.raises(KeyboardInterrupt):
        _exact_normal_drop(context, session)

    assert retain_calls == 1


@pytest.mark.parametrize(
    ("interruption_point", "expected_transitions"),
    (("proof", 0), ("projection", 1)),
)
def test_exact_normal_drop_retains_once_before_reraising_unsettled_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interruption_point: str,
    expected_transitions: int,
) -> None:
    """Proof construction and projection validation release an interrupted writer."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    driver = cast(MockRoasterDriver, context.roaster_driver)
    retain_calls = 0
    original_retain = context.session_store.retain_normal_drop_unknown

    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt()

    def count_retain(current: RoastSession, *, reservation: object) -> NormalDropSettlement:
        nonlocal retain_calls
        retain_calls += 1
        return original_retain(current, reservation=reservation)

    if interruption_point == "proof":
        driver.emergency_stop(reason="force exact cancellation")
        monkeypatch.setattr(mcp_server, "NormalDropNonDispatchProof", interrupt)
    else:
        monkeypatch.setattr(mcp_server, "_is_valid_mock_drop_projection", interrupt)
    monkeypatch.setattr(context.session_store, "retain_normal_drop_unknown", count_retain)

    with pytest.raises(KeyboardInterrupt):
        _exact_normal_drop(context, session)

    assert retain_calls == 1
    assert not context.session_store.has_pending_normal_drop_persistence(session)
    assert driver.drop_transition_count == expected_transitions
    assert _exact_normal_drop(context, session).outcome == "ambiguous"
    assert driver.drop_transition_count == expected_transitions
    assert not [
        event
        for event in context.session_store.get_session_snapshot().event_timeline
        if event.kind == "fault"
    ]
    emergency = _call_tool(server, "emergency_stop", ctx, reason="after-unsettled-interrupt")
    assert emergency.event.kind == "fault"
    snapshot = context.session_store.get_session_snapshot()
    event_kinds = [event.kind for event in snapshot.event_timeline]
    assert event_kinds.count("fault") == 1


def test_exact_normal_drop_validates_projection_before_opening_observation_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An invalid returned projection cannot acquire a recording boundary."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    driver = context.roaster_driver
    runtime = context.first_crack_runtime
    assert type(driver) is MockRoasterDriver
    assert isinstance(runtime, FakeFirstCrackRuntime)
    original_drop = driver.drop_beans
    boundaries: list[str] = []

    def invalid_projection(*, exact_drop: object = None) -> RoasterState:
        returned = original_drop(exact_drop=cast(ExactDropArbitration | None, exact_drop))
        return dataclasses.replace(returned, heat_level_percent=1)

    def record_boundary(*_args: object, **_kwargs: object) -> object:
        boundaries.append("opened")
        return object()

    monkeypatch.setattr(driver, "drop_beans", invalid_projection)
    monkeypatch.setattr(runtime, "begin_observation_boundary", record_boundary)

    result = _exact_normal_drop(context, session)

    assert result.outcome == "unknown"
    assert result.reason == "driver_result_invalid"
    assert result.fence == "retained"
    assert boundaries == []


def test_exact_normal_drop_reports_observer_freeze_and_cleanup_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Known endpoint persistence survives independent observer and cleanup failures."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    runtime = context.first_crack_runtime
    assert isinstance(runtime, FakeFirstCrackRuntime)

    def fail_resolution(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("resolution failed")

    def fail_freeze(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("freeze failed")

    def fail_cleanup(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(runtime, "resolve_observation_boundary", fail_resolution)
    monkeypatch.setattr(runtime, "freeze_observation_boundary", fail_freeze)
    monkeypatch.setattr(mcp_server, "_stop_runtimes_after_drop", fail_cleanup)

    result = _exact_normal_drop(context, session)

    assert result.outcome == "success"
    assert result.history == "saved"
    assert result.fence == "released"
    assert result.observer_failure
    assert result.cleanup_failure
    assert result.reason == "observation_freeze_failed"


def test_exact_normal_drop_freezes_committed_observation_before_reraising_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resolution interrupt preserves the saved endpoint and requests one freeze."""
    context, _server, _ctx_value, session = _exact_normal_drop_context(tmp_path)
    runtime = context.first_crack_runtime
    assert isinstance(runtime, FakeFirstCrackRuntime)
    completion_calls = 0
    freezes: list[str] = []
    original_complete = context.session_store.complete_normal_drop_success

    def count_completion(
        current: RoastSession,
        *,
        reservation: object,
        heat_level_percent: int,
        fan_level_percent: int,
        cooling_on: bool,
    ) -> NormalDropSettlement:
        nonlocal completion_calls
        completion_calls += 1
        return original_complete(
            current,
            reservation=reservation,
            heat_level_percent=heat_level_percent,
            fan_level_percent=fan_level_percent,
            cooling_on=cooling_on,
        )

    def interrupt_resolution(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt()

    def record_freeze(*_args: object, reason: str, **_kwargs: object) -> None:
        freezes.append(reason)

    monkeypatch.setattr(context.session_store, "complete_normal_drop_success", count_completion)
    monkeypatch.setattr(runtime, "resolve_observation_boundary", interrupt_resolution)
    monkeypatch.setattr(runtime, "freeze_observation_boundary", record_freeze)

    with pytest.raises(KeyboardInterrupt):
        _exact_normal_drop(context, session)

    snapshot = context.session_store.get_session_snapshot()
    assert snapshot.beans_dropped_at_utc is not None
    assert completion_calls == 1
    assert freezes == ["exact_drop_observation_resolution_interrupted"]
    assert _exact_normal_drop(context, session).outcome == "already_dropped"
    assert completion_calls == 1


def test_manual_authority_composition_refuses_before_driver_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = AppConfig(first_crack=FirstCrackConfig(mode="audio", event_authority="manual"))
    calls: list[str] = []

    def fake_load(**_: object) -> AppConfig:
        return config

    def fake_driver(*_args: object, **_kwargs: object) -> None:
        calls.append("driver")

    monkeypatch.setattr(mcp_server, "load_config", fake_load)
    monkeypatch.setattr(mcp_server, "create_roaster_driver", fake_driver)
    from coffee_roaster_mcp.config import ConfigError

    with pytest.raises(ConfigError, match="requires mock driver"):
        build_server_context(config_path=tmp_path / "not-read.yaml")
    assert not calls


@pytest.mark.parametrize("receipt_report", ["off", "observe/v1"])
def test_build_server_context_passes_receipt_reporting_only_to_ordinary_factory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    receipt_report: str,
) -> None:
    """The normal driver factory receives the configured passive-report setting unchanged."""
    config = AppConfig(
        roaster=RoasterConfig(
            driver=HOTTOP_DRIVER_NAME,
            port="fake",
            temperature_unit="celsius",
            temperature_unit_explicit=receipt_report == "observe/v1",
            hottop_receipt_report=cast(Any, receipt_report),
        )
    )
    received: list[dict[str, object]] = []

    def load(**_kwargs: object) -> AppConfig:
        """Return the already-validated in-memory configuration."""
        return config

    def factory(*_args: object, **kwargs: object) -> MockRoasterDriver:
        """Record ordinary assembly arguments without constructing hardware adapters."""
        received.append(kwargs)
        return MockRoasterDriver()

    monkeypatch.setattr(mcp_server, "load_config", load)
    monkeypatch.setattr(mcp_server, "create_roaster_driver", factory)

    build_server_context(config_path=tmp_path / "not-read.yaml")

    assert received == [
        {
            "port": "fake",
            "baudrate": 115_200,
            "temperature_unit": "celsius",
            "command_interval_seconds": 0.3,
            "hottop_reception": "off",
            "receipt_report": receipt_report,
        }
    ]


def test_build_server_context_refuses_candidate_without_composition_before_driver_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A candidate config cannot reach a driver factory without trusted composition."""
    config = AppConfig(
        roaster=RoasterConfig(
            driver=HOTTOP_DRIVER_NAME,
            port="/dev/not-opened",
            temperature_unit="celsius",
            temperature_unit_explicit=True,
            hottop_reception="candidate/v1",
        )
    )

    def load(**_kwargs: object) -> AppConfig:
        return config

    constructed: list[object] = []

    def factory(*_args: object, **_kwargs: object) -> RoasterDriver:
        constructed.append(object())
        raise AssertionError("candidate reached driver factory")

    monkeypatch.setattr(mcp_server, "load_config", load)
    monkeypatch.setattr(mcp_server, "create_roaster_driver", factory)

    with pytest.raises(ConfigError, match="requires trusted simulation composition"):
        build_server_context(config_path=tmp_path / "not-read.yaml")
    assert constructed == []


@pytest.mark.parametrize("version", [None, True, "1", 0, 2])
def test_manual_authority_composition_refuses_invalid_declaration_before_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: object
) -> None:
    """Malformed manual declarations cannot reach any later composition factory."""
    base = MockRoasterDriver().capabilities
    driver = _ManualAuthorityMockDriver(
        capabilities=dataclasses.replace(base, manual_first_crack_version=version)
    )
    effects: list[str] = []

    def fake_load(**_kwargs: object) -> AppConfig:
        return _manual_authority_config()

    def fake_driver(*_args: object, **_kwargs: object) -> MockRoasterDriver:
        return driver

    monkeypatch.setattr(mcp_server, "load_config", fake_load)
    monkeypatch.setattr(mcp_server, "create_roaster_driver", fake_driver)

    def forbid(factory: str):
        def forbidden(*_args: object, **_kwargs: object) -> None:
            effects.append(factory)
            raise AssertionError(f"manual declaration reached {factory}")

        return forbidden

    monkeypatch.setattr(mcp_server, "_TelemetrySampler", forbid("telemetry_sampler"))
    monkeypatch.setattr(mcp_server, "RoastSessionStore", forbid("session_store"))
    monkeypatch.setattr(
        mcp_server,
        "build_first_crack_session_runtime",
        forbid("first_crack_runtime"),
    )
    monkeypatch.setattr(mcp_server, "build_ambient_session_runtime", forbid("ambient_runtime"))
    with pytest.raises(
        ConfigError,
        match="Composed driver does not support configured manual first-crack authority.",
    ):
        build_server_context(config_path=tmp_path / "not-read.yaml")

    assert not effects
    assert driver.connect_calls == 0


@pytest.mark.parametrize("manual_declaration", [None, 1])
def test_manual_authority_composition_refuses_hottop_before_setup_or_transport_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual_declaration: int | None
) -> None:
    """A Hottop declaration cannot grant manual authority or open its transport."""
    transport_opens: list[tuple[object, ...]] = []

    def fail_on_open(*args: object, **_kwargs: object) -> Never:
        transport_opens.append(args)
        raise AssertionError("manual authority attempted to open Hottop transport")

    driver = HottopRoasterDriver(
        port="/dev/fake-manual-authority",
        serial_factory=fail_on_open,
    )
    if manual_declaration is not None:
        original_capabilities = HottopRoasterDriver.capabilities
        assert isinstance(original_capabilities, property)

        def declared_capabilities(instance: HottopRoasterDriver) -> RoasterCapabilities:
            base = original_capabilities.__get__(instance, HottopRoasterDriver)
            return dataclasses.replace(base, manual_first_crack_version=manual_declaration)

        monkeypatch.setattr(HottopRoasterDriver, "capabilities", property(declared_capabilities))
    effects: list[str] = []

    def fake_load(**_kwargs: object) -> AppConfig:
        return _manual_authority_config()

    def fake_driver(*_args: object, **_kwargs: object) -> HottopRoasterDriver:
        return driver

    monkeypatch.setattr(mcp_server, "load_config", fake_load)
    monkeypatch.setattr(mcp_server, "create_roaster_driver", fake_driver)

    def forbid(factory: str):
        def forbidden(*_args: object, **_kwargs: object) -> None:
            effects.append(factory)
            raise AssertionError(f"Hottop manual authority reached {factory}")

        return forbidden

    monkeypatch.setattr(mcp_server, "_TelemetrySampler", forbid("telemetry_sampler"))
    monkeypatch.setattr(mcp_server, "RoastSessionStore", forbid("session_store"))
    monkeypatch.setattr(
        mcp_server,
        "build_first_crack_session_runtime",
        forbid("first_crack_runtime"),
    )
    monkeypatch.setattr(mcp_server, "build_ambient_session_runtime", forbid("ambient_runtime"))
    with pytest.raises(
        ConfigError,
        match="Composed driver does not support configured manual first-crack authority.",
    ):
        build_server_context(config_path=tmp_path / "not-read.yaml")

    assert not effects
    assert not transport_opens


@pytest.mark.parametrize("manual_declaration", [None, 1])
def test_manual_start_refuses_hottop_before_reservation_or_transport_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual_declaration: int | None
) -> None:
    """Registered Start rejects real Hottop adapters before every side effect."""
    transport_opens: list[tuple[object, ...]] = []

    def fail_on_open(*args: object, **_kwargs: object) -> Never:
        transport_opens.append(args)
        raise AssertionError("manual authority attempted to open Hottop transport")

    driver = HottopRoasterDriver(
        port="/dev/fake-manual-authority",
        serial_factory=fail_on_open,
    )
    if manual_declaration is not None:
        original_capabilities = HottopRoasterDriver.capabilities
        assert isinstance(original_capabilities, property)

        def declared_capabilities(instance: HottopRoasterDriver) -> RoasterCapabilities:
            base = original_capabilities.__get__(instance, HottopRoasterDriver)
            return dataclasses.replace(base, manual_first_crack_version=manual_declaration)

        monkeypatch.setattr(HottopRoasterDriver, "capabilities", property(declared_capabilities))
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    object.__setattr__(context, "roaster_driver", driver)
    effects: list[str] = []

    def forbid(effect: str):
        def forbidden(*_args: object, **_kwargs: object) -> None:
            effects.append(effect)
            raise AssertionError(f"Hottop manual authority reached {effect}")

        return forbidden

    monkeypatch.setattr(context.session_store, "reserve_session_start", forbid("reservation"))
    monkeypatch.setattr(driver, "connect", forbid("connect"))
    monkeypatch.setattr(context.first_crack_runtime, "start_for_session", forbid("runtime"))
    monkeypatch.setattr(context.ambient_runtime, "start_for_session", forbid("ambient"))
    monkeypatch.setattr(context.telemetry_sampler, "_start_for_session", forbid("capture"))  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(
        ConfigError,
        match="Composed driver does not support configured manual first-crack authority.",
    ):
        _call_tool(
            create_mcp_server(),
            "start_roast_session",
            _ctx(context),
            first_crack_observer_ack="manual/v1",
        )

    assert not effects
    assert not transport_opens
    assert context.session_store.get_active_session() is None


def test_manual_authority_composition_refuses_spoofed_composed_family_before_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-string composed family cannot invoke equality to gain authority."""
    driver = _ManualAuthorityMockDriver(driver_name=cast(str, _MockFamilyEqualitySpoof()))
    effects: list[str] = []

    def fake_load(**_kwargs: object) -> AppConfig:
        return _manual_authority_config()

    def fake_driver(*_args: object, **_kwargs: object) -> MockRoasterDriver:
        return driver

    monkeypatch.setattr(mcp_server, "load_config", fake_load)
    monkeypatch.setattr(mcp_server, "create_roaster_driver", fake_driver)

    def forbidden(*_args: object, **_kwargs: object) -> None:
        effects.append("later_factory")
        raise AssertionError("spoofed family reached a later composition factory")

    monkeypatch.setattr(mcp_server, "RoastSessionStore", forbidden)
    with pytest.raises(
        ConfigError,
        match="Composed driver does not support configured manual first-crack authority.",
    ):
        build_server_context(config_path=tmp_path / "not-read.yaml")

    assert not effects
    assert driver.connect_calls == 0


@pytest.mark.parametrize(
    "driver",
    [
        _MockNamedImitation(),
        _ManualAuthorityMockDriver(driver_name="different"),
        _ManualAuthorityMockDriver(capabilities=object()),
        _ManualAuthorityMockDriver(fail_name_read=True),
        _ManualAuthorityMockDriver(fail_capabilities_read=True),
    ],
)
def test_manual_authority_validator_refuses_imitation_mismatch_and_unreadable_adapter(
    driver: object,
) -> None:
    """Manual authority does not reveal adapter detail while failing closed."""
    with pytest.raises(
        ConfigError,
        match="Composed driver does not support configured manual first-crack authority.",
    ) as error:
        mcp_server._validate_composed_manual_first_crack_authority(  # pyright: ignore[reportPrivateUsage]
            _manual_authority_config(), cast(Any, driver)
        )

    assert "SENSITIVE" not in str(error.value)


def test_automatic_authority_does_not_read_composed_manual_declaration() -> None:
    """Automatic authority retains no dependency on the manual adapter declaration."""
    driver = _ManualAuthorityMockDriver(fail_name_read=True, fail_capabilities_read=True)

    mcp_server._validate_composed_manual_first_crack_authority(  # pyright: ignore[reportPrivateUsage]
        AppConfig(), driver
    )
    assert driver.capability_reads == 0


@pytest.mark.parametrize(
    ("config", "driver", "expected"),
    [
        (_manual_authority_config(), MockRoasterDriver(), True),
        (
            AppConfig(
                first_crack=FirstCrackConfig(mode="audio", event_authority="automatic"),
                recording=RecordingConfig(enabled=True, autocapture=True),
            ),
            MockRoasterDriver(),
            False,
        ),
        (
            _manual_authority_config(),
            HottopRoasterDriver(port="/dev/fake-capture-bootstrap"),
            False,
        ),
    ],
)
def test_capture_bootstrap_capability_is_closed_to_manual_mock_composition(
    config: AppConfig, driver: object, expected: bool
) -> None:
    """Automatic and Hottop compositions cannot advertise manual mock capture."""
    assert (
        mcp_server._manual_capture_configured(  # pyright: ignore[reportPrivateUsage]
            config, cast(Any, driver)
        )
        is expected
    )


def test_hottop_simulation_keeps_the_manual_writer_and_export_marker_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The protected simulation never acquires M1's mock-only export path."""
    from coffee_roaster_mcp.config import AudioConfig
    from coffee_roaster_mcp.hottop_simulation import SYNTHETIC_HOTTOP_PORT

    class Runtime:
        """Minimal runtime double for server composition inspection."""

        def set_event_domain_mapped(self, *, event_domain_mapped: bool) -> None:
            """Accept the protected synthetic-clock configuration."""
            del event_domain_mapped

        def admit_trusted_manual_driver(self, *, admission: object) -> None:
            """Accept the protected manual simulation admission."""
            del admission

        def set_capture_evidence_publisher(self, publisher: object) -> None:
            """Accept the protected capture-evidence publisher."""
            del publisher

    config = AppConfig(
        roaster=RoasterConfig(
            driver=HOTTOP_DRIVER_NAME,
            port=SYNTHETIC_HOTTOP_PORT,
            temperature_unit="celsius",
            temperature_unit_explicit=True,
            hottop_reception="candidate/v1",
        ),
        first_crack=FirstCrackConfig(
            mode="audio",
            event_authority="manual",
            local_model_dir=tmp_path / "model",
        ),
        audio=AudioConfig(source="wav", wav_path=tmp_path / "capture.wav"),
        recording=RecordingConfig(enabled=True, autocapture=True),
    )

    def load(**_kwargs: object) -> AppConfig:
        """Return the fixed trusted-simulation configuration."""
        return config

    def build_runtime(*_args: object, **_kwargs: object) -> Runtime:
        """Return the minimal runtime needed during context assembly."""
        return Runtime()

    monkeypatch.setattr(mcp_server, "load_config", load)
    monkeypatch.setattr(
        mcp_server,
        "build_first_crack_session_runtime",
        build_runtime,
    )
    composition = HottopSimulationComposition(clock=lambda: 0.0, receipt_age_bound_seconds=1.0)

    context = build_server_context(
        config_path=tmp_path / "not-read.yaml",
        simulation_composition=composition,
    )

    assert context.capture_evidence_configured is True
    assert context.unavailable_export_marker is None
    assert not context.session_store._manual_first_crack_writer_enabled  # pyright: ignore[reportPrivateUsage]


def test_server_context_requires_m1_marker_and_publisher_fields() -> None:
    """The M1 state fields remain required before protected defaulted fields."""
    fields = {field.name: field for field in dataclasses.fields(ServerContext)}

    assert fields["unavailable_export_marker"].default is dataclasses.MISSING
    assert fields["mock_replay_publisher"].default is dataclasses.MISSING


def test_manual_start_refuses_spoofed_capability_family_before_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-string declared family cannot invoke equality during registered Start."""
    context = _cold_finalisation_context(tmp_path)
    capabilities = dataclasses.replace(
        MockRoasterDriver().capabilities,
        driver=cast(str, _MockFamilyEqualitySpoof()),
    )
    driver = _ManualAuthorityMockDriver(capabilities=capabilities)
    object.__setattr__(context, "config", _manual_authority_config())
    object.__setattr__(context, "roaster_driver", driver)
    effects: list[str] = []

    def forbidden_reservation() -> None:
        effects.append("reservation")
        raise AssertionError("spoofed family reserved a session")

    monkeypatch.setattr(context.session_store, "reserve_session_start", forbidden_reservation)
    server = create_mcp_server()
    with pytest.raises(
        ConfigError,
        match="Composed driver does not support configured manual first-crack authority.",
    ):
        _call_tool(
            server,
            "start_roast_session",
            _ctx(context),
            first_crack_observer_ack="manual/v1",
        )

    assert not effects
    assert driver.connect_calls == 0
    assert context.session_store.get_active_session() is None


def test_manual_start_validates_ack_before_adapter_and_adapter_before_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Start preserves acknowledgement ordering and blocks all effects on mismatch."""
    context = _cold_finalisation_context(tmp_path)
    driver = _ManualAuthorityMockDriver(driver_name="different")
    object.__setattr__(context, "config", _manual_authority_config())
    object.__setattr__(context, "roaster_driver", driver)
    effects: list[str] = []

    def forbidden_reservation() -> None:
        effects.append("reservation")
        raise AssertionError("manual adapter mismatch reserved a session")

    monkeypatch.setattr(context.session_store, "reserve_session_start", forbidden_reservation)
    server = create_mcp_server()
    with pytest.raises(ValueError, match="observer protocol does not match"):
        _call_tool(server, "start_roast_session", _ctx(context))
    assert driver.capability_reads == 0

    with pytest.raises(
        ConfigError,
        match="Composed driver does not support configured manual first-crack authority.",
    ):
        _call_tool(
            server,
            "start_roast_session",
            _ctx(context),
            first_crack_observer_ack="manual/v1",
        )
    assert not effects
    assert driver.connect_calls == 0
    assert context.session_store.get_active_session() is None


def test_lifespan_shutdown_finalises_synthetic_recording_with_loader_hung(tmp_path: Path) -> None:
    asyncio.run(_manual_shutdown_recording(tmp_path))


async def _manual_shutdown_recording(tmp_path: Path) -> None:
    import wave

    root = Path(__file__).resolve().parents[1]
    config = tmp_path / "config.yaml"
    config.write_text(
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {tmp_path / 'logs'}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "loader",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert not started.isError

        async def wait_for_loader() -> None:
            while True:
                state = await client.call_tool("get_roast_state", {})
                assert state.structuredContent is not None
                if (tmp_path / "loader-entered").exists():
                    return
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_for_loader(), 5)
        assert not (tmp_path / "release").exists()
    # EOF/lifespan cleanup must close capture without waiting for the model.
    assert (tmp_path / "capture-stopped").exists()
    wavs = list((tmp_path / "recordings").rglob("*.wav"))
    assert len(wavs) == 1
    with wave.open(str(wavs[0]), "rb") as stream:
        assert stream.getnframes() == 320
    assert list((tmp_path / "recordings").rglob("roast.recording.json"))


def test_export_uses_one_atomic_runtime_observation_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coffee_roaster_mcp.first_crack_observation import ObservationSnapshot, absent
    from coffee_roaster_mcp.first_crack_observer import configured_identity, observation_settings

    context = _cold_finalisation_context(tmp_path)
    server = create_mcp_server()
    ctx = _ctx(context)
    started = _call_tool(server, "start_roast_session", ctx)
    session_id = started.session.session_id
    config = AppConfig()

    def observation(repo_id: str) -> ObservationSnapshot:
        return ObservationSnapshot(
            observer_state="observing",
            identity=configured_identity(FirstCrackConfig(repo_id=repo_id)),
            settings=observation_settings(config),
            first_confirmation=absent("no_confirmation"),
            frozen_summary=absent(),
            durability="pending",
            worker_reaped=False,
        )

    calls: list[int] = []

    def snapshot(requested_id: str) -> ObservationSnapshot:
        assert requested_id == session_id
        calls.append(1)
        return observation("first" if len(calls) == 1 else "other")

    monkeypatch.setattr(context.first_crack_runtime, "observation_for_session", snapshot)
    result = _call_tool(server, "export_roast_log", ctx, session_id=session_id)
    assert len(calls) == 1
    payload = json.loads(Path(result.summary_path).read_text(encoding="utf-8"))
    assert payload["first_crack_observation"]["identity"]["repo_id"] == "first"
    context.telemetry_sampler.stop_for_session(session_id, reason="test_cleanup")


@pytest.mark.parametrize("explicit_session_id", [False, True])
def test_manual_mock_active_roast_export_is_unready_without_artifact_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit_session_id: bool
) -> None:
    """The registered manual/mock route refuses active exports before observation or writing."""
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    runtime = FakeFirstCrackRuntime()
    _set_first_crack_runtime(context, runtime)
    server = create_mcp_server()
    ctx = _ctx(context)
    started = _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")
    session_id = started.session.session_id
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None and session.log_writer is not None
    log_dir = session.log_writer.log_dir
    jsonl_path = log_dir / "roast.jsonl"
    jsonl_before = jsonl_path.read_bytes()
    controls_before = (session.heat_level_percent, session.fan_level_percent, session.cooling_on)
    events_before = tuple(session.event_timeline)

    def forbidden_observation(_: str) -> None:
        raise AssertionError("active manual/mock refusal must not read the observation")

    def forbidden_export(*_args: object, **_kwargs: object) -> Never:
        raise AssertionError("active manual/mock refusal must not build export artefacts")

    monkeypatch.setattr(runtime, "observation_for_session", forbidden_observation)
    monkeypatch.setattr(mcp_server, "export_roast_snapshot", forbidden_export)

    exported = _call_tool(
        server, "export_roast_log", ctx, session_id=session_id if explicit_session_id else None
    )

    assert exported.session_id == session_id
    assert exported.log_dir == str(log_dir)
    assert exported.jsonl_path == str(jsonl_path)
    assert exported.csv_path == str(log_dir / "roast.csv")
    assert exported.summary_path == str(log_dir / "summary.json")
    assert exported.ready is False
    assert exported.note == "Roast log export is unavailable while this roast session is active."
    assert jsonl_path.read_bytes() == jsonl_before
    assert not (log_dir / "roast.csv").exists()
    assert not (log_dir / "summary.json").exists()
    assert context.telemetry_sampler.active_session_id == session_id
    assert runtime.started_sessions == [session_id]
    assert runtime.stopped_sessions == []
    assert (
        session.heat_level_percent,
        session.fan_level_percent,
        session.cooling_on,
    ) == controls_before
    assert tuple(session.event_timeline) == events_before
    context.telemetry_sampler.stop_for_session(session_id, reason="test_cleanup")


def test_configured_manual_mock_unready_export_uses_the_absent_marker(tmp_path: Path) -> None:
    """An active configured composition exposes only the inert refusal namespace."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    assert context.unavailable_export_marker is not None

    exported = _call_tool(server, "export_roast_log", ctx, session_id=session.id)

    marker = context.unavailable_export_marker
    assert exported.ready is False
    assert exported.note == "Roast log export is unavailable while this roast session is active."
    assert exported.log_dir == str(marker)
    assert exported.jsonl_path == str(marker / "roast.jsonl")
    assert exported.csv_path == str(marker / "roast.csv")
    assert exported.summary_path == str(marker / "summary.json")
    assert not marker.exists()
    context.telemetry_sampler.stop_for_session(session.id, reason="test_cleanup")


def test_configured_manual_mock_export_refuses_if_marker_is_occupied(tmp_path: Path) -> None:
    """An occupied marker never leaks an alternate usable export path."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / ".roastpilot-export-unavailable").write_text("occupied", encoding="utf-8")
    config_path = tmp_path / "coffee-roaster-mcp.yaml"
    config_path.write_text(
        "\n".join(
            [
                "logging:",
                f"  log_dir: {log_dir}",
                "first_crack:",
                "  mode: audio",
                "  event_authority: manual",
                "  allow_manual_override: true",
                "recording:",
                "  enabled: true",
                "  autocapture: true",
            ]
        ),
        encoding="utf-8",
    )
    context = build_server_context(config_path=config_path)
    assert context.unavailable_export_marker is None
    _set_first_crack_runtime(context, FakeFirstCrackRuntime())
    server = create_mcp_server()
    ctx = _ctx(context)
    started = _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")

    with pytest.raises(ValueError, match="^Roast export is unavailable\\.$"):
        _call_tool(server, "export_roast_log", ctx, session_id=started.session.session_id)
    context.telemetry_sampler.stop_for_session(started.session.session_id, reason="test_cleanup")


def test_configured_manual_mock_complete_export_seals_and_reuses_replay_bundle(
    tmp_path: Path,
) -> None:
    """A healthy configured manual/mock generation exposes one verified replay bundle."""
    _context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    _call_tool(server, "drop_beans", ctx)
    _call_tool(server, "stop_cooling", ctx)
    raw_path = session.log_writer.log_dir / "roast.jsonl" if session.log_writer else None
    assert raw_path is not None
    raw_before = raw_path.read_bytes()

    first = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    second = _call_tool(server, "export_roast_log", ctx, session_id=session.id)

    assert first.ready is True and second.ready is True
    assert first.log_dir == second.log_dir
    assert Path(first.jsonl_path).read_bytes() == raw_before
    assert Path(first.log_dir).name == "replay-v1"
    assert raw_path.read_bytes() == raw_before


def test_registered_manual_mock_relative_log_root_export_paths_are_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client outside the producer cwd opens each sealed relative-root path."""
    asyncio.run(
        _registered_manual_mock_export_path_projection(tmp_path, monkeypatch, relative=True)
    )


def test_registered_manual_mock_absolute_log_root_export_paths_remain_compatible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The established absolute-root replay projection remains directly usable."""
    asyncio.run(
        _registered_manual_mock_export_path_projection(tmp_path, monkeypatch, relative=False)
    )


async def _registered_manual_mock_export_path_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, relative: bool
) -> None:
    """Complete one registered mock roast across separate producer and client roots."""
    root = Path(__file__).resolve().parents[1]
    producer_root = tmp_path / "producer"
    client_root = tmp_path / "client"
    producer_root.mkdir()
    client_root.mkdir()
    configured_log_root = "logs" if relative else str(producer_root / "logs")
    config = tmp_path / "path-projection.yaml"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {producer_root / 'recordings'}\n"
        f"logging:\n  log_dir: {configured_log_root}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(client_root)
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(producer_root),
            "none",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=producer_root,
    )

    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)
        started = await asyncio.wait_for(
            client.call_tool("start_roast_session", {"first_crack_observer_ack": "manual/v1"}), 5
        )
        assert started.structuredContent is not None
        session_id = started.structuredContent["session"]["session_id"]
        for name in ("mark_beans_added", "drop_beans", "stop_cooling"):
            result = await asyncio.wait_for(client.call_tool(name, {}), 5)
            assert not result.isError, result
        exported = await asyncio.wait_for(
            client.call_tool("export_roast_log", {"session_id": session_id}), 5
        )
        assert exported.structuredContent is not None
        payload = exported.structuredContent

    assert payload["ready"] is True
    exported_paths = (
        Path(payload["log_dir"]),
        Path(payload["jsonl_path"]),
        Path(payload["csv_path"]),
        Path(payload["summary_path"]),
    )
    assert all(path.is_absolute() for path in exported_paths)
    assert exported_paths[0] == producer_root / "logs" / "roasts" / session_id / "replay-v1"
    assert exported_paths[0].is_dir()
    assert all(path.is_file() for path in exported_paths[1:])


def test_manual_mock_export_reuses_a_rename_that_settles_after_the_caller_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late reply with a successful owned rename is reconciled, not republished."""
    _context, server, ctx, session = _exact_normal_drop_context(tmp_path)
    _call_tool(server, "drop_beans", ctx)
    _call_tool(server, "stop_cooling", ctx)
    original_clock = mcp_server.time.monotonic
    original_seal = mcp_server.seal_mock_replay_bundle
    rename_settled_late = False

    def clock() -> float:
        return original_clock() + (2.0 if rename_settled_late else 0.0)

    def seal_after_cutoff(*args: Any, **kwargs: Any) -> mcp_server.SealedMockReplayExport:
        nonlocal rename_settled_late
        sealed = original_seal(*args, **kwargs)
        rename_settled_late = True
        return sealed

    monkeypatch.setattr(mcp_server.time, "monotonic", clock)
    monkeypatch.setattr(mcp_server, "seal_mock_replay_bundle", seal_after_cutoff)

    expired = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    reused = _call_tool(server, "export_roast_log", ctx, session_id=session.id)

    assert expired.ready is False
    assert reused.ready is True
    assert Path(reused.log_dir).is_dir()
    assert list(session.log_writer.log_dir.glob(".replay-v1-stage-*")) == []  # type: ignore[union-attr]


def test_configured_manual_mock_live_first_crack_then_fault_stays_unready(tmp_path: Path) -> None:
    """A live manual FC followed by a mock emergency never exposes replay paths."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path)

    _call_tool(server, "emergency_stop", ctx, reason="test fault")
    exported = _call_tool(server, "export_roast_log", ctx, session_id=session.id)

    assert exported.ready is False
    assert exported.log_dir == str(context.unavailable_export_marker)
    assert not Path(exported.log_dir).exists()


def test_configured_manual_mock_fault_only_export_waits_for_closed_recovery_right(
    tmp_path: Path,
) -> None:
    """A clean fault-only generation becomes exportable only after recovery closes."""
    context, server, ctx, session = _exact_normal_drop_context(tmp_path, include_first_crack=False)

    _call_tool(server, "emergency_stop", ctx, reason="fault-only")
    pending = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    assert pending.ready is False

    _call_tool(server, "drop_beans", ctx, expected_session_id=session.id)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session.id)
    still_open = _call_tool(server, "export_roast_log", ctx, session_id=session.id)
    assert still_open.ready is False
    assert still_open.log_dir == str(context.unavailable_export_marker)

    # The old ID retains its guarded recovery authority until a successor
    # actually retires it, so it cannot be sealed before this point.
    _call_tool(server, "start_cooling", ctx, expected_session_id=session.id)
    _call_tool(server, "stop_cooling", ctx, expected_session_id=session.id)
    successor = _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")
    exported = _call_tool(server, "export_roast_log", ctx, session_id=session.id)

    assert successor.session.session_id != session.id
    assert exported.ready is True
    context.telemetry_sampler.stop_for_session(successor.session.session_id, reason="test_cleanup")


def test_manual_mock_export_uses_selected_session_activity(tmp_path: Path) -> None:
    """A retained completed manual/mock session remains exportable beside an active successor."""
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    _set_first_crack_runtime(context, FakeFirstCrackRuntime())
    server = create_mcp_server()
    ctx = _ctx(context)
    first = _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")
    first_id = first.session.session_id
    _call_tool(server, "mark_beans_added", ctx)
    _call_tool(server, "drop_beans", ctx)
    _call_tool(server, "stop_cooling", ctx)
    second = _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")
    second_id = second.session.session_id

    active_export = _call_tool(server, "export_roast_log", ctx, session_id=second_id)
    completed_export = _call_tool(server, "export_roast_log", ctx, session_id=first_id)

    assert active_export.session_id == second_id
    assert active_export.ready is False
    assert (
        active_export.note == "Roast log export is unavailable while this roast session is active."
    )
    assert not Path(active_export.summary_path).exists()
    assert completed_export.session_id == first_id
    assert completed_export.ready is True
    assert Path(completed_export.summary_path).is_file()
    context.telemetry_sampler.stop_for_session(second_id, reason="test_cleanup")


def test_manual_mock_active_export_preserves_incomplete_and_missing_target_precedence(
    tmp_path: Path,
) -> None:
    """The pre-existing incomplete-persistence result stays ahead of the active refusal."""
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    _set_first_crack_runtime(context, FakeFirstCrackRuntime())
    server = create_mcp_server()
    ctx = _ctx(context)
    started = _call_tool(server, "start_roast_session", ctx, first_crack_observer_ack="manual/v1")
    session = context.session_store.get_active_session()
    assert session is not None
    session.mock_log_torn = True

    incomplete = _call_tool(server, "export_roast_log", ctx, session_id=started.session.session_id)

    assert incomplete.ready is False
    assert incomplete.note == "Roast log recording is unavailable: JSONL persistence is incomplete."
    session.log_writer = None
    with pytest.raises(ValueError, match="^Session log target is unavailable\\.$"):
        _call_tool(server, "export_roast_log", ctx, session_id=started.session.session_id)
    session.mock_log_torn = False
    with pytest.raises(ValueError, match="^Session log target is unavailable\\.$"):
        _call_tool(server, "export_roast_log", ctx, session_id=started.session.session_id)
    context.telemetry_sampler.stop_for_session(started.session.session_id, reason="test_cleanup")


def test_export_guard_preserves_nonmatching_scope_and_captured_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a captured active manual/mock roast snapshot takes the new refusal path."""
    automatic_dir = tmp_path / "automatic"
    automatic_dir.mkdir()
    automatic = _cold_finalisation_context(automatic_dir)
    automatic_server = create_mcp_server()
    automatic_ctx = _ctx(automatic)
    automatic_started = _call_tool(automatic_server, "start_roast_session", automatic_ctx)
    automatic_export = _call_tool(
        automatic_server,
        "export_roast_log",
        automatic_ctx,
        session_id=automatic_started.session.session_id,
    )
    assert automatic_export.ready is True
    automatic.telemetry_sampler.stop_for_session(
        automatic_started.session.session_id, reason="test_cleanup"
    )

    cold_dir = tmp_path / "cold"
    cold_dir.mkdir()
    cold = _cold_finalisation_context(cold_dir)
    object.__setattr__(cold, "config", _manual_authority_config())
    _set_first_crack_runtime(cold, FakeFirstCrackRuntime())
    cold_server = create_mcp_server()
    cold_ctx = _ctx(cold)
    cold_started = _call_tool(
        cold_server,
        "start_roast_session",
        cold_ctx,
        purpose="cold_characterisation",
        first_crack_observer_ack="manual/v1",
    )
    cold_export = _call_tool(
        cold_server, "export_roast_log", cold_ctx, session_id=cold_started.session.session_id
    )
    assert cold_export.ready is True
    cold.telemetry_sampler.stop_for_session(cold_started.session.session_id, reason="test_cleanup")

    raced_dir = tmp_path / "raced"
    raced_dir.mkdir()
    raced = _cold_finalisation_context(raced_dir)
    object.__setattr__(raced, "config", _manual_authority_config())
    _set_first_crack_runtime(raced, FakeFirstCrackRuntime())
    raced_server = create_mcp_server()
    raced_ctx = _ctx(raced)
    raced_started = _call_tool(
        raced_server, "start_roast_session", raced_ctx, first_crack_observer_ack="manual/v1"
    )
    observe = raced.session_store.observe_export_readiness
    observations = 0

    def observe_then_stop(*, session_id: str | None = None) -> tuple[RoastSession, bool]:
        nonlocal observations
        observations += 1
        snapshot, incomplete = observe(session_id=session_id)
        raced.session_store.stop_session()
        return snapshot, incomplete

    monkeypatch.setattr(raced.session_store, "observe_export_readiness", observe_then_stop)
    raced_export = _call_tool(
        raced_server, "export_roast_log", raced_ctx, session_id=raced_started.session.session_id
    )

    assert observations == 1
    assert raced_export.ready is False
    assert (
        raced_export.note == "Roast log export is unavailable while this roast session is active."
    )
    assert not Path(raced_export.summary_path).exists()
    raced.telemetry_sampler.stop_for_session(
        raced_started.session.session_id, reason="test_cleanup"
    )


def test_export_rejects_a_fault_pending_between_legacy_snapshot_and_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Export never certifies the stale snapshot from a completed deferred fault."""
    context = _cold_finalisation_context(tmp_path)
    server = create_mcp_server()
    ctx = _ctx(context)
    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    session.timing_evidence_sequence = 1
    admission = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert admission.reservation is not None
    context.session_store.prepare_mock_drop_emergency_stop(
        session,
        reason="causal export fault",
        safety_payload=mcp_server.default_emergency_safety_payload(),
        allow_stopped_latest=True,
    )
    stale_snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    legacy_snapshot_reads = 0

    def legacy_snapshot(
        *, session_id: str | None = None, active_only: bool = False
    ) -> RoastSession:
        nonlocal legacy_snapshot_reads
        legacy_snapshot_reads += 1
        assert session_id == session.id and not active_only
        return stale_snapshot

    monkeypatch.setattr(context.session_store, "get_session_snapshot", legacy_snapshot)
    exported = _call_tool(server, "export_roast_log", ctx, session_id=session.id)

    assert legacy_snapshot_reads == 0
    assert exported.ready is False


@pytest.mark.parametrize(
    ("start_session", "session_id", "message"),
    [
        (False, None, "No roast session exists."),
        (True, "missing-session", "Unknown session_id: missing-session"),
    ],
)
def test_export_translates_absent_or_unknown_session_lifecycle_errors(
    tmp_path: Path,
    start_session: bool,
    session_id: str | None,
    message: str,
) -> None:
    """The MCP export entry retains its public lifecycle-error translation."""
    context = _cold_finalisation_context(tmp_path)
    server = create_mcp_server()
    ctx = _ctx(context)
    if start_session:
        _call_tool(server, "start_roast_session", ctx)

    with pytest.raises(ValueError) as raised:
        _call_tool(server, "export_roast_log", ctx, session_id=session_id)

    assert str(raised.value) == message
    assert isinstance(raised.value.__cause__, SessionLifecycleError)


@pytest.mark.parametrize("authority", ["automatic", "manual"])
def test_guarded_drop_closes_only_manual_observation_after_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    server, ctx, driver, session_id = _faulted_recovery_server(tmp_path, beans_added=True)
    context = ctx.request_context.lifespan_context
    config = context.config
    object.__setattr__(
        context,
        "config",
        dataclasses.replace(
            config, first_crack=dataclasses.replace(config.first_crack, event_authority=authority)
        ),
    )
    resolved: list[tuple[str, float]] = []

    def resolve(
        session: RoastSession, ticket: object | None, *, cutoff_monotonic_seconds: float
    ) -> None:
        # Recovery preserves terminal canonical fields; its accepted event is
        # the diagnostic timing input, after real fake-driver dispatch.
        assert driver.actions[-1] == "drop_beans"
        event = next(event for event in session.event_timeline if event.kind == "beans_dropped")
        assert cutoff_monotonic_seconds == session.monotonic_start + event.monotonic_seconds
        resolved.append((session.id, cutoff_monotonic_seconds))

    monkeypatch.setattr(context.first_crack_runtime, "resolve_observation_boundary", resolve)
    result = _call_tool(server, "drop_beans", ctx, expected_session_id=session_id)
    assert result.event.kind == "beans_dropped"
    if authority == "manual":
        session = context.session_store.get_latest_session()
        assert session is not None
        assert resolved == [(session_id, session.monotonic_start + result.event.monotonic_seconds)]
    else:
        assert resolved == []


def test_manual_shadow_stdio_successor_refuses_unreaped_prior_observer(tmp_path: Path) -> None:
    asyncio.run(_manual_shadow_stdio_successor(tmp_path))


def test_public_refused_successor_projection_and_export_excludes_previous_capture(
    tmp_path: Path,
) -> None:
    asyncio.run(_manual_shadow_stdio_successor(tmp_path, seed_projection=True))


async def _manual_shadow_stdio_successor(tmp_path: Path, *, seed_projection: bool = False) -> None:
    root = Path(__file__).resolve().parents[1]
    if seed_projection:
        (tmp_path / "projection-counters").write_text("synthetic counters", encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "  observation_closing_timeout_seconds: 10\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {tmp_path / 'logs'}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "loader",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)

        async def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            result = await asyncio.wait_for(client.call_tool(name, arguments), 5)
            assert not result.isError, result
            assert result.structuredContent is not None
            return result.structuredContent

        async def until_exists(name: str) -> None:
            while not (tmp_path / name).exists():
                await asyncio.sleep(0)

        ack = {"first_crack_observer_ack": "manual/v1"}
        first = await call("start_roast_session", ack)
        await asyncio.wait_for(until_exists("loader-entered"), 5)
        try:
            await call("mark_beans_added", {})
            await call("drop_beans", {})
            await call("stop_cooling", {})
            completed = await call("get_roast_state", {})
            assert not completed["active"]
            assert not completed["first_crack_observation"]["worker_reaped"]
            admitted_unreaped_export = await call(
                "export_roast_log", {"session_id": first["session"]["session_id"]}
            )
            assert admitted_unreaped_export["ready"] is False
            assert not Path(admitted_unreaped_export["summary_path"]).exists()
            if seed_projection:
                previous_capture = completed["first_crack_status"]
                assert previous_capture["audio_running"]
                assert previous_capture["emitted_window_count"] == 13
                assert previous_capture["dropped_window_count"] == 4
                assert previous_capture["total_overflow_count"] == 9
                assert previous_capture["mic_peak_dbfs"] == -3
            # Canonical completion is essential: otherwise active-session
            # rejection would mask the process-wide observer ownership gate.
            second = await call("start_roast_session", ack)
            assert first["session"]["session_id"] != second["session"]["session_id"]
            refused = await call("get_roast_state", {})
            assert refused["active"]
            assert refused["first_crack_status"]["status"] == "unavailable"
            assert refused["first_crack_status"]["reason"] == "previous_observer_not_reaped"
            observation = refused["first_crack_observation"]
            assert observation["observer_state"] == "not_admitted"
            assert observation["durability"] == "pending"
            assert not observation["worker_reaped"]
            assert observation["first_confirmation"]["value"] is None
            assert observation["frozen_summary"]["value"] is None
            exported_while_active = await call(
                "export_roast_log", {"session_id": second["session"]["session_id"]}
            )
            assert exported_while_active["ready"] is False
            assert (
                exported_while_active["note"]
                == "Roast log export is unavailable while this roast session is active."
            )
            assert not Path(exported_while_active["summary_path"]).exists()
            if seed_projection:
                capture = refused["first_crack_status"]
                assert not capture["audio_running"]
                assert capture["queued_window_count"] == capture["emitted_window_count"] == 0
                assert capture["dropped_window_count"] == capture["total_overflow_count"] == 0
                assert capture["mic_peak_dbfs"] is None and capture["mic_rms_dbfs"] is None
            assert (tmp_path / "capture-starts").read_text().splitlines() == ["start"]
            assert (tmp_path / "loader-starts").read_text().splitlines() == ["load"]
        finally:
            (tmp_path / "release").write_text("release", encoding="utf-8")
        await asyncio.wait_for(until_exists("summary-persisted"), 5)
        after = await call("get_roast_state", {})
        assert after["session_id"] == second["session"]["session_id"]
        assert after["first_crack_at_utc"] is None
        assert after["first_crack_observation"] == observation
        assert (tmp_path / "capture-starts").read_text().splitlines() == ["start"]
        assert (tmp_path / "loader-starts").read_text().splitlines() == ["load"]
        await call("mark_beans_added", {})
        await call("drop_beans", {})
        await call("stop_cooling", {})
        completed_export = await call(
            "export_roast_log", {"session_id": second["session"]["session_id"]}
        )
        summary = json.loads(Path(completed_export["summary_path"]).read_text())
        assert summary["first_crack_observation"] == observation
        assert summary["first_crack_detection"]["window_count"] == 0


def test_retained_roast_observation_survives_successor_state_and_reexport(tmp_path: Path) -> None:
    asyncio.run(_historical_observation_stdio(tmp_path))


@pytest.mark.parametrize("drop_count", [1, 2])
def test_manual_shadow_real_stdio_normal_drop_export_retains_recording_sibling(
    tmp_path: Path, drop_count: int
) -> None:
    """The real synthetic stdio child retains recording and shadow sidecars after normal drop."""
    asyncio.run(_manual_shadow_stdio_normal_drop_export(tmp_path, drop_count=drop_count))


async def _manual_shadow_stdio_normal_drop_export(tmp_path: Path, *, drop_count: int) -> None:
    import wave

    root = Path(__file__).resolve().parents[1]
    config = tmp_path / "normal-recording.yaml"
    config.write_text(
        "roaster:\n  driver: mock\n"
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {tmp_path / 'logs'}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "none",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)

        async def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            result = await asyncio.wait_for(client.call_tool(name, arguments), 5)
            assert not result.isError, result
            assert result.structuredContent is not None
            return result.structuredContent

        started = await call("start_roast_session", {"first_crack_observer_ack": "manual/v1"})
        session_id = started["session"]["session_id"]
        await call("mark_beans_added", {})
        (tmp_path / "charge-ready").write_text("ready", encoding="utf-8")

        async def confirmed() -> dict[str, Any]:
            while True:
                state = await call("get_roast_state", {"session_id": session_id})
                if state["first_crack_observation"]["first_confirmation"]["value"] is not None:
                    return state
                await asyncio.sleep(0)

        before_mark = await asyncio.wait_for(confirmed(), 5)
        marked = await call("mark_first_crack", {})
        canonical = marked["event"]
        after_mark = await call("get_roast_state", {"session_id": session_id})
        assert after_mark["first_crack_at_utc"] == canonical["recorded_at_utc"]
        assert (
            after_mark["first_crack_observation"]["first_confirmation"]
            == before_mark["first_crack_observation"]["first_confirmation"]
        )
        assert not (tmp_path / "capture-stopped").exists()
        for _ in range(drop_count):
            await call("drop_beans", {})
        await call("stop_cooling", {})

        async def reaped() -> dict[str, Any]:
            while True:
                state = await call("get_roast_state", {"session_id": session_id})
                if state["first_crack_observation"]["worker_reaped"]:
                    return state
                await asyncio.sleep(0)

        final = await asyncio.wait_for(reaped(), 5)
        exported = await call("export_roast_log", {"session_id": session_id})
    wavs = list((tmp_path / "recordings").rglob("*.wav"))
    assert len(wavs) == 1 and (tmp_path / "capture-starts").read_text().splitlines() == ["start"]
    with wave.open(str(wavs[0]), "rb") as stream:
        assert stream.getnframes() == 480
    recording = next((tmp_path / "recordings").rglob("roast.recording.json"))
    shadow = Path(final["log_dir"]) / "first_crack_observation.jsonl"
    summary = json.loads(Path(exported["summary_path"]).read_text())
    assert recording.is_file() and shadow.is_file()
    assert session_id in shadow.read_text(encoding="utf-8")
    assert summary["first_crack_observation"] == final["first_crack_observation"]
    assert summary["session_id"] == session_id


async def _historical_observation_stdio(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    config = tmp_path / "history.yaml"
    config.write_text(
        "first_crack:\n  mode: audio\n  event_authority: manual\n"
        "recording:\n  enabled: true\n  autocapture: true\n"
        f"  export_location: {tmp_path / 'recordings'}\n"
        f"logging:\n  log_dir: {tmp_path / 'logs'}\n",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            str(root / "tests/support/observation_mcp_child.py"),
            str(config),
            str(tmp_path),
            "none",
        ],
        env={"PYTHONPATH": str(root / "src")},
        cwd=tmp_path,
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await asyncio.wait_for(client.initialize(), 5)

        async def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            result = await asyncio.wait_for(client.call_tool(name, arguments), 5)
            assert not result.isError, result
            assert result.structuredContent is not None
            return result.structuredContent

        ack = {"first_crack_observer_ack": "manual/v1"}
        first = await call("start_roast_session", ack)
        first_id = first["session"]["session_id"]
        await call("mark_beans_added", {})
        (tmp_path / "charge-ready").write_text("ready", encoding="utf-8")

        async def confirmation() -> None:
            while True:
                state = await call("get_roast_state", {"session_id": first_id})
                if state["first_crack_observation"]["first_confirmation"]["value"] is not None:
                    return
                await asyncio.sleep(0)

        await asyncio.wait_for(confirmation(), 5)
        await call("mark_first_crack", {})
        await call("drop_beans", {})
        await call("stop_cooling", {})

        async def reaped() -> dict[str, Any]:
            while True:
                state = await call("get_roast_state", {"session_id": first_id})
                if state["first_crack_observation"]["worker_reaped"]:
                    return state
                await asyncio.sleep(0)

        before = await asyncio.wait_for(reaped(), 5)
        first_observation = before["first_crack_observation"]
        assert first_observation["durability"] == "persisted"
        assert (
            first_id in first_observation["first_confirmation"]["value"]["first_confirmation_key"]
        )
        exported = await call("export_roast_log", {"session_id": first_id})
        summary_path = Path(exported["summary_path"])
        summary_before = json.loads(summary_path.read_text())
        original_log = (Path(before["log_dir"]) / "roast.jsonl").read_bytes()
        second = await call("start_roast_session", ack)
        second_id = second["session"]["session_id"]
        assert second_id != first_id
        historical = await call("get_roast_state", {"session_id": first_id})
        current = await call("get_roast_state", {"session_id": second_id})
        assert historical["first_crack_observation"] == first_observation
        assert historical["first_crack_at_utc"] == before["first_crack_at_utc"]
        assert current["session_id"] == second_id and current["active"]
        assert current["first_crack_at_utc"] is None
        assert current["first_crack_observation"]["first_confirmation"]["value"] is None
        await call("export_roast_log", {"session_id": first_id})
        assert json.loads(summary_path.read_text()) == summary_before
        assert (Path(before["log_dir"]) / "roast.jsonl").read_bytes() == original_log


def test_manual_paced_wav_context_refuses_before_any_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coffee_roaster_mcp.config import AudioConfig, ConfigError, RecordingConfig

    config = AppConfig(
        first_crack=FirstCrackConfig(mode="audio", event_authority="manual"),
        recording=RecordingConfig(enabled=True, autocapture=True),
        audio=AudioConfig(
            source="wav", replay_mode="detector_paced", wav_path=tmp_path / "never-opened.wav"
        ),
    )
    effects: list[str] = []

    def load(**_kwargs: object) -> AppConfig:
        return config

    def forbidden(*_args: object, **_kwargs: object):
        effects.append("factory")
        raise AssertionError("incompatible recording protocol reached a factory")

    monkeypatch.setattr(mcp_server, "load_config", load)
    monkeypatch.setattr(mcp_server, "create_roaster_driver", forbidden)
    monkeypatch.setattr(mcp_server, "RoastSessionStore", forbidden)
    monkeypatch.setattr(mcp_server, "build_first_crack_session_runtime", forbidden)
    for _ in range(2):
        with pytest.raises(ConfigError, match="recording-capable capture"):
            build_server_context(config_path=tmp_path / "not-read.yaml")
    assert not effects


def test_manual_paced_wav_public_start_revalidates_before_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coffee_roaster_mcp.config import AudioConfig, ConfigError, RecordingConfig

    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(
        context,
        "config",
        AppConfig(
            first_crack=FirstCrackConfig(mode="audio", event_authority="manual"),
            recording=RecordingConfig(enabled=True, autocapture=True),
            audio=AudioConfig(
                source="wav", replay_mode="detector_paced", wav_path=tmp_path / "never-opened.wav"
            ),
        ),
    )
    effects: list[str] = []

    def forbidden():
        effects.append("reservation")
        raise AssertionError("inadmissible manual replay reserved a session")

    monkeypatch.setattr(context.session_store, "reserve_session_start", forbidden)
    with pytest.raises(ConfigError, match="recording-capable capture"):
        _call_tool(
            create_mcp_server(),
            "start_roast_session",
            _ctx(context),
            first_crack_observer_ack="manual/v1",
        )
    assert not effects
    assert context.session_store.get_active_session() is None


def test_stdio_test_bootstrap_refuses_missing_runtime_builder_seam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import runpy

    helper = Path(__file__).parent / "support" / "observation_mcp_child.py"
    bootstrap = runpy.run_path(str(helper))["serve"]
    effects: list[str] = []

    def forbidden(*_args: object, **_kwargs: object):
        effects.append("server composition")
        raise AssertionError("bootstrap drift reached production composition")

    monkeypatch.delattr(mcp_server, "build_first_crack_session_runtime")
    monkeypatch.setattr(mcp_server, "create_mcp_server", forbidden)
    with pytest.raises(AssertionError, match="runtime builder seam is missing"):
        bootstrap(tmp_path / "not-read.yaml", tmp_path, "none")
    assert not effects


@pytest.mark.parametrize("trigger", ["public", "sampler"])
def test_automatic_emergency_dispatch_preserves_stop_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    """Tracked CI counterpart of the previously approved supplemental witness."""
    context = _cold_finalisation_context(tmp_path)
    assert context.config.first_crack.event_authority == "automatic"
    assert context.config.roaster.driver == "mock"
    server = create_mcp_server()
    ctx = _ctx(context)
    start = _call_tool(server, "start_roast_session", ctx)
    session_id = start.session.session_id
    context.telemetry_sampler.stop_for_session(session_id, reason="controlled routing witness")
    trace: list[str] = []
    stops: list[tuple[str, str]] = []
    forbidden_closes: list[str] = []
    driver_stop = context.roaster_driver.emergency_stop
    accepted_event = context.session_store.emergency_stop_snapshot
    runtime_stop = context.first_crack_runtime.stop_for_session

    def driver(*, reason: str):
        result = driver_stop(reason=reason)
        trace.append("driver")
        return result

    def accepted(*args: Any, **kwargs: Any):
        result = accepted_event(*args, **kwargs)
        trace.append("accepted_event")
        return result

    def stop(requested_id: str, *, reason: str):
        trace.append("stop_for_session")
        stops.append((requested_id, reason))
        return runtime_stop(requested_id, reason=reason)

    def close(
        session: RoastSession, *, reason: str, cutoff_monotonic_seconds: float | None = None
    ) -> None:
        trace.append("forbidden_manual_close")
        forbidden_closes.append(session.id)

    monkeypatch.setattr(context.roaster_driver, "emergency_stop", driver)
    monkeypatch.setattr(context.session_store, "emergency_stop_snapshot", accepted)
    monkeypatch.setattr(context.first_crack_runtime, "stop_for_session", stop)
    monkeypatch.setattr(context.first_crack_runtime, "close_observation", close)
    if trigger == "public":
        result = _call_tool(server, "emergency_stop", ctx, reason="synthetic automatic boundary")
        assert result.event.kind == "fault" and result.session_id == session_id
        expected_reason = "emergency stop"
    else:
        session = context.session_store.get_active_session()
        assert session is not None
        _fault_active_session_after_sampler_failure(
            context, session=session, error=RuntimeError("synthetic sampler")
        )
        assert (
            context.session_store.get_session_snapshot(session_id=session_id)
            .event_timeline[-1]
            .kind
            == "fault"
        )
        expected_reason = "autonomous telemetry sampler failure"
    assert not forbidden_closes, "automatic authority entered forbidden manual closure"
    assert stops == [(session_id, expected_reason)]
    assert trace == ["driver", "accepted_event", "stop_for_session"]


@pytest.mark.parametrize("authority", ["automatic", "manual"])
def test_sampler_failed_event_keeps_original_early_return_cleanup_behaviour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(
        context,
        "config",
        dataclasses.replace(
            context.config,
            first_crack=dataclasses.replace(context.config.first_crack, event_authority=authority),
        ),
    )
    session = context.session_store.start_session()
    context.roaster_driver.connect()
    trace: list[str] = []
    driver_stop = context.roaster_driver.emergency_stop

    def driver(*, reason: str):
        result = driver_stop(reason=reason)
        trace.append("driver")
        return result

    def fail_event(*_args: object, **_kwargs: object):
        trace.append("failed_event")
        raise SessionLifecycleError("synthetic stale event")

    def forbidden(*_args: object, **_kwargs: object):
        trace.append("unexpected_cleanup")
        raise AssertionError("failed event path crossed original early return")

    monkeypatch.setattr(context.roaster_driver, "emergency_stop", driver)
    monkeypatch.setattr(context.session_store, "emergency_stop_snapshot", fail_event)
    monkeypatch.setattr(context.first_crack_runtime, "stop_for_session", forbidden)
    monkeypatch.setattr(context.first_crack_runtime, "close_observation", forbidden)
    monkeypatch.setattr(context.ambient_runtime, "stop_for_session", forbidden)
    _fault_active_session_after_sampler_failure(
        context, session=session, error=RuntimeError("synthetic sampler")
    )
    assert trace == ["driver", "failed_event"]
    assert context.session_store.get_session_snapshot(session_id=session.id).active


def test_sampler_fault_commit_releases_lifecycle_barrier_while_drop_append_stalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queued sampler fault does not hold admission while its private row waits."""
    context = _cold_finalisation_context(tmp_path)
    server = create_mcp_server()
    ctx = _ctx(context)
    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    session = context.session_store.get_active_session()
    assert session is not None
    session.timing_evidence_sequence = 1
    append_entered = Event()
    release_append = Event()
    sampler_dispatched = Event()
    subsequent_dispatched = Event()
    original_append = session_module._append_event_log_row  # pyright: ignore[reportPrivateUsage]
    original_emergency = context.roaster_driver.emergency_stop

    def pause_drop_row(current: RoastSession, event: RoastEvent) -> None:
        if event.kind == "beans_dropped":
            append_entered.set()
            assert release_append.wait(timeout=1.0)
        original_append(current, event)

    def observe_dispatch(*, reason: str) -> EmergencyStopResult:
        if reason.startswith("autonomous telemetry sampler failed"):
            sampler_dispatched.set()
        elif reason == "subsequent independent emergency":
            subsequent_dispatched.set()
        return original_emergency(reason=reason)

    monkeypatch.setattr(session_module, "_append_event_log_row", pause_drop_row)
    monkeypatch.setattr(context.roaster_driver, "emergency_stop", observe_dispatch)
    admission = context.session_store.admit_normal_drop(
        context.session_store.normal_drop_identity(session)
    )
    assert admission.reservation is not None
    driver_state = context.roaster_driver.drop_beans()
    drop_results: list[NormalDropSettlement] = []

    def settle_drop() -> None:
        drop_results.append(
            context.session_store.complete_normal_drop_success(
                session,
                reservation=admission.reservation,
                heat_level_percent=driver_state.heat_level_percent,
                fan_level_percent=driver_state.fan_level_percent,
                cooling_on=driver_state.cooling_on,
            )
        )

    sampler_thread = Thread(
        target=_fault_active_session_after_sampler_failure,
        kwargs={
            "server_context": context,
            "session": session,
            "error": RuntimeError("synthetic stalled append"),
        },
    )
    subsequent_errors: list[BaseException] = []
    subsequent_thread = Thread(
        target=_record_tool_error,
        args=(subsequent_errors, server, "emergency_stop", ctx),
        kwargs={
            "reason": "subsequent independent emergency",
            "expected_session_id": session.id,
        },
    )
    drop_thread = Thread(target=settle_drop)
    drop_thread.start()
    assert append_entered.wait(timeout=1.0)
    sampler_thread.start()
    assert sampler_dispatched.wait(timeout=1.0)
    subsequent_thread.start()
    assert subsequent_dispatched.wait(timeout=1.0)
    release_append.set()
    drop_thread.join(timeout=1.0)
    sampler_thread.join(timeout=1.0)
    subsequent_thread.join(timeout=1.0)

    assert not drop_thread.is_alive() and not sampler_thread.is_alive()
    assert not subsequent_thread.is_alive() and subsequent_errors == []
    assert drop_results[0].outcome == "unknown"
    snapshot = context.session_store.get_session_snapshot(session_id=session.id)
    assert [event.kind for event in snapshot.event_timeline][-3:] == [
        "beans_dropped",
        "fault",
        "fault",
    ]
    fault_reasons = [
        event.payload["reason"] for event in snapshot.event_timeline if event.kind == "fault"
    ]
    assert fault_reasons == [
        "autonomous telemetry sampler failed: RuntimeError: synthetic stalled append",
        "subsequent independent emergency",
    ]


@pytest.mark.parametrize("outcome", ["clean", "factory_raise", "close_raise", "still_open"])
def test_future_manual_registered_start_inhibited_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """Exact revoke is prompt during native work and uncertain starts stay owned."""
    entered = Event()
    release = Event()
    opened = Event()
    close_started = Event()
    finish_close = Event()
    calls: list[str] = []
    close_owners: list[tuple[object | None, object | None]] = []
    failures: list[BaseException] = []
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())

    class Transport(_ObservationFakeSerialTransport):
        def close(self) -> None:
            calls.append("close")
            close_owners.append(driver.inspect_inhibited_start())
            close_started.set()
            assert finish_close.wait(3)
            if outcome == "close_raise":
                raise OSError("uncertain close")
            if outcome != "still_open":
                self.is_open = False

        def write(self, data: bytes) -> int:
            calls.append("write")
            raise AssertionError("inhibited transport wrote a frame")

    transport = Transport()

    def factory(_port: str, **_kwargs: Any) -> Transport:
        calls.append("factory")
        assert context.session_store.get_active_session() is None
        assert driver.read_state() == baseline[0]
        assert driver.read_lifecycle_evidence() == baseline[1]
        entered.set()
        assert release.wait(3)
        if outcome == "factory_raise":
            raise OSError("uncertain native entry")
        opened.set()
        return transport

    driver = HottopRoasterDriver(port="fake-only", serial_factory=factory)
    baseline = driver.read_state(), driver.read_lifecycle_evidence()
    object.__setattr__(context, "roaster_driver", driver)

    # Only existing policy predicates are replaced on this deliberately fake context.
    def accept_policy(*_args: object) -> None:
        pass

    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", accept_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", accept_policy
    )
    server = create_mcp_server()

    def start() -> None:
        try:
            _call_tool(
                server, "start_roast_session", _ctx(context), first_crack_observer_ack="manual/v1"
            )
        except BaseException as exc:
            failures.append(exc)

    worker = Thread(target=start)
    worker.start()
    try:
        assert entered.wait(3)
        owner, phase = driver.inspect_inhibited_start()
        assert owner is not None
        assert owner.generation == 1
        reservation = session_module.SessionStartReservation(owner.server_token)
        if worker.is_alive():
            assert phase is HottopStartPhase.OPENING
            assert driver.read_state() == baseline[0]
            assert driver.read_lifecycle_evidence() == baseline[1]
        revoked = Event()
        revoke_results: list[bool] = []

        def revoke() -> None:
            with context.lifecycle_barrier:
                revoke_results.append(context.session_store.revoke_session_start(reservation))
            revoked.set()

        revoker = Thread(target=revoke)
        revoker.start()
        assert revoked.wait(1), "exact revoke waited on native lifecycle work"
        revoker.join(1)
        assert revoke_results == [True]
        with context.lifecycle_barrier:
            assert not context.session_store.revoke_session_start(reservation)
            assert not context.session_store.revoke_session_start(
                session_module.SessionStartReservation("foreign")
            )
        with pytest.raises(SessionLifecycleError, match="progress"):
            context.session_store.reserve_session_start()
        with pytest.raises(RuntimeError, match="staged"):
            driver.connect()
        assert "write" not in calls
        assert context.session_store.get_active_session() is None
        for expected_session_id, error in (
            (None, r"^No active roast session exists\.$"),
            ("missing-session", r"^Expected session is not the latest roast session\.$"),
        ):
            with pytest.raises(ValueError, match=error):
                _call_tool(
                    server, "emergency_stop", _ctx(context), expected_session_id=expected_session_id
                )
        assert driver.inspect_inhibited_start()[0] is owner
        release.set()
        if outcome != "factory_raise":
            assert close_started.wait(3)
            with context.lifecycle_barrier:
                assert not context.session_store.revoke_session_start(reservation)
                with pytest.raises(SessionLifecycleError, match="progress"):
                    context.session_store.reserve_session_start()
    finally:
        release.set()
        finish_close.set()
        worker.join(3)
    assert not worker.is_alive()
    assert len(failures) == 1
    assert calls.count("factory") == 1
    assert calls.count("close") == (0 if outcome == "factory_raise" else 1)
    if outcome != "factory_raise":
        assert close_owners == [(owner, HottopStartPhase.CLOSING)]
    assert "write" not in calls
    assert context.session_store.get_active_session() is None
    if outcome == "clean":
        assert opened.is_set()
        assert driver.inspect_inhibited_start() == (None, None)
        with context.lifecycle_barrier:
            newer = context.session_store.reserve_session_start()
            assert not context.session_store.revoke_session_start(reservation)
            context.session_store.clear_session_start_reservation(reservation)
            newer_session = context.session_store.complete_session_start_snapshot(newer)
            assert newer_session.active
        # Staging is fully settled. Use the established fake containment adapter to
        # exercise existing session authority, without claiming staged Hottop writes.
        contained_driver = RecordingRoasterDriver()
        object.__setattr__(context, "roaster_driver", contained_driver)
        automatic = dataclasses.replace(
            context.config,
            first_crack=dataclasses.replace(
                context.config.first_crack, event_authority="automatic"
            ),
        )
        object.__setattr__(context, "config", automatic)
        initial_stop = _call_tool(
            server, "emergency_stop", _ctx(context), reason="after-settlement"
        )
        guarded_stop = _call_tool(
            server,
            "emergency_stop",
            _ctx(context),
            expected_session_id=newer_session.id,
            reason="exact-settled-session",
        )
        assert initial_stop.session_id == guarded_stop.session_id == newer_session.id
        assert guarded_stop.phase == "fault"
        assert guarded_stop.event.kind == "fault"
        assert guarded_stop.event.payload["reason"] == "exact-settled-session"
        assert contained_driver.actions == [
            "emergency_stop:after-settlement",
            "emergency_stop:exact-settled-session",
        ]
        assert contained_driver.heat_level_percent == 0
        assert contained_driver.fan_level_percent == 100
        assert contained_driver.cooling_on is True
        assert calls.count("close") == 1
        assert "write" not in calls
    else:
        assert driver.inspect_inhibited_start() == (owner, HottopStartPhase.UNRESOLVED)
        with context.lifecycle_barrier, pytest.raises(SessionLifecycleError, match="progress"):
            context.session_store.reserve_session_start()
        expected_error = SessionLifecycleError
        expected_message = "progress"
        with pytest.raises(expected_error, match=expected_message):
            _call_tool(
                server, "start_roast_session", _ctx(context), first_crack_observer_ack="manual/v1"
            )
        # An ordinary automatic Start on this same unresolved candidate also refuses.
        automatic = dataclasses.replace(
            context.config,
            first_crack=dataclasses.replace(
                context.config.first_crack, event_authority="automatic"
            ),
        )
        object.__setattr__(context, "config", automatic)
        with pytest.raises(expected_error, match=expected_message):
            _call_tool(server, "start_roast_session", _ctx(context))
        assert calls.count("factory") == 1
        assert calls.count("close") == (0 if outcome == "factory_raise" else 1)


def test_future_manual_early_driver_refusal_releases_server_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A port refusal before native entry disposes exactly the server reservation."""
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    driver = HottopRoasterDriver()
    object.__setattr__(context, "roaster_driver", driver)

    def accept_policy(*_args: object) -> None:
        pass

    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", accept_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", accept_policy
    )
    with pytest.raises(ValueError, match="port"):
        _call_tool(
            create_mcp_server(),
            "start_roast_session",
            _ctx(context),
            first_crack_observer_ack="manual/v1",
        )
    assert driver.inspect_inhibited_start() == (None, None)
    assert context.session_store.get_active_session() is None
    assert context.session_store.reserve_session_start().token


def test_future_manual_driver_reservation_refusal_releases_only_new_server_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retained driver owner cannot leak a later server-only reservation."""
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    transport_calls: list[object] = []

    def forbidden_transport(*_args: object, **_kwargs: object) -> Never:
        transport_calls.append(None)
        raise AssertionError("driver reservation refusal entered transport")

    driver = HottopRoasterDriver(
        port="fake-only",
        serial_factory=forbidden_transport,
    )
    old_owner = driver.reserve_inhibited_start("old-owner")
    object.__setattr__(context, "roaster_driver", driver)
    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", _accept_manual_hottop_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", _accept_manual_hottop_policy
    )

    with pytest.raises(RuntimeError, match="staged"):
        _call_tool(
            create_mcp_server(),
            "start_roast_session",
            _ctx(context),
            first_crack_observer_ack="manual/v1",
        )

    assert driver.inspect_inhibited_start() == (old_owner, HottopStartPhase.RESERVED)
    assert transport_calls == []
    replacement = context.session_store.reserve_session_start()
    context.session_store.clear_session_start_reservation(replacement)


@pytest.mark.parametrize("mutation_point", ["during_write", "after_setup"])
def test_registered_hottop_start_rejects_revision_changed_after_write_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation_point: str
) -> None:
    """A same-value command revision invalidates setup or success after exact receipt."""

    class Transport(_ObservationFakeSerialTransport):
        def __init__(self) -> None:
            super().__init__()
            self.write_entered = Event()
            self.release_write = Event()
            self.writes: list[bytes] = []

        def write(self, data: bytes) -> int:
            self.writes.append(data)
            self.write_entered.set()
            assert self.release_write.wait(timeout=1.0)
            return len(data)

    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    first_crack = FakeFirstCrackRuntime()
    ambient = FakeAmbientRuntime()
    _set_first_crack_runtime(context, first_crack)
    _set_ambient_runtime(context, ambient)
    transport = Transport()
    driver = HottopRoasterDriver(
        port="fake-only", serial_factory=lambda *_args, **_kwargs: transport
    )
    object.__setattr__(context, "roaster_driver", driver)
    setup_entered = Event()
    release_setup = Event()
    if mutation_point == "after_setup":
        original_start = context.telemetry_sampler._start_for_session  # pyright: ignore[reportPrivateUsage]

        def hold_after_setup(
            session_id: str,
            *,
            receipt: mcp_server._TelemetrySamplerStartReceipt | None,  # pyright: ignore[reportPrivateUsage]
        ) -> None:
            original_start(session_id, receipt=receipt)
            setup_entered.set()
            assert release_setup.wait(timeout=1.0)

        monkeypatch.setattr(context.telemetry_sampler, "_start_for_session", hold_after_setup)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", _accept_manual_hottop_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", _accept_manual_hottop_policy
    )
    errors: list[BaseException] = []
    worker = Thread(
        target=_record_tool_error,
        args=(errors, create_mcp_server(), "start_roast_session", _ctx(context)),
        kwargs={"first_crack_observer_ack": "manual/v1"},
    )
    worker.start()
    assert transport.write_entered.wait(timeout=1.0)
    if mutation_point == "during_write":
        driver.set_heat(heat_level_percent=0)
        transport.release_write.set()
    else:
        transport.release_write.set()
        assert setup_entered.wait(timeout=1.0)
        driver.set_heat(heat_level_percent=0)
        release_setup.set()
    worker.join(timeout=1.0)

    assert not worker.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], SessionLifecycleError)
    assert transport.writes == [build_hottop_command_packet()]
    owner, phase = driver.inspect_inhibited_start()
    assert owner is not None and phase is HottopStartPhase.WRITTEN
    assert context.telemetry_sampler.active_session_id is None
    if mutation_point == "during_write":
        assert first_crack.started_sessions == []
        assert ambient.started_sessions == []
    else:
        assert first_crack.started_sessions
        assert ambient.started_sessions
        assert first_crack.stopped_sessions
        assert ambient.stopped_sessions


def test_registered_hottop_start_claims_one_immutable_fake_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The staged route writes exactly its captured command frame once."""

    class Transport(_ObservationFakeSerialTransport):
        def __init__(self) -> None:
            super().__init__()
            self.writes: list[bytes] = []

        def write(self, data: bytes) -> int:
            self.writes.append(data)
            return len(data)

    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    transport = Transport()
    driver = HottopRoasterDriver(
        port="fake-only", serial_factory=lambda *_args, **_kwargs: transport
    )
    object.__setattr__(context, "roaster_driver", driver)

    def accept_policy(*_args: object) -> None:
        pass

    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", accept_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", accept_policy
    )

    result = _call_tool(
        create_mcp_server(),
        "start_roast_session",
        _ctx(context),
        first_crack_observer_ack="manual/v1",
    )

    assert result.session.phase == "pre_roast"
    assert transport.writes == [build_hottop_command_packet()]
    owner, phase = driver.inspect_inhibited_start()
    assert owner is not None
    assert phase is HottopStartPhase.WRITTEN


def test_registered_hottop_start_reply_and_runtimes_use_isolated_promotion_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The final Start snapshot linearizes before a later emergency mutation."""

    class Transport(_ObservationFakeSerialTransport):
        def write(self, data: bytes) -> int:
            return len(data)

    serialized = Event()
    release_serialization = Event()
    results: list[object] = []
    errors: list[BaseException] = []
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    first_crack = FakeFirstCrackRuntime()
    ambient = FakeAmbientRuntime()
    _set_first_crack_runtime(context, first_crack)
    _set_ambient_runtime(context, ambient)
    driver = HottopRoasterDriver(
        port="fake-only", serial_factory=lambda *_args, **_kwargs: Transport()
    )
    object.__setattr__(context, "roaster_driver", driver)
    original_serialize = mcp_server._serialize_session_state  # pyright: ignore[reportPrivateUsage]

    def hold_serialization(session: RoastSession, **kwargs: Any) -> Any:
        serialized.set()
        assert release_serialization.wait(timeout=1.0)
        return original_serialize(session, **kwargs)

    monkeypatch.setattr(mcp_server, "_serialize_session_state", hold_serialization)
    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", _accept_manual_hottop_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", _accept_manual_hottop_policy
    )
    server = create_mcp_server()
    worker = Thread(
        target=_record_tool_result,
        args=(results, errors, server, "start_roast_session", _ctx(context)),
        kwargs={"first_crack_observer_ack": "manual/v1"},
    )
    worker.start()
    assert serialized.wait(timeout=1.0)
    canonical = context.session_store.get_active_session()
    assert canonical is not None
    emergency = _call_tool(server, "emergency_stop", _ctx(context), reason="after-copy")
    release_serialization.set()
    worker.join(timeout=1.0)

    assert not worker.is_alive() and errors == []
    result = cast(Any, results[0])
    assert result.session.session_id == canonical.id
    assert result.session.active and result.session.phase == "pre_roast"
    assert emergency.session_id == canonical.id and emergency.phase == "fault"
    assert context.session_store.get_session_snapshot(session_id=canonical.id).phase == "fault"
    assert len(first_crack.started_session_objects) == 1
    assert len(ambient.started_session_objects) == 1
    assert first_crack.started_session_objects[0].id == canonical.id
    assert ambient.started_session_objects[0].id == canonical.id
    assert first_crack.started_session_objects[0] is not canonical
    assert ambient.started_session_objects[0] is not canonical


@pytest.mark.parametrize("receipt", [True, 0, 25, -1, None])
def test_registered_hottop_start_retains_unknown_first_write_receipt(
    tmp_path: Path, receipt: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-exact native receipt cannot be reported as a normal Start success."""

    class Transport(_ObservationFakeSerialTransport):
        def __init__(self) -> None:
            super().__init__()
            self.writes: list[bytes] = []

        def write(self, data: bytes) -> int:
            self.writes.append(data)
            return cast(int, receipt)

    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    transport = Transport()
    driver = HottopRoasterDriver(
        port="fake-only", serial_factory=lambda *_args, **_kwargs: transport
    )
    object.__setattr__(context, "roaster_driver", driver)

    def accept_policy(*_args: object) -> None:
        pass

    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", accept_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", accept_policy
    )

    with pytest.raises(SessionLifecycleError, match="unknown receipt"):
        _call_tool(
            create_mcp_server(),
            "start_roast_session",
            _ctx(context),
            first_crack_observer_ack="manual/v1",
        )

    assert len(transport.writes) == 1
    owner, phase = driver.inspect_inhibited_start()
    assert owner is not None
    assert phase is HottopStartPhase.UNRESOLVED
    assert context.session_store.get_active_session() is not None


def test_automatic_hottop_start_uses_legacy_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Automatic authority never enters the staged manual-Hottop route."""
    context = _cold_finalisation_context(tmp_path)
    driver = HottopRoasterDriver(port="fake-only")
    calls: list[str] = []

    def legacy_connect() -> None:
        calls.append("connect")

    def forbidden_reservation(_token: str) -> object:
        raise AssertionError("automatic Start entered manual staging")

    monkeypatch.setattr(driver, "connect", legacy_connect)
    monkeypatch.setattr(driver, "reserve_inhibited_start", forbidden_reservation)
    object.__setattr__(context, "roaster_driver", driver)

    result = _call_tool(create_mcp_server(), "start_roast_session", _ctx(context))

    assert result.session.phase == "pre_roast"
    assert calls == ["connect"]


def _accept_manual_hottop_policy(*_args: object) -> None:
    """Provide the existing policy seam for staged in-memory transport schedules."""


def test_registered_hottop_start_emergency_after_preparation_refuses_without_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An admitted emergency invalidates a prepared, but unclaimed, first frame."""

    class Transport(_ObservationFakeSerialTransport):
        def __init__(self) -> None:
            super().__init__()
            self.writes: list[bytes] = []

        def write(self, data: bytes) -> int:
            self.writes.append(data)
            return len(data)

    prepared = Event()
    release = Event()
    errors: list[BaseException] = []
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    transport = Transport()
    driver = HottopRoasterDriver(
        port="fake-only", serial_factory=lambda *_args, **_kwargs: transport
    )
    object.__setattr__(context, "roaster_driver", driver)
    original_prepare = driver.prepare_promoted_first_write

    def hold_after_prepare(owner: object, session: object) -> object:
        claim = original_prepare(cast(Any, owner), session)
        prepared.set()
        assert release.wait(timeout=1.0)
        return claim

    monkeypatch.setattr(driver, "prepare_promoted_first_write", hold_after_prepare)
    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", _accept_manual_hottop_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", _accept_manual_hottop_policy
    )
    server = create_mcp_server()
    worker = Thread(
        target=_record_tool_error,
        args=(errors, server, "start_roast_session", _ctx(context)),
        kwargs={"first_crack_observer_ack": "manual/v1"},
    )
    worker.start()
    assert prepared.wait(timeout=1.0)
    session = context.session_store.get_active_session()
    assert session is not None
    emergency = _call_tool(server, "emergency_stop", _ctx(context), reason="prepared")
    release.set()
    worker.join(timeout=1.0)

    assert not worker.is_alive() and len(errors) == 1
    assert isinstance(errors[0], RuntimeError)
    assert "Stopped sessions cannot be mutated" in str(errors[0])
    assert emergency.session_id == session.id and emergency.event.kind == "fault"
    assert transport.writes == []
    owner, phase = driver.inspect_inhibited_start()
    assert owner is not None and phase is HottopStartPhase.PROMOTED
    assert context.session_store.get_latest_session() is session
    assert context.telemetry_sampler.active_session_id is None


def test_registered_hottop_start_held_write_allows_emergency_without_retry_or_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A claimed fake write does not delay the registered emergency handler."""

    class Transport(_ObservationFakeSerialTransport):
        def __init__(self) -> None:
            super().__init__()
            self.writes: list[bytes] = []
            self.write_entered = Event()
            self.release_write = Event()
            self.close_count = 0

        def write(self, data: bytes) -> int:
            self.writes.append(data)
            self.write_entered.set()
            assert self.release_write.wait(timeout=1.0)
            return len(data)

        def close(self) -> None:
            self.close_count += 1
            super().close()

    transport = Transport()
    errors: list[BaseException] = []
    emergency_results: list[object] = []
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    driver = HottopRoasterDriver(
        port="fake-only", serial_factory=lambda *_args, **_kwargs: transport
    )
    object.__setattr__(context, "roaster_driver", driver)
    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", _accept_manual_hottop_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", _accept_manual_hottop_policy
    )
    server = create_mcp_server()
    start_thread = Thread(
        target=_record_tool_error,
        args=(errors, server, "start_roast_session", _ctx(context)),
        kwargs={"first_crack_observer_ack": "manual/v1"},
    )
    start_thread.start()
    assert transport.write_entered.wait(timeout=1.0)
    session = context.session_store.get_active_session()
    assert session is not None
    emergency_thread = Thread(
        target=_record_tool_result,
        args=(emergency_results, errors, server, "emergency_stop", _ctx(context)),
        kwargs={"reason": "held write"},
    )
    emergency_thread.start()
    emergency_thread.join(timeout=1.0)
    assert not emergency_thread.is_alive() and errors == []
    assert len(transport.writes) == 1 and transport.close_count == 0
    transport.release_write.set()
    start_thread.join(timeout=1.0)

    assert not start_thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], SessionLifecycleError)
    assert "Stopped sessions cannot be mutated" in str(errors[0])
    assert len(emergency_results) == 1
    assert cast(Any, emergency_results[0]).event.kind == "fault"
    owner, phase = driver.inspect_inhibited_start()
    assert owner is not None and phase is HottopStartPhase.WRITTEN
    assert transport.close_count == 0
    assert context.telemetry_sampler.active_session_id is None


def test_registered_hottop_start_emergency_after_runtime_setup_reaps_started_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A post-write emergency suppresses stale Start success and reaps setup work."""

    class Transport(_ObservationFakeSerialTransport):
        def __init__(self) -> None:
            super().__init__()
            self.writes: list[bytes] = []

        def write(self, data: bytes) -> int:
            self.writes.append(data)
            return len(data)

    setup_entered = Event()
    release_setup = Event()
    errors: list[BaseException] = []
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    first_crack = FakeFirstCrackRuntime()
    ambient = FakeAmbientRuntime()
    _set_first_crack_runtime(context, first_crack)
    _set_ambient_runtime(context, ambient)
    transport = Transport()
    driver = HottopRoasterDriver(
        port="fake-only", serial_factory=lambda *_args, **_kwargs: transport
    )
    object.__setattr__(context, "roaster_driver", driver)
    original_start = context.telemetry_sampler._start_for_session  # pyright: ignore[reportPrivateUsage]

    def hold_before_sampler(
        session_id: str,
        *,
        receipt: mcp_server._TelemetrySamplerStartReceipt | None,  # pyright: ignore[reportPrivateUsage]
    ) -> None:
        setup_entered.set()
        assert release_setup.wait(timeout=1.0)
        original_start(session_id, receipt=receipt)

    monkeypatch.setattr(context.telemetry_sampler, "_start_for_session", hold_before_sampler)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", _accept_manual_hottop_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", _accept_manual_hottop_policy
    )
    server = create_mcp_server()
    worker = Thread(
        target=_record_tool_error,
        args=(errors, server, "start_roast_session", _ctx(context)),
        kwargs={"first_crack_observer_ack": "manual/v1"},
    )
    worker.start()
    assert setup_entered.wait(timeout=1.0)
    session = context.session_store.get_active_session()
    assert session is not None
    emergency = _call_tool(server, "emergency_stop", _ctx(context), reason="setup")
    release_setup.set()
    worker.join(timeout=1.0)

    assert not worker.is_alive() and len(errors) == 1
    assert isinstance(errors[0], SessionLifecycleError)
    assert "Stopped sessions cannot be mutated" in str(errors[0])
    assert emergency.event.kind == "fault" and emergency.session_id == session.id
    assert transport.writes == [build_hottop_command_packet()]
    owner, phase = driver.inspect_inhibited_start()
    assert owner is not None and phase is HottopStartPhase.WRITTEN
    assert first_crack.started_sessions == [session.id]
    assert first_crack.stopped_sessions == [session.id]
    assert ambient.started_sessions == [session.id]
    assert ambient.stopped_sessions == [session.id, session.id]
    assert context.telemetry_sampler.active_session_id is None


@pytest.mark.parametrize(
    ("schedule", "retain_fails"),
    [
        ("start_first", False),
        ("saved", False),
        ("expired", False),
        ("failed_save", False),
        ("failed_save", True),
    ],
)
def test_registered_hottop_start_failure_preserves_first_closer_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, schedule: str, retain_fails: bool
) -> None:
    """A held registered emergency cannot be replaced by staged-Start cleanup."""
    from coffee_roaster_mcp.first_crack_observer import load_observation_model

    class Transport(_ObservationFakeSerialTransport):
        def __init__(self) -> None:
            super().__init__()
            self.writes: list[bytes] = []

        def write(self, data: bytes) -> int:
            self.writes.append(data)
            return len(data)

    class Pipeline:
        def __init__(self) -> None:
            self.stopped = False

        def start(self) -> AudioCaptureSnapshot:
            return self.snapshot()

        def stop(self, *, timeout_seconds: float = 1.0) -> AudioCaptureSnapshot:
            del timeout_seconds
            self.stopped = True
            return self.snapshot()

        def drain_windows(self, *, max_windows: int | None = None) -> tuple[AudioWindow, ...]:
            del max_windows
            return ()

        def discard_pending_audio(self, *, timeout_seconds: float = 1.0) -> None:
            del timeout_seconds

        def snapshot(self) -> AudioCaptureSnapshot:
            return AudioCaptureSnapshot(
                running=not self.stopped,
                queued_window_count=0,
                emitted_window_count=0,
                dropped_window_count=0,
                latest_error=None,
                peak_dbfs=None,
                rms_dbfs=None,
            )

        @property
        def shutdown_confirmed(self) -> bool:
            return self.stopped

    entered, release_ambient, boundary_open, release_boundary = Event(), Event(), Event(), Event()
    release_save = Event()
    errors: list[BaseException] = []
    emergency_results: list[object] = []
    context = _cold_finalisation_context(tmp_path)
    config = _manual_authority_config()
    object.__setattr__(context, "config", config)
    pipeline = Pipeline()
    model = tmp_path / "model.onnx"
    prep = tmp_path / "preprocessor.json"
    model.write_bytes(b"model")
    prep.write_text("{}", encoding="utf-8")
    artifacts = ResolvedDetectorArtifacts(
        ResolvedArtifact("synthetic", "v1", "model.onnx", model),
        ResolvedArtifact("synthetic", "v1", "preprocessor.json", prep),
    )

    class Backend:
        def detect(self, window: AudioWindow) -> FirstCrackDetectorOutput:
            del window
            return FirstCrackDetectorOutput(confirmed=False, confidence=0.0)

    clock = [500.0]
    runtime = FirstCrackSessionRuntime(
        config=config,
        audio_pipeline_factory=lambda _config: pipeline,
        observation_model_loader=lambda fc: load_observation_model(
            fc, resolver=lambda _fc: artifacts, backend_factory=lambda _fc, _artifacts: Backend()
        ),
        monotonic_now=lambda: clock[0],
    )
    _set_first_crack_runtime(context, runtime)
    ambient = FakeAmbientRuntime()

    def fail_after_admission(session: RoastSession) -> AmbientRuntimeSnapshot:
        ambient.started_sessions.append(session.id)
        entered.set()
        assert release_ambient.wait(1)
        raise RuntimeError("synthetic ambient setup failure")

    monkeypatch.setattr(ambient, "start_for_session", fail_after_admission)
    _set_ambient_runtime(context, ambient)
    transport = Transport()
    object.__setattr__(
        context,
        "roaster_driver",
        HottopRoasterDriver(port="fake-only", serial_factory=lambda *_a, **_k: transport),
    )
    original_begin = runtime.begin_observation_boundary

    def hold_open_boundary(session: RoastSession, *, reason: str) -> object | None:
        if schedule == "start_first":
            boundary_open.set()
            assert release_boundary.wait(1)
        ticket = original_begin(session, reason=reason)
        if schedule != "start_first":
            boundary_open.set()
            assert release_boundary.wait(1)
        return ticket

    monkeypatch.setattr(runtime, "begin_observation_boundary", hold_open_boundary)
    original_save = context.session_store.emergency_stop_snapshot

    def hold_save(
        saved_session: RoastSession,
        *,
        reason: str,
        safety_payload: Mapping[str, EventPayloadValue] | None = None,
        allow_stopped_latest: bool = False,
    ) -> tuple[RoastEvent, RoastSession]:
        assert release_save.wait(1)
        if schedule == "failed_save":
            raise OSError("synthetic fault persistence failure")
        return original_save(
            saved_session,
            reason=reason,
            safety_payload=safety_payload,
            allow_stopped_latest=allow_stopped_latest,
        )

    monkeypatch.setattr(context.session_store, "emergency_stop_snapshot", hold_save)
    if retain_fails:

        def fail_retain_active_fault_block(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("synthetic fault-block retention failure")

        monkeypatch.setattr(
            context.session_store,
            "retain_active_fault_block",
            fail_retain_active_fault_block,
        )
    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", _accept_manual_hottop_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", _accept_manual_hottop_policy
    )
    server = create_mcp_server()
    start = Thread(
        target=_record_tool_error,
        args=(errors, server, "start_roast_session", _ctx(context)),
        kwargs={"first_crack_observer_ack": "manual/v1"},
    )
    start.start()
    assert entered.wait(1)
    session = context.session_store.get_active_session()
    assert session is not None
    emergency = Thread(
        target=_record_tool_result,
        args=(emergency_results, errors, server, "emergency_stop", _ctx(context)),
        kwargs={"reason": "race"},
    )
    emergency.start()
    assert boundary_open.wait(1)
    observer = runtime._observer  # pyright: ignore[reportPrivateUsage] - deadline witness
    original_deadline = observer.deadline if observer is not None else None
    if schedule != "start_first":
        assert observer is not None and original_deadline is not None
    release_ambient.set()
    if schedule == "start_first":
        start.join(timeout=1)
        assert not start.is_alive()
    else:
        # Start cleanup has completed while the emergency save remains held.
        start.join(timeout=1)
        assert not start.is_alive()
        assert observer is not None
        assert observer.summary is None
        assert observer.reason == "emergency_stop"
        assert observer.deadline == original_deadline
        assert observer.cutoff is None
    if schedule == "expired":
        assert observer is not None and original_deadline is not None
        clock[0] = original_deadline
        observer.check_deadline()
        assert observer.summary is not None
        assert observer.summary.reason.value == "emergency_stop"
        assert observer.summary.drop_cutoff.value is None
        assert observer.deadline == original_deadline
    release_boundary.set()
    release_save.set()
    start.join(timeout=1)
    emergency.join(timeout=1)
    assert not start.is_alive() and not emergency.is_alive()
    assert isinstance(errors[0], RuntimeError)
    if schedule == "failed_save":
        assert not emergency_results and len(errors) == 2
        if retain_fails:
            assert isinstance(errors[1], RuntimeError)
            assert str(errors[1]) == "synthetic fault-block retention failure"
        else:
            assert isinstance(errors[1], SessionLifecycleError)
            assert "fault recording failed" in str(errors[1])
    else:
        assert len(errors) == 1 and len(emergency_results) == 1
    assert observer is not None and observer.reaped.wait(1) and pipeline.stopped
    summary = runtime.observation_for_session(session.id)
    assert summary is not None and summary.frozen_summary.value is not None
    frozen = summary.frozen_summary.value
    if schedule == "start_first":
        assert frozen.reason.value == "staged_start_failed"
        assert frozen.drop_cutoff.value is None
    else:
        assert frozen.reason.value == "emergency_stop"
    if schedule == "expired":
        assert frozen.drop_cutoff.value is None
        assert frozen.drop_cutoff.null_reason == "not_yet_observed"
    elif schedule == "saved":
        reply = cast(Any, emergency_results[0])
        assert frozen.drop_cutoff.value is not None
        assert (
            frozen.drop_cutoff.value.session_relative_seconds.value == reply.event.monotonic_seconds
        )
    assert session.log_writer is not None
    log_path = session.log_writer.log_dir / "roast.jsonl"
    if schedule == "failed_save":
        assert not log_path.exists()
        assert [event.kind for event in session.event_timeline].count("fault") == 0
    else:
        rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        fault_rows = [row for row in rows if row.get("kind") == "fault"]
        assert len(fault_rows) == 1
        assert [event.kind for event in session.event_timeline].count("fault") == 1
        if schedule == "saved":
            reply = cast(Any, emergency_results[0])
            assert fault_rows[0]["monotonic_seconds"] == reply.event.monotonic_seconds
    assert transport.writes == [build_hottop_command_packet()]


def test_registered_hottop_start_sampler_tick_and_unknown_cold_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The composed sampler and cold refusals retain the exact staged owner."""

    class Transport(_ObservationFakeSerialTransport):
        def __init__(self, receipt: object) -> None:
            super().__init__()
            self.receipt = receipt
            self.writes: list[bytes] = []
            self.close_count = 0

        def write(self, data: bytes) -> int:
            self.writes.append(data)
            return cast(int, self.receipt)

        def close(self) -> None:
            self.close_count += 1
            super().close()

    def configured_context(receipt: object) -> tuple[ServerContext, HottopRoasterDriver, Transport]:
        context_dir = tmp_path / str(id(receipt))
        context_dir.mkdir()
        context = _cold_finalisation_context(context_dir)
        object.__setattr__(context, "config", _manual_authority_config())
        transport = Transport(receipt)
        driver = HottopRoasterDriver(
            port="fake-only", serial_factory=lambda *_args, **_kwargs: transport
        )
        object.__setattr__(context, "roaster_driver", driver)
        return context, driver, transport

    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", _accept_manual_hottop_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", _accept_manual_hottop_policy
    )
    success, _, successful_transport = configured_context(len(build_hottop_command_packet()))
    started = _call_tool(
        create_mcp_server(),
        "start_roast_session",
        _ctx(success),
        first_crack_observer_ack="manual/v1",
    )
    assert _sample_active_session_telemetry(success, session_id=started.session.session_id)
    assert success.session_store.get_session_snapshot(session_id=started.session.session_id).active
    assert successful_transport.writes == [build_hottop_command_packet()]
    success.telemetry_sampler.stop_for_session(started.session.session_id, reason="test_cleanup")

    uncertain, driver, transport = configured_context(True)
    server = create_mcp_server()
    with pytest.raises(SessionLifecycleError, match="unknown receipt"):
        _call_tool(
            server,
            "start_roast_session",
            _ctx(uncertain),
            purpose="cold_characterisation",
            first_crack_observer_ack="manual/v1",
        )
    session = uncertain.session_store.get_active_session()
    assert session is not None
    uncertain.telemetry_sampler.start_for_session(session.id)
    first = _finalise_cold_characterisation_session(uncertain, session.id)
    second = _finalise_cold_characterisation_session(uncertain, session.id)
    assert (first.rejection_reason, second.rejection_reason) == (
        "driver_not_connected",
        "driver_not_connected",
    )
    owner, phase = driver.inspect_inhibited_start()
    assert owner is not None and phase is HottopStartPhase.UNRESOLVED
    assert len(transport.writes) == 1 and transport.close_count == 0

    def fail_read() -> RoasterState:
        raise RuntimeError("synthetic read failure")

    monkeypatch.setattr(driver, "read_state", fail_read)
    assert not _sample_active_session_telemetry(uncertain, session_id=session.id)
    next_refusal = _finalise_cold_characterisation_session(uncertain, session.id)
    assert next_refusal.rejection_reason == "session_not_active"
    assert len(transport.writes) == 1 and transport.close_count == 0
    uncertain.telemetry_sampler.stop_for_session(session.id, reason="test_cleanup")


def test_registered_hottop_start_failure_does_not_stop_cold_refusal_sampler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-sampler Start failure cannot clean up a finalisation restart."""

    class Transport(_ObservationFakeSerialTransport):
        def __init__(self) -> None:
            super().__init__()
            self.write_entered = Event()
            self.release_write = Event()

        def write(self, data: bytes) -> int:
            self.write_entered.set()
            assert self.release_write.wait(timeout=4.0)
            return len(data)

    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    transport = Transport()
    object.__setattr__(
        context,
        "roaster_driver",
        HottopRoasterDriver(port="fake-only", serial_factory=lambda *_args, **_kwargs: transport),
    )
    errors: list[BaseException] = []
    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", _accept_manual_hottop_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", _accept_manual_hottop_policy
    )

    def fail_first_crack_runtime(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("synthetic setup failure")

    monkeypatch.setattr(mcp_server, "_start_first_crack_runtime", fail_first_crack_runtime)
    worker = Thread(
        target=_record_tool_error,
        args=(errors, create_mcp_server(), "start_roast_session", _ctx(context)),
        kwargs={"purpose": "cold_characterisation", "first_crack_observer_ack": "manual/v1"},
    )
    worker.start()
    try:
        assert transport.write_entered.wait(timeout=4.0)
        session = context.session_store.get_active_session()
        assert session is not None
        refusal = _finalise_cold_characterisation_session(context, session.id)
        assert refusal.rejection_reason == "driver_not_connected"
        assert context.telemetry_sampler.active_session_id == session.id
        sampler_thread = context.telemetry_sampler._thread  # pyright: ignore[reportPrivateUsage]
        sampler_stop_event = context.telemetry_sampler._stop_event  # pyright: ignore[reportPrivateUsage]
        assert sampler_thread is not None and sampler_thread.is_alive()
        assert not sampler_stop_event.is_set()
    finally:
        transport.release_write.set()
        worker.join(timeout=4.0)
    assert not worker.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], RuntimeError)
    assert context.telemetry_sampler.active_session_id == session.id
    assert context.telemetry_sampler._thread is sampler_thread  # pyright: ignore[reportPrivateUsage]
    assert sampler_thread.is_alive()
    assert context.telemetry_sampler._stop_event is sampler_stop_event  # pyright: ignore[reportPrivateUsage]
    assert not sampler_stop_event.is_set()
    context.telemetry_sampler.shutdown()


def test_registered_hottop_start_partial_sampler_failure_keeps_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Start compensation can stop only its published sampler generation."""

    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    object.__setattr__(
        context,
        "roaster_driver",
        HottopRoasterDriver(
            port="fake-only",
            serial_factory=lambda *_args, **_kwargs: _ObservationFakeSerialTransport(),
        ),
    )
    entered = Event()
    release_setup = Event()
    errors: list[BaseException] = []
    original_start = context.telemetry_sampler._start_for_session  # pyright: ignore[reportPrivateUsage]

    def start_then_fail(
        session_id: str,
        *,
        receipt: mcp_server._TelemetrySamplerStartReceipt | None,  # pyright: ignore[reportPrivateUsage]
    ) -> None:
        original_start(session_id, receipt=receipt)
        if receipt is None:
            return
        entered.set()
        assert release_setup.wait(timeout=4.0)
        raise RuntimeError("synthetic partial sampler setup")

    monkeypatch.setattr(context.telemetry_sampler, "_start_for_session", start_then_fail)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", _accept_manual_hottop_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", _accept_manual_hottop_policy
    )
    worker = Thread(
        target=_record_tool_error,
        args=(errors, create_mcp_server(), "start_roast_session", _ctx(context)),
        kwargs={"purpose": "cold_characterisation", "first_crack_observer_ack": "manual/v1"},
    )
    worker.start()
    try:
        assert entered.wait(timeout=4.0)
        session_id = context.telemetry_sampler.active_session_id
        assert session_id is not None
        first_thread = context.telemetry_sampler._thread  # pyright: ignore[reportPrivateUsage]
        refusal = _finalise_cold_characterisation_session(context, session_id)
        replacement = context.telemetry_sampler._thread  # pyright: ignore[reportPrivateUsage]
        assert refusal.rejection_reason == "driver_not_connected"
        assert replacement is not None and replacement is not first_thread
        assert context.telemetry_sampler.active_session_id == session_id
    finally:
        release_setup.set()
        worker.join(timeout=4.0)
    assert not worker.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], RuntimeError)
    assert context.telemetry_sampler._thread is replacement  # pyright: ignore[reportPrivateUsage]
    assert context.telemetry_sampler.active_session_id == session_id
    context.telemetry_sampler.shutdown()


@pytest.mark.parametrize("outcome", ["false", "error"])
def test_telemetry_sampler_stale_worker_cannot_affect_replacement(outcome: str) -> None:
    """A displaced worker cannot clear or fault a same-id replacement."""
    entered = Event()
    release_first = Event()
    replacement_started = Event()
    callback_failures: list[str] = []
    first_callback = True

    def sample(_session_id: str) -> bool:
        nonlocal first_callback
        if first_callback:
            first_callback = False
            entered.set()
            if not release_first.wait(timeout=10.0):
                callback_failures.append("superseded callback release timed out")
                raise TimeoutError("superseded callback release timed out")
            if outcome == "error":
                raise RuntimeError("stale worker failure")
            return False
        replacement_started.set()
        return True

    sampler = _TelemetrySampler(interval_seconds=0.01, sample_callback=sample)
    sampler.start_for_session("same-session")
    assert entered.wait(timeout=1.0)
    superseded = sampler._thread  # pyright: ignore[reportPrivateUsage]
    assert superseded is not None
    superseded_stop_event = sampler._stop_event  # pyright: ignore[reportPrivateUsage]
    replacement_receipt = mcp_server._TelemetrySamplerStartReceipt()  # pyright: ignore[reportPrivateUsage]

    def start_replacement() -> None:
        sampler._start_for_session("same-session", receipt=replacement_receipt)  # pyright: ignore[reportPrivateUsage]

    replacement_worker = Thread(target=start_replacement)
    replacement_worker.start()
    try:
        assert superseded_stop_event.wait(timeout=5.0)
        assert replacement_started.wait(timeout=5.0)
        replacement_worker.join(timeout=5.0)
        assert not replacement_worker.is_alive()
        replacement = replacement_receipt.thread
        replacement_stop_event = replacement_receipt.stop_event
        assert replacement is not None and replacement is not superseded
        assert replacement.is_alive()
        assert replacement_stop_event is not None and not replacement_stop_event.is_set()
        assert sampler._thread is replacement  # pyright: ignore[reportPrivateUsage]
        assert sampler.active_session_id == "same-session"
        assert sampler.last_error is None

        release_first.set()
        superseded.join(timeout=5.0)
        assert not superseded.is_alive()
        assert not callback_failures
        assert replacement.is_alive()
        assert not replacement_stop_event.is_set()
        assert sampler._thread is replacement  # pyright: ignore[reportPrivateUsage]
        assert sampler.active_session_id == "same-session"
        assert sampler.last_error is None
    finally:
        release_first.set()
        replacement_worker.join(timeout=5.0)
        sampler.shutdown()


def test_telemetry_sampler_active_callback_error_is_reported() -> None:
    """An active sampler callback still records its error before stopping."""
    entered = Event()
    release = Event()

    def failing_callback(_session_id: str) -> bool:
        entered.set()
        assert release.wait(timeout=4.0)
        raise RuntimeError("active sampler failure")

    sampler = _TelemetrySampler(interval_seconds=0.01, sample_callback=failing_callback)
    sampler.start_for_session("active")
    worker = sampler._thread  # pyright: ignore[reportPrivateUsage]
    assert worker is not None
    try:
        assert entered.wait(timeout=1.0)
        release.set()
        worker.join(timeout=2.0)
        assert not worker.is_alive()
        assert sampler.last_error == "RuntimeError: active sampler failure"
        assert sampler.active_session_id is None
    finally:
        release.set()
        sampler.shutdown()


def test_telemetry_sampler_stopped_callback_error_is_not_reported() -> None:
    """A deliberately stopped held callback cannot update finalisation error evidence."""
    entered = Event()
    release = Event()
    stop_finished = Event()

    def failing_callback(_session_id: str) -> bool:
        entered.set()
        assert release.wait(timeout=4.0)
        raise RuntimeError("stopped sampler failure")

    sampler = _TelemetrySampler(interval_seconds=0.01, sample_callback=failing_callback)
    receipt = mcp_server._TelemetrySamplerStartReceipt()  # pyright: ignore[reportPrivateUsage]
    sampler._start_for_session("stopped", receipt=receipt)  # pyright: ignore[reportPrivateUsage]
    worker = receipt.thread
    assert worker is not None

    def stop_generation() -> None:
        sampler.stop_started_generation(receipt, reason="synthetic stop")
        stop_finished.set()

    stopper = Thread(target=stop_generation)
    try:
        assert entered.wait(timeout=1.0)
        stopper.start()
        assert receipt.stop_event is not None and receipt.stop_event.wait(timeout=1.0)
        assert sampler.active_session_id is None
        release.set()
        stopper.join(timeout=2.0)
        worker.join(timeout=2.0)
        assert stop_finished.is_set()
        assert not worker.is_alive()
        assert sampler.last_error is None
    finally:
        release.set()
        stopper.join(timeout=2.0)
        sampler.shutdown()


def test_registered_hottop_start_pre_entry_sampler_failure_compensates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-entry sampler start failure is compensated by the staged Start lifecycle."""
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    object.__setattr__(
        context,
        "roaster_driver",
        HottopRoasterDriver(
            port="fake-only",
            serial_factory=lambda *_args, **_kwargs: _ObservationFakeSerialTransport(),
        ),
    )
    original_start = Thread.start

    def fail_sampler_start(worker: Thread) -> None:
        if worker.name.startswith("roast-telemetry-sampler-"):
            raise RuntimeError("synthetic thread start failure")
        original_start(worker)

    monkeypatch.setattr(Thread, "start", fail_sampler_start)
    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", _accept_manual_hottop_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", _accept_manual_hottop_policy
    )
    with pytest.raises(RuntimeError, match="synthetic thread start failure"):
        _call_tool(
            create_mcp_server(),
            "start_roast_session",
            _ctx(context),
            purpose="cold_characterisation",
            first_crack_observer_ack="manual/v1",
        )
    assert context.session_store.get_active_session() is not None
    assert context.telemetry_sampler.active_session_id is None
    assert context.telemetry_sampler._thread is None  # pyright: ignore[reportPrivateUsage]
    assert context.telemetry_sampler._thread_session_id is None  # pyright: ignore[reportPrivateUsage]


def test_telemetry_sampler_public_start_interrupt_after_worker_entry_retains_finalisation_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A post-entry public start failure withdraws supervision but retains the worker."""
    entered = Event()
    release = Event()

    def held_callback(_session_id: str) -> bool:
        entered.set()
        assert release.wait(timeout=1.0)
        return True

    sampler = _TelemetrySampler(interval_seconds=0.01, sample_callback=held_callback)
    original_start = Thread.start

    def start_then_raise(worker: Thread) -> None:
        original_start(worker)
        assert entered.wait(timeout=1.0)
        raise RuntimeError("synthetic post-entry start failure")

    monkeypatch.setattr(Thread, "start", start_then_raise)
    try:
        with pytest.raises(RuntimeError, match="synthetic post-entry start failure"):
            sampler.start_for_session("interrupted")
        worker = sampler._thread  # pyright: ignore[reportPrivateUsage]
        assert worker is not None and worker.is_alive()
        assert sampler.active_session_id is None

        release.set()
        worker.join(timeout=1.0)
        assert not worker.is_alive()
        assert sampler.active_session_id is None

        finalisation = sampler.stop_and_join_for_finalisation("interrupted")
        assert finalisation.owned_by_session_before_stop
        assert not finalisation.thread_alive_after_join
    finally:
        release.set()
        sampler.shutdown()


def test_registered_hottop_start_post_entry_sampler_interrupt_retains_finalisation_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A post-entry interrupt retains the stopped sampler for finalisation."""
    entered = Event()
    release = Event()
    errors: list[BaseException] = []
    context = _cold_finalisation_context(tmp_path)
    object.__setattr__(context, "config", _manual_authority_config())
    object.__setattr__(
        context,
        "roaster_driver",
        HottopRoasterDriver(
            port="fake-only",
            serial_factory=lambda *_args, **_kwargs: _ObservationFakeSerialTransport(),
        ),
    )

    def held_callback(_session_id: str) -> bool:
        entered.set()
        assert release.wait(timeout=4.0)
        return True

    monkeypatch.setattr(context.telemetry_sampler, "_interval_seconds", 0.01)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(context.telemetry_sampler, "_sample_callback", held_callback)  # pyright: ignore[reportPrivateUsage]
    original_start = Thread.start

    def start_then_interrupt(worker: Thread) -> None:
        if worker.name.startswith("roast-telemetry-sampler-"):
            original_start(worker)
            assert entered.wait(timeout=4.0)
            raise KeyboardInterrupt("synthetic post-entry interrupt")
        original_start(worker)

    monkeypatch.setattr(Thread, "start", start_then_interrupt)
    monkeypatch.setattr(mcp_server, "validate_first_crack_authority", _accept_manual_hottop_policy)
    monkeypatch.setattr(
        mcp_server, "_validate_composed_manual_first_crack_authority", _accept_manual_hottop_policy
    )
    worker = Thread(
        target=_record_tool_error,
        args=(errors, create_mcp_server(), "start_roast_session", _ctx(context)),
        kwargs={"purpose": "cold_characterisation", "first_crack_observer_ack": "manual/v1"},
    )
    worker.start()
    try:
        assert entered.wait(timeout=4.0)
        sampler_thread = context.telemetry_sampler._thread  # pyright: ignore[reportPrivateUsage]
        assert sampler_thread is not None
        worker.join(timeout=2.0)
        assert not worker.is_alive()
        assert len(errors) == 1 and isinstance(errors[0], KeyboardInterrupt)
        assert context.telemetry_sampler.active_session_id is None
        assert context.telemetry_sampler._thread is sampler_thread  # pyright: ignore[reportPrivateUsage]
        assert sampler_thread.is_alive()
    finally:
        release.set()
        worker.join(timeout=2.0)

    sampler_thread.join(timeout=2.0)
    assert not sampler_thread.is_alive()
    session = context.session_store.get_active_session()
    assert session is not None
    finalisation = context.telemetry_sampler.stop_and_join_for_finalisation(session.id)
    assert finalisation.owned_by_session_before_stop
    assert not finalisation.thread_alive_after_join


def test_telemetry_sampler_stopping_generation_clears_active_before_held_callback_exits() -> None:
    """A stopping generation remains finalisable without advertising supervision."""
    entered = Event()
    released = Event()

    def held_callback(_session_id: str) -> bool:
        entered.set()
        assert released.wait(timeout=4.0)
        return True

    sampler = _TelemetrySampler(interval_seconds=0.01, sample_callback=held_callback)
    receipt = mcp_server._TelemetrySamplerStartReceipt()  # pyright: ignore[reportPrivateUsage]
    sampler._start_for_session("synthetic", receipt=receipt)  # pyright: ignore[reportPrivateUsage]
    thread = receipt.thread
    assert thread is not None
    try:
        assert entered.wait(timeout=1.0)
        sampler.stop_started_generation(receipt, reason="synthetic setup failure")
        assert sampler.active_session_id is None
        assert sampler._thread is thread  # pyright: ignore[reportPrivateUsage]
        assert thread.is_alive()
    finally:
        released.set()
        thread.join(timeout=2.0)

    assert sampler.active_session_id is None
    assert not thread.is_alive()
    finalisation = sampler.stop_and_join_for_finalisation("synthetic")
    assert finalisation.owned_by_session_before_stop
    assert not finalisation.thread_alive_after_join


def test_telemetry_sampler_stopping_generation_keeps_replacement_active() -> None:
    """Stopping a retained generation cannot clear a replacement's supervision."""
    first_entered = Event()
    release_first = Event()
    replacement_started = Event()

    def sample(session_id: str) -> bool:
        if session_id == "first":
            first_entered.set()
            assert release_first.wait(timeout=4.0)
        else:
            replacement_started.set()
        return True

    sampler = _TelemetrySampler(interval_seconds=0.01, sample_callback=sample)
    receipt = mcp_server._TelemetrySamplerStartReceipt()  # pyright: ignore[reportPrivateUsage]
    sampler._start_for_session("first", receipt=receipt)  # pyright: ignore[reportPrivateUsage]
    first_thread = receipt.thread
    assert first_thread is not None
    try:
        assert first_entered.wait(timeout=1.0)
        sampler.stop_started_generation(receipt, reason="synthetic setup failure")
        assert sampler.active_session_id is None
        assert sampler._thread is first_thread  # pyright: ignore[reportPrivateUsage]
        assert first_thread.is_alive()

        sampler.start_for_session("replacement")
        assert replacement_started.wait(timeout=1.0)
        replacement = sampler._thread  # pyright: ignore[reportPrivateUsage]
        assert replacement is not None and replacement is not first_thread

        release_first.set()
        first_thread.join(timeout=2.0)
        assert not first_thread.is_alive()
        assert sampler.active_session_id == "replacement"
        assert sampler._thread is replacement  # pyright: ignore[reportPrivateUsage]
    finally:
        release_first.set()
        sampler.shutdown()


def test_start_hands_the_first_crack_runtime_the_live_session(tmp_path: Path) -> None:
    """#269: the recorder must see charge and first crack, not a pre-charge copy."""
    config_path = tmp_path / "audio.yaml"
    config_path.write_text(
        "\n".join(
            [
                "first_crack:",
                "  mode: audio",
                f"logging:\n  log_dir: {tmp_path / 'audio-logs'}",
            ]
        ),
        encoding="utf-8",
    )
    context = build_server_context(config_path=config_path)
    runtime = FakeFirstCrackRuntime()
    _set_first_crack_runtime(context, runtime)
    server = create_mcp_server(config_path=config_path)
    ctx = _ctx(context)

    _call_tool(server, "start_roast_session", ctx)
    _call_tool(server, "mark_beans_added", ctx)
    _call_tool(server, "mark_first_crack", ctx)

    started = runtime.started_session_objects[0]
    assert started is context.session_store.get_active_session()
    assert started.beans_added_monotonic_seconds is not None
    assert started.first_crack_monotonic_seconds is not None
