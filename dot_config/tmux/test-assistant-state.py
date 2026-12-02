#!/usr/bin/env python3
"""Regression tests: python3 ~/.config/tmux/test-assistant-state.py."""
import importlib.util
import json
from pathlib import Path
import tempfile
import os
import shlex
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('state', Path(__file__).with_name('assistant-state.py'))
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)
A = '11111111-1111-7111-8111-111111111111'
B = '22222222-2222-7222-8222-222222222222'


class LauncherTests(unittest.TestCase):
    def invoke(self, supports_daemon, in_tmux, args, fish=False):
        with tempfile.TemporaryDirectory() as temp:
            binary = Path(temp) / 'codex'
            binary.write_text('#!/bin/sh\nif [ "$1" = "--help" ]; then\n'
                              + ('echo --no-daemon\n' if supports_daemon else 'echo usage\n')
                              + 'exit 0\nfi\nprintf "%s\\n" "$@"\n')
            binary.chmod(0o755)
            env = dict(os.environ, PATH=temp + ':' + os.environ['PATH'])
            env.pop('TMUX_PANE', None)
            if in_tmux:
                env['TMUX_PANE'] = '%123'
            command = ['bash', str(s.LAUNCHER), *args]
            if fish:
                function = Path(__file__).parent.parent / 'fish/functions/codex.fish'
                command = ['fish', '--no-config', '-c',
                           'source ' + shlex.quote(str(function)) + '; codex $argv', '--', *args]
            return subprocess.run(command, env=env, check=True, capture_output=True,
                                  text=True).stdout.splitlines()

    def test_new_codex_in_tmux_owns_its_session(self):
        args = ['-c', 'model="a model with spaces"', 'resume', A]
        self.assertEqual(self.invoke(True, True, args), ['--no-daemon', *args])

    def test_older_codex_does_not_receive_unsupported_flag(self):
        self.assertEqual(self.invoke(False, True, ['resume', A]), ['resume', A])

    def test_outside_tmux_preserves_daemon_default(self):
        self.assertEqual(self.invoke(True, False, ['resume', A]), ['resume', A])

    def test_explicit_no_daemon_is_not_duplicated(self):
        args = ['--no-daemon', 'resume', A]
        self.assertEqual(self.invoke(True, True, args), args)

    @unittest.skipUnless(shutil.which('fish'), 'requires fish')
    def test_fish_launch_uses_local_session(self):
        self.assertEqual(self.invoke(True, True, ['resume', A], fish=True),
                         ['--no-daemon', 'resume', A])


class StateTests(unittest.TestCase):
    def test_names_restored_before_launch_and_after_partial_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            entry = dict(pane='one:1.1')
            events = []
            def fail(*args):
                events.append('launch')
                raise s.RestoreIncomplete([entry])
            with patch.object(sys, 'argv', ['assistant-state.py', 'restore']), \
                    patch.object(s, 'data_dir', return_value=Path(temp)), \
                    patch.object(s, 'load_state', return_value=dict(sessions=[entry])), \
                    patch.object(s, 'panes', return_value={}), \
                    patch.object(s, 'tmux', return_value='123'), \
                    patch.object(s, 'restore_saved_names', side_effect=lambda *args: events.append('names')), \
                    patch.object(s, 'restore', side_effect=fail):
                with self.assertRaises(s.RestoreIncomplete):
                    s.main()
            self.assertEqual(events, ['names', 'launch', 'names'])

    def test_no_replayed_resume_or_prompt(self):
        self.assertEqual(s.resume_options(['--no-alt-screen', 'resume', A, 'resume', A, 'delete files']), ['--no-alt-screen'])
        self.assertEqual(s.resume_options(['a prompt', '--search']), [])

    def test_node_wrapper_and_services(self):
        self.assertEqual(s.codex_args('node /some/path/codex --search'), ['--search'])
        for command in ['codex app-server', 'codex exec hello', 'bash -c "codex resume blah"', 'codex-code-mode-host']:
            self.assertIsNone(s.codex_args(command))

    def test_wrapped_process_tree_does_not_depend_on_pid_order(self):
        procs = {1: (100, 'codex'), 100: (999, 'node'), 999: (0, 'fish')}
        self.assertEqual(list(s.descendants(999, procs)), [999, 100, 1])

    def test_same_cwd_uses_actual_process_identity(self):
        panes = {name: dict(pane=name, pid=pid, cwd='/same', title=name) for name, pid in [('one:1.1', 100), ('one:1.2', 200)]}
        procs = {100: (0, 'fish'), 101: (100, 'codex'), 200: (0, 'fish'), 201: (200, 'codex')}
        with patch.object(s, 'open_sessions', return_value={101: B, 201: A}):
            self.assertEqual({e['pane']: e['session_id'] for e in s.collect_codex(panes, procs)}, {'one:1.1': B, 'one:1.2': A})

    def test_unresolved_live_process_never_guesses(self):
        with patch.object(s, 'open_sessions', return_value={}):
            with self.assertRaises(RuntimeError):
                s.collect_codex({'one:1.1': dict(pid=101, cwd='/same')}, {101: (0, 'codex')})

    def test_lock_preferred_over_old_rollout(self):
        output = f'p101\nn/home/.codex/thread-writer-locks/{B}.lock\nn/home/.codex/sessions/rollout-old-{A}.jsonl'
        with patch.object(s, 'run', return_value=output):
            self.assertEqual(s.open_sessions([101]), {101: B})

    def test_ambiguous_lock_fails_closed(self):
        output = f'p101\nn/h/thread-writer-locks/{A}.lock\nn/h/thread-writer-locks/{B}.lock'
        with patch.object(s, 'run', return_value=output):
            self.assertEqual(s.open_sessions([101]), {})

    def test_selected_layout_wins_over_unrelated_sidecar(self):
        with tempfile.TemporaryDirectory() as temp:
            d = Path(temp)
            layout = d / 'tmux_resurrect_test.txt'
            layout.write_text('')
            (d / 'last').symlink_to(layout.name)
            s.atomic_json(d / 'assistant-sessions.json', {'sessions': [{'session_id': B}]})
            self.assertEqual(s.load_state(d)['sessions'], [])
            s.atomic_json(Path(str(layout) + '.assistants.json'), {'layout': layout.name, 'sessions': [{'session_id': A}]})
            self.assertEqual(s.load_state(d)['sessions'][0]['session_id'], A)

    def test_occupied_pane_receives_no_keys(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(s, 'panes', return_value={'one:1.1': dict(pid=101, command='node')}), patch.object(s, 'processes', return_value={101: (0, 'codex')}), patch.object(s, 'tmux') as tmux:
                s.restore(Path(temp), {'sessions': [dict(tool='codex', session_id=A, pane='one:1.1')]})
                tmux.assert_not_called()

    def test_pending_restore_does_not_block_new_saves(self):
        with tempfile.TemporaryDirectory() as temp:
            d = Path(temp)
            s.atomic_json(d / 'assistant-restore-pending.json', {'sessions': [{'pane': 'old:1.1', 'session_id': B}]})
            entry = dict(pane='new:1.1', session_id=A)
            with patch.object(s, 'collect_codex', return_value=[entry]), patch.object(s, 'processes', return_value={}), patch.object(s, 'session_exists', return_value=True), patch.object(s, 'tmux', return_value='123'):
                self.assertEqual(s.save_entries(d, {}), [entry])

    def test_empty_unpersisted_tui_is_not_saved(self):
        with tempfile.TemporaryDirectory() as temp:
            entries = [dict(pane='empty:1.1', session_id=A), dict(pane='real:1.1', session_id=B)]
            with patch.object(s, 'collect_codex', return_value=entries), patch.object(s, 'processes', return_value={}), patch.object(s, 'session_exists', side_effect=lambda sid: sid == B):
                self.assertEqual(s.save_entries(Path(temp), {}), [entries[1]])

    def test_unresolved_pane_does_not_hide_other_sessions(self):
        panes = {name: dict(pane=name, pid=pid, cwd='/same', title=name) for name, pid in [('one:1.1', 100), ('one:1.2', 200)]}
        procs = {100: (0, 'codex'), 200: (0, 'codex')}
        errors = []
        with patch.object(s, 'open_sessions', return_value={200: B}):
            self.assertEqual([e['session_id'] for e in s.collect_codex(panes, procs, errors)], [B])
        self.assertEqual(len(errors), 1)

    def test_resume_flags_do_not_accumulate(self):
        self.assertEqual(s.resume_options(['--search', '-c', 'check_for_update_on_startup=false', '-c', 'check_for_update_on_startup=false', 'resume', A]), ['--search'])

    def test_layout_recovers_fresh_session_without_sidecar(self):
        with tempfile.TemporaryDirectory() as temp:
            d = Path(temp)
            layout = d / 'tmux_resurrect_test.txt'
            layout.write_text('pane\tone\t1\t1\t:*\t1\ttitle\t:/same\t1\tnode\t:node /bin/codex --search\n')
            entry = dict(pane='one:1.1', cwd='/same', session_id=A, argv=['--search'])
            with patch.object(s, 'save_entries', return_value=[entry]), patch.object(s, 'panes', return_value={}):
                s.bind_layout(d, layout)
            (d / 'last').symlink_to(layout.name)
            state = s.load_state(d)
            self.assertEqual(state['sessions'][0]['session_id'], A)
            self.assertEqual(state['sessions'][0]['pane'], 'one:1.1')
            self.assertEqual(state['sessions'][0]['argv'], ['--search'])

    def test_layout_discards_raw_codex_without_exact_pane_ownership(self):
        with tempfile.TemporaryDirectory() as temp:
            d = Path(temp)
            layout = d / 'tmux_resurrect_test.txt'
            layout.write_text('pane\tone\t1\t1\t:*\t1\ttitle\t:/same\t1\tfish\t:codex resume ' + A + '\n'
                              'pane\tone\t1\t1\t:*\t2\ttitle\t:/same\t0\tnvim\t:nvim file.txt\n')
            with patch.object(s, 'save_entries', return_value=[]), patch.object(s, 'panes', return_value={}):
                s.bind_layout(d, layout)
            (d / 'last').symlink_to(layout.name)
            self.assertEqual(s.load_state(d)['sessions'], [])
            self.assertEqual(layout.read_text().splitlines()[0].split('\t')[10], ':')
            self.assertIn(':nvim file.txt', layout.read_text())

    def test_failed_restore_is_retained_for_same_pane_only(self):
        with tempfile.TemporaryDirectory() as temp:
            d = Path(temp)
            entry = dict(pane='one:1.1', pane_id='%5', cwd='/same', session_id=A)
            s.atomic_json(d / 'assistant-restore-pending.json', dict(server_pid='123', sessions=[entry]))
            with patch.object(s, 'collect_codex', return_value=[]), patch.object(s, 'collect_agy', return_value=[]), patch.object(s, 'processes', return_value={}), patch.object(s, 'session_exists', return_value=True), patch.object(s, 'tmux', return_value='123'):
                self.assertEqual(s.save_entries(d, {'one:1.1': dict(pane_id='%5', cwd='/same')}), [entry])
                self.assertEqual(s.save_entries(d, {'one:1.1': dict(pane_id='%6', cwd='/same')}), [])
    def test_agy_matcher_skips_services_and_print_mode(self):
        self.assertEqual(s.agy_args('/opt/x/antigravity --dangerously-skip-permissions'), ['--dangerously-skip-permissions'])
        self.assertEqual(s.agy_args('agy'), [])
        for cmd in ('antigravity acp', 'agy mcp list', 'antigravity -p hi', 'agy --print=hi', 'agy remote-control start', 'claude'):
            self.assertIsNone(s.agy_args(cmd), cmd)

    def test_agy_options_drop_resume_and_prompt(self):
        words = ['--dangerously-skip-permissions', '--conversation=' + B, '-r', A, '--model', 'x y',
                 '--effort=high', '-i', 'do stuff', '--continue', '--dangerously-skip-permissions']
        self.assertEqual(s.agy_options(words), ['--dangerously-skip-permissions', '--model', 'x y', '--effort=high'])

    def test_agy_identity_from_open_presence_lock_only(self):
        out = ('p100\nn/h/.gemini/antigravity-cli/presence/' + A + '.lock\n'
               'p200\nn/h/.gemini/antigravity-cli/conversations/' + B + '.db\n'
               'p300\nn/h/.gemini/antigravity-cli/presence/' + A + '.lock\nn/h/.gemini/antigravity-cli/presence/' + B + '.lock\n')
        with patch.object(s, 'run', return_value=out):
            self.assertEqual(s.open_agy_sessions([100, 200, 300]), {100: A})

    def test_agy_collect_skips_unpersisted_and_keeps_flags(self):
        panes = {n: dict(pane=n, pid=pid, cwd='/w', title=n) for n, pid in [('a:1.1', 10), ('a:1.2', 20)]}
        procs = {10: (0, 'bash /opt/agy'), 11: (10, '/c/antigravity --dangerously-skip-permissions --conversation=' + A),
                 20: (0, '/c/antigravity')}
        errors = []
        with patch.object(s, 'open_agy_sessions', return_value={11: A, 20: B}), patch.object(s, 'agy_exists', side_effect=lambda sid: sid == A):
            entries = s.collect_agy(panes, procs, errors)
        self.assertEqual([(e['pane'], e['session_id'], e['argv']) for e in entries], [('a:1.1', A, ['--dangerously-skip-permissions'])])
        self.assertEqual(len(errors), 1)

    def test_agy_occupied_pane_receives_no_keys(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(s, 'panes', return_value={'one:1.1': dict(pid=101, command='fish')}), patch.object(s, 'processes', return_value={101: (0, 'fish'), 102: (101, '/c/antigravity')}), patch.object(s, 'tmux') as tmux:
                s.restore(Path(temp), {'sessions': [dict(tool='antigravity', session_id=A, pane='one:1.1', cwd=temp)]})
                tmux.assert_not_called()

    def test_agy_restore_sends_exact_conversation(self):
        with tempfile.TemporaryDirectory() as temp:
            pane = dict(pid=101, command='fish', pane_id='%9')
            calls = []
            with patch.object(s, 'panes', return_value={'one:1.1': pane}), patch.object(s, 'processes', return_value={101: (0, 'fish'), 102: (101, '/c/antigravity')}), \
                    patch.object(s, 'open_agy_sessions', return_value={102: A}), patch.object(s, 'tmux', side_effect=lambda *a: calls.append(a)):
                procs = iter([{101: (0, 'fish')}] + [{101: (0, 'fish'), 102: (101, '/c/antigravity')}] * 50)
                with patch.object(s, 'processes', side_effect=lambda: next(procs)):
                    s.restore(Path(temp), {'sessions': [dict(tool='antigravity', session_id=A, pane='one:1.1', cwd=temp,
                                                             argv=['--dangerously-skip-permissions'])]})
            typed = [c[-1] for c in calls if c[:2] == ('send-keys', '-l')][0]
            self.assertTrue(typed.endswith('agy --dangerously-skip-permissions --conversation=' + A), typed)

    @unittest.skipUnless(shutil.which('tmux') and shutil.which('lsof') and shutil.which('cc'), 'requires tmux, lsof and a C compiler')
    def test_real_tmux_restart_restores_two_fresh_sessions_in_same_cwd(self):
        # Dedicated server and fake Codex processes: no user panes or API calls.
        with tempfile.TemporaryDirectory(prefix='tmux-restore-test-') as temp:
            d = Path(temp)
            socket = str(d / 'socket')
            binary = d / 'codex'
            (d / 'thread-writer-locks').mkdir()
            source = d / 'fake.c'
            source.write_text('#include <stdio.h>\n#include <unistd.h>\n#include <string.h>\n'
                              'int main(int argc, char **argv) { '
                              'if(argc==2 && !strcmp(argv[1],"--help")) { puts("--no-daemon"); return 0; } '
                              'if(argc<3 || strcmp(argv[1],"--no-daemon")) return 2; '
                              'char p[4096]; snprintf(p,sizeof(p),"%s/thread-writer-locks/%s.lock",'
                              + json.dumps(temp) + ',argv[argc-1]); FILE *f=fopen(p,"w"); '
                              'if(!f) return 1; sleep(120); fclose(f); }\n')
            s.run('cc', str(source), '-o', str(binary))
            def tmux(*args):
                return s.run('tmux', '-S', socket, *args)
            shell = 'env PATH=' + shlex.quote(str(d) + ':' + os.environ['PATH']) + ' /bin/bash --noprofile --norc'
            def start():
                tmux('-f', '/dev/null', 'new-session', '-d', '-s', 'fixture', '-c', temp, shell)
                tmux('split-window', '-t', 'fixture:0', '-c', temp, shell)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if all('bash-3.2$' in tmux('capture-pane', '-p', '-t', target) or 'bash-' in tmux('capture-pane', '-p', '-t', target) for target in ('fixture:0.0', 'fixture:0.1')):
                        return
                    time.sleep(0.1)
                raise RuntimeError('fixture shell did not initialize')
            try:
                start()
                with patch.object(s, 'tmux', side_effect=tmux), patch.object(s, 'session_exists', return_value=True):
                    original = s.panes()
                    expected = dict(zip(sorted(original), (A, B)))
                    for target, sid in expected.items():
                        tmux('send-keys', '-t', original[target]['pane_id'],
                             'bash ' + shlex.quote(str(s.LAUNCHER)) + ' resume ' + sid, 'Enter')
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        try:
                            entries = s.collect_codex(s.panes(), s.processes())
                            if len(entries) == 2:
                                break
                        except RuntimeError:
                            pass
                        time.sleep(0.1)
                    self.assertEqual({e['pane']: e['session_id'] for e in entries}, expected)
                    layout = d / 'tmux_resurrect_fixture.txt'
                    lines = []
                    for target in sorted(original):
                        session, loc = target.split(':')
                        window, pane = loc.split('.')
                        # Fresh launches contain no resume ID in the raw saved command.
                        lines.append('\t'.join(['pane', session, window, '1', ':*', pane, 'title', ':'+original[target]['cwd'], '1', 'codex', ':codex']))
                    layout.write_text('\n'.join(lines)+'\n')
                    s.bind_layout(d, layout)
                    (d / 'last').symlink_to(layout.name)
                    tmux('kill-server')
                    time.sleep(0.2)
                    start()
                    s.restore(d, s.load_state(d))
                    actual = {e['pane']: e['session_id'] for e in s.collect_codex(s.panes(), s.processes())}
                    self.assertEqual(actual, expected)
            finally:
                s.run('tmux', '-S', socket, 'kill-server', check=False)


if __name__ == '__main__':
    unittest.main()
