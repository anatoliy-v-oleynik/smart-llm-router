import re
import aiosqlite
from app.database import get_db


async def upsert_node(node_type: str, title: str, content: str, status: str = "active") -> int:
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT id FROM memory_nodes WHERE title = ? AND node_type = ? AND status != 'archived'",
            (title, node_type)
        )
        row = await cursor.fetchone()
        if row:
            node_id = row["id"]
            await db.execute(
                "UPDATE memory_nodes SET content = ?, status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (content, status, node_id)
            )
            try:
                await db.execute("DELETE FROM memory_fts WHERE node_id = ?", (node_id,))
                await db.execute(
                    "INSERT INTO memory_fts(node_id, title, content) VALUES (?, ?, ?)",
                    (node_id, title, content)
                )
            except Exception:
                pass
        else:
            cursor = await db.execute(
                "INSERT INTO memory_nodes (node_type, title, content, status, updated_at) VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)",
                (node_type, title, content, status)
            )
            node_id = cursor.lastrowid
            try:
                await db.execute(
                    "INSERT INTO memory_fts(node_id, title, content) VALUES (?, ?, ?)",
                    (node_id, title, content)
                )
            except Exception:
                pass
        await db.commit()
        return node_id
    finally:
        await db.close()


async def add_edge(source_id: int, target_id: int, relation: str = "related_to") -> None:
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT id FROM memory_edges WHERE source_id = ? AND target_id = ? AND relation = ?",
            (source_id, target_id, relation)
        )
        row = await cursor.fetchone()
        if not row:
            await db.execute(
                "INSERT INTO memory_edges (source_id, target_id, relation) VALUES (?, ?, ?)",
                (source_id, target_id, relation)
            )
            await db.commit()
    finally:
        await db.close()


async def get_active_focus(limit: int = 3) -> list[dict]:
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT * FROM memory_nodes WHERE node_type = 'task' AND status = 'active' ORDER BY updated_at DESC LIMIT ?",
            (limit,)
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]
    finally:
        await db.close()


async def complete_active_tasks() -> None:
    db = await get_db()
    try:
        await db.execute(
            "UPDATE memory_nodes SET status = 'done', updated_at = CURRENT_TIMESTAMP WHERE node_type = 'task' AND status = 'active'"
        )
        await db.commit()
    finally:
        await db.close()


async def search_memory(query: str, limit: int = 5) -> list[dict]:
    db = await get_db()
    try:
        node_ids = []
        cleaned = re.sub(r'[^\w\s]', ' ', query)
        words = [w for w in cleaned.split() if len(w) > 2]

        if words:
            match_expr = " OR ".join(words)
            try:
                cursor = await db.execute(
                    "SELECT node_id FROM memory_fts WHERE memory_fts MATCH ? LIMIT ?",
                    (match_expr, limit)
                )
                rows = await cursor.fetchall()
                node_ids = [row["node_id"] for row in rows]
            except Exception:
                node_ids = []

        if not node_ids:
            like_pattern = f"%{query}%"
            cursor = await db.execute(
                "SELECT id FROM memory_nodes WHERE status != 'archived' AND (title LIKE ? OR content LIKE ?) ORDER BY updated_at DESC LIMIT ?",
                (like_pattern, like_pattern, limit)
            )
            rows = await cursor.fetchall()
            node_ids = [row["id"] for row in rows]

        if not node_ids:
            return []

        results = []
        for nid in node_ids:
            cur = await db.execute("SELECT * FROM memory_nodes WHERE id = ?", (nid,))
            node_row = await cur.fetchone()
            if not node_row:
                continue
            node_dict = dict(node_row)

            edge_cur = await db.execute(
                """
                SELECT me.relation, mn.* 
                FROM memory_edges me 
                JOIN memory_nodes mn ON (
                    (me.source_id = ? AND me.target_id = mn.id) OR 
                    (me.target_id = ? AND me.source_id = mn.id)
                )
                WHERE mn.status != 'archived'
                LIMIT 2
                """,
                (nid, nid)
            )
            edge_rows = await edge_cur.fetchall()
            relations = []
            for er in edge_rows:
                er_dict = dict(er)
                relation_type = er_dict.pop("relation", "related_to")
                relations.append({
                    "relation": relation_type,
                    "node": er_dict
                })
            node_dict["relations"] = relations
            results.append(node_dict)

        return results
    finally:
        await db.close()


async def get_full_graph(limit: int = 100) -> dict:
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT * FROM memory_nodes WHERE status != 'archived' ORDER BY updated_at DESC LIMIT ?",
            (limit,)
        )
        node_rows = await cursor.fetchall()
        nodes = [dict(row) for row in node_rows]
        node_ids = {n["id"] for n in nodes}

        edges = []
        if node_ids:
            placeholders = ",".join(["?"] * len(node_ids))
            edge_cursor = await db.execute(
                f"SELECT * FROM memory_edges WHERE source_id IN ({placeholders}) AND target_id IN ({placeholders})",
                list(node_ids) + list(node_ids)
            )
            edge_rows = await edge_cursor.fetchall()
            edges = [dict(row) for row in edge_rows]

        return {"nodes": nodes, "edges": edges}
    finally:
        await db.close()
