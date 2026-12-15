"""Docker sandbox: runs untrusted repo code in a locked-down container.

Uses the docker CLI (no SDK). Lifecycle:
start -> install (network on) -> lock_network -> run tests (network off) -> destroy.
"""

import re
import shlex
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from repodoctor.tools.repo import ProjectInfo
from repodoctor.tools.testreport import SuiteReport, parse_junit, parse_outcomes

IMAGE = "repodoctor-sandbox:latest"
DEFAULT_PYTHON_IMAGE = "python:3.12-slim"
PIP_CACHE_VOLUME = "repodoctor-pip-cache"
INSTALL_TIMEOUT_S = 420
PIP_ENV = "export PIP_DEFAULT_TIMEOUT=30 PIP_RETRIES=5; "
BUILD_TIMEOUT_S = 1200
MAX_LINES = 200
MAX_CHARS = 20_000
JUNIT_PATH = "/tmp/repodoctor-junit.xml"  # inside the container, never in the repo
_DOCKERFILE = Path(__file__).resolve().parents[3] / "docker" / "sandbox.Dockerfile"


class SandboxError(RuntimeError):
    """Docker is unavailable, or a docker command failed."""


@dataclass
class ExecResult:
    exit_code: int
    output: str          # truncated: safe to hand to an LLM
    timed_out: bool
    duration_s: float

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


def clip_failure_output(text: str, max_lines: int, max_chars: int) -> str:
    """Keep what explains a pytest failure: the start, the assertion lines, and the tail.

    pytest prints a failure's 'E' lines BEFORE any captured output, so keeping only the
    tail loses exactly the lines that say why a test failed."""
    lines = text.splitlines()
    if len(lines) <= max_lines and len(text) <= max_chars:
        return text
    n = len(lines)
    keep = set(range(min(n, max(1, max_lines // 5))))              # the start
    keep |= set(range(max(0, n - max_lines // 2), n))              # the tail
    budget = max_lines - len(keep)
    for i, line in enumerate(lines):                               # the reasons, in order
        if budget <= 0:
            break
        if i not in keep and (line.startswith("E ") or line.startswith("> ")):
            keep.add(i)
            budget -= 1
    out_lines: list[str] = []
    previous = -1
    for i in sorted(keep):
        if previous != -1 and i != previous + 1:
            out_lines.append(f"[... {i - previous - 1} lines omitted ...]")
        out_lines.append(lines[i])
        previous = i
    out = "\n".join(out_lines)
    if len(out) > max_chars:
        out = out[: max_chars // 3] + "\n[... omitted ...]\n" + out[-(max_chars * 2 // 3):]
    return out


def truncate_output(text: str, max_lines: int = MAX_LINES, max_chars: int = MAX_CHARS) -> str:
    return clip_failure_output(text, max_lines, max_chars)


def _docker(*args: str, timeout: int = 60, check: bool = True) -> subprocess.CompletedProcess:
    try:
        p = subprocess.run(
            ["docker", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError as e:
        raise SandboxError("docker was not found on PATH") from e
    except subprocess.TimeoutExpired as e:
        raise SandboxError(f"docker {args[0]} timed out after {timeout}s") from e
    if check and p.returncode != 0:
        raise SandboxError(f"docker {' '.join(args[:2])} failed: {p.stderr.strip()}")
    return p


def docker_available() -> bool:
    try:
        return _docker("info", timeout=20, check=False).returncode == 0
    except SandboxError:
        return False


def image_for_python(python_image: str) -> str:
    if python_image == DEFAULT_PYTHON_IMAGE:
        return IMAGE
    tag = re.sub(r"[^a-z0-9]+", "-", python_image.lower()).strip("-")
    return f"repodoctor-sandbox:{tag}"


def image_exists(image: str = IMAGE) -> bool:
    return _docker("image", "inspect", image, check=False).returncode == 0


def ensure_image(
    rebuild: bool = False,
    *,
    image: str = IMAGE,
    python_image: str = DEFAULT_PYTHON_IMAGE,
) -> None:
    if not rebuild and image_exists(image):
        return
    if not _DOCKERFILE.is_file():
        raise SandboxError(f"Dockerfile not found: {_DOCKERFILE}")
    _docker(
        "build", "-t", image, "--build-arg", f"PYTHON_IMAGE={python_image}",
        "-f", str(_DOCKERFILE), str(_DOCKERFILE.parent),
        timeout=BUILD_TIMEOUT_S,
    )


def _container_state(name: str) -> str:
    p = _docker(
        "inspect", "-f",
        "status={{.State.Status}} exit_code={{.State.ExitCode}} "
        "oom_killed={{.State.OOMKilled}}",
        name, check=False,
    )
    return p.stdout.strip() or p.stderr.strip() or "unknown"


def build_install_commands(root: Path, info: ProjectInfo) -> list[str]:
    """Shell commands that install the project and its test dependencies."""
    cmds = []
    if info.install_packages:
        packages = " ".join(shlex.quote(p) for p in info.install_packages)
        cmds.append(f"pip install {packages}")
    cmds += [f"pip install -r {shlex.quote(r)}" for r in info.requirement_files]
    if any((root / f).is_file() for f in ("pyproject.toml", "setup.py", "setup.cfg")):
        target = "." + (f"[{','.join(info.extras)}]" if info.extras else "")
        isolation = " --no-build-isolation" if info.no_build_isolation else ""
        cmds.append(f"pip install{isolation} -e {shlex.quote(target)}")
    cmds += [f"pip install --group {shlex.quote(g)}" for g in info.dependency_groups]
    cmds.append("pip install pytest")  # no-op if already installed
    return cmds


class Sandbox:
    def __init__(
        self,
        workdir: Path,
        *,
        memory: str = "2g",
        cpus: float = 2.0,
        image: str | None = None,
        python_image: str = DEFAULT_PYTHON_IMAGE,
    ) -> None:
        self.workdir = workdir.resolve()
        self.memory = memory
        self.cpus = cpus
        self.python_image = python_image
        self.image = image or image_for_python(python_image)
        self.name: str | None = None
        self.deadline_monotonic: float | None = None

    def __enter__(self) -> "Sandbox":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.destroy()

    def start(self) -> None:
        if "," in str(self.workdir):
            raise SandboxError("workdir path must not contain commas")
        if self.image == IMAGE and self.python_image == DEFAULT_PYTHON_IMAGE:
            ensure_image()
        else:
            ensure_image(image=self.image, python_image=self.python_image)
        self.name = f"repodoctor-{uuid.uuid4().hex[:8]}"
        _docker(
            "run", "-d", "--init", "--name", self.name,
            "--memory", self.memory,
            "--cpus", str(self.cpus),
            "--pids-limit", "512",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--mount", f"type=bind,source={self.workdir},target=/work",
            "--mount", f"type=volume,source={PIP_CACHE_VOLUME},target=/root/.cache/pip",
            "-w", "/work",
            self.image, "sleep", "infinity",
        )

    def _require_running(self) -> None:
        if not self.name:
            raise SandboxError("sandbox is not started")
        p = _docker("inspect", "-f", "{{.State.Running}}", self.name, check=False)
        if p.stdout.strip() != "true":
            raise SandboxError(
                f"container {self.name} is not running ({_container_state(self.name)})"
            )

    def run(self, cmd: str, timeout: int) -> ExecResult:
        started = time.monotonic()
        if self.deadline_monotonic is not None:
            remaining = self.deadline_monotonic - started
            if remaining <= 0:
                return ExecResult(
                    124, "[per-instance time budget exhausted]", True, 0.0
                )
            timeout = min(timeout, max(1, int(remaining + 0.999)))
        self._require_running()
        try:
            host_timeout = timeout + 30
            if self.deadline_monotonic is not None:
                host_timeout = min(
                    host_timeout,
                    max(1, int(self.deadline_monotonic - time.monotonic() + 5)),
                )
            p = subprocess.run(
                ["docker", "exec", self.name, "timeout", "-k", "5", str(timeout),
                 "bash", "-c", cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=host_timeout,   # host-side backstop
            )
        except FileNotFoundError as e:
            raise SandboxError("docker was not found on PATH") from e
        except subprocess.TimeoutExpired:
            _docker("kill", self.name, check=False)
            return ExecResult(-1, "[host-side timeout: container killed]", True,
                              time.monotonic() - started)
        if p.returncode != 0 and p.stdout.startswith("Error response from daemon"):
            raise SandboxError(p.stdout.strip())  # docker itself failed, not the command
        # 124 = `timeout` fired; 137 = it had to SIGKILL (could also be an OOM kill)
        return ExecResult(
            exit_code=p.returncode,
            output=truncate_output(p.stdout),
            timed_out=p.returncode in (124, 137),
            duration_s=time.monotonic() - started,
        )

    def read_text(self, path: str) -> str | None:
        """Untruncated file read from inside the container (None if missing)."""
        self._require_running()
        p = _docker("exec", self.name or "", "cat", path, check=False)
        return p.stdout if p.returncode == 0 else None

    def install(
        self, info: ProjectInfo, *, timeout: int | None = None, attempts: int = 2
    ) -> ExecResult:
        timeout = info.install_timeout_s if timeout is None else timeout
        env = "".join(f"export {k}={shlex.quote(v)}; " for k, v in info.install_env.items())
        if info.build_constraints:
            constraints_file = "/tmp/repodoctor-build-constraints.txt"
            env += f"rm -f {constraints_file}; "
            env += "".join(
                f"printf '%s\\n' {shlex.quote(c)} >> {constraints_file}; "
                for c in info.build_constraints
            )
            # PIP_BUILD_CONSTRAINT is supported by current pip; PIP_CONSTRAINT keeps
            # the same pin effective with older pip versions used in some repos.
            env += f"export PIP_BUILD_CONSTRAINT={constraints_file}; "
            env += f"export PIP_CONSTRAINT={constraints_file}; "
        cmd = PIP_ENV + env + " && ".join(build_install_commands(self.workdir, info))
        result = self.run(cmd, timeout)
        for _ in range(attempts - 1):   # a stalled download is usually transient: retry
            if result.ok or not result.timed_out:
                return result
            result = self.run(cmd, timeout)
        return result

    def lock_network(self) -> None:
        """Cut the container off from the network. Call after install."""
        _docker("network", "disconnect", "bridge", self.name or "")

    def run_tests(
        self, info: ProjectInfo, args: list[str] | None = None, timeout: int = 300
    ) -> ExecResult:
        """Plain run: raw (truncated) output only."""
        cmd = " ".join(shlex.quote(a) for a in [*info.test_command, *(args or [])])
        return self.run(cmd, timeout)

    def _run_junit(
        self, info: ProjectInfo, args: list[str] | None, timeout: int
    ) -> tuple[ExecResult, str | None]:
        argv = [*info.test_command, f"--junitxml={JUNIT_PATH}", *(args or [])]
        cmd = f"rm -f {JUNIT_PATH}; " + " ".join(shlex.quote(a) for a in argv)
        result = self.run(cmd, timeout)
        return result, self.read_text(JUNIT_PATH)

    def run_suite(
        self, info: ProjectInfo, args: list[str] | None = None, timeout: int = 300
    ) -> tuple[ExecResult, SuiteReport | None]:
        """Run tests; the report is None if pytest produced none (crash, timeout)."""
        result, xml = self._run_junit(info, args, timeout)
        try:
            return result, (parse_junit(xml) if xml else None)
        except ValueError:
            return result, None

    def run_outcomes(
        self, info: ProjectInfo, args: list[str] | None = None, timeout: int = 300
    ) -> tuple[ExecResult, dict[str, str] | None]:
        """Run tests; returns test id -> outcome (None if pytest produced no report)."""
        result, xml = self._run_junit(info, args, timeout)
        try:
            return result, (parse_outcomes(xml) if xml else None)
        except ValueError:
            return result, None

    def time_test_files(self, info: ProjectInfo, per_file_timeout: int = 90):
        """Yield (path, seconds, status, last_line) for every test module, run separately.

        last_line is the last line pytest printed; for a timeout it names the test that hung."""
        listing = self.run("find . -name 'test_*.py' -not -path './.git/*' | sort", 30)
        for raw in listing.output.splitlines():
            if not raw.endswith(".py"):
                continue
            path = raw.removeprefix("./")
            cmd = " ".join(shlex.quote(a) for a in [*info.test_command, "-vv", path])
            r = self.run(cmd, per_file_timeout)
            status = "TIMEOUT" if r.timed_out else ("ok" if r.ok else f"exit {r.exit_code}")
            lines = r.output.strip().splitlines()
            yield path, r.duration_s, status, (lines[-1] if r.timed_out and lines else "")

    def destroy(self) -> None:
        if self.name:
            _docker("rm", "-f", self.name, check=False)
            self.name = None
