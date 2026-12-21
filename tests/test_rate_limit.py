import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.core import rate_limit


class FakeSortedSetRedis:
    def __init__(self):
        self.sets = {}
        self.ttls = {}

    def pipeline(self):
        return FakePipeline(self)

    async def zrange(self, key, start, end, withscores=False):
        items = sorted(self.sets.get(key, []), key=lambda item: item[1])
        sliced = items[start : end + 1] if end >= 0 else items[start:]
        if withscores:
            return sliced
        return [member for member, _ in sliced]


class FakePipeline:
    def __init__(self, redis):
        self.redis = redis
        self.ops = []

    def zremrangebyscore(self, key, minimum, maximum):
        self.ops.append(("zremrangebyscore", key, minimum, maximum))

    def zcard(self, key):
        self.ops.append(("zcard", key))

    def zadd(self, key, mapping):
        self.ops.append(("zadd", key, mapping))

    def expire(self, key, seconds):
        self.ops.append(("expire", key, seconds))

    async def execute(self):
        results = []
        for op, *args in self.ops:
            if op == "zremrangebyscore":
                key, minimum, maximum = args
                items = self.redis.sets.get(key, [])
                kept = [item for item in items if not minimum <= item[1] <= maximum]
                self.redis.sets[key] = kept
                results.append(len(items) - len(kept))
            elif op == "zcard":
                results.append(len(self.redis.sets.get(args[0], [])))
            elif op == "zadd":
                key, mapping = args
                self.redis.sets.setdefault(key, []).extend(mapping.items())
                results.append(len(mapping))
            elif op == "expire":
                key, seconds = args
                self.redis.ttls[key] = seconds
                results.append(True)
        self.ops = []
        return results


class RateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejected_requests_do_not_extend_or_grow_window(self):
        redis = FakeSortedSetRedis()
        with patch.object(rate_limit.redis_client, "_client", redis):
            await rate_limit.check_rate_limit("203.0.113.7", "admin-login-ip", 2, 60)
            await rate_limit.check_rate_limit("203.0.113.7", "admin-login-ip", 2, 60)
            for _ in range(3):
                with self.assertRaises(HTTPException) as caught:
                    await rate_limit.check_rate_limit(
                        "203.0.113.7", "admin-login-ip", 2, 60
                    )
                self.assertEqual(caught.exception.status_code, 429)
                self.assertIn("Retry-After", caught.exception.headers)
        key = "ratelimit:admin-login-ip:203.0.113.7"
        self.assertEqual(len(redis.sets[key]), 2)
