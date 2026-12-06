# vital-agent-resource-tools

The tools of [vital-agent-resource-rest](https://github.com/vital-ai/vital-agent-resource-rest) as a
library. The service runs the same code behind its `/tool` endpoint; anything else can import it.

```
pip install "vital-agent-resource-tools[github]"
```

## GitHub

Five tools, split by authority. Construct only the ones a caller should have:

| Tool | Authority |
|---|---|
| `GitHubIssueTool` | Reads, and issue writes (create, update, close, comments, labels, assignees) |
| `GitHubPRTool` | Reads, and pull request metadata writes; merging behind `allow_pr_merge` |
| `GitHubActionsTool` | Reads, and CI control; dispatch behind `allow_workflow_dispatch` |
| `GitHubRepoTool` | Reads only |
| `GitHubCodeTool` | Changes code (branches, `write_file`, `write_files`), behind `allow_content_writes` |

```python
from vital_agent_resource_tools.github.github_client import GitHubClient
from vital_agent_resource_tools.github.github_issue_tool import GitHubIssueTool
from vital_agent_resource_tools.github.issue_models import GitHubIssueCreateInput

client = GitHubClient({
    # a GitHub App installation (preferred), or "pat": "..."
    "app_id": "123", "installation_id": "456", "app_private_key": pem_text,
    "allowed_repos": "my-org/my-repo",      # required: unset or empty denies everything
    "env": "PROD",                          # the idempotency namespace; None means DEV
    "idempotency_enabled": "true",
})
issues = GitHubIssueTool({}, client, redis_provider=lambda: my_redis)   # plain Redis or RedisCluster
out = await issues.run(GitHubIssueCreateInput(
    operation="create_issue", owner="my-org", repo="my-repo",
    title="...", body="...", idempotency_key="alarm:turn-errors:prod:2026-12-14"))
if out.api_error:
    ...   # expected failures come back as output, not exceptions
```

- **Allowlist:** fail-closed; search queries can't escape it with `repo:`, `org:` or `user:`.
- **Gates:** `allow_writes` (on by default), `allow_content_writes`, `allow_default_branch_writes`,
  `allow_pr_merge`, `allow_workflow_dispatch` (off by default). Deleting or force-updating a default branch is
  refused outright.
- **Idempotent `create_issue`:** with an `idempotency_key` and `idempotency_enabled`, a reservation in Redis
  (`SET NX PX`) plus a hidden marker in the body, so a retried or replayed request doesn't file twice, even
  across a crash between the reservation and the create (`vital_agent_resource_tools/idempotency.py`).
- **Errors:** GitHub's expected failures (config, allowlist, gates, API errors, rate limits) are returned as
  output with `api_error` set; an input of the wrong type raises `UnsupportedInputError`.

## Agents' tools: search, weather, maps, rates

Async clients to outside services, for agents' tool calls run in Lambda functions (planning_chat.ai 20 in
vital-collab). Each takes its config and, optionally, an `httpx.AsyncClient` and a circuit breaker; each returns an
output with `error` set on an expected failure, and a `cost` (provider, SKU, units) for the caller to price.

```
pip install "vital-agent-resource-tools[agent-tools]"     # or [search], [weather], [maps], [rates]
```

| Module | Provider | Calls |
|---|---|---|
| `search.SerperSearch` | Serper (Google results) | `search(SearchInput)`: web or news, recency, country, language |
| `weather.OpenMeteo` | Open-Meteo (customer hosts with an `api_key`, free hosts without) | `geocode(name, country, language)`, `forecast(WeatherInput)` in metric or imperial |
| `maps.GoogleMaps` | Places API (New), Routes API | `find_places(FindPlacesInput)`, `place_details(place_id)`, `directions(DirectionsInput)` |
| `rates.EcbRates` | ECB daily reference rates | `convert(amount, from, to)`, cached in memory |

```python
from vital_agent_resource_tools.search import SerperSearch, SearchInput

search = SerperSearch({"api_key": key})
out = await search.search(SearchInput(query="ferry times Lisbon", country="pt", language="en"))
if out.error:
    ...                                   # timeouts, 5xx and 429 are retryable; the breaker skips a provider that's down
```

- **Shared behaviour** (`http.py`): a timeout per call, one retry on a timeout, a connection error or a 5xx, no retry
  on a 4xx or 429, and a breaker per provider (3 failures in a minute open it for 5 minutes). Logs carry the provider,
  status and time only, never a query, place or result.
- **Google's field masks** are constants, since they set the price tier; each call reports its SKU. Places content
  may not be stored beyond the place ID.
- Tests: `tests/agent_tools_library_test.py` (offline, httpx's mock transport).

## Rules for the library

Nothing in it imports the service, FastAPI or the service's config loader; it reads no environment variables
(configuration and clients are passed in); each tool's dependencies are an optional extra. `tests/library_boundary_test.py`
checks these.
