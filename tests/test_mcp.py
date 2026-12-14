#!/usr/bin/env python3
"""Offline tests for the stdio MCP server (mcp/server.py).

Spawns the real server and speaks JSON-RPC; the only tool call made is
one that fails argument parsing inside the CLI, so no network is used.
Run:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(ROOT, "mcp", "server.py")


def load_server():
    spec = importlib.util.spec_from_file_location("mcp_server_under_test", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


srv = load_server()


class McpProtocolTests(unittest.TestCase):
    def rpc(self, messages):
        payload = "".join(json.dumps(m) + "\n" for m in messages)
        p = subprocess.run([sys.executable, SERVER], input=payload,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return [json.loads(line) for line in p.stdout.splitlines() if line.strip()]

    def test_initialize_list_ping_unknown(self):
        resps = self.rpc([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            {"jsonrpc": "2.0", "id": 4, "method": "no/such"},
        ])
        self.assertEqual(len(resps), 4)  # notification gets no reply
        self.assertEqual(resps[0]["result"]["serverInfo"]["name"], "muse-xkit")
        tools = resps[1]["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertTrue({"xkit_status", "xkit_read", "xkit_comments",
                         "xkit_scrape", "xkit_search", "xkit_trends",
                         "xkit_hot", "xkit_watch", "xkit_user",
                         "xkit_followers", "xkit_following",
                         "xkit_batch"} <= names)
        for t in tools:
            self.assertEqual(t["inputSchema"]["type"], "object")
        self.assertEqual(resps[2]["result"], {})
        self.assertEqual(resps[3]["error"]["code"], -32601)

    def test_call_bad_url_is_error_not_crash(self):
        resps = self.rpc([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "xkit_read",
                        "arguments": {"url": "not-a-link"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "xkit_nope", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "xkit_search", "arguments": {}}},
        ])
        self.assertTrue(resps[0]["result"]["isError"])
        self.assertIn("could not parse", resps[0]["result"]["content"][0]["text"])
        self.assertTrue(resps[1]["result"]["isError"])
        self.assertTrue(resps[2]["result"]["isError"])  # missing query

    def test_watch_blocks_state_flag_injection(self):
        # Previously, keywords were passed before "--", so a keyword like
        # "--state=/tmp/victim" caused xkit watch to overwrite that file.
        for bad_kws in (["ai", "--state=/tmp/victim.json"],
                        ["--state", "/tmp/victim.json", "ai"]):
            argv, _ = srv.TOOLS["xkit_watch"][3]({"keywords": bad_kws, "count": 5})
            sep = argv.index("--")
            self.assertEqual(argv[:sep], ["watch", "--count", "5"])
            self.assertEqual(argv[sep + 1:], bad_kws)
        # Empty/whitespace-only keywords are rejected instead of invoking CLI.
        text, is_err = srv.call_tool("xkit_watch", {"keywords": ["   "]})
        self.assertTrue(is_err)
        self.assertIn("bad arguments", text)

    def test_leading_dash_arguments_cannot_inject_cli_flags(self):
        # Every tool with positional args places "--" before user input;
        # xkit_trends uses "--region=<val>" so leading dashes cannot start
        # another flag.
        cases = [
            ("xkit_read", {"url": "--help"}),
            ("xkit_comments", {"url": "--pages=999"}),
            ("xkit_scrape", {"handle": "--json"}),
            ("xkit_search", {"query": "-elon"}),
            ("xkit_hot", {"platform": "--count=50"}),
            ("xkit_user", {"handle": "--help"}),
            ("xkit_followers", {"handle": "--count=200"}),
            ("xkit_following", {"handle": "--count=200"}),
            ("xkit_thread", {"url": "--count=200"}),
            ("xkit_media", {"target": "--download=/tmp/evil"}),
            ("xkit_search_users", {"query": "--count=50"}),
        ]
        for tool, arguments in cases:
            argv, _ = srv.TOOLS[tool][3](arguments)
            self.assertIn("--", argv, tool)
            sep = argv.index("--")
            # User-supplied value appears only after "--"
            val = next(iter(arguments.values()))
            self.assertIn(val, argv[sep + 1:], tool)
            self.assertNotIn(val, argv[:sep], tool)
        # End-to-end via real server: hot platform="--count=50" is rejected
        # as an invalid platform, not silently accepted as a --count override.
        resps = self.rpc([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "xkit_hot",
                        "arguments": {"platform": "--count=50"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "xkit_trends",
                        "arguments": {"region": "--state=/tmp/victim"}}},
        ])
        self.assertTrue(resps[0]["result"]["isError"])
        self.assertIn("platform must be one of",
                      resps[0]["result"]["content"][0]["text"])
        self.assertTrue(resps[1]["result"]["isError"])
        self.assertIn("bad region slug",
                      resps[1]["result"]["content"][0]["text"])

    def test_read_message_handles_blank_lines_and_bad_content_length(self):
        # >1000 blank lines must not hit RecursionError
        stream = io.BytesIO(b"\n" * 1500 + b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        self.assertEqual(srv.read_message(stream),
                         b'{"jsonrpc":"2.0","id":1,"method":"ping"}')
        # Non-integer, negative, and oversized Content-Length must not crash/OOM
        for hdr in (b"Content-Length: nope\r\n\r\n",
                    b"Content-Length: -5\r\n\r\n",
                    f"Content-Length: {srv.MAX_MESSAGE + 1}\r\n\r\n".encode()):
            self.assertEqual(srv.read_message(io.BytesIO(hdr)), b"")


if __name__ == "__main__":
    unittest.main()
