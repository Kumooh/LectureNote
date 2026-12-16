"""Build the project's C helper programs with gcc when the source is newer than the binary."""
from pathlib import Path
import subprocess

WARNINGS = ['-O2', '-Wall', '-Wextra']


def build_c_program(source, binary, libraries, flags=None, failure='C 프로그램 빌드 실패'):
    source, binary = Path(source), Path(binary)
    if not source.is_file():
        raise RuntimeError(f'{source.name}을(를) 찾을 수 없습니다.')
    if binary.is_file() and binary.stat().st_mtime_ns >= source.stat().st_mtime_ns:
        return binary
    binary.parent.mkdir(parents=True, exist_ok=True)
    temp = binary.with_name(binary.name + '.tmp')
    command = ['gcc', *(flags or ['-std=gnu11', *WARNINGS]), str(source), '-o', str(temp), *libraries]
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60)
        if result.returncode:
            raise RuntimeError(f'{failure}: {result.stderr[-900:]}')
        temp.replace(binary)
    except FileNotFoundError:
        raise RuntimeError('gcc가 없습니다. sudo apt install build-essential을 실행하세요.') from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'{source.name} 빌드 시간이 초과되었습니다.') from None
    finally:
        temp.unlink(missing_ok=True)
    return binary
