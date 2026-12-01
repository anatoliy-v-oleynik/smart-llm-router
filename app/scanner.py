import re
import time
import httpx
from app.database import get_db, get_next_api_key


def classify_probe_error(status_code: int, body_text: str) -> tuple[bool, str]:
    low = body_text.lower()

    if status_code == 404 or "no longer available" in low or "not found" in low:
        return True, "Устарела или удалена провайдером (HTTP 404)"

    if status_code == 402 or "billing" in low or "payment" in low or "credit" in low:
        return True, "Требуется пополнение баланса / платный тариф"

    if status_code == 429 and (
        "exceeded your current quota" in low
        or "free_tier" in low
        or "limit: 0" in low
        or ("quota" in low and "rate" not in low)
    ):
        return True, "Нулевая бесплатная квота (нужен платный план)"

    if status_code in (400, 403) and (
        "not supported" in low
        or "permission" in low
        or "access denied" in low
        or "does not support" in low
    ):
        return True, f"Не поддерживается в данном режиме (HTTP {status_code})"

    if status_code == 503 or "high demand" in low or "overloaded" in low:
        return False, "Временная перегрузка сервера (HTTP 503)"

    if status_code == 429:
        return False, "Временный лимит запросов в минуту (HTTP 429)"

    return False, f"Временный сбой HTTP {status_code}: {body_text[:100]}"


def infer_capabilities(item: dict, provider_name: str = "") -> dict:
    model_id = item.get("id", "") if isinstance(item, dict) else str(item)
    m = model_id.lower()
    desc = (item.get("description") or item.get("displayName") or "").lower() if isinstance(item, dict) else ""
    text_blob = f"{m} {desc} {provider_name.lower()}"

    arch = (item.get("architecture") or {}) if isinstance(item, dict) else {}
    in_mods = [x.lower() for x in (arch.get("input_modalities") or [])]
    out_mods = [x.lower() for x in (arch.get("output_modalities") or [])]
    supp_params = [x.lower() for x in (item.get("supported_parameters") or [])] if isinstance(item, dict) else []

    # Улучшенное определение Tools
    if supp_params:
        is_tools = int(any(p in ("tools", "tool_choice", "function_calling") for p in supp_params))
    else:
        is_tools = int(not any(k in m for k in ["whisper", "tts", "transcribe", "embed", "guard"]))

    audio_in_patterns = [
        r"whisper", r"transcribe", r"stt", r"asr", r"voxtral",
        r"sensevoice", r"audio-preview", r"native-audio"
    ]
    is_audio_in = int(("audio" in in_mods) or any(re.search(p, text_blob) for p in audio_in_patterns))

    audio_out_patterns = [
        r"tts", r"speech", r"kokoro", r"orpheus", r"bark",
        r"playai", r"audio-preview", r"native-audio"
    ]
    is_audio_out = int(("audio" in out_mods) or any(re.search(p, text_blob) for p in audio_out_patterns))

    is_pure_audio = any(k in m for k in ["whisper", "tts", "transcribe", "kokoro", "orpheus", "playai"])

    vision_patterns = [
        r"-vl", r"vision", r"4\.6v", r"4\.5v", r"pixtral", r"llava",
        r"gemini-1\.5", r"gemini-2", r"gemini-pro-vision",
        r"gpt-4o", r"gpt-4-turbo", r"claude-3", r"internvl", r"minicpm-v", r"multimodal"
    ]
    is_vision = 0 if is_pure_audio else int(("image" in in_mods) or any(re.search(p, text_blob) for p in vision_patterns))

    coding_patterns = [
        r"coder", r"deepseek", r"qwen-3-235b", r"qwen3\.8", r"gpt-oss-120b",
        r"glm-4\.7", r"glm-4\.6", r"nemotron", r"claude", r"r1", r"qwq", r"llama-3\.3-70b"
    ]
    is_coding = 0 if is_pure_audio else int(any(re.search(p, text_blob) for p in coding_patterns))

    fast_patterns = [
        r"flash", r"mini", r"8b", r"7b", r"3b", r"instant", r"nano", r"lite", r"haiku", r"turbo"
    ]
    is_fast = int(any(re.search(p, m) for p in fast_patterns))

    iq = 5
    if any(k in m for k in ["235b", "405b", "120b", "r1", "deepseek-v3", "deepseek-chat", "deepseek-reasoner", "glm-4.7"]):
        iq = 9
    elif any(k in m for k in ["70b", "72b", "coder", "qwq", "nemotron", "glm-4.6"]):
        iq = 8
    elif any(k in m for k in ["32b", "27b", "24b", "mixtral", "flash", "whisper-large"]):
        iq = 7
    elif any(k in m for k in ["8b", "7b", "3b", "mini", "nano"]):
        iq = 4

    max_input_tokens = 0
    if "groq" in text_blob:
        max_input_tokens = 6500 if any(k in m for k in ["70b", "qwen", "llama-3.3"]) else 12000
    elif "gemini" in text_blob:
        max_input_tokens = 250000

    return {
        "is_vision": is_vision,
        "is_coding": is_coding,
        "is_tools": is_tools,
        "is_fast": is_fast,
        "is_audio_in": is_audio_in,
        "is_audio_out": is_audio_out,
        "iq_score": iq,
        "max_input_tokens": max_input_tokens,
    }


def make_http_client(proxy_url: str = "", timeout: float = 20.0) -> httpx.AsyncClient:
    kwargs = {"timeout": timeout, "follow_redirects": True}
    if proxy_url and proxy_url.strip():
        kwargs["proxy"] = proxy_url.strip()
    return httpx.AsyncClient(**kwargs)


async def sync_provider_models(provider_id: int) -> dict:
    db = await get_db()
    try:
        cur = await db.execute("SELECT * FROM providers WHERE id = ?", (provider_id,))
        provider = await cur.fetchone()
        if not provider:
            return {"ok": False, "error": "Провайдер не найден"}

        api_key = await get_next_api_key(provider_id)
        base_url = provider["base_url"].rstrip("/")
        proxy_url = provider["proxy_url"] or ""
        only_free = bool(provider["only_free"])

        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

        async with make_http_client(proxy_url, timeout=20.0) as client:
            resp = await client.get(f"{base_url}/models", headers=headers)
            if resp.status_code != 200:
                return {
                    "ok": False,
                    "error": f"HTTP {resp.status_code}: {resp.text[:200]}",
                }
            data = resp.json()

        raw_models = data.get("data", []) if isinstance(data, dict) else []
        added = 0
        updated = 0

        for item in raw_models:
            model_id = item.get("id", "") if isinstance(item, dict) else str(item)
            if not model_id:
                continue

            if only_free and "openrouter.ai" in base_url.lower():
                if not model_id.endswith(":free"):
                    continue

            low = model_id.lower()
            if any(skip in low for skip in [
                "embed", "dall-e", "flux", "moderation", "-image", "robotics"
            ]):
                continue

            caps = infer_capabilities(item)

            cur = await db.execute(
                "SELECT id FROM models WHERE provider_id = ? AND model_id = ?",
                (provider_id, model_id),
            )
            exists = await cur.fetchone()
            if not exists:
                max_input_tokens = 0
                low_base = base_url.lower()
                if "groq" in low_base:
                    max_input_tokens = 6500
                elif "generativelanguage.googleapis.com" in low_base:
                    max_input_tokens = 250000
                else:
                    max_input_tokens = 0

                await db.execute(
                    """
                    INSERT INTO models
                    (provider_id, model_id, is_vision, is_coding, is_tools, is_fast, is_audio_in, is_audio_out, iq_score, max_input_tokens, enabled, archived, archive_reason)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, '')
                    """,
                    (
                        provider_id,
                        model_id,
                        caps["is_vision"],
                        caps["is_coding"],
                        caps["is_tools"],
                        caps["is_fast"],
                        caps["is_audio_in"],
                        caps["is_audio_out"],
                        caps["iq_score"],
                        max_input_tokens,
                    ),
                )
                added += 1
            else:
                updated += 1

        await db.commit()
        return {"ok": True, "added": added, "existing": updated, "total_fetched": len(raw_models)}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        await db.close()


async def probe_single_model(model_db_id: int) -> dict:
    db = await get_db()
    try:
        cur = await db.execute(
            """
            SELECT m.*, p.base_url, p.proxy_url, p.id as prov_id
            FROM models m
            JOIN providers p ON p.id = m.provider_id
            WHERE m.id = ?
            """,
            (model_db_id,),
        )
        row = await cur.fetchone()
        if not row:
            return {"ok": False, "error": "Модель не найдена"}

        low_id = row["model_id"].lower()
        if any(k in low_id for k in ["whisper", "transcribe"]):
            await db.execute(
                "UPDATE models SET last_checked = ?, last_error = '' WHERE id = ?",
                (time.time(), model_db_id),
            )
            await db.commit()
            return {"ok": True, "ttft_ms": row["avg_ttft_ms"]}

        api_key = await get_next_api_key(row["prov_id"])
        base_url = row["base_url"].rstrip("/")
        proxy_url = row["proxy_url"] or ""
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        if any(k in low_id for k in ["tts", "kokoro", "orpheus", "playai"]):
            start_ts = time.perf_counter()
            async with make_http_client(proxy_url, timeout=18.0) as client:
                resp = await client.post(
                    f"{base_url}/audio/speech",
                    json={"model": row["model_id"], "input": "ok", "voice": "alloy"},
                    headers=headers,
                )
                ttft_ms = (time.perf_counter() - start_ts) * 1000.0
                if resp.status_code == 200:
                    await db.execute(
                        """
                        UPDATE models SET avg_ttft_ms = ?, penalty = 0, archived = 0, archive_reason = '',
                        enabled = 1, success_count = success_count + 1, last_error = '', last_checked = ?
                        WHERE id = ?
                        """,
                        (round(ttft_ms, 1), time.time(), model_db_id),
                    )
                    await db.commit()
                    return {"ok": True, "ttft_ms": round(ttft_ms, 1)}
                else:
                    should_archive, reason = classify_probe_error(resp.status_code, resp.text)
                    if should_archive:
                        await db.execute(
                            "UPDATE models SET archived = 1, enabled = 0, archive_reason = ?, last_error = ?, last_checked = ? WHERE id = ?",
                            (reason, reason, time.time(), model_db_id),
                        )
                    else:
                        await db.execute(
                            "UPDATE models SET penalty = MIN(penalty + 25, 200), last_error = ?, last_checked = ? WHERE id = ?",
                            (reason, time.time(), model_db_id),
                        )
                    await db.commit()
                    return {"ok": False, "error": reason}

        payload = {
            "model": row["model_id"],
            "messages": [{"role": "user", "content": "Reply with one word: ok"}],
            "max_tokens": 5,
            "temperature": 0,
        }

        start_ts = time.perf_counter()
        async with make_http_client(proxy_url, timeout=18.0) as client:
            resp = await client.post(f"{base_url}/chat/completions", json=payload, headers=headers)
            ttft_ms = (time.perf_counter() - start_ts) * 1000.0

            if resp.status_code != 200:
                should_archive, reason = classify_probe_error(resp.status_code, resp.text)
                if should_archive:
                    await db.execute(
                        """
                        UPDATE models
                        SET archived = 1,
                            enabled = 0,
                            archive_reason = ?,
                            last_error = ?,
                            last_checked = ?
                        WHERE id = ?
                        """,
                        (reason, reason, time.time(), model_db_id),
                    )
                else:
                    await db.execute(
                        """
                        UPDATE models
                        SET penalty = MIN(penalty + 25, 200),
                            error_count = error_count + 1,
                            last_error = ?,
                            last_checked = ?
                        WHERE id = ?
                        """,
                        (reason, time.time(), model_db_id),
                    )
                await db.commit()
                return {"ok": False, "archived": should_archive, "error": reason}

            tools_supported = row["is_tools"]
            tool_payload = {
                "model": row["model_id"],
                "messages": [{"role": "user", "content": "Call ping tool"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "ping",
                            "description": "Ping test",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                "max_tokens": 20,
            }
            try:
                t_resp = await client.post(
                    f"{base_url}/chat/completions", json=tool_payload, headers=headers
                )
                if t_resp.status_code == 200:
                    tools_supported = 1
                elif t_resp.status_code in (400, 404, 422):
                    tools_supported = 0
            except Exception:
                pass

            await db.execute(
                """
                UPDATE models
                SET avg_ttft_ms = ?,
                    is_tools = ?,
                    penalty = 0,
                    archived = 0,
                    archive_reason = '',
                    enabled = 1,
                    success_count = success_count + 1,
                    last_error = '',
                    last_checked = ?
                WHERE id = ?
                """,
                (round(ttft_ms, 1), tools_supported, time.time(), model_db_id),
            )
            await db.commit()
            return {
                "ok": True,
                "ttft_ms": round(ttft_ms, 1),
                "is_tools": bool(tools_supported),
            }

    except Exception as e:
        err_str = f"Сетевая ошибка / таймаут: {str(e)[:120]}"
        await db.execute(
            """
            UPDATE models
            SET penalty = MIN(penalty + 25, 200),
                error_count = error_count + 1,
                last_error = ?,
                last_checked = ?
            WHERE id = ?
            """,
            (err_str, time.time(), model_db_id),
        )
        await db.commit()
        return {"ok": False, "error": err_str}
    finally:
        await db.close()