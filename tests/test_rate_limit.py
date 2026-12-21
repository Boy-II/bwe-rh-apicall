import asyncio
import os
import shutil
import socket
import subprocess
import time
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from redis.asyncio import Redis

from app.core import rate_limit


def find_redis_server():
    candidates = [
        os.environ.get("REDIS_SERVER_BIN"),
        shutil.which("redis-server"),
        "/opt/homebrew/opt/redis/bin/redis-server",
        "/opt/homebrew/bin/redis-server",
        "/usr/bin/redis-server",
        "/usr/local/bin/redis-server",
    ]
    for candidate in candidates:
        if candidate and shutil.which(candidate):
            return shutil.which(candidate)
    return None


class FakeLuaRedis:
    """沒有 redis-server 時的後備：以 lock 模擬單一 EVAL 原子操作。"""

    def __init__(self):
        self.zsets = {}
        self.lock = asyncio.Lock()

    async def eval(
        self,
        script,
        numkeys,
        key,
        now,
        window_start,
        limit,
        member,
        ttl,
        window_seconds,
    ):
        await asyncio.sleep(0)
        now = float(now)
        window_start = float(window_start)
        limit = int(limit)
        window_seconds = float(window_seconds)
        async with self.lock:
            items = [
                item
                for item in self.zsets.get(key, [])
                if item[1] > window_start
            ]
            if len(items) >= limit:
                retry_after = int(window_seconds)
                if items:
                    oldest_score = min(score for _, score in items)
                    retry_after = max(
                        1, int(oldest_score + window_seconds - now) + 1
                    )
                self.zsets[key] = items
                return [0, len(items), retry_after]
            items.append((member, now))
            self.zsets[key] = items
            return [1, len(items), 0]

    async def zcard(self, key):
        return len(self.zsets.get(key, []))

    async def aclose(self):
        return None


class RateLimitTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.redis_server = find_redis_server()
        cls.proc = None
        cls.redis_port = None
        if cls.redis_server:
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            cls.redis_port = sock.getsockname()[1]
            sock.close()
            cls.proc = subprocess.Popen(
                [
                    cls.redis_server,
                    "--bind",
                    "127.0.0.1",
                    "--port",
                    str(cls.redis_port),
                    "--save",
                    "",
                    "--appendonly",
                    "no",
                    "--protected-mode",
                    "no",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.time() + 5
            while time.time() < deadline:
                try:
                    with socket.create_connection(
                        ("127.0.0.1", cls.redis_port), timeout=0.2
                    ):
                        break
                except OSError:
                    time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        if cls.proc is not None:
            cls.proc.terminate()
            try:
                cls.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
                cls.proc.wait(timeout=5)
        super().tearDownClass()

    async def asyncSetUp(self):
        if self.proc is not None:
            self.redis = Redis(
                host="127.0.0.1", port=self.redis_port, decode_responses=True
            )
            await self.redis.flushdb()
        else:
            self.redis = FakeLuaRedis()
        self.client_patch = patch.object(
            rate_limit.redis_client, "_client", self.redis
        )
        self.client_patch.start()
        self.addCleanup(self.client_patch.stop)

    async def asyncTearDown(self):
        await self.redis.aclose()

    async def test_rejected_requests_do_not_extend_or_grow_window(self):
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
        self.assertEqual(await self.redis.zcard(key), 2)

    async def test_concurrent_requests_cannot_exceed_limit(self):
        limit = 30
        results = await asyncio.gather(
            *[
                rate_limit.check_rate_limit(
                    "user-1", "submit", limit=limit, window_seconds=3600
                )
                for _ in range(80)
            ],
            return_exceptions=True,
        )
        successes = [r for r in results if r is None]
        rejected = [
            r
            for r in results
            if isinstance(r, HTTPException) and r.status_code == 429
        ]
        self.assertEqual(len(successes), limit)
        self.assertEqual(len(rejected), 80 - limit)
        key = "ratelimit:submit:user-1"
        self.assertEqual(await self.redis.zcard(key), limit)
