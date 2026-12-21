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


async def check_rate_limit(
    identifier: str, bucket: str, limit: int, window_seconds: int
) -> None:
    """超過限制就丟 429。

    用 Redis sorted set 實作 sliding window：
    - score / value 都用 timestamp（亂數 suffix 避重）
    - 每次請求：移除過期成員 → 計數 → 不超就加入
    """
    now = time.time()
    key = f"ratelimit:{bucket}:{identifier}"
    window_start = now - window_seconds

    redis = redis_client.client()
    pipe = redis.pipeline()
    pipe.zremrangebyscore(key, 0, window_start)
    pipe.zcard(key)
    _, current_count = await pipe.execute()

    if current_count >= limit:
        oldest = await redis.zrange(key, 0, 0, withscores=True)  # 最舊一筆，計算實際剩餘時間
        oldest_score = oldest[0][1] if oldest else now - window_seconds
        retry_after = max(1, int(oldest_score + window_seconds - now) + 1)
        raise HTTPException(
            status_code=429,
            detail=f"請求過於頻繁，請 {retry_after} 秒後再試",
            headers={"Retry-After": str(retry_after)},
        )

    pipe = redis.pipeline()
    pipe.zadd(key, {f"{now}:{secrets.token_hex(4)}": now})
    pipe.expire(key, window_seconds + 5)
    await pipe.execute()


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
