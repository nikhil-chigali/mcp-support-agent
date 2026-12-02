"""The FastAPI app: routers, the error envelope, and the OpenAPI spec they produce.

``create_app()`` builds a fresh app (tests and the spec export each get their own);
``app`` is the instance a server runs.
"""

from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from store.api.errors import COMMON_ERRORS, ApiError, ErrorCode, error_responses, status_for
from store.api.routes import admin, customers, money, orders, policy, tickets
from store.policy import PolicyError

API_VERSION = "0.1.0"


def envelope(code: ErrorCode, message: str, details: dict[str, Any] | None = None) -> JSONResponse:
    body = {"error": {"code": code, "message": message, "details": details or {}}}
    return JSONResponse(status_code=status_for(code), content=jsonable_encoder(body))


def add_error_handlers(app: FastAPI) -> None:
    """Every error leaves as the envelope, whichever layer raised it."""

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError) -> JSONResponse:
        return envelope(exc.code, exc.message, exc.details)

    @app.exception_handler(PolicyError)
    async def policy_error(request: Request, exc: PolicyError) -> JSONResponse:
        # policy.py stays free of HTTP, so its codes are plain strings; ErrorCode()
        # fails loudly if it ever raises one the API doesn't know.
        return envelope(ErrorCode(exc.code), exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default is 422 {"detail": [...]}. Here 422 means "the policy said
        # no", so bad input is 400 validation_error, with pydantic's findings in details.
        errors = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        return envelope(ErrorCode.VALIDATION_ERROR, "Invalid request.", {"errors": errors})

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        # Unknown paths (404) and wrong methods (405) come from routing, not our code.
        code = ErrorCode.NOT_FOUND if exc.status_code == 404 else ErrorCode.VALIDATION_ERROR
        return envelope(code, str(exc.detail))

    @app.exception_handler(Exception)
    async def internal(request: Request, exc: Exception) -> JSONResponse:
        return envelope(ErrorCode.INTERNAL, "Internal error.")


def drop_default_422(schema: dict[str, Any]) -> dict[str, Any]:
    """Remove the 422 "Validation Error" FastAPI adds to every route with parameters.

    FastAPI only skips it on routes that declare their own 422, so the others still
    advertise a response this API never sends. Bad input is the 400 every /v1 route
    declares.
    """
    ref = "#/components/schemas/HTTPValidationError"
    for path in schema.get("paths", {}).values():
        for operation in path.values():
            responses = operation.get("responses", {})
            default = responses.get("422", {}).get("content", {}).get("application/json", {})
            if default.get("schema", {}).get("$ref") == ref:
                del responses["422"]
    components = schema.get("components", {}).get("schemas", {})
    components.pop("HTTPValidationError", None)
    components.pop("ValidationError", None)
    return schema


def create_app() -> FastAPI:
    app = FastAPI(
        title="Hearth & Kettle store API",
        version=API_VERSION,
        description="The store backend the support agent works against, through the MCP "
        "server. Money is integer cents. Every error is "
        '`{"error": {"code", "message", "details"}}`.',
    )

    v1 = APIRouter(prefix="/v1", responses=error_responses(*COMMON_ERRORS))
    for module in (customers, orders, policy, money, tickets, admin):
        v1.include_router(module.router)
    app.include_router(v1)
    app.include_router(admin.health_router)

    add_error_handlers(app)

    generate = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = drop_default_422(generate())
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]
    return app


app = create_app()
