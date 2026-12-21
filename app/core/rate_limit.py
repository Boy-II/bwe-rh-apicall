"""Redis sliding-window rate limiter。

用法：
    @router.post("/something", dependencies=[Depends(rate_limit("chat", 10, 60))])

或在 endpoint 內部呼叫：
    await check_rate_limit(user_id, "chat", 10, 60)
"""

import secrets
import time

from fastapi import HTTPException, Request, Depends

from app.core import redis_client
from app.core.auth import require_user

# 單一 Lua script 內原子完成：清過期 → 計數 → 未超限才寫入，避免並發請求同時讀到相同計數。
_RATE_LIMIT_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window_start = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
local ttl = tonumber(ARGV[5])
local window_seconds = tonumber(ARGV[6])

redis.call('ZREMRANGEBYSCORE', key, 0, window_start)
local current_count = redis.call('ZCARD', key)
if current_count >= limit then
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  local retry_after = window_seconds
  if oldest[2] then
    retry_after = math.max(1, math.floor(tonumber(oldest[2]) + window_seconds - now) + 1)
  end
  return {0, current_count, retry_after}
end

redis.call('ZADD', key, now, member)
redis.call('EXPIRE', key, ttl)
return {1, current_count + 1, 0}
"""


async def check_rate_limit(
    identifier: str, bucket: str, limit: int, window_seconds: int
) -> None:
    """超過限制就丟 429。

    用 Redis sorted set + Lua script 實作原子 sliding window：
    - 單次 EVAL 內完成「移除過期 → 計數 → 未超限才加入」；
    - 超限的請求不會被加入，也不延長既有視窗。
    - 回傳 [allowed, current_count, retry_after]。
    """
    now = time.time()
    key = f"ratelimit:{bucket}:{identifier}"
    window_start = now - window_seconds
    member = f"{now}:{secrets.token_hex(4)}"

    redis = redis_client.client()
    allowed, _, retry_after = await redis.eval(
        _RATE_LIMIT_LUA,
        1,
        key,
        str(now),
        str(window_start),
        str(limit),
        member,
        str(window_seconds + 5),
        str(window_seconds),
    )

    if not int(allowed):
        retry_after = max(1, int(retry_after))
        raise HTTPException(
            status_code=429,
            detail=f"請求過於頻繁，請 {retry_after} 秒後再試",
            headers={"Retry-After": str(retry_after)},
        )


# ===== 登入失敗鎖定 =====


def _failure_key(identifier: str, bucket: str) -> str:
    return f"ratelimit:lock:{bucket}:{identifier}"


def _too_many_attempts(retry_after: int) -> HTTPException:
    retry_after = max(1, int(retry_after))
    return HTTPException(
        status_code=429,
        detail=f"嘗試次數過多，請 {retry_after} 秒後再試",
        headers={"Retry-After": str(retry_after)},
    )


async def check_failure_lockout(
    identifier: str,
    bucket: str,
    max_failures: int,
    window_seconds: int,
) -> None:
    """連續失敗達 max_failures 次時，在視窗內鎖定該 identifier。"""
    try:
        redis = redis_client.client()
    except RuntimeError:
        return
    key = _failure_key(identifier, bucket)
    raw = await redis.get(key)
    if raw is None:
        return
    try:
        failures = int(raw)
    except (TypeError, ValueError):
        failures = 0
    if failures < max_failures:
        return
    ttl = await redis.ttl(key)
    retry_after = (
        int(ttl) if isinstance(ttl, (int, float)) and ttl > 0 else window_seconds
    )
    raise _too_many_attempts(retry_after)


async def record_failure(
    identifier: str, bucket: str, window_seconds: int
) -> None:
    """記錄一次登入失敗；第一次失敗時設定視窗 TTL。"""
    try:
        redis = redis_client.client()
    except RuntimeError:
        return
    key = _failure_key(identifier, bucket)
    failures = await redis.incr(key)
    if failures == 1:
        await redis.expire(key, window_seconds)


async def clear_failures(identifier: str, bucket: str) -> None:
    """登入成功後清除失敗計數（避免正常使用者殘留鎖定計數）。"""
    try:
        redis = redis_client.client()
    except RuntimeError:
        return
    await redis.delete(_failure_key(identifier, bucket))


def rate_limit(bucket: str, limit: int, window_seconds: int):
    """FastAPI dependency factory：以 user_id 為 key。"""

    async def _dep(
        request: Request,
        user_id: str = Depends(require_user),
    ) -> None:
        await check_rate_limit(user_id, bucket, limit, window_seconds)

    return _dep
