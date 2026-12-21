"""使用者 / 管理員認證端點。"""

import hashlib
import logging
import secrets
from fastapi import APIRouter, HTTPException, Request

from app.core import auth, config, db, security
from app.schemas import AdminLoginRequest, UserLoginRequest, UserRegisterRequest

logger = logging.getLogger(__name__)

_ADMIN_ACCOUNT_KEY = hashlib.sha256(b"admin").hexdigest()
_ADMIN_RATE_IP_LIMIT = 50
_ADMIN_RATE_WINDOW_SECONDS = 900
_ADMIN_MAX_FAILURES = 5
_ADMIN_LOCKOUT_SECONDS = 900

router = APIRouter()

_DUMMY_HASH = "$2b$12$C6UzMDM.H6dfI/f/IKcEe.4N3F/G4DqxuP0D4VTsS00.6SwD7xS8K"


# ===== 使用者 =====


def _profile(user: dict) -> dict:
    return {
        "username": user["username"],
        "name": user.get("name", ""),
        "email": user.get("email", ""),
        "division": user.get("division", ""),
        "role": user.get("role") or "user",
    }


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


async def _verify_admin_password(password: str, request: Request) -> None:
    """管理員密碼驗證（/api/auth/login 與 /api/admin/login 共用）。

    失敗鎖定與限流皆以來源 IP 為 scope，被鎖定／限流的請求在密碼比對前
    就中止，不會累加失敗次數，也不會從其他 IP 鎖住管理員。
    """
    from app.core.rate_limit import (
        check_failure_lockout,
        check_rate_limit,
        clear_failures,
        record_failure,
    )

    ip = _client_ip(request)
    account_ip = f"{_ADMIN_ACCOUNT_KEY}:{ip}"
    await check_failure_lockout(
        account_ip,
        "admin-login-fail",
        _ADMIN_MAX_FAILURES,
        _ADMIN_LOCKOUT_SECONDS,
    )
    await check_rate_limit(
        ip, "admin-login-ip", _ADMIN_RATE_IP_LIMIT, _ADMIN_RATE_WINDOW_SECONDS
    )

    expected = config.ADMIN_PASSWORD or ""
    valid = bool(expected) and secrets.compare_digest(
        password.encode("utf-8"), expected.encode("utf-8")
    )
    if not valid:
        await record_failure(account_ip, "admin-login-fail", _ADMIN_LOCKOUT_SECONDS)
        logger.warning("管理員登入失敗（IP：%s）", ip)
        raise HTTPException(status_code=401, detail="密碼錯誤")

    await clear_failures(account_ip, "admin-login-fail")


@router.post("/api/auth/register")
async def user_register(req: UserRegisterRequest):
    raise HTTPException(
        status_code=403, detail="請使用 BWHR 員工編號與密碼登入；首次設定密碼請至 BWHR"
    )


@router.post("/api/auth/login")
async def user_login(req: UserLoginRequest, request: Request):
    from app.core.rate_limit import check_rate_limit
    import asyncio
    import hashlib

    username = req.username.strip()
    if username == "admin":
        await _verify_admin_password(req.password, request)
        return {
            "token": auth.create_user_token(auth.ADMIN_USER_ID),
            "username": "admin",
            "name": "管理員",
            "email": "",
            "division": "",
            "role": "admin",
            "adminToken": await auth.issue_admin_token(),
        }

    ip = _client_ip(request)
    # Hash identifiers so rate-limit keys do not expose employee IDs.
    # account bucket 也綁定 IP，避免攻擊者從其他 IP 打滿某帳號的全域額度。
    identifier = f"{hashlib.sha256(username.encode()).hexdigest()}:{ip}"
    await check_rate_limit(identifier, "login-account", 10, 900)
    await check_rate_limit(ip, "login-ip", 200, 900)
    user = await db.fetch_one(
        "SELECT * FROM users WHERE username=$1 AND auth_source='bwhr'", username
    ) or await db.fetch_one(
        # Legacy accounts created before BWHR sync keep their local passwords.
        "SELECT * FROM users WHERE username=$1 AND auth_source='local'", username
    )
    # A real fixed-cost dummy bcrypt check prevents a fast missing-account path.
    hashed = user["password_hash"] if user and user["password_hash"] else _DUMMY_HASH
    valid = await asyncio.to_thread(security.verify_password, req.password, hashed)
    if not user or not user["password_hash"] or not valid:
        raise HTTPException(
            status_code=401, detail="員工編號或密碼錯誤；尚未設定密碼請至 BWHR"
        )
    if not await auth.user_accessible(user):
        raise HTTPException(
            status_code=403, detail="帳號停用、遭拒絕或所屬區處尚未開放，請聯絡管理員"
        )
    return {
        "token": auth.create_user_token(user["id"], user["session_version"]),
        **_profile(user),
    }


@router.post("/api/auth/logout")
async def user_logout():
    """JWT stateless，client 自行清除 token 即可。"""
    return {"success": True}


@router.get("/api/auth/verify")
async def user_verify(request: Request):
    try:
        user = await auth.authenticated_user(request)
    except HTTPException:
        return {"valid": False}
    return {"valid": True, **_profile(user)}


# ===== 管理員 =====


@router.post("/api/admin/login")
async def admin_login(req: AdminLoginRequest, request: Request):
    await _verify_admin_password(req.password, request)
    token = await auth.issue_admin_token()
    return {"token": token}


@router.post("/api/admin/logout")
async def admin_logout(request: Request):
    token = request.headers.get("X-Admin-Token", "")
    await auth.revoke_admin_token(token)
    return {"success": True}


@router.get("/api/admin/verify")
async def admin_verify(request: Request):
    token = request.headers.get("X-Admin-Token", "")
    return {"valid": await auth.is_admin_token_valid(token)}
