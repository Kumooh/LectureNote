"""Cache remote visual analysis per image, provider and model."""
import hashlib
import json
from pathlib import Path
from llama_api import analyze_image, stale


def analyze_photos_api(photos, work, config, update, cancel, tokens=175, lines=4, on_text=None):
    on_text = on_text or (lambda piece: None)
    cache = Path(work) / 'vision_api_v1'
    cache.mkdir(parents=True, exist_ok=True)
    results = {}
    for index, photo in enumerate(photos, 1):
        if cancel.is_set():
            raise RuntimeError('판서 분석이 중단되었습니다.')
        image = photo.read_bytes()
        digest = hashlib.sha256(image).hexdigest()
        identity = hashlib.sha256((config['url'] + '\n' + config['model'] + f'\n{tokens}\n{lines}').encode()).hexdigest()
        cached = cache / (photo.stem + '.json')
        try:
            item = json.loads(cached.read_text(encoding='utf-8'))
            if item['sha256'] == digest and item['identity'] == identity and item['text'].strip() and not stale(item['text']):
                results[photo.name] = item['text']
                on_text(f'[{photo.name}]\n{item["text"].strip()}\n\n')
                continue
        except (OSError, ValueError, KeyError, TypeError):
            pass
        update('판서 분석 중', f'사진 {index} / {len(photos)}')
        on_text(f'[{photo.name}]\n')
        text = analyze_image(config, image, max_tokens=tokens, max_lines=lines, on_text=on_text, cancel=cancel)
        on_text('\n\n')
        if cancel.is_set():
            raise RuntimeError('판서 분석이 중단되었습니다.')
        temp = cached.with_suffix('.tmp')
        temp.write_text(json.dumps({'sha256': digest, 'identity': identity, 'text': text}, ensure_ascii=False), encoding='utf-8')
        temp.replace(cached)
        results[photo.name] = text
    return results
