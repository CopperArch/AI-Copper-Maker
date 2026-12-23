"""Regression tests: each one reproduces a bug that shipped at some point."""
import asyncio
import base64
import contextlib
import hashlib
import io
import imaplib
import json
import os
import pickle
import struct
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx

import backend_config
import db
import http_util
import agent
import agent_tools
import calendars
import cloud
import code_runner
import core
import file_history
import files_api
import game_files
import games
import lsp
import mail
import mailspring
import main
import model_library
import ollama_model
import project_check
import projects
import rea
import repo_map
import routines
import skills
import ssl
import subprocess
import storage
from fastapi.testclient import TestClient


class FakeServer:
    """A local HTTP server that replies with pre-cut byte chunks, so a line or
    a multi-byte character can be split across network reads on purpose."""

    def __init__(self, chunks, status=200):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length") or 0))
                self.send_response(status)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for chunk in chunks:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                    self.wfile.flush()
                    time.sleep(0.03)
                self.wfile.write(b"0\r\n\r\n")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def split(data: bytes, *cuts):
    edges = [0, *cuts, len(data)]
    return [data[a:b] for a, b in zip(edges, edges[1:])]


async def collect(gen, stop=None):
    out = []
    async for item in gen:
        out.append(item)
        if stop and stop(item):
            break
    return out


class TempDbCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        patcher = patch.object(db, "DB_PATH", self.dir / "test.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(main.app, base_url="http://127.0.0.1:8081")


class ConversationTests(TempDbCase):
    CONV = {"id": "1", "title": "A", "mode": "agent", "messages": [
        {"role": "user", "content": "[file]\nhello", "displayText": "hello", "attachments": [{"filename": "a.txt"}]},
        {"role": "tool_call", "name": "read_file", "arguments": {"path": "x"}},
        {"role": "tool_result", "name": "read_file", "result": "data"},
        {"role": "assistant", "content": "hi 👋"}]}

    def test_messages_survive_a_reload(self):
        self.client.post("/api/conversations", json=[self.CONV])
        saved = self.client.get("/api/conversations").json()[0]
        self.assertEqual(saved["messages"], self.CONV["messages"])
        self.assertEqual(saved["mode"], "agent")

    def test_saving_twice_does_not_duplicate_and_metadata_only_keeps_messages(self):
        self.client.post("/api/conversations", json=[self.CONV])
        self.client.post("/api/conversations", json=[self.CONV])
        self.client.post("/api/conversations", json=[{"id": "1", "title": "Renamed"}])
        saved = self.client.get("/api/conversations").json()[0]
        self.assertEqual(saved["title"], "Renamed")
        self.assertEqual(len(saved["messages"]), 4)

    def test_saving_one_chat_leaves_the_others_dates_alone(self):
        self.client.post("/api/conversations", json=[{"id": "old", "title": "old"}, {"id": "new", "title": "new"}])
        conn = db.get_conn()
        conn.execute("UPDATE sessions SET created_at = 100, updated_at = 100 WHERE id = 'old'")
        conn.commit()
        conn.close()
        self.client.post("/api/conversations", json=[{"id": "old", "title": "old"}, {"id": "new", "title": "changed"}])
        rows = {s["id"]: s for s in self.client.get("/api/conversations").json()}
        self.assertEqual((rows["old"]["created_at"], rows["old"]["updated_at"]), (100, 100))

    def test_agent_turn_stores_the_users_message(self):
        async def turns(*args, **kwargs):
            yield {"type": "tool_call", "name": "t", "arguments": {}}
            yield {"type": "tool_result", "name": "t", "result": "r"}
            yield {"type": "done", "content": "answer", "conversation": []}

        with patch.object(agent, "_agent_turns", turns):
            self.client.post("/api/agent", json={"model": "m", "message": "question", "session_id": "s"})
        messages = self.client.get("/api/conversations").json()[0]["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "tool_call", "tool_result", "assistant"])
        self.assertEqual(messages[0]["content"], "question")

    def test_deleted_chats_do_not_come_back_from_the_old_json_file(self):
        legacy = self.dir / "backend"
        legacy.mkdir()
        (self.dir / "conversations.json").write_text(json.dumps([{"id": "z", "title": "Z", "messages": []}]))
        with patch.object(db, "__file__", str(legacy / "db.py")):
            for expected in (["z"], []):
                conn = db.init_db()
                db._migrate_from_json(conn)
                self.assertEqual([s["id"] for s in db.sessions_list(conn)], expected)
                db.delete_session(conn, "z")
                conn.close()

    def test_summary_prompt_contains_the_conversation(self):
        prompts = []

        async def complete(model, messages, **kwargs):
            prompts.append(messages[-1]["content"])
            return "short"

        with patch.object(cloud, "_llm_complete", complete):
            result = asyncio.run(agent._summarize("s", [{"role": "user", "content": "purple elephant"}], "m"))
        self.assertEqual(result, "short")
        self.assertIn("purple elephant", prompts[0])


class StreamingTests(unittest.TestCase):
    def test_openai_stream_survives_lines_and_characters_split_between_reads(self):
        body = b"".join(b"data: " + json.dumps({"choices": [{"delta": {"content": t}}]}, ensure_ascii=False).encode() + b"\n\n"
                        for t in ("Hello ", "wörld ", "👋"))
        with FakeServer(split(body, 20, body.index("ö".encode()) + 1, len(body) - 12)) as server:
            events = asyncio.run(collect(cloud._stream_openai_compatible_chat(server.url, "m", [])))
        self.assertEqual("".join(e["content"] for e in events if e["type"] == "token"), "Hello wörld 👋")

    def test_openai_stream_reports_http_errors(self):
        with FakeServer([b'{"error": {"message": "model not loaded"}}'], status=404) as server:
            with self.assertRaisesRegex(Exception, "model not loaded"):
                asyncio.run(collect(cloud._stream_openai_compatible_chat(server.url, "m", [])))

    def _agent(self, chunks, status=200, tool=None):
        async def fake_tool(name, args, **kwargs):
            (tool if tool is not None else []).append((name, args))
            return "ok"

        with FakeServer(chunks, status) as server, patch.object(core, "OLLAMA", server.url), \
                patch.object(agent, "execute_tool_dispatch", fake_tool):
            return asyncio.run(collect(
                agent._agent_turns("m", [{"role": "user", "content": "hi"}], max_turns=1), None))

    def test_ollama_stream_survives_lines_split_between_reads(self):
        body = (json.dumps({"message": {"content": "Hellö "}}, ensure_ascii=False) + "\n"
                + json.dumps({"message": {"content": "there"}, "done": True}) + "\n").encode()
        events = self._agent(split(body, body.index("ö".encode()) + 1, len(body) - 9))
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["content"], "Hellö there")

    def test_ollama_native_tool_calls_run(self):
        calls = []
        body = json.dumps({"message": {"content": "", "tool_calls": [
            {"function": {"name": "read_file", "arguments": {"path": "a.txt"}}}]}, "done": True}) + "\n"
        self._agent([body.encode()], tool=calls)
        self.assertEqual(calls, [("read_file", {"path": "a.txt"})])

    def test_a_cut_off_tool_call_is_asked_for_again(self):
        for reply in ({"content": '```tool\n{"name": "write_file", "arguments": {"path": "a.txt", "content": "one'},
                      {"content": '```tool\n{"name": "write_file", "arguments": {"path": \n```'}):
            calls, asked = [], []

            async def fake_tool(name, args, **kwargs):
                calls.append(name)
                return "ok"
            conv = [{"role": "user", "content": "hi"}]
            with FakeServer([json.dumps({"message": reply, "done": True}).encode() + b"\n"]) as server, \
                    patch.object(core, "OLLAMA", server.url), patch.object(agent, "execute_tool_dispatch", fake_tool):
                events = asyncio.run(collect(agent._agent_turns("m", conv, max_turns=9), None))
            asked = [m for m in conv if m["content"] == agent.BROKEN_CALL]
            self.assertEqual((calls, len(asked), events[-1]["type"]), ([], 3, "done"))

    def test_native_calls_that_are_cut_off_do_not_run_without_arguments(self):
        fence = agent._native_tool_call_to_fence({"name": "write_file", "input": '{"path": "a.txt", "content": "on'})
        self.assertEqual(agent._extract_tool_call(fence), (None, None))

    def test_ollama_errors_are_shown(self):
        events = self._agent([b'{"error": "model \'m\' not found"}\n'], status=404)
        self.assertIn("not found", " ".join(str(e.get("content")) for e in events if e["type"] == "error"))


class CodeRunnerTests(unittest.TestCase):
    def run_python(self, code, timeout=10):
        started = time.monotonic()
        with patch.object(code_runner, "_PYTHON_CMD_CACHE", sys.executable):
            events = asyncio.run(asyncio.wait_for(
                collect(code_runner._execute_code_stream("python", code, timeout=timeout)), 20))
        return events, time.monotonic() - started

    def text(self, events, kind="stdout"):
        return "".join(t for k, t in events if k == kind)

    def test_runs_and_keeps_unicode(self):
        events, _ = self.run_python("import random\nprint('héllo 👋')")
        self.assertEqual(self.text(events).strip(), "héllo 👋", events)
        self.assertEqual(events[-1], ("exit", 0))

    def test_time_limit_applies_while_a_program_runs(self):
        events, took = self.run_python("import time\nwhile True:\n    print('x', flush=True); time.sleep(0.2)", timeout=2)
        self.assertLess(took, 8)
        self.assertIn("timed out", self.text(events, "error"))
        self.assertEqual(events[-1][0], "exit")

    def test_lots_of_stderr_does_not_deadlock(self):
        events, _ = self.run_python("import sys\nsys.stderr.write('e' * 300000 + '\\n')\nprint('finished')")
        self.assertIn("finished", self.text(events))

    def test_very_long_line(self):
        events, _ = self.run_python("print('y' * 200000)")
        self.assertEqual(len(self.text(events).strip()), 200000)


class FileToolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        for module, name, value in ((files_api, "BASE_PROJECTS", str(self.home)), (skills, "_humanize_enabled", lambda: False),
                            (files_api, "_wide_scan_roots", lambda: [self.home])):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tool(self, name, **args):
        return asyncio.run(agent_tools.execute_tool(name, args))

    def test_write_file_is_utf8_with_plain_newlines(self):
        self.tool("write_file", path="a.py", content="x = '→ 👋'\ny = 1\n")
        self.assertEqual((self.home / "a.py").read_bytes(), "x = '→ 👋'\ny = 1\n".encode())

    def test_edit_keeps_windows_line_endings(self):
        (self.home / "a.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")
        self.tool("edit_file", path="a.txt", old_string="one\ntwo", new_string="1\n2")
        self.assertEqual((self.home / "a.txt").read_bytes(), b"1\r\n2\r\nthree\r\n")

    def test_edit_refuses_files_it_would_corrupt(self):
        original = "caf\xe9 one".encode("latin-1")
        (self.home / "a.txt").write_bytes(original)
        result = self.tool("edit_file", path="a.txt", old_string="one", new_string="two")
        self.assertIn("Error", result)
        self.assertEqual((self.home / "a.txt").read_bytes(), original)

    def test_background_command_returns_promptly(self):
        if os.name == "nt":
            self.skipTest("POSIX shell syntax")
        started = time.monotonic()
        self.assertIn("started", self.tool("run_command", command="sleep 20 & echo started"))
        self.assertLess(time.monotonic() - started, 8)

    def test_searching_does_not_freeze_the_app(self):
        def slow_walk(path):
            time.sleep(0.6)
            return iter(())

        async def scenario():
            worst, last = 0.0, time.monotonic()
            task = asyncio.create_task(agent_tools.execute_tool("find_file", {"name": "zzz"}))
            while not task.done():
                await asyncio.sleep(0.01)
                worst, last = max(worst, time.monotonic() - last), time.monotonic()
            return worst

        with patch.object(files_api, "_safe_rglob", slow_walk):
            self.assertLess(asyncio.run(scenario()), 0.4)


class MailSecurityTests(unittest.TestCase):
    def test_only_this_computer_may_use_its_own_certificate(self):
        self.assertEqual(mail._tls("imap.example.com").verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(mail._tls("imap.example.com").check_hostname)
        self.assertEqual(mail._tls("127.0.0.1").verify_mode, ssl.CERT_NONE)

    def test_the_password_is_only_sent_over_a_checked_connection(self):
        account = {"smtp_host": "smtp.example.com", "imap_host": "imap.example.com", "email": "e", "app_password": "p"}
        with patch("smtplib.SMTP") as smtp, patch("imaplib.IMAP4_SSL") as imap, patch.object(mail, "_get_email_account", lambda _: account):
            asyncio.run(mail.send_email(mail.SendEmailRequest(account_id="1", to="t@example.com", subject="s", body="b")))
            imap.return_value.__enter__.return_value.list.return_value = ("OK", [])
            mail._imap_list_folders(account)
        for context in (smtp.return_value.starttls.call_args.kwargs["context"], imap.call_args.kwargs["ssl_context"]):
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)


class GameFilesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()

    def make(self, name, data=b"x"):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_what_a_game_was_made_with(self):
        apk = io.BytesIO()
        with zipfile.ZipFile(apk, "w") as z:
            z.writestr("assets/bin/Data/Managed/a.dll", "")
        love = io.BytesIO()
        with zipfile.ZipFile(love, "w") as z:
            z.writestr("main.lua", "")
        machine = b"MZ" + bytes(58) + struct.pack("<I", 64) + b"PE\0\0" + bytes(300)
        for engine, files in {
            "Unity": {"Game.exe": machine, "Game_Data/globalgamemanagers": b"x"},
            "GameMaker": {"Game.exe": machine, "data.win": b"FORM...."},
            "Godot": {"Game.exe": machine, "Game.pck": b"GDPC...."},
            "RPG Maker": {"Game.exe": machine, "www/js/rpg_core.js": b""},
            "Ren'Py": {"Game.exe": machine, "game/archive.rpa": b""},
            "Unreal Engine": {"Game.exe": machine, "Content/Paks/a.utoc": b""},
            "LÖVE": {"game.exe": machine + love.getvalue()},
            "Flash": {"game.swf": b"FWS"},
            "Web page": {"Game.exe": machine, "resources/app.asar": b""},
            "machine code": {"Game.exe": machine, "unins000.exe": machine * 9},
        }.items():
            folder = self.dir / engine.replace("'", "")
            for name, data in files.items():
                self.make(f"{folder.name}/{name}", data)
            self.assertEqual(game_files.recognise(folder)[0], engine)
        self.assertEqual(game_files.recognise(self.make("a.apk", apk.getvalue()))[0], "Unity")
        self.assertEqual(game_files.recognise(self.dir / "machine code")[1].name, "Game.exe")
        with self.assertRaises(game_files.CannotRead):
            game_files.recognise(self.make("empty/notes.doc").parent)

    def test_archives_stay_in_their_folder(self):
        listed = json.dumps({"files": {"js": {"files": {"main.js": {"size": 4, "offset": "0"}}},
                                       "../../out.js": {"size": 4, "offset": "0"}}}).encode()
        asar = self.make("app.asar", struct.pack("<4I", 4, len(listed) + 8, len(listed) + 4, len(listed)) + listed + b"code")
        game_files._unpack_asar(asar, self.dir / "deep/out")
        self.assertEqual((self.dir / "deep/out/js/main.js").read_text(), "code")
        self.assertFalse((self.dir / "out.js").exists())

        body = b"RPA-3.0 %016x %08x\n" % (38, 0x42)
        index = zlib.compress(pickle.dumps({"script.rpy": [(34 ^ 0x42, 4 ^ 0x42, b"")]}))
        rpa = self.make("a.rpa", body + b"code" + index)
        game_files._unpack_rpa(rpa, self.dir / "rpa")
        self.assertEqual((self.dir / "rpa/script.rpy").read_text(), "code")
        bad = self.make("b.rpa", body + b"code" + zlib.compress(pickle.dumps(os.getcwd)))
        with self.assertRaises(game_files.CannotRead):
            game_files._unpack_rpa(bad, self.dir / "rpa")

    def test_the_games_own_code_comes_first_and_unity_values_are_found(self):
        self.make("g/Assets/Scripts/Assembly-CSharp/Player.cs", b"class Player {}")
        self.make("g/Assets/Scripts/Assembly-CSharp/Player.cs.meta", b"guid: abc123\n")
        self.make("g/Assets/Scripts/Assembly-CSharp/OptionsMenu.cs", b"class OptionsMenu {}")
        self.make("g/Assets/Scripts/UnityEngine.UI/Button.cs", b"class Button {}")
        self.make("g/Assets/level.unity", b"--- !u!114 &1\nMonoBehaviour:\n  m_Enabled: 1\n"
                                          b"  m_Script: {fileID: 1, guid: abc123, type: 3}\n  speed: 7.5\n")
        parts = game_files._parts(self.dir / "g", 5000)
        self.assertEqual(len(parts), 1)
        self.assertIn("level / Player: speed: 7.5", parts[0])
        self.assertLess(parts[0].index("class Player"), parts[0].index("class OptionsMenu"))
        self.assertNotIn("Button", parts[0])
        self.assertGreater(len(game_files._parts(self.dir / "g", 40)), 2)

    def study(self, answer):
        with patch.object(core, "load_config", lambda: {"save_dir": str(self.dir)}), patch.object(game_files, "_answer", answer), \
                patch.object(game_files, "_room", AsyncMock(return_value=60)):
            client = TestClient(main.app, base_url="http://127.0.0.1:8081")
            r = client.post("/api/games/study", json={"folder": str(self.dir / "games read/g"), "name": "G", "model": "m"})
            return [json.loads(line) for line in r.text.splitlines()][-1]

    def test_studying_carries_on_where_it_stopped(self):
        for i in range(3):
            self.make(f"games read/g/original/level{i}.lua", f"speed = {i}".encode() + b" " * 20 + b"-- end")
        asked = []

        async def limited(model, prompt):
            asked.append(prompt)
            if len(asked) == 3:
                raise game_files.CannotRead("daily limit")
            return "speed"
        first = self.study(limited)
        self.assertEqual((first["read"], first["parts"], first["problem"]), (2, 3, "daily limit"))
        second = self.study(limited)
        self.assertEqual((second["read"], second["problem"], len(asked)), (3, "", 4))
        self.assertTrue((self.dir / "games read/g/DESIGN.md").exists())

    def test_reading_needs_a_game_in_an_allowed_place(self):
        client = TestClient(main.app, base_url="http://127.0.0.1:8081")
        with patch.object(files_api, "_is_path_under_wide_roots", return_value=False), patch.object(game_files, "installed_games", return_value=[]):
            self.assertEqual(client.post("/api/games/read", json={"path": str(self.dir)}).status_code, 403)
        with patch.object(files_api, "_is_path_under_wide_roots", return_value=True), \
                patch.object(core, "load_config", lambda: {"save_dir": str(self.dir / "saved")}):
            self.make("plain/index.html", b"<canvas>")
            self.make("plain/game.js", b"let speed = 4")
            done = json.loads(client.post("/api/games/read", json={"path": str(self.dir / "plain")}).text.splitlines()[-1])
        self.assertEqual((done["engine"], done["files"]), ("Web page", 2))


class SignInTests(unittest.TestCase):
    def test_a_service_without_password_sign_in_says_so(self):
        with patch("imaplib.IMAP4_SSL") as imap:
            server = imap.return_value.__enter__.return_value
            server.capabilities = ("IMAP4REV1", "AUTH=XOAUTH2", "LOGINDISABLED")
            with self.assertRaisesRegex(RuntimeError, "no longer accepts"):
                mail._test_imap_login("outlook.office365.com", 993, "u", "p")
            server.login.assert_not_called()

    def test_a_used_up_allowance_is_not_a_wrong_key(self):
        for status, accepted in ((429, True), (401, False)):
            def client(**_):
                return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(status, json={})))
            with patch.object(cloud, "http_client", client):
                if accepted:
                    asyncio.run(cloud._test_cloud_key("opencodezen", "k"))
                else:
                    with self.assertRaises(ValueError):
                        asyncio.run(cloud._test_cloud_key("opencodezen", "k"))

    def busy(self, busy_models, body="busy", status=429):
        asked = []

        def openrouter(request):
            asked.append(json.loads(request.content)["model"])
            if asked[-1] in busy_models:
                return httpx.Response(status, json={"error": {"message": body, "code": status}})
            return httpx.Response(200, json={"model": asked[-1], "choices": [{"message": {"content": "hi"}}], "usage": {}})
        free = {m: {"is_free": True} for m in ("a:free", "~a:free", "google/lyria-3", "b:free", "openrouter/free", "c:free")} | {"paid": {"is_free": False}}

        async def ask(model):
            with patch.object(cloud, "http_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(openrouter))), \
                    patch.dict(cloud.GATEWAY_LIVE_PRICING_FETCHERS, {"openrouter": AsyncMock(return_value=free)}), \
                    patch.object(cloud.asyncio, "sleep", AsyncMock()):
                return (await cloud._call_openai_compatible_cloud("openrouter", model, [{"role": "user", "content": "x"}], "", "k"))[0]
        return ask, asked

    def test_other_free_models_step_in_for_a_busy_one(self):
        ask, asked = self.busy({"a:free", "openrouter/free", "b:free"})
        self.assertIn("**c:free** answered instead", asyncio.run(ask("a:free")))
        self.assertEqual(asked, ["a:free", "a:free", "openrouter/free", "b:free", "c:free"])
        for status in (200, 404, 503):
            ask, asked = self.busy({"a:free"}, status=status)
            self.assertIn("answered instead", asyncio.run(ask("a:free")))

    def test_a_draft_streams_and_moves_on_to_a_model_that_writes(self):
        asked = []

        def openrouter(request):
            body = json.loads(request.content)
            asked.append((body["model"], "reasoning" in body))
            if body["model"] == "a:free":
                return httpx.Response(429, json={"error": {"message": "busy"}})
            if body["model"] == "b:free":
                return httpx.Response(200, text='data: {"choices": [{"delta": {"reasoning": "hm"}}]}\n\ndata: [DONE]\n\n')
            if "reasoning" in body:
                return httpx.Response(400, json={"error": {"message": "Reasoning is mandatory for this endpoint"}})
            return httpx.Response(200, text=': PROCESSING\n\ndata: {"choices": [{"delta": {"content": "one "}}]}\n\n'
                                            'data: {"choices": [{"delta": {"content": "two"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 2}}\n\n')

        async def draft(model, free):
            with patch.object(cloud, "http_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(openrouter))), \
                    patch.object(core, "_load_api_keys", return_value={"openrouter": "k"}), \
                    patch.dict(cloud.GATEWAY_LIVE_PRICING_FETCHERS, {"openrouter": AsyncMock(return_value={m: {"is_free": True} for m in free})}):
                return [json.loads(line) async for line in cloud._stream_chat_ndjson(f"openrouter/{model}", [{"role": "user", "content": "x"}])]
        lines = asyncio.run(draft("a:free", ["a:free", "b:free", "c:free"]))
        self.assertEqual("".join(l["message"]["content"] for l in lines), "one two")
        self.assertEqual(lines[-1]["prompt_eval_count"], 3)
        self.assertEqual(asked, [("a:free", True), ("b:free", True), ("c:free", True), ("c:free", False)])
        with patch.object(cloud, "BUSY_WAIT", 0):
            self.assertIn("busy", asyncio.run(draft("a:free", ["a:free"]))[-1]["error"])
        asked.clear()
        asyncio.run(draft("paid", []))
        self.assertEqual(asked, [("paid", False)])

    def test_a_draft_that_is_cut_off_is_continued(self):
        class Stalls(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices": [{"delta": {"content": "one "}}]}\n\n'
                await asyncio.sleep(30)

        def run(answers, free=("a:free", "b:free")):
            sent = []

            def openrouter(request):
                sent.append(json.loads(request.content))
                answer = answers[len(sent) - 1] if len(sent) <= len(answers) else 429
                if answer == "stall":
                    return httpx.Response(200, stream=Stalls())
                if answer == 429:
                    return httpx.Response(429, json={"error": {"message": "busy"}})
                text, finish = answer
                return httpx.Response(200, text="data: " + json.dumps({"choices": [{"delta": {"content": text}, "finish_reason": finish}],
                                                                       "usage": {"prompt_tokens": 1, "completion_tokens": 2}}) + "\n\n")

            async def draft():
                with patch.object(cloud, "http_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(openrouter))), \
                        patch.object(cloud, "NEXT_WORD_TIMEOUT", 0.05), patch.object(cloud, "BUSY_WAIT", 0), \
                        patch.dict(cloud.GATEWAY_LIVE_PRICING_FETCHERS, {"openrouter": AsyncMock(return_value={m: {"is_free": True} for m in free})}):
                    return [piece async for piece in cloud._draft_with_openrouter("a:free", [{"role": "user", "content": "x"}], "k")]
            *pieces, usage = asyncio.run(draft())
            return "".join(pieces), usage, sent
        self.assertEqual([m["model"] for m in run([("1", "length"), ("2", "length"), ("3", "stop")])[2]], ["a:free", "b:free", "a:free"])
        self.assertEqual(run([("1", "length"), 429, 429, 429, 429, ("2", "stop")])[0], "12")  # waits until one is free
        text, usage, sent = run(["stall", 429, ("two ", "length"), ("three", "stop")])
        self.assertEqual((text, usage["completion_tokens"]), ("one two three", 4))
        self.assertEqual([m["content"] for m in sent[-1]["messages"]][:2], ["x", "one two "])
        self.assertEqual(run([("half", "length")])[0], "half")  # nobody can go on
        text, _, sent = run([("again " * 40, "length")] * 50)
        self.assertLess(len(sent), 5)
        self.assertEqual(run([("a", "length"), ("b", "stop")], free=())[0], "ab")

    def test_an_empty_answer_counts_as_none(self):
        def ask(answers):
            asked = []

            def openrouter(request):
                asked.append(json.loads(request.content)["model"])
                return httpx.Response(200, json={"model": asked[-1], "usage": {}, "choices": [{"message": {"content": answers.get(asked[-1])}}]})
            free = {m: {"is_free": True} for m in ("tiny-1.7b:free", "a:free", "openrouter/free")}

            async def run():
                return (await cloud._call_openai_compatible_cloud("openrouter", "openrouter/free", [{"role": "user", "content": "x"}], "", "k"))[0]
            with patch.object(cloud, "http_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(openrouter))), \
                    patch.dict(cloud.GATEWAY_LIVE_PRICING_FETCHERS, {"openrouter": AsyncMock(return_value=free)}):
                return asyncio.run(run()), asked
        text, asked = ask({"openrouter/free": " ", "tiny-1.7b:free": "small", "a:free": "hi"})
        self.assertTrue(text.endswith("hi"))
        self.assertEqual(asked, ["openrouter/free", "a:free"])
        text, asked = ask({})
        self.assertIn("empty answer", text)
        self.assertEqual(len(asked), 3)

    def test_a_used_up_allowance_and_paid_models_are_not_passed_on(self):
        ask, asked = self.busy({"a:free"}, "Rate limit exceeded: free-models-per-day")
        self.assertRegex(asyncio.run(ask("a:free")), r"couldn't complete this request .*midnight UTC")
        self.assertEqual(set(asked), {"a:free"})
        ask, asked = self.busy({"paid"})
        self.assertIn("busy", asyncio.run(ask("paid")))
        self.assertEqual(set(asked), {"paid"})

    def test_claude_is_asked_again_when_busy_and_errors_are_readable(self):
        def ask(statuses, message):
            left = list(statuses)

            def anthropic(request):
                if request.url.path != "/v1/messages":
                    return httpx.Response(404)
                status = left.pop(0)
                if status == 200:
                    return httpx.Response(200, text='data: {"type": "content_block_delta", "delta": {"text": "hi"}}\n\n')
                return httpx.Response(status, json={"type": "error", "error": {"type": "x", "message": message}})
            with patch.object(cloud, "http_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(anthropic))), \
                    patch.object(cloud.asyncio, "sleep", AsyncMock()):
                return asyncio.run(cloud._call_anthropic("claude-x", [{"role": "user", "content": "x"}], "", "k"))[0], left
        self.assertEqual(ask([529, 429, 200], "Overloaded"), ("hi", []))
        self.assertEqual(ask([400, 200], "Your credit balance is too low"),
                         ("Claude (Anthropic) couldn't complete this request (HTTP 400): Your credit balance is too low", [200]))

    def test_openrouter_sign_in_saves_a_key_of_the_users_account(self):
        exchanges = []

        def openrouter(request):
            exchanges.append(json.loads(request.content))
            return httpx.Response(200 if exchanges[-1]["code"] == "good" else 403, json={"key": "sk-or-secret"})

        def fake_client(**_):
            return httpx.AsyncClient(transport=httpx.MockTransport(openrouter))

        with tempfile.TemporaryDirectory() as tmp, patch.object(core, "API_KEYS_FILE", Path(tmp) / "k.json"), \
                patch.object(model_library, "http_client", fake_client):
            client = TestClient(main.app, base_url="http://127.0.0.1:8081", follow_redirects=False)
            core._save_api_keys({"groq": "kept"})

            def begin():
                url = urlsplit(client.get("/api/oauth/openrouter/login").headers["location"])
                self.assertEqual((url.scheme, url.netloc, url.path), ("https", "openrouter.ai", "/auth"))
                return {name: value[0] for name, value in parse_qs(url.query).items()}

            def finish(**query):
                return client.get("/api/oauth/openrouter/callback", params=query).headers["location"]

            asked = begin()
            self.assertEqual(asked["callback_url"], "http://localhost:8081/api/oauth/openrouter/callback")
            self.assertEqual(finish(code="good", state="made up"), "/?openrouter=cancelled")
            self.assertEqual(finish(), "/?openrouter=cancelled")
            self.assertEqual(exchanges, [])
            self.assertEqual(finish(code="good", state=asked["state"]), "http://127.0.0.1:8081/?openrouter=connected")
            digest = hashlib.sha256(exchanges[0]["code_verifier"].encode()).digest()
            self.assertEqual(asked["code_challenge"], base64.urlsafe_b64encode(digest).decode().rstrip("="))
            self.assertEqual(core._stored_api_keys(), {"groq": "kept", "openrouter": "sk-or-secret"})
            # a state works once
            self.assertEqual(finish(code="good", state=asked["state"]), "/?openrouter=cancelled")
            self.assertEqual(finish(code="bad", state=begin()["state"]), "http://127.0.0.1:8081/?openrouter=failed")
            keys = client.get("/api/keys")
            self.assertNotIn("sk-or-secret", keys.text)
            self.assertTrue(keys.json()["openrouter"]["configured"])

    def test_every_provider_has_a_page_to_get_a_key(self):
        for name, provider in cloud.CLOUD_PROVIDERS.items():
            self.assertRegex(provider.get("key_url") or "", r"^https://", name)

    def test_free_models_are_those_that_cost_nothing_and_answer_in_text(self):
        def model(name, price="0", out=("text",), tools=False):
            return {"id": name, "name": f"{name} (free)", "pricing": {"prompt": price, "completion": price},
                    "architecture": {"output_modalities": list(out)}, "supported_parameters": ["tools"] if tools else []}

        listed = AsyncMock(return_value=[model("a/plain:free"), model("b/paid", "0.001"), model("c/tools:free", tools=True),
                                         model("d/music:free", out=("audio",)), model("openrouter/auto", "-1"),
                                         model("openrouter/free", tools=True)])
        with patch.object(cloud, "_fetch_openrouter_models", listed), patch.object(model_library, "_free_models", (0, [])):
            client = TestClient(main.app, base_url="http://127.0.0.1:8081")
            found = [client.get("/api/models/free").json()["models"] for _ in range(2)]
        self.assertEqual([m["name"] for m in found[0]],
                         ["openrouter/openrouter/free", "openrouter/c/tools:free", "openrouter/a/plain:free"])
        self.assertEqual(found[0][2]["label"], "a/plain:free")
        self.assertEqual(found[0], found[1])
        listed.assert_awaited_once()

    def test_google_sign_in_imports_mail_and_calendar(self):
        seen = []

        def google(request):
            seen.append(request)
            if request.url.path == "/token":
                form = parse_qs(request.content.decode())
                return httpx.Response(200, json={"access_token": "at", "expires_in": 3599, "token_type": "Bearer",
                                                 **({"refresh_token": "rt"} if form["grant_type"] == ["authorization_code"] else {})})
            if request.url.path.endswith("/userinfo"):
                return httpx.Response(200, json={"sub": "1", "email": "ann@example.com"})
            if request.url.path.endswith("/calendarList"):
                return httpx.Response(200, json={"items": [{"id": "ann@example.com", "summary": "Ann"}]})
            return httpx.Response(200, json={"id": "event"})

        def fake_client(**_):
            return httpx.AsyncClient(transport=httpx.MockTransport(google))

        with tempfile.TemporaryDirectory() as tmp, patch.object(mail, "GOOGLE_OAUTH_FILE", Path(tmp) / "g.json"), \
                patch.object(core, "EMAIL_ACCOUNTS_FILE", Path(tmp) / "e.json"), \
                patch.object(core, "CALENDAR_ACCOUNTS_FILE", Path(tmp) / "c.json"), \
                patch.object(mail, "http_client", fake_client), patch.object(calendars, "http_client", fake_client):
            client = TestClient(main.app, base_url="http://127.0.0.1:8081", follow_redirects=False)
            client.post("/api/oauth/google/config", json={"client_id": " id ", "client_secret": "secret"})
            login = parse_qs(urlsplit(client.get("/api/oauth/google/login").headers["location"]).query)
            self.assertEqual(login["redirect_uri"], ["http://127.0.0.1:8081/api/oauth/google/callback"])
            self.assertIn("https://mail.google.com/", login["scope"][0])

            forged = client.get("/api/oauth/google/callback", params={"code": "c", "state": "forged"})
            self.assertIn("invalid_state", forged.headers["location"])
            self.assertEqual(seen, [])

            back = client.get("/api/oauth/google/callback", params={"code": "c", "state": login["state"][0]})
            pending = parse_qs(urlsplit(back.headers["location"]).query)["google_oauth_pending"][0]
            self.assertEqual(client.get(f"/api/oauth/google/pending/{pending}").json()["email"], "ann@example.com")
            done = client.post("/api/oauth/google/confirm", json={"pending_id": pending, "import_email": True, "import_calendar": True})
            self.assertEqual(done.status_code, 200)
            shown = client.get("/api/email/accounts").text + client.get("/api/calendar/accounts").text
            self.assertIn("ann@example.com", shown)
            self.assertNotIn('"rt"', shown)

            account = core._load_json_list(core.CALENDAR_ACCOUNTS_FILE)[0]
            token = asyncio.run(mail._google_access_token(account["google_account_id"]))
            asyncio.run(calendars._push_to_google_calendar(account, {"title": "Lunch", "start": "2026-12-24T12:00"}, token))
            self.assertEqual(seen[-1].headers["authorization"], "Bearer at")
            self.assertRegex(json.loads(seen[-1].content)["start"]["dateTime"], r"[+-]\d\d:\d\d$")

            # Signing in once more renews the account and adds no second one
            state = parse_qs(urlsplit(client.get("/api/oauth/google/login").headers["location"]).query)["state"][0]
            back = client.get("/api/oauth/google/callback", params={"code": "c", "state": state})
            pending = parse_qs(urlsplit(back.headers["location"]).query)["google_oauth_pending"][0]
            client.post("/api/oauth/google/confirm", json={"pending_id": pending, "import_email": True, "import_calendar": True})
            for file, count in ((core.EMAIL_ACCOUNTS_FILE, 1), (core.CALENDAR_ACCOUNTS_FILE, 1)):
                self.assertEqual(len(core._load_json_list(file)), count)
            self.assertEqual(len(mail._load_google_oauth()["accounts"]), 1)

            refused = httpx.MockTransport(lambda _: httpx.Response(400, json={"error": "invalid_grant", "error_description": "Bad Request"}))
            with patch.object(mail, "http_client", lambda **_: httpx.AsyncClient(transport=refused)):
                with self.assertRaisesRegex(RuntimeError, "Sign in with Google"):
                    asyncio.run(mail._google_access_token(account["google_account_id"]))
                state = parse_qs(urlsplit(client.get("/api/oauth/google/login").headers["location"]).query)["state"][0]
                self.assertIn("Bad+Request", client.get("/api/oauth/google/callback", params={"code": "c", "state": state}).headers["location"].replace("%20", "+"))

    def test_a_google_app_password_may_have_spaces(self):
        account = {"label": "a", "provider": "gmail", "email": "ann@gmail.com", "imap_host": "imap.gmail.com", "smtp_host": "smtp.gmail.com"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(core, "EMAIL_ACCOUNTS_FILE", Path(tmp) / "e.json"), \
                patch.object(mail, "_test_imap_login") as login:
            client = TestClient(main.app, base_url="http://127.0.0.1:8081")
            self.assertEqual(client.post("/api/email/accounts", json={**account, "app_password": "abcd\u00a0efgh ijkl mnop "}).status_code, 200)
            self.assertEqual(login.call_args.args[-1], "abcdefghijklmnop")
            self.assertIn("16 letters", client.post("/api/email/accounts", json={**account, "app_password": "my password"}).json()["detail"])
            login.side_effect = imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials (Failure)")
            self.assertIn("Google did not accept", client.post("/api/email/accounts", json={**account, "app_password": "abcdefghijklmnop"}).json()["detail"])


class MicrosoftSignInTests(unittest.TestCase):
    ID = "1a2b3c4d-1234-1234-1234-1a2b3c4d5e6f"

    def test_sign_in_adds_the_mailbox_and_keeps_the_newest_token(self):
        asked = []

        def microsoft(request):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            asked.append(form)
            who = base64.urlsafe_b64encode(json.dumps({"preferred_username": "ann@hotmail.co.uk"}).encode()).decode().rstrip("=")
            return httpx.Response(200, json={"access_token": "at", "refresh_token": f"rt{len(asked)}", "id_token": f"h.{who}.s"})

        with tempfile.TemporaryDirectory() as tmp, patch.object(mail, "MICROSOFT_OAUTH_FILE", Path(tmp) / "m.json"), \
                patch.object(core, "EMAIL_ACCOUNTS_FILE", Path(tmp) / "e.json"), \
                patch.object(mail, "_open_imap") as opened, \
                patch.object(mail, "http_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(microsoft))):
            client = TestClient(main.app, base_url="http://127.0.0.1:8081", follow_redirects=False)
            self.assertIn("not set up", client.get("/api/oauth/microsoft/login").text)
            self.assertEqual(client.post("/api/oauth/microsoft/config", json={"client_id": "nonsense"}).status_code, 400)
            client.post("/api/oauth/microsoft/config", json={"client_id": f" {self.ID} "})

            login = {k: v[0] for k, v in parse_qs(urlsplit(client.get("/api/oauth/microsoft/login").headers["location"]).query).items()}
            self.assertEqual(login["redirect_uri"], "http://localhost:8081/api/oauth/microsoft/callback")
            self.assertIn("expired", client.get("/api/oauth/microsoft/callback", params={"code": "c", "state": "forged"}).text)
            self.assertEqual(asked, [])

            for _ in range(2):  # signing in twice must not add it twice
                state = parse_qs(urlsplit(client.get("/api/oauth/microsoft/login").headers["location"]).query)["state"][0]
                done = client.get("/api/oauth/microsoft/callback", params={"code": "c", "state": state})
                self.assertIn("Signed in as ann@hotmail.co.uk", done.text)
            self.assertNotIn("client_secret", asked[0])
            accounts = client.get("/api/email/accounts")
            self.assertEqual(len(accounts.json()["accounts"]), 1)
            self.assertNotIn("rt2", accounts.text + client.get("/api/oauth/microsoft/config").text)

            account = core._load_json_list(core.EMAIL_ACCOUNTS_FILE)[0]
            self.assertEqual((account["imap_host"], account["smtp_host"]), ("outlook.office365.com", "smtp-mail.outlook.com"))
            for used in ("rt2", "rt3"):
                self.assertEqual(asyncio.run(mail._access_token(account)), "at")
                self.assertEqual(asked[-1]["refresh_token"], used)

            opened.side_effect = imaplib.IMAP4.error("AUTHENTICATE failed.")
            state = parse_qs(urlsplit(client.get("/api/oauth/microsoft/login").headers["location"]).query)["state"][0]
            page = client.get("/api/oauth/microsoft/callback", params={"code": "c", "state": state}).text
            self.assertIn("use IMAP", page)
            self.assertNotIn("window.close()", page)

    def test_a_refusal_is_shown_as_text(self):
        with patch.object(mail, "MICROSOFT_CLIENT_ID", self.ID), patch.object(mail, "MICROSOFT_OAUTH_FILE", Path("no such file")):
            client = TestClient(main.app, base_url="http://127.0.0.1:8081", follow_redirects=False)
            state = parse_qs(urlsplit(client.get("/api/oauth/microsoft/login").headers["location"]).query)["state"][0]
            page = client.get("/api/oauth/microsoft/callback", params={"state": state, "error": "x", "error_description": "<script>1"}).text
        self.assertIn("&lt;script&gt;1", page)

    def test_country_addresses_are_recognised(self):
        for domain, provider in {"hotmail.co.uk": "outlook", "live.nl": "outlook", "outlook.com": "outlook", "yahoo.fr": "yahoo",
                                 "yahoo.com.au": "yahoo", "gmail.com": "gmail", "live.example.com": None, "example.org": None}.items():
            self.assertEqual(mail._known_provider(domain), provider, domain)


# These tests must never reach the mail of whoever runs them
mailspring._config_file = lambda: Path("no such folder") / "config.json"


class MailspringTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "Mailspring" / "config.json"
        for patcher in (patch.object(mailspring, "_config_file", lambda: self.file), patch.dict(mailspring._session, clear=True),
                        patch.object(core, "EMAIL_ACCOUNTS_FILE", Path(tmp.name) / "e.json"), patch.object(mail, "_harvest_contacts")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(main.app, base_url="http://127.0.0.1:8081")
        self.asked, self.sessions = [], 0

    def answer(self, request):
        body = json.loads(request.content)
        if request.headers["authorization"] != "Bearer secret":
            return httpx.Response(401)
        if body["method"] == "initialize":
            self.sessions += 1
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 0, "result": {}}, headers={"mcp-session-id": f"s{self.sessions}"})
        if request.headers["mcp-session-id"] != f"s{self.sessions}":
            return httpx.Response(400)
        if "id" not in body:
            return httpx.Response(202)
        name, args = body["params"]["name"], body["params"]["arguments"]
        self.asked.append((name, args))
        data = {"list_accounts": [{"id": "1a", "email": "ann@example.com"}],
                "list_folders": [{"id": "f2", "name": "Bills", "role": None}, {"id": "f1", "name": "Posteingang", "role": "inbox"}],
                "list_threads": [{"id": "t1", "subject": "Hi", "snippet": "See", "unread": True}],
                "get_thread": {"messages": [{"body": "old"}, {"from": [{"name": "Bob", "email": "bob@example.com"}], "date": "2026-12-01T10:00:00Z",
                                                              "body": "<p>See <b>you</b></p><script>x</script>"}, {"body": "mine", "draft": True}]},
                "create_draft": {"headerMessageId": "h1"}}.get(name, {"ok": True})
        failed = name == "archive_threads"
        text = json.dumps({"error": "Access denied"} if failed else data)
        message = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}], "isError": failed}}
        return httpx.Response(200, text=f"event: message\ndata: {json.dumps(message)}\n\n", headers={"content-type": "text/event-stream"})

    def connect(self):
        self.file.parent.mkdir()
        self.file.write_text(json.dumps({"*": {"core": {"mcp": {"enabled": True, "token": "secret"}}}}))
        patcher = patch.object(mailspring, "http_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(self.answer)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_mail_is_read_and_sent_through_it(self):
        self.connect()
        account = self.client.get("/api/email/accounts").json()["accounts"][0]
        self.assertEqual((account["id"], account["email"]), ("ms-1a", "ann@example.com"))
        self.assertEqual(self.client.get("/api/email/ms-1a/folders").json()["folders"], [{"name": "INBOX", "unread": 1}, {"name": "Bills", "unread": 0}])
        got = self.client.get("/api/email/ms-1a/messages?folder=INBOX").json()["messages"][0]
        self.assertEqual((got["uid"], got["from"], got["body"], got["unread"]), ("t1", "Bob <bob@example.com>", "See you", True))
        self.sessions += 1  # Mailspring was restarted
        self.assertEqual(self.client.delete("/api/email/ms-1a/messages/t1").status_code, 200)
        self.assertEqual(self.asked[-1], ("trash_threads", {"threadIds": ["t1"]}))
        refused = self.client.post("/api/email/ms-1a/messages/t1/archive")
        self.assertEqual((refused.status_code, refused.json()["detail"]), (502, "Access denied"))
        self.client.post("/api/email/send", json={"account_id": "ms-1a", "to": "Bob <bob@example.com>", "subject": "Re", "body": "a < b\nc"})
        self.assertEqual(self.asked[-2][1], {"accountId": "1a", "subject": "Re", "body": "a &lt; b<br>c", "to": [{"name": "Bob", "email": "bob@example.com"}]})
        self.assertEqual(self.asked[-1], ("send_draft", {"headerMessageId": "h1"}))

    def test_without_it_the_other_accounts_still_work(self):
        self.assertEqual(self.client.get("/api/email/accounts").json(), {"accounts": []})
        self.assertIn("Set up mail", self.client.get("/api/email/ms-1a/folders").json()["detail"])

    def test_setting_up_keeps_what_is_there(self):
        self.file.parent.mkdir()
        self.file.write_text(json.dumps({"*": {"accounts": [{"id": "1a"}], "core": {"themes": ["mine"]}}}))
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("x-1/settings.json", json.dumps({"core": {"theme": "ui-automatic"}}))
            z.writestr("x-1/packages/a/lib/main.js", "1")
            z.writestr("x-1/packages/../../../evil.js", "1")
        addons = httpx.MockTransport(lambda _: httpx.Response(200, content=archive.getvalue()))
        with patch.object(mailspring, "_program", lambda: ["mailspring"]), patch.object(mailspring, "_is_running", return_value=True) as running, \
                patch.object(mailspring, "start") as start, patch.object(mailspring, "http_client", lambda **_: httpx.AsyncClient(transport=addons)):
            self.assertIn("Close it", self.client.post("/api/mailspring/setup").text)
            start.assert_not_called()
            running.return_value = False
            self.assertIn('"done": true', self.client.post("/api/mailspring/setup").text)
            start.assert_called_once()
        saved = json.loads(self.file.read_text())["*"]
        self.assertEqual((saved["accounts"], saved["core"]["themes"], saved["core"]["theme"]), ([{"id": "1a"}], ["mine"], "ui-automatic"))
        self.assertTrue(saved["core"]["mcp"]["enabled"] and saved["core"]["mcp"]["token"])
        self.assertTrue((self.file.parent / "packages/a/lib/main.js").is_file())
        self.assertEqual(list(self.file.parent.parent.rglob("evil.js")), [])


class MailTests(unittest.TestCase):
    """Sequence numbers and UIDs differ on any mailbox that ever had a delete."""

    ACCOUNT = {"imap_host": "h", "username": "u", "app_password": "p", "email": "e"}

    class Imap:
        capabilities = ("IMAP4REV1", "UIDPLUS")

        def __init__(self, *args, **kwargs):
            self.log = MailTests.log

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def login(self, *args):
            pass

        def list(self):
            return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren) "/" "Archive"']

        def status(self, *args):
            return "OK", [b'"x" (UNSEEN 0)']

        def select(self, folder="INBOX", readonly=False):
            self.log.append(("select", folder))
            return "OK", [b"1"]

        def search(self, *args):
            return "OK", [b"1 2"]

        def fetch(self, seq, what):
            self.log.append(("fetch", seq, what))
            return "OK", [(b"%s (UID 9%s FLAGS ())" % (seq, seq), b"Subject: s\r\n\r\nbody")]

        def store(self, seq, *args):
            self.log.append(("seq-store", seq, *args))
            return "OK", []

        def expunge(self):
            self.log.append(("expunge",))
            return "OK", []

        def uid(self, command, *args):
            self.log.append(("uid", command.upper(), *args))
            if command.upper() == "SEARCH":
                return "OK", [b"91 92"]
            if command.upper() == "FETCH":
                return "OK", [(b"2 (UID 92 FLAGS () BODY[] {20}", b"Subject: s\r\n\r\nbody"), b")"]
            return "OK", []

    def setUp(self):
        MailTests.log = []
        patcher = patch("imaplib.IMAP4_SSL", self.Imap)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_listing_returns_real_uids_without_marking_mail_read(self):
        messages = mail._imap_fetch(self.ACCOUNT, "INBOX", 1)
        self.assertEqual([m["uid"] for m in messages], ["92"])
        fetches = " ".join(str(entry) for entry in self.log if "FETCH" in str(entry).upper())
        self.assertNotIn("RFC822", fetches)
        self.assertIn("BODY.PEEK[]", fetches)

    def test_delete_and_mark_read_use_the_uid(self):
        mail._imap_delete(self.ACCOUNT, "INBOX", "92")
        mail._imap_mark_read(self.ACCOUNT, "INBOX", "92")
        self.assertFalse([entry for entry in self.log if entry[0] == "seq-store"], self.log)
        self.assertEqual(len([e for e in self.log if e[:3] == ("uid", "STORE", "92")]), 2)

    def test_folder_names_with_spaces_are_quoted(self):
        mail._imap_fetch(self.ACCOUNT, "[Gmail]/All Mail", 1)
        self.assertIn(("select", '"[Gmail]/All Mail"'), self.log)

    def test_autoconfig_reads_ssl_from_the_outgoing_server(self):
        xml = """<c><incomingServer type="imap"><hostname>i</hostname><port>993</port><socketType>SSL</socketType></incomingServer>
                 <outgoingServer type="smtp"><hostname>o</hostname><port>587</port><socketType>STARTTLS</socketType></outgoingServer></c>"""
        self.assertFalse(mail._parse_autoconfig_xml(xml)["smtp_ssl"])


class SafetyTests(TempDbCase):
    def test_other_websites_cannot_call_the_api(self):
        evil = {"Origin": "https://evil.example"}
        self.assertEqual(self.client.post("/api/conversations", json=[], headers=evil).status_code, 403)
        self.assertEqual(self.client.get("/api/version", headers={"Host": "evil.example"}).status_code, 403)
        same = {"Origin": "http://127.0.0.1:8081"}
        self.assertEqual(self.client.post("/api/conversations", json=[], headers=same).status_code, 200)

    def test_deleting_a_model_cannot_delete_the_whole_folder(self):
        models = self.dir / ".lmstudio" / "models"
        (models / "a").mkdir(parents=True)
        with patch.object(Path, "home", return_value=self.dir):
            result = asyncio.run(model_library.delete_model(".", provider="lmstudio"))
        self.assertFalse(result["success"])
        self.assertTrue((models / "a").exists())

    def test_keys_from_the_environment_are_not_written_to_disk(self):
        keys_file = self.dir / "api_keys.json"

        async def accept(provider, key):
            pass

        with patch.object(core, "API_KEYS_FILE", keys_file), patch.object(cloud, "_test_cloud_key", accept), \
                patch.dict(os.environ, {"OPENAI_API_KEY": "from-env"}):
            asyncio.run(model_library.set_api_key(model_library.ApiKeyRequest(provider="anthropic", key="typed")))
        self.assertEqual(json.loads(keys_file.read_text()), {"anthropic": "typed"})

    def test_backend_defaults_are_not_changed_by_loading(self):
        path = self.dir / "config.json"
        path.write_text(json.dumps({"airllm": {"base_url": "http://changed"}}))
        with patch.object(backend_config, "BACKEND_CONFIG_PATH", str(path)):
            backend_config.load_backend_config()
        self.assertNotEqual(backend_config.DEFAULT_BACKEND_CONFIG["airllm"]["base_url"], "http://changed")

    def test_routine_deleted_while_running_stays_deleted(self):
        path = self.dir / "routines.json"
        core._save_json_list(path, [{"id": "r", "name": "n", "model": "m", "task": "t"}])

        async def run(model, task):
            core._save_json_list(path, [])
            return {"success": True, "result": "", "tool_calls": []}

        with patch.object(routines, "ROUTINES_FILE", path), patch.object(routines, "run_routine_task", run), \
                patch.object(core, "_notify", lambda *a: None):
            asyncio.run(routines._execute_routine("r"))
        self.assertEqual(json.loads(path.read_text()), [])

    def test_backup_contains_the_chats(self):
        import io
        import zipfile
        self.client.post("/api/conversations", json=[ConversationTests.CONV])
        data = self.client.get("/api/backup/export").content
        self.client.delete("/api/conversations/1")
        archive = zipfile.ZipFile(io.BytesIO(data))
        self.assertIn("conversations.json", archive.namelist())
        only_chats = io.BytesIO()
        with zipfile.ZipFile(only_chats, "w") as out:
            out.writestr("conversations.json", archive.read("conversations.json"))
        self.client.post("/api/backup/import", files={"file": ("b.zip", only_chats.getvalue())})
        self.assertEqual(len(self.client.get("/api/conversations").json()[0]["messages"]), 4)

    def test_restoring_a_backup_keeps_saved_passwords(self):
        import io
        import zipfile
        accounts = self.dir / "email_accounts.json"
        core._save_json_list(accounts, [{"id": "a", "email": "me@example.com", "app_password": "secret"}])
        with patch.dict(core._ACCOUNT_FILES, {"email_accounts.json": accounts}):
            backup = self.client.get("/api/backup/export").content
            self.assertNotIn(b"secret", b"".join(
                zipfile.ZipFile(io.BytesIO(backup)).read(n) for n in ["email_accounts.json"]))
            only = io.BytesIO()
            with zipfile.ZipFile(only, "w") as out:
                out.writestr("email_accounts.json", zipfile.ZipFile(io.BytesIO(backup)).read("email_accounts.json"))
            self.client.post("/api/backup/import", files={"file": ("b.zip", only.getvalue())})
        self.assertEqual(json.loads(accounts.read_text())[0]["app_password"], "secret")

    def test_damaged_settings_are_kept_for_recovery(self):
        path = self.dir / "list.json"
        path.write_text('[{"id": 1}, {"id"')
        with self.assertLogs("storage", "ERROR"):
            self.assertEqual(storage.read_json(path, []), [])
        self.assertEqual((self.dir / "list.json.damaged").read_text(), '[{"id": 1}, {"id"')

    def test_agent_cannot_kill_the_app_on_windows(self):
        for command in ("taskkill /F /IM python.exe", "Stop-Process -Name python", "pkill -f uvicorn",
                        f"taskkill /PID {os.getpid()} /F"):
            self.assertTrue(agent_tools._would_kill_own_server(command), command)
        for command in ("taskkill /IM notepad.exe", "python build.py", "echo 8081"):
            self.assertFalse(agent_tools._would_kill_own_server(command), command)

    def test_notification_text_never_reaches_the_script(self):
        calls = []
        done = threading.Event()

        def run(args, **kwargs):
            calls.append((args, kwargs))
            done.set()

        nasty = "\u2019; Remove-Item x; \u2018"
        with patch.dict(core.HOST_ENV, {"system": "Windows"}), patch.object(subprocess, "run", run):
            core._notify(nasty, "body")
            self.assertTrue(done.wait(5))
        self.assertNotIn("Remove-Item", " ".join(calls[0][0]))
        self.assertEqual(calls[0][1]["env"]["ACM_TITLE"], nasty)


class LanguageServerTests(unittest.TestCase):
    def test_servers_may_write_a_windows_address_differently(self):
        with patch.object(lsp, "WINDOWS", True):
            self.assertEqual(lsp._LspClient._key("file:///c%3A/Users/A/b.ts"), lsp._LspClient._key("file:///C:/Users/A/b.ts"))
        with patch.object(lsp, "WINDOWS", False):
            self.assertNotEqual(lsp._LspClient._key("file:///a/B.ts"), lsp._LspClient._key("file:///a/b.ts"))

    def test_one_failed_install_does_not_stop_the_rest(self):
        got = []

        async def run():
            with patch.object(lsp.shutil, "which", side_effect=lambda p: p in ("node", "npm")), \
                    patch.object(lsp, "_get_npm_packages", AsyncMock(side_effect=RuntimeError("offline"))), \
                    patch.object(lsp, "_get_pip_package", AsyncMock(side_effect=got.append)), \
                    patch.object(lsp, "_get_rust_analyzer", AsyncMock(side_effect=lambda: got.append("rust"))), \
                    patch.object(lsp, "_get_rtk", AsyncMock(side_effect=lambda: got.append("rtk"))):
                return [event async for event in lsp._install()]
        events = asyncio.run(run())
        self.assertEqual(got, ["shellcheck", "clangd", "rust", "rtk"])
        self.assertIn("Bash: offline", events[-1]["error"])


class ProviderTests(unittest.TestCase):
    def test_gateway_spend_uses_live_prices(self):
        async def prices():
            return {"m": {"model": "m", "input_per_mtok": 2.0, "output_per_mtok": 4.0, "is_free": False}}

        reply = json.dumps({"choices": [{"message": {"content": "hi"}}],
                            "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 500_000}}).encode()
        with FakeServer([reply]) as server, \
                patch.dict(cloud.OPENAI_COMPATIBLE_BASE_URLS, {"nanogpt": server.url}), \
                patch.dict(cloud.GATEWAY_LIVE_PRICING_FETCHERS, {"nanogpt": prices}):
            text, usage = asyncio.run(cloud._call_openai_compatible_cloud("nanogpt", "m", [], "", "key"))
        self.assertEqual((text, usage["cost"]), ("hi", 4.0))

    def test_claude_answers_are_streamed_and_not_cut_short(self):
        events = [{"type": "message_start", "message": {"usage": {"input_tokens": 10, "output_tokens": 1}}},
                  {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "hm"}},
                  {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hel"}},
                  {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "lo"}},
                  {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 7}}]
        body = b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)
        with FakeServer(split(body, 50, 300)) as server, patch.object(cloud, "ANTHROPIC_URL", server.url), \
                patch.dict(cloud._anthropic_limits, {"claude-x": 64_000}):
            text, usage = asyncio.run(cloud._call_anthropic("claude-x", [{"role": "user", "content": "hi"}], "", "key"))
        self.assertEqual((text, usage["input_tokens"], usage["output_tokens"]), ("Hello", 10, 7))

    def test_server_addresses(self):
        for value, expected in {
            "": "http://127.0.0.1:11434", "0.0.0.0": "http://127.0.0.1:11434",
            "0.0.0.0:9000": "http://127.0.0.1:9000", "192.168.1.5": "http://192.168.1.5:11434",
            "http://box:1/": "http://box:1", "https://ai.example.com/ollama": "https://ai.example.com/ollama",
            "[::1]:5000": "http://[::1]:5000",
        }.items():
            with patch.dict(os.environ, {"OLLAMA_HOST": value}):
                self.assertEqual(http_util.server_url("OLLAMA_HOST", 11434), expected)


class BlankGameTests(unittest.TestCase):
    PAGE = """<canvas></canvas><script src="config.js"></script><script>
const pen = document.querySelector('canvas').getContext('2d');
const car = new Image();
function loop() { pen.drawImage(car, 0, 0); requestAnimationFrame(loop); }
</script>"""

    def pictures(self, **files):
        files = {name.replace("_", "."): text for name, text in files.items()}
        return [(name, what) for name, what in project_check._game_problems(files) if "pictures" in what]

    def test_a_blank_canvas_is_repaired_where_the_drawing_is(self):
        files = {"index.html": self.PAGE, "config.js": "const CONFIG = {" + "a: 1," * 500 + "};"}
        self.assertEqual(project_check._main_script(files), "index.html")
        files = {"index.html": '<script src="config.js"></script><script src="game.js"></script>', "config.js": files["config.js"], "game.js": "requestAnimationFrame(loop)"}
        self.assertEqual(project_check._main_script(files), "game.js")

    def test_pictures_that_nobody_made_are_reported(self):
        self.assertEqual([name for name, _ in self.pictures(index_html=self.PAGE, config_js="")], ["index.html"])
        loaded = "const car = new Image(); car.src = 'assets/car.png'; pen.drawImage(car, 0, 0);"
        page = '<script src="game.js"></script>'
        self.assertIn("assets/car.png", self.pictures(index_html=page, game_js=loaded)[0][1])
        for fine in ("if (car.complete) " + loaded, loaded.replace("assets/car.png", "data:image/png;base64,AA"), "pen.drawImage(buffer, 0, 0)"):
            self.assertEqual(self.pictures(index_html=page, game_js=fine), [], fine)


class SmallChangesTests(unittest.TestCase):
    OLD = "let a = 1;  \nlet b = 2;\nlet a2 = 1;\n"

    def change(self, *pairs):
        return project_check._changed("Sure:\n" + "\n".join(f"<<<<<<< SEARCH\n{a}\n=======\n{b}\n>>>>>>> REPLACE" for a, b in pairs), self.OLD)

    def test_only_changes_that_fit_exactly_once_are_made(self):
        self.assertEqual(self.change(("let a = 1;\nlet b = 2;", "let a = 5;\\n"), ("let a2 = 1;", "")), "let a = 5;\\n\n\n")
        self.assertIsNone(self.change(("let b = 2;", "x"), ("let c = 3;", "y")))
        self.assertIsNone(self.change(("", "x")))
        self.assertEqual(self.change(("  let b = 2;", "let b = 3;")), self.OLD.replace("b = 2", "b = 3"))
        self.assertIsNone(project_check._changed("no changes", self.OLD))

    def test_long_files_are_changed_and_not_written_again(self):
        async def ask(model, prompt):
            asked.append(prompt)
            yield {"type": "text", "text": answers.pop(0)}

        async def run():
            answer = await project_check.repair_project(project_check.RepairRequest(model="m", app_name="x", content=project_check.write_files({"game.js": code}), errors=["game.js is stuck"]))
            return [json.loads(line) async for line in answer.body_iterator][-1]
        code, asked = "let x = 260;\n" + "// filler\n" * 900, []
        answers = ["<<<<<<< SEARCH\nlet x = 260;\n=======\nlet x = 80;\n>>>>>>> REPLACE"]
        with patch.object(project_check, "_ask", ask):
            done = asyncio.run(run())
        self.assertIn("Answer only with the changes", asked[0])
        self.assertEqual(done["files"]["game.js"], code.replace("260", "80"))
        self.assertEqual((done["fixed"], done["problems"]), (["game.js"], []))


class ProjectCheckTests(unittest.TestCase):
    """Finding and repairing what is broken in a generated project, and the map of a code base."""

    GAME = """=== FILE: package.json ===
{"main": "main.js", "devDependencies": {"electron": "latest"}}
=== END FILE ===
=== FILE: main.js ===
const { app } = require('electron');
require('left-pad');
=== END FILE ===
=== FILE: index.html ===
<script src="game.js"></script><script src="https://example.com/x.js"></script><script src="sound.js"></script>
=== END FILE ===
"""

    def repair(self, content, answers, errors=()):
        asked = []

        async def answer(model, messages, timeout=600):
            asked.append(messages[-1]["content"])
            if not answers:
                yield b'{"error": "out of memory"}'
                return
            line = json.dumps({"message": {"content": answers.pop(0)}, "done": True}).encode() + b"\n"
            yield line[:7]  # as a real stream does, stop anywhere
            yield line[7:]
        with patch.object(cloud, "_stream_chat_ndjson", answer):
            r = TestClient(main.app, base_url="http://127.0.0.1").post("/api/project/repair", json={
                "model": "m", "app_name": "Pong", "content": content, "errors": list(errors)})
        return [json.loads(line) for line in r.text.splitlines()][-1], asked

    def test_missing_files_packages_and_unfinished_files_are_found(self):
        files, unfinished = project_check.read_files(self.GAME + "=== FILE: game.js ===\nfunction go() {\n")
        found = project_check.find_problems(files, unfinished)
        self.assertEqual([name for name, _ in found], ["game.js", "main.js", "index.html"])
        self.assertIn("left-pad", found[1][1])
        self.assertIn("sound.js", found[2][1])

    def test_only_broken_files_are_sent_and_replaced(self):
        content = self.GAME.replace("require('left-pad');\n", "") + "=== FILE: game.js ===\nlet a = 1;\n=== END FILE ===\n"
        result, asked = self.repair(content, ["Here it is:\n\n### sound.js\n```js\nlet s = 2;\n```\nThis adds it."])
        self.assertEqual((result["fixed"], result["problems"]), (["sound.js"], []))
        self.assertIn("sound.js has to be added", asked[0])
        self.assertEqual(set(result["files"]), {"package.json", "main.js", "index.html", "game.js", "sound.js"})
        self.assertEqual(project_check.read_files(result["content"])[0], result["files"])

    def test_answers_that_are_not_the_file_are_not_taken(self):
        old = {"game.js": "let a = 1;\n" * 200}
        self.assertIsNone(project_check._one_file("### Update `game.js`\nUse import instead.\n```js\nlet a", "game.js"))
        self.assertFalse(project_check._better(old, "game.js", "let a = 2;\n"))
        self.assertTrue(project_check._better(old, "game.js", old["game.js"] + "let b;\n"))
        page = {**old, "index.html": '<script src="game.js"></script>'}
        self.assertTrue(project_check._better(page, "game.js", "addEventListener('keydown', () => { paused = 1; });\n"))
        names = project_check.read_files("".join(f"=== FILE: {n} ===\nx\n=== END FILE ===\n" for n in ("### Update `a.js`", "Settings for it", "../e.js", "C:/e.js", "src/a b.js")))[0]
        self.assertEqual(list(names), ["src/a b.js"])

    def test_scripts_that_declare_the_same_name_get_their_own(self):
        page = '<script src="a.js"></script>\n<script>\n    let state = 1;\n    function f() {\n      let inner = 1;\n    }\n</script>\n<script src="b.js"></script>'
        files = {"index.html": page, "a.js": "const size = 1;\nvar shared = 1;\n",
                 "b.js": "const state = 2;\nlet size = 2;\nvar shared = 2;\nlet inner = {state: 'state', ...state};\nstate + this.state + stateful + size;\n"}
        self.assertEqual(project_check.tidy(files), ["b.js"])
        self.assertEqual(files["b.js"], "const state2 = 2;\nlet size2 = 2;\nvar shared = 2;\nlet inner = {state: 'state', ...state2};\nstate2 + this.state + stateful + size2;\n")
        self.assertEqual(files["index.html"], page)
        files = {"index.html": '<script src="a.js"></script><script>\n  let size = 1;\n  size++;\n</script>', "a.js": "class size {}\n"}
        self.assertEqual(project_check.tidy(files), ["index.html"])
        self.assertIn("let size2 = 1;\n  size2++;", files["index.html"])
        self.assertEqual(project_check.tidy(files), [])

    def test_a_game_gets_a_name_of_its_own(self):
        rules = "The game is set in Vice City, in the state of Leonida."
        self.assertEqual(project_check._borrowed("Vice City Stories", "gta 6", rules), ["Vice City Stories", "Vice City"])
        self.assertEqual(project_check._borrowed("GTA6 Clone", "gta 6", rules), ["GTA6 Clone"])
        self.assertEqual(project_check._borrowed("Neon Harbor", "gta 6", rules), [])
        files = {"index.html": "<title>Vice City Stories</title><h1>VICE CITY</h1>", "a.js": "class ViceCity {}\nconst k = 'gta6_highscore', viceCity = 1;", "package.json": '{"name": "gta-6"}'}
        project_check.rename_game(files, ["Vice City Stories", "Vice City", "gta 6"], "Neon Harbor")
        self.assertEqual(files, {"index.html": "<title>Neon Harbor</title><h1>NEON HARBOR</h1>", "package.json": '{"name": "neon-harbor"}',
                                 "a.js": "class NeonHarbor {}\nconst k = 'neonHarbor_highscore', neonHarbor = 1;"})
        files = {"a.js": "class Snake {}\nconst snake = new Snake();"}
        project_check.rename_game(files, ["snake"], "Neon Coil")
        self.assertEqual(files["a.js"], "class NeonCoil {}\nconst snake = new NeonCoil();")

    def test_module_code_is_taken_out_of_plain_page_scripts(self):
        files = {"package.json": '{"main": "main.js", "devDependencies": {"electron": "latest"}}', "main.js": "const { app } = require('electron');\n",
                 "index.html": '<script src="config.js"></script>\n<script src="main.js"></script>\n', "config.js": "export const a = 1;\nmodule.exports = a;\nexport { a };\n",
                 "tool.js": "module.exports = 1;\n"}
        self.assertEqual(sorted(project_check.tidy(files)), ["config.js", "index.html"])
        started = {"package.json": '{"main": "main.js", "dependencies": {"electron": "1"}}', "main.js": "path.join(__dirname, 'preload.js')"}
        self.assertEqual(project_check.tidy(started), ["preload.js"])
        self.assertEqual((files["config.js"], files["index.html"]), ("const a = 1;\n", '<script src="config.js"></script>\n'))
        self.assertIn("requestAnimationFrame", str(project_check.find_problems(files, platform="game")))
        self.assertNotIn("requestAnimationFrame", str(project_check.find_problems(files)))

    def test_code_fences_around_a_file_are_not_part_of_it(self):
        for text, expected in {"```js\nlet a = 1;\n```\n": "let a = 1;\n", "# Read\n```sh\nnpm start\n```\n": "# Read\n```sh\nnpm start\n```\n",
                               "```\n```\n": "\n", "```sh\na\n```\nor\n```sh\nb\n```\n": "```sh\na\n```\nor\n```sh\nb\n```\n"}.items():
            with self.subTest(text):
                files, _ = project_check.read_files(f"=== FILE: a.js ===\n{text}=== END FILE ===")
                self.assertEqual(files["a.js"], expected)

    def test_repairs_made_before_the_model_fails_are_kept(self):
        content = self.GAME + "=== FILE: game.js ===\nlet = 1;\n=== END FILE ===\n"
        result, asked = self.repair(content, ["```json\n{\"main\": \"main.js\", \"devDependencies\": {\"electron\": \"latest\", \"left-pad\": \"1.3.0\"}}\n```"])
        self.assertIn("out of memory", " ".join(result["problems"]))
        self.assertEqual(len(asked), 2)

    def test_a_good_project_is_left_alone(self):
        content = "=== FILE: a.json ===\n{}\n=== END FILE ==="
        result, asked = self.repair(content, [])
        self.assertEqual((asked, result["content"], result["problems"]), ([], content, []))

    def test_a_repair_that_makes_it_worse_is_refused(self):
        content = "=== FILE: a.json ===\n{\"speed\": 1}\n=== END FILE ==="
        result, asked = self.repair(content, ["=== FILE: a.json ===\n{\n=== END FILE ==="] * 3, ["speed is not defined"])
        self.assertIn("speed is not defined", asked[0])
        self.assertEqual((result["files"]["a.json"], result["problems"]), ('{"speed": 1}\n', ["speed is not defined"]))

    def test_the_map_puts_the_most_used_file_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, text in {"zcore.py": "def load_settings():\n    pass\n", "a.py": "import zcore\nzcore.load_settings()\n", "b.py": "from zcore import load_settings\n",
                               "pay.js": "export function sendInvoice(to) {}\n", "node_modules/x.js": "function hidden() {}"}.items():
                (root / name).parent.mkdir(exist_ok=True)
                (root / name).write_text(text)
            overview = repo_map.code_map(root)
            self.assertTrue(overview.startswith("zcore.py\n  1: def load_settings():"), overview)
            self.assertNotIn("hidden", overview)
            self.assertTrue(repo_map.code_map(root, "invoice").startswith("pay.js"))


class RecreateTests(unittest.TestCase):
    """Reading an app's code and recreating a game, without the network."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        for target, name, value in ((core, "load_config", lambda: {"save_dir": str(self.home)}),
                                    (files_api, "_wide_scan_roots", lambda: [self.home])):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(main.app, base_url="http://127.0.0.1")

    def archive(self, **files):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as t:
            for path, text in files.items():
                entry = tarfile.TarInfo("top/" + path.replace("__", "/") + ".yaml")
                entry.size = len(text)
                t.addfile(entry, io.BytesIO(text.encode()))
        return out.getvalue()

    def test_remakes_are_matched_and_ranked(self):
        listed = games._read_list(self.archive(
            originals__p="- name: Pac-Man\n  names: [Puck Man]\n  external: {wikipedia: Pac-Man}\n- name: Pac-Land\n",
            games__a="- {name: Alike, originals: [Pac-Man], type: similar, status: playable, repo: 'https://github.com/a/a'}\n"
                     "- {name: Broken, originals: [Pac-Man], type: remake, status: unplayable}\n"
                     "- {name: Exact, originals: [Pac-Man], type: remake, status: playable, repo: 'https://github.com/a/b'}\n"
                     "- {name: Editor, originals: [Pac-Man], type: tool, status: N/A}\n"
                     "- {name: Other, originals: [Pac-Land], type: remake, status: playable}\n"))
        for name in ("pac man", "Puck Man"):
            original, remakes = games._match(listed, name)
            self.assertEqual(original["wikipedia"], "Pac-Man")
            self.assertEqual([g["name"] for g in remakes], ["Exact", "Alike", "Broken"])
        self.assertEqual(games._match(listed, "Tetris"), (None, []))

    def test_only_github_projects_are_downloaded(self):
        (self.home / "taken").mkdir()
        for repo, status in (("https://evil.example/a/b", 422), ("https://github.com/a/..", 422),
                             ("https://github.com/a/b/../../c", 422), ("https://github.com/a/taken", 409)):
            self.assertEqual(self.client.post("/api/games/download", json={"repo": repo}).status_code, status, repo)

    def test_game_prompt_has_the_rules(self):
        prompts = []

        def stream(model, messages, timeout):
            prompts.append(messages[-1]["content"])
            return iter(())
        with patch.object(projects.cloud, "_stream_chat_ndjson", stream):
            for platform in ("game", "desktop"):
                self.client.post("/api/generate", json={"model": "m", "app_name": "Pong", "platform": platform,
                                                        "game_rules": "First to 11 wins."})
        self.assertIn("First to 11 wins.", prompts[0])
        self.assertIn("electron", prompts[0])
        self.assertNotIn("All screen components", prompts[0])
        self.assertNotIn("First to 11 wins.", prompts[1])
        self.assertIn("All screen components", prompts[1])

    def decompile(self, classes, **answers):
        apk = self.home / "app.apk"
        with zipfile.ZipFile(apk, "w") as z:
            z.writestr("lib/arm64-v8a/libflutter.so", "")

        class Rea:
            async def call(self, tool, **a):
                if tool == "search_android_classes":
                    return {"matches": classes if a["query"] == "com.maker" else []}
                if tool == "inspect_android_class":
                    return {"fields": [{"name": "score", "reported_type": "int"}],
                            "methods": [{"name": "play", "overload_index": 0, "reported_signature": "play(): void"},
                                        {"name": "lost", "overload_index": 0, "reported_signature": "lost(): void"}]}
                if a["method_name"] == "lost":
                    raise ValueError("no")
                return {"source": {"text": "    void play() {\r\n    }"}}

        @contextlib.asynccontextmanager
        async def session():
            yield Rea()
        with patch.object(rea, "_session", session), patch.object(rea, "installed", lambda: True):
            reply = self.client.post("/api/rea/decompile", json={"path": str(apk), "package": "com.maker.app"})
        return json.loads(reply.text.splitlines()[-1])

    def test_decompiled_code_stays_in_its_folder(self):
        done = self.decompile(["com.maker.a", "com.maker.A", "com.maker.R$id", "com.maker./../../../../evil", "com.maker.GameScreen"])
        self.assertEqual((done["read"], done["total"], done["made_with"]), (4, 4, "Flutter"))
        folder = self.home / "decompiled" / "com.maker.app"
        files = [f for f in self.home.rglob("*") if f.is_file() and f.name != "app.apk"]
        self.assertEqual(len(files), 4, files)
        self.assertTrue(all(f.is_relative_to(folder) for f in files), files)
        self.assertTrue(done["context"].startswith("class com.maker.GameScreen {\n    int score;"), done["context"][:80])
        self.assertIn("    void play() {\n    }", done["context"])
        self.assertIn("// lost(): void: could not be read", done["context"])

    def test_a_damaged_download_is_refused(self):
        async def fetch(sha256):
            transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b"data"))
            async with httpx.AsyncClient(transport=transport) as client:
                return [share async for share in rea._download(client, "http://x/f", sha256, self.home / "f")]
        with self.assertRaisesRegex(RuntimeError, "damaged"):
            asyncio.run(fetch("0" * 64))
        self.assertFalse((self.home / "f").exists())
        self.assertEqual(asyncio.run(fetch("3a6eb0790f39ac87c94f3856b2dd2c5d110e6811602261a9a923d3bb23adc8b7"))[-1], 1)


class CalendarTests(unittest.TestCase):
    def test_all_day_events_end_the_day_after(self):
        start, end = calendars._event_times({"start": "2026-05-01", "end": "2026-05-02", "all_day": True})
        self.assertEqual((str(start), str(end)), ("2026-05-01", "2026-05-03"))

    def test_an_event_never_ends_before_it_starts(self):
        start, end = calendars._event_times({"start": "2026-05-01T10:00", "end": "2026-05-01T09:00"})
        self.assertEqual(start, end)


class SelectedModelTests(TempDbCase):
    """The model picked in the app stays in Ollama's memory until another is picked."""

    def setUp(self):
        super().setUp()
        self.requests = requests = []

        class Ollama(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                requests.append((self.path, body))
                data = json.dumps({"message": {"content": "hi"}, "done": True}).encode() + b"\n"
                self.send_response(200)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Ollama)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        for name, value in (("OLLAMA", f"http://127.0.0.1:{server.server_port}"), ("CONFIG_FILE", self.dir / "config.json"),
                            ("CONFIG_BACKUP_FILE", self.dir / "config.json.bak")):
            patcher = patch.object(core, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def pick(self, model):
        self.requests.clear()
        self.assertEqual(self.client.post("/api/models/select", json={"model": model}).json(), {"ok": True, "error": ""})
        return [(body["model"], body["keep_alive"]) for _, body in self.requests]

    def test_picking_a_model_loads_it_and_frees_the_one_before(self):
        self.assertEqual(self.pick("a:1b"), [("a:1b", -1)])
        self.assertEqual(self.pick("b:1b"), [("a:1b", 0), ("b:1b", -1)])
        self.assertEqual(self.pick("b:1b"), [("b:1b", -1)])
        self.assertEqual(self.pick("openrouter/x"), [("b:1b", 0)])

    def test_picking_keeps_the_other_settings(self):
        core.write_config({"save_dir": "x"})
        self.pick("a:1b")
        self.assertEqual(core.load_config(), {"save_dir": "x", "selected_model": "a:1b"})

    def test_quick_changes_leave_only_the_last_one_loaded(self):
        async def change():
            await asyncio.gather(*(ollama_model.select(m) for m in ("a:1b", "b:1b", "c:1b", "a:1b", "b:1b")))
        asyncio.run(change())
        state = {body["model"]: body["keep_alive"] for _, body in self.requests}
        self.assertEqual([m for m, keep in state.items() if keep == -1], ["b:1b"])

    def test_every_kind_of_request_keeps_it_loaded_with_one_window_size(self):
        async def use(model):
            messages = [{"role": "user", "content": "x"}]
            await cloud._llm_complete(model, messages)
            await collect(cloud._stream_chat_ndjson(model, messages))
            await collect(agent._agent_turns(model, messages, max_turns=1))

        self.pick("a:1b")
        asyncio.run(use("a:1b"))
        chats = [body for path, body in self.requests if path == "/api/chat"]
        self.assertGreaterEqual(len(chats), 3)
        loads = [body for path, body in self.requests if path != "/api/show"]
        self.assertEqual({body["keep_alive"] for body in loads}, {-1})
        self.assertEqual({body["options"]["num_ctx"] for body in loads}, {ollama_model.NUM_CTX})
        self.requests.clear()
        asyncio.run(use("other:1b"))
        self.assertFalse([body for _, body in self.requests if "keep_alive" in body])

    def test_closing_the_app_frees_the_memory_but_remembers_the_choice(self):
        self.pick("a:1b")
        self.requests.clear()
        asyncio.run(ollama_model.release())
        self.assertEqual([(body["model"], body["keep_alive"]) for _, body in self.requests], [("a:1b", 0)])
        self.assertEqual(ollama_model.selected(), "a:1b")


class AgentFileTests(TempDbCase):
    """Undo and redo, plan mode, and a project's own instructions."""

    def setUp(self):
        super().setUp()
        self.home = (self.dir / "home").resolve()
        self.home.mkdir()
        for module, name, value in ((files_api, "BASE_PROJECTS", str(self.home)), (skills, "_humanize_enabled", lambda: False),
                            (files_api, "_wide_scan_roots", lambda: [self.home]), (skills, "_relevant_skills_hint", lambda text: ""),
                            (lsp, "_lsp_feedback_for_path", AsyncMock(return_value="")),
                            (agent, "_auto_distill_skill", AsyncMock())):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def ask(self, *calls, **request):
        """One request to the agent, whose model makes the given tool calls."""
        replies = ["```tool\n" + json.dumps({"name": n, "arguments": a}) + "\n```" for n, a in calls] + ["finished"]
        with patch.object(cloud, "_call_cloud_model", AsyncMock(side_effect=[(r, None) for r in replies])) as model:
            res = self.client.post("/api/agent", json={"model": "openai/x", "message": "go", "session_id": "s", **request})
        self.prompts = [(c.args[2], c.args[1]) for c in model.call_args_list]
        return [json.loads(line) for line in res.text.splitlines()]

    def step(self, direction):
        return self.client.post(f"/api/agent/{direction}", json={"session_id": "s"})

    def text(self, name):
        path = self.home / name
        return path.read_bytes() if path.exists() else None

    def test_undo_and_redo_follow_requests(self):
        (self.home / "a.txt").write_bytes(b"one\r\ntwo\r\n")
        self.ask(("edit_file", {"path": "a.txt", "old_string": "one", "new_string": "1"}),
                 ("edit_file", {"path": "a.txt", "old_string": "two", "new_string": "2"}),
                 ("write_file", {"path": "new/b.txt", "content": "b"}))
        self.ask(("write_file", {"path": "a.txt", "content": "third"}))
        self.assertEqual(self.step("undo").json()["skipped"], [])
        self.assertEqual(self.text("a.txt"), b"1\r\n2\r\n")
        self.assertEqual(len(self.step("undo").json()["changed"]), 2)
        self.assertEqual((self.text("a.txt"), self.text("new/b.txt")), (b"one\r\ntwo\r\n", None))
        self.assertEqual(self.step("undo").status_code, 404)
        self.step("redo")
        self.assertEqual((self.text("a.txt"), self.text("new/b.txt")), (b"1\r\n2\r\n", b"b"))
        self.step("redo")
        self.assertEqual(self.text("a.txt"), b"third")
        self.assertEqual(self.step("redo").status_code, 404)

    def test_undo_leaves_later_work_of_the_user_alone(self):
        self.ask(("write_file", {"path": "a.txt", "content": "agent"}), ("write_file", {"path": "b.txt", "content": "agent"}))
        (self.home / "a.txt").write_text("mine", encoding="utf-8")
        result = self.step("undo").json()
        self.assertEqual([Path(f["path"]).name for f in result["skipped"]], ["a.txt"])
        self.assertEqual((self.text("a.txt"), self.text("b.txt")), (b"mine", None))

    def test_a_new_change_ends_redo_and_other_chats_are_separate(self):
        self.ask(("write_file", {"path": "a.txt", "content": "1"}))
        self.ask(("write_file", {"path": "c.txt", "content": "c"}), session_id="other")
        self.step("undo")
        self.assertEqual((self.text("a.txt"), self.text("c.txt")), (None, b"c"))
        self.ask(("write_file", {"path": "b.txt", "content": "2"}))
        self.assertEqual(self.step("redo").status_code, 404)

    def test_large_files_are_reported_not_damaged(self):
        with patch.object(file_history, "MAX_BYTES", 10):
            self.ask(("write_file", {"path": "a.txt", "content": "x" * 50}))
        self.assertIn("too large", self.step("undo").json()["skipped"][0]["reason"])
        self.assertEqual(self.text("a.txt"), b"x" * 50)

    def test_plan_mode_changes_nothing(self):
        (self.home / "a.txt").write_text("keep", encoding="utf-8")
        events = self.ask(("write_file", {"path": "a.txt", "content": "x"}), ("run_command", {"command": "echo hi > b.txt"}),
                          ("task", {"description": "write it"}), ("execute_code", {"language": "python", "code": "1"}),
                          ("read_file", {"path": "a.txt"}), plan=True)
        results = [e["result"] for e in events if e["type"] == "tool_result"]
        self.assertTrue(all(r.startswith("Refused: plan mode") for r in results[:4]), results)
        self.assertEqual(results[4], "keep")
        self.assertEqual((self.text("a.txt"), self.text("b.txt")), (b"keep", None))
        self.assertIn("PLAN MODE IS ON", self.prompts[0][0])
        self.assertNotIn("- write_file(", self.prompts[0][0])

    def test_project_instructions_are_read_once(self):
        project = self.home / "p" / "src"
        project.mkdir(parents=True)
        (self.home / "AGENTS.md").write_text("not a project", encoding="utf-8")
        (self.home / "p" / "AGENTS.md").write_text("Use tabs. " + "x" * 9000, encoding="utf-8")
        (project / "a.py").write_text("1", encoding="utf-8")
        self.ask(("read_file", {"path": "p/src/a.py"}), ("list_files", {"path": "p"}))
        sent = "\n".join(str(m["content"]) for m in self.prompts[-1][1])
        self.assertEqual(sent.count("Use tabs."), 1)
        self.assertIn("cut off", sent)
        self.assertNotIn("not a project", sent)


if __name__ == "__main__":
    unittest.main()
