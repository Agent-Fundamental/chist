import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from chistlib import cli, handoff


class TestHandoff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        self.previous = Path.cwd()
        os.chdir(self.root)
        self.record = dict(goal='Fix parser', done='Reproduced', next='Add regression')

    def tearDown(self):
        os.chdir(self.previous)
        self.tmp.cleanup()

    def write(self, record=None):
        return handoff.write(json.dumps(record or self.record))

    def test_round_trip_cli_and_managed_update(self):
        record = dict(self.record, session='codex-session', run='cli-thread')
        with patch('sys.stdin', io.StringIO(json.dumps(record))), patch('sys.stdout', io.StringIO()) as out:
            self.assertEqual(cli.main(['handoff', '--write', '--json']), 0)
            self.assertEqual(json.loads(out.getvalue()), record)
        self.assertLessEqual(len((self.root/'.agents/task.md').read_text().splitlines()), 50)
        self.assertEqual(subprocess.run(['git', 'check-ignore', '-q', '.agents/task.md']).returncode, 0)
        self.assertEqual((self.root/'.agents/task.md').stat().st_mode & 0o777, 0o600)
        handoff.write(json.dumps(dict(record, next='Review')))
        self.assertEqual(handoff.read()['next'], 'Review')
        self.assertNotIn('.agents', subprocess.check_output(['git', 'status', '--porcelain'], text=True))

    def test_invalid_input_is_rejected_before_files(self):
        for payload in ['[]', '{}', '{', json.dumps(dict(self.record, transcript='private')), json.dumps(dict(self.record, done=['bad'])), json.dumps(dict(self.record, goal='')), json.dumps(dict(self.record, next='x\ny')), ' '*8193]:
            with self.subTest(payload=payload[:30]), self.assertRaises(ValueError):
                handoff.write(payload)
        self.assertFalse((self.root/'.agents').exists())

    def test_credential_masking(self):
        record = dict(self.record, done='token=private-value password: hidden sk-'+'a'*24+' ghp_'+'b'*25)
        self.write(record)
        content = (self.root/'.agents/task.md').read_text()
        self.assertNotIn('private-value', content)
        self.assertNotIn('hidden', content)
        self.assertNotIn('a'*24, content)
        self.assertNotIn('b'*25, content)
        self.assertEqual(content.count('[REDACTED]'), 4)

    def test_unicode_lines_and_oversize_serialization(self):
        with self.assertRaises(ValueError):
            self.write(dict(self.record, next='x\u2028y'))
        data = dict.fromkeys(('goal', 'done', 'next', 'session', 'run'), '"'*1500)
        with self.assertRaises(ValueError):
            handoff.render(data)
        self.assertFalse((self.root/'.agents').exists())

    def test_preserves_unmanaged_notes(self):
        folder = self.root/'.agents'
        folder.mkdir()
        task = folder/'task.md'
        task.write_text('My existing notes\n')
        exclude = self.root/'.git/info/exclude'
        old = exclude.read_bytes()
        with self.assertRaisesRegex(ValueError, 'preserving unmanaged'):
            self.write()
        self.assertEqual(task.read_text(), 'My existing notes\n')
        self.assertEqual(exclude.read_bytes(), old)

    def test_symlink_destination_and_exclude_are_rejected(self):
        outside = self.root/'outside'
        outside.mkdir()
        (self.root/'.agents').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            self.write()
        self.assertEqual(list(outside.iterdir()), [])
        (self.root/'.agents').unlink()
        (self.root/'.agents').mkdir()
        secret = outside/'data'
        secret.write_text('unchanged')
        (self.root/'.agents/task.md').symlink_to(secret)
        with self.assertRaises(OSError):
            self.write()
        self.assertEqual(secret.read_text(), 'unchanged')
        (self.root/'.agents/task.md').unlink()
        exclude = self.root/'.git/info/exclude'
        exclude.unlink()
        exclude.symlink_to(secret)
        with self.assertRaises(OSError):
            self.write()
        self.assertEqual(secret.read_text(), 'unchanged')
        self.assertFalse((self.root/'.agents/task.md').exists())

    def test_tracked_notes_and_outside_git_refused(self):
        folder = self.root/'.agents'
        folder.mkdir()
        (folder/'task.md').write_text(handoff.render(self.record))
        subprocess.run(['git', 'add', '.agents/task.md'], check=True)
        with self.assertRaisesRegex(ValueError, 'tracked'):
            self.write()
        os.chdir(self.root.parent)
        with self.assertRaisesRegex(ValueError, 'Git working tree'):
            self.write()

    def test_quoted_credentials_and_nested_json(self):
        data = dict(self.record, done='password="many secret words" token=\'more private words\'')
        self.write(data)
        content = (self.root/'.agents/task.md').read_text()
        self.assertNotIn('secret words', content)
        self.assertNotIn('private words', content)
        with patch('sys.stdin', io.StringIO('['*2000 + ']'*2000)), patch('sys.stderr', io.StringIO()) as out:
            self.assertEqual(cli.main(['handoff', '--write']), 1)
            self.assertRegex(out.getvalue(), 'nested too deeply|expected goal, done, next')
        self.assertEqual((self.root/'.agents/task.md').read_text(), content)
        with patch.object(json, 'loads', side_effect=RecursionError):
            with self.assertRaisesRegex(ValueError, 'nested too deeply'):
                handoff.write('[]')

    def test_trailing_space_in_repository_name(self):
        for name in ('sibling', 'sibling '):
            subprocess.run(['git', 'init', '-q', str(self.root/name)], check=True)
        os.chdir(self.root/'sibling ')
        self.write()
        self.assertTrue((self.root/'sibling '/'.agents/task.md').exists())
        self.assertFalse((self.root/'sibling'/'.agents').exists())

    def test_empty_template_and_narrow_ignores(self):
        template = self.root/'empty-template'
        template.mkdir()
        target = self.root/'empty-repo'
        subprocess.run(['git', 'init', '-q', '--template', str(template), str(target)], check=True)
        os.chdir(target)
        self.assertFalse((target/'.git/info').exists())
        self.write()
        (target/'.agents/other.txt').write_text('visible')
        tmp = target/'.agents/.task-interrupted'
        tmp.mkdir()
        (tmp/'new').write_text('private draft')
        self.assertEqual(subprocess.run(['git', 'check-ignore', '-q', '.agents/other.txt']).returncode, 1)
        self.assertEqual(subprocess.run(['git', 'check-ignore', '-q', '.agents/.task-interrupted/new']).returncode, 0)
        self.assertNotIn('/.agents/\n', (target/'.git/info/exclude').read_text())
        exclude = target/'.git/info/exclude'
        before = exclude.read_text()
        self.write()
        self.assertEqual(exclude.read_text(), before)

    def test_existing_task_only_ignore_also_protects_temporary_data(self):
        (self.root/'.git/info/exclude').write_text('/.agents/task.md\n')
        self.write()
        self.assertEqual(subprocess.run(['git', 'check-ignore', '-q', '.agents/.task-interrupted/new']).returncode, 0)

    def test_unmanaged_concurrent_creation_is_preserved(self):
        self.write()
        original = os.rename
        def replace_before_move(*args, **kwargs):
            (self.root/'.agents/task.md').write_text('new unmanaged notes')
            return original(*args, **kwargs)
        with patch.object(handoff.os, 'rename', side_effect=replace_before_move):
            with self.assertRaisesRegex(ValueError, 'unmanaged'):
                self.write()
        self.assertEqual((self.root/'.agents/task.md').read_text(), 'new unmanaged notes')
        self.assertEqual(list((self.root/'.agents').iterdir()), [self.root/'.agents/task.md'])

    def test_concurrent_new_destination_keeps_both_records(self):
        self.write()
        original = os.link
        def create_destination(*args, **kwargs):
            (self.root/'.agents/task.md').write_text('another tool created this')
            return original(*args, **kwargs)
        with patch.object(handoff.os, 'link', side_effect=create_destination):
            with self.assertRaisesRegex(ValueError, 'previous notes remain'):
                self.write()
        self.assertEqual((self.root/'.agents/task.md').read_text(), 'another tool created this')
        previous = list((self.root/'.agents').glob('.task-*/previous'))
        self.assertEqual(len(previous), 1)
        self.assertEqual(previous[0].read_text(), handoff.render(self.record))

    def test_worktree_uses_local_exclude(self):
        subprocess.run(['git', '-c', 'user.email=test@example.invalid', '-c', 'user.name=Test', 'commit', '-q', '--allow-empty', '-m', 'init'], check=True)
        tree = self.root/'tree'
        subprocess.run(['git', 'worktree', 'add', '-q', '-b', 'work', str(tree)], check=True)
        os.chdir(tree)
        self.write()
        self.assertEqual(handoff.read(), self.record)
        self.assertEqual(subprocess.run(['git', 'check-ignore', '-q', '.agents/task.md']).returncode, 0)


if __name__ == '__main__':
    unittest.main()
