"""Async wrappers around the terraform CLI, streaming output lines to the
run's event bus. Falls back to a heuristic check when terraform is missing."""
import asyncio
import json
import os
import re
import shutil
import signal
from pathlib import Path
from typing import Callable, Optional, Tuple

from .config import TF_PLUGIN_CACHE_DIR

PLAN_RE = re.compile(r"Plan:\s+(\d+) to add, (\d+) to change, (\d+) to destroy")
NO_CHANGES_RE = re.compile(r"No changes\.")

# terraform's plugin cache dir is not safe for concurrent `init` processes,
# so init is serialized across runs. Created lazily to bind to the app loop.
_INIT_LOCK: Optional[asyncio.Lock] = None


def _init_lock() -> asyncio.Lock:
    global _INIT_LOCK
    if _INIT_LOCK is None:
        _INIT_LOCK = asyncio.Lock()
    return _INIT_LOCK


def terraform_available() -> bool:
    return shutil.which("terraform") is not None


def heuristic_validate(code: str) -> Tuple[bool, str]:
    if "provider" in code and "resource" in code:
        return True, "heuristic check passed (provider + resource blocks present)"
    return False, "heuristic check failed: missing provider or resource blocks"


def _tf_env() -> dict:
    TF_PLUGIN_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update({
        "TF_IN_AUTOMATION": "1",
        "TF_INPUT": "0",
        "TF_PLUGIN_CACHE_DIR": str(TF_PLUGIN_CACHE_DIR),
        "GIT_TERMINAL_PROMPT": "0",
    })
    return env


def _kill_tree(proc) -> None:
    # terraform spawns provider plugin children; kill the whole process group.
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


def _interrupt_tree(proc) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGINT)
    except (ProcessLookupError, PermissionError, OSError):
        pass


async def _run(args, cwd: Path, emit: Callable[..., None], log_cls: str = "dim",
               timeout: int = 900) -> Tuple[int, str]:
    """Run a command with a total wall-clock timeout, streaming each output
    line as a log event. Always reaps the process (and its group) on exit."""
    emit("log", line="$ " + " ".join(args), cls="dim")
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=str(cwd), env=_tf_env(),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True, limit=1024 * 1024,
    )
    lines = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    try:
        assert proc.stdout is not None
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
            if not raw:
                break
            line = raw.decode(errors="replace").rstrip()
            if line:
                lines.append(line)
                emit("log", line=line, cls=log_cls)
        rc = await asyncio.wait_for(proc.wait(), timeout=30)
        return rc, "\n".join(lines)
    except asyncio.TimeoutError:
        emit("log", line=f"command timed out after {timeout}s — interrupting it…", cls="err")
        if proc.returncode is None:
            # SIGINT first so terraform can persist in-flight resources to
            # state before the finally block hard-kills anything left.
            _interrupt_tree(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=45)
            except asyncio.TimeoutError:
                pass
        return 124, "\n".join(lines) + "\n[timed out]"
    except Exception as e:
        emit("log", line=f"command failed: {e}", cls="err")
        return 1, "\n".join(lines) + f"\n[error: {e}]"
    finally:
        if proc.returncode is None:
            _kill_tree(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=10)
            except asyncio.TimeoutError:
                pass


async def init(workdir: Path, emit) -> Tuple[bool, str]:
    async with _init_lock():
        rc, out = await _run(["terraform", "init", "-no-color"], workdir, emit)
    return rc == 0, out


async def validate(workdir: Path, emit) -> Tuple[bool, str]:
    rc, out = await _run(["terraform", "validate", "-no-color"], workdir, emit)
    return rc == 0, out


async def plan(workdir: Path, emit) -> Tuple[bool, Optional[dict], str]:
    rc, out = await _run(["terraform", "plan", "-no-color", "-out", "tfplan"], workdir, emit)
    if rc != 0:
        return False, None, out
    m = PLAN_RE.search(out)
    if m:
        summary = {"add": int(m.group(1)), "change": int(m.group(2)), "destroy": int(m.group(3))}
    elif NO_CHANGES_RE.search(out):
        summary = {"add": 0, "change": 0, "destroy": 0}
    else:
        summary = {"add": -1, "change": -1, "destroy": -1}
    return True, summary, out


# CloudFront distributions and App Runner services can legitimately take
# 15-20+ minutes to create or roll back — killing terraform mid-create
# orphans resources from state, so apply/destroy get a generous deadline.
APPLY_TIMEOUT = 2700


async def apply(workdir: Path, emit) -> Tuple[bool, str]:
    rc, out = await _run(["terraform", "apply", "-no-color", "tfplan"], workdir, emit,
                         log_cls="ok", timeout=APPLY_TIMEOUT)
    return rc == 0, out


async def apply_target(workdir: Path, address: str, emit) -> Tuple[bool, str]:
    """Apply a single resource (plus its dependencies) — used to create the
    ECR repo before the container image exists."""
    rc, out = await _run(["terraform", "apply", "-no-color", "-auto-approve",
                          "-target", address], workdir, emit, log_cls="ok")
    return rc == 0, out


async def apply_auto(workdir: Path, emit) -> Tuple[bool, str]:
    """Re-plan and apply in one step. Used after the container image push:
    the saved tfplan is stale by then (the targeted apply changed state)."""
    rc, out = await _run(["terraform", "apply", "-no-color", "-auto-approve"],
                         workdir, emit, log_cls="ok", timeout=APPLY_TIMEOUT)
    return rc == 0, out


async def _capture(args, cwd: Path, timeout: int = 120,
                   merge_stderr: bool = True) -> Tuple[int, str]:
    """Like _run but silent: output is returned, never emitted. Used for JSON
    dumps (too noisy for the live terminal) and anything secret-adjacent.
    Pass merge_stderr=False when stdout must stay machine-parseable (CLI
    warnings on stderr would otherwise corrupt it)."""
    stderr_target = asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=str(cwd), env=_tf_env(),
        stdout=asyncio.subprocess.PIPE, stderr=stderr_target,
        start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode if proc.returncode is not None else 1, out.decode(errors="replace")
    except asyncio.TimeoutError:
        return 124, "[timed out]"
    finally:
        if proc.returncode is None:
            _kill_tree(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=10)
            except asyncio.TimeoutError:
                pass


async def show_plan_json(workdir: Path) -> Tuple[bool, Optional[dict]]:
    """(ok, plan). ok=False means the plan could not be read back — callers
    must NOT treat that the same as a plan without the resource they seek."""
    rc, out = await _capture(["terraform", "show", "-json", "tfplan"], workdir)
    if rc != 0:
        return False, None
    try:
        return True, json.loads(out)
    except json.JSONDecodeError:
        return False, None


async def show_state_json(workdir: Path) -> Optional[dict]:
    rc, out = await _capture(["terraform", "show", "-json"], workdir)
    if rc != 0:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def _walk_modules(module: dict):
    for res in module.get("resources") or []:
        yield res
    for child in module.get("child_modules") or []:
        for res in _walk_modules(child):
            yield res


def find_planned_resource(plan_json: Optional[dict], rtype: str) -> Optional[str]:
    """Address of the first planned resource of the given type, or None."""
    root = ((plan_json or {}).get("planned_values") or {}).get("root_module") or {}
    for res in _walk_modules(root):
        if res.get("type") == rtype:
            return res.get("address")
    return None


def find_state_resource(state_json: Optional[dict], rtype: str) -> Optional[dict]:
    """Full values dict of the first state resource of the given type."""
    root = ((state_json or {}).get("values") or {}).get("root_module") or {}
    for res in _walk_modules(root):
        if res.get("type") == rtype:
            return res.get("values") or {}
    return None


def find_state_value(state_json: Optional[dict], rtype: str, key: str) -> Optional[str]:
    """An attribute value from the first state resource of the given type."""
    values = find_state_resource(state_json, rtype)
    return values.get(key) if values is not None else None


async def destroy(workdir: Path, emit) -> Tuple[bool, str]:
    # -refresh=false is load-bearing for secrets: injected runtime env values
    # are out-of-band drift, and a refresh would pull the REAL values into
    # terraform.tfstate and print them in the destroy diff — which _run
    # streams to the UI. Without refresh the state keeps the CHANGE_ME
    # placeholders, and deletion doesn't need refreshed values.
    rc, out = await _run(["terraform", "destroy", "-no-color", "-auto-approve",
                          "-refresh=false"], workdir, emit, timeout=APPLY_TIMEOUT)
    return rc == 0, out


async def outputs(workdir: Path, emit) -> dict:
    rc, out = await _run(["terraform", "output", "-json"], workdir, emit, timeout=60)
    if rc != 0:
        return {}
    try:
        raw = json.loads(out)
        return {k: v.get("value") for k, v in raw.items()}
    except (json.JSONDecodeError, AttributeError):
        return {}


def looks_like_network_error(output: str) -> bool:
    low = output.lower()
    return any(s in low for s in (
        "could not connect", "no such host", "timed out", "connection refused",
        "temporary failure", "connection reset", "tls handshake",
    ))
