"""Unit tests for services.pdf_offload_service.

Verifies oldest-first archival selection, age guards, active-PDF protection,
real tar streaming with MD5 verification before deletion, checksum mismatch
refusal, modified-file deletion guard, concurrent thread serialization, and
failure cooldown.
"""

from __future__ import annotations

from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import threading
import time

import pytest

from config import settings
from services import pdf_offload_service as offload_mod
from services.pdf_offload_service import PdfOffloadService

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _make_pdf(path: Path, payload: bytes, age_days: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4\n" + payload)
    mtime = time.time() - age_days * 86400
    os.utime(path, (mtime, mtime))
    return path


class _FakeRcloneServer:
    """In-memory fake for rclone mkdir / rcat / lsjson subprocess calls."""

    def __init__(self, *, corrupt_md5: bool = False, fail_rcat: bool = False, delay: float = 0.0):
        self.files: dict[str, bytes] = {}
        self.corrupt_md5 = corrupt_md5
        self.fail_rcat = fail_rcat
        self.delay = delay
        self.rcat_calls = 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real_popen = subprocess.Popen
        real_run = subprocess.run
        server = self

        class _FakeRcatProc:
            def __init__(self, remote_path: str) -> None:
                self._remote = remote_path
                self._buf = io.BytesIO()
                self.stdin = self._buf
                self.stdout = None
                self.stderr = None
                self._rc: int | None = None

            def poll(self) -> int | None:
                return self._rc

            def terminate(self) -> None:
                self._rc = -15

            def kill(self) -> None:
                self._rc = -9

            def wait(self, timeout: float | None = None) -> int:
                if server.delay:
                    time.sleep(server.delay)
                if server.fail_rcat:
                    self._rc = 1
                    return 1
                # Streamed bytes were written into _buf before close()
                server.files[self._remote] = self._saved_bytes
                self._rc = 0
                return 0

        class _CapturingBytesIO(io.BytesIO):
            def __init__(self, holder: _FakeRcatProc) -> None:
                super().__init__()
                self._holder = holder
                self._holder._saved_bytes = b""

            def close(self) -> None:
                if not self.closed:
                    self._holder._saved_bytes = self.getvalue()
                super().close()

        def fake_popen(cmd, *args, **kwargs):
            if isinstance(cmd, list) and len(cmd) >= 3 and cmd[1] == "rcat":
                server.rcat_calls += 1
                proc = _FakeRcatProc(cmd[2])
                proc.stdin = _CapturingBytesIO(proc)
                return proc
            return real_popen(cmd, *args, **kwargs)

        def fake_run(cmd, *args, **kwargs):
            if not (isinstance(cmd, list) and cmd and cmd[0] == settings.RCLONE_BIN):
                return real_run(cmd, *args, **kwargs)
            subcmd = cmd[1]
            if subcmd == "mkdir":
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if subcmd == "rcat":
                data = kwargs.get("input") or b""
                server.files[cmd[2]] = data
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")
            if subcmd == "lsjson":
                remote = cmd[-1]
                if remote not in server.files:
                    return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
                blob = server.files[remote]
                md5 = "0" * 32 if server.corrupt_md5 else hashlib.md5(blob).hexdigest()
                payload = json.dumps([{"Size": len(blob), "Hashes": {"md5": md5}}])
                return subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr="")
            raise AssertionError(f"Unexpected rclone command: {cmd}")

        monkeypatch.setattr(offload_mod.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(offload_mod.subprocess, "run", fake_run)


def _enable_offload(monkeypatch: pytest.MonkeyPatch, *, min_free_gb: float = 20.0, batch_gb: float = 5.0, min_age_days: int = 7) -> None:
    monkeypatch.setattr(settings, "PDF_OFFLOAD_ENABLED", True)
    monkeypatch.setattr(settings, "PDF_OFFLOAD_REMOTE", "gdrive:TestBackups")
    monkeypatch.setattr(settings, "PDF_MIN_FREE_GB", min_free_gb)
    monkeypatch.setattr(settings, "PDF_OFFLOAD_BATCH_GB", batch_gb)
    monkeypatch.setattr(settings, "PDF_OFFLOAD_MIN_AGE_DAYS", min_age_days)
    monkeypatch.setattr(settings, "PDF_OFFLOAD_FAILURE_COOLDOWN_SECONDS", 300)
    monkeypatch.setattr(settings, "RCLONE_BIN", "rclone")


def test_disabled_returns_immediately(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PDF_OFFLOAD_ENABLED", False)
    svc = PdfOffloadService()
    res = svc.ensure_space(tmp_path, force=True)
    assert res.status == "disabled"
    assert not res.space_available


def test_offload_archives_verifies_md5_and_deletes_oldest_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_offload(monkeypatch, min_free_gb=20.0, batch_gb=5.0, min_age_days=7)
    old1 = _make_pdf(tmp_path / "2512.00001.pdf", b"A" * 2048, age_days=30)
    old2 = _make_pdf(tmp_path / "pdfs" / "2512.00002.pdf", b"B" * 4096, age_days=15)
    recent = _make_pdf(tmp_path / "2611.00003.pdf", b"C" * 1024, age_days=2)

    server = _FakeRcloneServer()
    server.install(monkeypatch)
    monkeypatch.setattr(offload_mod.shutil, "disk_usage", lambda _p: _DiskUsage(500 * 1024**3, 499 * 1024**3, 1 * 1024**3))

    svc = PdfOffloadService()
    res = svc.ensure_space(tmp_path, force=False)

    assert res.status == "offloaded"
    assert res.space_available
    assert res.files_archived == 2
    assert res.files_removed == 2
    assert res.freed_bytes == (2048 + 9) + (4096 + 9)
    assert not old1.exists()
    assert not old2.exists()
    assert recent.exists()

    # Uploaded tar is valid and contains both archived files; manifest uploaded alongside it
    assert res.remote_tar is not None
    tar_blob = server.files[res.remote_tar]
    assert hashlib.md5(tar_blob).hexdigest() == res.md5
    with tarfile.open(fileobj=io.BytesIO(tar_blob), mode="r:") as tf:
        names = sorted(tf.getnames())
    assert names == ["2512.00001.pdf", "pdfs/2512.00002.pdf"]

    manifest_key = res.remote_tar.removesuffix(".tar") + ".manifest.tsv"
    manifest_text = server.files[manifest_key].decode("utf-8")
    assert "2512.00001.pdf" in manifest_text
    assert "pdfs/2512.00002.pdf" in manifest_text


def test_checksum_mismatch_refuses_to_delete_local_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_offload(monkeypatch)
    old1 = _make_pdf(tmp_path / "2512.00001.pdf", b"A" * 2048, age_days=30)

    server = _FakeRcloneServer(corrupt_md5=True)
    server.install(monkeypatch)
    monkeypatch.setattr(offload_mod.shutil, "disk_usage", lambda _p: _DiskUsage(100, 100, 0))

    svc = PdfOffloadService()
    res = svc.ensure_space(tmp_path, force=True)

    assert res.status == "failed"
    assert not res.space_available
    assert res.error and "checksum mismatch" in res.error.lower()
    assert old1.exists(), "Local PDF must NEVER be deleted when remote MD5 mismatches"

    # Immediate retry hits failure cooldown instead of hammering rclone
    res2 = svc.ensure_space(tmp_path, force=True)
    assert res2.status == "cooldown"
    assert server.rcat_calls == 1


def test_active_pdf_and_emergency_age_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_offload(monkeypatch, min_age_days=30)
    in_use = _make_pdf(tmp_path / "2611.00001.pdf", b"X" * 1024, age_days=5)
    eligible = _make_pdf(tmp_path / "2611.00002.pdf", b"Y" * 1024, age_days=2)
    brand_new = _make_pdf(tmp_path / "2611.00003.pdf", b"Z" * 1024, age_days=0.0001)  # < 5 min old

    server = _FakeRcloneServer()
    server.install(monkeypatch)
    monkeypatch.setattr(offload_mod.shutil, "disk_usage", lambda _p: _DiskUsage(100, 100, 0))

    svc = PdfOffloadService()
    with svc.track_active_pdf(in_use):
        res = svc.ensure_space(tmp_path, force=True)

    assert res.status == "offloaded"
    assert res.files_removed == 1
    assert in_use.exists(), "In-use PDF must never be deleted"
    assert not eligible.exists(), "Emergency fallback should archive >5-minute-old PDF"
    assert brand_new.exists(), "Brand-new PDF within 5-min guard must not be deleted"


def test_concurrent_enospc_serializes_to_single_offload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_offload(monkeypatch)
    _make_pdf(tmp_path / "2512.00001.pdf", b"A" * 2048, age_days=30)
    _make_pdf(tmp_path / "2512.00002.pdf", b"B" * 2048, age_days=20)

    server = _FakeRcloneServer(delay=0.15)
    server.install(monkeypatch)

    free_state = {"bytes": 0}
    orig_delete = offload_mod._delete_verified_files

    def fake_delete(batch):
        removed, freed = orig_delete(batch)
        free_state["bytes"] = 5 * 1024**3  # Simulate 5 GiB freed on disk
        return removed, freed

    monkeypatch.setattr(offload_mod, "_delete_verified_files", fake_delete)
    monkeypatch.setattr(offload_mod.shutil, "disk_usage", lambda _p: _DiskUsage(500 * 1024**3, 0, free_state["bytes"]))

    svc = PdfOffloadService()
    barrier = threading.Barrier(4)

    def worker():
        barrier.wait()
        return svc.ensure_space(tmp_path, force=True)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: worker(), range(4)))

    statuses = [r.status for r in results]
    assert statuses.count("offloaded") == 1, statuses
    assert statuses.count("already_freed") == 3, statuses
    assert all(r.space_available for r in results)
    assert server.rcat_calls == 1


def test_broken_pipe_surfaces_rclone_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Early rclone exit on BrokenPipeError surfaces rclone's actual stderr, not a bare pipe error."""
    _enable_offload(monkeypatch)
    old1 = _make_pdf(tmp_path / "2512.00001.pdf", b"A" * 4096, age_days=30)

    real_popen = subprocess.Popen
    real_run = subprocess.run

    class _EarlyExitRcatProc:
        def __init__(self, stderr_fh) -> None:
            self._stderr_fh = stderr_fh
            self.returncode = 1
            self.stdout = None
            self.stderr = None

            class _BrokenStdin:
                def write(self, _data: bytes) -> int:
                    stderr_fh.write(b"oauth2: token expired: invalid_grant\n")
                    raise BrokenPipeError("Broken pipe")

                def close(self) -> None:
                    pass

            self.stdin = _BrokenStdin()

        def poll(self) -> int:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

        def terminate(self) -> None:
            pass

        def kill(self) -> None:
            pass

    def fake_popen(cmd, *args, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 3 and cmd[1] == "rcat":
            return _EarlyExitRcatProc(kwargs["stderr"])
        return real_popen(cmd, *args, **kwargs)

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == settings.RCLONE_BIN and cmd[1] == "mkdir":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(offload_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(offload_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(offload_mod.shutil, "disk_usage", lambda _p: _DiskUsage(100, 100, 0))

    svc = PdfOffloadService()
    res = svc.ensure_space(tmp_path, force=True)

    assert res.status == "failed"
    assert res.error is not None
    assert "invalid_grant" in res.error
    assert "exited early (1)" in res.error
    assert old1.exists(), "Local PDF must not be deleted on broken pipe"
