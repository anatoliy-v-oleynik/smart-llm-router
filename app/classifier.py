import json


def classify_request(body: dict) -> dict:
    """
    Определяет профиль запроса без вызова LLM:
    - requested_model: auto, vision, coding, tools, fast, audio-in, audio-out или реальное имя
    - needs_vision: есть ли картинки
    - needs_audio_in: есть ли входящее аудио / запрос на STT
    - needs_audio_out: требуется ли голосовой ответ / TTS
    - needs_tools: переданы ли MCP-инструменты
    """
    raw_model = (body.get("model") or "auto").strip()
    low_model = raw_model.lower()
    messages = body.get("messages") or []
    has_tools = bool(body.get("tools") or body.get("functions"))
    modalities = [m.lower() for m in (body.get("modalities") or [])]

    has_image = False
    has_audio_in = False
    has_audio_out = ("audio" in modalities) or bool(body.get("audio"))
    total_chars = 0
    combined_text = []

    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    ptype = part.get("type", "")
                    if ptype in ("image_url", "image", "input_image"):
                        has_image = True
                    elif ptype in ("input_audio", "audio"):
                        has_audio_in = True
                    elif ptype == "text":
                        txt = part.get("text", "")
                        total_chars += len(txt)
                        combined_text.append(txt)
        elif isinstance(content, str):
            total_chars += len(content)
            combined_text.append(content)

    full_text = "\n".join(combined_text).lower()

    explicit_tag = None
    if low_model in ("auto", "smart", "default"):
        explicit_tag = "auto"
    elif low_model in ("vision", "tag-vision"):
        explicit_tag = "vision"
    elif low_model in ("coding", "code", "tag-coding"):
        explicit_tag = "coding"
    elif low_model in ("tools", "agent", "mcp"):
        explicit_tag = "tools"
    elif low_model in ("fast", "chat", "lite"):
        explicit_tag = "fast"
    elif low_model in ("audio-in", "stt", "whisper", "transcribe"):
        explicit_tag = "audio-in"
    elif low_model in ("audio-out", "tts", "speech"):
        explicit_tag = "audio-out"

    needs_vision = has_image or (explicit_tag == "vision")
    needs_audio_in = has_audio_in or (explicit_tag == "audio-in")
    needs_audio_out = has_audio_out or (explicit_tag == "audio-out")
    needs_tools = has_tools or (explicit_tag == "tools")

    code_markers = ["```", "def ", "function ", "class ", "import ", "docker", "select ", "error:", "traceback"]
    looks_like_code = any(marker in full_text for marker in code_markers) or total_chars > 1200

    needs_coding = (explicit_tag == "coding") or (
        not needs_vision and not needs_audio_in and not needs_audio_out and (needs_tools or looks_like_code)
    )
    prefer_fast = (explicit_tag == "fast") or (
        explicit_tag == "auto"
        and not needs_vision
        and not needs_audio_in
        and not needs_audio_out
        and not needs_tools
        and not looks_like_code
        and total_chars < 400
    )

    body_json_str = json.dumps(body, ensure_ascii=False)
    estimated_tokens = len(body_json_str) // 3

    return {
        "raw_model": raw_model,
        "explicit_tag": explicit_tag,
        "needs_vision": needs_vision,
        "needs_audio_in": needs_audio_in,
        "needs_audio_out": needs_audio_out,
        "needs_tools": needs_tools,
        "needs_coding": needs_coding,
        "prefer_fast": prefer_fast,
        "estimated_tokens": estimated_tokens,
    }
