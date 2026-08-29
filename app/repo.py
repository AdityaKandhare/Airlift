import os
import re
import subprocess
from pathlib import Path
from typing import List, Tuple

MAX_FILES = 500
MAX_READ_CHARS = 40_000
MAX_SEARCH_MATCHES = 80
SKIP_DIRS = {".git", "node_modules", "__pycache__", "venv", ".venv", "dist", "build"}
TEXT_EXTS = {
    ".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".css", ".json", ".yml", ".yaml",
    ".toml", ".md", ".txt", ".sh", ".tf", ".env", ".cfg", ".ini", ".xml", ".go",
    ".rb", ".java", ".php", ".sql", ".lock", "", ".example", ".dockerfile",
}

URL_RE = re.compile(r"^https://[\w.-]+/[\w.~-]+/[\w.~-]+/?$")


def valid_repo_url(url: str) -> bool:
    return bool(URL_RE.match(url.strip().rstrip("/")))


class RepoError(Exception):
    pass


class Repo:
    def __init__(self, url: str, dest: Path) -> None:
        self.url = url.strip().rstrip("/")
        self.dest = dest

    def clone(self) -> None:
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        proc = subprocess.run(
            ["git", "clone", "--depth", "1", self.url, str(self.dest)],
            capture_output=True, text=True, timeout=180, env=env,
        )
        if proc.returncode != 0:
            raise RepoError(proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "git clone failed")

    def files(self) -> List[Tuple[str, int]]:
        out: List[Tuple[str, int]] = []
        for root, dirs, names in os.walk(self.dest):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for name in sorted(names):
                p = Path(root) / name
                rel = str(p.relative_to(self.dest))
                try:
                    out.append((rel, p.stat().st_size))
                except OSError:
                    continue
                if len(out) >= MAX_FILES:
                    return out
        return out

    def tree_text(self) -> str:
        lines = [f"{rel}  ({size} bytes)" for rel, size in self.files()]
        return "\n".join(lines) if lines else "(empty repository)"

    def _resolve(self, relpath: str) -> Path:
        p = (self.dest / relpath).resolve()
        root = self.dest.resolve()
        if root != p and root not in p.parents:
            raise RepoError(f"path escapes repository: {relpath}")
        return p

    def read(self, relpath: str) -> str:
        p = self._resolve(relpath)
        if not p.is_file():
            raise RepoError(f"no such file: {relpath}")
        text = p.read_text(errors="replace")
        if len(text) > MAX_READ_CHARS:
            return text[:MAX_READ_CHARS] + f"\n... [truncated at {MAX_READ_CHARS} chars]"
        return text

    def search(self, pattern: str) -> str:
        try:
            rx = re.compile(pattern)
        except re.error as e:
            return f"invalid regex: {e}"
        matches: List[str] = []
        for rel, size in self.files():
            if Path(rel).suffix.lower() not in TEXT_EXTS or size > 1_000_000:
                continue
            try:
                text = self._resolve(rel).read_text(errors="replace")
            except (RepoError, OSError):
                continue
            for i, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    matches.append(f"{rel}:{i}: {line.strip()[:200]}")
                    if len(matches) >= MAX_SEARCH_MATCHES:
                        return "\n".join(matches) + "\n... [more matches truncated]"
        return "\n".join(matches) if matches else "(no matches)"
