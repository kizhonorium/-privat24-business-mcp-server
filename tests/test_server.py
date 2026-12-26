import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from server import Bridge, ROOT, TOKEN_ENV

# Executable fake helper; never sees a real token or accesses the network.
HELPER = """#!/usr/bin/python3
import json, os, sys
assert sys.argv[1:3] == ['run', 'PRIVAT24_BUSINESS_TOKEN']
assert os.path.isabs(sys.argv[3])
assert 'PRIVAT24_BUSINESS_TOKEN' not in os.environ
data = json.load(sys.stdin)
if data['op'] == 'settings':
    result = {'settings': {'phase': 'WRK', 'date_final_statement': '30.09.2026 00:00:00'}}
elif data['op'] == 'balances':
    result = {'balances': [{'acc': 'synthetic', 'currency': 'UAH', 'balanceOut': '10'}],
              'has_more': False, 'next_cursor': None}
else:
    result = {'transactions': [], 'has_more': False, 'next_cursor': None}
print(json.dumps({'ok': True, 'data': result}))
"""


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.helper = Path(self.tmp.name) / "agent-token"
        self.helper.write_text(HELPER)
        self.helper.chmod(0o700)
        self.bridge = Bridge(self.helper)

    def test_isolated_process(self):
        self.assertEqual(self.bridge.call("settings"), {"settings": {"phase": "WRK", "date_final_statement": "30.09.2026 00:00:00"}})

    def test_reject_inherited_token(self):
        with patch.dict(os.environ, {TOKEN_ENV: "test"}), self.assertRaises(RuntimeError):
            self.bridge.call("settings")

    def test_helper_error_redacted(self):
        proc = subprocess.CompletedProcess([], 1, stdout="sensitive synthetic error")
        with patch("server.subprocess.run", return_value=proc), self.assertRaises(RuntimeError) as err:
            self.bridge.call("settings")
        self.assertNotIn("sensitive synthetic error", str(err.exception))

    def test_protocol(self):
        async def run():
            params = StdioServerParameters(command=sys.executable,
                        args=[str(ROOT / "server.py"), "--agent-token", str(self.helper), "--draft-dir", str(Path(self.tmp.name) / "exports")])
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    names = {tool.name for tool in tools}
                    self.assertEqual(names, {"get_statement_settings", "get_accounts",
                        "get_balances", "get_transactions", "get_exchange_rates",
                        "get_exchange_rate_history", "review_fop_transactions",
                        "calculate_fop_taxes_2026", "get_nbu_rate", "estimate_compensation_split", "get_declaration_schema_2026", "prepare_fop_declaration_2026", "save_declaration_draft",
                        "export_fop_declaration_xml", "validate_fop_declaration"})
                    self.assertTrue(all(not t.annotations.destructiveHint for t in tools))
                    self.assertEqual({t.name for t in tools if not t.annotations.readOnlyHint},
                                     {"save_declaration_draft", "export_fop_declaration_xml"})
                    result = await session.call_tool("get_statement_settings", {})
                    self.assertFalse(result.isError)
                    accounts = await session.call_tool("get_accounts", {"as_of_date": "2026-09-30"})
                    self.assertFalse(accounts.isError)
                    self.assertNotIn("balanceOut", str(accounts.structuredContent))
                    review = await session.call_tool("review_fop_transactions", {"effective_date": "2026-08-11", "period_end": "2026-09-30"})
                    self.assertFalse(review.isError)
                    tax = await session.call_tool("calculate_fop_taxes_2026", {"effective_date": "2026-08-11", "period_end": "2026-09-30", "confirmed": []})
                    self.assertFalse(tax.isError)
                    schema = await session.call_tool("get_declaration_schema_2026", {})
                    self.assertFalse(schema.isError)
                    draft = await session.call_tool("prepare_fop_declaration_2026", {"effective_date": "2026-08-11", "period": "nine_months", "confirmed": []})
                    self.assertFalse(draft.isError)
                    bad = await session.call_tool("get_transactions", {
                        "start_date": "invalid", "end_date": "2026-09-30"})
                    self.assertTrue(bad.isError)
        asyncio.run(run())

    def test_opt_in_report_tool_discovery_no_network(self):
        async def run():
            params = StdioServerParameters(command=sys.executable,
                        args=[str(ROOT / "server.py"), "--agent-token", str(self.helper),
                              "--draft-dir", str(Path(self.tmp.name) / "exports"),
                              "--enable-report-upload"])
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = {t.name: t for t in (await session.list_tools()).tools}
                    self.assertEqual(len(tools), 17)
                    self.assertTrue(tools["prepare_declaration_upload"].annotations.readOnlyHint)
                    self.assertFalse(tools["upload_declaration_draft"].annotations.readOnlyHint)
                    self.assertTrue(tools["upload_declaration_draft"].annotations.openWorldHint)
                    result = await session.call_tool("upload_declaration_draft", {"bundle_id": "bad"})
                    self.assertTrue(result.isError)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
