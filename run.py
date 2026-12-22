"""Absolute entry point for Codex. Keep the caller's working directory."""

from workbuddy_bridge.server import mcp

if __name__ == "__main__":
    mcp.run(transport="stdio")
