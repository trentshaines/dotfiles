#!/usr/bin/env python3
"""Snapshot-bound Codex and Antigravity restore. Other assistants retain the TPM plugin adapter."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

HOME = Path.home()
UUID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
SHELLS = {'fish', 'bash', 'zsh', 'sh', 'dash', 'ksh'}
PLUGIN = HOME / '.tmux/plugins/tmux-assistant-resurrect/scripts'
NAMES = Path(__file__).with_name('resurrect-names.sh')
LAUNCHER = Path(__file__).with_name('codex-launch.sh')
# Hooks run before interactive shell initialization, including at login.
os.environ['PATH'] = os.pathsep.join([str(HOME / '.local/bin'), '/opt/homebrew/bin',
                                     '/usr/local/bin', os.environ.get('PATH', ''),
                                     '/usr/bin', '/bin', '/usr/sbin', '/sbin'])


def run(*args, check=True):
    return subprocess.run(args, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=check).stdout.strip()


def tmux(*args):
    return run('tmux', *args)


def data_dir():
    value = os.environ.get('TMUX_RESURRECT_DIR') or tmux('show-option', '-gqv', '@resurrect-dir')
    if value:
        return Path(os.path.expandvars(os.path.expanduser(value)))
    legacy = HOME / '.tmux/resurrect'
    return legacy if legacy.exists() else Path(os.environ.get('XDG_DATA_HOME', HOME / '.local/share')) / 'tmux/resurrect'


def log(directory, message):
    line = time.strftime('[%Y-%m-%dT%H:%M:%SZ] ', time.gmtime()) + message
    try:
        print(line, file=sys.stderr)
    except OSError:
        pass  # Hooks may outlive the tmux job that owned stderr; the file log is authoritative.
    with (directory / 'assistant-state.log').open('a') as f:
        f.write(line + '\n')


def atomic_json(path, value):
    fd, temp = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(value, f, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def processes():
    result = {}
    for line in run('ps', '-ww', '-axo', 'pid=,ppid=,args=').splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) == 3:
            result[int(fields[0])] = (int(fields[1]), fields[2])
    return result


def descendants(root, procs):
    queue, seen = [root], set()
    while queue:
        pid = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        yield pid
        queue.extend(p for p, (parent, _) in procs.items() if parent == pid)


def codex_args(command):
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if not words:
        return None
    if Path(words[0]).name in ('node', 'bun'):
        words = words[1:]
    if words and Path(words[0]).name in ('codex', 'codex.js'):
        # Never treat a service, exec worker, or helper as an interactive TUI.
        if any(w in ('app-server', 'exec', 'mcp-server', 'debug') for w in words[1:]):
            return None
        return words[1:]
    return None


def resume_options(words):
    """Retain launch options only. No picker, resume ID, or old prompt replay."""
    boolean = {'--dangerously-bypass-approvals-and-sandbox', '--no-alt-screen',
               '--search', '--oss', '--approve-for-me'}
    valued = {'-m', '--model', '-p', '--profile', '-s', '--sandbox', '-a',
              '--ask-for-approval', '--add-dir', '--enable', '--disable',
              '--local-provider', '-c', '--config'}
    result = []
    i = 0
    while i < len(words):
        word = words[i]
        if word in boolean:
            if word not in result:
                result.append(word)
        elif word in valued and i + 1 < len(words):
            if not (word in ('-c', '--config') and words[i + 1].startswith('check_for_update_on_startup=')):
                result.extend(words[i:i + 2])
            i += 1
        elif word.split('=', 1)[0] in valued and '=' in word:
            if not word.startswith('--config=check_for_update_on_startup='):
                result.append(word)
        elif word in ('resume', 'fork'):
            # Stop at the session positional: everything beyond it may be a prompt.
            # Global options ahead of the subcommand cover the normal launch path.
            break
        elif not word.startswith('-'):
            break
        i += 1
    return result


def panes():
    result = {}
    fmt = '#{session_name}:#{window_index}.#{pane_index}|#{pane_id}|#{pane_pid}|#{pane_current_command}|#{pane_current_path}|#{pane_title}'
    for line in tmux('list-panes', '-a', '-F', fmt).splitlines():
        target, pane, pid, command, cwd, title = line.split('|', 5)
        result[target] = dict(pane=target, pane_id=pane, pid=int(pid), command=command,
                              cwd=cwd, title=title)
    return result


def open_sessions(pids):
    """Exact PID→thread mapping; never rank conversations by directory/mtime."""
    if not pids:
        return {}
    output = run('lsof', '-nP', '-p', ','.join(map(str, pids)), '-Fn', check=False)
    locks, rollouts = {}, {}
    pid = None
    for line in output.splitlines():
        if line.startswith('p') and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith('n') and pid is not None:
            name = line[1:]
            match = re.search(r'/thread-writer-locks/(' + UUID + r')\.lock$', name)
            if match:
                locks.setdefault(pid, set()).add(match[1])
            match = re.search(r'/rollout-.*-(' + UUID + r')\.jsonl$', name)
            if match:
                rollouts.setdefault(pid, set()).add(match[1])
    result = {}
    for pid in pids:
        ids = locks.get(pid) or rollouts.get(pid, set())
        if len(ids) == 1:
            result[pid] = next(iter(ids))
    return result


def collect_codex(current, procs, errors=None):
    candidates = {}
    for target, pane in current.items():
        candidates[target] = [(pid, codex_args(procs[pid][1]))
                              for pid in descendants(pane['pid'], procs)
                              if pid in procs and codex_args(procs[pid][1]) is not None]
    exact = open_sessions([pid for group in candidates.values() for pid, _ in group])
    entries = []
    for target, group in candidates.items():
        if not group:
            continue
        matches = {exact[pid] for pid, _ in group if pid in exact}
        if len(matches) != 1:
            message = f'{target}: cannot establish one exact live Codex session'
            if errors is None:
                raise RuntimeError(message)
            errors.append(message)
            continue
        sid = matches.pop()
        pid, options = next((pid, words) for pid, words in reversed(group) if exact.get(pid) == sid)
        entry = {k: current[target][k] for k in ('pane', 'cwd', 'title')}
        entry.update(tool='codex', session_id=sid, pid=pid, argv=resume_options(options))
        entries.append(entry)
    return entries


AGY_HOME = HOME / '.gemini/antigravity-cli'
# Non-interactive entry points: never treat these as a resumable TUI.
AGY_SUBCOMMANDS = {'acp', 'agent', 'agents', 'changelog', 'conversations', 'help', 'install',
                   'mcp', 'mic-serve', 'models', 'plugin', 'plugins', 'remote-control', 'update'}
AGY_PRINT = {'-p', '--print', '--prompt'}


def agy_args(command):
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if not words or Path(words[0]).name not in ('antigravity', 'agy'):
        return None
    rest = words[1:]
    if any(w.split('=', 1)[0] in AGY_PRINT for w in rest):
        return None
    if rest and rest[0] in AGY_SUBCOMMANDS:
        return None
    return rest


def agy_options(words):
    """Launch flags only: no conversation ID, --continue, or initial prompt replay."""
    boolean = {'--dangerously-skip-permissions', '--sandbox'}
    valued = {'--model', '--effort', '--mode', '--agent', '--add-dir', '--project', '--settings'}
    result = []
    i = 0
    while i < len(words):
        word = words[i]
        key = word.split('=', 1)[0]
        if word in boolean:
            if word not in result:
                result.append(word)
        elif key in valued and '=' in word:
            result.append(word)
        elif word in valued and i + 1 < len(words):
            result.extend(words[i:i + 2])
            i += 1
        elif key in ('--conversation', '--resume', '-r', '--prompt-interactive', '-i') and '=' not in word:
            i += 1  # skip its value
        i += 1
    return result


def open_agy_sessions(pids):
    """Exact PID→conversation via the presence lock each live TUI holds open.

    Lock files persist after exit, so only open descriptors count. A TUI that
    has not started a conversation holds no lock and is not resumable.
    """
    if not pids:
        return {}
    output = run('lsof', '-nP', '-p', ','.join(map(str, pids)), '-Fn', check=False)
    locks, pid = {}, None
    for line in output.splitlines():
        if line.startswith('p') and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith('n') and pid is not None:
            match = re.search(r'/antigravity-cli/presence/(' + UUID + r')\.lock$', line[1:])
            if match:
                locks.setdefault(pid, set()).add(match[1])
    return {pid: next(iter(ids)) for pid, ids in locks.items() if len(ids) == 1}


def agy_exists(sid):
    return (AGY_HOME / 'conversations' / f'{sid}.db').exists()


def collect_agy(current, procs, errors):
    candidates = {}
    for target, pane in current.items():
        candidates[target] = [(pid, agy_args(procs[pid][1]))
                              for pid in descendants(pane['pid'], procs)
                              if pid in procs and agy_args(procs[pid][1]) is not None]
    exact = open_agy_sessions([pid for group in candidates.values() for pid, _ in group])
    entries = []
    for target, group in candidates.items():
        if not group:
            continue
        matches = {exact[pid] for pid, _ in group if pid in exact}
        if len(matches) != 1:
            errors.append(f'{target}: no single live Antigravity conversation; skipping')
            continue
        sid = matches.pop()
        if not agy_exists(sid):
            errors.append(f'{target}: Antigravity conversation {sid} not persisted; skipping')
            continue
        pid, options = next((pid, words) for pid, words in reversed(group) if exact.get(pid) == sid)
        entry = {k: current[target][k] for k in ('pane', 'cwd', 'title')}
        entry.update(tool='antigravity', session_id=sid, pid=pid, argv=agy_options(options))
        entries.append(entry)
    return entries


def persisted_entry(entry):
    return agy_exists(entry['session_id']) if entry.get('tool') == 'antigravity' else session_exists(entry['session_id'])


def plugin_save():
    script = PLUGIN / 'save-assistant-sessions.sh'
    if not script.exists():
        return []
    with tempfile.TemporaryDirectory(prefix='tmux-assistants-') as temp:
        env = dict(os.environ, TMUX_RESURRECT_DIR=temp)
        subprocess.run(['bash', str(script)], env=env, check=True, capture_output=True)
        return [e for e in json.loads((Path(temp) / 'assistant-sessions.json').read_text())['sessions']
                if e['tool'] != 'codex']


def claude_args(command):
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    return words[1:] if words and Path(words[0]).name == 'claude' else None


def claude_session(pid):
    """Claude's own PID registry. The plugin's TMPDIR hook files can be missing
    (macOS purges them) and its `--resume <word>` fallback captures flags."""
    try:
        sid = json.loads((HOME / '.claude/sessions' / f'{pid}.json').read_text()).get('sessionId', '')
    except (OSError, ValueError):
        return None
    if not re.fullmatch(UUID, sid):
        return None
    # A TUI that never received a prompt has no transcript and cannot be resumed.
    return sid if any((HOME / '.claude/projects').glob(f'*/{sid}.jsonl')) else None


def claude_options(words):
    """Launch flags only: no resume ID, picker, or prompt replay."""
    keep = {'--dangerously-skip-permissions', '--allow-dangerously-skip-permissions',
            '--verbose', '--chrome', '--no-chrome', '--ide'}
    return ' '.join(w for w in words if w in keep)


def collect_claude(current, procs, plugin_entries, directory):
    """Resolve every Claude pane exactly, reusing the plugin's model/args when present."""
    known = {e['pane']: e for e in plugin_entries if e['tool'] == 'claude'}
    entries = []
    for target, pane in current.items():
        pids = [p for p in descendants(pane['pid'], procs)
                if p in procs and claude_args(procs[p][1]) is not None]
        if not pids:
            continue
        pid = pids[0]
        sid = claude_session(pid)
        previous = known.get(target)
        if sid is None and previous and re.fullmatch(UUID, previous.get('session_id', '')):
            sid = previous['session_id']
        if sid is None:
            log(directory, f'{target}: no resumable Claude session for pid {pid}; skipping')
            continue
        words = claude_args(procs[pid][1])
        model = next((words[i + 1] for i, w in enumerate(words[:-1]) if w == '--model'), '')
        entry = dict(previous or {}, pane=target, tool='claude', session_id=sid, cwd=pane['cwd'], pid=str(pid))
        entry['model'] = entry.get('model') or model
        entry.setdefault('env', None)
        entry['cli_args'] = claude_options(words)
        entries.append(entry)
    return entries


def session_exists(sid):
    """A TUI can own a UUID before Codex persists any resumable conversation."""
    codex_home = Path(os.environ.get('CODEX_HOME', HOME / '.codex'))
    for db in sorted(codex_home.glob('state_*.sqlite'), key=lambda p: p.stat().st_mtime, reverse=True):
        with sqlite3.connect(f'file:{db}?mode=ro', uri=True) as connection:
            if connection.execute('SELECT 1 FROM threads WHERE id=?', (sid,)).fetchone():
                return True
    return False


def save_entries(directory, current):
    errors = []
    procs = processes()
    entries = collect_codex(current, procs, errors)
    persisted = list(collect_agy(current, procs, errors))
    for entry in entries:
        if session_exists(entry['session_id']):
            persisted.append(entry)
        else:
            errors.append(f"{entry['pane']}: session has not been persisted; skipping empty TUI")
    # Retain failed restores independently. One failure must never stop new saves.
    pending = directory / 'assistant-restore-pending.json'
    if pending.exists():
        state = json.loads(pending.read_text())
        server = tmux('display-message', '-p', '#{pid}')
        occupied = {e['pane'] for e in persisted}
        for entry in state.get('sessions', []):
            pane = current.get(entry['pane'])
            if (entry['pane'] not in occupied and pane
                    and state.get('server_pid') == server
                    and entry.get('pane_id') == pane['pane_id']
                    and pane['cwd'] == entry['cwd']
                    and persisted_entry(entry)):
                persisted.append(entry)
    for error in errors:
        log(directory, error)
    return persisted


def bind_layout(directory, layout):
    """Write exact IDs INTO the layout before resurrect publishes its last link.

    This survives sidecar failure or interruption of the slower post-save hook.
    """
    entries = {e['pane']: e for e in save_entries(directory, panes()) if e.get('tool', 'codex') == 'codex'}
    lines = []
    bound = 0
    discarded = 0
    for line in layout.read_text().splitlines():
        fields = line.split('\t')
        if fields[0] == 'pane' and len(fields) >= 11:
            target = f'{fields[1]}:{fields[2]}.{fields[5]}'
            entry = entries.get(target)
            if entry and fields[7].lstrip(':') == entry['cwd']:
                fields[10] = ':' + shlex.join(['codex', *entry['argv'], 'resume', entry['session_id']])
                bound += 1
            elif codex_args(fields[10].lstrip(':')) is not None:
                # Resurrect's ps strategy matches PID prefixes (2994 also matches
                # 29941). Never retain a raw Codex command without exact ownership.
                fields[10] = ':'
                discarded += 1
        lines.append('\t'.join(fields))
    temporary = layout.with_suffix('.binding.tmp')
    temporary.write_text('\n'.join(lines) + '\n')
    os.replace(temporary, layout)
    log(directory, f'embedded {bound} exact Codex IDs in {layout.name}')
    if discarded:
        log(directory, f'discarded {discarded} unverified raw Codex commands from layout')


def save(directory):
    layout = (directory / 'last').resolve(strict=True)
    current = panes()
    entries = save_entries(directory, current)
    try:
        others = plugin_save()
    except Exception as exc:
        others = []
        log(directory, f'non-Codex adapter failed; saving Codex sessions anyway: {exc}')
    entries += collect_claude(current, processes(), others, directory)
    entries += [e for e in others if e['tool'] != 'claude']
    targets = {e['pane'] for e in entries}
    if len(targets) != len(entries):
        raise RuntimeError('duplicate pane mapping; preserving previous snapshot')
    state = dict(version=1, layout=layout.name, timestamp=time.time(), sessions=entries)
    # Historical files are never overwritten; the layout sidecar points to its latest save.
    history = directory / 'assistant-history'
    history.mkdir(exist_ok=True)
    atomic_json(history / f'{time.time_ns()}.json', state)
    atomic_json(Path(str(layout) + '.assistants.json'), state)
    atomic_json(directory / 'assistant-sessions.json', state)
    subprocess.run(['bash', str(NAMES), 'save'], check=True)
    if (directory / 'names.json').exists():
        shutil.copy2(directory / 'names.json', str(layout) + '.names.json')
    log(directory, f'saved {len(entries)} exact sessions for {layout.name}')
    # Keep a month of recovery metadata, always retaining the latest 100 files.
    backups = sorted(history.glob('*.json'), reverse=True)
    for path in backups[100:]:
        if path.stat().st_mtime < time.time() - 30 * 86400:
            path.unlink()


def load_state(directory):
    layout = (directory / 'last').resolve(strict=True)
    sidecar = Path(str(layout) + '.assistants.json')
    if sidecar.exists():
        state = json.loads(sidecar.read_text())
        if state.get('layout') != layout.name:
            raise RuntimeError('assistant snapshot does not match layout')
        return state
    # Old installations may have an overwritten sidecar. Recover only explicit IDs
    # in this exact layout; unrelated recent sessions are never substituted.
    entries = []
    for line in layout.read_text().splitlines():
        fields = line.split('\t')
        if fields[0] != 'pane' or len(fields) < 11:
            continue
        words = codex_args(fields[10].lstrip(':'))
        match = re.search(r'\bresume\s+(' + UUID + r')\b', fields[10])
        if words is not None and match:
            entries.append(dict(pane=f'{fields[1]}:{fields[2]}.{fields[5]}', tool='codex',
                                session_id=match[1], cwd=fields[7].lstrip(':'),
                                title=fields[6], argv=resume_options(words)))
    return dict(sessions=entries)


# Tools restored here with verified ownership. Everything else goes to the plugin.
EXACT = ('codex', 'antigravity')


def exact_resolvers(tool):
    """(process matcher, PID→ID resolver), looked up at call time."""
    return (agy_args, open_agy_sessions) if tool == 'antigravity' else (codex_args, open_sessions)


class RestoreIncomplete(RuntimeError):
    def __init__(self, entries):
        self.entries = entries
        super().__init__('restore incomplete for: ' + ', '.join(e['pane'] for e in entries))


def restore_saved_names(directory):
    layout = (directory / 'last').resolve()
    saved_names = Path(str(layout) + '.names.json')
    if saved_names.exists():
        subprocess.run(['bash', str(NAMES), 'restore', str(saved_names)], check=True)


def restore(directory, state, dry_run=False):
    seen = set()
    failed = []
    for entry in state['sessions']:
        if entry['tool'] not in EXACT:
            continue
        match_args, open_ids = exact_resolvers(entry['tool'])
        sid, target = entry['session_id'], entry['pane']
        if not re.fullmatch(UUID, sid) or target in seen:
            raise RuntimeError('invalid or duplicate restore record')
        seen.add(target)
        current = panes()
        if target not in current:
            log(directory, f'skip missing pane {target}')
            continue
        pane = current[target]
        procs = processes()
        tree = list(descendants(pane['pid'], procs))
        # Both foreground and process-tree guards. Never type into a live assistant.
        if pane['command'].lstrip('-') not in SHELLS or any(
                codex_args(procs[p][1]) is not None or agy_args(procs[p][1]) is not None
                for p in tree if p in procs):
            log(directory, f'skip occupied pane {target}')
            continue
        if not Path(entry['cwd']).is_dir():
            log(directory, f'skip missing cwd for {target}: {entry["cwd"]}')
            continue
        if entry['tool'] == 'antigravity':
            # The Homebrew `agy` wrapper disables auto-update for this launch.
            command = 'cd ' + shlex.quote(entry['cwd']) + ' && ' + shlex.join(
                ['agy', *agy_options(entry.get('argv', [])), f'--conversation={sid}'])
        else:
            options = resume_options(entry.get('argv', shlex.split(entry.get('cli_args', ''))))
            command = 'cd ' + shlex.quote(entry['cwd']) + ' && bash ' + shlex.quote(str(LAUNCHER)) + ' ' + shlex.join(options + ['-c', 'check_for_update_on_startup=false', 'resume', sid])
        if dry_run:
            log(directory, f'would restore {target}: {sid}')
            continue
        tmux('send-keys', '-t', pane['pane_id'], 'C-u')
        tmux('send-keys', '-l', '-t', pane['pane_id'], command)
        tmux('send-keys', '-t', pane['pane_id'], 'Enter')
        # Verify actual session ownership, not merely successful send-keys.
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            procs = processes()
            pids = [p for p in descendants(pane['pid'], procs)
                    if p in procs and match_args(procs[p][1]) is not None]
            if sid in open_ids(pids).values():
                if entry.get('title'):
                    tmux('select-pane', '-t', pane['pane_id'], '-T', entry['title'])
                log(directory, f'verified {target}: {sid}')
                break
            time.sleep(0.4)
        else:
            failed.append(target)
            log(directory, f'{target}: resume did not acquire expected session {sid}; inspect pane')
    others = []
    for entry in state['sessions']:
        if entry['tool'] in EXACT:
            continue
        if entry['tool'] == 'claude' and not re.fullmatch(UUID, entry.get('session_id', '')):
            # Older snapshots captured flags such as --dangerously-skip-permissions as IDs.
            log(directory, f"skip invalid Claude session for {entry['pane']}: {entry.get('session_id')}")
            continue
        if dry_run:
            log(directory, f"would restore {entry['tool']} {entry['pane']}: {entry['session_id']}")
        others.append(entry)
    if others and not dry_run:
        with tempfile.TemporaryDirectory(prefix='tmux-assistants-') as temp:
            atomic_json(Path(temp) / 'assistant-sessions.json', dict(sessions=others))
            try:
                subprocess.run(['bash', str(PLUGIN / 'restore-assistant-sessions.sh')],
                               env=dict(os.environ, TMUX_RESURRECT_DIR=temp), check=True,
                               stdin=subprocess.DEVNULL, capture_output=True)
            finally:
                plugin_log = Path(temp) / 'assistant-restore.log'
                if plugin_log.exists():
                    with (directory / 'assistant-restore.log').open('a') as f:
                        f.write(plugin_log.read_text())
    if failed:
        raise RestoreIncomplete([e for e in state['sessions'] if e['pane'] in failed])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('save', 'restore', 'inspect', 'bind-layout'))
    parser.add_argument('layout', nargs='?', type=Path)
    parser.add_argument('--state', type=Path)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    directory = data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / '.assistant-state.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.action == 'bind-layout':
            if args.layout is None:
                raise RuntimeError('bind-layout requires a layout file')
            bind_layout(directory, args.layout)
        elif args.action == 'save':
            save(directory)
        elif args.action == 'inspect':
            current, procs, errors = panes(), processes(), []
            print(json.dumps(collect_codex(current, procs, errors) + collect_agy(current, procs, errors), indent=2))
            for error in errors:
                print(error, file=sys.stderr)
        else:
            state = json.loads(args.state.read_text()) if args.state else load_state(directory)
            pending = directory / 'assistant-restore-pending.json'
            if not args.dry_run:
                current = panes()
                pending_state = dict(state, server_pid=tmux('display-message', '-p', '#{pid}'))
                pending_state['sessions'] = [dict(e, pane_id=current.get(e['pane'], {}).get('pane_id')) for e in state['sessions']]
                atomic_json(pending, pending_state)
            try:
                if not args.dry_run and not args.state:
                    restore_saved_names(directory)
                restore(directory, state, args.dry_run)
            except RestoreIncomplete as exc:
                if not args.dry_run:
                    failed_targets = {e['pane'] for e in exc.entries}
                    pending_state['sessions'] = [e for e in pending_state['sessions'] if e['pane'] in failed_targets]
                    atomic_json(pending, pending_state)
                raise
            finally:
                # Naming metadata must survive even a partially failed resume.
                if not args.dry_run and not args.state:
                    restore_saved_names(directory)
                # Releases resurrect-save-guard.sh: autosaves may now replace `last`.
                if not args.dry_run:
                    tmux('set-option', '-g', '@assistant-restore-done', '1')
            if not args.dry_run:
                pending.unlink(missing_ok=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'assistant-state: {exc}', file=sys.stderr)
        sys.exit(1)
