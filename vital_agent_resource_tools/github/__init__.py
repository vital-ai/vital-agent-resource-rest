"""GitHub tools, split by authority: issues, pull requests, Actions, repository reads, code writes.

Each tool is built from a config dict and a shared GitHubClient, and run() takes one
operation's input model and returns the tool's output model:

    client = GitHubClient({"app_id": ..., "installation_id": ..., "app_private_key": ...,
                           "allowed_repos": "vital-ai/vital-ai-sandbox"})
    issues = GitHubIssueTool({}, client, redis_provider=lambda: my_redis)
    out = await issues.run(GitHubIssueCreateInput(operation="create_issue", owner="vital-ai",
                                                  repo="vital-ai-sandbox", title="..."))

Construct only the tools a caller should have: the authority is the import.
"""
