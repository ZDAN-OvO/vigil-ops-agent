import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from vigil_kb.eval.common import EvaluationError
from vigil_kb.eval.mcp_client import Clients, validate_search


@pytest.mark.parametrize("response_format", ["json", "sse", "failure"])
def test_streamable_http_handshake_tools_and_auth(hit_factory, response_format):
    hit = hit_factory()
    methods = []
    token = "fixture-owner-token"

    class Server(BaseHTTPRequestHandler):
        def log_message(self, _format, *_args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            auth = self.headers.get("Authorization")
            if auth != f"Bearer {token}":
                self.send_error(401 if auth is None else 403)
                return
            method = body["method"]
            methods.append(method)
            if "id" not in body:
                self.send_response(202)
                self.end_headers()
                return
            if method == "initialize":
                result = {
                    "protocolVersion": body["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "vigil-kb-fixture", "version": "1"},
                }
            elif method == "tools/list":
                result = {
                    "tools": [
                        {"name": "knowledge_search", "inputSchema": {"type": "object"}},
                        {"name": "knowledge_get_chunk", "inputSchema": {"type": "object"}},
                    ]
                }
            elif response_format == "failure":
                self.send_error(500)
                return
            else:
                name = body["params"]["name"]
                payload = {"status": "ok", "hits": [hit]}
                if name == "knowledge_get_chunk":
                    payload = {"status": "ok", "chunk": hit}
                result = {"content": [{"type": "text", "text": json.dumps(payload)}]}
                if response_format != "sse":
                    result["structuredContent"] = payload
                methods.append((name, body["params"]["arguments"]))
            data = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
            mime = "application/json"
            if response_format == "sse":
                data = b"event: message\ndata: " + data + b"\n\n"
                mime = "text/event-stream"
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    async def exercise(host, port):
        clients = Clients(f"http://{host}:{port}/mcp", {"md": token}, 3)
        assert await clients.auth_status(None) == 401
        assert await clients.auth_status("fixture-invalid-token") == 403
        async with clients.connect("md") as client:
            assert validate_search(await client.search("canary", top_k=5), 5) == [hit]
            assert await client.chunk(hit["chunk_id"]) == {"status": "ok", "chunk": hit}

    with ThreadingHTTPServer(("127.0.0.1", 0), Server) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            if response_format == "failure":
                with pytest.raises(EvaluationError, match="HTTP 500"):
                    asyncio.run(exercise(*server.server_address))
                assert methods.count("tools/call") == 1
            else:
                asyncio.run(exercise(*server.server_address))
                assert methods[:2] == ["initialize", "notifications/initialized"]
                assert ("knowledge_search", {"query": "canary", "top_k": 5}) in methods
                assert ("knowledge_get_chunk", {"chunk_id": hit["chunk_id"]}) in methods
        finally:
            server.shutdown()
            worker.join()
