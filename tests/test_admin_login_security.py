import hashlib
import secrets
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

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
        scope_key = f"{account_key}:127.0.0.1"
        self.assertTrue(
            any(
                c.args == ("127.0.0.1", "admin-login-ip", 50, 900)
                for c in rate.await_args_list
            )
        )
        self.assertTrue(
            any(
                c.args == (scope_key, "admin-login-fail", 5, 900)
                for c in locked.await_args_list
            )
        )
        failed.assert_not_awaited()
        cleared.assert_awaited_once_with(scope_key, "admin-login-fail")
        self.issue_token.assert_awaited_once()

    async def test_wrong_non_ascii_password_records_ip_scoped_failure(self):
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
        scope_key = f"{account_key}:127.0.0.1"
        failed.assert_awaited_once_with(scope_key, "admin-login-fail", 900)
        cleared.assert_not_awaited()
        self.issue_token.assert_not_awaited()

    async def test_locked_attacker_ip_does_not_block_admin_from_other_ip(self):
        redis = FakeRedis()
        with (
            patch.object(rate_limit.redis_client, "_client", redis),
            patch.object(rate_limit, "check_rate_limit", AsyncMock()),
        ):
            attacker = httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=self.app, client=("203.0.113.7", 1234)
                ),
                base_url="http://test",
            )
            admin = httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=self.app, client=("198.51.100.9", 4321)
                ),
                base_url="http://test",
            )
            try:
                for _ in range(5):
                    res = await attacker.post(
                        "/api/admin/login", json={"password": "wrong"}
                    )
                    self.assertEqual(res.status_code, 401)
                locked = await attacker.post(
                    "/api/admin/login", json={"password": "admin-test-password"}
                )
                self.assertEqual(locked.status_code, 429)
                self.assertIn("Retry-After", locked.headers)
                # 已被鎖定的請求不得再累加失敗次數。
                for _ in range(3):
                    res = await attacker.post(
                        "/api/admin/login", json={"password": "wrong"}
                    )
                    self.assertEqual(res.status_code, 429)
                account_key = hashlib.sha256(b"admin").hexdigest()
                attacker_key = (
                    f"ratelimit:lock:admin-login-fail:{account_key}:203.0.113.7"
                )
                self.assertEqual(redis.values[attacker_key], "5")

                res = await admin.post(
                    "/api/admin/login", json={"password": "admin-test-password"}
                )
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual(res.json(), {"token": "admin-token"})
                self.issue_token.assert_awaited_once()
            finally:
                await attacker.aclose()
                await admin.aclose()

    async def test_rate_limited_request_does_not_record_failure(self):
        with (
            patch.object(
                rate_limit,
                "check_rate_limit",
                AsyncMock(side_effect=HTTPException(status_code=429)),
            ),
            patch.object(rate_limit, "check_failure_lockout", AsyncMock()),
            patch.object(rate_limit, "record_failure", AsyncMock()) as failed,
            patch.object(rate_limit, "clear_failures", AsyncMock()),
        ):
            res = await self.client.post(
                "/api/admin/login", json={"password": "wrong"}
            )
        self.assertEqual(res.status_code, 429)
        failed.assert_not_awaited()
        self.issue_token.assert_not_awaited()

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

    async def test_auth_login_admin_attacker_cannot_lock_admin_from_other_ip(self):
        redis = FakeRedis()
        with (
            patch.object(rate_limit.redis_client, "_client", redis),
            patch.object(rate_limit, "check_rate_limit", AsyncMock()),
            patch.object(
                config,
                "get_jwt_secret",
                return_value="unit-test-jwt-secret-at-least-32-characters",
            ),
        ):
            attacker = httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=self.app, client=("203.0.113.80", 1234)
                ),
                base_url="http://test",
            )
            admin = httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=self.app, client=("198.51.100.81", 4321)
                ),
                base_url="http://test",
            )
            try:
                statuses = []
                for _ in range(12):
                    res = await attacker.post(
                        "/api/auth/login",
                        json={"username": "admin", "password": "wrong"},
                    )
                    statuses.append(res.status_code)
                self.assertEqual(statuses[:5], [401] * 5)
                self.assertTrue(all(status == 429 for status in statuses[5:]))
                account_key = hashlib.sha256(b"admin").hexdigest()
                fail_key = (
                    f"ratelimit:lock:admin-login-fail:"
                    f"{account_key}:203.0.113.80"
                )
                self.assertEqual(redis.values[fail_key], "5")

                res = await admin.post(
                    "/api/auth/login",
                    json={
                        "username": "admin",
                        "password": "admin-test-password",
                    },
                )
                self.assertEqual(res.status_code, 200, res.text)
                data = res.json()
                self.assertEqual(data["role"], "admin")
                self.assertEqual(data["adminToken"], "admin-token")
                self.assertTrue(data["token"])
                self.issue_token.assert_awaited_once()
            finally:
                await attacker.aclose()
                await admin.aclose()

    async def test_user_login_account_limit_is_scoped_by_ip(self):
        with (
            patch.object(rate_limit, "check_rate_limit", AsyncMock()) as rate,
            patch.object(
                auth_router.db, "fetch_one", AsyncMock(return_value=None)
            ),
            patch.object(
                auth_router.security, "verify_password", lambda password, hashed: False
            ),
        ):
            res = await self.client.post(
                "/api/auth/login",
                json={"username": "001", "password": "wrong"},
            )
        self.assertEqual(res.status_code, 401)
        account_key = hashlib.sha256(b"001").hexdigest()
        self.assertTrue(
            any(
                c.args
                == (f"{account_key}:127.0.0.1", "login-account", 10, 900)
                for c in rate.await_args_list
            )
        )
        self.assertTrue(
            any(
                c.args == ("127.0.0.1", "login-ip", 200, 900)
                for c in rate.await_args_list
            )
        )

    async def test_trusted_proxy_forwarded_ip_is_used_but_untrusted_header_ignored(
        self,
    ):
        proxied_app = ProxyHeadersMiddleware(self.app, trusted_hosts="10.0.0.254")
        account_key = hashlib.sha256(b"admin").hexdigest()
        with (
            patch.object(rate_limit, "check_rate_limit", AsyncMock()) as rate,
            patch.object(rate_limit, "check_failure_lockout", AsyncMock()),
            patch.object(rate_limit, "record_failure", AsyncMock()) as failed,
        ):
            trusted = httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=proxied_app, client=("10.0.0.254", 1234)
                ),
                base_url="http://test",
            )
            try:
                res = await trusted.post(
                    "/api/admin/login",
                    headers={"X-Forwarded-For": "203.0.113.7"},
                    json={"password": "wrong"},
                )
                self.assertEqual(res.status_code, 401)
            finally:
                await trusted.aclose()
            self.assertEqual(rate.await_args.args[0], "203.0.113.7")
            self.assertEqual(
                failed.await_args.args[0], f"{account_key}:203.0.113.7"
            )

            rate.reset_mock()
            failed.reset_mock()
            untrusted = httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=proxied_app, client=("198.51.100.20", 1234)
                ),
                base_url="http://test",
            )
            try:
                res = await untrusted.post(
                    "/api/admin/login",
                    headers={"X-Forwarded-For": "203.0.113.7"},
                    json={"password": "wrong"},
                )
                self.assertEqual(res.status_code, 401)
            finally:
                await untrusted.aclose()
            self.assertEqual(rate.await_args.args[0], "198.51.100.20")
            self.assertEqual(
                failed.await_args.args[0], f"{account_key}:198.51.100.20"
            )
