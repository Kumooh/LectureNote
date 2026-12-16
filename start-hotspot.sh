#!/usr/bin/env bash
# Share one Wi-Fi radio between the existing station and a temporary AP interface.
set -euo pipefail
cd -- "$(dirname -- "$0")"
profile="${HOTSPOT_PROFILE:-LectureNotes-AP}"
station="${HOTSPOT_INTERFACE:-}"
ap="${HOTSPOT_AP_INTERFACE:-ap0}"
for command in nmcli iw python3 sudo; do
  if ! command -v "$command" >/dev/null; then
    echo "$command 명령이 필요합니다. NetworkManager, iw, Python 3 및 sudo를 설치하세요." >&2
    exit 1
  fi
done
if [[ -z "$station" ]]; then
  # the Wi-Fi device NetworkManager has connected; wlan0 when none is (the check below then explains)
  station=$(nmcli -t -f DEVICE,TYPE,STATE device 2>/dev/null | awk -F: -v ap="$ap" '$2 == "wifi" && $3 == "connected" && $1 != ap {print $1; exit}')
  station=${station:-wlan0}
fi
if [[ "$station" == "$ap" || ! "$station" =~ ^[a-zA-Z0-9_.-]{1,15}$ || ! "$ap" =~ ^[a-zA-Z0-9_.-]{1,15}$ ]]; then
  echo '서로 다른 올바른 Wi-Fi 장치 이름을 지정하세요.' >&2; exit 1
fi
if ! nmcli -g connection.uuid connection show id "$profile" >/dev/null 2>&1; then
  echo '핫스팟 프로필이 없습니다. sudo python3 hotspot_setup.py 를 먼저 실행하세요.' >&2; exit 1
fi
if nmcli -g NAME connection show --active | grep -Fxq "$profile"; then
  echo '핫스팟 프로필이 이미 사용 중입니다. 기존 연결을 변경하지 않습니다.' >&2; exit 1
fi
if iw dev "$ap" info >/dev/null 2>&1; then
  echo "$ap 장치가 이미 있습니다. 기존 장치를 변경하지 않습니다." >&2; exit 1
fi
if ! iw dev "$station" info >/dev/null 2>&1; then
  echo "$station Wi-Fi 장치를 찾을 수 없습니다." >&2; exit 1
fi
# A shared radio must use the connected station's channel. Refuse unsupported
# bands rather than disconnecting the user's Wi-Fi or silently choosing one.
link=$(iw dev "$station" link 2>&1 || true)
# newer iw prints 'freq: 5180.0'; keep the whole MHz
freq=$(printf '%s\n' "$link" | awk '/^[[:space:]]*freq:/ {split($2, f, "."); print f[1]; exit}')
if [[ ! "$freq" =~ ^[0-9]+$ ]]; then
  # NetworkManager knows the channel of the network it joined, as '*:5180 MHz'
  freq=$(nmcli -t -f IN-USE,FREQ device wifi list ifname "$station" --rescan no 2>/dev/null | awk -F: '$1 == "*" {split($2, f, " "); print f[1]; exit}')
fi
if [[ ! "$freq" =~ ^[0-9]+$ ]]; then
  echo "$station 장치가 Wi-Fi에 연결된 채널을 확인할 수 없습니다. 핫스팟은 Wi-Fi 연결과 같은 채널을 써야 해서, 유선(LAN) 연결만으로는 켤 수 없습니다." >&2
  echo "확인: nmcli device status 에서 wifi 장치가 connected 인지 보세요. 다른 장치라면 HOTSPOT_INTERFACE=장치이름 bash start-hotspot.sh 로 실행하세요." >&2
  echo "iw dev $station link 결과: ${link:-(없음)}" >&2
  exit 1
fi
if (( freq == 2484 )); then channel=14; band=bg
elif (( freq >= 2412 && freq <= 2472 )); then channel=$(( (freq-2407)/5 )); band=bg
elif (( freq >= 5000 && freq < 5925 )); then channel=$(( (freq-5000)/5 )); band=a
else echo "지원하지 않는 Wi-Fi 주파수입니다: $freq MHz" >&2; exit 1
fi
# DFS channels need radar detection before an access point may transmit; the Pi cannot do that
if [[ $band == a ]] && (( channel >= 52 && channel <= 144 )); then
  echo "기존 Wi-Fi가 5GHz DFS 채널 $channel 을 쓰고 있어 같은 채널로 핫스팟을 열 수 없습니다." >&2
  echo '라즈베리파이를 2.4GHz Wi-Fi나 5GHz 36~48, 149~165 채널의 Wi-Fi에 연결한 뒤 다시 실행하세요.' >&2
  exit 1
fi
country=$(iw reg get 2>/dev/null | awk '/^country/ {sub(":", "", $2); print $2; exit}')
if [[ -z "$country" || "$country" == 00 ]]; then
  echo '경고: Wi-Fi 국가가 정해지지 않아 핫스팟이 막힐 수 있습니다. sudo raspi-config 에서 WLAN Country를 KR로 지정하세요.' >&2
fi
mac=$(python3 -c 'import pathlib,sys; b=bytearray.fromhex(pathlib.Path("/sys/class/net",sys.argv[1],"address").read_text().strip().replace(":","")); b[0]=(b[0]|2)&254; b[5]^=128; print(":".join(f"{v:02x}" for v in b))' "$station")
created=0
started=0
service=0
cleanup() {
  if [[ $started == 1 ]]; then
    sudo -n nmcli connection down id "$profile" || echo "핫스팟을 수동 종료하세요: sudo nmcli connection down id $profile" >&2
  fi
  if [[ $created == 1 ]]; then
    sudo -n iw dev "$ap" del || echo "가상 장치를 수동 삭제하세요: sudo iw dev $ap del" >&2
  fi
  if [[ $service == 1 ]]; then
    systemctl --user start lecture-notes || echo '자동 실행 서비스를 다시 켜세요: systemctl --user start lecture-notes' >&2
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# The boot service (install-autostart.sh) already holds port 8080: pause it while this script runs its own.
if systemctl --user is-active --quiet lecture-notes 2>/dev/null; then
  job=$(curl -s -m 5 http://127.0.0.1:8080/api/job || true)
  if [[ "$job" != *'"active": null'* || "$job" != *'"summary_running": null'* ]]; then
    echo '녹화나 강의 노트 작성이 끝난 뒤 다시 실행하세요.' >&2
    exit 1
  fi
  systemctl --user stop lecture-notes
  service=1
fi
sudo -v
echo "기존 $station 연결의 채널 $channel (${freq} MHz)을 핫스팟과 공유합니다."
sudo iw dev "$station" interface add "$ap" type managed addr "$mac"
created=1
sudo nmcli device set "$ap" managed yes
# Also migrates an older single-interface profile without changing its password.
# WPA2-CCMP with PMF off: the Pi's Wi-Fi chip fails to start the hotspot otherwise (supplicant-timeout)
sudo nmcli connection modify id "$profile" connection.interface-name "$ap" 802-11-wireless.band "$band" 802-11-wireless.channel "$channel" \
  802-11-wireless-security.proto rsn 802-11-wireless-security.pairwise ccmp 802-11-wireless-security.group ccmp 802-11-wireless-security.pmf disable
started=1
if ! sudo nmcli connection up id "$profile" ifname "$ap"; then
  echo "핫스팟을 켜지 못했습니다 (채널 $channel, ${freq} MHz). 자세한 원인: journalctl -u NetworkManager -n 40" >&2
  echo '2.4GHz Wi-Fi에 연결한 상태로 다시 해 보면 대부분 해결됩니다.' >&2
  exit 1
fi
ssid=$(nmcli -g 802-11-wireless.ssid connection show id "$profile" 2>/dev/null || true)
if [[ $band == a ]]; then radio='5GHz, 5GHz를 못 보는 기기에서는 목록에 안 뜹니다'; else radio='2.4GHz'; fi
echo "핫스팟 Wi-Fi 이름: ${ssid:-확인 불가} (채널 $channel, $radio)"
echo '휴대폰을 핫스팟에 연결한 뒤 http://10.42.0.1:8080 을 여세요.'
python3 lecture.py --host 0.0.0.0 --port 8080
