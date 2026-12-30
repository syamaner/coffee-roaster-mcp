"""Client-facing definitions for the RoastPilot MCP tools.

These descriptions, parameter notes, and annotation hints tell an MCP client how
each tool behaves. They are advice only: validation and safety checks stay in the
tool handlers, the session store, and the drivers.
"""

from __future__ import annotations

from typing import Annotated, Final

from mcp.types import ToolAnnotations
from pydantic import Field

from coffee_roaster_mcp.session import SessionPurpose

SERVER_INSTRUCTIONS: Final = (
    "RoastPilot controls and records one coffee roast at a time. If anything is unsafe, use "
    "emergency_stop and the roaster's own controls at once; never delay that for a lookup or to "
    "start a session. Before routine control, read roaster_driver from get_server_info: 'mock' is "
    "simulated; treat any other value as a real roaster. Usual order: get_runtime_config, "
    "start_roast_session, set_heat and set_fan to preheat, mark_beans_added, mark_first_crack if "
    "it is heard, drop_beans, stop_cooling once the beans have cleared the drum and cooled and "
    "heat is 0, export_roast_log. Beans added and first crack may be recorded automatically. Poll "
    "get_roast_state throughout. Results report commands, not physical effects."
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
    # Each success invalidates the previous evidence number or binding.
    "get_timing_evidence": _changes(destructive=True, idempotent=False),
    "get_hottop_reception_evidence": _changes(destructive=True, idempotent=False),
    # A poll can evict stored samples that export would have used, and discard audio
    # captured before the beans were added.
    "get_roast_state": _changes(destructive=True, idempotent=False),
    # Starts command streaming on real hardware; audio mode can download a model.
    "start_roast_session": _changes(destructive=True, idempotent=False, open_world=True),
    "finalise_cold_characterisation_session": _changes(destructive=True, idempotent=False),
    "set_heat": _changes(destructive=True, idempotent=True),
    "set_fan": _changes(destructive=True, idempotent=True),
    "contain_heat_fixed_zero": _changes(destructive=True, idempotent=True),
    # Also processes queued audio windows, which removes them.
    "mark_beans_added": _changes(destructive=True, idempotent=False),
    # Also replaces the detector status note.
    "mark_first_crack": _changes(destructive=True, idempotent=False),
    "drop_beans": _changes(destructive=True, idempotent=False),
    "drop_beans_exact_session": _changes(destructive=True, idempotent=True),
    "start_cooling": _changes(destructive=True, idempotent=False),
    # A failed recovery stop can turn cooling back on and be sent again.
    "stop_cooling": _changes(destructive=True, idempotent=False),
    "export_roast_log": _changes(destructive=True, idempotent=False),
    "emergency_stop": _changes(destructive=True, idempotent=False),
    "set_recording_metadata": _changes(destructive=True, idempotent=True),
}

TOOL_DESCRIPTIONS: Final[dict[str, str]] = {
    "get_server_info": """\
Return the server version, roaster driver, first-crack mode and whether a roast session exists.

Read-only and needs no session. Call it before routine control, but never delay emergency_stop \
for it. roaster_driver 'mock' means controls are simulated; treat 'hottop_kn8828b_2k_plus' as a \
real roaster. bootstrap_safe is true only for the mock driver without audio detection. For \
serial port, sampling, model and log settings, use get_runtime_config. For the live roast, use \
get_roast_state. available_bootstrap_tools is a fixed list that omits some tools; rely on the \
MCP tool list instead.""",
    "get_runtime_config": """\
Return the settings this server was started with: driver, serial port, sampling, first-crack, \
model and log folder.

Read-only and needs no session. Settings cannot be changed through any tool. Check \
first_crack_event_authority before start_roast_session, and allow_manual_override before \
mark_first_crack. To identify the server or check whether controls are simulated, use \
get_server_info.""",
    "get_capture_evidence": """\
Check whether audio-capture evidence is supported, or read the recorder counters for the latest \
roast session.

Read-only: it sends no command and does not affect recording. Use intent 'bootstrap' before a \
roast to see which capability is configured. Use 'current_session' during or after a roast; one \
reading does not prove that capture is continuing, so check each input's state and failure and \
that its frame counts rise between calls. Only servers set up for manual first-crack capture \
support it; others report not_configured. A valid request that cannot be answered returns \
outcome 'refused' or 'unavailable' with a reason; malformed arguments are an error. For \
temperatures, controls and events, use get_roast_state.""",
    "get_timing_evidence": """\
Read mock temperatures and event times for the active roast, with the identifiers that \
drop_beans_exact_session needs.

Mock driver only; its data is synthetic and says nothing about real hardware. It sends no \
control command, but each read advances the simulated temperatures, and each success issues a \
new evidence number that makes the previous one stale, so use only the latest record. Refusals \
are returned in outcome with a reason_code. For ordinary monitoring on any driver, use \
get_roast_state.""",
    "get_hottop_reception_evidence": """\
Read one simulated Hottop serial-reception snapshot for the active roast.

Exists only in the in-process Hottop simulation. It performs no serial I/O and does not \
establish sensor age, link health or any physical effect. Each success replaces the server's \
current receipt record, or clears it if the new temperature pair is not eligible. Refusals are \
returned in outcome with a reason_code. For ordinary monitoring, use get_roast_state.""",
    "start_roast_session": """\
Start a new roast session: connect the configured roaster and begin background temperature \
sampling.

Call it once to begin a new roast. Never start a session just to issue an emergency stop or to \
recover from a fault. On a real Hottop it starts, or carries on, sending commands with whatever \
levels the driver already holds. It does not set heat or fan or clear levels left by an earlier \
session, so check device_state in get_roast_state straight afterwards. In audio mode it \
prepares the configured audio source and may download the detection model; check \
first_crack_status, because a roast can start without working detection.

Refused while a session is active. After an emergency stop it is also refused until the stop is \
verified, any recorded beans have been dropped and cooling is stopped. The server cannot see \
beans that were never recorded, so check the drum yourself. If it returns an error, the roaster \
may already be connected or a session may exist: check session_presence in get_server_info and \
the roaster itself. Some sampling failures trigger an emergency stop, but others do not, so \
never rely on that to turn heat off. Call set_recording_metadata first if the audio should be \
labelled.""",
    "finalise_cold_characterisation_session": """\
End a cold-characterisation session: stop sampling and recording, then disconnect the roaster.

Use it only for the latest session started with purpose 'cold_characterisation'; an ordinary \
roast ends with stop_cooling. It sends no control command, so heat, both fans, the drum, \
cooling and the drop solenoid must already be off. If the session does not qualify, status is \
'rejected' with a rejection_reason. A 'partial' or 'disconnect_indeterminate' status means the \
shutdown is unfinished: call it again to resume, which may disconnect again. \
'completed_not_clean' and 'aborted' are final but need investigating, because the roaster may \
not have been left with everything off. Repeating a finished call returns the stored result.""",
    "get_roast_state": """\
Return the roast's phase, latest temperatures, commanded controls, events and first-crack \
status.

Poll this throughout a roast. The device_state temperatures are the last accepted Celsius \
readings. On a Hottop they can be missing or stale, or wrong if the temperature unit is \
misconfigured; the 'auto' unit can mistake Fahrenheit for Celsius, so compare readings with the \
roaster. For heat, fan and cooling, trust device_state, which holds the driver's latest \
commanded levels; the top-level values describe the session and can differ, especially after a \
failed emergency stop. Neither proves what the roaster is physically doing. It sends no control \
command, but it is not a pure read: during an active roast it can store telemetry, push out the \
oldest stored samples, and record beans added or first crack from automatic detection. Fails if \
no session has been started. For settings, use get_runtime_config; for files, use \
export_roast_log.""",
    "set_heat": """\
Set the commanded heater level. It stays there until something changes it.

Needs an active session. Accepted in every active phase, including before beans are added and \
during cooling, with no temperature limit, so check device_state in get_roast_state first and \
confirm the returned level. Any level above 0 also starts the drum; setting 0 leaves it \
running. A new drop sets heat to 0, but a later set_heat can raise it again, and neither \
repeating the drop nor stop_cooling turns it off. It can be refused while another roaster \
command is running or when the server knows a drop is unresolved, but after a failed drop do \
not assume it is blocked: check the roaster first. If heat cannot be turned off, use \
emergency_stop and the roaster's own controls. For airflow, use set_fan.""",
    "set_fan": """\
Set the commanded main-fan level. It stays there until something changes it.

Needs an active session. Accepted in every active phase, with no temperature limit; 0 is \
accepted even while cooling and removes the commanded airflow. A new drop or start_cooling \
command sets it to 100, but repeating either in a normal roast does not restore a fan you have \
turned down; use set_fan for that. It does not change heat; use set_heat for that. It can be \
refused while another roaster command is running or when the server knows a drop is unresolved, \
but after a failed drop do not assume it is blocked: check the roaster first. On a Hottop this \
is the main fan, not the separate roast fan.""",
    "contain_heat_fixed_zero": """\
Turn commanded heat to 0 for one exact active session, and return evidence of the command.

Use it to remove heat while the roast continues, when the caller must be sure which session it \
is acting on. On success it changes only heat and does not lock it: set_heat can raise it \
again. For an ordinary change use set_heat; to end an unsafe roast use emergency_stop. Refusals \
are returned in outcome with a reason_code.

The result is not evidence of physical heat removal, transport settlement, or durable audit. If \
the session changed while it ran, the server may also send a full emergency stop. Never retry \
automatically, whatever the outcome. If it is unknown, do not assume heat is off or that other \
commands are blocked: check the roaster and use emergency_stop.""",
    "mark_beans_added": """\
Record that the beans went into the drum, which starts the roast timeline.

Call it once, when the beans are charged. It sends no roaster command. It starts the roasting \
phase and cannot be undone. Beans added must be recorded, by this tool or by automatic \
detection, before mark_first_crack or drop_beans; check get_roast_state. Repeating it returns \
the event already recorded.""",
    "mark_first_crack": """\
Record that first crack was heard, which starts the development phase.

Call it once, when a person hears first crack. It sends no roaster command and does not stop \
audio recording. A new mark is only accepted in the roasting phase, once beans added is \
recorded, and cannot be undone. Audio detection may already have recorded it; check \
get_roast_state. A mark that is already recorded is returned unchanged, but if a call times out \
or says the mark is pending or incomplete, do not send it again. Refused if \
allow_manual_override is false in get_runtime_config. drop_beans does not require it.""",
    "drop_beans": """\
Drop the beans now and begin cooling. This is the normal end of roasting on any driver.

Commands heat 0, main fan 100 and cooling on, opens the drop chute, runs the drum, and records \
the drop. It cannot be undone. Requires beans added to have been recorded; first crack is not \
required. A normal drop leaves the session active: call stop_cooling once the beans have \
cleared the drum and cooled.

Once a normal drop is recorded, repeating the call returns that event without sending another. \
If it returns an error or times out, the chute may already be open: do not retry automatically; \
check the roaster and get_roast_state. Omit expected_session_id for a normal drop; supply it \
only to clear beans after an emergency stop. That recovery drop restarts the stopped drum, so \
keep hands clear; the session stays a fault, and a second recovery drop is refused. For a mock \
rehearsal tied to timing evidence, use drop_beans_exact_session.""",
    "drop_beans_exact_session": """\
Drop the beans on the mock driver, only if the supplied timing evidence is still current.

Never works on real hardware; use drop_beans for every ordinary roast. Requires manual \
first-crack authority and a human first-crack mark. Call get_timing_evidence first and pass its \
identifiers unchanged; a newer evidence read makes older ones stale. Refusals are returned in \
outcome and reason. Never retry it, and if the outcome is ambiguous do not call drop_beans as a \
fallback.""",
    "start_cooling": """\
Turn cooling back on after an emergency stop. This is a recovery tool.

Not needed in a normal roast, because drop_beans already starts cooling; there it returns the \
recorded cooling event, or starts cooling if the drop was recorded without one. During an \
active roast it is refused before the drop. After an emergency stop, pass expected_session_id: \
cooling turns on and the main fan goes to 100, even if the beans were never dropped, and each \
call sends the command again. That needs a verified emergency stop with heat at 0. It does not \
drop the beans; use drop_beans for that. End cooling with stop_cooling.""",
    "stop_cooling": """\
Stop cooling and end the roast session.

First check on the roaster that the beans have cleared the drum and cooled, and that \
heat_level_percent is 0 in device_state from get_roast_state. It turns off the cooling motor, \
main fan and drum, closes the drop chute, and stops sampling. Any audio recording still running \
is asked to stop and may finish shortly afterwards. In a normal roast it does NOT turn heat off \
or refuse when heat is on: if heat is above 0, call set_heat with 0 and confirm it first. Once \
a normal session ends, set_heat and emergency_stop are refused, while the server keeps sending \
a Hottop the last commanded levels.

An active roast must have been dropped first. After an emergency stop it needs a verified stop \
with heat at 0 and, if beans added was recorded, evidence that they were dropped; the session \
stays a fault, and a new session may still be refused. If it is blocked, use the roaster's own \
controls. A repeat after success is refused. After an error, cooling may be running or may have \
restarted, so check the roaster before trying again. Afterwards, call export_roast_log.""",
    "export_roast_log": """\
Write a roast session's log files and return their paths.

Normally called after stop_cooling. It sends no roaster command. An ordinary server refreshes \
roast.csv and summary.json, creates roast.jsonl if it is missing, and can also be used \
mid-roast as a snapshot. A server set up for manual first-crack capture does not export an \
active roast, and may be unable to export a faulted or incomplete one. Use the files only if \
ready is true; otherwise read note. For live data, use get_roast_state.""",
    "emergency_stop": """\
Command heat off and end the roast as a fault. Use it immediately if anything is unsafe.

Commands heat 0, main fan 100, cooling on, drum off and the drop chute closed. It cannot be \
undone. A successful result means the levels were commanded, not that the roaster has \
physically stopped, so check the roaster and use its own controls if in doubt; an operator \
should never wait for this reply before acting. An error can mean the stop was sent but not \
verified or saved. To remove heat but keep roasting, use set_heat with 0.

Omit expected_session_id to stop the active roast. If there is no active roast and the latest \
session did not end as a fault, it is refused: use the roaster's own controls.

It does not drop the beans, and if used during a drop it can leave beans in the drum. To \
recover, check the drum. Call drop_beans with expected_session_id only if beans added was \
recorded and the operator is sure no drop has been attempted. If a drop was attempted or is \
uncertain, an operator must clear the beans; do not rely on the server to refuse a second drop. \
Call stop_cooling only when the beans are out and cool.""",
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
            "range are refused. A Hottop has steps 0 to 10, so 47 is sent as step 5, and 1 to 4 "
            "are sent as 0."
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
            "Session to report. Omit for the latest session. A recent older ID returns that "
            "session's history, but device_state is always the driver's latest state."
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
            "Omit for a normal drop. After a verified emergency stop, the session_id of the "
            "latest, faulted session. An active session's ID is refused."
        )
    ),
]
RecoveryStartCoolingSessionId = Annotated[
    str | None,
    Field(
        description=(
            "Required after a verified emergency stop: the session_id of the latest, faulted "
            "session. An active session's ID is refused."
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
    Field(
        description=(
            "Why the roast is being stopped, in plain words. Normally saved with the fault event; "
            "a failed repeat may record the server's own reason instead."
        )
    ),
]
EmergencySessionId = Annotated[
    str | None,
    Field(
        description=(
            "Omit to stop the active roast. On a normal server an active session's ID is "
            "refused and nothing is stopped. Supply the latest session's ID only to repeat the "
            "stop after that session has already faulted, even if its cooling was stopped."
        )
    ),
]
RecordingOrigin = Annotated[
    str,
    Field(
        description=(
            "Bean origin used in the file names, such as 'brazil'. Must not be blank; it is "
            "simplified for use in file names."
        )
    ),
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
    "session_id returned by start_roast_session. Must be the latest session."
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
