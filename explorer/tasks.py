import logging
import os
import tempfile
import threading
from datetime import timedelta

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from explorer.models import BuildingExplorer, ComplexExplorer, ExplorerAIJob
from explorer.services.extraction import extract_building_from_pdf
from explorer.services.spatial_matcher import (
    analyze_view_overlay,
    auto_analyze_building_facade,
    auto_detect_complex_blocks,
    generate_building_atmosphere_renders,
)

logger = logging.getLogger(__name__)

STALE_JOB_SECONDS = 360


def _update_job(job_id, **fields):
    ExplorerAIJob.objects.filter(pk=job_id).update(updated_at=timezone.now(), **fields)


def expire_stale_jobs(*, company=None, building_explorer=None, complex_explorer=None) -> int:
    """Mark jobs stuck beyond the hard worker limit as FAILED so UI never spins forever."""
    cutoff = timezone.now() - timedelta(seconds=STALE_JOB_SECONDS)
    qs = ExplorerAIJob.objects.filter(
        status__in=(ExplorerAIJob.STATUS_QUEUED, ExplorerAIJob.STATUS_RUNNING),
        updated_at__lt=cutoff,
    )
    if company is not None:
        qs = qs.filter(company=company)
    if building_explorer is not None:
        qs = qs.filter(building_explorer=building_explorer)
    if complex_explorer is not None:
        qs = qs.filter(complex_explorer=complex_explorer)

    stale_b_ids = list(
        qs.exclude(building_explorer_id__isnull=True).values_list('building_explorer_id', flat=True)
    )
    now = timezone.now()
    updated = qs.update(
        status=ExplorerAIJob.STATUS_FAILED,
        error_message=_("Job timed out or worker restarted. Please retry."),
        finished_at=now,
        updated_at=now,
    )
    if stale_b_ids:
        BuildingExplorer.objects.filter(
            pk__in=stale_b_ids,
            extraction_status=BuildingExplorer.STATUS_PROCESSING,
        ).update(extraction_status=BuildingExplorer.STATUS_FAILED, updated_at=now)
    return updated


def serialize_ai_job(job: ExplorerAIJob) -> dict:
    return {
        'ok': job.status != ExplorerAIJob.STATUS_FAILED,
        'queued': job.status in (ExplorerAIJob.STATUS_QUEUED, ExplorerAIJob.STATUS_RUNNING),
        'job_id': str(job.id),
        'job_type': job.job_type,
        'status': job.status,
        'progress': int(job.progress or 0),
        'step_message': job.step_message or '',
        'params': job.params or {},
        'result': job.result or {},
        'error': job.error_message or '',
    }


def get_active_job(*, building_explorer=None, complex_explorer=None) -> ExplorerAIJob | None:
    expire_stale_jobs(building_explorer=building_explorer, complex_explorer=complex_explorer)
    qs = ExplorerAIJob.objects.filter(
        status__in=(ExplorerAIJob.STATUS_QUEUED, ExplorerAIJob.STATUS_RUNNING),
    )
    if building_explorer is not None:
        qs = qs.filter(building_explorer=building_explorer)
    if complex_explorer is not None:
        qs = qs.filter(complex_explorer=complex_explorer)
    return qs.order_by('-created_at').first()


def get_or_create_ai_job(
    *,
    company,
    job_type: str,
    building_explorer: BuildingExplorer | None = None,
    complex_explorer: ComplexExplorer | None = None,
    params: dict | None = None,
    initial_message: str = '',
) -> tuple[ExplorerAIJob, bool]:
    """Deduplicate identical active jobs so double-clicks reuse the running background task."""
    params_norm = dict(params or {})
    expire_stale_jobs(
        company=company,
        building_explorer=building_explorer,
        complex_explorer=complex_explorer,
    )
    qs = ExplorerAIJob.objects.filter(
        company=company,
        job_type=job_type,
        building_explorer=building_explorer,
        complex_explorer=complex_explorer,
        status__in=(ExplorerAIJob.STATUS_QUEUED, ExplorerAIJob.STATUS_RUNNING),
    )
    for existing in qs.order_by('-created_at'):
        if (existing.params or {}) == params_norm:
            return existing, False

    job = ExplorerAIJob.objects.create(
        company=company,
        job_type=job_type,
        building_explorer=building_explorer,
        complex_explorer=complex_explorer,
        status=ExplorerAIJob.STATUS_QUEUED,
        progress=5,
        step_message=str(initial_message)[:255],
        params=params_norm,
    )
    return job, True


def enqueue_ai_job(job: ExplorerAIJob, task_fn) -> ExplorerAIJob:
    """Dispatch Celery task cleanly (on commit if in transaction, eager in test mode when configured)."""
    if getattr(settings, 'CELERY_TASK_ALWAYS_EAGER', False):
        task_fn.apply(args=[str(job.id)])
        job.refresh_from_db()
        return job

    def _dispatch():
        try:
            async_res = task_fn.delay(str(job.id))
            ExplorerAIJob.objects.filter(pk=job.pk).update(
                celery_task_id=str(getattr(async_res, 'id', '') or ''),
            )
        except Exception as exc:
            logger.warning("Celery dispatch failed for job %s, using local thread fallback: %s", job.pk, exc)
            _spawn_fallback_thread(str(job.pk), task_fn)

    conn = transaction.get_connection()
    if conn.in_atomic_block:
        transaction.on_commit(_dispatch)
    else:
        _dispatch()
    return job


def _claim_job_for_execution(job_id: str, step_message: str, progress: int = 12) -> ExplorerAIJob | None:
    """Atomically transition a QUEUED job to RUNNING so Celery and thread fallbacks never double-run."""
    now = timezone.now()
    claimed = ExplorerAIJob.objects.filter(
        pk=job_id,
        status=ExplorerAIJob.STATUS_QUEUED,
    ).update(
        status=ExplorerAIJob.STATUS_RUNNING,
        started_at=now,
        updated_at=now,
        progress=progress,
        step_message=str(step_message)[:255],
        error_message='',
    )
    if not claimed:
        return None
    return ExplorerAIJob.objects.filter(pk=job_id).first()


def _spawn_fallback_thread(job_id: str, task_fn):
    def _runner():
        close_old_connections()
        try:
            task_fn.run(job_id)
        except Exception as exc:
            logger.exception("Fallback thread failed for job %s: %s", job_id, exc)
        finally:
            close_old_connections()

    t = threading.Thread(target=_runner, daemon=True, name=f"explorer-job-{job_id[:8]}")
    t.start()


def kick_orphaned_queued_job(job: ExplorerAIJob) -> bool:
    """
    Self-healing fallback: if a queued job has waited >= 6s without being picked up
    (e.g. celery_worker down or busy behind SMS tasks), start it on a local background thread.
    Atomic _claim_job_for_execution ensures only one runner ever executes the job.
    """
    if job.status != ExplorerAIJob.STATUS_QUEUED:
        return False
    if (timezone.now() - job.created_at).total_seconds() < 6.0:
        return False

    task_map = {
        ExplorerAIJob.JOB_PDF_EXTRACT: run_pdf_extraction_job,
        ExplorerAIJob.JOB_FACADE_AI: run_facade_ai_job,
        ExplorerAIJob.JOB_VIEW_AI: run_facade_ai_job,
        ExplorerAIJob.JOB_ATMOSPHERE_AI: run_atmosphere_ai_job,
        ExplorerAIJob.JOB_COMPLEX_BLOCKS_AI: run_complex_blocks_ai_job,
    }
    task_fn = task_map.get(job.job_type)
    if not task_fn:
        return False

    logger.info("Kicking orphaned queued job %s (%s) via local daemon thread.", job.pk, job.job_type)
    _spawn_fallback_thread(str(job.pk), task_fn)
    return True


def _mark_job_failed(job_id, exc: Exception, default_msg: str):
    logger.exception("Explorer AI job %s failed: %s", job_id, exc)
    err = (
        _("Task exceeded background execution time limit. Please try again.")
        if isinstance(exc, SoftTimeLimitExceeded)
        else (str(exc) or default_msg)
    )
    _update_job(
        job_id,
        status=ExplorerAIJob.STATUS_FAILED,
        error_message=err,
        finished_at=timezone.now(),
    )


@shared_task(bind=True, soft_time_limit=300, time_limit=330)
def run_pdf_extraction_job(self, job_id: str):
    job = _claim_job_for_execution(job_id, _("Preparing PDF album extraction..."), progress=6)
    if not job:
        return
    if not job.building_explorer_id:
        _mark_job_failed(job.pk, ValueError("Missing building explorer"), "Missing building explorer")
        return

    explorer_obj = BuildingExplorer.objects.select_related('building', 'building__company').filter(pk=job.building_explorer_id).first()
    if not explorer_obj or not explorer_obj.source_pdf:
        _mark_job_failed(job.pk, ValueError("Uploaded PDF file was not found."), "PDF file not found.")
        return

    try:
        with tempfile.NamedTemporaryFile(suffix='.pdf', delete=True) as tmp:
            with explorer_obj.source_pdf.open('rb') as src:
                for chunk in src.chunks():
                    tmp.write(chunk)
            tmp.flush()

            summary = extract_building_from_pdf(
                explorer_obj,
                tmp.name,
                progress_cb=lambda pct, msg: _update_job(job.pk, progress=pct, step_message=msg),
            )
        _update_job(
            job.pk,
            status=ExplorerAIJob.STATUS_SUCCEEDED,
            progress=100,
            step_message=_("PDF extraction complete!"),
            result={'reload': True, 'summary': summary},
            finished_at=timezone.now(),
        )
    except Exception as exc:
        BuildingExplorer.objects.filter(pk=explorer_obj.pk).update(
            extraction_status=BuildingExplorer.STATUS_FAILED,
            extraction_summary={'error': str(exc)},
            updated_at=timezone.now(),
        )
        _mark_job_failed(job.pk, exc, _("PDF extraction failed."))


@shared_task(bind=True, soft_time_limit=300, time_limit=330)
def run_facade_ai_job(self, job_id: str):
    job = _claim_job_for_execution(job_id, _("Analyzing exterior facade with Spatial AI..."), progress=25)
    if not job:
        return
    if not job.building_explorer_id:
        _mark_job_failed(job.pk, ValueError("Missing building explorer"), "Missing building explorer")
        return

    explorer_obj = BuildingExplorer.objects.select_related('building', 'building__company').filter(pk=job.building_explorer_id).first()
    if not explorer_obj:
        _mark_job_failed(job.pk, ValueError("Building explorer not found."), "Building explorer not found.")
        return

    view_path = str((job.params or {}).get('view_path', '') or '').strip()
    cb = lambda pct, msg: _update_job(job.pk, progress=pct, step_message=msg)
    try:
        if view_path:
            res = analyze_view_overlay(explorer_obj, view_path, progress_cb=cb)
        else:
            res = auto_analyze_building_facade(explorer_obj, progress_cb=cb)
            if res.get('ok'):
                res['floors'] = {
                    str(fe.floor_number): fe.facade_polygon
                    for fe in explorer_obj.floors.order_by('floor_number')
                }
                res['facade_faces'] = explorer_obj.facade_faces or []

        if res.get('ok'):
            _update_job(
                job.pk,
                status=ExplorerAIJob.STATUS_SUCCEEDED,
                progress=100,
                step_message=_("Facade floor bands detected!"),
                result={**res, 'view_path': view_path},
                finished_at=timezone.now(),
            )
        else:
            _update_job(
                job.pk,
                status=ExplorerAIJob.STATUS_FAILED,
                error_message=res.get('error') or _("AI facade detection failed."),
                finished_at=timezone.now(),
            )
    except Exception as exc:
        _mark_job_failed(job.pk, exc, _("AI facade detection failed."))


@shared_task(bind=True, soft_time_limit=300, time_limit=330)
def run_atmosphere_ai_job(self, job_id: str):
    job = _claim_job_for_execution(job_id, _("Generating AI Sunset & Night renders..."), progress=25)
    if not job:
        return
    if not job.building_explorer_id:
        _mark_job_failed(job.pk, ValueError("Missing building explorer"), "Missing building explorer")
        return

    explorer_obj = BuildingExplorer.objects.select_related('building').filter(pk=job.building_explorer_id).first()
    if not explorer_obj:
        _mark_job_failed(job.pk, ValueError("Building explorer not found."), "Building explorer not found.")
        return

    cb = lambda pct, msg: _update_job(job.pk, progress=pct, step_message=msg)
    try:
        res = generate_building_atmosphere_renders(explorer_obj, progress_cb=cb)
        if res.get('ok'):
            _update_job(
                job.pk,
                status=ExplorerAIJob.STATUS_SUCCEEDED,
                progress=100,
                step_message=_("AI Sunset & Night renders generated!"),
                result=res,
                finished_at=timezone.now(),
            )
        else:
            _update_job(
                job.pk,
                status=ExplorerAIJob.STATUS_FAILED,
                error_message=res.get('error') or _("Atmosphere generation failed."),
                finished_at=timezone.now(),
            )
    except Exception as exc:
        _mark_job_failed(job.pk, exc, _("Atmosphere generation failed."))


@shared_task(bind=True, soft_time_limit=300, time_limit=330)
def run_complex_blocks_ai_job(self, job_id: str):
    job = _claim_job_for_execution(job_id, _("Matching aerial blocks against masterplan & key-maps..."), progress=35)
    if not job:
        return
    if not job.complex_explorer_id:
        _mark_job_failed(job.pk, ValueError("Missing complex explorer"), "Missing complex explorer")
        return

    complex_obj = ComplexExplorer.objects.select_related('company').filter(pk=job.complex_explorer_id).first()
    if not complex_obj:
        _mark_job_failed(job.pk, ValueError("Complex explorer not found."), "Complex explorer not found.")
        return

    try:
        res = auto_detect_complex_blocks(complex_obj)
        if res.get('ok'):
            _update_job(
                job.pk,
                status=ExplorerAIJob.STATUS_SUCCEEDED,
                progress=100,
                step_message=_("Building blocks matched!"),
                result=res,
                finished_at=timezone.now(),
            )
        else:
            _update_job(
                job.pk,
                status=ExplorerAIJob.STATUS_FAILED,
                error_message=res.get('error') or _("AI block matching failed."),
                finished_at=timezone.now(),
            )
    except Exception as exc:
        _mark_job_failed(job.pk, exc, _("AI block matching failed."))