import difflib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from config import BASE_DIR, log

BLOCKED_NAMES = {
    "self_update.py",
    "restart_agent.sh",
    "token.json",
    ".env",
    ".gitignore",
}
ALLOWED_DIRS = {BASE_DIR.resolve(), (BASE_DIR / "tools").resolve()}


def _run(cmd: list[str], cwd: Path, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _resolve_safe_py_path(rel_path: str) -> Path:
    raw = (rel_path or "").strip().lstrip("/")
    if not raw or ".." in Path(raw).parts:
        raise ValueError(f"Blocked path: {rel_path!r}")
    candidate = (BASE_DIR / raw).resolve()
    if candidate.parent not in ALLOWED_DIRS:
        raise ValueError(f"Only *.py files inside agent/ or agent/tools/ are allowed: {raw}")
    if candidate.suffix != ".py":
        raise ValueError(f"Only Python (.py) files may be inspected or updated: {raw}")
    if candidate.name in BLOCKED_NAMES or candidate.name.startswith(("token", ".")):
        raise ValueError(f"Protected file cannot be accessed by self-update: {candidate.name}")
    return candidate


def list_source_files() -> list[str]:
    files: list[str] = []
    for folder in (BASE_DIR, BASE_DIR / "tools"):
        if not folder.exists():
            continue
        for p in sorted(folder.glob("*.py")):
            if p.name in BLOCKED_NAMES or p.name.startswith(("token", ".")):
                continue
            files.append(str(p.relative_to(BASE_DIR)))
    return files


def read_source_file(rel_path: str, max_chars: int = 12000) -> str:
    path = _resolve_safe_py_path(rel_path)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {rel_path}")
    text = path.read_text(encoding="utf-8")
    if len(text) > max_chars:
        return text[:max_chars] + f"\n... [truncated, total {len(text)} chars]"
    return text


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "update").lower()).strip("-")
    return slug[:32] or "update"


def _github_compare_url(branch: str) -> str:
    res = _run(["git", "remote", "get-url", "remote"], BASE_DIR)
    url = res.stdout.strip()
    m = re.search(r"github\.com[:/](.+?)(?:\.git)?$", url)
    if not m:
        return ""
    repo = m.group(1)
    return f"https://github.com/{repo}/compare/main...{branch}?expand=1"


def _verify_in_temp(target_rel: str, new_content: str) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="agent_verify_") as tmp:
        tmp_path = Path(tmp)
        for rel in list_source_files():
            src = BASE_DIR / rel
            dst = tmp_path / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        edited = tmp_path / target_rel
        edited.parent.mkdir(parents=True, exist_ok=True)
        edited.write_text(new_content, encoding="utf-8")

        comp = _run([sys.executable, "-m", "py_compile", str(edited)], tmp_path, timeout=30)
        if comp.returncode != 0:
            return False, f"py_compile failed:\n{(comp.stderr or comp.stdout)[:800]}"

        test_file = tmp_path / "test_memory_and_reminders.py"
        if test_file.exists():
            tst = _run(
                [sys.executable, "-m", "unittest", "test_memory_and_reminders.py", "-q"],
                tmp_path,
                timeout=45,
            )
            if tst.returncode != 0:
                return False, f"unittest failed:\n{(tst.stderr or tst.stdout)[:800]}"
    return True, "py_compile + unittest OK"


def propose_branch_update(
    rel_path: str,
    target: str,
    replacement: str,
    summary: str,
) -> dict:
    """Validate a surgical edit in a temp dir, then commit & push to a self-update/* branch."""
    path = _resolve_safe_py_path(rel_path)
    if not path.exists():
        return {"ok": False, "error": f"File not found: {rel_path}"}
    if not target:
        return {"ok": False, "error": "target snippet cannot be empty."}

    original = path.read_text(encoding="utf-8")
    count = original.count(target)
    if count == 0:
        return {"ok": False, "error": "target snippet not found in file."}
    if count > 1:
        return {
            "ok": False,
            "error": f"target snippet matched {count} times; provide more surrounding context.",
        }

    new_content = original.replace(target, replacement, 1)
    if new_content == original:
        return {"ok": False, "error": "replacement made no change."}

    rel_norm = str(path.relative_to(BASE_DIR))
    ok, verify_msg = _verify_in_temp(rel_norm, new_content)
    if not ok:
        return {"ok": False, "error": verify_msg}

    diff_lines = list(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            new_content.splitlines(keepends=True),
            fromfile=f"a/{rel_norm}",
            tofile=f"b/{rel_norm}",
            n=2,
        )
    )
    diff_preview = "".join(diff_lines)[:1500]

    branch = f"self-update/{time.strftime('%Y%m%d-%H%M%S')}-{_slugify(summary)}"
    worktree_dir = Path(tempfile.mkdtemp(prefix="agent_wt_"))
    shutil.rmtree(worktree_dir, ignore_errors=True)
    try:
        wt_add = _run(
            ["git", "worktree", "add", "-b", branch, str(worktree_dir), "HEAD"],
            BASE_DIR,
            timeout=30,
        )
        if wt_add.returncode != 0:
            return {"ok": False, "error": f"git worktree failed: {wt_add.stderr.strip()}"}

        wt_file = worktree_dir / rel_norm
        wt_file.parent.mkdir(parents=True, exist_ok=True)
        wt_file.write_text(new_content, encoding="utf-8")

        _run(["git", "add", rel_norm], worktree_dir)
        msg = f"self-update: {(summary or rel_norm).strip()[:72]}"
        commit = _run(["git", "commit", "-m", msg], worktree_dir)
        if commit.returncode != 0:
            return {"ok": False, "error": f"git commit failed: {commit.stderr.strip()}"}

        rev = _run(["git", "rev-parse", "--short", "HEAD"], worktree_dir).stdout.strip()
        push = _run(["git", "push", "-u", "remote", branch], worktree_dir, timeout=60)
        if push.returncode != 0:
            return {
                "ok": False,
                "error": f"Branch created locally ({branch}) but push failed: {push.stderr.strip()[:400]}",
            }

        compare_url = _github_compare_url(branch)
        log.info("self-update branch pushed branch=%s commit=%s file=%s", branch, rev, rel_norm)
        return {
            "ok": True,
            "branch": branch,
            "commit": rev,
            "verify": verify_msg,
            "diff_preview": diff_preview,
            "compare_url": compare_url,
        }
    finally:
        _run(["git", "worktree", "remove", "--force", str(worktree_dir)], BASE_DIR, timeout=30)
        shutil.rmtree(worktree_dir, ignore_errors=True)


def pull_and_verify_main() -> dict:
    """Pull fast-forward updates from remote/main, verify, and trigger safe restart."""
    status = _run(["git", "status", "--porcelain"], BASE_DIR)
    if status.stdout.strip():
        return {"ok": False, "error": "Working tree is not clean; aborting pull."}

    prev_head = _run(["git", "rev-parse", "--short", "HEAD"], BASE_DIR).stdout.strip()
    fetch = _run(["git", "fetch", "remote", "main"], BASE_DIR, timeout=45)
    if fetch.returncode != 0:
        return {"ok": False, "error": f"git fetch failed: {fetch.stderr.strip()[:300]}"}

    remote_head = _run(["git", "rev-parse", "--short", "remote/main"], BASE_DIR).stdout.strip()
    if prev_head == remote_head:
        return {"ok": True, "updated": False, "message": f"Already up to date at {prev_head}."}

    pull = _run(["git", "pull", "--ff-only", "remote", "main"], BASE_DIR, timeout=45)
    if pull.returncode != 0:
        return {"ok": False, "error": f"git pull failed: {pull.stderr.strip()[:300]}"}

    py_files = [str(BASE_DIR / rel) for rel in list_source_files()]
    comp = _run([sys.executable, "-m", "py_compile", *py_files], BASE_DIR, timeout=30)
    if comp.returncode != 0:
        _run(["git", "reset", "--hard", prev_head], BASE_DIR)
        return {
            "ok": False,
            "error": f"py_compile failed after pull; rolled back to {prev_head}.\n{comp.stderr[:400]}",
        }

    test_file = BASE_DIR / "test_memory_and_reminders.py"
    if test_file.exists():
        tst = _run(
            [sys.executable, "-m", "unittest", "test_memory_and_reminders.py", "-q"],
            BASE_DIR,
            timeout=45,
        )
        if tst.returncode != 0:
            _run(["git", "reset", "--hard", prev_head], BASE_DIR)
            return {
                "ok": False,
                "error": f"unittest failed after pull; rolled back to {prev_head}.\n{(tst.stderr or tst.stdout)[:400]}",
            }

    restart_script = BASE_DIR / "restart_agent.sh"
    if restart_script.exists():
        subprocess.Popen(
            ["/data/data/com.termux/files/usr/bin/sh", str(restart_script), prev_head],
            cwd=str(BASE_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    new_head = _run(["git", "rev-parse", "--short", "HEAD"], BASE_DIR).stdout.strip()
    log.info("self-update pulled prev=%s new=%s restarting", prev_head, new_head)
    return {
        "ok": True,
        "updated": True,
        "prev_head": prev_head,
        "new_head": new_head,
        "message": f"Updated {prev_head} -> {new_head} (tests OK). Restarting safely with auto-rollback.",
    }
