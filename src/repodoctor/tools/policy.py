"""Scan contribution docs for mentions of AI, so a human reads them before any PR."""

import re
from pathlib import Path

POLICY_FILES = (
    "CONTRIBUTING.md",
    "CONTRIBUTING.rst",
    "CONTRIBUTING",
    ".github/CONTRIBUTING.md",
    "docs/CONTRIBUTING.md",
    "docs/contributing.md",
    "docs/contributing.rst",
    "docs/contributing/index.md",
    "docs/development/contributing.rst",
    "docs/source/contributing.rst",
    "doc/contributing.rst",
    "AI_POLICY.md",
    "AI_POLICY.rst",
    "AI-POLICY.md",
    ".github/AI_POLICY.md",
    ".github/AI-POLICY.md",
    "docs/AI_POLICY.md",
    ".github/pull_request_template.md",
    ".github/PULL_REQUEST_TEMPLATE.md",
    "pull_request_template.md",
    "PULL_REQUEST_TEMPLATE.md",
)
_AI = re.compile(
    r"\bAI\b|\bLLMs?\b|large language model|copilot|chatgpt|generative"
    r"|machine[- ]generated|\bcode[- ]?agents?\b|\bautonomous (?:ai )?agents?\b|\bagentic\b"
    r"|\bagent[- ](?:written|generated|authored|driven)\b|\bvibe[- ]?cod\w+",
    re.I,
)
MAX_FILE_BYTES = 200_000


def scan_text(rel: str, text: str, max_hits: int = 8) -> list[str]:
    """Lines like 'CONTRIBUTING.md:12: text' that mention AI/LLMs."""
    hits: list[str] = []
    for n, line in enumerate(text.splitlines(), 1):
        if _AI.search(line):
            hits.append(f"{rel}:{n}: {line.strip()[:200]}")
            if len(hits) >= max_hits:
                break
    return hits


def policy_mentions(root: Path, max_hits: int = 8) -> list[str]:
    hits: list[str] = []
    for rel in POLICY_FILES:
        p = root / rel
        if not p.is_file() or p.stat().st_size > MAX_FILE_BYTES:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        hits += scan_text(rel, text, max_hits - len(hits))
        if len(hits) >= max_hits:
            return hits
    return hits
