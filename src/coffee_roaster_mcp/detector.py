"""Detector adapter boundary for first-crack audio windows."""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from importlib import import_module
from pathlib import Path
from typing import Literal, Protocol, cast

from coffee_roaster_mcp.artifacts import (
    HuggingFaceDownloader,
    ResolvedDetectorArtifacts,
    resolve_first_crack_detector_artifacts,
)
from coffee_roaster_mcp.audio import AudioWindow
from coffee_roaster_mcp.config import FirstCrackConfig, ModelPrecision
from coffee_roaster_mcp.mel_frontend import MelFrontend, MelFrontendConfigError
from coffee_roaster_mcp.session import RoastEvent, RoastSession, RoastSessionStore

FirstCrackDetectorEventKind = Literal["first_crack_detected"]
DEFAULT_FIRST_CRACK_CONFIDENCE_THRESHOLD = 0.9
_AdapterCallObserver = Callable[
    [Callable[[], "FirstCrackWindowObservation"]], "FirstCrackWindowObservation"
]


class FirstCrackDetectorError(RuntimeError):
    """Raised when first-crack detector output cannot be adapted."""


class FirstCrackDetectorBackend(Protocol):
    """Inference backend for first-crack detector windows."""

    def detect(self, window: AudioWindow) -> FirstCrackDetectorOutput:
        """Run detection for one audio window."""
        ...


class OnnxInputInfo(Protocol):
    """Input metadata exposed by an ONNX Runtime inference session."""

    name: str


class OnnxInferenceSession(Protocol):
    """Narrow ONNX Runtime session protocol used by the detector backend."""

    def get_inputs(self) -> Sequence[OnnxInputInfo]:
        """Return model input metadata."""
        ...

    def run(
        self,
        output_names: Sequence[str] | None,
        input_feed: Mapping[str, object],
    ) -> Sequence[object]:
        """Run one ONNX inference call."""
        ...


class OnnxFeatureExtractor(Protocol):
    """Callable feature extractor loaded from a resolved preprocessor config."""

    def __call__(
        self,
        raw_speech: Sequence[Sequence[float]],
        *,
        sampling_rate: int,
        return_tensors: str,
    ) -> Mapping[str, object]:
        """Convert raw mono audio into model input tensors."""
        ...


OnnxSessionFactory = Callable[[Path, int], OnnxInferenceSession]
OnnxFeatureExtractorFactory = Callable[[Path], OnnxFeatureExtractor]


@dataclass(frozen=True)
class FirstCrackDetectorOutput:
    """Raw detector decision for one audio window.

    Attributes:
        confirmed: Whether the detector confirmed first crack for the window.
        confidence: Optional model confidence for confirmed detections.
        detected_at_monotonic_seconds: Optional monotonic timestamp for the
            detection. When omitted, the adapter uses the end of the audio window.
    """

    confirmed: bool
    confidence: float | None = None
    detected_at_monotonic_seconds: float | None = None


@dataclass(frozen=True)
class FirstCrackDetectionEvent:
    """Confirmed first-crack detector event candidate.

    The detector adapter returns this as metadata only. Session integration is
    handled by the explicit E4-S9 integration helper so timeline writes stay
    visible and preserve the `RoastSessionStore` mutation boundary.

    Attributes:
        kind: Event kind intended for the session timeline.
        detected_at_monotonic_seconds: Monotonic timestamp for first crack.
        precision: Configured ONNX model precision.
        revision: Configured model repository revision.
        confidence: Optional detector confidence.
        repo_id: Configured model repository id.
        onnx_model_filename: Repository-relative ONNX model artifact.
        feature_extractor_filename: Repository-relative feature extractor artifact.
        window_sequence_number: Source audio window sequence number.
        confirmed_by_window_sequence_number: Window sequence number that met
            the configured recent-positive confirmation rule.
        positive_window_count: Positive detector windows currently inside the
            confirmation window.
        confidence_threshold: Configured detector confidence threshold.
        min_positive_windows: Configured positive-window count required for
            confirmation.
        confirmation_window_seconds: Configured recent-positive window span.
        detected_at_inferred: Whether the BACKDATED detection timestamp was
            inferred from a source window end because the backend omitted an
            explicit timestamp (the earliest positive window's flag).
        confirmed_at_monotonic_seconds: Raw confirmation timestamp — the
            detection timestamp of the window that satisfied the recent-positive
            rule. `detected_at_monotonic_seconds` is backdated to the crack
            onset (#168); this preserves the original audio-confirmation moment.
        confirmed_at_inferred: Whether the CONFIRMING window's timestamp was
            inferred from its window end. The future-timeline tolerance is
            validated against `confirmed_at_monotonic_seconds`, so it must key
            off this flag (the confirming window's basis), not the earliest
            window's — they can differ when explicit/inferred timestamps mix
            across windows.
    """

    kind: FirstCrackDetectorEventKind
    detected_at_monotonic_seconds: float
    precision: ModelPrecision
    revision: str | None
    confidence: float | None
    repo_id: str
    onnx_model_filename: str
    feature_extractor_filename: str
    window_sequence_number: int
    confirmed_by_window_sequence_number: int
    positive_window_count: int
    confidence_threshold: float
    min_positive_windows: int
    confirmation_window_seconds: float
    detected_at_inferred: bool
    confirmed_at_monotonic_seconds: float
    confirmed_at_inferred: bool

    def payload(self) -> dict[str, str | int | float | None]:
        """Return session-event payload metadata for this confirmed detection."""
        payload: dict[str, str | int | float | None] = {
            "source": "first_crack_detector",
            "detected_at_monotonic_seconds": self.detected_at_monotonic_seconds,
            "confirmed_at_monotonic_seconds": self.confirmed_at_monotonic_seconds,
            "precision": self.precision,
            "revision": self.revision,
            "repo_id": self.repo_id,
            "onnx_model_filename": self.onnx_model_filename,
            "feature_extractor_filename": self.feature_extractor_filename,
            "window_sequence_number": self.window_sequence_number,
            "confirmed_by_window_sequence_number": self.confirmed_by_window_sequence_number,
            "positive_window_count": self.positive_window_count,
            "confidence_threshold": self.confidence_threshold,
            "min_positive_windows": self.min_positive_windows,
            "confirmation_window_seconds": self.confirmation_window_seconds,
        }
        if self.confidence is not None:
            payload["confidence"] = self.confidence
        return payload


FirstCrackWindowStatus = Literal["listening", "candidate", "confirmed"]


@dataclass(frozen=True)
class FirstCrackWindowObservation:
    """Per-window first-crack inference observability for one processed window.

    This is observability-only metadata recorded for every audio window the
    detector processes during a roast (#175). It never changes detection
    thresholds, the confirmation rule, or control behavior.

    Attributes:
        window_sequence_number: Source audio window sequence number.
        confidence: Model confidence for this window, or `None` when the backend
            reported no confidence.
        positive_window_count: Positive detector windows currently inside the
            confirmation span after this window was processed.
        confirmed: Whether this window completed the confirmation rule.
        fc_status: Per-window status — `listening` when the window was not
            positive, `candidate` when it was positive but confirmation has not
            yet been reached, and `confirmed` when this window confirmed first
            crack.
        event: Confirmed first-crack event when this window confirmed, else
            `None`.
    """

    window_sequence_number: int
    confidence: float | None
    positive_window_count: int
    confirmed: bool
    fc_status: FirstCrackWindowStatus
    event: FirstCrackDetectionEvent | None


@dataclass(frozen=True)
class _PositiveWindowCandidate:
    event: FirstCrackDetectionEvent
    window_onset_monotonic_seconds: float
    detected_at_monotonic_seconds: float


@dataclass
class FirstCrackDetectorAdapter:
    """Adapt detector backend outputs into confirmed first-crack event candidates."""

    config: FirstCrackConfig
    artifacts: ResolvedDetectorArtifacts
    backend: FirstCrackDetectorBackend
    _positive_candidates: list[_PositiveWindowCandidate] = field(
        default_factory=lambda: cast(list[_PositiveWindowCandidate], [])
    )

    def process_window(self, window: AudioWindow) -> FirstCrackDetectionEvent | None:
        """Process one audio window and return a confirmed event candidate if present.

        Args:
            window: Audio window to run detection for.

        Returns:
            The confirmed first-crack event candidate when this window completes
            the confirmation rule, otherwise `None`.
        """
        return self.process_window_observed(window).event

    def process_window_observed(
        self,
        window: AudioWindow,
        *,
        earliest_eligible_monotonic_seconds: float | None = None,
    ) -> FirstCrackWindowObservation:
        """Process one audio window and return per-window observability metadata.

        This is the observability-aware entry point (#175): it always reports the
        window's confidence, rolling positive-window count, status, and the
        confirmed event when this window confirms. `process_window` delegates to
        it, so detection thresholds and the confirmation rule are unchanged.

        Args:
            window: Audio window to run detection for.
            earliest_eligible_monotonic_seconds: Optional cutoff
                (coffee-roaster-mcp#192, #195 CI follow-up). When set, a
                positive window whose `started_at_monotonic_seconds`
                predates this cutoff is reported accurately but never joins
                the confirmation-window candidate list — it cannot confirm
                first crack itself, and it cannot backdate or complete a
                later window's confirmation either. This bounds candidate
                onset the same way `process_pending_windows_after_drop`
                already bounds candidate END against the drop: a window
                whose capture started before `beans_added` may contain
                empty-drum rattle or charge-pour clatter (both crack-like
                transients), which must never seed a recovered milestone
                even when a later, genuinely post-charge window completes
                the confirmation count. Also closes a narrower race: even
                with `discard_pending_audio()` clearing every buffered
                stage at the `beans_added` boundary, the reader thread
                never pauses — a chunk captured in the wall-clock gap
                between recording the boundary and calling the discard can
                legitimately start a fraction of a millisecond before it
                and survive the discard by arriving concurrently with or
                after it. Only bounding candidate ONSET here (not the
                caller retroactively discarding a specific window) closes
                that race too.

        Returns:
            Per-window observation including the confirmed event when present.

        Raises:
            FirstCrackDetectorError: If the backend output or confidence is invalid.
        """
        output = self.backend.detect(window)
        if type(output.confirmed) is not bool:
            raise FirstCrackDetectorError("detector output confirmed must be a boolean.")
        _validate_confirmation_config(self.config)
        confidence = _validate_optional_confidence(output.confidence)
        self._prune_positive_candidates(window.started_at_monotonic_seconds)
        is_precharge_window = (
            earliest_eligible_monotonic_seconds is not None
            and window.started_at_monotonic_seconds < earliest_eligible_monotonic_seconds
        )
        if not output.confirmed or is_precharge_window:
            return FirstCrackWindowObservation(
                window_sequence_number=window.sequence_number,
                confidence=confidence,
                positive_window_count=len(self._positive_candidates),
                confirmed=False,
                fc_status="listening",
                event=None,
            )

        event = self._record_positive_window(window, output, confidence)
        confirmed = event is not None
        return FirstCrackWindowObservation(
            window_sequence_number=window.sequence_number,
            confidence=confidence,
            positive_window_count=len(self._positive_candidates),
            confirmed=confirmed,
            fc_status="confirmed" if confirmed else "candidate",
            event=event,
        )

    def _record_positive_window(
        self,
        window: AudioWindow,
        output: FirstCrackDetectorOutput,
        confidence: float | None,
    ) -> FirstCrackDetectionEvent | None:
        """Accumulate one positive window and return a confirmed event if reached."""
        detected_at_monotonic_seconds = _detection_timestamp(window, output)
        window_onset_monotonic_seconds = round(window.started_at_monotonic_seconds, 6)
        candidate = FirstCrackDetectionEvent(
            kind="first_crack_detected",
            detected_at_monotonic_seconds=detected_at_monotonic_seconds,
            precision=self.config.precision,
            revision=self.config.revision,
            confidence=confidence,
            repo_id=self.config.repo_id,
            onnx_model_filename=self.artifacts.onnx_model.filename,
            feature_extractor_filename=self.artifacts.feature_extractor_config.filename,
            window_sequence_number=window.sequence_number,
            confirmed_by_window_sequence_number=window.sequence_number,
            positive_window_count=1,
            confidence_threshold=self.config.confidence_threshold,
            min_positive_windows=self.config.min_positive_windows,
            confirmation_window_seconds=self.config.confirmation_window_seconds,
            detected_at_inferred=output.detected_at_monotonic_seconds is None,
            confirmed_at_monotonic_seconds=detected_at_monotonic_seconds,
            confirmed_at_inferred=output.detected_at_monotonic_seconds is None,
        )
        self._positive_candidates.append(
            _PositiveWindowCandidate(
                event=candidate,
                window_onset_monotonic_seconds=window_onset_monotonic_seconds,
                detected_at_monotonic_seconds=detected_at_monotonic_seconds,
            )
        )
        self._prune_positive_candidates(detected_at_monotonic_seconds)
        if len(self._positive_candidates) < self.config.min_positive_windows:
            return None

        # Backdate the reported first crack to the ONSET of the confirming crack
        # window — the start of the earliest positive window still inside the
        # confirmation span — rather than the audio-confirmation tick (#168).
        # The confirming window's detection timestamp is preserved as the raw
        # confirmation moment, which the agent prompt is told lags the true
        # crack (memory fc-detector-lag).
        #
        # `detected_at_inferred` carries the EARLIEST window's flag (it describes
        # the backdated onset), while `confirmed_at_inferred` carries THIS
        # (confirming) window's flag — they can differ when explicit/inferred
        # timestamps mix across windows, and the future-timeline tolerance keys
        # off the confirming one.
        earliest = self._positive_candidates[0]
        return replace(
            earliest.event,
            detected_at_monotonic_seconds=earliest.window_onset_monotonic_seconds,
            confirmed_by_window_sequence_number=window.sequence_number,
            positive_window_count=len(self._positive_candidates),
            confirmed_at_monotonic_seconds=detected_at_monotonic_seconds,
            confirmed_at_inferred=output.detected_at_monotonic_seconds is None,
        )

    def _prune_positive_candidates(self, current_monotonic_seconds: float) -> None:
        cutoff = current_monotonic_seconds - self.config.confirmation_window_seconds
        self._positive_candidates = [
            candidate
            for candidate in self._positive_candidates
            if candidate.detected_at_monotonic_seconds >= cutoff
        ]


@dataclass(frozen=True)
class OnnxPreprocessorConfig:
    """Validated detector preprocessor configuration metadata."""

    sampling_rate: int | None


@dataclass(frozen=True)
class OnnxFirstCrackDetectorBackend:
    """ONNX Runtime backend for released first-crack detector artifacts."""

    session: OnnxInferenceSession
    feature_extractor: OnnxFeatureExtractor
    preprocessor_config: OnnxPreprocessorConfig
    confidence_threshold: float = DEFAULT_FIRST_CRACK_CONFIDENCE_THRESHOLD

    def detect(self, window: AudioWindow) -> FirstCrackDetectorOutput:
        """Run ONNX inference for one audio window."""
        if (
            self.preprocessor_config.sampling_rate is not None
            and window.sample_rate != self.preprocessor_config.sampling_rate
        ):
            raise FirstCrackDetectorError(
                "Audio window sample_rate "
                f"{window.sample_rate} does not match first-crack preprocessor "
                f"sampling_rate {self.preprocessor_config.sampling_rate}."
            )

        inputs = self.feature_extractor(
            [list(window.samples)],
            sampling_rate=window.sample_rate,
            return_tensors="np",
        )
        model_input = inputs.get("input_values")
        if model_input is None:
            raise FirstCrackDetectorError(
                "First-crack feature extractor output must include 'input_values'."
            )

        input_infos = self.session.get_inputs()
        if not input_infos:
            raise FirstCrackDetectorError("First-crack ONNX model exposes no inputs.")

        outputs = self.session.run(None, {input_infos[0].name: model_input})
        confidence = _first_crack_confidence(outputs)
        return FirstCrackDetectorOutput(
            confirmed=confidence >= self.confidence_threshold,
            confidence=confidence,
        )


@dataclass(frozen=True)
class FirstCrackTimelineIntegrationResult:
    """Result of applying one confirmed detector event to the session timeline.

    Attributes:
        event: Authoritative session event. Repeated confirmations return the
            original first-crack event instead of adding another timeline row.
        session: Snapshot of the authoritative session after integration.
    """

    event: RoastEvent
    session: RoastSession


def build_first_crack_detector_adapter(
    config: FirstCrackConfig,
    artifacts: ResolvedDetectorArtifacts,
    backend: FirstCrackDetectorBackend,
) -> FirstCrackDetectorAdapter:
    """Build the first-crack detector adapter from resolved detector dependencies."""
    return FirstCrackDetectorAdapter(
        config=config,
        artifacts=artifacts,
        backend=backend,
    )


def build_released_onnx_first_crack_detector_backend(
    config: FirstCrackConfig,
    artifacts: ResolvedDetectorArtifacts,
    *,
    session_factory: OnnxSessionFactory | None = None,
    feature_extractor_factory: OnnxFeatureExtractorFactory | None = None,
) -> OnnxFirstCrackDetectorBackend:
    """Build the released-artifact ONNX first-crack detector backend.

    Args:
        config: First-crack runtime configuration. The released ONNX backend is
            only valid for `first_crack.mode: audio`.
        artifacts: Resolved ONNX model and precision-specific preprocessor
            config artifacts.
        session_factory: Optional test double for ONNX Runtime session creation.
        feature_extractor_factory: Optional test double for local feature
            extractor loading.

    Returns:
        ONNX detector backend ready to process audio windows.

    Raises:
        FirstCrackDetectorError: If mode, artifacts, preprocessor config, or
            runtime dependencies are invalid.
    """
    if config.mode != "audio":
        raise FirstCrackDetectorError(
            "Released ONNX first-crack detector backend requires first_crack.mode 'audio'."
        )
    if config.onnx_threads <= 0:
        raise FirstCrackDetectorError("first_crack.onnx_threads must be greater than 0.")

    create_session = session_factory or _build_onnx_runtime_session
    if feature_extractor_factory is None:
        feature_extractor = _build_mel_feature_extractor(
            artifacts.feature_extractor_config.local_path
        )
        preprocessor_config = OnnxPreprocessorConfig(sampling_rate=feature_extractor.sampling_rate)
    else:
        preprocessor_config = _load_onnx_preprocessor_config(
            artifacts.feature_extractor_config.local_path
        )
        feature_extractor = feature_extractor_factory(artifacts.feature_extractor_config.local_path)
    return OnnxFirstCrackDetectorBackend(
        session=create_session(artifacts.onnx_model.local_path, config.onnx_threads),
        feature_extractor=feature_extractor,
        preprocessor_config=preprocessor_config,
        confidence_threshold=config.confidence_threshold,
    )


def build_released_onnx_first_crack_detector_adapter(
    config: FirstCrackConfig,
    *,
    downloader: HuggingFaceDownloader | None = None,
    session_factory: OnnxSessionFactory | None = None,
    feature_extractor_factory: OnnxFeatureExtractorFactory | None = None,
) -> FirstCrackDetectorAdapter:
    """Resolve released detector artifacts and build the ONNX detector adapter.

    Args:
        config: First-crack runtime configuration.
        downloader: Optional test double for Hugging Face artifact resolution.
        session_factory: Optional test double for ONNX Runtime session creation.
        feature_extractor_factory: Optional test double for local feature
            extractor loading.

    Returns:
        Detector adapter backed by the released-artifact ONNX runtime backend.
    """
    artifacts = resolve_first_crack_detector_artifacts(config, downloader=downloader)
    backend = build_released_onnx_first_crack_detector_backend(
        config,
        artifacts,
        session_factory=session_factory,
        feature_extractor_factory=feature_extractor_factory,
    )
    return build_first_crack_detector_adapter(config, artifacts, backend)


def integrate_first_crack_window_with_session(
    *,
    config: FirstCrackConfig,
    adapter: FirstCrackDetectorAdapter,
    session_store: RoastSessionStore,
    session: RoastSession,
    window: AudioWindow,
    max_future_seconds: float | None = None,
    allow_future_timeline: bool = False,
    adapter_call_observer: _AdapterCallObserver | None = None,
) -> FirstCrackTimelineIntegrationResult | None:
    """Process one detector window and write one first-crack event if confirmed.

    The integration is intentionally gated to `first_crack.mode: audio`; manual
    and disabled modes leave detector output disconnected from the authoritative
    timeline. Session mutation stays behind `RoastSessionStore`, so duplicate
    detector confirmations return the original singleton `first_crack_detected`
    event without appending another row.

    Args:
        config: First-crack runtime configuration.
        adapter: Detector adapter that turns backend output into event metadata.
        session_store: Authoritative one-session mutation boundary.
        session: Active roast session to update.
        window: Audio window to process.
        max_future_seconds: Optional override for future detector timestamps.
            When omitted, inferred window-end timestamps may be up to one
            detector window ahead of the integration clock.
        allow_future_timeline: Whether to preserve detector timestamps that are
            ahead of wall-clock elapsed time. This is only intended for
            detector-paced replay of recorded source audio.
        adapter_call_observer: Optional wrapper invoked only around the adapter
            call after the mode and session gates pass.

    Returns:
        Timeline integration result for confirmed output, or `None` when the
        mode is not audio or the detector did not confirm first crack.
    """
    observation = observe_first_crack_window(
        config=config,
        adapter=adapter,
        session=session,
        window=window,
        adapter_call_observer=adapter_call_observer,
    )
    if observation is None:
        return None
    return apply_first_crack_window_observation(
        session_store=session_store,
        session=session,
        window=window,
        observation=observation,
        max_future_seconds=max_future_seconds,
        allow_future_timeline=allow_future_timeline,
    )


def observe_first_crack_window(
    *,
    config: FirstCrackConfig,
    adapter: FirstCrackDetectorAdapter,
    session: RoastSession,
    window: AudioWindow,
    adapter_call_observer: _AdapterCallObserver | None = None,
) -> FirstCrackWindowObservation | None:
    """Score one detector window without touching the session (#272).

    This is the inference half of :func:`integrate_first_crack_window_with_session`:
    the same mode, phase and pre-charge gates, then the adapter call. It never
    writes to the session store, so a caller can run it without holding the
    runtime state lock and apply the result afterwards.

    Args:
        config: First-crack runtime configuration.
        adapter: Detector adapter that scores the window.
        session: Session the window belongs to.
        window: Audio window to score.
        adapter_call_observer: Optional wrapper invoked only around the adapter
            call after the mode and session gates pass.

    Returns:
        The adapter's observation, or `None` when the mode or session gates
        skip the window.
    """
    if config.mode != "audio":
        return None
    if not session.active or session.phase != "roasting":
        return None

    # coffee-roaster-mcp#192: the phase gate above is method-entry-level, so
    # the FIRST call after beans_added flips phase to "roasting" drains
    # whatever was still queued from BEFORE the charge (nothing drains while
    # phase is "pre_roast"). Without this cutoff that stale pre-charge window
    # would join the adapter's confirmation-window candidates unbounded on
    # its own start time. `beans_added_monotonic_seconds` is always set once
    # phase is "roasting" (session.py's beans_added handler sets both in the
    # same transition), so this is never None here.
    #
    # Also bounds a narrower #195 CI-follow-up race: even with
    # discard_pending_audio() clearing every buffered stage at the boundary,
    # the reader thread never pauses — a chunk captured in the wall-clock
    # gap between recording beans_added and calling the discard can
    # legitimately start a fraction of a millisecond before it and survive
    # the discard by arriving concurrently with or after it.
    #
    # AudioWindow timestamps are ABSOLUTE monotonic (the capture pipeline's
    # own clock); session milestones are SESSION-elapsed — rebase the same
    # way process_pending_windows_after_drop rebases its drop cutoff.
    beans_added_monotonic_seconds = session.beans_added_monotonic_seconds
    earliest_eligible_absolute = (
        None
        if beans_added_monotonic_seconds is None
        else session.monotonic_start + beans_added_monotonic_seconds
    )

    def process_observation() -> FirstCrackWindowObservation:
        return adapter.process_window_observed(
            window,
            earliest_eligible_monotonic_seconds=earliest_eligible_absolute,
        )

    observation = (
        process_observation()
        if adapter_call_observer is None
        else adapter_call_observer(process_observation)
    )
    return observation


def apply_first_crack_window_observation(
    *,
    session_store: RoastSessionStore,
    session: RoastSession,
    window: AudioWindow,
    observation: FirstCrackWindowObservation,
    max_future_seconds: float | None = None,
    allow_future_timeline: bool = False,
) -> FirstCrackTimelineIntegrationResult | None:
    """Record one scored window and write first crack if it confirmed (#272).

    This is the session-write half of
    :func:`integrate_first_crack_window_with_session`.

    Args:
        session_store: Authoritative one-session mutation boundary.
        session: Active roast session to update.
        window: The scored (confirming, when confirmed) window.
        observation: The adapter's observation for ``window``.
        max_future_seconds: Optional override for future detector timestamps.
        allow_future_timeline: Whether to preserve detector timestamps that are
            ahead of wall-clock elapsed time (detector-paced replay only).

    Returns:
        Timeline integration result for confirmed output, or `None` when the
        detector did not confirm first crack.
    """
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
        return None

    future_tolerance = _future_tolerance_for_detection(
        detection_event=detection_event,
        window=window,
        max_future_seconds=max_future_seconds,
        allow_future_timeline=allow_future_timeline,
    )
    event, snapshot = session_store.record_first_crack_detection_snapshot(
        session,
        detected_at_monotonic_seconds=detection_event.detected_at_monotonic_seconds,
        max_future_seconds=future_tolerance,
        confirmed_at_monotonic_seconds=detection_event.confirmed_at_monotonic_seconds,
        payload=detection_event.payload(),
    )
    return FirstCrackTimelineIntegrationResult(event=event, session=snapshot)


def _future_tolerance_for_detection(
    *,
    detection_event: FirstCrackDetectionEvent,
    window: AudioWindow,
    max_future_seconds: float | None,
    allow_future_timeline: bool,
) -> float | None:
    # The future-timeline bound is validated against the CONFIRMING window's
    # timestamp (`confirmed_at_monotonic_seconds`), so the tolerance must key
    # off the confirming window's inferred flag — not the earliest (backdated)
    # window's, which can differ when explicit/inferred timestamps mix across
    # windows. `window` here is always the confirming window, so its duration is
    # the correct inferred allowance.
    if allow_future_timeline and detection_event.confirmed_at_inferred:
        return None
    if max_future_seconds is not None:
        return max_future_seconds
    if detection_event.confirmed_at_inferred:
        return window.duration_seconds
    return 0.0


def _detection_timestamp(
    window: AudioWindow,
    output: FirstCrackDetectorOutput,
) -> float:
    if output.detected_at_monotonic_seconds is None:
        detected_at = window.started_at_monotonic_seconds + window.duration_seconds
    else:
        detected_at = float(output.detected_at_monotonic_seconds)
    if not math.isfinite(detected_at):
        raise FirstCrackDetectorError(
            "detector output detected_at_monotonic_seconds must be finite."
        )
    return round(detected_at, 6)


def _validate_optional_confidence(confidence: float | None) -> float | None:
    if confidence is None:
        return None
    normalized = float(confidence)
    if not math.isfinite(normalized) or not 0.0 <= normalized <= 1.0:
        raise FirstCrackDetectorError("detector output confidence must be between 0 and 1.")
    return normalized


def _validate_confirmation_config(config: FirstCrackConfig) -> None:
    if (
        not math.isfinite(config.confidence_threshold)
        or not 0.0 <= config.confidence_threshold <= 1.0
    ):
        raise FirstCrackDetectorError(
            "first_crack.confidence_threshold must be finite and between 0 and 1."
        )
    if config.min_positive_windows <= 0:
        raise FirstCrackDetectorError("first_crack.min_positive_windows must be greater than 0.")
    if (
        not math.isfinite(config.confirmation_window_seconds)
        or config.confirmation_window_seconds <= 0
    ):
        raise FirstCrackDetectorError(
            "first_crack.confirmation_window_seconds must be greater than 0."
        )


def _load_onnx_preprocessor_config(path: Path) -> OnnxPreprocessorConfig:
    try:
        raw_config = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise FirstCrackDetectorError(
            f"Could not read first-crack preprocessor config {path}: {exc}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise FirstCrackDetectorError(
            f"Could not parse first-crack preprocessor config {path}: {exc}"
        ) from exc

    if not isinstance(raw_config, Mapping):
        raise FirstCrackDetectorError("First-crack preprocessor config must be a JSON object.")
    raw_mapping = cast(Mapping[str, object], raw_config)
    sampling_rate = raw_mapping.get("sampling_rate")
    if sampling_rate is None:
        return OnnxPreprocessorConfig(sampling_rate=None)
    if isinstance(sampling_rate, bool) or not isinstance(sampling_rate, int) or sampling_rate <= 0:
        raise FirstCrackDetectorError(
            "First-crack preprocessor config sampling_rate must be a positive integer."
        )
    return OnnxPreprocessorConfig(sampling_rate=sampling_rate)


def _build_onnx_runtime_session(model_path: Path, onnx_threads: int) -> OnnxInferenceSession:
    try:
        runtime_module = import_module("onnxruntime")
    except ImportError as exc:
        raise FirstCrackDetectorError(
            "first_crack.mode 'audio' requires the onnxruntime package to run released "
            "ONNX artifacts."
        ) from exc

    try:
        session_options = runtime_module.SessionOptions()
        session_options.intra_op_num_threads = onnx_threads
        session_options.inter_op_num_threads = 1
        session = runtime_module.InferenceSession(
            str(model_path),
            sess_options=session_options,
            providers=["CPUExecutionProvider"],
        )
    except Exception as exc:
        raise FirstCrackDetectorError(
            f"Could not initialize first-crack ONNX Runtime session for {model_path}: {exc}"
        ) from exc
    return cast(OnnxInferenceSession, session)


def _build_mel_feature_extractor(preprocessor_config_path: Path) -> MelFrontend:
    """Build the MCP-owned frontend from one resolved preprocessor config.

    Args:
        preprocessor_config_path: Resolved precision-specific config file.

    Returns:
        The configured MCP-owned mel frontend.

    Raises:
        FirstCrackDetectorError: If the frontend configuration is unavailable or invalid.
    """
    try:
        return MelFrontend.from_config(preprocessor_config_path.parent)
    except (FileNotFoundError, MelFrontendConfigError, OSError) as exc:
        raise FirstCrackDetectorError(
            "Could not construct MCP-owned first-crack mel frontend from "
            f"{preprocessor_config_path}: {exc}"
        ) from exc


def _first_crack_confidence(outputs: Sequence[object]) -> float:
    if not outputs:
        raise FirstCrackDetectorError("First-crack ONNX model returned no outputs.")

    try:
        rows = _logit_rows(outputs[0])
    except Exception as exc:
        raise FirstCrackDetectorError(
            f"First-crack ONNX output could not be interpreted as logits: {exc}"
        ) from exc

    if not rows or not rows[0]:
        raise FirstCrackDetectorError("First-crack ONNX output logits must not be empty.")

    first_row = rows[0]
    if len(first_row) == 1:
        value = float(first_row[0])
        confidence = 1.0 / (1.0 + math.exp(-value))
    else:
        first_crack_index = 1
        max_logit = max(first_row)
        exp_logits = [math.exp(logit - max_logit) for logit in first_row]
        exp_sum = sum(exp_logits)
        confidence = exp_logits[first_crack_index] / exp_sum

    if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
        raise FirstCrackDetectorError(
            "First-crack ONNX output confidence must be finite and between 0 and 1."
        )
    return confidence


def _logit_rows(value: object) -> list[list[float]]:
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        value = tolist()

    if isinstance(value, bool):
        raise TypeError("boolean logits are not supported")
    if isinstance(value, (int, float)):
        return [[float(value)]]
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise TypeError("logits must be numeric or a numeric sequence")

    raw_items = list(cast(Sequence[object], value))
    if not raw_items:
        return []
    if all(_is_number(item) for item in raw_items):
        return [[float(cast(int | float, item)) for item in raw_items]]

    rows: list[list[float]] = []
    for item in raw_items:
        rows.extend(_logit_rows(item))
    return rows


def _is_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))
