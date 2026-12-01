
import sys
import time
import logging
import datetime
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

# Ensure logs can handle UTF-8 symbols
if sys.stdout.encoding != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except AttributeError:
        # Fallback for older python versions
        import io
        sys.stdout = io.TextIOWrapper(sys.stdout.detach(), encoding='utf-8')
from sqlalchemy import create_engine, or_, and_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from models import Paper, JobLog, PaperEmbedding, PatternExperimentResult
from taxonomy import PROMPT_VERSION as TAXONOMY_PROMPT_VERSION, validate_classification_output
from core.pdf_utils import (
    PdfDownloadError,
    get_local_pdf_path as _get_local_pdf_path,
    download_pdf as _download_pdf,
    download_pdf_strict as _download_pdf_strict,
)
from core.text_utils import sanitize_text
from services.citation_service import resolve_citations, backfill_citation_links
from services.pdf_offload_service import OffloadResult, pdf_offload_service
from services.pdf_service import (
    extract_text_from_pdf,
    extract_sections,
    extract_citations,
    process_pdf as _process_pdf,
)
from services.llm_service import llm_service, embedding_service
from config import settings

EXTRACTION_FAILED = "[FAILED]"
DOWNLOAD_FAILED = "[DOWNLOAD FAILED]"
NO_ABSTRACT_EXTRACTED = "[NO_ABSTRACT]"
_UNUSABLE_TEXT_SENTINELS = frozenset({
    EXTRACTION_FAILED,
    DOWNLOAD_FAILED,
    NO_ABSTRACT_EXTRACTED,
})


def _first_usable_text(*candidates: str | None) -> str | None:
    """Return the first non-empty candidate that is not an extraction failure sentinel."""
    for candidate in candidates:
        cleaned = (candidate or "").strip()
        if cleaned and cleaned not in _UNUSABLE_TEXT_SENTINELS:
            return cleaned
    return None

# Setup Logger
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger("ProdWorker")
logging.getLogger("pypdf").setLevel(logging.ERROR)

# Configuration
DB_URL = settings.DATABASE_URL
PDF_DIR = settings.PDF_SAVE_DIR

# Pool sized to comfortably accommodate WORKER_CONCURRENCY + scheduler/API
# usage. SQLAlchemy default is 5 — too small for parallel workers. SQLite
# (test harness) uses a SingletonThreadPool that doesn't accept these kwargs.
_engine_kwargs = {"pool_pre_ping": True}
if not DB_URL.startswith("sqlite"):
    _engine_kwargs.update(
        pool_size=max(10, settings.WORKER_CONCURRENCY + 5),
        max_overflow=20,
    )
engine = create_engine(DB_URL, **_engine_kwargs)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Limits simultaneous LLM/embedding HTTP calls to LiteLLM/Ollama. The worker
# pool itself is wider so I/O (PDF download, DB) keeps moving while heavy
# inference is gated.
_llm_semaphore = threading.Semaphore(max(1, settings.WORKER_LLM_CONCURRENCY))


class PDFProcessorLite:
    """Backward-compatible shim. Delegates to services/pdf_service.py.

    Kept because 6 test files import PDFProcessorLite from production_worker.
    """

    def extract_text_from_pdf(self, pdf_path: str) -> str:
        return extract_text_from_pdf(pdf_path)

    def extract_sections(self, full_text: str) -> dict:
        return extract_sections(full_text)

    def extract_citations(self, pdf_path: str) -> list:
        return extract_citations(pdf_path)

    def process_pdf(self, pdf_path: str):
        return _process_pdf(pdf_path)


def get_local_pdf_path(arxiv_id: str) -> str:
    """Backward-compatible wrapper. Delegates to core.pdf_utils."""
    return _get_local_pdf_path(arxiv_id, PDF_DIR)


def download_pdf(url: str, arxiv_id: str) -> str:
    """Backward-compatible wrapper. Delegates to core.pdf_utils."""
    return _download_pdf(url, arxiv_id, PDF_DIR)


def download_pdf_strict(url: str, arxiv_id: str) -> str:
    """Strict download wrapper that raises PdfDownloadError on failure."""
    return _download_pdf_strict(url, arxiv_id, PDF_DIR)


def log_job(db, job_name, status, details=None, error=None):
    try:
        job = JobLog(
            job_name=job_name,
            status=status,
            start_time=datetime.datetime.utcnow(),
            end_time=datetime.datetime.utcnow(),
            job_details=details,
            error_message=error,
        )
        db.add(job)
        db.commit()
    except Exception as e:
        logger.error(f"Failed to write job log: {e}")


def _fetch_pending_paper_ids(db, batch_size: int) -> list[int]:
    """Fetch a batch of paper IDs that need processing.

    Returns IDs (not ORM objects) so each worker thread loads its own
    instance under its own session — avoids SQLAlchemy cross-session bugs.
    """
    query = db.query(Paper.id).outerjoin(PaperEmbedding).filter(
        or_(
            Paper.is_downloaded.is_(False),
            Paper.extracted_abstract.is_(None),
            Paper.citations.is_(None),
            PaperEmbedding.id.is_(None),
        )
    ).filter(
        or_(
            Paper.extracted_abstract.is_(None),
            and_(
                Paper.extracted_abstract != EXTRACTION_FAILED,
                Paper.extracted_abstract != DOWNLOAD_FAILED,
            ),
        )
    )

    if settings.WORKER_BACKLOG_DAYS and settings.WORKER_BACKLOG_DAYS > 0:
        cutoff = (
            datetime.datetime.now()
            - datetime.timedelta(days=settings.WORKER_BACKLOG_DAYS)
        ).date()
        query = query.filter(Paper.published_date >= cutoff)

    rows = query.order_by(Paper.published_date.desc()).limit(batch_size).all()
    return [row[0] for row in rows]


def _log_offload_result(db, result: OffloadResult) -> None:
    """Persist a JobLog entry when an offload attempt ran or errored."""
    status_map = {
        "offloaded": "SUCCESS",
        "no_candidates": "WARNING",
        "failed": "FAILED",
    }
    status = status_map.get(result.status)
    if status is None:
        return
    details = {
        "status": result.status,
        "files_archived": result.files_archived,
        "files_removed": result.files_removed,
        "freed_bytes": result.freed_bytes,
        "remote_tar": result.remote_tar,
        "md5": result.md5,
    }
    log_job(db, "pdf_offload", status, details, result.error)


def _mark_download_failed(db, paper: Paper, error_msg: str) -> None:
    """Permanently mark a paper whose PDF failed with a non-retryable error."""
    paper.is_downloaded = True
    paper.extracted_abstract = DOWNLOAD_FAILED
    paper.extracted_introduction = DOWNLOAD_FAILED
    db.commit()
    log_job(db, "worker_download", "FAILED", {"arxiv_id": paper.arxiv_id}, error_msg)


def _retry_after_offload(db, url: str, arxiv_id: str, exc: PdfDownloadError) -> tuple[str | None, str | None]:
    """Run Drive offload on ENOSPC and retry the download once if space freed."""
    result = pdf_offload_service.ensure_space(PDF_DIR, force=True)
    _log_offload_result(db, result)
    if not result.space_available:
        reason = result.error or exc.message
        logger.warning("Deferring %s: disk full and offload returned %s (%s)", arxiv_id, result.status, reason)
        log_job(db, "worker_download", "DEFERRED", {"arxiv_id": arxiv_id, "offload_status": result.status}, reason)
        return None, None

    try:
        return download_pdf_strict(url, arxiv_id), None
    except PdfDownloadError as retry_exc:
        if retry_exc.code == "pdf_disk_full" or retry_exc.retryable:
            logger.warning("Deferring %s after offload retry (%s): %s", arxiv_id, retry_exc.code, retry_exc.message)
            log_job(db, "worker_download", "DEFERRED", {"arxiv_id": arxiv_id, "code": retry_exc.code}, retry_exc.message)
            return None, None
        return None, retry_exc.message


def _try_download_with_offload(db, url: str, arxiv_id: str) -> tuple[str | None, str | None]:
    """Download a PDF, offloading old PDFs on ENOSPC. Returns (path, permanent_error)."""
    try:
        return download_pdf_strict(url, arxiv_id), None
    except PdfDownloadError as exc:
        if exc.code == "pdf_disk_full":
            return _retry_after_offload(db, url, arxiv_id, exc)
        if exc.retryable:
            logger.warning("Deferring %s on retryable download error (%s): %s", arxiv_id, exc.code, exc.message)
            log_job(db, "worker_download", "DEFERRED", {"arxiv_id": arxiv_id, "code": exc.code}, exc.message)
            return None, None
        return None, exc.message
    except Exception as exc:
        logger.error("Unexpected download error for %s: %s", arxiv_id, exc)
        return None, str(exc)


def _download_step(db, paper) -> str | None:
    """Return local PDF path, or None if deferred or permanently failed."""
    pdf_path = get_local_pdf_path(paper.arxiv_id)
    if pdf_path and paper.is_downloaded:
        return pdf_path

    permanent_error: str | None = None
    if not pdf_path:
        url = paper.pdf_url or f"https://arxiv.org/pdf/{paper.arxiv_id}.pdf"
        pdf_path, permanent_error = _try_download_with_offload(db, url, paper.arxiv_id)

    if pdf_path:
        paper.is_downloaded = True
        db.commit()
        log_job(db, "worker_download", "SUCCESS", {"arxiv_id": paper.arxiv_id})
        return pdf_path

    if permanent_error is not None:
        _mark_download_failed(db, paper, permanent_error)
    return None


def _extract_step(db, paper, processor, pdf_path: str) -> None:
    needs_extract = (
        not paper.extracted_abstract
        or paper.extracted_abstract == EXTRACTION_FAILED
        or paper.citations is None
    )
    if not needs_extract:
        return

    logger.info(f"Step 2: Starting PDF processing for {paper.arxiv_id}...")
    with _llm_semaphore:
        result = processor.process_pdf(pdf_path)

    if not result:
        logger.warning(f"Step 2: No result for {paper.arxiv_id}, rolling back...")
        db.rollback()
        paper = db.query(Paper).filter(Paper.id == paper.id).first()
        paper.extracted_abstract = EXTRACTION_FAILED
        paper.extracted_introduction = (
            "Extraction failed: corrupted PDF or incompatible format"
        )
        db.commit()
        log_job(
            db, "worker_embed", "FAILED",
            {"arxiv_id": paper.arxiv_id}, "Extraction failed",
        )
        return

    logger.info(f"Step 2: Sanitizing data for {paper.arxiv_id}...")
    extracted_abs = sanitize_text(result['sections']['abstract'])
    fallback_abs = sanitize_text(paper.summary or "")
    paper.extracted_abstract = extracted_abs or fallback_abs or NO_ABSTRACT_EXTRACTED
    paper.extracted_introduction = sanitize_text(result['sections']['introduction']) or None
    paper.citations = result['citations']
    paper.entities = result['entities']

    if result['embeddings']['abstract']:
        paper.abstract_embedding = result['embeddings']['abstract']
    if result['embeddings']['introduction']:
        paper.introduction_embedding = result['embeddings']['introduction']

    logger.info(f"Step 2: Committing data for {paper.arxiv_id}...")
    db.commit()

    logger.info(f"Step 2.1: Resolving citations for {paper.arxiv_id}...")
    resolve_citations(paper, paper.citations, db)

    log_job(
        db, "worker_embed", "SUCCESS",
        {"arxiv_id": paper.arxiv_id, "citations_count": len(result['citations'])},
    )


def _search_embedding_step(db, paper: Paper) -> None:
    try:
        search_text = _first_usable_text(
            paper.summary, paper.extracted_abstract, paper.title
        )
        if not search_text:
            logger.warning(f"No valid text to embed for {paper.arxiv_id}, skipping search sync.")
            return

        existing_emb = (
            db.query(PaperEmbedding)
            .filter(PaperEmbedding.paper_id == paper.id)
            .first()
        )
        if existing_emb:
            return

        logger.info(f"Generating search embedding (768d) for {paper.arxiv_id}...")
        with _llm_semaphore:
            search_emb = embedding_service.generate_embedding(
                embedding_service.sanitize_text(search_text)
            )
        if not search_emb:
            logger.warning(f"Failed to generate search embedding for {paper.arxiv_id}")
            return

        new_emb = PaperEmbedding(
            paper_id=paper.id,
            embedding=search_emb,
            embedding_config={"purpose": "search", "dimension": 768},
            embedding_metadata={"source_model": "gemini-embedding-001"},
        )
        try:
            db.add(new_emb)
            db.commit()
            logger.info(f"Created PaperEmbedding for {paper.arxiv_id}")
        except IntegrityError:
            db.rollback()
            logger.info(
                f"PaperEmbedding for {paper.arxiv_id} created concurrently; skipping"
            )
    except Exception as sync_err:
        logger.error(f"Failed to sync search embedding for {paper.arxiv_id}: {sync_err}")
        db.rollback()


def _build_pattern_result(
    paper: Paper,
    model_name: str,
    parsed: dict,
    elapsed: float,
) -> PatternExperimentResult:
    """Construct a validated PatternExperimentResult ORM row from parsed LLM output."""
    issues = validate_classification_output(parsed)
    patterns = parsed.get("patterns", [])
    return PatternExperimentResult(
        arxiv_id=paper.arxiv_id,
        paper_title=(paper.title or "")[:200],
        prompt_version=TAXONOMY_PROMPT_VERSION,
        model_name=model_name,
        is_agentic=parsed.get("is_agentic"),
        primary_category=parsed.get("primary_category"),
        reasoning=parsed.get("reasoning", ""),
        patterns=patterns,
        raw_json=parsed,
        num_patterns=len(patterns),
        taxonomy_violations=issues if issues else None,
        num_violations=len(issues),
        elapsed_seconds=elapsed,
        error=None,
    )


def _persist_pattern_result(db, paper: Paper, result: PatternExperimentResult, elapsed: float) -> None:
    """Insert PatternExperimentResult and record worker_classify job log."""
    try:
        db.add(result)
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.info(
            f"PatternExperimentResult for {paper.arxiv_id} created concurrently; skipping"
        )
        return

    agentic_str = str(result.is_agentic)[:5] if result.is_agentic is not None else "err"
    logger.info(
        f"Step 3: Classified {paper.arxiv_id} -> {result.primary_category} "
        f"(agentic={agentic_str}) in {elapsed:.1f}s"
    )
    log_job(
        db, "worker_classify", "SUCCESS",
        {
            "arxiv_id": paper.arxiv_id,
            "is_agentic": result.is_agentic,
            "category": result.primary_category,
        },
    )


def _classify_step(db, paper: Paper) -> None:
    try:
        existing = (
            db.query(PatternExperimentResult)
            .filter(
                PatternExperimentResult.arxiv_id == paper.arxiv_id,
                PatternExperimentResult.prompt_version == TAXONOMY_PROMPT_VERSION,
            )
            .first()
        )
        if existing:
            return

        abstract_text = _first_usable_text(paper.extracted_abstract, paper.summary) or ""
        if len(abstract_text) <= 50:
            logger.info(f"Step 3: Skipping classification for {paper.arxiv_id} (insufficient abstract text)")
            return

        logger.info(f"Step 3: Classifying patterns for {paper.arxiv_id}...")
        start = time.time()
        with _llm_semaphore:
            parsed = llm_service.classify_paper(paper.title, abstract_text)
        elapsed = time.time() - start
        model_name = getattr(llm_service, "model_name", getattr(llm_service, "chat_model", "unknown"))

        if parsed is None:
            logger.warning(f"Step 3: LLM unavailable or returned None for {paper.arxiv_id}; deferring classification")
            log_job(db, "worker_classify", "FAILED", {"arxiv_id": paper.arxiv_id, "model": model_name}, "LLM returned None")
            return

        result = _build_pattern_result(paper, model_name, parsed, elapsed)
        _persist_pattern_result(db, paper, result, elapsed)
    except Exception as classify_err:
        logger.error(f"Step 3: Classification failed for {paper.arxiv_id}: {classify_err}")
        db.rollback()
        log_job(
            db, "worker_classify", "FAILED",
            {"arxiv_id": paper.arxiv_id}, str(classify_err),
        )


def _process_paper(paper_id: int, processor: PDFProcessorLite) -> str:
    """Run the full pipeline for one paper. Owns its own DB session.

    Exceptions are logged and swallowed so a single bad paper cannot crash
    its sibling tasks in the batch.
    """
    db = SessionLocal()
    arxiv_id = "?"
    try:
        paper = db.query(Paper).filter(Paper.id == paper_id).first()
        if not paper:
            return f"missing:{paper_id}"
        arxiv_id = paper.arxiv_id

        pdf_path = _download_step(db, paper)
        if not pdf_path:
            if paper.extracted_abstract == DOWNLOAD_FAILED:
                return f"download_failed:{arxiv_id}"
            return f"deferred:{arxiv_id}"

        with pdf_offload_service.track_active_pdf(pdf_path):
            _extract_step(db, paper, processor, pdf_path)
        _search_embedding_step(db, paper)
        _classify_step(db, paper)

        logger.info(f"Completed processing state for {arxiv_id}")
        return f"ok:{arxiv_id}"
    except Exception as paper_err:
        logger.error(f"Critical error processing {arxiv_id} (id={paper_id}): {paper_err}")
        try:
            db.rollback()
            log_job(
                db, "worker_process", "FAILED",
                {"arxiv_id": arxiv_id}, str(paper_err),
            )
        except Exception:
            pass
        return f"error:{arxiv_id}"
    finally:
        db.close()


def _maybe_proactive_offload() -> None:
    """Reclaim disk space to Google Drive before dispatching a batch if low."""
    if not settings.PDF_OFFLOAD_ENABLED or pdf_offload_service.has_sufficient_space(PDF_DIR):
        return
    db = SessionLocal()
    try:
        result = pdf_offload_service.ensure_space(PDF_DIR, force=False)
        _log_offload_result(db, result)
    except Exception as offload_err:
        logger.error(f"Proactive PDF offload check failed: {offload_err}")
    finally:
        db.close()


def run_worker():
    logger.info("🚀 Starting Production Worker (Lite Mode, parallel).")
    logger.info(f"DB: {DB_URL}")
    logger.info(f"PDF_DIR: {PDF_DIR}")
    logger.info(
        f"Concurrency: workers={settings.WORKER_CONCURRENCY} "
        f"llm_cap={settings.WORKER_LLM_CONCURRENCY} "
        f"batch={settings.WORKER_BATCH_SIZE} "
        f"backlog_days={settings.WORKER_BACKLOG_DAYS or 'unlimited'} "
        f"offload={settings.PDF_OFFLOAD_ENABLED}"
    )

    processor = PDFProcessorLite()
    executor = ThreadPoolExecutor(
        max_workers=settings.WORKER_CONCURRENCY,
        thread_name_prefix="paper-worker",
    )

    try:
        while True:
            _maybe_proactive_offload()

            db = SessionLocal()
            try:
                paper_ids = _fetch_pending_paper_ids(db, settings.WORKER_BATCH_SIZE)
            except Exception as fetch_err:
                logger.error(f"Failed to fetch pending papers: {fetch_err}")
                paper_ids = []
            finally:
                db.close()

            if not paper_ids:
                time.sleep(settings.WORKER_IDLE_SLEEP_SECONDS)
                continue

            logger.info(
                f"Dispatching batch of {len(paper_ids)} papers across "
                f"{settings.WORKER_CONCURRENCY} workers..."
            )
            batch_start = time.time()
            futures = {
                executor.submit(_process_paper, pid, processor): pid
                for pid in paper_ids
            }
            ok = failed = deferred = 0
            for fut in as_completed(futures):
                try:
                    outcome = fut.result()
                    if outcome.startswith("ok:"):
                        ok += 1
                    elif outcome.startswith("deferred:"):
                        deferred += 1
                    else:
                        failed += 1
                except Exception as e:
                    failed += 1
                    logger.error(f"Worker task crashed: {e}")

            elapsed = time.time() - batch_start
            logger.info(
                f"Batch complete: ok={ok} deferred={deferred} failed/skipped={failed} "
                f"in {elapsed:.1f}s ({elapsed/max(len(paper_ids),1):.1f}s/paper)"
            )
            if ok == 0 and deferred > 0:
                logger.warning(
                    "All papers in batch deferred (disk full or transient error); "
                    f"backing off {settings.WORKER_DISK_FULL_BACKOFF_SECONDS}s"
                )
                time.sleep(settings.WORKER_DISK_FULL_BACKOFF_SECONDS)
            else:
                time.sleep(settings.WORKER_BATCH_PAUSE_SECONDS)
    finally:
        # cancel_futures=True prevents shutdown from blocking on stuck LLM
        # calls when the worker process is terminated.
        executor.shutdown(wait=True, cancel_futures=True)


if __name__ == "__main__":
    if "--backfill" in sys.argv:
        backfill_citation_links(SessionLocal)
    else:
        run_worker()
