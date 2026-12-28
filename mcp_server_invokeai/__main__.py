"""Command-line entry point for the stdio server."""

import argparse

from . import __version__


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="mcp-server-invokeai",
        description="InvokeAI MCP server (stdio). Configure the API with INVOKEAI_BASE_URL.",
    )
    parser.add_argument("--version", "-V", action="version", version=f"%(prog)s {__version__}")
    parser.parse_args()

    from .server import main as run_server

    run_server()


if __name__ == "__main__":
    main()
