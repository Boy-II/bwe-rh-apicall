import hashlib
import secrets
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from app.core import auth, config, rate_limit
from app.routers import auth as auth_router


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.ttls = {}

    async def get(self, key):
        return self.values.get(key)

    async def incr(self, key):
        value = int(self.values.get(key, 0)) + 1
        self.values[key] = str(value)
        return value

    async def expire(self, key, seconds):
        self.ttls[key] = seconds
        return True

    async def ttl(self, key):
        return self.ttls.get(key, -1)

    async def delete(self, key):
        self.values.pop(key, None)
        self.ttls.pop(key, None)
        return 1


class AdminLoginSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = FastAPI()
        self.app.include_router(auth_router.router)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )
        self.addAsyncCleanup(self.client.aclose)
        self.password_patch = patch.object(
            config, "ADMIN_PASSWORD", "admin-test-password"
        )
        self.password_patch.start()
        self.addCleanup(self.password_patch.stop)
        self.issue_patch = patch.object(
            auth, "issue_admin_token", AsyncMock(return_value="admin-token")
        )
        self.issue_token = self.issue_patch.start()
        self.addCleanup(self.issue_patch.stop)

    async def test_success_checks_ip_and_account_limits_and_uses_compare_digest(
        self,
    ):
        compare = patch(
            "app.routers.auth.secrets.compare_digest",
            wraps=secrets.compare_digest,
        )
        compare_mock = compare.start()
        self.addCleanup(compare.stop)
        with (
            patch.object(rate_limit, "check_rate_limit", AsyncMock()) as rate,
            patch.object(rate_limit, "check_failure_lockout", AsyncMock()) as locked,
            patch.object(rate_limit, "record_failure", AsyncMock()) as failed,
            patch.object(rate_limit, "clear_failures", AsyncMock()) as cleared,
        ):
            res = await self.client.post(
                "/api/admin/login", json={"password": "admin-test-password"}
            )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json(), {"token": "admin-token"})
        compare_mock.assert_called_once_with(
            b"admin-test-password", b"admin-test-password"
        )
        account_key = hashlib.sha256(b"admin").hexdigest()
        self.assertTrue(
            any(
                c.args == (account_key, "admin-login-account", 10, 900)
                for c in rate.await_args_list
            )
        )
        self.assertTrue(
            any(
                c.args[1:] == ("admin-login-ip", 50, 900)
                and c.args[0] == "127.0.0.1"
                for c in rate.await_args_list
            )
        )
        self.assertEqual(locked.await_count, 2)
        failed.assert_not_awaited()
        self.assertEqual(cleared.await_count, 2)
        self.issue_token.assert_awaited_once()

    async def test_wrong_non_ascii_password_records_account_and_ip_failures(self):
        with (
            patch.object(rate_limit, "check_rate_limit", AsyncMock()),
            patch.object(rate_limit, "check_failure_lockout", AsyncMock()),
            patch.object(rate_limit, "record_failure", AsyncMock()) as failed,
            patch.object(rate_limit, "clear_failures", AsyncMock()) as cleared,
        ):
            res = await self.client.post(
                "/api/admin/login", json={"password": "密碼錯誤"}
            )
        self.assertEqual(res.status_code, 401)
        account_key = hashlib.sha256(b"admin").hexdigest()
        self.assertTrue(
            any(
                c.args == (account_key, "admin-login-fail-account", 900)
                for c in failed.await_args_list
            )
        )
        self.assertTrue(
            any(
                c.args == ("127.0.0.1", "admin-login-fail-ip", 900)
                for c in failed.await_args_list
            )
        )
        cleared.assert_not_awaited()
        self.issue_token.assert_not_awaited()

    async def test_five_failures_lock_account_even_for_correct_password(self):
        redis = FakeRedis()
        with (
            patch.object(rate_limit.redis_client, "_client", redis),
            patch.object(rate_limit, "check_rate_limit", AsyncMock()),
        ):
            for _ in range(5):
                res = await self.client.post(
                    "/api/admin/login", json={"password": "wrong"}
                )
                self.assertEqual(res.status_code, 401)
            res = await self.client.post(
                "/api/admin/login", json={"password": "admin-test-password"}
            )
            self.assertEqual(res.status_code, 429)
            self.assertIn("Retry-After", res.headers)
            self.issue_token.assert_not_awaited()
            # Account lockout applies across source IPs.
            other = httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=self.app, client=("10.0.0.5", 1234)
                ),
                base_url="http://test",
            )
            try:
                res = await other.post(
                    "/api/admin/login", json={"password": "admin-test-password"}
                )
            finally:
                await other.aclose()
            self.assertEqual(res.status_code, 429)

    async def test_successful_login_clears_failure_counter(self):
        redis = FakeRedis()
        with (
            patch.object(rate_limit.redis_client, "_client", redis),
            patch.object(rate_limit, "check_rate_limit", AsyncMock()),
        ):
            for _ in range(2):
                res = await self.client.post(
                    "/api/admin/login", json={"password": "wrong"}
                )
                self.assertEqual(res.status_code, 401)
            res = await self.client.post(
                "/api/admin/login", json={"password": "admin-test-password"}
            )
            self.assertEqual(res.status_code, 200)
            for _ in range(4):
                res = await self.client.post(
                    "/api/admin/login", json={"password": "wrong"}
                )
                self.assertEqual(res.status_code, 401)

    async def test_empty_configured_password_rejects_login(self):
        with (
            patch.object(config, "ADMIN_PASSWORD", ""),
            patch.object(rate_limit, "check_rate_limit", AsyncMock()),
            patch.object(rate_limit, "check_failure_lockout", AsyncMock()),
            patch.object(rate_limit, "record_failure", AsyncMock()),
        ):
            res = await self.client.post("/api/admin/login", json={"password": ""})
        self.assertEqual(res.status_code, 401)
        self.issue_token.assert_not_awaited()
