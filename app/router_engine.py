import asyncio
import json
import os
import time
import uuid
from datetime import datetime
from typing import AsyncGenerator, Optional
import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.classifier import classify_request
from app.config import (
    DEBUG_LOG_PATH,
    DEFAULT_TIMEOUT_SEC,
    FIRST_TOKEN_TIMEOUT_SEC,
    IQ_WEIGHT,
    MAX_FALLBACK_SECONDS,
    PENALTY_DECAY_INTERVAL_SEC,
    PENALTY_DECAY_STEP,
    PENALTY_ON_ERROR,
    PENALTY_ON_SLOW,
    PROVIDER_COOLDOWN_SEC,
    TTFT_PENALTY_DIVISOR,
)
from app.database import get_db, get_next_api_key, log_event, set_provider_cooldown
from app.orchestrator import tpm_tracker, plan_and_update_memory, get_active_prompt, record_prompt_stat


def log_debug_to_file(stage: str, data: any):
    """Пишет отладочную информацию в файл."""
    try:
        log_dir = os.path.dirname(DEBUG_LOG_PATH)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(DEBUG_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"\n{'='*80}\n")
            f.write(f"[{timestamp}] {stage}\n")
            f.write(f"{'='*80}\n")
            if isinstance(data, (dict, list)):
                f.write(json.dumps(data, indent=2, ensure_ascii=False))
            else:
                f.write(str(data))
            f.write("\n")
    except Exception as e:
        print(f"Ошибка записи лога: {e}")


def _clean_schema_for_gemini(obj):
    """Рекурсивно очищает схему параметров для Gemini (удаляет strict, $schema, additionalProperties, default, examples, обрабатывает list type)."""
    if isinstance(obj, dict):
        cleaned = {}
        for k, v in obj.items():
            if k in ("strict", "$schema", "additionalProperties", "default", "examples"):
                continue
            if k == "type" and isinstance(v, list):
                non_nulls = [t for t in v if t != "null"]
                cleaned[k] = non_nulls[0] if non_nulls else "string"
            else:
                cleaned[k] = _clean_schema_for_gemini(v)
        return cleaned
    elif isinstance(obj, list):
        return [_clean_schema_for_gemini(item) for item in obj]
    else:
        return obj


def sanitize_body_for_upstream(body: dict, candidate: dict) -> dict:
    """
    Адаптирует тело запроса под особенности конкретного провайдера.
    Защищает от HTTP 400 и чинит битые цепочки tool_calls.
    """
    out = dict(body)
    provider_name = candidate.get("provider_name", "").lower()
    model_id = candidate.get("model_id", "").lower()

    # 1. Умный лимит токенов под конкретную модель/провайдера
    if "max_completion_tokens" in out:
        if "max_tokens" not in out:
            out["max_tokens"] = out["max_completion_tokens"]
        del out["max_completion_tokens"]

    if "max_tokens" not in out or out["max_tokens"] is None:
        out["max_tokens"] = 4096 # Дефолт, если клиент вообще не прислал

    # Умное ограничение: если провайдер строгий — режем лимит
    if "groq" in provider_name:
        if "gpt-oss" in model_id or "qwen" in model_id:
            out["max_tokens"] = min(out["max_tokens"], 8192)
        else:
            out["max_tokens"] = min(out["max_tokens"], 4096)
    elif "gemini" in provider_name:
        out["max_tokens"] = min(out["max_tokens"], 8192)
    # Для AntLing (или других) мы не режем лимит, оставляем как есть.

    # 2. Чистим запрещенные поля
    for key in ["logprobs", "top_logprobs", "logit_bias", "user", "seed", "frequency_penalty", "presence_penalty"]:
        out.pop(key, None)

    # 3. ИСПРАВЛЕНИЕ ИСТОРИИ ИНСТРУМЕНТОВ
    if "messages" in out and isinstance(out["messages"], list):
        fixed_messages = []
        pending_tool_ids = set()

        for msg in out["messages"]:
            m = dict(msg)
            if m.get("content") is None:
                m["content"] = ""

            role = m.get("role")

            # Если это вызов инструмента
            if role == "assistant" and m.get("tool_calls"):
                valid_tcs = []
                for tc in m["tool_calls"]:
                    if isinstance(tc, dict) and "id" in tc:
                        pending_tool_ids.add(tc["id"])
                        if isinstance(tc.get("function", {}).get("arguments"), dict):
                            tc["function"]["arguments"] = json.dumps(tc["function"]["arguments"])
                        valid_tcs.append(tc)
                m["tool_calls"] = valid_tcs

            # Если это ответ инструмента
            elif role == "tool":
                if m.get("tool_call_id") in pending_tool_ids:
                    pending_tool_ids.remove(m["tool_call_id"])
                else:
                    continue # Ответ на несуществующий вызов — пропускаем

            fixed_messages.append(m)

        # Если остались "висячие" вызовы
        if pending_tool_ids and ("groq" in provider_name or "gemini" in provider_name):
            final_msgs = []
            for m in fixed_messages:
                if m.get("role") == "assistant" and m.get("tool_calls"):
                    valid_tcs = [tc for tc in m["tool_calls"] if tc.get("id") not in pending_tool_ids]
                    if valid_tcs:
                        m["tool_calls"] = valid_tcs
                        final_msgs.append(m)
                    elif m.get("content"):
                        del m["tool_calls"]
                        final_msgs.append(m)
                else:
                    final_msgs.append(m)
            out["messages"] = final_msgs
        else:
            out["messages"] = fixed_messages

    if candidate.get("max_input_tokens", 0) > 0 and "messages" in out and isinstance(out["messages"], list):
        if len(out["messages"]) > 10:
            tool_indices = [i for i, m in enumerate(out["messages"]) if m.get("role") == "tool"]
            if len(tool_indices) > 2:
                for i in tool_indices[:-2]:
                    out["messages"][i]["content"] = "[Результат инструмента скрыт для экономии лимита]"

    # 4. Специфичный фикс для Gemini
    if "gemini" in provider_name and "tools" in out:
        valid_tools = []
        for tool in out["tools"]:
            if isinstance(tool, dict) and tool.get("type") == "function":
                func = tool.get("function", {})
                if "parameters" not in func or not isinstance(func["parameters"], dict):
                    func["parameters"] = {"type": "object", "properties": {}}
                valid_tools.append(tool)
        out["tools"] = valid_tools

    return out


def compute_score(row: dict, req_info: dict) -> float:
    iq = float(row["iq_score"] or 5)
    penalty = float(row["penalty"] or 0.0)
    ttft = float(row["avg_ttft_ms"] or 1500.0)

    latency_penalty = min(ttft / TTFT_PENALTY_DIVISOR, 30.0)
    bonus = 0.0

    if req_info["needs_coding"] and row["is_coding"]:
        bonus += 15.0
    if req_info["prefer_fast"] and row["is_fast"]:
        bonus += 20.0
    if req_info["needs_tools"] and row["is_tools"]:
        bonus += 10.0
    if row.get("is_primary") == 1:
        bonus += 25.0

    return (iq * IQ_WEIGHT) + bonus - penalty - latency_penalty


async def get_ranked_candidates(req_info: dict) -> list[dict]:
    db = await get_db()
    try:
        now = time.time()
        cur = await db.execute(
            """
            SELECT m.*, p.name as provider_name, p.base_url, p.proxy_url,
                   p.id as prov_id, p.cooldown_until
            FROM models m
            JOIN providers p ON p.id = m.provider_id
            WHERE m.enabled = 1 AND m.archived = 0 AND p.enabled = 1
              AND (p.cooldown_until IS NULL OR p.cooldown_until < ?)
            """,
            (now,),
        )
        rows = [dict(r) for r in await cur.fetchall()]

        if not rows:
            cur = await db.execute(
                """
                SELECT m.*, p.name as provider_name, p.base_url, p.proxy_url,
                       p.id as prov_id, p.cooldown_until
                FROM models m
                JOIN providers p ON p.id = m.provider_id
                WHERE m.enabled = 1 AND m.archived = 0 AND p.enabled = 1
                ORDER BY p.cooldown_until ASC
                """
            )
            rows = [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()

    if not rows:
        return []

    if req_info["explicit_tag"] is None:
        exact = [r for r in rows if r["model_id"].lower() == req_info["raw_model"].lower()]
        if exact:
            exact.sort(key=lambda r: compute_score(r, req_info), reverse=True)
            return exact

    candidates = rows

    if req_info["needs_vision"]:
        vis = [r for r in candidates if r["is_vision"] == 1]
        if vis:
            candidates = vis

    if req_info.get("needs_audio_in"):
        ain = [r for r in candidates if r.get("is_audio_in") == 1]
        if ain:
            candidates = ain

    if req_info.get("needs_audio_out"):
        aout = [r for r in candidates if r.get("is_audio_out") == 1]
        if aout:
            candidates = aout

    if not req_info.get("needs_audio_in") and not req_info.get("needs_audio_out"):
        non_pure_audio = [
            r for r in candidates
            if not any(k in r["model_id"].lower() for k in ["whisper", "tts", "transcribe", "kokoro", "orpheus", "playai"])
        ]
        if non_pure_audio:
            candidates = non_pure_audio

    if req_info["needs_tools"]:
        tls = [r for r in candidates if r["is_tools"] == 1]
        if tls:
            candidates = tls

    if req_info["explicit_tag"] == "coding":
        cod = [r for r in candidates if r["is_coding"] == 1]
        if cod:
            candidates = cod

    if req_info["explicit_tag"] == "fast":
        fst = [r for r in candidates if r["is_fast"] == 1]
        if fst:
            candidates = fst

    est = req_info.get("estimated_tokens", 0)
    if est > 0:
        filtered = [
            r for r in candidates
            if r.get("max_input_tokens", 0) == 0 or est <= r.get("max_input_tokens", 0)
        ]
        if filtered:
            candidates = filtered

    candidates.sort(
        key=lambda r: (
            tpm_tracker.has_budget(r["id"], r.get("max_input_tokens", 0), est),
            1 if (req_info.get("explicit_tag") == "chat" and r.get("is_fast") == 1) else 0,
            compute_score(r, req_info)
        ),
        reverse=True,
    )
    return candidates


async def record_success(model_db_id: int, ttft_ms: float) -> None:
    db = await get_db()
    try:
        cur = await db.execute("SELECT avg_ttft_ms, penalty FROM models WHERE id = ?", (model_db_id,))
        row = await cur.fetchone()
        if not row:
            return
        old_ttft = float(row["avg_ttft_ms"] or ttft_ms)
        new_ttft = round((old_ttft * 0.7) + (ttft_ms * 0.3), 1)
        if ttft_ms > 6000:
            new_penalty = min(float(row["penalty"]) + PENALTY_ON_SLOW, 200.0)
        else:
            new_penalty = max(float(row["penalty"]) - 15.0, 0.0)

        await db.execute(
            """
            UPDATE models
            SET avg_ttft_ms = ?,
                penalty = ?,
                success_count = success_count + 1,
                last_error = ''
            WHERE id = ?
            """,
            (new_ttft, new_penalty, model_db_id),
        )
        await db.commit()
    finally:
        await db.close()


async def record_failure(model_db_id: int, error_msg: str) -> None:
    db = await get_db()
    try:
        await db.execute(
            """
            UPDATE models
            SET penalty = MIN(penalty + ?, 250.0),
                error_count = error_count + 1,
                last_error = ?
            WHERE id = ?
            """,
            (PENALTY_ON_ERROR, error_msg[:180], model_db_id),
        )
        await db.commit()
    finally:
        await db.close()


async def decay_penalties_loop() -> None:
    while True:
        await asyncio.sleep(PENALTY_DECAY_INTERVAL_SEC)
        try:
            db = await get_db()
            try:
                await db.execute(
                    "UPDATE models SET penalty = MAX(penalty - ?, 0.0) WHERE penalty > 0",
                    (PENALTY_DECAY_STEP,),
                )
                await db.commit()
            finally:
                await db.close()
        except Exception:
            pass


async def _do_upstream_request(
    candidate: dict, 
    body: dict, 
    is_stream: bool, 
    tag_label: str,
    fallback_start: float,
    req_info: Optional[dict] = None
) -> Response:
    api_key = await get_next_api_key(candidate["prov_id"])
    base_url = candidate["base_url"].rstrip("/")
    proxy_url = candidate["proxy_url"] or ""

    log_debug_to_file(f"INCOMING_REQUEST -> {candidate['provider_name']} / {candidate['model_id']}", body)

    upstream_body = sanitize_body_for_upstream(body, candidate)
    upstream_body["model"] = candidate["model_id"]

    log_debug_to_file(f"UPSTREAM_SEND -> {candidate['provider_name']}", upstream_body)

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    client_kwargs = {
        "timeout": httpx.Timeout(DEFAULT_TIMEOUT_SEC, connect=10.0, read=FIRST_TOKEN_TIMEOUT_SEC),
        "follow_redirects": True,
    }
    if proxy_url.strip():
        client_kwargs["proxy"] = proxy_url.strip()

    start_ts = time.perf_counter()

    if not is_stream:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.post(f"{base_url}/chat/completions", json=upstream_body, headers=headers)
            ttft_ms = (time.perf_counter() - start_ts) * 1000.0

            log_debug_to_file(f"UPSTREAM_RESPONSE <- {candidate['provider_name']} (HTTP {resp.status_code})", resp.text[:2000])

            if resp.status_code == 200:
                data = resp.json()
                await record_success(candidate["id"], ttft_ms)
                await log_event(tag_label, candidate["provider_name"], candidate["model_id"], ttft_ms, "OK")
                est_tokens = req_info.get("estimated_tokens", 500) if req_info else 500
                tpm_tracker.record(candidate["id"], est_tokens)
                return data
            else:
                if resp.status_code == 429:
                    await set_provider_cooldown(candidate["prov_id"], PROVIDER_COOLDOWN_SEC)
                err = f"HTTP {resp.status_code}: {resp.text[:140]}"
                await record_failure(candidate["id"], err)
                await log_event(tag_label, candidate["provider_name"], candidate["model_id"], ttft_ms, "FALLBACK", err)
                raise Exception(err)
    else:
        client = httpx.AsyncClient(**client_kwargs)
        try:
            req = client.build_request("POST", f"{base_url}/chat/completions", json=upstream_body, headers=headers)
            resp = await client.send(req, stream=True)
            ttft_ms = (time.perf_counter() - start_ts) * 1000.0

            if resp.status_code != 200:
                err_bytes = await resp.aread()
                await resp.aclose()
                await client.aclose()

                log_debug_to_file(f"UPSTREAM_STREAM_ERR <- {candidate['provider_name']} (HTTP {resp.status_code})", err_bytes.decode('utf-8', 'ignore'))
                
                if resp.status_code == 429:
                    await set_provider_cooldown(candidate["prov_id"], PROVIDER_COOLDOWN_SEC)
                err = f"HTTP {resp.status_code}: {err_bytes.decode('utf-8', 'ignore')[:140]}"
                await record_failure(candidate["id"], err)
                await log_event(tag_label, candidate["provider_name"], candidate["model_id"], ttft_ms, "FALLBACK", err)
                raise Exception(err)

            log_debug_to_file(f"UPSTREAM_STREAM_OK <- {candidate['provider_name']}", "Stream started")
            
            byte_iter = resp.aiter_bytes()
            first_chunk = await anext(byte_iter, None)
            first_token_ms = (time.perf_counter() - start_ts) * 1000.0

            if not first_chunk:
                await resp.aclose()
                await client.aclose()
                err = "Пустой поток от провайдера"
                await record_failure(candidate["id"], err)
                await log_event(tag_label, candidate["provider_name"], candidate["model_id"], first_token_ms, "FALLBACK", err)
                raise Exception(err)

            await record_success(candidate["id"], first_token_ms)
            await log_event(tag_label, candidate["provider_name"], candidate["model_id"], first_token_ms, "STREAM_OK")
            est_tokens = req_info.get("estimated_tokens", 500) if req_info else 500
            tpm_tracker.record(candidate["id"], est_tokens)

            async def stream_generator() -> AsyncGenerator[bytes, None]:
                try:
                    yield first_chunk
                    async for chunk in byte_iter:
                        yield chunk
                finally:
                    try:
                        await resp.aclose()
                    except Exception:
                        pass
                    try:
                        await client.aclose()
                    except Exception:
                        pass

            return StreamingResponse(
                stream_generator(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        except Exception as e:
            try:
                await client.aclose()
            except Exception:
                pass
            raise e


async def _run_fallback_loop(req_info: dict, body: dict, is_stream: bool, tag_label: str):
    candidates = await get_ranked_candidates(req_info)
    if not candidates:
        raise HTTPException(status_code=503, detail="Нет доступных активных моделей в роутере.")

    last_err = "Все модели вернули ошибку"
    fallback_start = time.perf_counter()

    for candidate in candidates:
        if time.perf_counter() - fallback_start > MAX_FALLBACK_SECONDS:
            last_err = f"Фолбэк прерван по таймауту ({MAX_FALLBACK_SECONDS}с). {last_err}"
            break
        try:
            return await _do_upstream_request(candidate, body, is_stream, tag_label, fallback_start, req_info=req_info)
        except Exception as e:
            last_err = str(e)
            continue

    raise HTTPException(status_code=502, detail=f"Все кандидаты недоступны. {last_err}")


async def handle_chat_completions(body: dict):
    req_info = classify_request(body)
    
    requested_model = str(body.get("model", "")).lower()
    has_tools = bool(body.get("tools") or body.get("functions"))
    
    has_images_or_audio = req_info.get("needs_vision", False) or req_info.get("needs_audio_in", False) or req_info.get("needs_audio_out", False)
    if not has_images_or_audio:
        for m in body.get("messages", []):
            content = m.get("content")
            if isinstance(content, list):
                for p in content:
                    if isinstance(p, dict) and p.get("type") in ("image_url", "image", "audio", "input_audio"):
                        has_images_or_audio = True
                        break
            if has_images_or_audio:
                break

    last_user_text = ""
    messages = body.get("messages", [])
    for m in reversed(messages):
        if isinstance(m, dict) and m.get("role") == "user":
            content = m.get("content", "")
            if isinstance(content, str):
                last_user_text = content
            elif isinstance(content, list):
                text_parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
                last_user_text = "\n".join(text_parts)
            break

    async def internal_call_fn(candidate: dict, plan_messages: list):
        return await _do_upstream_request(
            candidate, 
            {
                "model": candidate["model_id"], 
                "messages": plan_messages, 
                "stream": False, 
                "max_tokens": 1024
            }, 
            False, 
            "orchestrator", 
            time.perf_counter()
        )

    is_chat_mode = (requested_model == "chat" or req_info.get("explicit_tag") == "chat")
    via_chat = False

    if is_chat_mode and not has_tools and not has_images_or_audio:
        chat_prompt = await get_active_prompt("chat")
        if chat_prompt and chat_prompt.get("system_prompt") and last_user_text.strip():
            chat_messages = []
            if chat_prompt.get("system_prompt"):
                chat_messages.append({"role": "system", "content": chat_prompt["system_prompt"]})
            non_sys_msgs = [m for m in messages if isinstance(m, dict) and m.get("role") != "system"]
            chat_messages.extend(non_sys_msgs[-4:])

            sub_body = {
                "model": "fast",
                "messages": chat_messages,
                "stream": False,
                "max_tokens": 1024
            }
            sub_req = classify_request(sub_body)
            sub_req["explicit_tag"] = "fast"
            
            try:
                chat_resp = await _run_fallback_loop(sub_req, sub_body, False, "chat_prompt")
                resp_text = ""
                if isinstance(chat_resp, dict) and "choices" in chat_resp and chat_resp["choices"]:
                    msg_obj = chat_resp["choices"][0].get("message", {})
                    resp_text = msg_obj.get("content", "") or ""
                
                resp_text_stripped = resp_text.strip()
                if resp_text_stripped.lower().startswith("delegate_to_orchestrator:"):
                    await record_prompt_stat(chat_prompt["id"], True)
                    delegated_task = resp_text_stripped[len("delegate_to_orchestrator:"):].strip()
                    if not delegated_task:
                        delegated_task = last_user_text
                    last_user_text = delegated_task
                    via_chat = True
                else:
                    await record_prompt_stat(chat_prompt["id"], True)
                    is_stream = bool(body.get("stream", False))
                    if is_stream:
                        async def sse_gen():
                            chunk_data = {
                                "id": f"chat_{uuid.uuid4().hex[:12]}",
                                "object": "chat.completion.chunk",
                                "created": int(time.time()),
                                "model": chat_resp.get("model", "chat"),
                                "choices": [{"index": 0, "delta": {"content": resp_text}, "finish_reason": "stop"}]
                            }
                            yield f"data: {json.dumps(chunk_data, ensure_ascii=False)}\n\n".encode("utf-8")
                            yield b"data: [DONE]\n\n"
                        return StreamingResponse(
                            sse_gen(),
                            media_type="text/event-stream",
                            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
                        )
                    else:
                        return JSONResponse(content=chat_resp)
            except Exception as e:
                pass

    if requested_model == "orchestrator" or via_chat:
        plan = await plan_and_update_memory(last_user_text, internal_call_fn)
        
        target_role = plan.get("target_role", "chat")
        req_info["explicit_tag"] = target_role if target_role in ("coding", "fast", "vision", "tools", "audio-in", "audio-out", "chat") else "chat"
        
        clean_instr = plan.get("clean_instruction")
        if clean_instr and "messages" in body and isinstance(body["messages"], list):
            compressed_messages = []
            orig_messages = body.get("messages", [])
            
            first_system = None
            for m in orig_messages:
                if isinstance(m, dict) and m.get("role") == "system":
                    first_system = m
                    break
            if first_system:
                compressed_messages.append(first_system)
                
            compressed_messages.append({"role": "user", "content": clean_instr})
            
            tail_messages = []
            for m in reversed(orig_messages):
                if isinstance(m, dict):
                    role = m.get("role")
                    if role == "tool" or (role == "assistant" and m.get("tool_calls")):
                        tail_messages.insert(0, m)
                    else:
                        break
            if tail_messages:
                compressed_messages.extend(tail_messages[-4:])
                
            body["messages"] = compressed_messages
            req_info = classify_request(body)
            req_info["explicit_tag"] = target_role if target_role in ("coding", "fast", "vision", "tools", "audio-in", "audio-out", "chat") else "chat"

    is_stream = bool(body.get("stream", False))

    tag_label = req_info["explicit_tag"] or req_info["raw_model"]
    if req_info["needs_vision"]: tag_label = "vision"
    elif req_info["needs_audio_in"]: tag_label = "audio-in"
    elif req_info["needs_audio_out"]: tag_label = "audio-out"
    elif req_info["needs_tools"]: tag_label = "tools+coding"

    result = await _run_fallback_loop(req_info, body, is_stream, tag_label)
    if is_stream:
        return result
    return JSONResponse(content=result)


async def handle_responses(body: dict):
    messages = []
    input_data = body.get("input")
    if isinstance(input_data, str):
        messages.append({"role": "user", "content": input_data})
    elif isinstance(input_data, list):
        for msg in input_data:
            if isinstance(msg, dict):
                role = msg.get("role", "user")
                content = msg.get("content", "")
                if isinstance(content, list):
                    text_parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
                    content = "\n".join(text_parts)

                m = {"role": role, "content": content}

                if "tool_calls" in msg:
                    m["tool_calls"] = msg["tool_calls"]
                if "tool_call_id" in msg:
                    m["tool_call_id"] = msg["tool_call_id"]

                messages.append(m)
    elif "messages" in body:
         messages = body["messages"]

    if not messages:
        messages = [{"role": "user", "content": str(input_data)}]

    chat_body = {
        "model": body.get("model", "auto"),
        "messages": messages,
        "stream": body.get("stream", False),
        "max_tokens": body.get("max_output_tokens", body.get("max_tokens", 1024)),
    }

    if "tools" in body:
        chat_tools = []
        for tool in body["tools"]:
            if isinstance(tool, dict) and tool.get("type") == "function":
                chat_tools.append({
                    "type": "function",
                    "function": {
                        "name": tool.get("name"),
                        "description": tool.get("description", ""),
                        "parameters": tool.get("parameters", {"type": "object", "properties": {}})
                    }
                })
        if chat_tools:
            chat_body["tools"] = chat_tools

    if "tool_choice" in body: chat_body["tool_choice"] = body["tool_choice"]
    if "temperature" in body: chat_body["temperature"] = body["temperature"]

    req_info = classify_request(chat_body)
    is_stream = bool(chat_body.get("stream", False))

    tag_label = "responses"
    if req_info["needs_vision"]: tag_label = "responses+vision"
    elif req_info["needs_tools"]: tag_label = "responses+tools"

    result = await _run_fallback_loop(req_info, chat_body, is_stream, tag_label)

    if not is_stream:
        content = ""
        tool_calls_out = []

        if "choices" in result and len(result["choices"]) > 0:
            msg = result["choices"][0].get("message", {})
            content = msg.get("content") or ""

            if msg.get("tool_calls"):
                for tc in msg["tool_calls"]:
                    tool_calls_out.append({
                        "type": "function_call",
                        "id": tc.get("id"),
                        "name": tc["function"].get("name"),
                        "arguments": tc["function"].get("arguments")
                    })

        output_items = []
        if content:
            output_items.append({
                "type": "message",
                "id": f"msg_{uuid.uuid4().hex[:12]}",
                "role": "assistant",
                "content": [{"type": "text", "text": content}]
            })

        if tool_calls_out:
            output_items.extend(tool_calls_out)

        return JSONResponse(content={
            "id": f"resp_{uuid.uuid4().hex[:12]}",
            "object": "response",
            "created_at": int(time.time()),
            "status": "completed",
            "model": result.get("model", "auto"),
            "output": output_items,
            "usage": result.get("usage", {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0})
        })

    return result


async def handle_audio_transcriptions(form_data: dict, file_bytes: bytes, filename: str, content_type: str):
    req_info = classify_request({"model": form_data.get("model") or "audio-in", "messages": []})
    req_info["needs_audio_in"] = True
    candidates = await get_ranked_candidates(req_info)

    if not candidates:
        raise HTTPException(status_code=503, detail="Нет активных моделей с меткой Audio In")

    last_err = "Ошибка транскрибации"

    for candidate in candidates[:5]:
        api_key = await get_next_api_key(candidate["prov_id"])
        base_url = candidate["base_url"].rstrip("/")
        proxy_url = candidate["proxy_url"] or ""

        data_fields = {k: v for k, v in form_data.items() if k != "model"}
        data_fields["model"] = candidate["model_id"]
        files = {"file": (filename, file_bytes, content_type or "audio/mpeg")}
        headers = {"Authorization": f"Bearer {api_key}"}

        client_kwargs = {"timeout": DEFAULT_TIMEOUT_SEC, "follow_redirects": True}
        if proxy_url.strip():
            client_kwargs["proxy"] = proxy_url.strip()

        start_ts = time.perf_counter()
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(
                    f"{base_url}/audio/transcriptions", data=data_fields, files=files, headers=headers
                )
                ttft_ms = (time.perf_counter() - start_ts) * 1000.0

                if resp.status_code == 200:
                    await record_success(candidate["id"], ttft_ms)
                    await log_event("audio-in", candidate["provider_name"], candidate["model_id"], ttft_ms, "OK")
                    return JSONResponse(content=resp.json())

                if resp.status_code == 429:
                    await set_provider_cooldown(candidate["prov_id"], PROVIDER_COOLDOWN_SEC)
                last_err = f"HTTP {resp.status_code}: {resp.text[:140]}"
                await record_failure(candidate["id"], last_err)
                await log_event("audio-in", candidate["provider_name"], candidate["model_id"], ttft_ms, "FALLBACK", last_err)
        except Exception as e:
            last_err = str(e)[:120]
            await record_failure(candidate["id"], last_err)

    raise HTTPException(status_code=502, detail=f"Audio In недоступен: {last_err}")


async def handle_audio_speech(body: dict):
    req_info = classify_request({"model": body.get("model") or "audio-out", "messages": []})
    req_info["needs_audio_out"] = True
    candidates = await get_ranked_candidates(req_info)

    if not candidates:
        raise HTTPException(status_code=503, detail="Нет активных моделей с меткой Audio Out")

    last_err = "Ошибка генерации речи"

    for candidate in candidates[:5]:
        api_key = await get_next_api_key(candidate["prov_id"])
        base_url = candidate["base_url"].rstrip("/")
        proxy_url = candidate["proxy_url"] or ""

        upstream_body = dict(body)
        upstream_body["model"] = candidate["model_id"]

        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

        client_kwargs = {"timeout": DEFAULT_TIMEOUT_SEC, "follow_redirects": True}
        if proxy_url.strip():
            client_kwargs["proxy"] = proxy_url.strip()

        start_ts = time.perf_counter()
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(f"{base_url}/audio/speech", json=upstream_body, headers=headers)
                ttft_ms = (time.perf_counter() - start_ts) * 1000.0

                if resp.status_code == 200:
                    await record_success(candidate["id"], ttft_ms)
                    await log_event("audio-out", candidate["provider_name"], candidate["model_id"], ttft_ms, "OK")
                    return Response(content=resp.content, media_type=resp.headers.get("content-type", "audio/mpeg"))

                if resp.status_code == 429:
                    await set_provider_cooldown(candidate["prov_id"], PROVIDER_COOLDOWN_SEC)
                last_err = f"HTTP {resp.status_code}: {resp.text[:140]}"
                await record_failure(candidate["id"], last_err)
                await log_event("audio-out", candidate["provider_name"], candidate["model_id"], ttft_ms, "FALLBACK", last_err)
        except Exception as e:
            last_err = str(e)[:120]
            await record_failure(candidate["id"], last_err)

    raise HTTPException(status_code=502, detail=f"Audio Out недоступен: {last_err}")