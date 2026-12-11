"""jadx CLI wrapper.

Static-only: jadx reads the archive, writes Java source into a workspace directory.
The target archive is never executed. jadx is invoked without any flag that would
reach the network or run plugins — only decompile-to-directory.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

JADX_BIN_ENV = "ARTEX_JADX_BIN"
DEFAULT_TIMEOUT_SEC = 900  # jadx on a 40MB jar can take several minutes


@dataclass(frozen=True)
class DecompileResult:
    out_dir: Path
    partial: bool
    stderr_tail: str


def jadx_binary() -> str:
    return os.environ.get(JADX_BIN_ENV, "jadx")


def check_jadx_available() -> tuple[bool, str]:
    """Return (ok, message). Used by --self-check and startup."""
    binary = jadx_binary()
    try:
        proc = subprocess.run(
            [binary, "--version"], capture_output=True, text=True, timeout=30
        )
    except FileNotFoundError:
        return False, f"jadx binary not found on PATH (ARTEX_JADX_BIN={os.environ.get(JADX_BIN_ENV, '<unset>')})"
    except subprocess.TimeoutExpired:
        return False, "jadx --version timed out"
    if proc.returncode != 0:
        return False, f"jadx --version failed: {proc.stderr[:200]}"
    return True, proc.stdout.strip() or "jadx responded"


def decompile_jar(jar_path: Path, out_dir: Path, *, timeout_sec: int = DEFAULT_TIMEOUT_SEC) -> DecompileResult:
    """Run jadx on `jar_path` into `out_dir` (which must not exist or must be a
    previous output the caller is overwriting).

    Returns DecompileResult with `partial=True` when jadx reports soft failures
    (exit code 1) — the output is still usable. Any other non-zero exit code
    raises RuntimeError.
    """
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        jadx_binary(),
        "-q",                 # quiet
        "--no-res",           # skip resources; we deal with source only in phase 1
        "--no-debug-info",    # smaller, faster output
        "--escape-unicode",   # avoid decoder problems in downstream parsers
        "-d", str(out_dir),
        str(jar_path),
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_sec,
            # No shell, explicit argv — defence against any surprising argument content.
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise RuntimeError(f"jadx timed out after {timeout_sec}s") from exc

    # jadx returns 0 on clean, 1 on "some classes failed but output exists",
    # anything else is hard failure.
    if proc.returncode in (0, 1):
        return DecompileResult(
            out_dir=out_dir,
            partial=proc.returncode == 1,
            stderr_tail=proc.stderr[-800:] if proc.stderr else "",
        )
    shutil.rmtree(out_dir, ignore_errors=True)
    raise RuntimeError(f"jadx failed (exit {proc.returncode}): {proc.stderr[-500:]}")
