#!/usr/bin/env bash
# Start the recording core and the web page whenever the Raspberry Pi boots, even before anyone logs in.
set -euo pipefail
cd -- "$(dirname -- "$0")"
here=$(pwd)
mkdir -p ~/.config/systemd/user lectures
for unit in lecture-capture.service lecture-notes.service; do
  sed "s|%h/Desktop/raspi|$here|g" "$unit" > ~/.config/systemd/user/"$unit"
done
systemctl --user daemon-reload
systemctl --user enable lecture-capture.service lecture-notes.service
# user services run at boot only with lingering on
if [[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != yes ]]; then
  loginctl enable-linger "$USER" 2>/dev/null || sudo loginctl enable-linger "$USER"
fi
systemctl --user restart lecture-capture.service lecture-notes.service
echo '자동 실행을 켰습니다. 상태: systemctl --user status lecture-capture lecture-notes'
echo '끄려면: systemctl --user disable --now lecture-notes lecture-capture'
