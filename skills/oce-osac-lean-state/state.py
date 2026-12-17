#!/usr/bin/env python3
"""On-demand SQLite state helper for one OCE Lean POC Agent.

The helper is a workflow guardrail for a cooperating Agent: it serializes
claims, journals external effects and enforces lifecycle, hold and effect-retry
rules. It is not a security boundary; the Agent can modify this file, its
policy and the database from inside the sandbox.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import urllib.parse
from pathlib import Path


BUNDLE_VERSION = "0.2.16"
SCHEMA_VERSION = 2
# A claim older than its run budget plus this grace is expired: `claim` may hand it to
# another run once the helper has stopped the owning run from starting any write.
LEASE_GRACE_SECONDS = 300
# Jira's default project-key shape (2-10 uppercase alphanumerics, letter first); not tied to one project.
ISSUE_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}-[1-9][0-9]*$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")
DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$")
BRANCH_SUFFIX_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
JIRA_TRANSITION_RE = re.compile(r"^(?P<source>[A-Za-z0-9._:/]+)-to-(?P<target>[A-Za-z0-9._:/]+)$")
# A GitHub pull-request repository is `owner/repo`; the URL argument must name that repository.
PR_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# A GitHub notice is identified by what it answers: one check name and one 40-hex head.
# Check names may contain spaces and punctuation, so `@` and control characters alone are excluded.
CHECK_HEAD_EXPECTED_RE = re.compile(r"^[^@\x00-\x1f\x7f]{1,150}@[0-9a-f]{40}$")

ACTIONS = {"triage", "autofix", "followup"}
LIFECYCLE_PHASES = {"discovered", "triaged", "fixing", "draft_open", "merged", "closed", "handed_off"}
TERMINAL_PHASES = {"merged", "closed", "handed_off"}
PR_PHASES = {"draft_open", "merged", "closed"}
CLOSED_PR_STATES = {"merged", "closed"}
# Schema-1 phase names: `record` rejects them and `migrate` remaps them.
LEGACY_PHASES = {"awaiting_authorization", "following_up", "waiting_human"}
PHASE_TRANSITIONS = {
    "discovered": {"discovered", "triaged", "fixing", "draft_open", "merged", "closed", "handed_off"},
    "triaged": {"triaged", "fixing", "draft_open", "merged", "closed", "handed_off"},
    "fixing": {"fixing", "triaged", "draft_open", "merged", "closed", "handed_off"},
    "draft_open": {"draft_open", "merged", "closed", "handed_off"},
    "merged": {"merged"},
    "closed": {"closed"},
    "handed_off": {"handed_off"},
}
# Reasons the Agent may request via `record`.
HOLD_REASONS = {"human_requested", "needs_authorization", "pr_conflict", "recovery_required"}
# Set only by `attempt-start` when the per-PR repair budget is spent.
MAX_ITERATIONS_HOLD = "max_iterations"
# While its PR is unfinished, a hold ends only through the command that verifies an allowlisted
# human's Jira approval. A merged or closed PR that the helper confirms on GitHub supersedes any hold.
HOLD_CLEARING_COMMAND = {MAX_ITERATIONS_HOLD: "continue", **dict.fromkeys(HOLD_REASONS, "hold-release")}

# GitHub is read only through the gh CLI, whose OCE credential injection applies
# to its own process; credentials never appear in arguments or output.
GH_EXECUTABLE = "/usr/local/bin/gh"
GITHUB_TIMEOUT_SECONDS = 30
GH_AUTH_REQUIRED_EXIT = 4  # `gh` exit code for a missing or unusable credential
GITHUB_MAX_PAGES = 10
# A required check that any app may report has no app ID: null, or -1. Positive IDs match one app exactly.
ANY_APP_IDS = (None, -1)
CHECK_PASSED_CONCLUSIONS = {"success", "neutral", "skipped"}
# Terminal, not passed, and not evidence of a code defect.
CHECK_ERROR_CONCLUSIONS = {"cancelled", "timed_out", "action_required", "stale", "startup_failure"}
STATUS_STATES = {"success": "success", "pending": "pending", "failure": "failure", "error": "error"}
# Observed states that authorize a repair attempt: a plain `failure`, or an errored conclusion
# (`CHECK_ERROR_CONCLUSIONS`). `skipped` and `neutral` are passed, never failures.
CHECK_FAILED_STATES = {"failure", "error"}
# Observed states that mean "not yet concluded": a queued or in-flight run, a status
# with no run yet, or a conclusion nobody classified. `ci_state` covers only the
# branch-protection-required contexts, so a queued *non-required* check would otherwise
# read as green and flap the `ci_failing` label. The green predicate is
# `not failed and not pending and ci_state == "success"`.
CHECK_PENDING_STATES = {"pending", "missing", "unknown"}
CI_STATE_ORDER = ("failure", "pending", "missing", "unknown", "error")

# Human continuation is read from Jira through the Jira CLI. Any human other than the
# Agent itself may approve; the Agent's own identity comes from that same CLI.
JIRA_EXECUTABLE = "/usr/local/bin/jira"
JIRA_TIMEOUT_SECONDS = 60
# The runtime's Jira CLI config lives in the image, not in the Agent's ephemeral $HOME.
JIRA_CONFIG_DEFAULT = "/sandbox/enterprise/.jira-cli/config.yml"
# The Jira account that owns autofix work, matched on the contributor field
# customfield_10466. `target.bot_jira_identity` overrides it when configured.
BOT_DISPLAY_NAME = "osac-dev-bot"
# A scheduled safety-net scan reads at most this many autofix candidates, one Jira
# read each, so one turn stays bounded.
NEXT_WORK_SCAN_LIMIT = 100
# Triage needs no per-issue read, so it scans the CLI's largest page.
JIRA_LIST_PAGE_LIMIT = 100
# A `no_change` follow-up buys this much quiet before the same PR is due again, so one
# quiet registered PR cannot win every scheduled follow-up turn.
FOLLOWUP_MIN_INTERVAL_SECONDS = 1200
# A red PR whose repair/notice is already spent at the current head waits this much longer
# than a quiet no_change, so a red-but-unfixable PR cannot dominate every turn.
RED_WAITING_QUIET_SECONDS = 3600
# A red PR on a frozen head must not go silent: after this long, the same check@head may
# be rerun again and the PR returns to `red_actionable`. One attempt per window, per head.
CI_RECHALLENGE_SECONDS = 6 * 3600
# Follow-up priority names by tier, surfaced in `next-work --action followup` items.
FOLLOWUP_PRIORITY = {0: "red_actionable", 1: "red_waiting", 2: "unseen", 3: "due"}
# A follow-up batch may handle at most this many PRs per tick; `--limit` is clamped here.
MAX_FOLLOWUP_BATCH = 5
# An autofix run that made no progress keeps the issue out of `next-work` for this long, so the
# safety net moves on to the next eligible issue instead of re-evaluating the same one every tick.
AUTOFIX_RETRY_COOLDOWN_SECONDS = 3600
# After this many consecutive no-progress autofix runs the issue leaves the queue for a week:
# re-evaluating an unchanged ticket every tick spends money to learn nothing, and it starves
# the next candidate. A human removing the candidate label (or acting on the note) brings it back.
AUTOFIX_ABANDON_STRIKES = 2
AUTOFIX_ABANDON_SECONDS = 7 * 24 * 3600
# A ticket that cannot even reach setup (OSAC-6373) must stop costing a turn every hour:
# each consecutive no-progress run doubles the quiet window, capped at a day. Declines keep
# the harsher abandon rule above; an environment failure never earns a week-long ban.
AUTOFIX_CHURN_CAP_SECONDS = 24 * 3600
AUTOFIX_CHURN_SCAN_LIMIT = 6
# Any run that did not advance the issue is quiet for the short cooldown.
AUTOFIX_NO_PROGRESS_OUTCOMES = {"no_change", "skipped", "blocked", "setup_blocked", "error", "observed",
                                "waiting_human", "handed_off"}
# Only a decision not to fix counts toward abandonment. An environment failure is the
# platform's problem, not the ticket's: retrying it must stay possible after the fix lands.
AUTOFIX_DECLINE_OUTCOMES = {"no_change", "skipped"}
# A follow-up that ended in an environment or hard block is churn and backs off
# exponentially. A `no_change` look is a normal quiet result: its tier rules above
# already govern when the PR is due again, so it must not feed the churn window.
FOLLOWUP_CHURN_OUTCOMES = {"setup_blocked", "error", "blocked", "handed_off", "waiting_human"}
# An unresolved write a blind retry could damage is any operation that is not in
# `IDEMPOTENT_OPERATIONS`. Held, failed, pending and idempotent effects never block.
NEXT_WORK_BLOCKING_EFFECT_STATUSES = {"intent", "unknown"}
CONTINUE_RE = re.compile(r"^claw-continue[ \t]+(?P<hold_id>\S+)[ \t]+\+(?P<extension>[0-9]{1,2})[ \t]+(?P<reason>\S.*)$")
RELEASE_RE = re.compile(r"^claw-release[ \t]+(?P<hold_id>\S+)[ \t]+(?P<reason>\S.*)$")
ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9:_-]{1,128}$")
# A Jira user's email as `jira me` prints it and as an approver's comment carries it.
EMAIL_TOKEN_RE = re.compile(r"[^@\s\"'<>]+@[^@\s\"'<>]+\.[^@\s\"'<>]+")
JIRA_COMMENT_ID_RE = re.compile(r"^[0-9]{1,20}$")
# A GitHub login: 1-39 characters, alphanumeric or single hyphens, no leading/trailing hyphen.
GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
# The operator-provided Jira-email to GitHub-login map, workspace-relative and outside the
# source tree so no personal data is versioned with the skill.
PEOPLE_MAP_RELATIVE = ".oce-lean-poc/people.json"

TRIAGE_VERDICTS = ("AUTO_FIX", "NEEDS_INFO", "NOT_FIXABLE")
# The workflow-owned lifecycle label sets. At most one of blocked / pr_open /
# ci_failing / merged / closed is present at a time: each supersedes the others
# per the matrix below. `ci_failing` means "a check is red at the current head"
# and REPLACES `pr_open`; going green sets `pr_open` again, which removes
# `ci_failing`. `max_retries` is the only additive marker: it means "the repair
# budget for this PR is exhausted" and is removed only when the PR goes terminal
# (or by `--clear`). `--clear` removes a marker without adding anything.
LIFECYCLE_SETS = ("blocked", "pr_open", "merged", "closed", "ci_failing", "max_retries")
LIFECYCLE_TARGET_PHASE = {"pr_open": "draft_open", "merged": "merged", "closed": "closed"}
LIFECYCLE_REMOVALS = {
    "blocked": ("pr_open", "merged", "closed", "ci_failing"),
    "pr_open": ("blocked", "merged", "closed", "ci_failing"),
    "merged": ("blocked", "pr_open", "closed", "ci_failing", "max_retries"),
    "closed": ("blocked", "pr_open", "merged", "ci_failing", "max_retries"),
    "ci_failing": ("pr_open",),
    "max_retries": (),
}
LIFECYCLE_CLEARABLE = ("ci_failing", "max_retries")
# `--clear <set>` is journaled as `clear_<set>` so its receipts never collide
# with the add effect for the same set.
CLEAR_SETS = {f"clear_{name}": name for name in LIFECYCLE_CLEARABLE}
OUTCOMES = {
    "observed", "triaged", "already_triaged", "skipped", "no_change",
    "existing_pr", "pr_open", "progressed", "waiting_human", "blocked",
    "setup_blocked", "merged", "closed", "handed_off", "error",
    "ci_failing", "max_retries",
}
NO_NOTIFICATION_OUTCOMES = {"already_triaged", "no_change", "existing_pr", "skipped"}
PR_OUTCOMES = {"existing_pr", "pr_open", "merged", "closed"}

OPERATIONS = {
    "triage_comment", "triage_labels", "lifecycle_labels", "publish_branch",
    "create_draft_pr", "update_branch", "pr_reference", "milestone_comment", "jira_status",
    "review_reply", "request_review", "ci_rerun", "pr_comment",
}
CODE_WRITE_OPERATIONS = {"publish_branch", "create_draft_pr", "update_branch"}
# GitHub writes identified by a `check@head` (`ci_rerun`) or `blocked@head` (`pr_comment`)
# expected value: one bounded action per (issue, expected).
CHECK_HEAD_OPERATIONS = {"ci_rerun", "pr_comment"}
ACTION_OPERATIONS = {
    "triage": {"triage_comment", "triage_labels"},
    "autofix": {"lifecycle_labels", "publish_branch", "create_draft_pr", "pr_reference", "request_review",
                "jira_status"},
    "followup": {"lifecycle_labels", "update_branch", "pr_reference", "milestone_comment", "jira_status",
                 "review_reply", "ci_rerun", "pr_comment", "request_review"},
}
# Any other effect for the issue blocks a new effect ID.
ONE_PER_ISSUE_OPERATIONS = {"create_draft_pr", "pr_reference"}
# Operations a blind retry cannot damage: rerunning them is safe or the result is
# found again by its marker. An expired claim's unproven entries for these do not
# block takeover; the next run reconciles them by reading the service.
IDEMPOTENT_OPERATIONS = {"triage_labels", "lifecycle_labels", "triage_comment", "pr_reference", "milestone_comment",
                         "pr_comment", "ci_rerun"}
# An unresolved or exhausted effect for the same target blocks a new effect ID.
# update_branch has one target: the registered PR branch.
ONE_OPEN_PER_TARGET_OPERATIONS = {"publish_branch", "jira_status", "update_branch"}
BLOCKING_STATUSES = {"pending", "intent", "unknown", "held", "failed"}
FINISH_TRANSITIONS = {
    "intent": {"verified", "unknown", "held"},
    "unknown": {"verified", "unknown", "held"},
    "held": {"verified"},
    "pending": {"verified"},
    "failed": {"verified"},
}
FAILURE_CLASSES = ("auth", "rate_limited", "server_error", "timeout", "client_error", "unclassified")

# pending_sync targets and the effect operations each may report. Schema-1 `record`
# stored these target names as effect operations; `migrate` maps them.
PENDING_TARGET_OPERATIONS = {
    "jira_comment": {"triage_comment", "milestone_comment", "pr_reference"},
    "jira_labels": {"triage_labels", "lifecycle_labels"},
    "jira_pr_reference": {"pr_reference"},
    "jira_status": {"jira_status"},
    "github": {"publish_branch", "create_draft_pr", "update_branch", "review_reply", "request_review",
               "ci_rerun", "pr_comment"},
    "slack": set(),
}
# Targets that name exactly one operation may queue work without a prior intent.
PENDING_TARGET_DEFAULT_OPERATION = {"jira_status": "jira_status", "jira_pr_reference": "pr_reference"}

NOTIFICATION_EVENTS = {
    "triage_completed", "triage_changed", "draft_opened", "human_action_needed",
    "ready_for_human", "merged", "closed", "handed_off",
}
NOTIFICATION_STATES = {"pending", "sent", "unknown", "held"}
EVIDENCE_SOURCES = {"jira_comment", "github_review", "github_check", "github_event"}

RESULT_FIELDS = {
    "schema_version", "bundle_version", "run_id", "action", "issue_key", "outcome", "phase",
    "recommendation", "confidence_pct", "input_fingerprint", "authorization_ref", "source_sha", "pr",
    "observed_head", "workspace_path", "actions_completed", "pending_sync", "waiting_reason", "next_action",
    "next_action_at", "human_hold", "evidence", "notification",
}
PR_FIELDS = {"repository", "number", "url", "head_repository", "head_branch", "base_branch", "is_draft", "state"}
PR_IDENTITY_FIELDS = ("repository", "number", "url", "head_repository", "head_branch", "base_branch")
NOTIFICATION_FIELDS = {"event", "event_identity", "summary", "requested_action", "status",
                       "channel_id", "thread_ts", "message_ts"}


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def iso(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def now() -> str:
    return iso(utc_now())


def parse_time(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not DATETIME_RE.fullmatch(value):
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def output(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def fail(code: str, exit_code: int = 2, **detail) -> None:
    print(json.dumps({"ok": False, "error": code, **detail}, separators=(",", ":")), file=sys.stderr)
    raise SystemExit(exit_code)


def refuse(status: str, **detail) -> None:
    """A guard declined the request; the caller must not perform the action."""
    output({"ok": False, "status": status, **detail})
    raise SystemExit(4)


def checked_token(value: str, name: str) -> str:
    if not isinstance(value, str) or not TOKEN_RE.fullmatch(value):
        fail(f"invalid_{name}")
    return value


def checked_issue(value: str) -> str:
    if not isinstance(value, str) or not ISSUE_RE.fullmatch(value):
        fail("invalid_issue_key")
    return value


def checked_release_text(value: str, name: str, limit: int = 200) -> str:
    """Bounded single-line operator text, safe to store and to export in an event."""
    if not isinstance(value, str) or len(value) > limit or any(ord(char) < 32 or ord(char) == 127 for char in value):
        fail(f"invalid_{name}")
    return value


def workspace_root() -> Path:
    script = Path(__file__).absolute()
    if len(script.parents) < 3 or script.parent.name != "oce-osac-lean-state":
        fail("unexpected_skill_install_path")
    root = script.parents[2]
    if not root.is_dir() or root.is_symlink():
        fail("invalid_workspace_root")
    return root


def load_policy() -> dict:
    policy_path = Path(__file__).absolute().parent / "policy.json"
    if policy_path.is_symlink() or not policy_path.is_file():
        fail("state_policy_missing")
    try:
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        fail("state_policy_invalid")
    if policy.get("bundle_version") != BUNDLE_VERSION or policy.get("profile") != "oce-lean-poc":
        fail("state_policy_version_mismatch")
    return policy


def retry_policy() -> dict:
    """Effect retry budgets and backoff; callers cannot supply their own limits."""
    block = load_policy().get("effect_retry")
    try:
        classes = block["classes"]
        if set(classes) != set(FAILURE_CLASSES):
            raise ValueError
        parsed = {}
        for name, rule in classes.items():
            maximum, backoff = rule["max_retries"], rule["backoff_minutes"]
            if type(maximum) is not int or type(backoff) is not int:
                raise ValueError
            if not 0 <= maximum <= 10 or not 0 <= backoff <= 1440:
                raise ValueError
            parsed[name] = (maximum, backoff)
        multiplier = block["backoff_multiplier"]
        cap = block["max_backoff_minutes"]
        max_retry_after = block["max_retry_after_minutes"]
        if any(type(v) is not int for v in (multiplier, cap, max_retry_after)):
            raise ValueError
        if not 1 <= multiplier <= 4 or not 1 <= cap <= 1440 or not 0 <= max_retry_after <= 1440:
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        fail("state_policy_invalid")
    return {"classes": parsed, "multiplier": multiplier, "cap": cap, "max_retry_after": max_retry_after}


def repair_limits() -> dict:
    """Repair and continuation budgets from policy; callers cannot supply their own."""
    limits = load_policy().get("limits")
    keys = {"per_pr": ("max_repair_iterations_per_pr", 1), "per_problem": ("max_fix_attempts_per_problem", 1),
            "per_continuation": ("max_iterations_per_continuation", 1), "continuations": ("max_continuations_per_pr", 0)}
    try:
        parsed = {name: limits[key] for name, (key, _) in keys.items()}
        if any(type(parsed[name]) is not int or not minimum <= parsed[name] <= 10
               for name, (_, minimum) in keys.items()):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        fail("state_policy_invalid")
    return parsed


def repair_budget(connection: sqlite3.Connection, key: str, limits: dict) -> dict:
    """Iterations used and allowed: the policy base plus every approved extension."""
    used = connection.execute("SELECT COUNT(*) FROM attempts WHERE issue_key=?", (key,)).fetchone()[0]
    granted, extension = connection.execute(
        "SELECT COUNT(*),COALESCE(SUM(extension),0) FROM continuations WHERE issue_key=?", (key,)).fetchone()
    return {"used": used, "limit": limits["per_pr"] + extension, "continuations": granted,
            "continuations_remaining": max(limits["continuations"] - granted, 0)}


def budget_limits() -> dict:
    """Execution budgets from policy; callers cannot supply their own."""
    limits = load_policy().get("limits")
    keys = {"runs_per_day": "max_write_runs_per_issue_per_day", "writes_per_run": "max_external_writes_per_run"}
    try:
        parsed = {name: limits[key] for name, key in keys.items()}
        if any(type(value) is not int or not 1 <= value <= 100 for value in parsed.values()):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        fail("state_policy_invalid")
    return parsed


def run_budget_seconds() -> int:
    """The per-run wall-clock budget from policy; callers cannot supply their own."""
    limits = load_policy().get("limits")
    try:
        value = limits["run_budget_seconds"]
        if type(value) is not int or not 60 <= value <= 86400:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        fail("state_policy_invalid")
    return value


def claim_age(claim: sqlite3.Row) -> dt.timedelta | None:
    """How long the claim has been held, or None if its stored time is unusable."""
    acquired = parse_time(claim["acquired_at"])
    return None if acquired is None else utc_now() - acquired


def uncertain_run_entries(connection: sqlite3.Connection, key: str, run_id: str) -> dict:
    """Entries of `run_id` whose external outcome the helper cannot prove.

    `blocking_effects` are operations a blind retry could damage; they alone stop
    a takeover. `reconcilable_effects` are idempotent operations the next run can
    settle by reading the service. Notifications never block: a takeover holds
    them instead of resending.
    """
    effects = connection.execute(
        "SELECT effect_id,operation,status FROM effects WHERE issue_key=? AND run_id=? "
        "AND status IN ('intent','unknown') ORDER BY effect_id", (key, run_id)).fetchall()
    notifications = connection.execute(
        "SELECT event_key,event_type,status FROM notifications WHERE issue_key=? AND run_id=? "
        "AND status IN ('pending','unknown') ORDER BY event_key", (key, run_id)).fetchall()
    return {"blocking_effects": [dict(item) for item in effects if item["operation"] not in IDEMPOTENT_OPERATIONS],
            "reconcilable_effects": [dict(item) for item in effects if item["operation"] in IDEMPOTENT_OPERATIONS],
            "notifications": [dict(item) for item in notifications]}


def past_run_budget(claim: sqlite3.Row) -> bool:
    """True once the claim has been held longer than the policy run budget."""
    elapsed = claim_age(claim)
    return elapsed is not None and elapsed > dt.timedelta(seconds=run_budget_seconds())


def hold_unproven_notifications(connection: sqlite3.Connection, key: str, run_id: str,
                                claim: sqlite3.Row) -> list[str]:
    """Mark a past-budget run's pending/unknown notifications held, never resent.

    A notification is never resent on the strength of age alone. Holding it lets
    `recover` and `abandon` free a ticket that would otherwise wait forever while
    keeping the delivery record for audit.
    """
    if not past_run_budget(claim):
        return []
    rows = connection.execute(
        "SELECT event_key,event_type FROM notifications WHERE issue_key=? AND run_id=? "
        "AND status IN ('pending','unknown') ORDER BY event_key", (key, run_id)).fetchall()
    for row in rows:
        connection.execute("UPDATE notifications SET status='held',updated_at=? WHERE issue_key=? AND event_key=?",
                           (now(), key, row["event_key"]))
        emit(connection, "notification.outcome", key, run_id, row["event_key"],
             notification_type=row["event_type"], status="held")
    return [row["event_key"] for row in rows]


def refuse_expired_run(connection: sqlite3.Connection, key: str, run_id: str) -> None:
    """Refuse to start a write once the claim is past the run budget.

    Past the budget the helper stops this run from starting any new effect,
    notification or repair attempt, which is what makes takeover in `claim`
    safe: the old run cannot produce a second writer. Work already started is
    finished and recorded as usual, so a slow run can still close out honestly.
    """
    claim = connection.execute("SELECT run_id,acquired_at FROM claims WHERE issue_key=?", (key,)).fetchone()
    if not claim or claim["run_id"] != run_id:
        fail("claim_not_owned", 4)
    elapsed = claim_age(claim)
    if elapsed is None:
        fail("stored_claim_time_invalid")
    budget = run_budget_seconds()
    if elapsed > dt.timedelta(seconds=budget):
        refuse("run_budget_exceeded", issue_key=key, run_id=run_id, age_seconds=int(elapsed.total_seconds()),
               run_budget_seconds=budget)


def emit(connection: sqlite3.Connection, event_type: str, key: str, run_id: str | None = None,
         subject: str | None = None, **detail) -> None:
    """Append an event inside the caller's transaction, so it exists only if the change commits.

    The stream is exported, so detail carries identifiers and small scalars only: never
    credentials, raw API responses or Jira/Slack text.
    """
    connection.execute("INSERT INTO events(occurred_at,event_type,issue_key,run_id,subject,detail_json) "
                       "VALUES(?,?,?,?,?,?)",
                       (now(), event_type, key, run_id, subject,
                        json.dumps(detail, sort_keys=True, separators=(",", ":"))))


def write_budget(connection: sqlite3.Connection, key: str, limits: dict) -> dict:
    """Write-capable runs the issue has started in the current UTC day."""
    moment = utc_now()
    day = iso(moment)[:10]
    used = connection.execute("SELECT COUNT(*) FROM write_runs WHERE issue_key=? AND substr(started_at,1,10)=?",
                              (key, day)).fetchone()[0]
    midnight = (moment + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0)
    return {"day": day, "used": used, "limit": limits["runs_per_day"], "resets_at": iso(midnight)}


def record_exhaustion(connection: sqlite3.Connection, key: str, run_id: str | None, scope: str, window: str,
                      used: int, limit: int) -> None:
    """Record a budget refusal once per scope window.

    It commits on its own because the refusal rolls the request back, and it is deduplicated
    so a retry loop cannot grow the stream. Callers hold no other pending change.
    """
    subject = f"{scope}:{window}"
    if connection.execute("SELECT 1 FROM events WHERE issue_key=? AND event_type='budget.exhausted' AND subject=?",
                          (key, subject)).fetchone():
        return
    emit(connection, "budget.exhausted", key, run_id, subject, scope=scope, used=used, limit=limit)
    connection.commit()


def refuse_daily_budget(connection: sqlite3.Connection, key: str, run_id: str, daily: dict) -> None:
    record_exhaustion(connection, key, run_id, "write_runs_per_day", daily["day"], daily["used"], daily["limit"])
    refuse("budget_exhausted", scope="write_runs_per_day", **daily)


def authorize_write(connection: sqlite3.Connection, key: str, run_id: str, limits: dict,
                    external_write: bool = True) -> None:
    """Spend execution budget for work the caller is about to authorize.

    Call only after every other guard has passed, in the transaction that records the
    authorization, so a refused or rolled-back request spends nothing. A run counts toward
    the issue's daily limit once, when it first becomes write-capable, whatever its run ID;
    each newly authorized external write then counts toward the run's own limit. Outcomes of
    writes already authorized are never gated. A run past its wall-clock budget can start
    no write at all (`run_budget_exceeded`); only finishing what it started stays open.
    """
    refuse_expired_run(connection, key, run_id)
    row = connection.execute("SELECT writes FROM write_runs WHERE issue_key=? AND run_id=?", (key, run_id)).fetchone()
    if row is None:
        daily = write_budget(connection, key, limits)
        if daily["used"] >= daily["limit"]:
            refuse_daily_budget(connection, key, run_id, daily)
        connection.execute("INSERT INTO write_runs(issue_key,run_id,started_at,writes) VALUES(?,?,?,0)",
                           (key, run_id, now()))
    writes = row["writes"] if row else 0
    if not external_write:
        return
    if writes >= limits["writes_per_run"]:
        record_exhaustion(connection, key, run_id, "external_writes_per_run", run_id, writes, limits["writes_per_run"])
        refuse("budget_exhausted", scope="external_writes_per_run", used=writes, limit=limits["writes_per_run"])
    connection.execute("UPDATE write_runs SET writes=writes+1 WHERE issue_key=? AND run_id=?", (key, run_id))


class EvidenceRefusal(Exception):
    """External evidence is missing, incomplete or contradicts the registered state."""

    def __init__(self, status: str, **detail):
        super().__init__(status)
        self.status, self.detail = status, detail


def unverified(reason: str) -> EvidenceRefusal:
    return EvidenceRefusal("ci_unverified", reason=reason)


def gh_environment() -> dict:
    """Process environment with gh authenticated from the delivered credential.

    OCC delivers the GitHub credential as GITHUB_PAT; GH_TOKEN and GITHUB_TOKEN are
    reserved delivery names, and the sandbox has no interactive gh login. gh reads
    only GH_TOKEN/GITHUB_TOKEN, so map GITHUB_PAT onto GH_TOKEN when neither is set.
    """
    environment = dict(os.environ)
    if "GH_TOKEN" not in environment and "GITHUB_TOKEN" not in environment:
        token = environment.get("GITHUB_PAT")
        if token:
            environment["GH_TOKEN"] = token
    return environment


def gh_get(path: str) -> object:
    try:
        proc = subprocess.run([GH_EXECUTABLE, "api", "--method", "GET", "-H", "Accept: application/vnd.github+json",
                               path], capture_output=True, text=True, timeout=GITHUB_TIMEOUT_SECONDS,
                              stdin=subprocess.DEVNULL, env=gh_environment())
    except (OSError, subprocess.SubprocessError):
        raise unverified("github_unreachable")
    if proc.returncode != 0:
        if proc.returncode == GH_AUTH_REQUIRED_EXIT:
            raise EvidenceRefusal("ci_unverified", reason="github_read_failed", auth_required=True)
        match = re.search(r"HTTP (\d{3})", proc.stderr)
        raise unverified(f"github_http_{match[1]}" if match else "github_read_failed")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise unverified("github_invalid_response")


def gh_counted(path: str, key: str) -> tuple[list, dict]:
    """All items of a `total_count` endpoint, or refusal if any page is missing."""
    items: list = []
    for page in range(1, GITHUB_MAX_PAGES + 1):
        body = gh_get(f"{path}?per_page=100&page={page}")
        if not isinstance(body, dict) or not isinstance(body.get(key), list) or type(body.get("total_count")) is not int:
            raise unverified("github_invalid_response")
        items += body[key]
        if len(items) >= body["total_count"] or not body[key]:
            break
    if len(items) != body["total_count"]:
        raise unverified("github_incomplete_pagination")
    return items, body


def gh_list(path: str) -> list:
    items: list = []
    for page in range(1, GITHUB_MAX_PAGES + 1):
        body = gh_get(f"{path}?per_page=100&page={page}")
        if not isinstance(body, list):
            raise unverified("github_invalid_response")
        items += body
        if len(body) < 100:
            return items
    raise unverified("github_incomplete_pagination")


def read_pull_request(pr: dict) -> tuple[str, object]:
    """GitHub's state ("open", "merged" or "closed") and head SHA, if it matches the registered identity."""
    body = gh_get(f"repos/{pr['repository']}/pulls/{pr['number']}")
    try:
        head, base = body["head"], body["base"]
        actual = {"repository": base["repo"]["full_name"], "number": body["number"], "base_branch": base["ref"],
                  "head_repository": (head["repo"] or {}).get("full_name"), "head_branch": head["ref"]}
        sha, state, merged = head["sha"], body["state"], body["merged"]
    except (KeyError, TypeError, AttributeError):
        raise unverified("github_invalid_response")
    mismatched = sorted(field for field, value in actual.items() if value != pr[field])
    if mismatched:
        raise EvidenceRefusal("pr_identity_mismatch", fields=mismatched)
    if merged is not False and merged is not True or state not in {"open", "closed"}:
        raise unverified("github_invalid_response")
    return ("merged" if merged else state), sha


def read_pr_head(pr: dict) -> str:
    """The open PR's current head SHA, if GitHub still matches the registered identity."""
    state, sha = read_pull_request(pr)
    if state != "open":
        raise EvidenceRefusal("pr_not_open", pr_state=state)
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise unverified("github_invalid_response")
    return sha


def read_pr_binding(pr: dict) -> dict:
    """GitHub's verified binding for a PR: its state and whether it is a draft.

    The identity fields are checked against `pr` exactly as `read_pull_request` does, so a
    registration can never store a PR GitHub does not show for this repository/number.
    """
    body = gh_get(f"repos/{pr['repository']}/pulls/{pr['number']}")
    try:
        head, base = body["head"], body["base"]
        actual = {"repository": base["repo"]["full_name"], "number": body["number"], "base_branch": base["ref"],
                  "head_repository": (head["repo"] or {}).get("full_name"), "head_branch": head["ref"]}
        sha, state, merged, draft = head["sha"], body["state"], body["merged"], body.get("draft")
    except (KeyError, TypeError, AttributeError):
        raise unverified("github_invalid_response")
    mismatched = sorted(field for field, value in actual.items() if value != pr[field])
    if mismatched:
        raise EvidenceRefusal("pr_identity_mismatch", fields=mismatched)
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise unverified("github_invalid_response")
    if merged is not False and merged is not True or state not in {"open", "closed"} \
            or not isinstance(draft, bool):
        raise unverified("github_invalid_response")
    return {"state": "merged" if merged else state, "is_draft": draft, "head_sha": sha}


def required_checks(repo: str, base: str) -> tuple[list, bool]:
    """Required (context, integration_id) pairs from rulesets and classic protection, and merge-queue use."""
    branch = urllib.parse.quote(base, safe="")
    required: list = []
    merge_queue = False

    def add(item: object, app_key: str) -> None:
        if not isinstance(item, dict):
            raise unverified("github_invalid_response")
        context, integration_id = item.get("context"), item.get(app_key)
        if integration_id is not None and type(integration_id) is not int:
            raise unverified("github_invalid_response")
        if integration_id in ANY_APP_IDS:
            integration_id = None
        if not non_empty_string(context) or not (integration_id is None or integration_id > 0):
            raise unverified("github_invalid_response")
        if (context, integration_id) not in required:
            required.append((context, integration_id))

    for rule in gh_list(f"repos/{repo}/rules/branches/{branch}"):
        if not isinstance(rule, dict):
            raise unverified("github_invalid_response")
        if rule.get("type") == "merge_queue":
            merge_queue = True
        elif rule.get("type") == "required_status_checks":
            checks = (rule.get("parameters") or {}).get("required_status_checks")
            if not isinstance(checks, list):
                raise unverified("github_invalid_response")
            for item in checks:
                add(item, "integration_id")
    body = gh_get(f"repos/{repo}/branches/{branch}")
    protection = body.get("protection") if isinstance(body, dict) else None
    classic = (protection or {}).get("required_status_checks") or {}
    if (protection or {}).get("enabled") and classic.get("enforcement_level", "off") != "off":
        checks = classic.get("checks")
        if checks is None:
            checks = [{"context": context, "app_id": None} for context in classic.get("contexts") or []]
        if not isinstance(checks, list):
            raise unverified("github_invalid_response")
        for item in checks:
            add(item, "app_id")
    return required, merge_queue


def context_state(context: str, integration_id: int | None, runs: list, statuses: dict) -> dict:
    view = {"context": context, "integration_id": integration_id}
    matched = [run for run in runs if run.get("name") == context
               and (integration_id is None or (run.get("app") or {}).get("id") == integration_id)]
    if matched:
        # Any run still in flight may change the result; otherwise the newest run wins.
        latest = max(matched, key=lambda run: run.get("id") or 0)
        conclusion = latest.get("conclusion")
        if any(run.get("status") != "completed" for run in matched):
            state = "pending"
        elif conclusion in CHECK_PASSED_CONCLUSIONS:
            state = "success"
        elif conclusion == "failure":
            state = "failure"
        else:
            state = "error" if conclusion in CHECK_ERROR_CONCLUSIONS else "unknown"
        return {**view, "state": state, "source": "check_run", "check_run_id": latest.get("id"),
                "conclusion": conclusion, "runs": len(matched)}
    # Legacy statuses carry no app identity, so they satisfy only app-agnostic requirements.
    if integration_id is None and context in statuses:
        status = statuses[context]
        return {**view, "state": STATUS_STATES.get(status.get("state"), "unknown"), "source": "status",
                "status_id": status.get("id"), "conclusion": status.get("state")}
    return {**view, "state": "missing"}


def observed_contexts(runs: list, statuses: dict) -> list:
    """Every check context on the head, app-agnostic: the newest run wins unless one is in flight.

    A matched check-run records the app that reported it, so the evidence names the
    check and where it came from; a legacy status carries no app identity.
    """
    names: list = []
    for run in runs:
        name = run.get("name")
        if non_empty_string(name) and name not in names:
            names.append(name)
    for name in statuses:
        if name not in names:
            names.append(name)
    views = []
    for name in names:
        view = context_state(name, None, runs, statuses)
        run = next((item for item in runs if item.get("id") == view.get("check_run_id")), None)
        if run is not None:
            view["integration_id"] = (run.get("app") or {}).get("id")
        views.append(view)
    return views


def observe_ci(pr: dict, policy: dict) -> dict:
    """Check results for the registered PR's verified current head.

    `failed` lists every check the helper read as failed on that head, required
    by branch protection or not; it is what authorizes a repair attempt.
    `required` and `ci_state` report the branch-protection-required checks for
    readiness, and never gate an attempt.

    Raises EvidenceRefusal when the PR is not the registered open PR, when any
    read is incomplete, or when the head moves while it is being read.
    """
    repo = pr["repository"]
    head = read_pr_head(pr)
    required, merge_queue = required_checks(repo, pr["base_branch"])
    queue_only = set(policy.get("github", {}).get("merge_queue_only_checks") or []) if merge_queue else set()
    relevant = [item for item in required if item[0] not in queue_only]
    runs, _ = gh_counted(f"repos/{repo}/commits/{head}/check-runs", "check_runs")
    if any(not isinstance(run, dict) or run.get("head_sha") != head for run in runs):
        raise unverified("github_inconsistent_head")
    status_items, combined = gh_counted(f"repos/{repo}/commits/{head}/status", "statuses")
    if combined.get("sha") != head:
        raise unverified("github_inconsistent_head")
    statuses: dict = {}
    for item in status_items:
        if not isinstance(item, dict):
            raise unverified("github_invalid_response")
        known = statuses.get(item.get("context"))
        if known is None or (item.get("id") or 0) > (known.get("id") or 0):
            statuses[item.get("context")] = item
    if read_pr_head(pr) != head:
        raise EvidenceRefusal("head_changed_during_observation", head_sha=head)
    contexts = [context_state(context, integration_id, runs, statuses) for context, integration_id in relevant]
    states = {item["state"] for item in contexts}
    overall = next((state for state in CI_STATE_ORDER if state in states), "success")
    failed = [item for item in observed_contexts(runs, statuses) if item["state"] in CHECK_FAILED_STATES]
    pending = [item for item in observed_contexts(runs, statuses) if item["state"] in CHECK_PENDING_STATES]
    return {"pr_number": pr["number"], "head_sha": head, "ci_state": overall,
            "required": contexts, "failed": failed, "pending": pending,
            "merge_queue_only": sorted(context for context, _ in required if context in queue_only),
            "observed_at": now()}


def backoff_minutes(policy: dict, failure_class: str, retry_count: int) -> int:
    base = policy["classes"][failure_class][1]
    return min(base * policy["multiplier"] ** retry_count, policy["cap"]) if base else 0


def retry_state(row: sqlite3.Row, policy: dict) -> dict:
    failure_class = row["failure_class"] or "unclassified"
    remaining = max(policy["classes"][failure_class][0] - row["retry_count"], 0)
    due = row["next_retry_at"]
    if not due:
        updated = parse_time(row["updated_at"]) or utc_now()
        due = iso(updated + dt.timedelta(minutes=backoff_minutes(policy, failure_class, row["retry_count"])))
    return {"failure_class": failure_class, "retries_remaining": remaining, "next_retry_at": due}


def state_directory(create: bool = False) -> Path:
    policy = load_policy()
    relative = policy.get("execution", {}).get("state_relative_path")
    if relative != ".oce-lean-poc/state.sqlite3":
        fail("state_path_must_be_operator_verified_default")
    directory = workspace_root() / ".oce-lean-poc"
    if directory.is_symlink():
        fail("state_directory_is_symlink")
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    if not directory.is_dir():
        fail("state_not_initialized", 3)
    if stat.S_IMODE(directory.stat().st_mode) & 0o077:
        fail("state_directory_permissions_must_be_0700")
    return directory


def private_subdirectory(name: str) -> Path:
    path = state_directory() / name
    if path.is_symlink():
        fail(f"{name}_directory_is_symlink")
    path.mkdir(mode=0o700, exist_ok=True)
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        fail(f"{name}_directory_permissions_must_be_0700")
    return path


# v2 columns are appended last so fresh and migrated databases have identical column order.
SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflows (
  issue_key TEXT PRIMARY KEY,
  phase TEXT NOT NULL,
  input_fingerprint TEXT,
  policy_version TEXT NOT NULL,
  authorization_ref TEXT,
  waiting_reason TEXT,
  next_action TEXT,
  next_action_at TEXT,
  human_hold INTEGER NOT NULL DEFAULT 0,
  pr_json TEXT,
  updated_at TEXT NOT NULL,
  hold_reason TEXT,
  hold_id TEXT,
  hold_set_at TEXT
);
CREATE TABLE IF NOT EXISTS claims (
  issue_key TEXT PRIMARY KEY REFERENCES workflows(issue_key),
  run_id TEXT NOT NULL UNIQUE,
  action TEXT NOT NULL,
  acquired_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS claim_recoveries (
  issue_key TEXT NOT NULL,
  prior_run_id TEXT NOT NULL,
  action TEXT NOT NULL,
  operator_id TEXT NOT NULL,
  reason TEXT NOT NULL,
  evidence_json TEXT NOT NULL,
  recovered_at TEXT NOT NULL,
  PRIMARY KEY(issue_key, prior_run_id)
);
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  issue_key TEXT NOT NULL REFERENCES workflows(issue_key),
  action TEXT NOT NULL,
  outcome TEXT NOT NULL,
  phase TEXT NOT NULL,
  source_sha TEXT,
  pr_url TEXT,
  observed_head TEXT,
  workspace_path TEXT,
  result_digest TEXT NOT NULL,
  recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS effects (
  issue_key TEXT NOT NULL REFERENCES workflows(issue_key),
  effect_id TEXT NOT NULL,
  operation TEXT NOT NULL,
  status TEXT NOT NULL,
  external_id TEXT,
  verification TEXT,
  updated_at TEXT NOT NULL,
  run_id TEXT,
  expected TEXT,
  retry_count INTEGER NOT NULL DEFAULT 0,
  failure_class TEXT,
  next_retry_at TEXT,
  PRIMARY KEY(issue_key, effect_id)
);
CREATE TABLE IF NOT EXISTS evidence (
  issue_key TEXT NOT NULL REFERENCES workflows(issue_key),
  source TEXT NOT NULL,
  evidence_id TEXT NOT NULL,
  version TEXT NOT NULL,
  head_sha TEXT NOT NULL DEFAULT '',
  disposition TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(issue_key, source, evidence_id, version, head_sha)
);
CREATE TABLE IF NOT EXISTS attempts (
  issue_key TEXT NOT NULL REFERENCES workflows(issue_key),
  problem_key TEXT NOT NULL,
  run_id TEXT NOT NULL,
  attempt_number INTEGER NOT NULL,
  status TEXT NOT NULL,
  head_sha TEXT,
  updated_at TEXT NOT NULL,
  ci_evidence_json TEXT,
  PRIMARY KEY(issue_key, problem_key, run_id)
);
CREATE TABLE IF NOT EXISTS notifications (
  issue_key TEXT NOT NULL REFERENCES workflows(issue_key),
  event_key TEXT NOT NULL,
  event_type TEXT NOT NULL,
  status TEXT NOT NULL,
  summary_sha256 TEXT NOT NULL,
  requested_action_sha256 TEXT,
  channel_id TEXT,
  thread_ts TEXT,
  message_ts TEXT,
  updated_at TEXT NOT NULL,
  run_id TEXT,
  PRIMARY KEY(issue_key, event_key)
);
CREATE TABLE IF NOT EXISTS continuations (
  issue_key TEXT NOT NULL REFERENCES workflows(issue_key),
  hold_id TEXT NOT NULL,
  jira_comment_id TEXT NOT NULL,
  approver_account_id TEXT NOT NULL,
  comment_created TEXT NOT NULL,
  extension INTEGER NOT NULL,
  reason TEXT NOT NULL,
  comment_sha256 TEXT NOT NULL,
  run_id TEXT NOT NULL,
  iterations_used INTEGER NOT NULL,
  limit_before INTEGER NOT NULL,
  limit_after INTEGER NOT NULL,
  granted_at TEXT NOT NULL,
  PRIMARY KEY(issue_key, hold_id),
  UNIQUE(issue_key, jira_comment_id)
);
CREATE TABLE IF NOT EXISTS hold_releases (
  issue_key TEXT NOT NULL REFERENCES workflows(issue_key),
  hold_id TEXT NOT NULL,
  hold_reason TEXT NOT NULL,
  basis TEXT NOT NULL CHECK(basis IN ('approval', 'continuation', 'terminal_pr')),
  jira_comment_id TEXT,
  approver_account_id TEXT,
  comment_created TEXT,
  reason TEXT NOT NULL,
  comment_sha256 TEXT,
  run_id TEXT NOT NULL,
  released_at TEXT NOT NULL,
  PRIMARY KEY(issue_key, hold_id),
  UNIQUE(issue_key, jira_comment_id)
);
CREATE TABLE IF NOT EXISTS write_runs (
  issue_key TEXT NOT NULL REFERENCES workflows(issue_key),
  run_id TEXT NOT NULL,
  started_at TEXT NOT NULL,
  writes INTEGER NOT NULL,
  PRIMARY KEY(issue_key, run_id)
);
CREATE TABLE IF NOT EXISTS events (
  event_id INTEGER PRIMARY KEY AUTOINCREMENT,
  occurred_at TEXT NOT NULL,
  event_type TEXT NOT NULL,
  issue_key TEXT NOT NULL,
  run_id TEXT,
  subject TEXT,
  detail_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS workflows_due_idx ON workflows(phase, next_action_at);
CREATE INDEX IF NOT EXISTS effects_pending_idx ON effects(status, updated_at);
"""

V2_COLUMNS = {
    "workflows": (("hold_reason", "TEXT"), ("hold_id", "TEXT"), ("hold_set_at", "TEXT")),
    "effects": (("run_id", "TEXT"), ("expected", "TEXT"), ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
                ("failure_class", "TEXT"), ("next_retry_at", "TEXT")),
    "notifications": (("run_id", "TEXT"),),
    "attempts": (("ci_evidence_json", "TEXT"),),
}
CLAIM_RECOVERIES_SCHEMA = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS claim_recoveries"):
                                 SCHEMA.index("CREATE TABLE IF NOT EXISTS runs")]
CONTINUATIONS_SCHEMA = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS continuations"):
                              SCHEMA.index("CREATE TABLE IF NOT EXISTS hold_releases")]
HOLD_RELEASES_SCHEMA = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS hold_releases"):
                              SCHEMA.index("CREATE TABLE IF NOT EXISTS write_runs")]
WRITE_RUNS_SCHEMA = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS write_runs"):
                           SCHEMA.index("CREATE TABLE IF NOT EXISTS events")]
EVENTS_SCHEMA = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS events"):
                       SCHEMA.index("CREATE INDEX IF NOT EXISTS workflows_due_idx")]
# Tables a schema-2 database may predate; `connect` adds any that are missing.
ADDITIVE_TABLES = {"continuations": CONTINUATIONS_SCHEMA, "hold_releases": HOLD_RELEASES_SCHEMA,
                   "write_runs": WRITE_RUNS_SCHEMA, "events": EVENTS_SCHEMA}


def database_path(directory: Path, must_exist: bool = True) -> Path:
    path = directory / "state.sqlite3"
    if path.is_symlink():
        fail("state_database_is_symlink")
    if path.exists():
        if not path.is_file() or stat.S_IMODE(path.stat().st_mode) & 0o077:
            fail("state_database_permissions_must_be_0600")
    elif must_exist:
        fail("state_not_initialized", 3)
    return path


def open_database(path: Path, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5.0, isolation_level=None)
    else:
        connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.execute("PRAGMA foreign_keys = ON")
    if not read_only:
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA journal_mode = DELETE")
    return connection


def stored_schema_version(connection: sqlite3.Connection) -> str | None:
    try:
        row = connection.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()
    except sqlite3.Error:
        return None
    return row["value"] if row else None


def missing_additive_tables(connection: sqlite3.Connection) -> list[str]:
    present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return [name for name in ADDITIVE_TABLES if name not in present]


def add_missing_tables(path: Path) -> None:
    """Create the additive tables a schema-2 database lacks. CREATE only: existing rows are never touched."""
    connection = open_database(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        for name in missing_additive_tables(connection):
            connection.execute(ADDITIVE_TABLES[name].strip().rstrip(";"))
        connection.commit()
    except sqlite3.Error:
        if connection.in_transaction:
            connection.rollback()
        fail("state_upgrade_failed")
    finally:
        connection.close()


def connect(read_only: bool = False) -> sqlite3.Connection:
    path = database_path(state_directory())
    connection = open_database(path, read_only=read_only)
    version = stored_schema_version(connection)
    if version != str(SCHEMA_VERSION):
        connection.close()
        if version is None:
            fail("state_schema_missing")
        if version == "1":
            fail("state_schema_requires_migration", 3, schema_version=1)
        fail("unsupported_state_schema")
    if missing_additive_tables(connection):
        connection.close()
        add_missing_tables(path)
        connection = open_database(path, read_only=read_only)
    return connection


@contextlib.contextmanager
def write_transaction():
    """One BEGIN IMMEDIATE transaction; SystemExit and errors roll back.

    Output is held until COMMIT succeeds, so a failed commit never follows a
    printed result. A refusal (SystemExit) still emits its output.
    """
    connection = connect()
    buffered = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffered):
            connection.execute("BEGIN IMMEDIATE")
            yield connection
        if connection.in_transaction:
            connection.commit()
    except sqlite3.Error:
        if connection.in_transaction:
            connection.rollback()
        fail("state_write_failed")
    except SystemExit:
        if connection.in_transaction:
            connection.rollback()
        sys.stdout.write(buffered.getvalue())
        raise
    except BaseException:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()
    sys.stdout.write(buffered.getvalue())


def init_db() -> None:
    directory = state_directory(create=True)
    path = database_path(directory, must_exist=False)
    if not path.exists():
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
    connection = open_database(path)
    try:
        version = stored_schema_version(connection)
        if version == "1":
            fail("state_schema_requires_migration", 3, schema_version=1)
        if version not in (None, str(SCHEMA_VERSION)):
            fail("unsupported_state_schema")
        connection.executescript(SCHEMA)
        private_subdirectory("runs")
        connection.execute("INSERT OR IGNORE INTO metadata(key,value) VALUES('schema_version',?)", (str(SCHEMA_VERSION),))
        connection.execute("INSERT OR IGNORE INTO metadata(key,value) VALUES('bundle_version',?)", (BUNDLE_VERSION,))
        output({"ok": True, "status": "initialized", "schema_version": SCHEMA_VERSION})
    finally:
        connection.close()


def table_counts(connection: sqlite3.Connection) -> dict:
    tables = [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {table: connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] for table in tables}


def backup_database(path: Path, version: str) -> Path:
    """Copy via a separate read connection; the caller's BEGIN IMMEDIATE blocks writers meanwhile."""
    backups = private_subdirectory("backups")
    target = backups / f"state-v{version}-{utc_now().strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}.sqlite3"
    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    source = open_database(path, read_only=True)
    copy = sqlite3.connect(target)
    try:
        source.backup(copy)
        integrity = copy.execute("PRAGMA integrity_check").fetchone()[0]
        copied_version = copy.execute("SELECT value FROM metadata WHERE key='schema_version'").fetchone()[0]
        if integrity != "ok" or copied_version != version or table_counts(copy) != table_counts(source):
            fail("state_backup_verification_failed")
    finally:
        copy.close()
        source.close()
    return target


def pr_problem(pr: object, policy: dict) -> str | None:
    if not isinstance(pr, dict) or set(pr) != PR_FIELDS:
        return "invalid_pr"
    github = policy.get("github", {})
    if (pr["repository"] != github.get("upstream") or pr["head_repository"] != github.get("publish_repository")
            or pr["base_branch"] != github.get("base_branch")):
        return "pr_outside_registered_repositories"
    if type(pr["number"]) is not int or pr["number"] < 1:
        return "invalid_pr_number"
    if pr["url"] != f"https://github.com/{github.get('upstream')}/pull/{pr['number']}":
        return "invalid_pr_url"
    prefix = github.get("branch_prefix") or ""
    branch = pr["head_branch"]
    if not prefix or not isinstance(branch, str) or not branch.startswith(prefix) \
            or not BRANCH_SUFFIX_RE.fullmatch(branch[len(prefix):]):
        return "invalid_pr_head_branch"
    if not isinstance(pr["is_draft"], bool) or pr["state"] not in {"open", "merged", "closed"}:
        return "invalid_pr_state"
    return None


def v2_phase(phase: str, bound: bool) -> str:
    if phase in {"following_up", "waiting_human"}:
        return "draft_open" if bound else "triaged"
    return "triaged" if phase == "awaiting_authorization" else phase


def stored_pr_problem(pr_json: str, policy: dict) -> str | None:
    try:
        return pr_problem(json.loads(pr_json), policy)
    except json.JSONDecodeError:
        return "invalid_pr_json"


def legacy_effect_problem(operation: str, status: str, verification: str | None) -> str | None:
    """Why a schema-1 effect cannot be carried into schema 2 as-is.

    Schema-2 guards match effects by exact operation, so an effect that may
    still be retried or may already have been applied needs one. A verified
    effect is history, and Slack delivery is journaled in `notifications`.
    """
    if operation in OPERATIONS:
        # Only effect-start leaves an `intent`, with its --expected in `verification`.
        if operation == "jira_status" and status == "intent" and verification \
                and not JIRA_TRANSITION_RE.fullmatch(verification):
            return "invalid_legacy_jira_transition"
        return None
    candidates = PENDING_TARGET_OPERATIONS.get(operation)
    if candidates is None:
        return "unknown_effect_operation"
    if len(candidates) == 1 or status == "verified":
        return None
    if not candidates:
        return "unresolved_legacy_slack_effect" if status == "unknown" else None
    return "ambiguous_legacy_effect_operation"


def migration_blockers(connection: sqlite3.Connection, policy: dict, legacy_operations: dict,
                       cleared_prs: set) -> list[dict]:
    """Schema-1 rows with no safe schema-2 equivalent; an operator must resolve them first."""
    blockers = []
    for row in connection.execute("SELECT issue_key,phase,pr_json FROM workflows ORDER BY issue_key").fetchall():
        phase, problem = row["phase"], None
        pr_json = None if row["issue_key"] in cleared_prs else row["pr_json"]
        if phase not in LIFECYCLE_PHASES | LEGACY_PHASES:
            problem = "unknown_phase"
        elif pr_json:
            problem = stored_pr_problem(pr_json, policy)
            if not problem and json.loads(pr_json)["state"] in CLOSED_PR_STATES \
                    and v2_phase(phase, True) not in TERMINAL_PHASES:
                problem = "pr_state_conflicts_with_phase"
        elif phase in PR_PHASES:
            problem = "pr_phase_without_registered_pr"
        if problem:
            blockers.append({"issue_key": row["issue_key"], "phase": phase, "problem": problem})
    for row in connection.execute(
            "SELECT issue_key,effect_id,operation,status,verification FROM effects ORDER BY issue_key,effect_id"):
        operation = legacy_operations.get((row["issue_key"], row["effect_id"]), row["operation"])
        problem = legacy_effect_problem(operation, row["status"], row["verification"])
        if problem:
            blocker = {"issue_key": row["issue_key"], "effect_id": row["effect_id"], "operation": operation,
                       "status": row["status"], "problem": problem}
            if problem == "ambiguous_legacy_effect_operation":
                blocker["candidate_operations"] = sorted(PENDING_TARGET_OPERATIONS[operation])
            blockers.append(blocker)
    return blockers


def check_migration_resolutions(connection: sqlite3.Connection, policy: dict, legacy_operations: dict,
                                cleared_prs: set) -> None:
    """Operator resolutions may only name an ambiguous schema-1 operation or an unusable PR binding."""
    for (key, effect_id), operation in legacy_operations.items():
        row = connection.execute("SELECT operation FROM effects WHERE issue_key=? AND effect_id=?",
                                 (key, effect_id)).fetchone()
        candidates = PENDING_TARGET_OPERATIONS.get(row["operation"], set()) if row else set()
        if len(candidates) < 2 or operation not in candidates:
            fail("invalid_legacy_operation_resolution", issue_key=key, effect_id=effect_id, operation=operation,
                 stored_operation=row["operation"] if row else None)
    for key in sorted(cleared_prs):
        row = connection.execute("SELECT pr_json FROM workflows WHERE issue_key=?", (key,)).fetchone()
        if not row or not row["pr_json"] or not stored_pr_problem(row["pr_json"], policy):
            fail("invalid_pr_clear_resolution", issue_key=key)


def migrate_v1_to_v2(connection: sqlite3.Connection, legacy_operations: dict, cleared_prs: set) -> dict:
    """Upgrade a schema-1 database that has no `migration_blockers`."""
    report = {"phase_changes": [], "holds_set": [], "cleared_next_action_at": [], "cleared_pr_bindings": [],
              "renamed_effect_operations": [], "operator_effect_operations": [], "expected_from_verification": [],
              "legacy_effect_operations": [], "adopted_by_active_claims": [], "active_claims": []}
    for table, columns in V2_COLUMNS.items():
        existing = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
        for name, declaration in columns:
            if name not in existing:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
    # execute(), not executescript(): executescript would COMMIT the open transaction.
    connection.execute(CLAIM_RECOVERIES_SCHEMA.strip().rstrip(";"))
    connection.execute(CONTINUATIONS_SCHEMA.strip().rstrip(";"))
    connection.execute(HOLD_RELEASES_SCHEMA.strip().rstrip(";"))
    connection.execute(WRITE_RUNS_SCHEMA.strip().rstrip(";"))
    connection.execute(EVENTS_SCHEMA.strip().rstrip(";"))

    for workflow in connection.execute("SELECT * FROM workflows ORDER BY issue_key").fetchall():
        key, pr_json = workflow["issue_key"], workflow["pr_json"]
        if key in cleared_prs:
            report["cleared_pr_bindings"].append({"issue_key": key, "pr_json": pr_json})
            pr_json = None
        phase = v2_phase(workflow["phase"], bool(pr_json))
        hold = "human_requested" if workflow["human_hold"] or workflow["phase"] == "waiting_human" else None
        waiting_reason = workflow["waiting_reason"]
        if workflow["phase"] == "awaiting_authorization":
            hold = "needs_authorization"
            waiting_reason = waiting_reason or "awaiting_authorization"
        if phase != workflow["phase"]:
            report["phase_changes"].append({"issue_key": key, "from": workflow["phase"], "to": phase})
        next_action_at = workflow["next_action_at"]
        if next_action_at is not None and parse_time(next_action_at) is None:
            report["cleared_next_action_at"].append({"issue_key": key, "value": next_action_at})
            next_action_at = None
        hold_id = f"{key}:migrated-v1" if hold else None
        if hold:
            report["holds_set"].append({"issue_key": key, "hold_reason": hold, "hold_id": hold_id})
        connection.execute(
            "UPDATE workflows SET phase=?,waiting_reason=?,next_action_at=?,human_hold=?,"
            "hold_reason=?,hold_id=?,hold_set_at=?,pr_json=? WHERE issue_key=?",
            (phase, waiting_reason, next_action_at, int(bool(hold)), hold, hold_id,
             workflow["updated_at"] if hold else None, pr_json, key))

    for (key, effect_id), operation in sorted(legacy_operations.items()):
        stored = connection.execute("SELECT operation FROM effects WHERE issue_key=? AND effect_id=?",
                                    (key, effect_id)).fetchone()["operation"]
        report["operator_effect_operations"].append(
            {"issue_key": key, "effect_id": effect_id, "from": stored, "to": operation})
        connection.execute("UPDATE effects SET operation=? WHERE issue_key=? AND effect_id=?",
                           (operation, key, effect_id))
    for target, candidates in sorted(PENDING_TARGET_OPERATIONS.items()):
        if len(candidates) != 1 or target in candidates:
            continue
        (operation,) = candidates
        for row in connection.execute("SELECT issue_key,effect_id FROM effects WHERE operation=? "
                                      "ORDER BY issue_key,effect_id", (target,)).fetchall():
            report["renamed_effect_operations"].append(
                {"issue_key": row["issue_key"], "effect_id": row["effect_id"], "from": target, "to": operation})
        connection.execute("UPDATE effects SET operation=? WHERE operation=?", (operation, target))
    # Schema 1 stored effect-start's --expected in `verification`, and only effect-start leaves an
    # `intent`. Elsewhere `verification` is a read-back or pending reason and stays where it is.
    report["expected_from_verification"] = [dict(row) for row in connection.execute(
        "SELECT issue_key,effect_id,verification AS expected FROM effects "
        "WHERE status='intent' AND verification IS NOT NULL ORDER BY issue_key,effect_id")]
    connection.execute("UPDATE effects SET expected=verification,verification=NULL "
                       "WHERE status='intent' AND verification IS NOT NULL")
    placeholders = ",".join("?" * len(OPERATIONS))
    report["legacy_effect_operations"] = [dict(row) for row in connection.execute(
        f"SELECT issue_key,effect_id,operation,status FROM effects WHERE operation NOT IN ({placeholders}) "
        "ORDER BY issue_key,effect_id", sorted(OPERATIONS))]

    # Attribute an active v1 claim's unresolved entries to it so scoped recovery still refuses them.
    for claim in connection.execute("SELECT issue_key,run_id FROM claims ORDER BY issue_key").fetchall():
        report["active_claims"].append(dict(claim))
        effects = connection.execute(
            "UPDATE effects SET run_id=? WHERE issue_key=? AND run_id IS NULL "
            "AND status IN ('intent','pending','unknown')", (claim["run_id"], claim["issue_key"])).rowcount
        notifications = connection.execute(
            "UPDATE notifications SET run_id=? WHERE issue_key=? AND run_id IS NULL "
            "AND status IN ('pending','unknown')", (claim["run_id"], claim["issue_key"])).rowcount
        if effects or notifications:
            report["adopted_by_active_claims"].append(
                {"issue_key": claim["issue_key"], "run_id": claim["run_id"], "effects": effects,
                 "notifications": notifications})

    connection.execute("UPDATE metadata SET value=? WHERE key='schema_version'", (str(SCHEMA_VERSION),))
    connection.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('migrated_from_schema','1')")
    connection.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('migrated_at',?)", (now(),))
    return report


def cmd_migrate(args) -> None:
    """Operator action: back up and upgrade a v1 database in one transaction."""
    policy = load_policy()
    legacy_operations = {}
    for key, effect_id, operation in args.legacy_operation:
        identity = (checked_issue(key), checked_token(effect_id, "effect_id"))
        if legacy_operations.setdefault(identity, operation) != operation:
            fail("conflicting_legacy_operation_resolution", issue_key=key, effect_id=effect_id)
    cleared_prs = {checked_issue(key) for key in args.clear_invalid_pr}
    directory = state_directory()
    path = database_path(directory)
    connection = open_database(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        version = stored_schema_version(connection)
        if version == str(SCHEMA_VERSION):
            connection.rollback()
            output({"ok": True, "status": "already_current", "schema_version": SCHEMA_VERSION})
            return
        if version != "1":
            fail("state_schema_missing" if version is None else "unsupported_state_schema")
        check_migration_resolutions(connection, policy, legacy_operations, cleared_prs)
        blockers = migration_blockers(connection, policy, legacy_operations, cleared_prs)
        if blockers:
            connection.rollback()
            fail("state_migration_requires_operator_review", blockers=blockers)
        backup = backup_database(path, version)
        report = migrate_v1_to_v2(connection, legacy_operations, cleared_prs)
        connection.commit()
        output({"ok": True, "status": "migrated", "from_schema_version": 1, "schema_version": SCHEMA_VERSION,
                "backup": str(backup.relative_to(directory)), "report": report})
    except sqlite3.OperationalError as error:
        if connection.in_transaction:
            connection.rollback()
        fail("state_busy" if "locked" in str(error) else "state_migration_failed")
    except sqlite3.Error:
        if connection.in_transaction:
            connection.rollback()
        fail("state_migration_failed")
    except BaseException:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def begin(connection: sqlite3.Connection) -> None:
    connection.execute("BEGIN IMMEDIATE")


def ensure_workflow(connection: sqlite3.Connection, key: str) -> sqlite3.Row:
    connection.execute(
        "INSERT OR IGNORE INTO workflows(issue_key,phase,policy_version,updated_at) VALUES(?,?,?,?)",
        (key, "discovered", BUNDLE_VERSION, now()),
    )
    return connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()


def require_claim(connection: sqlite3.Connection, key: str, run_id: str, action: str | None = None) -> sqlite3.Row:
    row = connection.execute("SELECT * FROM claims WHERE issue_key=?", (key,)).fetchone()
    if not row or row["run_id"] != run_id or (action and row["action"] != action):
        fail("claim_not_owned", 4)
    return row


def hold_detail(workflow: sqlite3.Row) -> dict:
    return {"hold_reason": workflow["hold_reason"], "hold_id": workflow["hold_id"]}


def run_consumed(connection: sqlite3.Connection, run_id: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM runs WHERE run_id=? UNION ALL SELECT 1 FROM claim_recoveries WHERE prior_run_id=? LIMIT 1",
        (run_id, run_id)).fetchone() is not None


def jira_target(expected: str | None) -> str | None:
    match = JIRA_TRANSITION_RE.fullmatch(expected) if expected else None
    return match["target"].casefold() if match else None


def blocking_effect(connection: sqlite3.Connection, key: str, effect_id: str, operation: str,
                    expected: str | None) -> sqlite3.Row | None:
    if operation in ONE_PER_ISSUE_OPERATIONS:
        statuses = None
    elif operation in ONE_OPEN_PER_TARGET_OPERATIONS:
        statuses = BLOCKING_STATUSES
    else:
        return None
    target = jira_target(expected) if operation == "jira_status" else None
    rows = connection.execute(
        "SELECT effect_id,status,expected FROM effects WHERE issue_key=? AND operation=? AND effect_id<>? "
        "ORDER BY updated_at,effect_id", (key, operation, effect_id)).fetchall()
    for row in rows:
        if statuses is not None and row["status"] not in statuses:
            continue
        if operation == "jira_status":
            other = jira_target(row["expected"])
            if target and other and target != other:
                continue
        return row
    return None


def checked_expected(operation: str, expected: str | None) -> None:
    if operation == "jira_status" and expected and not JIRA_TRANSITION_RE.fullmatch(expected):
        fail("invalid_jira_transition", expected=expected)
    if operation in CHECK_HEAD_OPERATIONS:
        if not expected or not CHECK_HEAD_EXPECTED_RE.fullmatch(expected):
            fail("invalid_expected_effect", operation=operation)
        if operation == "pr_comment" and not expected.startswith("blocked@"):
            fail("invalid_expected_effect", operation=operation)


def checked_effect_expected(operation: str, value: str) -> str | None:
    """Parse `--expected`: a `check@head` pair for GitHub notices, a bare token otherwise."""
    if not value:
        return None
    if operation in CHECK_HEAD_OPERATIONS:
        if not CHECK_HEAD_EXPECTED_RE.fullmatch(value):
            fail("invalid_expected_effect", operation=operation)
        return value
    return checked_token(value, "expected_effect")


def older_than(value: str | None, seconds: int) -> bool:
    """True when `value` parses and is at least `seconds` old; unparseable fails closed."""
    moment = parse_time(value) if value else None
    return moment is not None and utc_now() - moment >= dt.timedelta(seconds=seconds)


def effect_guard(connection: sqlite3.Connection, key: str, workflow: sqlite3.Row, action: str, run_id: str,
                 effect_id: str, operation: str, expected: str | None) -> None:
    """Refuse a new or re-armed intent that the workflow state does not allow."""
    if operation not in ACTION_OPERATIONS[action]:
        refuse("operation_not_allowed_for_action", action=action, operation=operation)
    if operation in CODE_WRITE_OPERATIONS:
        if workflow["phase"] in TERMINAL_PHASES:
            refuse("terminal_phase", phase=workflow["phase"])
        if workflow["hold_reason"]:
            refuse("on_hold", **hold_detail(workflow))
    if operation in {"publish_branch", "create_draft_pr"} and workflow["pr_json"]:
        refuse("pr_already_registered", operation=operation)
    if operation == "request_review":
        # A review request notifies a human, so it is not made from a held or
        # finished workflow, and it needs a registered PR to name.
        if workflow["phase"] in TERMINAL_PHASES:
            refuse("terminal_phase", phase=workflow["phase"])
        if workflow["hold_reason"]:
            refuse("on_hold", **hold_detail(workflow))
        if not workflow["pr_json"]:
            refuse("pr_not_registered", operation=operation)
    if operation in {"ci_rerun", "pr_comment"}:
        # Both name a registered PR, and `ci_rerun` starts a GitHub action, so it is
        # not made from a held or finished workflow. `pr_comment` is a notice, which
        # may still be posted after a hold or a terminal phase.
        if not workflow["pr_json"]:
            refuse("pr_not_registered", operation=operation)
        if operation == "ci_rerun":
            if workflow["phase"] in TERMINAL_PHASES:
                refuse("terminal_phase", phase=workflow["phase"])
            if workflow["hold_reason"]:
                refuse("on_hold", **hold_detail(workflow))
        # A rerun answers one check on one head and is bounded to one per
        # `CI_RECHALLENGE_SECONDS` there, so a frozen red head is re-challenged rather than
        # left silent; a notice answers one blocked head for good, whatever the earlier
        # attempt's outcome. Reusing the same effect ID stays reconciliation.
        existing = connection.execute(
            "SELECT effect_id,updated_at FROM effects WHERE issue_key=? AND operation=? AND expected=? AND effect_id<>? "
            "ORDER BY updated_at DESC,effect_id DESC LIMIT 1", (key, operation, expected, effect_id)).fetchone()
        if existing and not (operation == "ci_rerun" and older_than(existing["updated_at"], CI_RECHALLENGE_SECONDS)):
            refuse("one_rerun_per_check_head" if operation == "ci_rerun" else "one_notice_per_head",
                   operation=operation, expected=expected, existing_effect_id=existing["effect_id"])
    if operation == "update_branch":
        # A push is part of this run's single repair iteration, and a run pushes at most once,
        # whatever effect ID it uses or whether it re-arms an earlier held push.
        if not connection.execute("SELECT 1 FROM attempts WHERE issue_key=? AND run_id=? AND status='running'",
                                  (key, run_id)).fetchone():
            refuse("repair_attempt_required")
        if connection.execute("SELECT 1 FROM effects WHERE issue_key=? AND run_id=? AND operation='update_branch'",
                              (key, run_id)).fetchone():
            refuse("one_update_branch_per_run")
    blocker = blocking_effect(connection, key, effect_id, operation, expected)
    if blocker:
        refuse("unresolved_effect_for_target", operation=operation,
               blocking_effect_id=blocker["effect_id"], blocking_status=blocker["status"])


def lease_expiry(connection: sqlite3.Connection, key: str, claim: sqlite3.Row) -> dict | None:
    """The expired claim's age and uncertain entries, or None while it is inside its lease.

    A claim expires only after the run budget plus `LEASE_GRACE_SECONDS`, by which
    time `refuse_expired_run` has already stopped the owning run from writing.
    """
    elapsed = claim_age(claim)
    if elapsed is None:
        return None
    budget = run_budget_seconds()
    if elapsed <= dt.timedelta(seconds=budget + LEASE_GRACE_SECONDS):
        return None
    return {"age_seconds": int(elapsed.total_seconds()), "run_budget_seconds": budget,
            "uncertain": uncertain_run_entries(connection, key, claim["run_id"])}


def take_over_expired_claim(connection: sqlite3.Connection, key: str, claim: sqlite3.Row, lease: dict) -> None:
    """Consume a dead run's claim after proving it cannot write and left nothing blocking.

    Idempotent effects are left as they are for the next run to reconcile, and
    pending/unknown notifications are held rather than resent. The old run ID
    stays consumed through the `claim_recoveries` row, exactly as an operator
    recovery would consume it, so it can never claim again.
    """
    prior = claim["run_id"]
    uncertain = lease["uncertain"]
    held_notifications = []
    for notification in uncertain["notifications"]:
        connection.execute("UPDATE notifications SET status='held',updated_at=? WHERE issue_key=? AND event_key=?",
                           (now(), key, notification["event_key"]))
        emit(connection, "notification.outcome", key, prior, notification["event_key"],
             notification_type=notification["event_type"], status="held")
        held_notifications.append(notification["event_key"])
    if not connection.execute("SELECT 1 FROM claim_recoveries WHERE issue_key=? AND prior_run_id=?",
                              (key, prior)).fetchone():
        evidence = [f"claim_age_seconds:{lease['age_seconds']}",
                    f"run_budget_seconds:{lease['run_budget_seconds']}",
                    f"lease_grace_seconds:{LEASE_GRACE_SECONDS}",
                    f"blocking_effects:{len(uncertain['blocking_effects'])}",
                    f"reconcilable_effects:{len(uncertain['reconcilable_effects'])}",
                    f"held_notifications:{len(held_notifications)}"]
        evidence += [f"notification_held:{event_key}" for event_key in held_notifications]
        connection.execute(
            "INSERT INTO claim_recoveries(issue_key,prior_run_id,action,operator_id,reason,evidence_json,recovered_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (key, prior, claim["action"], "lease-expired", "run_budget_expired",
             json.dumps(evidence, separators=(",", ":")), now()))
    # The interrupted iteration stays counted against the repair budget.
    interrupted = connection.execute(
        "UPDATE attempts SET status='interrupted',updated_at=? WHERE issue_key=? AND run_id=? AND status='running'",
        (now(), key, prior)).rowcount
    deleted = connection.execute("DELETE FROM claims WHERE issue_key=? AND run_id=?", (key, prior)).rowcount
    if deleted != 1:
        fail("claim_changed_during_takeover")
    emit(connection, "claim.expired", key, prior, action=claim["action"], operator_id="lease-expired",
         reason="run_budget_expired", age_seconds=lease["age_seconds"],
         run_budget_seconds=lease["run_budget_seconds"],
         blocking_effects=len(uncertain["blocking_effects"]),
         reconcilable_effects=len(uncertain["reconcilable_effects"]),
         held_notifications=held_notifications, interrupted_attempts=interrupted)


def acquire_claim(connection: sqlite3.Connection, key: str, run_id: str, action: str) -> dict:
    """The `claim` command's guards and insertion, shared with `triage-publish`.

    Returns a fresh claim's response, or `already_owned` for the same run and
    action. An expired claim is taken over when it left nothing a blind retry
    could damage.
    """
    workflow = ensure_workflow(connection, key)
    row = connection.execute("SELECT run_id,action,acquired_at FROM claims WHERE issue_key=?", (key,)).fetchone()
    took_over = None
    if row:
        if row["run_id"] == run_id and row["action"] == action:
            return {"ok": True, "status": "already_owned", "issue_key": key, "run_id": run_id}
        lease = lease_expiry(connection, key, row) if row["run_id"] != run_id else None
        if lease and lease["uncertain"]["blocking_effects"]:
            # Only an effect a blind retry could damage still needs an operator.
            refuse("held", issue_key=key, owner_run_id=row["run_id"], lease_expired=True,
                   prior_run_id=row["run_id"], age_seconds=lease["age_seconds"],
                   run_budget_seconds=lease["run_budget_seconds"],
                   uncertain_effects=lease["uncertain"]["blocking_effects"])
        if lease:
            take_over_expired_claim(connection, key, row, lease)
            took_over = {"prior_run_id": row["run_id"], "age_seconds": lease["age_seconds"],
                         "reconcile": lease["uncertain"]["reconcilable_effects"],
                         "held_notifications": [item["event_key"]
                                                for item in lease["uncertain"]["notifications"]]}
        else:
            refuse("held", issue_key=key, owner_run_id=row["run_id"])
    if run_consumed(connection, run_id):
        refuse("run_id_consumed", run_id=run_id)
    # `claims.run_id` is UNIQUE. A serial batch must derive a per-PR id
    # `<RUN_ID>-<issue_key>`; reusing one id across PRs would otherwise raise an
    # uncaught IntegrityError on the second INSERT. Refuse it cleanly instead.
    holder = connection.execute("SELECT issue_key FROM claims WHERE run_id=?", (run_id,)).fetchone()
    if holder and holder["issue_key"] != key:
        refuse("run_id_already_claimed", run_id=run_id, issue_key=holder["issue_key"])
    # A terminal issue only needs follow-up: pending synchronization and agreed reporting.
    if action != "followup" and workflow["phase"] in TERMINAL_PHASES:
        refuse("terminal_phase", phase=workflow["phase"])
    if action == "autofix":
        if workflow["hold_reason"]:
            refuse("on_hold", **hold_detail(workflow))
        due = parse_time(workflow["next_action_at"])
        if due and due > utc_now():
            refuse("not_due", next_action_at=workflow["next_action_at"])
        # Autofix does its model work before its first write, so refuse it early. This is a
        # courtesy; the binding check is `authorize_write` at the first write.
        daily = write_budget(connection, key, budget_limits())
        if daily["used"] >= daily["limit"]:
            refuse_daily_budget(connection, key, run_id, daily)
    connection.execute("INSERT INTO claims(issue_key,run_id,action,acquired_at) VALUES(?,?,?,?)",
                       (key, run_id, action, now()))
    emit(connection, "claim.acquired", key, run_id, action=action, phase=workflow["phase"])
    response = {"ok": True, "status": "claimed", "issue_key": key, "run_id": run_id, "action": action,
                "phase": workflow["phase"], **hold_detail(workflow)}
    if took_over:
        response["took_over"] = took_over
    return response


def cmd_claim(args) -> None:
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    with write_transaction() as connection:
        response = acquire_claim(connection, key, run_id, args.action)
    output(response)


def release_claim(connection: sqlite3.Connection, key: str, run_id: str) -> None:
    """Delete the claim in the caller's transaction, refused until the run result is recorded."""
    require_claim(connection, key, run_id)
    recorded = connection.execute("SELECT 1 FROM runs WHERE issue_key=? AND run_id=?", (key, run_id)).fetchone()
    if not recorded:
        fail("record_result_before_release")
    connection.execute("DELETE FROM claims WHERE issue_key=? AND run_id=?", (key, run_id))
    emit(connection, "claim.released", key, run_id)


def cmd_release(args) -> None:
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    with write_transaction() as connection:
        release_claim(connection, key, run_id)
    output({"ok": True, "status": "released", "issue_key": key, "run_id": run_id})


def cmd_abandon(args) -> None:
    """A run that made no external writes releases its own claim without recording a result."""
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    reason = checked_token(args.reason, "abandon_reason")
    with write_transaction() as connection:
        claim = require_claim(connection, key, run_id)
        effects = connection.execute(
            "SELECT effect_id FROM effects WHERE issue_key=? AND run_id=? ORDER BY effect_id",
            (key, run_id)).fetchall()
        if effects:
            refuse("abandon_has_effects", effect_ids=[row["effect_id"] for row in effects])
        # Past the run budget a never-sent notification is held, not resent and
        # not a reason to leave the ticket stuck.
        held_notifications = hold_unproven_notifications(connection, key, run_id, claim)
        notifications = connection.execute(
            "SELECT event_key FROM notifications WHERE issue_key=? AND run_id=? ORDER BY event_key",
            (key, run_id)).fetchall()
        blocking = [row["event_key"] for row in notifications if row["event_key"] not in held_notifications]
        if blocking:
            refuse("abandon_has_notifications", event_keys=blocking)
        attempt = connection.execute(
            "SELECT problem_key FROM attempts WHERE issue_key=? AND run_id=? AND status='running' "
            "ORDER BY problem_key", (key, run_id)).fetchone()
        if attempt:
            refuse("abandon_has_attempt", problem_key=attempt["problem_key"])
        # The abandoned run ID stays consumed, exactly as a recovery would consume it.
        evidence = [f"notification_held:{event_key}" for event_key in held_notifications]
        connection.execute(
            "INSERT INTO claim_recoveries(issue_key,prior_run_id,action,operator_id,reason,evidence_json,recovered_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (key, run_id, claim["action"], "self", reason, json.dumps(evidence, separators=(",", ":")), now()))
        deleted = connection.execute("DELETE FROM claims WHERE issue_key=? AND run_id=?", (key, run_id)).rowcount
        if deleted != 1:
            fail("claim_changed_during_abandon")
        emit(connection, "claim.abandoned", key, run_id, action=claim["action"], reason=reason,
             held_notifications=held_notifications)
        response = {"ok": True, "status": "abandoned", "issue_key": key, "run_id": run_id, "reason": reason}
        if held_notifications:
            response["held_notifications"] = held_notifications
        output(response)


def cmd_recover(args) -> None:
    """Operator recovery for a stopped run that never recorded its result."""
    key = checked_issue(args.issue)
    prior_run_id = checked_token(args.run_id, "run_id")
    operator_id = checked_token(args.operator, "operator_id")
    reason = checked_token(args.reason, "recovery_reason")
    evidence = [checked_token(item, "recovery_evidence") for item in args.evidence]
    if not args.confirm_stopped or not args.confirm_effects_reviewed or not evidence:
        fail("recovery_requires_operator_confirmation_and_evidence")

    with write_transaction() as connection:
        recovery = connection.execute(
            "SELECT operator_id,reason FROM claim_recoveries WHERE issue_key=? AND prior_run_id=?",
            (key, prior_run_id),
        ).fetchone()
        claim = connection.execute("SELECT run_id,action,acquired_at FROM claims WHERE issue_key=?", (key,)).fetchone()
        if not claim:
            connection.rollback()
            if recovery:
                output({"ok": True, "status": "already_recovered", "issue_key": key,
                        "prior_run_id": prior_run_id, "operator_id": recovery["operator_id"]})
                return
            fail("claim_not_found")
        if claim["run_id"] != prior_run_id:
            fail("claim_owner_mismatch")
        if recovery:
            fail("recovery_record_exists_claim_still_held")
        if connection.execute("SELECT 1 FROM runs WHERE issue_key=? AND run_id=?", (key, prior_run_id)).fetchone():
            fail("run_result_exists_use_normal_release")
        # Only the interrupted run's own journal entries can be in flight.
        unresolved_effects = connection.execute(
            "SELECT effect_id FROM effects WHERE issue_key=? AND run_id=? AND status IN ('intent','pending','unknown') "
            "ORDER BY effect_id", (key, prior_run_id)).fetchall()
        if unresolved_effects:
            fail("recovery_has_unresolved_effects", effect_ids=[row[0] for row in unresolved_effects])
        # Past the run budget a notification that was never proven sent is held,
        # not resent, so a dead run cannot keep the ticket stuck on it.
        held_notifications = hold_unproven_notifications(connection, key, prior_run_id, claim)
        unresolved_notifications = connection.execute(
            "SELECT event_key FROM notifications WHERE issue_key=? AND run_id=? AND status IN ('pending','unknown') "
            "ORDER BY event_key", (key, prior_run_id)).fetchall()
        if unresolved_notifications:
            fail("recovery_has_unresolved_notifications", event_keys=[row[0] for row in unresolved_notifications])
        connection.execute(
            "INSERT INTO claim_recoveries(issue_key,prior_run_id,action,operator_id,reason,evidence_json,recovered_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (key, prior_run_id, claim["action"], operator_id, reason,
             json.dumps(evidence, separators=(",", ":")), now()),
        )
        deleted = connection.execute("DELETE FROM claims WHERE issue_key=? AND run_id=?", (key, prior_run_id)).rowcount
        if deleted != 1:
            fail("claim_changed_during_recovery")
        # The interrupted iteration stays counted against the repair budget.
        interrupted = connection.execute(
            "UPDATE attempts SET status='interrupted',updated_at=? WHERE issue_key=? AND run_id=? AND status='running'",
            (now(), key, prior_run_id)).rowcount
        emit(connection, "claim.recovered", key, prior_run_id, action=claim["action"], operator_id=operator_id,
             interrupted_attempts=interrupted, held_notifications=held_notifications)
        held = connection.execute("SELECT COUNT(*) FROM effects WHERE issue_key=? AND status='held'", (key,)).fetchone()[0]
        response = {"ok": True, "status": "recovered", "issue_key": key, "prior_run_id": prior_run_id,
                    "action": claim["action"], "operator_id": operator_id, "reason": reason,
                    "preserved_held_effects": held, "interrupted_attempts": interrupted}
        if held_notifications:
            response["held_notifications"] = held_notifications
        output(response)


def effect_view(row: sqlite3.Row, policy: dict) -> dict:
    view = dict(row)
    if row["status"] in {"held", "failed"}:
        state = retry_state(row, policy)
        view.update(failure_class=state["failure_class"], retries_remaining=state["retries_remaining"],
                    next_retry_at=state["next_retry_at"] if row["status"] == "held" else None)
    return view


def cmd_status(args) -> None:
    key = checked_issue(args.issue)
    policy = retry_policy()
    limits = repair_limits()
    budgets = budget_limits()
    connection = connect(read_only=True)
    try:
        workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
        claim = connection.execute("SELECT issue_key,run_id,action,acquired_at FROM claims WHERE issue_key=?", (key,)).fetchone()
        run = connection.execute(
            "SELECT run_id,action,outcome,phase,source_sha,pr_url,observed_head,workspace_path,recorded_at "
            "FROM runs WHERE issue_key=? ORDER BY recorded_at DESC, rowid DESC LIMIT 1", (key,)).fetchone()
        effects = connection.execute(
            "SELECT effect_id,operation,status,external_id,verification,expected,run_id,retry_count,failure_class,"
            "next_retry_at,updated_at FROM effects WHERE issue_key=? AND status!='verified' ORDER BY updated_at",
            (key,)).fetchall()
        notifications = connection.execute(
            "SELECT event_key,event_type,status,channel_id,thread_ts,message_ts,run_id,updated_at FROM notifications "
            "WHERE issue_key=? AND status!='sent' ORDER BY updated_at", (key,)).fetchall()
        recovery = connection.execute(
            "SELECT prior_run_id,action,operator_id,reason,evidence_json,recovered_at "
            "FROM claim_recoveries WHERE issue_key=? ORDER BY recovered_at DESC LIMIT 1", (key,)).fetchone()
        budget = repair_budget(connection, key, limits)
        spent = connection.execute("SELECT writes FROM write_runs WHERE issue_key=? AND run_id=?",
                                   (key, claim["run_id"] if claim else None)).fetchone()
        continuations = connection.execute(
            "SELECT hold_id,jira_comment_id,approver_account_id,comment_created,extension,reason,run_id,"
            "iterations_used,limit_before,limit_after,granted_at FROM continuations WHERE issue_key=? "
            "ORDER BY granted_at,hold_id", (key,)).fetchall()
        releases = connection.execute(
            "SELECT hold_id,hold_reason,basis,jira_comment_id,approver_account_id,comment_created,reason,run_id,"
            "released_at FROM hold_releases WHERE issue_key=? ORDER BY released_at,hold_id", (key,)).fetchall()
        output({"ok": True, "workflow": dict(workflow) if workflow else None,
                "repair_iterations": {"used": budget["used"], "limit": budget["limit"]},
                "execution_budget": {"write_runs_today": write_budget(connection, key, budgets),
                                     "claimed_run_external_writes": {"used": spent["writes"] if spent else 0,
                                                                     "limit": budgets["writes_per_run"]}},
                "continuations": {"used": budget["continuations"], "limit": limits["continuations"],
                                  "granted": [dict(row) for row in continuations]},
                "hold_releases": [dict(row) for row in releases],
                "claim": dict(claim) if claim else None, "last_run": dict(run) if run else None,
                "pending_effects": [effect_view(row, policy) for row in effects],
                "last_recovery": dict(recovery) if recovery else None,
                "pending_notifications": [dict(row) for row in notifications]})
    finally:
        connection.close()


def cmd_list(args) -> None:
    if not 1 <= args.limit <= 100:
        fail("invalid_list_limit")
    connection = connect(read_only=True)
    try:
        query = ("SELECT issue_key,phase,hold_reason,hold_id,waiting_reason,next_action,next_action_at,human_hold,"
                 "updated_at FROM workflows")
        params: tuple = ()
        if args.phase:
            query += " WHERE phase=?"
            params = (args.phase,)
        rows = connection.execute(query + " ORDER BY COALESCE(next_action_at,updated_at),issue_key LIMIT ?",
                                  (*params, args.limit)).fetchall()
        output({"ok": True, "workflows": [dict(row) for row in rows]})
    finally:
        connection.close()


def safe_input_file(value: str) -> Path:
    root = workspace_root().resolve()
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    if path.is_symlink():
        fail("input_file_is_symlink")
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        fail("input_file_unavailable")
    if not resolved.is_relative_to(root) or not resolved.is_file() or resolved.stat().st_size > 256 * 1024:
        fail("invalid_input_file")
    return resolved


def load_json(value: str) -> dict:
    try:
        data = json.loads(safe_input_file(value).read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError, OSError):
        fail("invalid_json_input")
    if not isinstance(data, dict):
        fail("json_input_must_be_object")
    return data


def project_jira_issue(document: dict) -> dict:
    """The stable projection a triage verdict depends on.

    Labels, status, assignee and the contributor field are deliberately absent:
    the Agent and humans change them routinely, so a fingerprint that moved on
    them would report a material change caused by the workflow's own writes.
    Components are ordered and de-duplicated so a reordering is not a change.

    Changing this projection is a data migration, not an edit: every stored
    fingerprint was computed against it, so a changed field set makes an
    unchanged issue look changed and earns it a second triage comment.
    """
    fields = document.get("fields")
    if not isinstance(fields, dict):
        fail("invalid_jira_issue")
    def named(value: object) -> str | None:
        return value.get("name") if isinstance(value, dict) else None
    components = fields.get("components")
    names = [named(item) for item in components] if isinstance(components, list) else []
    return {
        "components": sorted({name for name in names if name}),
        "created": fields.get("created"),
        "description": fields.get("description"),
        "issuetype": named(fields.get("issuetype")),
        "priority": named(fields.get("priority")),
        "summary": fields.get("summary"),
    }


def fingerprint_sha(data: dict) -> str:
    """SHA-256 of the canonical JSON form shared by every fingerprint path."""
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def cmd_fingerprint(args) -> None:
    data = load_json(args.file)
    if args.jira:
        data = project_jira_issue(data)
    output({"ok": True, "sha256": fingerprint_sha(data)})


def jira_environment() -> dict:
    """Process environment with the Jira CLI config pinned to the image-provided file.

    $HOME is ephemeral in the live sandbox, so the CLI would not find its config
    there; an explicit JIRA_CONFIG_FILE from the caller wins.
    """
    environment = dict(os.environ)
    if "JIRA_CONFIG_FILE" not in environment:
        path = Path(JIRA_CONFIG_DEFAULT)
        if path.is_file():
            environment["JIRA_CONFIG_FILE"] = str(path)
    return environment


def read_jira_issue(key: str) -> dict:
    """The raw `jira issue view --raw` document for the issue, or fail."""
    try:
        proc = subprocess.run([JIRA_EXECUTABLE, "issue", "view", key, "--raw"], capture_output=True, text=True,
                              timeout=JIRA_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL, env=jira_environment())
    except (OSError, subprocess.SubprocessError):
        fail("jira_unreachable")
    if proc.returncode != 0:
        fail("jira_read_failed")
    try:
        issue = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError):
        fail("jira_invalid_response")
    if not isinstance(issue, dict) or issue.get("key") != key:
        fail("jira_issue_mismatch")
    return issue


def cmd_assessment_key(args) -> None:
    """The assessment key and the input fingerprint: one value, read from Jira here."""
    key = checked_issue(args.issue)
    fingerprint = fingerprint_sha(project_jira_issue(read_jira_issue(key)))
    output({"ok": True, "issue_key": key, "assessment_key": fingerprint, "input_fingerprint": fingerprint})


def jira_policy(policy: dict) -> dict:
    """The `jira` policy block the scheduled safety net reads, validated."""
    block = policy.get("jira")
    try:
        project, issue_type = block["project"], block["issue_type"]
        statuses, components = block["intake_statuses"], block["excluded_components"]
        triage, lifecycle = block["triage_labels"], block["lifecycle_labels"]
        stop = block["stop_label"]
        assignee = block["require_assignee_for_autofix"]
        contributor = block["require_bot_contributor_for_autofix"]
        transitions = block["status_transition_map"]
        autofix_aliases = block.get("autofix_labels")
        if autofix_aliases is not None and (not isinstance(autofix_aliases, list) or not autofix_aliases
                or not all(isinstance(value, str) and value for value in autofix_aliases)):
            raise ValueError
        if not all(isinstance(value, str) and value for value in (project, issue_type, stop)):
            raise ValueError
        if not isinstance(statuses, list) or not statuses \
                or not all(isinstance(value, str) and value for value in statuses):
            raise ValueError
        if not isinstance(components, list) \
                or not all(isinstance(value, str) and value for value in components):
            raise ValueError
        if not isinstance(triage, dict) or not isinstance(lifecycle, dict) \
                or set(lifecycle) != set(LIFECYCLE_SETS) \
                or not all(isinstance(value, str) and value
                           for value in list(triage.values()) + list(lifecycle.values())):
            raise ValueError
        if not triage.get("AUTO_FIX") or type(assignee) is not bool or type(contributor) is not bool:
            raise ValueError
        if not isinstance(transitions, dict):
            raise ValueError
        parsed = {}
        for name, rule in transitions.items():
            if not isinstance(name, str) or not name or not isinstance(rule, dict) \
                    or set(rule) != {"from", "to"}:
                raise ValueError
            sources, target = rule["from"], rule["to"]
            if not isinstance(sources, list) or not sources \
                    or not all(isinstance(source, str) and source for source in sources):
                raise ValueError
            if not isinstance(target, str) or not target:
                raise ValueError
            parsed[name] = {"from": list(sources), "to": target}
    except (KeyError, TypeError, ValueError, AttributeError):
        fail("state_policy_invalid")
    return {"project": project, "issue_type": issue_type, "intake_statuses": statuses,
            "excluded_components": components,
            "triage_labels": triage, "lifecycle_labels": lifecycle,
            "stop_label": stop, "require_assignee": assignee, "require_bot_contributor": contributor,
            "status_transition_map": parsed,
            "autofix_labels": autofix_aliases if autofix_aliases is not None else None}


def bot_identity(policy: dict) -> str:
    """The Jira contributor that owns autofix work: the configured bot, else the image's identity."""
    target = policy.get("target")
    configured = target.get("bot_jira_identity") if isinstance(target, dict) else None
    return configured.strip() if isinstance(configured, str) and configured.strip() else BOT_DISPLAY_NAME


def proto_changes_blocked(policy: dict) -> bool:
    """The operator rule: an autofix that changes proto inputs may not open a PR while
    `proto/gen` cannot be regenerated in the sandbox (no `buf.build` egress)."""
    block = policy.get("jira")
    return isinstance(block, dict) and block.get("block_proto_changes") is True


def proto_change_paths(paths: list) -> list:
    """The changed paths that require proto/gen regeneration: `*.proto` or anything under `proto/`."""
    matching = []
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip():
            fail("invalid_changed_path")
        path = raw.strip().replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if path.startswith("/") or path == ".." or path.startswith("../"):
            fail("invalid_changed_path")
        if path == "proto" or path.startswith("proto/") or path.endswith(".proto"):
            matching.append(path)
    return matching


def people_map(relative: str = PEOPLE_MAP_RELATIVE) -> tuple[dict | None, str | None]:
    """The operator's email-to-login map, or `(None, reason)` when it cannot be used.

    The map lives outside the source tree, so an absent file is an operator provisioning
    gap, not a run failure: the caller records the reason instead of guessing a login.
    """
    root = workspace_root().resolve()
    if Path(relative).is_absolute():
        fail("invalid_people_map_path")
    path = (root / relative).resolve(strict=False)
    if not path.is_relative_to(root):
        fail("invalid_people_map_path")
    if path.is_symlink() or not path.is_file():
        return None, "people_map_missing"
    try:
        if path.stat().st_size > 256 * 1024:
            return None, "people_map_invalid"
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, "people_map_invalid"
    people = data.get("people") if isinstance(data, dict) else None
    if not isinstance(people, dict):
        return None, "people_map_invalid"
    return people, None


def assignee_person(issue: dict) -> dict | None:
    """The Jira assignee's identity fields, or None when the issue has no usable assignee."""
    assignee = jira_fields(issue).get("assignee")
    return assignee if isinstance(assignee, dict) else None


def reviewer_identity(issue: dict, people: dict, policy: dict) -> tuple[str | None, str | None]:
    """Resolve the issue assignee to a GitHub login: `(login, None)` or `(None, skip_reason)`."""
    assignee = assignee_person(issue)
    if assignee is None:
        return None, "assignee_absent"
    email = assignee.get("emailAddress")
    if not isinstance(email, str) or not email.strip():
        return None, "assignee_email_absent"
    email = email.strip().casefold()
    target = policy.get("target") if isinstance(policy.get("target"), dict) else {}
    if target.get("bot_jira_identity") and isinstance(target["bot_jira_identity"], str) \
            and email == target["bot_jira_identity"].strip().casefold():
        return None, "assignee_is_bot"
    entry = {str(address).casefold(): value for address, value in people.items()}.get(email)
    if isinstance(entry, str):
        login = entry
    elif isinstance(entry, dict):
        login = entry.get("github")
    else:
        return None, "not_in_people_map"
    if not isinstance(login, str) or not GITHUB_LOGIN_RE.fullmatch(login):
        return None, "invalid_github_login"
    if login.casefold() == str(target.get("bot_github_identity") or "").casefold():
        return None, "assignee_is_bot"
    return login, None


def cmd_reviewer_login(args) -> None:
    """Resolve the issue assignee to a GitHub login for the `request_review` step.

    Read-only: the skill journals and makes the GitHub request itself, after `effect-start`.
    A skip is a first-class result (exit 0) so the run can record its reason in `evidence`
    instead of silently not requesting a review.
    """
    key = checked_issue(args.issue)
    issue = read_jira_issue(key)
    people, reason = people_map(args.people_file or PEOPLE_MAP_RELATIVE)
    login = None
    if people is not None:
        login, reason = reviewer_identity(issue, people, load_policy())
    output({"ok": True, "status": "resolved" if login else "skipped", "issue_key": key,
            "login": login, "reason": reason})



def jql_string(value: str) -> str:
    cleaned = "".join(" " if ord(character) < 0x20 else character for character in value)
    return '"' + cleaned.replace("\\", "\\\\").replace('"', '\\"') + '"'


def jql_list(values) -> str:
    return ", ".join(jql_string(value) for value in values)


def autofix_jql(jira: dict, age_days: int, identity: str, narrow: bool = True) -> str:
    """Bugs that look autofix-ready. The helper re-checks every clause on the issue itself.

    When `require_bot_contributor` is on, the Contributor clause (customfield_10466)
    narrows the capped scan window to issues the helper can actually take; without it,
    issues the bot does not contribute to dilute the window and starve real candidates.
    The helper still re-checks every clause, `bot_contributor` included, on the issue.
    `narrow=False` drops the Contributor clause alone, so `next-work` can compare the
    narrowed window with the wider one and surface an identity that matched nothing.
    """
    excluded = dict.fromkeys([jira["stop_label"], *jira["lifecycle_labels"].values()])
    clauses = [f"project = {jira['project']}", f"issuetype = {jira['issue_type']}",
               f"status in ({jql_list(jira['intake_statuses'])})",
               f"labels in ({jql_list(jira.get('autofix_labels') or [jira['triage_labels']['AUTO_FIX']])})"]
    if jira["require_assignee"]:
        clauses.append("assignee is not EMPTY")
    if narrow and jira["require_bot_contributor"]:
        clauses.append(f"cf[10466] = {jql_string(identity)}")
    clauses.extend([f"labels not in ({jql_list(excluded)})"])
    return " AND ".join(clauses)


def triage_jql(jira: dict, age_days: int) -> str:
    """Intake bugs that carry none of the labels the workflow owns.

    The JQL itself drops every owned label (triage verdicts, the stop label and
    the autofix aliases) so the capped scan window holds only real candidates;
    without that, already-triaged tickets filled the window and newer bugs
    starved. The helper re-checks each candidate anyway.
    """
    excluded = dict.fromkeys([jira["stop_label"], *jira["triage_labels"].values(),
                              *candidate_labels(jira)])
    clauses = [f"project = {jira['project']}", f"issuetype = {jira['issue_type']}",
               f"status in ({jql_list(jira['intake_statuses'])})",
               # Jira's `labels not in (...)` is false for an issue with NO labels, so
               # a brand-new, unlabelled bug would be invisible without the EMPTY branch.
               f"(labels not in ({jql_list(excluded)}) OR labels is EMPTY)"]
    return " AND ".join(clauses)


def read_jira_list(jql: str, limit: int = NEXT_WORK_SCAN_LIMIT) -> list:
    """The `jira issue list --raw` array for a JQL query, oldest first, capped at `limit`.

    The CLI appends its own ORDER BY, so ordering is requested with `--order-by created
    --reverse` (the default is descending) rather than inside the JQL.
    """
    try:
        proc = subprocess.run(
            [JIRA_EXECUTABLE, "issue", "list", "-q", jql, "--raw", "--paginate", str(limit),
             "--order-by", "created", "--reverse"],
            capture_output=True, text=True, timeout=JIRA_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL,
            env=jira_environment())
    except (OSError, subprocess.SubprocessError):
        fail("jira_unreachable")
    if proc.returncode != 0:
        fail("jira_read_failed")
    try:
        issues = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError):
        fail("jira_invalid_response")
    if isinstance(issues, dict):
        issues = issues.get("issues")
    if not isinstance(issues, list) \
            or any(not isinstance(issue, dict) or not isinstance(issue.get("key"), str) for issue in issues):
        fail("jira_invalid_response")
    return issues[:limit]


def jira_fields(document: dict) -> dict:
    fields = document.get("fields")
    return fields if isinstance(fields, dict) else {}


def jira_named(value: object) -> str | None:
    """A Jira `{"name": ...}` object, or the plain string some list fields use."""
    if isinstance(value, dict):
        value = value.get("name")
    return value if isinstance(value, str) and value else None


def jira_labels(document: dict) -> list:
    labels = jira_fields(document).get("labels")
    return [label for label in labels if isinstance(label, str)] if isinstance(labels, list) else []


def jira_issue_type(document: dict) -> str | None:
    fields = jira_fields(document)
    return jira_named(fields.get("issuetype")) or jira_named(fields.get("issueType"))


def jira_component_names(document: dict) -> list:
    components = jira_fields(document).get("components")
    names = [jira_named(component) for component in components] if isinstance(components, list) else []
    return [name for name in names if name]


def jira_contributors(document: dict) -> list:
    value = jira_fields(document).get("customfield_10466")
    return [user for user in value if isinstance(user, dict)] if isinstance(value, list) else []


def bot_contributor(document: dict, identity: str) -> bool:
    wanted = identity.casefold()
    for user in jira_contributors(document):
        display = user.get("displayName")
        if isinstance(display, str) and display.strip().casefold() == wanted:
            return True
        email = user.get("emailAddress")
        if isinstance(email, str) and email.strip():
            address = email.strip().casefold()
            if address == wanted or address.split("@", 1)[0] == wanted:
                return True
    return False


def created_order(document: dict) -> tuple:
    moment = jira_time(jira_fields(document).get("created"))
    return (moment or dt.datetime.min.replace(tzinfo=dt.timezone.utc), document.get("key") or "")


def candidate_labels(jira: dict) -> list[str]:
    """Every label that means "autofix-ready" (the configured aliases)."""
    return jira.get("autofix_labels") or [jira["triage_labels"]["AUTO_FIX"]]


def autofix_resume_key(connection: sqlite3.Connection, key: str) -> bool:
    """True when this helper already started work on the issue and registered no PR.

    Such an issue sits in the `fixing` transition target (ASSIGNED), which the intake
    JQL excludes. Only the bot's own local record makes it a candidate again.
    """
    row = connection.execute("SELECT phase,pr_json FROM workflows WHERE issue_key=?", (key,)).fetchone()
    return row is not None and row["phase"] == "fixing" and not row["pr_json"]


def eligible_autofix(document: dict, jira: dict, identity: str, resumable: bool = False) -> bool:
    """Re-check the JQL clauses and the two contributor-only rules on the issue itself.

    `resumable` admits the status this helper's own `fixing` transition produced, and only
    when the local workflow records the interrupted attempt. Nothing else widens.
    """
    if jira["require_assignee"] and not isinstance(jira_fields(document).get("assignee"), dict):
        return False
    if jira["require_bot_contributor"] and not bot_contributor(document, identity):
        return False
    labels = {label.casefold() for label in jira_labels(document)}
    if not labels & {label.casefold() for label in candidate_labels(jira)}:
        return False
    excluded = {jira["stop_label"], *jira["lifecycle_labels"].values()}
    if labels & {label.casefold() for label in excluded}:
        return False
    allowed = list(jira["intake_statuses"])
    if resumable:
        allowed.append(jira["status_transition_map"]["fixing"]["to"])
    return common_candidate(document, jira, statuses=allowed)


def eligible_triage(document: dict, jira: dict) -> bool:
    """A bug the agent may triage: no owned label, no stop label, no excluded component."""
    labels = {label.casefold() for label in jira_labels(document)}
    owned = {jira["stop_label"], *jira["triage_labels"].values(), *candidate_labels(jira)}
    if labels & {label.casefold() for label in owned}:
        return False
    return common_candidate(document, jira)


def common_candidate(document: dict, jira: dict, statuses: list | None = None) -> bool:
    status = jira_named(jira_fields(document).get("status"))
    allowed = {name.casefold() for name in (statuses or jira["intake_statuses"])}
    if status is None or status.casefold() not in allowed:
        return False
    issue_type = jira_issue_type(document)
    if issue_type is not None and issue_type.casefold() != jira["issue_type"].casefold():
        return False
    excluded = {name.casefold() for name in jira["excluded_components"]}
    return not ({name.casefold() for name in jira_component_names(document)} & excluded)


def no_progress_quiet(connection: sqlite3.Connection, key: str, action: str,
                      outcomes: set[str] = AUTOFIX_NO_PROGRESS_OUTCOMES) -> dt.timedelta | None:
    """The escalating quiet window the issue's latest no-progress run buys, or None.

    `outcomes` is the set that counts as no-progress for this caller: autofix counts every
    no-progress outcome, while follow-up counts only environment/hard blocks so a string of
    legitimate `no_change` looks cannot inflate the window bought by one `setup_blocked`.
    """
    recent = connection.execute(
        "SELECT outcome FROM runs WHERE issue_key=? AND action=? "
        "ORDER BY recorded_at DESC, rowid DESC LIMIT ?",
        (key, action, AUTOFIX_CHURN_SCAN_LIMIT)).fetchall()
    if not recent or recent[0]["outcome"] not in outcomes:
        return None
    repeats = 0
    for row in recent:
        if row["outcome"] not in outcomes:
            break
        repeats += 1
    seconds = min(AUTOFIX_RETRY_COOLDOWN_SECONDS * 2 ** (repeats - 1), AUTOFIX_CHURN_CAP_SECONDS)
    return dt.timedelta(seconds=seconds)


def next_work_blocked(connection: sqlite3.Connection, key: str, action: str, lease_seconds: int) -> bool:
    """Local state that must keep the safety net away from an issue for this action."""
    claim = connection.execute("SELECT * FROM claims WHERE issue_key=?", (key,)).fetchone()
    if claim is not None:
        # The same threshold `lease_expiry` uses: past budget + grace the turn's own
        # claim takes the lease over, so an expired claim must not hide the issue.
        elapsed = claim_age(claim)
        if elapsed is None or elapsed <= dt.timedelta(seconds=lease_seconds):
            return True
    workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
    if workflow is not None:
        # A max_iterations hold is the only hold with a release path of its own: the
        # Agent re-reads the Jira approval every cycle (`continue`), which refuses
        # `no_valid_approval` as a quiet wait when none exists. Keeping these visible
        # is what makes a `claw-continue` comment act without a human nudge; every
        # other hold still blocks selection outright.
        if workflow["hold_reason"] and workflow["hold_reason"] != MAX_ITERATIONS_HOLD:
            return True
        if workflow["hold_reason"] == MAX_ITERATIONS_HOLD and action != "followup":
            return True
        if action == "autofix":
            if workflow["phase"] in TERMINAL_PHASES or workflow["pr_json"]:
                return True
            due = parse_time(workflow["next_action_at"])
            if due is not None and due > utc_now():
                return True
    if action == "autofix":
        # A run that ended without progress (declined, blocked by setup, errored) must not be
        # re-selected every tick: that starves the next eligible issue. Every no-progress outcome
        # buys the short quiet window; only consecutive *declines* accumulate strikes, and at
        # the threshold the issue leaves the queue for a week until a human acts. An environment
        # failure is the platform's problem, not the ticket's: it cools down but never strikes.
        recent = connection.execute(
            "SELECT outcome FROM runs WHERE issue_key=? AND action='autofix' "
            "ORDER BY recorded_at DESC, rowid DESC LIMIT 4", (key,)).fetchall()
        strikes = 0
        for row in recent:
            if row["outcome"] not in AUTOFIX_DECLINE_OUTCOMES:
                break
            strikes += 1
        quiet = no_progress_quiet(connection, key, "autofix")
        if quiet is not None:
            ended = parse_time(connection.execute(
                "SELECT recorded_at FROM runs WHERE issue_key=? AND action='autofix' "
                "ORDER BY recorded_at DESC, rowid DESC LIMIT 1", (key,)).fetchone()["recorded_at"])
            window = (dt.timedelta(seconds=AUTOFIX_ABANDON_SECONDS) if strikes >= AUTOFIX_ABANDON_STRIKES
                      else quiet)
            if ended is not None and utc_now() - ended < window:
                return True
    if action == "triage":
        # Triage is done only when both its writes are verified. A verified comment without a
        # verified label is selected, so the missing label is repaired; when both are verified a
        # later human label removal stands, so the issue is left alone.
        verified = {row["operation"] for row in connection.execute(
            "SELECT operation FROM effects WHERE issue_key=? AND status='verified' "
            "AND operation IN ('triage_comment','triage_labels')", (key,))}
        return verified >= {"triage_comment", "triage_labels"}
    statuses = sorted(NEXT_WORK_BLOCKING_EFFECT_STATUSES)
    operations = sorted(OPERATIONS - IDEMPOTENT_OPERATIONS)
    pending = connection.execute(
        f"SELECT 1 FROM effects WHERE issue_key=? "
        f"AND status IN ({','.join('?' for _ in statuses)}) "
        f"AND operation IN ({','.join('?' for _ in operations)})",
        (key, *statuses, *operations)).fetchone()
    if pending:
        return True
    # A live claim already returned above. A `running` attempt left by a run that died (pod
    # eviction, lost turn) would otherwise hide the issue forever: no run is offered the issue,
    # so no claim takeover ever marks the attempt `interrupted`. Only a fresh attempt blocks.
    for attempt in connection.execute(
            "SELECT updated_at FROM attempts WHERE issue_key=? AND status='running'", (key,)):
        touched = parse_time(attempt["updated_at"])
        if touched is None or utc_now() - touched <= dt.timedelta(seconds=lease_seconds):
            return True
    return False


def followup_candidates(connection: sqlite3.Connection, lease_seconds: int) -> list[dict]:
    """Registered PRs a scheduled follow-up may examine now, red first then least recently checked.

    Pure local state: no Jira or GitHub read. A workflow qualifies when its PR is
    registered, it is in `draft_open`, it is neither held nor freshly claimed and its
    `next_action_at` is null or past. Candidates are tiered:

      0 red_actionable — the latest verified CI marker is `ci_failing` and no verified
        `ci_rerun`/`pr_comment` attempt at that head is inside `CI_RECHALLENGE_SECONDS`,
        so the redness is fresh or the window has passed and it may be re-challenged.
     1 red_waiting — red but already spent at that head, or out of its daily write budget;
        held quiet for `RED_WAITING_QUIET_SECONDS`.
     2 unseen — no follow-up run yet.
     3 due — everything else, least recently checked.

    Within a tier the never-checked and oldest-checked win, so one PR cannot starve the
    rest. A recent `no_change` run keeps a non-red issue quiet for
    `FOLLOWUP_MIN_INTERVAL_SECONDS`; a red PR is never held back by that rule, except when
    its latest run ended in `FOLLOWUP_CHURN_OUTCOMES`: it backs off for the churn window
    before tiering.
    """
    limits = budget_limits()
    candidates = []
    for workflow in connection.execute(
            "SELECT issue_key,next_action_at FROM workflows "
            "WHERE pr_json IS NOT NULL AND phase='draft_open' ORDER BY issue_key").fetchall():
        key = workflow["issue_key"]
        due = parse_time(workflow["next_action_at"])
        if due is not None and due > utc_now():
            continue
        if next_work_blocked(connection, key, "followup", lease_seconds):
            continue
        run = connection.execute(
            "SELECT recorded_at,outcome FROM runs WHERE issue_key=? AND action='followup' "
            "ORDER BY recorded_at DESC, rowid DESC LIMIT 1", (key,)).fetchone()
        checked = parse_time(run["recorded_at"]) if run else None
        quiet = no_progress_quiet(connection, key, "followup", FOLLOWUP_CHURN_OUTCOMES)
        if quiet is not None and checked is not None and utc_now() - checked < quiet:
            continue
        # The latest verified CI marker says whether the PR is red; its run carries the
        # head so "already spent" is judged at that exact head, not across a push.
        marker = connection.execute(
            "SELECT expected,run_id FROM effects WHERE issue_key=? AND operation='lifecycle_labels' "
            "AND expected IN ('ci_failing','clear_ci_failing') AND status='verified' "
            "ORDER BY updated_at DESC, rowid DESC LIMIT 1", (key,)).fetchone()
        red = bool(marker and marker["expected"] == "ci_failing")
        head = None
        tier = 2 if checked is None else 3
        if red:
            head_row = connection.execute("SELECT observed_head FROM runs WHERE run_id=?",
                                          (marker["run_id"],)).fetchone()
            head = head_row["observed_head"] if head_row else None
            spent_row = connection.execute(
                "SELECT updated_at FROM effects WHERE issue_key=? AND operation IN ('pr_comment','ci_rerun') "
                "AND status='verified' AND expected LIKE ? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                (key, f"%@{head}")).fetchone()
            spent = bool(spent_row) and not older_than(spent_row["updated_at"], CI_RECHALLENGE_SECONDS)
            budget = write_budget(connection, key, limits)
            budget_exhausted = budget["used"] >= budget["limit"]
            # A red PR whose last look was `no_change` is waiting on CI, not actionable:
            # demote it so it cannot win every tick and starve the rest of the queue.
            waiting = (run["outcome"] if run else None) == "no_change"
            tier = 0 if (not spent and not budget_exhausted and not waiting) else 1
        candidates.append({"issue_key": key, "tier": tier, "checked": checked,
                           "outcome": run["outcome"] if run else None, "red": red, "head": head})
    candidates.sort(key=lambda item: (item["tier"], item["checked"] is not None,
                                      item["checked"] or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
                                      item["issue_key"]))
    now = utc_now()
    interval = dt.timedelta(seconds=FOLLOWUP_MIN_INTERVAL_SECONDS)
    red_quiet = dt.timedelta(seconds=RED_WAITING_QUIET_SECONDS)
    due: list[dict] = []
    for item in candidates:
        checked, tier = item["checked"], item["tier"]
        if tier == 0 or (tier == 1 and (checked is None or now - checked >= red_quiet)) \
                or (tier >= 2 and not (checked is not None and item["outcome"] == "no_change"
                                       and now - checked < interval)):
            due.append({"issue_key": item["issue_key"],
                        "priority": FOLLOWUP_PRIORITY[tier],
                        "last_outcome": item["outcome"],
                        "last_checked_at": iso(checked) if checked else None,
                        "ci_marker": "ci_failing" if item["red"] else None,
                        "observed_head": item["head"]})
    return due



def cmd_next_work(args) -> None:
    """Exactly one next work item for a scheduled turn, read-only.

    `--action any` keeps the safety-net behaviour: autofix before triage, oldest first.
    `--action autofix` and `--action triage` narrow it to one bucket. `--action followup`
    selects one registered PR from local state alone, least recently followed up first.
    A scheduled turn performs only the action this names, through the normal skill, so
    a dropped webhook or a failed turn cannot strand an issue or starve a fresh PR.
    """
    age_days = args.limit_age_days
    if type(age_days) is not int or not 1 <= age_days <= 3650:
        fail("invalid_limit_age_days")
    lease = run_budget_seconds() + LEASE_GRACE_SECONDS
    if args.action == "followup":
        limit = args.limit
        if type(limit) is not int or limit < 1:
            fail("invalid_limit")
        limit = min(limit, MAX_FOLLOWUP_BATCH)
        connection = connect(read_only=True)
        try:
            followup = followup_candidates(connection, lease)
        finally:
            connection.close()
        items = followup[:limit]
        action = "followup" if items else "none"
        reason = ("registered PRs, red first then least recently checked" if items
                  else "no registered PR due for followup")
        output({"ok": True, "action": action,
                "issue_key": items[0]["issue_key"] if items else None,
                "items": items,
                "reason": reason,
                "candidates": {"followup": len(followup)}})
        return
    policy = load_policy()
    jira = jira_policy(policy)
    identity = bot_identity(policy)
    diagnostic = None
    jql_found: set[str] = set()
    connection = connect(read_only=True)
    try:
        autofix = []
        if args.action in {"any", "autofix"}:
            jql_found = {document["key"] for document in
                         read_jira_list(autofix_jql(jira, age_days, identity))}
            found = set(jql_found)
            # Resume work this helper itself started. An attempt moves the issue to the
            # `fixing` transition target (ASSIGNED), which the intake JQL excludes, so a run
            # that ends before registering a PR would otherwise orphan its own issue forever.
            found |= {row["issue_key"] for row in connection.execute(
                "SELECT issue_key FROM workflows WHERE phase='fixing' AND pr_json IS NULL")}
            for key in sorted(found, key=lambda item: item):
                if not ISSUE_RE.fullmatch(key):
                    continue
                issue = read_jira_issue(key)
                if not eligible_autofix(issue, jira, identity, resumable=autofix_resume_key(connection, key)):
                    continue
                if next_work_blocked(connection, key, "autofix", lease):
                    continue
                autofix.append((created_order(issue), key))
        autofix = [key for _, key in sorted(autofix)]
        # A well-formed but wrong Contributor identity narrows the scan to zero rows and
        # `next-work` would report "no eligible autofix candidate" every tick. Name it:
        # when the narrowed JQL returned nothing but the wider one is not empty, the
        # identity is the difference. Keyed on the raw JQL result, not the filtered list:
        # a Contributor-owned ticket blocked by a claim, hold or cooldown is found by the
        # narrow scan and must not be misreported as an identity mismatch.
        diagnostic = None
        if args.action in {"any", "autofix"} and not jql_found and jira["require_bot_contributor"]:
            wider = {document["key"] for document in
                     read_jira_list(autofix_jql(jira, age_days, identity, narrow=False))}
            if wider:
                diagnostic = {"code": "contributor_identity_matched_nothing",
                              "identity": identity, "unclaimed": sorted(wider)[:5],
                              "count": len(wider)}
        triage = []
        if args.action in {"any", "triage"}:
            for document in sorted(read_jira_list(triage_jql(jira, age_days), JIRA_LIST_PAGE_LIMIT),
                                   key=created_order):
                key = document["key"]
                if not ISSUE_RE.fullmatch(key) or not eligible_triage(document, jira):
                    continue
                if next_work_blocked(connection, key, "triage", lease):
                    continue
                triage.append(key)
    finally:
        connection.close()
    action = "autofix" if autofix else "triage" if triage else "none"
    reason = {"autofix": "oldest eligible autofix candidate",
              "triage": "oldest intake bug without a triage label",
              "none": {"any": "no eligible autofix or triage candidate",
                       "autofix": "no eligible autofix candidate",
                       "triage": "no eligible triage candidate"}[args.action]}[action]
    output({"ok": True, "action": action, "issue_key": (autofix or triage or [None])[0], "reason": reason,
            "candidates": {"triage": len(triage), "autofix": len(autofix)},
            "diagnostic": diagnostic})


def non_empty_string(value: object) -> bool:
    return isinstance(value, str) and len(value) > 0


def validate_result(result: dict, policy: dict) -> None:
    """Apply result.schema.json, including its cross-field rules."""
    if set(result) != RESULT_FIELDS:
        fail("result_fields_mismatch")
    if type(result["schema_version"]) is not int or result["schema_version"] != 1 \
            or result["bundle_version"] != BUNDLE_VERSION:
        fail("result_version_mismatch")
    if result["phase"] in LEGACY_PHASES:
        fail("deprecated_phase", phase=result["phase"])
    if result["action"] not in ACTIONS or result["outcome"] not in OUTCOMES or result["phase"] not in LIFECYCLE_PHASES:
        fail("invalid_result_state")
    checked_issue(result["issue_key"])
    checked_token(result["run_id"], "run_id")
    recommendation = result["recommendation"]
    if recommendation not in (None, "AUTO_FIX", "NEEDS_INFO", "NOT_FIXABLE"):
        fail("invalid_recommendation")
    confidence = result["confidence_pct"]
    if recommendation == "AUTO_FIX":
        if type(confidence) is not int or not 60 <= confidence <= 100:
            fail("invalid_confidence")
    elif confidence is not None:
        fail("unexpected_confidence")
    fingerprint = result["input_fingerprint"]
    if fingerprint is not None and (not isinstance(fingerprint, str) or not FINGERPRINT_RE.fullmatch(fingerprint)):
        fail("invalid_input_fingerprint")
    for name in ("source_sha", "observed_head"):
        value = result[name]
        if value is not None and (not isinstance(value, str) or not SHA_RE.fullmatch(value)):
            fail(f"invalid_{name}")
    if not isinstance(result["human_hold"], bool):
        fail("invalid_human_hold")
    if result["workspace_path"] is not None:
        if not non_empty_string(result["workspace_path"]):
            fail("invalid_workspace_path")
        worktree = Path(result["workspace_path"])
        root = workspace_root().resolve()
        if not worktree.is_absolute() or not worktree.resolve(strict=False).is_relative_to(root):
            fail("workspace_path_outside_execution_workspace")
    for name in ("actions_completed", "pending_sync", "evidence"):
        if not isinstance(result[name], list):
            fail("invalid_result_arrays")
    seen: set = set()
    for item in result["actions_completed"]:
        if not isinstance(item, dict) or set(item) != {"effect_id", "operation", "external_id", "verification"}:
            fail("invalid_completed_effect")
        checked_token(item["effect_id"], "effect_id")
        if item["operation"] not in OPERATIONS:
            fail("invalid_effect_operation")
        checked_token(item["external_id"], "external_id")
        checked_token(item["verification"], "verification")
        if item["effect_id"] in seen:
            fail("duplicate_effect_in_result", effect_id=item["effect_id"])
        seen.add(item["effect_id"])
    for item in result["pending_sync"]:
        if not isinstance(item, dict) or set(item) != {"effect_id", "target", "status", "reason"}:
            fail("invalid_pending_sync")
        checked_token(item["effect_id"], "effect_id")
        if item["target"] not in PENDING_TARGET_OPERATIONS:
            fail("invalid_pending_target")
        if item["status"] not in {"pending", "unknown", "held"}:
            fail("invalid_pending_status")
        checked_token(item["reason"], "pending_reason")
        if item["effect_id"] in seen:
            fail("duplicate_effect_in_result", effect_id=item["effect_id"])
        seen.add(item["effect_id"])
    if any(not non_empty_string(item) for item in result["evidence"]):
        fail("invalid_evidence_item")
    for name in ("authorization_ref", "waiting_reason", "next_action"):
        if result[name] is not None:
            checked_token(result[name], name)
    if result["next_action_at"] is not None and parse_time(result["next_action_at"]) is None:
        fail("invalid_next_action_at")
    if result["pr"] is not None:
        problem = pr_problem(result["pr"], policy)
        if problem:
            fail(problem)
        # Terminal-phase guards key on the phase, so a finished PR must not leave it open.
        if result["pr"]["state"] in CLOSED_PR_STATES and result["phase"] not in TERMINAL_PHASES:
            fail("pr_state_requires_terminal_phase", pr_state=result["pr"]["state"], phase=result["phase"])
    # `record` confirms a merged/closed phase on GitHub, so the result must report the PR it names.
    if result["phase"] in CLOSED_PR_STATES and (result["pr"] is None or result["pr"]["state"] != result["phase"]):
        fail("terminal_phase_requires_matching_pr_state", phase=result["phase"])
    notification = result["notification"]
    if notification is not None:
        if not isinstance(notification, dict) or set(notification) != NOTIFICATION_FIELDS:
            fail("invalid_notification")
        if notification["event"] not in NOTIFICATION_EVENTS or notification["status"] not in NOTIFICATION_STATES:
            fail("invalid_notification_state")
        checked_token(notification["event_identity"], "event_identity")
        if not non_empty_string(notification["summary"]):
            fail("invalid_notification_summary")
        if notification["requested_action"] is not None and not isinstance(notification["requested_action"], str):
            fail("invalid_notification_requested_action")
        for name in ("channel_id", "thread_ts", "message_ts"):
            if notification[name] is not None and not non_empty_string(notification[name]):
                fail("invalid_notification_receipt")
        if notification["status"] == "sent" and not all(
                notification[name] for name in ("channel_id", "thread_ts", "message_ts")):
            fail("sent_requires_message_receipt")
    outcome = result["outcome"]
    if outcome in NO_NOTIFICATION_OUTCOMES and notification is not None:
        fail("notification_not_allowed_for_outcome", outcome=outcome)
    if outcome in PR_OUTCOMES and (result["pr"] is None or result["observed_head"] is None):
        fail("outcome_requires_pr_and_observed_head", outcome=outcome)
    if outcome == "waiting_human" and not result["human_hold"]:
        fail("waiting_human_requires_hold")


def cmd_evidence(args) -> None:
    key=checked_issue(args.issue); run_id=checked_token(args.run_id,"run_id")
    if args.source not in EVIDENCE_SOURCES: fail("invalid_evidence_source")
    evidence_id=checked_token(args.evidence_id,"evidence_id"); version=checked_token(args.version,"version")
    head=args.head or ""
    if head and not SHA_RE.fullmatch(head): fail("invalid_head_sha")
    disposition=checked_token(args.disposition,"disposition")
    connection=connect()
    try:
        begin(connection); require_claim(connection,key,run_id); ensure_workflow(connection,key)
        cursor=connection.execute("INSERT OR IGNORE INTO evidence(issue_key,source,evidence_id,version,head_sha,disposition,updated_at) VALUES(?,?,?,?,?,?,?)",
                                  (key,args.source,evidence_id,version,head,disposition,now()))
        if cursor.rowcount:
            emit(connection,"evidence.recorded",key,run_id,evidence_id,source=args.source,version=version,head_sha=head,disposition=disposition)
        connection.commit(); output({"ok":True,"status":"new" if cursor.rowcount else "duplicate","evidence_id":evidence_id})
    except SystemExit:
        raise
    except sqlite3.Error:
        connection.rollback(); fail("state_write_failed")
    finally:
        connection.close()


def attempt_guard(connection: sqlite3.Connection, key: str, run_id: str, problem: str, head: str) -> dict | None:
    """Refusals that need no GitHub read; returns the registered PR, or None if this run already started."""
    claim = require_claim(connection, key, run_id)
    if claim["action"] != "followup":
        refuse("operation_not_allowed_for_action", action=claim["action"], operation="repair_attempt")
    current = connection.execute("SELECT problem_key,attempt_number,status,head_sha FROM attempts "
                                 "WHERE issue_key=? AND run_id=?", (key, run_id)).fetchone()
    if current:
        if (current["problem_key"], current["head_sha"], current["status"]) == (problem, head, "running"):
            output({"ok": True, "status": "already_started", "attempt": current["attempt_number"]})
            return None
        refuse("one_attempt_per_run", attempt=dict(current))
    workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
    if workflow["phase"] in TERMINAL_PHASES:
        refuse("terminal_phase", phase=workflow["phase"])
    if workflow["hold_reason"]:
        refuse("on_hold", **hold_detail(workflow))
    if not workflow["pr_json"]:
        refuse("pr_not_registered")
    return json.loads(workflow["pr_json"])


def cmd_attempt_start(args) -> None:
    """Start this run's single repair iteration within the policy budgets.

    The helper reads GitHub itself: at least one check must have failed on the
    registered PR's verified current head, and `--head` must equal that head.
    Any failed check counts, whether or not branch protection requires it.
    Every attempt ever started for the issue counts against its PR's budget,
    whatever its run, head or outcome. Whether the failure is a code defect
    remains the Agent's diagnosis.
    """
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    problem = checked_token(args.problem_key, "problem_key")
    if not SHA_RE.fullmatch(args.head):
        fail("invalid_head_sha")
    policy = load_policy()
    limits = repair_limits()
    budgets = budget_limits()
    # GitHub is read outside the write transaction, which then repeats the guard.
    connection = connect(read_only=True)
    try:
        pr = attempt_guard(connection, key, run_id, problem, args.head)
    finally:
        connection.close()
    if pr is None:
        return
    try:
        observation = observe_ci(pr, policy)
    except EvidenceRefusal as refusal:
        refuse(refusal.status, **refusal.detail)
    if observation["head_sha"] != args.head:
        refuse("stale_head", head_sha=observation["head_sha"])
    failing = observation["failed"]
    if not failing:
        refuse("ci_not_failed", ci=observation)
    justifying = failing[0]
    with write_transaction() as connection:
        current = attempt_guard(connection, key, run_id, problem, args.head)
        if current is None:
            return
        if any(current[field] != pr[field] for field in PR_IDENTITY_FIELDS):
            refuse("pr_identity_mismatch", fields=["registered_pr"])
        budget = repair_budget(connection, key, limits)
        used = budget["used"]
        if used >= budget["limit"]:
            # One max_iterations hold at a time, each cleared only by its own continuation.
            hold_id = f"{key}-H{budget['continuations'] + 1}"
            connection.execute("UPDATE workflows SET human_hold=1,hold_reason=?,hold_id=?,hold_set_at=?,updated_at=? "
                               "WHERE issue_key=?", (MAX_ITERATIONS_HOLD, hold_id, now(), now(), key))
            emit(connection, "budget.exhausted", key, run_id, f"pull_request:{hold_id}", scope="pull_request",
                 used=used, limit=budget["limit"])
            emit(connection, "hold.set", key, run_id, hold_id, hold_reason=MAX_ITERATIONS_HOLD)
            connection.commit()
            refuse("limit_reached", scope="pull_request", attempts=used, limit=budget["limit"],
                   hold_reason=MAX_ITERATIONS_HOLD, hold_id=hold_id,
                   continuations_remaining=budget["continuations_remaining"])
        tried = connection.execute("SELECT COUNT(*) FROM attempts WHERE issue_key=? AND problem_key=?",
                                   (key, problem)).fetchone()[0]
        if tried >= limits["per_problem"]:
            record_exhaustion(connection, key, run_id, "problem", problem, tried, limits["per_problem"])
            refuse("limit_reached", scope="problem", attempts=tried, limit=limits["per_problem"])
        authorize_write(connection, key, run_id, budgets, external_write=False)
        evidence = {"head_sha": observation["head_sha"], "observed_at": observation["observed_at"],
                    "justified_by": {"context": justifying["context"],
                                     "conclusion": justifying.get("conclusion")},
                    "failing": failing}
        connection.execute("INSERT INTO attempts(issue_key,problem_key,run_id,attempt_number,status,head_sha,updated_at,"
                           "ci_evidence_json) VALUES(?,?,?,?,?,?,?,?)",
                           (key, problem, run_id, used + 1, "running", args.head, now(),
                            json.dumps(evidence, separators=(",", ":"))))
        emit(connection, "repair.started", key, run_id, problem, attempt=used + 1, head_sha=args.head,
             failing_checks=[item["context"] for item in failing])
        output({"ok": True, "status": "started", "attempt": used + 1, "remaining": budget["limit"] - used - 1,
                "justified_by": evidence["justified_by"], "failing_checks": failing})


def cmd_review_attempt_start(args) -> None:
    """Start this run's single review-driven repair iteration.

    Like `attempt-start`, but the justification is a human review finding on the
    registered PR's current head rather than a failing check. The Agent journals
    the finding first with `evidence-seen ISSUE RUN_ID github_review <evidence_id>
    <version> --head <sha> --disposition accepted`; this command refuses without
    that row, without a live head match, or over budget. The problem key must be
    `review:<evidence_id>`.
    """
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    problem = checked_token(args.problem_key, "problem_key")
    if not problem.startswith("review:") or len(problem) <= len("review:"):
        fail("invalid_review_problem_key")
    evidence_id = checked_token(problem[len("review:"):], "review_problem_key")
    if not SHA_RE.fullmatch(args.head):
        fail("invalid_head_sha")
    limits = repair_limits()
    budgets = budget_limits()
    # GitHub and the evidence journal are read outside the write transaction, which then repeats the guard.
    connection = connect(read_only=True)
    try:
        pr = attempt_guard(connection, key, run_id, problem, args.head)
        if pr is None:
            return
        evidence_row = connection.execute(
            "SELECT evidence_id,version FROM evidence WHERE issue_key=? AND source='github_review' "
            "AND evidence_id=? AND head_sha=? AND disposition='accepted'", (key, evidence_id, args.head)).fetchone()
        if evidence_row is None:
            refuse("review_evidence_missing", evidence_id=evidence_id, head_sha=args.head)
    finally:
        connection.close()
    try:
        head = read_pr_head(pr)
    except EvidenceRefusal as refusal:
        refuse(refusal.status, **refusal.detail)
    if head != args.head:
        refuse("stale_head", head_sha=head)
    with write_transaction() as connection:
        current = attempt_guard(connection, key, run_id, problem, args.head)
        if current is None:
            return
        if any(current[field] != pr[field] for field in PR_IDENTITY_FIELDS):
            refuse("pr_identity_mismatch", fields=["registered_pr"])
        budget = repair_budget(connection, key, limits)
        used = budget["used"]
        if used >= budget["limit"]:
            hold_id = f"{key}-H{budget['continuations'] + 1}"
            connection.execute("UPDATE workflows SET human_hold=1,hold_reason=?,hold_id=?,hold_set_at=?,updated_at=? "
                               "WHERE issue_key=?", (MAX_ITERATIONS_HOLD, hold_id, now(), now(), key))
            emit(connection, "budget.exhausted", key, run_id, f"pull_request:{hold_id}", scope="pull_request",
                 used=used, limit=budget["limit"])
            emit(connection, "hold.set", key, run_id, hold_id, hold_reason=MAX_ITERATIONS_HOLD)
            connection.commit()
            refuse("limit_reached", scope="pull_request", attempts=used, limit=budget["limit"],
                   hold_reason=MAX_ITERATIONS_HOLD, hold_id=hold_id,
                   continuations_remaining=budget["continuations_remaining"])
        tried = connection.execute("SELECT COUNT(*) FROM attempts WHERE issue_key=? AND problem_key=?",
                                   (key, problem)).fetchone()[0]
        if tried >= limits["per_problem"]:
            record_exhaustion(connection, key, run_id, "problem", problem, tried, limits["per_problem"])
            refuse("limit_reached", scope="problem", attempts=tried, limit=limits["per_problem"])
        authorize_write(connection, key, run_id, budgets, external_write=False)
        evidence = {"head_sha": head, "observed_at": now(),
                    "justified_by": {"source": "github_review", "evidence_id": evidence_id,
                                     "version": evidence_row["version"]}}
        connection.execute("INSERT INTO attempts(issue_key,problem_key,run_id,attempt_number,status,head_sha,updated_at,"
                           "ci_evidence_json) VALUES(?,?,?,?,?,?,?,?)",
                           (key, problem, run_id, used + 1, "running", args.head, now(),
                            json.dumps(evidence, separators=(",", ":"))))
        emit(connection, "repair.started", key, run_id, problem, attempt=used + 1, head_sha=args.head,
             review_evidence=evidence_id)
        output({"ok": True, "status": "started", "attempt": used + 1, "remaining": budget["limit"] - used - 1,
                "justified_by": evidence["justified_by"]})


def cmd_ci_observe(args) -> None:
    """Read-only: required checks and every failed check for the current head."""
    key = checked_issue(args.issue)
    policy = load_policy()
    connection = connect(read_only=True)
    try:
        row = connection.execute("SELECT pr_json FROM workflows WHERE issue_key=?", (key,)).fetchone()
    finally:
        connection.close()
    if not row or not row["pr_json"]:
        refuse("pr_not_registered")
    try:
        observation = observe_ci(json.loads(row["pr_json"]), policy)
    except EvidenceRefusal as refusal:
        refuse(refusal.status, **refusal.detail)
    output({"ok": True, "status": "observed", **observation})


def jira_me_email() -> str:
    """The email the Jira CLI is configured as, or a refusal.

    `jira me` prints the configured login. The identity is used only to keep the
    Agent from approving its own hold, so an identity this helper cannot establish
    refuses every approval instead of falling open.
    """
    try:
        proc = subprocess.run([JIRA_EXECUTABLE, "me"], capture_output=True, text=True,
                              timeout=JIRA_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL, env=jira_environment())
    except (OSError, subprocess.SubprocessError):
        refuse("agent_identity_unavailable", reason="jira_unreachable")
    if proc.returncode != 0:
        refuse("agent_identity_unavailable", reason="jira_read_failed")
    found = {email.casefold() for email in EMAIL_TOKEN_RE.findall(proc.stdout)}
    if len(found) != 1:
        refuse("agent_identity_unavailable", reason="jira_invalid_response")
    return found.pop()


def agent_identity(policy: dict) -> str:
    """The Agent's own Jira email: the configured identity when it is an email, else `jira me`."""
    target = policy.get("target")
    configured = target.get("bot_jira_identity") if isinstance(target, dict) else None
    if isinstance(configured, str) and EMAIL_TOKEN_RE.fullmatch(configured.strip()):
        return configured.strip().casefold()
    return jira_me_email()


def read_jira_comments(key: str) -> list:
    """Every comment on the issue, or refusal if the read is not provably complete."""
    def unverified_jira(reason: str) -> EvidenceRefusal:
        return EvidenceRefusal("jira_unverified", reason=reason)
    try:
        proc = subprocess.run([JIRA_EXECUTABLE, "issue", "view", key, "--raw"], capture_output=True, text=True,
                              timeout=JIRA_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL, env=jira_environment())
    except (OSError, subprocess.SubprocessError):
        raise unverified_jira("jira_unreachable")
    if proc.returncode != 0:
        raise unverified_jira("jira_read_failed")
    try:
        issue = json.loads(proc.stdout)
        block = issue["fields"]["comment"]
        comments, total, issue_key = block["comments"], block["total"], issue["key"]
    except (json.JSONDecodeError, KeyError, TypeError):
        raise unverified_jira("jira_invalid_response")
    if issue_key != key:
        raise unverified_jira("jira_issue_mismatch")
    if not isinstance(comments, list) or type(total) is not int or block.get("startAt", 0) != 0 \
            or len(comments) != total:
        raise unverified_jira("jira_comments_incomplete")
    return comments


def jira_time(value: object) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")
    except (TypeError, ValueError):
        return None


def comment_first_line(body: object) -> str | None:
    """Plain text of the first line: a string body (API v2) or the leading ADF paragraph (API v3)."""
    if isinstance(body, str):
        return body.split("\n", 1)[0].strip()
    if not isinstance(body, dict) or body.get("type") != "doc" or not isinstance(body.get("content"), list):
        return None
    first = body["content"][0] if body["content"] else None
    if not isinstance(first, dict) or first.get("type") != "paragraph":
        return None
    parts = []
    for node in first.get("content") or []:
        if not isinstance(node, dict) or node.get("type") == "hardBreak":
            break
        if node.get("type") != "text" or not isinstance(node.get("text"), str):
            return None
        parts.append(node["text"])
    return "".join(parts).strip()


def approval_problem(comment: dict, match: re.Match | None, hold: sqlite3.Row, agent_email: str,
                     used_ids: set, per_continuation: int) -> str | None:
    """Why this comment is not a valid approval of `hold`; `per_continuation` bounds a `+N` extension.

    Any human other than the Agent may approve: the Agent must not lift its own hold,
    and an app author is not a human decision-maker.
    """
    author = comment.get("author") if isinstance(comment.get("author"), dict) else {}
    account = author.get("accountId")
    email = author.get("emailAddress")
    created = jira_time(comment.get("created"))
    updater = comment.get("updateAuthor") if isinstance(comment.get("updateAuthor"), dict) else {}
    if not match or not isinstance(comment.get("id"), str) or not JIRA_COMMENT_ID_RE.fullmatch(comment["id"]):
        return "malformed"
    if match["hold_id"] != hold["hold_id"]:
        return "hold_id_mismatch"
    if not isinstance(account, str) or not ACCOUNT_ID_RE.fullmatch(account):
        return "author_unverified"
    if author.get("accountType") != "atlassian" or author.get("active") is not True:
        return "author_not_active_human"
    if not isinstance(email, str) or not EMAIL_TOKEN_RE.fullmatch(email.strip()):
        return "author_unverified"
    if email.strip().casefold() == agent_email:
        return "agent_self_approval"
    if created is None:
        return "invalid_timestamp"
    if comment.get("updated") != comment.get("created") or updater.get("accountId", account) != account:
        return "edited"
    if created < parse_time(hold["hold_set_at"]):
        return "predates_hold"
    extension = match.groupdict().get("extension")
    if extension is not None and not 1 <= int(extension) <= per_continuation:
        return "extension_out_of_range"
    if comment["id"] in used_ids:
        return "already_used"
    return None


def find_approval(comments: list, hold: sqlite3.Row, agent_email: str, used_ids: set,
                  verb: str, pattern: re.Pattern, per_continuation: int = 0) -> tuple[dict | None, list]:
    """The earliest valid `verb` comment for this hold, and why the others were rejected."""
    valid, rejected = [], []
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        line = comment_first_line(comment.get("body"))
        if not line or not line.startswith(verb):
            continue
        match = pattern.fullmatch(line)
        problem = approval_problem(comment, match, hold, agent_email, used_ids, per_continuation)
        if problem:
            rejected.append({"comment_id": comment.get("id"), "reason": problem})
            continue
        valid.append((jira_time(comment["created"]), int(comment["id"]), comment, match))
    if not valid:
        return None, rejected
    _, _, comment, match = min(valid, key=lambda item: item[:2])
    body = json.dumps(comment["body"], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return {"comment_id": comment["id"], "account_id": comment["author"]["accountId"],
            "created": comment["created"], "extension": int(match.groupdict().get("extension") or 0),
            "reason": match["reason"].strip()[:500],
            "comment_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest()}, rejected


def claiming_action(connection: sqlite3.Connection, key: str, run_id: str) -> str | None:
    """The action of the run claiming this issue, or None when no run holds it.

    A hold outlives the claim that raised it, so a hold whose run has already
    released its claim must still be liftable by a later run. An issue another
    run holds is never liftable by this one.
    """
    claim = connection.execute("SELECT run_id,action FROM claims WHERE issue_key=?", (key,)).fetchone()
    if claim is None:
        return None
    if claim["run_id"] != run_id:
        fail("claim_not_owned", 4)
    return claim["action"]


def continue_guard(connection: sqlite3.Connection, key: str, run_id: str, hold_id: str,
                   limits: dict) -> sqlite3.Row | None:
    """The max_iterations hold to lift, or None if this hold was already continued."""
    action = claiming_action(connection, key, run_id)
    if action is not None and action != "followup":
        refuse("operation_not_allowed_for_action", action=action, operation="continue")
    done = connection.execute("SELECT jira_comment_id,extension,limit_after FROM continuations "
                              "WHERE issue_key=? AND hold_id=?", (key, hold_id)).fetchone()
    if done:
        output({"ok": True, "status": "already_continued", "hold_id": hold_id, **dict(done)})
        return None
    workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
    if workflow is None:
        refuse("hold_not_continuable", hold_reason=None, hold_id=None)
    if workflow["hold_reason"] != MAX_ITERATIONS_HOLD:
        refuse("hold_not_continuable", **hold_detail(workflow))
    if workflow["hold_id"] != hold_id:
        refuse("hold_id_mismatch", **hold_detail(workflow))
    if parse_time(workflow["hold_set_at"]) is None:
        refuse("hold_not_continuable", **hold_detail(workflow))
    if workflow["phase"] in TERMINAL_PHASES:
        refuse("terminal_phase", phase=workflow["phase"])
    budget = repair_budget(connection, key, limits)
    if not budget["continuations_remaining"]:
        refuse("continuation_limit_reached", continuations=budget["continuations"], limit=limits["continuations"])
    return workflow


def cmd_continue(args) -> None:
    """Lift a max_iterations hold after a verified Jira approval, adding its extension to the budget.

    The approval is read from Jira by the helper, never taken from the caller.
    The hold is lifted only; the next `attempt-start` still verifies the PR
    and CI. A guardrail for a cooperating Agent, not an authorization boundary.
    """
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    hold_id = checked_token(args.hold_id, "hold_id")
    policy = load_policy()
    limits = repair_limits()
    connection = connect(read_only=True)
    try:
        hold = continue_guard(connection, key, run_id, hold_id, limits)
        used_ids = {row[0] for row in connection.execute(
            "SELECT jira_comment_id FROM continuations WHERE issue_key=?", (key,))}
    finally:
        connection.close()
    if hold is None:
        return
    try:
        comments = read_jira_comments(key)
    except EvidenceRefusal as refusal:
        refuse(refusal.status, **refusal.detail)
    approval, rejected = find_approval(comments, hold, agent_identity(policy), used_ids, "claw-continue", CONTINUE_RE,
                                       limits["per_continuation"])
    if approval is None:
        refuse("no_valid_approval", hold_id=hold_id, rejected=rejected)
    with write_transaction() as connection:
        current = continue_guard(connection, key, run_id, hold_id, limits)
        if current is None:
            return
        if current["hold_set_at"] != hold["hold_set_at"]:
            refuse("hold_id_mismatch", **hold_detail(current))
        if connection.execute("SELECT 1 FROM continuations WHERE issue_key=? AND jira_comment_id=?",
                              (key, approval["comment_id"])).fetchone():
            refuse("no_valid_approval", hold_id=hold_id,
                   rejected=[{"comment_id": approval["comment_id"], "reason": "already_used"}])
        budget = repair_budget(connection, key, limits)
        limit_after = budget["limit"] + approval["extension"]
        connection.execute(
            "INSERT INTO continuations(issue_key,hold_id,jira_comment_id,approver_account_id,comment_created,"
            "extension,reason,comment_sha256,run_id,iterations_used,limit_before,limit_after,granted_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (key, hold_id, approval["comment_id"], approval["account_id"], approval["created"],
             approval["extension"], approval["reason"], approval["comment_sha256"], run_id, budget["used"],
             budget["limit"], limit_after, now()))
        connection.execute(
            "INSERT INTO hold_releases(issue_key,hold_id,hold_reason,basis,jira_comment_id,approver_account_id,"
            "comment_created,reason,comment_sha256,run_id,released_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (key, hold_id, MAX_ITERATIONS_HOLD, "continuation", approval["comment_id"], approval["account_id"],
             approval["created"], approval["reason"], approval["comment_sha256"], run_id, now()))
        connection.execute("UPDATE workflows SET human_hold=0,hold_reason=NULL,hold_id=NULL,hold_set_at=NULL,"
                           "waiting_reason=NULL,next_action=NULL,next_action_at=NULL,"
                           "updated_at=? WHERE issue_key=?", (now(), key))
        emit(connection, "continuation.granted", key, run_id, hold_id, jira_comment_id=approval["comment_id"],
             approver_account_id=approval["account_id"], extension=approval["extension"], limit_after=limit_after)
        emit(connection, "hold.released", key, run_id, hold_id, hold_reason=MAX_ITERATIONS_HOLD,
             basis="continuation", jira_comment_id=approval["comment_id"],
             approver_account_id=approval["account_id"])
        output({"ok": True, "status": "continued", "hold_id": hold_id, "jira_comment_id": approval["comment_id"],
                "approver_account_id": approval["account_id"], "extension": approval["extension"],
                "repair_iterations": {"used": budget["used"], "limit": limit_after},
                "continuations_remaining": budget["continuations_remaining"] - 1,
                "rejected": rejected})


def release_guard(connection: sqlite3.Connection, key: str, run_id: str, hold_id: str) -> sqlite3.Row | None:
    """The Agent-requested hold to lift, or None if this hold was already released.

    A hold outlives the claim that raised it, so a run that no longer holds the
    claim may still release it; the workflow row itself must hold this hold.
    """
    action = claiming_action(connection, key, run_id)
    if action is not None and action != "followup":
        refuse("operation_not_allowed_for_action", action=action, operation="hold-release")
    done = connection.execute("SELECT basis,jira_comment_id FROM hold_releases WHERE issue_key=? AND hold_id=?",
                              (key, hold_id)).fetchone()
    if done:
        output({"ok": True, "status": "already_released", "hold_id": hold_id, **dict(done)})
        return None
    workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
    if workflow is None or not workflow["hold_reason"]:
        refuse("hold_not_set", hold_id=hold_id)
    # `continue` refuses terminal workflows, so release is the only way out of a terminal max_iterations hold.
    if workflow["hold_reason"] == MAX_ITERATIONS_HOLD and workflow["phase"] not in TERMINAL_PHASES:
        refuse("hold_requires_continuation", **hold_detail(workflow))
    if workflow["hold_reason"] not in HOLD_CLEARING_COMMAND or parse_time(workflow["hold_set_at"]) is None:
        refuse("hold_not_releasable", **hold_detail(workflow))
    if workflow["hold_id"] != hold_id:
        refuse("hold_id_mismatch", **hold_detail(workflow))
    return workflow


def cmd_hold_release(args) -> None:
    """Lift an Agent-requested hold after a verified Jira approval.

    The approval is read from Jira by the helper, never taken from the caller,
    and must come from a human other than the Agent itself. It lifts the hold
    only: it grants no repair budget and no authorization to write.
    A `max_iterations` hold needs `continue` until its workflow is terminal.
    """
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    hold_id = checked_token(args.hold_id, "hold_id")
    policy = load_policy()
    connection = connect(read_only=True)
    try:
        hold = release_guard(connection, key, run_id, hold_id)
        used_ids = {row[0] for row in connection.execute(
            "SELECT jira_comment_id FROM hold_releases WHERE issue_key=? AND jira_comment_id IS NOT NULL", (key,))}
    finally:
        connection.close()
    if hold is None:
        return
    try:
        comments = read_jira_comments(key)
    except EvidenceRefusal as refusal:
        refuse(refusal.status, **refusal.detail)
    approval, rejected = find_approval(comments, hold, agent_identity(policy), used_ids, "claw-release", RELEASE_RE)
    if approval is None:
        refuse("no_valid_approval", hold_id=hold_id, rejected=rejected)
    with write_transaction() as connection:
        current = release_guard(connection, key, run_id, hold_id)
        if current is None:
            return
        if current["hold_set_at"] != hold["hold_set_at"]:
            refuse("hold_id_mismatch", **hold_detail(current))
        if connection.execute("SELECT 1 FROM hold_releases WHERE issue_key=? AND jira_comment_id=?",
                              (key, approval["comment_id"])).fetchone():
            refuse("no_valid_approval", hold_id=hold_id,
                   rejected=[{"comment_id": approval["comment_id"], "reason": "already_used"}])
        connection.execute(
            "INSERT INTO hold_releases(issue_key,hold_id,hold_reason,basis,jira_comment_id,approver_account_id,"
            "comment_created,reason,comment_sha256,run_id,released_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (key, hold_id, current["hold_reason"], "approval", approval["comment_id"], approval["account_id"],
             approval["created"], approval["reason"], approval["comment_sha256"], run_id, now()))
        connection.execute("UPDATE workflows SET human_hold=0,hold_reason=NULL,hold_id=NULL,hold_set_at=NULL,"
                           "waiting_reason=NULL,next_action=NULL,next_action_at=NULL,"
                           "updated_at=? WHERE issue_key=?", (now(), key))
        emit(connection, "hold.released", key, run_id, hold_id, hold_reason=current["hold_reason"],
             basis="approval", jira_comment_id=approval["comment_id"], approver_account_id=approval["account_id"])
        output({"ok": True, "status": "released", "hold_id": hold_id, "hold_reason": current["hold_reason"],
                "jira_comment_id": approval["comment_id"], "approver_account_id": approval["account_id"],
                "rejected": rejected})


def operator_release_guard(connection: sqlite3.Connection, key: str, phase: str, policy: dict) -> sqlite3.Row:
    """The held workflow an operator may release, after every invariant the Agent must satisfy.

    The release cannot move the issue somewhere `record` would refuse: the PR binding must
    still be valid and consistent with the target phase, and the transition must be one the
    lifecycle allows. Only a workflow that already holds is releasable.
    """
    workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
    if not workflow:
        fail("issue_not_found")
    # A run owns the issue until its result is recorded or an operator recovers it; releasing
    # under a live claim would change the state the run is about to record against.
    claim = connection.execute("SELECT run_id,action FROM claims WHERE issue_key=?", (key,)).fetchone()
    if claim:
        refuse("active_claim", issue_key=key, owner_run_id=claim["run_id"], action=claim["action"])
    if not workflow["hold_reason"]:
        refuse("no_active_hold", phase=workflow["phase"])
    if workflow["phase"] in TERMINAL_PHASES:
        # Reopening a terminal issue is out of scope; terminal phases only re-record themselves.
        refuse("terminal_phase", phase=workflow["phase"])
    # A max_iterations hold is lifted only by `continue`, which adds the approved extension.
    # Releasing it here would clear the hold without the budget, and the next `attempt-start`
    # would set the same hold ID again, so the audit row would then block every retry.
    if workflow["hold_reason"] == MAX_ITERATIONS_HOLD:
        refuse("hold_requires_continuation", **hold_detail(workflow))
    if workflow["pr_json"]:
        problem = stored_pr_problem(workflow["pr_json"], policy)
        if problem:
            refuse(problem, issue_key=key)
        pr_state = json.loads(workflow["pr_json"])["state"]
        if pr_state in CLOSED_PR_STATES and phase not in TERMINAL_PHASES:
            refuse("terminal_phase_requires_matching_pr_state", pr_state=pr_state, to_phase=phase)
        if phase not in PR_PHASES or (pr_state == "open" and phase != "draft_open"):
            refuse("phase_contradicts_registered_pr", pr_state=pr_state, to_phase=phase)
    elif phase in PR_PHASES:
        refuse("phase_requires_registered_pr", to_phase=phase)
    if phase not in PHASE_TRANSITIONS.get(workflow["phase"], ()):
        refuse("phase_transition_refused", from_phase=workflow["phase"], to_phase=phase)
    if not workflow["hold_id"]:
        refuse("hold_id_missing", hold_reason=workflow["hold_reason"])
    if connection.execute("SELECT 1 FROM hold_releases WHERE issue_key=? AND hold_id=?",
                          (key, workflow["hold_id"])).fetchone():
        refuse("hold_release_exists", issue_key=key, hold_id=workflow["hold_id"])
    return workflow


def cmd_operator_release(args) -> None:
    """Operator-only: clear a stuck hold and return the issue to a working phase.

    A schema-1 to schema-2 migration sets `<issue>:migrated-v1` holds that only `hold-release`
    would lift, and `hold-release` needs a Jira approval that does not exist on the deployment.
    This command is the audited operator path for those holds: it keeps every Agent-side
    invariant, writes one `hold_releases` row and one `hold.released` event, and grants no
    authorization, budget, claim or repair attempt.
    """
    key = checked_issue(args.issue)
    phase = args.to_phase
    if phase not in LIFECYCLE_PHASES:
        fail("invalid_release_phase")
    if phase in TERMINAL_PHASES:
        refuse("cannot_release_to_terminal_phase", to_phase=phase)
    operator = (args.operator or "").strip()
    reason = (args.reason or "").strip()
    evidence = [item.strip() for item in args.evidence if item and item.strip()]
    if not operator or not reason or not evidence:
        refuse("release_requires_operator_reason_and_evidence")
    # The operator identity also forms the audit run ID, so it obeys the same token rules as
    # every other run ID; the reason and the evidence references stay single-line free text.
    operator = checked_token(operator, "operator_id")
    reason = checked_release_text(reason, "release_reason")
    evidence = [checked_release_text(item, "release_evidence") for item in evidence]
    policy = load_policy()
    run_id = f"operator-release:{operator}"
    with write_transaction() as connection:
        workflow = operator_release_guard(connection, key, phase, policy)
        from_phase, hold_id, hold_reason = workflow["phase"], workflow["hold_id"], workflow["hold_reason"]
        # `hold_releases.basis` accepts only approval, continuation or terminal_pr. An operator
        # release is none of them, so it is recorded as `approval` (the closest basis: a human
        # authorized lifting the hold) and the operator identity plus every evidence reference
        # stay in the reason text, because the table has no operator or evidence column.
        audit_reason = f"operator {operator}: {reason}; evidence: {', '.join(evidence)}"
        release = connection.execute(
            "INSERT INTO hold_releases(issue_key,hold_id,hold_reason,basis,jira_comment_id,approver_account_id,"
            "comment_created,reason,comment_sha256,run_id,released_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (key, hold_id, hold_reason, "approval", None, None, None, audit_reason, None, run_id, now()))
        release_id = release.lastrowid
        connection.execute(
            "UPDATE workflows SET phase=?,human_hold=0,hold_reason=NULL,hold_id=NULL,hold_set_at=NULL,"
            "waiting_reason=NULL,next_action=NULL,next_action_at=NULL,updated_at=? WHERE issue_key=?",
            (phase, now(), key))
        emit(connection, "hold.released", key, run_id, hold_id, hold_reason=hold_reason, basis="approval",
             source="operator", operator=operator, reason=reason, evidence=evidence, release_id=release_id,
             from_phase=from_phase, to_phase=phase)
        output({"ok": True, "status": "released", "issue_key": key, "from_phase": from_phase, "to_phase": phase,
                "hold_id": hold_id, "operator": operator, "release_id": release_id})


def cmd_attempt_finish(args) -> None:
    key=checked_issue(args.issue); run_id=checked_token(args.run_id,"run_id"); problem=checked_token(args.problem_key,"problem_key")
    connection=connect()
    try:
        begin(connection); require_claim(connection,key,run_id)
        cursor=connection.execute("UPDATE attempts SET status=?,updated_at=? WHERE issue_key=? AND problem_key=? AND run_id=? AND status='running'",
                                  (args.status,now(),key,problem,run_id))
        if not cursor.rowcount:
            connection.rollback(); fail("attempt_not_running")
        emit(connection,"repair.finished",key,run_id,problem,status=args.status)
        connection.commit(); output({"ok":True,"status":args.status,"problem_key":problem})
    except SystemExit:
        raise
    except sqlite3.Error:
        connection.rollback(); fail("state_write_failed")
    finally:
        connection.close()


def stored_effect_response(row: sqlite3.Row, policy: dict) -> dict:
    response = {"ok": True, "status": "verified" if row["status"] == "verified" else "reconcile",
                "effect_id": row["effect_id"], "stored_status": row["status"]}
    if row["status"] in {"held", "failed"}:
        state = retry_state(row, policy)
        response["retries_remaining"] = state["retries_remaining"]
        if row["status"] == "held":
            response["next_retry_at"] = state["next_retry_at"]
    return response


def guard_triage_comment(connection: sqlite3.Connection, key: str, workflow: sqlite3.Row,
                         supplied: str) -> None:
    """An unchanged issue never gets a second triage comment.

    The fingerprint is the Agent's statement of the inputs its verdict rests on,
    so requiring it here makes "same inputs, same verdict" a property of the
    helper instead of the Agent's goodwill. A materially changed issue hashes
    differently and still posts.

    The refusal also needs a comment that was actually written. `record` keeps
    the fingerprint of a run that analysed the issue but posted nothing — a held
    run, an observe run, a run whose delivery failed — and those issues must stay
    writable, or an issue could never receive the comment it was refused.
    """
    if not supplied:
        fail("triage_comment_requires_input_fingerprint")
    if not FINGERPRINT_RE.fullmatch(supplied):
        fail("invalid_input_fingerprint")
    stored = workflow["input_fingerprint"]
    if not stored or stored != supplied:
        return
    if not connection.execute(
            "SELECT 1 FROM effects WHERE issue_key=? AND operation='triage_comment' AND status='verified'",
            (key,)).fetchone():
        return
    fail("input_unchanged_no_comment", input_fingerprint=supplied)


def guard_pr_reference(connection: sqlite3.Connection, key: str, workflow: sqlite3.Row) -> None:
    """An issue never gets a second Jira PR-reference comment.

    The marked comment is the proof of the write, so a run adopts an existing
    marker before it reaches this guard. When the journal already holds a
    verified `pr_reference` but the marker is gone from Jira — an operator
    deleted the comment, say — the helper refuses rather than posting again,
    because a second identical comment is the OSAC-4074 failure.
    """
    row = connection.execute(
        "SELECT effect_id,external_id FROM effects WHERE issue_key=? AND operation='pr_reference' "
        "AND status='verified' ORDER BY updated_at DESC, effect_id DESC LIMIT 1", (key,)).fetchone()
    if row:
        refuse("pr_reference_already_posted", issue_key=key, effect_id=row["effect_id"],
               comment_id=row["external_id"], phase=workflow["phase"])


def cmd_effect_start(args) -> None:
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    effect = checked_token(args.effect_id, "effect_id")
    expected = checked_effect_expected(args.operation, args.expected)
    checked_expected(args.operation, expected)
    # The operator rule: while proto/gen cannot be regenerated (no buf.build egress) an
    # autofix that changes proto inputs must not open a PR. The skill passes the changed
    # paths it read from the worktree; a guardrail, not a substitute for that review.
    if args.operation == "create_draft_pr" and getattr(args, "changed_path", None):
        policy = load_policy()
        if proto_changes_blocked(policy):
            blocked = proto_change_paths(args.changed_path)
            if blocked:
                refuse("proto_change_blocked", operation="create_draft_pr", paths=blocked,
                       policy_flag="jira.block_proto_changes",
                       remediation="decline with lifecycle --set blocked --note-file",
                       gap="OCE/LeanPOC/docs/GAP-PROTO-CODEGEN-2026-12-08.md")
    policy = retry_policy()
    budgets = budget_limits()
    with write_transaction() as connection:
        claim = require_claim(connection, key, run_id)
        workflow = ensure_workflow(connection, key)
        if args.operation == "triage_comment":
            guard_triage_comment(connection, key, workflow, args.fingerprint)
        row = connection.execute("SELECT * FROM effects WHERE issue_key=? AND effect_id=?", (key, effect)).fetchone()
        if row:
            if row["operation"] != args.operation:
                fail("effect_operation_mismatch", stored_operation=row["operation"])
            # Reporting a resolved effect is read-only reconciliation: the receipt is the
            # truth about the write, and the caller's `expected` is evidence for a write
            # that is still open, not a contract for one already resolved. A stale head
            # here used to fail the whole turn (OSAC-6373). An unresolved intent or
            # pending effect must still match, or the caller is rewriting the target.
            if row["status"] in {"intent", "pending"} \
                    and expected and row["expected"] and expected != row["expected"]:
                fail("effect_expected_mismatch", stored_expected=row["expected"])
            # Reporting a non-pending effect is read-only reconciliation, so it needs no guard.
            if row["status"] != "pending":
                output(stored_effect_response(row, policy))
                return
            effect_guard(connection, key, workflow, claim["action"], run_id, effect, args.operation,
                         expected or row["expected"])
            authorize_write(connection, key, run_id, budgets)
            connection.execute(
                "UPDATE effects SET status='intent',run_id=?,expected=COALESCE(?,expected),updated_at=? "
                "WHERE issue_key=? AND effect_id=?", (run_id, expected, now(), key, effect))
            emit(connection, "effect.intent", key, run_id, effect, operation=args.operation, kind="from_pending")
            output({"ok": True, "status": "intent_recorded", "effect_id": effect})
            return
        effect_guard(connection, key, workflow, claim["action"], run_id, effect, args.operation, expected)
        authorize_write(connection, key, run_id, budgets)
        connection.execute(
            "INSERT INTO effects(issue_key,effect_id,operation,status,expected,run_id,updated_at) VALUES(?,?,?,?,?,?,?)",
            (key, effect, args.operation, "intent", expected, run_id, now()))
        emit(connection, "effect.intent", key, run_id, effect, operation=args.operation, kind="new")
        output({"ok": True, "status": "intent_recorded", "effect_id": effect})


def cmd_effect_finish(args) -> None:
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    effect = checked_token(args.effect_id, "effect_id")
    external_id = checked_token(args.external_id, "external_id") if args.external_id else None
    verification = checked_token(args.verification, "verification") if args.verification else None
    failure_class = args.failure_class or None
    if args.status == "verified" and not (external_id and verification):
        fail("verified_requires_receipt")
    if failure_class and args.status == "verified":
        fail("failure_class_requires_unverified_outcome")
    if args.retry_after_seconds is not None and args.status != "held":
        fail("retry_after_requires_held")
    policy = retry_policy()
    retry_after = args.retry_after_seconds or 0
    if not 0 <= retry_after <= policy["max_retry_after"] * 60:
        fail("invalid_retry_after")
    with write_transaction() as connection:
        require_claim(connection, key, run_id)
        row = connection.execute("SELECT * FROM effects WHERE issue_key=? AND effect_id=?", (key, effect)).fetchone()
        if not row:
            fail("effect_intent_not_found")
        if args.status not in FINISH_TRANSITIONS.get(row["status"], set()):
            fail("effect_transition_refused", from_status=row["status"], to_status=args.status)
        moment = utc_now()
        response = {"ok": True, "status": args.status, "effect_id": effect}
        replay = row["status"] == "unknown" == args.status and \
            (failure_class or row["failure_class"]) == row["failure_class"] and \
            (external_id or row["external_id"]) == row["external_id"]
        if args.status == "verified":
            connection.execute(
                "UPDATE effects SET status='verified',external_id=?,verification=?,next_retry_at=NULL,updated_at=? "
                "WHERE issue_key=? AND effect_id=?", (external_id, verification, iso(moment), key, effect))
        elif args.status == "unknown":
            connection.execute(
                "UPDATE effects SET status='unknown',failure_class=COALESCE(?,failure_class),"
                "external_id=COALESCE(?,external_id),verification=COALESCE(?,verification),updated_at=? "
                "WHERE issue_key=? AND effect_id=?",
                (failure_class, external_id, verification, iso(moment), key, effect))
        else:
            if row["status"] == "unknown" and not verification:
                fail("reconcile_requires_read_back")
            failure_class = failure_class or row["failure_class"]
            if not failure_class:
                fail("failure_class_required")
            remaining = policy["classes"][failure_class][0] - row["retry_count"]
            if remaining <= 0:
                status, next_retry_at = "failed", None
                response.update(status="failed", retries_remaining=0, retry_budget_exhausted=True)
            else:
                wait = max(backoff_minutes(policy, failure_class, row["retry_count"]) * 60, retry_after)
                status, next_retry_at = "held", iso(moment + dt.timedelta(seconds=wait))
                response.update(retries_remaining=remaining, next_retry_at=next_retry_at)
            response["failure_class"] = failure_class
            connection.execute(
                "UPDATE effects SET status=?,failure_class=?,external_id=COALESCE(?,external_id),"
                "verification=COALESCE(?,verification),next_retry_at=?,updated_at=? WHERE issue_key=? AND effect_id=?",
                (status, failure_class, external_id, verification, next_retry_at, iso(moment), key, effect))
        if not replay:
            emit(connection, "effect.outcome", key, run_id, effect, operation=row["operation"],
                 status=response["status"], failure_class=failure_class or row["failure_class"],
                 retry_count=row["retry_count"], external_id=external_id or row["external_id"])
        output(response)


def cmd_effect_retry(args) -> None:
    """Re-arm a held effect under its stable ID within the policy budget and backoff."""
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    effect = checked_token(args.effect_id, "effect_id")
    supplied = args.expected or ""
    policy = retry_policy()
    budgets = budget_limits()
    with write_transaction() as connection:
        claim = require_claim(connection, key, run_id)
        workflow = ensure_workflow(connection, key)
        row = connection.execute("SELECT * FROM effects WHERE issue_key=? AND effect_id=?", (key, effect)).fetchone()
        if not row:
            fail("effect_not_found")
        expected = checked_effect_expected(row["operation"], supplied)
        if row["status"] == "unknown":
            refuse("reconcile_required", effect_id=effect)
        if row["status"] == "failed":
            refuse("retry_budget_exhausted", effect_id=effect, retry_count=row["retry_count"])
        if row["status"] != "held":
            refuse("effect_not_retryable", effect_id=effect, stored_status=row["status"])
        if expected and row["expected"] and expected != row["expected"]:
            fail("effect_expected_mismatch", stored_expected=row["expected"])
        checked_expected(row["operation"], expected or row["expected"])
        effect_guard(connection, key, workflow, claim["action"], run_id, effect, row["operation"],
                     row["expected"] or expected)
        state = retry_state(row, policy)
        if state["retries_remaining"] <= 0:
            connection.execute("UPDATE effects SET status='failed',next_retry_at=NULL,updated_at=? "
                               "WHERE issue_key=? AND effect_id=?", (now(), key, effect))
            emit(connection, "effect.outcome", key, run_id, effect, operation=row["operation"], status="failed",
                 failure_class=state["failure_class"], retry_count=row["retry_count"],
                 external_id=row["external_id"])
            connection.commit()
            refuse("retry_budget_exhausted", effect_id=effect, retry_count=row["retry_count"])
        due = parse_time(state["next_retry_at"])
        if due is None:
            fail("stored_retry_time_invalid", effect_id=effect, next_retry_at=state["next_retry_at"])
        if due > utc_now():
            refuse("not_due", effect_id=effect, next_retry_at=state["next_retry_at"])
        authorize_write(connection, key, run_id, budgets)
        retry = row["retry_count"] + 1
        connection.execute(
            "UPDATE effects SET status='intent',retry_count=?,run_id=?,expected=COALESCE(expected,?),"
            "failure_class=?,external_id=NULL,verification=NULL,next_retry_at=NULL,updated_at=? "
            "WHERE issue_key=? AND effect_id=?",
            (retry, run_id, expected, state["failure_class"], now(), key, effect))
        emit(connection, "effect.intent", key, run_id, effect, operation=row["operation"], kind="retry", retry=retry)
        output({"ok": True, "status": "intent_recorded", "effect_id": effect, "retry": retry,
                "retries_remaining": state["retries_remaining"] - 1})


def cmd_notification_reserve(args) -> None:
    key=checked_issue(args.issue); run_id=checked_token(args.run_id,"run_id"); event=checked_token(args.event_key,"event_key")
    connection=connect()
    try:
        begin(connection); require_claim(connection,key,run_id); ensure_workflow(connection,key)
        refuse_expired_run(connection, key, run_id)
        row=connection.execute("SELECT status FROM notifications WHERE issue_key=? AND event_key=?",(key,event)).fetchone()
        if row:
            connection.rollback(); output({"ok":True,"status":"duplicate" if row["status"]=="sent" else "reconcile","stored_status":row["status"],"event_key":event}); return
        summary_hash=hashlib.sha256(args.summary.encode("utf-8")).hexdigest()
        action_hash=hashlib.sha256(args.requested_action.encode("utf-8")).hexdigest() if args.requested_action else None
        connection.execute("INSERT INTO notifications(issue_key,event_key,event_type,status,summary_sha256,requested_action_sha256,run_id,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                           (key,event,args.event_type,"pending",summary_hash,action_hash,run_id,now()))
        connection.commit(); output({"ok":True,"status":"send","event_key":event})
    except SystemExit:
        raise
    except sqlite3.Error:
        connection.rollback(); fail("state_write_failed")
    finally:
        connection.close()


def cmd_notification_finish(args) -> None:
    key=checked_issue(args.issue); run_id=checked_token(args.run_id,"run_id"); event=checked_token(args.event_key,"event_key")
    if args.status=="sent" and not all((args.channel_id,args.thread_ts,args.message_ts)):
        fail("sent_requires_message_receipt")
    connection=connect()
    try:
        begin(connection); require_claim(connection,key,run_id)
        before=connection.execute("SELECT status,event_type FROM notifications WHERE issue_key=? AND event_key=?",(key,event)).fetchone()
        cursor=connection.execute("UPDATE notifications SET status=?,channel_id=COALESCE(?,channel_id),thread_ts=COALESCE(?,thread_ts),message_ts=COALESCE(?,message_ts),updated_at=? WHERE issue_key=? AND event_key=? AND status IN ('pending','unknown','held')",
                                  (args.status,args.channel_id or None,args.thread_ts or None,args.message_ts or None,now(),key,event))
        if not cursor.rowcount:
            connection.rollback(); fail("notification_reservation_not_found")
        if before["status"]!=args.status:
            emit(connection,"notification.outcome",key,run_id,event,notification_type=before["event_type"],status=args.status)
        connection.commit(); output({"ok":True,"status":args.status,"event_key":event})
    except SystemExit:
        raise
    except sqlite3.Error:
        connection.rollback(); fail("state_write_failed")
    finally:
        connection.close()


def resolve_pr(stored_json: str | None, new: dict | None) -> str | None:
    """A registered PR's identity is immutable; only draft/state observations change."""
    if new is None:
        return stored_json
    if stored_json:
        stored = json.loads(stored_json)
        if any(stored.get(field) != new[field] for field in PR_IDENTITY_FIELDS):
            fail("pr_identity_conflict", registered_pr=stored.get("url"))
    return json.dumps(new, separators=(",", ":"))


def check_pending_sync(connection: sqlite3.Connection, key: str, run_id: str, items: list) -> None:
    """pending_sync reports the journal; it never changes an existing effect's status."""
    for item in items:
        effect_id, target, status = item["effect_id"], item["target"], item["status"]
        if target == "slack":
            row = connection.execute("SELECT status FROM notifications WHERE issue_key=? AND event_key=?",
                                     (key, effect_id)).fetchone()
            if not row or row["status"] != status:
                fail("pending_sync_mismatch", effect_id=effect_id, stored_status=row["status"] if row else None)
            continue
        row = connection.execute("SELECT operation,status FROM effects WHERE issue_key=? AND effect_id=?",
                                 (key, effect_id)).fetchone()
        if row:
            if row["operation"] not in PENDING_TARGET_OPERATIONS[target] or row["status"] != status:
                fail("pending_sync_mismatch", effect_id=effect_id, stored_operation=row["operation"],
                     stored_status=row["status"])
            continue
        operation = PENDING_TARGET_DEFAULT_OPERATION.get(target)
        if status != "pending" or not operation:
            fail("pending_sync_requires_effect_intent", effect_id=effect_id)
        blocker = blocking_effect(connection, key, effect_id, operation, None)
        if blocker:
            fail("pending_sync_conflicts_with_effect", effect_id=effect_id, blocking_effect_id=blocker["effect_id"])
        connection.execute(
            "INSERT INTO effects(issue_key,effect_id,operation,status,verification,run_id,updated_at) "
            "VALUES(?,?,?,?,?,?,?)", (key, effect_id, operation, "pending", item["reason"], run_id, now()))
        emit(connection, "effect.queued", key, run_id, effect_id, operation=operation)


def pr_identity(pr: dict) -> tuple:
    return tuple(pr[field] for field in PR_IDENTITY_FIELDS)


def github_http_status(reason: str) -> int | None:
    match = re.fullmatch(r"github_http_(\d{3})", reason)
    return int(match[1]) if match else None


def verify_terminal_pr(pr: dict, phase: str) -> str | None:
    """None if GitHub shows the registered PR in the state `phase` names, else why it could not tell.

    Only an outage (no HTTP answer, 429, 5xx, an unusable body) is returned, so `record` can defer.
    A credential problem or an answer that contradicts the report is refused.
    """
    try:
        state, _ = read_pull_request(pr)
    except EvidenceRefusal as refusal:
        reason = refusal.detail.get("reason", "")
        status = github_http_status(reason)
        if refusal.status == "ci_unverified":
            if status in (401, 403) or refusal.detail.get("auth_required"):
                fail("github_access_denied", reason=reason, repository=pr["repository"], number=pr["number"],
                     operator_action="fix the Agent's GitHub credential or its read access to the repository, "
                                     "then repeat `record` with the same result file")
            if status is None or status == 429 or status >= 500:
                return reason
        fail("terminal_pr_unverified", cause=refusal.status, **refusal.detail)
    if state != phase:
        fail("terminal_pr_unverified", cause="pr_state_mismatch", expected=phase, pr_state=state)
    return None


def needs_terminal_verification(result: dict, workflow: sqlite3.Row) -> bool:
    """A merged/closed phase is committed only on GitHub's word, never on the Agent's report alone.

    This covers entering the phase and ending a hold on a finished PR; re-recording a phase that was
    already confirmed, with the hold kept, changes nothing.
    """
    return result["phase"] in CLOSED_PR_STATES and (
        workflow["phase"] != result["phase"] or bool(workflow["hold_reason"] and not result["human_hold"]))


def observe_terminal_pr(result: dict) -> dict | None:
    """Read the registered PR when `result` reports it finished; None if no read applies.

    Only the PR already registered for the workflow is read, so verification cannot introduce a PR
    identity. No transaction is open during the request, so `record` revalidates the observation
    before acting on it.
    """
    key, run_id = result["issue_key"], result["run_id"]
    connection = connect(read_only=True)
    try:
        require_claim(connection, key, run_id, result["action"])
        if connection.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone():
            return None
        workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
    finally:
        connection.close()
    if not workflow or not workflow["pr_json"] or not needs_terminal_verification(result, workflow):
        return None
    if result["phase"] not in PHASE_TRANSITIONS.get(workflow["phase"], ()):
        return None
    registered = json.loads(workflow["pr_json"])
    if pr_identity(registered) != pr_identity(result["pr"]):
        return None
    return {"hold_id": workflow["hold_id"], "pr": pr_identity(registered),
            "unavailable": verify_terminal_pr(registered, result["phase"])}


def apply_result(connection: sqlite3.Connection, result: dict, policy: dict, digest: str,
                 observation: dict | None) -> dict:
    """Record a validated result in the caller's transaction; return the command response."""
    key = result["issue_key"]
    run_id = result["run_id"]
    require_claim(connection, key, run_id, result["action"])
    workflow = ensure_workflow(connection, key)
    old = connection.execute("SELECT result_digest FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if old:
        if old["result_digest"] != digest:
            fail("run_result_conflict")
        return {"ok": True, "status": "already_recorded", "issue_key": key, "run_id": run_id}
    allowed = PHASE_TRANSITIONS.get(workflow["phase"])
    if allowed is None:
        fail("stored_phase_invalid", phase=workflow["phase"])
    if result["phase"] not in allowed:
        fail("phase_transition_refused", from_phase=workflow["phase"], to_phase=result["phase"])
    # A finished PR is verified against the registered one; the result cannot register it.
    if result["phase"] in CLOSED_PR_STATES and not workflow["pr_json"]:
        fail("phase_requires_registered_pr", phase=result["phase"])
    pr_json = resolve_pr(workflow["pr_json"], result["pr"])
    if result["phase"] in PR_PHASES and not pr_json:
        fail("phase_requires_registered_pr", phase=result["phase"])
    verify = needs_terminal_verification(result, workflow)
    deferred, same_hold = None, False
    if verify:
        if not (observation and observation["pr"] == pr_identity(json.loads(workflow["pr_json"]))):
            fail("terminal_pr_unverified", cause="state_changed_during_read")
        deferred = observation["unavailable"]
        # The PR's state holds whatever the hold; a hold is superseded only if it is the one observed.
        same_hold = observation["hold_id"] == workflow["hold_id"]
    confirmed = verify and not deferred
    if workflow["hold_reason"] and not result["human_hold"] and not (verify and same_hold):
        fail("hold_clear_requires_approval", clear_with=HOLD_CLEARING_COMMAND.get(workflow["hold_reason"]),
             **hold_detail(workflow))
    unfinished = connection.execute(
        "SELECT effect_id FROM effects WHERE issue_key=? AND run_id=? AND status='intent' ORDER BY effect_id",
        (key, run_id)).fetchall()
    if unfinished:
        fail("run_has_unfinished_effects", effect_ids=[row[0] for row in unfinished])
    running = connection.execute("SELECT problem_key FROM attempts WHERE issue_key=? AND run_id=? "
                                 "AND status='running'", (key, run_id)).fetchone()
    if running:
        fail("run_has_running_attempt", problem_key=running["problem_key"])
    unsent = connection.execute(
        "SELECT event_key FROM notifications WHERE issue_key=? AND run_id=? AND status='pending' ORDER BY event_key",
        (key, run_id)).fetchall()
    if unsent:
        fail("run_has_unfinished_notifications", event_keys=[row[0] for row in unsent])
    for item in result["actions_completed"]:
        row = connection.execute("SELECT operation,status,external_id,verification FROM effects "
                                 "WHERE issue_key=? AND effect_id=?", (key, item["effect_id"])).fetchone()
        if not row:
            fail("effect_requires_prior_intent", effect_id=item["effect_id"])
        if row["operation"] != item["operation"]:
            fail("effect_operation_mismatch", effect_id=item["effect_id"], stored_operation=row["operation"])
        if row["status"] != "verified":
            fail("effect_not_verified", effect_id=item["effect_id"], stored_status=row["status"])
        if (row["external_id"], row["verification"]) != (item["external_id"], item["verification"]):
            fail("effect_verification_mismatch", effect_id=item["effect_id"])
    check_pending_sync(connection, key, run_id, result["pending_sync"])
    note = result["notification"]
    if note:
        row = connection.execute("SELECT status,channel_id,thread_ts,message_ts FROM notifications "
                                 "WHERE issue_key=? AND event_key=?", (key, note["event_identity"])).fetchone()
        if not row or row["status"] != note["status"]:
            fail("notification_requires_matching_receipt")
        if note["status"] == "sent" and (row["channel_id"], row["thread_ts"], row["message_ts"]) != \
                (note["channel_id"], note["thread_ts"], note["message_ts"]):
            fail("notification_receipt_mismatch")
    phase, plan = result["phase"], (result["waiting_reason"], result["next_action"], result["next_action_at"])
    if deferred:
        # Nothing finished is committed unverified: the workflow stays as it was for a later followup.
        phase, pr_json = workflow["phase"], workflow["pr_json"]
        plan = (workflow["waiting_reason"], workflow["next_action"], workflow["next_action_at"])
    hold_reason, hold_id, hold_set_at = workflow["hold_reason"], workflow["hold_id"], workflow["hold_set_at"]
    superseded = hold_reason if confirmed and same_hold and not result["human_hold"] else None
    if superseded:
        hold_reason = hold_id = hold_set_at = None
    if result["human_hold"] and not hold_reason:
        waiting = result["waiting_reason"]
        hold_reason = waiting if waiting in HOLD_REASONS else "human_requested"
        hold_id, hold_set_at = f"{key}:{run_id}", now()
    emit(connection, "run.recorded", key, run_id, action=result["action"], outcome=result["outcome"],
         from_phase=workflow["phase"], to_phase=phase)
    if pr_json and not workflow["pr_json"]:
        pr = json.loads(pr_json)
        emit(connection, "pr.registered", key, run_id, pr["url"], repository=pr["repository"], number=pr["number"])
    if superseded:
        connection.execute(
            "INSERT INTO hold_releases(issue_key,hold_id,hold_reason,basis,reason,run_id,released_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (key, workflow["hold_id"], superseded, "terminal_pr", result["phase"], run_id, now()))
        emit(connection, "hold.released", key, run_id, workflow["hold_id"], hold_reason=superseded,
             basis="terminal_pr", pr_state=result["phase"])
    if deferred:
        emit(connection, "terminal_pr.unverified", key, run_id, json.loads(pr_json)["url"],
             reported_state=result["phase"], phase=phase, reason=deferred, hold_id=workflow["hold_id"])
    if hold_reason and not workflow["hold_reason"]:
        emit(connection, "hold.set", key, run_id, hold_id, hold_reason=hold_reason)
    connection.execute(
        "INSERT INTO runs(run_id,issue_key,action,outcome,phase,source_sha,pr_url,observed_head,workspace_path,"
        "result_digest,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, key, result["action"], result["outcome"], phase, result["source_sha"],
         (result["pr"] or {}).get("url"), result["observed_head"], result["workspace_path"], digest, now()))
    connection.execute(
        "UPDATE workflows SET phase=?,input_fingerprint=COALESCE(?,input_fingerprint),policy_version=?,"
        "authorization_ref=COALESCE(?,authorization_ref),waiting_reason=?,next_action=?,next_action_at=?,"
        "human_hold=?,hold_reason=?,hold_id=?,hold_set_at=?,pr_json=?,updated_at=? WHERE issue_key=?",
        (phase, result["input_fingerprint"], BUNDLE_VERSION, result["authorization_ref"], *plan,
         int(bool(hold_reason)), hold_reason, hold_id, hold_set_at, pr_json, now(), key))
    return {"ok": True, "status": "recorded", "issue_key": key, "run_id": run_id, "phase": phase,
            "hold_reason": hold_reason, "hold_id": hold_id,
            **({"terminal_pr": "unverified", "reason": deferred} if deferred else {})}


def guard_autofix_decline(connection: sqlite3.Connection, result: dict) -> None:
    """An autofix run that decides not to fix must say why on the issue first.

    A silent decline is the defect this guard exists to stop: the issue keeps its
    candidate label, stays selectable, and nobody learns the bot already looked.
    `lifecycle --set blocked --note-file` posts the marked comment and applies the
    owned blocked label in the same run, so its effect is the proof the note exists.
    A journaled but unverified note also satisfies the guard — a Jira hiccup must not
    wedge the run — and the effect reconciliation still owns the retry.
    """
    if result["action"] != "autofix" or result["outcome"] not in {"no_change", "skipped"}:
        return
    row = connection.execute(
        "SELECT 1 FROM effects WHERE issue_key=? AND run_id=? AND operation='milestone_comment' "
        "AND effect_id LIKE 'blocked-note-%'", (result["issue_key"], result["run_id"])).fetchone()
    if row is None:
        fail("autofix_decline_note_required", issue_key=result["issue_key"],
             hint="before recording, run lifecycle ISSUE <same RUN_ID> --set blocked --note-file <file> "
                  "under this run's claim")


def cmd_record(args) -> None:
    policy = load_policy()
    result = load_json(args.file)
    validate_result(result, policy)
    raw = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    observation = observe_terminal_pr(result) if result["phase"] in CLOSED_PR_STATES else None
    with write_transaction() as connection:
        guard_autofix_decline(connection, result)
        response = apply_result(connection, result, policy, digest, observation)
    output(response)


def cmd_events(args) -> None:
    """Print committed events as JSONL, oldest first, after a cursor.

    Event IDs only increase and commit in ID order, so a consumer resumes from the last
    `event_id` it processed.
    """
    if args.after_id < 0 or not 1 <= args.limit <= 10000:
        fail("invalid_events_cursor")
    connection = connect(read_only=True)
    try:
        rows = connection.execute("SELECT * FROM events WHERE event_id>? ORDER BY event_id LIMIT ?",
                                  (args.after_id, args.limit)).fetchall()
    finally:
        connection.close()
    for row in rows:
        output({"event_id": row["event_id"], "occurred_at": row["occurred_at"], "event_type": row["event_type"],
                "issue_key": row["issue_key"], "run_id": row["run_id"], "subject": row["subject"],
                "detail": json.loads(row["detail_json"])})


def triage_labels(policy: dict) -> dict:
    """The owned triage label for each verdict, from policy."""
    block = policy.get("jira", {}).get("triage_labels")
    if not isinstance(block, dict) or set(block) != set(TRIAGE_VERDICTS) \
            or any(not isinstance(value, str) or not TOKEN_RE.fullmatch(value) for value in block.values()):
        fail("state_policy_invalid")
    return block


def triage_marker(assessment_key: str) -> str:
    return f"[oce-lean-poc:triage:{assessment_key}]"


def comment_body_text(body: object) -> str:
    """Plain text of a comment body: a REST v2 string or the text nodes of an ADF document."""
    if isinstance(body, str):
        return body
    parts: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            kind = node.get("type")
            if kind == "text" and isinstance(node.get("text"), str):
                parts.append(node["text"])
            elif kind == "hardBreak":
                parts.append("\n")
            for child in node.get("content") or ():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(body)
    return "".join(parts)


def read_issue_safely(key: str) -> dict | None:
    """The raw issue for a read-back, or None when Jira cannot answer or names another issue."""
    try:
        proc = subprocess.run([JIRA_EXECUTABLE, "issue", "view", key, "--raw"], capture_output=True, text=True,
                              timeout=JIRA_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL, env=jira_environment())
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        issue = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError):
        return None
    return issue if isinstance(issue, dict) and issue.get("key") == key else None


def safe_comment_list(issue: dict | None) -> list | None:
    try:
        block = issue["fields"]["comment"]
        comments, total = block["comments"], block["total"]
    except (KeyError, TypeError):
        return None
    if not isinstance(comments, list) or type(total) is not int or block.get("startAt", 0) != 0 \
            or len(comments) != total:
        return None
    return comments


def safe_labels(issue: dict | None) -> list | None:
    try:
        labels = issue["fields"]["labels"]
    except (KeyError, TypeError):
        return None
    return labels if isinstance(labels, list) and all(isinstance(item, str) for item in labels) else None


def safe_marked_comment_id(comments: list | None, marker: str) -> str | None:
    """The newest comment id whose body carries the marker, or None."""
    ids = []
    for comment in comments or ():
        if not isinstance(comment, dict):
            continue
        comment_id = comment.get("id")
        if isinstance(comment_id, str) and JIRA_COMMENT_ID_RE.fullmatch(comment_id) \
                and marker in comment_body_text(comment.get("body")):
            ids.append(comment_id)
    return max(ids, key=int) if ids else None


def issue_comment_list(issue: dict) -> list:
    """A complete comment list; an incomplete read must stop before the first write."""
    comments = safe_comment_list(issue)
    if comments is None:
        refuse("jira_unverified", reason="jira_comments_unavailable")
    return comments


def issue_labels(issue: dict) -> list:
    labels = safe_labels(issue)
    if labels is None:
        fail("jira_invalid_response")
    return labels


def marked_comment_id(comments: list, marker: str) -> str | None:
    for comment in comments:
        if isinstance(comment, dict) and marker in comment_body_text(comment.get("body")):
            comment_id = comment.get("id")
            if not isinstance(comment_id, str) or not JIRA_COMMENT_ID_RE.fullmatch(comment_id):
                refuse("jira_unverified", reason="jira_comment_id_invalid")
    return safe_marked_comment_id(comments, marker)


def comment_with_marker(text: str, marker: str) -> str:
    """The comment body, guaranteed to end with the marker line."""
    base = text.rstrip()
    if not base:
        return marker + "\n"
    if base.splitlines()[-1].strip() == marker:
        return text if text.endswith("\n") else text + "\n"
    return base + "\n\n" + marker + "\n"


def triage_template(comment_path: Path, text: str, marker: str, key: str, assessment_key: str) -> Path:
    """The caller's body when it already ends with the marker, else a bounded scratch copy with it appended."""
    body = comment_with_marker(text, marker)
    if body == text:
        return comment_path
    path = state_directory() / f"{key}-comment-{assessment_key[:12]}.md"
    if path.is_symlink():
        fail("triage_template_is_symlink")
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(body)
    except OSError:
        fail("triage_template_unwritable")
    return path


JIRA_WRITE_VERBS = {"comment", "edit", "move", "create", "delete", "link", "assign", "transition"}


def _is_jira_write(arguments: list[str]) -> bool:
    return len(arguments) >= 2 and arguments[0] == "issue" and arguments[1] in JIRA_WRITE_VERBS


def run_jira(arguments: list[str]) -> subprocess.CompletedProcess:
    # A policy-level read-only gate for staging: no command may write to Jira,
    # whatever the Agent decides. Reads (`issue view`, `me`, `issue list`) pass.
    if _is_jira_write(arguments) and (load_policy().get("jira") or {}).get("read_only") is True:
        fail("jira_read_only", command=" ".join(arguments[:2]))
    try:
        return subprocess.run([JIRA_EXECUTABLE, *arguments], capture_output=True, text=True,
                              timeout=JIRA_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL, env=jira_environment())
    except (OSError, subprocess.SubprocessError):
        fail("jira_unreachable")


def jira_failure_class(stderr: str) -> str:
    text = (stderr or "").lower()
    if re.search(r"\b(401|403)\b", text) or "unauthorized" in text or "forbidden" in text:
        return "auth"
    if re.search(r"\b429\b", text):
        return "rate_limited"
    if re.search(r"\b5[0-9]{2}\b", text):
        return "server_error"
    if "timeout" in text or "deadline exceeded" in text:
        return "timeout"
    return "unclassified"


def jira_failure_verification(stderr: str, returncode: int) -> str:
    match = re.search(r"\b(401|403|429)\b", stderr or "")
    return f"http-{match[1]}" if match else f"jira-exit-{returncode}"


def effect_receipt(row: sqlite3.Row) -> dict:
    return {"effect_id": row["effect_id"], "operation": row["operation"],
            "external_id": row["external_id"], "verification": row["verification"]}


def triage_effect_intent(connection: sqlite3.Connection, key: str, workflow: sqlite3.Row, run_id: str,
                         effect_id: str, operation: str, expected: str | None,
                         fingerprint: str | None = None, action: str = "triage") -> str:
    """Record or reuse a comment effect's intent before the caller's write.

    Returns "intent" when the write is authorized. "verified" means the journal
    already holds a receipt and the caller must not write again. An "unknown"
    effect re-arms only because the caller has just read Jira and proved the
    effect did not happen.

    `action` is the claim's action: triage comments are written by `triage`,
    PR references by `autofix` or `followup`.
    """
    if operation == "triage_comment":
        guard_triage_comment(connection, key, workflow, fingerprint or "")
    elif operation == "pr_reference":
        guard_pr_reference(connection, key, workflow)
    row = connection.execute("SELECT * FROM effects WHERE issue_key=? AND effect_id=?", (key, effect_id)).fetchone()
    if row:
        if row["operation"] != operation:
            fail("effect_operation_mismatch", stored_operation=row["operation"])
        # A verified effect is the truth about the write: a changed `expected` describes
        # the next observation, not this one (OSAC-6373). An `unknown` effect has no
        # receipt, so it re-arms against a fresh read; the caller that passes a new
        # `expected` here has just re-read the target and owns that proof.
        if row["status"] == "verified":
            return "verified"
        if row["status"] not in {"unknown", "pending"} \
                and expected and row["expected"] and expected != row["expected"]:
            fail("effect_expected_mismatch", stored_expected=row["expected"])
        if row["status"] == "intent":
            return "intent"
        if row["status"] in {"unknown", "pending"}:
            effect_guard(connection, key, workflow, action, run_id, effect_id, operation,
                         expected or row["expected"])
            authorize_write(connection, key, run_id, budget_limits())
            connection.execute(
                "UPDATE effects SET status='intent',run_id=?,expected=COALESCE(?,expected),failure_class=NULL,"
                "external_id=NULL,verification=NULL,next_retry_at=NULL,updated_at=? WHERE issue_key=? AND effect_id=?",
                (run_id, expected, now(), key, effect_id))
            emit(connection, "effect.intent", key, run_id, effect_id, operation=operation, kind="reconciled")
            return "intent"
        refuse("effect_not_retryable", effect_id=effect_id, stored_status=row["status"])
    effect_guard(connection, key, workflow, action, run_id, effect_id, operation, expected)
    authorize_write(connection, key, run_id, budget_limits())
    connection.execute(
        "INSERT INTO effects(issue_key,effect_id,operation,status,expected,run_id,updated_at) VALUES(?,?,?,?,?,?,?)",
        (key, effect_id, operation, "intent", expected, run_id, now()))
    emit(connection, "effect.intent", key, run_id, effect_id, operation=operation, kind="new")
    return "intent"


def triage_effect_verified(connection: sqlite3.Connection, key: str, run_id: str, effect_id: str,
                           external_id: str, verification: str) -> sqlite3.Row:
    row = connection.execute("SELECT * FROM effects WHERE issue_key=? AND effect_id=?", (key, effect_id)).fetchone()
    if not row:
        fail("effect_intent_not_found")
    if "verified" not in FINISH_TRANSITIONS.get(row["status"], set()):
        fail("effect_transition_refused", from_status=row["status"], to_status="verified")
    connection.execute(
        "UPDATE effects SET status='verified',external_id=?,verification=?,next_retry_at=NULL,updated_at=? "
        "WHERE issue_key=? AND effect_id=?", (external_id, verification, now(), key, effect_id))
    emit(connection, "effect.outcome", key, run_id, effect_id, operation=row["operation"], status="verified",
         failure_class=row["failure_class"], retry_count=row["retry_count"], external_id=external_id)
    return connection.execute("SELECT * FROM effects WHERE issue_key=? AND effect_id=?", (key, effect_id)).fetchone()


def triage_effect_unknown(connection: sqlite3.Connection, key: str, run_id: str, effect_id: str,
                          verification: str | None = None) -> None:
    row = connection.execute("SELECT * FROM effects WHERE issue_key=? AND effect_id=?", (key, effect_id)).fetchone()
    if not row:
        fail("effect_intent_not_found")
    if "unknown" not in FINISH_TRANSITIONS.get(row["status"], set()):
        fail("effect_transition_refused", from_status=row["status"], to_status="unknown")
    connection.execute(
        "UPDATE effects SET status='unknown',verification=COALESCE(?,verification),updated_at=? "
        "WHERE issue_key=? AND effect_id=?", (verification, now(), key, effect_id))
    emit(connection, "effect.outcome", key, run_id, effect_id, operation=row["operation"], status="unknown",
         failure_class=row["failure_class"], retry_count=row["retry_count"], external_id=row["external_id"])


def triage_effect_held(connection: sqlite3.Connection, key: str, run_id: str, effect_id: str,
                       failure_class: str, verification: str) -> dict:
    policy = retry_policy()
    row = connection.execute("SELECT * FROM effects WHERE issue_key=? AND effect_id=?", (key, effect_id)).fetchone()
    if not row:
        fail("effect_intent_not_found")
    if "held" not in FINISH_TRANSITIONS.get(row["status"], set()):
        fail("effect_transition_refused", from_status=row["status"], to_status="held")
    if row["status"] == "unknown" and not verification:
        fail("reconcile_requires_read_back")
    remaining = policy["classes"][failure_class][0] - row["retry_count"]
    moment = utc_now()
    if remaining <= 0:
        status, next_retry_at = "failed", None
    else:
        wait = backoff_minutes(policy, failure_class, row["retry_count"]) * 60
        status, next_retry_at = "held", iso(moment + dt.timedelta(seconds=wait))
    connection.execute(
        "UPDATE effects SET status=?,failure_class=?,external_id=COALESCE(?,external_id),"
        "verification=COALESCE(?,verification),next_retry_at=?,updated_at=? WHERE issue_key=? AND effect_id=?",
        (status, failure_class, None, verification, next_retry_at, iso(moment), key, effect_id))
    emit(connection, "effect.outcome", key, run_id, effect_id, operation=row["operation"], status=status,
         failure_class=failure_class, retry_count=row["retry_count"], external_id=row["external_id"])
    return {"status": status, "next_retry_at": next_retry_at, "retries_remaining": remaining}


def adopt_comment_effect(connection: sqlite3.Connection, key: str, run_id: str, effect_id: str,
                         expected: str | None, comment_id: str,
                         operation: str = "triage_comment") -> sqlite3.Row:
    """Journal an existing marked comment as the verified effect without posting."""
    row = connection.execute("SELECT * FROM effects WHERE issue_key=? AND effect_id=?", (key, effect_id)).fetchone()
    if row:
        if row["operation"] != operation:
            fail("effect_operation_mismatch", stored_operation=row["operation"])
        if row["status"] == "verified":
            if row["external_id"] != comment_id:
                fail(f"{operation}_receipt_mismatch", effect_id=effect_id, stored_comment_id=row["external_id"])
            return row
        if row["status"] in {"intent", "pending", "unknown"}:
            return triage_effect_verified(connection, key, run_id, effect_id, comment_id, "comment-read-back")
        refuse("effect_not_retryable", effect_id=effect_id, stored_status=row["status"])
    connection.execute(
        "INSERT INTO effects(issue_key,effect_id,operation,status,external_id,verification,expected,run_id,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (key, effect_id, operation, "verified", comment_id, "comment-read-back", expected, run_id, now()))
    emit(connection, "effect.intent", key, run_id, effect_id, operation=operation, kind="adopted")
    emit(connection, "effect.outcome", key, run_id, effect_id, operation=operation, status="verified",
         failure_class=None, retry_count=0, external_id=comment_id)
    return connection.execute("SELECT * FROM effects WHERE issue_key=? AND effect_id=?", (key, effect_id)).fetchone()


def triage_label_effect_id(connection: sqlite3.Connection, key: str, base: str, verdict: str) -> str:
    """The effect ID for this label change: an unverified attempt, else the next free suffix.

    A verified receipt for an earlier change stays history, so reapplying a label
    that drifted away needs a new ID rather than rewriting the old one.
    """
    rows = connection.execute(
        "SELECT effect_id,status,expected FROM effects WHERE issue_key=? AND operation='triage_labels' "
        "AND (effect_id=? OR effect_id LIKE ?) ORDER BY effect_id", (key, base, base + "-r%")).fetchall()
    for row in rows:
        if row["status"] != "verified" and row["expected"] in (None, verdict):
            return row["effect_id"]
    if not rows:
        return base
    numbers = [int(row["effect_id"][len(base) + 2:]) for row in rows if row["effect_id"] != base]
    return f"{base}-r{(max(numbers) if numbers else 1) + 1}"


def triage_replay(connection: sqlite3.Connection, key: str, run_id: str, verdict: str) -> dict:
    """The summary for a run whose result is already recorded and whose claim is gone."""
    run = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if run["issue_key"] != key or run["action"] != "triage":
        fail("run_id_consumed", run_id=run_id)
    workflow = connection.execute("SELECT input_fingerprint FROM workflows WHERE issue_key=?", (key,)).fetchone()
    effects = connection.execute(
        "SELECT effect_id,operation,status,external_id,verification,expected FROM effects "
        "WHERE issue_key=? AND operation IN ('triage_comment','triage_labels') AND status='verified' "
        "ORDER BY updated_at DESC, rowid DESC", (key,)).fetchall()
    comment = next((row for row in effects if row["operation"] == "triage_comment"), None)
    label_effect = next((row for row in effects if row["operation"] == "triage_labels"), None)
    stored_verdict = next((row["expected"] for row in effects if row["expected"] in TRIAGE_VERDICTS), None)
    label = None
    if label_effect and isinstance(label_effect["external_id"], str) and ":" in label_effect["external_id"]:
        label = label_effect["external_id"].split(":", 1)[1]
    return {"ok": True, "status": "already_recorded", "issue_key": key, "verdict": stored_verdict or verdict,
            "comment_id": comment["external_id"] if comment else None, "label": label,
            "assessment_key": workflow["input_fingerprint"] if workflow else None,
            "wrote_comment": False, "wrote_label": False}


def publish_summary(key: str, verdict: str, comment_id: str | None, label: str, assessment_key: str,
                    wrote_comment: bool, wrote_label: bool, status: str) -> dict:
    return {"ok": True, "status": status, "issue_key": key, "verdict": verdict, "comment_id": comment_id,
            "label": label, "assessment_key": assessment_key, "wrote_comment": wrote_comment,
            "wrote_label": wrote_label}


def cmd_triage_publish(args) -> None:
    """Post one triage verdict, update only the owned triage labels, record and release.

    One deterministic process replaces the Agent's ~10-step write sequence: it reads
    the issue once, derives the assessment key itself, appends the marker line,
    posts idempotently by marker, changes owned labels with add/remove preserving
    every other label, journals each effect before its write, verifies by reading
    back, records a schema-valid result through `apply_result` and releases the
    claim. A re-run with the same RUN_ID reconciles from the journal.
    """
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    verdict = args.verdict
    policy = load_policy()
    labels = triage_labels(policy)
    label = labels[verdict]
    confidence = args.confidence
    if verdict == "AUTO_FIX":
        if type(confidence) is not int or not 60 <= confidence <= 100:
            fail("invalid_confidence")
    elif confidence is not None:
        fail("unexpected_confidence")
    source_sha = args.source_sha or None
    if source_sha is not None and not SHA_RE.fullmatch(source_sha):
        fail("invalid_source_sha")
    authorization_ref = checked_token(args.authorization_ref, "authorization_ref") if args.authorization_ref else None
    comment_path = safe_input_file(args.comment_file)
    try:
        comment_text = comment_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        fail("invalid_input_file")

    # A run that already recorded its result has nothing left to write; its claim
    # is either gone (replay) or still held after a crash before release.
    connection = connect(read_only=True)
    try:
        claim = connection.execute("SELECT run_id FROM claims WHERE issue_key=?", (key,)).fetchone()
        run = connection.execute("SELECT issue_key FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run and not claim:
            output(triage_replay(connection, key, run_id, verdict))
            return
    finally:
        connection.close()

    with write_transaction() as connection:
        acquire_claim(connection, key, run_id, "triage")
        workflow = ensure_workflow(connection, key)
        if "triaged" not in PHASE_TRANSITIONS.get(workflow["phase"], ()):
            refuse("phase_transition_refused", from_phase=workflow["phase"], to_phase="triaged")

    issue = read_jira_issue(key)
    assessment_key = fingerprint_sha(project_jira_issue(issue))
    marker = triage_marker(assessment_key)
    comments = issue_comment_list(issue)
    current_labels = issue_labels(issue)

    comment_id = marked_comment_id(comments, marker)
    comment_effect_id = f"triage-comment-{key}-{assessment_key[:12]}"
    wrote_comment = False
    comment_receipt = None
    # Unchanged input repairs pending synchronization without reposting: when the
    # stored fingerprint matches and a triage comment was already verified, the
    # comment is done even if its marker came from an earlier key or was removed by
    # a human. Skip it and go on to the labels instead of refusing the whole run.
    already_commented = None
    if comment_id is None:
        with write_transaction() as connection:
            workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
            if workflow is not None and workflow["input_fingerprint"] == assessment_key:
                already_commented = connection.execute(
                    "SELECT * FROM effects WHERE issue_key=? AND operation='triage_comment' AND status='verified' "
                    "ORDER BY updated_at DESC, effect_id DESC LIMIT 1", (key,)).fetchone()
    if comment_id is not None:
        with write_transaction() as connection:
            row = adopt_comment_effect(connection, key, run_id, comment_effect_id, verdict, comment_id)
            comment_receipt = effect_receipt(row)
    elif already_commented is not None:
        comment_id = already_commented["external_id"]
    else:
        template = triage_template(comment_path, comment_text, marker, key, assessment_key)
        with write_transaction() as connection:
            workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
            status = triage_effect_intent(connection, key, workflow, run_id, comment_effect_id,
                                          "triage_comment", verdict, assessment_key)
            if status == "verified":
                row = connection.execute("SELECT external_id FROM effects WHERE issue_key=? AND effect_id=?",
                                         (key, comment_effect_id)).fetchone()
                refuse("triage_comment_receipt_missing", issue_key=key, effect_id=comment_effect_id,
                       external_id=row["external_id"] if row else None)
        proc = run_jira(["issue", "comment", "add", key, "--template", str(template), "--no-input"])
        found = safe_marked_comment_id(safe_comment_list(read_issue_safely(key)), marker)
        with write_transaction() as connection:
            if found:
                comment_receipt = effect_receipt(
                    triage_effect_verified(connection, key, run_id, comment_effect_id, found, "comment-read-back"))
            else:
                triage_effect_unknown(connection, key, run_id, comment_effect_id)
        if not found:
            refuse("unknown", operation="triage_comment", reason="comment_not_found_after_post", issue_key=key,
                   verdict=verdict, comment_id=None, label=label, assessment_key=assessment_key,
                   wrote_comment=False, wrote_label=False, effect_id=comment_effect_id,
                   exit_code=proc.returncode)
        comment_id = found
        wrote_comment = True

    owned = set(labels.values())
    others = sorted(owned - {label})
    to_add = label not in current_labels
    to_remove = [item for item in others if item in current_labels]
    wrote_label = False
    label_receipt = None
    base = f"triage-labels-{key}-{assessment_key[:12]}"
    if to_add or to_remove:
        with write_transaction() as connection:
            workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
            label_effect_id = triage_label_effect_id(connection, key, base, verdict)
            status = triage_effect_intent(connection, key, workflow, run_id, label_effect_id,
                                          "triage_labels", verdict)
            if status == "verified":
                row = connection.execute("SELECT external_id FROM effects WHERE issue_key=? AND effect_id=?",
                                         (key, label_effect_id)).fetchone()
                refuse("triage_labels_receipt_mismatch", issue_key=key, effect_id=label_effect_id,
                       external_id=row["external_id"] if row else None)
        command = ["issue", "edit", key]
        if to_add:
            command += ["--label", label]
        for item in to_remove:
            command += ["--label", f"-{item}"]
        command.append("--no-input")
        proc = run_jira(command)
        after_labels = safe_labels(read_issue_safely(key))
        # Only the owned labels are ours to verify. Other people and bots label the
        # same issue concurrently, so a change to a label we never touch is not a
        # failed write.
        applied = after_labels is not None and label in after_labels \
            and all(item not in after_labels for item in to_remove)
        if applied:
            with write_transaction() as connection:
                label_receipt = effect_receipt(triage_effect_verified(
                    connection, key, run_id, label_effect_id, f"{key}:{label}", "labels-read-back"))
            wrote_label = True
        elif proc.returncode != 0:
            failure_class = jira_failure_class(proc.stderr)
            with write_transaction() as connection:
                outcome = triage_effect_held(connection, key, run_id, label_effect_id, failure_class,
                                             jira_failure_verification(proc.stderr, proc.returncode))
            refuse("held", operation="triage_labels", issue_key=key, verdict=verdict, comment_id=comment_id,
                   label=label, assessment_key=assessment_key, wrote_comment=wrote_comment, wrote_label=False,
                   effect_id=label_effect_id, failure_class=failure_class, effect_status=outcome["status"])
        else:
            with write_transaction() as connection:
                triage_effect_unknown(connection, key, run_id, label_effect_id,
                                      verification="labels-not-applied" if after_labels is not None
                                      else "labels-read-back-unavailable")
            refuse("unknown", operation="triage_labels", reason="labels_not_applied", issue_key=key,
                   verdict=verdict, comment_id=comment_id, label=label, assessment_key=assessment_key,
                   wrote_comment=wrote_comment, wrote_label=False, effect_id=label_effect_id)
    else:
        connection = connect(read_only=True)
        try:
            row = connection.execute(
                "SELECT effect_id,operation,status,external_id,verification,expected FROM effects "
                "WHERE issue_key=? AND operation='triage_labels' AND status='verified' AND external_id=? "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1", (key, f"{key}:{label}")).fetchone()
            pending = None if row else connection.execute(
                "SELECT effect_id,status FROM effects WHERE issue_key=? AND operation='triage_labels' "
                "AND (effect_id=? OR effect_id LIKE ?) AND status IN ('intent','pending','unknown') "
                "AND (expected IS NULL OR expected=?) ORDER BY effect_id LIMIT 1",
                (key, base, base + "-r%", verdict)).fetchone()
        finally:
            connection.close()
        if row:
            label_receipt = effect_receipt(row)
        elif pending:
            # The write may have landed before a lost response; the read-back now agrees, so
            # finish the same effect instead of leaving it unreconciled or writing again.
            with write_transaction() as connection:
                label_receipt = effect_receipt(triage_effect_verified(
                    connection, key, run_id, pending["effect_id"], f"{key}:{label}", "labels-read-back"))

    actions_completed = [item for item in (comment_receipt, label_receipt) if item]
    outcome = "triaged" if (wrote_comment or wrote_label) else "already_triaged"
    connection = connect(read_only=True)
    try:
        current = connection.execute("SELECT hold_reason FROM workflows WHERE issue_key=?", (key,)).fetchone()
    finally:
        connection.close()
    result = {
        "schema_version": 1, "bundle_version": BUNDLE_VERSION, "run_id": run_id, "action": "triage",
        "issue_key": key, "outcome": outcome, "phase": "triaged", "recommendation": verdict,
        "confidence_pct": confidence, "input_fingerprint": assessment_key, "source_sha": source_sha,
        "authorization_ref": authorization_ref, "pr": None, "observed_head": None, "workspace_path": None,
        "actions_completed": actions_completed, "pending_sync": [], "waiting_reason": None, "next_action": None,
        "next_action_at": None, "human_hold": bool(current and current["hold_reason"]), "evidence": [],
        "notification": None,
    }
    validate_result(result, policy)
    raw = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    with write_transaction() as connection:
        apply_result(connection, result, policy, digest, None)
    with write_transaction() as connection:
        release_claim(connection, key, run_id)
    output(publish_summary(key, verdict, comment_id, label, assessment_key,
                           wrote_comment, wrote_label, outcome))


def pr_reference_marker(repository: str, number: int) -> str:
    return f"[oce-lean-poc:pr:{repository}#{number}]"


def checked_pr_repository(value: str) -> str:
    if not isinstance(value, str) or not PR_REPOSITORY_RE.fullmatch(value):
        fail("invalid_pr_repository")
    return value


def checked_pr_number(value: int) -> int:
    if type(value) is not int or value < 1:
        fail("invalid_pr_number")
    return value


def checked_pr_reference_url(value: str, repository: str, number: int) -> str:
    """The reference URL must be github.com, https and exactly this repository's pull request."""
    if not isinstance(value, str) or len(value) > 500:
        fail("invalid_pr_url")
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme != "https" or parsed.netloc != "github.com" or parsed.query or parsed.fragment \
            or parsed.path.rstrip("/") != f"/{repository}/pull/{number}":
        fail("invalid_pr_url")
    return value


def pr_reference_action(phase: str) -> str:
    """The claim action to acquire: an open draft belongs to follow-up, anything earlier to autofix."""
    return "followup" if phase in {"draft_open", "merged", "closed", "handed_off"} else "autofix"


def pr_reference_template(key: str, number: int, marker: str, url: str) -> Path:
    """A workspace-relative file in `.oce-lean-poc/tmp/` holding the one marked comment body."""
    directory = private_subdirectory("tmp")
    path = directory / f"{key}-pr-reference-{number}.md"
    if path.is_symlink():
        fail("pr_reference_template_is_symlink")
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(f"{marker} {url}\n")
    except OSError:
        fail("pr_reference_template_unwritable")
    return safe_input_file(str(path.relative_to(workspace_root())))


def pr_reference_summary(key: str, repository: str, number: int, url: str, comment_id: str | None,
                         wrote_comment: bool, marker: str, status: str, receipt: dict | None = None,
                         pending_sync: list | None = None) -> dict:
    return {"ok": True, "status": status, "issue_key": key,
            "pr": {"repository": repository, "number": number, "url": url},
            "comment_id": comment_id, "wrote_comment": wrote_comment, "marker": marker,
            "receipt": receipt, "pending_sync": list(pending_sync or [])}


def pr_reference_replay(connection: sqlite3.Connection, key: str, run_id: str, repository: str, number: int,
                        url: str, marker: str) -> dict:
    """The summary for a run whose result is already recorded and whose claim is gone."""
    run = connection.execute("SELECT issue_key,action FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if not run or run["issue_key"] != key or run["action"] not in {"autofix", "followup"}:
        fail("run_id_consumed", run_id=run_id)
    effect = connection.execute(
        "SELECT external_id FROM effects WHERE issue_key=? AND operation='pr_reference' AND status='verified' "
        "AND effect_id=? ORDER BY updated_at DESC LIMIT 1", (key, f"pr-ref-{key}-{number}")).fetchone()
    if effect is None:
        effect = connection.execute(
            "SELECT external_id FROM effects WHERE issue_key=? AND operation='pr_reference' AND status='verified' "
            "ORDER BY updated_at DESC, effect_id DESC LIMIT 1", (key,)).fetchone()
    return pr_reference_summary(key, repository, number, url, effect["external_id"] if effect else None,
                                False, marker, "already_recorded")


def cmd_pr_reference(args) -> None:
    """Post or adopt the one marked Jira PR-reference comment, record the result and release.

    The helper owns the whole write: it requires the run's claim and the PR
    already registered for the issue, adopts any comment that already carries
    the `[oce-lean-poc:pr:<repo>#<n>]` marker instead of posting, journals the
    effect before a write, verifies it by reading Jira back and never posts a
    second comment. An existing verified receipt whose comment disappeared is
    refused, not re-posted.
    """
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    repository = checked_pr_repository(args.pr_repository)
    number = checked_pr_number(args.pr_number)
    url = checked_pr_reference_url(args.url, repository, number)
    marker = pr_reference_marker(repository, number)
    effect_id = f"pr-ref-{key}-{number}"
    defer = bool(getattr(args, "defer_result", False))
    policy = load_policy()

    # A run that already recorded its result has nothing left to write; its claim
    # is either gone (replay) or still held after a crash before release. The
    # recorded result satisfies release, so a stale claim is cleaned up here.
    summary = None
    stale_claim = False
    connection = connect(read_only=True)
    try:
        claim = connection.execute("SELECT run_id FROM claims WHERE issue_key=?", (key,)).fetchone()
        run = connection.execute("SELECT issue_key FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run and (not claim or claim["run_id"] == run_id):
            summary = pr_reference_replay(connection, key, run_id, repository, number, url, marker)
            stale_claim = claim is not None
    finally:
        connection.close()
    if summary is not None:
        if stale_claim:
            with write_transaction() as connection:
                release_claim(connection, key, run_id)
        output(summary)
        return

    with write_transaction() as connection:
        workflow = ensure_workflow(connection, key)
        # The PR binding is checked before the claim so a refusal leaves no held
        # claim behind. The posted URL must be exactly the registered one.
        registered = json.loads(workflow["pr_json"]) if workflow["pr_json"] else None
        if not registered or registered.get("repository") != repository \
                or registered.get("number") != number or registered.get("url") != url:
            fail("pr_not_registered", issue_key=key, pr_repository=repository, pr_number=number)
        owned = connection.execute("SELECT run_id,action FROM claims WHERE issue_key=?", (key,)).fetchone()
        if owned and owned["run_id"] == run_id:
            action = owned["action"]
        else:
            action = pr_reference_action(workflow["phase"])
            acquire_claim(connection, key, run_id, action)
            owned = connection.execute("SELECT action FROM claims WHERE issue_key=? AND run_id=?",
                                       (key, run_id)).fetchone()
            action = owned["action"] if owned else action
        if action not in {"autofix", "followup"}:
            fail("claim_not_owned", 4)

    issue = read_jira_issue(key)
    comments = issue_comment_list(issue)
    comment_id = marked_comment_id(comments, marker)
    wrote_comment = False
    receipt = None
    if comment_id is not None:
        with write_transaction() as connection:
            row = adopt_comment_effect(connection, key, run_id, effect_id, None, comment_id,
                                       operation="pr_reference")
            receipt = effect_receipt(row)
    else:
        template = pr_reference_template(key, number, marker, url)
        with write_transaction() as connection:
            workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
            status = triage_effect_intent(connection, key, workflow, run_id, effect_id, "pr_reference",
                                          None, action=action)
            if status == "verified":
                refuse("pr_reference_already_posted", issue_key=key, effect_id=effect_id)
        proc = run_jira(["issue", "comment", "add", key, "--template", str(template), "--no-input"])
        found = safe_marked_comment_id(safe_comment_list(read_issue_safely(key)), marker)
        with write_transaction() as connection:
            if found:
                receipt = effect_receipt(triage_effect_verified(connection, key, run_id, effect_id,
                                                                found, "comment-read-back"))
            else:
                triage_effect_unknown(connection, key, run_id, effect_id)
        if not found:
            if defer:
                # The run still records pr_open; the lost comment is pending sync.
                output(pr_reference_summary(
                    key, repository, number, url, None, False, marker, "unknown", None,
                    [{"effect_id": effect_id, "target": "jira_pr_reference", "status": "unknown",
                      "reason": "comment_not_found_after_post"}]))
                return
            refuse("unknown", operation="pr_reference", reason="comment_not_found_after_post", issue_key=key,
                   pr={"repository": repository, "number": number, "url": url}, comment_id=None,
                   wrote_comment=False, marker=marker, effect_id=effect_id, exit_code=proc.returncode)
        comment_id = found
        wrote_comment = True

    connection = connect(read_only=True)
    try:
        workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
    finally:
        connection.close()
    phase = workflow["phase"]
    # A terminal phase's result must name the PR in that state; the identity is the
    # registered one, so this only restates trusted state.
    result_pr = json.loads(workflow["pr_json"]) if phase in CLOSED_PR_STATES and workflow["pr_json"] else None
    result = {
        "schema_version": 1, "bundle_version": BUNDLE_VERSION, "run_id": run_id, "action": action,
        "issue_key": key, "outcome": "progressed" if wrote_comment else "observed", "phase": phase,
        "recommendation": None, "confidence_pct": None, "input_fingerprint": None, "source_sha": None,
        "authorization_ref": None, "pr": result_pr, "observed_head": None, "workspace_path": None,
        "actions_completed": [receipt] if receipt else [], "pending_sync": [],
        # A reference write is not a schedule decision: carry the workflow's plan
        # through, or applying this result would wipe a held-effect backoff or the
        # follow-up quiet interval `followup_candidates` relies on.
        "waiting_reason": workflow["waiting_reason"], "next_action": workflow["next_action"],
        "next_action_at": workflow["next_action_at"], "human_hold": bool(workflow["hold_reason"]),
        "evidence": [], "notification": None,
    }
    if defer:
        # The autofix run records one result after all of its Jira writes. Hand back
        # the verified receipt for that result instead of consuming the run here.
        output(pr_reference_summary(key, repository, number, url, comment_id, wrote_comment, marker,
                                    "posted" if wrote_comment else "already_posted", receipt))
        return
    validate_result(result, policy)
    raw = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    with write_transaction() as connection:
        apply_result(connection, result, policy, digest, None)
    with write_transaction() as connection:
        release_claim(connection, key, run_id)
    output(pr_reference_summary(key, repository, number, url, comment_id, wrote_comment, marker,
                                "posted" if wrote_comment else "already_posted", receipt))


def cmd_register_pr(args) -> None:
    """Register the verified PR binding without recording the run's result.

    An autofix run must save the exact PR identity before it synchronizes Jira, but
    `record` is the run's final write. This command binds the verified PR under the
    run's own claim so `pr-reference` and `lifecycle` can run in the same run; the
    run then records one result that carries their receipts. GitHub is read here, so
    only a PR that really matches the registered repositories and branch is stored.
    """
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    repository = checked_pr_repository(args.pr_repository)
    number = checked_pr_number(args.pr_number)
    url = checked_pr_reference_url(args.url, repository, number)
    head_repository = checked_pr_repository(args.head_repository)
    head_branch = checked_token(args.head_branch, "head_branch")
    policy = load_policy()
    pr = {"repository": repository, "number": number, "url": url,
          "head_repository": head_repository, "head_branch": head_branch,
          "base_branch": args.base_branch or policy["github"]["base_branch"],
          "is_draft": False, "state": "open"}
    problem = pr_problem(pr, policy)
    if problem:
        fail(problem)
    # GitHub's binding is checked before the claim so a refusal leaves no held claim.
    try:
        binding = read_pr_binding(pr)
    except EvidenceRefusal as refusal:
        refuse(refusal.status, **refusal.detail)
    if binding["state"] != "open":
        refuse("pr_not_open", pr_state=binding["state"])
    pr["is_draft"] = binding["is_draft"]
    pr_json = json.dumps(pr, separators=(",", ":"))
    with write_transaction() as connection:
        claim = require_claim(connection, key, run_id)
        if claim["action"] not in {"autofix", "followup"}:
            fail("claim_not_owned", 4)
        workflow = ensure_workflow(connection, key)
        if workflow["phase"] in TERMINAL_PHASES:
            refuse("terminal_phase", phase=workflow["phase"])
        if workflow["hold_reason"]:
            refuse("on_hold", **hold_detail(workflow))
        if workflow["pr_json"]:
            stored = json.loads(workflow["pr_json"])
            if pr_identity(stored) == pr_identity(pr):
                output({"ok": True, "status": "already_registered", "issue_key": key, "pr": stored,
                        "observed_head": binding["head_sha"]})
                return
            fail("pr_identity_conflict", registered_pr=stored.get("url"))
        connection.execute("UPDATE workflows SET pr_json=?,updated_at=? WHERE issue_key=?", (pr_json, now(), key))
        emit(connection, "pr.registered", key, run_id, url, repository=repository, number=number)
    output({"ok": True, "status": "registered", "issue_key": key, "pr": pr,
            "observed_head": binding["head_sha"]})


def issue_status(issue: dict | None) -> str | None:
    """The issue's current status display name, or None when the read is unusable."""
    fields = issue.get("fields") if isinstance(issue, dict) else None
    status = fields.get("status") if isinstance(fields, dict) else None
    name = status.get("name") if isinstance(status, dict) else None
    return name if isinstance(name, str) and name else None


def lifecycle_effect_id(connection: sqlite3.Connection, key: str, base: str, state: str) -> str:
    """The label effect ID: an unverified attempt for this set, else the next free suffix.

    The first attempt uses the deterministic `lifecycle-<key>-<set>` name. A
    verified receipt stays history, so repairing a label that drifted away needs
    a new ID instead of rewriting the old receipt.
    """
    rows = connection.execute(
        "SELECT effect_id,status,expected FROM effects WHERE issue_key=? AND operation='lifecycle_labels' "
        "AND (effect_id=? OR effect_id LIKE ?) ORDER BY effect_id", (key, base, base + "-r%")).fetchall()
    for row in rows:
        if row["status"] != "verified" and row["expected"] in (None, state):
            return row["effect_id"]
    if not rows:
        return base
    numbers = [int(row["effect_id"][len(base) + 2:]) for row in rows if row["effect_id"] != base]
    return f"{base}-r{(max(numbers) if numbers else 1) + 1}"


def lifecycle_summary(key: str, state: str, label: str | None, previous_labels: list,
                      status_moved: bool, wrote: bool, outcome: str, status: str,
                      evidence: list | None = None, receipts: list | None = None,
                      pending_sync: list | None = None) -> dict:
    return {"ok": True, "status": status, "issue_key": key, "set": state, "label": label,
            "previous_labels": previous_labels, "status_moved": status_moved, "wrote": wrote,
            "outcome": outcome, "evidence": list(evidence or []),
            "receipts": list(receipts or []), "pending_sync": list(pending_sync or [])}


def lifecycle_replay(connection: sqlite3.Connection, key: str, run_id: str, state: str,
                     label: str | None) -> dict | None:
    """The no-change summary for a recorded run whose claim is gone (or needs cleaning)."""
    run = connection.execute("SELECT issue_key,action,outcome FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if not run or run["issue_key"] != key:
        return None
    if run["action"] not in {"autofix", "followup"}:
        fail("run_id_consumed", run_id=run_id)
    if run["outcome"] != state:
        # A no-change run is only replayable for the set it actually recorded,
        # and only while that set's label is still applied. Anything else means
        # this RUN_ID is being reused for different work.
        applied = safe_labels(read_issue_safely(key)) if run["outcome"] == "no_change" else None
        if run["outcome"] != "no_change" or applied is None or label not in applied:
            fail("run_id_consumed", run_id=run_id)
    return lifecycle_summary(key, state, label, [], False, False, run["outcome"], "no_change")


def lifecycle_observation(registered: dict, expected_head: str | None,
                          state: str) -> tuple[str, str]:
    """GitHub's view of the registered PR, refusing a stale or contradictory read.

    The state check is unconditional: a merged label may never be applied to a
    PR GitHub does not report merged, and a closure label may never be applied
    to a merged PR. Skipping it on a refused phase transition would let Jira
    claim a merge that never happened. Marker sets (`ci_failing`, `max_retries`)
    and clears have no phase projection, but the marker may only attach to an
    open PR.
    """
    try:
        observed_state, head = read_pull_request(registered)
    except EvidenceRefusal as refusal:
        refuse(refusal.status, **refusal.detail)
    if not isinstance(head, str) or not SHA_RE.fullmatch(head):
        refuse("ci_unverified", reason="github_invalid_response")
    if expected_head is not None and head != expected_head:
        refuse("stale_head", head_sha=head)
    effective = CLEAR_SETS.get(state, state)
    clearing = state in CLEAR_SETS
    if not clearing and effective in {"pr_open", "ci_failing", "max_retries"} and observed_state != "open":
        refuse("pr_not_open", pr_state=observed_state)
    if effective in {"merged"} and observed_state != "merged":
        refuse("pr_state_mismatch", expected="merged", pr_state=observed_state)
    if effective in {"closed"} and observed_state != "closed":
        refuse("pr_state_mismatch", expected="closed", pr_state=observed_state)
    return observed_state, head


def cmd_lifecycle(args) -> None:
    """Set one workflow-owned lifecycle label and the mapped status for its phase.

    Labels are the workflow's bookkeeping even when a human changes the status:
    a status move is gated by `jira.status_transition_map`. `--set` adds one
    owned label and removes the labels named for it in `LIFECYCLE_REMOVALS`;
    `--clear ci_failing|max_retries` removes just that marker and adds nothing.
    At most one of blocked / pr_open / ci_failing is present: setting `ci_failing`
    replaces `pr_open` (a red PR is no longer also "in review"); going green sets
    `pr_open`, which removes `ci_failing`. `max_retries` is the only additive marker:
    it means the repair budget for the PR is exhausted (removed only by merged or
    closed, or by `--clear`). One process reads the issue once, journals each write before it
    happens, verifies by reading Jira back, records a schema-valid result and
    releases the claim. A repeated RUN_ID writes nothing.

    A run that already holds the claim (any action in `autofix`/`followup`) reuses
    it instead of acquiring a `followup` one, so an autofix run can project
    `pr_open` in the same run that opened the PR. With `--defer-result` the helper
    performs and verifies the writes but leaves the run's claim and result to the
    caller, which records one result carrying these receipts and any pending sync.
    """
    key = checked_issue(args.issue)
    run_id = checked_token(args.run_id, "run_id")
    clearing = bool(getattr(args, "clear", "") or "")
    requested_set = args.set or ""
    if clearing == bool(requested_set):
        fail("set_or_clear_exactly_one",
             hint="pass --set <name> to add an owned label, or --clear <name> to remove a marker; exactly one")
    state = f"clear_{args.clear}" if clearing else requested_set
    effective = CLEAR_SETS.get(state, state)
    expected_head = args.expected_head or None
    defer = bool(getattr(args, "defer_result", False))
    if expected_head is not None and not SHA_RE.fullmatch(expected_head):
        fail("invalid_expected_head")
    policy = load_policy()
    jira = jira_policy(policy)
    labels = jira["lifecycle_labels"]
    # `--set blocked --note-file F` explains on the Jira issue why the bot is not working it.
    # A decline must never be silent; the note is one marked comment, deduplicated by content.
    note = None
    if getattr(args, "note_file", ""):
        if state != "blocked":
            fail("note_requires_blocked")
        note = safe_input_file(args.note_file).read_text(encoding="utf-8").strip()
        if not note:
            fail("empty_note")

    # The registered PR is checked before the claim so a refusal is stateless.
    connection = connect(read_only=True)
    try:
        workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
        registered = json.loads(workflow["pr_json"]) if workflow and workflow["pr_json"] else None
        claim = connection.execute("SELECT run_id FROM claims WHERE issue_key=?", (key,)).fetchone()
        if effective != "blocked" and not clearing and registered is None:
            fail("pr_not_registered", issue_key=key, set=state)
        summary = lifecycle_replay(connection, key, run_id, effective, labels[effective]) \
            if not claim or claim["run_id"] == run_id else None
    finally:
        connection.close()
    if summary is not None:
        if claim is not None:
            with write_transaction() as connection:
                release_claim(connection, key, run_id)
        output(summary)
        return

    current_phase = workflow["phase"] if workflow else "discovered"
    target_phase = LIFECYCLE_TARGET_PHASE.get(state)
    phase_refused = target_phase is not None and target_phase not in PHASE_TRANSITIONS.get(current_phase, ())
    observed_state, observed_head = None, None
    if registered is not None and effective != "blocked" and not clearing:
        observed_state, observed_head = lifecycle_observation(registered, expected_head, state)

    with write_transaction() as connection:
        # Reuse the claim this very run already holds. An autofix run must be able to
        # project pr_open before it records, and acquiring `followup` under its own
        # `autofix` claim is refused `held` by `acquire_claim`.
        owned = connection.execute("SELECT run_id,action FROM claims WHERE issue_key=?", (key,)).fetchone()
        if owned and owned["run_id"] == run_id:
            if owned["action"] not in {"autofix", "followup"}:
                fail("claim_not_owned", 4)
            action = owned["action"]
        else:
            acquire_claim(connection, key, run_id, "followup")
            action = "followup"
    # A decline note is evidence for the autofix run's own result: `record` refuses a
    # no_change/skipped autofix result without a same-run `blocked-note-` effect. So an
    # autofix run keeps its claim here and records the result itself afterwards. A
    # note-less `--set blocked` must not release the run either: refuse it unless this
    # run already journaled the note (the note post and the label may be two steps).
    if action == "autofix" and state == "blocked":
        if note is None:
            connection = connect(read_only=True)
            try:
                proof = connection.execute(
                    "SELECT 1 FROM effects WHERE issue_key=? AND run_id=? AND operation='milestone_comment' "
                    "AND effect_id LIKE 'blocked-note-%'", (key, run_id)).fetchone()
            finally:
                connection.close()
            if proof is None:
                fail("autofix_decline_note_required", issue_key=key,
                     hint="run lifecycle ISSUE <same RUN_ID> --set blocked --note-file <file> "
                          "under this run's claim")
        defer = True

    issue = read_jira_issue(key)
    note_receipt = None
    if note is not None:
        digest12 = hashlib.sha256(note.encode("utf-8")).hexdigest()[:12]
        note_marker = f"<!-- oce-lean-poc:blocked:{digest12} -->"
        note_effect = f"blocked-note-{key}-{digest12}"
        existing = marked_comment_id(issue_comment_list(issue), note_marker)
        if existing is not None:
            with write_transaction() as connection:
                note_receipt = effect_receipt(adopt_comment_effect(
                    connection, key, run_id, note_effect, None, existing, operation="milestone_comment"))
        else:
            path = private_subdirectory("tmp") / f"{key}-blocked-note-{digest12}.md"
            if path.is_symlink():
                fail("note_template_is_symlink")
            try:
                descriptor = os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(comment_with_marker(note, note_marker))
            except OSError:
                fail("note_template_unwritable")
            template = safe_input_file(str(path.relative_to(workspace_root())))
            with write_transaction() as connection:
                current = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
                # `milestone_comment` is not an autofix operation, but the decline note is:
                # journal it under the followup allowlist while the run keeps its autofix claim.
                note_action = "followup" if action == "autofix" else action
                intent = triage_effect_intent(connection, key, current, run_id, note_effect,
                                              "milestone_comment", None, action=note_action)
            if intent != "verified":
                proc = run_jira(["issue", "comment", "add", key, "--template", str(template), "--no-input"])
                found = safe_marked_comment_id(safe_comment_list(read_issue_safely(key)), note_marker)
                with write_transaction() as connection:
                    if found:
                        note_receipt = effect_receipt(triage_effect_verified(
                            connection, key, run_id, note_effect, found, "comment-read-back"))
                    else:
                        triage_effect_unknown(connection, key, run_id, note_effect)
                if not found:
                    if defer:
                        # Consistent with the other deferred failures: the run records
                        # and carries the lost note as pending_sync. The decline guard
                        # accepts a journaled-but-unverified note, so record still works.
                        output(lifecycle_summary(
                            key, state, labels[state], issue_labels(issue), False, False, state,
                            "unknown", ["blocked_note_unknown"], [],
                            [{"effect_id": note_effect, "target": "jira_comment", "status": "unknown",
                              "reason": "comment_not_found_after_post"}]))
                        return
                    refuse("unknown", operation="milestone_comment", reason="comment_not_found_after_post",
                           issue_key=key, effect_id=note_effect, exit_code=proc.returncode)
    current_labels = issue_labels(issue)
    # `blocked` is absorbing: a red check on a blocked PR must not add `ci_failing`
    # (which would coexist with `blocked`) nor remove the blocker. Record the
    # suppression and write nothing; the blocker is cleared by a human decision.
    if not clearing and effective == "ci_failing" and labels["blocked"] in current_labels:
        output(lifecycle_summary(key, effective, labels["ci_failing"], current_labels,
                                 False, False, "blocked", "no_change",
                                 evidence=["blocked_supersedes_ci"]))
        return
    target = labels[effective]
    if clearing:
        to_add = None
        to_remove = [target] if target in current_labels else []
    else:
        to_add = target if target not in current_labels else None
        removal = sorted(LIFECYCLE_REMOVALS.get(effective, ()))
        to_remove = [labels[name] for name in removal if labels[name] in current_labels]
    base = f"lifecycle-{key}-{state}"
    wrote_label = False
    label_receipt = None
    if to_add or to_remove:
        with write_transaction() as connection:
            workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
            effect_id = lifecycle_effect_id(connection, key, base, state)
            status = triage_effect_intent(connection, key, workflow, run_id, effect_id, "lifecycle_labels",
                                          state, action=action)
            if status == "verified":
                refuse("lifecycle_labels_receipt_mismatch", issue_key=key, set=state, effect_id=effect_id)
        command = ["issue", "edit", key]
        if to_add:
            command += ["--label", target]
        for item in to_remove:
            command += ["--label", f"-{item}"]
        command.append("--no-input")
        proc = run_jira(command)
        after_labels = safe_labels(read_issue_safely(key))
        # Only the owned labels are ours to verify; other people and bots
        # label the same issue concurrently.
        if clearing:
            applied = after_labels is not None and target not in after_labels \
                and all(item not in after_labels for item in to_remove)
        else:
            applied = after_labels is not None and target in after_labels \
                and all(item not in after_labels for item in to_remove)
        if applied:
            with write_transaction() as connection:
                label_receipt = effect_receipt(triage_effect_verified(
                    connection, key, run_id, effect_id, f"{key}:{target}", "labels-read-back"))
            wrote_label = True
        elif proc.returncode != 0:
            failure_class = jira_failure_class(proc.stderr)
            with write_transaction() as connection:
                outcome = triage_effect_held(connection, key, run_id, effect_id, failure_class,
                                             jira_failure_verification(proc.stderr, proc.returncode))
            if defer:
                # A real Jira failure must not abort the run before it records: the
                # caller carries this effect as pending_sync in its one result.
                output(lifecycle_summary(
                    key, effective, target, current_labels, False, False, state, outcome["status"],
                    ["lifecycle_labels_held"], [note_receipt] if note_receipt else [],
                    [{"effect_id": effect_id, "target": "jira_labels", "status": outcome["status"],
                      "reason": failure_class}]))
                return
            refuse("held", operation="lifecycle_labels", issue_key=key, set=state, label=target,
                   previous_labels=current_labels, wrote=False, status_moved=False, effect_id=effect_id,
                   failure_class=failure_class, effect_status=outcome["status"])
        else:
            verification = "labels-not-applied" if after_labels is not None else "labels-read-back-unavailable"
            with write_transaction() as connection:
                triage_effect_unknown(connection, key, run_id, effect_id, verification=verification)
            if defer:
                output(lifecycle_summary(
                    key, effective, target, current_labels, False, False, state, "unknown",
                    ["lifecycle_labels_not_applied"], [note_receipt] if note_receipt else [],
                    [{"effect_id": effect_id, "target": "jira_labels", "status": "unknown",
                      "reason": verification}]))
                return
            refuse("unknown", operation="lifecycle_labels", reason="labels_not_applied", issue_key=key,
                   set=state, label=target, previous_labels=current_labels, wrote=False,
                   status_moved=False, effect_id=effect_id)
    else:
        # Labels already agree. If an earlier attempt left an intent in the
        # journal, the read-back proves it landed; finish it instead of orphaning it.
        connection = connect(read_only=True)
        try:
            pending = connection.execute(
                "SELECT effect_id FROM effects WHERE issue_key=? AND operation='lifecycle_labels' "
                "AND (effect_id=? OR effect_id LIKE ?) AND status IN ('intent','pending','unknown') "
                "AND (expected IS NULL OR expected=?) ORDER BY effect_id LIMIT 1",
                (key, base, base + "-r%", state)).fetchone()
        finally:
            connection.close()
        if pending:
            with write_transaction() as connection:
                label_receipt = effect_receipt(triage_effect_verified(
                    connection, key, run_id, pending["effect_id"], f"{key}:{target}", "labels-read-back"))

    status_moved = False
    status_receipt = None
    pending_sync: list = []
    evidence: list = []
    # `pr_open` projects `draft_open` (New/ASSIGNED -> POST); `merged` projects its own
    # map (POST -> ON_QA). The PR state each requires was already verified above.
    transition = {"pr_open": ("draft_open", "open"), "merged": ("merged", "merged")}.get(effective)
    if transition is not None:
        map_name, required_pr_state = transition
        rule = jira["status_transition_map"].get(map_name)
        # Re-read immediately before the move. The status read earlier may be two
        # round trips old, and `jira issue move` resolves the target by name with
        # no source check: moving from a status the human has since changed would
        # journal a transition that never happened.
        latest_status = issue_status(read_issue_safely(key))
        if latest_status is None:
            evidence.append("status_read_unavailable")
        elif rule and latest_status in rule["from"] and observed_state == required_pr_state:
            target_status = rule["to"]
            status_effect = f"lifecycle-status-{key}-{target_status}"
            expected = f"{latest_status}-to-{target_status}"
            with write_transaction() as connection:
                workflow = connection.execute("SELECT * FROM workflows WHERE issue_key=?", (key,)).fetchone()
                intent = triage_effect_intent(connection, key, workflow, run_id, status_effect, "jira_status",
                                              expected, action=action)
            if intent == "intent":
                proc = run_jira(["issue", "move", key, target_status])
                after_issue = read_issue_safely(key)
                after_status = issue_status(after_issue)
                if after_status == target_status:
                    with write_transaction() as connection:
                        status_receipt = effect_receipt(triage_effect_verified(
                            connection, key, run_id, status_effect, f"{key}:{target_status}", "status-read-back"))
                    status_moved = True
                elif proc.returncode != 0:
                    failure_class = jira_failure_class(proc.stderr)
                    verification = jira_failure_verification(proc.stderr, proc.returncode)
                    with write_transaction() as connection:
                        outcome = triage_effect_held(connection, key, run_id, status_effect,
                                                     failure_class, verification)
                    if failure_class == "auth" and not defer:
                        refuse("held", operation="jira_status", issue_key=key, set=state, label=target,
                               previous_labels=current_labels, wrote=wrote_label, status_moved=False,
                               effect_id=status_effect, failure_class=failure_class,
                               effect_status=outcome["status"])
                    if outcome["status"] in {"held", "unknown"}:
                        pending_sync.append({"effect_id": status_effect, "target": "jira_status",
                                             "status": outcome["status"], "reason": verification})
                    else:
                        evidence.append("jira_status_failed")
                else:
                    verification = "status-not-applied" if after_issue is not None \
                        else "status-read-back-unavailable"
                    with write_transaction() as connection:
                        triage_effect_unknown(connection, key, run_id, status_effect, verification=verification)
                    pending_sync.append({"effect_id": status_effect, "target": "jira_status",
                                         "status": "unknown", "reason": verification})
            else:
                # A prior run recorded this move. Never regress whatever the human
                # changed the status to afterwards.
                evidence.append("status_already_recorded")
        elif rule:
            evidence.append(f"status_outside_map:{latest_status}")
        else:
            evidence.append("status_transition_unconfigured")

    if target_phase is None:
        # Markers and clears never move the workflow; neither does blocked.
        phase = current_phase
    elif phase_refused:
        phase = current_phase
        evidence.append("phase_transition_refused")
    else:
        phase = target_phase
    # A deferred result does not apply a phase; report only the writes it actually verified.
    phase_changed = (phase != current_phase) and not defer
    outcome = effective if (wrote_label or status_moved or phase_changed or note_receipt is not None) else "no_change"

    result_pr = None
    if registered is not None:
        if phase in CLOSED_PR_STATES:
            pr_state = phase
        elif phase == "draft_open":
            pr_state = "open"
        else:
            pr_state = observed_state or registered.get("state") or "open"
        result_pr = {**registered, "state": pr_state}
    entering_terminal = phase in CLOSED_PR_STATES and current_phase != phase
    hold_reason = workflow["hold_reason"] if workflow else None
    result = {
        "schema_version": 1, "bundle_version": BUNDLE_VERSION, "run_id": run_id, "action": action,
        "issue_key": key, "outcome": outcome, "phase": phase, "recommendation": None,
        "confidence_pct": None, "input_fingerprint": None, "source_sha": None, "authorization_ref": None,
        "pr": result_pr, "observed_head": observed_head if outcome in PR_OUTCOMES else None,
        "workspace_path": None, "actions_completed": [item for item in (note_receipt, label_receipt, status_receipt) if item],
        "pending_sync": pending_sync,
        # A terminal transition clears the follow-up plan; anything else carries it,
        # so applying this result does not wipe a held-effect backoff or quiet interval.
        "waiting_reason": None if entering_terminal else (workflow["waiting_reason"] if workflow else None),
        "next_action": None if entering_terminal else (workflow["next_action"] if workflow else None),
        "next_action_at": None if entering_terminal else (workflow["next_action_at"] if workflow else None),
        "human_hold": bool(hold_reason) and not entering_terminal,
        "evidence": evidence, "notification": None,
    }
    completed = [item for item in (note_receipt, label_receipt, status_receipt) if item]
    if defer:
        # The autofix run records one result after all of its Jira writes. Hand back the
        # verified receipts and any real failure for that result instead of consuming
        # the run here.
        output(lifecycle_summary(
            key, state, target, current_labels, status_moved, wrote_label or status_moved, outcome,
            "changed" if (wrote_label or status_moved or phase_changed) else "no_change",
            evidence, completed, pending_sync))
        return
    validate_result(result, policy)
    raw = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    observation = observe_terminal_pr(result) if phase in CLOSED_PR_STATES else None
    with write_transaction() as connection:
        apply_result(connection, result, policy, digest, observation)
    with write_transaction() as connection:
        release_claim(connection, key, run_id)
    output(lifecycle_summary(key, effective, target, current_labels, status_moved,
                             wrote_label or status_moved, outcome,
                             "changed" if (wrote_label or status_moved or phase_changed) else "no_change",
                             evidence, completed, pending_sync))


def parser() -> argparse.ArgumentParser:
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="command",required=True)
    sub.add_parser("init",help="initialize state on this shared workspace")
    m=sub.add_parser("migrate",help="operator-only: back up and upgrade an older state database")
    m.add_argument("--legacy-operation",nargs=3,action="append",default=[],metavar=("ISSUE","EFFECT_ID","OPERATION"),
                   help="operator-verified operation for an ambiguous schema-1 effect")
    m.add_argument("--clear-invalid-pr",action="append",default=[],metavar="ISSUE",
                   help="drop an unusable schema-1 PR binding after verifying the issue has no PR")
    status=sub.add_parser("status"); status.add_argument("issue")
    listing=sub.add_parser("list"); listing.add_argument("--phase",choices=sorted(LIFECYCLE_PHASES)); listing.add_argument("--limit",type=int,default=50)
    claim=sub.add_parser("claim"); claim.add_argument("issue"); claim.add_argument("run_id"); claim.add_argument("action",choices=sorted(ACTIONS))
    release=sub.add_parser("release"); release.add_argument("issue"); release.add_argument("run_id")
    abandon=sub.add_parser("abandon",help="a run releases its own claim without a result when it made no external writes")
    abandon.add_argument("issue"); abandon.add_argument("run_id"); abandon.add_argument("--reason",required=True)
    recover=sub.add_parser("recover",help="operator-only recovery for a stopped run without a saved result")
    recover.add_argument("issue"); recover.add_argument("run_id")
    recover.add_argument("--operator",required=True); recover.add_argument("--reason",required=True)
    recover.add_argument("--evidence",action="append",required=True)
    recover.add_argument("--confirm-stopped",action="store_true")
    recover.add_argument("--confirm-effects-reviewed",action="store_true")
    fingerprint=sub.add_parser("fingerprint"); fingerprint.add_argument("--file",required=True)
    fingerprint.add_argument("--jira",action="store_true",help="project a jira issue view --raw document onto the triage inputs")
    assessment=sub.add_parser("assessment-key",help="read the issue from Jira and print its assessment key and input fingerprint")
    assessment.add_argument("issue")
    nw=sub.add_parser("next-work",help="read-only: print the next work item(s) for a scheduled turn")
    nw.add_argument("--limit-age-days",type=int,default=14,dest="limit_age_days",help="deprecated and ignored; the scan is unbounded (any age)")
    nw.add_argument("--action",choices=("any","triage","autofix","followup"),default="any",
                    help="any: autofix then triage (default); followup: registered PRs from local state")
    nw.add_argument("--limit",type=int,default=3,
                    help=f"followup only: return up to this many PRs, default 3 (clamped 1..{MAX_FOLLOWUP_BATCH}); a serial batch")
    tp=sub.add_parser("triage-publish",help="post one triage comment and owned labels, record the result and release")
    tp.add_argument("issue"); tp.add_argument("run_id")
    tp.add_argument("--verdict",required=True,choices=sorted(TRIAGE_VERDICTS))
    tp.add_argument("--comment-file",required=True)
    tp.add_argument("--confidence",type=int)
    tp.add_argument("--source-sha",default="")
    tp.add_argument("--authorization-ref",default="")
    pr=sub.add_parser("pr-reference",help="post or adopt the one marked Jira PR-reference comment, record and release")
    pr.add_argument("issue"); pr.add_argument("run_id")
    pr.add_argument("--pr-repository",required=True,dest="pr_repository")
    pr.add_argument("--pr-number",required=True,type=int,dest="pr_number")
    pr.add_argument("--url",required=True)
    pr.add_argument("--defer-result",action="store_true",dest="defer_result",
                    help="write and verify but leave the claim/result to the caller (in-run sync)")
    rp=sub.add_parser("register-pr",help="save the verified PR binding under the run's claim without recording")
    rp.add_argument("issue"); rp.add_argument("run_id")
    rp.add_argument("--pr-repository",required=True,dest="pr_repository")
    rp.add_argument("--pr-number",required=True,type=int,dest="pr_number")
    rp.add_argument("--url",required=True)
    rp.add_argument("--head-repository",required=True,dest="head_repository")
    rp.add_argument("--head-branch",required=True,dest="head_branch")
    rp.add_argument("--base-branch",default="",dest="base_branch")
    rl=sub.add_parser("reviewer-login",help="resolve the issue assignee to a GitHub login from the operator people map")
    rl.add_argument("issue")
    rl.add_argument("--people-file",default="",dest="people_file")
    lc=sub.add_parser("lifecycle",help="set or clear one owned lifecycle label; project the mapped status for its phase")
    lc.add_argument("issue"); lc.add_argument("run_id")
    lc.add_argument("--set",default="",choices=sorted(LIFECYCLE_SETS),dest="set")
    lc.add_argument("--clear",default="",choices=sorted(LIFECYCLE_CLEARABLE),dest="clear",
                    help="remove the named marker label (ci_failing, max_retries); adds nothing")
    lc.add_argument("--expected-head",default="",dest="expected_head")
    lc.add_argument("--note-file",default="",dest="note_file",help="with --set blocked: one marked Jira comment explaining why")
    lc.add_argument("--defer-result",action="store_true",dest="defer_result",
                    help="write and verify but leave the claim/result to the caller (in-run sync)")

    record=sub.add_parser("record"); record.add_argument("--file",required=True)
    seen=sub.add_parser("evidence-seen"); seen.add_argument("issue"); seen.add_argument("run_id"); seen.add_argument("source",choices=sorted(EVIDENCE_SOURCES)); seen.add_argument("evidence_id"); seen.add_argument("version"); seen.add_argument("--head",default=""); seen.add_argument("--disposition",required=True)
    ev=sub.add_parser("events",help="print committed workflow events as JSONL after a cursor"); ev.add_argument("--after-id",type=int,default=0); ev.add_argument("--limit",type=int,default=1000)
    a=sub.add_parser("attempt-start"); a.add_argument("issue"); a.add_argument("run_id"); a.add_argument("problem_key"); a.add_argument("--head",required=True)
    ra=sub.add_parser("review-attempt-start"); ra.add_argument("issue"); ra.add_argument("run_id"); ra.add_argument("problem_key"); ra.add_argument("--head",required=True)
    c=sub.add_parser("continue",help="lift a max_iterations hold after a verified Jira approval"); c.add_argument("issue"); c.add_argument("run_id"); c.add_argument("--hold-id",required=True)
    h=sub.add_parser("hold-release",help="lift an Agent-requested hold after a verified Jira approval"); h.add_argument("issue"); h.add_argument("run_id"); h.add_argument("--hold-id",required=True)
    o=sub.add_parser("operator-release",help="operator-only: clear a stuck hold and return the issue to a working phase")
    o.add_argument("issue"); o.add_argument("--to",required=True,dest="to_phase",metavar="PHASE")
    o.add_argument("--operator",default=""); o.add_argument("--reason",default="")
    o.add_argument("--evidence",action="append",default=[],metavar="REF")
    ci=sub.add_parser("ci-observe",help="read required-check results for the registered PR head"); ci.add_argument("issue")
    a=sub.add_parser("attempt-finish"); a.add_argument("issue"); a.add_argument("run_id"); a.add_argument("problem_key"); a.add_argument("status",choices=["failed","succeeded","blocked"])
    e=sub.add_parser("effect-start"); e.add_argument("issue"); e.add_argument("run_id"); e.add_argument("effect_id"); e.add_argument("operation",choices=sorted(OPERATIONS)); e.add_argument("--expected",default=""); e.add_argument("--fingerprint",default="",help="required for triage_comment: the input fingerprint this verdict rests on"); e.add_argument("--changed-path",action="append",default=[],dest="changed_path",help="a worktree-relative changed path; create_draft_pr refuses proto changes while jira.block_proto_changes is true")
    e=sub.add_parser("effect-finish"); e.add_argument("issue"); e.add_argument("run_id"); e.add_argument("effect_id"); e.add_argument("status",choices=["verified","unknown","held"]); e.add_argument("--external-id",default=""); e.add_argument("--verification",default="")
    e.add_argument("--failure-class",choices=FAILURE_CLASSES); e.add_argument("--retry-after-seconds",type=int)
    e=sub.add_parser("effect-retry",help="re-arm a held effect within the policy retry budget"); e.add_argument("issue"); e.add_argument("run_id"); e.add_argument("effect_id"); e.add_argument("--expected",default="")
    n=sub.add_parser("notification-reserve"); n.add_argument("issue"); n.add_argument("run_id"); n.add_argument("event_key"); n.add_argument("event_type",choices=sorted(NOTIFICATION_EVENTS)); n.add_argument("summary"); n.add_argument("--requested-action",default="")
    n=sub.add_parser("notification-finish"); n.add_argument("issue"); n.add_argument("run_id"); n.add_argument("event_key"); n.add_argument("status",choices=["sent","unknown","held"]); n.add_argument("--channel-id",default=""); n.add_argument("--thread-ts",default=""); n.add_argument("--message-ts",default="")
    return p


def main() -> None:
    p=parser(); args=p.parse_args()
    handlers={"init":lambda: init_db(),"migrate":lambda: cmd_migrate(args),"status":lambda: cmd_status(args),"list":lambda: cmd_list(args),
              "claim":lambda: cmd_claim(args),"release":lambda: cmd_release(args),"abandon":lambda: cmd_abandon(args),"recover":lambda: cmd_recover(args),"fingerprint":lambda: cmd_fingerprint(args),
              "assessment-key":lambda: cmd_assessment_key(args),
              "next-work":lambda: cmd_next_work(args),
              "triage-publish":lambda: cmd_triage_publish(args),
              "pr-reference":lambda: cmd_pr_reference(args),
              "register-pr":lambda: cmd_register_pr(args),
              "reviewer-login":lambda: cmd_reviewer_login(args),
              "lifecycle":lambda: cmd_lifecycle(args),
              "record":lambda: cmd_record(args),"evidence-seen":lambda: cmd_evidence(args),
              "attempt-start":lambda: cmd_attempt_start(args),"review-attempt-start":lambda: cmd_review_attempt_start(args),"ci-observe":lambda: cmd_ci_observe(args),"continue":lambda: cmd_continue(args),"hold-release":lambda: cmd_hold_release(args),"operator-release":lambda: cmd_operator_release(args),"events":lambda: cmd_events(args),"attempt-finish":lambda: cmd_attempt_finish(args),
              "effect-start":lambda: cmd_effect_start(args),"effect-finish":lambda: cmd_effect_finish(args),"effect-retry":lambda: cmd_effect_retry(args),
              "notification-reserve":lambda: cmd_notification_reserve(args),"notification-finish":lambda: cmd_notification_finish(args)}
    try:
        handlers[args.command]()
    except SystemExit:
        raise
    except (OSError, sqlite3.Error):
        fail("state_io_failed")


if __name__ == "__main__":
    main()
