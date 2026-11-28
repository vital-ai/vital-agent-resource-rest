#!/usr/bin/env python3
"""Live: the library's GitHubClient authenticated as a GitHub App installation.

Needs GITHUB_APP_ID, GITHUB_APP_INSTALLATION_ID and GITHUB_APP_PRIVATE_KEY in the
environment (the key's PEM text; for vital-ai-ops it's in Secrets Manager,
vital-tools/<env>/github-app-key) and GITHUB_TEST_OWNER/GITHUB_TEST_REPO (the sandbox).
Skips without them. Files one issue in the sandbox and closes it.

Run:  <conda>/bin/python tests/github_app_auth_test.py
"""

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

from vital_agent_resource_tools.github.github_client import GitHubClient
from vital_agent_resource_tools.github.github_issue_tool import GitHubIssueTool
from vital_agent_resource_tools.github.issue_models import (
    GitHubIssueCloseInput, GitHubIssueCreateInput, GitHubIssueGetInput)

PASSED, FAILED = [], []


def check(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else f"{name}: {detail}")
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f" -- {detail}"))


async def main():
    load_dotenv()
    app_id, inst, key = (os.getenv(k) for k in ("GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY"))
    owner, repo = os.getenv("GITHUB_TEST_OWNER"), os.getenv("GITHUB_TEST_REPO")
    if not (app_id and inst and key and owner and repo):
        print("  SKIP  needs GITHUB_APP_ID, GITHUB_APP_INSTALLATION_ID, GITHUB_APP_PRIVATE_KEY, GITHUB_TEST_OWNER/REPO")
        return 0
    cfg = {"app_id": app_id, "installation_id": inst, "app_private_key": key,
           "allowed_repos": f"{owner}/{repo}", "env": "DEV"}
    client = GitHubClient(cfg)
    print("\n1. App authentication")
    check("the client chose App auth", client.auth_mode == "app", str(client.auth_mode))

    print("\n2. Reads and a write as the App")
    issues = GitHubIssueTool(cfg, client)
    title = f"Library App-auth check {int(time.time())}"
    out = await issues.run(GitHubIssueCreateInput(operation="create_issue", owner=owner, repo=repo, title=title,
                                                  body="Filed by tests/github_app_auth_test.py through the library."))
    check("create_issue succeeds", out.api_error is None and out.issue is not None, str(out.api_error))
    number = out.issue.number if out.issue else None
    if number:
        got = await issues.run(GitHubIssueGetInput(operation="get_issue", owner=owner, repo=repo, issue_number=number))
        author = got.issue.user if got.issue else None
        check("the issue is attributed to the App's bot", author is not None and str(author).endswith("[bot]"), str(author))
        closed = await issues.run(GitHubIssueCloseInput(operation="close_issue", owner=owner, repo=repo,
                                                        issue_number=number, state_reason="completed"))
        check("close_issue succeeds", closed.api_error is None, str(closed.api_error))

    print("\n3. The allowlist still applies")
    denied = await issues.run(GitHubIssueGetInput(operation="get_issue", owner=owner, repo="not-on-the-allowlist", issue_number=1))
    check("a repo off the allowlist is refused", denied.api_error is not None and "allow" in denied.api_error.lower(),
          str(denied.api_error))

    print(f"\n{'=' * 60}\nPassed: {len(PASSED)}   Failed: {len(FAILED)}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
