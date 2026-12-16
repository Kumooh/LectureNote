"""Download a pinned Qwen model without blocking lecture capture."""
import hashlib
import json
from pathlib import Path
import threading
import urllib.request

NAME = 'Qwen3-1.7B-Q4_K_M.gguf'
URL = ('https://huggingface.co/ggml-org/Qwen3-1.7B-GGUF/resolve/'
       'daeb8e2d528a760970442092f6bf1e55c3b659eb/' + NAME)
SHA256 = 'd2387ca2dbfee2ffabce7120d3770dadca0b293052bc2f0e138fdc940d9bc7b5'
WHISPER_NAME = 'ggml-base.bin'
WHISPER_URL = ('https://huggingface.co/ggerganov/whisper.cpp/resolve/'
               '5359861c739e955e79d9a303bcbc70fb988958b1/' + WHISPER_NAME)
WHISPER_SHA256 = '60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe'
WHISPER_MODELS = {
    'base': (WHISPER_NAME, WHISPER_SHA256),
    'tiny': ('ggml-tiny.bin', 'be07e048e1e599ad46341c8d2a135645097a538221678b7acdd1b1919c6e1b21'),
}
WHISPER_BASE_URL = 'https://huggingface.co/ggerganov/whisper.cpp/resolve/5359861c739e955e79d9a303bcbc70fb988958b1/'
VISION_NAME = 'Qwen3.5-0.8B-Q4_K_M.gguf'
VISION_PROJECTOR_NAME = 'mmproj-BF16.gguf'
VISION_BASE_URL = 'https://huggingface.co/unsloth/Qwen3.5-0.8B-GGUF/resolve/main/'
VISION_SHA256 = 'bd258782e35f7f458f8aced1adc053e6e92e89bc735ba3be89d38a06121dc517'
VISION_PROJECTOR_SHA256 = 'd312c4d02fd46eea7a16e4f3bbb58840e6222209322ca1e33ca03247ad8935d6'

# Local models to choose from. 'family' picks how they are asked: Qwen3 needs /no_think and its own
# sampling; LFM2 (Liquid AI) has no thinking mode and wants a low temperature with min_p.
_QWEN06 = 'https://huggingface.co/ggml-org/Qwen3-0.6B-GGUF/resolve/afe8ad3577aa22500b3cd1c880f153b3b0e1cae8/'
# Q4_0, not Q4_K_M: llama.cpp repacks Q4_0 for ARM's dot-product instructions, so on a Raspberry Pi 5 it
# reads the lecture text about 1.5 times as fast (78 against 52 tokens/s) and loads from a smaller file.
_QWEN17 = 'https://huggingface.co/unsloth/Qwen3-1.7B-GGUF/resolve/d7f544eead698dbd1f15126ef60b45a1e1933222/'
_LFM700 = 'https://huggingface.co/LiquidAI/LFM2-700M-GGUF/resolve/fd39e80d7a5ac61494ffff577e61bbbfddbd0d02/'
_LFMVL = 'https://huggingface.co/LiquidAI/LFM2.5-VL-450M-GGUF/resolve/1abed04b6fe71314d8c446a1371c03d7c332266d/'
# Surya OCR 2.5 (0.69B) from Datalab: Q8_0 and its visual projector, both from the official GGUF repository
_SURYA = 'https://huggingface.co/datalab-to/surya-ocr-2.5-gguf/resolve/bb8e8dc4ee1dd3609bf31b3f738d70589ffb7ec2/'
LLM_MODELS = {
    'qwen3-1.7b': {'label': 'Qwen3 1.7B (기본)', 'family': 'qwen', 'size': 1056782912,
                   'name': 'Qwen3-1.7B-Q4_0.gguf', 'url': _QWEN17 + 'Qwen3-1.7B-Q4_0.gguf',
                   'sha256': 'c876f159707a4e4f70e045106c69db15bfc935a4981706fd4f65c6e7ea1e81c5'},
    'qwen3-0.6b': {'label': 'Qwen3 0.6B (빠름, 가벼움)', 'family': 'qwen', 'size': 428970080,
                   'name': 'Qwen3-0.6B-Q4_0.gguf', 'url': _QWEN06 + 'Qwen3-0.6B-Q4_0.gguf',
                   'sha256': 'da2572f16c06133561ce56accaa822216f2391ef4d37fba427801cd6736417d4'},
    'lfm2-700m': {'label': 'LFM2 700M (빠름)', 'family': 'lfm', 'size': 468624320,
                  'name': 'LFM2-700M-Q4_K_M.gguf', 'url': _LFM700 + 'LFM2-700M-Q4_K_M.gguf',
                  'sha256': '684e8406dc13321452b3f6aeca432776e2a6a7e1ad6c23f7887b8fe3efbe2efa'},
}
VLM_MODELS = {
    'qwen3.5-0.8b': {'label': 'Qwen3.5 0.8B (기본)', 'family': 'qwen', 'size': 532517120 + 207346528,
                     'name': VISION_NAME, 'url': VISION_BASE_URL + VISION_NAME, 'sha256': VISION_SHA256,
                     'projector': (VISION_PROJECTOR_NAME, VISION_BASE_URL + VISION_PROJECTOR_NAME, VISION_PROJECTOR_SHA256)},
    'lfm2.5-vl-450m': {'label': 'LFM2.5-VL 450M (빠름, 가벼움)', 'family': 'lfm', 'size': 229313568 + 189126080,
                       'name': 'LFM2.5-VL-450M-Q4_K_M.gguf', 'url': _LFMVL + 'LFM2.5-VL-450M-Q4_K_M.gguf',
                       'sha256': '1093f1331319199bbcacdbd7ecc9aa6e5678db6b55073948d0f508be90c8ab68',
                       'projector': ('mmproj-LFM2.5-VL-450m-F16.gguf', _LFMVL + 'mmproj-LFM2.5-VL-450m-F16.gguf',
                                     '51b458cfdbc736982145a35f798ce37611af0aab639e58b33473ba0c7815fd99')},
    'surya-ocr-2.5': {'label': 'Surya OCR 2.5 (글자·수식 인식)', 'family': 'surya',
                      'size': 628680096 + 207345920,
                      'name': 'surya-2.5-Q8_0.gguf', 'url': _SURYA + 'surya-2.5-Q8_0.gguf',
                      'sha256': '5ab34c76845f66d2882ec5c89735894b700e0a7decd08898ab962b2afb9aca57',
                      'projector': ('surya-2.5-mmproj.gguf', _SURYA + 'surya-2.5-mmproj.gguf',
                                    'f245dbf784cf73683a273a37fefae0d0d7983b083a5d2fecf9309476f861f659'),
                      # The published encoder is BF16, which the Raspberry Pi 5 CPU has no instructions for:
                      # converted once to Q8_0 here it encodes a photo in 7 s instead of 69 s and reads the same.
                      'projector_q8_0': ('surya-2.5-mmproj-q8_0.gguf',
                                         'f643a885a2dc3c89e7723d8f6c8c4e10aea72fab6adfd9d51b77c6f2ed3d9444')},
}


def quantize_projector(source, target):
    """Write a BF16 vision projector as Q8_0 (its 2D matrices; everything else F16/F32), the same bytes every time."""
    import sys
    gguf_py = Path(__file__).resolve().parent / 'tools' / 'llama.cpp' / 'gguf-py'
    if gguf_py.is_dir() and str(gguf_py) not in sys.path:
        sys.path.insert(0, str(gguf_py))
    try:
        import numpy as np
        from gguf import GGUFReader, GGUFWriter, GGMLQuantizationType as T, GGUFValueType as V
        from gguf.quants import quantize, dequantize
    except ImportError as exc:
        raise ValueError(f'이미지 인코더 변환에 필요한 모듈이 없습니다({exc.name}). setup-ai.sh로 llama.cpp를 설치하세요.') from None
    reader = GGUFReader(source)
    writer = GGUFWriter(target, reader.fields['general.architecture'].contents())
    for name, field in reader.fields.items():
        if name.startswith('GGUF.') or name == 'general.architecture':
            continue
        kind = field.types[0]
        if kind == V.ARRAY:
            writer.add_array(name, field.contents())
        elif kind == V.STRING:
            writer.add_string(name, field.contents())
        else:
            writer.add_key_value(name, field.contents(), kind)
    for tensor in reader.tensors:
        shape = [int(x) for x in reversed(tensor.shape)]
        if tensor.tensor_type == T.BF16:
            data = dequantize(tensor.data, T.BF16).reshape(shape).astype(np.float32)
            if len(shape) == 2 and shape[-1] % 32 == 0 and 'patch' not in tensor.name and 'pos' not in tensor.name:
                packed = quantize(data, T.Q8_0)
                writer.add_tensor(tensor.name, packed, raw_shape=packed.shape, raw_dtype=T.Q8_0)
            else:
                writer.add_tensor(tensor.name, data.astype(np.float16))
        elif tensor.tensor_type == T.F32:
            writer.add_tensor(tensor.name, np.asarray(tensor.data).reshape(shape))
        else:
            writer.add_tensor(tensor.name, tensor.data, raw_dtype=tensor.tensor_type)
    writer.write_header_to_file()
    writer.write_kv_data_to_file()
    writer.write_tensors_to_file()
    writer.close()


class ModelDownload:
    def __init__(self, directory, mock=False, name=None, url=None, sha256=None, autostart=True, family='qwen', quantized=None):
        """quantized=(file name, sha256): download as usual, then use a Q8_0 copy made from the download."""
        self.family = family
        self.source = None
        if quantized:
            self.source = ModelDownload(directory, name=name, url=url, sha256=sha256, autostart=False)
            name, sha256 = quantized
        self.directory = Path(directory)
        self.path = self.directory / (name or NAME)
        self.url = url or URL
        self.sha256 = sha256 or SHA256
        self.lock = threading.Lock()
        self.worker = None
        self.state = {'status': '테스트 모드' if mock else '대기', 'downloaded': 0, 'total': None, 'error': None}
        if not mock and autostart:
            self.start()

    def update(self, **values):
        with self.lock:
            self.state.update(values)

    def status(self):
        with self.lock:
            return dict(self.state)

    def start(self):
        with self.lock:
            if self.worker and self.worker.is_alive():
                return
            self.state.update(status='확인 중', downloaded=0, total=None, error=None)
            self.worker = threading.Thread(target=self.run, daemon=True)
            self.worker.start()

    @staticmethod
    def digest(path, progress=None):
        digest = hashlib.sha256()
        done = 0
        with path.open('rb') as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b''):
                digest.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done)
        return digest.hexdigest()

    # A file that passed the SHA-256 check once is remembered by size and modification time,
    # so a restart does not re-read gigabytes from the SD card. Any change to the file re-checks it.
    def stamp_path(self):
        return self.path.with_name(self.path.name + '.verified')

    def fingerprint(self):
        info = self.path.stat()
        return {'sha256': self.sha256, 'size': info.st_size, 'mtime_ns': info.st_mtime_ns}

    def remembered(self):
        try:
            return json.loads(self.stamp_path().read_text(encoding='utf-8')) == self.fingerprint()
        except (OSError, ValueError):
            return False

    def remember(self):
        try:
            self.stamp_path().write_text(json.dumps(self.fingerprint()), encoding='utf-8')
        except OSError:
            pass  # only an optimisation; the next start checks the file again

    def verified(self):
        if self.remembered():
            return True
        size = self.path.stat().st_size
        self.update(total=size, downloaded=0)
        if self.digest(self.path, lambda done: self.update(downloaded=done)) != self.sha256:
            return False
        self.remember()
        return True

    def run(self):
        temp = self.path.with_name(self.path.name + '.part')
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            if self.path.is_file() and self.verified():
                self.update(status='준비됨', downloaded=self.path.stat().st_size, total=None, error=None)
                return
            if self.source:
                self.make_quantized(temp)
                return
            self.update(status='다운로드 중', downloaded=0, total=None)
            req = urllib.request.Request(self.url, headers={'User-Agent': 'lecture-capture/1.0'})
            digest = hashlib.sha256()
            with urllib.request.urlopen(req, timeout=30) as response, temp.open('wb') as output:
                size = response.headers.get('Content-Length')
                total = int(size) if size and size.isdigit() else None
                self.update(total=total)
                downloaded = 0
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
                    digest.update(chunk)
                    downloaded += len(chunk)
                    self.update(downloaded=downloaded)
            self.update(status='파일 확인 중')
            if digest.hexdigest() != self.sha256:
                raise ValueError('파일 검증에 실패했습니다. 네트워크를 확인하고 다시 시도하세요.')
            # Preserve any existing file that failed verification.
            if self.path.exists():
                backup = self.path.with_name(self.path.name + '.invalid')
                if backup.exists():
                    raise FileExistsError(f'기존 모델 백업 파일이 있습니다: {backup}')
                self.path.replace(backup)
            temp.replace(self.path)
            self.remember()
            self.update(status='준비됨', total=None, error=None)
        except (OSError, ValueError) as exc:
            self.update(status='오류', error=str(exc))

    def make_quantized(self, temp):
        source = self.source
        source.update = lambda **values: (source.state.update(values), self.update(**{k: v for k, v in values.items() if k != 'status' or v != '준비됨'}))
        source.run()
        if source.status()['status'] != '준비됨':
            raise ValueError(source.status()['error'] or '이미지 인코더를 받지 못했습니다.')
        self.update(status='변환 중', downloaded=0, total=None)
        temp.unlink(missing_ok=True)
        quantize_projector(source.path, temp)
        if self.digest(temp) != self.sha256:
            temp.unlink(missing_ok=True)
            raise ValueError('이미지 인코더 변환 결과가 예상과 다릅니다. llama.cpp를 최신으로 업데이트하세요.')
        temp.replace(self.path)
        self.remember()
        self.update(status='준비됨', total=None, error=None)
