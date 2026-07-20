"""MCP client for tool discovery and execution via Streamable HTTP."""

import json
import logging
from contextlib import AsyncExitStack

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

logger = logging.getLogger("mcp_tools")


class MCPTools:
    """Connects to an MCP server, discovers tools, and executes them."""

    def __init__(self, url: str, api_key: str = "", name: str = ""):
        self._url = url
        self._api_key = api_key
        self._name = name or url
        self._session: ClientSession | None = None
        self._exit_stack: AsyncExitStack | None = None
        self._tools: list[dict] = []  # Raw MCP tool schemas
        self._openai_tools: list[dict] = []  # OpenAI function format

    async def connect(self):
        """Connect to MCP server and discover tools."""
        await self._close_session()

        self._exit_stack = AsyncExitStack()

        headers = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"

        http_client = httpx.AsyncClient(
            headers=headers,
            timeout=httpx.Timeout(30.0, connect=10.0),
        )
        await self._exit_stack.enter_async_context(http_client)

        transport = streamable_http_client(self._url, http_client=http_client)
        streams = await self._exit_stack.enter_async_context(transport)
        read_stream, write_stream = streams[0], streams[1]

        self._session = await self._exit_stack.enter_async_context(
            ClientSession(read_stream, write_stream)
        )
        await self._session.initialize()

        # Discover tools
        result = await self._session.list_tools()
        self._tools = result.tools
        self._openai_tools = [self._to_openai_tool(t) for t in self._tools]

        tool_names = [t.name for t in self._tools]
        logger.info("MCP [%s] connected: %d tools: %s", self._name, len(self._tools), tool_names)

    def get_openai_tools(self) -> list[dict]:
        """Return tools in OpenAI function calling format."""
        return self._openai_tools

    async def call_tool(self, name: str, arguments: dict) -> str:
        """Execute a tool and return the result as text."""
        if not self._session:
            raise RuntimeError("MCP not connected")

        logger.info("Calling tool: %s(%s)", name, json.dumps(arguments, ensure_ascii=False)[:200])

        try:
            result = await self._session.call_tool(name, arguments=arguments)
        except Exception as e:
            logger.warning("Tool call failed (%s), reconnecting...", e)
            try:
                await self.connect()
                result = await self._session.call_tool(name, arguments=arguments)
            except Exception:
                logger.error("Tool call failed after reconnect")
                raise

        # Combine all content items into text
        parts = []
        for item in result.content:
            if hasattr(item, "text"):
                parts.append(item.text)
            else:
                parts.append(str(item))

        text = "\n".join(parts)
        logger.info("Tool %s result: %s", name, text[:300])
        return text

    async def close(self):
        await self._close_session()

    async def _close_session(self):
        if self._exit_stack:
            try:
                await self._exit_stack.aclose()
            except Exception:
                logger.debug("Error closing MCP session", exc_info=True)
            self._exit_stack = None
            self._session = None

    def tool_names(self) -> list[str]:
        """Return list of tool names this server provides."""
        return [t.name for t in self._tools]

    @staticmethod
    def _to_openai_tool(tool) -> dict:
        """Convert MCP tool schema to OpenAI function tool format."""
        parameters = {}
        if tool.inputSchema:
            parameters = tool.inputSchema
        if not parameters:
            parameters = {"type": "object", "properties": {}}

        return {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description or "",
                "parameters": parameters,
            },
        }


class MCPMulti:
    """Aggregates multiple MCP servers, routes tool calls by name."""

    def __init__(self):
        self._servers: list[MCPTools] = []
        self._tool_map: dict[str, MCPTools] = {}  # tool_name -> server

    async def add_server(self, url: str, api_key: str = "", name: str = ""):
        """Connect to an MCP server and register its tools."""
        server = MCPTools(url, api_key=api_key, name=name)
        await server.connect()
        self._servers.append(server)
        for tool_name in server.tool_names():
            self._tool_map[tool_name] = server

    def add_local(self, local):
        """Register an in-process tool provider (same interface as MCPTools)."""
        self._servers.append(local)
        for tool_name in local.tool_names():
            self._tool_map[tool_name] = local

    def get_openai_tools(self) -> list[dict]:
        """Return combined tools from all servers."""
        tools = []
        for server in self._servers:
            tools.extend(server.get_openai_tools())
        return tools

    async def call_tool(self, name: str, arguments: dict) -> str:
        """Route tool call to the correct server."""
        server = self._tool_map.get(name)
        if not server:
            raise RuntimeError(f"Unknown tool: {name}")
        return await server.call_tool(name, arguments)

    async def close(self):
        for server in self._servers:
            await server.close()
