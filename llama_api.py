"""OpenAI-compatible Llama API requests; credentials stay on the server."""
import json
import re
import base64
import ipaddress
import urllib.error
import urllib.parse
import urllib.request
from generation_settings import note_prompt, vision_prompt


def own_network(host):
    """An address on this machine, the local network or a Tailscale network (100.64.0.0/10)."""
    try:
        address = ipaddress.ip_address(host or '')
    except ValueError:
        return host == 'localhost'
    return address.is_loopback or address.is_private or address in ipaddress.ip_network('100.64.0.0/10')


def key_optional(url):
    """A server on the user's own network (llama-server, Strata) usually runs without a key."""
    try:
        return own_network(urllib.parse.urlsplit(url).hostname)
    except ValueError:
        return False


def validate_config(url, model):
    """The key goes only to the official Llama API, Groq, or an OpenAI-compatible server on the user's own network."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        raise ValueError('API 주소를 확인하세요.') from None
    official = parts.scheme == 'https' and parts.hostname in ('api.llama.com', 'api.groq.com') and port in (None, 443)
    own = parts.scheme in ('http', 'https') and own_network(parts.hostname)
    if not (official or own) or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError('API 주소는 공식 Llama API, Groq의 HTTPS 주소이거나 내 네트워크(사설 IP, Tailscale 100.x, localhost)의 서버여야 합니다.')
    if not model or len(model) > 200 or len(url) > 1000:
        raise ValueError('API 모델명과 주소를 확인하세요.')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, 'API redirect refused', headers, fp)


LOOP_NOTE = '\n[같은 내용이 반복되어 여기서 멈췄습니다]\n'


def find_loop(text):
    """If the text ends in a repeating block, return the length to keep (one copy of it); else None.

    Digits are compared as one class so a numbered list that repeats ("1. X", "2. X") still counts.
    A block that spans lines must repeat 3 times (2 when it is a long paragraph); one inside a line, 6 times.
    Blocks without two letters or digits (table rules, "----") never count.
    """
    tail = text[-2400:]
    norm = ''.join('0' if c.isdigit() else c for c in tail).rstrip()
    n = len(norm)
    for period in range(2, min(400, n // 2) + 1):
        unit = norm[n - period:]
        if sum(c.isalnum() for c in unit) < 2:
            continue
        need = (2 if period >= 80 else 3) if '\n' in unit else 6
        if n < need * period:
            continue
        if all(norm[n - (k + 1) * period:n - k * period] == unit for k in range(1, need)):
            copies = need  # swallow any further earlier copies too, then keep one
            while n - (copies + 1) * period >= 0 and norm[n - (copies + 1) * period:n - copies * period] == unit:
                copies += 1
            start = n - copies * period
            keep = start + period
            # the repeat may straddle a boundary (a copy ending in a blank line): text just before the first
            # full copy that matches the end of the block is the first copy, so keep up to there instead
            lead = min(start, period - 1)
            if lead >= period // 2 and norm[start - lead:start] == unit[period - lead:]:
                keep = start + (period - lead)
            keep += len(text) - len(tail)
            if '\n' in unit and text[keep:keep + 1] not in ('', '\n'):
                line_end = text.rfind('\n', 0, keep)  # never stop halfway through a line
                if line_end > 0:
                    keep = line_end
            return keep
    return None


def tidy_cut(text):
    """End a reply that hit the token limit at its last whole line or sentence instead of mid-word."""
    text = text.rstrip()
    keep = None
    lines = text.split('\n')
    if len(lines) > 1 and len(text) - len(lines[-1]) >= len(text) * 0.6:
        keep = '\n'.join(lines[:-1]).rstrip()  # drop the unfinished last line
    else:
        end = max(text.rfind(mark) for mark in ('다.', '요.', '. ', '.\n', '!', '?'))
        if end >= len(text) * 0.5:
            keep = text[:end + (2 if text[end:end + 2] in ('다.', '요.') else 1)].rstrip()
    text = keep or text
    # a heading or an empty list marker left at the end with nothing under it
    lines = text.split('\n')
    while len(lines) > 1 and (lines[-1].lstrip().startswith('#') or lines[-1].strip() in ('', '-', '*', '---')
                              or lines[-1].rstrip().endswith(':')  # a label ("2. **그래프**:") with nothing after it
                              or bare_title(lines)):
        lines.pop()
    return '\n'.join(lines).rstrip()


TITLE = re.compile(r'\s*(\d+[.)]|[-*+])\s+\*\*[^*\n]+\*\*\s*:?\s*$')


def bare_title(lines):
    """The last line is a list item that is only a bold title ("4. **a, b**") while the item before it had
    text under it: its own text is what the length limit cut off."""
    if not TITLE.match(lines[-1]):
        return False
    for i in range(len(lines) - 2, -1, -1):
        if TITLE.match(lines[i]):
            return i + 1 < len(lines) - 1 and lines[i + 1].startswith((' ', '\t'))
    return False


def read_stream(response, on_text, cancel=None, seen=None):
    """Read an OpenAI-style server-sent event stream; returns (text, finish_reason).

    A reply caught repeating itself is cut to one copy and reported as finish_reason 'loop'; leaving the
    stream early closes the connection, which makes llama-server stop generating."""
    parts, finish, checked = [], None, 0
    for raw in response:
        if cancel is not None and cancel.is_set():
            raise RuntimeError('강의 노트 만들기가 중단되었습니다.')
        line = raw.decode('utf-8', errors='replace').strip()
        if not line.startswith('data:'):
            continue
        data = line[5:].strip()
        if data == '[DONE]':
            break
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        if chunk.get('error'):
            raise RuntimeError('모델 오류: ' + str(chunk['error'])[:500])
        for choice in chunk.get('choices') or []:
            if seen is not None and (choice.get('delta') or {}).get('reasoning_content'):
                seen['reasoning'] = True
            piece = (choice.get('delta') or {}).get('content') or ''
            if piece:
                parts.append(piece)
                on_text(piece)
            finish = choice.get('finish_reason') or finish
        text = ''.join(parts)
        if len(text) - checked >= 8:
            checked = len(text)
            keep = find_loop(text)
            if keep is not None:
                on_text(LOOP_NOTE)
                return text[:keep].rstrip(), 'loop'
    return ''.join(parts), finish


def finish_answer(answer, finish_reason, empty='서버가 빈 답을 보냈습니다.'):
    """Clean a finished reply: one copy of any repeated block, and a whole last sentence when it was cut."""
    answer = answer.strip()
    keep = find_loop(answer)
    if keep is not None:
        answer = answer[:keep].rstrip()
    elif finish_reason == 'length':
        answer = tidy_cut(answer)
    if not answer:
        raise ValueError(empty)
    return answer


def complete(config, text, label, max_tokens=175, max_items=4, on_text=None, cancel=None, system=None):
    validate_config(config['url'], config['model'])
    if not config.get('key') and not key_optional(config['url']):
        raise ValueError('설정 화면의 API 연결에 키를 입력하세요.')
    payload = {'model': config['model'], 'messages': [
        {'role': 'system', 'content': system or note_prompt(max_items)},
        {'role': 'user', 'content': label + '\n\n' + text}], 'temperature': 0.2, 'max_tokens': max_tokens}
    return request_completion(config, payload, on_text, cancel)


def request_completion(config, payload, on_text=None, cancel=None):
    """Send a chat completion; with on_text the answer is streamed piece by piece as it is generated."""
    validate_config(config['url'], config['model'])
    if not config.get('key') and not key_optional(config['url']):
        raise ValueError('설정 화면의 API 연결에 키를 입력하세요.')
    if on_text:
        payload = dict(payload, stream=True)
    if own_network(urllib.parse.urlsplit(config['url']).hostname):
        # a thinking model on the user's own server would spend the whole token limit thinking and leave the
        # answer empty; official APIs reject unknown fields, so this is sent only to own-network servers
        payload = {'reasoning_effort': 'none', 'chat_template_kwargs': {'enable_thinking': False}, **payload}
    request = urllib.request.Request(config['url'].rstrip('/') + '/chat/completions',
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json', **({'Authorization': 'Bearer ' + config['key']} if config.get('key') else {})})
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=60) as response:
            seen = {}
            if on_text and 'event-stream' in response.headers.get('Content-Type', ''):
                text, finish = read_stream(response, on_text, cancel, seen)
            else:
                choice = json.load(response)['choices'][0]
                text, finish = choice['message'].get('content') or '', choice.get('finish_reason')
                seen['reasoning'] = bool(choice['message'].get('reasoning_content'))
        if not text.strip() and seen.get('reasoning'):
            raise RuntimeError('모델이 생각하다가 길이 제한에 걸려 답을 쓰지 못했습니다. 서버에서 생각 모드를 끄거나 출력 길이 설정을 늘리세요.')
        answer = finish_answer(text, finish)
        if on_text and 'event-stream' not in response.headers.get('Content-Type', ''):
            on_text(answer)
        return answer
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'Llama API 요청 실패 (HTTP {exc.code}){server_reason(exc)}. 주소, 모델명, API 키를 확인하세요.') from None
    except urllib.error.URLError:
        raise RuntimeError('외부 서버에 연결하지 못했습니다. 서버가 켜져 있는지와 주소를 확인하세요.') from None


def server_reason(exc):
    """The server's own explanation from an OpenAI-style error body, shortened; empty when there is none."""
    try:
        body = json.loads(exc.read(4096).decode('utf-8', errors='replace'))
        error = body.get('error', body)
        message = error.get('message') if isinstance(error, dict) else error
    except (OSError, ValueError, AttributeError):
        return ''
    message = ' '.join(str(message or '').split())[:300]
    return f': {message}' if message else ''


def analyze_image(config, image, max_tokens=175, max_lines=4, on_text=None, cancel=None):
    if len(image) > 14 * 1024 * 1024:
        raise ValueError('사진이 너무 큽니다. 14MB 이하의 사진을 사용하세요.')
    encoded = base64.b64encode(image).decode('ascii')
    payload = {'model': config['model'], 'messages': [{'role': 'user', 'content': [
        {'type': 'text', 'text': vision_prompt(max_lines)},
        {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + encoded}}]}],
        'temperature': 0.1, 'max_tokens': max_tokens}
    return request_completion(config, payload, on_text, cancel)


def stale(text):
    """A cached reply saved before the loop guard: it repeats itself or carries the old cut-off notice."""
    return '[출력 길이 제한' in text or find_loop(text.split('\n[출력 길이 제한')[0]) is not None
