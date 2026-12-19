"""agentbus: a hub for coordinating coding agents."""

from importlib.metadata import PackageNotFoundError, version

# pyproject.toml holds the version; this reads it from the installed package's metadata.
try:
    __version__ = version("agentbus")
except PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0+unknown"
