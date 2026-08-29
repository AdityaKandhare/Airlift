"""Repo-analysis agent: a Claude tool-use loop that inspects a cloned repo
and returns a structured Analysis. Runs synchronously (call via a thread)."""
import json
from typing import Callable

import anthropic

from .config import CLAUDE_MODEL, MAX_AGENT_TURNS, load_prompt
from .repo import Repo, RepoError
from .schemas import Analysis

SUBMIT_ANALYSIS_TOOL = {
    "name": "submit_analysis",
    "description": (
        "Submit the final analysis of the repository. Call this exactly once, "
        "after you have read enough files to be confident in every field."
    ),
    "strict": True,
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "stack", "deployment_type", "reason", "build_step", "port",
            "env_vars", "external_apis", "data_stores",
            "est_monthly_cost_usd", "warnings",
        ],
        "properties": {
            "stack": {"type": "string", "description": "One line, e.g. 'Static site — HTML/CSS/vanilla JS' or 'Python 3.10 / FastAPI, Dockerfile present'"},
            "deployment_type": {"type": "string", "enum": ["static-site", "container-service"]},
            "reason": {"type": "string", "description": "1-2 sentences: why this deployment type and not the alternative"},
            "build_step": {"type": "string", "description": "'none' for plain static sites, otherwise what must be built (e.g. 'docker build + push to ECR')"},
            "port": {"type": "integer", "description": "Port the app listens on; 0 if it has no server"},
            "env_vars": {"type": "array", "items": {"type": "string"}, "description": "Environment variables the app requires at runtime"},
            "external_apis": {"type": "array", "items": {"type": "string"}},
            "data_stores": {"type": "array", "items": {"type": "string"}},
            "est_monthly_cost_usd": {"type": "number", "description": "Rough AWS monthly cost for the recommended target"},
            "warnings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["title", "detail"],
                    "properties": {
                        "title": {"type": "string"},
                        "detail": {"type": "string"},
                    },
                },
            },
        },
    },
}

TOOLS = [
    {
        "name": "read_file",
        "description": (
            "Read one file from the repository. Returns the file text (truncated if very large). "
            "Call this for every file that could affect deployment: entrypoints, Dockerfile, "
            "package manifests, config files."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Path relative to the repo root, e.g. 'src/app.py'"}},
            "required": ["path"],
        },
    },
    {
        "name": "search_files",
        "description": (
            "Search every text file in the repository with a regular expression. Returns 'path:line: text' matches. "
            "Use it to find ports, env-var reads, secrets, API calls (e.g. 'os\\.getenv|process\\.env', 'api[_-]?key', 'listen|PORT')."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"pattern": {"type": "string", "description": "Python-flavored regular expression"}},
            "required": ["pattern"],
        },
    },
    SUBMIT_ANALYSIS_TOOL,
]


def _run_tool(name: str, args: dict, repo: Repo) -> str:
    try:
        if name == "read_file":
            return repo.read(args["path"])
        if name == "search_files":
            return repo.search(args["pattern"])
    except RepoError as e:
        return f"error: {e}"
    return f"error: unknown tool {name}"


def analyze_repo(repo: Repo, emit: Callable[..., None]) -> Analysis:
    """emit(type, **data) receives narration events while the agent works."""
    client = anthropic.Anthropic()
    system = load_prompt("analyze_v1.txt")
    messages = [{
        "role": "user",
        "content": (
            f"Repository: {repo.url}\n\nFile tree:\n{repo.tree_text()}\n\n"
            "Analyze this repository and decide how it should be deployed on AWS. "
            "Read the files you need, then call submit_analysis."
        ),
    }]

    nudged = False
    for _ in range(MAX_AGENT_TURNS):
        response = client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=16000,
            system=system,
            tools=TOOLS,
            messages=messages,
        )

        if response.stop_reason == "refusal":
            raise RuntimeError("Claude declined to analyze this repository (safety classifiers).")

        for block in response.content:
            if block.type == "text" and block.text.strip():
                emit("narration", text=block.text.strip())

        tool_uses = [b for b in response.content if b.type == "tool_use"]
        for tu in tool_uses:
            if tu.name == "submit_analysis":
                return Analysis.model_validate(tu.input)

        if not tool_uses:
            if response.stop_reason == "max_tokens":
                raise RuntimeError("the analysis response was truncated (max_tokens) — try the run again")
            if nudged:
                raise RuntimeError("the analysis agent stopped without submitting an analysis")
            nudged = True
            # An empty assistant turn is rejected by the API on the next call,
            # so only echo the turn back when it has content.
            if any(b.type == "text" and b.text.strip() for b in response.content):
                messages.append({"role": "assistant", "content": response.content})
            messages.append({"role": "user", "content": "Call submit_analysis now with your final analysis."})
            continue

        messages.append({"role": "assistant", "content": response.content})
        results = []
        for tu in tool_uses:
            if tu.name == "read_file":
                emit("narration", text=f"Reading {tu.input.get('path', '?')} …")
            elif tu.name == "search_files":
                emit("narration", text=f"Searching the code for /{tu.input.get('pattern', '?')}/ …")
            results.append({
                "type": "tool_result",
                "tool_use_id": tu.id,
                "content": _run_tool(tu.name, dict(tu.input), repo),
            })
        messages.append({"role": "user", "content": results})

    raise RuntimeError("analysis agent did not finish within the turn limit")
