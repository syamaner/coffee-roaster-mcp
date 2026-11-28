from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any, cast

import pytest

from coffee_roaster_mcp.artifacts import (
    ArtifactResolutionError,
    ResolvedArtifact,
    ResolvedDetectorArtifacts,
)
from coffee_roaster_mcp.audio import (
    AudioCaptureError,
    AudioCaptureSettings,
    AudioCaptureSnapshot,
    AudioWindow,
    RoastRecorder,
)
from coffee_roaster_mcp.config import AppConfig, AudioConfig, FirstCrackConfig, RecordingConfig
from coffee_roaster_mcp.detector import (
    FirstCrackDetectorAdapter,
    FirstCrackDetectorError,
    FirstCrackDetectorOutput,
    build_first_crack_detector_adapter,
)
from coffee_roaster_mcp.first_crack_runtime import FirstCrackSessionRuntime
from coffee_roaster_mcp.session import RoastSession, RoastSessionStore, SessionLifecycleError


class ClockHarness:
    def __init__(self) -> None:
        self.utc_value = datetime(2026, 5, 18, 12, 0, tzinfo=UTC)
        self.monotonic_value = 500.0

    def utc_now(self) -> datetime:
        return self.utc_value

    def monotonic_now(self) -> float:
        return self.monotonic_value


class MockDetectorBackend:
    def __init__(self, outputs: Sequence[FirstCrackDetectorOutput]) -> None:
        self._outputs = list(outputs)
        self.windows: list[AudioWindow] = []

    def detect(self, window: AudioWindow) -> FirstCrackDetectorOutput:
        self.windows.append(window)
        return self._outputs.pop(0)


class TimedDetectorBackend(MockDetectorBackend):
    """Deterministic detector backend that advances the injected runtime clock."""

    def __init__(
        self,
        outputs: Sequence[FirstCrackDetectorOutput],
        *,
        clock: ClockHarness,
        durations_seconds: Sequence[float],
        failure: str | None = None,
    ) -> None:
        super().__init__(outputs)
        self._clock = clock
        self._durations_seconds = list(durations_seconds)
        self._failure = failure

    def detect(self, window: AudioWindow) -> FirstCrackDetectorOutput:
        self._clock.monotonic_value += self._durations_seconds.pop(0)
        if self._failure is not None:
            raise RuntimeError(self._failure)
        return super().detect(window)


class FakeAudioPipeline:
    def __init__(
        self,
        windows: Sequence[AudioWindow] = (),
        *,
        latest_error: str | None = None,
        running_after_stop: bool = False,
        peak_dbfs: float | None = None,
        rms_dbfs: float | None = None,
        overflow_count_last_minute: int = 0,
        estimated_lost_audio_ms_last_minute: float = 0.0,
        total_overflow_count: int = 0,
        max_consecutive_overflow_count: int = 0,
    ) -> None:
        self._windows = list(windows)
        self.latest_error = latest_error
        self.running_after_stop = running_after_stop
        self.peak_dbfs = peak_dbfs
        self.rms_dbfs = rms_dbfs
        self.overflow_count_last_minute = overflow_count_last_minute
        self.estimated_lost_audio_ms_last_minute = estimated_lost_audio_ms_last_minute
        self.total_overflow_count = total_overflow_count
        self.max_consecutive_overflow_count = max_consecutive_overflow_count
        self.started = False
        self.stopped = False
        self.stop_reasons: list[float] = []
        self.drain_limits: list[int | None] = []
        self.discard_calls = 0

    def start(self) -> AudioCaptureSnapshot:
        self.started = True
        return self.snapshot()

    def stop(self, *, timeout_seconds: float = 1.0) -> AudioCaptureSnapshot:
        self.stopped = True
        self.stop_reasons.append(timeout_seconds)
        return self.snapshot()

    def drain_windows(self, *, max_windows: int | None = None) -> tuple[AudioWindow, ...]:
        self.drain_limits.append(max_windows)
        if max_windows is None:
            drained = tuple(self._windows)
            self._windows.clear()
            return drained
        drained = tuple(self._windows[:max_windows])
        del self._windows[:max_windows]
        return drained

    def discard_pending_audio(self, *, timeout_seconds: float = 1.0) -> None:
        # This fake models the whole pipeline as one queued-window list, so
        # there is no separate reader-backlog/sample-buffer stage to clear —
        # discarding is equivalent to draining everything.
        self.discard_calls += 1
        self._windows.clear()

    def add_window(self, window: AudioWindow) -> None:
        self._windows.append(window)

    def snapshot(self) -> AudioCaptureSnapshot:
        return AudioCaptureSnapshot(
            running=self.started and (not self.stopped or self.running_after_stop),
            queued_window_count=len(self._windows),
            emitted_window_count=len(self._windows),
            dropped_window_count=0,
            latest_error=self.latest_error,
            peak_dbfs=self.peak_dbfs,
            rms_dbfs=self.rms_dbfs,
            overflow_count_last_minute=self.overflow_count_last_minute,
            estimated_lost_audio_ms_last_minute=self.estimated_lost_audio_ms_last_minute,
            total_overflow_count=self.total_overflow_count,
            max_consecutive_overflow_count=self.max_consecutive_overflow_count,
        )

    @property
    def shutdown_confirmed(self) -> bool:
        return self.stopped and not self.running_after_stop


def test_disabled_and_manual_modes_do_not_prepare_audio_or_detector() -> None:
    calls: list[str] = []
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()

    def audio_factory(config: AudioConfig) -> FakeAudioPipeline:
        calls.append(f"audio:{config.sample_rate}")
        return FakeAudioPipeline()

    def adapter_factory(config: FirstCrackConfig) -> FirstCrackDetectorAdapter:
        calls.append(f"adapter:{config.mode}")
        raise AssertionError("adapter factory should not be called")

    disabled_runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="disabled")),
        audio_pipeline_factory=audio_factory,
        detector_adapter_factory=adapter_factory,
    )
    disabled = disabled_runtime.start_for_session(session)

    manual_runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="manual")),
        audio_pipeline_factory=audio_factory,
        detector_adapter_factory=adapter_factory,
    )
    manual = manual_runtime.start_for_session(session)

    assert disabled.status == "disabled"
    assert manual.status == "manual"
    assert calls == []


def test_audio_runtime_processes_after_beans_added_and_records_once() -> None:
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    backend = MockDetectorBackend(
        (
            FirstCrackDetectorOutput(
                confirmed=True,
                confidence=0.94,
                detected_at_monotonic_seconds=506.0,
            ),
            FirstCrackDetectorOutput(
                confirmed=True,
                confidence=0.99,
                detected_at_monotonic_seconds=507.0,
            ),
        )
    )
    pipeline = FakeAudioPipeline(
        (
            _audio_window(sequence_number=1, started_at_monotonic_seconds=505.0),
            _audio_window(sequence_number=2, started_at_monotonic_seconds=506.0),
        )
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
    )

    start = runtime.start_for_session(session)
    pre_t0 = runtime.process_available_windows(session_store=store, session=session)
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    clock.monotonic_value = 510.0
    detected = runtime.process_available_windows(session_store=store, session=session)
    duplicate = runtime.process_available_windows(session_store=store, session=session)

    assert start.status == "pending"
    assert pre_t0.queued_window_count == 2
    assert detected.status == "detected"
    assert duplicate.status == "detected"
    # #181: detection stops INFERENCE only — the capture pipeline keeps running
    # (and the recorder keeps teeing) so the recording spans charge→session stop,
    # not charge→FC. The pipeline is finalised only at stop_for_session.
    assert pipeline.stopped is False
    assert detected.active is True
    assert detected.audio_running is True
    assert [window.sequence_number for window in backend.windows] == [1]
    assert [event.kind for event in session.event_timeline] == [
        "beans_added",
        "first_crack_detected",
    ]
    # FC is backdated to the confirming-window onset (seq 1 starts at 505.0,
    # elapsed 5.0), not the detector timestamp 506.0 (#168).
    assert session.first_crack_monotonic_seconds == 5.0

    # The real roast end finalises capture + the recorder (#181).
    stopped = runtime.stop_for_session(session.id, reason="roast complete")
    assert pipeline.stopped is True
    assert stopped.active is False
    assert stopped.audio_running is False


def test_inference_timing_excludes_store_work_and_tracks_explicit_hop_overruns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful adapter calls exclude delayed store work and track overruns."""
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    store.record_event(session, "beans_added")
    pipeline = FakeAudioPipeline(
        (
            _audio_window(sequence_number=1, started_at_monotonic_seconds=500.0),
            _audio_window(sequence_number=2, started_at_monotonic_seconds=500.25),
        )
    )
    backend = TimedDetectorBackend(
        (
            FirstCrackDetectorOutput(confirmed=False),
            FirstCrackDetectorOutput(confirmed=True, confidence=0.94),
        ),
        clock=clock,
        durations_seconds=(0.25, 0.125),
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            audio=AudioConfig(sample_rate=100, hop_seconds=0.25),
            first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0"),
        ),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
        monotonic_now=clock.monotonic_now,
    )

    original_record_observation = store.record_first_crack_window_observation
    original_record_detection = store.record_first_crack_detection_snapshot

    def delayed_record_observation(*args: Any, **kwargs: Any) -> None:
        clock.monotonic_value += 10.0
        original_record_observation(*args, **kwargs)

    def delayed_record_detection(*args: Any, **kwargs: Any) -> Any:
        clock.monotonic_value += 10.0
        return original_record_detection(*args, **kwargs)

    monkeypatch.setattr(store, "record_first_crack_window_observation", delayed_record_observation)
    monkeypatch.setattr(store, "record_first_crack_detection_snapshot", delayed_record_detection)

    runtime.start_for_session(session)
    snapshot = runtime.process_available_windows(session_store=store, session=session)

    assert snapshot.status == "detected"
    assert snapshot.last_inference_duration_ms == pytest.approx(125.0)
    assert snapshot.max_inference_duration_ms == pytest.approx(250.0)
    assert snapshot.inference_overrun_count == 1

    stopped = runtime.stop_for_session(session.id, reason="first session complete")
    assert stopped.last_inference_duration_ms == pytest.approx(125.0)
    assert stopped.max_inference_duration_ms == pytest.approx(250.0)
    assert stopped.inference_overrun_count == 1
    repeated_stopped = runtime.snapshot()
    assert repeated_stopped.last_inference_duration_ms == pytest.approx(125.0)
    assert repeated_stopped.max_inference_duration_ms == pytest.approx(250.0)
    assert repeated_stopped.inference_overrun_count == 1
    store.stop_session()
    next_session = store.start_session()
    reset = runtime.start_for_session(next_session)

    assert reset.last_inference_duration_ms == 0.0
    assert reset.max_inference_duration_ms == 0.0
    assert reset.inference_overrun_count == 0


def test_inference_timing_records_no_result_and_derived_hop_boundary() -> None:
    """No-result inference uses the rounded effective hop for an overrun."""
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    store.record_event(session, "beans_added")
    pipeline = FakeAudioPipeline(
        (_audio_window(sequence_number=1, started_at_monotonic_seconds=500.0),)
    )
    backend = TimedDetectorBackend(
        (FirstCrackDetectorOutput(confirmed=False),),
        clock=clock,
        durations_seconds=(0.25,),
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            # The nominal 300 ms hop is 1.2 samples and rounds down to 1 sample / 250 ms.
            audio=AudioConfig(sample_rate=4, window_seconds=0.5, overlap=0.4),
            first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0"),
        ),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
        monotonic_now=clock.monotonic_now,
    )

    runtime.start_for_session(session)
    snapshot = runtime.process_available_windows(session_store=store, session=session)

    assert snapshot.status == "pending"
    assert snapshot.last_inference_duration_ms == pytest.approx(250.0)
    assert snapshot.max_inference_duration_ms == pytest.approx(250.0)
    assert snapshot.inference_overrun_count == 1


def test_normal_inference_failure_records_timing_before_preserving_fault() -> None:
    """An integration failure still records its duration before existing fault handling."""
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    store.record_event(session, "beans_added")
    pipeline = FakeAudioPipeline(
        (_audio_window(sequence_number=1, started_at_monotonic_seconds=500.0),),
        overflow_count_last_minute=7,
        estimated_lost_audio_ms_last_minute=700.0,
        total_overflow_count=42,
        max_consecutive_overflow_count=9,
    )
    backend = TimedDetectorBackend(
        (FirstCrackDetectorOutput(confirmed=False),),
        clock=clock,
        durations_seconds=(0.25,),
        failure="normal inference failed",
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            audio=AudioConfig(sample_rate=100, hop_seconds=0.25),
            first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0"),
        ),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
        monotonic_now=clock.monotonic_now,
    )

    runtime.start_for_session(session)
    snapshot = runtime.process_available_windows(session_store=store, session=session)

    assert snapshot.status == "faulted"
    assert snapshot.reason == "First-crack detection failed: RuntimeError: normal inference failed"
    assert snapshot.last_inference_duration_ms == pytest.approx(250.0)
    assert snapshot.max_inference_duration_ms == pytest.approx(250.0)
    assert snapshot.inference_overrun_count == 1

    # Fault freezes capture and inference evidence. Repeated reads retain the
    # same runtime metrics while the existing 60-second rolling-overflow decay
    # still applies only to rolling fields.
    repeated = runtime.snapshot()
    assert repeated.last_inference_duration_ms == pytest.approx(250.0)
    assert repeated.max_inference_duration_ms == pytest.approx(250.0)
    assert repeated.inference_overrun_count == 1
    assert repeated.max_consecutive_overflow_count == 9
    clock.monotonic_value += 61.0
    decayed = runtime.snapshot()
    assert decayed.overflow_count_last_minute == 0
    assert decayed.estimated_lost_audio_ms_last_minute == 0.0
    assert decayed.total_overflow_count == 42
    assert decayed.max_consecutive_overflow_count == 9
    assert decayed.last_inference_duration_ms == pytest.approx(250.0)
    assert decayed.max_inference_duration_ms == pytest.approx(250.0)
    assert decayed.inference_overrun_count == 1


def test_post_drop_inference_failure_records_timing_before_preserving_fault() -> None:
    """Post-drop recovery inference records timing without changing its fault path."""
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    pipeline = FakeAudioPipeline(
        (_audio_window(sequence_number=1, started_at_monotonic_seconds=505.0),)
    )
    backend = TimedDetectorBackend(
        (FirstCrackDetectorOutput(confirmed=False),),
        clock=clock,
        durations_seconds=(0.25,),
        failure="post-drop inference failed",
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            audio=AudioConfig(sample_rate=100, window_seconds=0.5, overlap=0.5),
            first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0"),
        ),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
        monotonic_now=clock.monotonic_now,
    )

    runtime.start_for_session(session)
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    clock.monotonic_value = 520.0
    store.record_event(session, "beans_dropped")
    snapshot = runtime.process_pending_windows_after_drop(session_store=store, session=session)

    assert snapshot.status == "faulted"
    assert (
        snapshot.reason == "First-crack detection failed: RuntimeError: post-drop inference failed"
    )
    assert snapshot.last_inference_duration_ms == pytest.approx(250.0)
    assert snapshot.max_inference_duration_ms == pytest.approx(250.0)
    assert snapshot.inference_overrun_count == 1


def test_detector_paced_audio_runtime_drains_one_window_per_processing_tick() -> None:
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    backend = MockDetectorBackend(
        (
            FirstCrackDetectorOutput(confirmed=False),
            FirstCrackDetectorOutput(
                confirmed=True,
                confidence=0.94,
            ),
        )
    )
    pipeline = FakeAudioPipeline(
        (
            _audio_window(sequence_number=1, started_at_monotonic_seconds=505.0),
            _audio_window(sequence_number=2, started_at_monotonic_seconds=506.0),
        )
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0"),
            audio=AudioConfig(
                source="wav",
                wav_path=Path("replay.wav"),
                replay_mode="detector_paced",
            ),
        ),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
    )

    runtime.start_for_session(session)
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    clock.monotonic_value = 510.0
    pending = runtime.process_available_windows(session_store=store, session=session)
    detected = runtime.process_available_windows(session_store=store, session=session)

    assert pending.status == "pending"
    assert detected.status == "detected"
    assert pipeline.drain_limits == [1, 1]
    assert [window.sequence_number for window in backend.windows] == [1, 2]
    # Inferred timestamp backdates to the confirming-window onset (seq 2 starts
    # at 506.0, elapsed 6.0), not its window end 507.0 (#168).
    assert session.first_crack_monotonic_seconds == 6.0


def test_audio_runtime_reports_stopped_after_pipeline_stop_returns_running_snapshot() -> None:
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    backend = MockDetectorBackend(
        (
            FirstCrackDetectorOutput(
                confirmed=True,
                confidence=0.94,
                detected_at_monotonic_seconds=506.0,
            ),
        )
    )
    pipeline = FakeAudioPipeline(
        (_audio_window(sequence_number=1, started_at_monotonic_seconds=506.0),),
        running_after_stop=True,
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
    )

    runtime.start_for_session(session)
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    clock.monotonic_value = 510.0
    detected = runtime.process_available_windows(session_store=store, session=session)
    snapshot = runtime.snapshot()

    # #181: at first crack the capture pipeline keeps running, so the runtime
    # still reports active + audio_running. The recording spans charge→stop.
    assert detected.status == "detected"
    assert detected.active is True
    assert detected.audio_running is True
    assert snapshot.active is True
    assert snapshot.audio_running is True

    # Ordinary roast teardown clears handles even when a test double reports an
    # unconfirmed worker; only cold finalisation retains retry state.
    stopped = runtime.stop_for_session(session.id, reason="roast complete")
    assert pipeline.stopped is True
    assert stopped.active is False
    assert stopped.audio_running is False


def test_runtime_mic_levels_are_live_only_and_none_after_stop() -> None:
    """mic_*_dbfs report the LIVE signal, and are None once capture stops (#178).

    While audio capture runs, the runtime surfaces the meter's peak/RMS. After
    stop_for_session — even though the runtime keeps the last capture snapshot —
    the levels go None so a caller never reads a stale post-stop value (None
    means "no live signal", per the field's documented semantics).
    """
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    pipeline = FakeAudioPipeline(peak_dbfs=-6.02, rms_dbfs=-9.03)
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            MockDetectorBackend(()),
        ),
    )

    runtime.start_for_session(session)
    live = runtime.snapshot()
    assert live.audio_running is True
    assert live.mic_peak_dbfs == -6.02
    assert live.mic_rms_dbfs == -9.03

    stopped = runtime.stop_for_session(session.id, reason="roast complete")
    assert stopped.audio_running is False
    # The last capture snapshot is retained, but the stale levels are not surfaced.
    assert stopped.mic_peak_dbfs is None
    assert stopped.mic_rms_dbfs is None


def test_runtime_overflow_stats_survive_stop_unlike_live_mic_levels() -> None:
    """Overflow stats (#190 review finding) are the OPPOSITE of mic levels:
    they must SURVIVE stop_for_session, not go None/zero. An operator
    reviewing a roast right after drop/stop is exactly when the roast's
    overflow history matters most — zeroing it out at the moment it's
    needed would be a real observability gap.
    """
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    pipeline = FakeAudioPipeline(
        overflow_count_last_minute=7,
        estimated_lost_audio_ms_last_minute=700.0,
        total_overflow_count=42,
        max_consecutive_overflow_count=9,
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            MockDetectorBackend(()),
        ),
    )

    runtime.start_for_session(session)
    live = runtime.snapshot()
    assert live.overflow_count_last_minute == 7
    assert live.estimated_lost_audio_ms_last_minute == 700.0
    assert live.total_overflow_count == 42
    assert live.max_consecutive_overflow_count == 9

    stopped = runtime.stop_for_session(session.id, reason="roast complete")
    assert stopped.audio_running is False
    # Unlike mic_peak_dbfs/mic_rms_dbfs (live-only, correctly None here),
    # overflow stats carry through unchanged.
    assert stopped.overflow_count_last_minute == 7
    assert stopped.estimated_lost_audio_ms_last_minute == 700.0
    assert stopped.total_overflow_count == 42
    assert stopped.max_consecutive_overflow_count == 9


def test_runtime_overflow_rolling_fields_decay_60s_after_stop() -> None:
    """coffee-roaster-mcp#193 review finding: overflow_count_last_minute and
    estimated_lost_audio_ms_last_minute are contractually a trailing-60-
    SECOND rolling window (AudioCaptureSnapshot's docstring). Carrying them
    through unchanged at stop (the sibling test above, task #59) must not
    leave them frozen forever — a poll 60+ seconds after stop must see them
    decayed to zero, same as a live rolling window naturally would. The
    lifetime total_overflow_count is a whole-roast figure, not a rolling
    one, so it must stay frozen regardless of how long ago capture stopped.
    """
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    pipeline = FakeAudioPipeline(
        overflow_count_last_minute=7,
        estimated_lost_audio_ms_last_minute=700.0,
        total_overflow_count=42,
        max_consecutive_overflow_count=9,
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            MockDetectorBackend(()),
        ),
        monotonic_now=clock.monotonic_now,
    )

    runtime.start_for_session(session)
    runtime.stop_for_session(session.id, reason="roast complete")

    # A poll shortly after stop still sees the accurate figures.
    clock.monotonic_value += 30.0
    soon_after_stop = runtime.snapshot()
    assert soon_after_stop.overflow_count_last_minute == 7
    assert soon_after_stop.estimated_lost_audio_ms_last_minute == 700.0
    assert soon_after_stop.total_overflow_count == 42
    assert soon_after_stop.max_consecutive_overflow_count == 9

    # A poll 60+ seconds after stop must see the rolling fields decayed —
    # the lifetime total is untouched.
    clock.monotonic_value += 31.0
    long_after_stop = runtime.snapshot()
    assert long_after_stop.overflow_count_last_minute == 0
    assert long_after_stop.estimated_lost_audio_ms_last_minute == 0.0
    assert long_after_stop.total_overflow_count == 42
    assert long_after_stop.max_consecutive_overflow_count == 9


def test_runtime_overflow_rolling_fields_decay_from_last_live_poll_when_stop_itself_fails() -> None:
    """coffee-roaster-mcp#193 review finding, round 2: decay must be keyed
    off the AGE of the events behind the aggregate — the LAST LIVE poll
    that actually observed them — not off time-since-STOP as a proxy.
    Normally `stop_for_session`'s own `pipeline.stop()` call is itself a
    fresh live read, so its "as of" instant IS the stop instant. But if
    `pipeline.stop()` itself RAISES, `_last_capture_snapshot` is never
    refreshed by that call — it retains whatever the LAST SUCCESSFUL live
    poll observed, which can be arbitrarily older than "now" the moment
    stop_for_session returns. Decay must measure from that live poll's
    true age, not incorrectly reset the clock to the (failed) stop attempt.
    """
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()

    class _StopFailingPipeline(FakeAudioPipeline):
        def stop(self, *, timeout_seconds: float = 1.0) -> AudioCaptureSnapshot:
            raise AudioCaptureError("device unplugged mid-stop")

    pipeline = _StopFailingPipeline(
        overflow_count_last_minute=7,
        estimated_lost_audio_ms_last_minute=700.0,
        total_overflow_count=42,
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            MockDetectorBackend(()),
        ),
        monotonic_now=clock.monotonic_now,
    )

    runtime.start_for_session(session)
    # One live poll observes the aggregate — this is the true "as of" instant.
    live_poll = runtime.snapshot()
    assert live_poll.overflow_count_last_minute == 7

    # A long stretch passes with capture still running but no further poll —
    # the aggregate is now 90 seconds old.
    clock.monotonic_value += 90.0

    # stop_for_session's own pipeline.stop() call RAISES, so it can never
    # refresh _last_capture_snapshot with a fresh stop-instant read — the
    # 90-second-old live poll is all that remains.
    stopped = runtime.stop_for_session(session.id, reason="roast complete")
    # Ordinary-stop teardown clears runtime handles even when stop itself fails.
    assert stopped.status == "faulted"
    assert stopped.active is False
    assert stopped.overflow_count_last_minute == 0
    assert stopped.estimated_lost_audio_ms_last_minute == 0.0
    # The lifetime total survives regardless of decay.
    assert stopped.total_overflow_count == 42


def test_audio_runtime_can_discard_queued_pre_t0_windows() -> None:
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    backend = MockDetectorBackend(
        (
            FirstCrackDetectorOutput(
                confirmed=True,
                confidence=0.94,
                detected_at_monotonic_seconds=506.0,
            ),
        )
    )
    pipeline = FakeAudioPipeline(
        (
            _audio_window(sequence_number=1, started_at_monotonic_seconds=501.0),
            _audio_window(sequence_number=2, started_at_monotonic_seconds=502.0),
        )
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
    )

    runtime.start_for_session(session)
    discarded = runtime.discard_queued_windows_for_session(
        session.id,
        reason="automatic T0 boundary",
    )
    pipeline.add_window(_audio_window(sequence_number=3, started_at_monotonic_seconds=506.0))
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    clock.monotonic_value = 510.0
    detected = runtime.process_available_windows(session_store=store, session=session)

    assert discarded.queued_window_count == 0
    assert discarded.reason == "automatic T0 boundary"
    assert detected.status == "detected"
    assert [window.sequence_number for window in backend.windows] == [3]
    assert [event.kind for event in session.event_timeline] == [
        "beans_added",
        "first_crack_detected",
    ]


def test_audio_runtime_keeps_pending_status_when_detector_does_not_confirm() -> None:
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    store.record_event(session, "beans_added")
    backend = MockDetectorBackend((FirstCrackDetectorOutput(confirmed=False),))
    pipeline = FakeAudioPipeline((_audio_window(sequence_number=3),))
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
    )

    runtime.start_for_session(session)
    snapshot = runtime.process_available_windows(session_store=store, session=session)

    assert snapshot.status == "pending"
    assert snapshot.processed_window_count == 1
    assert pipeline.stopped is False
    assert [event.kind for event in session.event_timeline] == ["beans_added"]


def test_audio_runtime_records_earliest_positive_after_confirmation() -> None:
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    clock.monotonic_value = 500.0
    store.record_event(session, "beans_added")
    backend = MockDetectorBackend(
        (
            FirstCrackDetectorOutput(confirmed=True, confidence=0.61),
            FirstCrackDetectorOutput(confirmed=False, confidence=0.2),
            FirstCrackDetectorOutput(confirmed=True, confidence=0.82),
            FirstCrackDetectorOutput(confirmed=True, confidence=0.91),
        )
    )
    pipeline = FakeAudioPipeline(
        (
            _audio_window(sequence_number=1, started_at_monotonic_seconds=503.0),
            _audio_window(sequence_number=2, started_at_monotonic_seconds=506.0),
            _audio_window(sequence_number=3, started_at_monotonic_seconds=509.0),
            _audio_window(sequence_number=4, started_at_monotonic_seconds=512.0),
        )
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            first_crack=FirstCrackConfig(
                mode="audio",
                confidence_threshold=0.6,
                min_positive_windows=3,
                confirmation_window_seconds=20.0,
            )
        ),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
    )

    runtime.start_for_session(session)
    clock.monotonic_value = 515.0
    detected = runtime.process_available_windows(session_store=store, session=session)

    assert detected.status == "detected"
    # Backdated to the onset of the earliest positive window (seq 1 starts at
    # 503.0, elapsed 3.0), not its window end 504.0 (#168).
    assert session.first_crack_monotonic_seconds == 3.0
    assert session.event_timeline[-1].payload["window_sequence_number"] == 1
    assert session.event_timeline[-1].payload["confirmed_by_window_sequence_number"] == 4
    assert session.event_timeline[-1].payload["positive_window_count"] == 3


def test_detector_paced_wav_replay_preserves_source_audio_timeline() -> None:
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    store.record_event(session, "beans_added")
    backend = MockDetectorBackend((FirstCrackDetectorOutput(confirmed=True),))
    pipeline = FakeAudioPipeline(
        (_audio_window(sequence_number=4, started_at_monotonic_seconds=504.0),)
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            first_crack=FirstCrackConfig(mode="audio"),
            audio=AudioConfig(source="wav", replay_mode="detector_paced"),
        ),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
    )

    runtime.start_for_session(session)
    detected = runtime.process_available_windows(session_store=store, session=session)

    assert detected.status == "detected"
    # Backdated to the confirming-window onset (504.0, elapsed 4.0), not the
    # inferred window end 505.0 (#168).
    assert session.first_crack_monotonic_seconds == 4.0


def test_audio_runtime_reports_unavailable_artifact_errors_without_crashing() -> None:
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()

    def adapter_factory(config: FirstCrackConfig) -> FirstCrackDetectorAdapter:
        raise ArtifactResolutionError("missing onnx/int8/model_quantized.onnx")

    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=lambda _: FakeAudioPipeline(),
        detector_adapter_factory=adapter_factory,
    )

    snapshot = runtime.start_for_session(session)

    assert snapshot.status == "unavailable"
    assert "missing onnx/int8/model_quantized.onnx" in (snapshot.reason or "")
    assert snapshot.active is False


def test_failed_audio_capture_start_remains_a_retryable_finalisation_failure() -> None:
    """An attempted but failed capture start cannot become not-applicable teardown."""
    session = RoastSessionStore().start_session(purpose="cold_characterisation")

    def fail_pipeline(_config: AudioConfig) -> FakeAudioPipeline:
        raise AudioCaptureError("input unavailable")

    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=fail_pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config, _resolved_detector_artifacts(), MockDetectorBackend(())
        ),
    )

    assert runtime.start_for_session(session).status == "unavailable"
    assert runtime.finalise_for_session(session.id) == (
        "stop_failed",
        "Audio capture did not start.",
        False,
    )


def test_unexpected_capture_preparation_failure_remains_a_finalisation_failure() -> None:
    """An unexpected capture setup error cannot become not-applicable teardown."""
    session = RoastSessionStore().start_session(purpose="cold_characterisation")

    def fail_pipeline(_config: AudioConfig) -> FakeAudioPipeline:
        raise RuntimeError("backend setup failed")

    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=fail_pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config, _resolved_detector_artifacts(), MockDetectorBackend(())
        ),
    )

    snapshot = runtime.start_for_session(session)
    assert snapshot.status == "unavailable"
    assert "RuntimeError: backend setup failed" in (snapshot.reason or "")
    assert runtime.finalise_for_session(session.id)[0] == "stop_failed"


def test_audio_runtime_reports_capture_and_detector_faults() -> None:
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    capture_session = store.start_session()
    store.record_event(capture_session, "beans_added")
    capture_runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=lambda _: FakeAudioPipeline(latest_error="device lost"),
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            MockDetectorBackend(()),
        ),
    )

    capture_runtime.start_for_session(capture_session)
    capture_fault = capture_runtime.process_available_windows(
        session_store=store,
        session=capture_session,
    )

    second_store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    second_session = second_store.start_session()
    second_store.record_event(second_session, "beans_added")
    detector_runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=lambda _: FakeAudioPipeline((_audio_window(),)),
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            MockDetectorBackend(()),
        ),
    )

    detector_runtime.start_for_session(second_session)
    detector_fault = detector_runtime.process_available_windows(
        session_store=second_store,
        session=second_session,
    )

    assert capture_fault.status == "faulted"
    assert capture_fault.reason == "Audio capture failed: device lost"
    assert detector_fault.status == "faulted"
    assert "First-crack detection failed" in (detector_fault.reason or "")


def test_audio_runtime_stops_on_terminal_session_transition() -> None:
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    store.record_event(session, "beans_added")
    pipeline = FakeAudioPipeline((_audio_window(),))
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            MockDetectorBackend((FirstCrackDetectorOutput(confirmed=False),)),
        ),
    )

    runtime.start_for_session(session)
    snapshot = runtime.stop_for_session(session.id, reason="beans dropped")

    assert pipeline.stopped is True
    assert snapshot.status == "pending"
    assert snapshot.active is False
    assert (
        snapshot.reason == "Audio first-crack detection stopped before confirmation: beans dropped."
    )


def _audio_window(
    *,
    sequence_number: int = 0,
    started_at_monotonic_seconds: float = 505.0,
) -> AudioWindow:
    return AudioWindow(
        sequence_number=sequence_number,
        input_device="fake-mic",
        sample_rate=16_000,
        started_at_monotonic_seconds=started_at_monotonic_seconds,
        duration_seconds=1.0,
        samples=(0.0,) * 16_000,
    )


def _resolved_detector_artifacts() -> ResolvedDetectorArtifacts:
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


def test_build_session_recorder_disabled_returns_none() -> None:
    from coffee_roaster_mcp.config import RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import build_session_recorder

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()

    # Disabled entirely.
    assert (
        build_session_recorder(AppConfig(recording=RecordingConfig(enabled=False)), session) is None
    )
    # Enabled but not autocapture (v1 only wires autocapture).
    assert (
        build_session_recorder(
            AppConfig(recording=RecordingConfig(enabled=True, autocapture=False)),
            session,
        )
        is None
    )


def test_build_session_recorder_uses_export_location_and_session_id(tmp_path: Path) -> None:
    from coffee_roaster_mcp.audio import RoastAudioRecorder
    from coffee_roaster_mcp.config import RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import build_session_recorder

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    config = AppConfig(
        audio=AudioConfig(sample_rate=22_050),
        recording=RecordingConfig(
            enabled=True,
            autocapture=True,
            export_location=tmp_path / "captures",
        ),
    )

    recorder = build_session_recorder(config, session)

    assert isinstance(recorder, RoastAudioRecorder)
    # No metadata → fallback origin=session.id, roast_num=0; mic1 WAV name.
    assert recorder.wav_path == tmp_path / "captures" / session.id / f"mic1-{session.id}-roast0.wav"
    assert recorder.sidecar_path == tmp_path / "captures" / session.id / "roast.recording.json"
    # sample_rate falls back to the detector audio.sample_rate.
    assert recorder.sample_rate == 22_050


def test_build_session_recorder_defaults_export_under_log_dir(tmp_path: Path) -> None:
    from coffee_roaster_mcp.audio import RoastAudioRecorder
    from coffee_roaster_mcp.config import LoggingConfig, RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import build_session_recorder

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    config = AppConfig(
        logging=LoggingConfig(log_dir=tmp_path / "logs"),
        recording=RecordingConfig(enabled=True, autocapture=True),
    )

    recorder = build_session_recorder(config, session)

    assert isinstance(recorder, RoastAudioRecorder)
    # With no export_location, captures land under the gitignored log dir.
    assert (
        recorder.wav_path
        == tmp_path / "logs" / "captures" / session.id / f"mic1-{session.id}-roast0.wav"
    )


def test_default_pipeline_factory_passes_recorder(monkeypatch: pytest.MonkeyPatch) -> None:
    import coffee_roaster_mcp.first_crack_runtime as runtime_module
    from coffee_roaster_mcp.config import RecordingConfig

    captured: dict[str, object] = {}

    def fake_build_pipeline(config: AudioConfig, *, recorder: object = None) -> FakeAudioPipeline:
        captured["recorder"] = recorder
        return FakeAudioPipeline()

    monkeypatch.setattr(runtime_module, "build_audio_capture_pipeline", fake_build_pipeline)

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0"),
            recording=RecordingConfig(enabled=True, autocapture=True),
        ),
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            MockDetectorBackend(()),
        ),
    )

    snapshot = runtime.start_for_session(session)

    # The default factory built the pipeline with the session recorder teed in.
    assert snapshot.status == "pending"
    assert captured["recorder"] is not None


def test_default_pipeline_tees_generated_wav_into_real_recorder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ordinary default pipeline records generated WAV samples without a device."""
    import struct
    import wave

    import coffee_roaster_mcp.audio as audio_module
    from coffee_roaster_mcp.audio import RoastAudioRecorder, WavAudioInput
    from coffee_roaster_mcp.config import RecordingConfig

    source = tmp_path / "source.wav"
    with wave.open(str(source), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16_000)
        wav_file.writeframes(struct.pack("<32000h", *([1024] * 32_000)))
    read_started = Event()

    class EventedWavInput:
        def __init__(self) -> None:
            self._source = WavAudioInput(source, sample_rate=16_000)

        def read_samples(self, sample_count: int) -> Sequence[float]:
            read_started.set()
            return self._source.read_samples(sample_count)

        def close(self) -> None:
            self._source.close()

    def wav_input(_settings: AudioCaptureSettings) -> EventedWavInput:
        return EventedWavInput()

    monkeypatch.setattr(audio_module, "build_configured_audio_input", wav_input)
    store = RoastSessionStore()
    session = store.start_session()
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            audio=AudioConfig(source="microphone", sample_rate=16_000),
            first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0"),
            recording=RecordingConfig(
                enabled=True, autocapture=True, export_location=tmp_path / "out"
            ),
        ),
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config, _resolved_detector_artifacts(), MockDetectorBackend(())
        ),
    )
    runtime.start_for_session(session)
    assert read_started.wait(timeout=1.0)
    assert runtime.finalise_for_session(session.id) == ("stopped", None, False)
    recorder, plan = runtime.recording_for_session(session.id)
    assert isinstance(recorder, RoastAudioRecorder)
    assert plan is not None and plan.primary_wav.is_file()


def test_build_session_recorder_milestones_track_session(tmp_path: Path) -> None:
    from coffee_roaster_mcp.config import RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import (
        build_session_recorder,
        recording_relative_milestones,
    )

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    config = AppConfig(
        recording=RecordingConfig(
            enabled=True,
            autocapture=True,
            export_location=tmp_path,
            sample_rate=16_000,
        ),
    )

    recorder = build_session_recorder(config, session)
    assert recorder is not None

    # Before any milestone, both are None (recording start unknown → raw values).
    assert recording_relative_milestones(session, recording_started_monotonic_seconds=None) == {
        "beans_added": None,
        "first_crack": None,
    }

    # The provider reads the LIVE session, so later milestones surface.
    session.beans_added_monotonic_seconds = 12.0
    session.first_crack_monotonic_seconds = 95.5
    assert recording_relative_milestones(session, recording_started_monotonic_seconds=None) == {
        "beans_added": 12.0,
        "first_crack": 95.5,
    }


def test_recording_relative_milestones_are_rebased_to_recording_start() -> None:
    """A milestone's sidecar value equals (milestone_session_elapsed - rec_start)."""
    from coffee_roaster_mcp.first_crack_runtime import recording_relative_milestones

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()

    # Session started at monotonic 500.0 (ClockHarness). Recording began 3.5 s
    # later, at absolute monotonic 503.5 — i.e. 3.5 s into the session.
    assert session.monotonic_start == 500.0
    recording_started = 503.5
    recording_start_session_elapsed = recording_started - session.monotonic_start

    # Milestones in SESSION-elapsed seconds (as the session stores them).
    session.beans_added_monotonic_seconds = 12.0
    session.first_crack_monotonic_seconds = 95.5

    milestones = recording_relative_milestones(
        session, recording_started_monotonic_seconds=recording_started
    )

    # Each is genuinely recording-relative: session-elapsed minus the recording
    # start (in the same session-elapsed domain).
    assert milestones["beans_added"] == round(12.0 - recording_start_session_elapsed, 6)
    assert milestones["first_crack"] == round(95.5 - recording_start_session_elapsed, 6)
    assert milestones["beans_added"] == 8.5
    assert milestones["first_crack"] == 92.0


def test_built_recorder_writes_recording_relative_milestones(tmp_path: Path) -> None:
    """End to end: the sidecar from build_session_recorder carries rebased milestones."""
    import json

    from coffee_roaster_mcp.config import RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import build_session_recorder

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    recorder = build_session_recorder(
        AppConfig(
            recording=RecordingConfig(
                enabled=True,
                autocapture=True,
                export_location=tmp_path,
                sample_rate=8,
            ),
        ),
        session,
    )
    assert recorder is not None

    recorder.begin()
    recording_started = recorder.started_monotonic_seconds
    assert recording_started is not None
    recording_start_session_elapsed = recording_started - session.monotonic_start

    # Milestones recorded (in session-elapsed seconds) after recording started.
    session.beans_added_monotonic_seconds = 12.0
    session.first_crack_monotonic_seconds = 95.5
    recorder.write_samples((0.1,) * 8)
    recorder.close()

    sidecar = json.loads(
        (tmp_path / session.id / "roast.recording.json").read_text(encoding="utf-8")
    )
    # The closure rebased both milestones onto the recording clock.
    assert sidecar["milestones"]["beans_added"] == round(12.0 - recording_start_session_elapsed, 6)
    assert sidecar["milestones"]["first_crack"] == round(95.5 - recording_start_session_elapsed, 6)


def test_recording_relative_milestones_first_crack_override_bypasses_session_field() -> None:
    """recording_relative_milestones's override wins over session.first_crack_monotonic_seconds
    without ever touching the session field itself (coffee-roaster-mcp#191)."""
    from coffee_roaster_mcp.first_crack_runtime import recording_relative_milestones

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()

    # The session's own field stays None (a post-drop crack never writes it).
    assert session.first_crack_monotonic_seconds is None

    milestones = recording_relative_milestones(
        session,
        recording_started_monotonic_seconds=None,
        first_crack_override_monotonic_seconds=42.5,
    )

    assert milestones["first_crack"] == 42.5
    assert session.first_crack_monotonic_seconds is None  # still untouched

    # Omitting the override falls back to the session's own value, unchanged.
    session.first_crack_monotonic_seconds = 10.0
    fallback = recording_relative_milestones(session, recording_started_monotonic_seconds=None)
    assert fallback["first_crack"] == 10.0


def test_built_recorder_recovers_first_crack_milestone_from_holder_not_session(
    tmp_path: Path,
) -> None:
    """End to end (coffee-roaster-mcp#191): a value written into the
    recovered_first_crack_holder overrides the sidecar's first_crack
    milestone WITHOUT ever writing session.first_crack_monotonic_seconds or a
    first_crack_detected timeline event — proving the recording and the
    session event log are genuinely independent contracts, exactly as
    process_pending_windows_after_drop relies on.
    """
    import json

    from coffee_roaster_mcp.config import RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import build_session_recorder

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    recovered_first_crack_holder: list[float | None] = []
    recorder = build_session_recorder(
        AppConfig(
            recording=RecordingConfig(
                enabled=True,
                autocapture=True,
                export_location=tmp_path,
                sample_rate=8,
            ),
        ),
        session,
        recovered_first_crack_holder=recovered_first_crack_holder,
    )
    assert recorder is not None

    recorder.begin()
    recording_started = recorder.started_monotonic_seconds
    assert recording_started is not None
    recording_start_session_elapsed = recording_started - session.monotonic_start

    session.beans_added_monotonic_seconds = 12.0
    store.record_event(session, "beans_added")
    store.record_event(session, "beans_dropped")
    assert session.phase == "dropped"
    # Simulate process_pending_windows_after_drop writing a recovered
    # SESSION-ELAPSED first-crack timestamp into the holder — never into
    # session.first_crack_monotonic_seconds and never as a timeline event.
    recovered_first_crack_holder.append(95.5)

    recorder.write_samples((0.1,) * 8)
    recorder.close()

    sidecar = json.loads(
        (tmp_path / session.id / "roast.recording.json").read_text(encoding="utf-8")
    )
    assert sidecar["milestones"]["first_crack"] == round(95.5 - recording_start_session_elapsed, 6)
    # The control-timeline contract stays untouched by the recovery.
    assert session.first_crack_monotonic_seconds is None
    assert "first_crack_detected" not in [event.kind for event in session.event_timeline]


def test_process_pending_windows_after_drop_recovers_holder_and_logs_loudly(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """process_pending_windows_after_drop recovers the holder and logs a
    WARNING breadcrumb (coffee-roaster-mcp#191): a complete pre-drop window
    (end <= drop cutoff) is classified after beans_dropped, written into
    _recovered_first_crack_holder, and never touches the session timeline.
    """
    import logging

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    backend = TimedDetectorBackend(
        (
            FirstCrackDetectorOutput(
                confirmed=True, confidence=0.94, detected_at_monotonic_seconds=506.0
            ),
        ),
        clock=clock,
        durations_seconds=(0.25,),
    )
    # The window's end (505.0 + 1.0 = 506.0) is strictly before the drop at
    # session-elapsed 20.0 (absolute 520.0) — a genuinely complete pre-drop
    # window, the case #191 reports.
    pipeline = FakeAudioPipeline(
        (_audio_window(sequence_number=1, started_at_monotonic_seconds=505.0),)
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            audio=AudioConfig(sample_rate=100, hop_seconds=0.25),
            first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0"),
        ),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
        monotonic_now=clock.monotonic_now,
    )
    runtime.start_for_session(session)
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    clock.monotonic_value = 520.0
    store.record_event(session, "beans_dropped")
    assert session.phase == "dropped"

    with caplog.at_level(logging.WARNING, logger="coffee_roaster_mcp.first_crack_runtime"):
        result = runtime.process_pending_windows_after_drop(session_store=store, session=session)

    assert result.status == "detected"
    assert result.last_inference_duration_ms == pytest.approx(250.0)
    assert result.max_inference_duration_ms == pytest.approx(250.0)
    assert result.inference_overrun_count == 1
    assert any(
        "recovered" in record.message and "coffee-roaster-mcp#191" in record.message
        for record in caplog.records
    )
    # Backdated crack onset (window seq 1 starts at 505.0, absolute) rebased
    # into SESSION-ELAPSED: 505.0 - session.monotonic_start (500.0) = 5.0.
    recovered_holder = runtime._recovered_first_crack_holder  # noqa: SLF001 # pyright: ignore[reportPrivateUsage]
    assert recovered_holder == [5.0]
    # The control timeline stays untouched — the whole point of #191's fix.
    assert session.first_crack_monotonic_seconds is None
    assert [event.kind for event in session.event_timeline] == ["beans_added", "beans_dropped"]


def test_process_pending_windows_after_drop_rejects_a_precharge_candidate() -> None:
    """A recovered milestone must not be seeded by a pre-charge candidate
    window (coffee-roaster-mcp#192 follow-up on #191).

    With min_positive_windows > 1, a positive window whose capture STARTED
    before beans_added can still reach the detector adapter: the live path
    (process_available_windows) is gated on session.phase == "roasting" at
    the METHOD level, so nothing drains while phase is still "pre_roast" —
    but the moment beans_added flips the phase, whatever is still sitting in
    the pipeline's queue from before the charge is drained for the first
    time and fed to the adapter, with no check on the window's own start
    time. That candidate then sits in the adapter's rolling
    confirmation-window state and can be completed by a SECOND positive
    window that only gets classified post-drop via
    process_pending_windows_after_drop (the #191 straggler-drain path),
    producing a recovered onset that is seeded by pre-charge audio (empty
    drum rattle, charge pour — both crack-like transients) rather than a
    real first-crack window.
    """
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    backend = MockDetectorBackend(
        (
            # Window 1: PRE-CHARGE, started at 490.0 — drained only once
            # beans_added flips phase to "roasting" at 505.0.
            FirstCrackDetectorOutput(
                confirmed=True, confidence=0.9, detected_at_monotonic_seconds=491.0
            ),
            # Window 2: the genuine #191 straggler — completes but isn't
            # drained until AFTER the drop.
            FirstCrackDetectorOutput(
                confirmed=True, confidence=0.94, detected_at_monotonic_seconds=506.0
            ),
        )
    )
    pipeline = FakeAudioPipeline(
        (_audio_window(sequence_number=1, started_at_monotonic_seconds=490.0),)
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0", min_positive_windows=2)
        ),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
    )
    runtime.start_for_session(session)

    # Pre-charge: window 1 is queued but the live path is a no-op (phase is
    # still "pre_roast") — this mirrors
    # test_audio_runtime_processes_after_beans_added_and_records_once's
    # pre_t0 assertion.
    pre_t0 = runtime.process_available_windows(session_store=store, session=session)
    assert pre_t0.queued_window_count == 1

    # beans_added flips phase to "roasting"; the NEXT call drains window 1
    # for the first time and feeds it to the adapter as the first positive
    # candidate, even though its capture started before the charge.
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    after_charge = runtime.process_available_windows(session_store=store, session=session)
    assert after_charge.status == "pending"  # only 1 of 2 required candidates so far

    # A second, genuinely post-charge positive window is captured but not
    # drained by the live path before the drop fires (the #191 scenario).
    pipeline.add_window(_audio_window(sequence_number=2, started_at_monotonic_seconds=505.5))
    clock.monotonic_value = 520.0
    store.record_event(session, "beans_dropped")

    result = runtime.process_pending_windows_after_drop(session_store=store, session=session)

    recovered_holder = runtime._recovered_first_crack_holder  # noqa: SLF001 # pyright: ignore[reportPrivateUsage]
    assert result.status != "detected", (
        "a recovered milestone must not be confirmed by a candidate whose "
        "window started before beans_added"
    )
    assert recovered_holder == []
    assert session.first_crack_monotonic_seconds is None


def test_process_pending_windows_after_drop_rejects_a_straddling_window() -> None:
    """A window whose END is at/after the drop is rejected (coffee-roaster-mcp#191):
    the drop's own cascading-beans clatter is acoustically crack-like, so a
    straddling window's tail could confirm a phantom milestone."""
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    backend = MockDetectorBackend(
        (
            FirstCrackDetectorOutput(
                confirmed=True, confidence=0.94, detected_at_monotonic_seconds=506.0
            ),
        )
    )
    # started_at=505.0 + duration=20.0 => end=525.0, AFTER the drop at
    # session-elapsed 20.0 (absolute 520.0) — a straddler.
    pipeline = FakeAudioPipeline(
        (
            AudioWindow(
                sequence_number=1,
                input_device="fake-mic",
                sample_rate=16_000,
                started_at_monotonic_seconds=505.0,
                duration_seconds=20.0,
                samples=(0.0,) * 16_000,
            ),
        )
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
    )
    runtime.start_for_session(session)
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    clock.monotonic_value = 520.0
    store.record_event(session, "beans_dropped")

    result = runtime.process_pending_windows_after_drop(session_store=store, session=session)

    assert result.status != "detected"
    recovered_holder = runtime._recovered_first_crack_holder  # noqa: SLF001 # pyright: ignore[reportPrivateUsage]
    assert recovered_holder == []
    assert session.first_crack_monotonic_seconds is None
    assert backend.windows == []  # the detector was never even invoked
    assert result.last_inference_duration_ms == 0.0
    assert result.max_inference_duration_ms == 0.0
    assert result.inference_overrun_count == 0


def test_process_pending_windows_after_drop_times_no_detection_result() -> None:
    """An eligible post-drop adapter call records a no-result duration."""
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    backend = TimedDetectorBackend(
        (FirstCrackDetectorOutput(confirmed=False),),
        clock=clock,
        durations_seconds=(0.125,),
    )
    pipeline = FakeAudioPipeline(
        (_audio_window(sequence_number=1, started_at_monotonic_seconds=505.0),)
    )
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            audio=AudioConfig(sample_rate=100, hop_seconds=0.25),
            first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0"),
        ),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
        monotonic_now=clock.monotonic_now,
    )
    runtime.start_for_session(session)
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    clock.monotonic_value = 520.0
    store.record_event(session, "beans_dropped")

    result = runtime.process_pending_windows_after_drop(session_store=store, session=session)

    assert result.status == "pending"
    assert result.last_inference_duration_ms == pytest.approx(125.0)
    assert result.max_inference_duration_ms == pytest.approx(125.0)
    assert result.inference_overrun_count == 0


def test_process_pending_windows_after_drop_skips_detector_paced_wav_replay() -> None:
    """Detector-paced WAV replay is a test/replay concern with its own
    deterministic clock, not a live drop race — the post-drop drain no-ops
    for it rather than draining against a mismatched clock domain (#191)."""
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    pipeline = FakeAudioPipeline((_audio_window(sequence_number=1),))
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0"),
            audio=AudioConfig(
                source="wav",
                wav_path=Path("replay.wav"),
                replay_mode="detector_paced",
            ),
        ),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            MockDetectorBackend(()),
        ),
    )
    runtime.start_for_session(session)
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    clock.monotonic_value = 520.0
    store.record_event(session, "beans_dropped")

    result = runtime.process_pending_windows_after_drop(session_store=store, session=session)

    assert result.status == "pending"
    assert pipeline.drain_limits == []  # never even drained


def test_process_pending_windows_after_drop_noops_when_mode_is_not_audio() -> None:
    """A non-audio first-crack mode is a safe no-op (#191): the "pending"
    status/pipeline pair this method needs never exists outside audio mode."""
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="disabled")),
    )
    runtime.start_for_session(session)
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    clock.monotonic_value = 520.0
    store.record_event(session, "beans_dropped")

    result = runtime.process_pending_windows_after_drop(session_store=store, session=session)

    assert result.status == "disabled"


def test_process_pending_windows_after_drop_noops_without_a_drop_timestamp() -> None:
    """A session somehow reaching 'dropped'/'cooling' phase without
    beans_dropped_monotonic_seconds set is defensive-only, but must still
    no-op safely rather than crash (#191)."""
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    pipeline = FakeAudioPipeline((_audio_window(sequence_number=1),))
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            MockDetectorBackend(()),
        ),
    )
    runtime.start_for_session(session)
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    clock.monotonic_value = 520.0
    store.record_event(session, "beans_dropped")
    # Force the defensive gap directly: a real store always sets this
    # alongside the phase transition, so this line only guards against a
    # future refactor breaking that invariant.
    session.beans_dropped_monotonic_seconds = None

    result = runtime.process_pending_windows_after_drop(session_store=store, session=session)

    assert result.status == "pending"
    assert pipeline.drain_limits == []  # never even drained


def test_build_session_recorder_multi_device(tmp_path: Path) -> None:
    from coffee_roaster_mcp.audio import MultiDeviceRoastRecorder
    from coffee_roaster_mcp.config import RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import RecordingMetadata, build_session_recorder

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    config = AppConfig(
        recording=RecordingConfig(
            enabled=True,
            autocapture=True,
            export_location=tmp_path,
            devices=("USB PnP", "ATR2100x"),
        ),
    )

    recorder = build_session_recorder(
        config, session, metadata=RecordingMetadata(origin="brazil", roast_num=7)
    )

    assert isinstance(recorder, MultiDeviceRoastRecorder)
    # mic1 = the teed detector device; mic2 = the first additional device. WAVs
    # are named for the annotation pipeline: mic{N}-{origin}-roast{N}.wav.
    assert recorder.wav_path == tmp_path / session.id / "mic1-brazil-roast7.wav"
    assert recorder.additional_wav_paths == (tmp_path / session.id / "mic2-brazil-roast7.wav",)


@pytest.mark.parametrize("devices", (("USB PnP",), ("USB PnP", "ATR2100x", "Mic 3")))
def test_recording_artifact_plan_matches_built_recorder_paths(
    tmp_path: Path, devices: tuple[str, ...]
) -> None:
    """Single and multi-device recorder construction preserves the pure artifact plan."""
    from coffee_roaster_mcp.first_crack_runtime import (
        RecordingMetadata,
        build_session_recorder,
        plan_session_recording_artifacts,
    )

    session = RoastSessionStore().start_session()
    config = AppConfig(
        recording=RecordingConfig(
            enabled=True,
            autocapture=True,
            export_location=tmp_path,
            devices=devices,
        )
    )
    metadata = RecordingMetadata(origin="brazil", roast_num=7)
    plan = plan_session_recording_artifacts(config, session, metadata)
    recorder = build_session_recorder(config, session, metadata=metadata)

    assert plan is not None and recorder is not None
    assert cast(Any, recorder).wav_path == plan.primary_wav
    assert cast(Any, recorder).sidecar_path == plan.recording_sidecar
    assert cast(Any, recorder)._annotation_session.path == plan.annotation_session_sidecar
    assert getattr(recorder, "additional_wav_paths", ()) == plan.additional_wavs


def test_build_session_recorder_single_device_labels_wav(tmp_path: Path) -> None:
    from coffee_roaster_mcp.audio import RoastAudioRecorder
    from coffee_roaster_mcp.config import RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import RecordingMetadata, build_session_recorder

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    config = AppConfig(
        recording=RecordingConfig(
            enabled=True,
            autocapture=True,
            export_location=tmp_path,
            devices=("USB PnP",),
        ),
    )

    recorder = build_session_recorder(
        config, session, metadata=RecordingMetadata(origin="ethiopia", roast_num=3)
    )

    # A single configured device uses the single-stream recorder, mic1-named.
    assert isinstance(recorder, RoastAudioRecorder)
    assert recorder.wav_path == tmp_path / session.id / "mic1-ethiopia-roast3.wav"


def test_build_session_recorder_no_devices_is_v1_single(tmp_path: Path) -> None:
    from coffee_roaster_mcp.audio import RoastAudioRecorder
    from coffee_roaster_mcp.config import RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import build_session_recorder

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    config = AppConfig(
        recording=RecordingConfig(enabled=True, autocapture=True, export_location=tmp_path),
    )

    recorder = build_session_recorder(config, session)

    # No devices + no metadata → single stream, fallback origin=session.id/roast0.
    assert isinstance(recorder, RoastAudioRecorder)
    assert recorder.wav_path == tmp_path / session.id / f"mic1-{session.id}-roast0.wav"


def test_runtime_set_recording_metadata_flows_into_built_recorder(tmp_path: Path) -> None:
    from coffee_roaster_mcp.audio import RoastAudioRecorder
    from coffee_roaster_mcp.config import RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import build_session_recorder

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    config = AppConfig(
        recording=RecordingConfig(enabled=True, autocapture=True, export_location=tmp_path),
    )
    runtime = FirstCrackSessionRuntime(config=config)

    # The tool stores the metadata and echoes it back.
    stored = runtime.set_recording_metadata(origin="Brazil Cerrado", roast_num=12)
    assert stored.origin == "Brazil Cerrado"
    assert stored.roast_num == 12

    # The recorder consumes that exact metadata object to name the WAVs.
    recorder = build_session_recorder(config, session, metadata=stored)
    assert isinstance(recorder, RoastAudioRecorder)
    # Origin is slugified to [a-z0-9-]+ for the FC pipeline.
    assert recorder.wav_path.name == "mic1-brazil-cerrado-roast12.wav"


def test_set_recording_metadata_validates_input() -> None:
    runtime = FirstCrackSessionRuntime(config=AppConfig())
    with pytest.raises(ValueError, match="origin must not be blank"):
        runtime.set_recording_metadata(origin="  ", roast_num=1)
    with pytest.raises(ValueError, match="roast_num must be >= 0"):
        runtime.set_recording_metadata(origin="brazil", roast_num=-1)


def test_built_recorder_no_metadata_fallback_writes_valid_files(tmp_path: Path) -> None:
    """Finding: the no-metadata fallback (session_id / 0) still produces valid files."""
    import json

    from coffee_roaster_mcp.config import RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import build_session_recorder

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    recorder = build_session_recorder(
        AppConfig(
            recording=RecordingConfig(
                enabled=True, autocapture=True, export_location=tmp_path, sample_rate=8
            ),
        ),
        session,
        metadata=None,
    )
    assert recorder is not None

    recorder.begin()
    recorder.write_samples((0.2,) * 8)
    recorder.close()

    session_dir = tmp_path / session.id
    annotation_path = session_dir / f"{session.id}-roast0-session.json"
    assert annotation_path.exists()
    payload = json.loads(annotation_path.read_text(encoding="utf-8"))
    assert payload["origin"] == session.id  # fallback origin
    assert payload["roast_num"] == 0  # fallback roast number
    assert payload["mics"][0]["file"] == f"mic1-{session.id}-roast0.wav"
    # The WAV and recording sidecar are valid too.
    assert (session_dir / f"mic1-{session.id}-roast0.wav").exists()
    assert (session_dir / "roast.recording.json").exists()


def test_normalize_origin_slug_edge_cases() -> None:
    from coffee_roaster_mcp.first_crack_runtime import (
        _normalize_origin_slug,  # pyright: ignore[reportPrivateUsage]
    )

    assert _normalize_origin_slug("Brazil Cerrado") == "brazil-cerrado"
    assert _normalize_origin_slug("ETHIOPIA__yirgacheffe") == "ethiopia-yirgacheffe"
    assert _normalize_origin_slug("  !!  ") == "roast"  # empty after stripping → fallback
    assert _normalize_origin_slug("kenya-aa") == "kenya-aa"


def test_teed_stream_wav_uses_detector_sample_rate_not_recording_rate(tmp_path: Path) -> None:
    """Bug 1: the teed mic1 WAV header must use audio.sample_rate (the detector's
    real capture rate), NOT recording.sample_rate."""
    import wave

    from coffee_roaster_mcp.audio import RoastAudioRecorder
    from coffee_roaster_mcp.config import AudioConfig, RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import build_session_recorder

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    config = AppConfig(
        audio=AudioConfig(sample_rate=16_000),
        recording=RecordingConfig(
            enabled=True,
            autocapture=True,
            export_location=tmp_path,
            sample_rate=44_100,  # the WRONG rate for the teed detector stream
        ),
    )

    recorder = build_session_recorder(config, session)
    assert isinstance(recorder, RoastAudioRecorder)
    # The recorder's nominal rate is the detector rate, not recording.sample_rate.
    assert recorder.sample_rate == 16_000

    recorder.begin()
    recorder.write_samples((0.1,) * 16_000)  # 1.0 s of 16 kHz audio
    recorder.close()

    with wave.open(str(recorder.wav_path), "rb") as wav_file:
        assert wav_file.getframerate() == 16_000  # NOT 44_100
        frame_count = wav_file.getnframes()
    assert frame_count == 16_000
    # frame_count / rate gives the TRUE wall-clock duration (1.0 s), not 0.36 s.
    assert round(frame_count / wav_file.getframerate(), 3) == 1.0


def test_multi_device_teed_and_additional_rates_differ(tmp_path: Path) -> None:
    """Bug 1: mic1 (teed) uses audio.sample_rate; additional streams use
    recording.sample_rate."""
    import time
    import wave

    from coffee_roaster_mcp.audio import (
        AdditionalRecordingDevice,
        AudioInput,
        MultiDeviceRoastRecorder,
    )
    from coffee_roaster_mcp.config import AudioConfig, RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import RecordingMetadata, build_session_recorder

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    config = AppConfig(
        audio=AudioConfig(sample_rate=16_000),
        recording=RecordingConfig(
            enabled=True,
            autocapture=True,
            export_location=tmp_path,
            sample_rate=44_100,
            devices=("USB PnP", "ATR2100x"),
        ),
    )

    captured_rates: dict[str, int] = {}

    def factory(device: AdditionalRecordingDevice) -> AudioInput:
        # Record the rate the additional stream was configured with, then no-op
        # the capture (no hardware in tests).
        captured_rates[device.device_label] = device.sample_rate
        raise RuntimeError("not opening hardware in this test")

    recorder = build_session_recorder(
        config,
        session,
        metadata=RecordingMetadata(origin="brazil", roast_num=7),
    )
    assert isinstance(recorder, MultiDeviceRoastRecorder)

    # We cannot reach the private additional specs through build_session_recorder,
    # so re-create an equivalent recorder with a capturing factory to observe the
    # rate threaded into the additional device.
    observed = MultiDeviceRoastRecorder(
        detector_wav_path=tmp_path / "x" / "mic1-brazil-roast7.wav",
        detector_device_label="USB PnP",
        sidecar_path=tmp_path / "x" / "roast.recording.json",
        sample_rate=16_000,  # detector rate
        session_id="s",
        additional_devices=[
            AdditionalRecordingDevice(
                "ATR2100x", tmp_path / "x" / "mic2-brazil-roast7.wav", 44_100
            ),
        ],
        additional_input_factory=factory,
        stop_timeout_seconds=2.0,
    )
    observed.begin()
    time.sleep(0.05)
    observed.close()

    # The teed mic1 WAV header is the detector rate; the additional stream is the
    # recording rate.
    with wave.open(str(observed.wav_path), "rb") as wav_file:
        assert wav_file.getframerate() == 16_000
    assert captured_rates["ATR2100x"] == 44_100


def test_zero_frame_teed_stream_still_finalises_wav_and_both_sidecars(tmp_path: Path) -> None:
    """Bug 2: a teed stream that captures NO frames before close still produces a
    valid finalised mic1 WAV plus both JSON sidecars."""
    import json
    import wave

    from coffee_roaster_mcp.config import RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import build_session_recorder

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    recorder = build_session_recorder(
        AppConfig(
            recording=RecordingConfig(
                enabled=True, autocapture=True, export_location=tmp_path, sample_rate=16_000
            ),
        ),
        session,
        metadata=None,
    )
    assert recorder is not None

    # begin() then close() with NO write_samples in between (zero frames).
    recorder.begin()
    recorder.close()

    session_dir = tmp_path / session.id
    wav_path = session_dir / f"mic1-{session.id}-roast0.wav"
    # Valid, finalised WAV (not 0 bytes) with a correct header and 0 frames.
    assert wav_path.exists()
    assert wav_path.stat().st_size >= 44  # WAV header is 44 bytes
    with wave.open(str(wav_path), "rb") as wav_file:
        assert wav_file.getnframes() == 0
        assert wav_file.getframerate() == 16_000
    # BOTH sidecars written.
    annotation_path = session_dir / f"{session.id}-roast0-session.json"
    recording_sidecar = session_dir / "roast.recording.json"
    assert annotation_path.exists()
    assert recording_sidecar.exists()
    annotation = json.loads(annotation_path.read_text(encoding="utf-8"))
    assert annotation["mics"][0]["file"] == f"mic1-{session.id}-roast0.wav"


def test_set_recording_metadata_after_build_warns_and_is_not_applied(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Hardening: metadata set AFTER the recorder is built logs a warning and the
    WAV names stay fixed (it is not silently applied)."""
    import logging

    from coffee_roaster_mcp.config import RecordingConfig

    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(
            first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0"),
            recording=RecordingConfig(enabled=True, autocapture=True, export_location=tmp_path),
        ),
        audio_pipeline_factory=lambda _config: FakeAudioPipeline(),
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config, _resolved_detector_artifacts(), MockDetectorBackend(())
        ),
    )

    # Metadata BEFORE start: applied with no warning.
    with caplog.at_level(logging.WARNING, logger="coffee_roaster_mcp.first_crack_runtime"):
        runtime.set_recording_metadata(origin="early", roast_num=1)
    assert not any("arrived AFTER" in record.message for record in caplog.records)

    # Starting the roast builds the recorder for the active session.
    runtime.start_for_session(session)

    # Metadata AFTER the recorder was built now warns (non-silent).
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="coffee_roaster_mcp.first_crack_runtime"):
        runtime.set_recording_metadata(origin="late", roast_num=99)
    assert any("arrived AFTER" in record.message for record in caplog.records)

    # A new session resets the gate: metadata is accepted again without warning.
    runtime.stop_for_session(session.id, reason="done")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="coffee_roaster_mcp.first_crack_runtime"):
        runtime.set_recording_metadata(origin="next", roast_num=2)
    assert not any("arrived AFTER" in record.message for record in caplog.records)


# --- #181: recording must span charge→session stop, not charge→first crack ---


class _StreamingToneInput:
    """An ``AudioInput`` that delivers a continuous tone in fixed-size reads.

    Models a live microphone for the soak test: it never runs dry (always
    returns the requested sample count), so the capture worker keeps reading,
    teeing, and updating levels for the full session — before AND after first
    crack — exactly as a real mic would.
    """

    def __init__(self, *, amplitude: float = 0.5) -> None:
        self._amplitude = amplitude
        self._phase = 0
        self.total_read = 0
        self.closed = False

    def read_samples(self, sample_count: int) -> Sequence[float]:
        if sample_count <= 0:
            return ()
        out: list[float] = []
        for _ in range(sample_count):
            # Alternate sign so peak and RMS are non-trivial and stable.
            out.append(self._amplitude if self._phase % 2 == 0 else -self._amplitude)
            self._phase += 1
        self.total_read += sample_count
        return tuple(out)

    def close(self) -> None:
        self.closed = True


def _confirmed_outputs(count: int) -> tuple[FirstCrackDetectorOutput, ...]:
    return tuple(FirstCrackDetectorOutput(confirmed=True, confidence=0.95) for _ in range(count))


def test_recording_spans_charge_to_session_stop_not_to_first_crack(tmp_path: Path) -> None:
    """#181 soak: a sustained MCP-driven session records charge→stop, FC inside.

    Drives the runtime API with a REAL capture pipeline teeing a REAL recorder:
    charge, run a while, fire first crack via the detector, run MORE, then stop
    the session. Asserts the WAV spans charge→stop (its duration exceeds the
    first-crack offset by a clear margin — the post-FC tail is captured, not
    truncated at FC), that first crack sits INSIDE the recording, and that
    finalisation wrote both the recording sidecar and the annotation session
    JSON. Run sustained: many capture cycles before and after FC.
    """
    import time

    from coffee_roaster_mcp.audio import RoastAudioRecorder, build_audio_capture_pipeline
    from coffee_roaster_mcp.config import RecordingConfig
    from coffee_roaster_mcp.first_crack_runtime import build_session_recorder

    # Drive this soak on the REAL monotonic clock so the capture pipeline, the
    # recorder, and the first-crack integrator all agree on time (the integrator
    # rejects window timestamps that are future relative to its own clock). This
    # is a genuine sustained run, not a stepped fixture.
    store = RoastSessionStore()
    session = store.start_session()

    sample_rate = 4_000
    config = AppConfig(
        audio=AudioConfig(sample_rate=sample_rate, source="microphone"),
        first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0"),
        recording=RecordingConfig(
            enabled=True,
            autocapture=True,
            export_location=tmp_path / "captures",
        ),
    )

    audio_input = _StreamingToneInput(amplitude=0.5)
    # The detector confirms on the first window it sees once roasting; many
    # confirmations queued so the post-FC ticks (which never reach the detector
    # again) cannot exhaust it.
    backend = MockDetectorBackend(_confirmed_outputs(50))

    captured: dict[str, RoastAudioRecorder] = {}

    def pipeline_factory(audio_config: AudioConfig) -> object:
        # Tee the session recorder the runtime built into a REAL capture
        # pipeline driven by the streaming tone input (the recorder is exposed
        # to the runtime via build_session_recorder + the default factory; here
        # we build the pipeline explicitly so the test owns the input).
        recorder = build_session_recorder(config, session)
        assert isinstance(recorder, RoastAudioRecorder)
        captured["recorder"] = recorder
        return build_audio_capture_pipeline(
            audio_config,
            input_factory=lambda settings: audio_input,  # noqa: ARG005 - fixed test input
            window_seconds=0.05,
            recorder=recorder,
        )

    runtime = FirstCrackSessionRuntime(
        config=config,
        audio_pipeline_factory=pipeline_factory,  # type: ignore[arg-type]
        detector_adapter_factory=lambda fc_config: build_first_crack_detector_adapter(
            fc_config,
            _resolved_detector_artifacts(),
            backend,
        ),
    )

    runtime.start_for_session(session)
    recorder = captured["recorder"]

    # --- Phase 1: pre-charge / pre-FC — capture runs, no detection. ---
    deadline = time.monotonic() + 2.0
    while recorder.frames_written < sample_rate // 4 and time.monotonic() < deadline:
        runtime.process_available_windows(session_store=store, session=session)
        time.sleep(0.01)
    frames_before_charge = recorder.frames_written
    assert frames_before_charge > 0, "capture worker should be teeing before charge"

    # --- Phase 2: charge, then let the detector confirm first crack. ---
    store.record_event(session, "beans_added")
    # Drop the pre-charge windows so first crack backdates to a post-charge
    # window onset (a window captured before charge would be rejected as
    # pre-beans by the integrator). Mirrors the auto-T0 boundary discard.
    runtime.discard_queued_windows_for_session(session.id, reason="charge boundary")
    # Let fresh post-charge windows accumulate before detecting.
    time.sleep(0.2)
    detected = None
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        snap = runtime.process_available_windows(session_store=store, session=session)
        if snap.status == "detected":
            detected = snap
            break
        time.sleep(0.01)
    assert detected is not None, "first crack should be detected during roasting"
    assert detected.status == "detected"
    # Capture is STILL running after FC — the #181 invariant.
    assert detected.active is True
    assert detected.audio_running is True
    frames_at_fc = recorder.frames_written

    # --- Phase 3: run MORE after FC — capture must keep growing the WAV. ---
    deadline = time.monotonic() + 2.0
    target = frames_at_fc + sample_rate // 2  # at least ~0.5s more audio
    while recorder.frames_written < target and time.monotonic() < deadline:
        # Post-FC ticks must NOT drain/detect again (inference stopped, #181).
        runtime.process_available_windows(session_store=store, session=session)
        time.sleep(0.01)
    frames_after_fc = recorder.frames_written
    assert frames_after_fc > frames_at_fc, "the WAV must keep growing after first crack"
    # The detector saw windows only up to the confirming one — post-FC windows
    # are dropped from the bounded queue, never re-detected.
    detector_windows_after = len(backend.windows)

    # --- Stop the session: finalises capture + recorder at the REAL roast end. ---
    stopped = runtime.stop_for_session(session.id, reason="roast complete")
    assert stopped.active is False
    assert stopped.audio_running is False
    # No further detection happened during the post-FC tail.
    runtime.process_available_windows(session_store=store, session=session)
    assert len(backend.windows) == detector_windows_after

    # --- Assert the on-disk recording spans charge→stop, FC inside it. ---
    import json
    import wave

    wav_path = recorder.wav_path
    assert wav_path.exists()
    with wave.open(str(wav_path), "rb") as wav_file:
        wav_frames = wav_file.getnframes()
        wav_rate = wav_file.getframerate()
    recorded_seconds = wav_frames / wav_rate
    # The WAV holds the full pre-FC + post-FC audio, not a charge→FC slice.
    assert wav_frames >= frames_after_fc
    assert wav_frames > frames_at_fc

    sidecar = json.loads(recorder.sidecar_path.read_text())
    fc_offset = sidecar["milestones"]["first_crack"]
    assert fc_offset is not None, "first crack milestone must be written"
    # First crack sits INSIDE the recording, with a real post-FC tail after it.
    assert 0.0 <= fc_offset < recorded_seconds
    assert recorded_seconds - fc_offset > 0.1, "a post-FC tail must follow first crack in the WAV"

    # Finalisation wrote BOTH JSONs: the recording sidecar and the annotation
    # session JSON for the coffee-first-crack-detection pipeline.
    annotation_path = recorder.sidecar_path.parent / f"{session.id}-roast0-session.json"
    assert annotation_path.exists(), "annotation session JSON must be written at finalisation"
    annotation = json.loads(annotation_path.read_text())
    assert annotation["mics"][0]["file"] == wav_path.name


def test_finalise_for_session_stops_without_inference_and_preserves_other_session() -> None:
    """Cold finalisation stops only its capture and does not invoke the detector."""
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session(purpose="cold_characterisation")
    pipeline = FakeAudioPipeline(
        (_audio_window(sequence_number=1, started_at_monotonic_seconds=1),)
    )
    backend = MockDetectorBackend(())
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config, _resolved_detector_artifacts(), backend
        ),
    )
    runtime.start_for_session(session)

    outcome, error, running = runtime.finalise_for_session("other-session")
    assert (outcome, error, running) == ("not_active", None, False)
    assert pipeline.stopped is False

    outcome, error, running = runtime.finalise_for_session(session.id)
    assert (outcome, error, running) == ("stopped", None, False)
    assert pipeline.stopped is True
    assert backend.windows == []
    assert runtime.recording_for_session(session.id) == (None, None)


@pytest.mark.parametrize("mode", ("no_pipeline", "stop_failure", "still_running"))
def test_finalise_for_session_reports_nonclean_capture_states(mode: str) -> None:
    """Finalisation preserves bounded capture failures without detector inference."""
    store = RoastSessionStore()
    session = store.start_session(purpose="cold_characterisation")
    pipeline = FakeAudioPipeline(running_after_stop=mode == "still_running")
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config, _resolved_detector_artifacts(), MockDetectorBackend(())
        ),
    )
    runtime.start_for_session(session)
    if mode == "no_pipeline":
        runtime._pipeline = None  # pyright: ignore[reportPrivateUsage]
        runtime._capture_started_for_session = False  # pyright: ignore[reportPrivateUsage]
        expected = ("not_active", None, False)
    elif mode == "stop_failure":

        def fail_stop(*, timeout_seconds: float = 1.0) -> AudioCaptureSnapshot:
            del timeout_seconds
            raise RuntimeError("stop failed")

        pipeline.stop = fail_stop  # type: ignore[method-assign]
        expected = ("stop_failed", "RuntimeError: stop failed", True)
    else:
        expected = ("capture_still_running", None, True)
    assert runtime.finalise_for_session(session.id) == expected
    if mode == "still_running":
        pipeline.running_after_stop = False
        assert runtime.finalise_for_session(session.id) == ("stopped", None, False)


def test_finalise_recognises_capture_stopped_before_finalisation() -> None:
    """A prior confirmed stop is not mistaken for never-started capture."""
    store = RoastSessionStore()
    session = store.start_session(purpose="cold_characterisation")
    pipeline = FakeAudioPipeline()
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config, _resolved_detector_artifacts(), MockDetectorBackend(())
        ),
    )
    runtime.start_for_session(session)
    runtime.stop_for_session(session.id, reason="operator stopped capture")
    assert runtime.finalise_for_session(session.id) == ("stopped", None, False)


def test_post_drop_windows_are_not_inferred_after_teardown_begins() -> None:
    """A retained, unconfirmed stop never feeds post-drop windows to the detector."""
    store = RoastSessionStore()
    session = store.start_session(purpose="cold_characterisation")
    pipeline = FakeAudioPipeline((_audio_window(sequence_number=1),), running_after_stop=True)
    backend = MockDetectorBackend(())
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config, _resolved_detector_artifacts(), backend
        ),
    )
    runtime.start_for_session(session)
    assert runtime.finalise_for_session(session.id)[0] == "capture_still_running"
    store.record_event(session, "beans_added")
    store.record_event(session, "beans_dropped")

    runtime.process_pending_windows_after_drop(session_store=store, session=session)

    assert backend.windows == []
    assert pipeline.drain_limits == []


def test_recorder_build_failure_cannot_expose_prior_session_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Starting a new session clears prior recorder state before recorder construction."""
    import coffee_roaster_mcp.first_crack_runtime as runtime_module

    config = AppConfig(
        first_crack=FirstCrackConfig(mode="audio"),
        recording=RecordingConfig(enabled=True, autocapture=True, export_location=tmp_path),
    )
    runtime = FirstCrackSessionRuntime(
        config=config,
        audio_pipeline_factory=lambda _: FakeAudioPipeline(),
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config, _resolved_detector_artifacts(), MockDetectorBackend(())
        ),
    )
    first = RoastSessionStore().start_session()
    runtime.start_for_session(first)
    assert runtime.recording_for_session(first.id)[1] is not None

    def fail_recorder(*_args: object, **_kwargs: object) -> RoastRecorder:
        raise RuntimeError("recorder build failed")

    monkeypatch.setattr(runtime_module, "build_session_recorder", fail_recorder)
    second = RoastSessionStore().start_session()
    with pytest.raises(RuntimeError, match="recorder build failed"):
        runtime.start_for_session(second)
    assert runtime.recording_for_session(second.id) == (None, None)


def test_finalisation_fence_session_error_preserves_live_capture_handles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A finalisation-race write rejection is an expected inference skip, not a fault."""
    import coffee_roaster_mcp.first_crack_runtime as runtime_module

    store = RoastSessionStore()
    session = store.start_session(purpose="cold_characterisation")
    store.record_event(session, "beans_added")
    pipeline = FakeAudioPipeline((_audio_window(sequence_number=1),))
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config, _resolved_detector_artifacts(), MockDetectorBackend(())
        ),
    )
    runtime.start_for_session(session)
    _, rejection, _ = store.begin_finalisation(session.id)
    assert rejection is None

    def fenced_write(**_kwargs: object) -> None:
        raise SessionLifecycleError("Session finalisation is in progress.")

    monkeypatch.setattr(runtime_module, "integrate_first_crack_window_with_session", fenced_write)
    snapshot = runtime.process_available_windows(session_store=store, session=session)
    assert snapshot.status == "pending", snapshot.reason
    assert snapshot.audio_running is True
    store.abandon_finalisation_admission(session)
    pipeline.add_window(_audio_window(sequence_number=2))
    unfenced = runtime.process_available_windows(session_store=store, session=session)
    assert unfenced.status == "faulted"
    assert unfenced.reason == "First-crack detection failed: Session finalisation is in progress."
    assert runtime.finalise_for_session(session.id)[0] == "stopped"


# --- #269: an operator mark keeps capture running and the model as evidence ---


def _operator_marked_runtime(
    outputs: Sequence[FirstCrackDetectorOutput],
) -> tuple[
    ClockHarness,
    RoastSessionStore,
    RoastSession,
    FakeAudioPipeline,
    MockDetectorBackend,
    FirstCrackSessionRuntime,
]:
    """Build a charged session whose first crack the operator has just marked."""
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    backend = MockDetectorBackend(outputs)
    pipeline = FakeAudioPipeline()
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
    )
    runtime.start_for_session(session)
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    clock.monotonic_value = 509.0
    store.record_event(session, "first_crack_detected")
    return clock, store, session, pipeline, backend, runtime


def test_operator_mark_keeps_capture_running_and_scores_as_evidence_only() -> None:
    """#269: the mark keeps the recording going; the model's verdict is logged only."""
    clock, store, session, pipeline, backend, runtime = _operator_marked_runtime(
        (
            FirstCrackDetectorOutput(confirmed=False, confidence=0.3),
            FirstCrackDetectorOutput(
                confirmed=True, confidence=0.97, detected_at_monotonic_seconds=511.0
            ),
        )
    )

    noted = runtime.note_operator_first_crack(session.id)

    assert pipeline.stopped is False
    assert noted.status == "pending"
    assert noted.active is True
    assert noted.audio_running is True
    assert noted.reason is not None and "evidence only" in noted.reason
    assert session.phase == "development"

    pipeline.add_window(_audio_window(sequence_number=1, started_at_monotonic_seconds=509.0))
    clock.monotonic_value = 511.0
    listening = runtime.process_available_windows(session_store=store, session=session)

    assert listening.status == "pending"
    assert [window.sequence_number for window in backend.windows] == [1]
    assert session.fc_window_count == 1
    assert session.fc_model_confirmed is False

    pipeline.add_window(_audio_window(sequence_number=2, started_at_monotonic_seconds=510.0))
    clock.monotonic_value = 512.0
    confirmed = runtime.process_available_windows(session_store=store, session=session)

    assert confirmed.status == "detected"
    assert confirmed.reason is not None and "operator mark" in confirmed.reason
    assert session.fc_model_confirmed is True
    assert session.fc_window_count == 2
    # The operator's mark stays the one first-crack event, at its own time.
    assert [event.kind for event in session.event_timeline] == [
        "beans_added",
        "first_crack_detected",
    ]
    assert session.first_crack_monotonic_seconds == 9.0
    # Capture keeps running after the model's verdict; scoring stops.
    assert pipeline.stopped is False
    assert confirmed.audio_running is True
    pipeline.add_window(_audio_window(sequence_number=3, started_at_monotonic_seconds=511.0))
    runtime.process_available_windows(session_store=store, session=session)
    assert [window.sequence_number for window in backend.windows] == [1, 2]

    # The drop is the recording's stop, as after an automatic detection (#181).
    stopped = runtime.stop_for_session(session.id, reason="beans dropped")
    assert pipeline.stopped is True
    assert stopped.audio_running is False


def test_operator_mark_drops_pre_charge_windows_from_evidence_scoring() -> None:
    """#269: the evidence path keeps the #192 pre-charge cutoff."""
    clock, store, session, pipeline, _backend, runtime = _operator_marked_runtime(
        (
            FirstCrackDetectorOutput(
                confirmed=True, confidence=0.99, detected_at_monotonic_seconds=504.5
            ),
        )
    )
    runtime.note_operator_first_crack(session.id)

    pipeline.add_window(_audio_window(sequence_number=1, started_at_monotonic_seconds=503.0))
    clock.monotonic_value = 510.0
    snapshot = runtime.process_available_windows(session_store=store, session=session)

    assert snapshot.status == "pending"
    assert session.fc_model_confirmed is False
    assert session.fc_window_count == 1


def test_note_operator_first_crack_ignores_other_sessions() -> None:
    """#269: a mark for another session neither stops nor relabels this runtime."""
    _clock, _store, session, pipeline, _backend, runtime = _operator_marked_runtime(())

    snapshot = runtime.note_operator_first_crack("some-other-session")

    assert pipeline.stopped is False
    assert snapshot.reason != (
        "Operator marked first crack; audio detection continues as evidence only."
    )
    assert snapshot.active is True
    assert session.phase == "development"


def test_operator_mark_is_never_replaced_by_post_drop_recovery() -> None:
    """#269: the #191 drop-time recovery must not override an operator mark."""
    clock, store, session, pipeline, backend, runtime = _operator_marked_runtime(
        (
            FirstCrackDetectorOutput(
                confirmed=True, confidence=0.99, detected_at_monotonic_seconds=512.0
            ),
        )
    )
    runtime.note_operator_first_crack(session.id)
    clock.monotonic_value = 520.0
    store.record_event(session, "beans_dropped")
    pipeline.add_window(_audio_window(sequence_number=1, started_at_monotonic_seconds=511.0))

    snapshot = runtime.process_pending_windows_after_drop(session_store=store, session=session)

    assert backend.windows == []
    assert snapshot.status == "pending"
    assert session.first_crack_monotonic_seconds == 9.0


class _SideEffectBackend:
    """Detector double that runs a callback before returning each output."""

    def __init__(
        self,
        outputs: Sequence[FirstCrackDetectorOutput],
        before_detect: Callable[[int], None],
    ) -> None:
        self._outputs = list(outputs)
        self._before_detect = before_detect
        self.windows: list[AudioWindow] = []

    def detect(self, window: AudioWindow) -> FirstCrackDetectorOutput:
        self.windows.append(window)
        self._before_detect(len(self.windows))
        return self._outputs.pop(0)


class _FailingBackend:
    """Detector double whose every call raises."""

    def __init__(self) -> None:
        self.calls = 0

    def detect(self, window: AudioWindow) -> FirstCrackDetectorOutput:
        del window
        self.calls += 1
        raise FirstCrackDetectorError("onnx session lost")


def _runtime_with_backend(
    backend: object,
) -> tuple[
    ClockHarness, RoastSessionStore, RoastSession, FakeAudioPipeline, FirstCrackSessionRuntime
]:
    clock = ClockHarness()
    store = RoastSessionStore(utc_now=clock.utc_now, monotonic_now=clock.monotonic_now)
    session = store.start_session()
    pipeline = FakeAudioPipeline()
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,  # type: ignore[arg-type]
        ),
    )
    runtime.start_for_session(session)
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    return clock, store, session, pipeline, runtime


def test_detector_failure_after_operator_mark_stops_scoring_not_recording() -> None:
    """#269: evidence has no control value; a detector error never cuts the WAV."""
    backend = _FailingBackend()
    clock, store, session, pipeline, runtime = _runtime_with_backend(backend)
    clock.monotonic_value = 509.0
    store.record_event(session, "first_crack_detected")
    runtime.note_operator_first_crack(session.id)

    pipeline.add_window(_audio_window(sequence_number=1, started_at_monotonic_seconds=509.0))
    clock.monotonic_value = 511.0
    failed = runtime.process_available_windows(session_store=store, session=session)

    assert pipeline.stopped is False
    assert failed.status == "pending"
    assert failed.audio_running is True
    assert failed.reason is not None and "recording continues" in failed.reason
    pipeline.add_window(_audio_window(sequence_number=2, started_at_monotonic_seconds=510.0))
    runtime.process_available_windows(session_store=store, session=session)
    assert backend.calls == 1


def test_operator_mark_scoring_stops_when_drop_lands_mid_drain() -> None:
    """#269: a window drained after the drop is never scored, so clatter never counts."""
    holder: dict[str, object] = {}

    def mark_and_drop_during_first(call_count: int) -> None:
        if call_count != 1:
            return
        store_ = holder["store"]
        assert isinstance(store_, RoastSessionStore)
        session_ = holder["session"]
        assert isinstance(session_, RoastSession)
        store_.record_event(session_, "first_crack_detected")
        store_.record_event(session_, "beans_dropped")

    backend = _SideEffectBackend(
        (
            FirstCrackDetectorOutput(confirmed=False, confidence=0.4),
            FirstCrackDetectorOutput(confirmed=True, confidence=0.99),
        ),
        mark_and_drop_during_first,
    )
    clock, store, session, pipeline, runtime = _runtime_with_backend(backend)
    holder.update(store=store, session=session)
    pipeline.add_window(_audio_window(sequence_number=1, started_at_monotonic_seconds=506.0))
    pipeline.add_window(_audio_window(sequence_number=2, started_at_monotonic_seconds=507.0))
    clock.monotonic_value = 509.0

    snapshot = runtime.process_available_windows(session_store=store, session=session)

    assert pipeline.drain_limits[-1] is None
    assert [window.sequence_number for window in backend.windows] == [1]
    assert session.fc_model_confirmed is False
    assert snapshot.status == "pending"


def test_operator_mark_bounds_inference_per_poll() -> None:
    """#269: one poll scores at most one window during development."""
    _clock, store, session, pipeline, backend, runtime = _operator_marked_runtime(
        tuple(FirstCrackDetectorOutput(confirmed=False, confidence=0.1) for _ in range(3))
    )
    runtime.note_operator_first_crack(session.id)
    for sequence in (1, 2, 3):
        pipeline.add_window(
            _audio_window(sequence_number=sequence, started_at_monotonic_seconds=508.0 + sequence)
        )
    _clock.monotonic_value = 515.0

    snapshot = runtime.process_available_windows(session_store=store, session=session)

    assert [window.sequence_number for window in backend.windows] == [1]
    assert pipeline.drain_limits[-1] == 1
    assert snapshot.processed_window_count == 1


def test_mark_landing_during_live_scoring_keeps_the_operator_reason() -> None:
    """#269: a mark that races a confirming window is reported as the operator's."""
    holder: dict[str, object] = {}

    def mark_during_detect(call_count: int) -> None:
        del call_count
        store_ = holder["store"]
        assert isinstance(store_, RoastSessionStore)
        session_ = holder["session"]
        assert isinstance(session_, RoastSession)
        store_.record_event(session_, "first_crack_detected")

    backend = _SideEffectBackend(
        (
            FirstCrackDetectorOutput(
                confirmed=True, confidence=0.95, detected_at_monotonic_seconds=507.0
            ),
        ),
        mark_during_detect,
    )
    clock, store, session, pipeline, runtime = _runtime_with_backend(backend)
    holder.update(store=store, session=session)
    pipeline.add_window(_audio_window(sequence_number=1, started_at_monotonic_seconds=506.0))
    clock.monotonic_value = 509.0

    snapshot = runtime.process_available_windows(session_store=store, session=session)

    assert snapshot.status == "detected"
    assert snapshot.reason is not None and "operator mark" in snapshot.reason
    assert [event.kind for event in session.event_timeline] == [
        "beans_added",
        "first_crack_detected",
    ]


def test_note_operator_first_crack_keeps_a_finished_detection_reason() -> None:
    """#269: once detection has finished, a later mark does not relabel it."""
    _clock, _store, session, _pipeline, _backend, runtime = _operator_marked_runtime(
        (FirstCrackDetectorOutput(confirmed=True, confidence=0.97),)
    )
    runtime.note_operator_first_crack(session.id)
    _pipeline.add_window(_audio_window(sequence_number=1, started_at_monotonic_seconds=509.0))
    _clock.monotonic_value = 511.0
    detected = runtime.process_available_windows(session_store=_store, session=session)

    again = runtime.note_operator_first_crack(session.id)

    assert detected.status == "detected"
    assert again.reason == detected.reason


def test_evidence_budget_applies_when_the_mark_lands_mid_poll() -> None:
    """#269: a mark accepted during an uncapped drain still bounds evidence scoring."""
    holder: dict[str, object] = {}

    def mark_during_first_detect(call_count: int) -> None:
        if call_count != 1:
            return
        store_ = holder["store"]
        assert isinstance(store_, RoastSessionStore)
        session_ = holder["session"]
        assert isinstance(session_, RoastSession)
        store_.record_event(session_, "first_crack_detected")

    backend = _SideEffectBackend(
        tuple(FirstCrackDetectorOutput(confirmed=False, confidence=0.1) for _ in range(5)),
        mark_during_first_detect,
    )
    clock, store, session, pipeline, runtime = _runtime_with_backend(backend)
    holder.update(store=store, session=session)
    for sequence in (1, 2, 3, 4, 5):
        pipeline.add_window(
            _audio_window(sequence_number=sequence, started_at_monotonic_seconds=505.0 + sequence)
        )
    clock.monotonic_value = 512.0

    snapshot = runtime.process_available_windows(session_store=store, session=session)

    # Window 1 ran on the live path before the mark; then at most one evidence
    # window. Drained but unscored windows are not counted as processed.
    assert pipeline.drain_limits[-1] is None
    assert [window.sequence_number for window in backend.windows] == [1, 2]
    assert snapshot.processed_window_count == 2


def test_detector_failure_racing_the_mark_keeps_the_recording() -> None:
    """#269: a mark accepted while a live window fails still preserves capture."""
    holder: dict[str, object] = {}

    def mark_then_fail(call_count: int) -> None:
        del call_count
        store_ = holder["store"]
        assert isinstance(store_, RoastSessionStore)
        session_ = holder["session"]
        assert isinstance(session_, RoastSession)
        store_.record_event(session_, "first_crack_detected")
        raise FirstCrackDetectorError("onnx session lost")

    backend = _SideEffectBackend((), mark_then_fail)
    clock, store, session, pipeline, runtime = _runtime_with_backend(backend)
    holder.update(store=store, session=session)
    pipeline.add_window(_audio_window(sequence_number=1, started_at_monotonic_seconds=506.0))
    clock.monotonic_value = 509.0

    snapshot = runtime.process_available_windows(session_store=store, session=session)

    assert pipeline.stopped is False
    assert snapshot.status == "pending"
    assert snapshot.audio_running is True
    assert snapshot.reason is not None and "recording continues" in snapshot.reason


def test_detector_failure_without_a_mark_still_faults() -> None:
    """#269 keeps the pre-mark contract: a live detector failure faults the runtime."""
    backend = _FailingBackend()
    clock, store, session, pipeline, runtime = _runtime_with_backend(backend)
    pipeline.add_window(_audio_window(sequence_number=1, started_at_monotonic_seconds=506.0))
    clock.monotonic_value = 509.0

    snapshot = runtime.process_available_windows(session_store=store, session=session)

    assert snapshot.status == "faulted"
    assert pipeline.stopped is True


def test_evidence_confirmation_logs_the_model_onset(tmp_path: Path) -> None:
    """#269: the model's own onset and confirmation are logged on its confirming row."""
    import json

    clock = ClockHarness()
    store = RoastSessionStore(
        utc_now=clock.utc_now,
        monotonic_now=clock.monotonic_now,
        default_log_dir=tmp_path / "roasts",
    )
    session = store.start_session()
    backend = MockDetectorBackend(
        (
            FirstCrackDetectorOutput(confirmed=False, confidence=0.3),
            FirstCrackDetectorOutput(confirmed=True, confidence=0.97),
        )
    )
    pipeline = FakeAudioPipeline()
    runtime = FirstCrackSessionRuntime(
        config=AppConfig(first_crack=FirstCrackConfig(mode="audio", revision="v0.1.0")),
        audio_pipeline_factory=lambda _: pipeline,
        detector_adapter_factory=lambda config: build_first_crack_detector_adapter(
            config,
            _resolved_detector_artifacts(),
            backend,
        ),
    )
    runtime.start_for_session(session)
    clock.monotonic_value = 505.0
    store.record_event(session, "beans_added")
    clock.monotonic_value = 509.0
    store.record_event(session, "first_crack_detected")
    runtime.note_operator_first_crack(session.id)

    pipeline.add_window(_audio_window(sequence_number=1, started_at_monotonic_seconds=509.0))
    pipeline.add_window(_audio_window(sequence_number=2, started_at_monotonic_seconds=510.0))
    clock.monotonic_value = 512.0
    runtime.process_available_windows(session_store=store, session=session)
    runtime.process_available_windows(session_store=store, session=session)

    rows = [
        json.loads(line)
        for path in (tmp_path / "roasts").rglob("*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    fc_rows = [row for row in rows if row["type"] == "fc_window"]
    assert [row["confirmed"] for row in fc_rows] == [False, True]
    assert "model_onset_session_seconds" not in fc_rows[0]
    assert "model_confirmed_session_seconds" not in fc_rows[0]
    # The confirming window starts at 510.0 and ends at 511.0; the session
    # started at 500.0, so the model's onset and confirmation are 10 s and 11 s.
    assert fc_rows[1]["model_onset_session_seconds"] == 10.0
    assert fc_rows[1]["model_confirmed_session_seconds"] == 11.0
    assert session.first_crack_monotonic_seconds == 9.0


def test_store_error_during_evidence_scoring_keeps_the_recording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#269: a session ending under an evidence poll stops scoring, not the WAV."""
    clock, store, session, pipeline, backend, runtime = _operator_marked_runtime(
        (FirstCrackDetectorOutput(confirmed=False, confidence=0.2),)
    )
    runtime.note_operator_first_crack(session.id)

    def ending(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise SessionLifecycleError("session is ending")

    monkeypatch.setattr(store, "record_first_crack_window_observation", ending)
    pipeline.add_window(_audio_window(sequence_number=1, started_at_monotonic_seconds=509.0))
    clock.monotonic_value = 511.0

    snapshot = runtime.process_available_windows(session_store=store, session=session)

    assert snapshot.status == "pending"
    assert pipeline.stopped is False
    assert snapshot.audio_running is True
    assert len(backend.windows) == 1
