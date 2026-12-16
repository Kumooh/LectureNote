"""What is being recorded, and how: one class per kind of recording.

    DeviceRecording   the Pi's own camera, microphone and button, through lecture_capture.c
    BrowserRecording  the camera and microphone of the browser that started it (a PC without them)
    MockRecording     test mode (--mock), no devices

lecture.Manager holds at most one of them and does what all three share: the lock, the device status
on the page, the LED, live notes and the database row.
"""
import json
import multiprocessing as mp
from pathlib import Path
import queue
import re
import threading
import time

from audio_processing import AudioSegments
from photo_dedup import PhotoDeduplicator


SID_PATTERN = re.compile(r'\d{8}_\d{6}_[0-9a-f]{8}$')


def capture_state(folder):
    """capture-state.json that lecture_capture.c keeps in each recording it makes, or {}."""
    try:
        state = json.loads((Path(folder) / 'capture-state.json').read_text(encoding='utf-8'))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def capture_message(kind, value):
    """The C program's English error text, in the words the page shows."""
    m = re.match(r'cannot (?:open|configure) (\S+?)(?: for [^:]*)?: (.*)', value)
    if kind == 'AUDIO_ERROR' and m:
        return f'{m.group(1)}에서 녹음할 수 없습니다 ({m.group(2)}).'
    if kind == 'AUDIO_ERROR' and value.startswith('no device can record'):
        return '녹음할 수 있는 장치를 찾지 못했습니다. USB 마이크가 꽂혀 있고 arecord -l에 보이는지 확인하세요. 5초마다 다시 찾습니다.'
    m = re.match(r'capture failed on (\S+): (.*)', value)
    if kind == 'AUDIO_ERROR' and m:
        return f'마이크 녹음이 중단되었습니다 (장치: {m.group(1)}, {m.group(2)}). 5초 뒤 다시 연결합니다.'
    m = re.match(r'camera stopped \(([^)]*)\)(?:: (.*))?', value)
    if kind == 'CAMERA_ERROR' and m:
        detail = m.group(2) or 'rpicam-hello --list-cameras로 장치를 확인하세요'
        return f'카메라가 멈췄습니다 ({m.group(1)}): {detail}. 5초 뒤 다시 켭니다.'
    return value


def capture_worker(folder, stop, messages):
    """Test mode (--mock): no camera or microphone. The folders exist so the rest of the app works."""
    folder = Path(folder)
    (folder / 'photos').mkdir(parents=True, exist_ok=True)
    (folder / 'audio').mkdir(parents=True, exist_ok=True)
    messages.put(('camera', '테스트 모드'))
    messages.put(('audio', '테스트 모드'))
    stop.wait()
    messages.put(('finished', True))


BROWSER_IDLE_LIMIT = 600  # seconds without anything from the browser before the recording is closed as 중단됨


class BrowserCapture:
    """Recording from the camera and microphone of the browser that started it, for a server without them
    (a PC rather than the Pi). The page posts 16 kHz PCM and JPEG frames; this writes the same files as the
    Pi capture: ten-second WAVs with .time.json, numbered photos with .time.json, duplicates sorted out."""
    def __init__(self, folder):
        self.folder = Path(folder)
        self.photos = self.folder / 'photos'
        audio = self.folder / 'audio'
        self.photos.mkdir(parents=True, exist_ok=True)
        audio.mkdir(parents=True, exist_ok=True)
        self.started = time.monotonic()
        self.last = self.started
        self.audio = AudioSegments(audio)
        self.dedup = PhotoDeduplicator(self.folder / 'duplicate-photos.jsonl', self.folder / 'analysis' / 'dedup')
        self.photo_index = 0
        self.lock = threading.Lock()
        self.closed = False

    def add_audio(self, pcm):
        if len(pcm) % 2:
            raise ValueError('녹음 데이터가 올바르지 않습니다.')
        with self.lock:
            if self.closed:
                raise ValueError('녹화가 끝났습니다.')
            self.audio.feed(pcm)
            self.last = time.monotonic()

    def add_photo(self, jpeg):
        if not jpeg.startswith(b'\xff\xd8'):
            raise ValueError('사진은 JPEG여야 합니다.')
        with self.lock:
            if self.closed:
                raise ValueError('녹화가 끝났습니다.')
            self.last = time.monotonic()
            self.photo_index += 1
            target = self.photos / f'{self.photo_index:06}.jpg'
            temp = self.photos / f'{self.photo_index:06}.tmp.jpg'
            temp.write_bytes(jpeg)
            temp.replace(target)
            self.dedup.process(target)
            self.dedup.write_status(self.folder / 'photo-dedup.json')
            if target.exists():
                info = target.with_suffix('.time.json')
                tmp = info.with_name(info.name + '.tmp')
                tmp.write_text(json.dumps({'start': max(0, self.last - self.started)}), encoding='utf-8')
                tmp.replace(info)
            return self.dedup.error or f'브라우저 카메라 (겹치는 사진 {self.dedup.removed}장 뺌)'

    def idle(self):
        return time.monotonic() - self.last

    def finish(self):
        with self.lock:
            if not self.closed:
                self.closed = True
                self.audio.finish()


class Recording:
    """One lecture being recorded. Its life is three phases, in this order:
         starting   claimed: no other recording may start; for the device, waiting for the C program
         recording  files are being written
         finishing  ended; the host closes it (live notes, database row) and lets the next one start
    The host (lecture.Manager) owns the lock, the device status shown on the page, the LED and the
    database. Methods marked 'lock held' are called with host.lock held and touch memory only."""
    kind = None

    def __init__(self, host, sid, folder, title):
        self.host, self.sid, self.folder, self.title = host, sid, Path(folder), title
        self.phase = 'starting'
        self.stop_requested = False

    def begin(self):
        """Lock held. Move to 'recording'; may raise, and then the recording never existed."""
        self.phase = 'recording'

    def stop(self):
        """Ask the recording to end (called without the lock); it reports back through host.finish."""
        self.stop_requested = True

    def ended(self):
        """After the host closed it, without the lock: release what it held."""


class DeviceRecording(Recording):
    """A recording made by lecture_capture.c. It starts when the C program says STARTED, whoever asked
    for it (this page, the button, or a run of this application before a restart), and ends when it says
    STOPPED. This side only follows: it shows the C program's status and removes repeated photos."""
    kind = 'device'

    def __init__(self, host, sid, folder, title):
        super().__init__(host, sid, folder, title)
        self.started = threading.Event()  # set on STARTED, REFUSED or failure
        self.error = None
        self.status = {}
        self.photos = None

    def fail(self, error):
        self.error = error
        self.started.set()

    def begin(self):
        super().begin()
        self.photos = queue.Queue()
        threading.Thread(target=self.dedup_photos, args=(self.folder, self.photos), daemon=True).start()
        self.host.state.update(camera='준비 중', audio='준비 중', led=True)

    @staticmethod
    def dedup_photos(folder, photos):
        dedup = PhotoDeduplicator(folder / 'duplicate-photos.jsonl', folder / 'analysis' / 'dedup')
        while True:
            path = photos.get()
            if path is None:
                return
            if path.exists():
                dedup.process(path)
                dedup.write_status(folder / 'photo-dedup.json')

    def event(self, kind, value, words):
        """Lock held. A status event from the C program about this recording."""
        state = self.host.state
        if kind in ('RECORDING', 'LEVEL', 'OVERRUN', 'SEGMENT'):
            if kind == 'RECORDING':
                self.status['microphone'] = value
            elif kind == 'LEVEL' and value.isdecimal():
                self.status['level'] = int(value)
            elif kind == 'OVERRUN' and value.isdecimal():
                self.status['overruns'] = int(value)
            elif kind == 'SEGMENT' and words[3:4] == ['0']:
                self.status['silent'] = self.status.get('silent', 0) + 1
            state['audio'] = self.audio_text()
        elif kind == 'PHOTO' and words and words[0].isdecimal():
            if self.photos:
                self.photos.put(self.folder / 'photos' / f'{int(words[0]):06}.jpg')
            if not state['camera'].startswith('정상'):
                state['camera'] = '정상'
        elif kind in ('AUDIO_ERROR', 'CAMERA_ERROR'):
            state['audio' if kind == 'AUDIO_ERROR' else 'camera'] = '오류: ' + capture_message(kind, value)

    def audio_text(self):
        d = self.status
        if 'microphone' not in d and 'level' not in d:  # a level means it records (followed after a restart)
            return '마이크 연결 중'
        text = f"녹음 중 (음량 {d.get('level', 0)}%"
        if d.get('overruns'):
            text += f", 끊김 {d['overruns']}회"
        if d.get('silent'):
            text += f", 조용한 구간 {d['silent']}개는 받아쓰지 않음"
        return text + ')'

    def stop(self):
        super().stop()
        try:
            self.host.capture.send('STOP')  # the C program writes its last files and says STOPPED
        except (RuntimeError, AttributeError):
            self.host.finish(self, False)

    def ended(self):
        if self.photos:
            self.photos.put(None)


class BrowserRecording(Recording):
    """Recording from the camera and microphone of the browser that started it (see BrowserCapture).
    The device button is locked meanwhile, so it cannot start a second recording."""
    kind = 'browser'

    def __init__(self, host, sid, folder, title):
        super().__init__(host, sid, folder, title)
        self.stopped = threading.Event()
        self.capture = None

    def begin(self):
        self.capture = BrowserCapture(self.folder)
        super().begin()
        self.host.state.update(camera='브라우저 연결 대기', audio='브라우저 연결 대기')
        self.host.set_led(True)
        self.host.lock_button(True)
        threading.Thread(target=self.watch, daemon=True).start()

    def usable(self):
        if self.phase != 'recording' or self.stopped.is_set():
            raise ValueError('녹화를 마무리하는 중입니다.')
        return self.capture

    def add_audio(self, pcm, level):
        self.usable().add_audio(pcm)
        with self.host.lock:
            if self.host.recording is self:
                self.host.state['audio'] = f'브라우저 마이크로 녹음 중, 음량 {level}%'

    def add_photo(self, jpeg):
        camera = self.usable().add_photo(jpeg)
        with self.host.lock:
            if self.host.recording is self:
                self.host.state['camera'] = camera

    def stop(self):
        super().stop()
        self.stopped.set()

    def watch(self):
        """Close it when it is stopped, or when the page has sent nothing for a long time."""
        warned = False
        while not self.stopped.wait(1):
            idle = self.capture.idle()
            if idle > 15 and not warned:
                warned = True
                with self.host.lock:
                    self.host.state['audio'] = '오류: 브라우저에서 녹음이 오지 않습니다. 녹화를 시작한 탭을 확인하세요.'
            elif idle <= 15:
                warned = False
            if idle > BROWSER_IDLE_LIMIT:
                break
        self.capture.finish()
        self.host.finish(self, self.stopped.is_set())

    def ended(self):
        self.host.lock_button(False)


class MockRecording(Recording):
    """Test mode (--mock): capture_worker in a separate process stands in for the devices."""
    kind = 'mock'

    def __init__(self, host, sid, folder, title):
        super().__init__(host, sid, folder, title)
        self.stopped, self.messages = mp.Event(), mp.Queue()
        self.process = None

    def begin(self):
        self.process = mp.Process(target=capture_worker, args=(str(self.folder), self.stopped, self.messages))
        self.process.start()
        super().begin()
        self.host.set_led(True)
        threading.Thread(target=self.watch, daemon=True).start()

    def stop(self):
        super().stop()
        self.stopped.set()

    def watch(self):
        while self.process.is_alive():
            try:
                kind, value = self.messages.get(timeout=0.3)
            except queue.Empty:
                continue
            with self.host.lock:
                if kind in ('camera', 'audio'):
                    self.host.state[kind] = value
        self.process.join()
        self.host.finish(self, self.stop_requested and self.process.exitcode == 0)
