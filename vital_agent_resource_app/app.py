import asyncio
import logging
import uuid
from typing import Optional, List, Union, Dict
import time
from dataclasses import dataclass, field
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Depends, status
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
import asyncio
import signal
import sys
import os

# Configure VitalAgentContainerLogger
logger = logging.getLogger("VitalAgentContainerLogger")
logger.setLevel(logging.INFO)

# Add console handler if not already present
if not logger.handlers:
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    formatter = logging.Formatter('%(levelname)s:%(name)s:%(message)s')
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)
    logger.propagate = False

from vital_llm_cluster_mgr.vital_llm_cluster_mgr import VitalLLMClusterMgr
from vital_llm_cluster_mgr.vllm_interface import with_cancellation, ErrorResponse, CompletionResponse

from vital_agent_resource_app.llm_endpoint.llm_endpoint import LLMEndpoint
from vital_agent_resource_app.tools.amazon_shopping.amazon_product_search_tool import AmazonProductSearchTool
from vital_agent_resource_app.tools.google_address_validation.google_address_validation_tool import GoogleAddressValidationTool
from vital_agent_resource_app.tools.place_search.place_search_tool import PlaceSearchTool
from vital_agent_resource_app.tools.tool_request import ToolRequest
from vital_agent_resource_app.tools.tool_response import ToolResponse
from vital_agent_resource_app.tools.tool_name_enum import ToolName

# Import all tool models to ensure they appear in FastAPI docs
from vital_agent_resource_app.tools.google_address_validation.models import (
    AddressValidationInput, AddressValidationOutput, AddressValidationResult, AddressComponent
)
from vital_agent_resource_app.tools.place_search.models import (
    PlaceSearchInput, PlaceSearchOutput, PlaceDetails
)
from vital_agent_resource_app.tools.weather.models import (
    WeatherInput, WeatherOutput, WeatherData
)
from vital_agent_resource_app.tools.web_search.models import (
    WebSearchInput, WebSearchOutput, WebSearchResult
)
from vital_agent_resource_app.tools.serper_web_search.models import (
    SerperWebSearchInput, SerperWebSearchOutput
)
from vital_agent_resource_app.tools.send_message.models import (
    LoopLookupSingleInput, LoopLookupBulkInput, LoopLookupStatusInput,
    LoopLookupSingleOutput, LoopLookupBulkOutput, LoopLookupStatusOutput,
    LoopLookupInput, LoopLookupOutput,
    LoopMessageSingleInput, LoopMessageGroupInput, LoopMessageAudioInput,
    LoopMessageReactionInput, LoopMessageStatusInput,
    LoopMessageSingleOutput, LoopMessageGroupOutput, LoopMessageStatusOutput,
    LoopMessageInput, LoopMessageOutput
)
from vital_agent_resource_app.tools.send_email.models import (
    EmailInput, EmailOutput
)
from vital_agent_resource_tools.github.issue_models import (
    GitHubIssueToolInput, GitHubIssueToolOutput
)
from vital_agent_resource_tools.github.pr_models import (
    GitHubPRToolInput, GitHubPRToolOutput
)
from vital_agent_resource_tools.github.actions_models import (
    GitHubActionsToolInput, GitHubActionsToolOutput
)
from vital_agent_resource_tools.github.repo_models import (
    GitHubRepoToolInput, GitHubRepoToolOutput
)
from vital_agent_resource_tools.github.code_models import (
    GitHubCodeToolInput, GitHubCodeToolOutput
)
from vital_agent_resource_app.tools.weather.weather_tool import WeatherTool
from vital_agent_resource_app.tools.web_search.google_web_search_tool import GoogleWebSearchTool
from vital_agent_resource_app.tools.serper_web_search.serper_web_search_tool import SerperWebSearchTool
from vital_agent_resource_app.tools.send_message.loop_lookup_tool import LoopLookupTool
from vital_agent_resource_app.tools.send_message.send_loop_message_tool import LoopMessageTool
from vital_agent_resource_app.tools.send_email.send_email_tool import SendEmailTool
from vital_agent_resource_tools.github.github_client import GitHubClient
from vital_agent_resource_app.tools.github.adapters import GitHubIssueTool
from vital_agent_resource_app.tools.github.adapters import GitHubPRTool
from vital_agent_resource_app.tools.github.adapters import GitHubActionsTool
from vital_agent_resource_app.tools.github.adapters import GitHubRepoTool
from vital_agent_resource_app.tools.github.adapters import GitHubCodeTool

# Import model modules to register tools
from vital_agent_resource_app.tools.google_address_validation import models as address_models
from vital_agent_resource_app.tools.place_search import models as place_models
from vital_agent_resource_app.tools.weather import models as weather_models
from vital_agent_resource_app.tools.web_search import models as web_search_models
from vital_agent_resource_app.tools.serper_web_search import models as serper_web_search_models
from vital_agent_resource_app.tools.send_message import models as loop_lookup_models
from vital_agent_resource_app.utils.env_config import EnvConfigLoader
from vital_agent_resource_app.services import redis_client
import functools
from contextlib import asynccontextmanager
from pydantic import BaseModel, ConfigDict, Field, model_validator
from fastapi.responses import JSONResponse, Response, StreamingResponse
# Create and populate tool registry
from vital_agent_resource_app.tools.tool_registry import ToolRegistry

# Import authentication components
from vital_agent_resource_app.auth.dependencies import get_current_user_dependency
from vital_agent_resource_app.data_models.auth_models import AuthenticatedUser
from vital_agent_resource_app.auth.middleware import JWTAuthenticationMiddleware



def get_tool_by_id(config_dict, tool_id):
    tools = config_dict.get('vital_agent_resource_app', {}).get('tools', [])
    for tool in tools:
        if tool.get('tool_id') == tool_id:
            return tool
    return None


config = EnvConfigLoader.load_config()

weather_config = get_tool_by_id(config, 'weather_tool')

place_search_config = get_tool_by_id(config, 'place_search_tool')

# amazon_product_search_config = get_tool_by_id(config, 'amazon_product_search_tool')

google_web_search_config = get_tool_by_id(config, 'google_web_search_tool')

google_address_validation_config = get_tool_by_id(config, 'google_address_validation_tool')

loop_lookup_config = get_tool_by_id(config, 'loop_lookup_tool')

loop_message_config = get_tool_by_id(config, 'loop_message_tool')

send_email_config = get_tool_by_id(config, 'send_email_tool')

serper_web_search_config = get_tool_by_id(config, 'serper_web_search_tool')

# Shared credential block for all github_* tools. There is deliberately no tool
# registered under the name 'github_tool' -- it is one PAT and one repo
# allowlist shared by the issue/PR/actions tools.
github_config = dict(get_tool_by_id(config, 'github_tool') or {})
# The library reads no environment variables: the idempotency namespace comes from here.
github_config.setdefault('env', EnvConfigLoader.get_env())
github_client = GitHubClient(github_config)


# Instantiate tool registry
tool_registry = ToolRegistry()

# Add tools to registry with their models and instances
tool_registry.add_tool(
    tool_name=ToolName.weather_tool.value,
    input_model=WeatherInput,
    output_model=WeatherOutput,
    tool_instance=WeatherTool(weather_config)
)

tool_registry.add_tool(
    tool_name=ToolName.place_search_tool.value, 
    input_model=PlaceSearchInput,
    output_model=PlaceSearchOutput,
    tool_instance=PlaceSearchTool(place_search_config)
)

tool_registry.add_tool(
    tool_name=ToolName.google_address_validation_tool.value,
    input_model=AddressValidationInput,
    output_model=AddressValidationOutput,
    tool_instance=GoogleAddressValidationTool(google_address_validation_config)
)

tool_registry.add_tool(
    tool_name=ToolName.google_web_search_tool.value,
    input_model=WebSearchInput,
    output_model=WebSearchOutput,
    tool_instance=GoogleWebSearchTool(google_web_search_config)
)

tool_registry.add_tool(
    tool_name=ToolName.serper_web_search_tool.value,
    input_model=SerperWebSearchInput,
    output_model=SerperWebSearchOutput,
    tool_instance=SerperWebSearchTool(serper_web_search_config)
)

tool_registry.add_tool(
    tool_name=ToolName.github_issue_tool.value,
    input_model=GitHubIssueToolInput,
    output_model=GitHubIssueToolOutput,
    tool_instance=GitHubIssueTool(github_config, github_client, redis_provider=redis_client.get_redis)
)

tool_registry.add_tool(
    tool_name=ToolName.github_pr_tool.value,
    input_model=GitHubPRToolInput,
    output_model=GitHubPRToolOutput,
    tool_instance=GitHubPRTool(github_config, github_client)
)

tool_registry.add_tool(
    tool_name=ToolName.github_actions_tool.value,
    input_model=GitHubActionsToolInput,
    output_model=GitHubActionsToolOutput,
    tool_instance=GitHubActionsTool(github_config, github_client)
)

tool_registry.add_tool(
    tool_name=ToolName.github_repo_tool.value,
    input_model=GitHubRepoToolInput,
    output_model=GitHubRepoToolOutput,
    tool_instance=GitHubRepoTool(github_config, github_client)
)

# Separate from github_repo_tool by authority, not resource: every operation in
# this tool changes code, so whether an agent may change code is decided by
# whether this tool is registered for it.
tool_registry.add_tool(
    tool_name=ToolName.github_code_tool.value,
    input_model=GitHubCodeToolInput,
    output_model=GitHubCodeToolOutput,
    tool_instance=GitHubCodeTool(github_config, github_client)
)

tool_registry.add_tool(
    tool_name=ToolName.loop_lookup_tool.value,
    input_model=LoopLookupInput,
    output_model=LoopLookupOutput,
    tool_instance=LoopLookupTool(loop_lookup_config)
)

tool_registry.add_tool(
    tool_name=ToolName.loop_message_tool.value,
    input_model=LoopMessageInput,
    output_model=LoopMessageOutput,
    tool_instance=LoopMessageTool(loop_message_config)
)

tool_registry.add_tool(
    tool_name=ToolName.send_email_tool.value,
    input_model=EmailInput,
    output_model=EmailOutput,
    tool_instance=SendEmailTool(send_email_config)
)

# --- Shared MemoryDB service -------------------------------------------------
# Global, not tool-scoped: the connection is configured once under
# {ENV}__MEMORYDB__* and any tool opts in. Connecting needs an await, so it
# happens in lifespan rather than at import time like everything else here.
@asynccontextmanager
async def lifespan(_app: FastAPI):
    from vital_agent_resource_app.services import redis_client

    cfg = config.get('vital_agent_resource_app', {}).get('memorydb', {})
    redis_client.init_redis(cfg)
    if cfg.get('url'):
        # Report reachability at startup rather than letting the first request
        # discover it. Never fatal: tools that do not use the service must keep
        # working, and those that do decide their own fail-open/closed policy.
        reachable = await redis_client.ping()
        logger.info(f"MemoryDB: {'PING OK' if reachable else 'UNREACHABLE - '
                    'features depending on it will report a degraded guard'}")

    try:
        yield
    finally:
        await redis_client.close_redis()


app = FastAPI(lifespan=lifespan)

# Add JWT authentication middleware
app.add_middleware(JWTAuthenticationMiddleware)


app_config = config.get('vital_agent_resource_app', {})

runpod_config = app_config.get('runpod', {})

runpod_api_key = runpod_config.get('runpod_api_key') or None

# RunPod is optional. Without a key the cluster manager is not built at all:
# constructing it calls RunPod immediately (logging "Error getting running pods"
# on every startup) and starts a thread that polls RunPod every 5 minutes for
# nothing. /v1/completions then reports that LLM serving is not configured.
if runpod_api_key:
    logger.info("RunPod: API key configured; starting cluster manager")
    cluster_mgr = VitalLLMClusterMgr(runpod_api_key=runpod_api_key)
else:
    logger.info("RunPod: not configured; cluster manager not started, "
                "/v1/completions will report LLM serving is not configured")
    cluster_mgr = None

# for direct use of the LLMs via the public api
# the path should be:
# public API (ALB) -->
# gateway (ECS/kong) -->
# agent-rest-resource (ALB) -->
# agent-rest-resource (ECS + cluster-mgr) -->
# vital-llm-reasoner-server (runpod)

# the agent-rest-resource (ALB) could
# potentially be replaced with AWS ECS Service Discovery (Cloud Map)
# since that is meant to be a simple round-robin lookup
# or lua could look up the IP addresses of the tasks on the cluster
# but that may not be simple
# need to check how much the service discovery stays current upon changes
# as the ALB can be self-corrective on failures, so that might be more stable anyway

# dns method doesn't seem to work as it doesn't do round-robin due to caching
# not sure how lua can access the ecs info via epi

# cluster manager moved into tool service which has an ALB, so using that for now

# define endpoint-test.apivitalai.com to use for testing

# an agent calling tools would call the same, but originating
# from the container associated with the agent and
# the JWT would be used for authorization

# an agent calling the LLMs would call the same path also
# however the endpoint would be slightly different so that the JWT
# can be used for authorization instead of the API Key

# the gateway sends usage data for logging, analysis, and billing
# so everything is routed through it

# activity occurring within the vLLM that should be captured for usage
# should send rest request via the same path to the "usage" tool
# enabling the gateway to capture it, with the usage tool just logging
# this accounts for python code execution within the vLLM having
# a usage call to capture that activity

# previously the plan was for the gateway to directly communicate with the vLLM servers
# but it may be easier to embed the cluster manager here and use this as the proxy
# rather than try to have the gateway lua plugin make that decision.


@app.get("/health")
async def health_check():
    return {"status": "ok"}


# this acts as a proxy, and re-uses the headers on the request
@app.post("/v1/completions")
@with_cancellation
async def handle_completions_request(
    raw_request: Request,
    current_user: AuthenticatedUser = Depends(get_current_user_dependency)
):
    """LLM completions endpoint with JWT authentication"""
    global cluster_mgr

    # Log the authenticated request
    logger.info(f"LLM completion request from user: {current_user.user_id}")

    generator = await LLMEndpoint.handle_llm_request(cluster_mgr, raw_request)

    if isinstance(generator, ErrorResponse):
        return JSONResponse(content=generator.model_dump(),
                            status_code=generator.code)
    elif isinstance(generator, CompletionResponse):
        return JSONResponse(content=generator.model_dump())

    return StreamingResponse(content=generator, media_type="text/event-stream")


# enforce access via JWT
# TODO endpoint for warming up an instance of particular type/model/size/gpu type
# such as A100 for the R1-Qwen Model with 48GB


# enforce access via JWT
# TODO add endpoint for shutting down instance(s) that aren't needed

# enforce with JWT
# get list of current instances running


# enforce with JWT
# admin calls to get list of tools


# this should enforce access by checking the JWT
@app.post("/tool", response_model=ToolResponse, tags=["Tools"])
async def handle_tool_request(
    request: ToolRequest,
    current_user: AuthenticatedUser = Depends(get_current_user_dependency)
):
    import time
    start_time = time.time()
    
    try:
        # Log the authenticated tool request
        logger.info(f"Tool request from user: {current_user.user_id}, tool: {request.tool}")
        
        # Extract tool name and tool_input from request
        tool_name = request.tool
        validated_input = request.tool_input  # Already validated by Pydantic
        
        tool_instance = tool_registry.get_tool_instance(tool_name)
        if not tool_instance:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_name}' not found")
        
        # Create ToolRequest with validated input
        tool_request = ToolRequest(
            tool=tool_name,
            request_id=request.request_id,
            timeout=request.timeout,
            tool_input=validated_input
        )
        
        # Execute tool — all tools are async
        response = await tool_instance.handle_tool_request(tool_request)
        
        # Calculate duration
        duration_ms = int((time.time() - start_time) * 1000)
        
        # Update response with duration if not already set
        if hasattr(response, 'duration_ms') and response.duration_ms == 0:
            response.duration_ms = duration_ms
        
        return JSONResponse(content=response.to_dict())
        
    except HTTPException:
        raise
    except Exception as e:
        duration_ms = int((time.time() - start_time) * 1000)
        error_response = ToolResponse.create_error(str(e), duration_ms)
        return JSONResponse(content=error_response.to_dict(), status_code=500)


if __name__ == "__main__":

    logging.basicConfig(level=logging.INFO)

    logger = logging.getLogger()
    logger.setLevel(logging.INFO)

    uvicorn.run(app, host="0.0.0.0", port=8008)

