# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Reports preserve failed/cancelled acceptance and exact-attempt evidence."""

# ruff: noqa: RUF001 -- Assertions use the report's Chinese punctuation.

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import ci_nightly_report
import pytest
import yaml


@pytest.fixture
def metadata(monkeypatch):
    run = {
        "id": 42,
        "run_attempt": 2,
        "status": "completed",
        "name": "Main",
        "html_url": "https://github.com/example/repo/actions/runs/42",
        "head_sha": "a" * 40,
        "head_branch": "test-branch",
        "event": "schedule",
        "conclusion": "failure",
        "run_started_at": "2026-11-10T18:00:00Z",
        "updated_at": "2026-11-10T18:05:00Z",
    }
    jobs = [
        {
            "id": index,
            "name": f"backend ({index})",
            "status": "completed",
            "conclusion": "success",
            "html_url": f"https://github.com/example/repo/actions/runs/42/job/{index}",
            "started_at": "2026-11-10T18:01:00Z",
            "completed_at": "2026-11-10T18:05:00Z",
            "steps": [],
        }
        for index in range(101)
    ]
    jobs[100].update(
        name="OceanBase acceptance",
        conclusion="failure",
        steps=[{"name": "Run native regressions", "conclusion": "failure"}],
    )
    artifacts = [{"id": 7, "name": "native-evidence", "expired": True, "expires_at": "2026-11-11T18:00:00Z"}]

    def api(path, *, paginate=False):
        root = "repos/example/repo/actions/runs/42"
        if path == f"{root}/attempts/2":
            return run
        if path == f"{root}/attempts/2/jobs?per_page=100" and paginate:
            return [{"total_count": len(jobs), "jobs": jobs[:100]}, {"total_count": len(jobs), "jobs": jobs[100:]}]
        if path == f"{root}/artifacts?per_page=100" and paginate:
            return [{"total_count": len(artifacts), "artifacts": artifacts}]
        pytest.fail(f"Unexpected API request: {path}")

    monkeypatch.setattr(ci_nightly_report, "api", api)
    return run, jobs, artifacts


@pytest.mark.parametrize("conclusion", ["success", "failure", "cancelled"])
@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_report_retains_source_conclusion_and_all_attempt_jobs(metadata, conclusion, event):
    run, jobs, _artifacts = metadata
    run.update(conclusion=conclusion, event=event)
    jobs[0]["conclusion"] = "skipped"
    jobs[1]["conclusion"] = "cancelled"
    report = ci_nightly_report.collect("example/repo", 42, 2)
    rendered = ci_nightly_report.render(report)
    assert report["errors"] == []
    assert len(report["jobs"]) == 101
    assert f"Main 结论：{conclusion}" in rendered
    markdown_event = event.replace("_", "\\_")
    assert f"触发方式：{markdown_event}" in rendered
    assert "2026-11-11 02:00:00" in rendered
    assert "a" * 40 in rendered
    assert "已获取 101 个任务" in rendered
    assert "OceanBase acceptance" in rendered  # Failure on page two must not disappear.
    assert "Run native regressions" in rendered
    assert "| skipped | 1 |" in rendered
    assert "| cancelled | 1 |" in rendered
    assert "/attempts/2)" in rendered
    assert "00:04:00" in rendered
    assert "已过期" in rendered
    assert "/artifacts/7)" not in rendered


def test_api_failure_saves_incomplete_report_and_exits_nonzero(tmp_path, monkeypatch, metadata):
    original = ci_nightly_report.api

    def unavailable_jobs(path, *, paginate=False):
        if "/jobs?" in path:
            raise subprocess.CalledProcessError(1, ["gh", "api"])
        return original(path, paginate=paginate)

    monkeypatch.setattr(ci_nightly_report, "api", unavailable_jobs)
    monkeypatch.setattr(
        sys, "argv", ["report", "--repo", "example/repo", "--run-id", "42", "--attempt", "2", "--output", str(tmp_path)]
    )
    assert ci_nightly_report.main() == 1
    rendered = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "Main 结论：failure" in rendered
    assert "报告数据：不完整" in rendered
    assert "没有可列出的任务" in rendered
    assert json.loads((tmp_path / "report.json").read_text())["errors"]


def test_incomplete_pagination_does_not_certify_a_partial_report(monkeypatch, metadata):
    original = ci_nightly_report.api

    def truncated(path, *, paginate=False):
        data = original(path, paginate=paginate)
        return data[:1] if "/jobs?" in path else data

    monkeypatch.setattr(ci_nightly_report, "api", truncated)
    report = ci_nightly_report.collect("example/repo", 42, 2)
    assert report["errors"]
    assert "报告数据：不完整" in ci_nightly_report.render(report)


@pytest.mark.parametrize("field,value", [("run_attempt", 3), ("status", "in_progress"), ("event", "pull_request")])
def test_report_rejects_the_wrong_source_attempt(metadata, field, value):
    metadata[0][field] = value
    report = ci_nightly_report.collect("example/repo", 42, 2)
    assert report["errors"]
    assert "Main 结论：unknown" in ci_nightly_report.render(report)


@pytest.mark.parametrize(
    "event,expected", [("schedule", True), ("workflow_dispatch", True), ("pull_request", False), ("push", False)]
)
def test_report_workflow_accepts_daily_and_manual_completions(event, expected):
    root = Path(__file__).parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/nightly-report.yml").read_text())
    assert workflow[True]["workflow_run"] == {"workflows": ["Main"], "types": ["completed"]}
    job = workflow["jobs"]["report"]
    expression = job["if"].removeprefix("${{").removesuffix("}}")
    for conclusion in ("success", "failure", "cancelled"):
        result = eval(  # noqa: S307 -- trusted checked-in expression, fixed event metadata and no builtins
            expression,
            {"__builtins__": {}},
            {
                "fromJSON": json.loads,
                "contains": lambda values, item: item in values,
                "github": SimpleNamespace(
                    event=SimpleNamespace(workflow_run=SimpleNamespace(event=event, conclusion=conclusion))
                ),
            },
        )
        assert result is expected
    assert workflow["permissions"] == {"actions": "read", "contents": "read", "issues": "write"}
    assert job["concurrency"]["cancel-in-progress"] is False
    assert job["concurrency"]["queue"] == "max"
    assert "nightly-ci-report-schedule" in job["concurrency"]["group"]
    assert "github.event.workflow_run.event == 'schedule'" in job["concurrency"]["group"]
    checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert "ref" not in checkout["with"]  # Never execute the manually selected branch's report code.
    sync_step = next(step for step in job["steps"] if "--sync-issue" in step.get("run", ""))
    assert "github.event.workflow_run.event == 'schedule'" in sync_step["if"]


_BOT_USER = {"login": ci_nightly_report.TRACKER_BOT_LOGIN, "type": "Bot"}


def _make_report(
    *,
    event: str = "schedule",
    conclusion: str = "failure",
    run_id: int = 42,
    attempt: int = 1,
    started_at: str = "2026-12-20T18:00:00Z",
    errors: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "repository": "example/repo",
        "run_id": run_id,
        "attempt": attempt,
        "run": {
            "html_url": f"https://github.com/example/repo/actions/runs/{run_id}",
            "head_sha": "a" * 40,
            "head_branch": "master",
            "event": event,
            "conclusion": conclusion,
            "run_started_at": started_at,
            "updated_at": started_at,
        },
        "jobs": [
            {
                "id": 1,
                "name": "tests (3.12, unit)",
                "status": "completed",
                "conclusion": "success",
                "html_url": f"https://github.com/example/repo/actions/runs/{run_id}/job/1",
                "started_at": started_at,
                "completed_at": started_at,
                "steps": [],
            },
            {
                "id": 2,
                "name": "OceanBase acceptance",
                "status": "completed",
                "conclusion": "success" if conclusion == "success" else "failure",
                "html_url": f"https://github.com/example/repo/actions/runs/{run_id}/job/2",
                "started_at": started_at,
                "completed_at": started_at,
                "steps": []
                if conclusion == "success"
                else [{"name": "Run native regressions", "conclusion": "failure"}],
            },
        ],
        "artifacts": [],
        "errors": list(errors or []),
    }


def test_sync_nightly_issue_creates_date_titled_tracker_on_first_failure(monkeypatch):
    writes: list[tuple[str, str, dict[str, Any]]] = []

    def fake_api(path, *, paginate=False):
        if "/issues?state=open" in path:
            assert paginate
            return [[{"number": 99, "body": "Manual issue without tracker marker"}]]
        if "/issues?state=closed" in path:
            assert not paginate
            return [{"number": 98, "body": "Manual closed issue without tracker marker"}]
        if "/actions/workflows/master.yml/runs" in path:
            assert not paginate
            return {"workflow_runs": []}
        pytest.fail(f"Unexpected api call: {path}")

    def fake_write(method, path, payload):
        writes.append((method, path, payload))
        return {"number": 100}

    monkeypatch.setattr(ci_nightly_report, "api", fake_api)
    monkeypatch.setattr(ci_nightly_report, "api_write", fake_write)

    action = ci_nightly_report.sync_nightly_issue(
        _make_report(run_id=501, attempt=1, started_at="2026-12-20T18:00:00Z")
    )
    assert action == "created"
    assert writes[0][0:2] == ("POST", "repos/example/repo/labels")
    assert writes[1][0:2] == ("POST", "repos/example/repo/issues")
    created = writes[1][2]
    assert created["title"] == "2026-12-21 Nightly CI Fail"
    assert created["labels"] == [ci_nightly_report.TRACKER_LABEL]
    assert ci_nightly_report.TRACKER_MARKER in created["body"]
    assert ci_nightly_report.run_marker(501, 1) in created["body"]
    assert "OceanBase acceptance" in created["body"]


def test_sync_nightly_issue_appends_comment_and_deduplicates_same_attempt(monkeypatch):
    writes: list[tuple[str, str, dict[str, Any]]] = []
    comments_store: list[dict[str, Any]] = []
    open_issue = {
        "number": 100,
        "user": _BOT_USER,
        "body": f"{ci_nightly_report.TRACKER_MARKER}\n{ci_nightly_report.run_marker(501, 1)}\nold failure",
    }

    def fake_api(path, *, paginate=False):
        if "/issues?state=open" in path:
            return [[open_issue]]
        if "/issues/100/comments" in path:
            return [comments_store]
        pytest.fail(f"Unexpected api call: {path}")

    def fake_write(method, path, payload):
        writes.append((method, path, payload))
        if path.endswith("/comments"):
            comments_store.append({"user": _BOT_USER, "body": payload["body"]})
        return {}

    monkeypatch.setattr(ci_nightly_report, "api", fake_api)
    monkeypatch.setattr(ci_nightly_report, "api_write", fake_write)

    # Re-running the report job for the already-recorded run/attempt is a no-op.
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=501, attempt=1)) == "skipped_duplicate"
    assert writes == []

    # A subsequent failing Nightly appends a comment to the existing open tracker.
    assert (
        ci_nightly_report.sync_nightly_issue(_make_report(run_id=502, attempt=1, started_at="2026-12-21T18:00:00Z"))
        == "commented"
    )
    assert len(writes) == 1
    assert writes[0][0:2] == ("POST", "repos/example/repo/issues/100/comments")
    assert ci_nightly_report.run_marker(502, 1) in writes[0][2]["body"]

    # Re-running the report job for run 502 attempt 1 is also deduplicated via comments.
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=502, attempt=1)) == "skipped_duplicate"
    assert len(writes) == 1


def test_sync_nightly_issue_closes_only_on_verified_green_and_skips_manual_runs(monkeypatch):
    writes: list[tuple[str, str, dict[str, Any]]] = []
    open_issue = {
        "number": 100,
        "user": _BOT_USER,
        "body": f"{ci_nightly_report.TRACKER_MARKER}\n{ci_nightly_report.run_marker(501, 1)}",
    }

    def fake_api(path, *, paginate=False):
        if "/issues?state=open" in path:
            return [[open_issue]]
        if "/issues/100/comments" in path:
            return [[]]
        pytest.fail(f"Unexpected api call: {path}")

    def fake_write(method, path, payload):
        writes.append((method, path, payload))
        return {}

    monkeypatch.setattr(ci_nightly_report, "api", fake_api)
    monkeypatch.setattr(ci_nightly_report, "api_write", fake_write)

    # Manual workflow_dispatch runs never touch issues regardless of outcome.
    assert ci_nightly_report.sync_nightly_issue(_make_report(event="workflow_dispatch", conclusion="failure")) == (
        "skipped_non_schedule"
    )
    assert writes == []

    # Incomplete report data must NEVER auto-close the tracker even if Main said success.
    incomplete = _make_report(run_id=503, attempt=1, conclusion="success", errors=["Incomplete jobs pagination"])
    assert ci_nightly_report.sync_nightly_issue(incomplete) == "commented"
    assert writes[0][0:2] == ("POST", "repos/example/repo/issues/100/comments")
    assert all(call[0] != "PATCH" for call in writes)

    # Verified green scheduled Nightly posts recovery comment and closes the open tracker.
    writes.clear()
    green = _make_report(run_id=504, attempt=1, conclusion="success", started_at="2026-12-22T18:00:00Z")
    assert ci_nightly_report.sync_nightly_issue(green) == "closed"
    assert writes[0][0:2] == ("POST", "repos/example/repo/issues/100/comments")
    assert ci_nightly_report.run_marker(504, 1, kind="recovery") in writes[0][2]["body"]
    assert "已恢复通过" in writes[0][2]["body"]
    assert writes[1] == (
        "PATCH",
        "repos/example/repo/issues/100",
        {"state": "closed", "state_reason": "completed"},
    )


def test_sync_nightly_issue_does_not_close_newer_failure_on_delayed_green_rerun(monkeypatch):
    writes: list[tuple[str, str, dict[str, Any]]] = []
    comments_store: list[dict[str, Any]] = []
    open_issues: list[dict[str, Any]] = []

    def fake_api(path, *, paginate=False):
        if "/issues?state=open" in path:
            return [list(open_issues)]
        if "/issues?state=closed" in path:
            return []
        if "/actions/workflows/master.yml/runs" in path:
            return {"workflow_runs": []}
        if "/issues/100/comments" in path:
            return [list(comments_store)]
        pytest.fail(f"Unexpected api call: {path}")

    def fake_write(method, path, payload):
        writes.append((method, path, payload))
        if method == "POST" and path.endswith("/issues"):
            open_issues.append({"number": 100, "user": _BOT_USER, "body": payload["body"]})
            return {"number": 100}
        if method == "POST" and path.endswith("/comments"):
            comments_store.append({"user": _BOT_USER, "body": payload["body"]})
        if method == "PATCH" and path.endswith("/issues/100") and payload.get("state") == "closed":
            open_issues.clear()
        return {}

    monkeypatch.setattr(ci_nightly_report, "api", fake_api)
    monkeypatch.setattr(ci_nightly_report, "api_write", fake_write)

    # Scheduled run 504 fails and opens tracker #100.
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=504, attempt=1)) == "created"
    writes.clear()

    # Delayed green rerun of older run 503 attempt 2 arrives out of order: must NOT close #100.
    stale_green = _make_report(run_id=503, attempt=2, conclusion="success", started_at="2026-12-20T18:00:00Z")
    assert ci_nightly_report.sync_nightly_issue(stale_green) == "skipped_stale_green"
    assert writes == []
    assert len(open_issues) == 1

    # A newer failed attempt (504 attempt 2) updates tracker #100; older green 504 attempt 1 is also stale.
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=504, attempt=2)) == "commented"
    writes.clear()
    stale_attempt = _make_report(run_id=504, attempt=1, conclusion="success")
    assert ci_nightly_report.sync_nightly_issue(stale_attempt) == "skipped_stale_green"
    assert writes == []
    assert len(open_issues) == 1

    # A newer green rerun of run 504 (attempt 3) supersedes 504:2 and closes tracker #100.
    fresh_green = _make_report(run_id=504, attempt=3, conclusion="success")
    assert ci_nightly_report.sync_nightly_issue(fresh_green) == "closed"
    assert writes[0][0:2] == ("POST", "repos/example/repo/issues/100/comments")
    assert ci_nightly_report.run_marker(504, 3, kind="recovery") in writes[0][2]["body"]
    assert writes[1] == (
        "PATCH",
        "repos/example/repo/issues/100",
        {"state": "closed", "state_reason": "completed"},
    )
    assert open_issues == []


def test_sync_nightly_issue_deduplicates_failure_and_recovery_markers_separately(monkeypatch):
    writes: list[tuple[str, str, dict[str, Any]]] = []
    comments_store: list[dict[str, Any]] = []
    open_issue = {
        "number": 100,
        "user": _BOT_USER,
        "body": f"{ci_nightly_report.TRACKER_MARKER}\n{ci_nightly_report.run_marker(501, 1, kind='failure')}",
    }

    def fake_api(path, *, paginate=False):
        if "/issues?state=open" in path:
            return [[open_issue]]
        if "/issues/100/comments" in path:
            return [list(comments_store)]
        pytest.fail(f"Unexpected api call: {path}")

    def fake_write(method, path, payload):
        writes.append((method, path, payload))
        if method == "POST" and path.endswith("/comments"):
            comments_store.append({"user": _BOT_USER, "body": payload["body"]})
        return {}

    monkeypatch.setattr(ci_nightly_report, "api", fake_api)
    monkeypatch.setattr(ci_nightly_report, "api_write", fake_write)

    # Attempt 503:1 succeeds in Main, but initial reporting is incomplete -> records failure marker only.
    incomplete = _make_report(run_id=503, attempt=1, conclusion="success", errors=["Incomplete jobs pagination"])
    assert ci_nightly_report.sync_nightly_issue(incomplete) == "commented"
    assert len(writes) == 1
    assert ci_nightly_report.run_marker(503, 1, kind="failure") in writes[0][2]["body"]
    assert all(call[0] != "PATCH" for call in writes)

    # Retrying reporting for the same 503:1 with complete data must still post recovery evidence and close.
    writes.clear()
    complete = _make_report(run_id=503, attempt=1, conclusion="success", errors=[])
    assert ci_nightly_report.sync_nightly_issue(complete) == "closed"
    assert writes[0][0:2] == ("POST", "repos/example/repo/issues/100/comments")
    assert ci_nightly_report.run_marker(503, 1, kind="recovery") in writes[0][2]["body"]
    assert "已恢复通过" in writes[0][2]["body"]
    assert writes[1] == (
        "PATCH",
        "repos/example/repo/issues/100",
        {"state": "closed", "state_reason": "completed"},
    )

    # A second recovery sync for 503:1 while still open deduplicates the recovery comment and only patches state.
    writes.clear()
    assert ci_nightly_report.sync_nightly_issue(complete) == "closed"
    assert writes == [
        ("PATCH", "repos/example/repo/issues/100", {"state": "closed", "state_reason": "completed"}),
    ]


class _TrackerStore:
    def __init__(self) -> None:
        self.writes: list[tuple[str, str, dict[str, Any]]] = []
        self.open_issues: list[dict[str, Any]] = []
        self.closed_issues: list[dict[str, Any]] = []
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.green_runs: list[dict[str, Any]] = []
        self._next_number = 100

    def api(self, path: str, *, paginate: bool = False) -> Any:
        if "/issues?state=open" in path:
            assert paginate
            return [list(self.open_issues)]
        if "/issues?state=closed" in path:
            assert not paginate
            return list(reversed(self.closed_issues))
        if "/actions/workflows/master.yml/runs" in path:
            assert not paginate
            return {"workflow_runs": list(self.green_runs)}
        if "/comments" in path:
            assert paginate
            number = int(path.split("/issues/")[1].split("/")[0])
            return [list(self.comments[number])]
        pytest.fail(f"Unexpected api call: {path}")

    def api_write(self, method: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.writes.append((method, path, payload))
        if method == "POST" and path.endswith("/issues"):
            number = self._next_number
            self._next_number += 1
            self.open_issues.append({"number": number, "user": _BOT_USER, "body": payload["body"]})
            self.comments[number] = []
            return {"number": number}
        if method == "POST" and "/comments" in path:
            number = int(path.split("/issues/")[1].split("/")[0])
            self.comments[number].append({"user": _BOT_USER, "body": payload["body"]})
        elif method == "PATCH" and payload.get("state") == "closed":
            number = int(path.split("/issues/")[1])
            self.closed_issues.extend(issue for issue in self.open_issues if issue["number"] == number)
            self.open_issues[:] = [issue for issue in self.open_issues if issue["number"] != number]
        return {}


def test_sync_nightly_issue_does_not_reopen_closed_failure_on_report_rerun(monkeypatch):
    store = _TrackerStore()
    monkeypatch.setattr(ci_nightly_report, "api", store.api)
    monkeypatch.setattr(ci_nightly_report, "api_write", store.api_write)

    # 1. Scheduled run 504:1 fails -> opens tracker #100.
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=504, attempt=1)) == "created"
    assert [issue["number"] for issue in store.open_issues] == [100]

    # 2. Scheduled run 505:1 succeeds -> posts recovery and closes tracker #100.
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=505, attempt=1, conclusion="success")) == "closed"
    assert store.open_issues == []
    assert [issue["number"] for issue in store.closed_issues] == [100]
    store.writes.clear()

    # 3. Rerunning the report for already-recovered 504:1, older 503:1, or 504:2 (< 505:1) must NOT open a new issue.
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=504, attempt=1)) == "skipped_stale_failure"
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=503, attempt=1)) == "skipped_stale_failure"
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=504, attempt=2)) == "skipped_stale_failure"
    assert store.writes == []
    assert store.open_issues == []

    # 4. A genuinely newer failure (506:1 > 505:1) opens a fresh tracker #101.
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=506, attempt=1)) == "created"
    assert [issue["number"] for issue in store.open_issues] == [101]
    store.writes.clear()

    # 5. An older delayed failure (504:1 < 506:1) arriving while #101 is open is also ignored.
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=504, attempt=1)) == "skipped_stale_failure"
    assert store.writes == []

    # 6. Maintainer manually closes #101 (no recovery comment): rerunning 506:1 does not resurrect it,
    # while a genuinely newer failure (506:2) opens a fresh tracker #102.
    store.closed_issues.append(store.open_issues.pop())
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=506, attempt=1)) == "skipped_stale_failure"
    assert store.writes == []
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=506, attempt=2)) == "created"
    assert [issue["number"] for issue in store.open_issues] == [102]


def test_sync_nightly_issue_skips_stale_failure_when_newer_green_run_had_no_open_tracker(monkeypatch):
    store = _TrackerStore()
    monkeypatch.setattr(ci_nightly_report, "api", store.api)
    monkeypatch.setattr(ci_nightly_report, "api_write", store.api_write)

    # Green scheduled run 600:1 completes with no open tracker -> noop_green writes no issue.
    store.green_runs.append({
        "id": 600,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
        "event": "schedule",
    })
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=600, attempt=1, conclusion="success")) == (
        "noop_green"
    )
    assert store.writes == []

    # A late failure report for 599:1 sees green 600:1 via the Actions API and must NOT create an issue.
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=599, attempt=1)) == "skipped_stale_failure"
    assert store.writes == []
    assert store.open_issues == []

    # When 600:2 succeeds with no open tracker, a late failure for 600:1 is also superseded and skipped.
    store.green_runs[0]["run_attempt"] = 2
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=600, attempt=2, conclusion="success")) == (
        "noop_green"
    )
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=600, attempt=1)) == "skipped_stale_failure"
    assert store.writes == []
    assert store.open_issues == []

    # An incomplete report for 600:2 itself (equal to latest green, not strictly older) still opens a tracker.
    incomplete_same = _make_report(run_id=600, attempt=2, conclusion="success", errors=["Incomplete jobs pagination"])
    assert ci_nightly_report.sync_nightly_issue(incomplete_same) == "created"
    assert [issue["number"] for issue in store.open_issues] == [100]

    # Once 600:2's complete report closes #100, a genuinely newer failure 601:1 opens a fresh tracker #101.
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=600, attempt=2, conclusion="success")) == "closed"
    assert store.open_issues == []
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=601, attempt=1)) == "created"
    assert [issue["number"] for issue in store.open_issues] == [101]


def test_sync_nightly_issue_ignores_state_markers_from_non_tracker_authors(monkeypatch):
    store = _TrackerStore()
    monkeypatch.setattr(ci_nightly_report, "api", store.api)
    monkeypatch.setattr(ci_nightly_report, "api_write", store.api_write)

    # A human-authored issue quoting the tracker marker is never treated as the automation's tracker.
    spoofed_issue = {
        "number": 90,
        "user": {"login": "external-user", "type": "User"},
        "body": f"{ci_nightly_report.TRACKER_MARKER}\n{ci_nightly_report.run_marker(999_999, 1)}",
    }
    store.open_issues.append(spoofed_issue)
    store.comments[90] = []
    store.closed_issues.append({
        "number": 89,
        "user": {"login": "external-user", "type": "User"},
        "body": f"{ci_nightly_report.TRACKER_MARKER}\n{ci_nightly_report.run_marker(999_999, 1)}",
    })
    store.comments[89] = []

    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=700, attempt=1)) == "created"
    assert [issue["number"] for issue in store.open_issues] == [90, 100]
    store.writes.clear()

    # An external commenter posts an arbitrarily large failure marker on the real tracker #100.
    store.comments[100].append({
        "user": {"login": "external-user", "type": "User"},
        "body": f"Quoting marker: {ci_nightly_report.run_marker(999_999, 1, kind='failure')}",
    })

    # Subsequent failure 701:1 still appends an update (not suppressed by the spoofed watermark).
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=701, attempt=1)) == "commented"
    assert len(store.writes) == 1
    assert ci_nightly_report.run_marker(701, 1, kind="failure") in store.writes[0][2]["body"]
    store.writes.clear()

    # Recovery run 702:1 still closes #100 (not blocked by the spoofed high-water failure marker).
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=702, attempt=1, conclusion="success")) == "closed"
    assert [issue["number"] for issue in store.open_issues] == [90]
    assert [issue["number"] for issue in store.closed_issues] == [89, 100]
    store.writes.clear()

    # After manual or automatic closure, a spoofed comment on closed tracker #100 cannot suppress new trackers.
    store.comments[100].append({
        "user": {"login": "another-bot[bot]", "type": "Bot"},
        "body": ci_nightly_report.run_marker(999_999, 1, kind="recovery"),
    })
    assert ci_nightly_report.sync_nightly_issue(_make_report(run_id=703, attempt=1)) == "created"
    assert [issue["number"] for issue in store.open_issues] == [90, 101]


def test_failure_tracker_surfaces_skipped_platform_suites_when_tests_fail():
    report = _make_report(run_id=800, attempt=1, conclusion="failure")
    report["jobs"] = [
        {
            "id": 1,
            "name": "tests (3.11, e2e, shard 0)",
            "status": "completed",
            "conclusion": "failure",
            "html_url": "https://github.com/example/repo/actions/runs/800/job/1",
            "started_at": "2026-12-20T18:00:00Z",
            "completed_at": "2026-12-20T18:10:00Z",
            "steps": [{"name": "Run e2e shard", "conclusion": "failure"}],
        },
        {
            "id": 2,
            "name": "windows-unit-portability",
            "status": "completed",
            "conclusion": "skipped",
            "html_url": "https://github.com/example/repo/actions/runs/800/job/2",
            "started_at": None,
            "completed_at": None,
            "steps": [],
        },
        {
            "id": 3,
            "name": "native-service",
            "status": "completed",
            "conclusion": "skipped",
            "html_url": "https://github.com/example/repo/actions/runs/800/job/3",
            "started_at": None,
            "completed_at": None,
            "steps": [],
        },
        {
            "id": 4,
            "name": "desktop-validation",
            "status": "completed",
            "conclusion": "skipped",
            "html_url": "https://github.com/example/repo/actions/runs/800/job/4",
            "started_at": None,
            "completed_at": None,
            "steps": [],
        },
        {
            "id": 5,
            "name": "script-installation",
            "status": "completed",
            "conclusion": "skipped",
            "html_url": "https://github.com/example/repo/actions/runs/800/job/5",
            "started_at": None,
            "completed_at": None,
            "steps": [],
        },
    ]

    body = ci_nightly_report.render_failure_issue_body(report)
    comment = ci_nightly_report.render_failure_comment(report)
    for rendered in (body, comment):
        assert "### 未执行覆盖（skipped）" in rendered
        assert "上游门禁或 Python `tests` 失败，导致共 **4** 个下游任务被跳过" in rendered
        assert "`windows-unit-portability`" in rendered
        assert "`native-service`" in rendered
        assert "`desktop-validation`" in rendered
        assert "`script-installation`" in rendered
