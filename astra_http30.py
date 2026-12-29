"""Local authenticated Streamable HTTP for Astra. Run using the private Python with -I."""
from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
import secrets
import site
import sys

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = 18741
URL = f"http://{HOST}:{PORT}/mcp"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "deps_mcp30") not in sys.path:
    site.addsitedir(str(ROOT / "deps_mcp30"))


def read_token():
    """Windows DPAPI, current user only. The stored bytes are never a bearer token."""
    import win32crypt
    path = Path(os.environ["LOCALAPPDATA"]) / "Astra41" / "mcp-http.dpapi"
    if not path.is_file():
        path.parent.mkdir(exist_ok=True, parents=True)
        raw = secrets.token_urlsafe(32).encode("ascii")
        data = win32crypt.CryptProtectData(raw, "Astra MCP", None, None, None, 1)
        temp = path.with_name("mcp-" + secrets.token_hex(8) + ".tmp")
        try:
            temp.write_bytes(data)
            try:
                temp.rename(path)  # No overwrite on Windows if another client won.
            except FileExistsError:
                pass
        finally:
            temp.unlink(missing_ok=True)
    raw = win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, 1)[1]
    if len(raw) != 43:
        raise ValueError("Credencial local indisponível")
    return raw.decode("ascii")


def proof(key, nonce):
    return hmac.new(key.encode("ascii"), b"astra30-health/" + nonce, hashlib.sha256).hexdigest()


def stop_name(key, port=PORT):
    return "Local\\Astra41-" + str(port) + "-" + proof(key, b"local-stop")[:24]


def probe(key, port=PORT):
    """Check we reached our own Astra without disclosing a credential to a different listener."""
    import http.client
    nonce = secrets.token_hex(16)
    client = http.client.HTTPConnection(HOST, port, timeout=1.2)
    try:
        client.request("GET", "/health", headers={"X-Astra-Challenge": nonce})
        answer = client.getresponse()
        return (answer.status == 200 and hmac.compare_digest(
            answer.read(65), proof(key, nonce.encode("ascii")).encode("ascii")))
    except (OSError, http.client.HTTPException):
        return False
    finally:
        client.close()


class LocalEndpoint:
    def __init__(self, app, key, port=PORT):
        self.app, self.key = app, key
        self.auth = b"Bearer " + key.encode("ascii")
        self.hosts = {f"{h}:{port}".encode("ascii") for h in (HOST, "localhost")}

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return
        from starlette.responses import Response

        async def reply(code, body=b""):
            headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
            if code == 405:
                headers["Allow"] = "POST, DELETE"
            if code == 401:
                headers["WWW-Authenticate"] = 'Bearer realm="Astra"'
            return await Response(body, status_code=code, headers=headers)(scope, receive, send)

        def values(name):
            return [v for k, v in scope["headers"] if k.lower() == name]

        hosts, origins = values(b"host"), values(b"origin")
        if (not scope.get("client") or scope["client"][0] != HOST
                or len(hosts) != 1 or hosts[0].lower() not in self.hosts
                or (origins and origins != [b"http://" + hosts[0].lower()])):
            return await reply(403)
        if scope["path"] == "/health" and scope["method"] == "GET":
            nonce = values(b"x-astra-challenge")
            if len(nonce) != 1 or len(nonce[0]) != 32:
                return await reply(400)
            return await reply(200, proof(self.key, nonce[0]).encode("ascii"))
        if scope["path"] != "/mcp" or scope.get("query_string"):
            return await reply(404)
        auth = values(b"authorization")
        if len(auth) != 1 or not hmac.compare_digest(self.auth, auth[0]):
            return await reply(401)
        # The router exposes all progress via andamento, never pushes SSE events.
        if scope["method"] not in ("POST", "DELETE"):
            return await reply(405)
        if len(values(b"mcp-session-id")) > 1:
            return await reply(400)
        # No need to retain the token in a request context or tool log.
        filtered = [(k, v) for k, v in scope["headers"] if k.lower() != b"authorization"]
        await self.app(dict(scope, headers=filtered), receive, send)


def serve(root=ROOT, port=PORT):
    import asyncio
    import win32event
    import win32api
    import uvicorn
    import astra_mcp
    key = read_token()
    astra_mcp.bootstrap()
    service, _ = astra_mcp.server(root, http_port=port)
    app = LocalEndpoint(service.streamable_http_app(), key, port)
    config = uvicorn.Config(app, host=HOST, port=port, workers=1, proxy_headers=False,
                            access_log=False, server_header=False, ws="none", lifespan="on",
                            log_level="error", timeout_graceful_shutdown=4)
    http = uvicorn.Server(config)

    async def run():
        stop = win32event.CreateEvent(None, True, False, stop_name(key, port))
        try:
            task = asyncio.create_task(http.serve())
            while not task.done():
                if win32event.WaitForSingleObject(stop, 0) == win32event.WAIT_OBJECT_0:
                    http.should_exit = True
                    break
                await asyncio.sleep(0.3)
            await task
        finally:
            win32api.CloseHandle(stop)
    asyncio.run(run())


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    serve()
