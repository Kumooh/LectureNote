#!/usr/bin/env python3
"""Lecture capture: the web application. Recording itself is lecture_capture.c (see capture_bridge.py)."""
import argparse
import datetime
from contextlib import closing
import json
import multiprocessing as mp
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
import uuid
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from llama_api import key_optional
from model_download import (ModelDownload, WHISPER_NAME, WHISPER_URL, WHISPER_SHA256,
                            WHISPER_MODELS, WHISPER_BASE_URL,
                            VISION_NAME, VISION_PROJECTOR_NAME, VISION_BASE_URL,
                            VISION_SHA256, VISION_PROJECTOR_SHA256, LLM_MODELS, VLM_MODELS)
from generation_settings import DEFAULTS as GENERATION_DEFAULTS, validate as validate_generation
from capture_bridge import CaptureClient
from recordings import (SID_PATTERN, BrowserRecording, DeviceRecording, MockRecording,  # noqa: F401
                        capture_message, capture_state)
from summary import SummaryJobs, executable_blockers
from live_ai import LiveAI
from ocr import ocr_status

ROOT = Path(__file__).resolve().parent
DATA = Path(os.getenv('RASPI_DATA', ROOT / 'lectures')).resolve()
DATA.mkdir(parents=True, exist_ok=True)
DB = DATA / 'lectures.sqlite3'


INTERVAL_RANGE = (5, 300)


def valid_interval(value):
    return isinstance(value, int) and not isinstance(value, bool) and INTERVAL_RANGE[0] <= value <= INTERVAL_RANGE[1]


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


def db(sql, params=(), fetch=False):
    with closing(sqlite3.connect(DB, timeout=10)) as conn, conn:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(sql, params)
        return [dict(row) for row in cur.fetchall()] if fetch else None


class Manager:
    def __init__(self, mock, video_only=False):
        self.mock = mock
        self.video_only = video_only
        self.settings_path = DATA / 'settings.json'
        self.api_key_path = DATA / 'llama_api.key'
        self.settings = {'whisper': 'base', 'vision_mode': 'vlm', 'llm_backend': 'local', 'llama_api_url': 'https://api.llama.com/compat/v1', 'llama_api_model': 'Llama-4-Maverick-17B-128E-Instruct-FP8', 'vision_api_model': 'Llama-4-Maverick-17B-128E-Instruct-FP8', 'photo_interval': 10,
                         'llm_model': 'qwen3-1.7b', 'vlm_model': 'qwen3.5-0.8b'}
        self.settings['generation'] = dict(GENERATION_DEFAULTS)
        try:
            saved = json.loads(self.settings_path.read_text(encoding='utf-8'))
            try:
                self.settings['generation'] = validate_generation(saved.get('generation', {}))
            except ValueError:
                pass
            if saved.get('whisper') in WHISPER_MODELS:
                self.settings['whisper'] = saved['whisper']
            if saved.get('llm_model') in LLM_MODELS:
                self.settings['llm_model'] = saved['llm_model']
            if saved.get('vlm_model') in VLM_MODELS:
                self.settings['vlm_model'] = saved['vlm_model']
            if saved.get('vision_mode') in ('vlm', 'ocr', 'api'):
                self.settings['vision_mode'] = saved['vision_mode']
            if saved.get('llm_backend') in ('local', 'api'):
                self.settings['llm_backend'] = saved['llm_backend']
            if valid_interval(saved.get('photo_interval')):
                self.settings['photo_interval'] = int(saved['photo_interval'])
            for key in ('llama_api_url', 'llama_api_model', 'vision_api_model'):
                if isinstance(saved.get(key), str) and saved[key].strip():
                    self.settings[key] = saved[key].strip()
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        self.model = self.make_llm(self.settings['llm_model'], self.settings['llm_backend'] == 'local')
        self.whisper_model = self.make_whisper(self.settings['whisper'])
        self.vision_model, self.vision_projector = self.make_vlm(self.settings['vlm_model'], self.settings['vision_mode'] == 'vlm')
        self.lock = threading.RLock()
        self.recording = None  # the one Recording (recordings.py) in progress, if any
        self.live = None  # live notes: they may outlive the recording while they finish
        self.deleting = set()  # sessions whose files are being deleted
        self.video_starting = False  # a video job is being set up
        self.outbox = queue.Queue()  # LED/LOCK commands for the C program
        self.sender = threading.Thread(target=self.send_commands, name='capture-commands', daemon=True)
        self.sender.start()
        self.state = {'camera': '대기', 'audio': '대기', 'gpio': None, 'led': False}
        self.capture = None
        self.shutting_down = False
        self.uploads = DATA / 'uploads'
        self.uploads.mkdir(exist_ok=True)
        for leftover in self.uploads.glob('*'):
            leftover.unlink(missing_ok=True)  # an unfinished upload from a previous run
        db('CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL, started TEXT NOT NULL, ended TEXT, status TEXT NOT NULL)')
        self.reconcile_sessions()
        self.summaries = SummaryJobs(DATA, db, self.model, mock, ROOT, self.vision_model, self.vision_projector)
        self.ocr = ocr_status() if self.settings['vision_mode'] == 'ocr' else {'ready': False, 'detail': ''}
        if not mock and not video_only:
            self.connect_capture()

    def connect_capture(self):
        client = CaptureClient(ROOT, DATA, self.capture_event)
        try:
            client.start()
            self.capture = client
        except Exception as exc:
            self.state['gpio'] = 'C 녹화 프로그램을 시작하지 못했습니다: ' + str(exc)

    def reconcile_sessions(self):
        """Settle recordings a previous run left open, and list the lectures the button recorded while
        the application was not running: lecture_capture.c leaves capture-state.json in each."""
        known = {row['id']: row['status'] for row in db('SELECT id, status FROM sessions', fetch=True)}
        for sid, status in known.items():
            if status in ('녹화 중', '종료 중'):
                state = capture_state(DATA / sid)
                done = state.get('state') == 'done'
                db('UPDATE sessions SET status=?, ended=? WHERE id=?', ('완료' if done else '중단됨', state.get('ended') or now(), sid))
        for folder in DATA.iterdir():
            if folder.name in known or not SID_PATTERN.match(folder.name) or not folder.is_dir():
                continue
            state = capture_state(folder)
            if state:
                done = state.get('state') == 'done'
                db('INSERT INTO sessions VALUES (?, ?, ?, ?, ?)', (folder.name, '수업 (버튼 녹화)', state.get('started') or now(),
                                                                    state.get('ended') or now(), '완료' if done else '중단됨'))

    # Locking: self.lock guards only the in-memory state (the recording, the device status shown
    # on the page, the LED). Nothing slow happens while it is held: database reads and writes,
    # deleting folders and commands to the C program all run after it is released, so the page's
    # frequent status requests never wait behind them. While a recording exists, its database
    # row belongs to whoever is starting or finishing it; nothing else changes that row.

    @property
    def active(self):
        return self.recording.sid if self.recording else None

    def capture_event(self, kind, value):
        """An event from lecture_capture.c (on the capture client's reader thread).
        Whether a lecture is recorded is decided in C (is_running); this only follows it."""
        words = value.split()
        if kind == 'STARTED' and words:
            return self.follow(words[0])
        if kind == 'PONG' and words[:1] == ['recording'] and len(words) > 1:
            return self.follow(words[1])
        with self.lock:
            rec = self.recording if isinstance(self.recording, DeviceRecording) else None
            starting = rec if rec and rec.phase == 'starting' else None
            following = rec if rec and rec.phase == 'recording' else None
            browser = isinstance(self.recording, BrowserRecording)
            if kind == 'REFUSED' and starting and words[:1] == [starting.sid]:
                starting.fail('이미 녹화 중입니다.' if 'already recording' in value else 'C 녹화 프로그램이 녹화 시작을 거절했습니다: ' + value)
            elif kind in ('LOST', 'GPIO_ERROR'):
                self.state['gpio'] = value
                if kind == 'LOST' and starting:
                    starting.fail(value)
            elif kind == 'ERROR':
                self.state['gpio'] = 'C 녹화 프로그램: ' + value
            elif kind == 'CONNECTED' and self.state['gpio'] and 'C 녹화 프로그램' in self.state['gpio']:
                self.state['gpio'] = None
            elif following:
                following.event(kind, value, words)  # status: levels, photos, device errors
        if kind == 'PONG' and following:
            self.finish(following, True)  # PONG idle: its STOPPED was lost; it is over in C
        elif kind == 'STOPPED':
            if following and words[:1] == [following.sid]:
                self.finish(following, True)
            else:
                self.reconcile_sessions()  # one this application was not following
        elif kind == 'LOST' and following:
            self.finish(following, False)
        elif kind == 'CONNECTED' and browser:
            self.lock_button(True)  # a restarted C program forgot the lock

    def follow(self, sid):
        """Follow a recording the C program makes: the one this page asked for, one the button
        started, or one that went on while this application restarted."""
        if not SID_PATTERN.match(sid):
            return
        with self.lock:
            rec = self.recording
            if rec and rec.sid == sid and rec.phase != 'starting':
                return  # already followed
            if rec and rec.sid != sid:
                if not (isinstance(rec, DeviceRecording) and rec.phase == 'starting'):
                    return  # a browser recording runs: this one is listed when it stops
                rec.fail('이미 녹화 중입니다.')  # the button won the race with this page's start
                rec = None
            if rec is None:
                rec = DeviceRecording(self, sid, DATA / sid, '수업 (버튼 녹화)')
                self.recording = rec  # claimed; its row is written next, outside the lock
        if db('SELECT id FROM sessions WHERE id=?', (sid,), True):
            db("UPDATE sessions SET status='녹화 중', ended=NULL WHERE id=?", (sid,))
        else:
            db('INSERT INTO sessions VALUES (?, ?, ?, NULL, ?)', (sid, rec.title, capture_state(rec.folder).get('started') or now(), '녹화 중'))
        with self.lock:
            if self.recording is rec:
                rec.begin()
                self.start_live(rec.folder)
        rec.started.set()

    def start_live(self, folder):
        """Lock held. Live notes for the recording, unless the previous lecture's are still finishing."""
        if not (self.live and self.live.thread and self.live.thread.is_alive()):
            self.live = LiveAI(folder, DATA, ROOT, self.whisper_model, self.model, self.mock, api_config=self.api_config(), generation=dict(self.settings['generation']))
            self.live.start()

    def finish(self, rec, completed):
        """Close a recording that ended: stop its live notes, record how it ended, free the device."""
        with self.lock:
            if self.recording is not rec or rec.phase != 'recording':
                return
            rec.phase = 'finishing'
            live = self.live

        def work():
            if live:
                try:
                    live.stop()
                except RuntimeError as exc:
                    with self.lock:
                        self.state['audio'] = str(exc)
            db('UPDATE sessions SET status=?, ended=? WHERE id=?', ('완료' if completed else '중단됨', now(), rec.sid))
            with self.lock:
                if self.recording is rec:
                    self.recording = None
                    self.set_led(False)
                    if completed:
                        self.state.update(camera='대기', audio='대기')
            rec.ended()
        threading.Thread(target=work, daemon=True).start()

    def command(self, text):
        """A command for the C program whose answer nobody waits for (LED, LOCK): sent from its own
        thread, so a slow or full queue never holds up the caller or self.lock."""
        if self.capture:
            self.outbox.put(text)

    def send_commands(self):
        while True:
            text = self.outbox.get()
            if text is None:
                return
            try:
                if self.capture:
                    self.capture.send(text)
            except RuntimeError as exc:
                with self.lock:
                    self.state['gpio'] = str(exc)
            finally:
                self.outbox.task_done()

    def lock_button(self, locked):
        """While the page records from a browser, the device button must not start a second recording."""
        self.command('LOCK 1' if locked else 'LOCK 0')

    def make_llm(self, key, autostart=False):
        info = LLM_MODELS[key]
        return ModelDownload(DATA / 'models', mock=self.mock, name=info['name'], url=info['url'], sha256=info['sha256'],
                             autostart=autostart, family=info['family'])

    def make_vlm(self, key, autostart=False):
        info = VLM_MODELS[key]
        name, url, digest = info['projector']
        return (ModelDownload(DATA / 'models', mock=self.mock, name=info['name'], url=info['url'], sha256=info['sha256'],
                              autostart=autostart, family=info['family']),
                ModelDownload(DATA / 'models', mock=self.mock, name=name, url=url, sha256=digest,
                              autostart=autostart, family=info['family'], quantized=info.get('projector_q8_0')))

    def make_whisper(self, name):
        filename, digest = WHISPER_MODELS[name]
        return ModelDownload(DATA / 'models', mock=self.mock, name=filename,
                             url=WHISPER_BASE_URL + filename, sha256=digest)

    def set_settings(self, whisper, vision_mode, llm_backend=None, llama_api_url=None, llama_api_model=None, llama_api_key=None, clear_api_key=False, vision_api_model=None, generation=None, photo_interval=None, llm_model=None, vlm_model=None):
        with self.lock:
            if whisper not in WHISPER_MODELS or vision_mode not in ('vlm', 'ocr', 'api'):
                raise ValueError('모델 또는 분석 방식을 확인하세요.')
            llm_model = llm_model or self.settings['llm_model']
            vlm_model = vlm_model or self.settings['vlm_model']
            if llm_model not in LLM_MODELS or vlm_model not in VLM_MODELS:
                raise ValueError('로컬 모델을 확인하세요.')
            if self.active or self.summaries.current or (self.live and self.live.thread and self.live.thread.is_alive()):
                raise ValueError('녹화나 노트 작성이 끝난 뒤 설정을 바꾸세요.')
            if os.environ.get('WHISPER_MODEL') and whisper != self.settings['whisper']:
                raise ValueError('WHISPER_MODEL 환경 변수가 설정되어 있어 음성 모델을 변경할 수 없습니다.')
            backend = llm_backend or self.settings['llm_backend']
            url = (llama_api_url if llama_api_url is not None else self.settings['llama_api_url']).strip().rstrip('/')
            model = (llama_api_model if llama_api_model is not None else self.settings['llama_api_model']).strip()
            from llama_api import validate_config
            if backend not in ('local', 'api'):
                raise ValueError('요약 방식을 확인하세요.')
            vision_model = (vision_api_model if vision_api_model is not None else self.settings['vision_api_model']).strip()
            if backend == 'api':
                validate_config(url, model)
            if vision_mode == 'api':
                validate_config(url, vision_model)
            output_limits = validate_generation(generation if generation is not None else self.settings['generation'])
            if llama_api_key is not None and (not isinstance(llama_api_key, str) or len(llama_api_key) > 4096 or any(ord(c) < 33 or ord(c) > 126 for c in llama_api_key)):
                raise ValueError('API 키에는 공백이나 줄바꿈을 넣을 수 없습니다.')
            if not isinstance(clear_api_key, bool) or (clear_api_key and llama_api_key):
                raise ValueError('API 키 변경 또는 삭제 중 하나만 선택하세요.')
            if llama_api_key:
                temp_key = self.api_key_path.with_suffix('.key.tmp')
                fd = os.open(str(temp_key), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                try:
                    with os.fdopen(fd, 'w', encoding='utf-8') as f:
                        f.write(llama_api_key)
                    os.chmod(temp_key, 0o600)
                    temp_key.replace(self.api_key_path)
                finally:
                    temp_key.unlink(missing_ok=True)
            elif clear_api_key:
                self.api_key_path.unlink(missing_ok=True)
            interval = self.settings['photo_interval'] if photo_interval is None else photo_interval
            if not valid_interval(interval):
                raise ValueError(f'사진 간격은 {INTERVAL_RANGE[0]}~{INTERVAL_RANGE[1]}초 사이의 정수로 입력하세요.')
            updated = {'whisper': whisper, 'vision_mode': vision_mode, 'llm_backend': backend, 'llama_api_url': url, 'llama_api_model': model, 'vision_api_model': vision_model, 'generation': output_limits, 'photo_interval': int(interval), 'llm_model': llm_model, 'vlm_model': vlm_model}
            temp = self.settings_path.with_suffix('.tmp')
            temp.write_text(json.dumps(updated, ensure_ascii=False), encoding='utf-8')
            temp.replace(self.settings_path)
            if whisper != self.settings['whisper']:
                self.whisper_model = self.make_whisper(whisper)
            if llm_model != self.settings['llm_model']:
                self.model = self.summaries.model = self.make_llm(llm_model)
            if vlm_model != self.settings['vlm_model']:
                self.vision_model, self.vision_projector = self.make_vlm(vlm_model)
                self.summaries.vision_model, self.summaries.vision_projector = self.vision_model, self.vision_projector
            self.settings = updated
            if backend == 'local' and not self.mock:
                self.model.start()
            if vision_mode == 'vlm' and not self.mock:
                self.vision_model.start()
                self.vision_projector.start()
            self.ocr = ocr_status() if vision_mode == 'ocr' else {'ready': False, 'detail': ''}

    def set_led(self, on):
        self.state['led'] = on
        self.command('LED 1' if on else 'LED 0')  # a device recording lights it in the C program itself

    def start(self, title, source=None):
        browser = self.video_only or source == 'browser'
        device = not browser and not self.mock
        with self.lock:
            if self.recording:
                raise ValueError('이미 녹화 중입니다.')
            if self.summaries.current or self.video_starting:
                raise ValueError('강의 노트를 만드는 중입니다. 끝난 뒤 녹화를 시작하세요.')
            if self.live and self.live.thread and self.live.thread.is_alive():
                raise ValueError('앞 강의의 중간 요약 작업을 마무리하는 중입니다. 잠시 후 다시 시도하세요.')
            if device and not self.capture:
                self.connect_capture()  # retry after the user installed libasound2-dev, WiringPi or gcc
            if device and not (self.capture and self.capture.connected):
                raise ValueError(self.state['gpio'] or 'C 녹화 프로그램이 실행 중이 아닙니다.')
            title = title.strip()[:100] or '수업'
            sid = datetime.datetime.now().strftime('%Y%m%d_%H%M%S_') + uuid.uuid4().hex[:8]
            folder = DATA / sid
            folder.mkdir()
            interval = self.settings['photo_interval']
            (folder / 'capture.json').write_text(json.dumps({'photo_interval': interval, 'source': 'browser' if browser else 'device'}), encoding='utf-8')
            kind = DeviceRecording if device else BrowserRecording if browser else MockRecording
            rec = self.recording = kind(self, sid, folder, title)  # 'starting': no other start gets in
        if device:  # the C program decides; follow() makes it a recording when it says STARTED
            try:
                self.capture.send(f'START {sid} {interval}')
            except RuntimeError:
                rec.fail('C 녹화 프로그램에 녹화 시작을 전달하지 못했습니다.')
            rec.started.wait(5)
            with self.lock:
                if rec.phase == 'recording':
                    return sid
                if self.recording is rec:
                    self.recording = None
            if not any(p.name != 'capture.json' for p in folder.iterdir()):
                shutil.rmtree(folder, ignore_errors=True)
            raise ValueError(rec.error or 'C 녹화 프로그램이 녹화를 시작하지 않았습니다.')
        db('INSERT INTO sessions VALUES (?, ?, ?, NULL, ?)', (sid, title, now(), '녹화 중'))
        try:
            with self.lock:
                rec.begin()
                self.start_live(folder)
        except Exception:
            with self.lock:
                self.recording = None
            db('UPDATE sessions SET status=?, ended=? WHERE id=?', ('시작 실패', now(), sid))
            raise
        return sid

    def browser_recording(self, sid):
        with self.lock:
            rec = self.recording
        if not isinstance(rec, BrowserRecording) or rec.sid != sid:
            raise ValueError('브라우저로 녹화 중인 수업이 아닙니다.')
        return rec

    def browser_audio(self, sid, pcm, level):
        self.browser_recording(sid).add_audio(pcm, level)

    def browser_photo(self, sid, jpeg):
        self.browser_recording(sid).add_photo(jpeg)

    def end(self):
        with self.lock:
            rec = self.recording
            if not rec or rec.phase == 'starting':
                raise ValueError('녹화 중이 아닙니다.' if not rec else '녹화를 시작하는 중입니다. 잠시 후 다시 시도하세요.')
            if rec.phase == 'finishing' or rec.stop_requested:
                return
        if rec.kind != 'device':
            db('UPDATE sessions SET status=? WHERE id=?', ('종료 중', rec.sid))
        rec.stop()

    def api_key(self):
        try:
            key = self.api_key_path.read_text(encoding='utf-8').strip()
        except (OSError, UnicodeError):
            key = ''
        return key or os.environ.get('LLAMA_API_KEY', '')

    def vision_api_config(self):
        if self.settings['vision_mode'] != 'api':
            return None
        return {'url': self.settings['llama_api_url'], 'model': self.settings['vision_api_model'], 'key': self.api_key()}

    def api_config(self):
        if self.settings['llm_backend'] != 'api':
            return None
        return {'url': self.settings['llama_api_url'], 'model': self.settings['llama_api_model'], 'key': self.api_key()}

    def delete_session(self, sid):
        if not isinstance(sid, str) or not re.fullmatch(r'\d{8}_\d{6}_[0-9a-f]{8}', sid):
            raise ValueError('강의를 선택하세요.')
        if not db('SELECT status FROM sessions WHERE id=?', (sid,), True):
            raise ValueError('강의를 찾을 수 없습니다.')
        folder = DATA / sid
        with self.lock:
            if sid == self.active or sid == self.summaries.current or sid in self.deleting:
                raise ValueError('녹화나 노트 작성이 끝난 뒤 삭제하세요.')
            if self.live and self.live.thread and self.live.thread.is_alive() and Path(self.live.folder) == folder:
                raise ValueError('중간 요약 작업이 끝난 뒤 삭제하세요.')
            self.deleting.add(sid)  # summarize refuses it while the files go
        try:
            if folder.is_symlink() or folder.resolve().parent != DATA.resolve():
                raise ValueError('수업 폴더 경로를 확인할 수 없습니다.')
            if folder.exists():
                if not folder.is_dir():
                    raise ValueError('수업 폴더를 확인할 수 없습니다.')
                shutil.rmtree(folder)
            with closing(sqlite3.connect(DB, timeout=10)) as conn, conn:
                conn.execute('DELETE FROM summary_jobs WHERE session_id=?', (sid,))
                conn.execute('DELETE FROM sessions WHERE id=?', (sid,))
        finally:
            with self.lock:
                self.deleting.discard(sid)

    def summarize(self, sid):
        rows = db('SELECT status FROM sessions WHERE id=?', (sid,), True)
        if not rows or rows[0]['status'] not in ('완료', '중단됨'):
            raise ValueError('녹화가 끝난 강의를 선택하세요.')
        with self.lock:
            if self.active:
                raise ValueError('녹화를 끝낸 뒤 강의 노트를 만드세요.')
            if sid in self.deleting:
                raise ValueError('삭제 중인 강의입니다.')
            if self.live and self.live.thread and self.live.thread.is_alive():
                raise ValueError('실시간 AI가 종료되는 중입니다. 잠시 후 다시 시도하세요.')
            if not os.environ.get('WHISPER_MODEL') and self.whisper_model.status()['status'] != '준비됨':
                raise ValueError('음성 인식 모델이 아직 준비되지 않았습니다.')
            folder = DATA / sid
            video = (folder / 'source.video').is_file()
            self.summaries.start(sid, video=video, vision_mode=self.settings['vision_mode'], whisper_path=self.whisper_model.path, api_config=self.api_config(), vision_api_config=self.vision_api_config(), generation=dict(self.settings['generation']))

    def video_blockers(self):
        blockers = []
        if self.mock:
            blockers.append('테스트 모드(--mock)로 실행 중입니다. --mock 없이 다시 실행하세요.')
        if self.active:
            blockers.append('녹화를 먼저 끝내세요.')
        if self.summaries.current:
            blockers.append('다른 강의의 노트를 만드는 중입니다. 끝난 뒤 다시 시도하세요.')
        if self.live and self.live.thread and self.live.thread.is_alive():
            blockers.append('실시간 분석이 종료되는 중입니다. 잠시 후 다시 시도하세요.')
        def check_model(label, model):
            info = model.status()
            state = info['status']
            if state == '준비됨':
                return
            if state in ('확인 중', '파일 확인 중', '다운로드 중', '대기'):
                done, total = info.get('downloaded') or 0, info.get('total')
                amount = f' {min(99, int(done * 100 / total))}%' if total else ''
                verb = '내려받는 중' if state == '다운로드 중' else '파일을 검사하는 중'
                blockers.append(f'{label}: {verb}{amount}')
            else:
                detail = info.get('error') or state
                blockers.append(f'{label}: {detail}. 설정 화면에서 해당 모델의 다시 받기를 누르세요.')
        if not self.mock:
            blockers.extend(executable_blockers(ROOT, self.settings['llm_backend'] == 'local' or self.settings['vision_mode'] == 'vlm'))
        if self.settings['llm_backend'] == 'local':
            check_model('노트 작성 모델', self.model)
        if (self.settings['llm_backend'] == 'api' or self.settings['vision_mode'] == 'api') and not self.api_key() and not key_optional(self.settings['llama_api_url']):
            blockers.append('설정에서 API 키를 입력하세요.')
        custom_whisper = os.environ.get('WHISPER_MODEL')
        if custom_whisper:
            if not Path(custom_whisper).is_file():
                blockers.append('WHISPER_MODEL에 지정한 음성 모델 파일을 찾을 수 없습니다.')
        else:
            check_model('음성 인식 모델', self.whisper_model)
        if self.settings['vision_mode'] == 'vlm':
            check_model('판서 분석 모델', self.vision_model)
            check_model('이미지 인코더', self.vision_projector)
        elif self.settings['vision_mode'] == 'ocr' and not self.ocr['ready']:
            blockers.append('OCR: ' + self.ocr['detail'])
        return blockers

    def save_upload(self, temporary, name):
        """Keep an uploaded video until the user picks settings; only the newest upload is kept."""
        with self.lock:
            for old in self.uploads.glob('*'):
                old.unlink(missing_ok=True)
            upload_id = uuid.uuid4().hex
            temporary.replace(self.uploads / (upload_id + '.video'))
            (self.uploads / (upload_id + '.json')).write_text(json.dumps({'name': name}, ensure_ascii=False), encoding='utf-8')
            return upload_id

    @staticmethod
    def video_duration(path):
        """Length of a video in seconds by ffprobe, or None when it cannot be read."""
        ffmpeg = shutil.which('ffmpeg')
        ffprobe = shutil.which('ffprobe') or (ffmpeg and str(Path(ffmpeg).with_name(Path(ffmpeg).name.replace('ffmpeg', 'ffprobe'))))
        if not ffprobe or not Path(ffprobe).is_file() and not shutil.which(ffprobe):
            return None
        try:
            out = subprocess.run([ffprobe, '-v', 'error', '-show_entries', 'format=duration', '-of', 'default=nw=1:nk=1', str(path)],
                                 capture_output=True, text=True, timeout=30,
                                 creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            seconds = float(out.stdout.strip())
            return round(seconds, 1) if seconds > 0 else None
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def upload_path(self, upload_id):
        if not isinstance(upload_id, str) or not re.fullmatch(r'[0-9a-f]{32}', upload_id) or not (self.uploads / (upload_id + '.video')).is_file():
            raise ValueError('업로드한 영상을 찾을 수 없습니다. 영상을 다시 선택하세요.')
        return self.uploads / (upload_id + '.video')

    def start_video(self, upload_id):
        upload = self.upload_path(upload_id)
        if self.settings['vision_mode'] == 'ocr':
            self.ocr = ocr_status()
        blockers = self.video_blockers()  # files and models: checked before taking the lock
        if blockers:
            raise ValueError(' / '.join(blockers))
        with self.lock:
            if self.active or self.video_starting:
                raise ValueError('녹화를 먼저 끝내세요.' if self.active else '영상 작업을 시작하는 중입니다.')
            self.video_starting = True  # no recording starts until the job owns the summarizer
        try:
            try:
                name = json.loads(upload.with_suffix('.json').read_text(encoding='utf-8'))['name']
            except (OSError, ValueError, KeyError, TypeError):
                name = ''
            title = ('영상: ' + Path(name).stem)[:100] if isinstance(name, str) and Path(name).stem else '영상 테스트'
            sid = datetime.datetime.now().strftime('%Y%m%d_%H%M%S_') + uuid.uuid4().hex[:8]
            folder = DATA / sid
            folder.mkdir()
            upload.replace(folder / 'source.video')
            db('INSERT INTO sessions VALUES (?, ?, ?, ?, ?)', (sid, title, now(), now(), '완료'))
            try:
                self.summaries.start(sid, video=True, vision_mode=self.settings['vision_mode'], whisper_path=self.whisper_model.path, api_config=self.api_config(), vision_api_config=self.vision_api_config(), generation=dict(self.settings['generation']), frame_interval=self.settings['photo_interval'])
            except Exception:
                # Give the upload back so the user can fix the settings and start again.
                (folder / 'source.video').replace(upload)
                shutil.rmtree(folder, ignore_errors=True)
                db('DELETE FROM sessions WHERE id=?', (sid,))
                raise
            upload.with_suffix('.json').unlink(missing_ok=True)
            return sid
        finally:
            with self.lock:
                self.video_starting = False

    def job(self):
        """Small, frequently polled snapshot for the progress screens."""
        with self.lock:
            rec, devices, live = self.recording, dict(self.state), self.live
            sid = rec.sid if rec else None
            browser = rec is not None and rec.kind == 'browser'
        active = None
        if sid:
            rows = db('SELECT id, title, started, status FROM sessions WHERE id=?', (sid,), True)
            active = rows[0] if rows else None
        if active:
            active['capture'] = 'browser' if browser else 'device'
        return {'active': active, 'devices': devices, 'live_ai': live.status() if live else None,
                'summary': self.summaries.snapshot(), 'summary_running': self.summaries.current}

    def status(self):
        with self.lock:
            active, devices, live = self.active, dict(self.state), self.live
            settings = {**self.settings, 'generation': dict(self.settings['generation'])}
        blockers = self.video_blockers()  # reads files and model states: not under the lock
        return {'active': active, 'devices': devices, 'live_ai': live.status() if live else None, 'mock': self.mock, 'video_only': self.video_only, 'capture': 'browser' if self.video_only else 'device', 'settings': settings, 'llama_api_key_configured': bool(self.api_key()), 'llama_api_key_needed': not key_optional(settings['llama_api_url']), 'llama_api_key_saved': self.api_key_path.is_file(), 'video_blockers': blockers, 'ocr': dict(self.ocr), 'model': self.model.status(), 'whisper_model': self.whisper_model.status(), 'vision_model': self.vision_model.status(), 'vision_projector': self.vision_projector.status(),
                'llm_models': [{'id': k, 'label': v['label'], 'size': v['size']} for k, v in LLM_MODELS.items()],
                'vlm_models': [{'id': k, 'label': v['label'], 'size': v['size']} for k, v in VLM_MODELS.items()],
                'custom_whisper_model': bool(os.environ.get('WHISPER_MODEL')),
                'sessions': db('SELECT sessions.*, summary_jobs.status AS summary_status, summary_jobs.detail AS summary_detail FROM sessions LEFT JOIN summary_jobs ON sessions.id=summary_jobs.session_id ORDER BY sessions.started DESC, sessions.rowid DESC LIMIT 100', fetch=True)}

    def close(self):
        with self.lock:
            self.shutting_down = True
        self.summaries.close()
        with self.lock:
            rec = self.recording
        if rec and rec.kind == 'device' and self.capture.mode == 'service':
            if self.live:  # lecture-capture.service keeps recording; the next run follows it again
                self.live.stop()
        elif rec:
            try:
                self.end()  # browser, test mode, or this run's own copy of the C program
            except ValueError:
                pass
            deadline = time.monotonic() + 60
            while self.recording and time.monotonic() < deadline:
                time.sleep(0.1)
        elif self.live and self.live.thread and self.live.thread.is_alive():
            self.live.stop()
        self.outbox.put(None)  # what is queued (LED off, unlock) goes out first
        self.sender.join(timeout=3)
        if self.capture:
            self.capture.close()


class Handler(BaseHTTPRequestHandler):
    def send_bytes(self, status, payload, mime):
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(payload)

    def json(self, status, value):
        self.send_bytes(status, json.dumps(value, ensure_ascii=False).encode(), 'application/json; charset=utf-8')

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == '/':
            return self.send_bytes(200, (ROOT / 'lecture.html').read_bytes(), 'text/html; charset=utf-8')
        if path in ('/assets/markdown-it.min.js', '/assets/purify.min.js', '/assets/still-tokens.css',
                    '/assets/katex.min.css', '/assets/katex.min.js', '/assets/markdown-it-texmath.js'):
            mime = 'text/css; charset=utf-8' if path.endswith('.css') else 'text/javascript; charset=utf-8'
            return self.send_bytes(200, (ROOT / 'web_vendor' / Path(path).name).read_bytes(), mime)
        match = re.fullmatch(r'/assets/fonts/((?:KaTeX_[A-Za-z0-9-]+|HostGrotesk-latin|AtkinsonHyperlegibleMono-latin)\.(woff2|woff|ttf))', path)
        if match:
            font = ROOT / 'web_vendor' / 'fonts' / match.group(1)
            if font.is_file():
                mime = {'woff2':'font/woff2', 'woff':'font/woff', 'ttf':'font/ttf'}[match.group(2)]
                return self.send_bytes(200, font.read_bytes(), mime)
        if path == '/api/status':
            return self.json(200, self.server.manager.status())
        if path == '/api/job':
            return self.json(200, self.server.manager.job())
        parts = [unquote(p) for p in path.split('/') if p]
        if len(parts) >= 3 and parts[:2] == ['api', 'sessions']:
            sid = parts[2]
            if not db('SELECT id FROM sessions WHERE id=?', (sid,), True):
                return self.send_error(404)
            if len(parts) == 3:
                folder = DATA / sid
                result = {k: sorted((p.name for p in (folder / k).glob('*.' + ext)), reverse=True) for k, ext in [('photos', 'jpg'), ('audio', 'wav')]}
                for name in ('transcript', 'summary', 'vision'):
                    file = folder / 'analysis' / (name + '.txt')
                    result[name] = file.read_text(encoding='utf-8') if file.is_file() else None
                live = folder / 'analysis' / 'live_summaries'
                result['live_summaries'] = []
                for file in sorted(live.glob('*.json')):
                    try:
                        result['live_summaries'].append(json.loads(file.read_text(encoding='utf-8')))
                    except (OSError, ValueError):
                        continue
                metadata = folder / 'photo-dedup.json'
                result['photo_dedup'] = json.loads(metadata.read_text(encoding='utf-8')) if metadata.is_file() else None
                return self.json(200, result)
            if len(parts) == 4 and parts[3] == 'dedup':  # how each photo was sorted, for the progress screen
                decisions = {}  # a later record for a photo (replaced by a later one, held) supersedes the first
                file = DATA / sid / 'analysis' / 'dedup' / 'decisions.jsonl'
                if file.is_file():
                    for line in file.read_text(encoding='utf-8').splitlines():
                        try:
                            item = json.loads(line)
                            decisions[item['file']] = item
                        except (ValueError, KeyError, TypeError):
                            continue
                return self.json(200, {'decisions': list(decisions.values())})
            if len(parts) == 5 and parts[3] == 'dedup':
                name = parts[4]
                file = DATA / sid / 'analysis' / 'dedup' / name
                if Path(name).name == name and name.endswith('.jpg') and file.is_file():
                    return self.send_bytes(200, file.read_bytes(), 'image/jpeg')
            if len(parts) == 5 and parts[3] in ('photos', 'audio'):
                name = parts[4]
                ext = '.jpg' if parts[3] == 'photos' else '.wav'
                if Path(name).name == name and name.endswith(ext):
                    file = DATA / sid / parts[3] / name
                    if file.is_file():
                        return self.send_bytes(200, file.read_bytes(), 'image/jpeg' if ext == '.jpg' else 'audio/wav')
        self.send_error(404)

    def do_POST(self):
        origin = self.headers.get('Origin')
        if origin and origin not in ('http://' + self.headers.get('Host', ''), 'https://' + self.headers.get('Host', '')):
            return self.json(403, {'error': '잘못된 요청 출처'})
        if self.path == '/api/video':
            return self.upload_video()
        if self.path in ('/api/capture/audio', '/api/capture/photo'):
            return self.capture_upload()
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 8192 or self.headers.get_content_type() != 'application/json':
                raise ValueError('JSON 요청이 필요합니다.')
            body = json.loads(self.rfile.read(size))
            if self.path == '/api/start':
                title = body.get('title', '수업')
                if not isinstance(title, str):
                    raise ValueError('수업 이름이 올바르지 않습니다.')
                source = body.get('source')
                if source not in (None, 'device', 'browser'):
                    raise ValueError('녹화 방식이 올바르지 않습니다.')
                self.server.manager.start(title, source)
            elif self.path == '/api/stop':
                self.server.manager.end()
            elif self.path == '/api/model/retry':
                if self.server.manager.mock:
                    raise ValueError('테스트 모드에서는 다운로드하지 않습니다.')
                self.server.manager.model.start()
            elif self.path == '/api/settings':
                self.server.manager.set_settings(body.get('whisper'), body.get('vision_mode'), body.get('llm_backend'), body.get('llama_api_url'), body.get('llama_api_model'), body.get('llama_api_key'), body.get('clear_api_key', False), body.get('vision_api_model'), body.get('generation'), body.get('photo_interval'), body.get('llm_model'), body.get('vlm_model'))
            elif self.path == '/api/whisper-model/retry':
                if self.server.manager.mock:
                    raise ValueError('테스트 모드에서는 다운로드하지 않습니다.')
                self.server.manager.whisper_model.start()
            elif self.path in ('/api/vision-model/retry', '/api/vision-projector/retry'):
                if self.server.manager.mock:
                    raise ValueError('테스트 모드에서는 다운로드하지 않습니다.')
                target = self.server.manager.vision_model if self.path == '/api/vision-model/retry' else self.server.manager.vision_projector
                target.start()
            elif self.path == '/api/session/delete':
                self.server.manager.delete_session(body.get('session_id'))
            elif self.path == '/api/video/start':
                sid = self.server.manager.start_video(body.get('upload_id'))
                return self.json(200, {'session_id': sid})
            elif self.path == '/api/summary/cancel':
                self.server.manager.summaries.cancel_current()
            elif self.path == '/api/summarize':
                sid = body.get('session_id')
                if not isinstance(sid, str):
                    raise ValueError('강의를 선택하세요.')
                self.server.manager.summarize(sid)
            else:
                return self.send_error(404)
            self.json(200, self.server.manager.status())
        except (ValueError, TypeError, AttributeError, OSError) as e:
            self.json(400, {'error': str(e)})

    def capture_upload(self):
        """A piece of a browser recording: raw 16 kHz mono PCM, or one JPEG frame."""
        try:
            photo = self.path == '/api/capture/photo'
            kind = self.headers.get_content_type()
            if kind != ('image/jpeg' if photo else 'application/octet-stream'):
                raise ValueError('녹화 데이터 형식이 올바르지 않습니다.')
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= (12 if photo else 2) * 1024 * 1024:
                raise ValueError('녹화 데이터 크기가 올바르지 않습니다.')
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError('녹화 데이터가 중간에 끊겼습니다.')
            sid = self.headers.get('X-Session', '')
            if photo:
                self.server.manager.browser_photo(sid, data)
            else:
                level = self.headers.get('X-Level', '0')
                self.server.manager.browser_audio(sid, data, min(100, int(level)) if level.isdecimal() else 0)
            self.json(200, {'ok': True})
        except (ValueError, OSError) as exc:
            self.close_connection = True
            self.json(400, {'error': str(exc)})

    def upload_video(self):
        temporary = None
        try:
            if self.headers.get_content_type() != 'application/octet-stream':
                raise ValueError('영상 파일을 선택하세요.')
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 1024 * 1024 * 1024:
                raise ValueError('영상 파일은 1GB 이하로 선택하세요.')
            with tempfile.NamedTemporaryFile(dir=DATA, prefix='upload-', suffix='.part', delete=False) as file:
                temporary = Path(file.name)
                remaining = size
                while remaining:
                    block = self.rfile.read(min(1024 * 1024, remaining))
                    if not block:
                        raise ValueError('영상 업로드가 중단되었습니다.')
                    file.write(block)
                    remaining -= len(block)
            name = unquote(self.headers.get('X-File-Name', ''))[:200]
            upload_id = self.server.manager.save_upload(temporary, name)
            duration = self.server.manager.video_duration(self.server.manager.upload_path(upload_id))
            self.json(200, {'upload_id': upload_id, 'size': size, 'duration': duration})
        except (ValueError, OSError) as exc:
            self.close_connection = True
            if temporary and temporary.exists():
                temporary.unlink()
            self.json(400, {'error': str(exc)})


def main():
    parser = argparse.ArgumentParser()
    # On the Raspberry Pi the page is opened from a phone or laptop, so it listens on every address;
    # a Windows test run stays on this computer.
    parser.add_argument('--host', default='127.0.0.1' if os.name == 'nt' else '0.0.0.0')
    parser.add_argument('--port', default=8080, type=int)
    parser.add_argument('--mock', action='store_true')
    parser.add_argument('--video-only', action='store_true', help='GPIO 없이 영상 테스트만 사용')
    args = parser.parse_args()
    manager = Manager(args.mock, args.video_only or (os.name == 'nt' and not args.mock))
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.manager = manager

    def stop(*_):  # systemd stops the service with SIGTERM: finish the recording like Ctrl+C
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    if args.host == '0.0.0.0':
        try:
            addresses = subprocess.run(['hostname', '-I'], capture_output=True, text=True, timeout=5).stdout.split()
        except (OSError, subprocess.SubprocessError):
            addresses = []
        for address in ['127.0.0.1'] + [a for a in addresses if '.' in a]:
            print(f'http://{address}:{args.port}', flush=True)
    else:
        print(f'http://{args.host}:{args.port}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        manager.close()
        server.server_close()


if __name__ == '__main__':
    mp.freeze_support()
    main()
