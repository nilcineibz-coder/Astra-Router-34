"""Exercise the complete HTTP workflow on an isolated board, without a second open port."""
import asyncio
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
import secrets
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT),str(ROOT / "tools")]
import verificar_mcp30
import astra_mcp
from astra_http30 import LocalEndpoint, PORT, URL
from mcp.client.streamable_http import streamable_http_client
import httpx


async def run(folder):
    @asynccontextmanager
    async def transport(_params):
        key = secrets.token_urlsafe(32)
        service, _ = astra_mcp.server(folder, http_port=PORT)
        app = service.streamable_http_app()
        transport = httpx.ASGITransport(app=LocalEndpoint(app,key),client=("127.0.0.1", 30000))
        auth = {"Authorization":"Bearer " + key}
        async with (app.router.lifespan_context(app),
                    httpx.AsyncClient(headers=auth, transport=transport, trust_env=False) as client,
                    streamable_http_client(URL, http_client=client) as (r,w,_)):
            yield r,w
    await verificar_mcp30.check_synthetic(folder, transport)


if __name__ == "__main__":
    logging.disable(logging.WARNING)
    with tempfile.TemporaryDirectory(prefix="astra-http-flow-") as temp:
        os.environ.update(LOCALAPPDATA=temp,OPENBLAS_NUM_THREADS="1",NUMBA_CACHE_DIR=str(Path(temp)/"tmp"))
        try:
            asyncio.run(run(Path(temp)))
        except BaseException as exc:
            while hasattr(exc, "exceptions"):
                exc = exc.exceptions[0]
            raise exc from None
