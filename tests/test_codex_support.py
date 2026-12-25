import json
import io
import os
import unittest
from unittest import mock

from scripts import codex_support as c


class CodexSupportTests(unittest.TestCase):
    def fixture(self):
        return {"sections":{"income":{"status":"available","period_end":"2026-06-30","values":{"eps":0,"cost":"PRIVATE_COST"},"source":{"source_url":"https://openapi.twse.com.tw/v1/opendata/example","fetched_at":"2026-10-23T01:00:00Z","secret":"PRIVATE_SECRET"}}},"holdings":[{"cost":"PRIVATE_COST"}]}

    def preview(self):
        with mock.patch.object(c.fundamentals_store,"profile",return_value=self.fixture()), mock.patch.object(c.war_room,"profile",return_value={"items":[{"title":"公開標題","related_symbols":["2330.TW"],"cost":"PRIVATE_COST"},{"title":"OTHER","related_symbols":["2317.TW"]}]}):
            return c.preview("2330.TW","overview")

    def test_public_allowlist_preserves_zero_and_never_includes_private_fields(self):
        result=self.preview(); encoded=json.dumps(result)
        self.assertTrue(result["ready"])
        self.assertEqual(result["packet"]["financials"]["income"]["values"]["eps"],0)
        for secret in ["PRIVATE_COST","PRIVATE_SECRET","holdings","OTHER"]:
            self.assertNotIn(secret,encoded)
        self.assertEqual(result["packet_id"],self.preview()["packet_id"])
        with mock.patch.object(c.fundamentals_store,"profile",return_value={"sections":{"valuation":{"status":"available","values":{"dividend_yield_pct":0}}}}),mock.patch.object(c.war_room,"profile",return_value={"items":[]}):
            self.assertEqual(c.preview("2330.TW","news")["packet"]["financials"]["valuation"]["values"]["dividend_yield_pct"],0)

    def test_invalid_symbol_task_and_consent_do_not_start_a_process(self):
        for symbol,task in [("AAPL","overview"),("../private","news"),("2330.TW",[]),("2330.TW","custom prompt")]:
            with self.assertRaises(ValueError):c.preview(symbol,task)
        with mock.patch.object(c,"_execute") as execute:
            for consent in [False,"true",1,None]:
                with self.assertRaises(ValueError):c.run("2330.TW","overview","a"*64,consent)
            execute.assert_not_called()

    def test_changed_manifest_and_no_data_never_run_cloud(self):
        view=self.preview()
        with mock.patch.object(c,"preview",return_value=view),mock.patch.object(c,"_execute") as execute:
            with self.assertRaises(ValueError):c.run("2330.TW","overview","f"*64,True)
            view["ready"]=False
            with self.assertRaises(ValueError):c.run("2330.TW","overview",view["packet_id"],True)
            execute.assert_not_called()

    def test_run_uses_neutral_directory_and_only_public_packet(self):
        view=self.preview()
        def execute(executable,prompt,directory):
            self.assertTrue(os.path.isdir(directory));self.assertEqual(os.listdir(directory),[])
            self.assertNotIn("PRIVATE_COST",prompt);self.assertNotIn("portfolio",prompt)
            return "公開資料不足，請核對來源。"
        with mock.patch.object(c,"preview",return_value=view),mock.patch.object(c,"status",return_value={"available":True}),mock.patch.object(c,"cli_path",return_value="native.exe"),mock.patch.object(c,"_last_started",0),mock.patch.object(c,"_execute",side_effect=execute):
            result=c.run("2330.TW","overview",view["packet_id"],True)
            self.assertEqual(result["evidence"],view["packet"])
            self.assertIn("Codex",result["provider"])

    def test_inherited_tools_keys_and_threads_are_removed(self):
        with mock.patch.dict(os.environ,{"CODEX_APP_TOOLS_PIPE_PATH":"SECRET_PIPE","CODEX_THREAD_ID":"SECRET_THREAD","OPENAI_API_KEY":"SECRET_KEY","CUSTOM_PRIVATE":"SECRET"}):
            env=c.clean_env()
        for key in ["CODEX_APP_TOOLS_PIPE_PATH","CODEX_THREAD_ID","OPENAI_API_KEY","CUSTOM_PRIVATE"]:self.assertNotIn(key,env)
        args=c.command("native.exe")
        self.assertIn("read-only",args);self.assertIn("--ignore-user-config",args);self.assertIn("--ephemeral",args)
        self.assertIn("project_doc_max_bytes=0",args)
        for capability in ["shell_tool","hooks","apps","plugins","multi_agent","code_mode_host","browser_use"]:self.assertIn(capability,args)
        self.assertNotIn("danger-full-access",args)

    def test_only_completed_text_with_startup_guard_is_accepted(self):
        events=[{"type":"item.completed","item":{"type":"error","message":c.HOST_DISABLED}}, {"type":"item.completed","item":{"type":"agent_message","text":"公開摘要"}},{"type":"turn.completed"}]
        self.assertEqual(c.parse_answer("\n".join(map(json.dumps,events))),"公開摘要")
        with self.assertRaises(c.BridgeError):c.parse_answer(json.dumps(events[1]))
        for kind in ["command_execution","mcp_tool_call","file_change","web_search","unknown"]:
            with self.assertRaises(c.BridgeError):c.parse_answer(json.dumps({"type":"item.started","item":{"type":kind}}))
        with self.assertRaises(c.BridgeError):c.parse_answer(json.dumps({"type":"turn.failed"}))
        with self.assertRaises(c.BridgeError):c.parse_answer("not json")

    def test_new_binary_fails_closed_before_version_or_model(self):
        with mock.patch.object(c,"cli_path",return_value="missing-new-binary.exe"),mock.patch.object(c,"_process") as process:
            self.assertFalse(c.status()["available"])
            process.assert_not_called()

    def test_stream_stops_missing_guard_and_observable_tool_calls(self):
        class FakeProcess:
            def __init__(self,events):
                self.stdin=io.StringIO();self.stdout=io.StringIO("\n".join(map(json.dumps,events)));self.code=None;self.killed=False
            def kill(self):self.killed=True;self.code=-9
            def poll(self):return self.code
            def wait(self):
                if self.code is None:self.code=0
                return self.code
        guard={"type":"item.completed","item":{"type":"error","message":c.HOST_DISABLED}}
        started={"type":"turn.started"}
        for events in [[started],[guard,started,{"type":"item.started","item":{"type":"command_execution"}}]]:
            process=FakeProcess(events)
            with mock.patch.object(c.subprocess,"Popen",return_value=process),self.assertRaises(c.BridgeError):
                c._execute("native.exe","public only","neutral-directory")
            self.assertTrue(process.killed)
