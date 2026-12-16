"""Tesseract OCR as an alternative to the vision-language model."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time


def tesseract_environment():
    env = os.environ.copy()
    data = Path(__file__).resolve().parent / 'tools' / 'ocr-data'
    if not env.get('TESSDATA_PREFIX') and all((data / (lang + '.traineddata')).is_file() for lang in ('kor', 'eng')):
        env['TESSDATA_PREFIX'] = str(data)
    return env


def executable():
    configured = os.environ.get('TESSERACT')
    if configured:
        return shutil.which(configured) or (configured if Path(configured).is_file() else None)
    found = shutil.which('tesseract')
    if found:
        return found
    if os.name == 'nt':
        path = Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'Tesseract-OCR' / 'tesseract.exe'
        if path.is_file():
            return str(path)
    return None


def ocr_status():
    binary = executable()
    if not binary:
        return {'ready': False, 'detail': 'Tesseract가 없습니다. 설치 안내를 확인하세요.'}
    try:
        proc = subprocess.run([binary, '--list-langs'], capture_output=True, text=True, timeout=15,
                              env=tesseract_environment(),
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        langs = set(proc.stdout.splitlines())
        missing = {'kor', 'eng'} - langs
        if proc.returncode or missing:
            return {'ready': False, 'detail': 'OCR 언어 데이터가 필요합니다: ' + ', '.join(sorted(missing))}
        return {'ready': True, 'detail': '한국어 + 영어 OCR 준비됨'}
    except (OSError, subprocess.SubprocessError) as exc:
        return {'ready': False, 'detail': str(exc)[:300]}


def analyze_ocr(photos, work, update, register, cancel, on_text=None):
    on_text = on_text or (lambda piece: None)
    status = ocr_status()
    if not status['ready']:
        raise RuntimeError(status['detail'])
    binary = executable()
    cache = Path(work) / 'ocr'
    cache.mkdir(parents=True, exist_ok=True)
    result = {}
    for i, photo in enumerate(photos, 1):
        if cancel.is_set():
            raise RuntimeError('OCR 작업이 중단되었습니다.')
        digest = hashlib.sha256(photo.read_bytes()).hexdigest()
        cached = cache / (photo.stem + '.json')
        try:
            item = json.loads(cached.read_text(encoding='utf-8'))
            if item['sha256'] == digest and item['version'] == 1 and item['text']:
                result[photo.name] = item['text']
                on_text(f'[{photo.name}]\n{item["text"]}\n\n')
                continue
        except (OSError, ValueError, KeyError, TypeError):
            pass
        update('판서 분석 중', f'OCR {i} / {len(photos)}장 처리 중')
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        proc = subprocess.Popen([binary, str(photo), 'stdout', '-l', 'kor+eng', '--psm', '11'],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags,
                                env=tesseract_environment())
        register(proc)
        try:
            deadline = time.monotonic() + 300
            while True:
                try:
                    out, err = proc.communicate(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    if cancel.is_set() or time.monotonic() >= deadline:
                        proc.kill(); proc.communicate()
                        raise RuntimeError('OCR이 중단되었거나 시간을 초과했습니다.')
            if proc.returncode:
                raise RuntimeError('OCR 실패: ' + err.decode('utf-8', errors='replace')[-700:])
            text = out.decode('utf-8', errors='replace').replace('\r\n', '\n').replace('\r', '').strip() or '[읽을 수 있는 문자를 찾지 못했습니다.]'
            item = {'version': 1, 'sha256': digest, 'text': text}
            temp = cached.with_suffix('.tmp')
            temp.write_text(json.dumps(item, ensure_ascii=False), encoding='utf-8')
            temp.replace(cached)
            result[photo.name] = text
            on_text(f'[{photo.name}]\n{text}\n\n')  # Tesseract answers whole; the page types it out
        finally:
            if proc.poll() is None:
                proc.kill(); proc.communicate()
            register(None)
    return result
