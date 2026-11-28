"""The service's GitHub tools: thin adapters over the library (vital_agent_resource_tools.github).

Each adapter maps a /tool request to the library tool's run() and wraps the output in a
ToolResponse, so /tool's request and response JSON are unchanged. All GitHub behaviour
(the allowlist, the gates, pagination, idempotency) lives in the library.
"""

import time
from typing import Any, Callable, Dict, List, Optional

from vital_agent_resource_app.tools.abstract_tool import AbstractTool
from vital_agent_resource_app.tools.tool_request import ToolRequest
from vital_agent_resource_app.tools.tool_response import ToolResponse
from vital_agent_resource_tools.github.github_client import GitHubClient
from vital_agent_resource_tools.github.github_actions_tool import GitHubActionsTool as _Actions
from vital_agent_resource_tools.github.github_code_tool import GitHubCodeTool as _Code
from vital_agent_resource_tools.github.github_issue_tool import GitHubIssueTool as _Issues
from vital_agent_resource_tools.github.github_pr_tool import GitHubPRTool as _PRs
from vital_agent_resource_tools.github.github_repo_tool import GitHubRepoTool as _Repo


class _LibraryToolAdapter(AbstractTool):
    impl_class: Any = None

    def __init__(self, config: dict, client: GitHubClient, **kwargs: Any):
        super().__init__(config or {})
        self.impl = self.impl_class(config or {}, client, **kwargs)

    @property
    def client(self) -> GitHubClient:
        return self.impl.client

    def get_examples(self) -> List[Dict[str, Any]]:
        return self.impl.get_examples()

    async def handle_tool_request(self, tool_request: ToolRequest) -> ToolResponse:
        start_time = time.time()
        try:
            output = await self.impl.run(tool_request.tool_input)
            return self._create_success_response(output.model_dump(), start_time)
        except Exception as e:
            # Unsupported input types and unexpected failures; the library has logged them.
            return self._create_error_response(str(e), start_time)


class GitHubIssueTool(_LibraryToolAdapter):
    impl_class = _Issues

    def __init__(self, config: dict, client: GitHubClient,
                 redis_provider: Optional[Callable[[], Any]] = None):
        super().__init__(config, client, redis_provider=redis_provider)


class GitHubPRTool(_LibraryToolAdapter):
    impl_class = _PRs


class GitHubActionsTool(_LibraryToolAdapter):
    impl_class = _Actions


class GitHubRepoTool(_LibraryToolAdapter):
    impl_class = _Repo


class GitHubCodeTool(_LibraryToolAdapter):
    impl_class = _Code
