"""Docker build & push for the container path. The generated Terraform points
App Runner at <ecr>:latest, which doesn't exist when the run starts — the
pipeline creates the ECR repo with a targeted apply, calls into here to build
and push the image, then applies the rest of the stack."""
import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Callable, Tuple

from .terraform import _capture, _run, find_state_resource, show_state_json

# The first amd64 build on an arm64 host pulls the base image under emulation
# and the push uploads every layer — both can be slow on home connections.
BUILD_TIMEOUT = 1800
PUSH_TIMEOUT = 1800


def docker_ready() -> Tuple[bool, str]:
    if shutil.which("docker") is None:
        return False, "docker CLI not found — install Docker Desktop to deploy container services."
    if shutil.which("aws") is None:
        return False, "aws CLI not found — it is needed to log docker in to ECR."
    return True, ""


async def _reap(proc) -> None:
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except asyncio.TimeoutError:
            pass


async def daemon_running() -> bool:
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", "info",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return False
    try:
        return (await asyncio.wait_for(proc.wait(), timeout=20)) == 0
    except asyncio.TimeoutError:
        return False
    finally:
        await _reap(proc)


async def ecr_login(repo_url: str, emit: Callable[..., None]) -> Tuple[bool, str]:
    """Log docker in to the ECR registry. The password is fetched and piped
    without ever touching the event bus."""
    registry = repo_url.split("/")[0]
    parts = registry.split(".")  # <acct>.dkr.ecr.<region>.amazonaws.com
    if len(parts) < 4:
        return False, f"unexpected ECR registry hostname: {registry}"
    region = parts[3]

    proc = await asyncio.create_subprocess_exec(
        "aws", "ecr", "get-login-password", "--region", region,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=60)
    except asyncio.TimeoutError:
        return False, "aws ecr get-login-password timed out"
    finally:
        await _reap(proc)
    if proc.returncode != 0:
        detail = err.decode(errors="replace").strip() if err else ""
        return False, detail or "aws ecr get-login-password failed"
    password = out.decode().strip()

    emit("log", line=f"$ docker login --username AWS {registry}", cls="dim")
    proc = await asyncio.create_subprocess_exec(
        "docker", "login", "--username", "AWS", "--password-stdin", registry,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(password.encode()), timeout=60)
    except asyncio.TimeoutError:
        return False, "docker login timed out"
    finally:
        await _reap(proc)
    text = out.decode(errors="replace").strip()
    if proc.returncode != 0:
        return False, text or "docker login failed"
    emit("log", line=text.splitlines()[-1] if text else "Login Succeeded", cls="ok")
    return True, ""


async def build_and_push(context_dir: Path, repo_url: str,
                         emit: Callable[..., None]) -> Tuple[bool, str]:
    tag = repo_url + ":latest"
    # App Runner only runs linux/amd64 images, so pin the platform (this host
    # may be arm64). --provenance=false keeps the push a plain manifest — App
    # Runner rejects OCI image indexes. DOCKER_BUILDKIT=1 is forced because
    # --provenance only exists on the BuildKit builder, and a user-exported
    # DOCKER_BUILDKIT=0 in the shell that launched the server would otherwise
    # reach the subprocess and break the build.
    rc, out = await _run(
        ["env", "DOCKER_BUILDKIT=1", "docker", "build",
         "--platform", "linux/amd64", "--provenance=false",
         "-t", tag, str(context_dir)],
        context_dir, emit, timeout=BUILD_TIMEOUT)
    if rc != 0:
        return False, out
    rc, out = await _run(["docker", "push", tag], context_dir, emit, timeout=PUSH_TIMEOUT)
    return rc == 0, out


async def inject_runtime_env(infra_dir: Path, values: dict,
                             emit: Callable[..., None]) -> Tuple[bool, str]:
    """Set real runtime env values on the deployed App Runner service via
    UpdateService, then wait for the rolling redeploy. Runs AFTER the apply on
    purpose: the values never touch main.tf (shown in the UI) or terraform
    state. App Runner API responses echo the service config back — including
    env values — so nothing from stdout may be emitted or returned here."""
    state = await show_state_json(infra_dir)
    svc = find_state_resource(state, "aws_apprunner_service")
    if not svc:
        return False, "no App Runner service found in terraform state"
    arn = svc.get("arn")
    if not arn:
        return False, "service ARN missing from terraform state"
    try:
        src = (svc.get("source_configuration") or [])[0]
        repo = (src.get("image_repository") or [])[0]
    except IndexError:
        return False, "unexpected source_configuration shape in terraform state"
    img_cfg = ((repo.get("image_configuration") or [{}]) + [{}])[0] or {}
    auth = ((src.get("authentication_configuration") or [{}]) + [{}])[0] or {}

    merged = dict(img_cfg.get("runtime_environment_variables") or {})
    merged.update(values)
    image_conf = {
        # fallback matches App Runner's own default (8080) so an update on a
        # service with no explicit image_configuration doesn't flip the port
        "Port": str(img_cfg.get("port") or "8080"),
        "RuntimeEnvironmentVariables": merged,
    }
    if img_cfg.get("start_command"):
        image_conf["StartCommand"] = img_cfg["start_command"]
    if img_cfg.get("runtime_environment_secrets"):
        image_conf["RuntimeEnvironmentSecrets"] = img_cfg["runtime_environment_secrets"]
    source_conf = {
        "ImageRepository": {
            "ImageIdentifier": repo.get("image_identifier"),
            "ImageRepositoryType": repo.get("image_repository_type") or "ECR",
            "ImageConfiguration": image_conf,
        },
        "AutoDeploymentsEnabled": bool(src.get("auto_deployments_enabled")),
    }
    if auth.get("access_role_arn"):
        source_conf["AuthenticationConfiguration"] = {"AccessRoleArn": auth["access_role_arn"]}
    arn_parts = arn.split(":")
    if len(arn_parts) < 4 or not arn_parts[3]:
        return False, "unexpected service ARN format"
    region = arn_parts[3]

    # secrets go via a temp file created 0600 from the first byte, not argv
    # (visible in `ps`); creation sits inside the try so ANY failure — not
    # just the CLI call — still hits the finally-unlink
    payload = infra_dir / "update-service.json"
    try:
        fd = os.open(str(payload), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            f = os.fdopen(fd, "w")
        except Exception:
            os.close(fd)
            raise
        with f:
            f.write(json.dumps({"ServiceArn": arn, "SourceConfiguration": source_conf}))
        rc, out = await _capture(
            ["aws", "apprunner", "update-service", "--region", region,
             "--cli-input-json", "file://" + str(payload)],
            infra_dir, merge_stderr=False)
    finally:
        try:
            payload.unlink()
        except OSError:
            pass
    if rc != 0:
        return False, f"update-service was rejected (exit {rc})"
    try:
        parsed = json.loads(out)
        op_id = parsed.get("OperationId") if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        op_id = None

    emit("log", line="update accepted — waiting for the service to redeploy…", cls="dim")
    deadline = asyncio.get_running_loop().time() + 600
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(15)
        if op_id:
            rc, out = await _capture(
                ["aws", "apprunner", "list-operations", "--region", region,
                 "--service-arn", arn, "--query",
                 f"OperationSummaryList[?Id=='{op_id}'].Status | [0]", "--output", "text"],
                infra_dir, merge_stderr=False)
            status = out.strip() if rc == 0 else ""
            if status == "SUCCEEDED":
                return True, ""
            if status in ("FAILED", "ROLLBACK_SUCCEEDED", "ROLLBACK_FAILED"):
                return False, f"the service update ended as {status}"
        else:
            rc, out = await _capture(
                ["aws", "apprunner", "describe-service", "--region", region,
                 "--service-arn", arn, "--query", "Service.Status", "--output", "text"],
                infra_dir, merge_stderr=False)
            if rc == 0 and out.strip() == "RUNNING":
                # ambiguous without an operation id: a failed update also
                # rolls back to RUNNING — report success only with a caveat
                return True, ("update accepted; the service is RUNNING but the "
                              "rollout itself could not be tracked")
    # the update WAS accepted (rc==0 above) — App Runner will normally roll it
    # out regardless of whether this poll could observe it (e.g. missing
    # ListOperations permission), so don't claim the values weren't set
    return True, ("update accepted but the rollout could not be confirmed "
                  "within 10 minutes — check the App Runner console if the app misbehaves")


async def purge_ecr_images(workdir: Path, repo_name: str, region: str,
                           emit: Callable[..., None]) -> bool:
    """Delete every image in an ECR repo. Used when terraform destroy fails
    because the repository is not empty (force_delete unset in generated TF)."""
    rc, out = await _capture(
        ["aws", "ecr", "list-images", "--repository-name", repo_name,
         "--region", region, "--query", "imageIds", "--output", "json"], workdir,
        merge_stderr=False)
    if rc != 0:
        return False
    try:
        image_ids = json.loads(out)
    except json.JSONDecodeError:
        return False
    if not image_ids:
        return True
    emit("log", line=f"deleting {len(image_ids)} image(s) from {repo_name} so the registry can be destroyed", cls="wr")
    # batch-delete-image caps at 100 ids per request
    for i in range(0, len(image_ids), 100):
        rc, _ = await _capture(
            ["aws", "ecr", "batch-delete-image", "--repository-name", repo_name,
             "--region", region, "--image-ids", json.dumps(image_ids[i:i + 100])], workdir,
            merge_stderr=False)
        if rc != 0:
            return False
    return True
