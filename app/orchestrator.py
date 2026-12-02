import asyncio
import json
import time
from typing import List, Dict, Tuple, Any, Optional

from app.database import get_db
from app.memory_graph import (
    get_active_focus,
    search_memory,
    complete_active_tasks,
    upsert_node,
    add_edge,
)


class RollingTPMTracker:
    def __init__(self):
        self._records: Dict[int, List[Tuple[float, int]]] = {}

    def record(self, model_id: int, tokens: int):
        now = time.time()
        if model_id not in self._records:
            self._records[model_id] = []
        cutoff = now - 60.0
        self._records[model_id] = [(ts, t) for ts, t in self._records[model_id] if ts > cutoff]
        self._records[model_id].append((now, tokens))

    def get_used_last_minute(self, model_id: int) -> int:
        now = time.time()
        cutoff = now - 60.0
        if model_id not in self._records:
            return 0
        self._records[model_id] = [(ts, t) for ts, t in self._records[model_id] if ts > cutoff]
        return sum(t for ts, t in self._records[model_id])

    def has_budget(self, model_id: int, max_tokens: int, incoming_tokens: int) -> bool:
        if max_tokens <= 0:
            return True
        used = self.get_used_last_minute(model_id)
        return (used + incoming_tokens) <= int(max_tokens * 0.85)


tpm_tracker = RollingTPMTracker()


async def get_orchestrator_candidates(incoming_tokens: int) -> list[dict]:
    db = await get_db()
    try:
        now = time.time()
        cur = await db.execute(
            """
            SELECT m.*, p.name as provider_name, p.base_url, p.proxy_url,
                   p.id as prov_id, p.cooldown_until
            FROM models m
            JOIN providers p ON p.id = m.provider_id
            WHERE m.is_orchestrator = 1 AND m.enabled = 1 AND m.archived = 0 AND p.enabled = 1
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
                WHERE m.is_orchestrator = 1 AND m.enabled = 1 AND m.archived = 0 AND p.enabled = 1
                """
            )
            rows = [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()

    if not rows:
        return []

    def sort_key(r):
        mid = r.get("id")
        max_tok = r.get("max_input_tokens", 0)
        budget_ok = tpm_tracker.has_budget(mid, max_tok, incoming_tokens)
        primary = r.get("is_primary", 0) or 0
        latency = r.get("avg_latency_ms") if r.get("avg_latency_ms") is not None else (r.get("avg_ttft_ms") if r.get("avg_ttft_ms") is not None else 1500.0)
        return (0 if budget_ok else 1, -primary, latency)

    rows.sort(key=sort_key)
    return rows


async def get_active_prompt(role_tag: str = "orchestrator", prompt_id: Optional[int] = None) -> Optional[dict]:
    db = await get_db()
    try:
        row = None
        if prompt_id is not None:
            cur = await db.execute(
                "SELECT * FROM orchestrator_prompts WHERE id = ? AND is_active = 1",
                (prompt_id,)
            )
            row = await cur.fetchone()
        
        if row is None:
            cur = await db.execute(
                "SELECT * FROM orchestrator_prompts WHERE role_tag = ? AND is_active = 1 ORDER BY id ASC LIMIT 1",
                (role_tag,)
            )
            row = await cur.fetchone()
            
        if row is not None:
            return dict(row)
        return None
    finally:
        await db.close()


async def record_prompt_stat(prompt_id: Optional[int], success: bool):
    if prompt_id is None:
        return
    db = await get_db()
    try:
        if success:
            await db.execute(
                "UPDATE orchestrator_prompts SET success_count = success_count + 1 WHERE id = ?",
                (prompt_id,)
            )
        else:
            await db.execute(
                "UPDATE orchestrator_prompts SET fail_count = fail_count + 1 WHERE id = ?",
                (prompt_id,)
            )
        await db.commit()
    finally:
        await db.close()


async def evolve_prompt(prompt_id: int, call_model_fn, reason: str = "Авто-оптимизация по логам ошибок") -> dict:
    db = await get_db()
    try:
        cur = await db.execute("SELECT * FROM orchestrator_prompts WHERE id = ?", (prompt_id,))
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "error": "Промпт не найден"}
        prompt_row = dict(row)

        role_tag = prompt_row.get("role_tag", "orchestrator")
        current_system_prompt = prompt_row.get("system_prompt", "")

        cur = await db.execute(
            "SELECT * FROM request_logs WHERE status != 'OK' AND status != 'STREAM_OK' ORDER BY id DESC LIMIT 10"
        )
        error_logs = [dict(r) for r in await cur.fetchall()]
    finally:
        await db.close()

    candidates = await get_orchestrator_candidates(500)
    if not candidates:
        return {"ok": False, "error": "Нет активных оркестрантов"}
    model_candidate = candidates[0]

    evolve_system_msg = (
        "You are an expert AI prompt engineer. Improve the given system prompt based on the provided recent error logs. "
        "Return ONLY the new system prompt text without any explanations, markdown code blocks, or wrappers. "
        "Maintain the strict response format (JSON for orchestrator or DELEGATE_TO_ORCHESTRATOR: for chat)."
    )
    evolve_user_msg = (
        f"Role Tag: {role_tag}\n\n"
        f"Current System Prompt:\n{current_system_prompt}\n\n"
        f"Recent Error Logs (last 10 errors):\n{json.dumps(error_logs, ensure_ascii=False, indent=2)}\n\n"
        "Please improve the system prompt to avoid these errors and make it more robust. Return ONLY the raw text of the new system prompt."
    )

    evolve_messages = [
        {"role": "system", "content": evolve_system_msg},
        {"role": "user", "content": evolve_user_msg}
    ]

    try:
        response = await call_model_fn(model_candidate, evolve_messages)
    except Exception as e:
        return {"ok": False, "error": f"Ошибка вызова модели при эволюции: {str(e)}"}

    response_text = ""
    if isinstance(response, dict):
        if "choices" in response and response["choices"]:
            msg = response["choices"][0].get("message", {})
            response_text = msg.get("content", "") or ""
        elif "content" in response:
            response_text = response["content"]
    elif isinstance(response, str):
        response_text = response

    cleaned_prompt = response_text.strip()
    if cleaned_prompt.startswith("```"):
        lines = cleaned_prompt.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned_prompt = "\n".join(lines).strip()

    if not cleaned_prompt:
        return {"ok": False, "error": "Пустой ответ при эволюции промпта"}

    new_version = prompt_row.get("version", 1) + 1

    db = await get_db()
    try:
        await db.execute(
            """
            UPDATE orchestrator_prompts
            SET prev_prompt = system_prompt,
                system_prompt = ?,
                version = ?,
                fail_count = 0,
                last_evolved_reason = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (cleaned_prompt, new_version, reason, prompt_id)
        )
        await db.commit()
    finally:
        await db.close()

    return {"ok": True, "version": new_version}


async def plan_and_update_memory(user_text: str, call_model_fn) -> dict:
    fallback = {
        "intent": "CONTINUE",
        "target_role": "chat",
        "clean_instruction": user_text,
        "task_title": "",
        "task_summary": "",
        "new_facts": [],
        "prompt_id": None
    }

    try:
        focus = await get_active_focus(limit=2)
        recalled = await search_memory(user_text, limit=4)
    except Exception:
        focus = []
        recalled = []

    incoming_tokens = len(user_text) // 4 + 200
    candidates = await get_orchestrator_candidates(incoming_tokens)
    if not candidates:
        return fallback

    orch_candidate = candidates[0]
    cand_prompt_id = orch_candidate.get("prompt_id") if isinstance(orch_candidate, dict) else None

    prompt_row = None
    try:
        prompt_row = await get_active_prompt("orchestrator", cand_prompt_id)
    except Exception:
        pass

    fallback_system_prompt = (
        "You are an Orchestrator AI. Analyze the user request and context, then return ONLY a valid JSON object without markdown wrappers:\n"
        '{"intent": "NEW_TASK|CONTINUE|ROLLBACK", "task_title": "краткое название задачи", "task_summary": "текущий шаг и суть", "new_facts": [{"type": "fact|project|file", "title": "...", "content": "..."}], "target_role": "coding|fast|auto", "clean_instruction": "сжатое и точное ТЗ для исполнителя без лишней воды"}'
    )

    system_prompt = prompt_row["system_prompt"] if prompt_row and prompt_row.get("system_prompt") else fallback_system_prompt
    prompt_id = prompt_row["id"] if prompt_row else cand_prompt_id

    user_prompt = (
        f"Active Focus:\n{json.dumps(focus, ensure_ascii=False)}\n\n"
        f"Recalled Memory:\n{json.dumps(recalled, ensure_ascii=False)}\n\n"
        f"User Request:\n{user_text}"
    )

    plan_messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]

    try:
        response = await call_model_fn(orch_candidate, plan_messages)
    except Exception:
        if prompt_id is not None:
            await record_prompt_stat(prompt_id, False)
            if prompt_row and prompt_row.get("auto_evolve") == 1 and (prompt_row.get("fail_count", 0) + 1) >= 3:
                try:
                    await evolve_prompt(prompt_id, call_model_fn, "Авто-исправление после 3 сбоев парсинга")
                except Exception:
                    pass
        fallback["prompt_id"] = prompt_id
        return fallback

    response_text = ""
    if isinstance(response, dict):
        if "choices" in response and response["choices"]:
            msg = response["choices"][0].get("message", {})
            response_text = msg.get("content", "") or ""
        elif "content" in response:
            response_text = response["content"]
    elif isinstance(response, str):
        response_text = response

    plan_data = None
    try:
        cleaned = response_text.strip()
        if cleaned.startswith("```json"):
            cleaned = cleaned[7:]
        if cleaned.startswith("```"):
            cleaned = cleaned[3:]
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
        cleaned = cleaned.strip()

        start_idx = cleaned.find("{")
        end_idx = cleaned.rfind("}")
        if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
            json_str = cleaned[start_idx:end_idx+1]
            plan_data = json.loads(json_str)
        else:
            plan_data = json.loads(cleaned)
    except Exception:
        if prompt_id is not None:
            await record_prompt_stat(prompt_id, False)
            if prompt_row and prompt_row.get("auto_evolve") == 1 and (prompt_row.get("fail_count", 0) + 1) >= 3:
                try:
                    await evolve_prompt(prompt_id, call_model_fn, "Авто-исправление после 3 сбоев парсинга")
                except Exception:
                    pass
        fallback["prompt_id"] = prompt_id
        return fallback

    if not isinstance(plan_data, dict):
        if prompt_id is not None:
            await record_prompt_stat(prompt_id, False)
            if prompt_row and prompt_row.get("auto_evolve") == 1 and (prompt_row.get("fail_count", 0) + 1) >= 3:
                try:
                    await evolve_prompt(prompt_id, call_model_fn, "Авто-исправление после 3 сбоев парсинга")
                except Exception:
                    pass
        fallback["prompt_id"] = prompt_id
        return fallback

    if prompt_id is not None:
        await record_prompt_stat(prompt_id, True)

    intent = plan_data.get("intent", "CONTINUE").upper()
    task_title = plan_data.get("task_title", "").strip()
    task_summary = plan_data.get("task_summary", "").strip()
    new_facts = plan_data.get("new_facts", [])
    skip_memory = plan_data.get("skip_memory", False)

    try:
        if not skip_memory:
            if intent == "NEW_TASK":
                await complete_active_tasks()

            if task_title:
                task_id = await upsert_node("task", task_title, task_summary, "active")
                if task_id and isinstance(new_facts, list):
                    for fact in new_facts:
                        if isinstance(fact, dict):
                            f_type = fact.get("type", "fact")
                            f_title = fact.get("title", "Fact")
                            f_content = fact.get("content", "")
                            fact_id = await upsert_node(f_type, f_title, f_content)
                            if fact_id:
                                await add_edge(fact_id, task_id, "belongs_to")
    except Exception:
        pass

    if "intent" not in plan_data:
        plan_data["intent"] = "CONTINUE"
    if "target_role" not in plan_data:
        plan_data["target_role"] = "chat"
    if "clean_instruction" not in plan_data:
        plan_data["clean_instruction"] = user_text
    plan_data["prompt_id"] = prompt_id

    return plan_data
