import json
import time
import aiosqlite
from app.config import DB_PATH


async def get_db() -> aiosqlite.Connection:
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL;")
    await db.execute("PRAGMA foreign_keys=ON;")
    return db


async def init_db() -> None:
    db = await get_db()
    try:
        cursor = await db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='models'")
        row = await cursor.fetchone()
        if row and row["sql"] and "model_id TEXT UNIQUE" in row["sql"]:
            await db.executescript(
                """
                CREATE TABLE models_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider_id INTEGER NOT NULL,
                    model_id TEXT NOT NULL,
                    is_vision INTEGER DEFAULT 0,
                    is_coding INTEGER DEFAULT 0,
                    is_tools INTEGER DEFAULT 0,
                    is_fast INTEGER DEFAULT 0,
                    is_audio_in INTEGER DEFAULT 0,
                    is_audio_out INTEGER DEFAULT 0,
                    is_orchestrator INTEGER DEFAULT 0,
                    iq_score INTEGER DEFAULT 5,
                    avg_ttft_ms REAL DEFAULT 1500.0,
                    penalty REAL DEFAULT 0.0,
                    success_count INTEGER DEFAULT 0,
                    error_count INTEGER DEFAULT 0,
                    last_error TEXT DEFAULT '',
                    last_checked REAL DEFAULT 0,
                    enabled INTEGER DEFAULT 1,
                    archived INTEGER DEFAULT 0,
                    archive_reason TEXT DEFAULT '',
                    max_input_tokens INTEGER DEFAULT 0,
                    is_primary INTEGER DEFAULT 0,
                    UNIQUE(provider_id, model_id),
                    FOREIGN KEY(provider_id) REFERENCES providers(id) ON DELETE CASCADE
                );
                INSERT INTO models_new SELECT * FROM models;
                DROP TABLE models;
                ALTER TABLE models_new RENAME TO models;
                """
            )

        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS providers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                base_url TEXT NOT NULL,
                api_keys TEXT NOT NULL,
                key_index INTEGER DEFAULT 0,
                proxy_url TEXT DEFAULT '',
                only_free INTEGER DEFAULT 1,
                enabled INTEGER DEFAULT 1,
                cooldown_until REAL DEFAULT 0,
                created_at REAL DEFAULT (unixepoch())
            );

            CREATE TABLE IF NOT EXISTS models (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider_id INTEGER NOT NULL,
                model_id TEXT NOT NULL,
                is_vision INTEGER DEFAULT 0,
                is_coding INTEGER DEFAULT 0,
                is_tools INTEGER DEFAULT 0,
                is_fast INTEGER DEFAULT 0,
                is_audio_in INTEGER DEFAULT 0,
                is_audio_out INTEGER DEFAULT 0,
                is_orchestrator INTEGER DEFAULT 0,
                iq_score INTEGER DEFAULT 5,
                avg_ttft_ms REAL DEFAULT 1500.0,
                penalty REAL DEFAULT 0.0,
                success_count INTEGER DEFAULT 0,
                error_count INTEGER DEFAULT 0,
                last_error TEXT DEFAULT '',
                last_checked REAL DEFAULT 0,
                enabled INTEGER DEFAULT 1,
                archived INTEGER DEFAULT 0,
                archive_reason TEXT DEFAULT '',
                max_input_tokens INTEGER DEFAULT 0,
                is_primary INTEGER DEFAULT 0,
                UNIQUE(provider_id, model_id),
                FOREIGN KEY(provider_id) REFERENCES providers(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS request_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL DEFAULT (unixepoch()),
                requested_tag TEXT,
                selected_provider TEXT,
                selected_model TEXT,
                ttft_ms REAL,
                status TEXT,
                details TEXT
            );

            CREATE TABLE IF NOT EXISTS memory_nodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                node_type TEXT DEFAULT 'fact',
                title TEXT NOT NULL,
                content TEXT DEFAULT '',
                status TEXT DEFAULT 'active',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS memory_edges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id INTEGER NOT NULL,
                target_id INTEGER NOT NULL,
                relation TEXT DEFAULT 'related_to',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(source_id) REFERENCES memory_nodes(id) ON DELETE CASCADE,
                FOREIGN KEY(target_id) REFERENCES memory_nodes(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS orchestrator_prompts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                role_tag TEXT DEFAULT 'orchestrator',
                system_prompt TEXT NOT NULL,
                prev_prompt TEXT DEFAULT '',
                version INTEGER DEFAULT 1,
                is_active INTEGER DEFAULT 1,
                auto_evolve INTEGER DEFAULT 1,
                success_count INTEGER DEFAULT 0,
                fail_count INTEGER DEFAULT 0,
                last_evolved_reason TEXT DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )

        # Мягкое добавление новых колонок в существующую БД
        for col_sql in [
            "ALTER TABLE models ADD COLUMN archived INTEGER DEFAULT 0",
            "ALTER TABLE models ADD COLUMN archive_reason TEXT DEFAULT ''",
            "ALTER TABLE models ADD COLUMN is_audio_in INTEGER DEFAULT 0",
            "ALTER TABLE models ADD COLUMN is_audio_out INTEGER DEFAULT 0",
            "ALTER TABLE models ADD COLUMN is_orchestrator INTEGER DEFAULT 0",
            "ALTER TABLE providers ADD COLUMN cooldown_until REAL DEFAULT 0",
            "ALTER TABLE models ADD COLUMN max_input_tokens INTEGER DEFAULT 0",
            "ALTER TABLE models ADD COLUMN is_primary INTEGER DEFAULT 0",
            "ALTER TABLE models ADD COLUMN prompt_id INTEGER DEFAULT NULL",
        ]:
            try:
                await db.execute(col_sql)
            except Exception:
                pass

        try:
            cursor = await db.execute("SELECT COUNT(*) as c FROM orchestrator_prompts")
            row = await cursor.fetchone()
            if not row or row["c"] == 0:
                await db.executemany(
                    """
                    INSERT INTO orchestrator_prompts (name, role_tag, system_prompt)
                    VALUES (?, ?, ?)
                    """,
                    [
                        (
                            "Фронт-деск Чат (диспетчер идей)",
                            "chat",
                            "Ты — лёгкий ассистент-диспетчер на входе в систему. Если пользователь просто общается, здоровается или задаёт общий вопрос — ответь сам кратко и дружелюбно. Если пользователь ставит задачу (написать/исправить код, разобрать файл, создать план, выполнить действие через инструменты) или сформулировал идею для реализации — НЕ выполняй её сам, а верни СТРОГО одну строку формата: DELEGATE_TO_ORCHESTRATOR: <чёткая и структурированная формулировка задачи без воды>.",
                        ),
                        (
                            "Архитектор кода (1 файл = 1 шаг)",
                            "orchestrator",
                            'Ты — Думающий Оркестрант. Твоя цель — разбить задачу под слабую модель-исполнителя на ОДИН атомарный шаг строго по 1 файлу. Верни ТОЛЬКО валидный JSON без markdown-обёрток: {"intent": "NEW_TASK|CONTINUE|ROLLBACK", "skip_memory": false, "task_title": "краткое название", "task_summary": "суть шага", "new_facts": [{"type": "project|file|fact", "title": "...", "content": "..."}], "target_role": "coding|vision|tools|fast", "clean_instruction": "точное ТЗ для исполнителя строго на 1 целевой файл без лишней истории"}.',
                        ),
                        (
                            "Быстрый диспетчер (для слабых моделей 6k TPM)",
                            "orchestrator",
                            'Ты — компактный Оркестрант для моделей с жёстким лимитом токенов. Верни ТОЛЬКО JSON: {"intent": "NEW_TASK|CONTINUE|ROLLBACK", "skip_memory": false, "task_title": "...", "task_summary": "...", "new_facts": [], "target_role": "fast|coding|tools", "clean_instruction": "максимально сжатое ТЗ в 2-3 предложения"}.',
                        ),
                        (
                            "Аналитик документов и RAG",
                            "orchestrator",
                            'Ты — Оркестрант анализа документов. Извлеки ключевые сущности в граф памяти и сформируй запрос на анализ. Верни ТОЛЬКО JSON: {"intent": "NEW_TASK|CONTINUE|ROLLBACK", "skip_memory": false, "task_title": "...", "task_summary": "...", "new_facts": [{"type": "project|file|fact", "title": "...", "content": "..."}], "target_role": "fast|tools", "clean_instruction": "..."}.',
                        ),
                    ],
                )
        except Exception:
            pass

        try:
            await db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(node_id UNINDEXED, title, content, tokenize='unicode61')")
        except Exception:
            pass

        await db.commit()
    finally:
        await db.close()


async def get_next_api_key(provider_id: int) -> str:
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT api_keys, key_index FROM providers WHERE id = ?", (provider_id,)
        )
        row = await cursor.fetchone()
        if not row:
            return ""
        keys = [k.strip() for k in json.loads(row["api_keys"]) if k.strip()]
        if not keys:
            return ""
        idx = row["key_index"] % len(keys)
        next_idx = (idx + 1) % len(keys)
        await db.execute(
            "UPDATE providers SET key_index = ? WHERE id = ?", (next_idx, provider_id)
        )
        await db.commit()
        return keys[idx]
    finally:
        await db.close()


async def log_event(
    requested_tag: str,
    provider_name: str,
    model_id: str,
    ttft_ms: float,
    status: str,
    details: str = "",
) -> None:
    from app.config import LOG_KEEP_COUNT
    db = await get_db()
    try:
        await db.execute(
            """
            INSERT INTO request_logs
            (timestamp, requested_tag, selected_provider, selected_model, ttft_ms, status, details)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (time.time(), requested_tag, provider_name, model_id, round(ttft_ms, 1), status, details),
        )
        
        # Чистим не каждый раз, а когда накопилось вдвое больше лимита
        cur = await db.execute("SELECT COUNT(*) as c FROM request_logs")
        total = (await cur.fetchone())["c"]
        if total > LOG_KEEP_COUNT * 2:
            await db.execute(
                "DELETE FROM request_logs WHERE id NOT IN "
                "(SELECT id FROM request_logs ORDER BY id DESC LIMIT ?)",
                (LOG_KEEP_COUNT,),
            )
        await db.commit()
    finally:
        await db.close()


async def set_provider_cooldown(provider_id: int, seconds: int) -> None:
    db = await get_db()
    try:
        until = time.time() + seconds
        await db.execute(
            "UPDATE providers SET cooldown_until = ? WHERE id = ?", (until, provider_id)
        )
        await db.commit()
    finally:
        await db.close()


async def clear_archived_models() -> int:
    db = await get_db()
    try:
        cur = await db.execute("DELETE FROM models WHERE archived = 1")
        deleted = cur.rowcount
        await db.commit()
        return deleted
    finally:
        await db.close()