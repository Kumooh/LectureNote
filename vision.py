"""Run a local multimodal model on each retained lecture photograph."""
import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import time
import urllib.request
from generation_settings import vision_prompt
from generation_settings import local_sampling, vision_instruction, ocr_html_to_text
from llama_api import finish_answer, read_stream, stale


def analyze_photos(photos, work, binary, model, projector, update, register, cancel, tokens=175, lines=4, on_text=None, family='qwen'):
    on_text = on_text or (lambda piece: None)
    work = Path(work)
    # New limits and prompt require fresh results; preserve previous v1 cache.
    cache = work / 'vision_v2'
    cache.mkdir(parents=True, exist_ok=True)
    result = {}
    pending = []
    for photo in photos:
        digest = hashlib.sha256(photo.read_bytes()).hexdigest()
        cached = cache / (photo.stem + '.json')
        try:
            item = json.loads(cached.read_text(encoding='utf-8'))
            if item['sha256'] == digest and item['version'] == 2 and item.get('tokens', 175) == tokens and item.get('lines', 4) == lines and item.get('model', Path(model).name) == Path(model).name and item['text'].strip() and not stale(item['text']):
                result[photo.name] = item['text']
                on_text(f'[{photo.name}]\n{item["text"].strip()}\n\n')
                continue
        except (OSError, ValueError, KeyError, TypeError):
            pass
        pending.append((photo, digest, cached))
    if not pending:
        return result

    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    server = None
    with (work / 'vision-server.log').open('wb') as log:
        try:
            server = subprocess.Popen([binary, '-m', str(model), '--mmproj', str(projector), '--host', '127.0.0.1', '--port', str(port), '-c', '4096', '-t', '4', '--parallel', '1', '-ngl', '0', '--image-max-tokens', '384'], stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
            register(server)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            url = f'http://127.0.0.1:{port}'
            deadline = time.monotonic() + 300
            update('판서 분석 중', '판서 분석 모델을 불러오는 중')
            while True:
                if cancel.is_set():
                    raise RuntimeError('판서 분석이 중단되었습니다.')
                if server.poll() is not None:
                    raise RuntimeError('판서 분석 모델을 실행하지 못했습니다. analysis/vision-server.log를 확인하세요.')
                try:
                    with opener.open(url + '/health', timeout=2) as response:
                        if response.status == 200:
                            break
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    raise RuntimeError('판서 분석 모델이 제때 준비되지 않았습니다.')
                time.sleep(1)
            for index, (photo, digest, cached) in enumerate(pending, 1):
                if cancel.is_set():
                    raise RuntimeError('판서 분석이 중단되었습니다.')
                update('판서 분석 중', f'{index} / {len(pending)}장 분석 중 (기존 결과 {len(photos)-len(pending)}장)')
                encoded = base64.b64encode(photo.read_bytes()).decode('ascii')
                payload = {'messages': [{'role': 'user', 'content': [
                    {'type': 'text', 'text': vision_instruction(lines, family)},
                    {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + encoded}}]}],
                    **local_sampling(family, vision=True), 'max_tokens': tokens, 'stream': True, 'chat_template_kwargs': {'enable_thinking': False}}
                request = urllib.request.Request(url + '/v1/chat/completions', data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
                on_text(f'[{photo.name}]\n')
                # Streamed so the page shows the description as it is written; the timeout is per read.
                with opener.open(request, timeout=1800) as response:
                    if 'event-stream' in (getattr(response, 'headers', None) or {}).get('Content-Type', ''):
                        text, finish = read_stream(response, on_text, cancel)
                        choice = {'finish_reason': finish}
                    else:  # a server that ignores "stream" answers in one piece
                        choice = json.load(response)['choices'][0]
                        text = choice['message']['content']
                        on_text(text)
                on_text('\n\n')
                try:
                    text = finish_answer(text, choice.get('finish_reason'), f'{photo.name}: 판서 분석 결과가 비어 있습니다.')
                except ValueError as exc:
                    raise RuntimeError(str(exc)) from None
                if family == 'surya':
                    text = ocr_html_to_text(text) or text
                item = {'version': 2, 'sha256': digest, 'tokens': tokens, 'lines': lines, 'model': Path(model).name, 'text': text}
                temp = cached.with_suffix('.tmp')
                temp.write_text(json.dumps(item, ensure_ascii=False), encoding='utf-8')
                temp.replace(cached)
                result[photo.name] = text
        finally:
            if server and server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
            register(None)
    return result
