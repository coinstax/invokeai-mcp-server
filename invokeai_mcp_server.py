#!/usr/bin/env python3
"""Compatibility entry point for existing InvokeAI MCP clients."""

import sys

if __name__ == "__main__":
    from mcp_server_invokeai.__main__ import main

    main()
else:
    from mcp_server_invokeai import server

    sys.modules[__name__] = server
