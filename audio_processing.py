"""Audio context for completed consecutive lecture WAV segments."""
from pathlib import Path
import json
import wave


def model_key(model):
    path = Path(model).resolve()
    try:
        st = path.stat()
        return {'path': str(path), 'size': st.st_size, 'mtime_ns': st.st_mtime_ns}
    except OSError:
        return {'path': str(path)}


def transcript_matches(path, model):
    path = Path(path)
    if not path.is_file():
        return False
    meta = path.with_suffix('.model.json')
    try:
        return json.loads(meta.read_text(encoding='utf-8')) == model_key(model)
    except (OSError, ValueError, TypeError):
        # Old releases used base by default; a custom/other model needs a fresh result.
        return Path(model).name == 'ggml-base.bin'


def has_speech(wav):
    """False only for a segment the recorder marked silent (lecture_capture.c's silence detection)."""
    try:
        info = json.loads(Path(wav).with_suffix('.time.json').read_text(encoding='utf-8'))
        return not isinstance(info, dict) or info.get('speech', True) is not False
    except (OSError, ValueError):
        return True


def save_transcript(path, text, model):
    path = Path(path)
    if path.exists() and not transcript_matches(path, model):
        import uuid
        archive = path.parent / 'stt_archive'
        archive.mkdir(exist_ok=True)
        path.replace(archive / (path.stem + '-' + uuid.uuid4().hex + '.txt'))
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(text, encoding='utf-8')
    tmp.replace(path)
    meta = path.with_suffix('.model.json')
    tmp = meta.with_name(meta.name + '.tmp')
    tmp.write_text(json.dumps(model_key(model)), encoding='utf-8')
    tmp.replace(meta)


class AudioSegments:
    """Write continuous PCM as atomically published ten-second WAV files."""
    def __init__(self, folder, seconds=10, rate=16000, start_seconds=0):
        self.folder, self.rate = Path(folder), rate
        self.size = seconds * rate * 2
        self.buffer = bytearray()
        self.index = 0
        self.start_seconds = start_seconds
        self.frames_written = 0

    def feed(self, data):
        self.buffer.extend(data)
        while len(self.buffer) >= self.size:
            self.publish(bytes(self.buffer[:self.size]))
            del self.buffer[:self.size]

    def publish(self, data):
        if len(data) < 2:
            return
        self.index += 1
        target = self.folder / f'{self.index:06}.wav'
        temporary = self.folder / f'{self.index:06}.part'
        with wave.open(str(temporary), 'wb') as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(self.rate)
            wav.writeframes(data[:len(data) - len(data) % 2])
        frames = len(data) // 2
        info = target.with_suffix('.time.json')
        info_tmp = info.with_name(info.name + '.tmp')
        info_tmp.write_text(json.dumps({'start': self.start_seconds + self.frames_written / self.rate,
                                       'duration': frames / self.rate}), encoding='utf-8')
        info_tmp.replace(info)
        self.frames_written += frames
        temporary.replace(target)

    def finish(self):
        self.publish(bytes(self.buffer))
        self.buffer.clear()


def contextual_wav(current, previous, output, seconds=0.5):
    """Prepend the previous segment's final audio; never alter original WAVs."""
    if previous is None:
        return Path(current), False
    try:
        with wave.open(str(previous), 'rb') as prev, wave.open(str(current), 'rb') as now:
            fmt = (now.getnchannels(), now.getsampwidth(), now.getframerate(), now.getcomptype())
            if fmt != (prev.getnchannels(), prev.getsampwidth(), prev.getframerate(), prev.getcomptype()):
                return Path(current), False
            # Only apply to short recordings; old 60-second files keep their behaviour.
            if prev.getnframes() > prev.getframerate() * 11:
                return Path(current), False
            prev.setpos(max(0, prev.getnframes() - int(prev.getframerate() * seconds)))
            data = prev.readframes(prev.getnframes()) + now.readframes(now.getnframes())
            with wave.open(str(output), 'wb') as result:
                result.setnchannels(fmt[0]); result.setsampwidth(fmt[1]); result.setframerate(fmt[2])
                result.writeframes(data)
        return Path(output), True
    except (OSError, EOFError, wave.Error, ValueError):
        Path(output).unlink(missing_ok=True)
        return Path(current), False


def deduplicate_prefix(previous, current):
    """Remove only a substantial exact textual boundary overlap."""
    previous, current = previous.strip(), current.strip()
    for n in range(min(len(previous), len(current), 120), 7, -1):
        if previous[-n:] == current[:n]:
            return current[n:].lstrip()
    return current
