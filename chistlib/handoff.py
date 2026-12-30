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
    value = re.sub(r'''(?i)\b(authorization\s*:\s*bearer\s+|(?:password|passwd|token|api[_-]?key|secret)["']?\s*[=:]\s*)(?:"(?:\\.|[^"\\])*(?:"|$)|'(?:\\.|[^'\\])*(?:'|$)|[^\s,;]+)''', r'\1[REDACTED]', value)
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
    return result.stdout.removesuffix('\n')


def repository():
    root = Path(git('rev-parse', '--show-toplevel')).resolve()
    if git('-C', str(root), 'ls-files', '--', '.agents'):
        raise ValueError('refusing tracked .agents content')
    return root


def open_dir(path):
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def decode(raw):
    try:
        return json.loads(raw)
    except RecursionError as exc:
        raise ValueError('handoff JSON is nested too deeply') from exc


def read_record(fd, name='task.md'):
    try:
        filefd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    with os.fdopen(filefd, 'r', encoding='utf-8') as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError('task.md must be a regular file')
        text = file.read(8193)
    if len(text) > 8192 or not text.startswith(HEADER) or not text.endswith('\n```\n'):
        raise ValueError('preserving unmanaged task.md')
    return validate(decode(text[len(HEADER):-5]))


def ensure_ignored(root):
    patterns = ['/.agents/task.md', '/.agents/.task-*/']
    common = Path(git('-C', str(root), 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve()
    commonfd = open_dir(common)
    try:
        try:
            os.mkdir('info', 0o700, dir_fd=commonfd)
        except FileExistsError:
            pass
        infofd = os.open('info', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=commonfd)
    finally:
        os.close(commonfd)
    try:
        fd = os.open('exclude', os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=infofd)
        with os.fdopen(fd, 'a+', encoding='utf-8') as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            meta = os.fstat(file.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                raise ValueError('exclude must be an unlinked regular file')
            file.seek(0)
            existing = file.read().splitlines()
            missing = [pattern for pattern in patterns if pattern not in existing]
            if missing:
                file.write('\n' + '\n'.join(missing) + '\n')
                file.flush()
    finally:
        os.close(infofd)
    for name in ['.agents/task.md', '.agents/.task-probe/new']:
        result = subprocess.run(['git', '-C', str(root), 'check-ignore', '-q', '--', name])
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
    data = validate(decode(raw))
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
    tmpfd = None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        previous = read_record(fd)
        ensure_ignored(root)
        os.mkdir(tmp, 0o700, dir_fd=fd)
        tmpfd = os.open(tmp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        out = os.open('new', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=tmpfd)
        with os.fdopen(out, 'w', encoding='utf-8') as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        if previous is not None:
            os.rename('task.md', 'previous', src_dir_fd=fd, dst_dir_fd=tmpfd)
        try:
            if previous is not None and read_record(tmpfd, 'previous') != previous:
                raise ValueError('task.md changed during the update')
            os.link('new', 'task.md', src_dir_fd=tmpfd, dst_dir_fd=fd, follow_symlinks=False)
        except (OSError, ValueError):
            if previous is not None:
                try:
                    os.link('previous', 'task.md', src_dir_fd=tmpfd, dst_dir_fd=fd, follow_symlinks=False)
                except OSError:
                    raise ValueError(f'concurrent task.md preserved, previous notes remain in .agents/{tmp}/previous') from None
                os.unlink('previous', dir_fd=tmpfd)
            raise
        if previous is not None:
            os.unlink('previous', dir_fd=tmpfd)
        return data
    finally:
        if tmpfd is not None:
            try:
                os.unlink('new', dir_fd=tmpfd)
            except FileNotFoundError:
                pass
            os.close(tmpfd)
            try:
                os.rmdir(tmp, dir_fd=fd)
            except OSError:
                pass
        os.close(fd)
