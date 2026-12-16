"""Single local lecture-summary job, with sequential Whisper and Qwen execution."""
import json
import os
from pathlib import Path
import socket
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
import wave
import bisect
import re
from photo_dedup import PhotoDeduplicator
from generation_settings import (validate as validate_generation, local_sampling, no_think, note_prompt,
                                 NOTE_TASKS, LOCAL_NOTE_TASKS)
from vision import analyze_photos
from vision_api import analyze_photos_api
from ocr import analyze_ocr, ocr_status
from audio_processing import contextual_wav, deduplicate_prefix, has_speech, save_transcript, transcript_matches, model_key


# Text per request. Writing the answer is the slow part on the Pi, and every request writes one, so fewer,
# larger pieces finish sooner: 3200 characters (about 2100 tokens of Korean) halved the requests and cut a
# lecture's note time by about a third on a Raspberry Pi 5. The local server's context leaves room for
# denser text (formulas, about one token per character) plus the longest answer.
CHUNK = 3200
LOCAL_CONTEXT = 6144
# An API model has a larger context and writes full notes, so it reads larger pieces and gets more room
# to answer than the token settings, which are sized for the Pi's small models.
API_CHUNK = 6000
API_TOKENS = {'segment': 1024, 'final': 2048}


def plain_sources(text):
    """Source tags without file names or numbers: a model cites '판서 사진 000004.jpg' if it sees it."""
    text = re.sub(r'^\[녹음 \d+ / \d+\]$', '[강의 말]', text, flags=re.M)
    text = re.sub(r'^\[판서 사진 [^\]\n]*\]$', '[판서]', text, flags=re.M)
    return re.sub(r'^\[수업 중 음성 요약 [^\]\n]*\]$', '[수업 중 요약, 강의 말과 다르면 강의 말을 따름]', text, flags=re.M)


def chunks(text, size=CHUNK):
    text = text.strip()
    return [text[i:i + size] for i in range(0, len(text), size)]


def photo_groups(wavs, photos, video=False, interval=10):
    """Associate photos with WAV duration, supporting 10s and legacy 60s files."""
    starts, ends, elapsed = [], [], 0.0
    for wav in wavs:
        try:
            with wave.open(str(wav), 'rb') as audio:
                duration = audio.getnframes() / audio.getframerate()
            if duration <= 0:
                raise ValueError('empty audio')
        except (OSError, EOFError, ValueError, wave.Error, ZeroDivisionError):
            duration = 60.0  # legacy and video recordings
        start = elapsed
        try:
            timing = json.loads(wav.with_suffix('.time.json').read_text(encoding='utf-8'))
            start = max(elapsed, float(timing['start']))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        starts.append(start)
        elapsed = start + duration
        ends.append(elapsed)
    groups, unaligned = {}, []
    for photo in photos:
        if not photo.stem.isdecimal():
            unaligned.append(photo)
            continue
        # A photo standing for a whole board is matched with the speech from when that board started.
        try:
            episode = json.loads(photo.with_suffix('.episode.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            episode = {}
        first = Path(str(episode.get('first') or photo.name)).stem
        first = first if first.isdecimal() else photo.stem
        seconds = max(0, int(first) - (0 if video else 1)) * interval
        if not video:
            try:
                seconds = float(json.loads(photo.with_suffix('.time.json').read_text(encoding='utf-8'))['start'])
            except (OSError, ValueError, KeyError, TypeError):
                pass
            if isinstance(episode.get('start'), (int, float)):
                seconds = float(episode['start'])
        index = max(0, bisect.bisect_right(starts, seconds) - 1)
        if not starts or seconds >= ends[-1]:
            index = len(starts)
        groups.setdefault(index, []).append(photo)
    return groups, unaligned


def find_executable(env, project, component, name):
    configured = os.environ.get(env)
    if configured:
        return shutil.which(configured) or (configured if Path(configured).is_file() else None)
    binary = name + ('.exe' if os.name == 'nt' else '')
    base = Path(project) / 'tools' / component / 'build' / 'bin'
    for path in (base / 'Release' / binary, base / binary):
        if path.is_file():
            return str(path)
    return shutil.which(binary)


def executable_blockers(project, need_llama):
    missing = []
    if not find_executable('WHISPER_CLI', project, 'whisper.cpp', 'whisper-cli'):
        missing.append('whisper-cli' + ('.exe' if os.name == 'nt' else ''))
    if need_llama and not find_executable('LLAMA_SERVER', project, 'llama.cpp', 'llama-server'):
        missing.append('llama-server' + ('.exe' if os.name == 'nt' else ''))
    if not missing:
        return []
    guide = ('프로젝트 폴더에서 powershell -NoProfile -ExecutionPolicy Bypass -File .\\setup-ai-windows.ps1 을 실행하세요.'
             if os.name == 'nt' else 'README의 AI 설치 단계를 실행하세요.')
    return ['AI 실행 파일이 없습니다(' + ', '.join(missing) + '). ' + guide]


class SummaryJobs:
    def __init__(self, root, db, model, mock=False, project=None, vision_model=None, vision_projector=None):
        self.root, self.db, self.model, self.mock = Path(root), db, model, mock
        self.project = Path(project) if project else self.root.parent
        self.vision_model, self.vision_projector = vision_model, vision_projector
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self.thread = None
        self.current = None
        self.process = None
        self.state = {}  # live progress of the current (or last) job, for the web UI
        self.db('CREATE TABLE IF NOT EXISTS summary_jobs (session_id TEXT PRIMARY KEY, status TEXT NOT NULL, detail TEXT NOT NULL)')
        self.db("UPDATE summary_jobs SET status='중단됨', detail='프로그램이 종료되어 작업이 중단되었습니다. 다시 시도하세요.' WHERE status IN ('대기 중','영상 처리 중','사진 정리 중','음성 인식 중','판서 분석 중','요약 중')")

    def update(self, sid, status, detail=''):
        self.db('INSERT OR REPLACE INTO summary_jobs VALUES (?, ?, ?)', (sid, status, detail))
        with self.lock:
            if self.state.get('session') == sid:
                self.state.update(status=status, detail=detail)

    def progress(self, sid, status, detail, low, high, fraction=0.0):
        """Record a stage and how far through it the job is, as a percentage of the whole job."""
        percent = low + (high - low) * max(0.0, min(1.0, fraction))
        with self.lock:
            if self.state.get('session') == sid:
                self.state['percent'] = max(self.state.get('percent', 0.0), round(percent, 1))
        self.update(sid, status, detail)

    # Each stage on the progress screen keeps its own output, so a finished stage can still be read.
    # The note stage holds every summary pass in turn, each under its own label.
    STREAM_LIMIT = 12000

    def stream_begin(self, label):
        stage = label if label in ('음성 인식', '판서 분석') else '강의 노트'
        with self.lock:
            self.state['stream_label'] = label
            self.state['stream'] = ''
            self.state['stream_stage'] = stage
            streams = self.state.setdefault('streams', {})
            if stage == '강의 노트':
                before = streams.get(stage, '')
                streams[stage] = (before + ('\n\n' if before else '') + f'[{label}]\n')[-self.STREAM_LIMIT:]
            else:
                streams[stage] = ''

    def stream_text(self, piece):
        with self.lock:
            self.state['stream'] = (self.state.get('stream', '') + piece)[-self.STREAM_LIMIT:]
            stage = self.state.get('stream_stage')
            if stage:
                streams = self.state.setdefault('streams', {})
                streams[stage] = (streams.get(stage, '') + piece)[-self.STREAM_LIMIT:]

    def stage_log(self, stage, line):
        """A line of what a stage without model output did (cutting the video, sorting the photos)."""
        with self.lock:
            streams = self.state.setdefault('streams', {})
            streams[stage] = (streams.get(stage, '') + line + '\n')[-self.STREAM_LIMIT:]

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def cancel_current(self):
        with self.lock:
            if not self.current:
                raise ValueError('진행 중인 요약 작업이 없습니다.')
            self.cancel.set()
            if self.process and self.process.poll() is None:
                self.process.terminate()

    def start(self, sid, video=False, vision_mode='vlm', whisper_path=None, api_config=None, vision_api_config=None, generation=None, frame_interval=10):
        with self.lock:
            if self.current:
                raise ValueError('다른 강의의 노트를 만드는 중입니다.')
            if self.mock:
                raise ValueError('테스트 모드에서는 요약할 수 없습니다.')
            if not api_config and self.model.status()['status'] != '준비됨':
                raise ValueError('노트 작성 모델이 아직 준비되지 않았습니다.')
            from llama_api import key_optional
            if api_config and not api_config.get('key') and not key_optional(api_config['url']):
                raise ValueError('설정에서 API 키를 입력하세요.')
            if vision_mode not in ('vlm', 'ocr', 'api'):
                raise ValueError('판서 분석 방식을 확인하세요.')
            folder = self.root / sid
            if video and not (folder / 'source.video').is_file():
                raise ValueError('영상 파일을 찾을 수 없습니다.')
            has_photos = video or any((folder / 'photos').glob('*.jpg'))
            if has_photos and vision_mode == 'vlm' and (not self.vision_model or not self.vision_projector or self.vision_model.status()['status'] != '준비됨' or self.vision_projector.status()['status'] != '준비됨'):
                raise ValueError('판서 분석 모델이 아직 준비되지 않았습니다.')
            if has_photos and vision_mode == 'api' and (not vision_api_config or (not vision_api_config.get('key') and not key_optional(vision_api_config['url']))):
                raise ValueError('설정에서 판서 분석용 API 키를 입력하세요.')
            if has_photos and vision_mode == 'ocr':
                status = ocr_status()
                if not status['ready']:
                    raise ValueError(status['detail'])
            if not video and not list((folder / 'audio').glob('*.wav')):
                raise ValueError('녹음 파일이 없습니다.')
            generation = validate_generation(generation or {})
            self.current = sid
            self.cancel.clear()
            self.state = {'session': sid, 'video': bool(video), 'percent': 0.0, 'status': '대기 중', 'detail': '',
                          'stream_label': '', 'stream': '', 'stream_stage': '', 'streams': {}, 'started': time.time(),
                          'vision_mode': vision_mode, 'llm': 'api' if api_config else 'local'}
            self.update(sid, '대기 중', '')
            self.thread = threading.Thread(target=self.run, args=(sid, video, vision_mode, whisper_path, api_config, vision_api_config, generation, frame_interval), daemon=True)
            self.thread.start()

    def execute(self, args, timeout, on_line=None):
        """Run a tool; with on_line every stdout line is handed over as it is printed."""
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        out = subprocess.PIPE if on_line else subprocess.DEVNULL
        with subprocess.Popen(args, stdout=out, stderr=subprocess.PIPE, creationflags=flags) as p:
            with self.lock:
                self.process = p
            errors = []
            readers = [threading.Thread(target=lambda: errors.append(p.stderr.read()), daemon=True)]
            if on_line:
                def lines():
                    for raw in p.stdout:
                        on_line(raw.decode('utf-8', errors='replace').rstrip('\r\n'))
                readers.append(threading.Thread(target=lines, daemon=True))
            for reader in readers:
                reader.start()
            try:
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        p.wait(timeout=1)
                        break
                    except subprocess.TimeoutExpired:
                        if self.cancel.is_set() or time.monotonic() > deadline:
                            p.kill()
                            p.wait()
                            raise RuntimeError('작업을 멈췄거나 시간 제한을 넘었습니다.')
            finally:
                for reader in readers:
                    reader.join(timeout=5)
                with self.lock:
                    self.process = None
            if p.returncode and self.cancel.is_set():  # stopped by the cancel button, not a tool failure
                raise RuntimeError('강의 노트 만들기가 중단되었습니다.')
            if p.returncode:
                raise RuntimeError(b''.join(errors).decode('utf-8', errors='replace')[-1200:])

    def run(self, sid, video=False, vision_mode='vlm', whisper_path=None, api_config=None, vision_api_config=None, generation=None, frame_interval=10):
        generation = validate_generation(generation or {})
        frame_interval = int(frame_interval) if isinstance(frame_interval, (int, float)) and 2 <= frame_interval <= 600 else 10
        progress = lambda status, detail, low, high, fraction=0.0: self.progress(sid, status, detail, low, high, fraction)
        folder = self.root / sid
        work = folder / 'analysis'
        server = None
        try:
            work.mkdir(exist_ok=True)
            whisper = find_executable('WHISPER_CLI', self.project, 'whisper.cpp', 'whisper-cli')
            wmodel = Path(os.environ.get('WHISPER_MODEL', str(whisper_path or self.root / 'models' / 'ggml-base.bin')))
            llama = find_executable('LLAMA_SERVER', self.project, 'llama.cpp', 'llama-server')
            missing = executable_blockers(self.project, not api_config or vision_mode == 'vlm')
            if missing:
                raise RuntimeError(' '.join(missing))
            if not wmodel.is_file():
                raise RuntimeError('음성 인식 모델 파일을 찾을 수 없습니다. 분석 설정에서 Whisper 모델 상태를 확인하세요.')
            if video:
                ffmpeg = os.environ.get('FFMPEG', 'ffmpeg')
                if not (shutil.which(ffmpeg) or Path(ffmpeg).is_file()):
                    raise RuntimeError('FFmpeg를 찾을 수 없습니다. 설치한 뒤 PowerShell을 다시 열어 실행하세요.')
                audio = folder / 'audio'
                if audio.exists():
                    self.stage_log('영상 처리', f'앞서 나눈 음성 {len(list(audio.glob("*.wav")))}개를 그대로 씁니다.')
                else:
                    progress('영상 처리 중', '영상에서 음성을 꺼내는 중', 0, 3)
                    self.stage_log('영상 처리', '영상에서 음성을 꺼내는 중')
                    staging = folder / ('audio_' + uuid.uuid4().hex)
                    staging.mkdir()
                    self.execute([ffmpeg, '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-i', str(folder / 'source.video'), '-map', '0:a:0', '-vn', '-ac', '1', '-ar', '16000', '-c:a', 'pcm_s16le', '-f', 'segment', '-segment_time', '60', '-reset_timestamps', '1', str(staging / '%06d.wav')], 3600)
                    if not list(staging.glob('*.wav')):
                        raise RuntimeError('영상에서 음성을 찾을 수 없습니다.')
                    self.stage_log('영상 처리', f'음성을 1분 단위 {len(list(staging.glob("*.wav")))}개로 나눔')
                    staging.replace(audio)
                photos = folder / 'photos'
                if photos.exists():
                    self.stage_log('영상 처리', f'앞서 꺼낸 사진 {len(list(photos.glob("*.jpg")))}장을 그대로 씁니다.')
                    self.stage_log('사진 정리', '사진 정리는 앞서 끝났습니다.')
                else:
                    progress('영상 처리 중', f'{frame_interval}초마다 사진을 꺼내는 중', 3, 6)
                    self.stage_log('영상 처리', f'{frame_interval}초마다 사진을 꺼내는 중')
                    staging = folder / ('photos_' + uuid.uuid4().hex)
                    staging.mkdir()
                    self.execute([ffmpeg, '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-i', str(folder / 'source.video'), '-map', '0:v:0', '-vf', f'fps=1/{frame_interval}:start_time=0:round=up:eof_action=pass', '-q:v', '2', '-start_number', '0', str(staging / '%06d.jpg')], 3600)
                    if not list(staging.glob('*.jpg')):
                        raise RuntimeError('영상에서 사진을 추출하지 못했습니다.')
                    pictures = sorted(staging.glob('*.jpg'))
                    self.stage_log('영상 처리', f'사진 {len(pictures)}장을 꺼냄')
                    previews = folder / 'analysis' / 'dedup'
                    if previews.exists():
                        shutil.rmtree(previews)  # from an extraction that did not finish
                    dedup = PhotoDeduplicator(folder / 'duplicate-photos.jsonl', previews)
                    for i, picture in enumerate(pictures, 1):
                        if self.cancel.is_set():
                            raise RuntimeError('사진 정리가 중단되었습니다.')
                        progress('사진 정리 중', f'사진 {i} / {len(pictures)} 비교 중 ({dedup.removed}장 뺌)', 6, 10, (i - 1) / len(pictures))
                        dedup.process(picture, final=i == len(pictures))
                        for name, kept, reason in dedup.take_events():
                            self.stage_log('사진 정리', f'{name} {"남김" if kept else "뺌"}: {reason}')
                    if dedup.error:
                        self.stage_log('사진 정리', dedup.error)
                    progress('사진 정리 중', f'사진 {dedup.kept}장 남김 (겹치는 사진 {dedup.removed}장 뺌)', 10, 10)
                    self.stage_log('사진 정리', f'사진 {dedup.kept}장 남김 (겹치는 사진 {dedup.removed}장 뺌)')
                    dedup.write_status(folder / 'photo-dedup.json')
                    staging.replace(photos)
                    (folder / 'capture.json').write_text(json.dumps({'photo_interval': frame_interval}), encoding='utf-8')
            wavs = sorted((folder / 'audio').glob('*.wav'))
            has_photos = any((folder / 'photos').glob('*.jpg'))
            stt_low, stt_high = (10 if video else 0), (45 if has_photos else 65)
            transcripts = []
            self.stream_begin('음성 인식')
            def heard(line):
                # whisper-cli prints each segment as "[00:00:01.000 --> 00:00:04.000]  text" while it works
                text = re.sub(r'^\s*\[[^\]]*-->[^\]]*\]\s*', '', line).strip()
                if text:
                    self.stream_text(text + ' ')
            for i, wav in enumerate(wavs, 1):
                if self.cancel.is_set():
                    raise RuntimeError('강의 노트 만들기가 중단되었습니다.')
                progress('음성 인식 중', f'녹음 {i} / {len(wavs)}', stt_low, stt_high, (i - 1) / len(wavs))
                output = work / ('part_' + wav.stem)
                subprocess_args = [whisper, '-m', str(wmodel), '-f', str(wav), '-l', 'auto', '-otxt', '-of', str(output), '-np', '-t', '4']
                reused = transcript_matches(output.with_suffix('.txt'), wmodel)
                if not reused and not has_speech(wav):  # marked silent while recording
                    save_transcript(output.with_suffix('.txt'), '\n', wmodel)
                    self.stage_log('음성 인식', f'녹음 {i}: 조용한 구간이라 받아쓰지 않음')
                    reused = True
                if not reused:
                    temp = work / ('final_tmp_' + wav.stem)
                    context = work / ('final_context_' + wav.stem + '.wav')
                    previous = wavs[i-2] if not video and i > 1 and wav.stem.isdecimal() and wavs[i-2].stem.isdecimal() and int(wav.stem) == int(wavs[i-2].stem) + 1 else None
                    audio, has_context = contextual_wav(wav, previous, context)
                    subprocess_args[subprocess_args.index('-f') + 1] = str(audio)
                    temp.with_suffix('.txt').unlink(missing_ok=True)
                    subprocess_args[subprocess_args.index('-of') + 1] = str(temp)
                    try:
                        self.execute(subprocess_args, 1800, on_line=heard)
                        self.stream_text('\n')
                        if has_context:
                            prior = work / ('part_' + previous.stem + '.txt')
                            if prior.is_file():
                                text = deduplicate_prefix(prior.read_text(encoding='utf-8'), temp.with_suffix('.txt').read_text(encoding='utf-8'))
                                temp.with_suffix('.txt').write_text(text + '\n', encoding='utf-8')
                        save_transcript(output.with_suffix('.txt'), temp.with_suffix('.txt').read_text(encoding='utf-8'), wmodel)
                    finally:
                        temp.with_suffix('.txt').unlink(missing_ok=True)
                        context.unlink(missing_ok=True)
                text = output.with_suffix('.txt').read_text(encoding='utf-8').strip()
                if reused and text:  # already transcribed while recording: show it in the stream at once
                    self.stream_text(text + '\n')
                if text:
                    transcripts.append(f'[녹음 {i} / {len(wavs)}]\n{text}')
            transcript = '\n\n'.join(transcripts)
            if self.cancel.is_set():
                raise RuntimeError('강의 노트 만들기가 중단되었습니다.')
            if not transcript:
                raise RuntimeError('받아쓴 말이 없습니다. 마이크와 녹음 파일을 확인하세요.')
            (work / 'transcript.txt').write_text(transcript, encoding='utf-8')

            photos = sorted((folder / 'photos').glob('*.jpg'))
            visual = {}
            if photos:
                self.stream_begin('판서 분석')
                def register(process):
                    with self.lock:
                        self.process = process
                        if process and self.cancel.is_set():
                            process.terminate()
                def update(status, detail):
                    # vision, OCR and API analysers report 'n / total'; turn that into the job percentage
                    match = re.search(r'(\d+) / (\d+)', detail)
                    fraction = int(match.group(1)) / max(1, int(match.group(2))) if match else 0.0
                    progress(status, detail, 45, 65, fraction)
                if vision_mode == 'ocr':
                    visual = analyze_ocr(photos, work, update, register, self.cancel, on_text=self.stream_text)
                elif vision_mode == 'api':
                    visual = analyze_photos_api(photos, work, vision_api_config, update, self.cancel, tokens=generation['vision_tokens'], lines=generation['vision_lines'], on_text=self.stream_text)
                else:
                    visual = analyze_photos(photos, work, llama, self.vision_model.path, self.vision_projector.path,
                                            update, register, self.cancel, tokens=generation['vision_tokens'], lines=generation['vision_lines'],
                                            on_text=self.stream_text, family=getattr(self.vision_model, 'family', 'qwen'))
                if len(visual) != len(photos):
                    raise RuntimeError('일부 사진의 판서 분석 결과가 없습니다.')
                (work / 'vision.txt').write_text(f'분석 방식: {"OCR (인쇄 문자 중심, 판독 오류 가능)" if vision_mode == "ocr" else ("API 이미지 분석" if vision_mode == "api" else "VLM")}\n\n' + '\n\n'.join(f'[{p.name}]\n{visual[p.name]}' for p in photos), encoding='utf-8')

            try:  # frames were extracted at the interval chosen when the video job first ran
                interval = float(json.loads((folder / 'capture.json').read_text(encoding='utf-8'))['photo_interval'])
            except (OSError, ValueError, KeyError, TypeError):
                interval = 10
            groups, unaligned = photo_groups(wavs, photos, video, interval)
            def visual_entry(photo):
                return f'[판서 사진 {photo.name}]\n{visual[photo.name]}'
            combined = []
            for i, wav in enumerate(wavs):
                txt = (work / ('part_' + wav.stem + '.txt')).read_text(encoding='utf-8').strip()
                combined.append(f'[녹음 {i + 1} / {len(wavs)}]\n{txt}')
                combined.extend(visual_entry(photo) for photo in groups.pop(i, []))
            for index in sorted(groups):
                combined.extend(visual_entry(photo) for photo in groups[index])
            combined.extend(visual_entry(photo) for photo in unaligned)
            for file in sorted((work / 'live_summaries').glob('*.json')):
                try:
                    item = json.loads(file.read_text(encoding='utf-8'))
                    if item.get('text') and (item.get('model') == model_key(wmodel) or (not item.get('model') and wmodel.name == 'ggml-base.bin')):
                        combined.append(f"[수업 중 음성 요약 {item['first']}~{item['last']} · 원문 우선]\n{item['text']}")
                except (OSError, ValueError, KeyError, TypeError):
                    continue
            combined_text = '\n\n'.join(combined)
            (work / 'combined.txt').write_text(combined_text, encoding='utf-8')

            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            logfile = (work / 'llama-server.log').open('wb')
            try:
                flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
                if not api_config:
                    server = subprocess.Popen([llama, '-m', str(self.model.path), '--host', '127.0.0.1', '--port', str(port), '-c', str(LOCAL_CONTEXT), '-t', '4', '--parallel', '1'], stdout=logfile, stderr=subprocess.STDOUT, creationflags=flags)
                    with self.lock:
                        self.process = server
                        if self.cancel.is_set():
                            raise RuntimeError('강의 노트 만들기가 중단되었습니다.')
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    url = f'http://127.0.0.1:{port}'
                    progress('요약 중', '노트 작성 모델을 불러오는 중', 65, 67)
                    deadline = time.monotonic() + 300
                    while True:
                        if server.poll() is not None:
                            raise RuntimeError('노트 작성 모델을 실행하지 못했습니다. analysis/llama-server.log를 확인하세요.')
                        try:
                            with opener.open(url + '/health', timeout=2) as response:
                                if response.status == 200:
                                    break
                        except OSError:
                            pass
                        if time.monotonic() > deadline:
                            raise RuntimeError('노트 작성 모델이 5분 안에 준비되지 않았습니다.')
                        time.sleep(1)

                def ask(text, stage):
                    final = stage == 'final'
                    max_tokens = generation['final_tokens' if final else 'segment_tokens']
                    items = generation['final_items' if final else 'summary_items']
                    if api_config:
                        from llama_api import complete
                        return complete(api_config, text, NOTE_TASKS[stage], max(max_tokens, API_TOKENS['final' if final else 'segment']),
                                        max_items=items, on_text=self.stream_text, cancel=self.cancel, system=note_prompt())
                    from llama_api import finish_answer, read_stream
                    family = getattr(self.model, 'family', 'qwen')
                    data = json.dumps({'messages': [{'role': 'system', 'content': note_prompt(items)}, {'role': 'user', 'content': LOCAL_NOTE_TASKS[stage] + '\n\n' + text + '\n' + no_think(family).strip()}], **local_sampling(family), 'max_tokens': max_tokens, 'stream': True, 'chat_template_kwargs': {'enable_thinking': False}}).encode()
                    req = urllib.request.Request(url + '/v1/chat/completions', data=data, headers={'Content-Type': 'application/json'})
                    # Streamed so the web page can show the note as it is written; the timeout is per read.
                    with opener.open(req, timeout=600) as response:
                        if 'event-stream' in (getattr(response, 'headers', None) or {}).get('Content-Type', ''):
                            answer, finish = read_stream(response, self.stream_text, self.cancel)
                        else:  # a server that ignores "stream" answers in one piece
                            choice = json.load(response)['choices'][0]
                            answer, finish = choice['message']['content'], choice.get('finish_reason')
                            self.stream_text(answer)
                    try:
                        return finish_answer(answer, finish, '모델이 빈 답을 보냈습니다.')
                    except ValueError as exc:
                        raise RuntimeError(str(exc)) from None

                size = API_CHUNK if api_config else CHUNK
                pieces = chunks(plain_sources(combined_text), size)
                summaries = []
                for i, piece in enumerate(pieces, 1):
                    progress('요약 중', f'부분 노트 {i} / {len(pieces)}', 67, 90, (i - 1) / len(pieces))
                    self.stream_begin(f'부분 노트 {i} / {len(pieces)}')
                    summaries.append(ask(piece, 'segment'))
                detailed = '\n\n'.join(f'## 부분 {i}\n{part}' for i, part in enumerate(summaries, 1))
                (work / 'segments.txt').write_text(detailed + '\n', encoding='utf-8')
                # Hierarchical consolidation keeps every request bounded for a 4 GB Pi.
                for level in range(8):
                    joined = '\n\n'.join(summaries)
                    if len(joined) <= size:
                        break
                    pieces = chunks(joined, size)
                    if len(pieces) >= len(summaries) and level > 0:
                        raise RuntimeError('부분 노트를 하나로 합치지 못했습니다. 부분 노트를 확인하세요.')
                    progress('요약 중', f'부분 노트 합치기 {level + 1}', 90, 94, level / 4)
                    self.stream_begin(f'부분 노트 합치기 {level + 1}')
                    summaries = [ask(piece, 'merge') for piece in pieces]
                else:
                    raise RuntimeError('부분 노트를 8번 합쳐도 줄지 않았습니다.')
                progress('요약 중', '강의 노트 쓰는 중', 94, 99)
                self.stream_begin('최종 노트')
                note = ask('\n\n'.join(summaries), 'final')
                (work / 'summary.tmp').write_text(note + '\n\n# 부분 노트\n\n' + detailed + '\n', encoding='utf-8')
                (work / 'summary.tmp').replace(work / 'summary.txt')
                progress('완료', '강의 노트가 준비되었습니다.', 100, 100)
            finally:
                if server and server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait()
                with self.lock:
                    self.process = None
                logfile.close()
        except Exception as exc:
            self.update(sid, '오류', str(exc)[:1500])
        finally:
            with self.lock:
                self.current = None

    def close(self):
        self.cancel.set()
        with self.lock:
            if self.process and self.process.poll() is None:
                self.process.terminate()
            thread = self.thread
        if thread:
            thread.join(timeout=15)
