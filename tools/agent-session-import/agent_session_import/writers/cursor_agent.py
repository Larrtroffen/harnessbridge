"""Cursor Agent CLI writer (IR -> <config>/chats/<md5(cwd)>/<agentId>/{store.db,meta.json}).

The result resumes with ``agent --resume <agentId>`` run from the session's cwd.

On-disk layout of one chat:

* ``store.db`` (SQLite): ``blobs(id, data)`` is a content-addressed blob table keyed by the
  hex SHA-256 of ``data``; ``meta`` row ``'0'`` holds hex-encoded JSON agent metadata whose
  ``latestRootBlobId`` points at the conversation root.
* The root blob is a protobuf message. Field 1 repeats blob ids of JSON chat messages
  (``{"role": ..., "content": ...}``, the model's context); field 8 repeats blob ids of
  rendered turns; field 9 is the workspace URI.
* A turn wraps ``{1: user-message blob id, 2: step blob ids...}`` in field 1. A user message
  is ``{1: text, 2: message id, 5: simulated flag}``. A step is one of
  ``1: {1: assistant text}``, ``2: tool call``, ``3: {1: thinking text}``.
* ``meta.json`` (title, cwd, timestamps) is what the ``agent ls`` picker lists.

shortcut: every tool call is stored as a generic MCP-style step (field 15) under the source
tool's name, so old calls render generically in the CLI; map tools to native step types if
richer rendering is ever wanted.
"""
import hashlib
import json
import os
import re
import secrets
import sqlite3
import struct
import uuid

from ..ir import MISSING_RESULT_TEXT

PROVIDER_ID = "harnessbridge-import"


# --------------------------------------------------------------------------- protobuf wire
class Msg:
    """Tiny protobuf encoder: append fields, then bytes(msg)."""

    def __init__(self):
        self.buf = bytearray()

    @staticmethod
    def _uv(n):
        out = bytearray()
        while n > 0x7F:
            out.append((n & 0x7F) | 0x80)
            n >>= 7
        out.append(n)
        return out

    def raw(self, field, data):
        if isinstance(data, Msg):
            data = bytes(data)
        elif isinstance(data, str):
            data = data.encode("utf-8")
        self.buf += self._uv(field << 3 | 2) + self._uv(len(data)) + data
        return self

    def int(self, field, n):
        self.buf += self._uv(field << 3) + self._uv(int(n))
        return self

    def double(self, field, x):
        self.buf += self._uv(field << 3 | 1) + struct.pack("<d", float(x))
        return self

    def __bytes__(self):
        return bytes(self.buf)


def pb_value(v):
    """Encode a JSON value as google.protobuf.Value."""
    m = Msg()
    if v is None:
        return m.int(1, 0)
    if isinstance(v, bool):
        return m.int(4, int(v))
    if isinstance(v, (int, float)):
        return m.double(2, v)
    if isinstance(v, str):
        return m.raw(3, v)
    if isinstance(v, dict):
        s = Msg()
        for k, x in v.items():
            s.raw(1, Msg().raw(1, str(k)).raw(2, pb_value(x)))
        return m.raw(5, s)
    if isinstance(v, (list, tuple)):
        lst = Msg()
        for x in v:
            lst.raw(1, pb_value(x))
        return m.raw(6, lst)
    return m.raw(3, str(v))


def top_level_refs(data, fields):
    """Yield length-delimited payloads of the given top-level field numbers."""
    i = 0

    def uv():
        nonlocal i
        n = shift = 0
        while True:
            c = data[i]
            i += 1
            n |= (c & 0x7F) << shift
            shift += 7
            if c < 0x80:
                return n

    while i < len(data):
        key = uv()
        wire = key & 7
        if wire == 0:
            uv()
            continue
        if wire == 1:
            i += 8
            continue
        if wire == 5:
            i += 4
            continue
        n = uv()
        if key >> 3 in fields:
            yield data[i:i + n]
        i += n


# --------------------------------------------------------------------------- paths / ids
def chats_root():
    """<config>/chats, honouring CURSOR_CONFIG_DIR, then XDG_CONFIG_HOME/cursor, then ~/.cursor."""
    base = os.environ.get("CURSOR_CONFIG_DIR", "").strip()
    if not base:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base = os.path.join(xdg, "cursor") if xdg else os.path.join(os.path.expanduser("~"), ".cursor")
    return os.path.join(base, "chats")


def workspace_hash(cwd):
    return hashlib.md5(os.path.abspath(cwd).encode("utf-8")).hexdigest()


def agent_id_for(sid):
    sid = str(sid or "session")
    if sid.startswith("session-"):
        sid = sid[8:]
    try:
        return str(uuid.UUID(sid))
    except ValueError:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, "harnessbridge:cursor-agent:" + sid))


def safe_tool_name(name):
    # model APIs only accept tool names matching ^[A-Za-z0-9_-]{1,64}$
    return (re.sub(r"[^A-Za-z0-9_-]", "_", name or "") or "tool")[:64]


def parse_args(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {"input": raw}
    return raw if isinstance(raw, dict) else {"input": raw}


def blocks_to_text(blocks):
    parts = []
    for b in blocks or []:
        if b.get("type") == "text" and b.get("text"):
            parts.append(b["text"])
        elif b.get("type") == "image":
            parts.append(b.get("placeholder") or "[image]")
    return "\n".join(parts)


# --------------------------------------------------------------------------- builder
class ChatBuilder:
    """Accumulates blobs, model-context messages and rendered turns for one chat."""

    def __init__(self):
        self.blobs = {}
        self.context = []      # blob ids of JSON chat messages
        self.turns = []        # blob ids of rendered turns
        self.user_blob = None  # current turn's user message
        self.steps = []        # current turn's step blob ids

    def put(self, data):
        if isinstance(data, Msg):
            data = bytes(data)
        elif not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(data).digest()
        self.blobs[digest.hex()] = data
        return digest

    def close_turn(self):
        if self.user_blob is not None:
            turn = Msg().raw(1, self.user_blob)
            for s in self.steps:
                turn.raw(2, s)
            self.turns.append(self.put(Msg().raw(1, turn)))
        self.user_blob, self.steps = None, []

    def user(self, text, message_id=None):
        self.close_turn()
        self.user_blob = self.put(Msg().raw(1, text).raw(2, message_id or str(uuid.uuid4())))
        self.context.append(self.put({"role": "user", "content": text}))

    def assistant(self, blocks, results):
        """One assistant message plus the tool results that answered it."""
        content, tool_content, steps = [], [], []
        for b in blocks or []:
            kind = b.get("type")
            if kind == "text" and b.get("text"):
                content.append({"type": "text", "text": b["text"]})
                steps.append(Msg().raw(1, Msg().raw(1, b["text"])))
            elif kind == "reasoning" and (b.get("text") or b.get("signature")):
                part = {"type": "reasoning", "text": b.get("text") or ""}
                if b.get("signature"):
                    part["signature"] = b["signature"]
                content.append(part)
                steps.append(Msg().raw(3, Msg().raw(1, part["text"])))
            elif kind == "tool-call":
                call_id, src_name = b.get("id") or str(uuid.uuid4()), b.get("name") or "tool"
                name, args = safe_tool_name(src_name), parse_args(b.get("arguments"))
                output, failed = self._result(results.get(call_id))
                content.append({"type": "tool-call", "toolCallId": call_id,
                                "toolName": name, "args": args})
                tr = {"type": "tool-result", "toolCallId": call_id, "toolName": name,
                      "result": output}
                if failed:
                    tr["isError"] = True
                tool_content.append(tr)
                steps.append(self._tool_step(call_id, src_name, args, output, failed))
        if not content:
            return
        if self.user_blob is None:  # assistant spoke first: give the turn an empty prompt
            self.user_blob = self.put(Msg().raw(1, "").raw(2, str(uuid.uuid4())).int(5, 1))
        if not self.context:
            self.context.append(self.put({"role": "user", "content": ""}))
        self.steps += [self.put(s) for s in steps]
        self.context.append(self.put({"role": "assistant", "content": content}))
        if tool_content:
            self.context.append(self.put({"role": "tool", "content": tool_content}))

    @staticmethod
    def _result(ev):
        if ev is None or ev.get("content") == MISSING_RESULT_TEXT:
            return MISSING_RESULT_TEXT, True
        out = ev.get("content")
        if not isinstance(out, str):
            out = json.dumps(out, ensure_ascii=False)
        return out, bool(ev.get("is_error"))

    @staticmethod
    def _tool_step(call_id, name, args, output, failed):
        call_args = Msg().raw(1, name)
        for k, v in args.items():
            call_args.raw(2, Msg().raw(1, k).raw(2, pb_value(v)))
        call_args.raw(3, call_id).raw(4, PROVIDER_ID).raw(5, name)
        if failed:
            result = Msg().raw(2, Msg().raw(1, output))
        else:
            item = Msg().raw(1, Msg().raw(1, output))
            result = Msg().raw(1, Msg().raw(1, item))
        call = Msg().raw(1, call_args).raw(2, result)
        return Msg().raw(2, Msg().raw(15, call))

    def root(self, cwd):
        self.close_turn()
        m = Msg()
        for b in self.context:
            m.raw(1, b)
        for t in self.turns:
            m.raw(8, t)
        if cwd:
            m.raw(9, "file://" + os.path.abspath(cwd))
        return self.put(m)


def build(ir):
    """IR -> (ChatBuilder, root blob id). Tool results are matched to the preceding assistant."""
    cb = ChatBuilder()
    open_assistant = None  # (blocks, {call_id: tool_result event})

    def flush():
        nonlocal open_assistant
        if open_assistant:
            cb.assistant(*open_assistant)
        open_assistant = None

    for ev in ir.get("events") or []:
        kind = ev.get("kind")
        if kind == "tool_result":
            if open_assistant:
                open_assistant[1].setdefault(ev.get("call_id"), ev)
            continue
        flush()
        if kind == "user_message":
            text = blocks_to_text(ev.get("blocks"))
            if text:
                cb.user(text, ev.get("source_id"))
        elif kind == "assistant_message":
            open_assistant = (ev.get("blocks"), {})
        elif kind == "compaction" and ev.get("summary"):
            cb.user(ev["summary"])
        elif kind == "system_message" and ev.get("origin") == "compact_summary" and ev.get("text"):
            cb.user(ev["text"])
    flush()
    return cb, cb.root(ir.get("cwd"))


# --------------------------------------------------------------------------- write / verify
def write_into(ir, root, sid, target_cwd=None, compress=True):
    """root is the chats dir. Returns the agent dir as the artifact."""
    cwd = os.path.abspath(target_cwd or ir.get("cwd") or os.getcwd())
    cb, root_id = build(dict(ir, cwd=cwd))
    if not cb.turns:
        raise ValueError("session has no user/assistant content to write")
    agent_id = agent_id_for(sid)
    agent_dir = os.path.join(root, workspace_hash(cwd), agent_id)
    if os.path.exists(agent_dir):
        raise ValueError("cursor-agent chat already exists: %s" % agent_dir)
    os.makedirs(agent_dir)
    created = int(ir.get("created_at_ms") or 0)
    title = (ir.get("title") or "Imported session").strip()[:80]
    meta = {"agentId": agent_id, "latestRootBlobId": root_id.hex(), "name": title,
            "mode": "default", "isRunEverything": False, "createdAt": created,
            "blobEncryptionKey": secrets.token_hex(32)}
    db = sqlite3.connect(os.path.join(agent_dir, "store.db"))
    try:
        with db:
            db.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
            db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            db.executemany("INSERT INTO blobs VALUES (?, ?)", cb.blobs.items())
            db.execute("INSERT INTO meta VALUES ('0', ?)",
                       (json.dumps(meta, separators=(",", ":")).encode("utf-8").hex(),))
    finally:
        db.close()
    with open(os.path.join(agent_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump({"schemaVersion": 1, "createdAtMs": created, "hasConversation": True,
                   "title": title, "updatedAtMs": int(ir.get("updated_at_ms") or created),
                   "cwd": cwd}, f)
    return {"artifact": agent_dir, "native_root": root, "relpath": os.path.relpath(agent_dir, root),
            "session_id": agent_id, "cwd": cwd, "resume": "agent --resume %s" % agent_id,
            "turns": len(cb.turns), "context_messages": len(cb.context)}


def verify(agent_dir):
    """Read back: metadata decodes, root exists, every blob hashes to its id, refs resolve."""
    db = sqlite3.connect("file:%s?mode=ro" % os.path.join(agent_dir, "store.db"), uri=True)
    try:
        meta = json.loads(bytes.fromhex(db.execute("SELECT value FROM meta WHERE key='0'").fetchone()[0]))
        blobs = dict(db.execute("SELECT id, data FROM blobs"))
    finally:
        db.close()
    errors = ["bad hash %s" % k for k, v in blobs.items() if hashlib.sha256(v).hexdigest() != k]
    root = blobs.get(meta.get("latestRootBlobId"))
    if root is None:
        return {"ok": False, "errors": ["root blob missing"], "refs": 0}
    try:
        refs = [r.hex() for r in top_level_refs(root, (1, 8))]
    except IndexError:  # truncated / corrupt root message
        return {"ok": False, "errors": (errors + ["root blob is not a valid message"])[:5], "refs": 0}
    errors += ["missing blob %s" % r for r in refs if r not in blobs]
    return {"ok": bool(refs) and not errors, "errors": errors[:5], "refs": len(refs),
            "agent_id": meta.get("agentId")}
