import logging
import time
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from vital_agent_resource_tools.errors import UnsupportedInputError
from vital_agent_resource_tools.github.github_client import (
    GitHubClient, GitHubToolError, rate_limit_remaining, has_next_page
)
from vital_agent_resource_tools.idempotency import (
    IdempotencyStore, build_key, build_marker
)
from vital_agent_resource_tools.github.issue_models import (
    GitHubIssueListInput, GitHubIssueGetInput, GitHubIssueCreateInput,
    GitHubIssueUpdateInput, GitHubIssueCloseInput, GitHubIssueReopenInput,
    GitHubIssueCommentListInput, GitHubIssueCommentCreateInput,
    GitHubIssueCommentUpdateInput, GitHubIssueCommentDeleteInput,
    GitHubIssueAddLabelsInput, GitHubIssueRemoveLabelsInput,
    GitHubIssueAddAssigneesInput, GitHubIssueRemoveAssigneesInput,
    GitHubIssueSearchInput, GitHubIssueFindByBodyInput, GitHubIssueListLabelsInput,
    GitHubIssueListMilestonesInput, GitHubIssueListAssignableUsersInput,
    GitHubIssue, GitHubComment, GitHubLabel, GitHubMilestone, GitHubIssueToolOutput
)

logger = logging.getLogger("VitalAgentContainerLogger")

# Cap on extra pages fetched when filtering shrinks a page. Bounds the number of
# API calls one list request can cost.
MAX_LIST_PAGES = 5


def _parse_since(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO 8601 timestamp; githubkit expects a datetime for `since`."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise GitHubToolError(
            f"Invalid timestamp {value!r}: expected ISO 8601, e.g. '2026-08-01T00:00:00Z'"
        )


class GitHubIssueTool:
    """GitHub issue operations.

    GitHub's REST API has no delete-issue endpoint, so `close_issue` is the
    delete-equivalent. Issue comments can be deleted outright.
    """

    def __init__(self, config: dict, client: GitHubClient,
                 redis_provider: Optional[Callable[[], Any]] = None):
        self.config = config or {}
        self.client = client
        # Returns the caller's Redis client (plain or RedisCluster), or None when it has
        # none. A callable rather than a client, so a caller that connects later, or
        # reconnects, is read at the moment of use. Without one, idempotent creates fall
        # back to unguarded (and say so in api_error).
        self.redis_provider = redis_provider
        self._dispatch = {
            GitHubIssueListInput: self._list_issues,
            GitHubIssueGetInput: self._get_issue,
            GitHubIssueCreateInput: self._create_issue,
            GitHubIssueUpdateInput: self._update_issue,
            GitHubIssueCloseInput: self._close_issue,
            GitHubIssueReopenInput: self._reopen_issue,
            GitHubIssueCommentListInput: self._list_comments,
            GitHubIssueCommentCreateInput: self._add_comment,
            GitHubIssueCommentUpdateInput: self._update_comment,
            GitHubIssueCommentDeleteInput: self._delete_comment,
            GitHubIssueAddLabelsInput: self._add_labels,
            GitHubIssueRemoveLabelsInput: self._remove_labels,
            GitHubIssueAddAssigneesInput: self._add_assignees,
            GitHubIssueRemoveAssigneesInput: self._remove_assignees,
            GitHubIssueSearchInput: self._search_issues,
            GitHubIssueFindByBodyInput: self._find_issues_by_body,
            GitHubIssueListLabelsInput: self._list_labels,
            GitHubIssueListMilestonesInput: self._list_milestones,
            GitHubIssueListAssignableUsersInput: self._list_assignable_users,
        }

    def get_examples(self) -> List[Dict[str, Any]]:
        """Return list of example requests for the GitHub issue tool"""
        return [
            {
                "tool": "github_issue_tool",
                "tool_input": {
                    "operation": "list_issues",
                    "owner": "vital-ai",
                    "repo": "vital-ai-sandbox",
                    "state": "open",
                    "max_results": 10
                }
            },
            {
                "tool": "github_issue_tool",
                "tool_input": {
                    "operation": "create_issue",
                    "owner": "vital-ai",
                    "repo": "vital-ai-sandbox",
                    "title": "Investigate flaky web search test",
                    "body": "The client test fails intermittently on CI.",
                    "labels": ["bug"]
                }
            },
            {
                "tool": "github_issue_tool",
                "tool_input": {
                    "operation": "add_comment",
                    "owner": "vital-ai",
                    "repo": "vital-ai-sandbox",
                    "issue_number": 1,
                    "body": "Reproduced locally; looks like a timeout."
                }
            },
            {
                "tool": "github_issue_tool",
                "tool_input": {
                    "operation": "close_issue",
                    "owner": "vital-ai",
                    "repo": "vital-ai-sandbox",
                    "issue_number": 1,
                    "state_reason": "completed"
                }
            },
            {
                "tool": "github_issue_tool",
                "tool_input": {
                    "operation": "search_issues",
                    "owner": "vital-ai",
                    "repo": "vital-ai-sandbox",
                    "query": "is:open label:bug timeout",
                    "max_results": 10
                }
            }
        ]

    async def run(self, validated_input):
        """Run one operation and return its output model.

        Expected failures (config, the allowlist, the gates, GitHub API errors) come back as
        output with api_error set, so a caller or an agent can read the reason. An input of
        the wrong type raises UnsupportedInputError; anything unexpected is raised as is.
        """
        handler = self._dispatch.get(type(validated_input))

        if handler is None:
            raise UnsupportedInputError(
                f"Unsupported GitHub issue tool input type: {type(validated_input).__name__}"
            )

        operation = getattr(validated_input, 'operation', 'unknown')
        logger.info(f"GitHub Issue Tool - operation={operation}")

        try:
            output = await handler(validated_input)
            self._log_output(output)
            return output
        except GitHubToolError as e:
            # Expected failures (config, allowlist, gates, GitHub API errors) come
            # back as structured output so the agent can read the reason.
            logger.warning(f"GitHub issue tool rejected {operation}: {e.message}")
            output = GitHubIssueToolOutput(
                operation=operation,
                repository=self._repo_label(validated_input),
                api_error=e.message,
                api_status_code=e.status_code
            )
            return output
        except Exception as e:
            logger.error(f"GitHub issue tool error during {operation}: {e}")
            raise

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    async def _list_issues(self, vi: GitHubIssueListInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        max_results = vi.max_results or 30

        kwargs: Dict[str, Any] = {
            'state': vi.state or 'open',
            'sort': vi.sort or 'created',
            'direction': vi.direction or 'desc',
            'per_page': min(max_results, 100),
        }
        if vi.labels:
            kwargs['labels'] = ','.join(vi.labels)
        if vi.assignee:
            kwargs['assignee'] = vi.assignee
        if vi.creator:
            kwargs['creator'] = vi.creator
        if vi.milestone:
            kwargs['milestone'] = vi.milestone
        since = _parse_since(vi.since)
        if since:
            kwargs['since'] = since

        # GitHub returns pull requests from the issues endpoint, and filtering
        # them out shrinks the page. Without this loop, asking for 30 issues on a
        # PR-heavy repo silently returns far fewer -- so keep pulling pages until
        # max_results real issues are collected or the pages run out.
        issues: List[GitHubIssue] = []
        page = vi.page or 1
        # The page actually fetched last. Distinct from `page`, which runs one
        # ahead when the loop ends by exhausting MAX_LIST_PAGES rather than
        # breaking -- resuming from that would skip a page.
        last_page = page
        more_available = False
        response = None

        for _ in range(MAX_LIST_PAGES):
            kwargs['page'] = page
            last_page = page
            response = await self.client.call(
                self.client.gh.rest.issues.async_list_for_repo,
                vi.owner, vi.repo, context=f"list_issues {full_name} page={page}", **kwargs
            )

            raw = response.json() or []
            batch = [i for i in (self._map_issue(item) for item in raw) if i is not None]
            if not vi.include_pull_requests:
                batch = [i for i in batch if not i.is_pull_request]
            issues.extend(batch)

            more_available = has_next_page(response)
            if len(issues) >= max_results or not more_available:
                break
            page += 1

        # The slice below can discard issues that came from the page we stopped on.
        # GitHub's pagination is page-only -- there is no offset -- so a mid-page
        # resume is not expressible, and the choice is between handing back
        # duplicates or silently skipping records. Duplicates win: a caller can
        # dedupe by issue number, whereas a missing issue is invisible. So when
        # anything is discarded, point next_page back at the page it came from
        # rather than past it.
        discarded = len(issues) > max_results
        truncated = more_available or discarded
        issues = issues[:max_results]

        if discarded:
            next_page = last_page
        elif more_available:
            next_page = last_page + 1
        else:
            next_page = None

        return GitHubIssueToolOutput(
            operation='list_issues',
            repository=full_name,
            issues=issues,
            returned_count=len(issues),
            truncated=truncated,
            next_page=next_page,
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _get_issue(self, vi: GitHubIssueGetInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        response = await self.client.call(
            self.client.gh.rest.issues.async_get,
            vi.owner, vi.repo, vi.issue_number,
            context=f"get_issue {full_name}#{vi.issue_number}"
        )
        return GitHubIssueToolOutput(
            operation='get_issue',
            repository=full_name,
            issue=self._map_issue(response.json()),
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _create_issue(self, vi: GitHubIssueCreateInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        self.client.check_write_allowed('create_issue')

        if not vi.idempotency_key:
            # No key, no guarantee asked for. guard stays null, which is
            # distinct from "none" -- see the field description.
            response = await self._post_issue(full_name, vi)
            return GitHubIssueToolOutput(
                operation='create_issue',
                repository=full_name,
                issue=self._map_issue(response.json()),
                created=True,
                rate_limit_remaining=rate_limit_remaining(response)
            )

        return await self._create_issue_idempotent(full_name, vi)

    async def _post_issue(self, full_name: str, vi: GitHubIssueCreateInput,
                          marker: Optional[str] = None):
        data: Dict[str, Any] = {'title': vi.title}
        body = vi.body
        if marker:
            # Embed the marker so GitHub can serve as the durable fallback index
            # if the reservation is ever lost. An HTML comment on its own line:
            # invisible when rendered, and exactly matchable by the line-mode scan.
            body = f"{body}\n\n{marker}" if body else marker
        if body is not None:
            data['body'] = body
        if vi.labels:
            data['labels'] = vi.labels
        if vi.assignees:
            data['assignees'] = vi.assignees
        if vi.milestone is not None:
            data['milestone'] = vi.milestone

        return await self.client.call(
            self.client.gh.rest.issues.async_create,
            vi.owner, vi.repo, data=data, context=f"create_issue {full_name}"
        )

    async def _create_issue_idempotent(
            self, full_name: str, vi: GitHubIssueCreateInput) -> GitHubIssueToolOutput:
        """create_issue with an idempotency key. See
        planning/github/idempotent-create-issue-plan.md for the algorithm."""

        if not self.client.idempotency_enabled:
            # Loudly, never a silent unguarded create: a caller that asked for a
            # guarantee and quietly did not get one is the whole failure mode.
            raise GitHubToolError(
                "idempotency_key was supplied but idempotency is disabled "
                "({ENV}__TOOL__GITHUB__IDEMPOTENCY_ENABLED=false). Enable it or omit the "
                "key; the issue was not created."
            )

        store = self._idempotency_store()
        if store is None:
            return await self._create_unguarded(
                full_name, vi,
                reason="the MemoryDB service is not configured or not reachable")

        key = build_key(vi.owner, vi.repo, vi.idempotency_key, env=self.client.env)
        marker = build_marker(vi.idempotency_key, env=self.client.env)
        request_id = uuid.uuid4().hex

        try:
            reserved = await store.reserve(key, request_id)
        except Exception as e:
            logger.warning(f"Idempotency: reserve failed for {key}: {type(e).__name__}: {e}")
            return await self._create_unguarded(
                full_name, vi, reason=f"the MemoryDB service failed: {e}")

        if reserved:
            return await self._create_and_record(full_name, vi, store, key, marker,
                                                 guard='memorydb')

        state, issue_number, age, raw = await store.read(key)

        if state == 'issue':
            issue = await self._fetch_issue(full_name, vi.owner, vi.repo, issue_number)
            return GitHubIssueToolOutput(
                operation='create_issue',
                repository=full_name,
                issue=issue,
                created=False,
                idempotency_guard='memorydb'
            )

        if state == 'pending' and (age is None or age < self.client.idempotency_pending_grace):
            # Someone else is mid-flight. Reporting rather than waiting: the
            # caller can retry, and blocking here would hold a request open for
            # the length of another request's GitHub call.
            return GitHubIssueToolOutput(
                operation='create_issue',
                repository=full_name,
                created=False,
                idempotency_guard='memorydb',
                api_error=(
                    f"Another create with this idempotency_key is in flight "
                    f"(reserved {age if age is not None else '?'}s ago). No issue was "
                    f"created. Retry shortly to receive the issue it files."
                )
            )

        # Stale reservation: the creator died between reserving and recording.
        # MemoryDB cannot say whether the issue exists; GitHub is now the only
        # source of truth, which is what the body scan is for.
        return await self._reconcile_stale_reservation(
            full_name, vi, store, key, marker, age, raw, request_id)

    async def _reconcile_stale_reservation(self, full_name, vi, store, key, marker, age,
                                           observed, request_id):
        logger.info(
            f"Idempotency: stale reservation on {key} (age {age}s); reconciling against "
            f"GitHub via body scan"
        )
        scan = await self._find_issues_by_body(GitHubIssueFindByBodyInput(
            operation='find_issues_by_body', owner=vi.owner, repo=vi.repo,
            contains=marker, match='line', state='all', max_pages=5, max_results=1
        ))

        if scan.issues:
            found = scan.issues[0]
            await store.resolve(key, found.number)      # repair the index
            return GitHubIssueToolOutput(
                operation='create_issue',
                repository=full_name,
                issue=found,
                created=False,
                idempotency_guard='scan'
            )

        if not scan.complete:
            # The scan ran out of budget, so absence was never established.
            # Treating that as "no duplicate" is the original bug wearing a hat.
            if self.client.idempotency_fail_mode == 'closed':
                raise GitHubToolError(
                    "Could not establish whether this issue already exists: the "
                    "reconciliation scan exhausted its page budget, and "
                    "IDEMPOTENCY_FAIL_MODE=closed. No issue was created."
                )
            return await self._create_unguarded(
                full_name, vi,
                reason="the reconciliation scan could not establish absence")

        # Scan completed and found nothing: the previous attempt died before
        # creating anything. Take the reservation over *atomically* before
        # creating -- the scan proved nobody had created, not that this caller is
        # the one entitled to. Without this, two requests that both find the same
        # stale reservation both create. Timeouts route into this path and a
        # timeout usually means a retry is already in flight, so concurrent
        # arrivals here are the expected shape rather than an unlucky one.
        if observed and not await store.take_over(key, observed, request_id):
            return GitHubIssueToolOutput(
                operation='create_issue',
                repository=full_name,
                created=False,
                idempotency_guard='memorydb',
                api_error=(
                    "Another request took over this abandoned reservation first. No issue "
                    "was created here. Retry shortly to receive the issue it files."
                )
            )

        return await self._create_and_record(full_name, vi, store, key, marker, guard='scan')

    async def _create_and_record(self, full_name, vi, store, key, marker, guard):
        try:
            response = await self._post_issue(full_name, vi, marker=marker)
        except GitHubToolError as e:
            if e.status_code is not None and 400 <= e.status_code < 500:
                # Definite failure: nothing was created, so free the key rather
                # than blocking retries for the whole PENDING_TTL.
                await store.release(key)
                logger.info(f"Idempotency: released {key} after a definite {e.status_code}")
            else:
                # Ambiguous -- a timeout or 5xx may have been applied. Leave the
                # reservation so reconciliation resolves it against GitHub; a
                # clean slate here is how a duplicate gets filed.
                logger.warning(
                    f"Idempotency: retaining {key} after an ambiguous failure "
                    f"({e.status_code}); reconciliation will resolve it"
                )
            raise

        issue = self._map_issue(response.json())
        if issue:
            await store.resolve(key, issue.number)

        return GitHubIssueToolOutput(
            operation='create_issue',
            repository=full_name,
            issue=issue,
            created=True,
            idempotency_guard=guard,
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _create_unguarded(self, full_name, vi, reason: str) -> GitHubIssueToolOutput:
        """Fail-open path: create anyway, but say the guarantee was not provided.

        Asymmetric cost -- a dropped alert is invisible and unrecoverable, a
        duplicate issue is visible and cheap to close. But it must never be
        silent, which is what guard="none" is for.
        """
        if self.client.idempotency_fail_mode == 'closed':
            raise GitHubToolError(
                f"Idempotent create refused: {reason}, and "
                f"{{ENV}}__TOOL__GITHUB__IDEMPOTENCY_FAIL_MODE=closed. No issue was created."
            )

        logger.warning(f"Idempotency: creating without a guard because {reason}")
        marker = build_marker(vi.idempotency_key, env=self.client.env) if vi.idempotency_key else None
        response = await self._post_issue(full_name, vi, marker=marker)
        return GitHubIssueToolOutput(
            operation='create_issue',
            repository=full_name,
            issue=self._map_issue(response.json()),
            created=True,
            idempotency_guard='none',
            api_error=(
                f"Created without an idempotency guarantee because {reason}. "
                f"A duplicate is possible if this request is replayed."
            ),
            rate_limit_remaining=rate_limit_remaining(response)
        )

    def _idempotency_store(self) -> Optional[IdempotencyStore]:
        client = self.redis_provider() if self.redis_provider else None
        if client is None:
            return None
        return IdempotencyStore(
            client,
            pending_ttl=self.client.idempotency_pending_ttl,
            resolved_ttl=self.client.idempotency_resolved_ttl,
        )

    async def _fetch_issue(self, full_name, owner, repo, number) -> Optional[GitHubIssue]:
        """Read back an issue the index points at.

        Costs one call, and closes the dangling-number case: if the issue was
        deleted outside this service the caller learns now rather than acting on
        a number that no longer resolves.
        """
        try:
            response = await self.client.call(
                self.client.gh.rest.issues.async_get,
                owner, repo, number,
                context=f"idempotency read-back {full_name}#{number}"
            )
            return self._map_issue(response.json())
        except GitHubToolError as e:
            logger.warning(
                f"Idempotency: index points at {full_name}#{number} but it could not be "
                f"read: {e.message}"
            )
            return None

    async def _update_issue(self, vi: GitHubIssueUpdateInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        self.client.check_write_allowed('update_issue')

        # Only send what the caller actually set, so an update never clears a
        # field it did not mention.
        data: Dict[str, Any] = {}
        for field in ('title', 'body', 'state', 'state_reason', 'labels', 'assignees', 'milestone'):
            value = getattr(vi, field)
            if value is not None:
                data[field] = value

        if not data:
            raise GitHubToolError(
                "update_issue requires at least one field to change "
                "(title, body, state, state_reason, labels, assignees, or milestone)."
            )

        response = await self.client.call(
            self.client.gh.rest.issues.async_update,
            vi.owner, vi.repo, vi.issue_number, data=data,
            context=f"update_issue {full_name}#{vi.issue_number}"
        )
        return GitHubIssueToolOutput(
            operation='update_issue',
            repository=full_name,
            issue=self._map_issue(response.json()),
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _close_issue(self, vi: GitHubIssueCloseInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        self.client.check_write_allowed('close_issue')

        # Close first, then comment. The reverse order leaves an orphaned comment
        # on a still-open issue when the close fails, and the natural retry then
        # posts it twice. The cost is that the comment lands after the close event
        # in GitHub's timeline rather than before it.
        response = await self.client.call(
            self.client.gh.rest.issues.async_update,
            vi.owner, vi.repo, vi.issue_number,
            data={'state': 'closed', 'state_reason': vi.state_reason or 'completed'},
            context=f"close_issue {full_name}#{vi.issue_number}"
        )

        comment_out = None
        if vi.comment:
            comment_response = await self.client.call(
                self.client.gh.rest.issues.async_create_comment,
                vi.owner, vi.repo, vi.issue_number, data={'body': vi.comment},
                context=f"close_issue comment {full_name}#{vi.issue_number}"
            )
            comment_out = self._map_comment(comment_response.json())

        return GitHubIssueToolOutput(
            operation='close_issue',
            repository=full_name,
            issue=self._map_issue(response.json()),
            comment=comment_out,
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _reopen_issue(self, vi: GitHubIssueReopenInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        self.client.check_write_allowed('reopen_issue')

        response = await self.client.call(
            self.client.gh.rest.issues.async_update,
            vi.owner, vi.repo, vi.issue_number,
            data={'state': 'open', 'state_reason': 'reopened'},
            context=f"reopen_issue {full_name}#{vi.issue_number}"
        )
        return GitHubIssueToolOutput(
            operation='reopen_issue',
            repository=full_name,
            issue=self._map_issue(response.json()),
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _list_comments(self, vi: GitHubIssueCommentListInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        max_results = vi.max_results or 30

        kwargs: Dict[str, Any] = {'per_page': min(max_results, 100)}
        if vi.page:
            kwargs['page'] = vi.page
        since = _parse_since(vi.since)
        if since:
            kwargs['since'] = since

        response = await self.client.call(
            self.client.gh.rest.issues.async_list_comments,
            vi.owner, vi.repo, vi.issue_number,
            context=f"list_comments {full_name}#{vi.issue_number}", **kwargs
        )

        raw = response.json() or []
        comments = [self._map_comment(item) for item in raw]

        return GitHubIssueToolOutput(
            operation='list_comments',
            repository=full_name,
            comments=comments[:max_results],
            returned_count=len(comments[:max_results]),
            truncated=has_next_page(response),
            next_page=((vi.page or 1) + 1) if has_next_page(response) else None,
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _add_comment(self, vi: GitHubIssueCommentCreateInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        self.client.check_write_allowed('add_comment')

        response = await self.client.call(
            self.client.gh.rest.issues.async_create_comment,
            vi.owner, vi.repo, vi.issue_number, data={'body': vi.body},
            context=f"add_comment {full_name}#{vi.issue_number}"
        )
        return GitHubIssueToolOutput(
            operation='add_comment',
            repository=full_name,
            comment=self._map_comment(response.json()),
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _update_comment(self, vi: GitHubIssueCommentUpdateInput) -> GitHubIssueToolOutput:
        # Comment endpoints are still repo-scoped, so the allowlist applies.
        full_name = self.client.check_repo(vi.owner, vi.repo)
        self.client.check_write_allowed('update_comment')

        response = await self.client.call(
            self.client.gh.rest.issues.async_update_comment,
            vi.owner, vi.repo, vi.comment_id, data={'body': vi.body},
            context=f"update_comment {full_name} comment {vi.comment_id}"
        )
        return GitHubIssueToolOutput(
            operation='update_comment',
            repository=full_name,
            comment=self._map_comment(response.json()),
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _delete_comment(self, vi: GitHubIssueCommentDeleteInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        self.client.check_write_allowed('delete_comment')

        response = await self.client.call(
            self.client.gh.rest.issues.async_delete_comment,
            vi.owner, vi.repo, vi.comment_id,
            context=f"delete_comment {full_name} comment {vi.comment_id}"
        )
        return GitHubIssueToolOutput(
            operation='delete_comment',
            repository=full_name,
            deleted_id=vi.comment_id,
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _add_labels(self, vi: GitHubIssueAddLabelsInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        self.client.check_write_allowed('add_labels')

        if vi.validate_labels is not False:
            # GitHub creates unknown labels on write, so an unchecked typo mutates
            # the repository's label set. Check first and refuse, rather than
            # discovering it afterwards.
            known = await self._repo_label_names(full_name, vi.owner, vi.repo)
            unknown = [l for l in vi.labels if l.lower() not in known]
            if unknown:
                raise GitHubToolError(
                    f"Unknown labels {unknown}: this repository has "
                    f"{sorted(known) or 'no labels'}. Use list_labels to see valid names, "
                    f"or set validate_labels=false to create labels on write."
                )

        await self.client.call(
            self.client.gh.rest.issues.async_add_labels,
            vi.owner, vi.repo, vi.issue_number, data={'labels': vi.labels},
            context=f"add_labels {full_name}#{vi.issue_number}"
        )
        return await self._issue_result('add_labels', full_name, vi.owner, vi.repo, vi.issue_number)

    async def _remove_labels(self, vi: GitHubIssueRemoveLabelsInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        self.client.check_write_allowed('remove_labels')

        # One call per label, so a mid-loop failure leaves the issue partially
        # updated. Track what happened and report it rather than raising with no
        # record of which labels actually came off.
        removed: List[str] = []
        skipped: List[str] = []
        failure: Optional[GitHubToolError] = None
        failed_label = None

        for label in vi.labels:
            try:
                await self.client.call(
                    self.client.gh.rest.issues.async_remove_label,
                    vi.owner, vi.repo, vi.issue_number, label,
                    context=f"remove_labels {full_name}#{vi.issue_number}"
                )
                removed.append(label)
            except GitHubToolError as e:
                # Removing a label the issue does not carry is a no-op, not a failure.
                if e.status_code == 404:
                    logger.info(f"Label {label!r} not present on {full_name}#{vi.issue_number}; skipping")
                    skipped.append(label)
                    continue
                failure = e
                failed_label = label
                break

        # The refresh is a further API call, so it can fail for the same reason the
        # loop did (rate limit, timeout). Letting it raise would discard the
        # partial-state report -- exactly the case this tracking exists for.
        refresh_error: Optional[GitHubToolError] = None
        try:
            result = await self._issue_result(
                'remove_labels', full_name, vi.owner, vi.repo, vi.issue_number
            )
        except GitHubToolError as e:
            # The refresh is a further API call, so it can fail for the same reason
            # the loop did. Letting it raise would discard the partial-state report
            # -- exactly the case this tracking exists for.
            logger.warning(
                f"remove_labels refresh failed for {full_name}#{vi.issue_number}: {e.message}"
            )
            refresh_error = e
            result = GitHubIssueToolOutput(
                operation='remove_labels',
                repository=full_name
            )

        if failure is not None:
            # A label removal failed. Report exactly how far the loop got.
            not_attempted = [l for l in vi.labels
                             if l not in removed and l not in skipped and l != failed_label]
            labels_note = (
                "The issue's current labels are in this response."
                if result.issue else
                "The issue could not be re-read, so its current labels are unknown."
            )
            result.api_error = (
                f"Partially applied: removed {removed or 'nothing'}; "
                f"failed on {failed_label!r}; not attempted: {not_attempted or 'none'}. "
                f"{labels_note} {failure.message}"
            )
            result.api_status_code = failure.status_code
        elif refresh_error is not None:
            # Every label came off; only the read-back failed. Saying "partially
            # applied" here would be wrong.
            result.api_error = (
                f"All requested labels were removed ({removed or 'none needed'}), but the "
                f"issue could not be re-read, so its current label set is unknown. "
                f"{refresh_error.message}"
            )
            result.api_status_code = refresh_error.status_code

        return result

    async def _add_assignees(self, vi: GitHubIssueAddAssigneesInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        self.client.check_write_allowed('add_assignees')

        response = await self.client.call(
            self.client.gh.rest.issues.async_add_assignees,
            vi.owner, vi.repo, vi.issue_number, data={'assignees': vi.assignees},
            context=f"add_assignees {full_name}#{vi.issue_number}"
        )

        issue = self._map_issue(response.json())

        # GitHub returns 201 and silently drops logins that cannot be assigned,
        # so an unchecked call reports success having assigned nobody. Compare
        # what was asked for against what came back and say so.
        assigned = {a.lower() for a in (issue.assignees if issue else [])}
        rejected = [a for a in vi.assignees if a.lower() not in assigned]

        api_error = None
        if rejected:
            actually = [a for a in vi.assignees if a.lower() in assigned]
            api_error = (
                f"GitHub did not assign {rejected} -- those logins are not assignable on "
                f"{full_name} (no such user, or no access). "
                f"{'Assigned ' + str(actually) + '. ' if actually else 'Nobody was assigned. '}"
                f"Use list_assignable_users to see valid logins."
            )
            logger.warning(f"add_assignees {full_name}#{vi.issue_number}: {api_error}")

        return GitHubIssueToolOutput(
            operation='add_assignees',
            repository=full_name,
            issue=issue,
            api_error=api_error,
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _remove_assignees(self, vi: GitHubIssueRemoveAssigneesInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        self.client.check_write_allowed('remove_assignees')

        response = await self.client.call(
            self.client.gh.rest.issues.async_remove_assignees,
            vi.owner, vi.repo, vi.issue_number, data={'assignees': vi.assignees},
            context=f"remove_assignees {full_name}#{vi.issue_number}"
        )
        return GitHubIssueToolOutput(
            operation='remove_assignees',
            repository=full_name,
            issue=self._map_issue(response.json()),
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _search_issues(self, vi: GitHubIssueSearchInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        max_results = vi.max_results or 30

        # /search/issues takes a query string rather than a repo path, so the
        # repo qualifier is added here rather than being structural.
        query = self.client.scoped_search_query(full_name, vi.query)

        kwargs: Dict[str, Any] = {'q': query, 'per_page': min(max_results, 100)}
        if vi.sort:
            kwargs['sort'] = vi.sort
        if vi.order:
            kwargs['order'] = vi.order
        if vi.page:
            kwargs['page'] = vi.page

        response = await self.client.call(
            self.client.gh.rest.search.async_issues_and_pull_requests,
            context=f"search_issues {full_name}", **kwargs
        )

        raw = response.json() or {}
        issues = [self._map_issue(item) for item in raw.get('items', [])]
        if not vi.include_pull_requests:
            issues = [i for i in issues if not i.is_pull_request]

        returned = issues[:max_results]
        # total_count is GitHub's, counted before include_pull_requests filtering,
        # so it can legitimately exceed returned_count.
        truncated = bool(raw.get('incomplete_results')) \
            or (raw.get('total_count') or 0) > len(returned)

        return GitHubIssueToolOutput(
            operation='search_issues',
            repository=full_name,
            issues=returned,
            returned_count=len(returned),
            total_count=raw.get('total_count'),
            truncated=truncated,
            next_page=((vi.page or 1) + 1) if has_next_page(response) else None,
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _find_issues_by_body(
            self, vi: GitHubIssueFindByBodyInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        max_results = vi.max_results or 10
        max_pages = vi.max_pages or 5

        kwargs: Dict[str, Any] = {
            'state': vi.state or 'all',
            'sort': 'created',
            'direction': 'desc',
            'per_page': 100,
        }
        if vi.labels:
            kwargs['labels'] = ','.join(vi.labels)
        since = _parse_since(vi.since)
        if since:
            kwargs['since'] = since

        matches: List[GitHubIssue] = []
        seen: set = set()
        scanned = 0
        page = vi.page or 1
        complete = False
        response = None

        for _ in range(max_pages):
            kwargs['page'] = page
            response = await self.client.call(
                self.client.gh.rest.issues.async_list_for_repo,
                vi.owner, vi.repo,
                context=f"find_issues_by_body {full_name} page={page}", **kwargs
            )

            raw = response.json() or []

            for item in raw:
                number = item.get('number')
                # list_issues can hand back a page it already returned, so the
                # same issue can arrive twice. Dedupe by number, not position.
                if number in seen:
                    continue
                seen.add(number)

                if not vi.include_pull_requests and 'pull_request' in item:
                    continue

                scanned += 1
                # Match against the RAW body. _map_issue truncates at
                # max_body_chars, so scanning the projection would silently miss
                # a marker further down a long issue.
                if self._body_matches(item.get('body'), vi.contains, vi.match or 'line'):
                    mapped = self._map_issue(item)
                    if mapped:
                        matches.append(mapped)

            if len(matches) >= max_results:
                # Found enough. Absence is not in question, so `complete` is
                # about the scan reaching the end, which it did not need to.
                complete = True
                break

            if not has_next_page(response):
                # Reached the end of the matching issues: an empty result here
                # genuinely establishes absence.
                complete = True
                break

            page += 1

        if not complete:
            logger.warning(
                f"find_issues_by_body {full_name}: page budget ({max_pages}) exhausted "
                f"after scanning {scanned} issues -- absence is NOT established"
            )

        return GitHubIssueToolOutput(
            operation='find_issues_by_body',
            repository=full_name,
            issues=matches[:max_results],
            returned_count=len(matches[:max_results]),
            scanned=scanned,
            complete=complete,
            truncated=not complete,
            next_page=None if complete else page + 1,
            rate_limit_remaining=rate_limit_remaining(response)
        )

    @staticmethod
    def _body_matches(body: Optional[str], needle: str, mode: str) -> bool:
        """Whether an issue body carries the marker.

        'line' exists because marker conventions are line-anchored: a marker that
        appears mid-sentence in someone's prose is a false positive, and a false
        positive here suppresses a legitimate issue.
        """
        if not body:
            return False
        if mode == 'substring':
            return needle in body
        return any(line.strip() == needle for line in body.splitlines())

    async def _list_labels(self, vi: GitHubIssueListLabelsInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        max_results = vi.max_results or 100

        kwargs: Dict[str, Any] = {'per_page': min(max_results, 100)}
        if vi.page:
            kwargs['page'] = vi.page

        response = await self.client.call(
            self.client.gh.rest.issues.async_list_labels_for_repo,
            vi.owner, vi.repo, context=f"list_labels {full_name}", **kwargs
        )

        raw = response.json() or []
        labels = [GitHubLabel(name=l.get('name') or '',
                              description=l.get('description'),
                              color=l.get('color')) for l in raw]

        return GitHubIssueToolOutput(
            operation='list_labels',
            repository=full_name,
            labels=labels[:max_results],
            returned_count=len(labels[:max_results]),
            truncated=has_next_page(response),
            next_page=((vi.page or 1) + 1) if has_next_page(response) else None,
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _list_milestones(self, vi: GitHubIssueListMilestonesInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        max_results = vi.max_results or 30

        kwargs: Dict[str, Any] = {
            'state': vi.state or 'open',
            'per_page': min(max_results, 100),
        }
        if vi.page:
            kwargs['page'] = vi.page

        response = await self.client.call(
            self.client.gh.rest.issues.async_list_milestones,
            vi.owner, vi.repo, context=f"list_milestones {full_name}", **kwargs
        )

        raw = response.json() or []
        milestones = [GitHubMilestone(
            number=m.get('number'),
            title=m.get('title') or '',
            state=m.get('state'),
            description=m.get('description'),
            open_issues=m.get('open_issues'),
            closed_issues=m.get('closed_issues'),
            due_on=m.get('due_on'),
        ) for m in raw]

        return GitHubIssueToolOutput(
            operation='list_milestones',
            repository=full_name,
            milestones=milestones[:max_results],
            returned_count=len(milestones[:max_results]),
            truncated=has_next_page(response),
            next_page=((vi.page or 1) + 1) if has_next_page(response) else None,
            rate_limit_remaining=rate_limit_remaining(response)
        )

    async def _list_assignable_users(
            self, vi: GitHubIssueListAssignableUsersInput) -> GitHubIssueToolOutput:
        full_name = self.client.check_repo(vi.owner, vi.repo)
        max_results = vi.max_results or 50

        kwargs: Dict[str, Any] = {'per_page': min(max_results, 100)}
        if vi.page:
            kwargs['page'] = vi.page

        response = await self.client.call(
            self.client.gh.rest.issues.async_list_assignees,
            vi.owner, vi.repo, context=f"list_assignable_users {full_name}", **kwargs
        )

        raw = response.json() or []
        logins = [u.get('login') for u in raw if u.get('login')]

        return GitHubIssueToolOutput(
            operation='list_assignable_users',
            repository=full_name,
            assignable_users=logins[:max_results],
            returned_count=len(logins[:max_results]),
            truncated=has_next_page(response),
            next_page=((vi.page or 1) + 1) if has_next_page(response) else None,
            rate_limit_remaining=rate_limit_remaining(response)
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _repo_label_names(self, full_name: str, owner: str, repo: str) -> set:
        """Lowercased set of label names defined on the repository."""
        response = await self.client.call(
            self.client.gh.rest.issues.async_list_labels_for_repo,
            owner, repo, per_page=100,
            context=f"validate labels {full_name}"
        )
        return {(l.get('name') or '').lower() for l in (response.json() or [])}

    async def _issue_result(self, operation: str, full_name: str, owner: str,
                            repo: str, issue_number: int) -> GitHubIssueToolOutput:
        """Re-read the issue so label operations return the same shape as the rest."""
        response = await self.client.call(
            self.client.gh.rest.issues.async_get,
            owner, repo, issue_number, context=f"{operation} refresh {full_name}#{issue_number}"
        )
        return GitHubIssueToolOutput(
            operation=operation,
            repository=full_name,
            issue=self._map_issue(response.json()),
            rate_limit_remaining=rate_limit_remaining(response)
        )

    @staticmethod
    def _repo_label(validated_input: Any) -> Optional[str]:
        owner = getattr(validated_input, 'owner', None)
        repo = getattr(validated_input, 'repo', None)
        return f"{owner}/{repo}" if owner and repo else None

    def _truncate(self, text: Optional[str]) -> Tuple[Optional[str], bool]:
        """Trim long bodies -- raw GitHub bodies can be enormous."""
        if not text:
            return text, False
        limit = self.client.max_body_chars
        if len(text) <= limit:
            return text, False
        return text[:limit] + f"\n\n[truncated at {limit} characters]", True

    def _map_issue(self, data: Optional[dict]) -> Optional[GitHubIssue]:
        if not data:
            return None
        body, body_truncated = self._truncate(data.get('body'))
        milestone = data.get('milestone') or {}
        return GitHubIssue(
            number=data.get('number'),
            title=data.get('title') or '',
            state=data.get('state') or '',
            state_reason=data.get('state_reason'),
            body=body,
            body_truncated=body_truncated,
            html_url=data.get('html_url') or '',
            user=(data.get('user') or {}).get('login'),
            assignees=[a.get('login') for a in (data.get('assignees') or []) if a.get('login')],
            labels=[self._label_name(label) for label in (data.get('labels') or [])],
            milestone=milestone.get('title') if isinstance(milestone, dict) else None,
            comments=data.get('comments') or 0,
            created_at=data.get('created_at'),
            updated_at=data.get('updated_at'),
            closed_at=data.get('closed_at'),
            is_pull_request='pull_request' in data
        )

    @staticmethod
    def _label_name(label: Any) -> str:
        # GitHub returns labels as objects, but the schema also permits bare strings.
        if isinstance(label, dict):
            return label.get('name') or ''
        return str(label)

    def _map_comment(self, data: Optional[dict]) -> Optional[GitHubComment]:
        if not data:
            return None
        body, body_truncated = self._truncate(data.get('body'))
        return GitHubComment(
            id=data.get('id'),
            body=body,
            body_truncated=body_truncated,
            user=(data.get('user') or {}).get('login'),
            html_url=data.get('html_url'),
            created_at=data.get('created_at'),
            updated_at=data.get('updated_at')
        )

    @staticmethod
    def _log_output(output: GitHubIssueToolOutput) -> None:
        logger.info("=" * 80)
        logger.info(f"GITHUB ISSUE TOOL - {output.operation}")
        logger.info("=" * 80)
        logger.info(f"Repository: {output.repository}")

        if output.issue:
            logger.info(f"Issue #{output.issue.number}: [{output.issue.state}] {output.issue.title}")
            logger.info(f"  URL: {output.issue.html_url}")
            if output.issue.labels:
                logger.info(f"  Labels: {output.issue.labels}")
            if output.issue.assignees:
                logger.info(f"  Assignees: {output.issue.assignees}")

        if output.scanned is not None:
            logger.info(f"Scanned {output.scanned} issues, complete={output.complete}, "
                        f"matches={len(output.issues)}")

        if output.issues:
            logger.info(f"Issues returned: {len(output.issues)} (truncated={output.truncated})")
            for issue in output.issues:
                logger.info(f"  #{issue.number} [{issue.state}] {issue.title}")

        if output.comment:
            logger.info(f"Comment {output.comment.id} by {output.comment.user}")

        if output.comments:
            logger.info(f"Comments returned: {len(output.comments)}")

        if output.deleted_id:
            logger.info(f"Deleted id: {output.deleted_id}")

        logger.info(f"Rate limit remaining: {output.rate_limit_remaining}")
        logger.info("=" * 80)
