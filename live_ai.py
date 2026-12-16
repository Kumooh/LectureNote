"""Best-effort, single-model-at-a-time processing during capture."""
import json
from generation_settings import (validate as validate_generation, local_sampling, no_think, note_prompt,
                                 NOTE_TASKS, LOCAL_NOTE_TASKS)
from llama_api import finish_answer
import os
from pathlib import Path
import socket
import shutil
import subprocess
import threading
import time
import urllib.request

from summary import find_executable
from audio_processing import contextual_wav, deduplicate_prefix, has_speech, save_transcript, transcript_matches, model_key


LIVE_API_TOKENS = 768


def low_priority(args):
    nice = shutil.which('nice') if os.name == 'posix' else None
    return [nice, '-n', '10', *args] if nice else args


def available_memory():
    """Linux MemAvailable includes reclaimable cache; unknown elsewhere."""
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('MemAvailable:'):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def atomic_text(path, text):
    path = Path(path)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(text, encoding='utf-8')
    tmp.replace(path)


class LiveAI:
    """Scans durable completed WAVs; never loads Whisper and LLM together."""
    def __init__(self, folder, root, project, whisper_model, model, mock=False, api_config=None, generation=None):
        self.folder, self.root, self.project = Path(folder), Path(root), Path(project)
        self.whisper_model, self.model, self.mock = whisper_model, model, mock
        self.api_config = api_config
        self.generation = validate_generation(generation or {})
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.process = None
        self.thread = None
        self.state = {'status': '대기 중', 'detail': '', 'pending': 0, 'transcribed': 0, 'summaries': 0}

    def status(self):
        with self.lock:
            return dict(self.state)

    def update(self, **values):
        with self.lock:
            self.state.update(values)

    def start(self):
        if self.mock:
            self.update(status='테스트 모드')
            return
        self.thread = threading.Thread(target=self.run, name='live-ai', daemon=True)
        self.thread.start()

    def register(self, process):
        with self.lock:
            self.process = process
            if process and self.stop_event.is_set() and process.poll() is None:
                process.terminate()

    def terminate(self, process):
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        self.register(None)

    def stop(self):
        self.stop_event.set()
        with self.lock:
            process = self.process
            thread = self.thread
        if process and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        if thread:
            thread.join(timeout=15)
        if thread and thread.is_alive():
            raise RuntimeError('중간 요약 작업이 아직 끝나지 않았습니다.')
        self.update(status='종료됨')

    def available(self):
        override = os.environ.get('WHISPER_MODEL')
        model = Path(override) if override else self.whisper_model.path
        ready = model.is_file() and (bool(override) or self.whisper_model.status()['status'] == '준비됨')
        binary = find_executable('WHISPER_CLI', self.project, 'whisper.cpp', 'whisper-cli')
        return binary, model, ready

    def transcribe(self, wav, binary, model):
        work = self.folder / 'analysis'
        work.mkdir(exist_ok=True)
        output = work / ('part_' + wav.stem)
        if not has_speech(wav):  # nothing but room noise: Whisper would only invent words
            save_transcript(output.with_suffix('.txt'), '\n', model)
            return
        # Never expose partial outputs as a completed transcription.
        temporary = work / ('live_tmp_' + wav.stem)
        tmptext = temporary.with_suffix('.txt')
        context = work / ('context_' + wav.stem + '.wav')
        previous = wav.with_name(f'{int(wav.stem)-1:06d}.wav') if wav.stem.isdecimal() and int(wav.stem) > 0 else None
        if previous and not previous.is_file():
            previous = None
        audio, has_context = contextual_wav(wav, previous, context)
        tmptext.unlink(missing_ok=True)
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        proc = None
        try:
            proc = subprocess.Popen(low_priority([binary, '-m', str(model), '-f', str(audio), '-l', 'auto', '-otxt',
                                     '-of', str(temporary), '-np', '-t', '2']),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
        except Exception:
            context.unlink(missing_ok=True)
            raise
        self.register(proc)
        try:
            deadline = time.monotonic() + 600
            while proc.poll() is None:
                if self.stop_event.wait(0.25) or time.monotonic() >= deadline:
                    raise RuntimeError('음성 인식이 중단되었거나 시간을 초과했습니다.')
            if proc.returncode or not tmptext.is_file():
                raise RuntimeError(f'{wav.name} 음성 인식 실패')
            text = tmptext.read_text(encoding='utf-8').strip()
            if has_context:
                prior = work / ('part_' + previous.stem + '.txt')
                if prior.is_file():
                    text = deduplicate_prefix(prior.read_text(encoding='utf-8'), text)
            save_transcript(output.with_suffix('.txt'), text + '\n', model)
        finally:
            self.terminate(proc)
            tmptext.unlink(missing_ok=True)
            context.unlink(missing_ok=True)

    def publish_transcript(self, wavs):
        work = self.folder / 'analysis'
        items = []
        for wav in wavs:
            path = work / ('part_' + wav.stem + '.txt')
            if not path.is_file():
                break  # do not hide gaps or publish out-of-order text
            text = path.read_text(encoding='utf-8').strip()
            if text:
                items.append(f'[녹음 {wav.stem}]\n{text}')
        atomic_text(work / 'transcript.txt', '\n\n'.join(items))

    def summarize_batch(self, wavs, start, end, binary):
        """Launch once per batch, then unload before the next STT task."""
        work = self.folder / 'analysis'
        text = '\n\n'.join((work / ('part_' + w.stem + '.txt')).read_text(encoding='utf-8').strip()
                            for w in wavs[start:end])
        if not text.strip():
            return ''
        if self.api_config:
            from llama_api import complete
            # An API model takes the whole two minutes at once and writes a full note, as for the final note.
            return complete(self.api_config, text, NOTE_TASKS['live'], max(self.generation['live_tokens'], LIVE_API_TOKENS),
                            max_items=self.generation['live_items'], system=note_prompt())
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        with (work / 'live-llama.log').open('ab') as log:
            proc = subprocess.Popen(low_priority([binary, '-m', str(self.model.path), '--host', '127.0.0.1', '--port', str(port),
                                     '-c', '2048', '-t', '2', '--parallel', '1', '-ngl', '0']),
                                    stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
            self.register(proc)
            finished = threading.Event()
            def yield_to_stt():
                while not finished.wait(1):
                    pending = sum(not (work / ('part_' + w.stem + '.txt')).is_file()
                                  for w in (self.folder / 'audio').glob('*.wav'))
                    if pending >= 6 and proc.poll() is None:
                        try:
                            proc.terminate()
                        except OSError:
                            pass
                        return
            monitor = threading.Thread(target=yield_to_stt, daemon=True)
            monitor.start()
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                url = f'http://127.0.0.1:{port}'
                deadline = time.monotonic() + 180
                while not self.stop_event.is_set():
                    if proc.poll() is not None:
                        raise RuntimeError('중간 요약 모델 실행 실패')
                    try:
                        with opener.open(url + '/health', timeout=2) as response:
                            if response.status == 200:
                                break
                    except OSError:
                        pass
                    if time.monotonic() >= deadline:
                        raise RuntimeError('중간 요약 모델 준비 시간 초과')
                    self.stop_event.wait(1)
                if self.stop_event.is_set():
                    raise RuntimeError('중간 요약 중단')
                answers = []
                family = getattr(self.model, 'family', 'qwen')
                for offset in range(0, len(text), 800):
                    if self.stop_event.is_set():
                        raise RuntimeError('중간 요약 중단')
                    data = json.dumps({'messages': [
                        {'role': 'system', 'content': note_prompt(self.generation['live_items'])},
                        {'role': 'user', 'content': LOCAL_NOTE_TASKS['live'] + '\n\n' + text[offset:offset+800] + '\n' + no_think(family).strip()}],
                        **local_sampling(family), 'max_tokens': self.generation['live_tokens'],
                        'chat_template_kwargs': {'enable_thinking': False}}).encode()
                    req = urllib.request.Request(url + '/v1/chat/completions', data=data, headers={'Content-Type': 'application/json'})
                    with opener.open(req, timeout=600) as response:
                        choice = json.load(response)['choices'][0]
                    try:
                        answer = finish_answer(choice['message']['content'], choice.get('finish_reason'), '중간 요약 결과가 비어 있습니다.')
                    except ValueError as exc:
                        raise RuntimeError(str(exc)) from None
                    answers.append(answer)
                return '\n\n'.join(answers)
            finally:
                finished.set()
                monitor.join(timeout=2)
                self.terminate(proc)

    def run(self):
        work = self.folder / 'analysis'
        work.mkdir(exist_ok=True)
        summaries = work / 'live_summaries'
        summaries.mkdir(exist_ok=True)
        stt_retry_at = summary_retry_at = 0.0
        while not self.stop_event.is_set():
            stage = ''
            try:
                wavs = sorted((self.folder / 'audio').glob('*.wav'))
                binary, model, ready = self.available()
                pending = [w for w in wavs if not transcript_matches(work / ('part_' + w.stem + '.txt'), model)]
                completed = len(wavs) - len(pending)
                self.update(pending=len(pending), transcribed=completed, summaries=len(list(summaries.glob('*.json'))))
                memory = available_memory()
                stt_memory_ok = memory is None or memory >= 512 * 1024 * 1024
                try:  # the model file plus room for its context and llama-server itself
                    llm_need = self.model.path.stat().st_size + 600 * 1024 * 1024
                except OSError:
                    llm_need = 1800 * 1024 * 1024
                llm_memory_ok = memory is None or memory >= llm_need
                if pending and ready and binary and stt_memory_ok and time.monotonic() >= stt_retry_at:
                    stage = 'stt'
                    self.update(status='음성 인식 중', detail=f'{pending[0].name} (남은 녹음 {len(pending)}개)')
                    self.transcribe(pending[0], binary, model)
                    self.publish_transcript(wavs)
                    continue
                if pending:
                    if not binary or not ready:
                        self.update(status='음성 인식 대기', detail='Whisper가 아직 준비되지 않았습니다.')
                    elif not stt_memory_ok:
                        self.update(status='음성 인식 대기', detail='메모리가 부족해 잠시 멈췄습니다.')
                elif len(wavs) >= 12 and not self.api_config and self.model.status()['status'] == '준비됨' and not llm_memory_ok:
                    self.update(status='중간 요약 대기', detail='메모리가 부족해 잠시 멈췄습니다.')
                elif len(wavs) >= 12 and (self.api_config or self.model.status()['status'] == '준비됨') and time.monotonic() >= summary_retry_at:
                    llama = find_executable('LLAMA_SERVER', self.project, 'llama.cpp', 'llama-server')
                    # Fixed groups allow retries and deterministic reuse after interruption.
                    for start in range(0, len(wavs) - 11, 12):
                        end = start + 12
                        target = summaries / (wavs[end-1].stem + '.json')
                        if target.exists():
                            try:
                                existing = json.loads(target.read_text(encoding='utf-8'))
                                if existing.get('model') == model_key(model) and existing.get('generation', {'live_tokens':150,'live_items':3}) == {'live_tokens':self.generation['live_tokens'],'live_items':self.generation['live_items']}:
                                    continue
                            except (OSError, ValueError, TypeError):
                                pass
                        if not llama and not self.api_config:
                            self.update(status='중간 요약 대기', detail='llama-server 실행 파일을 찾을 수 없습니다.')
                            break
                        self.update(status='중간 요약 중', detail=f'녹음 {wavs[start].stem}~{wavs[end-1].stem}')
                        stage = 'llm'
                        result = self.summarize_batch(wavs, start, end, llama)
                        atomic_text(target, json.dumps({'first': wavs[start].name, 'last': wavs[end-1].name,
                                                       'text': result, 'model': model_key(model), 'generation': {'live_tokens':self.generation['live_tokens'],'live_items':self.generation['live_items']}}, ensure_ascii=False))
                        break
                    else:
                        self.update(status='대기 중', detail='')
                else:
                    self.update(status='대기 중', detail='')
            except Exception as exc:
                if not self.stop_event.is_set():
                    self.update(status='처리 오류', detail=str(exc)[:500])
                    if stage == 'llm':
                        summary_retry_at = time.monotonic() + 30
                    else:
                        stt_retry_at = time.monotonic() + 30
            self.stop_event.wait(1)
