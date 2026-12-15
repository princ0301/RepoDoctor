"""Git operations and project detection for a cloned repo."""

import re
import os
import shutil
import stat
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path

from repodoctor.tools.issue_ref import IssueRef

_EXCLUDES = [
    "__pycache__/", "*.pyc", ".pytest_cache/", ".mypy_cache/",
    ".ruff_cache/", ".venv/", ".tox/", "*.egg-info/", ".coverage",
]
_DEV_NAMES = ("test", "tests", "testing", "dev")
_REQ_CANDIDATES = (
    "requirements-dev.txt", "requirements-test.txt", "requirements-tests.txt",
    "dev-requirements.txt", "test-requirements.txt",
    "requirements/dev.txt", "requirements/test.txt", "requirements/tests.txt",
)
_SHA = re.compile(r"[0-9a-f]{40}")

class GitError(RuntimeError):
    """A git command failed."""

def run_git(*args: str, cwd: Path | None = None, timeout: int = 120) -> str:
    try:
        p = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.TimeoutExpired as e:
        raise GitError(f"git {args[0]} timed out after {timeout}s") from e
    if p.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {p.stderr.strip()}")
    return p.stdout

def _on_rm_error(func, path, _exc) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)  # git marks object files read-only on Windows
        func(path)
    except FileNotFoundError:
        pass  # already gone, nothing to do

def remove_dir(path: Path) -> None:
    if not path.exists():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_rm_error)
    else:
        shutil.rmtree(path, onerror=_on_rm_error)

def clone_repo(url: str, dest: Path, depth: int = 1) -> Path:
    run_git(
        "clone", "-c", "core.autocrlf=false", "-c", "core.longpaths=true",
        "--depth", str(depth), url, str(dest),
        timeout=600,
    )
    exclude = dest / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a", encoding="utf-8") as f:
        f.write("\n" + "\n".join(_EXCLUDES) + "\n")
    return dest

def clone_issue_repo(ref: IssueRef, dest: Path) -> Path:
    return clone_repo(f"https://github.com/{ref.full_name}.git", dest)

def get_diff(root: Path, paths: list[str] | None = None) -> str:
    """Unified diff vs HEAD of `paths` (default: everything), including new files."""
    run_git("add", "-A", "--", *(paths or ["."]), cwd=root)
    spec = ["--", *paths] if paths else []
    return run_git("diff", "--cached", "--no-color", *spec, cwd=root)

# def reset_changes(root: Path) -> None:
#     """Throw away every change and untracked file (used between retries)."""
#     run_git("reset", "--hard", "HEAD", cwd=root)
#     run_git("clean", "-fd", cwd=root)

def list_untracked(root: Path) -> set[str]:
    out = run_git("ls-files", "--others", "--exclude-standard", "-z", cwd=root)
    return {p for p in out.split("\0") if p}


def reset_to_clean(root: Path, keep_untracked: set[str]) -> None:
    """Undo all edits. Untracked files that existed in `keep_untracked` are left alone,
    so build artifacts from the install step survive between retries."""
    run_git("reset", "--hard", "HEAD", cwd=root)
    for rel in list_untracked(root) - set(keep_untracked):
        (root / rel).unlink(missing_ok=True)

@dataclass
class ProjectInfo:
    supported: bool
    reason: str = ""
    test_command: list[str] = field(default_factory=list)
    extras: list[str] = field(default_factory=list)
    dependency_groups: list[str] = field(default_factory=list)
    requirement_files: list[str] = field(default_factory=list)
    requires_python: str | None = None
    install_env: dict[str, str] = field(default_factory=dict)
    build_constraints: list[str] = field(default_factory=list)
    python_image: str = "python:3.12-slim"
    install_packages: list[str] = field(default_factory=list)
    install_timeout_s: int = 420
    no_build_isolation: bool = False
    reproduce_guidance: str = ""

def _detect_project(root: Path) -> ProjectInfo:
    pyproject: dict = {}
    pp = root / "pyproject.toml"
    if pp.is_file():
        try:
            pyproject = tomllib.loads(pp.read_text(encoding="utf-8"))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError):
            pyproject = {}

    has_build = pp.is_file() or (root / "setup.py").is_file() or (root / "setup.cfg").is_file()
    req_files = [r for r in _REQ_CANDIDATES if (root / r).is_file()]
    if not has_build and (root / "requirements.txt").is_file():
        req_files.insert(0, "requirements.txt")
    if not has_build and not req_files:
        return ProjectInfo(False, "no pyproject.toml, setup.py, setup.cfg or requirements file")

    def has_text(name: str, needle: str) -> bool:
        f = root / name
        return f.is_file() and needle in f.read_text(encoding="utf-8", errors="ignore")

    uses_pytest = (
        "pytest" in pyproject.get("tool", {})
        or (root / "pytest.ini").is_file()
        or has_text("tox.ini", "[pytest]")
        or has_text("setup.cfg", "[tool:pytest]")
        or (root / "conftest.py").is_file()
        or (root / "tests").is_dir()
        or (root / "test").is_dir()
    )
    if not uses_pytest:
        return ProjectInfo(False, "no pytest setup found (other test runners not supported yet)")

    project = pyproject.get("project", {})
    return ProjectInfo(
        supported=True,
        test_command=["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        extras=[n for n in project.get("optional-dependencies", {}) if n in _DEV_NAMES],
        dependency_groups=[n for n in pyproject.get("dependency-groups", {}) if n in _DEV_NAMES],
        requirement_files=req_files,
        requires_python=project.get("requires-python"),
    )


_SCM_BACKENDS = re.compile(r"setuptools[_-]scm|hatch[_-]vcs", re.I)


def _git_quiet(root: Path, *args: str, timeout: int = 120) -> str | None:
    try:
        p = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def _scm_dist_name(root: Path) -> str | None:
    """The distribution name, when the project takes its version from git tags."""
    pp = root / "pyproject.toml"
    if not pp.is_file():
        return None
    text = pp.read_text(encoding="utf-8", errors="ignore")
    if not _SCM_BACKENDS.search(text):
        return None
    try:
        name = tomllib.loads(text).get("project", {}).get("name")
    except tomllib.TOMLDecodeError:
        return None
    return re.sub(r"[-.]+", "_", name).upper() if isinstance(name, str) and name else None


def pretend_version(described: str) -> str | None:
    """'v9.0.1-12-gabc1234' -> '9.0.2.dev12+gabc1234' (what setuptools-scm would report)."""
    m = re.fullmatch(r"(?P<tag>.+)-(?P<n>\d+)-g(?P<sha>[0-9a-f]+)", described.strip())
    if not m:
        return None
    release = re.search(r"\d+(?:\.\d+)*", m["tag"])
    if not release:
        return None
    if int(m["n"]) == 0:
        return release.group(0)
    parts = release.group(0).split(".")
    parts[-1] = str(int(parts[-1]) + 1)
    return f"{'.'.join(parts)}.dev{m['n']}+g{m['sha']}"


def _fetch_tags(root: Path) -> None:
    shallow = _git_quiet(root, "rev-parse", "--is-shallow-repository") == "true"
    args = ["fetch", "--quiet", "--tags", *(["--unshallow"] if shallow else []), "origin"]
    _git_quiet(root, *args, timeout=1800)


def scm_version_env(root: Path) -> dict[str, str]:
    """Environment for the install step. Projects that read their version from git tags would
    otherwise be installed as 0.0.0 (no tags in the clone, or no git in the container)."""
    name = _scm_dist_name(root)
    if not name:
        return {}
    described = _git_quiet(root, "describe", "--tags", "--long")
    if described is None:
        _fetch_tags(root)
        described = _git_quiet(root, "describe", "--tags", "--long")
    version = pretend_version(described) if described else None
    return {f"SETUPTOOLS_SCM_PRETEND_VERSION_FOR_{name}": version} if version else {}


def detect_project(root: Path) -> ProjectInfo:
    info = _detect_project(root)
    return replace(info, install_env=scm_version_env(root)) if info.supported else info

def head_sha(root: Path) -> str:
    return run_git("rev-parse", "HEAD", cwd=root).strip()


def commit_files(
    root: Path, paths: list[str], message: str, author: tuple[str, str] | None = None
) -> str:
    """Commit exactly `paths` in the LOCAL work clone (nothing is pushed). Returns new HEAD."""
    name, email = author or ("RepoDoctor", "repodoctor@users.noreply.github.com")
    run_git("add", "-A", "--", *paths, cwd=root)
    run_git(
        "-c", f"user.name={name}", "-c", f"user.email={email}",
        "commit", "-q", "--no-verify", "--no-gpg-sign", "-m", message,
        cwd=root,
    )
    return head_sha(root)


def get_diff_since(root: Path, base: str) -> str:
    """Everything that differs from `base`: committed test + staged fix."""
    return run_git("diff", "--no-color", base, cwd=root)

def ensure_commit(root: Path, sha: str) -> None:
    """Make sure the commit object exists locally (shallow-fetching it if needed)."""
    if not _SHA.fullmatch(sha):
        raise GitError(f"not a full commit sha: {sha!r}")
    try:
        run_git("cat-file", "-e", f"{sha}^{{commit}}", cwd=root)
    except GitError:
        run_git("fetch", "--depth", "1", "origin", sha, cwd=root, timeout=300)


def checkout_commit(root: Path, sha: str) -> None:
    """Detach HEAD at `sha`, fetching it (shallow) if the clone does not have it."""
    ensure_commit(root, sha)
    run_git("checkout", "--detach", "-q", sha, cwd=root)


def fetch_pull_head(root: Path, number: int) -> str:
    """Fetch refs/pull/N/head (also works for PRs from forks); returns its commit sha."""
    run_git("fetch", "--depth", "1", "origin", f"pull/{number}/head", cwd=root, timeout=300)
    return run_git("rev-parse", "FETCH_HEAD", cwd=root).strip()

def added_files(root: Path, base: str) -> list[str]:
    """Files that exist now but did not exist at `base`."""
    return run_git("diff", "--diff-filter=A", "--name-only", base, cwd=root).splitlines()
