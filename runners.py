"""Subprocess runners for Claude CLI and Codex CLI."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from routing import Candidate, is_rate_limit_error

CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "/opt/homebrew/bin/claude")
CODEX_BIN = os.environ.get("CODEX_BIN", "/opt/homebrew/bin/codex")
MAX_SUMMARY_CHARS = 12000
MAX_DIFF_CHARS = 32000


@dataclass
class RunResult:
    ok: bool
    rate_limited: bool
    summary: str
    error: str
    session_id: str | None
    duration_sec: float
    raw_output_path: str | None = None


def is_git_repo(workdir: Path) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(workdir), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def collect_git_diff(workdir: Path, diff_base: str | None = None) -> str:
    """Collect git diff for verify/review slots so the orchestrator doesn't copy it."""
    if not is_git_repo(workdir):
        return ""
    if diff_base == "--staged":
        cmd = ["git", "-C", str(workdir), "diff", "--staged"]
    elif diff_base:
        cmd = ["git", "-C", str(workdir), "diff", diff_base]
    else:
        cmd = ["git", "-C", str(workdir), "diff", "HEAD"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    diff_text = proc.stdout
    if not diff_text.strip():
        # Fall back to unstaged + untracked status summary
        status = subprocess.run(
            ["git", "-C", str(workdir), "status", "--short"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return f"(no diff against {diff_base or 'HEAD'}; git status:\n{status.stdout.strip()})"
    if len(diff_text) > MAX_DIFF_CHARS:
        diff_text = (
            diff_text[:MAX_DIFF_CHARS]
            + f"\n\n... [diff truncated at {MAX_DIFF_CHARS} chars; total {len(diff_text)} chars]"
        )
    return diff_text


def collect_changed_files_stat(workdir: Path) -> str:
    if not is_git_repo(workdir):
        return ""
    status = subprocess.run(
        ["git", "-C", str(workdir), "status", "--short"],
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()
    stat = subprocess.run(
        ["git", "-C", str(workdir), "diff", "--stat"],
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()
    parts = [p for p in (status, stat) if p]
    return "\n---\n".join(parts)


def _trim_summary(text: str) -> tuple[str, str | None]:
    if len(text) <= MAX_SUMMARY_CHARS:
        return text, None
    fd, path = tempfile.mkstemp(prefix="multi_exec_full_", suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    trimmed = (
        text[:MAX_SUMMARY_CHARS]
        + f"\n\n... [truncated; full output saved to {path}]"
    )
    return trimmed, path


def run_claude(
    candidate: Candidate,
    prompt: str,
    workdir: Path,
    session_id: str | None = None,
    timeout_seconds: int = 600,
) -> RunResult:
    cmd = [
        CLAUDE_BIN,
        "-p",
        "--model",
        candidate.model,
        "--effort",
        candidate.effort,
        "--output-format",
        "json",
    ]
    if candidate.readonly:
        cmd.extend(["--permission-mode", "plan", "--no-session-persistence"])
    else:
        cmd.extend(["--permission-mode", "acceptEdits"])
    if session_id:
        cmd.extend(["--resume", session_id])

    start = time.time()
    try:
        proc = subprocess.run(
            cmd,
            input=prompt,
            cwd=str(workdir),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return RunResult(
            ok=False,
            rate_limited=False,
            summary="",
            error=f"Claude CLI timed out after {timeout_seconds}s",
            session_id=session_id,
            duration_sec=round(time.time() - start, 2),
        )

    duration = round(time.time() - start, 2)
    combined = f"{proc.stdout}\n{proc.stderr}".strip()
    parsed_session = session_id
    result_text = proc.stdout.strip()

    # Parse Claude JSON output format if valid
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout)
            if isinstance(payload, dict):
                parsed_session = payload.get("session_id") or parsed_session
                if payload.get("result") is not None:
                    result_text = str(payload["result"])
                if payload.get("is_error"):
                    err_text = result_text or proc.stderr.strip() or combined
                    return RunResult(
                        ok=False,
                        rate_limited=is_rate_limit_error(err_text),
                        summary="",
                        error=err_text[:2000],
                        session_id=parsed_session,
                        duration_sec=duration,
                    )
        except json.JSONDecodeError:
            pass

    if proc.returncode != 0:
        err_text = proc.stderr.strip() or result_text or f"exit code {proc.returncode}"
        return RunResult(
            ok=False,
            rate_limited=is_rate_limit_error(combined),
            summary="",
            error=err_text[:2000],
            session_id=parsed_session,
            duration_sec=duration,
        )

    summary, raw_path = _trim_summary(result_text)
    return RunResult(
        ok=True,
        rate_limited=False,
        summary=summary,
        error="",
        session_id=parsed_session,
        duration_sec=duration,
        raw_output_path=raw_path,
    )


CODEX_SESSION_RE = re.compile(r"session\s+id:\s*([0-9a-fA-F-]+)", re.IGNORECASE)


def run_codex(
    candidate: Candidate,
    prompt: str,
    workdir: Path,
    session_id: str | None = None,
    timeout_seconds: int = 600,
) -> RunResult:
    fd, out_file = tempfile.mkstemp(prefix="codex_exec_", suffix=".md")
    os.close(fd)
    out_path = Path(out_file)

    try:
        if session_id and not candidate.readonly:
            cmd = [
                CODEX_BIN,
                "-a",
                "never",
                "-m",
                candidate.model,
                "-c",
                f"model_reasoning_effort={candidate.effort}",
                "exec",
                "resume",
                session_id,
                "-",
            ]
        else:
            cmd = [
                CODEX_BIN,
                "-a",
                "never",
                "exec",
                "-m",
                candidate.model,
                "-c",
                f"model_reasoning_effort={candidate.effort}",
                "-s",
                "read-only" if candidate.readonly else "workspace-write",
                "-C",
                str(workdir),
                "-o",
                str(out_path),
            ]
            if candidate.readonly:
                cmd.append("--ephemeral")
            if not is_git_repo(workdir):
                cmd.append("--skip-git-repo-check")
            cmd.append("-")

        start = time.time()
        try:
            proc = subprocess.run(
                cmd,
                input=prompt,
                cwd=str(workdir),
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            return RunResult(
                ok=False,
                rate_limited=False,
                summary="",
                error=f"Codex CLI timed out after {timeout_seconds}s",
                session_id=session_id,
                duration_sec=round(time.time() - start, 2),
            )

        duration = round(time.time() - start, 2)
        combined = f"{proc.stdout}\n{proc.stderr}".strip()
        m_sess = CODEX_SESSION_RE.search(combined)
        parsed_session = m_sess.group(1) if m_sess else session_id

        last_msg = ""
        if out_path.exists():
            last_msg = out_path.read_text(encoding="utf-8", errors="replace").strip()

        if proc.returncode != 0:
            err_text = proc.stderr.strip() or last_msg or proc.stdout.strip() or f"exit code {proc.returncode}"
            return RunResult(
                ok=False,
                rate_limited=is_rate_limit_error(combined),
                summary="",
                error=err_text[:2000],
                session_id=parsed_session,
                duration_sec=duration,
            )

        final_text = last_msg or proc.stdout.strip()
        summary, raw_path = _trim_summary(final_text)
        return RunResult(
            ok=True,
            rate_limited=False,
            summary=summary,
            error="",
            session_id=parsed_session,
            duration_sec=duration,
            raw_output_path=raw_path,
        )
    finally:
        out_path.unlink(missing_ok=True)


def execute_candidate(
    candidate: Candidate,
    prompt: str,
    workdir: Path,
    session_id: str | None = None,
    timeout_seconds: int = 600,
) -> RunResult:
    if candidate.provider == "claude":
        return run_claude(candidate, prompt, workdir, session_id=session_id, timeout_seconds=timeout_seconds)
    return run_codex(candidate, prompt, workdir, session_id=session_id, timeout_seconds=timeout_seconds)
