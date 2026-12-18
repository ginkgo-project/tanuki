"""python -m tanuki.proxy --config PATH --api-key-file PATH --admin-token-file PATH"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from aiohttp import web

from tanuki.config import load_config
from tanuki.proxy.app import make_app


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m tanuki.proxy")
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--api-key-file", type=Path, required=True)
    p.add_argument("--admin-token-file", type=Path, required=True)
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--upstream", default="https://api.anthropic.com")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config(args.config)
    app = make_app(args.upstream, args.api_key_file.read_text().strip(),
                   args.admin_token_file.read_text().strip(), cfg.prices)
    web.run_app(app, host=args.host, port=args.port, access_log=None, print=None)


if __name__ == "__main__":
    main()
