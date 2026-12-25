"""
Entry point for the Zowsup Agent.

Usage:
    python -m agent [--accesskey KEY] [--host HOST] [--port PORT]

Examples:
    python -m agent                              # No auth, port 8000
    python -m agent --accesskey my-secret-key    # Auth required
    python -m agent --host 127.0.0.1 --port 9090
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

# Ensure project root is on path *before* any config loading
_project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Zowsup Agent — Multi-bot WhatsApp protocol management service",
    )
    parser.add_argument(
        "--accesskey",
        type=str,
        default=None,
        help="Access key for API authentication (omit for no-auth debug mode)",
    )
    parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Host to bind (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port to bind (default: 8000)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)

    # Load system config first
    from conf.constants import SysVar
    SysVar.loadConfig()

    # Initialize logging (same path as script/main.py)
    from common.utils import Utils
    Utils.init_log(logging.INFO, "agent.log")

    # Configure agent access key
    from agent.server import set_access_key, set_agent_id, create_app
    set_access_key(args.accesskey)

    # Agent ID for multi-agent routing (env or hostname)
    import socket
    agent_id = os.environ.get("AGENT_ID", socket.gethostname())
    set_agent_id(agent_id)
    print(f"[Agent] ID: {agent_id}")

    # Advertised host for cluster registration (env override, or resolve from --host)
    from agent.server import set_agent_port, set_agent_host
    advertise_host = os.environ.get("CLUSTER_ADVERTISE_HOST", "")
    if not advertise_host:
        if args.host in ("0.0.0.0", "::", ""):
            advertise_host = socket.gethostname()
        else:
            advertise_host = args.host
    set_agent_host(advertise_host)
    set_agent_port(args.port)
    print(f"[Agent] Advertised cluster URL: http://{advertise_host}:{args.port}")

    if args.accesskey:
        print(f"[Agent] Access key configured: {'*' * len(args.accesskey)}")
    else:
        print("[Agent] ⚠️  No access key set — API is open (debug mode)")
    app = create_app()

    import uvicorn
    import asyncio
    import signal
    from conf.logging_config import get_uvicorn_log_config

    config = uvicorn.Config(app, host=args.host, port=args.port, log_level="info",
                            log_config=get_uvicorn_log_config(),
                            timeout_graceful_shutdown=15)
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None

    async def _force_exit_after(delay: float = 12.0):
        """Fallback: force exit if graceful shutdown hangs."""
        await asyncio.sleep(delay)
        print("[Agent] Force exit — graceful shutdown timed out")
        os._exit(0)

    async def _async_shutdown():
        from agent.manager.bot_manager import bot_manager
        from agent.manager.log_broadcaster import log_broadcaster

        # Close all WebSocket connections first (prevents hanging)
        log_broadcaster._shutting_down = True
        log_broadcaster.stop()

        for info in bot_manager.list_bots():
            bot = bot_manager.get_bot_instance(info.bot_id)
            if bot:
                try: bot.quit()
                except Exception: pass

        print("[Agent] Waiting for bots to shut down...")
        await asyncio.sleep(2)

        bot_manager.stop_periodic_flush()

        server.should_exit = True

    _shutting_down = False

    def _on_signal(signum, frame):
        nonlocal _shutting_down
        if _shutting_down:
            # Second Ctrl+C: force exit immediately
            print("[Agent] Force exit")
            os._exit(1)
        _shutting_down = True
        asyncio.ensure_future(_force_exit_after())
        asyncio.get_event_loop().create_task(_async_shutdown())

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    asyncio.run(server.serve())


if __name__ == "__main__":
    main()
