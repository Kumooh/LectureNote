#!/usr/bin/env python3
"""Create one NetworkManager hotspot profile without activating it."""
import argparse
import configparser
import io
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import uuid

PROFILE_NAME = 'LectureNotes-AP'
PROFILE_PATH = Path('/etc/NetworkManager/system-connections/lecture-notes-ap.nmconnection')


def render_profile(ssid, interface, password, profile_id):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', ssid):
        raise ValueError('SSID는 영문, 숫자, - 또는 _로 1~32자여야 합니다.')
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', interface):
        raise ValueError('Wi-Fi 장치 이름이 올바르지 않습니다.')
    if not re.fullmatch(r'[A-Za-z0-9_-]{8,63}', password):
        raise ValueError('핫스팟 비밀번호가 올바르지 않습니다.')
    parser = configparser.ConfigParser(interpolation=None)
    parser['connection'] = {'id': PROFILE_NAME, 'uuid': str(uuid.UUID(profile_id)), 'type': 'wifi',
                            'interface-name': interface, 'autoconnect': 'false'}
    parser['wifi'] = {'mode': 'ap', 'ssid': ssid, 'security': '802-11-wireless-security'}
    # WPA2 with CCMP only and PMF off (pmf=1 is "disable"): the Pi's brcmfmac chip times out
    # ("Hotspot network creation took too long") when NetworkManager offers PMF or WPA1/TKIP
    parser['wifi-security'] = {'key-mgmt': 'wpa-psk', 'psk': password, 'proto': 'rsn',
                               'pairwise': 'ccmp', 'group': 'ccmp', 'pmf': '1'}
    parser['ipv4'] = {'method': 'shared', 'address1': '10.42.0.1/24'}
    parser['ipv6'] = {'method': 'disabled'}
    output = io.StringIO()
    parser.write(output, space_around_delimiters=False)
    return output.getvalue()


def main():
    parser = argparse.ArgumentParser(description='라즈베리 파이 강의 기록 핫스팟 프로필을 만듭니다.')
    parser.add_argument('--ssid', default='LectureNotes')
    parser.add_argument('--interface', default='wlan0')
    parser.add_argument('--ap-interface', default='ap0')
    args = parser.parse_args()
    if os.name != 'posix' or os.geteuid() != 0:
        parser.error('Raspberry Pi에서 sudo python3 hotspot_setup.py 로 실행하세요.')
    password = secrets.token_urlsafe(18)
    content = render_profile(args.ssid, args.ap_interface, password, str(uuid.uuid4()))
    try:
        result = subprocess.run(['nmcli', '-g', 'GENERAL.TYPE', 'device', 'show', args.interface],
                                check=True, text=True, capture_output=True)
        if result.stdout.strip() != 'wifi':
            raise ValueError('지정한 장치가 NetworkManager Wi-Fi 장치가 아닙니다.')
        existing = subprocess.run(['nmcli', '-g', 'NAME', 'connection', 'show'], check=True, text=True, capture_output=True)
        if PROFILE_NAME in existing.stdout.splitlines() or PROFILE_PATH.exists():
            raise FileExistsError('LectureNotes-AP 프로필이 이미 있습니다. 기존 설정을 덮어쓰지 않습니다.')
        fd = os.open(PROFILE_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as file:
            file.write(content)
        subprocess.run(['nmcli', 'connection', 'load', str(PROFILE_PATH)], check=True)
        print('핫스팟 프로필을 만들었습니다. 아직 핫스팟을 켜지는 않았습니다.')
        print('Wi-Fi 이름:', args.ssid)
        print('Wi-Fi 비밀번호:', password)
        print('비밀번호를 기록해 두세요. 실행: ./start-hotspot.sh')
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f'설정 실패: {exc}', file=sys.stderr)
        if PROFILE_PATH.exists():
            print(f'프로필 상태를 확인하세요: {PROFILE_PATH}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
