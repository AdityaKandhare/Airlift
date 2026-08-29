"""Run state machine: clone -> analyze -> [spec gate] -> generate -> validate
(self-heal) -> plan -> [plan gate] -> apply -> verify. Apply/destroy only run
when ALLOW_APPLY is set; otherwise the run finishes as a dry run."""
import asyncio
import uuid
from pathlib import Path
from typing import Optional, Tuple

import httpx

from . import containers
from . import terraform as tf
from .agent import analyze_repo
from .config import (ALLOW_APPLY, MAX_FIX_ATTEMPTS, WORKSPACES_DIR,
                     aws_creds_detected, deployable_env_values)
from .events import EventBus
from .generator import fix_terraform, generate_terraform
from .repo import Repo, RepoError
from .schemas import Analysis, RunOptions, SpecConfirmation

RUNS = {}


class Run:
    def __init__(self, repo_url: str, options: RunOptions) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.repo_url = repo_url
        self.options = options
        self.status = "created"
        self.bus = EventBus()
        self.workdir: Path = WORKSPACES_DIR / self.id
        self.infra_dir: Path = self.workdir / "infra"
        self.repo = Repo(repo_url, self.workdir / "repo")
        self.analysis: Optional[Analysis] = None
        self.spec: Optional[dict] = None
        self.terraform_code: Optional[str] = None
        self.plan_summary: Optional[dict] = None
        self.plan_ok = False
        self.applied = False
        self.apply_attempted = False
        self.outputs: dict = {}
        self.error: Optional[str] = None
        self.task: Optional[asyncio.Task] = None

    # -- helpers -------------------------------------------------------------
    def set_status(self, status: str) -> None:
        self.status = status
        self.bus.emit("stage", stage=status)

    def step(self, step_id: str, status: str, note: str = "") -> None:
        self.bus.emit("pipeline_step", id=step_id, status=status, note=note)

    def fail(self, message: str) -> None:
        self.error = message
        self.set_status("failed")
        self.bus.emit("error", message=message)

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "repo_url": self.repo_url,
            "status": self.status,
            "spec": self.spec,
            "plan_summary": self.plan_summary,
            "applied": self.applied,
            "apply_attempted": self.apply_attempted,
            "outputs": self.outputs,
            "error": self.error,
            "allow_apply": ALLOW_APPLY,
        }

    def write_terraform(self, code: str) -> None:
        self.terraform_code = code
        self.infra_dir.mkdir(parents=True, exist_ok=True)
        (self.infra_dir / "main.tf").write_text(code)


def create_run(repo_url: str, options: RunOptions) -> Run:
    run = Run(repo_url, options)
    RUNS[run.id] = run
    return run


# -- stage 1+2: clone & analyze ---------------------------------------------

async def start(run: Run) -> None:
    try:
        run.set_status("cloning")
        run.bus.emit("narration", text=f"Cloning {run.repo_url} …")
        await asyncio.to_thread(run.repo.clone)

        files = run.repo.files()
        total_kb = sum(size for _, size in files) // 1024
        run.bus.emit("narration", text=f"Clone complete — {len(files)} files, {total_kb} KB.")
        for rel, size in files[:40]:
            run.bus.emit("file", path=rel, size=size)

        run.set_status("analyzing")
        analysis = await asyncio.to_thread(analyze_repo, run.repo, run.bus.emit)
        run.analysis = analysis

        for w in analysis.warnings:
            run.bus.emit("warning", title=w.title, detail=w.detail)

        run.spec = {
            "repo_url": run.repo_url,
            "region": run.options.region,
            "budget_usd": run.options.budget_usd,
            **analysis.model_dump(),
        }
        run.bus.emit("spec_proposed", spec=run.spec)
        run.set_status("awaiting_spec")
        run.bus.emit("awaiting", what="spec")
    except RepoError as e:
        run.fail(f"Could not clone the repository: {e}")
    except Exception as e:  # surfaced to the UI; details stay in server logs
        msg = str(e)
        if "authentication" in msg.lower() or "api_key" in msg.lower():
            msg = "No Anthropic API key found. Put ANTHROPIC_API_KEY in .env and restart the server."
        run.fail(f"Analysis failed: {msg}")


# -- stage 3+4: generate, validate (self-heal), plan -------------------------

async def continue_with_spec(run: Run, conf: SpecConfirmation) -> None:
    try:
        assert run.spec is not None
        if conf.deployment_type in ("static-site", "container-service"):
            run.spec["deployment_type"] = conf.deployment_type
        if conf.region:
            run.spec["region"] = conf.region
        run.set_status("building")

        # generate ----------------------------------------------------------
        run.step("generate", "run", "asking Claude for the Terraform…")
        result = await asyncio.to_thread(generate_terraform, run.spec, run.repo.tree_text())
        run.write_terraform(result.terraform)
        n_lines = len(result.terraform.splitlines())
        run.step("generate", "ok", f"main.tf · {n_lines} lines")
        run.bus.emit("log", line=f"✓ generated main.tf ({n_lines} lines)", cls="ok")
        if result.notes:
            run.bus.emit("narration", text=result.notes)

        # validate with self-heal -------------------------------------------
        # init runs inside the loop: a syntax error can surface at init, and a
        # fix can change required_providers, so init must re-run after a patch.
        if tf.terraform_available():
            run.step("validate", "run", "terraform init && validate…")
            validated = False
            last_error = ""
            for attempt in range(1, MAX_FIX_ATTEMPTS + 1):
                ok, out = await tf.init(run.infra_dir, run.bus.emit)
                if not ok and tf.looks_like_network_error(out):
                    run.step("validate", "fail", "terraform init failed (network)")
                    run.fail("terraform init could not download providers — check your network connection.")
                    return
                if ok:
                    ok, out = await tf.validate(run.infra_dir, run.bus.emit)
                    if ok:
                        note = "passed on attempt 1" if attempt == 1 else f"passed on attempt {attempt} — self-healed"
                        run.step("validate", "ok", note)
                        validated = True
                        break
                last_error = out
                if attempt == MAX_FIX_ATTEMPTS:
                    break
                run.step("validate", "run", f"failed — agent patching (attempt {attempt + 1}/{MAX_FIX_ATTEMPTS})")
                run.bus.emit("log", line="▸ agent reading the error and rewriting main.tf…", cls="wr")
                fixed = await asyncio.to_thread(fix_terraform, run.terraform_code, last_error)
                run.write_terraform(fixed.terraform)
            if not validated:
                run.step("validate", "fail", f"still failing after {MAX_FIX_ATTEMPTS} attempts")
                run.fail("Terraform did not pass validation after the self-heal loop. The last error is in the log.")
                return
        else:
            ok, msg = tf.heuristic_validate(run.terraform_code or "")
            run.step("validate", "ok" if ok else "fail", f"terraform CLI not installed — {msg}")
            if not ok:
                run.fail("Heuristic validation failed and the terraform CLI is not installed.")
                return

        # plan --------------------------------------------------------------
        plan_note = ""
        if tf.terraform_available() and aws_creds_detected():
            run.step("plan", "run", "computing plan against AWS…")
            ok, summary, out = await tf.plan(run.infra_dir, run.bus.emit)
            if ok and summary:
                run.plan_summary = summary
                run.plan_ok = True
                run.step("plan", "ok", f"+{summary['add']} · ~{summary['change']} · −{summary['destroy']}")
                run.bus.emit("plan_summary", **summary, est_monthly_cost_usd=run.spec.get("est_monthly_cost_usd"))
            else:
                run.step("plan", "fail", "plan failed — see log")
                plan_note = "terraform plan failed (often an AWS credentials issue). You can still finish the dry run."
        else:
            reason = "terraform CLI not installed" if not tf.terraform_available() else "no AWS credentials detected"
            run.step("plan", "skip", reason)
            plan_note = f"Plan skipped: {reason}."

        run.set_status("awaiting_plan")
        run.bus.emit("awaiting", what="plan", allow_apply=ALLOW_APPLY,
                     can_apply=ALLOW_APPLY and run.plan_ok, note=plan_note)
    except Exception as e:
        run.fail(f"Build stage failed: {e}")


# -- stage 5: apply & verify (or close out the dry run) ----------------------

async def finish(run: Run) -> None:
    try:
        run.step("approve", "ok", "approved by you")
        if ALLOW_APPLY and run.plan_ok:
            run.set_status("applying")
            # apply_attempted (set right before each first apply, not here) lets
            # /destroy clean up even if apply fails midway; setting it during
            # pre-flight failures would offer Destroy when nothing was applied.
            if (run.spec or {}).get("deployment_type") == "container-service":
                ok, fail_msg = await _apply_container(run)
            else:
                run.step("apply", "run", "terraform apply…")
                run.apply_attempted = True
                ok, _ = await tf.apply(run.infra_dir, run.bus.emit)
                if not ok:
                    run.step("apply", "fail", "apply failed — see log")
                fail_msg = "terraform apply failed. Resources may be partially created — use Destroy to clean up."
            if not ok:
                run.fail(fail_msg)
                return
            run.applied = True
            summary = run.plan_summary or {}
            run.step("apply", "ok", f"{summary.get('add', '?')} resources created")

            run.outputs = await tf.outputs(run.infra_dir, run.bus.emit)
            url = run.outputs.get("app_url")
            # App Runner's service_url attribute has no scheme; without one the
            # health check raises UnsupportedProtocol and the Open-site link
            # resolves relative to our own origin.
            if url and not str(url).startswith(("http://", "https://")):
                url = "https://" + str(url)
                run.outputs["app_url"] = url
            if url:
                run.step("verify", "run", f"GET {url} …")
                note = await _health_check(str(url))
                run.step("verify", "ok", note)
                run.bus.emit("log", line=f"✓ health check: {note}", cls="ok")
            else:
                run.step("verify", "skip", "no app_url output in the Terraform")

            run.set_status("live")
            run.bus.emit("done", mode="applied", url=url, outputs=run.outputs)
        else:
            if ALLOW_APPLY and not run.plan_ok:
                skip_reason = "plan did not succeed — nothing applied"
                note = "Terraform was generated and validated, but plan failed so nothing was applied. Fix AWS credentials and start a new run."
            else:
                skip_reason = "dry-run mode (ALLOW_APPLY=false)"
                note = "Terraform generated, validated and planned. Set ALLOW_APPLY=true in .env to deploy for real."
            run.step("apply", "skip", skip_reason)
            run.step("verify", "skip", "nothing deployed")
            run.set_status("dry_run_complete")
            run.bus.emit("done", mode="dry_run", url=None, note=note)
    except Exception as e:
        run.fail(f"Deploy stage failed: {e}")


async def _apply_container(run: Run) -> Tuple[bool, str]:
    """Container path apply. App Runner points at <ecr>:latest, which doesn't
    exist yet — so: create the ECR repo alone (targeted apply), docker
    build/push the image, then apply the rest. The saved tfplan goes stale
    after the targeted apply, so the final step re-plans via -auto-approve.
    Returns (ok, failure_message)."""
    emit = run.bus.emit
    cleanup = "Resources may be partially created — use Destroy to clean up."

    ok, why = containers.docker_ready()
    if ok and not await containers.daemon_running():
        ok, why = False, "The Docker daemon isn't running — start Docker Desktop and try a new run."
    if not ok:
        run.step("apply", "fail", "docker unavailable")
        return False, why

    plan_ok, plan_data = await tf.show_plan_json(run.infra_dir)
    if not plan_ok:
        # a read failure must NOT fall through to "no ECR in the plan" — that
        # branch applies the saved plan, which points App Runner at an image
        # that was never pushed and is guaranteed to fail minutes later.
        run.step("apply", "fail", "could not read the plan back")
        return False, "Could not read the Terraform plan back (terraform show failed) — nothing was applied. Start a new run to retry."
    ecr_addr = tf.find_planned_resource(plan_data, "aws_ecr_repository")
    if not ecr_addr:
        # no registry in the plan — nothing to pre-build, apply the plan as-is
        run.step("apply", "run", "terraform apply…")
        run.apply_attempted = True
        ok, _ = await tf.apply(run.infra_dir, emit)
        if not ok:
            run.step("apply", "fail", "apply failed — see log")
            return False, "terraform apply failed. " + cleanup
        return True, ""

    run.step("apply", "run", "creating the container registry…")
    emit("narration", text="Creating the ECR registry first, so there is somewhere to push the image.")
    run.apply_attempted = True
    ok, _ = await tf.apply_target(run.infra_dir, ecr_addr, emit)
    if not ok:
        run.step("apply", "fail", "registry create failed — see log")
        return False, "Creating the ECR repository failed. " + cleanup

    state = await tf.show_state_json(run.infra_dir)
    ecr_url = tf.find_state_value(state, "aws_ecr_repository", "repository_url")
    if not ecr_url:
        run.step("apply", "fail", "could not read the registry URL")
        return False, "Could not read the new ECR repository URL from Terraform state. " + cleanup

    run.step("apply", "run", "logging docker in to ECR…")
    ok, why = await containers.ecr_login(ecr_url, emit)
    if not ok:
        run.step("apply", "fail", "ECR login failed")
        return False, "docker could not log in to ECR: " + why

    run.step("apply", "run", "building & pushing the image (linux/amd64)…")
    emit("narration", text="Building the image for linux/amd64 (App Runner's architecture) and pushing it to ECR. First build can take a few minutes.")
    ok, _ = await containers.build_and_push(run.repo.dest, ecr_url, emit)
    if not ok:
        run.step("apply", "fail", "image build/push failed — see log")
        return False, "The docker image build or push failed — see the log. " + cleanup

    run.step("apply", "run", "provisioning App Runner…")
    emit("narration", text="Image pushed. Provisioning the App Runner service — this usually takes a few minutes.")
    ok, _ = await tf.apply_auto(run.infra_dir, emit)
    if not ok:
        run.step("apply", "fail", "apply failed — see log")
        return False, "terraform apply failed. " + cleanup

    await _inject_env(run)  # non-fatal: the deploy is already live
    return True, ""


async def _inject_env(run: Run) -> None:
    """Post-apply: replace CHANGE_ME placeholders with real values from the
    tool's .env for the env vars the analysis said the app needs. Done via the
    App Runner API, after apply, so secrets never appear in main.tf (which the
    UI serves), in terraform state, or in the event stream — names are logged,
    values never. A failure here leaves the app live with placeholders."""
    available = deployable_env_values()
    needed = [v for v in (run.spec or {}).get("env_vars") or [] if available.get(v)]
    if not needed:
        return
    emit = run.bus.emit
    run.step("apply", "run", "configuring runtime secrets…")
    emit("narration", text="Found local values for " + ", ".join(needed) +
         " in .env — updating the service so the app starts fully configured. "
         "The values themselves never appear in the Terraform or this log.")
    try:
        ok, why = await containers.inject_runtime_env(
            run.infra_dir, {k: available[k] for k in needed}, emit)
    except Exception as e:  # the non-fatal contract must survive surprises too
        ok, why = False, f"unexpected error: {e}"
    if ok and not why:
        emit("log", line="✓ runtime values set for: " + ", ".join(needed), cls="ok")
    elif ok:
        emit("log", line="✓ runtime values submitted for: " + ", ".join(needed)
             + " (" + why + ")", cls="wr")
    else:
        emit("log", line="env injection skipped (" + why + ") — the app is live "
             "with placeholder values; set them in the App Runner console.", cls="wr")


async def _health_check(url: str) -> str:
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            for attempt in range(3):
                resp = await client.get(url)
                if resp.status_code < 500:
                    return f"{resp.status_code} in {int(resp.elapsed.total_seconds() * 1000)} ms"
                await asyncio.sleep(5)
            return f"last status {resp.status_code}"
    except httpx.HTTPError as e:
        return f"unreachable yet ({type(e).__name__}) — new deployments can take a few minutes to serve"


def _ecr_not_empty(out: str) -> bool:
    low = out.lower()
    return "repositorynotempty" in low or "contains images" in low


async def destroy(run: Run) -> None:
    try:
        run.set_status("destroying")
        # sweep any secrets payload a crashed injection could have left behind
        try:
            (run.infra_dir / "update-service.json").unlink()
        except OSError:
            pass
        ok, out = await tf.destroy(run.infra_dir, run.bus.emit)
        if not ok and _ecr_not_empty(out):
            # the pipeline pushed an image, and AWS refuses to delete a
            # non-empty ECR repo unless the TF set force_delete — purge the
            # images out-of-band and retry once so Destroy keeps its promise.
            state = await tf.show_state_json(run.infra_dir)
            name = tf.find_state_value(state, "aws_ecr_repository", "name")
            ecr_url = tf.find_state_value(state, "aws_ecr_repository", "repository_url") or ""
            host = ecr_url.split("/")[0].split(".")
            region = host[3] if len(host) > 3 else (run.spec or {}).get("region", "us-east-1")
            if name and await containers.purge_ecr_images(run.infra_dir, name, region, run.bus.emit):
                run.bus.emit("log", line="registry emptied — retrying terraform destroy", cls="wr")
                ok, out = await tf.destroy(run.infra_dir, run.bus.emit)
        if ok:
            run.applied = False
            run.apply_attempted = False
            run.set_status("destroyed")
            run.bus.emit("done", mode="destroyed", note="All resources removed.")
        else:
            run.fail("terraform destroy failed — see log.")
    except Exception as e:
        run.fail(f"Destroy failed: {e}")
