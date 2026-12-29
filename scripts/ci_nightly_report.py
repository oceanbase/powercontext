#!/usr/bin/env python3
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

"""Report a completed Main attempt and sync the scheduled Nightly failure tracker Issue."""

# ruff: noqa: RUF001 -- The human-readable report uses Chinese punctuation.

from __future__ import annotations

import argparse
import html
import json
import re
import subprocess
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BEIJING = timezone(timedelta(hours=8))
MAIN_WORKFLOW = "master.yml"
TRACKER_LABEL = "ci:nightly-failure"
TRACKER_LABEL_COLOR = "b60205"
TRACKER_LABEL_DESCRIPTION = "Automated tracking for scheduled Nightly Main CI failures"
TRACKER_BOT_LOGIN = "github-actions[bot]"
TRACKER_MARKER = "<!-- powercontext-nightly-ci-tracker -->"
RUN_MARKER_RE = re.compile(
    r"<!--\s*powercontext-nightly-run(?::(?P<kind>failure|recovery))?:\s*(?P<run_id>\d+):(?P<attempt>\d+)\s*-->"
)


def run_marker(run_id: int, attempt: int, *, kind: str = "failure") -> str:
    if kind not in {"failure", "recovery"}:
        message = f"Unsupported run marker kind: {kind}"
        raise ValueError(message)
    return f"<!-- powercontext-nightly-run:{kind}: {run_id}:{attempt} -->"


def api(path: str, *, paginate: bool = False) -> Any:
    command = ["gh", "api", path]
    if paginate:
        command.extend(["--paginate", "--slurp"])
    response = subprocess.run(  # noqa: S603 -- validated repository and numeric IDs, no shell
        command, check=True, capture_output=True, text=True, timeout=120
    )
    return json.loads(response.stdout)


def api_write(method: str, path: str, payload: dict[str, Any]) -> Any:
    command = ["gh", "api", "--method", method, path, "--input", "-"]
    response = subprocess.run(  # noqa: S603 -- validated repository and numeric IDs, no shell
        command,
        input=json.dumps(payload, ensure_ascii=False),
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return json.loads(response.stdout) if response.stdout.strip() else {}


def records(path: str, key: str) -> list[dict[str, Any]]:
    pages = api(f"{path}?per_page=100", paginate=True)
    rows = [row for page in pages for row in page[key]]
    if not pages or len(rows) != pages[0]["total_count"] or len({row["id"] for row in rows}) != len(rows):
        message = f"Incomplete {key} pagination"
        raise ValueError(message)
    return rows


def collect(repository: str, run_id: int, attempt: int) -> dict[str, Any]:
    root = f"repos/{repository}/actions/runs/{run_id}"
    report: dict[str, Any] = {
        "repository": repository,
        "run_id": run_id,
        "attempt": attempt,
        "run": {},
        "jobs": [],
        "artifacts": [],
        "errors": [],
    }
    collecting = "source attempt"
    try:
        run = api(f"{root}/attempts/{attempt}")
        if run["id"] != run_id or run["run_attempt"] != attempt or run["status"] != "completed":
            report["errors"].append("The requested completed attempt was not returned.")
            return report
        if run["name"] != "Main" or run["event"] not in {"schedule", "workflow_dispatch"}:
            report["errors"].append("Expected scheduled or manual Main validation.")
            return report
        report["run"] = {
            key: run[key]
            for key in ("html_url", "head_sha", "head_branch", "event", "conclusion", "run_started_at", "updated_at")
        }
        collecting = "attempt jobs"
        report["jobs"] = records(f"{root}/attempts/{attempt}/jobs", "jobs")
        # The artifacts endpoint is scoped to a run, not an attempt. Keep this
        # inventory separate from the attempt-specific job results.
        collecting = "run artifacts"
        report["artifacts"] = records(f"{root}/artifacts", "artifacts")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        report["errors"].append(f"Could not collect {collecting} from GitHub ({type(error).__name__}).")
    return report


def cell(value: Any) -> str:
    text = html.escape(str(value))
    return re.sub(r"([\\`*_|\[\]])", r"\\\1", text).replace("\n", " ").replace("\r", " ")


def beijing_time(value: str | None) -> str:
    if not value:
        return "—"
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def duration(start: str | None, end: str | None) -> str:
    if not start or not end:
        return "—"
    seconds = max(
        0,
        int(
            (
                datetime.fromisoformat(end.replace("Z", "+00:00"))
                - datetime.fromisoformat(start.replace("Z", "+00:00"))
            ).total_seconds()
        ),
    )
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def render(report: dict[str, Any]) -> str:
    run = report["run"]
    jobs = report["jobs"]
    errors = report["errors"]
    conclusion = run.get("conclusion") or "unknown"
    lines = [
        "# CI 验收报告",
        "",
        f"- 仓库：{cell(report['repository'])}",
        f"- 源运行：{report['run_id']}，第 {report['attempt']} 次执行",
        f"- **Main 结论：{cell(conclusion)}**",
        f"- **报告数据：{'不完整，请查看报告任务日志' if errors else '完整'}**",
    ]
    if run:
        url = run["html_url"]
        lines.extend([
            f"- [打开源运行和日志]({url}/attempts/{report['attempt']})",
            f"- 触发方式：{cell(run['event'])}；分支：{cell(run['head_branch'])}",
            f"- 验证提交：`{run['head_sha']}`",
            f"- 开始时间（北京时间）：{beijing_time(run['run_started_at'])}",
            f"- 最近更新时间（北京时间）：{beijing_time(run['updated_at'])}",
        ])
    lines.extend([
        "",
        "报告任务成功只表示报告生成成功；验收结论以上方 Main 结果为准。",
        "任务数量不是测试用例数量，跳过或取消不代表验收通过。重跑时仅列出本次执行的任务。",
    ])
    if errors:
        lines.extend(["", "## 数据缺口", "", *[f"- {cell(error)}" for error in errors]])
    counts = Counter(job.get("conclusion") or job["status"] for job in jobs)
    lines.extend(["", "## 任务结果", "", f"已获取 {len(jobs)} 个任务。", "", "| 结果 | 任务数 |", "| --- | ---: |"])
    lines.extend(f"| {cell(result)} | {count} |" for result, count in sorted(counts.items()))
    lines.extend([
        "",
        "| 任务 / 日志 | 结果 | 执行耗时（时:分:秒） |",
        "| --- | --- | ---: |",
    ])
    for job in sorted(jobs, key=lambda item: (item["name"], item["id"])):
        result = job.get("conclusion") or job["status"]
        elapsed = "—" if result == "skipped" else duration(job.get("started_at"), job.get("completed_at"))
        lines.append(f"| [{cell(job['name'])}]({job['html_url']}) | {cell(result)} | {elapsed} |")
    if not jobs:
        lines.extend(["", "没有可列出的任务；请结合 Main 结论和报告数据完整性判断。"])
    lines.extend(["", "## 异常步骤", ""])
    failed_steps = [
        f"- [{cell(job['name'])} → {cell(step['name'])}]({job['html_url']})：{cell(step['conclusion'])}"
        for job in jobs
        for step in job.get("steps", [])
        if step.get("conclusion") not in {None, "success", "skipped", "neutral"}
    ]
    lines.extend(failed_steps or ["未获取到异常步骤记录；这不覆盖未启动、跳过或缺失的任务。"])
    lines.extend([
        "",
        "## 原始证据",
        "",
        "以下为源运行当前保留的 artifacts，可能包含其他执行次数的产物；不能据此认定本次验收通过。",
        "各产物按源任务设置过期，报告的 30 天保留期不会延长原始证据的保留期。",
        "",
        "| Artifact | 状态 | 过期时间（北京时间） |",
        "| --- | --- | --- |",
    ])
    for artifact in sorted(report["artifacts"], key=lambda item: item["name"]):
        label = cell(artifact["name"])
        expired = artifact["expired"]
        if not expired:
            label = f"[{label}]({run['html_url']}/artifacts/{artifact['id']})"
        lines.append(f"| {label} | {'已过期' if expired else '可下载'} | {beijing_time(artifact['expires_at'])} |")
    if not report["artifacts"]:
        lines.extend(["", "未获取到保留中的产物。失败发生在上传前时可能没有产物，请检查源任务日志。"])
    return "\n".join(lines) + "\n"


def nightly_date(report: dict[str, Any]) -> str:
    run = report.get("run", {})
    timestamp = run.get("run_started_at") or run.get("updated_at")
    if timestamp:
        return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(BEIJING).strftime("%Y-%m-%d")
    return datetime.now(BEIJING).strftime("%Y-%m-%d")


_SKIPPED_HIGHLIGHT_PREFIXES = (
    "windows-unit-portability",
    "native-service",
    "desktop-validation",
    "script-installation",
    "managed-resource-candidates",
    "upgrade-acceptance",
    "harness-validation",
    "code-seekdb",
    "seekdb-lock",
    "OceanBase engine crash recovery",
    "SeekDB managed startup",
    "Atomic Memory clean migration",
)


def _abnormal_jobs(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        job
        for job in sorted(report.get("jobs", []), key=lambda item: (item["name"], item["id"]))
        if (job.get("conclusion") or job.get("status")) not in {"success", "skipped", "neutral"}
    ]


def _skipped_jobs(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        job
        for job in sorted(report.get("jobs", []), key=lambda item: (item["name"], item["id"]))
        if (job.get("conclusion") or job.get("status")) == "skipped"
    ]


def _failed_steps(report: dict[str, Any]) -> list[str]:
    return [
        f"- [{cell(job['name'])} → {cell(step['name'])}]({job['html_url']})：{cell(step['conclusion'])}"
        for job in sorted(report.get("jobs", []), key=lambda item: (item["name"], item["id"]))
        for step in job.get("steps", [])
        if step.get("conclusion") not in {None, "success", "skipped", "neutral"}
    ]


def _render_failure_details(report: dict[str, Any], *, heading: str) -> str:
    run = report.get("run", {})
    errors = report.get("errors", [])
    conclusion = run.get("conclusion") or "unknown"
    lines = [
        heading,
        "",
        f"- 源运行：`{report['run_id']}`，第 `{report['attempt']}` 次执行",
        f"- **Main 结论：{cell(conclusion)}**",
        f"- **报告数据：{'不完整，请查看报告任务日志' if errors else '完整'}**",
    ]
    if run:
        url = run["html_url"]
        lines.extend([
            f"- [打开源运行和日志]({url}/attempts/{report['attempt']})",
            f"- 分支：`{run['head_branch']}`；验证提交：`{run['head_sha']}`",
            f"- 开始时间（北京时间）：{beijing_time(run.get('run_started_at'))}",
            f"- 最近更新时间（北京时间）：{beijing_time(run.get('updated_at'))}",
        ])
    if errors:
        lines.extend(["", "### 数据缺口", "", *[f"- {cell(error)}" for error in errors]])
    abnormal_jobs = _abnormal_jobs(report)
    lines.extend(["", "### 异常任务", ""])
    if abnormal_jobs:
        lines.extend(["| 任务 / 日志 | 结果 | 执行耗时（时:分:秒） |", "| --- | --- | ---: |"])
        for job in abnormal_jobs:
            result = job.get("conclusion") or job["status"]
            elapsed = duration(job.get("started_at"), job.get("completed_at"))
            lines.append(f"| [{cell(job['name'])}]({job['html_url']}) | {cell(result)} | {elapsed} |")
    else:
        lines.append("未获取到异常任务记录；请结合 Main 结论与源运行日志确认。")
    skipped_jobs = _skipped_jobs(report)
    if skipped_jobs:
        highlighted = [
            job["name"]
            for job in skipped_jobs
            if any(job["name"].startswith(prefix) for prefix in _SKIPPED_HIGHLIGHT_PREFIXES)
        ]
        upstream_blocked = any(
            job["name"] == "CI preflight" or job["name"].startswith("tests ") for job in abnormal_jobs
        )
        lines.extend(["", "### 未执行覆盖（skipped）", ""])
        if upstream_blocked:
            lines.append(
                f"上游门禁或 Python `tests` 失败，导致共 **{len(skipped_jobs)}** 个下游任务被跳过"
                "（跳过不代表通过，相关平台/原生套件本次未获得验证）。"
            )
        else:
            lines.append(f"本次运行共有 **{len(skipped_jobs)}** 个任务处于 `skipped` 状态（跳过不代表通过）。")
        if highlighted:
            lines.append(f"- 含关键平台/夜间套件：{', '.join(f'`{cell(name)}`' for name in highlighted)}")
    failed_steps = _failed_steps(report)
    lines.extend(["", "### 异常步骤", ""])
    lines.extend(failed_steps or ["未获取到异常步骤记录。"])
    lines.extend([
        "",
        "> 完整任务清单与原始证据索引请查看对应 **Nightly CI report** 运行摘要及 `nightly-ci-report` artifact。",
        "> 若确认属于偶发/误报可直接手动关闭本 Issue；后续定时 Nightly 全绿且报告完整时也会自动评论并关闭。",
    ])
    return "\n".join(lines)


def render_failure_issue_body(report: dict[str, Any]) -> str:
    marker = run_marker(report["run_id"], report["attempt"], kind="failure")
    details = _render_failure_details(report, heading="## Nightly CI 失败详情")
    return f"{TRACKER_MARKER}\n{marker}\n\n{details}\n"


def render_failure_comment(report: dict[str, Any]) -> str:
    marker = run_marker(report["run_id"], report["attempt"], kind="failure")
    date = nightly_date(report)
    details = _render_failure_details(report, heading=f"## {date} Nightly CI 仍未恢复")
    return f"{marker}\n\n{details}\n"


def render_recovery_comment(report: dict[str, Any]) -> str:
    run = report.get("run", {})
    marker = run_marker(report["run_id"], report["attempt"], kind="recovery")
    date = nightly_date(report)
    lines = [
        marker,
        "",
        f"## {date} Nightly CI 已恢复通过",
        "",
        f"- 源运行：`{report['run_id']}`，第 `{report['attempt']}` 次执行",
    ]
    if run:
        lines.extend([
            f"- [打开源运行和日志]({run['html_url']}/attempts/{report['attempt']})",
            f"- 分支：`{run['head_branch']}`；验证提交：`{run['head_sha']}`",
            f"- 完成时间（北京时间）：{beijing_time(run.get('updated_at'))}",
        ])
    lines.extend(["", "本次定时 Nightly 结论为 `success` 且报告数据完整，自动关闭本追踪 Issue。"])
    return "\n".join(lines) + "\n"


def ensure_tracker_label(repository: str) -> None:
    try:
        api_write(
            "POST",
            f"repos/{repository}/labels",
            {
                "name": TRACKER_LABEL,
                "color": TRACKER_LABEL_COLOR,
                "description": TRACKER_LABEL_DESCRIPTION,
            },
        )
    except subprocess.CalledProcessError as error:
        if "already_exists" not in (error.stderr or "") and "already_exists" not in (error.stdout or ""):
            raise


def _is_tracker_author(record: dict[str, Any]) -> bool:
    user = record.get("user")
    return (
        isinstance(user, dict)
        and isinstance(user.get("login"), str)
        and user["login"].lower() == TRACKER_BOT_LOGIN
        and user.get("type") == "Bot"
    )


def find_open_tracker_issues(repository: str) -> list[dict[str, Any]]:
    pages = api(f"repos/{repository}/issues?state=open&labels={TRACKER_LABEL}&per_page=100", paginate=True)
    issues = [
        item
        for page in pages
        for item in page
        if "pull_request" not in item and _is_tracker_author(item) and TRACKER_MARKER in (item.get("body") or "")
    ]
    return sorted(issues, key=lambda item: int(item["number"]))


def find_recent_closed_tracker_issues(repository: str, *, limit: int = 20) -> list[dict[str, Any]]:
    items = api(
        f"repos/{repository}/issues?state=closed&labels={TRACKER_LABEL}&sort=created&direction=desc&per_page={limit}"
    )
    issues = [
        item
        for item in items
        if "pull_request" not in item and _is_tracker_author(item) and TRACKER_MARKER in (item.get("body") or "")
    ]
    return sorted(issues, key=lambda item: int(item["number"]), reverse=True)


def latest_green_scheduled_run(repository: str, *, limit: int = 20) -> tuple[int, int] | None:
    response = api(
        f"repos/{repository}/actions/workflows/{MAIN_WORKFLOW}/runs?event=schedule&status=success&per_page={limit}"
    )
    runs = response.get("workflow_runs", []) if isinstance(response, dict) else []
    green_attempts = [
        (int(run["id"]), int(run.get("run_attempt") or 1))
        for run in runs
        if run.get("status") == "completed" and run.get("conclusion") == "success" and run.get("event") == "schedule"
    ]
    return max(green_attempts) if green_attempts else None


def _issue_texts(repository: str, issue: dict[str, Any]) -> list[str]:
    texts = [issue.get("body") or ""] if _is_tracker_author(issue) else []
    pages = api(f"repos/{repository}/issues/{issue['number']}/comments?per_page=100", paginate=True)
    texts.extend(comment.get("body") or "" for page in pages for comment in page if _is_tracker_author(comment))
    return texts


def _recorded_markers(texts: list[str]) -> list[tuple[str, int, int]]:
    markers: list[tuple[str, int, int]] = []
    for text in texts:
        for match in RUN_MARKER_RE.finditer(text):
            kind = match.group("kind") or "failure"
            markers.append((kind, int(match.group("run_id")), int(match.group("attempt"))))
    return markers


def already_recorded(repository: str, issue: dict[str, Any], marker: str) -> bool:
    return any(marker in text for text in _issue_texts(repository, issue))


def _latest_recorded_run(markers: list[tuple[str, int, int]], *, kind: str | None = None) -> tuple[int, int] | None:
    runs = [
        (recorded_run, recorded_attempt)
        for marker_kind, recorded_run, recorded_attempt in markers
        if kind is None or marker_kind == kind
    ]
    return max(runs) if runs else None


def _superseded_failure(repository: str, current: tuple[int, int]) -> bool:
    for closed_issue in find_recent_closed_tracker_issues(repository)[:3]:
        watermark = _latest_recorded_run(_recorded_markers(_issue_texts(repository, closed_issue)))
        if watermark is not None and current <= watermark:
            return True
    latest_green = latest_green_scheduled_run(repository)
    return latest_green is not None and current < latest_green


def _close_superseded_trackers(
    repository: str, open_issues: list[dict[str, Any]], report: dict[str, Any], current: tuple[int, int]
) -> str:
    if not open_issues:
        return "noop_green"
    comment = render_recovery_comment(report)
    closed_any = False
    for issue in open_issues:
        number = issue["number"]
        markers = _recorded_markers(_issue_texts(repository, issue))
        latest_failure = _latest_recorded_run(markers, kind="failure")
        if latest_failure is not None and current < latest_failure:
            continue
        if ("recovery", current[0], current[1]) not in markers:
            api_write("POST", f"repos/{repository}/issues/{number}/comments", {"body": comment})
        api_write("PATCH", f"repos/{repository}/issues/{number}", {"state": "closed", "state_reason": "completed"})
        closed_any = True
    return "closed" if closed_any else "skipped_stale_green"


def sync_nightly_issue(report: dict[str, Any], *, source_event: str = "") -> str:
    """Create, update, or close the scheduled Nightly failure tracker Issue."""
    effective_event = report.get("run", {}).get("event") or source_event
    if effective_event != "schedule":
        return "skipped_non_schedule"

    repository = report["repository"]
    conclusion = report.get("run", {}).get("conclusion") or "unknown"
    verified_green = conclusion == "success" and not report.get("errors")
    run_id = int(report["run_id"])
    attempt = int(report["attempt"])
    current = (run_id, attempt)
    open_issues = find_open_tracker_issues(repository)

    if verified_green:
        return _close_superseded_trackers(repository, open_issues, report, current)

    if open_issues:
        tracker = open_issues[0]
        markers = _recorded_markers(_issue_texts(repository, tracker))
        if ("failure", run_id, attempt) in markers:
            return "skipped_duplicate"
        latest_failure = _latest_recorded_run(markers, kind="failure")
        if latest_failure is not None and current < latest_failure:
            return "skipped_stale_failure"
        api_write(
            "POST",
            f"repos/{repository}/issues/{tracker['number']}/comments",
            {"body": render_failure_comment(report)},
        )
        return "commented"

    if _superseded_failure(repository, current):
        return "skipped_stale_failure"

    ensure_tracker_label(repository)
    api_write(
        "POST",
        f"repos/{repository}/issues",
        {
            "title": f"{nightly_date(report)} Nightly CI Fail",
            "body": render_failure_issue_body(report),
            "labels": [TRACKER_LABEL],
        },
    )
    return "created"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--report-json", type=Path)
    parser.add_argument("--source-event", default="")
    parser.add_argument("--sync-issue", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repo):
        parser.error("--repo must be owner/name")
    if args.run_id < 1 or args.attempt < 1:
        parser.error("--run-id and --attempt must be positive")
    if not args.sync_issue and args.output is None:
        parser.error("--output is required unless --sync-issue is set")

    if args.report_json is not None and args.report_json.exists():
        report = json.loads(args.report_json.read_text(encoding="utf-8"))
    else:
        report = collect(args.repo, args.run_id, args.attempt)

    if args.output is not None:
        args.output.mkdir(parents=True, exist_ok=True)
        (args.output / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (args.output / "report.md").write_text(render(report), encoding="utf-8")
        print(f"Main conclusion: {report['run'].get('conclusion', 'unknown')}; report complete: {not report['errors']}")
        for error in report["errors"]:
            print(error)

    if args.sync_issue:
        action = sync_nightly_issue(report, source_event=args.source_event)
        print(f"Nightly tracker issue action: {action}")
        return 1 if report["errors"] and args.output is not None else 0

    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
