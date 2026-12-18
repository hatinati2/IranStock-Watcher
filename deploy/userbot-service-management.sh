#!/usr/bin/env bash
# Install only the independent user-bot unit and its narrowly scoped controls.
# Call from a root-owned installer/updater after the repository is updated.
install_user_bot_service_support() {
  local app_dir="$1"
  local data_dir="$2"
  local unit_source="$app_dir/deploy/iranstock-userbot.service"
  local unit_target="/etc/systemd/system/iranstock-userbot.service"
  local sudoers_target="/etc/sudoers.d/iranstock-userbot"
  local systemctl_path
  local temporary_sudoers

  [[ -f "$unit_source" ]] || return 0
  systemctl_path="$(command -v systemctl)" || {
    echo "systemctl پیدا نشد؛ نصب سرویس ربات انجام نشد."
    return 1
  }
  command -v visudo >/dev/null 2>&1 || {
    echo "visudo پیدا نشد؛ برای نصب امن مجوزها بسته sudo لازم است."
    return 1
  }

  install -m 0644 "$unit_source" "$unit_target"
  install -d -o root -g root -m 0750 /etc/sudoers.d
  temporary_sudoers="$(mktemp /etc/sudoers.d/.iranstock-userbot.XXXXXX)"
  printf 'iranstock ALL=(root) NOPASSWD: %s restart iranstock-watcher.service, %s start iranstock-userbot.service, %s stop iranstock-userbot.service, %s restart iranstock-userbot.service, %s enable iranstock-userbot.service, %s disable iranstock-userbot.service\n' \
    "$systemctl_path" "$systemctl_path" "$systemctl_path" "$systemctl_path" "$systemctl_path" "$systemctl_path" \
    > "$temporary_sudoers"
  chmod 0440 "$temporary_sudoers"
  if ! visudo -cf "$temporary_sudoers"; then
    rm -f "$temporary_sudoers"
    echo "اعتبارسنجی فایل sudoers ناموفق بود."
    return 1
  fi
  install -o root -g root -m 0440 "$temporary_sudoers" "$sudoers_target"
  rm -f "$temporary_sudoers"

  # Migrate the previous documented env-file location without deleting it.
  # Preserve optional DB path and log-level variables for existing installs.
  if [[ ! -e "$data_dir/user-bot.env" && -f /etc/iranstock-userbot.env ]]; then
    install -o iranstock -g iranstock -m 0600 /etc/iranstock-userbot.env "$data_dir/user-bot.env"
  fi

  if [[ -e "$data_dir/user-bot.env" ]]; then
    if [[ -L "$data_dir/user-bot.env" ]]; then
      echo "فایل تنظیمات ربات نباید پیوند نمادین باشد."
      return 1
    fi
    chown iranstock:iranstock "$data_dir/user-bot.env"
    chmod 0600 "$data_dir/user-bot.env"
  fi
  systemctl daemon-reload
}
