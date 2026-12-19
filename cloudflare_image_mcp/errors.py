"""Errors safe to return over MCP (never include upstream bodies or URLs)."""


from mcp.server.mcpserver.exceptions import ToolError


class ValidationError(ValueError, ToolError):
    """A tool argument or local policy rejected the request."""


class CloudflareError(RuntimeError, ToolError):
    def __init__(self, message: str, *, code: str = "invalid_response"):
        super().__init__(message)
        self.code = code


class UnsupportedImageFormatError(CloudflareError, ValidationError):
    """Image bytes cannot be safely decoded."""


class CredentialsNotFound(FileNotFoundError, ToolError):
    """The configured credentials file is missing."""
