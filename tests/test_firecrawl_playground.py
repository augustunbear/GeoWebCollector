"""Check the dedicated Playground endpoint's readiness and consent gates."""
import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import httpx
import pytest

from geowebcollector.acquisition import FirecrawlConfig
from geowebcollector.playground import Handler
from geowebcollector.playground_acquisition import FirecrawlPlayground


@pytest.mark.parametrize("configured", [False, True])
def test_firecrawl_playground_requires_local_origin_and_explicit_consent(configured):
    calls = []

    async def resolver(host):
        return ["93.184.215.14"]

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"success": True, "data": {
            "markdown": "<script>untrusted</script>",
            "metadata": {"url": "https://example.org/", "title": "Mock"},
        }})

    config = FirecrawlConfig(
        enabled=configured, api_key="mock-private-key", daily_budget=2,
        cloud_no_overage=True, cloud_target_limits_accepted=True,
    )
    service = FirecrawlPlayground(config, transport=httpx.MockTransport(respond), resolver=resolver)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.firecrawl = service
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"

    def request(method, path, payload=None, source=origin):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if source is not None:
            headers["Origin"] = source
        try:
            body = json.dumps(payload) if payload is not None else None
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    params = {"operation": "scrape", "urls": ["https://example.org/"],
              "purpose": "check", "authorized": False}
    try:
        assert b'href="/firecrawl"' in request("GET", "/")[1]
        assert b"firecrawl-form" in request("GET", "/firecrawl")[1]
        status, body = request("GET", "/api/firecrawl")
        assert status == 200 and b"mock-private-key" not in body
        assert json.loads(body)["status"] == ("ok" if configured else "disabled")
        assert request("POST", "/api/firecrawl", params, source=None)[0] == 403
        assert request("POST", "/api/firecrawl", params, source="https://elsewhere.test")[0] == 403
        assert request("POST", "/api/firecrawl", params)[0] == 403
        assert request("POST", "/api/firecrawl", {**params, "authorized": "true"})[0] == 400
        assert calls == []

        status, body = request("POST", "/api/firecrawl", {**params, "authorized": True})
        if configured:
            result = json.loads(body)
            assert status == 200 and result["result"]["status"] == "ok"
            assert result["result"]["data"]["pages"][0]["markdown"] == "<script>untrusted</script>"
            assert result["result"]["data"]["usage"]["requests"] == 1
            assert len(calls) == 1
        else:
            assert status == 409 and calls == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        service.close()
