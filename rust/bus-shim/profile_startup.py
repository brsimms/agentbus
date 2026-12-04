"""Run Python's in-process shim construction under rust-anything profile."""

import anyio

from agentbus.shim.config import ShimConfig
from agentbus.shim.server import Shim


async def main():
    shim = Shim(ShimConfig(secret="local-characterization-secret-123456"))
    await shim.hub.aclose()


anyio.run(main)
