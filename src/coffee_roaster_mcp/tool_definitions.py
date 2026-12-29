"""Client-facing definitions for the RoastPilot MCP tools.

These descriptions, parameter notes, and annotation hints tell an MCP client how
each tool behaves. They are advice only: every guard stays in the session store,
the driver boundary, and the strict argument models.
"""

from __future__ import annotations

from typing import Annotated, Final

from mcp.types import ToolAnnotations
from pydantic import Field

from coffee_roaster_mcp.session import SessionPurpose

SERVER_INSTRUCTIONS: Final = (
    "RoastPilot controls and records one coffee roast at a time. Read roaster_driver "
    "from get_server_info before any control call: 'mock' is simulated, anything else "
    "commands a real roaster. Usual order: start_roast_session, set_heat and set_fan to "
    "preheat, mark_beans_added, mark_first_crack, drop_beans, set_heat 0 if heat was "
    "raised again, stop_cooling, export_roast_log. Poll get_roast_state throughout. Use "
    "emergency_stop for anything unsafe."
)


def _read_only() -> ToolAnnotations:
    """Return hints for a tool that changes nothing."""
    return ToolAnnotations(readOnlyHint=True, openWorldHint=False)


def _changes(*, destructive: bool, idempotent: bool, open_world: bool = False) -> ToolAnnotations:
    """Return hints for a tool that changes roaster, session, or file state."""
    return ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=destructive,
        idempotentHint=idempotent,
        openWorldHint=open_world,
    )


TOOL_ANNOTATIONS: Final[dict[str, ToolAnnotations]] = {
    "get_server_info": _read_only(),
    "get_runtime_config": _read_only(),
    "get_capture_evidence": _read_only(),
    # Each success replaces the current evidence number or binding.
    "get_timing_evidence": _changes(destructive=False, idempotent=False),
    "get_hottop_reception_evidence": _changes(destructive=False, idempotent=False),
    # A poll of the active session also stores telemetry and can record events.
    "get_roast_state": _changes(destructive=False, idempotent=False),
    # Audio mode can download the detection model.
    "start_roast_session": _changes(destructive=False, idempotent=False, open_world=True),
    "finalise_cold_characterisation_session": _changes(destructive=True, idempotent=True),
    "set_heat": _changes(destructive=True, idempotent=True),
    "set_fan": _changes(destructive=True, idempotent=True),
    "contain_heat_fixed_zero": _changes(destructive=True, idempotent=True),
    "mark_beans_added": _changes(destructive=False, idempotent=True),
    "mark_first_crack": _changes(destructive=False, idempotent=True),
    "drop_beans": _changes(destructive=True, idempotent=True),
    "drop_beans_exact_session": _changes(destructive=True, idempotent=True),
    "start_cooling": _changes(destructive=True, idempotent=False),
    "stop_cooling": _changes(destructive=True, idempotent=True),
    "export_roast_log": _changes(destructive=False, idempotent=True),
    "emergency_stop": _changes(destructive=True, idempotent=False),
    "set_recording_metadata": _changes(destructive=False, idempotent=True),
}

TOOL_DESCRIPTIONS: Final[dict[str, str]] = {
    "get_server_info": """\
Return the server version, roaster driver, first-crack mode and whether a roast session exists.

Read-only and needs no session. Call it first: roaster_driver shows whether control tools reach \
the mock or a real roaster, and bootstrap_safe is true only for the mock driver without audio \
detection. For serial port, sampling, model and log settings, use get_runtime_config. For the \
live roast, use get_roast_state. available_bootstrap_tools is a fixed list that omits some \
tools; rely on the MCP tool list instead.""",
    "get_runtime_config": """\
Return the settings this server was started with: driver, serial port, sampling, first-crack, \
model and log folder.

Read-only and needs no session. Settings cannot be changed through any tool. Check \
first_crack_event_authority before start_roast_session, and allow_manual_override before \
mark_first_crack. To identify the server or check whether controls are simulated, use \
get_server_info.""",
    "get_capture_evidence": """\
Check whether microphone-capture evidence is available, or read the recorder counters for one \
roast session.

Read-only: it sends no command and does not affect recording. Use intent 'bootstrap' before a \
roast to see which capture capability is configured. Use 'current_session' to check that audio \
is being captured during a roast. Only servers set up for manual first-crack capture support it; \
others report not_configured. A valid request that cannot be answered returns outcome 'refused' \
or 'unavailable' with a reason; malformed arguments are an error. For temperatures, controls and \
events, use get_roast_state.""",
    "get_timing_evidence": """\
Read mock temperatures and event times for the active roast, with the identifiers that \
drop_beans_exact_session needs.

Mock driver only; its data is synthetic and says nothing about real hardware. It sends no \
control command, but each success issues a new evidence number that replaces the previous one, \
so use only the latest record. Refusals are returned in outcome with a reason. For ordinary \
monitoring on any driver, use get_roast_state.""",
    "get_hottop_reception_evidence": """\
Read one simulated Hottop serial-reception snapshot for the active roast.

Exists only in the in-process Hottop simulation. It performs no serial I/O and does not \
establish sensor age, link health or any physical effect. Each success replaces the server's \
current evidence record. Refusals are returned in outcome with a reason. For ordinary \
monitoring, use get_roast_state.""",
    "start_roast_session": """\
Start a new roast session: connect the configured roaster and begin background temperature \
sampling.

Call it once before any control or event tool. On a real Hottop it opens the serial port and \
starts sending commands. In audio mode it starts listening and may download the detection model. \
It does not set heat or fan, and does not clear levels left by an earlier session, so check \
device_state in get_roast_state. Refused while a session is active. After an emergency stop it \
is also refused until the stop is verified, any beans are dropped and cooling is stopped. If \
background sampling fails, the server sends the roaster an emergency stop. Call \
set_recording_metadata first if the audio should be labelled.""",
    "finalise_cold_characterisation_session": """\
End a cold-characterisation session: stop sampling and recording, then disconnect the roaster.

Use it only for a session started with purpose 'cold_characterisation'; an ordinary roast ends \
with stop_cooling. It sends no control command, so heat, both fans, the drum, cooling and the \
drop solenoid must already be off. If the session does not qualify, it stays as it was and the \
result has status 'rejected' with a rejection_reason. Repeating it after it has finished returns \
the stored result.""",
    "get_roast_state": """\
Return the current roast: phase, temperatures, commanded controls, events and first-crack status.

Poll this throughout a roast. Temperatures are in Celsius. Heat, fan and cooling values are the \
levels commanded, not measurements. It sends no control command, but it is not a pure read: on \
the active session each call stores telemetry, applies first-crack detections, and can record \
beans added when automatic detection is enabled. Fails if no session has been started. For \
settings, use get_runtime_config; for files, use export_roast_log.""",
    "set_heat": """\
Set the heater to a percentage and leave it there until it is changed.

Needs an active session and works in every phase, including before beans are added and during \
cooling. Nothing limits it by temperature or phase, so check get_roast_state first. Any level \
above 0 also starts the drum. drop_beans sets heat to 0, but a later set_heat can raise it \
again; stop_cooling does not turn it off, so set 0 before calling stop_cooling. Refused while \
another command is running. For airflow, use set_fan. If anything is unsafe, use emergency_stop.""",
    "set_fan": """\
Set the main fan to a percentage and leave it there until it is changed.

More airflow cools the beans; 0 stops the fan and is accepted even while cooling. Needs an active \
session and works in every phase, with no temperature or phase limit. drop_beans and \
start_cooling set the fan to 100, so it is rarely needed after a drop. It does not change heat; \
use set_heat for that. Refused while another command is running. On a Hottop this is the main \
fan, not the separate roast fan.""",
    "contain_heat_fixed_zero": """\
Turn commanded heat to 0 for one exact active session, and return evidence of the command.

Use it to remove heat while the roast continues, when the caller must be sure which session it \
is acting on. It changes no other control and does not lock heat: set_heat can raise it again. \
For an ordinary change use set_heat; to end an unsafe roast use emergency_stop. Refusals are \
returned in outcome with a reason. The result is not evidence of physical heat removal, \
transport settlement, or durable audit. An unknown outcome blocks ordinary commands; never \
retry it automatically, and use emergency_stop if heat may still be on.""",
    "mark_beans_added": """\
Record that the beans went into the drum, which starts the roast timeline.

Call it once, when the beans are charged. It sends no roaster command. It moves the phase from \
pre_roast to roasting, is needed before mark_first_crack or drop_beans, and cannot be undone. \
Automatic detection may already have recorded it; check get_roast_state. Repeating it returns \
the event already recorded.""",
    "mark_first_crack": """\
Record that first crack was heard, which starts the development phase.

Call it once, when a person hears first crack. It sends no roaster command and does not stop \
audio recording. Only accepted in the roasting phase, after mark_beans_added, and cannot be \
undone. Audio detection may already have recorded it; check get_roast_state. Repeating it \
returns the event already recorded. Refused if allow_manual_override is false in \
get_runtime_config.""",
    "drop_beans": """\
Drop the beans now and begin cooling. This is the normal end of roasting on any driver.

Sets heat to 0, the main fan to 100 and cooling on, opens the drop chute, keeps the drum \
turning, and records the drop. It cannot be undone. Requires beans to have been added. The \
session stays active: call stop_cooling when the beans are cool. Repeating it on an active \
session returns the recorded drop without sending another. Omit expected_session_id for a normal \
drop; supply it only to clear beans after an emergency stop. For a mock rehearsal tied to timing \
evidence, use drop_beans_exact_session.""",
    "drop_beans_exact_session": """\
Drop the beans on the mock driver, only if the supplied timing evidence is still current.

Never works on real hardware; use drop_beans for every ordinary roast. Requires manual \
first-crack authority and a human first-crack mark. Call get_timing_evidence first and pass its \
identifiers unchanged; a newer evidence read makes older ones stale. Refusals are returned in \
outcome and reason. Never retry it, and if the outcome is ambiguous do not call drop_beans as a \
fallback.""",
    "start_cooling": """\
Turn cooling back on after an emergency stop. This is a recovery tool.

Not needed in a normal roast, because drop_beans already starts cooling; there it only returns \
the existing cooling event, and it is refused before the drop. After an emergency stop, pass \
expected_session_id: cooling turns on and the main fan goes to 100. Each recovery call sends the \
command again. It does not drop the beans; use drop_beans for that. End cooling with \
stop_cooling.""",
    "stop_cooling": """\
Stop cooling and end the roast session.

Call it when the dropped beans are cool. It turns off the cooling motor, main fan and drum, \
closes the drop chute, and stops sampling and recording. It does NOT turn heat off: if heat was \
raised after the drop, call set_heat with 0 first, because set_heat is refused once the session \
ends. An active roast must have been dropped first. After an emergency stop it finishes the \
recovery, once any beans have been dropped. Then call export_roast_log. A repeat is refused. If \
anything is unsafe, use emergency_stop instead.""",
    "export_roast_log": """\
Write a roast session's log files to disk and return their paths.

Writes roast.csv and summary.json, plus roast.jsonl if it is missing, replacing its own earlier \
export. It sends no roaster command. Normally called after stop_cooling. On a default server it \
also works mid-roast as a snapshot; servers set up for manual first-crack capture refuse until \
the roast ends. Check ready before using the files, and note if ready is false. For live data, \
use get_roast_state.""",
    "emergency_stop": """\
Stop the roast immediately: command heat 0, main fan 100, cooling on and drum off, and end the \
session as a fault.

Use it whenever anything is unsafe. It cannot be undone. To remove heat but keep roasting, use \
set_heat with 0. It needs a session: if none is active it fails, and the operator must use the \
roaster's own controls. It does not drop the beans. To recover, call drop_beans with \
expected_session_id if beans are in the drum, then stop_cooling. An error can mean the stop was \
sent but the fault was not saved, so check the roaster itself. A successful result reports \
commanded levels, not a physical stop.""",
}

HeatLevelPercent = Annotated[
    int,
    Field(
        description=(
            "Heater level as a whole number from 0 (off) to 100 (full). Values outside the "
            "range are refused, not clamped."
        )
    ),
]
FanLevelPercent = Annotated[
    int,
    Field(
        description=(
            "Main fan level as a whole number from 0 (off) to 100 (full). Values outside the "
            "range are refused. A Hottop has eleven steps, so 47 is sent as step 5 of 10."
        )
    ),
]
StartPurpose = Annotated[
    SessionPurpose,
    Field(
        description=(
            "'roast' for an ordinary roast. 'cold_characterisation' for a heat-off hardware "
            "check that ends with finalise_cold_characterisation_session; it does not itself "
            "prevent heat being set."
        )
    ),
]
FIRST_CRACK_OBSERVER_ACK_DESCRIPTION: Final = (
    "Pass 'manual/v1' when get_runtime_config reports first_crack_event_authority 'manual'. "
    "Otherwise omit it; a mismatch is refused."
)
FirstCrackObserverAck = Annotated[
    str | None, Field(description=FIRST_CRACK_OBSERVER_ACK_DESCRIPTION)
]
ColdSessionId = Annotated[
    str,
    Field(
        description=(
            "session_id returned by start_roast_session for the latest cold-characterisation "
            "session."
        )
    ),
]
StateSessionId = Annotated[
    str | None,
    Field(
        description=(
            "Session to report. Omit for the latest session. An older ID returns that "
            "session's history, but device_state is always the roaster's current state."
        )
    ),
]
ExportSessionId = Annotated[
    str | None,
    Field(description="Session to export. Omit for the latest session."),
]
RecoveryDropSessionId = Annotated[
    str | None,
    Field(
        description=(
            "Omit for a normal drop. After an emergency stop, the session_id of the latest, "
            "faulted session. An active session's ID is refused."
        )
    ),
]
RecoveryStartCoolingSessionId = Annotated[
    str | None,
    Field(
        description=(
            "Required after an emergency stop: the session_id of the latest, faulted session. "
            "An active session's ID is refused."
        )
    ),
]
RecoveryStopCoolingSessionId = Annotated[
    str | None,
    Field(
        description=(
            "Omit for a normal roast. After an emergency stop, the session_id of the latest, "
            "faulted session; if omitted then, that session is used. An active session's ID is "
            "refused."
        )
    ),
]
EmergencyReason = Annotated[
    str,
    Field(description="Why the roast is being stopped, in plain words. Saved in the roast log."),
]
EmergencySessionId = Annotated[
    str | None,
    Field(
        description=(
            "Omit to stop the active roast. On a normal server an active session's ID is "
            "refused and nothing is stopped. Supply it only to repeat the stop on the latest "
            "session after it has already faulted."
        )
    ),
]
RecordingOrigin = Annotated[
    str,
    Field(description="Bean origin used in the file names, such as 'brazil'. Must not be blank."),
]
RecordingRoastNumber = Annotated[
    int,
    Field(
        description=(
            "Roast number used in the file names, normally counted from 1. Negative numbers are "
            "refused; 0 is the value used when no metadata is set."
        )
    ),
]

EXACT_SESSION_ID_DESCRIPTION: Final = (
    "session_id returned by start_roast_session. Must be the latest, active session."
)
CONTAINMENT_PROTOCOL_DESCRIPTION: Final = "Fixed protocol version: always 'fixed_zero/v1'."
TIMING_PROTOCOL_DESCRIPTION: Final = "Fixed protocol version: always 'timing_evidence/v1'."
RECEPTION_PROTOCOL_DESCRIPTION: Final = (
    "Fixed protocol version: always 'hottop_reception_evidence/v1'."
)
CAPTURE_PROTOCOL_DESCRIPTION: Final = "Fixed protocol version: always 'capture_evidence/v1'."
CAPTURE_BOOTSTRAP_DESCRIPTION: Final = (
    "'bootstrap' reports which capture capability is configured. Needs no session."
)
CAPTURE_SESSION_DESCRIPTION: Final = (
    "'current_session' reads the recorder counters for expected_session_id."
)
CAPTURE_SESSION_ID_DESCRIPTION: Final = (
    "session_id returned by start_roast_session. Must be the current session."
)
SIMULATION_PURPOSE_DESCRIPTION: Final = "Always 'roast' in the Hottop simulation."
SIMULATION_ACK_DESCRIPTION: Final = "Always 'manual/v1' in the Hottop simulation."
EXACT_DROP_SESSION_DESCRIPTION: Final = "record.session_id from the latest get_timing_evidence."
EXACT_DROP_CLOCK_DESCRIPTION: Final = (
    "record.clock.epoch_id from the latest get_timing_evidence: 32 lowercase hex characters."
)
EXACT_DROP_OWNERSHIP_DESCRIPTION: Final = (
    "record.session_ownership_sequence from the latest get_timing_evidence."
)
EXACT_DROP_EVIDENCE_DESCRIPTION: Final = (
    "record.evidence_sequence from the latest get_timing_evidence."
)
