"""The task RQ runs, and the transactions around it.

Three separate units of work, for three different reasons:

- Claiming the job is its own committed transaction, so the `running` status is
  visible to the API immediately rather than at the end.
- Each progress report commits, for the same reason. A status nobody can see
  until the job finishes is not a status.
- The terminal transition commits last, and tolerates being refused: if this is
  a re-run of a job that already reached `ready`, the state machine says no and
  that is the correct answer, not an error.

On success the processor's result -- the video's metadata, and the calibration
images and playback copy it stored -- is written in the same transaction as the
`ready` transition, so a job is never `ready` without them and they never appear
on a job that did not finish. If that write fails, the job is failed instead and
the stored files are deleted; it does not reach `ready` first.

The task takes a job id and nothing else. Everything it needs it reads from
PostgreSQL, so the queue is not a channel through which paths, filenames, or
configuration can be injected. That includes what kind of job it is: a players
job goes to `pickleball_worker.players`, everything else to the processor.
"""

import logging
from collections.abc import Iterable
from dataclasses import asdict
from typing import Any
from uuid import UUID

from pickleball_api.config import Settings, get_settings
from pickleball_api.db import session_scope
from pickleball_api.errors import JobErrorCode, JobFailure
from pickleball_api.jobs import transition
from pickleball_api.models import (
    AnalysisJob,
    JobKind,
    JobStage,
    JobStatus,
    ReferenceFrame,
    utcnow,
)
from pickleball_api.storage import LocalFileStorage, Storage
from pickleball_worker.job_updates import JobProgressWriter, finish_job
from pickleball_worker.players import (
    DetectSetup,
    IdentifySetup,
    default_detect_setup,
    run_players_job,
)
from pickleball_worker.processors import (
    ProcessingResult,
    VideoProcessor,
    VideoRef,
    default_processor,
)

logger = logging.getLogger(__name__)


def run_analysis_job(
    job_id: str,
    processor: VideoProcessor | None = None,
    storage: Storage | None = None,
    settings: Settings | None = None,
    detect: DetectSetup | None = None,
    identify_with: IdentifySetup | None = None,
) -> dict[str, Any] | None:
    """Run one analysis job to a terminal status.

    The optional arguments exist for tests; RQ calls this with the id alone.
    `processor` runs a preparation job, and `detect` and `identify_with` a players job.
    """
    settings = settings or get_settings()
    storage = storage or LocalFileStorage(settings.upload_dir)
    identifier = UUID(job_id)
    if _kind_of(identifier) is JobKind.PLAYERS:
        return run_players_job(
            identifier, storage, detect or default_detect_setup(settings), identify_with
        )
    processor = processor or default_processor()

    video = _claim(identifier)
    if video is None:
        return None

    try:
        result = processor.process(video, storage, JobProgressWriter(identifier))
    except JobFailure as exc:
        logger.warning("job %s failed: %s", identifier, exc.detail or exc.code)
        finish_job(identifier, JobStatus.FAILED, error_code=exc.code)
        return None
    except Exception:
        # The traceback is the operator's; the user gets the code alone.
        logger.exception("job %s failed unexpectedly", identifier)
        finish_job(identifier, JobStatus.FAILED, error_code=JobErrorCode.INTERNAL)
        return None

    try:
        left_over = _complete(identifier, result)
    except Exception:
        # The result could not be saved -- a constraint refused it, or the
        # database went away. The transaction rolled back, so the job is still
        # `running`; fail it rather than leave it there or call it ready.
        logger.exception("job %s: could not record its result", identifier)
        _discard_files(storage, result.stored_keys)
        finish_job(identifier, JobStatus.FAILED, error_code=JobErrorCode.INTERNAL)
        return None
    if left_over is None:  # not this attempt's to finish: nothing was saved
        _discard_files(storage, result.stored_keys)
        return None
    _discard_files(storage, left_over)
    logger.info("job %s ready: %s", identifier, result.summary)
    return result.summary


def _kind_of(job_id: UUID) -> JobKind | None:
    """The job's kind, or None if there is no such job (the claim then says so)."""
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id)
        return None if job is None else job.kind


def _discard_files(storage: Storage, keys: Iterable[str]) -> None:
    """Delete stored files no row will ever point at."""
    for key in keys:
        storage.delete(key)


def _claim(job_id: UUID) -> VideoRef | None:
    """Move the job to `running` and return what the processor needs.

    Returns None when there is nothing to do: no such job, or a job some other
    attempt has already taken. The row is locked while it is inspected, so two
    workers handed the same id cannot both claim it.
    """
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id, with_for_update=True)
        if job is None:
            logger.warning("job %s does not exist", job_id)
            return None
        if job.status is not JobStatus.QUEUED:
            logger.info("job %s is already %s; not running it again", job_id, job.status)
            return None
        video = job.match.video
        if video is None:
            # A match with nothing to process. Failing it here, inside the
            # claim, means it never sits in `running` pretending otherwise.
            logger.warning("job %s: match %s has no video", job_id, job.match_id)
            transition(job, JobStatus.FAILED, error_code=JobErrorCode.MISSING_VIDEO_FILE)
            return None
        # Moves the match to `processing` in the same transaction.
        transition(job, JobStatus.RUNNING, stage=JobStage.INGESTED, progress=0.0)
        return VideoRef(
            id=video.id,
            match_id=job.match_id,
            storage_key=video.storage_key,
            original_filename=video.original_filename,
            content_type=video.content_type,
            byte_size=video.byte_size,
        )


def _complete(job_id: UUID, result: ProcessingResult) -> tuple[str, ...] | None:
    """Save the result and mark the job `ready`, in one transaction.

    Returns None, writing nothing, if the job is no longer this attempt's to
    finish: a terminal job keeps the metadata and verdict it already has.
    Otherwise returns the stored files the result named that no row took, for
    the caller to delete once this has committed: a playback copy, when the
    video already has one (`pbworker-backfill-playback` got there first). An
    existing copy is never replaced.
    """
    with session_scope() as session:
        job = session.get(AnalysisJob, job_id, with_for_update=True)
        if job is None:
            logger.warning("job %s vanished before it could be finished", job_id)
            return None
        if job.status is not JobStatus.RUNNING:
            logger.warning("job %s is %s; not recording a result for it", job_id, job.status)
            return None
        video = job.match.video
        if video is None:
            transition(job, JobStatus.FAILED, error_code=JobErrorCode.MISSING_VIDEO_FILE)
            return None
        metadata = result.metadata
        video.width = metadata.width
        video.height = metadata.height
        video.rotation_degrees = metadata.rotation_degrees
        video.average_fps = metadata.average_fps
        video.duration_seconds = metadata.duration_seconds
        video.frame_count = metadata.frame_count
        video.codec = metadata.codec
        video.metadata_extracted_at = utcnow()
        video.camera_jumps = (
            None if result.camera_jumps is None else [asdict(jump) for jump in result.camera_jumps]
        )
        unused: tuple[str, ...] = ()
        if result.playback_storage_key is not None:
            if video.playback_storage_key is None:
                video.playback_storage_key = result.playback_storage_key
            else:
                unused = (result.playback_storage_key,)
        job.match.reference_frames.extend(
            ReferenceFrame(
                ordinal=ordinal,
                kind=still.kind,
                position_seconds=still.position_seconds,
                source_frame_count=still.source_frame_count,
                storage_key=still.storage_key,
                width=still.width,
                height=still.height,
                byte_size=still.byte_size,
            )
            for ordinal, still in enumerate(result.stills)
        )
        # Also moves the match to `calibration_required`, in this same commit.
        transition(job, JobStatus.READY, stage=JobStage.METADATA_READY)
        return unused
