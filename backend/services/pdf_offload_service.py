"""Automatic Google Drive PDF offload service.

Streams oldest local PDFs into .tar archives via ``rclone rcat`` (zero local
scratch space on the PDF volume), verifies exact byte count and Google Drive
server-side MD5, uploads a matching manifest, and only then removes those
verified local PDFs to reclaim disk space.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from typing import BinaryIO, Iterator
import uuid

from config import settings

logger = logging.getLogger(__name__)

_GIB = 1024 ** 3
_PIPE_CHUNK_BYTES = 4 * 1024 * 1024  # 4 MiB streaming buffer
_EMERGENCY_RETRY_FREE_BYTES = 256 * 1024 * 1024  # 256 MiB minimum to retry one PDF
_ACTIVE_MTIME_GUARD_SECONDS = 300.0  # Never delete files modified in the last 5 min
_RCLONE_METADATA_TIMEOUT_SECONDS = 120
_EXCLUDED_SUBDIRS = frozenset({"postgres"})


@dataclass(frozen=True)
class PdfCandidate:
    """Immutable metadata for a local PDF eligible for archival."""

    relpath: str
    abs_path: Path
    size_bytes: int
    mtime: float


@dataclass(frozen=True)
class OffloadResult:
    """Outcome of a space-reclamation attempt."""

    status: str  # "offloaded" | "sufficient" | "already_freed" | "disabled" | "cooldown" | "no_candidates" | "failed"
    files_archived: int = 0
    files_removed: int = 0
    freed_bytes: int = 0
    tar_bytes: int = 0
    remote_tar: str | None = None
    md5: str | None = None
    error: str | None = None

    @property
    def space_available(self) -> bool:
        """True if the caller can proceed with downloading a PDF."""
        return self.status in {"offloaded", "sufficient", "already_freed"}


def _is_safe_relpath(relpath: str) -> bool:
    """Reject filenames that could act as tar options or escape the root."""
    if not relpath or relpath.startswith("-") or relpath.startswith("/"):
        return False
    if "\n" in relpath or "\r" in relpath or "\x00" in relpath:
        return False
    return ".." not in Path(relpath).parts


def _scan_dir_pdfs(
    directory: Path,
    prefix: str,
    active_paths: frozenset[Path],
    out: list[PdfCandidate],
) -> None:
    """Append regular non-empty PDFs from one directory into *out*."""
    try:
        entries = list(os.scandir(directory))
    except OSError as exc:
        logger.warning("Failed scanning %s for offload candidates: %s", directory, exc)
        return

    for entry in entries:
        if entry.name.startswith(".") or not entry.name.endswith(".pdf"):
            continue
        if not entry.is_file(follow_symlinks=False):
            continue
        abs_path = Path(entry.path).resolve()
        relpath = f"{prefix}{entry.name}"
        if abs_path in active_paths or not _is_safe_relpath(relpath):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if st.st_size > 0:
            out.append(PdfCandidate(relpath, abs_path, st.st_size, st.st_mtime))


def _select_oldest_batch(
    candidates: list[PdfCandidate],
    max_batch_bytes: int,
    cutoff_ts: float,
    now_ts: float,
    *,
    force: bool,
) -> list[PdfCandidate]:
    """Pick oldest PDFs up to *max_batch_bytes*, respecting age guards."""
    recent_guard = now_ts - _ACTIVE_MTIME_GUARD_SECONDS
    eligible = [c for c in candidates if c.mtime <= cutoff_ts]
    if not eligible and force:
        # Emergency ENOSPC fallback: allow younger PDFs, while still protecting
        # recently written files from concurrent readers.
        eligible = [c for c in candidates if c.mtime <= recent_guard]
    if not eligible:
        return []

    eligible.sort(key=lambda c: (c.mtime, c.relpath))
    batch: list[PdfCandidate] = []
    batch_bytes = 0
    for item in eligible:
        if batch and batch_bytes + item.size_bytes > max_batch_bytes:
            break
        batch.append(item)
        batch_bytes += item.size_bytes
    return batch


def _build_manifest_tsv(batch: list[PdfCandidate]) -> str:
    """Serialize archived file metadata as tab-separated lines."""
    lines = ["relpath\tsize_bytes\tmtime_iso"]
    for item in batch:
        iso = datetime.datetime.fromtimestamp(
            item.mtime, tz=datetime.timezone.utc
        ).isoformat(timespec="seconds")
        lines.append(f"{item.relpath}\t{item.size_bytes}\t{iso}")
    return "\n".join(lines) + "\n"


def _read_temp_stderr(fh: BinaryIO) -> str:
    """Read and decode captured stderr from a temporary file."""
    fh.flush()
    fh.seek(0)
    return fh.read().decode("utf-8", errors="replace").strip()


def _terminate_process(proc: subprocess.Popen) -> None:
    """Best-effort termination of a subprocess to avoid leaking children."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass


def _pump_and_hash(src: BinaryIO, dst: BinaryIO) -> tuple[int, str]:
    """Copy bytes from *src* to *dst* while computing byte count and MD5."""
    md5 = hashlib.md5()
    total = 0
    while chunk := src.read(_PIPE_CHUNK_BYTES):
        md5.update(chunk)
        total += len(chunk)
        dst.write(chunk)
    return total, md5.hexdigest()


def _format_broken_pipe_error(
    tar_proc: subprocess.Popen,
    rclone_proc: subprocess.Popen,
    tar_err: BinaryIO,
    rclone_err: BinaryIO,
    exc: BrokenPipeError,
) -> RuntimeError:
    """Surface captured rclone/tar stderr instead of a bare BrokenPipeError."""
    _terminate_process(tar_proc)
    try:
        rclone_rc = rclone_proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        _terminate_process(rclone_proc)
        rclone_rc = rclone_proc.returncode
    detail = _read_temp_stderr(rclone_err) or _read_temp_stderr(tar_err) or str(exc)
    return RuntimeError(f"rclone rcat exited early ({rclone_rc}): {detail}")


def _stream_tar_to_rclone(
    pdf_dir: Path,
    files_list_path: Path,
    remote_tar: str,
    rclone_bin: str,
    drive_chunk_size: str,
) -> tuple[int, str]:
    """Stream tar output directly into ``rclone rcat``, returning (bytes, md5)."""
    tar_cmd = ["tar", "-cf", "-", "-C", str(pdf_dir), "-T", str(files_list_path)]
    rclone_cmd = [
        rclone_bin, "rcat", remote_tar,
        "--drive-chunk-size", drive_chunk_size,
        "--retries", "3",
        "--low-level-retries", "10",
    ]
    tar_env = {**os.environ, "COPYFILE_DISABLE": "1"}
    with tempfile.TemporaryFile() as tar_err, tempfile.TemporaryFile() as rclone_err:
        tar_proc = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE, stderr=tar_err, env=tar_env)
        rclone_proc = subprocess.Popen(rclone_cmd, stdin=subprocess.PIPE, stderr=rclone_err)
        try:
            assert tar_proc.stdout is not None and rclone_proc.stdin is not None
            tar_bytes, local_md5 = _pump_and_hash(tar_proc.stdout, rclone_proc.stdin)
        except BrokenPipeError as exc:
            raise _format_broken_pipe_error(tar_proc, rclone_proc, tar_err, rclone_err, exc) from exc
        except Exception:
            _terminate_process(tar_proc)
            _terminate_process(rclone_proc)
            raise
        finally:
            if tar_proc.stdout:
                tar_proc.stdout.close()
            if rclone_proc.stdin:
                try:
                    rclone_proc.stdin.close()
                except BrokenPipeError:
                    pass

        if (tar_rc := tar_proc.wait()) != 0:
            raise RuntimeError(f"tar exited {tar_rc}: {_read_temp_stderr(tar_err)}")
        if (rclone_rc := rclone_proc.wait()) != 0:
            raise RuntimeError(f"rclone rcat exited {rclone_rc}: {_read_temp_stderr(rclone_err)}")
        if tar_bytes <= 0:
            raise RuntimeError("tar produced 0 bytes")
        return tar_bytes, local_md5


def _verify_remote_archive(
    remote_tar: str,
    expected_bytes: int,
    expected_md5: str,
    rclone_bin: str,
) -> None:
    """Confirm Google Drive stored the exact byte size and MD5 checksum."""
    proc = subprocess.run(
        [rclone_bin, "lsjson", "--hash", remote_tar],
        capture_output=True,
        text=True,
        timeout=_RCLONE_METADATA_TIMEOUT_SECONDS,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"rclone lsjson failed ({proc.returncode}): {proc.stderr.strip()}")
    items = json.loads(proc.stdout)
    if not items:
        raise RuntimeError(f"Remote archive missing after upload: {remote_tar}")

    info = items[0]
    remote_size = info.get("Size")
    remote_md5 = (info.get("Hashes") or {}).get("md5", "").lower()
    if remote_size != expected_bytes or not remote_md5 or remote_md5 != expected_md5.lower():
        raise RuntimeError(
            f"Archive checksum mismatch for {remote_tar}: "
            f"local=({expected_bytes}, {expected_md5}) remote=({remote_size}, {remote_md5})"
        )


def _upload_manifest(remote_manifest: str, content: str, rclone_bin: str) -> None:
    """Upload the TSV manifest alongside the verified archive."""
    proc = subprocess.run(
        [rclone_bin, "rcat", remote_manifest],
        input=content.encode("utf-8"),
        capture_output=True,
        timeout=_RCLONE_METADATA_TIMEOUT_SECONDS,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Manifest upload failed ({proc.returncode}): "
            f"{proc.stderr.decode('utf-8', errors='replace').strip()}"
        )


def _delete_verified_files(batch: list[PdfCandidate]) -> tuple[int, int]:
    """Unlink verified PDFs only if unchanged on disk since archival."""
    removed = 0
    freed = 0
    for item in batch:
        try:
            st = item.abs_path.stat()
            if st.st_size != item.size_bytes or st.st_mtime != item.mtime:
                logger.warning("Skipping delete for modified PDF: %s", item.relpath)
                continue
            item.abs_path.unlink()
            removed += 1
            freed += item.size_bytes
        except OSError as exc:
            logger.warning("Could not remove offloaded PDF %s: %s", item.relpath, exc)
    return removed, freed


class PdfOffloadService:
    """Manages serialized Google Drive archival and pruning of old local PDFs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_lock = threading.Lock()
        self._active_pdfs: dict[Path, int] = {}
        self._completed_seq = 0
        self._last_failure_monotonic: float | None = None
        self._last_failure_error: str | None = None

    @contextmanager
    def track_active_pdf(self, pdf_path: str | Path) -> Iterator[None]:
        """Protect *pdf_path* from deletion while a worker thread is reading it."""
        resolved = Path(pdf_path).resolve()
        with self._active_lock:
            self._active_pdfs[resolved] = self._active_pdfs.get(resolved, 0) + 1
        try:
            yield
        finally:
            with self._active_lock:
                remaining = self._active_pdfs.get(resolved, 1) - 1
                if remaining <= 0:
                    self._active_pdfs.pop(resolved, None)
                else:
                    self._active_pdfs[resolved] = remaining

    def _snapshot_active_pdfs(self) -> frozenset[Path]:
        with self._active_lock:
            return frozenset(self._active_pdfs.keys())

    def free_bytes(self, pdf_dir: str | Path | None = None) -> int:
        """Return free bytes on the filesystem hosting *pdf_dir*."""
        target = Path(pdf_dir or settings.PDF_SAVE_DIR)
        return shutil.disk_usage(target).free

    def has_sufficient_space(self, pdf_dir: str | Path | None = None) -> bool:
        """True if free space is at or above ``PDF_MIN_FREE_GB``."""
        try:
            min_bytes = int(settings.PDF_MIN_FREE_GB * _GIB)
            return self.free_bytes(pdf_dir) >= min_bytes
        except OSError as exc:
            logger.warning("Unable to inspect disk usage for %s: %s", pdf_dir or settings.PDF_SAVE_DIR, exc)
            return True

    def _scan_candidates(self, pdf_dir: Path) -> list[PdfCandidate]:
        active = self._snapshot_active_pdfs()
        candidates: list[PdfCandidate] = []
        _scan_dir_pdfs(pdf_dir, "", active, candidates)
        try:
            subdirs = list(os.scandir(pdf_dir))
        except OSError:
            return candidates

        for entry in subdirs:
            if entry.name.startswith(".") or entry.name in _EXCLUDED_SUBDIRS:
                continue
            if entry.is_dir(follow_symlinks=False):
                _scan_dir_pdfs(Path(entry.path), f"{entry.name}/", active, candidates)
        return candidates

    def _check_preconditions(
        self,
        pdf_dir: Path,
        seq_before_lock: int,
        *,
        force: bool,
    ) -> OffloadResult | None:
        """Return an early result if offload is unnecessary or in cooldown."""
        free_now = self.free_bytes(pdf_dir)
        min_free = int(settings.PDF_MIN_FREE_GB * _GIB)
        if not force and free_now >= min_free:
            return OffloadResult(status="sufficient")
        if force and self._completed_seq != seq_before_lock and free_now >= _EMERGENCY_RETRY_FREE_BYTES:
            return OffloadResult(status="already_freed")

        cooldown = settings.PDF_OFFLOAD_FAILURE_COOLDOWN_SECONDS
        if self._last_failure_monotonic is not None:
            if (time.monotonic() - self._last_failure_monotonic) < cooldown:
                return OffloadResult(
                    status="cooldown",
                    error=self._last_failure_error or "Recent offload failed; in cooldown",
                )
        return None

    def _run_offload_batch(self, pdf_dir: Path, batch: list[PdfCandidate]) -> OffloadResult:
        """Upload one archive batch, verify MD5 + manifest, then unlink local files."""
        rclone_bin = settings.RCLONE_BIN
        remote_dir = settings.PDF_OFFLOAD_REMOTE.rstrip("/")
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        archive_stem = f"auto_offload_{stamp}_{uuid.uuid4().hex[:6]}"
        remote_tar = f"{remote_dir}/{archive_stem}.tar"
        remote_manifest = f"{remote_dir}/{archive_stem}.manifest.tsv"

        mkdir_proc = subprocess.run(
            [rclone_bin, "mkdir", remote_dir],
            capture_output=True,
            text=True,
            timeout=_RCLONE_METADATA_TIMEOUT_SECONDS,
        )
        if mkdir_proc.returncode != 0:
            raise RuntimeError(f"rclone mkdir failed: {mkdir_proc.stderr.strip()}")

        files_tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="pdf_offload_", suffix=".files", delete=False
            ) as tmp:
                tmp.write("\n".join(c.relpath for c in batch) + "\n")
                files_tmp_path = Path(tmp.name)

            tar_bytes, local_md5 = _stream_tar_to_rclone(
                pdf_dir, files_tmp_path, remote_tar, rclone_bin, settings.PDF_OFFLOAD_DRIVE_CHUNK_SIZE
            )
            _verify_remote_archive(remote_tar, tar_bytes, local_md5, rclone_bin)
            _upload_manifest(remote_manifest, _build_manifest_tsv(batch), rclone_bin)
        finally:
            if files_tmp_path is not None:
                files_tmp_path.unlink(missing_ok=True)

        removed, freed = _delete_verified_files(batch)
        if removed == 0 or freed <= 0:
            raise RuntimeError("Archive verified on Drive, but 0 local bytes were reclaimed")

        return OffloadResult(
            status="offloaded",
            files_archived=len(batch),
            files_removed=removed,
            freed_bytes=freed,
            tar_bytes=tar_bytes,
            remote_tar=remote_tar,
            md5=local_md5,
        )

    def _execute_locked_offload(
        self,
        target_dir: Path,
        seq_before: int,
        *,
        force: bool,
    ) -> OffloadResult:
        """Run space checks and offload while holding ``self._lock``."""
        try:
            early = self._check_preconditions(target_dir, seq_before, force=force)
        except OSError as exc:
            return OffloadResult(status="failed", error=f"Cannot inspect {target_dir}: {exc}")
        if early is not None:
            return early

        now_ts = time.time()
        cutoff_ts = now_ts - (settings.PDF_OFFLOAD_MIN_AGE_DAYS * 86400)
        max_batch_bytes = max(1, int(settings.PDF_OFFLOAD_BATCH_GB * _GIB))
        batch = _select_oldest_batch(
            self._scan_candidates(target_dir), max_batch_bytes, cutoff_ts, now_ts, force=force
        )
        if not batch:
            return OffloadResult(status="no_candidates", error="No eligible local PDFs available to offload")

        try:
            logger.info(
                "Offloading %d oldest PDFs (%.2f GiB) from %s to %s",
                len(batch), sum(c.size_bytes for c in batch) / _GIB, target_dir, settings.PDF_OFFLOAD_REMOTE,
            )
            result = self._run_offload_batch(target_dir, batch)
            self._completed_seq += 1
            self._last_failure_monotonic = None
            self._last_failure_error = None
            logger.info(
                "Offload verified & pruned: %d/%d PDFs removed, %.2f GiB freed (%s, md5=%s)",
                result.files_removed, result.files_archived, result.freed_bytes / _GIB, result.remote_tar, result.md5,
            )
            return result
        except Exception as exc:
            self._last_failure_monotonic = time.monotonic()
            self._last_failure_error = str(exc)
            logger.error("Google Drive PDF offload failed: %s", exc)
            return OffloadResult(status="failed", error=str(exc))

    def ensure_space(
        self,
        pdf_dir: str | Path | None = None,
        *,
        force: bool = False,
    ) -> OffloadResult:
        """Offload oldest PDFs to Google Drive and prune them if space is low.

        Serialized across threads: concurrent callers waiting on the lock will
        re-check free space and return ``already_freed`` without duplicating work.
        """
        if not settings.PDF_OFFLOAD_ENABLED:
            return OffloadResult(status="disabled")
        target_dir = Path(pdf_dir or settings.PDF_SAVE_DIR)
        seq_before = self._completed_seq
        with self._lock:
            return self._execute_locked_offload(target_dir, seq_before, force=force)


pdf_offload_service = PdfOffloadService()
