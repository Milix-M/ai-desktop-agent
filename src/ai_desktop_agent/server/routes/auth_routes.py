"""Browser authentication endpoints."""

from fastapi import (
    APIRouter,
    Request,
    Response,
)
from pydantic import BaseModel, Field

from ai_desktop_agent.server.auth import (
    COOKIE_NAME,
    SESSION_SECONDS,
    get_access,
)

router = APIRouter()


class LoginRequest(BaseModel):
    key: str = Field(min_length=1, max_length=256)


@router.get("/auth/status")
async def auth_status(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"authenticated": get_access().authenticate(request)[0]}


@router.post("/auth/login")
async def login(request: Request, body: LoginRequest, response: Response):
    from fastapi import HTTPException

    access = get_access()
    if not access.verify_key(body.key):
        raise HTTPException(
            status_code=401, detail="接続キーが違います", headers={"Cache-Control": "no-store"}
        )
    access.revoke(request.cookies.get(COOKIE_NAME, ""))
    response.set_cookie(
        COOKIE_NAME,
        access.new_session(),
        max_age=SESSION_SECONDS,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    response.headers["Cache-Control"] = "no-store"
    return {"authenticated": True}


@router.post("/auth/logout")
async def logout(request: Request, response: Response):
    get_access().revoke(request.cookies.get(COOKIE_NAME, ""))
    response.delete_cookie(COOKIE_NAME, httponly=True, samesite="strict")
    response.headers["Cache-Control"] = "no-store"
    return {"status": "logged_out"}
