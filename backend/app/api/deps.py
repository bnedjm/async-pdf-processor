"""FastAPI dependencies: services, authentication, authorisation.

They are `async def` on purpose although they never await: FastAPI runs a plain `def`
dependency in a worker thread, which costs a thread hop per dependency per request
(measured in the M9 load test) and runs it in a copy of the request's context, so the
principal bound for the logs would be lost.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from app.api.state import Services
from app.domain.errors import Forbidden, Unauthenticated
from app.domain.models import Principal, Scope
from app.observability.context import bind

DEV_PRINCIPAL = Principal(id="dev", scopes=frozenset({Scope.USER, Scope.ADMIN}))


async def get_services(request: Request) -> Services:
    services: Services = request.app.state.services
    return services


ServicesDep = Annotated[Services, Depends(get_services)]


async def get_principal(request: Request, services: ServicesDep) -> Principal:
    if services.settings.auth_disabled or services.api_keys is None:
        principal = DEV_PRINCIPAL
    else:
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise Unauthenticated("Provide an API key as 'Authorization: Bearer <key>'.")
        found = services.api_keys.authenticate(token.strip())
        if found is None:
            raise Unauthenticated("Invalid API key.")
        principal = found
    bind(principal=principal.id)
    return principal


PrincipalDep = Annotated[Principal, Depends(get_principal)]


async def require_admin(principal: PrincipalDep) -> Principal:
    if not principal.has(Scope.ADMIN):
        raise Forbidden("This endpoint requires the 'admin' scope.")
    return principal


AdminDep = Annotated[Principal, Depends(require_admin)]
