"""Generation limits shared by local and remote inference."""
DEFAULTS = {
    'final_tokens': 350, 'segment_tokens': 175, 'live_tokens': 150, 'vision_tokens': 175,
    'summary_items': 4, 'live_items': 3, 'vision_lines': 4, 'final_items': 6,
}
RANGES = {
    'final_tokens': (32, 2048), 'segment_tokens': (32, 1024),
    'live_tokens': (32, 1024), 'vision_tokens': (32, 1024),
    'summary_items': (1, 30), 'live_items': (1, 30), 'vision_lines': (1, 30), 'final_items': (1, 30),
}
LABELS = {'final_tokens':'최종 노트 토큰', 'segment_tokens':'구간 요약 토큰',
          'live_tokens':'실시간 요약 토큰', 'vision_tokens':'판서 분석 토큰',
          'summary_items':'구간 요약 항목 수', 'live_items':'실시간 요약 항목 수', 'vision_lines':'판서 분석 줄 수',
          'final_items':'최종 노트 항목 수'}


def validate(values):
    if not isinstance(values, dict):
        raise ValueError('출력 제한 설정이 올바르지 않습니다.')
    result = dict(DEFAULTS)
    for key, (low, high) in RANGES.items():
        value = values.get(key, result[key])
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{LABELS[key]}은(는) {low}~{high} 사이의 정수여야 합니다.")
        result[key] = value
    return result


# Sampling for the local quantized Qwen models. The model cards' presence_penalty 1.5 (with top_k 20, top_p 0.8)
# is what stops the same line coming back again and again; their temperature 0.7 made the 0.8B vision model
# invent formulas that are not on the board, so the temperature stays low for faithful reading.
LOCAL_SAMPLING = {'temperature': 0.2, 'top_p': 0.8, 'top_k': 20, 'min_p': 0.0, 'presence_penalty': 1.5}
# Liquid AI's recommendation for LFM2; presence_penalty 1.5 makes these small models drift
LFM_SAMPLING = {'temperature': 0.3, 'min_p': 0.15, 'repeat_penalty': 1.05}


def local_sampling(family, vision=False):
    if family == 'surya':
        return {'temperature': 0.0, 'top_p': 0.1}  # the surya package's own request settings
    if family == 'lfm':
        # photos: greedy, which kept the 450M vision model in Korean where 0.1 sometimes did not
        return {'temperature': 0.0, 'repeat_penalty': 1.05} if vision else dict(LFM_SAMPLING)
    return dict(LOCAL_SAMPLING)


def vision_instruction(lines, family):
    """The photo request. LFM2.5-VL drifts into English or Chinese unless the request opens with the
    language (tried on board and slide photos; a system message made it loop instead)."""
    if family == 'surya':
        # Surya's training-time prompt, word for word (surya/inference/prompts.py); it answers in HTML
        return 'OCR this block image to HTML.'
    if family == 'lfm':
        return '답은 한국어로만 쓰세요(영어·중국어 설명 금지). ' + vision_prompt(lines) + ' 사진에 쓰인 글자와 수식은 그대로 옮기세요.'
    return vision_prompt(lines) + no_think(family)


def ocr_html_to_text(html):
    """Surya writes blocks as HTML with <math> for formulas: keep the words, line breaks and LaTeX."""
    import html as entities
    import re
    text = re.sub(r'<math[^>]*>(.*?)</math>', r'$\1$', html, flags=re.S)
    text = re.sub(r'<br\s*/?>|</(p|div|li|h[1-6]|tr|pre|caption)>', '\n', text)
    text = re.sub(r'</t[dh]>', ' | ', text)
    text = entities.unescape(re.sub(r'<[^>]+>', '', text))
    lines = (re.sub(r'[ \t]+', ' ', line).strip(' |') for line in text.splitlines())
    return '\n'.join(line for line in lines if line)


def no_think(family):
    """Qwen3 turns its thinking off with /no_think; other models would read it as part of the text."""
    return ' /no_think' if family == 'qwen' else ''


# Lecture-note prompts. The input is speech recognition output plus text read from board photos, each
# under a source tag such as [녹음 1 / 3] or [판서 사진 000004.jpg]; without being told otherwise, models
# describe those sources ("사진 4에는 … 표시되어 있음") instead of teaching the content.
NOTE_ROLE = ('당신은 강의를 듣지 못한 학생이 복습할 수 있도록 강의 노트를 쓰는 조교입니다. '
             '입력은 강의 녹음을 자동으로 받아쓴 글과 칠판·슬라이드 사진에서 자동으로 읽어 낸 글입니다. '
             "받아쓰기에는 잘못 들린 말이 많으니(예: '세제국'은 '세제곱', '가타'는 '같아') 판서와 문맥으로 바로잡아 쓰세요. "
             "노트에는 강의 내용만 쓰고 '녹음', '사진', '판서 사진 몇 번', '인식', '구간' 같은 자료 출처나 처리 과정은 언급하지 마세요. "
             "입력에 없는 내용은 지어내지 말고, 끝내 알 수 없는 부분만 '(불확실)'로 짧게 표시하세요. "
             '수식은 $...$로 쓰고 한국어로 작성하세요.')
NOTE_TASKS = {
    'segment': '아래는 강의의 한 부분입니다. 이 부분에서 다룬 개념, 정의, 공식, 예제와 풀이 과정(중간 식 포함), 강조한 점을 빠짐없이 마크다운 목록으로 정리하세요.',
    'live': '아래는 수업 중 방금 지나간 약 2분 동안의 강의 말입니다. 이 부분에서 다룬 개념, 공식, 풀이 과정과 강조한 점을 마크다운 목록으로 정리하세요.',
    'merge': '아래는 같은 강의의 부분별 노트입니다. 개념과 풀이 과정은 빠뜨리지 말고 겹치는 내용만 합쳐 하나의 노트로 정리하세요.',
    'final': ('아래 부분별 노트를 바탕으로 최종 강의 노트를 마크다운으로 작성하세요. 형식: '
              '`# 제목`(강의 주제), `## 핵심 개념`(정의와 공식), `## 주요 설명`(예제와 풀이 과정을 단계별로, 식 포함), '
              '`## 복습할 내용`(기억할 점이나 스스로 풀어 볼 문제 3~5개).'),
}
# Small local models (0.6B to 1.7B on the Pi) loop or ramble without a hard limit, so they keep short lists.
LOCAL_NOTE_TASKS = {
    'segment': '아래 강의 내용에서 핵심 개념과 풀이 과정을 정리하세요.',
    'live': '아래 강의 말에서 핵심 개념과 풀이 과정을 정리하세요.',
    'merge': '아래 부분별 노트를 중요한 정보와 관계를 보존해 더 짧게 합치세요.',
    'final': '제목과 핵심 개념, 주요 설명, 복습할 내용을 포함하여 강의 노트를 작성하세요.',
}


def note_prompt(items=None):
    """System prompt for lecture notes; with items, the short form for small local models."""
    if items is None:
        return NOTE_ROLE + ' 같은 내용을 반복하지 말고, 노트를 다 쓰면 바로 끝내세요.'
    return (NOTE_ROLE + f' 최대 {items}개 항목과 항목당 한 문장으로 정리하세요. '
            '같은 내용을 반복하지 말고, 마지막 항목을 쓴 뒤 바로 끝내세요.')


def vision_prompt(lines):
    return (f'사진의 판서와 슬라이드에서 읽히는 핵심 글자와 수식을 최대 {lines}줄로 추출하세요. 읽을 수 없는 내용은 추측하지 마세요. '
            '같은 줄을 반복하지 마세요.')
