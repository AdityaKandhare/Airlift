# Agentic DevOps — repo → AWS, end to end

Paste a GitHub URL. A Claude-powered agent clones the repo, reads the code,
decides what AWS infrastructure it needs, asks you to confirm the spec,
generates Terraform, validates it with a self-healing fix loop, runs
`terraform plan`, and — after a second approval gate — deploys and health-checks it.

Ships in **dry-run mode by default**: the full pipeline runs through
generate → validate → plan, but `terraform apply` is disabled until you flip
`ALLOW_APPLY=true` in `.env`.

## Flow

```
repo URL → clone → analysis agent (Claude tool-use)
        → [gate 1] you confirm the spec
        → generate main.tf (Claude) → terraform validate ⟲ self-heal (max 3)
        → terraform plan
        → [gate 2] you approve the plan
        → terraform apply → health check → live URL   (only when ALLOW_APPLY=true)
```

## Setup

```bash
cd agentic_devops
python3 -m venv venv
./venv/bin/pip install -r requirements.txt

cp .env.example .env    # then put your ANTHROPIC_API_KEY in .env

./venv/bin/uvicorn app.main:app --reload
# open http://127.0.0.1:8000
```

Requirements:
- **ANTHROPIC_API_KEY** in `.env` (or an `ant auth login` profile).
- **terraform CLI** on PATH — without it, validation falls back to a heuristic
  check and plan is skipped.
- **AWS credentials** (`aws configure` / env vars) — needed for `terraform plan`
  and, with `ALLOW_APPLY=true`, for real deploys.

## What the agent supports (v1)

| Repo shape | Target | Rough cost |
|---|---|---|
| Static site (HTML/CSS/JS, no server) | S3 + CloudFront (private bucket, OAC) | ~$0.05/mo |
| Container service (Dockerfile / web framework) | ECR + App Runner | ~$5–15/mo |

For container services the Terraform provisions ECR + App Runner, but you still
`docker build` & push the image yourself in v1 — the pipeline tells you when.

## Architecture

- `app/main.py` — FastAPI endpoints + SSE event stream (`/api/runs/{id}/events`)
- `app/pipeline.py` — the run state machine and both approval gates
- `app/agent.py` — Claude tool-use loop (read_file / search_files / submit_analysis)
- `app/generator.py` — Terraform generation + fix-with-error (structured outputs)
- `app/terraform.py` — async terraform init/validate/plan/apply/destroy wrappers
- `app/prompts/*_v1.txt` — versioned prompts
- `static/index.html` — Mission Control UI (5 stages, live SSE updates)
- `workspaces/<run-id>/` — per-run clone (`repo/`) and Terraform (`infra/main.tf`)

## Safety model

1. Nothing runs against AWS until **you** approve the spec (gate 1) and the plan (gate 2).
2. `terraform apply` and `destroy` are hard-disabled unless `ALLOW_APPLY=true`.
3. Every run is isolated in `workspaces/<run-id>` with its own state; a Destroy
   button removes everything a run created.
