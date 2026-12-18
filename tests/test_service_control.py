import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"


class UserBotSystemdPolicyTests(unittest.TestCase):
    def test_polkit_rule_is_scoped_to_user_and_fixed_units(self):
        rule = (DEPLOY / "50-iranstock-userbot.rules").read_text(encoding="utf-8")
        self.assertIn('subject.user !== "iranstock"', rule)
        self.assertIn('action.id !== "org.freedesktop.systemd1.manage-units"', rule)
        self.assertIn('unit === "iranstock-userbot.service"', rule)
        self.assertIn('unit === "iranstock-userbot-enable.service"', rule)
        self.assertIn('unit === "iranstock-userbot-disable.service"', rule)
        self.assertIn('["start", "stop", "restart"]', rule)
        self.assertNotIn("manage-unit-files", rule)
        self.assertNotIn("reload-daemon", rule)

    def test_auto_start_helpers_execute_only_fixed_commands(self):
        enable = (DEPLOY / "iranstock-userbot-enable.service").read_text(encoding="utf-8")
        disable = (DEPLOY / "iranstock-userbot-disable.service").read_text(encoding="utf-8")
        self.assertIn("ExecStart=/usr/bin/systemctl enable iranstock-userbot.service", enable)
        self.assertIn("ExecStart=/usr/bin/systemctl disable iranstock-userbot.service", disable)
        self.assertIn("NoNewPrivileges=true", enable)
        self.assertIn("NoNewPrivileges=true", disable)
        self.assertIn("ReadWritePaths=/etc/systemd/system", enable)
        self.assertIn("ReadWritePaths=/etc/systemd/system", disable)
        self.assertNotIn("%i", enable + disable)
        self.assertNotIn("$", enable + disable)

    def test_bot_unit_keeps_no_new_privileges_and_data_only_write_access(self):
        unit = (DEPLOY / "iranstock-userbot.service").read_text(encoding="utf-8")
        self.assertIn("NoNewPrivileges=true", unit)
        self.assertIn("ReadWritePaths=/opt/iranstock-watcher/data", unit)


if __name__ == "__main__":
    unittest.main()
