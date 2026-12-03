"""Cursor Agent CLI reader (<config>/chats/<md5(cwd)>/<agentId>/store.db -> IR).

Reads the model-context messages (root field 1) of a chat; see writers/cursor_agent.py for
the store layout. Rows point at the chat's store.db.
"""
import glob
import json
import os
import sqlite3

from ..ir import add_event, finalize, new_ir, text_block, touch_ts
from ..writers.cursor_agent import chats_root, top_level_refs


def default_root():
    return chats_root()


def _meta_json(agent_dir):
    try:
        with open(os.path.join(agent_dir, "meta.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def list_sessions(root=None):
    root = os.path.expanduser(root or default_root())
    out = []
    for db in glob.glob(os.path.join(root, "*", "*", "store.db")):
        agent_dir = os.path.dirname(db)
        m = _meta_json(agent_dir)
        sid = os.path.basename(agent_dir)
        updated = int(m.get("updatedAtMs") or os.path.getmtime(db) * 1000)
        out.append({"source": "cursor-agent", "id": sid, "title": (m.get("title") or sid[:8])[:120],
                    "cwd": m.get("cwd"), "created_at_ms": int(m.get("createdAtMs") or 0),
                    "updated_at_ms": updated, "path": db})
    out.sort(key=lambda r: r["updated_at_ms"] or 0, reverse=True)
    return out


def _resolve(root, session, path):
    if path:
        return path if path.endswith("store.db") else os.path.join(path, "store.db")
    rows = list_sessions(root)
    for r in rows:
        if not session or r["id"] == session or r["id"].startswith(session):
            return r["path"]
    raise ValueError("cursor-agent session not found: %r" % session)


def _blocks(content):
    if isinstance(content, str):
        return [text_block(content)] if content else []
    out = []
    for p in content or []:
        t = p.get("type")
        if t == "text" and p.get("text"):
            out.append(text_block(p["text"]))
        elif t == "reasoning" and p.get("text"):
            out.append({"type": "reasoning", "text": p["text"]})
        elif t == "tool-call":
            out.append({"type": "tool-call", "id": p.get("toolCallId") or "",
                        "name": p.get("toolName") or "tool",
                        "arguments": json.dumps(p.get("args") or {}, ensure_ascii=False)})
        elif t == "image":
            out.append({"type": "image", "placeholder": "[image]"})
    return out


def load_session(root=None, session=None, path=None, keep_system=False, **kwargs):
    db_path = _resolve(root, session, path)
    agent_dir = os.path.dirname(db_path)
    db = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    try:
        meta = json.loads(bytes.fromhex(db.execute("SELECT value FROM meta WHERE key='0'").fetchone()[0]))
        blobs = dict(db.execute("SELECT id, data FROM blobs"))
    finally:
        db.close()
    m = _meta_json(agent_dir)
    created = int(m.get("createdAtMs") or meta.get("createdAt") or 0)
    ir = new_ir("cursor-agent", meta.get("agentId") or os.path.basename(agent_dir), db_path,
                cwd=m.get("cwd"), created_at_ms=created or None)
    ir["title"] = m.get("title") or meta.get("name") or ""
    touch_ts(ir, m.get("updatedAtMs"))
    root_blob = blobs.get(meta.get("latestRootBlobId"))
    if root_blob is None:
        raise ValueError("cursor-agent store has no root blob: %s" % db_path)
    for ref in top_level_refs(root_blob, (1,)):
        data = blobs.get(ref.hex())
        if data is None:
            continue
        msg = json.loads(data)
        role = msg.get("role")
        if role == "system" and not keep_system:
            continue
        if role == "user":
            blocks = _blocks(msg.get("content"))
            if blocks:
                add_event(ir, "user_message", None, blocks=blocks)
        elif role == "assistant":
            add_event(ir, "assistant_message", None, blocks=_blocks(msg.get("content")),
                      model=meta.get("lastUsedModel") or "", provider="cursor")
        elif role == "tool":
            for p in msg.get("content") or []:
                res = p.get("result")
                add_event(ir, "tool_result", None, call_id=p.get("toolCallId") or "",
                          name=p.get("toolName") or "tool",
                          content=res if isinstance(res, str) else json.dumps(res, ensure_ascii=False),
                          is_error=bool(p.get("isError")))
        elif role == "system":
            add_event(ir, "system_message", None, text=str(msg.get("content") or ""), origin="system")
    finalize(ir, model=meta.get("lastUsedModel"), provider="cursor")
    return ir
