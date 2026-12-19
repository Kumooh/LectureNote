# LectureNote: 라즈베리파이 강의 노트 기록기

> 버튼을 누르면 강의 음성과 칠판 사진을 기록한다. 수업이 끝나면 라즈베리파이에서 두 기록을 한 편의 강의 노트로 정리한다.

| 항목 | 내용 |
|---|---|
| 팀 | 6조 |
| 저장소 | https://github.com/Kumooh/LectureNote |
| 보드 | Raspberry Pi 5 (4GB) |
| 언어 | C(녹화), Python(웹 서버·AI), HTML/JS(웹 화면) |

---

## 1. 프로젝트 개요

### 한 줄 요약

LectureNote는 일정 간격으로 찍은 칠판 사진과 수업 녹음으로 복습용 노트를 만든다. 라즈베리파이에서 Whisper가 강의를 받아쓰고, 시각 언어 모델(VLM)이 판서를 읽으면 언어 모델(LLM)이 두 내용을 정리한다.

### 제작 배경

판서를 옮겨 적는 사이에 설명을 놓치고, 설명에 집중하면 칠판에 적힌 내용을 놓치기 쉽다. 그렇다고 녹음과 사진만 남기면 복습할 때 수업 한 번을 다시 듣는 만큼 시간이 든다. 수업 중에는 설명에 집중하고, 나중에는 판서와 설명을 함께 볼 수 있도록 기록부터 노트 작성까지 라즈베리파이에 맡겼다.

### 주요 기능

- **녹화 조작:** 버튼을 한 번 누르면 녹화가 시작되고, 다시 누르면 끝난다. 녹화 중에는 LED가 켜진다. 웹 화면에서도 같은 조작을 할 수 있다.
- **칠판 촬영:** 녹화 중에는 카메라를 끄지 않고 기본 10초 간격으로 사진을 저장한다. 촬영 간격은 5~300초 범위에서 바꿀 수 있다.
- **강의 녹음:** USB 마이크로 16kHz 음성을 연속 녹음해 10초 단위 WAV 파일로 저장한다.
- **무음 구간 제외:** 10초 동안 말소리가 없다고 판정한 파일에는 표시를 남기고 받아쓰기에서 제외한다.
- **칠판 사진 정리:** 같은 칠판이나 슬라이드를 여러 번 찍었을 때는 한 장만 남긴다. 강의 영상에서 추출한 사진 294장을 이 방식으로 정리해 73장을 남겼다.
- **실시간 받아쓰기와 중간 요약:** 녹화 중에도 Whisper가 음성을 받아쓴다. 약 2분마다 그동안 받아쓴 내용을 요약한다.
- **강의 노트 작성:** 수업이 끝나면 LLM이 받아쓰기와 판서 분석 결과를 바탕으로 노트를 작성한다. 노트의 수식은 LaTeX로 표시하며, 완성된 노트는 PDF로 저장할 수 있다.
- **웹 화면:** 같은 네트워크에 연결한 휴대폰이나 노트북에서 녹화 상태, 실시간 처리 결과, 지난 수업 기록을 확인한다. 강의실에 Wi-Fi가 없으면 라즈베리파이의 핫스팟에 연결한다.
- **오프라인 녹화:** 녹화 프로그램은 부팅과 함께 실행된다. 네트워크에 연결하지 않았거나 웹 서버가 꺼져 있어도 버튼으로 녹화할 수 있다.
- **외부 모델 연결(선택):** 판서 인식이나 노트 작성에는 API를 통해 더 큰 모델을 쓸 수도 있다.

---

## 2. 시스템 구성

### 전체 구조도

![시스템 구조](docs/architecture.png)

녹화와 노트 작성을 다음 두 프로그램으로 나눴음.

- **`lecture-capture` (C):** 버튼 입력을 읽고 LED, 카메라, 마이크를 제어해 녹화 파일을 저장한다. 녹화 상태는 이 프로그램의 `is_running` 변수를 기준으로 판단한다.
- **`lecture-notes` (Python):** 웹 서버와 AI 작업을 담당한다. 웹에서 녹화를 요청하면 명령을 C 프로그램에 보내고, 응답으로 받은 상태를 화면에 표시한다.

우선순위는 추론 속도보다 수업 기록이 끊기지 않는 것이었다. AI 추론은 오래 걸리고 메모리도 많이 쓴다. 녹화를 독립된 프로세스에서 처리하면 AI 작업이 지연되거나 웹 서버를 재시작해도 강의 음성과 판서를 계속 기록할 수 있다.

### 하드웨어 구성

| 부품 | 연결 방식 | 핀 / 포트 | 역할 |
|---|---|---|---|
| Raspberry Pi 5 (4GB) | | | 녹화와 AI 추론을 처리하는 메인 보드 |
| 카메라 모듈 | CSI (MIPI) 리본 케이블 | CAM 포트 | 칠판 촬영(2304×1296, MJPEG) |
| USB 마이크 | USB (ALSA) | USB 포트 | 강의 녹음(16kHz, 모노, 16비트) |
| 푸시 버튼(센서 입력) | GPIO 입력, 내부 풀업 | GPIO 27 (13번 핀) ↔ GND (14번 핀) | 녹화 시작·종료 |
| LED + 220Ω 저항(액추에이터) | GPIO 출력 | GPIO 17 (11번 핀) → 저항 → LED → GND (9번 핀) | 녹화 상태 표시 |

버튼에는 내부 풀업을 사용하므로 외부 풀업 저항을 달지 않는다. 접점이 순간적으로 튀어 한 번 누른 버튼을 여러 번 읽지 않도록 소프트웨어에서 50ms 디바운스를 적용했다. GPIO 번호는 BCM 기준이며, `BUTTON_PIN`과 `LED_PIN` 환경 변수로 변경할 수 있다.

![배선 사진](docs/wiring.png)

### 소프트웨어 구성

| 프로세스 | 언어 | 스레드 / 하위 프로세스 | 역할 |
|---|---|---|---|
| `lecture-capture` | C | 메인 스레드(`poll()` 루프, 10ms) | 버튼 입력과 디바운스 처리, LED 제어, 명령 처리, 카메라 프레임 저장 |
| | | 녹음 스레드(`pthread`) | ALSA 블로킹 읽기, 10초 단위 WAV 저장, 무음 구간 판정 |
| | | `rpicam-vid` 자식 프로세스 | 파이프로 MJPEG 스트림 전송 |
| `lecture-notes` | Python | HTTP 서버(요청별 스레드) | 웹 화면 및 REST API 제공 |
| | | C 프로그램 연결 스레드 2개 | 이벤트 수신, 2초 간격 PING, 명령 전송 |
| | | 실시간 AI 스레드 | 녹화 중 받아쓰기, 중간 요약 |
| | | 사진 정리 스레드 | 사진이 추가될 때마다 OpenCV로 중복 판정 |
| | | 노트 작성 스레드 | 수업 후 Whisper 받아쓰기, 판서 분석, LLM 노트 작성 순으로 처리 |
| | | `whisper-cli`, `llama-server` 자식 프로세스 | AI 추론 실행. 메모리에 한 번에 하나만 적재 |

명령과 상태 이벤트는 POSIX 메시지 큐로 주고받는다. 음성과 사진은 큐로 보내지 않고, C 프로그램이 저장한 파일을 Python이 읽는다. 통신 방식과 동기화는 4장에서 설명한다.

| 파일 | 역할 |
|---|---|
| `lecture_capture.c` | 버튼·LED·카메라·마이크 제어, 녹화, 무음 판정 |
| `capture_bridge.py`, `posix_mq.py`, `c_build.py` | C 프로그램 빌드, 메시지 큐 연결 |
| `lecture.py` | 웹 서버, 녹화 관리, 설정 |
| `recordings.py` | 라즈베리파이 장치·브라우저·시험 모드별 녹화 처리 |
| `live_ai.py` | 녹화 중 받아쓰기, 중간 요약 |
| `summary.py` | 수업 후 강의 노트 작성 |
| `photo_dedup.py` | OpenCV를 이용한 중복 사진 정리 |
| `vision.py`, `vision_api.py`, `ocr.py` | 로컬 VLM, API 또는 OCR을 이용한 판서 인식 |
| `llama_api.py`, `generation_settings.py` | 언어 모델 호출, 출력 길이 설정 |
| `model_download.py` | 모델 다운로드 및 SHA-256 검증 |
| `audio_processing.py` | 녹음 구간 병합 및 무음 구간 제외 |
| `lecture.html`, `web_vendor/` | 웹 화면, 웹 라이브러리, 글꼴 |
| `lecture-capture.service`, `lecture-notes.service`, `install-autostart.sh` | 부팅 시 자동 실행 (systemd) |
| `hotspot_setup.py`, `start-hotspot.sh` | Wi-Fi 핫스팟 |
| `setup-ai.sh`, `setup-ai-windows.ps1`, `setup-ocr-windows.ps1` | AI 도구 설치 |

### 개발 환경

| 항목 | 내용 |
|---|---|
| OS | Raspberry Pi OS 64비트 |
| 언어 | C (GNU C11), Python 3, HTML/CSS/JavaScript |
| 컴파일러 | GCC, 옵션 `-std=gnu11 -O2 -Wall -Wextra -Werror` |
| C 라이브러리 | ALSA (`libasound2-dev`), WiringPi, POSIX (`-lrt`, `-lpthread`) |
| Python 라이브러리 | 표준 라이브러리(`http.server`, `sqlite3`, `ctypes`, `threading`) 위주로 사용. 영상 처리는 OpenCV 사용 |
| AI 런타임 | whisper.cpp, llama.cpp(CMake로 소스 빌드) |
| 카메라 | `rpicam-apps` (`rpicam-vid`) |
| 외부 도구 | FFmpeg (영상 테스트), Tesseract (OCR 선택 시), NetworkManager (핫스팟) |
| 웹 라이브러리 | markdown-it, KaTeX, DOMPurify(저장소에 포함되어 인터넷 연결 없이 사용 가능) |

---

## 3. 온디바이스 AI 구현

기본 설정에서는 음성 인식부터 노트 작성까지 라즈베리파이 5의 CPU에서 처리한다. 이때 녹음과 사진은 장치 밖으로 전송하지 않는다.

### 기능별 사용 모델

| 기능 | 모델 | 크기 | 런타임 |
|---|---|---|---|
| 음성 받아쓰기(STT) | Whisper Base(Tiny 선택 가능) | Base 148MB, Tiny 78MB | whisper.cpp |
| 판서·슬라이드 인식(VLM) | Qwen3.5 0.8B Q4_K_M + 이미지 인코더 | 533MB + 207MB | llama.cpp (`llama-server --mmproj`) |
| 강의 노트 작성(LLM) | Qwen3 1.7B Q4_0 | 1.06GB | llama.cpp (`llama-server`) |
| 중복 사진 판정 | OpenCV 영상 처리(학습 모델 아님) | | OpenCV |
| 무음 구간 판정 | 에너지 기반 음성 구간 검출(VAD) | | C 프로그램 내부 |

설정 화면에서 Qwen3 0.6B, LFM2 700M, LFM2.5-VL 450M처럼 더 작은 모델을 선택하거나, 글자 인식에 특화된 Surya OCR 2.5를 사용할 수 있다. 처음 실행할 때 Hugging Face에서 모델 파일을 내려받고 SHA-256으로 확인한다.

### 모델 선택 기준

- **4GB 메모리:** Whisper, VLM, LLM을 동시에 올릴 여유가 없어 1GB 안팎이거나 그보다 작은 모델을 골랐다. 수업 후에는 Whisper → VLM → LLM 순서로 하나씩 실행한다.
- **Whisper Base:** 한국어와 영어가 섞인 강의도 언어를 미리 지정하지 않고 받아쓸 수 있었다. Tiny보다 정확했고, Small(466MB)보다 빨라 녹화 중에 들어오는 음성도 처리할 수 있었다.
- **Qwen3 1.7B Q4_0:** 비슷한 크기의 모델 중 한국어 문장과 Markdown 형식을 가장 잘 유지했다. llama.cpp는 Q4_0 데이터를 ARM 내적 명령에 맞게 재배열한다. 같은 모델에서 Q4_K_M을 Q4_0으로 바꾸자 입력 처리 속도가 초당 52토큰에서 78토큰으로 올랐다.
- **Qwen3.5 0.8B VLM:** 비교한 1GB 미만 모델 중 칠판에 적힌 글자와 수식을 가장 정확하게 옮겼다. LFM2.5-VL 450M은 더 빨랐지만 판서 대신 사진 속 사람을 설명하거나 글자를 잘못 읽는 경우가 많았다.
- **Tesseract와 비교:** 인쇄된 글자는 잘 읽었지만 손글씨와 수식 인식은 VLM보다 불리했다. 기본값은 VLM으로 두고, 필요한 경우 Tesseract를 선택할 수 있게 했다.

### 판정 결과에 따른 동작

| 조건 | 처리 방식 |
|---|---|
| 10초 녹음 구간 중 말소리 비율이 5% 미만 | `"speech": false`로 표시하고 받아쓰기에서 제외. 무음 구간에서 Whisper가 실제로 없던 문장을 생성하는 문제를 방지 |
| 판서는 그대로이고 사람만 움직인 경우 | 새 사진 삭제 |
| 기존 판서에 내용만 추가된 경우 | 새 사진을 남기고 앞 사진 삭제 |
| 판서를 지웠거나 슬라이드를 넘긴 경우 | 앞 사진을 해당 칠판 또는 슬라이드의 마지막 사진으로 보관 |
| 받아쓰기를 기다리는 녹음 구간이 6개 이상 | 진행 중인 중간 요약을 중단하고 받아쓰기부터 처리 |
| 가용 메모리가 부족한 경우 | 512MiB 미만이면 받아쓰기 시작을, 1800MiB 미만이면 중간 요약 시작을 보류 |
| LLM이 같은 줄을 반복해서 출력하는 경우 | 즉시 생성을 멈추고 해당 줄은 한 번만 남김 |

**버튼 입력과 LED 동작**

| 상황 | 동작 |
|---|---|
| 대기 중 버튼을 누름 | 녹화 시작(`is_running = true`), LED 켜짐 |
| 녹화 중 버튼을 누름 | 녹화 종료(`is_running = false`). 마지막 음성 구간과 사진을 저장한 후 LED 꺼짐 |
| 웹에서 녹화 시작 또는 종료 요청 | C 프로그램에 `START` 또는 `STOP`을 보내며, LED는 버튼으로 조작했을 때와 동일하게 동작 |
| 녹화 중 웹에서 다시 시작 요청 | C 프로그램이 `REFUSED`를 반환하고 화면에 "이미 녹화 중입니다." 표시 |
| 브라우저 카메라로 녹화하는 동안 기기 버튼을 누름 | 이중 녹화를 막기 위해 웹 서버가 기기 버튼을 잠금. 버튼 입력은 무시하고 `BUTTON_LOCKED` 이벤트를 보냄 |
| 웹 서버가 6초 넘게 응답하지 않음 | 버튼 잠금 해제. 기기 버튼으로 녹화 가능 |

- GPIO 27은 내부 풀업 입력이다. HIGH에서 LOW로 바뀐 뒤 50ms 동안 값이 유지될 때만 눌림으로 처리하므로, 버튼을 누르고 있어도 한 번만 동작한다.
- LED는 GPIO 17에 연결했다. 녹화 상태(`is_running`)가 바뀌면 C 프로그램의 메인 스레드가 그에 맞춰 LED를 켜거나 끈다.
- 버튼과 LED는 C 프로그램이 직접 제어한다. 웹 서버가 꺼져 있거나 네트워크 연결이 없어도 두 기능은 그대로 쓸 수 있다.


---

## 4. 멀티태스킹과 동기화

### 멀티태스킹

| 위치 | 방식 | 이유 |
|---|---|---|
| 녹화(C)와 웹·AI(Python) | **멀티프로세스**(systemd 서비스 2개) | AI 처리가 늦어지거나 프로세스가 종료돼도 녹화를 유지한다. 두 서비스는 따로 재시작할 수 있다. |
| C: 메인 스레드와 녹음 스레드 | **멀티스레드**(`pthread`) | `snd_pcm_readi()`는 오디오 입력이 들어올 때까지 반환하지 않는다. 녹음이 1초라도 끊기지 않게 전용 스레드를 두고, 메인 스레드는 그동안 버튼과 카메라를 처리한다. |
| C: 카메라 | **자식 프로세스**(`fork` + `exec rpicam-vid`) | 카메라 프로그램을 별도 프로세스 그룹으로 실행한다. 응답이 멈추면 그룹 전체를 종료하고 5초 뒤 다시 실행한다. |
| Python: 웹 요청 | **멀티스레드**(`ThreadingHTTPServer`) | 웹 화면에서 1초마다 상태를 조회하는 동안에도 다른 요청을 처리한다. |
| Python: AI 작업 | **작업 스레드와 자식 프로세스** | 수십 초씩 걸리는 추론을 웹 요청과 분리했다. `whisper-cli`, `llama-server`를 별도 프로세스로 실행해 작업이 끝나면 모델이 쓰던 메모리를 회수한다. |
| Python: 사진 정리, C 명령 전송 | **전용 스레드와 큐** | 사진 정리나 명령 전송을 기다리느라 이벤트 처리와 웹 응답이 지연되지 않게 한다. |

### 프로세스 간 통신(IPC)

| 방식 | 사용 위치 | 목적 |
|---|---|---|
| **POSIX 메시지 큐**(`mq_open`) | `/lecture-capture-cmd` (Python → C), `/lecture-capture-evt` (C → Python) | 녹화 명령과 상태 이벤트를 메시지 단위로 전달한다. 한쪽을 재시작해도 큐가 남아 다시 연결할 수 있다. |
| **파이프** | `rpicam-vid` stdout → C 메인 스레드 | MJPEG 프레임을 전달한다. 메인 스레드는 `poll()`로 파이프와 다른 입력을 함께 기다린다. |
| **파일(원자적 공개)** | `lectures/<수업ID>/audio`, `photos` | 임시 파일에 녹화 결과를 쓰고 `fsync` 후 `rename`한다. Python은 저장이 끝난 파일만 읽는다. |
| **HTTP(로컬)** | Python → `llama-server` (127.0.0.1) | 모델에 추론을 요청하고 생성 중인 텍스트를 스트리밍으로 받는다. |
| **SQLite** | 웹 서버 스레드 | 수업 목록과 노트 작성 상태를 저장한다. |

명령과 이벤트는 각각 한 줄의 텍스트로 전달한다.

| 명령 (Python → C) | 이벤트 (C → Python) |
|---|---|
| `PING`, `START <수업ID> <간격>`, `STOP`, `LED 0/1`, `LOCK 0/1`, `QUIT` | `READY`, `PONG idle/recording <수업ID>`, `STARTED`, `REFUSED`, `STOPPED`, `LEVEL <0-100>`, `SEGMENT ... <말소리 0/1>`, `PHOTO`, `AUDIO_ERROR`, `CAMERA_ERROR`, `BUTTON_LOCKED` 등 |

```
 Python (lecture-notes)                         C (lecture-capture)
 ───────────────────────                        ─────────────────────
 웹 "녹화 시작"  ── START <id> 10 ──▶ [cmd 큐] ──▶ is_running == false?
                                                   ├ 예: is_running = true, 녹음 스레드 시작
 STARTED 받으면 ◀── STARTED <id> ◀── [evt 큐] ◀──┘
 화면 갱신                                          └ 아니오: REFUSED (이미 녹화 중)

 (아무도 없어도)                                   버튼 눌림 → is_running 토글 → STARTED/STOPPED
 2초마다 PING   ── PING ──────────▶            ── PONG recording <id> ──▶ 재시작 후 녹화 이어받기
```

### 공유 자원 동기화

| 공유 자원 | 기법 | 위치 |
|---|---|---|
| 메인 스레드와 녹음 스레드가 참조하는 녹화 상태 | `atomic_bool is_running` | `lecture_capture.c` |
| 두 스레드의 이벤트 큐 쓰기 | `pthread_mutex` (`emit_lock`) | `lecture_capture.c` `emit()` |
| 데이터 폴더(C 프로그램 중복 실행 방지) | `flock()` 파일 잠금 | `lectures/.capture.lock` |
| 요청 스레드와 이벤트 스레드가 공유하는 웹 서버의 녹화 상태 | `threading.RLock`(메모리 상태만 보호) | `lecture.py` `Manager.lock` |
| 스레드 간 작업 전달 | `queue.Queue`, `threading.Event` | 명령 전송, 사진 정리, 시작 응답 대기 |
| C가 쓰고 Python이 읽는 녹화 파일 | 임시 파일 작성 후 `rename`(원자적 변경) | `lecture_capture.c` `publish_*` |

녹화 상태가 어긋나거나 웹 요청이 잠금 때문에 밀리지 않도록 두 가지 기준을 정했다.

1. **녹화 상태는 C 프로그램에서만 바꾼다.** 기기 버튼을 누르면 C 프로그램이 `is_running`을 바꾼다. 웹에서는 직접 값을 바꾸지 않고 `START`나 `STOP`만 보낸다. 따라서 버튼 입력과 웹 요청이 동시에 들어와도 녹화가 두 번 시작되지 않는다.
2. **Python에서는 메모리 상태를 확인하거나 바꿀 때만 잠근다.** `Manager.lock`을 해제한 뒤 DB에 쓰거나 파일을 삭제하고 C 프로그램에 명령을 보낸다. 테스트에서도 잠금을 잡은 채 DB를 호출하거나 명령을 전송하는 경우가 없는지 확인한다.

다음은 버튼 처리와 이벤트 전송을 담당하는 C 코드, 녹화 종료를 처리하는 Python 코드의 일부다.

```c
/* lecture_capture.c — 버튼은 웹 서버가 있든 없든 여기서 녹화를 정한다 */
static atomic_bool is_running = false, client_alive = false;

static void pressed(void) {
    if (button_locked && atomic_load(&client_alive)) { emit("BUTTON_LOCKED"); return; }
    if (atomic_load(&is_running)) stop_lecture();
    else { char id[SID_MAX]; new_sid(id, sizeof id); start_lecture(id, saved_interval(), true); }
    update_led();
}

static void stop_lecture(void) {
    if (!atomic_load(&is_running)) return;
    atomic_store(&is_running, false);   /* 녹음 스레드가 마지막 조각을 쓰고 끝난다 */
    camera_stop(&camera);
    pthread_join(audio.thread, NULL);
    emit("STOPPED %s %lu %lu", sid, audio.published, camera.saved);
}

/* 두 스레드가 이벤트를 보낸다: 큐가 가득 차면 가장 오래된 이벤트를 버려 녹음이 멈추지 않게 */
static void emit(const char *format, ...) {
    ...
    pthread_mutex_lock(&emit_lock);
    for (int attempt = 0; attempt < 3; attempt++) {
        if (mq_send(events, message, length, 0) == 0) break;
        if (errno != EAGAIN) break;
        mq_receive(events, old, sizeof old, NULL);   /* drop the oldest */
    }
    pthread_mutex_unlock(&emit_lock);
}
```

```python
# lecture.py — 잠금 안에서는 상태만 확인하고, DB 작업은 잠금 밖에서
def finish(self, rec, completed):
    with self.lock:
        if self.recording is not rec or rec.phase != 'recording':
            return
        rec.phase = 'finishing'
    def work():
        live.stop()
        db('UPDATE sessions SET status=?, ended=? WHERE id=?', ('완료' if completed else '중단됨', now(), rec.sid))
        with self.lock:
            if self.recording is rec:
                self.recording = None
                self.set_led(False)
    threading.Thread(target=work, daemon=True).start()
```

---

## 5. 빌드 및 실행 방법

### 하드웨어 연결 순서

1. 라즈베리파이의 전원을 끈 뒤 카메라 리본 케이블을 CAM 포트에 꽂는다.
2. 버튼의 두 단자를 각각 GPIO 27(13번 핀)과 GND(14번 핀)에 연결한다.
3. LED의 긴 다리는 220Ω 저항을 거쳐 GPIO 17(11번 핀)에 연결하고, 짧은 다리는 GND(9번 핀)에 연결한다.
4. USB 마이크를 꽂고 라즈베리파이의 전원을 켠다.

### 설치

```bash
sudo apt update
sudo apt install -y python3 build-essential git cmake curl python3-opencv ffmpeg \
                    rpicam-apps alsa-utils libasound2-dev
git clone https://github.com/Kumooh/LectureNote.git
cd LectureNote
sh setup-ai.sh          # whisper.cpp, llama.cpp 빌드 + Whisper 모델 다운로드
```

버튼과 LED 제어에 필요한 WiringPi는 [릴리스 페이지](https://github.com/WiringPi/WiringPi/releases)에서 arm64용 `.deb` 파일을 받아 설치한다.

```bash
sudo apt install ./wiringpi_*_arm64.deb
```

다음 명령으로 카메라와 마이크가 인식되는지 확인한다.

```bash
rpicam-hello --list-cameras    # 카메라
arecord -l                     # 마이크
```

### AI 모델 준비

모델 파일은 모두 합쳐 약 2GB여서 저장소에는 포함하지 않았다. 처음 실행할 때 `lectures/models/`로 내려받으며, SHA-256 검사를 통과한 파일만 사용한다. 다운로드나 검증에 실패하면 웹 설정 화면에서 해당 모델 옆의 **다시 시도**를 누른다.

| 모델 | 다운로드 출처 |
|---|---|
| Whisper Base | `ggerganov/whisper.cpp` (`setup-ai.sh`에서 다운로드) |
| Qwen3 1.7B Q4_0 | `unsloth/Qwen3-1.7B-GGUF` |
| Qwen3.5 0.8B + 이미지 인코더 | `unsloth/Qwen3.5-0.8B-GGUF` |

### 빌드

실행할 때 `capture_bridge.py`가 C 녹화 프로그램을 자동으로 빌드하며, 소스가 바뀌면 다시 컴파일한다. 수동으로 빌드하려면 다음 명령을 사용한다.

```bash
gcc -std=gnu11 -O2 -Wall -Wextra lecture_capture.c -o lecture-capture \
    -lasound -lwiringPi -lrt -lpthread -lm
```

### 실행

부팅할 때마다 자동으로 실행하려면 다음 스크립트로 두 서비스를 등록한다(권장).

```bash
bash install-autostart.sh
```

설치 후에는 녹화 서비스 `lecture-capture`와 웹 서비스 `lecture-notes`가 실행된다. 같은 네트워크에 연결한 기기에서 `http://<파이 IP>:8080`으로 접속한다.

```bash
systemctl --user status lecture-capture lecture-notes   # 상태
systemctl --user restart lecture-notes                  # 웹 서버만 재시작
```

수동으로 실행할 때는 다음 명령을 사용한다.

```bash
python3 lecture.py
```

### 실행 전 설정

| 항목 | 내용 |
|---|---|
| 포트 | 웹 서버는 TCP 8080을 사용한다. 같은 네트워크의 기기에서 이 포트에 접근할 수 있어야 한다. |
| 권한 | WiringPi의 GPIO 접근 권한과 오디오·카메라 장치 접근 권한이 필요하다. 기본 사용자처럼 `video`, `audio`, `gpio` 그룹에 속해 있으면 된다. |
| 마이크 지정 | 기본값은 자동 감지다. 다른 마이크를 쓰려면 `systemctl --user edit lecture-capture`에서 `Environment=AUDIO_DEVICE=plughw:1,0`을 지정한다. |
| 핫스팟(선택) | 처음 한 번 `sudo python3 hotspot_setup.py`로 설정한다. 이후에는 `bash start-hotspot.sh`로 시작한 뒤 `http://10.42.0.1:8080`으로 접속한다. |
| 외부 AI 서버(선택) | 설정 화면 > 노트 작성 모델 > API에 `http://<서버 IP>:<포트>/v1`과 모델명을 입력한다. 내부 네트워크 주소에는 키가 필요 없다. |
| 환경 변수 | `RASPI_DATA`(저장 위치), `BUTTON_PIN`, `LED_PIN`, `VAD=0`(무음 판정 해제), `VAD_MIN_RMS`, `VAD_RATIO` |

---

## 6. 데모 소개

### 데모 영상


https://github.com/user-attachments/assets/20c17310-b255-4b95-b079-d60f7a08d70b



### 시연 순서

1. 라즈베리파이의 전원을 켜면 프로그램이 자동으로 실행된다.
2. 녹화를 시작하는 방법은 두 가지다. 기기 버튼을 누르거나, 웹 화면 왼쪽의 **녹화 준비**를 누르고 설정을 마친 뒤 시작한다.
3. 강의 영상을 처리하면서 사진을 정리하고 음성을 인식한다. 이어 판서를 분석해 강의 노트를 작성한다.
4. 웹 화면에서 **강의 노트 만들기**를 누르면 받아쓰기, 판서 분석, 노트 작성 중 어느 단계인지 실시간으로 확인할 수 있다. 작업이 끝나면 수식이 포함된 노트가 표시된다.
5. 완성된 노트를 PDF로 저장한다.

---

## 7. 개발 중 겪은 문제와 한계

### 문제별 원인과 해결 방법

| 문제 | 원인 | 해결 |
|---|---|---|
| 사진 촬영 간격이 일정하지 않고 CPU 사용량이 높았다. | 사진을 찍을 때마다 `rpicam-still`로 카메라를 다시 켜 노출 조정에 1~2초가 걸렸다. | 녹화 중에는 `rpicam-vid`의 MJPEG 스트림을 유지하고 필요한 프레임만 저장했다. 변경 후 CPU 사용률은 약 3%였다. |
| 조용한 교실에서도 Whisper가 실제로 없던 문장을 받아썼다. | 말소리 없이 잡음만 있는 구간까지 Whisper에 넘겼다. | C 녹음 스레드에 VAD를 추가했다. 최근 30초 중 가장 조용한 0.5초를 소음 기준으로 삼고, 그 기준의 3배를 넘는 시간의 비율이 5% 미만인 구간은 받아쓰기에서 제외했다. |
| 초기 VAD는 방 안의 팬 소음(RMS 약 450)도 말소리로 판정했다. | 장소에 관계없이 고정 임계값을 사용했다. | 주변 소음에 따라 기준을 자동으로 정하도록 바꾼 뒤 실제 녹음을 재생해 확인했다. |
| 부팅 직후 버튼을 한 번 눌러도 두 번 처리됐다. | 녹화 서비스보다 웹 서버가 먼저 시작해 C 프로그램이 두 개 실행됐다. | 데이터 폴더에 `flock`을 걸어 하나만 실행되도록 했다. 이미 실행 중이면 Python은 기존 서비스의 큐에 다시 연결한다. |
| 기기 버튼 입력과 웹 요청이 겹치면 녹화 상태가 어긋날 수 있었다. | C와 Python이 녹화 상태를 따로 관리했다. | 녹화 상태는 C의 `is_running`만 기준으로 삼았다. 웹은 요청을 보낸 뒤 `STARTED` 또는 `STOPPED` 이벤트에 맞춰 표시를 바꾼다. |
| 노트 작성 중에는 웹 화면 응답이 느렸다. | 웹 서버가 잠금을 잡은 채 DB 쓰기와 명령 전송까지 처리했다. | 잠금 범위를 메모리 상태로 좁히고 DB 쓰기와 명령 전송을 잠금 밖으로 옮겼다. 변경 후 상태 조회에는 1~2ms가 걸렸다. |
| 노트 한 편을 작성하는 데 6분 넘게 걸렸다. | 짧은 단위로 요약을 여러 번 요청했고 모델은 Q4_K_M 형식을 썼다. | 한 번에 요약하는 분량을 1,600자에서 3,200자로 늘리고 모델 형식을 Q4_0으로 바꿨다. 작성 시간이 394초에서 186초로 줄었다. |
| 작은 모델이 같은 줄을 계속 출력했다. | 양자화한 소형 모델에서 출력이 반복됐다. | 모델 카드에서 권장하는 반복 억제 값을 적용하고, 같은 줄이 반복되면 바로 생성을 멈추도록 했다. |
| Surya OCR로 사진 한 장을 처리하는 데 82초가 걸렸다. | 이미지 인코더 형식은 BF16인데 라즈베리파이 5의 CPU는 BF16 연산을 지원하지 않는다. | 인코더를 내려받은 뒤 한 번만 Q8_0으로 변환해 사용했다. 사진 한 장의 처리 시간이 18초로 줄었다. |

### 현재 버전의 한계

- 웹 화면에 로그인 절차가 없다. 같은 네트워크에 연결한 사람이라면 누구나 녹화를 시작하거나 종료할 수 있고, 저장된 기록도 삭제할 수 있다.
- 메모리가 4GB여서 모델을 하나씩만 실행한다. 노트를 작성하는 동안에는 새 녹화를 시작할 수 없다.

### 이후 개선할 점

- 웹 화면에 PIN 또는 토큰으로 로그인하는 기능을 추가하고 HTTPS를 적용한다.
- 소리 크기로 말소리를 판정하는 현재 방식 대신 Silero VAD 같은 소형 음성 검출 모델을 사용한다.

---

## 8. 팀원 및 역할

| 이름 | 담당 |
|---|---|
| 배준석 | 하드웨어 구성 및 회로 연결 |
| 권재휘 | C 녹화 프로그램 및 IPC |
| 강동민 | 음성 인식, 판서 분석, 웹 UI, 통합 테스트 |
