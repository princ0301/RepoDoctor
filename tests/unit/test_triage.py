from datetime import UTC, datetime

import httpx

from repodoctor.tools.github import (
    IssueData,
    LinkedPR,
    RepoInfo,
    github_client,
    linked_pull_requests,
)
from repodoctor.tools.issue_ref import IssueRef
from repodoctor.tools.triage import (
    activity_findings,
    notice_findings,
    policy_findings,
    repo_level,
    run_triage,
    triage_issue,
    triage_links,
    triage_repo,
    scan_repo,
    ai_thread_findings,
    scan_text,
    policy_candidates,
)

NOW = datetime(2026, 11, 10, tzinfo=UTC)
REF = IssueRef("o", "r", 5)
GOOD_BODY = "Repro:\n```python\nf()\n```\nIt crashes, and this description is long enough."


def issue(**over) -> IssueData:
    base = dict(
        url="https://github.com/o/r/issues/5", title="Bug", body=GOOD_BODY, state="open",
        labels=["bug"], assignees=[], comments=[], is_pull_request=False,
        created_at="2026-10-01T00:00:00Z", updated_at="2026-11-01T00:00:00Z",
    )
    return IssueData(**{**base, **over})


def codes(report) -> set[str]:
    return {f.code for f in report.findings}


def test_a_clean_bug_report_passes():
    r = triage_issue(issue(), [], me="me", now=NOW)
    assert r.verdict == "ok" and {"has_code_sample", "helpful_label"} <= codes(r)


def test_closed_issues_and_pull_requests_are_skipped():
    assert "not_open" in codes(triage_issue(issue(state="closed"), [], me="me", now=NOW))
    assert "is_pull_request" in codes(
        triage_issue(issue(is_pull_request=True), [], me="me", now=NOW)
    )


def test_assignment_to_someone_else_is_a_skip_but_to_me_is_not():
    assert triage_issue(issue(assignees=["bob"]), [], me="me", now=NOW).verdict == "skip"
    assert triage_issue(issue(assignees=["Me"]), [], me="me", now=NOW).verdict == "ok"


def test_labels():
    assert triage_issue(issue(labels=["Status: Wontfix"]), [], me="me", now=NOW).verdict == "skip"
    assert "feature_label" in codes(triage_issue(issue(labels=["enhancement"]), [], me="me", now=NOW))


def test_missing_code_sample_and_short_text_warn():
    r = triage_issue(issue(body="it breaks"), [], me="me", now=NOW)
    assert {"no_code_sample", "short_description"} <= codes(r) and r.verdict == "warn"


def test_stale_issues_warn():
    r = triage_issue(issue(updated_at="2024-01-01T00:00:00Z"), [], me="me", now=NOW)
    assert "stale" in codes(r)


def test_comments_claiming_the_issue_warn_but_my_own_do_not():
    claim = ("bob", "I'll work on this one")
    assert "claimed" in codes(triage_issue(issue(), [claim], me="me", now=NOW))
    assert "claimed" not in codes(triage_issue(issue(), [("me", claim[1])], me="me", now=NOW))


def test_discouraging_comments_warn():
    r = triage_issue(issue(), [("maint", "We won't fix this.")], me="me", now=NOW)
    assert "discouraged" in codes(r)


def test_linked_pull_requests():
    def pr(state, merged=False, closes=False):
        return LinkedPR(9, state, merged, closes, "u")

    assert triage_links([pr("open", closes=True)]).verdict == "skip"
    assert triage_links([pr("open")]).verdict == "warn"
    assert triage_links([pr("closed", merged=True)]).verdict == "warn"
    assert triage_links([pr("closed")]).verdict == "ok"


def test_unusable_repositories_are_skipped():
    assert triage_repo(RepoInfo("main", True, False, False)).verdict == "skip"
    assert triage_repo(RepoInfo("main", False, False, False)).verdict == "ok"


def test_policy_findings_distinguish_a_ban_from_a_mention():
    ban = ["CONTRIBUTING.md:2: AI-generated contributions are not accepted."]
    mention = ["CONTRIBUTING.md:2: You may use AI tools if you disclose it."]
    assert policy_findings(ban)[0].level == "skip"
    assert policy_findings(mention)[0].level == "warn"
    assert policy_findings([]) == []


def mock_client(routes: dict, texts: dict | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in routes:
            return httpx.Response(200, json=routes[path])
        if texts and path in texts:
            return httpx.Response(200, text=texts[path])
        return httpx.Response(404, json={})

    return github_client("", transport=httpx.MockTransport(handler))


def issue_routes(**over) -> dict:
    body = {
        "title": "Bug", "body": GOOD_BODY + " " * 100, "state": "open", "html_url": "u",
        "labels": [{"name": "bug"}], "assignees": [], "created_at": "2026-10-01T00:00:00Z",
        "updated_at": "2026-11-01T00:00:00Z", **over,
    }
    return {
        "/repos/o/r/issues/5": body,
        "/repos/o/r/issues/5/comments": [],
        "/repos/o/r/issues/5/timeline": [],
        "/repos/o/r": {"default_branch": "main", "archived": False, "disabled": False,
                       "private": False},
    }


def test_linked_pull_requests_reads_state_and_closing_keywords():
    routes = {
        "/repos/o/r/issues/5/timeline": [{
            "event": "cross-referenced",
            "source": {"issue": {
                "number": 9, "repository_url": "https://api.github.com/repos/o/r",
                "pull_request": {"url": "x"},
            }},
        }],
        "/repos/o/r/pulls/9": {"state": "open", "merged": False, "body": "Fixes #5",
                               "html_url": "u9"},
    }
    assert linked_pull_requests(mock_client(routes), REF) == [LinkedPR(9, "open", False, True, "u9")]


def test_run_triage_stops_early_for_closed_issues():
    result = run_triage(mock_client(issue_routes(state="closed")), REF, me="me", now=NOW)
    assert result.report.verdict == "skip" and result.policy_hits == []


def test_run_triage_blocks_a_repo_whose_docs_ban_ai():
    texts = {"/repos/o/r/contents/CONTRIBUTING.md": "Be kind.\nAI-generated PRs are not accepted.\n"}
    result = run_triage(mock_client(issue_routes(), texts), REF, me="me", now=NOW)
    assert result.report.verdict == "skip"
    assert "policy_blocks_ai" in codes(result.report)
    assert result.policy_hits == ["CONTRIBUTING.md:2: AI-generated PRs are not accepted."]


def test_run_triage_passes_a_clean_issue():
    texts = {"/repos/o/r/contents/CONTRIBUTING.md": "Be kind.\nRun the tests.\n"}
    result = run_triage(mock_client(issue_routes(), texts), REF, me="me", now=NOW)
    assert result.report.verdict == "ok" and result.repo.default_branch == "main"

def test_the_claim_finding_quotes_the_comment():
    r = triage_issue(issue(), [("bob", "Sure, I'll work on this one soon")], me="me", now=NOW)
    (f,) = [f for f in r.findings if f.code == "claimed"]
    assert "bob" in f.message and "work on this" in f.message


def list_item(number: int, **over) -> dict:
    d = {
        "number": number, "title": f"Issue {number}", "body": GOOD_BODY, "state": "open",
        "html_url": f"u{number}", "labels": [{"name": "bug"}], "assignees": [],
        "created_at": "2026-10-01T00:00:00Z", "updated_at": "2026-11-01T00:00:00Z",
    }
    return {**d, **over}


def scan_routes(items: list[dict], **repo) -> dict:
    routes = {
        "/repos/o/r": {"default_branch": "main", "archived": False, "disabled": False,
                       "private": False, **repo},
        "/repos/o/r/issues": items,
    }
    for item in items:
        routes[f"/repos/o/r/issues/{item['number']}/comments"] = []
        routes[f"/repos/o/r/issues/{item['number']}/timeline"] = []
    return routes


def test_scan_ranks_clean_issues_first_and_leaves_out_pull_requests():
    items = [
        list_item(1, body="short"), list_item(2), list_item(3, pull_request={"url": "x"}),
    ]
    result = scan_repo(mock_client(scan_routes(items)), "o/r", me="me", now=NOW)
    assert [(r.number, r.verdict) for r in result.rows] == [(2, "ok"), (1, "warn")]


def test_scan_skips_issues_that_already_have_an_open_fixing_pr():
    routes = scan_routes([list_item(2)])
    routes["/repos/o/r/issues/2/timeline"] = [{
        "event": "cross-referenced",
        "source": {"issue": {"number": 9, "pull_request": {"url": "x"},
                             "repository_url": "https://api.github.com/repos/o/r"}},
    }]
    routes["/repos/o/r/pulls/9"] = {"state": "open", "merged": False, "body": "Fixes #2",
                                    "html_url": "u9"}
    (row,) = scan_repo(mock_client(routes), "o/r", me="me", now=NOW).rows
    assert row.verdict == "skip" and "Open PR #9" in row.notes[0]


def test_triage_names_the_policy_files_it_read_when_it_finds_nothing():
    texts = {"/repos/o/r/contents/CONTRIBUTING.md": "Be kind.\nRun the tests.\n"}
    level = repo_level(mock_client(scan_routes([list_item(1)]), texts), "o/r", NOW)
    (f,) = [f for f in level.report.findings if f.code == "policy_read"]
    assert f.level == "info" and "CONTRIBUTING.md (24 chars)" in f.message


def test_scan_stops_for_an_archived_repository():
    result = scan_repo(mock_client(scan_routes([list_item(1)], archived=True)), "o/r", now=NOW)
    assert result.repo_report.verdict == "skip" and result.rows == []


def test_scan_stops_when_the_docs_ban_ai():
    texts = {"/repos/o/r/contents/CONTRIBUTING.md": "AI-generated PRs are not accepted.\n"}
    result = scan_repo(mock_client(scan_routes([list_item(1)]), texts), "o/r", now=NOW)
    assert result.repo_report.verdict == "skip" and result.rows == []

def test_ai_thread_titles_are_found_but_user_agent_is_not():
    threads = [
        (512, "Low quality duplicate PRs caused by agent projects that name Humanize", False),
        (3271, "deprecate `UserAgent`", False),
        (7, "Handle the user agent header", True),
        (8, "Fix typo in docs", True),
    ]
    hits, findings = ai_thread_findings(threads)
    assert hits == ["#512 Low quality duplicate PRs caused by agent projects that name Humanize"]
    assert findings[0].level == "warn" and findings[0].code == "ai_threads"


def test_scan_marks_issues_a_maintainer_filed_or_answered():
    items = [list_item(1), list_item(2, author_association="MEMBER"), list_item(3)]
    routes = scan_routes(items)
    routes["/repos/o/r/issues/3/comments"] = [
        {"user": {"login": "m"}, "body": "Confirmed, thanks.", "author_association": "COLLABORATOR"}
    ]
    rows = {r.number: r.maintainer for r in scan_repo(mock_client(routes), "o/r", now=NOW).rows}
    assert rows == {1: False, 2: True, 3: True}


def test_threads_marked_as_rejected_ai_block_the_project():
    threads = [(n, f"[rejected AI] bug {n}", False) for n in (1, 2, 3)] + [(9, "Fix typo", True)]
    hits, findings = ai_thread_findings(threads)
    assert (findings[0].level, findings[0].code) == ("skip", "maintainers_reject_ai")
    assert len(hits) == 3
    two = ai_thread_findings([(1, "[rejected AI] x", False), (2, "AI junk", True)])[1][0]
    assert two.level == "warn"


def test_run_triage_reports_threads_about_agents():
    routes = {**issue_routes(), "/repos/o/r/issues": [
        {"number": 512, "title": "Low quality duplicate PRs caused by agent projects"},
    ]}
    result = run_triage(mock_client(routes), REF, me="me", now=NOW)
    assert result.ai_threads == ["#512 Low quality duplicate PRs caused by agent projects"]
    assert "ai_threads" in codes(result.report)


def test_an_end_of_maintenance_notice_blocks_the_project():
    texts = {"CHANGELOG": "Release 1.0\n\nEnd of Maintenance\n\nNo further releases are planned.\n"}
    (f,) = notice_findings(texts)
    assert (f.level, f.code) == ("skip", "maintenance_ended") and "CHANGELOG" in f.message


def test_a_call_for_maintainers_is_only_a_warning():
    (f,) = notice_findings({"README.md": "This project is looking for new maintainers.\n"})
    assert (f.level, f.code) == ("warn", "maintenance_notice")
    assert notice_findings({"README.md": "A fast parser.\n"}) == []


def test_activity_counts_recent_merges_and_warns_when_there_are_none():
    pulls = [
        {"merged_at": "2026-11-05T00:00:00Z", "created_at": "2026-11-04T12:00:00Z"},
        {"merged_at": None, "created_at": "2026-11-01T00:00:00Z"},
        {"merged_at": "2025-01-01T00:00:00Z", "created_at": "2024-12-30T00:00:00Z"},
    ]
    repo = RepoInfo("main", False, False, False, pushed_at="2026-11-05T00:00:00Z")
    found, stats = activity_findings(pulls, repo, NOW)
    assert stats == {"merged_recent": 1, "median_hours_to_merge": 12}
    assert found[0].code == "activity"
    found, stats = activity_findings(pulls[2:], repo, NOW)
    assert stats["merged_recent"] == 0 and found[0].code == "inactive"
    assert "2026-11-05" in found[0].message


def test_a_notice_against_unsupervised_agents_is_a_warning_not_a_ban():
    hits = ["pull_request_template.md:6: **Unsupervised agentic contributions are not accepted.**"]
    (f,) = policy_findings(hits)
    assert (f.level, f.code) == ("warn", "policy_restricts_unsupervised_ai")
    ban = ["CONTRIBUTING.md:2: AI-generated contributions are not accepted."]
    assert policy_findings(ban)[0].level == "skip"


def test_run_triage_skips_a_project_that_ended_maintenance():
    texts = {"/repos/o/r/contents/CHANGELOG": "Release 1.0\n\nEnd of Maintenance\n\nNo further releases.\n"}
    result = run_triage(mock_client(issue_routes(), texts), REF, me="me", now=NOW)
    assert result.report.verdict == "skip" and "maintenance_ended" in codes(result.report)


def test_scan_stops_for_a_project_that_ended_maintenance():
    texts = {"/repos/o/r/contents/README.md": "# lib\n\nThis project is no longer maintained.\n"}
    result = scan_repo(mock_client(scan_routes([list_item(1)]), texts), "o/r", now=NOW)
    assert result.repo_report.verdict == "skip" and result.rows == []

def test_a_policy_against_code_agents_blocks_the_project():
    hits = ["CONTRIBUTING.md:12: > **we ask that new users do not submit pure code agent PRs** at this time."]
    (f,) = policy_findings(hits)
    assert (f.level, f.code) == ("skip", "policy_blocks_ai")
    probably = ["PR_TEMPLATE.md:3: PRs that appear to be agent-written will probably be closed without review"]
    assert policy_findings(probably)[0].level == "skip"


def test_policy_scan_recognises_agent_wording():
    text = (
        "Intro\nWe ask that new users do not submit pure code agent PRs.\n"
        "PRs that look agent-written will probably be closed.\nPlain line.\n"
    )
    hits = scan_text("CONTRIBUTING.md", text)
    assert [h.split(": ", 1)[0] for h in hits] == ["CONTRIBUTING.md:2", "CONTRIBUTING.md:3"]

def test_a_line_about_co_authored_by_trailers_does_not_block_the_project():
    (f,) = policy_findings(["AI_POLICY.md:14: >   No LLM bots in `Co-authored-by:`s."])
    assert (f.level, f.code) == ("warn", "policy_mentions_ai")

def test_policy_files_are_discovered_anywhere_in_the_tree():
    tree = {"tree": [
        {"path": "docs/source/en/contributing.md", "type": "blob"},
        {"path": "docs/source/ja/contributing.md", "type": "blob"},
        {"path": "docs/source/en/llm_tutorial.md", "type": "blob"},
        {"path": "AGENTS.md", "type": "blob"},
        {"path": "CONTRIBUTING.md", "type": "blob"},        # already in the fixed list
        {"path": "src/contributing.py", "type": "blob"},
        {"path": "tests/contributing.md", "type": "blob"},
        {"path": "docs", "type": "tree"},
    ]}
    found = policy_candidates(mock_client({"/repos/o/r/git/trees/main": tree}), "o/r", "main")
    assert found == ["AGENTS.md", "docs/source/en/contributing.md"]


def test_triage_finds_a_policy_kept_in_the_docs_folder():
    routes = scan_routes([list_item(1)])
    routes["/repos/o/r/git/trees/main"] = {
        "tree": [{"path": "docs/source/en/contributing.md", "type": "blob"}]
    }
    texts = {"/repos/o/r/contents/docs/source/en/contributing.md": (
        "# Contributing\n\nWe ask that first-time contributors do not use code agents to create PRs.\n"
        "PRs that appear agent-written will probably be closed.\n"
    )}
    level = repo_level(mock_client(routes, texts), "o/r", NOW)
    assert any(h.startswith("docs/source/en/contributing.md:3") for h in level.policy_hits)
    assert level.report.verdict == "skip"

def test_a_project_with_no_readable_policy_file_is_a_warning_not_an_ok():
    level = repo_level(mock_client(scan_routes([list_item(1)])), "o/r", NOW)
    (f,) = [f for f in level.report.findings if f.code == "policy_read"]
    assert f.level == "warn" and "nothing to base an OK on" in f.message
