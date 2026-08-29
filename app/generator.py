"""Terraform generation and self-heal fixes via Claude structured outputs.
Synchronous — call via a thread."""
import json

import anthropic

from .config import CLAUDE_MODEL, load_prompt
from .schemas import TerraformOutput


def _call_claude(system: str, user_content: str) -> TerraformOutput:
    client = anthropic.Anthropic()
    try:
        response = client.messages.parse(
            model=CLAUDE_MODEL,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": user_content}],
            output_format=TerraformOutput,
        )
    except anthropic.APIError:
        raise
    except Exception as e:
        # A truncated or malformed response fails schema parsing inside parse().
        raise RuntimeError(f"Claude's Terraform response could not be parsed: {e}") from e
    if response.stop_reason == "refusal":
        raise RuntimeError("Claude declined to generate this Terraform (safety classifiers).")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("Terraform generation was truncated (max_tokens) — try again.")
    parsed = response.parsed_output
    if parsed is None or not parsed.terraform.strip():
        raise RuntimeError("Claude returned no Terraform in its structured output.")
    return parsed


def generate_terraform(spec: dict, tree_text: str) -> TerraformOutput:
    return _call_claude(
        load_prompt("generate_v1.txt"),
        (
            f"Deployment spec (agreed with the user):\n{json.dumps(spec, indent=2)}\n\n"
            f"Repository file tree (the repo will sit at ../repo relative to main.tf):\n{tree_text}\n\n"
            "Generate the complete main.tf now."
        ),
    )


def fix_terraform(code: str, error: str) -> TerraformOutput:
    return _call_claude(
        load_prompt("fix_v1.txt"),
        (
            f"This Terraform failed:\n\n```hcl\n{code}\n```\n\n"
            f"Error output:\n{error}\n\n"
            "Return the full corrected main.tf."
        ),
    )
