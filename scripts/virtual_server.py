"""ASGI entry point run with the simulator's own Python environment."""
import asyncio
import sys
from pathlib import Path

import uvicorn
from uvicorn.protocols.utils import ClientDisconnected
from virtual_loom.app import create_app
from virtual_loom.config import load_virtual_rack_config


def serve(path):
    rack, machine = load_virtual_rack_config(path)
    app = create_app(rack, machine)

    async def application(scope, receive, send):
        if scope["type"] != "websocket" or scope["path"] != "/ws/stage":
            return await app(scope, receive, send)

        async def send_frame(message):
            # Uvicorn may close the socket one tick before the stage receives
            # websocket.disconnect. Do not let that last send abort the simulation
            # loop and prevent the backend's GRBL/lifespan cleanup.
            try:
                await send(message)
            except ClientDisconnected:
                if message["type"] != "websocket.send":
                    raise

        await app(scope, receive, send_frame)

    server = rack.server
    config = uvicorn.Config(application, host=server.host, port=server.http_port,
                            log_level=server.log_level.lower(), timeout_graceful_shutdown=5)
    # The renderer closes first. On Windows a reset in Proactor's socket shutdown
    # can skip connection_lost and leave Uvicorn waiting on an already closed WebSocket.
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(uvicorn.Server(config).serve())


if __name__ == "__main__":
    serve(Path(sys.argv[1]))
