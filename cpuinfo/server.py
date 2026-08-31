"""HTTP surface: JSON for Homepage's customapi widget, HTML for its iframe widget."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from aiohttp import web

from .collector import Collector
from .config import Config

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"

# Homepage fetches from the browser or from its own server depending on the
# widget; either way this is read-only public telemetry on a LAN.
CORS = {"Access-Control-Allow-Origin": "*"}
NO_CACHE = {"Cache-Control": "no-store"}


def build_app(collector: Collector, config: Config) -> web.Application:
    app = web.Application()

    async def cpu(_request: web.Request) -> web.Response:
        data = collector.snapshot()
        # Homepage renders whatever it gets, so keep a 200 even while degraded
        # and let the `status` field carry the bad news.
        return web.json_response(data, headers={**CORS, **NO_CACHE})

    async def healthz(_request: web.Request) -> web.Response:
        data = collector.snapshot()
        ok = data["status"] == "ok"
        return web.json_response(
            {"status": data["status"], "error": data["error"]},
            status=200 if ok else 503,
            headers=NO_CACHE,
        )

    async def fans(_request: web.Request) -> web.Response:
        return web.json_response(collector.fan_snapshot(),
                                 headers={**CORS, **NO_CACHE})

    def _page(name: str):
        async def handler(_request: web.Request) -> web.Response:
            return web.Response(
                body=(STATIC / name).read_bytes(),
                content_type="text/html",
                headers=NO_CACHE,
            )
        return handler

    app.router.add_get("/", _page("panel.html"))
    app.router.add_get("/cpu", cpu)
    app.router.add_get("/cpu.json", cpu)
    app.router.add_get("/fans", _page("fans.html"))
    app.router.add_get("/fans.json", fans)
    app.router.add_get("/healthz", healthz)

    async def start_collector(app: web.Application) -> None:
        app["collector_task"] = asyncio.create_task(collector.run_forever())

    async def stop_collector(app: web.Application) -> None:
        task = app.get("collector_task")
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    app.on_startup.append(start_collector)
    app.on_cleanup.append(stop_collector)
    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    config = Config.from_env()
    collector = Collector(config)
    log.info("sampling %s every %ss, serving on %s:%s",
             config.proc_root, config.interval, config.host, config.port)
    web.run_app(
        build_app(collector, config),
        host=config.host,
        port=config.port,
        print=None,
    )
