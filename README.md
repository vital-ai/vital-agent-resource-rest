# vital-agent-resource-rest

Tools for AI agents, behind one endpoint (`POST /tool`).

## The library: vital-agent-resource-tools

The GitHub tools are also a library, `vital_agent_resource_tools` in this repo (built by `pyproject.toml`,
published as `vital-agent-resource-tools`), and the service runs the same code through thin adapters
(`vital_agent_resource_app/tools/github/adapters.py`). See `vital_agent_resource_tools/README.md`. The other
tools move into it the same way when another caller needs them.

Tests: `tests/library_boundary_test.py` (the library's rules), `tests/github_pagination_test.py` and
`tests/github_idempotency_test.py` (offline, on the library), `tests/github_issue_tool_test.py` (live, through the
service), `tests/github_app_auth_test.py` (live, as a GitHub App), `./scripts/run_test_pipeline.sh` (all of it in
the container).


# aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin 924974635764.dkr.ecr.us-east-1.amazonaws.com

# docker buildx build --platform linux/arm64 -t vital-agent-resource-rest:latest .
# docker tag vital-agent-resource-rest:latest 924974635764.dkr.ecr.us-east-1.amazonaws.com/vital-agent-resource-rest:latest
# docker push 924974635764.dkr.ecr.us-east-1.amazonaws.com/vital-agent-resource-rest:latest

# aws --profile hadfield ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin 487727733121.dkr.ecr.us-east-1.amazonaws.com

# docker buildx build --platform linux/arm64 -t vital-agent-resource-rest:latest .
# docker tag vital-agent-resource-rest:latest 487727733121.dkr.ecr.us-east-1.amazonaws.com/vital-agent-resource-rest:latest
# docker push 487727733121.dkr.ecr.us-east-1.amazonaws.com/vital-agent-resource-rest:latest
