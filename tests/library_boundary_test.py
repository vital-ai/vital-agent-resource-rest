#!/usr/bin/env python3
"""The library's rules (vital_agent_resource_tools/__init__.py), checked from its source.

Offline. Fails if anything in vital_agent_resource_tools imports the service, FastAPI or
the service's config loader, reads the environment, or uses a synchronous HTTP client;
and checks the library imports in a fresh interpreter with the service's package
blocked, so a hidden dependency on it shows up.

Run:  <conda>/bin/python tests/library_boundary_test.py
"""

import ast
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
LIB = ROOT / "vital_agent_resource_tools"
FORBIDDEN_MODULES = ("vital_agent_resource_app", "fastapi", "starlette", "uvicorn", "dotenv",
                     "requests", "googlemaps")      # the last two: synchronous HTTP clients
PASSED, FAILED = [], []


def check(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else f"{name}: {detail}")
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f" -- {detail}"))


def imports_of(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield a.name, node.lineno
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            yield node.module, node.lineno


def env_reads(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "os" \
                and node.attr in ("getenv", "environ", "putenv"):
            yield node.lineno


def main():
    files = sorted(LIB.rglob("*.py"))
    print(f"\n1. Source rules ({len(files)} files)")
    check("the library has source files", bool(files), str(LIB))
    bad_imports, bad_env = [], []
    for f in files:
        tree = ast.parse(f.read_text(), str(f))
        rel = f.relative_to(ROOT)
        for mod, line in imports_of(tree):
            if mod.split(".")[0] in FORBIDDEN_MODULES:
                bad_imports.append(f"{rel}:{line} imports {mod}")
        bad_env += [f"{rel}:{line}" for line in env_reads(tree)]
    check("no import of the service, FastAPI, the config loader or a synchronous HTTP client",
          not bad_imports, "; ".join(bad_imports))
    check("no environment reads (configuration is passed in)", not bad_env, "; ".join(bad_env))

    print("\n2. Imports with the service's package blocked")
    code = (
        f"import sys, importlib.abc\nsys.path.insert(0, {str(ROOT)!r})\n"
        "class Block(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, name, path, target=None):\n"
        "        if name.split('.')[0] in ('vital_agent_resource_app', 'fastapi'):\n"
        "            raise ImportError('blocked: ' + name)\n"
        "sys.meta_path.insert(0, Block())\n"
        "import vital_agent_resource_tools, vital_agent_resource_tools.idempotency\n"
        "from vital_agent_resource_tools.github import (github_client, github_issue_tool, github_pr_tool,\n"
        "    github_actions_tool, github_repo_tool, github_code_tool)\n"
        "from vital_agent_resource_tools import http, search, weather, maps, rates, agent_tools\n"
        "print('ok')\n"
    )
    r = subprocess.run([sys.executable, "-I", "-c", code], cwd="/", capture_output=True, text=True)
    check("every library module imports without the service", r.returncode == 0 and "ok" in r.stdout,
          (r.stderr or r.stdout).strip()[-300:])

    print(f"\n{'=' * 60}\nPassed: {len(PASSED)}   Failed: {len(FAILED)}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
