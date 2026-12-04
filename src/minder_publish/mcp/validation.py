"""Present safe, structured tool errors through the MCP SDK boundary."""

import json

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

from minder_publish.client.errors import ClientError


class DomainToolError(ToolError):
    def __init__(self, error: ClientError):
        super().__init__(json.dumps(error.as_dict(), ensure_ascii=False))


class PublishMCPServer(MCPServer):
    async def call_tool(self, name, arguments, context=None):
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as error:
            cause = error.__cause__
            if isinstance(cause, DomainToolError):
                raise ToolError(str(cause)) from None
            if isinstance(cause, ValidationError):
                # The advertised schema describes the required inputs. Rejected
                # values can contain signed file URLs or material passwords.
                raise DomainToolError(ClientError(
                    "invalid_tool_arguments",
                    "Tool arguments do not match the advertised input schema.",
                    action="Check required fields and types in the tool schema; keep credentials out of arguments.",
                )) from None
            raise
