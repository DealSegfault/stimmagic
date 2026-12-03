"""Serve Stimma's local STP endpoint without starting ComfyUI inference."""

import logging

from aiohttp import web

from stp_server.config import load_config
from stp_server.startup import install_stp_routes
from stp_server.workflow_install import sync_bundled_workflows


def make_app() -> web.Application:
    config = load_config()
    if not config.comfyui.addresses:
        config.comfyui.addresses = ["127.0.0.1:8190"]
    sync_bundled_workflows()
    app = web.Application(client_max_size=4 * 1024**3)
    install_stp_routes(app, config)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    web.run_app(make_app(), host="127.0.0.1", port=8188)
