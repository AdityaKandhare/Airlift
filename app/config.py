import os
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
WORKSPACES_DIR = BASE_DIR / "workspaces"
TF_PLUGIN_CACHE_DIR = WORKSPACES_DIR / ".terraform-plugin-cache"

CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5")
ALLOW_APPLY = os.getenv("ALLOW_APPLY", "false").strip().lower() in ("1", "true", "yes")
MAX_FIX_ATTEMPTS = int(os.getenv("MAX_FIX_ATTEMPTS", "3"))
MAX_AGENT_TURNS = int(os.getenv("MAX_AGENT_TURNS", "24"))


def load_prompt(name: str) -> str:
    return (PROMPTS_DIR / name).read_text()


def aws_creds_detected() -> bool:
    if os.getenv("AWS_ACCESS_KEY_ID") or os.getenv("AWS_PROFILE"):
        return True
    return (Path.home() / ".aws" / "credentials").exists()


# The tool's own settings — never injected into a deployed app.
_ENV_DENYLIST = {"ANTHROPIC_API_KEY", "CLAUDE_MODEL", "ALLOW_APPLY",
                 "MAX_FIX_ATTEMPTS", "MAX_AGENT_TURNS", "INJECT_ENV_VARS"}


def deployable_env_values() -> dict:
    """Values from the tool's .env that may be injected into a deployed app's
    runtime environment. Strictly opt-in: only names the user listed in
    INJECT_ENV_VARS qualify — the "needed vars" list comes from LLM analysis
    of an UNTRUSTED repo, which could otherwise name any secret in this file
    and have it injected into a container built from that repo's own
    Dockerfile (which could exfiltrate it). Values are read from the file
    rather than the process env so nothing from the shell can leak, and so
    .env edits take effect without a restart. AWS_* names and the tool's own
    settings are excluded even if listed."""
    raw = dotenv_values(BASE_DIR / ".env") or {}
    allowed = {n.strip() for n in (raw.get("INJECT_ENV_VARS") or "").split(",") if n.strip()}
    values = {}
    for key, val in raw.items():
        if key not in allowed or not val or key in _ENV_DENYLIST or key.startswith("AWS_"):
            continue
        values[key] = val
    return values
