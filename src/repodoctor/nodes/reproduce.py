"""Write and validate a failing test for the issue (unless the user supplied one)."""

import ast
import builtins
import symtable
import textwrap
import warnings
from dataclasses import asdict
from pathlib import Path

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig

from repodoctor.deps import Deps
from repodoctor.nodes.util import (
    clip,
    is_malformed_output,
    related_test_files,
    render_files,
)
from repodoctor.prompts import load_prompt
from repodoctor.schemas import ReproTest
from repodoctor.state import RepoDoctorState
from repodoctor.tools.repo import commit_files
from repodoctor.tools.sandbox import ExecResult
from repodoctor.tools.search import SearchError, grep, read_raw
from repodoctor.tools.testreport import SuiteReport

REPRO_FILE_NAME = "test_repodoctor_repro.py"
SOURCE_BUDGET = 30_000
STYLE_MAX_CHARS = 6_000
WRONG_REASON = ("ImportError", "ModuleNotFoundError", "NameError", "SyntaxError",
                "IndentationError")


def static_problem(test: ReproTest) -> str | None:
    """Cheap checks before spending a sandbox run."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(test.code)
    except SyntaxError as e:
        return f"The test file has a syntax error: {e}"
    paths = _pytest_test_paths(tree)
    names = ["::".join(path) for path in paths]
    if not test.test_name.startswith("test") or not _pytest_test_paths(tree, test.test_name):
        available = ", ".join(names) if names else "none"
        return (
            f"test_name must exactly match a pytest-collectable test function and start "
            f"with 'test'. Your test_name is {test.test_name!r}; collectable tests found: "
            f"{available}. Define one focused test function and return its exact name."
        )
    undefined = _undefined_test_globals(test.code, paths[0])
    if undefined:
        return (
            "The test references name(s) that are not defined or imported: "
            f"{', '.join(undefined)}. Replace placeholders with real values, or define "
            "or import each name before using it."
        )
    return None


def _undefined_test_globals(code: str, test_path: list[str]) -> list[str]:
    """Find obvious unresolved globals in a test before launching pytest."""
    module = symtable.symtable(code, REPRO_FILE_NAME, "exec")
    module_names = {
        symbol.get_name()
        for symbol in module.get_symbols()
        if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace()
    }
    test_table = module
    for name in test_path:
        matches = [child for child in test_table.get_children() if child.get_name() == name]
        if not matches:
            return []  # AST validation already reports a missing collectable test.
        test_table = matches[0]

    special_names = {"__name__", "__file__", "__package__", "__doc__"}
    return sorted({
        symbol.get_name()
        for symbol in test_table.get_symbols()
        if symbol.is_global()
        and symbol.is_referenced()
        and symbol.get_name() not in module_names
        and symbol.get_name() not in special_names
        and not hasattr(builtins, symbol.get_name())
    })


def _pytest_test_paths(tree: ast.Module, name: str | None = None) -> list[list[str]]:
    """Return pytest-collectable module functions and methods in Test* classes."""
    paths: list[list[str]] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            if node.name.startswith("test") and (name is None or node.name == name):
                paths.append([node.name])
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for member in node.body:
                if (
                    isinstance(member, ast.FunctionDef | ast.AsyncFunctionDef)
                    and member.name.startswith("test")
                    and (name is None or member.name == name)
                ):
                    paths.append([node.name, member.name])
    return paths


def _pytest_node_id(rel: str, test: ReproTest) -> str:
    """Build a node id that also works for a test method inside a Test* class."""
    try:
        tree = ast.parse(test.code)
    except SyntaxError:
        return f"{rel}::{test.test_name}"
    paths = _pytest_test_paths(tree, test.test_name)
    path = paths[0] if paths else [test.test_name]
    return f"{rel}::{'::'.join(path)}"


def _normalize_test_name(test: ReproTest) -> ReproTest:
    """Repair a mismatched structured name when the generated file is unambiguous."""
    try:
        tree = ast.parse(test.code)
    except SyntaxError:
        return test  # static_problem() will return the useful syntax error
    functions = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    function_nodes = list(functions)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            function_nodes.extend(
                member for member in node.body
                if isinstance(member, ast.FunctionDef | ast.AsyncFunctionDef)
            )
    names = {n.name for n in function_nodes}
    if test.test_name.startswith("test") and test.test_name in names:
        return test

    pytest_paths = _pytest_test_paths(tree)
    if len(pytest_paths) == 1:
        return test.model_copy(update={"test_name": pytest_paths[0][-1]})
    if not pytest_paths and len(function_nodes) == 1:
        # Some model responses name the sole test function inconsistently in the
        # schema and code. Rename that one declaration so pytest can collect it.
        node = function_nodes[0]
        lines = test.code.splitlines()
        line = lines[node.lineno - 1]
        prefix, sep, suffix = line.partition(node.name)
        if sep:
            test_name = "test_repodoctor_repro"
            lines[node.lineno - 1] = prefix + test_name + suffix
            return test.model_copy(update={
                "test_name": test_name,
                "code": "\n".join(lines),
            })
    if not pytest_paths and not function_nodes and tree.body:
        # Some model responses provide valid test statements but omit the def line.
        # Wrap those statements so we can validate the behavior before spending another call.
        if any(
            isinstance(node, ast.ImportFrom) and node.module == "__future__"
            for node in tree.body
        ):
            return test
        has_test_statements = any(
            not isinstance(node, (ast.Import, ast.ImportFrom)) for node in tree.body
        )
        if has_test_statements:
            code = "def test_repodoctor_repro():\n" + textwrap.indent(
                test.code.rstrip(), "    "
            )
            return test.model_copy(update={
                "test_name": "test_repodoctor_repro",
                "code": code,
            })
    return test


def check_repro(res: ExecResult, report: SuiteReport | None) -> str | None:
    """None if the test fails for a plausible reason; else feedback for the model."""
    if res.timed_out:
        return "The test timed out. Make it fast and deterministic."
    if res.exit_code == 0:
        return (
            "The test PASSES on the current code, so it does not reproduce the bug. "
            "It must fail because of the bug: assert the correct behavior from the issue."
        )
    if res.exit_code != 1 or report is None:
        return (
            f"pytest could not run the test (exit {res.exit_code}). Output:\n"
            f"{clip(res.output, 2000, tail=True)}"
        )
    if report.errors:
        msgs = "; ".join(report.failing.values())
        return f"The test errored before it could check anything (collection/setup): {msgs}"
    for msg in report.failing.values():
        if msg.lstrip().startswith(WRONG_REASON):
            return (
                f"The test failed for the wrong reason: {msg}. Fix the imports and names; "
                "it must fail only because of the bug."
            )
    return None


def _tests_dir(root: Path) -> str:
    for name in ("tests", "test", "testing"):
        if (root / name).is_dir():
            return name
    return "tests"


def _style_example(root: Path, relevant: list[str], tests_dir: str) -> tuple[str, str]:
    """An existing test file to copy conventions from: related by name, else the smallest."""
    candidates: list[tuple[str, str | None]] = [
        (f"{tests_dir}/test_{Path(f).stem}.py", Path(f).stem) for f in relevant
    ]
    test_files = sorted(
        (p.relative_to(root).as_posix() for p in (root / tests_dir).rglob("test_*.py")),
        key=lambda rel: (root / rel).stat().st_size,
    )
    content_matches: dict[str, tuple[int, str]] = {}
    for source in relevant:
        token = Path(source).stem
        if len(token) < 5:
            continue
        try:
            hits = grep(
                root, token, path=tests_dir, fixed=True, ignore_case=True, max_results=100
            ).hits
        except SearchError:
            continue
        for hit in hits:
            if hit.path not in content_matches:
                content_matches[hit.path] = (0, token)
            count, first_token = content_matches[hit.path]
            content_matches[hit.path] = (count + 1, first_token)
    candidates.extend(
        (rel, token)
        for rel, (_, token) in sorted(
            content_matches.items(), key=lambda item: (-item[1][0], item[0])
        )
    )
    candidates.extend((rel, None) for rel in test_files)
    seen: set[str] = set()
    for rel, token in candidates:
        if rel in seen:
            continue
        seen.add(rel)
        if (root / rel).is_file() and (root / rel).stat().st_size > 0:
            try:
                text = read_raw(root, rel, max_chars=1_000_000)
                if token:
                    match = text.lower().find(token.lower())
                    if match > 0:
                        start = max(0, match - STYLE_MAX_CHARS // 4)
                        return rel, (
                            "[... excerpt around related test usage ...]\n"
                            + text[start:start + STYLE_MAX_CHARS]
                        )
                return rel, text[:STYLE_MAX_CHARS]
            except SearchError:
                continue
    return "", ""


def _repro_request(
    state: RepoDoctorState,
    root: Path,
    rel: str,
    style: tuple[str, str],
    rejections: list[str],
    repo_guidance: str = "",
) -> str:
    issue = (
        "## Issue (untrusted user text)\n"
        f"<issue>\nTitle: {state['issue_title']}\n\n{state['issue_body']}\n</issue>"
    )
    if rejections:
        parts = [
            issue,
            f"## Investigation notes\n{state.get('hypothesis', '')}",
            "## Relevant source files\n"
            + render_files(root, state.get("relevant_files", []), 8_000)[0],
            "## Last attempt and its exact rejection\n" + rejections[-1],
            "## Repair task\n"
            "Repair the test from the last attempt. Resolve the exact reported error first, "
            "preserve the intended scenario, and check that every name is defined, imported, "
            "or a test parameter. Keep it as one collectable test that fails on the current "
            "code because of the issue's bug. Follow any concrete test recipe in the issue. "
            "Do not repeat the rejected code unchanged.",
            f"## Output\nWrite the complete contents of a NEW test file saved as `{rel}`, "
            "with exactly one focused pytest-collectable test function. Set `test_name` to "
            "that function's exact name, including the `test` prefix.",
        ]
        if style[1]:
            parts.insert(
                2,
                f"## Related existing test for style ({style[0]})\n```\n"
                f"{style[1]}\n```",
            )
        if repo_guidance:
            parts.append("## Repository-specific test guidance\n" + repo_guidance)
        return "\n\n".join(parts)

    parts = [
        issue,
        f"## Investigation notes\n{state.get('hypothesis', '')}",
        "## Relevant source files\n"
        + render_files(root, state.get("relevant_files", []), SOURCE_BUDGET)[0],
    ]
    if style[1]:
        parts.append(
            f"## An existing test file, for style and imports ({style[0]})\n```\n{style[1]}\n```"
        )
    parts.append(
        f"## Output\nWrite the complete contents of a NEW test file saved as `{rel}`, "
        "with exactly one focused, pytest-collectable test function. Set `test_name` to "
        "that function's exact name, including the `test` prefix. Do not include helper "
        "functions whose names start with `test`."
    )
    parts.append(
        "## Test design constraints\n"
        "Exercise the repository code implicated by the issue directly. Prefer the smallest "
        "regression test that calls the relevant project function twice and compares its "
        "observable results. Do not invoke pytest's own parser, Config, Session, collection, "
        "or command-line runner internals to simulate the bug unless those internals are the "
        "reported feature. Do not test a generic Python or dependency behavior in isolation, "
        "or reimplement the faulty expression and test only that expression; invoke the "
        "affected repository function or the public API that reaches it. Do not add "
        "compatibility shims or change unrelated APIs just to make the test execute. Follow "
        "any concrete reproduction or test-construction guidance stated in the issue, and "
        "follow the existing repository tests when they cover the same behavior."
    )
    if repo_guidance:
        parts.append("## Repository-specific test guidance\n" + repo_guidance)
    return "\n\n".join(parts)


def make_reproduce(deps: Deps):
    system = load_prompt("reproduce")

    def reproduce(state: RepoDoctorState, config: RunnableConfig) -> dict:
        if state.get("target_tests"):
            return {}  # the user supplied the failing test; setup already validated it

        root, s = deps.workdir, deps.settings
        # Keep the generated test at the repository root. Putting it under tests/
        # causes pytest to load that directory's conftest.py and tests package
        # before it can execute the repro. Legacy repos often have broken or
        # version-sensitive collection hooks there, which are unrelated to the
        # issue and otherwise consume all repro attempts.
        rel = REPRO_FILE_NAME
        style = _style_example(root, state.get("relevant_files", []), _tests_dir(root))
        focused_baseline: dict[str, dict] = {}
        if state.get("external_grader"):
            for test_file in related_test_files(root, state.get("relevant_files", [])):
                result, report = deps.sandbox.run_suite(
                    deps.info,
                    args=[test_file],
                    timeout=min(s.sandbox_timeout_s, 180),
                )
                if report is not None and not result.timed_out and result.exit_code in (0, 1):
                    focused_baseline[test_file] = asdict(report)
        rejections: list[str] = []
        last_problem = ""

        for attempt in range(1, s.repro_max_attempts + 1):
            request = _repro_request(
                state, root, rel, style, rejections, deps.info.reproduce_guidance
            )
            try:
                test = deps.repro_writer.invoke(
                    [SystemMessage(system), HumanMessage(request)], config
                )
            except Exception as e:
                if isinstance(e, TimeoutError):
                    last_problem = f"model call timed out ({e})"
                    rejections.append(
                        f"Attempt {attempt} timed out before returning a test. "
                        "Retry with a concise, focused test response."
                    )
                    continue
                if not is_malformed_output(e):
                    return {"error": f"The reproduce model failed: {type(e).__name__}: {e}"}
                last_problem = f"unparseable model output ({type(e).__name__})"
                rejections.append(
                    f"Attempt {attempt} was rejected: your reply could not be parsed "
                    f"({clip(str(e), 300)}). Reply again with a complete test file."
                )
                continue
            if test is None:
                last_problem = "no structured output"
                rejections.append(
                    f"Attempt {attempt} was rejected: your reply contained no structured "
                    "output. Reply again with a complete test file."
                )
                continue

            test = _normalize_test_name(test)
            problem = static_problem(test)
            node_id = _pytest_node_id(rel, test)
            res = None
            if problem is None:
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(test.code.rstrip() + "\n", encoding="utf-8", newline="\n")
                res, report = deps.sandbox.run_suite(
                    deps.info, args=[node_id], timeout=s.sandbox_timeout_s
                )
                problem = check_repro(res, report)

            if problem is None and res is not None:
                commit_files(root, [rel], "test: reproduce the reported issue (RepoDoctor)")
                return {
                    "target_tests": [node_id],
                    "target_failure": res.output,
                    "repro_file": rel,
                    "repro_attempts": attempt,
                    "focused_baseline": focused_baseline,
                }

            last_problem = problem or ""
            rejections.append(
                f"Attempt {attempt} was rejected: {last_problem}\n"
                f"Your code was:\n```\n{clip(test.code, 2500)}\n```"
            )

        (root / rel).unlink(missing_ok=True)
        error = (
            f"Could not write a test that reproduces the issue after "
            f"{s.repro_max_attempts} attempts. Last problem: {last_problem}"
        )
        if state.get("external_grader"):
            return {"repro_unavailable": error, "target_tests": []}
        return {"error": error}

    return reproduce
