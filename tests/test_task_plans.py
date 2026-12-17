import json
import unittest
from unittest.mock import patch

import agent
from system_settings import system_settings
from task_plans import PlanError, load_direct, model_plan


class PlanTests(unittest.TestCase):
    def test_models_can_return_fenced_wrapped_or_text_block_plans(self):
        expected = {"kind": "workflow", "steps": [{"kind": "desktop"}, {"kind": "metal"}]}
        raw = json.dumps(expected)
        for response in (
            raw,
            "计划如下\n```json\n" + raw + "\n```",
            "<think>{\"kind\":\"metal\"}</think>\n计划如下\n" + raw,
            json.dumps({"plan_json": raw}),
            [{"type": "text", "text": raw}],
        ):
            with self.subTest(response=response):
                self.assertEqual(model_plan(response), expected)

    def test_ambiguous_and_nested_incomplete_models_are_rejected(self):
        for response in (
            '{"kind":"metal"} {"kind":"desktop"}',
            '候选结果\n{"kind":"metal"}\n{"kind":"desktop"}',
            '{"broken":[\n{"kind":"metal"}',
            '{"outer":{"kind":"metal"}}',
            '{"kind":"metal","kind":"desktop"}',
            '<think>\n{"kind":"metal"}',
        ):
            with self.subTest(response=response), self.assertRaises(PlanError):
                model_plan(response)

    def test_direct_plans_validate_every_step_before_acceptance(self):
        valid = {"kind": "write-text", "filename": "验收 文件.txt", "text": "V1.2"}
        self.assertEqual(load_direct(json.dumps(valid)), valid)
        for plan in (
            {"kind": "read-text", "filename": "../private.txt"},
            {"kind": "calculator", "left": True, "right": 2, "operator": "+"},
            {"kind": "calculator", "left": 2, "right": 0, "operator": "/"},
            {"kind": "local-exec", "argv": ["/usr/bin/true"]},
            {"kind": "workflow", "steps": [valid, {"kind": "shell", "command": "id"}]},
            {"kind": "desktop-flow", "flow": {"application": "com.apple.finder",
                                            "steps": [{"action": "press", "identifier": "AllClear"}]}},
        ):
            with self.subTest(plan=plan), self.assertRaises(PlanError):
                load_direct(json.dumps(plan))

    def test_calculator_checks_zero_before_retrying_missing_clear_button(self):
        plan = {"kind": "calculator", "left": 73, "right": 19, "operator": "*"}
        simulated = [RuntimeError("第 1 步未找到唯一的计算器控件 AllClear"), {"result": "1,387"}]
        with patch.object(agent, "run_desktop_flow", side_effect=simulated) as desktop:
            self.assertEqual(agent.calculate(plan, {})["result"], "1,387")
        initial, fallback = [call.args[0]["steps"] for call in desktop.call_args_list]
        self.assertEqual(initial[0], {"action": "press", "identifier": "AllClear"})
        self.assertEqual(fallback[0], {"action": "verify", "expected": "0"})
        self.assertEqual(initial[1:], fallback[1:])

    def test_software_install_sources_validate_before_queueing(self):
        valid = {"kind": "install-software", "filename": "App.zip", "url": "https://example.com/App.zip",
                 "item": "App.app", "sha256": "a" * 64}
        self.assertEqual(load_direct(json.dumps(valid)), valid)
        for changes in (
            {"filename": "../App.zip"}, {"filename": "App.app"}, {"url": "file:///tmp/App.zip"},
            {"url": "https://username@example.com/App.zip"}, {"sha256": "a"}, {"item": "../App.app"},
            {"scope": "root"}, {"package": "jq"},
        ):
            with self.subTest(changes=changes), self.assertRaises(PlanError):
                load_direct(json.dumps({**valid, **changes}))

    def test_cleanup_requires_exact_candidate_or_restore_receipt(self):
        quarantine = {
            "kind": "cleanup-quarantine", "candidate": "googlechrome (2).dmg", "sha256": "a" * 64,
        }
        restore = {"kind": "cleanup-restore", "quarantine_id": "44f08117-c6da-48cf-a2e7-0213ba67c605"}
        for plan in ({"kind": "cleanup-scan"}, quarantine, restore):
            self.assertEqual(load_direct(json.dumps(plan)), plan)
        for plan in (
            {"kind": "cleanup-scan", "path": "/"},
            {"kind": "cleanup-purge"},
            {**quarantine, "candidate": "../googlechrome.dmg"},
            {**quarantine, "sha256": "a"},
            {**restore, "quarantine_id": "-a" * 18},
        ):
            with self.subTest(plan=plan), self.assertRaises(PlanError):
                load_direct(json.dumps(plan))
        for package in ("--cask", "https://example.com/unsafe.rb", "../../example"):
            with self.subTest(package=package), self.assertRaises(PlanError):
                load_direct(json.dumps({"kind": "install-software", "package": package}))

    def test_desktop_checkpoint_cannot_pass_without_actual_readback(self):
        flow = {"application": "com.apple.calculator",
                "steps": [{"action": "verify", "expected": "0"}, {"action": "press", "identifier": "One"}]}
        unverified = {"application": flow["application"], "window": "计算器", "completed": ["校验计算器结果"]}
        with patch.object(agent.time, "sleep"), patch.object(agent, "native_desktop_flow", return_value=unverified) as native:
            with self.assertRaisesRegex(RuntimeError, "读回"):
                agent.run_desktop_flow(flow)
        self.assertTrue(all(call.args[0]["steps"] == flow["steps"][:1] for call in native.call_args_list))

    def test_system_settings_reject_invalid_privileged_actions_before_queueing(self):
        valid = {"kind": "system-settings", "action": "dns-set", "service": "Wi-Fi",
                 "servers": ["192.0.2.53", "2001:db8::53"]}
        self.assertEqual(load_direct(json.dumps(valid)), valid)
        for changes in (
            {"action": "identity"}, {"service": "-help"}, {"service": "Wi-Fi\n"},
            {"servers": ["--help"]}, {"servers": ["fe80::1%en0"]},
            {"servers": ["2001:db8::53", "2001:0db8:0:0::53"]}, {"argv": ["/usr/bin/id"]},
        ):
            with self.subTest(changes=changes), self.assertRaises(PlanError):
                load_direct(json.dumps({**valid, **changes}))

    def test_system_setting_writes_require_readback_and_skip_matching_values(self):
        plan = {"kind": "system-settings", "action": "power-set", "timer": "disksleep", "minutes": 11}
        before = "AC Power:\n disksleep 10"
        after = "AC Power:\n disksleep 11"
        with patch("system_settings.helper_installed", return_value=True):
            with patch.object(agent, "run", side_effect=[before, "", after]) as run:
                result = system_settings(plan, "/tmp", run)
                self.assertEqual(result["settings"], {"profiles": {"AC Power": {"disksleep": 11}}})
                self.assertEqual(run.call_args_list[1].args[0][-3:], ["power-set", "disksleep", "11"])
            with patch.object(agent, "run", return_value=after) as run:
                self.assertFalse(system_settings(plan, "/tmp", run)["changed"])
                run.assert_called_once()
            with patch.object(agent, "run", side_effect=[before, "", before]) as run:
                with self.assertRaisesRegex(RuntimeError, "读回值"):
                    system_settings(plan, "/tmp", run)

    def test_proxy_address_changes_preserve_the_previous_enable_state(self):
        plan = {"kind": "system-settings", "action": "proxy-set", "service": "Wi-Fi", "protocol": "https",
                "host": "127.0.0.1", "port": 8081}
        before = "Enabled: No\nServer: 127.0.0.1\nPort: 8080\nAuthenticated Proxy Enabled: 0"
        after = before.replace("8080", "8081")
        with patch("system_settings.helper_installed", return_value=True):
            with patch.object(agent, "run", side_effect=[before, "", "", after]) as run:
                result = system_settings(plan, "/tmp", run)
        self.assertFalse(result["settings"]["enabled"])
        self.assertEqual(run.call_args_list[2].args[0][-4:], ["proxy-state", "Wi-Fi", "https", "off"])


if __name__ == "__main__":
    unittest.main()
