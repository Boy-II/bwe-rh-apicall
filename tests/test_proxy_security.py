import io
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException
from PIL import Image

from app.core import auth, db
from app.routers import proxy
from tests.pg_support import PostgresMixin

COMFY_WORKFLOW = {
    "6": {"class_type": "CLIPTextEncode", "inputs": {"text": "a cat"}},
    "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "out"}},
}


def png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, "PNG")
    return buf.getvalue()


class ProxySecurityTests(PostgresMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.app = FastAPI()
        self.app.include_router(proxy.router)
        self.app.dependency_overrides[auth.require_user] = lambda: "u1"
        patches = [
            patch("app.core.rate_limit.check_rate_limit", new=AsyncMock()),
            patch.object(
                proxy.runninghub,
                "post_workflow",
                AsyncMock(return_value={"code": 0, "data": {"taskId": "rh-wf"}}),
            ),
            patch.object(
                proxy.runninghub,
                "post_with_apikey",
                AsyncMock(return_value={"code": 0, "data": {"taskId": "rh-app"}}),
            ),
            patch.object(
                proxy.runninghub,
                "upload_binary",
                AsyncMock(
                    return_value={
                        "code": 0,
                        "msg": "success",
                        "data": {"fileName": "rh.png"},
                    }
                ),
            ),
            patch.object(
                proxy.comfyui, "upload_image", AsyncMock(return_value="comfy.png")
            ),
            patch.object(proxy.comfyui, "submit", AsyncMock(return_value="pid-1")),
        ]
        self.mocks = []
        for item in patches:
            self.mocks.append(item.start())
            self.addCleanup(item.stop)
        self.post_workflow = self.mocks[1]
        self.post_apikey = self.mocks[2]
        self.upload_binary = self.mocks[3]
        self.comfy_upload = self.mocks[4]
        self.comfy_submit = self.mocks[5]
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )
        self.addAsyncCleanup(self.client.aclose)

    async def _card(
        self,
        card_id,
        *,
        card_type="webapp",
        webapp_id="",
        workflow_id="",
        instance_type="default",
        enabled=True,
        hidden=False,
        title="Card",
        comfy_workflow=None,
        editable_fields=None,
    ):
        await db.execute(
            """INSERT INTO cards(
                id, webapp_id, workflow_id, title, card_type, instance_type,
                enabled, hidden, comfy_workflow, editable_fields
            ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
            card_id,
            webapp_id,
            workflow_id,
            title,
            card_type,
            instance_type,
            enabled,
            hidden,
            comfy_workflow or {},
            editable_fields or [],
        )

    async def test_submit_workflow_uses_card_values_and_rejects_client_overrides(
        self,
    ):
        await self._card(
            "wf-plus",
            card_type="workflow",
            workflow_id="wf-real",
            instance_type="plus",
            title="Plus 卡片",
        )
        # Client cannot swap workflowId or upgrade/downgrade instanceType.
        bad = await self.client.post(
            "/api/proxy/submitWorkflowTask",
            json={
                "cardId": "wf-plus",
                "workflowId": "wf-other",
                "instanceType": "plus",
                "nodeInfoList": [],
            },
        )
        self.assertEqual(bad.status_code, 400)
        bad = await self.client.post(
            "/api/proxy/submitWorkflowTask",
            json={
                "cardId": "wf-plus",
                "workflowId": "wf-real",
                "instanceType": "default",
                "nodeInfoList": [],
            },
        )
        self.assertEqual(bad.status_code, 400)
        self.post_workflow.assert_not_awaited()

        ok = await self.client.post(
            "/api/proxy/submitWorkflowTask",
            json={
                "cardId": "wf-plus",
                "workflowId": "wf-real",
                "instanceType": "plus",
                "nodeInfoList": [],
            },
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.post_workflow.assert_awaited_once()
        called_body = self.post_workflow.await_args.args[0]
        self.assertEqual(called_body["workflowId"], "wf-real")
        self.assertEqual(self.post_workflow.await_args.kwargs["instance_type"], "plus")
        row = await db.fetch_one(
            "SELECT card_id, card_title, workflow_id FROM tasks WHERE rh_task_id='rh-wf'"
        )
        self.assertEqual(
            row, {"card_id": "wf-plus", "card_title": "Plus 卡片", "workflow_id": "wf-real"}
        )

        # Omitting client workflowId/instanceType also falls back to card record.
        self.post_workflow.reset_mock()
        self.post_workflow.return_value = {"code": 0, "data": {"taskId": "rh-wf-2"}}
        ok = await self.client.post(
            "/api/proxy/submitWorkflowTask",
            json={"cardId": "wf-plus", "nodeInfoList": []},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(
            self.post_workflow.await_args.args[0]["workflowId"], "wf-real"
        )
        self.assertEqual(self.post_workflow.await_args.kwargs["instance_type"], "plus")

    async def test_submit_workflow_rejects_missing_hidden_disabled_and_wrong_type(
        self,
    ):
        await self._card(
            "wf-hidden",
            card_type="workflow",
            workflow_id="wf-hidden",
            hidden=True,
        )
        await self._card(
            "wf-disabled",
            card_type="workflow",
            workflow_id="wf-disabled",
            enabled=False,
        )
        await self._card("web-card", card_type="webapp", webapp_id="app-1")

        self.assertEqual(
            (
                await self.client.post(
                    "/api/proxy/submitWorkflowTask",
                    json={"workflowId": "wf-any", "nodeInfoList": []},
                )
            ).status_code,
            400,
        )
        for card_id in ("wf-hidden", "wf-disabled", "missing"):
            res = await self.client.post(
                "/api/proxy/submitWorkflowTask",
                json={"cardId": card_id, "nodeInfoList": []},
            )
            self.assertEqual(res.status_code, 404, card_id)
        res = await self.client.post(
            "/api/proxy/submitWorkflowTask",
            json={"cardId": "web-card", "nodeInfoList": []},
        )
        self.assertEqual(res.status_code, 400)
        self.post_workflow.assert_not_awaited()

    async def test_submit_task_uses_card_webapp_and_rejects_overrides(self):
        await self._card(
            "web-1",
            card_type="webapp",
            webapp_id="app-real",
            title="Web 卡片",
        )
        bad = await self.client.post(
            "/api/proxy/submitTask",
            json={
                "cardId": "web-1",
                "webappId": "app-other",
                "nodeInfoList": [],
            },
        )
        self.assertEqual(bad.status_code, 400)
        self.post_apikey.assert_not_awaited()

        ok = await self.client.post(
            "/api/proxy/submitTask",
            json={"cardId": "web-1", "webappId": "app-real", "nodeInfoList": []},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(
            self.post_apikey.await_args.args[1]["webappId"], "app-real"
        )
        row = await db.fetch_one(
            "SELECT card_id, card_title, webapp_id FROM tasks WHERE rh_task_id='rh-app'"
        )
        self.assertEqual(
            row, {"card_id": "web-1", "card_title": "Web 卡片", "webapp_id": "app-real"}
        )

        # Client-supplied empty webappId is ignored; card value is used.
        self.post_apikey.reset_mock()
        self.post_apikey.return_value = {"code": 0, "data": {"taskId": "rh-app-2"}}
        ok = await self.client.post(
            "/api/proxy/submitTask",
            json={"cardId": "web-1", "webappId": "", "nodeInfoList": []},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(
            self.post_apikey.await_args.args[1]["webappId"], "app-real"
        )

        await self._card(
            "web-hidden", card_type="webapp", webapp_id="app-h", hidden=True
        )
        await self._card(
            "web-disabled",
            card_type="webapp",
            webapp_id="app-d",
            enabled=False,
        )
        await self._card(
            "wf-card", card_type="workflow", workflow_id="wf-x"
        )
        self.assertEqual(
            (
                await self.client.post(
                    "/api/proxy/submitTask",
                    json={"webappId": "app-real", "nodeInfoList": []},
                )
            ).status_code,
            400,
        )
        for card_id in ("web-hidden", "web-disabled"):
            res = await self.client.post(
                "/api/proxy/submitTask",
                json={"cardId": card_id, "webappId": "app-real", "nodeInfoList": []},
            )
            self.assertEqual(res.status_code, 404, card_id)
        res = await self.client.post(
            "/api/proxy/submitTask",
            json={"cardId": "wf-card", "webappId": "app-real", "nodeInfoList": []},
        )
        self.assertEqual(res.status_code, 400)

    async def test_comfy_card_requires_enabled_and_not_hidden(self):
        await self._card(
            "comfy-hidden",
            card_type="workflow",
            workflow_id="",
            instance_type="comfyui",
            comfy_workflow=COMFY_WORKFLOW,
            hidden=True,
        )
        await self._card(
            "comfy-disabled",
            card_type="workflow",
            workflow_id="",
            instance_type="comfyui",
            comfy_workflow=COMFY_WORKFLOW,
            enabled=False,
        )
        await self._card(
            "comfy-ok",
            card_type="workflow",
            workflow_id="",
            instance_type="comfyui",
            comfy_workflow=COMFY_WORKFLOW,
            title="本地卡片",
        )
        for card_id in ("comfy-hidden", "comfy-disabled"):
            res = await self.client.post(
                "/api/proxy/submitWorkflowTask",
                json={"cardId": card_id, "nodeInfoList": []},
            )
            self.assertEqual(res.status_code, 404, card_id)
            res = await self.client.post(
                "/api/proxy/getWorkflowJson", json={"cardId": card_id}
            )
            self.assertEqual(res.status_code, 400, card_id)
        self.comfy_submit.assert_not_awaited()

        res = await self.client.post(
            "/api/proxy/getWorkflowJson", json={"cardId": "comfy-ok"}
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(res.json()["data"]["nodeInfoList"])
        res = await self.client.post(
            "/api/proxy/submitWorkflowTask",
            json={"cardId": "comfy-ok", "nodeInfoList": []},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.comfy_submit.assert_awaited_once()

    async def test_admin_token_can_use_hidden_cards_but_users_cannot(self):
        await self._card(
            "wf-hidden-admin",
            card_type="workflow",
            workflow_id="wf-hidden-admin",
            instance_type="plus",
            hidden=True,
        )
        await self._card(
            "web-hidden-admin",
            card_type="webapp",
            webapp_id="app-hidden-admin",
            hidden=True,
        )
        await self._card(
            "comfy-hidden-admin",
            card_type="workflow",
            workflow_id="",
            instance_type="comfyui",
            comfy_workflow=COMFY_WORKFLOW,
            hidden=True,
        )
        await self._card(
            "wf-hidden-disabled",
            card_type="workflow",
            workflow_id="wf-disabled",
            hidden=True,
            enabled=False,
        )
        headers = {"X-Admin-Token": "admin-token"}

        with patch.object(
            proxy.auth, "is_admin_token_valid", AsyncMock(return_value=False)
        ):
            res = await self.client.post(
                "/api/proxy/submitWorkflowTask",
                headers=headers,
                json={"cardId": "wf-hidden-admin", "nodeInfoList": []},
            )
            self.assertEqual(res.status_code, 404)
            res = await self.client.post(
                "/api/proxy/submitTask",
                headers=headers,
                json={
                    "cardId": "web-hidden-admin",
                    "webappId": "app-hidden-admin",
                    "nodeInfoList": [],
                },
            )
            self.assertEqual(res.status_code, 404)
            res = await self.client.post(
                "/api/proxy/getWorkflowJson",
                headers=headers,
                json={"cardId": "comfy-hidden-admin"},
            )
            self.assertEqual(res.status_code, 400)
        self.post_workflow.assert_not_awaited()
        self.post_apikey.assert_not_awaited()
        self.comfy_submit.assert_not_awaited()

        with patch.object(
            proxy.auth, "is_admin_token_valid", AsyncMock(return_value=True)
        ) as admin_check:
            res = await self.client.post(
                "/api/proxy/submitWorkflowTask",
                headers=headers,
                json={"cardId": "wf-hidden-admin", "nodeInfoList": []},
            )
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(
                self.post_workflow.await_args.args[0]["workflowId"],
                "wf-hidden-admin",
            )
            self.assertEqual(
                self.post_workflow.await_args.kwargs["instance_type"], "plus"
            )

            res = await self.client.post(
                "/api/proxy/submitTask",
                headers=headers,
                json={
                    "cardId": "web-hidden-admin",
                    "webappId": "app-hidden-admin",
                    "nodeInfoList": [],
                },
            )
            self.assertEqual(res.status_code, 200, res.text)
            self.assertEqual(
                self.post_apikey.await_args.args[1]["webappId"],
                "app-hidden-admin",
            )

            res = await self.client.post(
                "/api/proxy/getWorkflowJson",
                headers=headers,
                json={"cardId": "comfy-hidden-admin"},
            )
            self.assertEqual(res.status_code, 200, res.text)
            self.assertTrue(res.json()["data"]["nodeInfoList"])

            res = await self.client.post(
                "/api/proxy/submitWorkflowTask",
                headers=headers,
                json={"cardId": "comfy-hidden-admin", "nodeInfoList": []},
            )
            self.assertEqual(res.status_code, 200, res.text)
            self.comfy_submit.assert_awaited_once()

            # Disabled cards stay unavailable even to admins (same as /api/cards).
            res = await self.client.post(
                "/api/proxy/submitWorkflowTask",
                headers=headers,
                json={"cardId": "wf-hidden-disabled", "nodeInfoList": []},
            )
            self.assertEqual(res.status_code, 404)
            self.assertTrue(
                any(
                    call.args == ("admin-token",)
                    for call in admin_check.await_args_list
                )
            )

    async def test_upload_rejects_unknown_target_bad_mime_and_bad_magic(self):
        image = png()
        res = await self.client.post(
            "/api/proxy/uploadFile?target=ftp",
            files={"file": ("a.png", image, "image/png")},
        )
        self.assertEqual(res.status_code, 400)
        res = await self.client.post(
            "/api/proxy/uploadFile",
            files={"file": ("a.txt", b"hello", "text/plain")},
        )
        self.assertEqual(res.status_code, 400)
        res = await self.client.post(
            "/api/proxy/uploadFile",
            files={"file": ("a.png", b"not an image", "image/png")},
        )
        self.assertEqual(res.status_code, 400)
        res = await self.client.post(
            "/api/proxy/uploadFile",
            files={"file": ("a.jpg", image, "image/jpeg")},
        )
        self.assertEqual(res.status_code, 400)
        mp4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 8
        res = await self.client.post(
            "/api/proxy/uploadFile?target=comfyui",
            files={"file": ("a.mp4", mp4, "video/mp4")},
        )
        self.assertEqual(res.status_code, 400)
        res = await self.client.post(
            "/api/proxy/uploadFile",
            files={"file": ("a.png", b"", "image/png")},
        )
        self.assertEqual(res.status_code, 400)
        self.upload_binary.assert_not_awaited()
        self.comfy_upload.assert_not_awaited()

        res = await self.client.post(
            "/api/proxy/uploadFile",
            files={"file": ("a.png", image, "image/png")},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.upload_binary.await_args.args[1], image)
        self.assertEqual(self.upload_binary.await_args.args[2], "image/png")

        res = await self.client.post(
            "/api/proxy/uploadFile",
            files={"file": ("clip.mp4", mp4, "video/mp4")},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.upload_binary.await_args.args[2], "video/mp4")

    async def test_upload_enforces_size_limit_for_both_targets_and_stops_reading(
        self,
    ):
        image = png()
        oversized = image + b"\x00" * 2048
        with patch.object(proxy, "_MAX_UPLOAD_BYTES", 1024):
            for target in ("", "comfyui"):
                url = "/api/proxy/uploadFile" + (
                    f"?target={target}" if target else ""
                )
                res = await self.client.post(
                    url,
                    files={"file": ("big.png", oversized, "image/png")},
                )
                self.assertEqual(res.status_code, 413, target)
        self.upload_binary.assert_not_awaited()
        self.comfy_upload.assert_not_awaited()

        class ChunkedUpload:
            def __init__(self):
                self.calls = 0

            async def read(self, size):
                self.calls += 1
                return b"x" * size

        upload = ChunkedUpload()
        with patch.object(proxy, "_UPLOAD_CHUNK_SIZE", 10):
            with self.assertRaises(HTTPException) as caught:
                await proxy._read_upload_limited(upload, 15)
        self.assertEqual(caught.exception.status_code, 413)
        self.assertEqual(upload.calls, 2)

    async def test_upload_sanitizes_filename_for_both_targets(self):
        image = png()
        res = await self.client.post(
            "/api/proxy/uploadFile",
            files={"file": ("..\\..\\evil name.png", image, "image/png")},
        )
        self.assertEqual(res.status_code, 200, res.text)
        sent_name = self.upload_binary.await_args.args[0]
        self.assertEqual(sent_name, "evil_name.png")

        res = await self.client.post(
            "/api/proxy/uploadFile?target=comfyui",
            files={"file": ("../../run.exe", image, "image/png")},
        )
        self.assertEqual(res.status_code, 200, res.text)
        sent_name = self.comfy_upload.await_args.args[0]
        self.assertEqual(sent_name, "run.png")
