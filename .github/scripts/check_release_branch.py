#!/usr/bin/env python3
"""Vet a release tag whose commit is not on main against a release branch.

The release workflow normally accepts a tag when its commit is reachable from
main. A maintenance release, however, may be cut from a protected
release/<MAJOR>.<MINOR>.x branch, and such a commit may never land on main.
That route is accepted only when every gate holds: the commit must be an
ancestor of the tip of that branch on origin, and the branch rules reported
by the API must include non_fast_forward, deletion and
required_status_checks protection, where required_status_checks must name
at least one check. Any failure - a missing variable, an unreadable branch,
a commit that is on neither main nor the branch, a failed API call or a
rules payload missing one of the required rules - fails closed with an
error message.
"""

from __future__ import annotations

import json
import os
import re
import subprocess

REQUIRED_RULES = ("non_fast_forward", "deletion", "required_status_checks")

_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", re.ASCII)


def branch_for_tag(tag: str) -> str:
    match = _TAG.fullmatch(tag)
    if match is None:
        raise ValueError(f"not a release tag: {tag!r}")
    major, minor = match.group(1), match.group(2)
    return f"release/{major}.{minor}.x"


def rules_satisfy(payload: object) -> bool:
    if not isinstance(payload, list):
        return False
    types = set()
    has_checks = False
    for item in payload:
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            return False
        types.add(item["type"])
        if item["type"] == "required_status_checks":
            parameters = item.get("parameters")
            if isinstance(parameters, dict):
                checks = parameters.get("required_status_checks")
                if isinstance(checks, list) and checks:
                    has_checks = True
    return all(rule in types for rule in REQUIRED_RULES) and has_checks


def main() -> int:
    tag = os.environ.get("TAG", "")
    commit = os.environ.get("COMMIT", "")
    repo = os.environ.get("REPO", "")
    if not tag or not commit or not repo:
        print("::error::TAG, COMMIT and REPO must be set")
        return 1

    try:
        branch = branch_for_tag(tag)
    except ValueError:
        print(
            f"::error::tag {tag} is not v<MAJOR>.<MINOR>.<PATCH>, "
            f"so no release branch can vouch for it"
        )
        return 1

    try:
        fetch = subprocess.run(
            ["git", "fetch", "--quiet", "--no-tags", "origin", branch],
            capture_output=True, text=True,
        )
    except OSError:
        print(f"::error::cannot fetch origin/{branch}")
        return 1
    if fetch.returncode != 0:
        print(f"::error::cannot fetch origin/{branch}")
        return 1

    try:
        ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", commit, "FETCH_HEAD"],
            capture_output=True, text=True,
        )
    except OSError:
        print(f"::error::cannot compare {commit} with {branch}")
        return 1
    if ancestor.returncode == 1:
        print(
            f"::error::tag {tag} points at {commit}, "
            f"which is on neither main nor {branch}"
        )
        return 1
    if ancestor.returncode != 0:
        print(f"::error::cannot compare {commit} with {branch}")
        return 1

    api_path = f"repos/{repo}/rules/branches/{branch.replace('/', '%2F')}"
    try:
        api = subprocess.run(
            ["gh", "api", api_path],
            capture_output=True, text=True,
        )
    except OSError:
        print(f"::error::cannot read the branch rules for {branch}")
        return 1
    if api.returncode != 0:
        print(f"::error::cannot read the branch rules for {branch}")
        return 1
    try:
        payload = json.loads(api.stdout)
    except ValueError:
        print(f"::error::cannot read the branch rules for {branch}")
        return 1
    if not rules_satisfy(payload):
        print(
            f"::error::{branch} is not protected by "
            f"non_fast_forward, deletion and required_status_checks rules"
        )
        return 1

    print(
        f"OK: {tag} is on {branch}, which is protected by "
        f"non_fast_forward, deletion and required_status_checks rules"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
