"""FastAPI dependencies."""

from typing import Annotated

from fastapi import Depends, Request

from agentbus.hub.state import Hub


def get_hub(request: Request) -> Hub:
    return request.app.state.hub


HubDep = Annotated[Hub, Depends(get_hub)]
