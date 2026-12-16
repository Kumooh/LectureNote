"""Python client of the C recording core (lecture_capture.c).

The C program owns the button, the LED, the microphone and the camera and writes every
recording file itself. This side only sends commands (START/STOP/LED) and turns its events into
the application's status. It first looks for the copy run by lecture-capture.service, which keeps
recording when the web application stops or restarts; without the service it starts its own copy
as a child process, which stops with the application.

Run as `python3 capture_bridge.py --serve DATA` (what the service does) to build the C program
when its source is newer and replace this process with it.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from c_build import build_c_program
from posix_mq import MessageQueue, QueuePair, parse_event

MESSAGE_SIZE = 256
_PREFIX = os.environ.get('CAPTURE_QUEUE_PREFIX') or 'lecture-capture'
SERVICE_QUEUES = (f'/{_PREFIX}-cmd', f'/{_PREFIX}-evt')
PING_EVERY = 2.0
LOST_AFTER = 8.0


def capture_executable(project, data):
    configured = os.environ.get('LECTURE_CAPTURE_BINARY')
    if configured:
        if not Path(configured).is_file():
            raise RuntimeError('LECTURE_CAPTURE_BINARY에 지정한 C 녹화 프로그램을 찾을 수 없습니다.')
        return Path(configured)
    return build_c_program(Path(project) / 'lecture_capture.c', Path(data) / 'bin' / 'lecture-capture',
                           ['-lasound', '-lwiringPi', '-lrt', '-lpthread', '-lm'],
                           failure='C 녹화 프로그램 빌드 실패. libasound2-dev와 Raspberry Pi 5용 WiringPi 설치를 확인하세요')


class CaptureClient:
    """Connection to lecture-capture. on_event(kind, value) runs on the reader thread;
    kind 'LOST' means the C program stopped answering, 'CONNECTED' that it answers again."""

    def __init__(self, project, data, on_event, command=None, service_queues=SERVICE_QUEUES):
        self.project, self.data = Path(project), Path(data)
        self.on_event = on_event
        self.command = command
        self.service_queues = service_queues
        self.mode = None          # 'service' or 'child'
        self.process = self.queues = self.log = self.reader = None
        self.commands = self.events = None
        self.closing = threading.Event()
        self.write_lock = threading.Lock()
        self.connected = False
        self.last_heard = 0.0

    # --- connecting ---
    def attach_service(self):
        """Open the service's queues and check that it answers. True when it does."""
        if not self.service_queues:
            return False
        try:
            commands, events = (MessageQueue.open(name) for name in self.service_queues)
        except OSError:
            return False
        while events.receive(0) is not None:
            pass  # what it said while nobody listened is out of date; PONG says where it is
        try:
            commands.send(b'PING', timeout=1)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                item = events.receive(deadline - time.monotonic())
                if item and parse_event(item[0])[0] == 'PONG':
                    self.commands, self.events, self.mode = commands, events, 'service'
                    self.connected, self.last_heard = True, time.monotonic()
                    self.dispatch(*parse_event(item[0]))
                    return True
        except (OSError, TimeoutError):
            pass
        commands.close()
        events.close()
        return False

    def spawn_child(self):
        command = self.command or [str(capture_executable(self.project, self.data))]
        self.queues = QueuePair('lecture-capture', MESSAGE_SIZE)
        try:
            self.log = tempfile.TemporaryFile()
            self.process = subprocess.Popen([*command, '--data', str(self.data), *self.queues.arguments()],
                                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self.log)
        except Exception:
            self.queues.close()
            raise
        self.commands, self.events, self.mode = self.queues.commands, self.queues.events, 'child'
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            item = self.events.receive(0.2)
            if item:
                kind, value = parse_event(item[0])
                if kind == 'READY':
                    self.queues.unlink()  # both queues are open in the C program now
                    self.connected, self.last_heard = True, time.monotonic()
                    self.send('PING')
                    return
                self.dispatch(kind, value)
            elif self.process.poll() is not None:
                break
        detail = self.stderr_text()
        self.stop_child()
        self.process = self.queues = self.log = None
        raise RuntimeError('C 녹화 프로그램이 시작되지 않았습니다.' + (f' 상세: {detail}' if detail else ''))

    def start(self, wait=10):
        """Attach to the service; without one, run a child copy. A copy that finds the data folder
        locked means the service is there but still starting (its queues are not made yet): wait for it."""
        deadline = time.monotonic() + wait
        while not self.attach_service():
            try:
                self.spawn_child()
                break
            except RuntimeError as exc:
                if 'already running' not in str(exc) or time.monotonic() > deadline:
                    raise
                time.sleep(0.5)
        self.reader = threading.Thread(target=self.read_events, daemon=True)
        self.reader.start()

    # --- running ---
    def dispatch(self, kind, value):
        try:
            self.on_event(kind, value)
        except Exception as exc:  # a bug in the handler must not stop the reader
            print(f'capture event {kind} failed: {exc}', file=sys.stderr)

    def read_events(self):
        last_ping = time.monotonic()
        while not self.closing.is_set():
            now = time.monotonic()
            if now - last_ping >= PING_EVERY:
                last_ping = now
                try:
                    self.send('PING')
                except RuntimeError:
                    pass
            if self.connected and now - self.last_heard > LOST_AFTER:
                self.connected = False
                self.dispatch('LOST', 'C 녹화 프로그램이 응답하지 않습니다.')
            if self.mode == 'child' and self.process.poll() is not None:
                self.drain()
                if not self.closing.is_set():
                    self.connected = False
                    detail = self.stderr_text()
                    self.dispatch('LOST', 'C 녹화 프로그램이 종료되었습니다.' + (f' 상세: {detail}' if detail else ''))
                return
            if self.mode == 'service' and not self.connected and now - self.last_heard > LOST_AFTER:
                self.reattach()  # the service restarted and made new queues
                continue
            try:
                item = self.events.receive(0.5)
            except OSError:
                item = None
                self.closing.wait(0.5)
            if item:
                self.heard(*parse_event(item[0]))

    def heard(self, kind, value):
        self.last_heard = time.monotonic()
        if not self.connected:
            self.connected = True
            self.dispatch('CONNECTED', '')
        self.dispatch(kind, value)

    def drain(self):
        while True:
            try:
                item = self.events.receive(0)
            except OSError:
                return
            if item is None:
                return
            self.heard(*parse_event(item[0]))

    def reattach(self):
        old = self.commands, self.events
        if self.attach_service():
            for queue in old:
                queue.close()
            self.dispatch('CONNECTED', '')
        else:
            self.commands, self.events = old
            self.last_heard = time.monotonic() - LOST_AFTER + 2  # look again in two seconds

    def send(self, text):
        with self.write_lock:
            if self.mode == 'child' and (not self.process or self.process.poll() is not None):
                raise RuntimeError('C 녹화 프로그램이 실행 중이 아닙니다.')
            try:
                self.commands.send(text.encode(), timeout=1)
            except (OSError, TimeoutError, ValueError, AttributeError):
                raise RuntimeError('C 녹화 프로그램에 명령을 전달하지 못했습니다.') from None

    def stderr_text(self):
        try:
            self.log.seek(0)
            return self.log.read().decode('utf-8', errors='replace').strip()[-700:]
        except (OSError, ValueError, AttributeError):
            return ''

    # --- stopping ---
    def stop_child(self):
        process = self.process
        if process:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        if self.queues:
            self.queues.close()
        if self.log:
            self.log.close()

    def close(self):
        """Disconnect. A child copy is told to quit (it keeps what it recorded); the service copy
        keeps running, and keeps recording if it is."""
        self.closing.set()
        if self.mode == 'child':
            try:
                self.send('QUIT')
            except RuntimeError:
                pass
        if self.reader and self.reader is not threading.current_thread():
            self.reader.join(timeout=3)
        if self.mode == 'child':
            self.stop_child()
        elif self.mode == 'service':
            self.commands.close()
            self.events.close()


def serve(data):
    """Build lecture-capture if needed and become it (the service's main process)."""
    root = Path(__file__).resolve().parent
    data = Path(data).resolve()
    binary = capture_executable(root, data)
    os.execv(str(binary), [str(binary), '--data', str(data)])


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--serve':
        serve(sys.argv[2])
    sys.exit('usage: capture_bridge.py --serve DATA')
