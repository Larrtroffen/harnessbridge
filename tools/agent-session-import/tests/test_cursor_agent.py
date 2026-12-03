#!/usr/bin/env python3
"""cursor-agent writer: Claude JSONL -> store.db round trip (temp dirs only)."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_DIR))

from agent_session_import.readers import claude  # noqa: E402
from agent_session_import.writers import cursor_agent  # noqa: E402

SID = "0b6a9c1e-3f1d-4a52-9d0e-7c1f2b3a4d5e"


def _rows(cwd):
    base = {"sessionId": SID, "cwd": cwd, "version": "2.1.0"}
    return [
        dict(base, type="user", uuid="u1", promptId="p1", timestamp="2026-12-01T10:00:00.000Z",
             message={"role": "user", "content": "list the files"}),
        dict(base, type="assistant", uuid="a1", parentUuid="u1", timestamp="2026-12-01T10:00:01.000Z",
             message={"id": "m1", "role": "assistant", "model": "claude-x", "content": [
                 {"type": "thinking", "thinking": "use ls", "signature": "sig123"},
                 {"type": "text", "text": "Listing."},
                 {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls", "n": 2}},
                 {"type": "tool_use", "id": "t2", "name": "mcp__x.y", "input": {"q": [1, None]}}]}),
        dict(base, type="user", uuid="u2", parentUuid="a1", timestamp="2026-12-01T10:00:02.000Z",
             message={"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "t1", "content": "a.txt\nb.txt"}]}),
        dict(base, type="assistant", uuid="a2", parentUuid="u2", timestamp="2026-12-01T10:00:03.000Z",
             message={"id": "m2", "role": "assistant", "model": "claude-x", "content": [
                 {"type": "text", "text": "Two files."}]}),
    ]


class CursorAgentWriterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hb-cursor-agent-")
        self.cwd = os.path.join(self.tmp.name, "proj")
        os.makedirs(self.cwd)
        src = os.path.join(self.tmp.name, SID + ".jsonl")
        with open(src, "w") as f:
            for r in _rows(self.cwd):
                f.write(json.dumps(r) + "\n")
        self.ir = claude.load_session(path=src)
        self.chats = os.path.join(self.tmp.name, "cfg", "chats")

    def tearDown(self):
        self.tmp.cleanup()

    def _context(self, agent_dir):
        db = sqlite3.connect(os.path.join(agent_dir, "store.db"))
        meta = json.loads(bytes.fromhex(db.execute("select value from meta").fetchone()[0]))
        blobs = dict(db.execute("select id, data from blobs"))
        db.close()
        refs = cursor_agent.top_level_refs(blobs[meta["latestRootBlobId"]], (1,))
        return meta, [json.loads(blobs[r.hex()]) for r in refs]

    def test_round_trip(self):
        res = cursor_agent.write_into(self.ir, self.chats, SID)
        agent_dir = res["artifact"]
        self.assertEqual(agent_dir, os.path.join(
            self.chats, cursor_agent.workspace_hash(self.cwd), SID))
        self.assertTrue(cursor_agent.verify(agent_dir)["ok"])
        meta, msgs = self._context(agent_dir)
        self.assertEqual(meta["agentId"], SID)
        self.assertEqual(len(meta["blobEncryptionKey"]), 64)
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "tool", "assistant"])
        parts = msgs[1]["content"]
        self.assertEqual(parts[0], {"type": "reasoning", "text": "use ls", "signature": "sig123"})
        self.assertEqual(parts[2]["args"], {"command": "ls", "n": 2})
        self.assertEqual(parts[3]["toolName"], "mcp__x_y")  # sanitized for model APIs
        results = {r["toolCallId"]: r for r in msgs[2]["content"]}
        self.assertEqual(results["t1"]["result"], "a.txt\nb.txt")
        self.assertTrue(results["t2"]["isError"])  # no result in source
        with open(os.path.join(agent_dir, "meta.json")) as f:
            self.assertEqual(json.load(f)["cwd"], self.cwd)

    def test_reader_reads_back(self):
        from agent_session_import.readers import cursor_agent as reader
        cursor_agent.write_into(self.ir, self.chats, SID)
        rows = reader.list_sessions(self.chats)
        self.assertEqual([r["id"] for r in rows], [SID])
        back = reader.load_session(path=rows[0]["path"])
        kinds = [e["kind"] for e in back["events"]]
        self.assertEqual(kinds.count("user_message"), 1)
        self.assertEqual(kinds.count("tool_result"), 2)
        self.assertEqual(back["cwd"], self.cwd)

    def test_product_install_isolated(self):
        from unittest import mock
        from agent_session_import import product
        cfg = os.path.join(self.tmp.name, "cfg")
        os.makedirs(os.path.join(cfg, "chats"))
        claude_home = os.path.join(self.tmp.name, "claude")
        os.makedirs(os.path.join(claude_home, "projects", "p"))
        os.replace(os.path.join(self.tmp.name, SID + ".jsonl"),
                   os.path.join(claude_home, "projects", "p", SID + ".jsonl"))
        env = {"CURSOR_CONFIG_DIR": cfg, "CLAUDE_CONFIG_DIR": claude_home}
        with mock.patch.dict(os.environ, env):
            res = product.migrate("claude", sessions=[SID], to="cursor-agent", mode="install",
                                  yes=True, out=os.path.join(self.tmp.name, "out"),
                                  journal=os.path.join(self.tmp.name, "journal.json"))
            again = product.migrate("claude", sessions=[SID], to="cursor-agent", mode="install",
                                    yes=True, out=os.path.join(self.tmp.name, "out"),
                                    journal=os.path.join(self.tmp.name, "journal2.json"))
        self.assertTrue(res["ok"], res)
        rec = res["results"][0]
        self.assertEqual(rec["status"], "ok", rec)
        self.assertEqual(rec["verify"]["method"], "store.db read-back")
        self.assertTrue(cursor_agent.verify(rec["installed_path"])["ok"])
        self.assertTrue(rec["installed_path"].startswith(os.path.join(cfg, "chats")))
        self.assertEqual(again["results"][0]["status"], "skipped-exists")

    def test_refuses_existing_chat(self):
        cursor_agent.write_into(self.ir, self.chats, SID)
        with self.assertRaises(ValueError):
            cursor_agent.write_into(self.ir, self.chats, SID)

    def test_verify_catches_tampering(self):
        agent_dir = cursor_agent.write_into(self.ir, self.chats, SID)["artifact"]
        meta, _ = self._context(agent_dir)
        db = sqlite3.connect(os.path.join(agent_dir, "store.db"))
        for where in ("id = :root", "id = (select min(id) from blobs where id != :root)"):
            db.execute("update blobs set data = x'0a' where " + where,
                       {"root": meta["latestRootBlobId"]})
            db.commit()
            self.assertFalse(cursor_agent.verify(agent_dir)["ok"], where)
        db.close()


if __name__ == "__main__":
    unittest.main()
