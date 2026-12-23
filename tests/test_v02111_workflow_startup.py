# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 VibeCoded Tools
"""Workflow files GitHub refuses to START never show up as PR checks.

Two such reds sat unseen on the v0.2.111 release PR: a job-level `env` reading
the `runner` context (GitHub rejects the whole file) and a `pull_request_target`
trigger (restricted on public repositories by default -> startup_failure).
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOWS = sorted((Path(__file__).resolve().parents[1] / ".github" / "workflows").glob("*.yml"))
# Contexts GitHub allows in workflow- and job-level `env` (no `runner`, no `steps`, no `job`).
_FORBIDDEN_IN_ENV = re.compile(r"\$\{\{[^}]*\b(runner|steps|job)\.")


def _triggers(doc: dict) -> set[str]:
    on = doc.get("on", doc.get(True))  # PyYAML reads a bare `on:` key as True
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return set(on)
    return set(on or {})


def test_workflow_files_exist() -> None:
    assert WORKFLOWS


def test_no_workflow_uses_pull_request_target() -> None:
    offenders = [p.name for p in WORKFLOWS
                 if "pull_request_target" in _triggers(yaml.safe_load(p.read_text(encoding="utf-8")))]
    assert offenders == []


def test_no_workflow_or_job_env_reads_a_step_only_context() -> None:
    offenders = []
    for path in WORKFLOWS:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        scopes = [("<workflow>", doc.get("env") or {})]
        scopes += [(name, job.get("env") or {}) for name, job in (doc.get("jobs") or {}).items()]
        for scope, env in scopes:
            for key, value in env.items():
                if _FORBIDDEN_IN_ENV.search(str(value)):
                    offenders.append(f"{path.name}:{scope}:{key}")
    assert offenders == []
