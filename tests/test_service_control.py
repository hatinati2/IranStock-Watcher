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
        self.assertIn("org.freedesktop.systemd1.manage-unit-files", rule)
        self.assertIn("org.freedesktop.systemd1.reload-daemon", rule)
        self.assertIn("return polkit.Result.NO;", rule)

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

    def test_installer_uses_polkit_and_keeps_sudoers_for_panel_restart_only(self):
        installer = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("polkitd", installer)
        self.assertIn("50-iranstock-userbot.rules", installer)
        self.assertIn("iranstock-userbot-enable.service", installer)
        self.assertIn("iranstock-userbot-disable.service", installer)
        self.assertIn("restart iranstock-watcher.service", installer)
        self.assertNotIn("start iranstock-userbot.service", installer)
        self.assertNotIn("enable iranstock-userbot.service", installer)

    def test_installer_keeps_plain_http_and_does_not_add_proxy_tls_or_firewall(self):
        import re

        installer = (ROOT / "install.sh").read_text(encoding="utf-8").lower()
        panel_unit = (DEPLOY / "iranstock-watcher.service").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")

        # Ignore comments and explanatory echo/printf output. Only executable
        # command lines are relevant; the installer may document that no
        # firewall rules are changed.
        executable_lines = []
        for line in installer.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if re.match(r"^(echo|printf)\s", stripped):
                continue
            executable_lines.append(stripped)
        commands = "\n".join(executable_lines)

        for forbidden in ("nginx", "certbot", "caddy", "apache2"):
            self.assertIsNone(
                re.search(rf"(^|[\s/]){forbidden}([\s]|$)", commands),
                msg=f"Unexpected web proxy/TLS command: {forbidden}",
            )
        for forbidden in ("ufw", "iptables", "nftables", "firewalld"):
            self.assertIsNone(
                re.search(rf"(^|[\s/]){forbidden}([\s]|$)", commands),
                msg=f"Unexpected firewall command: {forbidden}",
            )

        self.assertIn("--bind 0.0.0.0:${APP_PORT}", panel_unit)
        self.assertIn("پنل فقط با HTTP اجرا می‌شود", readme)
        self.assertIn("HTTP رمزنگاری ندارد", readme)

    def test_full_backup_key_is_external_restricted_and_never_overwritten(self):
        script = (DEPLOY / "setup-full-backup-key.sh").read_text(encoding="utf-8")
        self.assertIn('KEY_PATH="/etc/iranstock-watcher-backup.key"', script)
        self.assertIn('if [[ -e "$KEY_PATH" || -L "$KEY_PATH" ]]; then', script)
        self.assertIn('openssl rand -hex 32', script)
        self.assertIn('install -o root -g iranstock -m 0640', script)
        self.assertNotIn("DATA_DIR", script)
        self.assertNotIn("systemctl", script.lower())
        self.assertNotIn("ufw", script.lower())
        self.assertNotIn("iptables", script.lower())

    def test_updater_has_safe_legacy_migration_fallback(self):
        updater = (ROOT / "update.sh").read_text(encoding="utf-8")
        self.assertIn('USER_BOT_RESTART_MODE="polkit"', updater)
        self.assertIn('USER_BOT_RESTART_MODE="legacy-sudo"', updater)
        self.assertIn('--no-ask-password restart "$USER_BOT_SERVICE"', updater)

    def test_fresh_installer_supports_feature_branch_and_refuses_existing_installations(self):
        installer = (ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn('INSTALL_BRANCH="${INSTALL_BRANCH:-main}"', installer)
        self.assertIn('--branch "$INSTALL_BRANCH" --single-branch', installer)
        self.assertIn('if [[ -e "$APP_DIR/.git" || -e "$ENV_FILE" || -e "$DATA_DIR/iranstock.db" ]]; then', installer)
        self.assertIn('install.sh فقط برای نصب تازه است', installer)
        self.assertNotIn('git -C "$APP_DIR" pull', installer)

    def test_readme_documents_safe_feature_branch_install_command(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("INSTALL_BRANCH=feature/user-telegram-bot", readme)
        self.assertIn("/feature/user-telegram-bot/install.sh", readme)

    def test_existing_install_migration_docs_back_up_service_policy_and_keep_install_separate(self):
        docs = (ROOT / "docs/fa/USER-BOT-ADMIN.md").read_text(encoding="utf-8")
        self.assertIn("/etc/sudoers.d/iranstock-userbot", docs)
        self.assertIn("/etc/systemd/system/iranstock-userbot.service", docs)
        self.assertIn("50-iranstock-userbot.rules", docs)
        self.assertIn("نصب‌کننده وجود مخزن", docs)
        self.assertIn("از روند مهاجرت و `update.sh`", docs)


if __name__ == "__main__":
    unittest.main()
