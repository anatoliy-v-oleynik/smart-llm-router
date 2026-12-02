import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.classifier import classify_request
from app.config import ROUTER_API_KEY
from app.database import clear_archived_models, get_db, init_db
from app.memory_graph import complete_active_tasks, get_full_graph
from app.orchestrator import evolve_prompt, plan_and_update_memory, tpm_tracker
from app.router_engine import (
    _do_upstream_request,
    compute_score,
    decay_penalties_loop,
    handle_audio_speech,
    handle_audio_transcriptions,
    handle_chat_completions,
    handle_responses,
)
from app.scanner import infer_capabilities, probe_single_model, sync_provider_models


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    task = asyncio.create_task(decay_penalties_loop())
    yield
    task.cancel()


app = FastAPI(title="Smart LLM Router", lifespan=lifespan)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    # Пропускаем логирование статики и частых запросов состояния
    if request.url.path not in ("/api/state", "/static/app.js", "/static/index.html", "/"):
        print(f"[INCOMING] {request.method} {request.url.path}")
    response = await call_next(request)
    return response


STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def verify_router_key(authorization: Optional[str] = Header(None)):
    if not ROUTER_API_KEY:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    token = authorization.split(" ", 1)[1].strip()
    if token != ROUTER_API_KEY:
        raise HTTPException(status_code=403, detail="Invalid ROUTER_API_KEY")


# --- Pydantic схемы для GUI ---


class ProviderCreate(BaseModel):
    name: str
    base_url: str
    api_keys_text: str
    proxy_url: str = ""
    only_free: bool = True


class ProviderUpdate(BaseModel):
    name: str
    base_url: str
    api_keys_text: str
    proxy_url: str = ""
    only_free: bool = True
    enabled: bool = True


class ModelPatch(BaseModel):
    is_vision: Optional[int] = None
    is_coding: Optional[int] = None
    is_tools: Optional[int] = None
    is_fast: Optional[int] = None
    is_audio_in: Optional[int] = None
    is_audio_out: Optional[int] = None
    is_orchestrator: Optional[int] = None
    iq_score: Optional[int] = None
    enabled: Optional[int] = None
    penalty: Optional[float] = None
    archived: Optional[int] = None
    archive_reason: Optional[str] = None
    max_input_tokens: Optional[int] = None
    is_primary: Optional[int] = None
    prompt_id: Optional[int] = None


class PromptCreate(BaseModel):
    name: str
    role_tag: str = "orchestrator"
    system_prompt: str
    is_active: int = 1
    auto_evolve: int = 1


class PromptUpdate(BaseModel):
    name: Optional[str] = None
    role_tag: Optional[str] = None
    system_prompt: Optional[str] = None
    is_active: Optional[int] = None
    auto_evolve: Optional[int] = None


class ManualModelCreate(BaseModel):
    provider_id: int
    model_id: str


# --- Графовая память ---


@app.get("/api/memory/graph")
async def api_get_memory_graph():
    return await get_full_graph(limit=100)


@app.post("/api/memory/complete")
async def api_complete_memory():
    await complete_active_tasks()
    return {"status": "ok"}


@app.delete("/api/memory/node/{node_id}")
async def api_delete_memory_node(node_id: int):
    db = await get_db()
    try:
        await db.execute("DELETE FROM memory_nodes WHERE id = ?", (node_id,))
        try:
            await db.execute("DELETE FROM memory_fts WHERE id = ?", (node_id,))
        except Exception:
            try:
                await db.execute("DELETE FROM memory_fts WHERE rowid = ?", (node_id,))
            except Exception:
                pass
        await db.commit()
    finally:
        await db.close()
    return {"status": "ok"}


# --- Веб-интерфейс ---


@app.get("/")
async def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


# --- OpenAI-совместимый API ---


@app.get("/v1/models", dependencies=[Depends(verify_router_key)])
async def list_virtual_models():
    virtual = [
        {"id": "chat", "object": "model", "owned_by": "smart-router"},
        {"id": "orchestrator", "object": "model", "owned_by": "smart-router"},
        {"id": "coding", "object": "model", "owned_by": "smart-router"},
        {"id": "vision", "object": "model", "owned_by": "smart-router"},
        {"id": "tools", "object": "model", "owned_by": "smart-router"},
        {"id": "fast", "object": "model", "owned_by": "smart-router"},
        {"id": "audio-in", "object": "model", "owned_by": "smart-router"},
        {"id": "audio-out", "object": "model", "owned_by": "smart-router"},
    ]
    db = await get_db()
    try:
        cur = await db.execute("SELECT DISTINCT model_id FROM models WHERE enabled = 1 AND archived = 0")
        for r in await cur.fetchall():
            virtual.append({"id": r["model_id"], "object": "model", "owned_by": "upstream"})
    finally:
        await db.close()
    return {"object": "list", "data": virtual}


@app.post("/v1/chat/completions", dependencies=[Depends(verify_router_key)])
async def chat_completions(body: dict):
    return await handle_chat_completions(body)


def convert_responses_to_chat(body: dict) -> dict:
    chat_body = {}
    for key in ["model", "tools", "temperature"]:
        if key in body:
            chat_body[key] = body[key]
    
    chat_body["stream"] = False

    if "max_output_tokens" in body:
        chat_body["max_tokens"] = body["max_output_tokens"]
    elif "max_tokens" in body:
        chat_body["max_tokens"] = body["max_tokens"]

    messages = []
    instructions = body.get("instructions")
    if instructions:
        messages.append({"role": "system", "content": instructions})

    inp = body.get("input")
    if isinstance(inp, str):
        messages.append({"role": "user", "content": inp})
    elif isinstance(inp, list):
        for item in inp:
            if isinstance(item, dict):
                item_type = item.get("type")
                if item_type == "message" or ("role" in item and "content" in item and item_type != "function_call_output"):
                    role = item.get("role", "user")
                    content = item.get("content", "")
                    messages.append({"role": role, "content": content})
                elif item_type == "function_call_output":
                    call_id = item.get("call_id", item.get("id", ""))
                    output = item.get("output", "")
                    messages.append({
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": str(output)
                    })
    chat_body["messages"] = messages
    return chat_body


@app.post("/v1/responses", dependencies=[Depends(verify_router_key)])
async def responses_endpoint(body: dict):
    client_stream = body.get("stream", False)
    chat_body = convert_responses_to_chat(body)
    
    res = await handle_chat_completions(chat_body)
    
    text = ""
    tool_calls = None
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    resp_model = chat_body.get("model", "auto")

    if isinstance(res, dict):
        choices = res.get("choices", [])
        if choices:
            msg = choices[0].get("message", {})
            text = msg.get("content") or ""
            tool_calls = msg.get("tool_calls")
        usage = res.get("usage", usage)
        resp_model = res.get("model", resp_model)

    output_list = [
        {
            "id": f"msg_{int(time.time())}",
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}]
        }
    ]
    if tool_calls:
        for tc in tool_calls:
            func = tc.get("function", {})
            output_list.append({
                "id": tc.get("id", f"call_{int(time.time())}"),
                "type": "function_call",
                "name": func.get("name", ""),
                "arguments": func.get("arguments", "{}"),
                "call_id": tc.get("id", "")
            })

    if client_stream:
        async def event_generator():
            if text:
                yield f"event: response.output_text.delta\ndata: {json.dumps({'type': 'response.output_text.delta', 'delta': text})}\n\n"
            completed_obj = {
                "id": f"resp_{int(time.time())}",
                "object": "response",
                "created_at": int(time.time()),
                "status": "completed",
                "model": resp_model,
                "output": output_list,
                "usage": usage
            }
            yield f"event: response.completed\ndata: {json.dumps(completed_obj)}\n\n"
        
        return StreamingResponse(event_generator(), media_type="text/event-stream")
    else:
        return {
            "id": f"resp_{int(time.time())}",
            "object": "response",
            "created_at": int(time.time()),
            "status": "completed",
            "model": resp_model,
            "output": output_list,
            "usage": usage
        }


@app.post("/v1/audio/transcriptions", dependencies=[Depends(verify_router_key)])
async def audio_transcriptions(request: Request, file: UploadFile = File(...)):
    form = await request.form()
    form_dict = {k: str(v) for k, v in form.items() if k != "file"}
    file_bytes = await file.read()
    return await handle_audio_transcriptions(
        form_dict, file_bytes, file.filename or "audio.mp3", file.content_type or "audio/mpeg"
    )


@app.post("/v1/audio/speech", dependencies=[Depends(verify_router_key)])
async def audio_speech(body: dict):
    return await handle_audio_speech(body)


@app.delete("/api/logs")
@app.post("/api/logs/clear")
async def clear_logs_endpoint():
    db = await get_db()
    try:
        await db.execute("DELETE FROM request_logs")
        await db.commit()
    finally:
        await db.close()
    return {"status": "ok"}


# --- Внутреннее API для управления из GUI ---


@app.get("/api/state")
async def get_full_state():
    db = await get_db()
    try:
        p_cur = await db.execute("SELECT * FROM providers ORDER BY id DESC")
        providers = []
        for row in await p_cur.fetchall():
            d = dict(row)
            keys = json.loads(d["api_keys"]) if d["api_keys"] else []
            d["keys_count"] = len(keys)
            d["api_keys_text"] = "\n".join(keys)
            providers.append(d)

        m_cur = await db.execute(
            """
            SELECT m.*, p.name as provider_name, p.enabled as provider_enabled
            FROM models m
            JOIN providers p ON p.id = m.provider_id
            """
        )
        dummy_req = classify_request({"model": "chat", "messages": []})
        models = []
        for row in await m_cur.fetchall():
            d = dict(row)
            d["live_score"] = round(compute_score(d, dummy_req), 1)
            models.append(d)

        models.sort(
            key=lambda x: (
                not x.get("archived", 0),
                x.get("enabled", 0),
                x.get("provider_enabled", 0),
                x["live_score"],
            ),
            reverse=True,
        )

        l_cur = await db.execute("SELECT * FROM request_logs ORDER BY id DESC LIMIT 40")
        logs = [dict(r) for r in await l_cur.fetchall()]

        pr_cur = await db.execute("SELECT * FROM orchestrator_prompts ORDER BY role_tag ASC, id ASC")
        prompts = [dict(r) for r in await pr_cur.fetchall()]

        return {"providers": providers, "models": models, "logs": logs, "prompts": prompts}
    finally:
        await db.close()


@app.post("/api/providers")
async def add_provider(item: ProviderCreate):
    keys = [k.strip() for k in item.api_keys_text.splitlines() if k.strip()]
    if not keys:
        raise HTTPException(status_code=400, detail="Добавьте хотя бы один API-ключ")

    db = await get_db()
    try:
        cur = await db.execute(
            """
            INSERT INTO providers (name, base_url, api_keys, proxy_url, only_free, enabled)
            VALUES (?, ?, ?, ?, ?, 1)
            """,
            (
                item.name.strip(),
                item.base_url.strip().rstrip("/"),
                json.dumps(keys),
                item.proxy_url.strip(),
                int(item.only_free),
            ),
        )
        await db.commit()
        prov_id = cur.lastrowid
    finally:
        await db.close()

    sync_res = await sync_provider_models(prov_id)
    return {"ok": True, "provider_id": prov_id, "sync": sync_res}


@app.put("/api/providers/{provider_id}")
async def update_provider(provider_id: int, item: ProviderUpdate):
    keys = [k.strip() for k in item.api_keys_text.splitlines() if k.strip()]
    db = await get_db()
    try:
        await db.execute(
            """
            UPDATE providers
            SET name = ?, base_url = ?, api_keys = ?, proxy_url = ?, only_free = ?, enabled = ?
            WHERE id = ?
            """,
            (
                item.name.strip(),
                item.base_url.strip().rstrip("/"),
                json.dumps(keys),
                item.proxy_url.strip(),
                int(item.only_free),
                int(item.enabled),
                provider_id,
            ),
        )
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}


@app.delete("/api/providers/{provider_id}")
async def delete_provider(provider_id: int):
    db = await get_db()
    try:
        await db.execute("DELETE FROM providers WHERE id = ?", (provider_id,))
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}


@app.post("/api/providers/{provider_id}/sync")
async def api_sync_provider(provider_id: int):
    return await sync_provider_models(provider_id)


@app.post("/api/models/manual")
async def add_manual_model(item: ManualModelCreate):
    caps = infer_capabilities({"id": item.model_id.strip()})
    db = await get_db()
    try:
        await db.execute(
            """
            INSERT OR IGNORE INTO models
            (provider_id, model_id, is_vision, is_coding, is_tools, is_fast, is_audio_in, is_audio_out, iq_score, enabled, archived, archive_reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, '')
            """,
            (
                item.provider_id,
                item.model_id.strip(),
                caps["is_vision"],
                caps["is_coding"],
                caps["is_tools"],
                caps["is_fast"],
                caps["is_audio_in"],
                caps["is_audio_out"],
                caps["iq_score"],
            ),
        )
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}


@app.patch("/api/models/{model_id}")
async def patch_model(model_id: int, patch: ModelPatch):
    updates = {k: v for k, v in patch.model_dump().items() if v is not None}
    if not updates:
        return {"ok": True}

    db = await get_db()
    try:
        if updates.get("is_primary") == 1:
            cur = await db.execute("SELECT provider_id FROM models WHERE id = ?", (model_id,))
            row = await cur.fetchone()
            if row:
                provider_id = row["provider_id"]
                await db.execute("UPDATE models SET is_primary = 0 WHERE provider_id = ?", (provider_id,))

        set_clause = ", ".join(f"{k} = ?" for k in updates.keys())
        values = list(updates.values()) + [model_id]
        await db.execute(f"UPDATE models SET {set_clause} WHERE id = ?", values)
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}


@app.delete("/api/models/archived")
async def clear_archived():
    deleted = await clear_archived_models()
    return {"ok": True, "deleted": deleted}


@app.delete("/api/models/{model_id}")
async def delete_model(model_id: int):
    db = await get_db()
    try:
        await db.execute("DELETE FROM models WHERE id = ?", (model_id,))
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}


@app.post("/api/models/{model_id}/probe")
async def api_probe_model(model_id: int):
    return await probe_single_model(model_id)


@app.post("/api/test-all")
@app.post("/api/probe-all")
async def api_probe_all():
    db = await get_db()
    try:
        cur = await db.execute(
            """
            SELECT m.id FROM models m
            JOIN providers p ON p.id = m.provider_id
            WHERE m.enabled = 1 AND m.archived = 0 AND p.enabled = 1
            """
        )
        ids = [r["id"] for r in await cur.fetchall()]
    finally:
        await db.close()

    results = []
    for mid in ids:
        res = await probe_single_model(mid)
        results.append({"id": mid, **res})

    return {"ok": True, "tested": len(results), "results": results}


# --- Управление промптами оркестратора ---


@app.get("/api/prompts")
async def api_get_prompts():
    db = await get_db()
    try:
        cur = await db.execute(
            """
            SELECT p.*, (SELECT COUNT(*) FROM models m WHERE m.prompt_id = p.id) as models_count
            FROM orchestrator_prompts p
            ORDER BY p.role_tag ASC, p.id ASC
            """
        )
        return [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()


@app.post("/api/prompts")
async def api_create_prompt(item: PromptCreate):
    db = await get_db()
    try:
        cur = await db.execute(
            """
            INSERT INTO orchestrator_prompts (name, role_tag, system_prompt, is_active, auto_evolve)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                item.name.strip(),
                item.role_tag.strip(),
                item.system_prompt,
                int(item.is_active),
                int(item.auto_evolve),
            ),
        )
        await db.commit()
        prompt_id = cur.lastrowid
    finally:
        await db.close()
    return {"ok": True, "prompt_id": prompt_id}


@app.patch("/api/prompts/{prompt_id}")
async def api_patch_prompt(prompt_id: int, patch: PromptUpdate):
    updates = {k: v for k, v in patch.model_dump().items() if v is not None}
    if not updates:
        return {"ok": True}

    db = await get_db()
    try:
        cur = await db.execute("SELECT * FROM orchestrator_prompts WHERE id = ?", (prompt_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Промпт не найден")
        current_row = dict(row)

        if "system_prompt" in updates and updates["system_prompt"] != current_row.get("system_prompt"):
            updates["prev_prompt"] = current_row.get("system_prompt", "")
            updates["version"] = current_row.get("version", 1) + 1

        set_clauses = []
        values = []
        for k, v in updates.items():
            set_clauses.append(f"{k} = ?")
            values.append(v)
        
        set_clauses.append("updated_at = CURRENT_TIMESTAMP")
        values.append(prompt_id)

        sql = f"UPDATE orchestrator_prompts SET {', '.join(set_clauses)} WHERE id = ?"
        await db.execute(sql, values)
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}


@app.delete("/api/prompts/{prompt_id}")
async def api_delete_prompt(prompt_id: int):
    db = await get_db()
    try:
        await db.execute("UPDATE models SET prompt_id = NULL WHERE prompt_id = ?", (prompt_id,))
        await db.execute("DELETE FROM orchestrator_prompts WHERE id = ?", (prompt_id,))
        await db.commit()
    finally:
        await db.close()
    return {"ok": True}


@app.post("/api/prompts/{prompt_id}/rollback")
async def api_rollback_prompt(prompt_id: int):
    db = await get_db()
    try:
        cur = await db.execute("SELECT * FROM orchestrator_prompts WHERE id = ?", (prompt_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Промпт не найден")
        r = dict(row)
        prev = r.get("prev_prompt", "")
        if not prev:
            raise HTTPException(status_code=400, detail="Нет предыдущей версии для отката (prev_prompt пуст)")

        current_sys = r.get("system_prompt", "")
        new_version = r.get("version", 1) + 1

        await db.execute(
            """
            UPDATE orchestrator_prompts
            SET system_prompt = ?,
                prev_prompt = ?,
                version = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (prev, current_sys, new_version, prompt_id)
        )
        await db.commit()
    finally:
        await db.close()
    return {"ok": True, "version": new_version}


@app.post("/api/prompts/{prompt_id}/evolve")
async def api_evolve_prompt_endpoint(prompt_id: int):
    async def call_fn(candidate, msgs):
        return await _do_upstream_request(
            candidate,
            {
                "model": candidate["model_id"],
                "messages": msgs,
                "stream": False,
                "max_tokens": 1024,
            },
            False,
            "orchestrator",
            time.perf_counter(),
        )
    return await evolve_prompt(prompt_id, call_fn, "Ручной запуск эволюции из UI")