"""The program as it is run: a kubeconfig, an API server that answers over HTTP, the command and the MCP server."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from test_checks_workloads import RS, pod


@pytest.fixture
def cluster(tmp_path):
    import time

    from test_checks_workloads import NOW
    from sniffdog_check.times import ts

    asked, shift = [], time.time() - NOW
    sick = pod("checkout-7d6ddbf4f9-a", looping=True)
    finished = sick["status"]["containerStatuses"][0]["lastState"]["terminated"]
    finished["finishedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts(finished["finishedAt"]) + shift))

    class Server(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append((self.command, self.path, self.headers.get("Authorization")))
            body = {"gitVersion": "v1.33.2"} if self.path == "/version" else {
                "items": [sick] if self.path.startswith("/api/v1/pods") else [RS] if self.path.startswith("/apis/apps/v1/replicasets") else []}
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = tmp_path / "config"
    config.write_text(json.dumps({
        "apiVersion": "v1", "kind": "Config", "current-context": "dev",
        "clusters": [{"name": "c", "cluster": {"server": f"http://127.0.0.1:{server.server_port}"}}],
        "users": [{"name": "u", "user": {"token": "t0ken"}}],
        "contexts": [{"name": "dev", "context": {"cluster": "c", "user": "u", "namespace": "shop"}}]}), encoding="utf-8")
    env = {**os.environ, "KUBECONFIG": str(config), "NO_PROXY": "127.0.0.1", "PYTHONIOENCODING": "utf-8"}
    env.pop("SNIFFDOG_CHECK_PROMETHEUS_URL", None)
    yield env, asked
    server.shutdown()


def test_the_command(cluster):
    env, asked = cluster
    r = subprocess.run([sys.executable, "-m", "sniffdog_check", "--fail-on", "broken"], env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 1, r.stderr
    assert r.stdout.startswith("dev: ") and "BROKEN  shop/checkout: 1 pod of 1 runs out of memory" in r.stdout
    assert {method for method, _, _ in asked} == {"GET"} and {login for _, _, login in asked} == {"Bearer t0ken"}
    assert "t0ken" not in r.stdout + r.stderr


def test_a_context_that_is_not_there(cluster):
    r = subprocess.run([sys.executable, "-m", "sniffdog_check", "--context", "prod"], env=cluster[0], capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "There is no cluster to look at" in r.stderr


def test_an_agent_over_mcp(cluster):
    import anyio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def ask():
        async with stdio_client(StdioServerParameters(command=sys.executable, args=["-m", "sniffdog_check", "mcp"], env=cluster[0])) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                return tools, (await session.call_tool("check_cluster", {"area": "workloads"})).content[0].text

    tools, said = anyio.run(ask)
    assert [t.name for t in tools] == ["check_cluster"] and tools[0].annotations.readOnlyHint
    assert json.loads(said)["findings"][0]["check"] == "containers_keep_dying"
