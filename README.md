# 강의 노트 기록기 (Raspberry Pi 5)

수업 시간에 칠판을 찍고 말을 녹음해 두었다가, 끝나면 강의 노트로 정리해 주는 장치입니다.

버튼을 누르면 녹화가 시작됩니다. 카메라는 10초마다(5~300초로 바꿀 수 있음) 칠판을 찍고, USB 마이크는 계속 녹음합니다. 녹화하는 동안에도 받아 적기와 중간 요약이 진행되고, 수업이 끝나면 **강의 노트 만들기** 한 번으로 사진과 녹음을 합쳐 노트가 나옵니다.

- 받아 적기: Whisper (파이에서 직접)
- 판서 읽기: 작은 비전 모델(VLM), Tesseract OCR, 또는 API 중 선택
- 노트 작성: 작은 언어 모델(LLM)을 파이에서 직접 돌리거나, 같은 네트워크의 더 큰 서버나 API에 맡김

웹 화면은 같은 네트워크의 휴대폰이나 노트북에서 열면 됩니다.

## 준비물

- Raspberry Pi 5 (4GB 이상), Raspberry Pi OS 64비트
- 카메라 모듈, USB 마이크
- 푸시 버튼 1개, LED 1개, 330Ω 저항

### 배선

| 부품 | 연결 |
|---|---|
| 버튼 | GPIO 27(13번 핀) ↔ GND(14번 핀). 내부 풀업을 쓰므로 저항은 필요 없습니다. |
| LED | GPIO 17(11번 핀) → 330Ω → LED 긴 다리, 짧은 다리 → GND(9번 핀) |

배선은 전원을 끄고 하세요. 핀 번호는 BCM 기준이고, `BUTTON_PIN`, `LED_PIN` 환경 변수로 바꿀 수 있습니다.

## 설치

파이에서 프로젝트 폴더로 들어가 아래를 차례로 실행합니다.

```bash
sudo apt update
sudo apt install -y python3 build-essential git cmake curl python3-opencv ffmpeg \
                    rpicam-apps alsa-utils libasound2-dev
sh setup-ai.sh
```

`setup-ai.sh`는 whisper.cpp와 llama.cpp를 `tools/`에 빌드하고 Whisper 모델을 받습니다. 나머지 모델은 프로그램을 처음 켤 때 알아서 받습니다(`lectures/models/`, 합쳐서 2GB 안팎).

버튼과 LED에는 **WiringPi**가 필요합니다. [WiringPi 릴리스 페이지](https://github.com/WiringPi/WiringPi/releases)에서 arm64용 `.deb`을 받아 설치하세요.

```bash
sudo apt install ./wiringpi_*_arm64.deb
```

장치가 잡혔는지 확인합니다.

```bash
rpicam-hello --list-cameras
arecord -l
```

## 실행

### 부팅하면 자동으로 켜지게 (권장)

```bash
bash install-autostart.sh
```

로그인하지 않아도 서비스 두 개가 켜집니다.

- **lecture-capture**: 녹화 담당 C 프로그램. 네트워크를 기다리지 않고 바로 켜지므로, 와이파이가 없어도 버튼만으로 녹화할 수 있습니다.
- **lecture-notes**: 웹 화면과 노트 작성. 네트워크가 잡히면 `http://<파이 IP>:8080`으로 열립니다.

두 프로그램이 분리돼 있어서, 웹 서버가 죽거나 재시작해도 녹화는 끊기지 않습니다. 웹 서버가 다시 켜지면 진행 중인 녹화를 이어서 보여 주고, 그사이 버튼으로 녹화한 수업은 '수업 (버튼 녹화)'로 목록에 올라옵니다.

```bash
systemctl --user status lecture-capture lecture-notes        # 상태
systemctl --user restart lecture-notes                       # 웹 서버만 재시작
systemctl --user disable --now lecture-notes lecture-capture # 자동 실행 끄기
```

로그는 `lectures/capture.log`(녹화)와 `lectures/lecture-app.log`(웹)에 쌓입니다.

### 직접 실행

```bash
python3 lecture.py
```

이때는 웹 서버가 C 녹화 프로그램을 직접 띄우고, 웹 서버를 끄면 녹화도 마무리됩니다. 실행하면 접속 주소가 출력됩니다. 파이 안에서만 열고 싶으면 `--host 127.0.0.1`을 붙이세요.

`python3 lecture.py --mock`은 카메라·마이크·AI 없이 화면만 확인하는 시험 모드입니다.

## 사용법

웹 화면은 두 부분으로 나뉩니다.

**강의 녹화.** 수업 이름, 사진 간격, 사용할 모델을 고르고 **녹화 시작**을 누릅니다. 기기 버튼을 눌러도 똑같이 시작되고, 버튼으로 시작하면 마지막에 저장한 설정을 씁니다. 녹화 중에는 LED가 켜지고, 화면에 경과 시간, 마이크 음량, 사진, 받아 적은 내용이 보입니다. 버튼을 한 번 더 누르거나 화면에서 종료하면 끝납니다.

**영상으로 테스트.** 녹화해 둔 강의 영상(최대 1GB)을 올리면 녹화한 것처럼 처리합니다. 실제 수업 없이 모델이나 설정을 비교해 볼 때 씁니다.

녹화가 끝나면 **강의 노트 만들기**를 누릅니다. 단계별로 모델이 지금 쓰고 있는 글이 실시간으로 보이고, 중간에 멈출 수도 있습니다. **기록 보기**에서는 지난 수업의 노트, 받아 적은 원문, 사진, 녹음을 보거나 지울 수 있습니다. 노트는 **PDF로 저장**으로 A4 문서로 뽑을 수 있습니다(수식 포함).

### 알아서 해 주는 것

- **비슷한 사진 정리:** 칠판 한 판에 사진 한 장만 남깁니다. 판서가 덧붙기만 하면 새 사진이 앞 사진을 대신하고, 지워지거나 슬라이드가 넘어가면 그 직전 사진을 그 판의 대표로 남깁니다. 선생님이 칠판을 가리고 있는 사진은 다시 보일 때까지 보관합니다. 사진 294장짜리 강의 영상에서 73장이 남았습니다. 어떤 사진을 왜 지웠는지는 기록 보기의 **사진 정리 과정**에서 볼 수 있습니다.
- **조용한 구간 건너뛰기:** 말소리가 없는 10초 조각은 받아 적지 않습니다. 시간을 아끼고, 무음에서 Whisper가 엉뚱한 문장을 지어내는 것도 막아 줍니다. 판단은 소리 크기로만 하므로, 물건 부딪치는 소리처럼 짧고 큰 소음은 말소리로 남습니다.
- **녹화 중 미리 요약:** 약 2분 분량이 모이면 그 구간을 미리 요약해 둬서, 수업 후 노트가 빨리 나옵니다.

## 모델 고르기

설정 화면에서 고르는 즉시 저장되고, 없는 파일은 내려받습니다. 파일은 모두 검사(SHA-256)를 통과해야 쓰입니다.

| 용도 | 모델 | 크기 | 특징 |
|---|---|---|---|
| 노트 작성 | Qwen3 1.7B (기본) | 1.06GB | 무난함 |
| 노트 작성 | Qwen3 0.6B | 429MB | 더 가벼움 |
| 노트 작성 | LFM2 700M | 469MB | 가장 빠르지만 노트 형식을 덜 지킴 |
| 판서 읽기 | Qwen3.5 0.8B (기본) | 740MB | 무난함 |
| 판서 읽기 | LFM2.5-VL 450M | 418MB | 빠르지만 글자를 잘못 읽는 일이 더 많음 |
| 판서 읽기 | Surya OCR 2.5 | 836MB | 글자·수식을 그대로 받아 적는 데 특화 |
| 받아 적기 | Whisper Base (기본) / Tiny | 148MB / 78MB | Tiny는 빠르지만 덜 정확함 |

파이 5에서 Qwen3 1.7B로 한국어 기록 6,800자를 노트로 만드는 데 약 3분 걸립니다. 더 빨라야 하면 아래처럼 다른 컴퓨터의 모델을 쓰세요.

Surya OCR은 연구·개인 용도와 소규모 스타트업에는 무료지만, 그 이상의 상업적 사용에는 Datalab 라이선스가 필요합니다.

### 다른 컴퓨터의 모델이나 API 쓰기

설정의 **노트 작성 모델**에서 API를 고르고 주소, 모델 이름, 키를 넣습니다.

판서 읽기도 **API**로 바꾸면 사진 원본을 보내 분석합니다. 이미지를 받는 모델 이름은 따로 정할 수 있습니다. 키는 파이의 데이터 폴더에만 저장되고 화면에 다시 나오지 않습니다. `LLAMA_API_KEY` 환경 변수로 줘도 됩니다.

### OCR (Tesseract)

판서를 OCR로 읽으려면 먼저 설치합니다. 인쇄된 글자는 잘 읽지만 손글씨, 그림, 수식에는 약합니다.

```bash
sudo apt install tesseract-ocr tesseract-ocr-kor tesseract-ocr-eng
```

## 휴대폰을 파이 핫스팟에 연결하기

강의실에 쓸 만한 와이파이가 없을 때, 파이가 직접 와이파이를 엽니다. 처음 한 번 핫스팟 설정을 만듭니다.

```bash
sudo python3 hotspot_setup.py
```

화면에 나오는 Wi-Fi 이름(`LectureNotes`)과 비밀번호를 적어 두세요. 그다음부터는 이렇게 켭니다.

```bash
bash start-hotspot.sh
```

휴대폰을 그 Wi-Fi에 연결하고 `http://10.42.0.1:8080`을 엽니다. Ctrl+C로 끄면 원래대로 돌아갑니다.

주의할 점:

- 파이가 기존 공유기에 **Wi-Fi로** 연결돼 있어야 합니다. 핫스팟이 그 채널을 같이 쓰기 때문에, 유선만 연결돼 있으면 켜지지 않습니다.
- 공유기가 5GHz DFS 채널(52~144)이면 켤 수 없으니 2.4GHz에 연결하세요.
- 스크립트를 실행하는 동안에는 `lecture-notes` 서비스가 잠시 멈춥니다. 녹화나 노트 작성 중에는 실행하지 마세요.

## Windows PC에서 쓰기

파이 없이 PC에서도 영상 테스트와 녹화를 할 수 있습니다. Python, Git, CMake, FFmpeg, Visual Studio Build Tools(C++ 데스크톱 개발)를 설치한 뒤 실행합니다.

```powershell
winget install --id Git.Git -e
winget install --id Kitware.CMake -e
winget install --id Gyan.FFmpeg -e
winget install --id Microsoft.VisualStudio.2022.BuildTools -e
```

PowerShell을 새로 열고 프로젝트 폴더에서 실행합니다.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\setup-ai-windows.ps1
python .\lecture.py --video-only
```

`http://127.0.0.1:8080`을 열고, 모델이 모두 **준비됨**이 되면 쓸 수 있습니다. OCR을 쓰려면 `winget install --id UB-Mannheim.TesseractOCR -e`로 설치한 뒤 `.\setup-ocr-windows.ps1`도 실행하세요.

PC에서는 **강의 녹화**가 브라우저의 카메라와 마이크로 녹화합니다. 결과물은 파이 녹화와 같은 형식이라 받아 적기, 노트 작성이 똑같이 됩니다. 몇 가지 다른 점이 있습니다.

- 녹화하는 동안 그 탭을 열어 두세요. 실수로 닫았다면 다시 열어 **이 탭에서 이어서 녹화**를 누르면 됩니다.
- 10분 동안 아무것도 오지 않으면 녹화는 '중단됨'으로 닫힙니다.
- 브라우저는 보안 주소에서만 카메라를 열어 줍니다. 서버를 돌리는 그 PC에서 `127.0.0.1`로 여세요.

## 문제가 생기면

- **마이크가 안 잡힘:** 파이 5는 기본 오디오 장치가 HDMI라서, 프로그램이 녹음 가능한 장치를 알아서 찾아 씁니다. 원하는 마이크가 아니면 `arecord -l`로 번호를 확인하고 서비스에 지정하세요.
  ```bash
  systemctl --user edit lecture-capture
  # 열린 편집기에 다음을 적고 저장:
  # [Service]
  # Environment=AUDIO_DEVICE=plughw:1,0
  systemctl --user restart lecture-capture
  ```
- **카메라 오류:** 녹화 서비스를 잠깐 멈추고 단독으로 찍어 봅니다. 그래도 안 되면 전원을 끄고 리본 케이블을 확인하세요.
  ```bash
  systemctl --user stop lecture-capture
  rpicam-still --nopreview -t 1000 -o /tmp/test.jpg
  systemctl --user start lecture-capture
  ```
- **버튼이 안 먹음:** 웹 화면의 장치 상태에 WiringPi 설치나 권한 문제가 표시됩니다. 브라우저로 녹화하는 동안에는 두 번째 녹화를 막으려고 버튼이 일부러 잠깁니다.
- **녹화 시각이 이상함:** 네트워크 없이 부팅하면 파이의 시계가 맞지 않을 수 있습니다. 배터리 없는 파이 5는 꺼져 있는 동안 시간을 기억하지 못합니다.
- **모델 다운로드 실패:** 설정 화면에서 그 모델 옆 **다시 시도**를 누르세요. 손상된 파일은 `.invalid`로 남겨 둡니다.

## 알아 둘 것

- **보안:** 웹 화면에 로그인이 없습니다. 같은 네트워크에 있는 사람은 누구나 녹화를 켜고 끄거나 기록을 지울 수 있으니, 믿을 수 있는 네트워크에서만 쓰고 인터넷에 열지 마세요.
- **AI 결과:** 받아 적기와 판서 읽기는 틀릴 수 있습니다. 노트는 원문, 사진과 대조해서 보세요.
- **저장 공간:** 기록은 `lectures/`에 쌓이고 자동으로 지워지지 않습니다. 오래된 수업은 기록 보기에서 지워 주세요.
- **동시 작업:** 메모리가 넉넉하지 않아서, 노트를 만드는 동안에는 새 녹화를 시작할 수 없습니다.

## 폴더와 파일

```
lectures/                 녹화 기록, 설정, 모델 (RASPI_DATA로 위치 변경)
  <수업ID>/photos/        사진
  <수업ID>/audio/         10초 단위 WAV
  <수업ID>/analysis/      받아 적은 글, 판서 분석, 강의 노트
  models/                 내려받은 모델
```

| 파일 | 하는 일 |
|---|---|
| `lecture_capture.c` | 녹화 프로그램: 버튼, LED, 카메라, 마이크 |
| `capture_bridge.py`, `posix_mq.py`, `c_build.py` | C 프로그램 빌드와 웹 서버와의 연결 |
| `lecture.py` | 웹 서버, 녹화 관리, 설정 |
| `recordings.py` | 녹화 방식별 처리(파이 장치, 브라우저, 시험 모드) |
| `live_ai.py` | 녹화 중 받아 적기와 중간 요약 |
| `summary.py` | 수업 후 강의 노트 만들기 |
| `photo_dedup.py` | 비슷한 사진 정리 |
| `vision.py`, `vision_api.py`, `ocr.py` | 판서 읽기 (VLM, API, OCR) |
| `llama_api.py`, `generation_settings.py` | 언어 모델 호출과 출력 길이 설정 |
| `model_download.py` | 모델 내려받기와 검사 |
| `audio_processing.py` | 녹음 조각 이어 붙이기, 조용한 구간 판단 |
| `lecture.html`, `web_vendor/` | 웹 화면과 화면용 라이브러리·글꼴 |
| `hotspot_setup.py`, `start-hotspot.sh` | 핫스팟 |
| `*.service`, `install-autostart.sh` | 부팅 시 자동 실행 |
| `setup-ai.sh`, `setup-*-windows.ps1` | AI 도구 설치 |

### 환경 변수

| 이름 | 용도 |
|---|---|
| `AUDIO_DEVICE` | 녹음 장치 (예: `plughw:1,0`) |
| `BUTTON_PIN`, `LED_PIN` | 버튼·LED 핀 (BCM 번호, 기본 27·17) |
| `RASPI_DATA` | 기록 저장 위치 (기본 `lectures/`) |
| `VAD`, `VAD_MIN_RMS`, `VAD_RATIO` | 조용한 구간 판단 끄기(`VAD=0`)와 민감도 (기본 200, 0.05) |
| `WHISPER_CLI`, `LLAMA_SERVER`, `WHISPER_MODEL` | 실행 파일·모델 경로 직접 지정 |
| `LLAMA_API_KEY` | API 키 (웹에서 저장한 키가 우선) |
| `TESSERACT` | Tesseract 실행 파일 경로 |
| `HOTSPOT_PROFILE`, `HOTSPOT_INTERFACE` | 핫스팟 프로필·장치 이름 |
