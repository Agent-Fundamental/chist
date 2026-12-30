"""A bounded, locally ignored handoff shared by interactive agents."""
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from uuid import uuid4

HEADER = '# Agent handoff\n<!-- chist-handoff-v1 -->\n\n```json\n'
FIELDS = {'goal', 'done', 'next', 'session', 'run'}


def mask(value):
    value = re.sub(r'(?i)\b(authorization\s*:\s*bearer\s+|(?:password|passwd|token|api[_-]?key|secret)\s*[=:]\s*)[^\s,;]+', r'\1[REDACTED]', value)
    return re.sub(r'\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,}|sk-[A-Za-z0-9_-]{16,}|AKIA[A-Z0-9]{16}|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)\b', '[REDACTED]', value)


def validate(data):
    if not isinstance(data, dict) or not {'goal', 'done', 'next'} <= data.keys() or data.keys() - FIELDS:
        raise ValueError('expected goal, done, next and optional session, run only')
    for key, value in data.items():
        if not isinstance(value, str) or len(value) > 1500 or any(ord(c) < 32 or c in '\x7f\x85\u2028\u2029' for c in value):
            raise ValueError('fields must be single-line strings of at most 1500 characters')
        if key in ('goal', 'next') and not value.strip():
            raise ValueError('goal and next must be nonempty')
    return {key: mask(data[key]) for key in ('goal', 'done', 'next', 'session', 'run') if key in data}


def render(data):
    text = HEADER + json.dumps(validate(data), ensure_ascii=False, indent=2) + '\n```\n'
    if len(text) > 8192:
        raise ValueError('rendered handoff exceeds 8192 characters')
    return text


def git(*args):
    result = subprocess.run(['git', *args], capture_output=True, text=True)
    if result.returncode:
        raise ValueError('handoff requires a Git working tree')
    return result.stdout.strip()


def repository():
    root = Path(git('rev-parse', '--show-toplevel')).resolve()
    if git('-C', str(root), 'ls-files', '--', '.agents'):
        raise ValueError('refusing tracked .agents content')
    return root


def open_dir(path):
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def read_record(fd):
    try:
        filefd = os.open('task.md', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    with os.fdopen(filefd, 'r', encoding='utf-8') as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError('task.md must be a regular file')
        text = file.read(8193)
    if len(text) > 8192 or not text.startswith(HEADER) or not text.endswith('\n```\n'):
        raise ValueError('preserving unmanaged task.md')
    return validate(json.loads(text[len(HEADER):-5]))


def ensure_ignored(root):
    result = subprocess.run(['git', '-C', str(root), 'check-ignore', '-q', '--', '.agents/task.md'])
    if result.returncode == 0:
        return
    if result.returncode != 1:
        raise ValueError('could not check handoff ignore status')
    common = Path(git('-C', str(root), 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve()
    infofd = open_dir(common / 'info')
    try:
        fd = os.open('exclude', os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=infofd)
        with os.fdopen(fd, 'a+', encoding='utf-8') as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            meta = os.fstat(file.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                raise ValueError('exclude must be an unlinked regular file')
            file.write('\n/.agents/\n')
            file.flush()
    finally:
        os.close(infofd)
    result = subprocess.run(['git', '-C', str(root), 'check-ignore', '-q', '--', '.agents/task.md'])
    if result.returncode:
        raise ValueError('local ignore is overridden by a project rule')


def read():
    root = repository()
    fd = open_dir(root / '.agents')
    try:
        data = read_record(fd)
        if data is None:
            raise ValueError('no handoff exists')
        return data
    finally:
        os.close(fd)


def write(raw):
    if len(raw) > 8192:
        raise ValueError('handoff JSON exceeds 8192 characters')
    data = validate(json.loads(raw))
    text = render(data)
    root = repository()
    rootfd = open_dir(root)
    try:
        try:
            os.mkdir('.agents', 0o700, dir_fd=rootfd)
        except FileExistsError:
            pass
        fd = os.open('.agents', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=rootfd)
    finally:
        os.close(rootfd)
    tmp = '.task-' + uuid4().hex
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        read_record(fd)
        ensure_ignored(root)
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        with os.fdopen(out, 'w', encoding='utf-8') as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, 'task.md', src_dir_fd=fd, dst_dir_fd=fd)
        return data
    finally:
        try:
            os.unlink(tmp, dir_fd=fd)
        except FileNotFoundError:
            pass
        os.close(fd)
