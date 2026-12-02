from fastapi import APIRouter

from store.api.deps import AdminKeyName
from store.api.schemas import Health, ResetOut, ResetRequest

# /health sits outside /v1 and needs no key, so load balancers and `docker compose`
# health checks can call it.
health_router = APIRouter(tags=["ops"])

router = APIRouter(prefix="/admin", tags=["ops"])


@health_router.get("/health")
def health() -> Health:
    raise NotImplementedError


@router.post("/reset")
def reset(caller: AdminKeyName, body: ResetRequest) -> ResetOut:
    """Wipe the store, reload the seed world, and insert this run's tickets.

    Used by the eval harness before each run. Admin key only; a normal key gets
    401 unauthorized.
    """
    raise NotImplementedError
