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


async def plan_and_update_memory(user_text: str, call_model_fn) -> dict:
    fallback = {
        "intent": "CONTINUE",
        "target_role": "auto",
        "clean_instruction": user_text,
        "task_title": "",
        "task_summary": "",
        "new_facts": []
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

    system_prompt = (
        "You are an Orchestrator AI. Analyze the user request and context, then return ONLY a valid JSON object without markdown wrappers:\n"
        '{"intent": "NEW_TASK|CONTINUE|ROLLBACK", "task_title": "краткое название задачи", "task_summary": "текущий шаг и суть", "new_facts": [{"type": "fact|project|file", "title": "...", "content": "..."}], "target_role": "coding|fast|auto", "clean_instruction": "сжатое и точное ТЗ для исполнителя без лишней воды"}'
    )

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
        return fallback

    if not isinstance(plan_data, dict):
        return fallback

    intent = plan_data.get("intent", "CONTINUE").upper()
    task_title = plan_data.get("task_title", "").strip()
    task_summary = plan_data.get("task_summary", "").strip()
    new_facts = plan_data.get("new_facts", [])

    try:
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
        plan_data["target_role"] = "auto"
    if "clean_instruction" not in plan_data:
        plan_data["clean_instruction"] = user_text

    return plan_data
