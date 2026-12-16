"""Minimal POSIX message queue binding for Linux, using ctypes (no extra packages).

On Linux a message queue descriptor is a file descriptor, so waiting uses select()
on a non-blocking queue instead of mq_timedreceive; this avoids depending on the
platform's struct timespec layout (32-bit vs 64-bit time_t).
"""
import ctypes
import ctypes.util
import errno
import os
import select
import time
import uuid


class MQAttr(ctypes.Structure):
    _fields_ = [('mq_flags', ctypes.c_long), ('mq_maxmsg', ctypes.c_long),
                ('mq_msgsize', ctypes.c_long), ('mq_curmsgs', ctypes.c_long),
                ('reserved', ctypes.c_long * 4)]


_lib = None


def library():
    """Load mq_* functions (libc on glibc >= 2.34, librt before that)."""
    global _lib
    if _lib is not None:
        return _lib
    if not hasattr(os, 'O_NONBLOCK') or os.name != 'posix':
        raise OSError('POSIX 메시지 큐는 Linux에서만 사용할 수 있습니다.')
    for name in (None, ctypes.util.find_library('rt')):
        try:
            lib = ctypes.CDLL(name, use_errno=True)
        except OSError:
            continue
        if hasattr(lib, 'mq_open'):
            break
    else:
        raise OSError('POSIX 메시지 큐 함수를 찾을 수 없습니다.')
    lib.mq_open.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(MQAttr)]
    lib.mq_open.restype = ctypes.c_int
    lib.mq_send.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint]
    lib.mq_send.restype = ctypes.c_int
    lib.mq_receive.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_uint)]
    lib.mq_receive.restype = ctypes.c_ssize_t
    lib.mq_getattr.argtypes = [ctypes.c_int, ctypes.POINTER(MQAttr)]
    lib.mq_getattr.restype = ctypes.c_int
    lib.mq_close.argtypes = [ctypes.c_int]
    lib.mq_close.restype = ctypes.c_int
    lib.mq_unlink.argtypes = [ctypes.c_char_p]
    lib.mq_unlink.restype = ctypes.c_int
    _lib = lib
    return lib


def _error(what):
    code = ctypes.get_errno()
    return OSError(code, f'{what}: {os.strerror(code)}')


class MessageQueue:
    """A queue opened read/write and non-blocking; send/receive wait with select()."""

    def __init__(self, name, fd, msgsize):
        self.name, self.fd, self.msgsize = name, fd, msgsize

    @classmethod
    def create(cls, name, maxmsg=10, msgsize=256):
        if not name.startswith('/') or '/' in name[1:] or len(name) > 255:
            raise ValueError('메시지 큐 이름은 /이름 형식이어야 합니다.')
        lib = library()
        attr = MQAttr(mq_maxmsg=maxmsg, mq_msgsize=msgsize)
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NONBLOCK
        fd = lib.mq_open(name.encode(), flags, 0o600, ctypes.byref(attr))
        if fd < 0:
            raise _error(f'mq_open {name}')
        return cls(name, fd, msgsize)

    @classmethod
    def open(cls, name):
        """Open an existing queue (used by test doubles that play the C program's role)."""
        lib = library()
        fd = lib.mq_open(name.encode(), os.O_RDWR | os.O_NONBLOCK, 0, None)
        if fd < 0:
            raise _error(f'mq_open {name}')
        attr = MQAttr()
        if lib.mq_getattr(fd, ctypes.byref(attr)) != 0:
            raise _error(f'mq_getattr {name}')
        return cls(name, fd, attr.mq_msgsize)

    def send(self, data, priority=0, timeout=2.0):
        if len(data) > self.msgsize:
            raise ValueError('메시지가 너무 깁니다.')
        deadline = time.monotonic() + timeout
        while True:
            if library().mq_send(self.fd, data, len(data), priority) == 0:
                return
            if ctypes.get_errno() != errno.EAGAIN:
                raise _error('mq_send')
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('메시지 큐가 가득 차 있습니다.')
            select.select([], [self.fd], [], remaining)

    def receive(self, timeout=None):
        """Return (bytes, priority), or None if nothing arrived within timeout seconds."""
        buffer = ctypes.create_string_buffer(self.msgsize)
        priority = ctypes.c_uint()
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            n = library().mq_receive(self.fd, buffer, self.msgsize, ctypes.byref(priority))
            if n >= 0:
                return buffer.raw[:n], priority.value
            if ctypes.get_errno() not in (errno.EAGAIN, errno.EINTR):
                raise _error('mq_receive')
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return None
            select.select([self.fd], [], [], remaining)

    def unlink(self):
        if library().mq_unlink(self.name.encode()) != 0 and ctypes.get_errno() != errno.ENOENT:
            raise _error(f'mq_unlink {self.name}')

    def close(self):
        if self.fd is not None:
            library().mq_close(self.fd)
            self.fd = None


def parse_event(raw):
    """b'SEGMENT 3 160000 20.000' -> ('SEGMENT', '3 160000 20.000')."""
    kind, _, value = raw.decode('utf-8', errors='replace').strip().partition(' ')
    return kind, value


class QueuePair:
    """Command (Python -> C) and event (C -> Python) queues for one C helper program.

    Python creates both; the C program opens them by name. Once the program reports
    that it is ready, unlink() removes the names so nothing is left in /dev/mqueue
    even if either side crashes later.
    """

    def __init__(self, prefix, msgsize=256):
        tag = f'/{prefix}-{os.getpid()}-{uuid.uuid4().hex[:8]}'
        self.commands = MessageQueue.create(tag + '-cmd', msgsize=msgsize)
        try:
            self.events = MessageQueue.create(tag + '-evt', msgsize=msgsize)
        except Exception:
            self.commands.unlink()
            self.commands.close()
            raise
        self.unlinked = False

    def arguments(self):
        return ['--cmd-queue', self.commands.name, '--event-queue', self.events.name]

    def unlink(self):
        if self.unlinked:
            return
        self.unlinked = True
        for queue in (self.commands, self.events):
            try:
                queue.unlink()
            except OSError:
                pass

    def close(self):
        self.unlink()
        self.commands.close()
        self.events.close()
