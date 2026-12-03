"""Session-owned first-crack detector runtime orchestration."""

from __future__ import annotations

import dataclasses
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock, RLock, Thread
from typing import Literal, Protocol

from pydantic import ValidationError

from coffee_roaster_mcp.artifacts import ArtifactResolutionError
from coffee_roaster_mcp.audio import (
    AdditionalRecordingDevice,
    AnnotationSessionSpec,
    AudioCaptureError,
    AudioCapturePipeline,
    AudioCaptureSnapshot,
    AudioWindow,
    EvidenceRoastRecorder,
    MultiDeviceRoastRecorder,
    RoastAudioRecorder,
    RoastRecorder,
    audio_capture_settings_from_config,
    build_audio_capture_pipeline,
)
from coffee_roaster_mcp.capture_evidence import CaptureEvidencePublisher
from coffee_roaster_mcp.config import (
    AppConfig,
    AudioConfig,
    ConfigError,
    FirstCrackConfig,
    trusted_manual_driver_admission,
    validate_first_crack_authority,
)
from coffee_roaster_mcp.detector import (
    FirstCrackDetectorAdapter,
    FirstCrackDetectorError,
    FirstCrackWindowObservation,
    apply_first_crack_window_observation,
    build_released_onnx_first_crack_detector_adapter,
    observe_first_crack_window,
)
from coffee_roaster_mcp.first_crack_observation import ClockMapping, ObservationSnapshot, absent
from coffee_roaster_mcp.first_crack_observer import (
    CaptureCleanup,
    FirstCrackObserver,
    JsonlObservationSink,
    ObservationModel,
    ObservationSink,
    configured_identity,
    coordinator,
    load_observation_model,
    observation_settings,
)
from coffee_roaster_mcp.session import RoastSession, RoastSessionStore, SessionLifecycleError

_LOGGER = logging.getLogger(__name__)

FirstCrackRuntimeState = Literal[
    "disabled",
    "manual",
    "pending",
    "detected",
    "faulted",
    "unavailable",
]


class FirstCrackAudioPipeline(Protocol):
    """Audio pipeline operations required by the first-crack runtime."""

    def start(self) -> AudioCaptureSnapshot:
        """Start capture and return capture status."""
        ...

    def stop(self, *, timeout_seconds: float = 1.0) -> AudioCaptureSnapshot:
        """Stop capture and return capture status."""
        ...

    def drain_windows(self, *, max_windows: int | None = None) -> tuple[AudioWindow, ...]:
        """Return queued detector windows without blocking."""
        ...

    def discard_pending_audio(self, *, timeout_seconds: float = 1.0) -> None:
        """Drop every window/chunk/sample buffered anywhere in the pipeline."""
        ...

    def snapshot(self) -> AudioCaptureSnapshot:
        """Return current capture status."""
        ...

    @property
    def shutdown_confirmed(self) -> bool:
        """Return whether every capture worker has stopped."""
        ...


FirstCrackAudioPipelineFactory = Callable[[AudioConfig], FirstCrackAudioPipeline]
FirstCrackDetectorAdapterFactory = Callable[[FirstCrackConfig], FirstCrackDetectorAdapter]


@dataclass(frozen=True)
class FirstCrackRuntimeSnapshot:
    """MCP-visible first-crack runtime status.

    Attributes:
        status: Current runtime state.
        active_session_id: Session id that owns the runtime, if any.
        active: Whether the runtime currently owns an active capture pipeline.
        reason: Human-readable status detail.
        audio_running: Whether the audio capture worker is alive.
        queued_window_count: Detector windows waiting to be processed.
        emitted_window_count: Windows emitted by the capture pipeline.
        dropped_window_count: Windows dropped by the capture queue.
        processed_window_count: Windows processed by this runtime.
        mic_peak_dbfs: Live rolling peak level of the captured mic stream in dBFS
            (#178), or ``None`` when no audio capture is running. ``-inf`` for
            silence. Lets a mis-gained / dead mic be caught under real conditions.
        mic_rms_dbfs: Live rolling RMS level of the captured mic stream in dBFS
            (#178), or ``None`` when no audio capture is running.
        overflow_count_last_minute: Microphone input-overflow events (#190) in
            the trailing 60 seconds, or ``0`` when no audio capture is running
            or the input does not report overflows. Surfaces sustained
            degradation (e.g. under CPU contention) as an operator-visible
            diagnostic instead of stderr-only warning logs.
        estimated_lost_audio_ms_last_minute: Estimated milliseconds of audio at
            risk from overflow events in the trailing 60 seconds. See
            :class:`~coffee_roaster_mcp.audio.OverflowSnapshot` for the
            estimation method (derived from the actual inter-read gap).
        total_overflow_count: Lifetime overflow event count for the current
            capture run, for a whole-roast severity view alongside the rolling
            per-minute figures.
        max_consecutive_overflow_count: Largest consecutive-overflow streak
            observed by any active input during the current capture run.
        last_inference_duration_ms: Elapsed duration of the latest inference
            attempt in milliseconds.
        max_inference_duration_ms: Largest inference-attempt duration during
            the current session in milliseconds.
        inference_overrun_count: Inference attempts at or beyond the effective
            configured audio hop during the current session.
    """

    status: FirstCrackRuntimeState
    active_session_id: str | None
    active: bool
    reason: str | None = None
    audio_running: bool = False
    queued_window_count: int = 0
    emitted_window_count: int = 0
    dropped_window_count: int = 0
    processed_window_count: int = 0
    mic_peak_dbfs: float | None = None
    mic_rms_dbfs: float | None = None
    overflow_count_last_minute: int = 0
    estimated_lost_audio_ms_last_minute: float = 0.0
    total_overflow_count: int = 0
    max_consecutive_overflow_count: int = 0
    last_inference_duration_ms: float = 0.0
    max_inference_duration_ms: float = 0.0
    inference_overrun_count: int = 0
    observation: ObservationSnapshot | None = None


@dataclass(frozen=True)
class _ObservationHistoryEntry:
    """A session-owned projection; pending owners never gain store access."""

    generation: int
    snapshot: ObservationSnapshot
    observer: FirstCrackObserver | None = None
    cleanup: CaptureCleanup | None = None


class FirstCrackSessionRuntime:
    """Own first-crack audio and detector processing for roast sessions."""

    def __init__(
        self,
        *,
        config: AppConfig,
        audio_pipeline_factory: FirstCrackAudioPipelineFactory | None = None,
        detector_adapter_factory: FirstCrackDetectorAdapterFactory | None = None,
        stop_timeout_seconds: float = 1.0,
        monotonic_now: Callable[[], float] | None = None,
        observation_sink_factory: Callable[[Path], ObservationSink] | None = None,
        observation_model_loader: Callable[[FirstCrackConfig], ObservationModel] | None = None,
        session_is_retained: Callable[[str], bool] | None = None,
        capture_evidence: CaptureEvidencePublisher | None = None,
        event_domain_mapped: bool = True,
        background_scoring: bool = False,
    ) -> None:
        """Initialize a session-owned first-crack runtime.

        Args:
            config: Application configuration.
            audio_pipeline_factory: Optional test double for audio capture.
            detector_adapter_factory: Optional test double for detector adapter construction.
            stop_timeout_seconds: Maximum seconds to wait for capture shutdown.
            monotonic_now: Optional monotonic clock supplier for tests. Used
                to decay the rolling overflow fields on the post-stop
                snapshot (coffee-roaster-mcp#193 review finding).
            session_is_retained: Optional read-only consumer membership capability.
                Called only at admission/history lookup, outside feature locks;
                omitted means current-session-only diagnostic retention.
            background_scoring: #272: score live-capture windows on a worker
                thread so state reads and roaster commands never wait on model
                inference. Detector-paced WAV replay always scores in the poll.
        """
        self._config = config
        self._background_scoring = background_scoring
        # #272: lock order is _inference_lock, then _lock. Inference (the slow
        # model call) runs under _inference_lock only, so a state read or a
        # command that takes _lock never waits on it.
        self._inference_lock = Lock()
        self._scoring_thread: Thread | None = None
        self._scoring_wakeup = Event()
        self._scoring_generation = 0
        # #272: a window the worker scored while the drop landed, handed to the
        # post-drop drain (#191) instead of being discarded.
        self._scored_at_drop: tuple[AudioWindow, FirstCrackWindowObservation, bool] | None = None
        self._observer: FirstCrackObserver | None = None
        self._admitted_observer: tuple[str, int] | None = None
        self._refused_observation: ObservationSnapshot | None = None
        self._capture_cleanup: CaptureCleanup | None = None
        self._capture_cleanup_session_id: str | None = None
        self._capture_cleanup_generation: int | None = None
        self._completed_observation: ObservationSnapshot | None = None
        self._session_is_retained = session_is_retained
        self._event_domain_mapped = event_domain_mapped
        self._observation_history: dict[str, _ObservationHistoryEntry] = {}
        self._observation_model_loader = observation_model_loader or load_observation_model
        self._observation_generation = 0
        self._observation_sink_factory = observation_sink_factory or JsonlObservationSink
        self._audio_pipeline_factory = audio_pipeline_factory or self._build_default_audio_pipeline
        self._detector_adapter_factory = (
            detector_adapter_factory or _build_released_detector_adapter
        )
        self._stop_timeout_seconds = stop_timeout_seconds
        self._monotonic_now = monotonic_now or time.monotonic
        self._lock = RLock()
        # This fence owns only manual live-publication identity. It never
        # guards capture, model, device or filesystem work.
        self._human_mark_publication_lock = Lock()
        self._human_mark_publications: dict[object, tuple[FirstCrackObserver, str, int]] = {}
        self._active_session_id: str | None = None
        self._pipeline: FirstCrackAudioPipeline | None = None
        self._pipeline_session_id: str | None = None
        self._recording_session_id: str | None = None
        self._capture_started_for_session = False
        self._capture_start_failed_for_session = False
        self._capture_teardown_started = False
        self._adapter: FirstCrackDetectorAdapter | None = None
        self._status: FirstCrackRuntimeState = _initial_status(config.first_crack)
        self._reason: str | None = _initial_reason(config.first_crack)
        self._processed_window_count = 0
        self._last_inference_duration_ms = 0.0
        self._max_inference_duration_ms = 0.0
        self._inference_overrun_count = 0
        self._last_capture_snapshot: AudioCaptureSnapshot | None = None
        #: Wall-clock instant `_last_capture_snapshot` was captured from a
        #: LIVE poll (#193 review finding, round 2 — NOT the stop instant:
        #: an aggregate observed from a live poll seconds or minutes before
        #: the actual stop() call is already that much older than "now" the
        #: moment stop happens, and gating decay purely on time-since-STOP
        #: ignored that staleness). Used to decay the rolling "last minute"
        #: overflow fields on `_stopped_capture_snapshot` by the true AGE of
        #: the events that produced the aggregate, not by how long ago
        #: capture stopped — those fields are contractually a trailing-60-
        #: second rolling window (see `AudioCaptureSnapshot`'s docstring),
        #: which must not stay frozen at whatever was true when last polled.
        self._last_capture_snapshot_as_of_monotonic_seconds: float | None = None
        #: Whether inference/draining has been stopped for this session while the
        #: capture worker + recorder keep running (#181). Set at first-crack
        #: detection so the runtime stops draining/detecting but the recording
        #: spans charge→session stop (not charge→FC). The pipeline is finalised
        #: only at ``stop_for_session`` (the real roast end).
        self._inference_stopped = False
        #: Recorder for the session currently being started (#176). Set while the
        #: default pipeline factory runs so the teed WAV is wired into the real
        #: capture pipeline; injected test factories ignore it.
        self._pending_recorder: RoastRecorder | None = None
        #: Annotation-pipeline metadata for the next/current recording (#176). Set
        #: by ``set_recording_metadata`` before the roast; consumed when the
        #: recorder is built at session start. None falls back to session_id / 0.
        self._recording_metadata: RecordingMetadata | None = None
        #: Whether the recorder for the active session was already built (#176). If
        #: ``set_recording_metadata`` arrives after this, the WAV names are already
        #: fixed and the late metadata is rejected with a clear warning.
        self._recorder_built_for_session = False
        #: One-slot mutable box (coffee-roaster-mcp#191) the recorder's
        #: milestones closure reads at close. process_pending_windows_after_drop
        #: writes a recovered SESSION-ELAPSED first-crack timestamp here when a
        #: genuine pre-drop window is classified only after the drop — this
        #: overrides ONLY the sidecar's first_crack milestone, never
        #: session.first_crack_monotonic_seconds or the event timeline. Reset to
        #: a fresh empty box each session so a prior roast's recovery can never
        #: leak into the next one's sidecar.
        self._recovered_first_crack_holder: list[float | None] = []
        self._active_recorder: RoastRecorder | None = None
        self._recording_plan: RecordingArtifactPlan | None = None
        self._capture_evidence = capture_evidence
        self._capture_recorder_generation = 0
        self._trusted_manual_driver_admitted = False
        if config.first_crack.event_authority == "manual":
            try:
                validate_first_crack_authority(config)
            except ConfigError:
                pass
            else:
                coordinator()

    def set_background_scoring(self, *, enabled: bool) -> None:
        """Choose worker-thread scoring for live capture (#272).

        Args:
            enabled: Whether live-capture windows are scored on a worker thread
                instead of inside the state-read poll.
        """
        with self._lock:
            self._background_scoring = enabled

    def set_event_domain_mapped(self, *, event_domain_mapped: bool) -> None:
        """Set the private assembly-time relationship between events and capture."""
        with self._lock:
            if self._active_session_id is not None:
                raise RuntimeError("Clock-domain mapping cannot change during a session.")
            self._event_domain_mapped = event_domain_mapped

    def set_recording_metadata(self, *, origin: str, roast_num: int) -> RecordingMetadata:
        """Store annotation-pipeline metadata for the next roast's recording.

        Call this BEFORE ``start_roast_session``. The recorder reads it when it
        creates the WAVs, naming them ``mic{N}-{origin}-roast{N}.wav`` and writing
        a ``{origin}-roast{N}-session.json`` for the coffee-first-crack-detection
        annotation pipeline. If never called, recording falls back to the session
        id as origin and roast number ``0`` so capture never breaks.

        Ordering matters: the recorder is built at session start, so metadata set
        AFTER the roast has started cannot rename the already-open WAVs. Calling
        it late is therefore non-silent — it logs a clear warning and the late
        metadata is NOT applied (renaming nothing while relabelling the session
        JSON would point the JSON at the wrong WAV files). The stored value is
        still returned so the agent can detect the mismatch.

        Args:
            origin: Bean origin slug (e.g. ``"brazil"``).
            roast_num: 1-based roast number.

        Returns:
            The stored :class:`RecordingMetadata`.

        Raises:
            ValueError: If origin is blank or roast_num is negative.
        """
        normalized_origin = origin.strip()
        if not normalized_origin:
            raise ValueError("origin must not be blank.")
        if roast_num < 0:
            raise ValueError("roast_num must be >= 0.")
        with self._lock:
            if self._recorder_built_for_session:
                _LOGGER.warning(
                    "set_recording_metadata(origin=%r, roast_num=%d) arrived AFTER the "
                    "roast recorder was built; the WAV names are already fixed for the "
                    "active session and this metadata will NOT be applied. Call "
                    "set_recording_metadata BEFORE start_roast_session.",
                    normalized_origin,
                    roast_num,
                )
            self._recording_metadata = RecordingMetadata(
                origin=normalized_origin,
                roast_num=roast_num,
            )
            return self._recording_metadata

    def set_capture_evidence_publisher(self, publisher: CaptureEvidencePublisher) -> None:
        """Attach the static manual-mock evidence publisher before any session starts."""
        with self._lock:
            if self._active_session_id is not None:
                raise RuntimeError("Capture evidence publisher cannot change during a session.")
            self._capture_evidence = publisher

    def admit_trusted_manual_driver(self, *, admission: object) -> None:
        """Admit the already-validated trusted simulation's manual authority."""
        with self._lock:
            if self._active_session_id is not None:
                raise RuntimeError("Manual authority cannot change during a session.")
            validate_first_crack_authority(self._config, manual_driver_admission=admission)
            if admission is not trusted_manual_driver_admission():
                raise ConfigError("Manual first-crack authority is not admitted.")
            self._trusted_manual_driver_admitted = True

    def _build_default_audio_pipeline(self, config: AudioConfig) -> AudioCapturePipeline:
        """Build the real capture pipeline, teeing the pending session recorder."""
        return build_audio_capture_pipeline(config, recorder=self._pending_recorder)

    def _wrap_manual_recorder_for_evidence(
        self, session: RoastSession, recorder: RoastRecorder | None
    ) -> RoastRecorder | None:
        """Attach the optional manual-mock publisher without changing capture wiring."""
        publisher = self._capture_evidence
        if publisher is None or self._config.first_crack.event_authority != "manual":
            return recorder
        devices = self._config.recording.devices or ()
        slot_count = max(1, len(devices))
        if slot_count > 8:
            return recorder
        additional_rate = self._config.recording.sample_rate or self._config.audio.sample_rate
        requested_rates = (self._config.audio.sample_rate,) + (additional_rate,) * (slot_count - 1)
        self._capture_recorder_generation += 1
        generation = self._capture_recorder_generation
        published = publisher.publish_setup(
            session_id=session.id,
            ownership_sequence=session.capture_ownership_sequence,
            recorder_generation=generation,
            requested_rates_hz=requested_rates,
        )
        if not published:
            return recorder
        if recorder is None:
            publisher.publish_recorder_unavailable(
                session_id=session.id,
                ownership_sequence=session.capture_ownership_sequence,
                recorder_generation=generation,
            )
            return None
        try:
            return EvidenceRoastRecorder(
                recorder=recorder,
                publisher=publisher,
                session_id=session.id,
                ownership_sequence=session.capture_ownership_sequence,
                recorder_generation=generation,
                requested_rates_hz=requested_rates,
            )
        except Exception:
            publisher.publish_setup_failure(
                session_id=session.id,
                ownership_sequence=session.capture_ownership_sequence,
                recorder_generation=generation,
            )
            raise

    def _publish_manual_setup_failure(self, session: RoastSession) -> None:
        """Publish an admitted manual-mock setup refusal when no wrapper exists.

        Recorder construction can fail before a recorder object exists.  The
        current owner still needs its exact generation's typed disposition;
        this helper creates no recorder, reservation, or retry path.
        """
        publisher = self._capture_evidence
        if publisher is None or self._config.first_crack.event_authority != "manual":
            return
        devices = self._config.recording.devices or ()
        slot_count = max(1, len(devices))
        if slot_count > 8:
            return
        additional_rate = self._config.recording.sample_rate or self._config.audio.sample_rate
        requested_rates = (self._config.audio.sample_rate,) + (additional_rate,) * (slot_count - 1)
        self._capture_recorder_generation += 1
        generation = self._capture_recorder_generation
        if publisher.publish_setup(
            session_id=session.id,
            ownership_sequence=session.capture_ownership_sequence,
            recorder_generation=generation,
            requested_rates_hz=requested_rates,
        ):
            publisher.publish_setup_failure(
                session_id=session.id,
                ownership_sequence=session.capture_ownership_sequence,
                recorder_generation=generation,
            )

    def start_for_session(self, session: RoastSession) -> FirstCrackRuntimeSnapshot:
        """Start or prepare first-crack detection for a roast session."""
        if self._config.first_crack.event_authority not in {"automatic", "manual"}:
            with self._lock:
                self._active_session_id = session.id
                self._status = "unavailable"
                self._reason = "first_crack_authority_not_admitted"
                return self.snapshot()
        if self._config.first_crack.event_authority == "manual":
            return self._start_observer(session)
        with self._lock:
            self._stop_locked(reason="new roast session")
            self._active_session_id = session.id
            self._processed_window_count = 0
            self._last_inference_duration_ms = 0.0
            self._max_inference_duration_ms = 0.0
            self._inference_overrun_count = 0
            self._inference_stopped = False
            self._last_capture_snapshot = None
            self._last_capture_snapshot_as_of_monotonic_seconds = None
            self._capture_started_for_session = False
            self._capture_start_failed_for_session = False
            self._capture_teardown_started = False
            # Fresh empty box every session (#191): a prior roast's recovered
            # milestone must never leak into this one's sidecar.
            self._recovered_first_crack_holder = []

            if self._config.first_crack.mode != "audio":
                self._status = _initial_status(self._config.first_crack)
                self._reason = _initial_reason(self._config.first_crack)
                return self.snapshot()

            self._status = "pending"
            self._reason = "Audio first-crack detection is prepared for this session."
            self._active_recorder = None
            self._recording_plan = None
            recorder = build_session_recorder(
                self._config,
                session,
                metadata=self._recording_metadata,
                recovered_first_crack_holder=self._recovered_first_crack_holder,
                event_domain_mapped=self._event_domain_mapped,
            )
            recorder = self._wrap_manual_recorder_for_evidence(session, recorder)
            self._active_recorder = recorder
            self._recording_plan = plan_session_recording_artifacts(
                self._config, session, self._recording_metadata
            )
            self._pending_recorder = recorder
            # Once the recorder exists the WAV names are fixed; a later
            # set_recording_metadata for this session is rejected with a warning.
            self._recorder_built_for_session = recorder is not None
            try:
                adapter = self._detector_adapter_factory(self._config.first_crack)
                pipeline = self._audio_pipeline_factory(self._config.audio)
                self._last_capture_snapshot = pipeline.start()
                self._capture_started_for_session = True
            except ArtifactResolutionError as exc:
                self._status = "unavailable"
                self._reason = f"First-crack detector artifacts are unavailable: {exc}"
                self._adapter = None
                self._pipeline = None
                return self.snapshot()
            except (AudioCaptureError, FirstCrackDetectorError) as exc:
                self._status = "unavailable"
                self._reason = f"Audio first-crack detection is unavailable: {exc}"
                self._adapter = None
                self._pipeline = None
                self._capture_start_failed_for_session = True
                return self.snapshot()
            except Exception as exc:  # noqa: BLE001 - dependency backends vary.
                self._status = "unavailable"
                self._reason = (
                    "Audio first-crack detection could not be prepared: "
                    f"{type(exc).__name__}: {exc}"
                )
                self._adapter = None
                self._pipeline = None
                self._capture_start_failed_for_session = True
                return self.snapshot()
            finally:
                # The recorder is consumed by the pipeline factory; clear the
                # session-scoped handle so it never leaks into the next start.
                self._pending_recorder = None

            self._adapter = adapter
            self._pipeline = pipeline
            return self.snapshot()

    def _start_observer(self, session: RoastSession) -> FirstCrackRuntimeSnapshot:
        # No model load or inference occurs under this runtime lock.
        retained = self._prune_observation_history(session.id)
        with self._lock:
            with self._human_mark_publication_lock:
                self._human_mark_publications.clear()
            self._remember_observation_locked(retained)
            if self._observer is not None and self._observer.session_id != session.id:
                self._observer.invalidate()
            self._active_session_id = session.id
            # Projection state belongs to this newly selected session, even
            # when an older capture/recorder must remain owned until reaped.
            self._last_capture_snapshot = None
            self._last_capture_snapshot_as_of_monotonic_seconds = None
            self._processed_window_count = 0
            self._last_inference_duration_ms = 0.0
            self._max_inference_duration_ms = 0.0
            self._inference_overrun_count = 0
            self._inference_stopped = False
            self._capture_started_for_session = False
            self._capture_start_failed_for_session = False
            self._capture_teardown_started = False
            self._recorder_built_for_session = False
            self._completed_observation = None
            self._refused_observation = None
            self._admitted_observer = None
            try:
                # Preserve the closed refusal projection whenever the actual
                # settings are representable; never invent valid defaults.
                self._refused_observation = ObservationSnapshot(
                    observer_state="not_admitted",
                    identity=configured_identity(self._config.first_crack),
                    settings=observation_settings(self._config),
                    first_confirmation=absent(),
                    frozen_summary=absent(),
                    durability="pending",
                    worker_reaped=False,
                )
                validate_first_crack_authority(
                    self._config,
                    manual_driver_admission=(
                        trusted_manual_driver_admission()
                        if self._trusted_manual_driver_admitted
                        else None
                    ),
                )
                ClockMapping(
                    session_origin=session.monotonic_start, session_utc=session.created_at_utc
                )
            except (ConfigError, ValidationError, TypeError, ValueError):
                self._status = "unavailable"
                self._reason = "manual_authority_not_admitted"
                return self.snapshot()
            token = object()
            if not coordinator().reserve(token):
                self._status = "unavailable"
                self._reason = "previous_observer_not_reaped"
                return self.snapshot()
            if self._pipeline is not None and not self._pipeline.shutdown_confirmed:
                coordinator().release(token)
                self._status = "unavailable"
                self._reason = "previous_capture_not_released"
                return self.snapshot()
            self._active_session_id = session.id
            self._observation_generation += 1
            self._recovered_first_crack_holder = []
            self._active_recorder = None
            self._recording_plan = None
            self._recording_session_id = None
            self._capture_start_failed_for_session = False
            pipeline: FirstCrackAudioPipeline | None = None
            recorder: RoastRecorder | None = None
            observer: FirstCrackObserver | None = None
            self._capture_cleanup = None
            self._capture_cleanup_session_id = None
            self._capture_cleanup_generation = None
            try:
                recorder = build_session_recorder(
                    self._config,
                    session,
                    metadata=self._recording_metadata,
                    recovered_first_crack_holder=self._recovered_first_crack_holder,
                    event_domain_mapped=self._event_domain_mapped,
                )
                recorder = self._wrap_manual_recorder_for_evidence(session, recorder)
                self._active_recorder = recorder
                self._recording_session_id = session.id
                self._recording_plan = plan_session_recording_artifacts(
                    self._config, session, self._recording_metadata
                )
                self._pending_recorder = recorder
                self._recorder_built_for_session = recorder is not None
                pipeline = self._audio_pipeline_factory(self._config.audio)
                self._pipeline = pipeline
                self._pipeline_session_id = session.id
                self._last_capture_snapshot = pipeline.start()
                self._capture_started_for_session = True
                log_dir = (
                    session.log_writer.log_dir
                    if session.log_writer is not None
                    else self._config.logging.log_dir / "roasts" / session.id
                )
                observer = FirstCrackObserver(
                    config=self._config,
                    session_id=session.id,
                    generation=self._observation_generation,
                    session_origin=session.monotonic_start,
                    session_utc=session.created_at_utc,
                    recording_origin=recorder.started_monotonic_seconds
                    if recorder is not None
                    else None,
                    pipeline=pipeline,
                    loader=self._observation_model_loader,
                    sink_factory=self._observation_sink_factory,
                    log_dir=log_dir,
                    monotonic_now=self._monotonic_now,
                    stop_timeout_seconds=self._stop_timeout_seconds,
                    recording_origin_reader=(lambda: recorder.started_monotonic_seconds)
                    if recorder is not None
                    else None,
                    event_domain_mapped=self._event_domain_mapped,
                )
                # Boundary producers are deliberately able to find this observer
                # before worker admission. The runtime admission proof below is
                # set only after the real worker start succeeds.
                self._observer = observer
                self._status = "pending"
                self._reason = (
                    "Human first crack is authoritative; model observations are diagnostic only."
                )
                if not observer.start(token):
                    raise RuntimeError("Observation worker could not acquire its reservation.")
                self._admitted_observer = (session.id, self._observation_generation)
            except Exception:  # noqa: BLE001 - no fall back to automatic authority.
                # An observer whose worker did not start is deliberately not
                # admitted, but remains the exact lifecycle-close target for
                # truthful failed-Start cleanup.
                if observer is not None:
                    self._observer = observer
                if isinstance(recorder, EvidenceRoastRecorder):
                    recorder.publish_setup_failure()
                else:
                    self._publish_manual_setup_failure(session)
                self._status = "unavailable"
                self._reason = "manual_observation_capture_unavailable"
                self._capture_start_failed_for_session = True
                if observer is not None and observer.worker_running:
                    observer.close(cutoff=None, reason="capture_setup_failed")
                elif pipeline is not None or recorder is not None:
                    cleanup = CaptureCleanup(pipeline, recorder, self._stop_timeout_seconds)
                    self._capture_cleanup = cleanup
                    self._capture_cleanup_session_id = session.id
                    self._capture_cleanup_generation = self._observation_generation
                    try:
                        cleanup.start(token, observer)
                    except Exception:  # noqa: BLE001 - unresolved slot remains owned.
                        self._reason = "capture_cleanup_unavailable"
                else:
                    coordinator().release(token)
            finally:
                self._pending_recorder = None
            return self.snapshot()

    def _prune_observation_history(self, requested_id: str) -> set[str]:
        """Ask the owning consumer about lifetime outside every feature lock."""
        predicate = self._session_is_retained
        with self._lock:
            entries = tuple(self._observation_history.items())
            candidates = {sid for sid, _entry in entries}
            if self._active_session_id is not None:
                candidates.add(self._active_session_id)
        candidates.add(requested_id)
        retained: set[str] = (
            set() if predicate is None else {sid for sid in candidates if predicate(sid)}
        )
        compacted: list[tuple[str, _ObservationHistoryEntry, ObservationSnapshot]] = []
        for sid, entry in entries:
            owner = entry.observer or entry.cleanup
            if sid in retained and owner is not None and owner.reaped.is_set():
                snapshot = self._history_entry_snapshot(sid, entry)
                if snapshot is not None and snapshot.worker_reaped:
                    compacted.append((sid, entry, snapshot))
        with self._lock:
            for sid in candidates - retained:
                self._observation_history.pop(sid, None)
            for sid, entry, snapshot in compacted:
                if self._observation_history.get(sid) is entry:
                    self._observation_history[sid] = _ObservationHistoryEntry(
                        generation=entry.generation, snapshot=snapshot
                    )
        return retained

    @staticmethod
    def _history_entry_snapshot(
        session_id: str, entry: _ObservationHistoryEntry
    ) -> ObservationSnapshot | None:
        if entry.observer is not None:
            if (
                entry.observer.session_id != session_id
                or entry.observer.generation != entry.generation
            ):
                return None
            return entry.observer.snapshot()
        if entry.cleanup is not None:
            reaped = entry.cleanup.reaped.is_set()
            return entry.snapshot.model_copy(
                update=dict(
                    observer_state="unavailable" if reaped else "incomplete",
                    worker_reaped=reaped,
                    durability="failed",
                )
            )
        return entry.snapshot

    def _remember_observation_locked(self, retained: set[str]) -> None:
        session_id = self._active_session_id
        if session_id is None or session_id not in retained:
            return
        snapshot = self._observation_snapshot()
        if snapshot is None:
            return
        observer = self._observer
        if observer is not None and observer.session_id != session_id:
            observer = None
        cleanup = (
            self._capture_cleanup
            if self._capture_cleanup_session_id == session_id
            and self._capture_cleanup_generation == self._observation_generation
            else None
        )
        self._observation_history[session_id] = _ObservationHistoryEntry(
            generation=self._observation_generation,
            snapshot=snapshot,
            observer=observer if not snapshot.worker_reaped and cleanup is None else None,
            cleanup=cleanup if not snapshot.worker_reaped else None,
        )

    def observation_for_session(self, session_id: str) -> ObservationSnapshot | None:
        """Read one retained diagnostic generation without capture/model/file I/O.

        The injected consumer membership capability is called only here and at
        admission, outside feature locks. Without it, only the current session
        is available; there is no unbounded historical fallback.

        Args:
            session_id: The exact canonical session requested by the consumer.

        Returns:
            Its own typed observation while retained, otherwise None.
        """
        if self._config.first_crack.event_authority != "manual":
            return None
        retained = self._prune_observation_history(session_id)
        with self._lock:
            if self._session_is_retained is not None and session_id not in retained:
                return None
            if session_id == self._active_session_id:
                return self._observation_snapshot()
            entry = self._observation_history.get(session_id)
        if entry is None:
            return None
        snapshot = self._history_entry_snapshot(session_id, entry)
        if snapshot is None:
            return None
        if snapshot.worker_reaped and (entry.observer is not None or entry.cleanup is not None):
            with self._lock:
                if self._observation_history.get(session_id) is entry:
                    self._observation_history[session_id] = _ObservationHistoryEntry(
                        generation=entry.generation, snapshot=snapshot
                    )
        return snapshot

    def _observation_snapshot(self) -> ObservationSnapshot | None:
        cleanup = self._capture_cleanup
        if (
            cleanup is not None
            and self._refused_observation is not None
            and self._capture_cleanup_session_id == self._active_session_id
            and self._capture_cleanup_generation == self._observation_generation
        ):
            return self._refused_observation.model_copy(
                update=dict(
                    observer_state="unavailable" if cleanup.reaped.is_set() else "incomplete",
                    worker_reaped=cleanup.reaped.is_set(),
                    durability="failed",
                )
            )
        if self._observer is not None and self._observer.session_id == self._active_session_id:
            return self._observer.snapshot()
        return self._completed_observation or self._refused_observation

    def capture_human_mark_publication(self, session: RoastSession) -> object | None:
        """Capture one inert observer/session/generation publication claim."""
        with self._human_mark_publication_lock:
            observer = self._observer
            if (
                observer is None
                or observer.session_id != session.id
                or self._admitted_observer != (session.id, observer.generation)
            ):
                return None
            token = object()
            self._human_mark_publications[token] = (observer, session.id, observer.generation)
            return token

    def revoke_human_mark_publication(self, session: RoastSession) -> None:
        """Revoke pending manual claims before a lifecycle endpoint can win."""
        with self._human_mark_publication_lock:
            self._human_mark_publications = {
                token: claim
                for token, claim in self._human_mark_publications.items()
                if claim[1] != session.id
            }

    def discard_human_mark_publication(self, publication_token: object | None) -> None:
        """Discard one unused captured claim without touching another attempt."""
        if publication_token is None:
            return
        with self._human_mark_publication_lock:
            self._human_mark_publications.pop(publication_token, None)

    def notify_human_mark(
        self,
        session: RoastSession,
        *,
        publication_token: object | None = None,
        allow_human: bool = True,
    ) -> None:
        """Publish accepted canonical boundaries without waiting for the model."""
        if publication_token is not None:
            with self._human_mark_publication_lock:
                claim = self._human_mark_publications.pop(publication_token, None)
                if claim is None:
                    return
                observer, session_id, generation = claim
                if (
                    observer is not self._observer
                    or session_id != session.id
                    or generation != observer.generation
                ):
                    return
                observer.update_boundaries(
                    charge_at=None
                    if session.beans_added_monotonic_seconds is None
                    else session.monotonic_start + session.beans_added_monotonic_seconds,
                    human_at=None
                    if session.first_crack_monotonic_seconds is None
                    else session.monotonic_start + session.first_crack_monotonic_seconds,
                )
            return
        observer = self._observer
        if observer is not None and observer.session_id == session.id:
            observer.update_boundaries(
                charge_at=None
                if session.beans_added_monotonic_seconds is None
                else session.monotonic_start + session.beans_added_monotonic_seconds,
                human_at=None
                if not allow_human or session.first_crack_monotonic_seconds is None
                else session.monotonic_start + session.first_crack_monotonic_seconds,
            )

    def close_observation(
        self,
        session: RoastSession,
        *,
        reason: str,
        cutoff_monotonic_seconds: float | None = None,
    ) -> None:
        """Close observation with an accepted event cutoff, when one exists."""
        self.revoke_human_mark_publication(session)
        observer = self._observer
        if observer is not None and observer.session_id == session.id:
            cutoff = cutoff_monotonic_seconds
            if cutoff is None and session.beans_dropped_monotonic_seconds is not None:
                cutoff = session.monotonic_start + session.beans_dropped_monotonic_seconds
            observer.close(cutoff=cutoff, reason=reason.replace(" ", "_"))

    def begin_observation_boundary(self, session: RoastSession, *, reason: str) -> object | None:
        """Open a manual-observation fence after a driver call returns."""
        observer = self._observer
        if (
            self._config.first_crack.event_authority != "manual"
            or observer is None
            or observer.session_id != session.id
        ):
            return None
        ticket = object()
        observer.open_boundary(ticket, reason=reason.replace(" ", "_"))
        return ticket

    def resolve_observation_boundary(
        self, session: RoastSession, ticket: object | None, *, cutoff_monotonic_seconds: float
    ) -> None:
        """Resolve a manual boundary using its own accepted canonical event."""
        # A resolved Drop is the endpoint for a not-yet-notified manual mark.
        # Serialize its claim revocation with notification itself: notification
        # may win only when it consumed the claim before this endpoint, while a
        # held notification cannot latch the observer after the cutoff.
        with self._human_mark_publication_lock:
            self._human_mark_publications = {
                token: claim
                for token, claim in self._human_mark_publications.items()
                if claim[1] != session.id
            }
            observer = self._observer
            if ticket is not None and observer is not None and observer.session_id == session.id:
                observer.resolve_boundary(ticket, cutoff=cutoff_monotonic_seconds)

    def freeze_observation_boundary(
        self, session: RoastSession, ticket: object | None, *, reason: str
    ) -> None:
        """Freeze an unresolved manual boundary without inventing an event time."""
        observer = self._observer
        if ticket is not None and observer is not None and observer.session_id == session.id:
            observer.freeze_pending_boundary(ticket, reason=reason.replace(" ", "_"))

    def process_available_windows(
        self,
        *,
        session_store: RoastSessionStore,
        session: RoastSession,
    ) -> FirstCrackRuntimeSnapshot:
        """Process queued detector windows for the owning active roast session.

        #272: with background scoring on and live capture, this never runs
        inference itself. It makes sure the scoring worker is running and
        returns the current snapshot, so a state read never waits on the model.
        Detector-paced WAV replay, and runtimes built without background
        scoring, score in this call as before.
        """
        if self._config.first_crack.event_authority == "manual":
            # Periodic foreground processing may propagate charge, but cannot
            # bypass the exact one-shot human-mark publication claim.
            self.notify_human_mark(session, allow_human=False)
            return self.snapshot()
        if self._background_scoring and not _uses_detector_paced_wav_replay(self._config.audio):
            self._ensure_scoring_worker(session_store=session_store, session=session)
            return self.snapshot()
        replay = _uses_detector_paced_wav_replay(self._config.audio)
        scored = 0
        evidence_scored = 0
        while True:
            if replay and scored >= 1:
                break
            marked = _operator_marked_first_crack(session)
            if marked and evidence_scored >= _OPERATOR_MARK_EVIDENCE_DRAIN_LIMIT:
                # #269: bound the evidence scoring done inside one poll.
                break
            if not self._score_one_window(session_store=session_store, session=session):
                break
            scored += 1
            if marked:
                evidence_scored += 1
        return self.snapshot()

    def _ensure_scoring_worker(
        self,
        *,
        session_store: RoastSessionStore,
        session: RoastSession,
    ) -> None:
        """Start (or wake) the background scoring worker for a session (#272).

        Args:
            session_store: Authoritative session store the worker writes to.
            session: Active session whose windows the worker scores.
        """
        with self._lock:
            if not self._can_process_locked(session):
                return
            thread = self._scoring_thread
            if thread is not None and thread.is_alive():
                self._scoring_wakeup.set()
                return
            worker = Thread(
                target=self._run_scoring_worker,
                kwargs={
                    "session_store": session_store,
                    "session": session,
                    "generation": self._scoring_generation,
                },
                name="first-crack-scoring",
                daemon=True,
            )
            self._scoring_thread = worker
            worker.start()

    def _run_scoring_worker(
        self,
        *,
        session_store: RoastSessionStore,
        session: RoastSession,
        generation: int,
    ) -> None:
        """Score queued windows until the session or its scoring ends (#272).

        Args:
            session_store: Authoritative session store for observations.
            session: Session whose windows are scored.
            generation: Scoring generation this worker belongs to; a stop bumps
                it, so a worker outliving its session exits without writing.
        """
        try:
            while True:
                with self._lock:
                    if generation != self._scoring_generation or not self._can_process_locked(
                        session
                    ):
                        return
                if self._score_one_window(
                    session_store=session_store, session=session, worker_generation=generation
                ):
                    continue
                self._scoring_wakeup.wait(timeout=_SCORING_IDLE_WAIT_SECONDS)
                self._scoring_wakeup.clear()
        except Exception as exc:  # noqa: BLE001 - fail closed like the in-poll path.
            with self._lock:
                if generation == self._scoring_generation and self._status == "pending":
                    self._mark_faulted_locked(
                        f"First-crack scoring failed: {type(exc).__name__}: {exc}"
                    )
        finally:
            with self._lock:
                if self._scoring_thread is not None and generation == self._scoring_generation:
                    self._scoring_thread = None

    def _score_one_window(
        self,
        *,
        session_store: RoastSessionStore,
        session: RoastSession,
        worker_generation: int | None = None,
    ) -> bool:
        """Drain, score and apply at most one window (#272).

        The window is drained and the result applied under the state lock; the
        model call in between holds only the inference lock. A result that
        comes back after the session stopped, the scoring generation moved on,
        or processing was otherwise gated off is discarded unwritten.

        A result that comes back after the drop is handed to the post-drop drain
        (#191) instead, which applies its own pre-drop rules to it.

        Args:
            session_store: Authoritative session store for observations.
            session: Session the window belongs to.
            worker_generation: The calling worker's generation, if any; a stale
                worker drains nothing.

        Returns:
            Whether scoring may continue: a window was applied, or a gated
            window was skipped.
        """
        with self._inference_lock:
            with self._lock:
                if worker_generation is not None and worker_generation != self._scoring_generation:
                    return False
                if not self._can_process_locked(session):
                    return False
                pipeline = self._pipeline
                adapter = self._adapter
                if pipeline is None or adapter is None:  # pragma: no cover - defensive
                    # _can_process_locked requires status "pending", and every
                    # start path that leaves these None sets "unavailable".
                    return False
                capture_snapshot = pipeline.snapshot()
                self._last_capture_snapshot = capture_snapshot
                if capture_snapshot.latest_error is not None:
                    self._mark_faulted_locked(
                        f"Audio capture failed: {capture_snapshot.latest_error}"
                    )
                    return False
                windows = pipeline.drain_windows(max_windows=1)
                if not windows:
                    return False
                window = windows[0]
                marked = _operator_marked_first_crack(session)
                if marked and not (
                    session.active and session.phase == "development"
                ):  # pragma: no cover - defensive
                    # #269: evidence only in development, so drop clatter never
                    # counts. _can_process_locked already requires this for a
                    # marked session; kept in case that gate ever widens.
                    return False
                generation = self._scoring_generation
                self._processed_window_count += 1
            started_at = self._monotonic_now()
            observation: FirstCrackWindowObservation | None = None
            failure: Exception | None = None
            try:
                if marked:
                    beans_added = session.beans_added_monotonic_seconds
                    observation = adapter.process_window_observed(
                        window,
                        earliest_eligible_monotonic_seconds=(
                            None if beans_added is None else session.monotonic_start + beans_added
                        ),
                    )
                else:
                    observation = observe_first_crack_window(
                        config=self._config.first_crack,
                        adapter=adapter,
                        session=session,
                        window=window,
                    )
            except Exception as exc:  # noqa: BLE001 - detector backends vary.
                failure = exc
            with self._lock:
                if generation != self._scoring_generation:
                    # A retired worker never touches the next session's metrics.
                    return False
                self._record_inference_duration_locked(started_at)
                if not self._can_process_locked(session):
                    if (
                        failure is None
                        and observation is not None
                        and not marked
                        and self._can_process_after_drop_locked(session)
                    ):
                        # #272 review: the drop landed while this window was
                        # being scored. The post-drop drain (waiting on the
                        # inference lock) applies #191's rules to it.
                        self._scored_at_drop = (window, observation, False)
                    return False
                if failure is not None:
                    self._handle_scoring_failure_locked(session_store, session, failure)
                    return False
                if observation is None:
                    # A gated window (for example pre-charge) is skipped, and
                    # draining carries on as before.
                    return True
                try:
                    if marked:
                        return self._apply_evidence_locked(session_store, session, observation)
                    return self._apply_observation_locked(
                        session_store, session, window, observation
                    )
                except SessionLifecycleError as exc:
                    if not marked and self._can_process_after_drop_locked(session):
                        # #272 (Codex P2): the drop completed while this window's
                        # result was being written (the observation row and the
                        # detection are separate store writes). Hand it to the
                        # post-drop drain (#191) rather than fault.
                        self._scored_at_drop = (window, observation, True)
                        return False
                    self._handle_scoring_failure_locked(session_store, session, exc)
                    return False
                except Exception as exc:  # noqa: BLE001 - same handling as the model call.
                    self._handle_scoring_failure_locked(session_store, session, exc)
                    return False

    def _apply_observation_locked(
        self,
        session_store: RoastSessionStore,
        session: RoastSession,
        window: AudioWindow,
        observation: FirstCrackWindowObservation,
    ) -> bool:
        """Record a scored window and handle a confirmation (#272).

        Args:
            session_store: Authoritative session store.
            session: Session the window belongs to.
            window: The scored window.
            observation: Its observation.

        Returns:
            Whether scoring may continue (False once first crack is recorded).
        """
        result = apply_first_crack_window_observation(
            session_store=session_store,
            session=session,
            window=window,
            observation=observation,
            allow_future_timeline=_uses_detector_paced_wav_replay(self._config.audio),
        )
        if result is None:
            return True
        self._status = "detected"
        # #269: an operator mark that lands while this window is being scored
        # returns the existing manual event here.
        self._reason = (
            _OPERATOR_MARK_CONFIRMED_REASON
            if _operator_marked_first_crack(session)
            else "First crack was recorded by audio detection."
        )
        # #181: stop ONLY inference/draining at first crack; capture and the
        # recorder keep running to the session stop.
        self._inference_stopped = True
        return False

    def _apply_evidence_locked(
        self,
        session_store: RoastSessionStore,
        session: RoastSession,
        observation: FirstCrackWindowObservation,
    ) -> bool:
        """Record a post-mark window as evidence only (#269, #272).

        Args:
            session_store: Authoritative session store.
            session: Session whose first crack the operator marked.
            observation: The scored window's observation.

        Returns:
            Whether scoring may continue (False once the model confirms).
        """
        event = observation.event
        try:
            session_store.record_first_crack_window_observation(
                session,
                window_sequence_number=observation.window_sequence_number,
                confidence=observation.confidence,
                positive_window_count=observation.positive_window_count,
                confirmed=observation.confirmed,
                fc_status=observation.fc_status,
                model_onset_session_seconds=(
                    None
                    if event is None
                    else round(event.detected_at_monotonic_seconds - session.monotonic_start, 6)
                ),
                model_confirmed_session_seconds=(
                    None
                    if event is None
                    else round(event.confirmed_at_monotonic_seconds - session.monotonic_start, 6)
                ),
            )
        except SessionLifecycleError:
            # The session is ending; its own stop finalises capture. Stop
            # scoring rather than fault and cut the recording.
            self._inference_stopped = True
            return False
        if observation.confirmed:
            self._status = "detected"
            self._reason = _OPERATOR_MARK_CONFIRMED_REASON
            self._inference_stopped = True
            return False
        return True

    def _handle_scoring_failure_locked(
        self,
        session_store: RoastSessionStore,
        session: RoastSession,
        exc: Exception,
    ) -> None:
        """Apply the in-poll path's failure handling to a scoring failure.

        Args:
            session_store: Authoritative session store.
            session: Session being scored.
            exc: The failure from the model call or the session write.
        """
        if isinstance(exc, SessionLifecycleError):
            if session_store.finalisation_blocks_session(
                session.id
            ) or session_store.has_pending_normal_drop_persistence(session):
                # A finalisation or an exact drop owns the session log; the
                # window is skipped and capture and the recording keep running
                # (#272 review: the worker can now interleave with a drop).
                return
            self._mark_faulted_locked(f"First-crack detection failed: {exc}")
        elif isinstance(exc, AudioCaptureError):
            self._mark_faulted_locked(f"First-crack detection failed: {exc}")
        elif _operator_marked_first_crack(session):
            # #269: a mark that landed while this window was being scored makes
            # the verdict evidence only; keep recording.
            self._stop_evidence_scoring_locked(exc)
        elif isinstance(exc, FirstCrackDetectorError):
            self._mark_faulted_locked(f"First-crack detection failed: {exc}")
        else:
            self._mark_faulted_locked(f"First-crack detection failed: {type(exc).__name__}: {exc}")

    def process_pending_windows_after_drop(
        self,
        *,
        session_store: RoastSessionStore,
        session: RoastSession,
    ) -> FirstCrackRuntimeSnapshot:
        """Classify queued PRE-drop windows after `beans_dropped` was recorded,
        recovering a straggler crack into the RECORDING's milestone only.

        coffee-roaster-mcp#191: a first-crack-confirming window can be captured
        but not yet drained by the poll cadence when an operator/agent-triggered
        `drop_beans` fires. Draining BEFORE the drop (the naive fix) runs
        detector inference synchronously ahead of the driver's drop command —
        delaying a safety-relevant hardware action, which is the wrong trade.
        This method is the safe alternative: call it AFTER `beans_dropped` is
        already recorded and the driver drop already issued, so inference never
        blocks the drop.

        Deliberately does NOT call `integrate_first_crack_window_with_session`
        or write `session.first_crack_monotonic_seconds` / a
        `first_crack_detected` timeline event. The session's own phase-ordered
        event transitions (`_ALLOWED_PHASES_BY_EVENT` in session.py) correctly
        refuse a first-crack event once phase is "dropped" — recording one
        there would put the CONTROL timeline out of causal order (nothing can
        act on a crack classified after the roast already ended) for zero
        control value. Instead, this writes the recovered timestamp into
        `_recovered_first_crack_holder`, which ONLY the recorder's sidecar
        milestone reads at close (see `build_session_recorder`). The session
        event log and the recording sidecar are different contracts: the
        session log is the causal control record, the sidecar milestone is
        annotation metadata for the offline dataset/Label Studio pipeline,
        where the crack's true position in the WAV is the entire point.

        The exemption is bound on the window's END time (started + duration),
        NOT its start time: the drop itself is acoustically crack-like (beans
        cascading into the cooling tray is a burst of sharp transients — the
        detector's known false-positive class). A window whose capture START
        predates the drop but whose tail STRADDLES it could contain drop
        clatter and confirm a phantom crack, which would poison the
        ANNOTATION dataset even worse than the control timeline — it becomes
        a training label. A genuinely lost pre-drop window — the case #191
        actually reports — is a COMPLETE window that finished capturing
        before the drop and was simply sitting undrained in the queue, so its
        end time is already ≤ the drop timestamp by construction; the
        end-time bound keeps that case while rejecting anything that overlaps
        the drop.

        Args:
            session_store: Authoritative one-session mutation boundary (used
                only for the phase-independent observability write, never the
                timeline).
            session: The session `beans_dropped` was just recorded on. Must have
                `beans_dropped_monotonic_seconds` set (the caller records the
                drop event before calling this).

        Returns:
            The resulting runtime snapshot.
        """
        if self._config.first_crack.event_authority == "manual":
            self.close_observation(session, reason="beans_dropped")
            return self.snapshot()
        # #272 (Codex P1): decide the no-op cases before waiting on an in-flight
        # model call, so an ineligible drop (for example after an operator
        # mark) never blocks the caller's event loop. The stash only matters
        # when the session is eligible, and eligibility rechecks below.
        with self._lock:
            if not self._can_process_after_drop_locked(session) or _uses_detector_paced_wav_replay(
                self._config.audio
            ):
                return self.snapshot()
        # Lock order is _inference_lock then _lock; this path calls the model.
        with self._inference_lock, self._lock:
            if not self._can_process_after_drop_locked(session):
                return self.snapshot()
            # Detector-paced WAV replay drives windows one at a time on its own
            # deterministic clock for test/replay use, not a live drop race —
            # #191's post-drop drain is a live-roast (realtime capture) concern.
            if _uses_detector_paced_wav_replay(self._config.audio):
                return self.snapshot()

            pipeline = self._pipeline
            adapter = self._adapter
            if pipeline is None or adapter is None:  # pragma: no cover - defensive
                # _can_process_after_drop_locked already requires status ==
                # "pending", and every start_for_session path that leaves
                # pipeline/adapter None also sets status to "unavailable" —
                # so this is unreachable today; kept as a narrowing guard in
                # case that invariant ever changes.
                return self.snapshot()

            drop_monotonic_seconds = session.beans_dropped_monotonic_seconds
            if drop_monotonic_seconds is None:
                return self.snapshot()
            # AudioWindow timestamps are ABSOLUTE monotonic (the capture
            # pipeline's own clock); session milestones are SESSION-elapsed.
            # Rebase the drop cutoff into the absolute domain once, the same
            # transform the session store applies in reverse for FC detection
            # (session.py's _detected_elapsed_seconds).
            drop_cutoff_absolute = session.monotonic_start + drop_monotonic_seconds
            # coffee-roaster-mcp#192: bound the OTHER end too. A window whose
            # capture started before beans_added must never join the
            # adapter's confirmation-window candidates here either — the
            # live path (integrate_first_crack_window_with_session) applies
            # the same cutoff, but this drain loop calls the adapter
            # directly and would otherwise let a pre-charge candidate
            # (empty-drum rattle, charge pour) seed a recovered milestone
            # once combined with a genuine post-charge confirming window.
            beans_added_monotonic_seconds = session.beans_added_monotonic_seconds
            earliest_eligible_absolute = (
                None
                if beans_added_monotonic_seconds is None
                else session.monotonic_start + beans_added_monotonic_seconds
            )

            try:
                stashed = self._scored_at_drop
                self._scored_at_drop = None
                if stashed is not None:
                    stashed_window, stashed_observation, row_recorded = stashed
                    if (
                        stashed_window.started_at_monotonic_seconds
                        + stashed_window.duration_seconds
                        < drop_cutoff_absolute
                        and self._apply_after_drop_observation_locked(
                            session_store,
                            session,
                            stashed_observation,
                            drop_cutoff_absolute,
                            record_row=not row_recorded,
                        )
                    ):
                        return self.snapshot()
                for window in pipeline.drain_windows():
                    window_end_absolute = (
                        window.started_at_monotonic_seconds + window.duration_seconds
                    )
                    if window_end_absolute >= drop_cutoff_absolute:
                        # Straddles, ends exactly at, or postdates the drop:
                        # its tail may contain drop-clatter transients (a known
                        # false-positive class) or genuine cooling-phase audio.
                        # The boundary tie is rejected too — err toward safety
                        # rather than assume a same-instant end truly missed
                        # the drop noise. Skip it — only a window that finished
                        # capturing strictly before the drop is eligible for
                        # the post-drop exemption.
                        continue
                    self._processed_window_count += 1
                    observation = self._time_adapter_call_locked(
                        lambda window=window: adapter.process_window_observed(
                            window,
                            earliest_eligible_monotonic_seconds=earliest_eligible_absolute,
                        )
                    )
                    if self._apply_after_drop_observation_locked(
                        session_store, session, observation, drop_cutoff_absolute
                    ):
                        break
            except (AudioCaptureError, FirstCrackDetectorError, SessionLifecycleError) as exc:
                self._mark_faulted_locked(f"First-crack detection failed: {exc}")
            except Exception as exc:  # noqa: BLE001 - detector backends vary.
                self._mark_faulted_locked(
                    f"First-crack detection failed: {type(exc).__name__}: {exc}"
                )

            return self.snapshot()

    def _apply_after_drop_observation_locked(
        self,
        session_store: RoastSessionStore,
        session: RoastSession,
        observation: FirstCrackWindowObservation,
        drop_cutoff_absolute: float,
        *,
        record_row: bool = True,
    ) -> bool:
        """Record a pre-drop window scored after the drop (#191, #272).

        Writes the observation row and, on a confirmation, the recovered
        recording milestone only, never a timeline event.

        Args:
            session_store: Authoritative session store.
            session: The dropped session.
            observation: The pre-drop window's observation.
            drop_cutoff_absolute: The drop instant on the capture clock.
            record_row: Whether to write the observation row; ``False`` when
                the worker already wrote it before the drop refused the rest.

        Returns:
            Whether first crack was recovered (scoring then stops).
        """
        if record_row:
            session_store.record_first_crack_window_observation(
                session,
                window_sequence_number=observation.window_sequence_number,
                confidence=observation.confidence,
                positive_window_count=observation.positive_window_count,
                confirmed=observation.confirmed,
                fc_status=observation.fc_status,
            )
        detection_event = observation.event
        if detection_event is None:
            return False
        # Recovered SESSION-ELAPSED first-crack timestamp: the
        # detector's backdated crack onset is absolute monotonic
        # (same domain as AudioWindow), so rebase it the same way
        # every other session milestone is stored.
        recovered_session_elapsed = round(
            detection_event.detected_at_monotonic_seconds - session.monotonic_start,
            6,
        )
        self._recovered_first_crack_holder.clear()
        self._recovered_first_crack_holder.append(recovered_session_elapsed)
        recording_relative_seconds = round(
            detection_event.detected_at_monotonic_seconds - drop_cutoff_absolute,
            6,
        )
        _LOGGER.warning(
            "First crack recovered from a PRE-DROP window classified only "
            "AFTER beans_dropped (coffee-roaster-mcp#191): recovered "
            "onset %.3fs relative to the drop (negative = before drop), "
            "session-elapsed %.3fs. Recorded into the recording sidecar's "
            "first_crack milestone ONLY — the session event log correctly "
            "stays silent (a post-drop crack has no control value and "
            "would break the timeline's causal order).",
            recording_relative_seconds,
            recovered_session_elapsed,
        )
        self._status = "detected"
        self._reason = (
            "First crack was recovered into the recording milestone from a "
            "pre-drop window classified after the drop (#191); the session "
            "event log intentionally has no first_crack_detected event for "
            "this roast."
        )
        self._inference_stopped = True
        return True

    def stop_for_session(
        self,
        session_id: str,
        *,
        reason: str,
    ) -> FirstCrackRuntimeSnapshot:
        """Stop first-crack detection if it belongs to the supplied session."""
        if self._config.first_crack.event_authority == "manual":
            observer = self._observer
            if observer is not None and observer.session_id == session_id:
                with self._human_mark_publication_lock:
                    self._human_mark_publications = {
                        token: claim
                        for token, claim in self._human_mark_publications.items()
                        if claim[1] != session_id
                    }
                observer.close(cutoff=None, reason=reason.replace(" ", "_"))
            return self.snapshot()
        with self._lock:
            if self._active_session_id != session_id:
                return self.snapshot()
            self._stop_locked(reason=reason)
            return self.snapshot()

    def note_operator_first_crack(self, session_id: str) -> FirstCrackRuntimeSnapshot:
        """Keep capture, recording and detection running after an operator mark (#269).

        Under automatic authority an operator mark used to stop the whole audio
        pipeline, which cut the recording off at first crack and discarded the
        model's own verdict. The recording now runs until the same stop an
        automatic detection uses (the drop, #181), and the model keeps scoring
        development windows as evidence only.

        Args:
            session_id: Session whose first crack the operator marked.

        Returns:
            The resulting runtime snapshot.
        """
        with self._lock:
            if self._active_session_id == session_id and self._status == "pending":
                self._reason = (
                    "Operator marked first crack; audio detection continues as evidence only."
                )
            return self.snapshot()

    def stop_after_failed_start(
        self,
        session_id: str,
        *,
        reason: str,
    ) -> None:
        """Close staged-Start observation without replacing an existing closer."""
        if self._config.first_crack.event_authority != "manual":
            self.stop_for_session(session_id, reason=reason)
            return
        with self._lock:
            observer = self._observer
            admitted = (
                observer is not None
                and observer.session_id == session_id
                and self._admitted_observer == (session_id, observer.generation)
                and self._capture_cleanup is None
            )
        if observer is None or observer.session_id != session_id:
            return
        # The runtime-owned admission proof selects the private atomic decision.
        # whether staged cleanup owns the close. Do not request a runtime or
        # capture snapshot: this command's staged caller intentionally ignores it.
        if admitted:
            observer.close_after_failed_start(reason=reason.replace(" ", "_"))
        else:
            observer.close(cutoff=None, reason=reason.replace(" ", "_"))

    def finalise_for_session(
        self, session_id: str
    ) -> tuple[
        Literal["not_active", "stopped", "capture_still_running", "stop_failed"], str | None, bool
    ]:
        """Stop capture without inference and retain it for a later retry."""
        if self._config.first_crack.event_authority == "manual":
            if (
                self._capture_cleanup is not None
                and self._active_session_id == session_id
                and self._capture_cleanup_session_id == session_id
                and self._capture_cleanup_generation == self._observation_generation
            ):
                if self._capture_cleanup.reaped.is_set():
                    return "stopped", None, False
                return "capture_still_running", "Setup failure cleanup is pending.", True
            observer = self._observer
            if observer is None or observer.session_id != session_id:
                return "not_active", None, False
            observer.close(cutoff=None, reason="finalisation")
            if observer.reaped.is_set() and observer.pipeline.shutdown_confirmed:
                with self._lock:
                    self._completed_observation = observer.snapshot()
                    self._observer = None
                    self._pipeline = None
                    self._pipeline_session_id = None
                    self._adapter = None
                    self._pending_recorder = None
                    self._recorder_built_for_session = False
                    self._capture_teardown_started = False
                return "stopped", None, False
            return (
                "capture_still_running",
                "observer_still_running: observer or capture teardown is pending.",
                True,
            )
        with self._lock:
            if self._active_session_id != session_id:
                return "not_active", None, False
            pipeline = self._pipeline
            if pipeline is None:
                if self._capture_start_failed_for_session:
                    return "stop_failed", "Audio capture did not start.", False
                return (
                    ("stopped", None, False)
                    if self._capture_started_for_session
                    else ("not_active", None, False)
                )
            try:
                self._capture_teardown_started = True
                capture = pipeline.stop(timeout_seconds=self._stop_timeout_seconds)
            except Exception as exc:  # noqa: BLE001 - teardown must be reported.
                return "stop_failed", f"{type(exc).__name__}: {exc}", True
            self._last_capture_snapshot = _stopped_capture_snapshot(capture)
            self._last_capture_snapshot_as_of_monotonic_seconds = self._monotonic_now()
            if not pipeline.shutdown_confirmed:
                return "capture_still_running", None, True
            self._pipeline = None
            self._adapter = None
            self._recorder_built_for_session = False
            self._inference_stopped = False
            if self._status == "pending":
                self._reason = "Audio first-crack detection stopped for finalisation."
            return "stopped", None, False

    def recording_for_session(
        self, session_id: str
    ) -> tuple[RoastRecorder | None, RecordingArtifactPlan | None]:
        """Return recorder and pure artifact plan for the owning session."""
        with self._lock:
            if self._active_session_id != session_id or (
                self._config.first_crack.event_authority == "manual"
                and self._recording_session_id != session_id
            ):
                return None, None
            return self._active_recorder, self._recording_plan

    def discard_queued_windows_for_session(
        self,
        session_id: str,
        *,
        reason: str,
    ) -> FirstCrackRuntimeSnapshot:
        """Drop queued detector windows that were captured before a runtime boundary.

        coffee-roaster-mcp#195 CI follow-up: draining only the emitted-window
        queue is not enough once window timestamps reflect true capture time
        (#190/#195) — audio captured before the boundary can still be
        sitting unprocessed in the reader thread's backlog or the
        processing thread's partial sample buffer when this is called (a
        processing-thread backlog is exactly what CPU contention on a small
        CI runner produces). Uses `discard_pending_audio()`, which clears
        every stage of the pipeline, not just `drain_windows()`'s queue.
        """
        if self._config.first_crack.event_authority == "manual":
            return self.snapshot()
        with self._lock:
            if self._active_session_id != session_id:
                return self.snapshot()
            if self._pipeline is not None and not _uses_detector_paced_wav_replay(
                self._config.audio
            ):
                self._pipeline.discard_pending_audio()
            if self._status == "pending":
                self._reason = reason
            return self.snapshot()

    def shutdown(self) -> FirstCrackRuntimeSnapshot:
        """Stop any active detector runtime for process shutdown."""
        if self._config.first_crack.event_authority == "manual":
            if self._capture_cleanup is not None:
                self._capture_cleanup.finished.wait(timeout=self._stop_timeout_seconds)
                return self.snapshot()
            observer = self._observer
            if observer is not None:
                observer.shutdown_capture(timeout=self._stop_timeout_seconds)
                if observer.pipeline.shutdown_confirmed:
                    with self._lock:
                        self._pipeline = None
                        self._pending_recorder = None
                        self._recorder_built_for_session = False
            return self.snapshot()
        with self._lock:
            worker = self._scoring_thread
            self._stop_locked(reason="process shutdown")
        if worker is not None:
            # #272: give an in-flight model call a bounded chance to finish
            # before the process exits; the worker discards its result.
            worker.join(self._stop_timeout_seconds)
            if worker.is_alive():
                _LOGGER.warning("First-crack scoring worker still running at shutdown.")
        return self.snapshot()

    def snapshot(self) -> FirstCrackRuntimeSnapshot:
        """Return an MCP-visible runtime snapshot."""
        with self._lock:
            pipeline = self._pipeline
            if (
                self._config.first_crack.event_authority == "manual"
                and self._pipeline_session_id != self._active_session_id
            ):
                pipeline = None  # Keep the older resource owned, never relabel it.
            capture_snapshot = pipeline.snapshot() if pipeline is not None else None
            if capture_snapshot is not None:
                if (
                    self._observer is not None
                    and self._observer.session_id == self._active_session_id
                ):
                    self._observer.note_capture(capture_snapshot)
                self._last_capture_snapshot = capture_snapshot
                # coffee-roaster-mcp#193 review finding, round 2: stamp EVERY
                # live poll, not just the final stop. A live-polled aggregate
                # is already however old the polling cadence made it by the
                # time capture actually stops — gating decay purely on
                # time-since-STOP ignored that: an aggregate observed from a
                # sparse live poll minutes before stop would incorrectly be
                # treated as "fresh" for a further 60 seconds after stop.
                # Decay must be measured from when this aggregate was
                # actually TRUE (this poll), not from the stop instant.
                self._last_capture_snapshot_as_of_monotonic_seconds = self._monotonic_now()
            elif self._last_capture_snapshot is not None:
                capture_snapshot = _stopped_capture_snapshot(self._last_capture_snapshot)
                # coffee-roaster-mcp#193 review finding: overflow_count_last_minute
                # and estimated_lost_audio_ms_last_minute are contractually a
                # trailing-60-SECOND rolling window (see AudioCaptureSnapshot's
                # docstring) — carrying them through unchanged at stop (task #59,
                # so an operator reviewing right after drop/stop sees the roast's
                # overflow history) must not leave them frozen forever. Decay them
                # here, at READ time, by the AGE of the events that produced this
                # aggregate (time since the LAST LIVE POLL that observed it), not
                # by how long ago capture stopped — a poll seconds after that
                # live observation still sees the accurate figure; 60+ seconds
                # after it correctly sees it decayed to zero, same as a live
                # rolling window would. The lifetime total_overflow_count is
                # untouched — it is a whole-roast figure, not a rolling one, so
                # it stays frozen by design.
                as_of = self._last_capture_snapshot_as_of_monotonic_seconds
                if as_of is not None:
                    aggregate_age_seconds = self._monotonic_now() - as_of
                    if aggregate_age_seconds >= 60.0:
                        capture_snapshot = dataclasses.replace(
                            capture_snapshot,
                            overflow_count_last_minute=0,
                            estimated_lost_audio_ms_last_minute=0.0,
                        )
            status = self._status
            reason = self._reason
            if (
                status == "pending"
                and capture_snapshot is not None
                and capture_snapshot.latest_error is not None
            ):
                status = "faulted"
                reason = f"Audio capture failed: {capture_snapshot.latest_error}"

            audio_running = capture_snapshot is not None and capture_snapshot.running
            # The mic levels are a LIVE signal: report them only while audio
            # capture is running. After stop_for_session the stopped capture
            # snapshot still carries the last-measured levels, but they are stale,
            # so gate on ``audio_running`` — ``None`` reliably means "no live
            # signal", matching the field's documented semantics (#178).
            mic_peak_dbfs = (
                capture_snapshot.peak_dbfs if audio_running and capture_snapshot else None
            )
            mic_rms_dbfs = capture_snapshot.rms_dbfs if audio_running and capture_snapshot else None
            return FirstCrackRuntimeSnapshot(
                status=status,
                active_session_id=self._active_session_id,
                active=pipeline is not None
                and not (
                    self._config.first_crack.event_authority == "manual"
                    and pipeline.shutdown_confirmed
                ),
                reason=reason,
                audio_running=audio_running,
                queued_window_count=0
                if capture_snapshot is None
                else capture_snapshot.queued_window_count,
                emitted_window_count=0
                if capture_snapshot is None
                else capture_snapshot.emitted_window_count,
                dropped_window_count=0
                if capture_snapshot is None
                else capture_snapshot.dropped_window_count,
                processed_window_count=self._processed_window_count,
                mic_peak_dbfs=mic_peak_dbfs,
                mic_rms_dbfs=mic_rms_dbfs,
                overflow_count_last_minute=0
                if capture_snapshot is None
                else capture_snapshot.overflow_count_last_minute,
                estimated_lost_audio_ms_last_minute=0.0
                if capture_snapshot is None
                else capture_snapshot.estimated_lost_audio_ms_last_minute,
                total_overflow_count=0
                if capture_snapshot is None
                else capture_snapshot.total_overflow_count,
                max_consecutive_overflow_count=0
                if capture_snapshot is None
                else capture_snapshot.max_consecutive_overflow_count,
                last_inference_duration_ms=self._last_inference_duration_ms,
                max_inference_duration_ms=self._max_inference_duration_ms,
                inference_overrun_count=self._inference_overrun_count,
                observation=self._observation_snapshot(),
            )

    def _record_inference_duration_locked(self, started_at: float) -> None:
        """Record one inference attempt's duration and effective-hop overrun."""
        elapsed_ms = (self._monotonic_now() - started_at) * 1000.0
        self._last_inference_duration_ms = elapsed_ms
        self._max_inference_duration_ms = max(self._max_inference_duration_ms, elapsed_ms)
        effective_hop_ms = (
            audio_capture_settings_from_config(self._config.audio).effective_hop_seconds * 1000.0
        )
        if elapsed_ms >= effective_hop_ms:
            self._inference_overrun_count += 1

    def _time_adapter_call_locked(
        self,
        adapter_call: Callable[[], FirstCrackWindowObservation],
    ) -> FirstCrackWindowObservation:
        """Run one adapter call and retain its elapsed inference metrics."""
        inference_started_at = self._monotonic_now()
        try:
            return adapter_call()
        finally:
            self._record_inference_duration_locked(inference_started_at)

    def _stop_evidence_scoring_locked(self, exc: Exception) -> None:
        """Stop scoring after an operator mark without touching capture (#269).

        Evidence has no control value, so a detector failure once the
        operator has marked first crack stops inference only; capture and the
        recording continue to the drop.

        Args:
            exc: The detector failure that ended evidence scoring.
        """
        self._inference_stopped = True
        self._reason = (
            "Evidence scoring after the operator mark stopped "
            f"({type(exc).__name__}: {exc}); recording continues."
        )

    def _can_process_locked(self, session: RoastSession) -> bool:
        if self._config.first_crack.mode != "audio":
            return False
        if self._active_session_id != session.id:
            return False
        # Inference is stopped at first crack (#181) while capture keeps running;
        # never drain/detect again until a fresh session resets the flag.
        if self._inference_stopped:
            return False
        if self._capture_teardown_started:
            return False
        if self._status != "pending":
            return False
        # #269: after an operator mark the session is in development; keep
        # listening there so the model's own confirmation is still reported.
        return session.active and (
            session.phase == "roasting"
            or (session.phase == "development" and _operator_marked_first_crack(session))
        )

    def _can_process_after_drop_locked(self, session: RoastSession) -> bool:
        """Guard for :meth:`process_pending_windows_after_drop` (#191).

        Mirrors ``_can_process_locked`` except the phase check accepts
        ``"dropped"`` OR ``"cooling"`` instead of ``"roasting"`` — this method
        exists specifically to run AFTER that transition. Every real driver
        (mock and Hottop) records ``cooling_started`` in the SAME atomic call
        as ``beans_dropped`` whenever the driver reports cooling engaged
        (RoasterSessionStore.complete_reserved_driver_drop_snapshot), which is
        universal for Hottop's compound drop command (the drum keeps running
        into cooling, #163) — so by the time this method runs, the session has
        USUALLY already advanced straight to ``"cooling"``; ``"dropped"``
        alone is checked too only in case a driver ever reports
        cooling-not-engaged at drop time. ``session.active`` is not required:
        a session stays active through cooling, so gating on it here would be
        redundant, not protective.
        """
        if self._config.first_crack.mode != "audio":
            return False
        if self._active_session_id != session.id:
            return False
        if self._inference_stopped:
            return False
        if self._capture_teardown_started:
            return False
        if self._status != "pending":
            return False
        # #269: an operator mark is already the recording's first-crack
        # milestone; a late model recovery must never replace it.
        if _operator_marked_first_crack(session):
            return False
        return session.phase in ("dropped", "cooling")

    def _mark_faulted_locked(self, reason: str) -> None:
        self._status = "faulted"
        self._reason = reason
        self._stop_locked(reason="runtime fault")

    def _stop_locked(self, *, reason: str) -> None:
        # #272: retire any scoring worker without waiting for it. A model call
        # still in flight finds the generation moved on and discards its result.
        self._scoring_generation += 1
        self._scoring_thread = None
        self._scored_at_drop = None
        self._scoring_wakeup.set()
        pipeline = self._pipeline
        if pipeline is not None:
            try:
                self._capture_teardown_started = True
                # pipeline.stop() returns a FINAL LIVE snapshot taken during
                # the stop call itself, so "now" genuinely is this
                # aggregate's true as-of instant (#193 review finding,
                # round 2) — same stamping discipline as every other live
                # poll in snapshot().
                self._last_capture_snapshot = _stopped_capture_snapshot(
                    pipeline.stop(timeout_seconds=self._stop_timeout_seconds)
                )
                self._last_capture_snapshot_as_of_monotonic_seconds = self._monotonic_now()
                if pipeline.shutdown_confirmed:
                    self._pipeline = None
                    self._adapter = None
            except Exception as exc:  # noqa: BLE001 - shutdown should be best effort.
                self._status = "faulted"
                self._reason = f"Audio capture stop failed: {type(exc).__name__}: {exc}"
            finally:
                self._pipeline = None
                self._adapter = None
        # The session is over: the next roast may set fresh recording metadata,
        # and inference may run again from scratch (#181).
        self._recorder_built_for_session = False
        self._inference_stopped = False
        if self._status == "pending":
            self._reason = f"Audio first-crack detection stopped before confirmation: {reason}."


def build_first_crack_session_runtime(
    config: AppConfig,
    *,
    audio_pipeline_factory: FirstCrackAudioPipelineFactory | None = None,
    detector_adapter_factory: FirstCrackDetectorAdapterFactory | None = None,
    session_is_retained: Callable[[str], bool] | None = None,
    capture_evidence: CaptureEvidencePublisher | None = None,
) -> FirstCrackSessionRuntime:
    """Build the configured session-owned first-crack runtime.

    Args:
        config: Application configuration.
        audio_pipeline_factory: Optional test double for audio capture.
        detector_adapter_factory: Optional test double for the detector adapter.
        session_is_retained: Optional read-only consumer membership capability.
        capture_evidence: Optional capture-evidence publisher.

    Returns:
        The runtime.
    """
    return FirstCrackSessionRuntime(
        config=config,
        audio_pipeline_factory=audio_pipeline_factory,
        detector_adapter_factory=detector_adapter_factory,
        session_is_retained=session_is_retained,
        capture_evidence=capture_evidence,
    )


#: Default per-roast capture root when `recording.export_location` is unset.
#: This lives under the configured log dir, which is gitignored, so large WAVs
#: are never committed (#176 privacy/storage).
_DEFAULT_RECORDING_SUBDIR = "captures"


@dataclass(frozen=True)
class RecordingMetadata:
    """Annotation-pipeline metadata for a recording session (#176).

    Set by the ``set_recording_metadata`` MCP tool before a roast so the captured
    WAVs are named and described for the coffee-first-crack-detection annotation
    pipeline.

    Attributes:
        origin: Bean origin slug (e.g. ``"brazil"``).
        roast_num: 1-based roast number.
    """

    origin: str
    roast_num: int


@dataclass(frozen=True)
class RecordingArtifactPlan:
    """Pure recording artifact identities for one session."""

    primary_wav: Path
    recording_sidecar: Path
    annotation_session_sidecar: Path
    additional_wavs: tuple[Path, ...]


def plan_session_recording_artifacts(
    config: AppConfig,
    session: RoastSession,
    metadata: RecordingMetadata | None = None,
) -> RecordingArtifactPlan | None:
    """Plan recording artifact paths without opening or reading any artifact."""
    recording = config.recording
    if not recording.enabled or not recording.autocapture:
        return None
    export_location = recording.export_location or (
        config.logging.log_dir / _DEFAULT_RECORDING_SUBDIR
    )
    session_dir = export_location / session.id
    origin = _normalize_origin_slug(metadata.origin if metadata is not None else session.id)
    roast_num = metadata.roast_num if metadata is not None else 0
    return RecordingArtifactPlan(
        primary_wav=session_dir / f"mic1-{origin}-roast{roast_num}.wav",
        recording_sidecar=session_dir / "roast.recording.json",
        annotation_session_sidecar=session_dir / f"{origin}-roast{roast_num}-session.json",
        additional_wavs=tuple(
            session_dir / f"mic{index + 2}-{origin}-roast{roast_num}.wav"
            for index in range(len(recording.devices or ()) - 1)
        ),
    )


def _normalize_origin_slug(origin: str) -> str:
    """Coerce an origin into the ``[a-z0-9-]+`` slug the FC pipeline expects.

    Lower-cases, replaces every run of disallowed characters with a hyphen, and
    trims leading/trailing hyphens. An empty result falls back to ``"roast"`` so
    a filename is always producible.
    """
    chars = [char.lower() if char.isalnum() else "-" for char in origin]
    slug = "".join(chars).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug or "roast"


def build_session_recorder(
    config: AppConfig,
    session: RoastSession,
    *,
    metadata: RecordingMetadata | None = None,
    recovered_first_crack_holder: list[float | None] | None = None,
    event_domain_mapped: bool = True,
) -> RoastRecorder | None:
    """Build a per-roast audio recorder for one session, or `None` when disabled.

    Recording is wired when both `recording.enabled` and `recording.autocapture`
    are true, so capture begins with the roast and needs no MCP command. Output
    lands under `export_location/<session_id>/`.

    Annotation-pipeline naming (#176): WAVs are named
    ``mic{N}-{origin}-roast{N}.wav`` (N = 1-based device order, mic1 = the
    detector/teed device) and a ``{origin}-roast{N}-session.json`` is written
    alongside the recording sidecar, so the output plugs straight into
    coffee-first-crack-detection's ``propagate_annotations`` / ``chunk_audio``.
    When `metadata` is omitted the fallback origin is the session id and the
    roast number is ``0``, so capture never breaks.

    Dispatch on `recording.devices`:

    - Unset, empty, or a single device: a single-stream
      :class:`RoastAudioRecorder` that tees the detector's existing mono stream
      into one WAV (mic1).
    - Two or more devices: a :class:`MultiDeviceRoastRecorder` — the FIRST device
      is the detector's device (teed, no second open, mic1) and each ADDITIONAL
      device is captured as its own independent stream into its own WAV (option
      A, mic2..N).

    Args:
        config: Application configuration.
        session: Live roast session that owns the recording. Its milestone
            timestamps are read at close to compute recording-relative offsets.
        metadata: Optional annotation-pipeline metadata (origin + roast number).
            Falls back to ``origin=session.id`` and ``roast_num=0`` when omitted.
        recovered_first_crack_holder: Optional one-slot mutable box
            (coffee-roaster-mcp#191) that, if set to a non-``None`` monotonic
            timestamp before the recorder closes, overrides the sidecar's
            ``first_crack`` milestone WITHOUT touching
            ``session.first_crack_monotonic_seconds`` or the session event
            timeline. Recovers a pre-drop crack that was classified only after
            `beans_dropped` (so it could never legally re-enter the causal,
            phase-ordered session log) into the RECORDING'S annotation
            metadata, which is a genuinely separate contract from the control
            timeline — see `FirstCrackSessionRuntime.process_pending_windows_after_drop`.

    Returns:
        A configured recorder, or `None` when recording is disabled or capture
        is not autostarted for this roast.
    """
    recording = config.recording
    plan = plan_session_recording_artifacts(config, session, metadata)
    if plan is None:
        return None
    sidecar_path = plan.recording_sidecar
    # The teed mic1 stream IS the FC detector's stream, so its WAV header must use
    # the detector's TRUE capture rate (audio.sample_rate), not recording.sample_rate
    # (#176 hardware bug 1: a 16 kHz teed stream mislabelled at 44.1 kHz played
    # ~2.75x too fast). Only the independently-opened additional streams use
    # recording.sample_rate (defaulting to the detector rate when unset).
    detector_sample_rate = config.audio.sample_rate
    additional_sample_rate = recording.sample_rate or config.audio.sample_rate
    devices = recording.devices or ()

    origin = _normalize_origin_slug(metadata.origin if metadata is not None else session.id)
    roast_num = metadata.roast_num if metadata is not None else 0
    annotation_path = plan.annotation_session_sidecar

    def _mic_wav(mic_num: int) -> Path:
        if mic_num == 1:
            return plan.primary_wav
        return plan.additional_wavs[mic_num - 2]

    # The milestones closure needs the recorder's start instant to rebase the
    # session-elapsed milestone times onto the recording clock, but the recorder
    # is built below. Capture it in a one-slot holder the closure reads at close.
    recorder_holder: list[RoastRecorder] = []

    def milestones() -> dict[str, float | None]:
        if not event_domain_mapped:
            return {}
        recorder = recorder_holder[0] if recorder_holder else None
        recording_started_monotonic = (
            recorder.started_monotonic_seconds if recorder is not None else None
        )
        first_crack_override = (
            recovered_first_crack_holder[0] if recovered_first_crack_holder else None
        )
        return recording_relative_milestones(
            session,
            recording_started_monotonic_seconds=recording_started_monotonic,
            first_crack_override_monotonic_seconds=first_crack_override,
        )

    # Per-device labels for the annotation session JSON, in device order. The
    # detector is mic1; additional devices use their configured label, else mic{N}.
    mic_labels = tuple(
        devices[index] if index < len(devices) else f"mic{index + 1}"
        for index in range(max(1, len(devices)))
    )

    recorder: RoastRecorder
    if len(devices) >= 2:
        detector_label = devices[0]
        annotation_session = AnnotationSessionSpec(
            path=annotation_path,
            origin=origin,
            roast_num=roast_num,
            mic_labels=mic_labels,
        )
        additional = [
            AdditionalRecordingDevice(
                device_label=label,
                wav_path=_mic_wav(index + 2),
                sample_rate=additional_sample_rate,
            )
            for index, label in enumerate(devices[1:])
        ]
        recorder = MultiDeviceRoastRecorder(
            detector_wav_path=_mic_wav(1),
            detector_device_label=detector_label,
            sidecar_path=sidecar_path,
            sample_rate=detector_sample_rate,
            session_id=session.id,
            additional_devices=additional,
            milestones_provider=milestones,
            annotation_session=annotation_session,
        )
    else:
        # Single-stream: tee the detector only (mic1). A lone configured device
        # supplies the mic1 label; otherwise the default mic1 label is used.
        detector_label = devices[0] if devices else None
        annotation_session = AnnotationSessionSpec(
            path=annotation_path,
            origin=origin,
            roast_num=roast_num,
            mic_labels=(mic_labels[0],),
        )
        recorder = RoastAudioRecorder(
            wav_path=_mic_wav(1),
            sidecar_path=sidecar_path,
            sample_rate=detector_sample_rate,
            session_id=session.id,
            device_label=detector_label,
            milestones_provider=milestones,
            annotation_session=annotation_session,
        )
    recorder_holder.append(recorder)
    return recorder


def recording_relative_milestones(
    session: RoastSession,
    *,
    recording_started_monotonic_seconds: float | None,
    first_crack_override_monotonic_seconds: float | None = None,
) -> dict[str, float | None]:
    """Return roast milestones in RECORDING-relative seconds for the sidecar.

    The session stores each milestone as elapsed seconds from the SESSION start
    (`session.monotonic_start`). The recorder starts slightly later, at its own
    `started_monotonic_seconds` (an absolute monotonic instant). To express a
    milestone relative to the RECORDING start — what the operator needs to align
    the WAV to T0 / first crack for offline annotation — subtract the recording
    start, converted into the same session-elapsed domain:

        recording_start_session_elapsed =
            recording_started_monotonic_seconds - session.monotonic_start
        milestone_recording_relative =
            milestone_session_elapsed - recording_start_session_elapsed

    Both the milestone and the recording start are exact in the shared monotonic
    clock, so the subtraction is exact (no sub-tick fudge). When the recording
    start is unknown (recorder never began), the raw session-elapsed value is
    returned unchanged.

    Args:
        session: Live roast session.
        recording_started_monotonic_seconds: The recorder's absolute monotonic
            start instant, or `None` if recording never started.
        first_crack_override_monotonic_seconds: coffee-roaster-mcp#191 — a
            SESSION-ELAPSED first-crack timestamp recovered by the post-drop
            drain, used in place of `session.first_crack_monotonic_seconds`
            when set. The session's own field is deliberately left untouched
            (the control timeline never records a post-drop crack), so this is
            the only way the sidecar can carry a first_crack milestone that a
            straggler pre-drop window supplied. `None` (the default) falls
            back to the session's own value, unchanged from prior behavior.

    Returns:
        Mapping of milestone name to recording-relative seconds, or `None` when
        the milestone has not fired.
    """
    if recording_started_monotonic_seconds is None:
        offset = 0.0
    else:
        offset = recording_started_monotonic_seconds - session.monotonic_start

    def _rebase(value: float | None) -> float | None:
        if value is None:
            return None
        return round(value - offset, 6)

    first_crack_session_elapsed = (
        session.first_crack_monotonic_seconds
        if first_crack_override_monotonic_seconds is None
        else first_crack_override_monotonic_seconds
    )
    return {
        "beans_added": _rebase(session.beans_added_monotonic_seconds),
        "first_crack": _rebase(first_crack_session_elapsed),
    }


def _build_released_detector_adapter(config: FirstCrackConfig) -> FirstCrackDetectorAdapter:
    return build_released_onnx_first_crack_detector_adapter(config)


def _uses_detector_paced_wav_replay(config: AudioConfig) -> bool:
    return config.source == "wav" and config.replay_mode == "detector_paced"


_OPERATOR_MARK_EVIDENCE_DRAIN_LIMIT = 1
#: #272: how long the scoring worker sleeps when no window is queued before it
#: looks again. Much shorter than a window hop, so it adds no detection lag.
_SCORING_IDLE_WAIT_SECONDS = 0.05
_OPERATOR_MARK_CONFIRMED_REASON = (
    "Audio detection confirmed first crack after the operator mark; "
    "the operator mark stays the first-crack event."
)


def _operator_marked_first_crack(session: RoastSession) -> bool:
    """Return whether the session's first-crack event came from an operator mark (#269)."""
    return session.first_crack_source == "manual_mark"


def _initial_status(config: FirstCrackConfig) -> FirstCrackRuntimeState:
    if config.mode == "disabled":
        return "disabled"
    if config.mode == "manual":
        if not config.allow_manual_override:
            return "unavailable"
        return "manual"
    return "pending"


def _stopped_capture_snapshot(snapshot: AudioCaptureSnapshot) -> AudioCaptureSnapshot:
    # A stopped capture carries no LIVE mic levels: the meter's last values are
    # stale once capture stops, so drop them (the runtime snapshot also gates the
    # levels on ``audio_running``, so a stale value would never surface anyway).
    #
    # Overflow stats (#190 review finding) are the OPPOSITE case — they are
    # exactly what an operator wants to review right after drop/stop, not a
    # live-only signal to discard. Carry them through unchanged so fc_status
    # doesn't silently zero out the roast's overflow history the moment
    # capture stops, which is precisely when it matters most.
    return AudioCaptureSnapshot(
        running=False,
        queued_window_count=snapshot.queued_window_count,
        emitted_window_count=snapshot.emitted_window_count,
        dropped_window_count=snapshot.dropped_window_count,
        latest_error=snapshot.latest_error,
        peak_dbfs=None,
        rms_dbfs=None,
        overflow_count_last_minute=snapshot.overflow_count_last_minute,
        estimated_lost_audio_ms_last_minute=snapshot.estimated_lost_audio_ms_last_minute,
        total_overflow_count=snapshot.total_overflow_count,
        max_consecutive_overflow_count=snapshot.max_consecutive_overflow_count,
    )


def _initial_reason(config: FirstCrackConfig) -> str:
    if config.mode == "disabled":
        return "Automatic first-crack detection is disabled by configuration."
    if config.mode == "manual":
        if not config.allow_manual_override:
            return "Manual first-crack mode is configured, but manual override is disabled."
        return "Waiting for explicit mark_first_crack override."
    return "Audio first-crack detection has not started."
