"""RunningHub + AI chat 代理端點，全部需 user token。"""

import json
import logging
import re
import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile

from app.core import auth, config, db
from app.core.rate_limit import rate_limit
from app.schemas import (
    AIChatRequest,
    NodeInfoRequest,
    SubmitTaskRequest,
    SubmitWorkflowRequest,
    TaskQueryRequest,
    WorkflowFormatRequest,
)
from app.services import comfyui, llm, runninghub, model_api, openai_images
from app.services import model_catalog, moss_layout
from pydantic import BaseModel

logger = logging.getLogger(__name__)


def _is_rh_error(resp: dict) -> bool:
    """RH 回應是錯誤 envelope（有 code 且非 0）。"""
    return isinstance(resp.get("code"), int) and resp.get("code") != 0


def _to_float(v) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (ValueError, TypeError):
        return None


def _to_int(v) -> int | None:
    if v is None or v == "":
        return None
    try:
        return int(float(v))
    except (ValueError, TypeError):
        return None


def _clean_node_info_list(items: list) -> list:
    """送 RH 前去除 fieldType / description 等多餘欄位，只留 nodeId/fieldName/fieldValue。

    RH 標準格式只認三個 key，多帶的欄位（如 fieldType: "MASK"）有些情境會被拒絕。
    """
    out: list = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        node_id = it.get("nodeId")
        field_name = it.get("fieldName")
        if node_id is None or field_name is None:
            continue
        out.append(
            {
                "nodeId": str(node_id),
                "fieldName": str(field_name),
                "fieldValue": it.get("fieldValue"),
            }
        )
    return out


router = APIRouter()


# ===== RunningHub =====


@router.post("/api/proxy/getNodeInfo")
async def get_node_info(req: NodeInfoRequest, _user: str = Depends(auth.require_user)):
    return await runninghub.get_node_info(req.webappId)


def _parse_workflow_prompt(prompt_str: str) -> list[dict]:
    """ComfyUI workflow JSON → 扁平 nodeInfoList。
    跳過 wire 連線（list 值），只暴露字面值欄位給前端編輯。
    """
    try:
        prompt = json.loads(prompt_str) if isinstance(prompt_str, str) else prompt_str
    except Exception:
        return []

    out: list[dict] = []
    if not isinstance(prompt, dict):
        return out

    for node_id, node_def in prompt.items():
        if not isinstance(node_def, dict):
            continue
        inputs = node_def.get("inputs") or {}
        meta = node_def.get("_meta") or {}
        title = meta.get("title") or ""
        class_type = node_def.get("class_type") or ""

        for field_name, field_value in inputs.items():
            # 跳過 wire 連線（array reference 如 ["11", 0]）與外掛節點的物件型設定
            if isinstance(field_value, (list, dict)) or field_value is None:
                continue

            # FLOAT 與 BOOLEAN 都歸成 STRING（user 端不需要這兩類；admin 可在前端手動改類型）
            if isinstance(field_value, bool):
                field_type = "STRING"
            elif isinstance(field_value, int):
                field_type = "INT"
            else:
                # float / str / 其他：一律 STRING
                field_type = "STRING"

            out.append(
                {
                    "nodeId": node_id,
                    "fieldName": field_name,
                    "fieldValue": field_value,
                    "fieldType": field_type,
                    "description": f"{title} · {field_name}" if title else field_name,
                    "descriptionEn": f"{class_type}.{field_name}"
                    if class_type
                    else field_name,
                }
            )
    return out


@router.post("/api/proxy/getWorkflowJson")
async def get_workflow_json(
    req: WorkflowFormatRequest,
    request: Request,
    _user: str = Depends(auth.require_user),
):
    """取得 workflow 的可修改節點清單（給管理員設定 editable_fields，或使用者執行時查 default）。

    RH `/api/openapi/getJsonApiFormat` 回 `{code, data: {prompt: "<json string>"}}`
    我們把 prompt JSON 攤平成 nodeInfoList 形式，跟 webapp getNodeInfo 對齊。
    本地 ComfyUI 卡片（帶 cardId）改用卡片內存的 workflow。
    """
    card = await _comfy_card(
        req.cardId, include_hidden=await _is_admin_request(request)
    )
    if card:
        return {"code": 0, "msg": "success", "data": {"nodeInfoList": comfy_node_list(card["comfy_workflow"])}}
    if not req.workflowId:
        raise HTTPException(status_code=400, detail="缺少 workflowId")
    resp = await runninghub.post_with_apikey(
        "/api/openapi/getJsonApiFormat",
        {"workflowId": req.workflowId},
        idempotent=True,
    )
    if resp.get("code") != 0:
        return resp

    data = resp.get("data") or {}
    prompt_str = data.get("prompt") or ""
    node_info_list = _parse_workflow_prompt(prompt_str)
    return {"code": 0, "msg": "success", "data": {"nodeInfoList": node_info_list}}


@router.post(
    "/api/proxy/submitWorkflowTask",
    dependencies=[Depends(rate_limit("submit", limit=30, window_seconds=3600))],
)
async def submit_workflow_task(
    req: SubmitWorkflowRequest,
    request: Request,
    user_id: str = Depends(auth.require_user),
):
    """提交 workflow 任務。
    端點依卡片設定的 instanceType 切換：
      - default(24G) → POST /proxy/<api_key>
      - plus(48G)    → POST /proxy-plus/<api_key>
      - comfyui      → 本地工作站 ComfyUI
    卡片、workflowId、instanceType 一律以後端 cardId 查詢結果為準。
    """
    card = await _active_card(
        req.cardId, include_hidden=await _is_admin_request(request)
    )
    if card["card_type"] != "workflow":
        raise HTTPException(status_code=400, detail="此卡片不是 workflow 應用")
    card_workflow_id = card["workflow_id"] or ""
    if req.workflowId and req.workflowId != card_workflow_id:
        raise HTTPException(status_code=400, detail="workflowId 與卡片設定不一致")
    if (
        "instanceType" in req.model_fields_set
        and req.instanceType != card["instance_type"]
    ):
        raise HTTPException(status_code=400, detail="instanceType 與卡片設定不一致")

    if card["instance_type"] == "comfyui":
        return await _submit_comfy(card, req, user_id)
    if card["instance_type"] not in ("default", "plus"):
        raise HTTPException(status_code=400, detail="卡片 instanceType 無效")
    if not card_workflow_id:
        raise HTTPException(status_code=400, detail="卡片尚未設定 workflowId")

    body = {
        "workflowId": card_workflow_id,
        "nodeInfoList": req.nodeInfoList,
        "retainSeconds": req.retainSeconds,
    }
    resp = await runninghub.post_workflow(body, instance_type=card["instance_type"])

    # 成功才寫進 tasks 表
    if resp.get("code") == 0:
        data = resp.get("data") or {}
        rh_task_id = str(data.get("taskId") or "")
        if rh_task_id:
            try:
                await db.execute(
                    """
                    INSERT INTO tasks (
                        id, user_id, card_id, card_title, card_type,
                        webapp_id, workflow_id, rh_task_id, status,
                        node_input, created_at
                    )
                    VALUES ($1, $2, $3, $4, 'workflow', '', $5, $6, 'QUEUED', $7, $8)
                    """,
                    secrets.token_hex(8),
                    user_id,
                    card["id"],
                    card["title"],
                    card_workflow_id,
                    rh_task_id,
                    req.nodeInfoList,
                    datetime.now(timezone.utc),
                )
            except Exception as e:
                logger.warning("workflow insert 失敗: %s", e)
    return resp


@router.post(
    "/api/proxy/submitTask",
    dependencies=[Depends(rate_limit("submit", limit=30, window_seconds=3600))],
)
async def submit_task(
    req: SubmitTaskRequest,
    request: Request,
    user_id: str = Depends(auth.require_user),
):
    card = await _active_card(
        req.cardId, include_hidden=await _is_admin_request(request)
    )
    if card["card_type"] != "webapp":
        raise HTTPException(status_code=400, detail="此卡片不是 webapp 應用")
    webapp_id = (card["webapp_id"] or "").strip()
    if not webapp_id:
        raise HTTPException(status_code=400, detail="卡片尚未設定 webappId")
    if req.webappId and req.webappId.strip() != webapp_id:
        raise HTTPException(status_code=400, detail="webappId 與卡片設定不一致")
    resp = await runninghub.post_with_apikey(
        "/task/openapi/ai-app/run",
        {"webappId": webapp_id, "nodeInfoList": req.nodeInfoList},
    )
    # 成功才記錄
    if resp.get("code") == 0:
        data = resp.get("data") or {}
        rh_task_id = str(data.get("taskId") or "")
        if rh_task_id:
            try:
                await db.execute(
                    """
                    INSERT INTO tasks (
                        id, user_id, card_id, card_title, webapp_id, rh_task_id,
                        status, node_input, created_at
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, 'QUEUED', $7, $8)
                    """,
                    secrets.token_hex(8),
                    user_id,
                    card["id"],
                    card["title"],
                    webapp_id,
                    rh_task_id,
                    req.nodeInfoList,
                    datetime.now(timezone.utc),
                )
            except Exception as e:
                # 記錄失敗不阻擋使用者
                logger.warning("task insert 失敗: %s", e)
    return resp


@router.post("/api/proxy/cancelTask")
async def cancel_task(req: TaskQueryRequest, user_id: str = Depends(auth.require_user)):
    """取消執行中任務。"""
    task = await _owned_task(req.taskId, user_id)
    if task["provider"] == "openai":
        return await openai_images.cancel(task)
    if task["provider"] == "comfyui":
        await comfyui.cancel(req.taskId)
        await db.execute(
            """UPDATE tasks SET status='CANCELED', error_message='使用者取消', completed_at=NOW()
            WHERE id=$1 AND completed_at IS NULL""",
            task["id"],
        )
        return {"code": 0, "msg": "success"}
    if task["card_type"] == "model":
        raise HTTPException(
            status_code=400, detail="此標準模型未提供取消 API；停止等待不會取消上游任務"
        )
    resp = await runninghub.cancel_task(req.taskId)

    # 成功才標記 DB（用戶自己的任務）
    if resp.get("code") == 0:
        try:
            await db.execute(
                """
                UPDATE tasks
                SET status = 'CANCELED',
                    error_message = '使用者取消',
                    completed_at = NOW()
                WHERE rh_task_id = $1 AND user_id = $2 AND status IN ('QUEUED', 'RUNNING')
                """,
                req.taskId,
                user_id,
            )
        except Exception as e:
            logger.warning("cancel update 失敗: %s", e)

    return resp


@router.post("/api/proxy/queryTaskOutputs")
async def query_task_outputs(
    req: TaskQueryRequest, user_id: str = Depends(auth.require_user)
):
    task = await _owned_task(req.taskId, user_id)
    if task["provider"] == "openai":
        return await openai_images.query(task)
    if task["provider"] == "comfyui":
        return await _query_comfy(task, req.taskId)
    if task["card_type"] == "model":
        data = await model_api.query(req.taskId)
        status = data.get("status") or data.get("taskStatus") or ""
        if status in {"SUCCESS", "FAILED", "CANCEL", "TIMEOUT"}:
            raw_results = data.get("results") or []
            results = [
                {
                    "url": r.get("url") or r.get("outputUrl"),
                    "fileType": r.get("outputType") or r.get("fileType") or "image",
                }
                for r in raw_results
                if isinstance(r, dict) and (r.get("url") or r.get("outputUrl"))
            ]
            if not results and data.get("outputUrl"):
                results = [{"url": data["outputUrl"], "fileType": "image"}]
            usage = data.get("usage") or {}
            await db.execute(
                """UPDATE tasks SET status=$2,results=$3,raw_response=$4,
                cost_time=$5,consume_money=$6,third_party_consume_money=$7,error_message=$8,completed_at=NOW()
                WHERE id=$1""",
                task["id"],
                status,
                results,
                data,
                _to_float(usage.get("taskCostTime")),
                _to_float(usage.get("consumeMoney")),
                _to_float(usage.get("thirdPartyConsumeMoney")),
                None
                if status == "SUCCESS"
                else str(
                    data.get("errorMessage") or data.get("failedReason") or status
                ),
            )
            data["results"] = [
                {"url": r["url"], "outputType": r["fileType"]} for r in results
            ]
        return data
    resp = await runninghub.post_with_bearer(
        "/openapi/v2/query", {"taskId": req.taskId}, idempotent=True
    )

    # RH /v2/query 成功時是 flat shape（無 envelope）；錯誤時才有 {code: -1, msg: ...}
    if not _is_rh_error(resp):
        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        status = data.get("status") or data.get("taskStatus") or ""
        if status in {"SUCCESS", "FAILED", "TIMEOUT"}:
            usage = data.get("usage") or {}
            cost_val = _to_float(usage.get("taskCostTime") or data.get("taskCostTime"))
            consume_coins = _to_int(usage.get("consumeCoins"))
            consume_money = _to_float(usage.get("consumeMoney"))
            third_party_money = _to_float(usage.get("thirdPartyConsumeMoney"))

            results: list = []
            if isinstance(data.get("results"), list):
                results = [
                    {
                        "url": r.get("url"),
                        "fileType": r.get("outputType") or r.get("fileType") or "",
                    }
                    for r in data["results"]
                ]
            elif data.get("fileUrl"):
                results = [
                    {"url": data["fileUrl"], "fileType": data.get("fileType") or ""}
                ]

            error_msg = None
            if status in {"FAILED", "TIMEOUT"}:
                err_code = data.get("errorCode") or ""
                err_text = data.get("errorMessage") or ""
                fr = data.get("failedReason")
                if not err_text and isinstance(fr, str):
                    err_text = fr
                if not err_text and isinstance(fr, dict) and fr:
                    err_text = str(fr)
                if not err_text:
                    err_text = "上游回報 " + status
                error_msg = f"[{err_code}] {err_text}" if err_code else err_text

            try:
                await db.execute(
                    """
                    UPDATE tasks
                    SET status = $2,
                        cost_time = $3,
                        consume_coins = $4,
                        consume_money = $5,
                        third_party_consume_money = $6,
                        results = $7::jsonb,
                        error_message = $8,
                        completed_at = NOW()
                    WHERE rh_task_id = $1 AND user_id = $9 AND completed_at IS NULL
                    """,
                    req.taskId,
                    status,
                    cost_val,
                    consume_coins,
                    consume_money,
                    third_party_money,
                    results,
                    error_msg,
                    user_id,
                )
            except Exception as e:
                logger.warning("task update 失敗: %s", e)
    return resp


# ===== 本地 ComfyUI =====

_COMFY_FILE_FIELDS = {("LoadImage", "image"): "IMAGE", ("LoadImageMask", "image"): "IMAGE"}


def comfy_node_list(workflow) -> list[dict]:
    nodes = _parse_workflow_prompt(workflow)
    for n in nodes:
        class_type = ((workflow.get(n["nodeId"]) or {}).get("class_type")) or ""
        n["fieldType"] = _COMFY_FILE_FIELDS.get((class_type, n["fieldName"]), n["fieldType"])
    return nodes


async def _is_admin_request(request: Request) -> bool:
    """與 /api/cards 相同規則：有效的 admin token 才可操作 hidden 卡片。"""
    return await auth.is_admin_token_valid(
        request.headers.get("X-Admin-Token", "")
    )


async def _active_card(card_id: str | None, *, include_hidden: bool = False) -> dict:
    if not card_id:
        raise HTTPException(status_code=400, detail="缺少 cardId")
    card = await db.fetch_one(
        """SELECT id, title, card_type, webapp_id, workflow_id, instance_type,
                  editable_fields, comfy_workflow
        FROM cards
        WHERE id=$1 AND enabled=TRUE AND ($2 OR hidden=FALSE)""",
        card_id,
        include_hidden,
    )
    if not card:
        raise HTTPException(status_code=404, detail="應用不存在或已停用")
    return card


async def _comfy_card(
    card_id: str | None, *, include_hidden: bool = False
) -> dict | None:
    if not card_id:
        return None
    card = await db.fetch_one(
        """SELECT id, title, editable_fields, comfy_workflow FROM cards
        WHERE id=$1 AND enabled=TRUE AND ($2 OR hidden=FALSE)
          AND card_type='workflow' AND instance_type='comfyui'""",
        card_id,
        include_hidden,
    )
    if card and not card["comfy_workflow"]:
        raise HTTPException(status_code=400, detail="此卡片尚未設定 ComfyUI workflow")
    return card


async def _submit_comfy(card: dict, req: SubmitWorkflowRequest, user_id: str) -> dict:
    if not card["comfy_workflow"]:
        raise HTTPException(status_code=400, detail="此卡片尚未設定 ComfyUI workflow")
    prompt = comfyui.build_prompt(card["comfy_workflow"], card["editable_fields"], req.nodeInfoList)
    prompt_id = await comfyui.submit(prompt)
    await db.execute(
        """INSERT INTO tasks (id, user_id, card_id, card_title, card_type, webapp_id, workflow_id,
        rh_task_id, status, node_input, provider, created_at)
        VALUES ($1, $2, $3, $4, 'workflow', '', '', $5, 'QUEUED', $6, 'comfyui', NOW())""",
        secrets.token_hex(8), user_id, card["id"], card["title"],
        prompt_id, req.nodeInfoList,
    )
    return {"code": 0, "msg": "success", "data": {"taskId": prompt_id}}


def _comfy_response(status: str, results: list, error: str | None) -> dict:
    return {
        "status": status,
        "results": [{"url": r["url"], "outputType": r.get("fileType", "")} for r in results or []],
        "errorMessage": error or "",
    }


async def _query_comfy(task: dict, prompt_id: str) -> dict:
    # 已結束就回傳 DB 結果（TIMEOUT 是前端輪詢逾時標記，任務可能仍在跑，要再查）
    if task["status"] in ("SUCCESS", "FAILED", "CANCELED"):
        return _comfy_response(task["status"], task["results"], task["error_message"])
    r = await comfyui.query(prompt_id)
    if r["status"] == "SUCCESS":
        results = [await comfyui.save_output(f) for f in r["outputs"]]
        await db.execute(
            """UPDATE tasks SET status='SUCCESS', results=$2, error_message=NULL, completed_at=NOW(),
            cost_time=EXTRACT(EPOCH FROM NOW() - created_at) WHERE id=$1""",
            task["id"], results,
        )
        return _comfy_response("SUCCESS", results, None)
    if r["status"] == "FAILED":
        await db.execute(
            """UPDATE tasks SET status='FAILED', error_message=$2, completed_at=NOW(),
            cost_time=EXTRACT(EPOCH FROM NOW() - created_at) WHERE id=$1""",
            task["id"], r["error"],
        )
        return _comfy_response("FAILED", [], r["error"])
    await db.execute("UPDATE tasks SET status=$2 WHERE id=$1 AND completed_at IS NULL", task["id"], r["status"])
    return _comfy_response(r["status"], [], None)


async def _owned_task(task_id: str, user_id: str) -> dict:
    if not task_id:
        raise HTTPException(status_code=400, detail="缺少 taskId")
    task = await db.fetch_one(
        "SELECT id,card_type,provider,status,results,error_message,created_at FROM tasks WHERE rh_task_id=$1 AND user_id=$2",
        task_id,
        user_id,
    )
    if not task:
        raise HTTPException(status_code=404, detail="任務不存在")
    return task


_MAX_UPLOAD_BYTES = 30 * 1024 * 1024
_UPLOAD_CHUNK_SIZE = 1024 * 1024

_UPLOAD_MIME_ALIASES = {
    "image/jpg": "image/jpeg",
    "image/pjpeg": "image/jpeg",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/mp3": "audio/mpeg",
    "audio/x-m4a": "audio/mp4",
    "audio/m4a": "audio/mp4",
    "video/mov": "video/quicktime",
}
_UPLOAD_MIME_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/quicktime": "mov",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/ogg": "ogg",
    "audio/flac": "flac",
    "audio/mp4": "m4a",
    "audio/aac": "aac",
    "audio/webm": "webm",
}
# 宣告的 MIME 必須與檔案開頭魔數相符（kind 由 _detect_upload_kind 判斷）
_UPLOAD_MIME_KIND = {
    "image/png": "png",
    "image/jpeg": "jpeg",
    "image/webp": "webp",
    "image/gif": "gif",
    "video/mp4": "isobmff",
    "video/webm": "ebml",
    "video/quicktime": "isobmff",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/ogg": "ogg",
    "audio/flac": "flac",
    "audio/mp4": "isobmff",
    "audio/aac": "aac",
    "audio/webm": "ebml",
}
_IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
_UPLOAD_TARGET_MIMES = {
    "comfyui": _IMAGE_MIMES,
    "runninghub": set(_UPLOAD_MIME_EXT),
}


def _detect_upload_kind(head: bytes) -> str | None:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "isobmff"
    if len(head) >= 12 and head[4:8] in (b"moov", b"mdat", b"wide", b"free"):
        return "isobmff"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "ebml"
    if head.startswith(b"OggS"):
        return "ogg"
    if head.startswith(b"fLaC"):
        return "flac"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head.startswith(b"ID3"):
        return "mp3"
    if len(head) >= 2 and head[0] == 0xFF:
        if (head[1] & 0xF6) == 0xF0:
            return "aac"
        if (head[1] & 0xE0) == 0xE0:
            return "mp3"
    return None


def _safe_upload_filename(filename: str | None, ext: str) -> str:
    raw = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem = raw.rsplit(".", 1)[0] if "." in raw else raw
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("._-")[:60] or "upload"
    return f"{stem}.{ext}"


async def _read_upload_limited(file: UploadFile, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = await file.read(_UPLOAD_CHUNK_SIZE)
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise HTTPException(
                status_code=413, detail=f"檔案超過 {limit // 1024 // 1024} MB"
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.post(
    "/api/proxy/uploadFile",
    dependencies=[Depends(rate_limit("upload", limit=20, window_seconds=60))],
)
async def upload_file(
    file: UploadFile = File(...),
    target: str = "",
    _user: str = Depends(auth.require_user),
):
    target_key = (target or "").strip().lower()
    if target_key == "":
        target_key = "runninghub"
    if target_key not in _UPLOAD_TARGET_MIMES:
        raise HTTPException(status_code=400, detail="不支援的上傳目標")

    mime = (file.content_type or "").split(";", 1)[0].strip().lower()
    mime = _UPLOAD_MIME_ALIASES.get(mime, mime)
    if mime not in _UPLOAD_TARGET_MIMES[target_key]:
        raise HTTPException(status_code=400, detail="不支援的檔案類型")

    content = await _read_upload_limited(file, _MAX_UPLOAD_BYTES)
    if not content:
        raise HTTPException(status_code=400, detail="檔案為空")
    if _detect_upload_kind(content[:16]) != _UPLOAD_MIME_KIND[mime]:
        raise HTTPException(status_code=400, detail="檔案內容與類型不符")

    filename = _safe_upload_filename(file.filename, _UPLOAD_MIME_EXT[mime])
    if target_key == "comfyui":
        name = await comfyui.upload_image(filename, content, mime)
        return {"code": 0, "msg": "success", "data": {"fileName": name, "fileType": "image"}}
    return await runninghub.upload_binary(filename, content, mime)


@router.post("/api/proxy/getAccountStatus")
async def get_account_status(_user: str = Depends(auth.require_user)):
    return await runninghub.post_with_apikey(
        "/api/user/getAccountStatus", {}, idempotent=True
    )


# ===== AI 聊天 =====


@router.post(
    "/api/proxy/chat",
    dependencies=[Depends(rate_limit("chat", limit=10, window_seconds=60))],
)
async def proxy_chat(req: AIChatRequest, _user: str = Depends(auth.require_user)):
    profile = req.context.get("promptProfile", "generic")
    context = {
        "promptProfile": profile
        if isinstance(profile, str) and profile in model_catalog.PROFILES
        else "generic"
    }
    if req.context.get("cardId"):
        card = await db.fetch_one(
            "SELECT * FROM cards WHERE id=$1 AND enabled=TRUE",
            str(req.context["cardId"]),
        )
        if not card:
            raise HTTPException(status_code=404, detail="應用不存在或已停用")
        context.update(
            cardTitle=card["title"],
            cardLlmNote=card.get("llm_note", ""),
            promptProfile=card["prompt_profile"],
        )
        if card["card_type"] == "model":
            model = model_catalog.get_model(card["model_key"])
            context.update(promptProfile=model["profile"], modelSchema=model["params"])
    nodes = req.context.get("nodeInfoList")
    if isinstance(nodes, list):
        context["nodeInfoList"] = nodes[:60]
    # 合併 image / images：舊欄位若有值，補進 images 列表（最多 2 張）
    images = list(req.images or [])
    if req.image and req.image not in images:
        images.insert(0, req.image)
    images = images[:2]
    text = await llm.chat(
        runninghub.client(),
        message=req.message,
        history=req.history,
        context=context,
        images=images,
    )
    return {"text": text}


class MossDraftRequest(BaseModel):
    draft: dict


@router.post(
    "/api/proxy/compile-moss-layout",
    dependencies=[Depends(rate_limit("layout", 30, 60))],
)
async def compile_moss_layout(
    req: MossDraftRequest, _user: str = Depends(auth.require_user)
):
    try:
        prompt = moss_layout.compile_layout(req.draft)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    return {
        "prompt": prompt,
        "width": req.draft["width"],
        "height": req.draft["height"],
    }


# ===== 設定狀態（不需 auth）=====


@router.get("/api/config/status")
async def get_config_status():
    key = config.RUNNINGHUB_API_KEY
    return {
        "hasApiKey": bool(key) and key != "YOUR_API_KEY_HERE",
        "baseUrl": config.RUNNINGHUB_BASE_URL,
        "pollingInterval": config.POLLING_INTERVAL,
        "maxPollingRetries": config.MAX_POLLING_RETRIES,
    }
