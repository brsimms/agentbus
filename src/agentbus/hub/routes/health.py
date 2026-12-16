from fastapi import APIRouter

from agentbus import __version__
from agentbus.hub.deps import HubDep

router = APIRouter()


@router.get("/v1/health")
def health(hub: HubDep) -> dict:
    return {
        "ok": True,
        "version": __version__,
        "read_hard_cap_s": hub.config.read_hard_cap_s,
        "delivery_lease_s": hub.config.delivery_lease_s,
        "max_blob_bytes": hub.config.max_blob_bytes,
    }
