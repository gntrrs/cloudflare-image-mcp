import os
import socket

import httpx
import pytest


@pytest.fixture(autouse=True)
def offline_and_clean_environment(monkeypatch):
    for key in list(os.environ):
        if key.startswith("CLOUDFLARE_IMAGE_MCP_") or key in {
            "CLOUDFLARE_CREDENTIALS_PATH", "CLOUDFLARE_ENV_FILE",
        }:
            monkeypatch.delenv(key)
    monkeypatch.setenv("CLOUDFLARE_CREDENTIALS_PATH", "/nonexistent/cloudflare-mcp-test.env")

    async def no_http(*args, **kwargs):
        pytest.fail("Tests must use MockTransport or a local fixture, never a real HTTP connection")

    def no_dns(*args, **kwargs):
        pytest.fail("Unexpected DNS query")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_http)
    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
