"""vital-agent-resource-tools: the tools of vital-agent-resource-rest as an importable library.

The service (vital_agent_resource_app) runs the same code behind its /tool endpoint.
Rules (vital-collab planning 76 §5): nothing here imports the service,
FastAPI or the service's config loader; configuration and clients are passed in, never
read from the environment; each tool's dependencies are an optional extra.
"""

__version__ = "0.1.1"
