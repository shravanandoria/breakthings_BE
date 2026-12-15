from functools import lru_cache
from typing import Annotated
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

import settings


bearer = HTTPBearer(auto_error=False)


@lru_cache(maxsize=1)
def jwks_client(issuer: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json", timeout=5)


def current_user(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> UUID:
    if not settings.SUPABASE_URL:
        if settings.DEV_USER_ID:
            return UUID(settings.DEV_USER_ID)
        raise HTTPException(status_code=503, detail="Sign-in is not configured.")
    if credentials is None:
        raise HTTPException(status_code=401, detail="Sign in to continue.")

    issuer = f"{settings.SUPABASE_URL}/auth/v1"
    try:
        key = jwks_client(issuer).get_signing_key_from_jwt(credentials.credentials)
        claims = jwt.decode(
            credentials.credentials, key.key, algorithms=["ES256", "RS256"],
            issuer=issuer, audience="authenticated", options={"require": ["exp", "sub"]},
        )
        if claims.get("role") != "authenticated":
            raise jwt.InvalidTokenError("Expected an authenticated user")
        return UUID(claims["sub"])
    except (jwt.PyJWTError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="Your session is invalid or expired.") from exc


CurrentUser = Annotated[UUID, Depends(current_user)]
