from __future__ import annotations

from mcp.server import MCPServer

mcp = MCPServer("fixture")


@mcp.tool()
def echo(text: str) -> str:
    """Echo the given text back, prefixed with 'echo: '."""
    return f"echo: {text}"


@mcp.resource("fixture://readme")
def readme() -> str:
    """Static fixture resource used to test list_mcp_resources / read_mcp_resource."""
    return "This is a fixture MCP resource for monkeybot's live eval smoke suite."


@mcp.prompt()
def greet(name: str) -> str:
    """Fixture prompt template used to test list_mcp_prompts / get_mcp_prompt."""
    return f"Say hello to {name} in one short sentence."


if __name__ == "__main__":
    mcp.run(transport="stdio")
