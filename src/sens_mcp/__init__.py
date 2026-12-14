"""sens_mcp — MCP server and developer toolkit for the SENS Polish Energy Data API."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("sens-mcp")  # M59: one source, pyproject.toml (was a stale literal "0.1.1")
except PackageNotFoundError:  # running from a source tree without an install
    __version__ = "0+unknown"
