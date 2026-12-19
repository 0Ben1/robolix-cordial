#!/usr/bin/env python3
"""Identify only the Cordial instance holding this exact profile lock.

For a browser-requested replacement, request graceful termination through a
pidfd. Never select by process-name regex or signal a different profile.
"""
import argparse
import fcntl
import os
from pathlib import Path
import select
import signal
import stat
import sys

from network_recovery import Target


def file_id(path):
    value = Path(path).stat()
    return value.st_dev, value.st_ino


def has_lock_fd(pid, identity):
    try:
        fds = list(Path(f'/proc/{pid}/fd').iterdir())
    except (FileNotFoundError, PermissionError):
        return False
    for fd in fds:
        try:
            if file_id(fd) == identity:
                return True
        except (FileNotFoundError, PermissionError):
            continue
    return False


def prepare(profile_dir, allowed_executables, replace, timeout=15):
    lock = profile_dir / '.lock'
    if not lock.exists():
        return 0
    fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    target = None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise RuntimeError('Profile lock is not an owned regular file')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            return 0  # Runtime still takes its own lock at launch.
        if not replace:
            return 10  # An ordinary menu click must not restart an existing game.
        identity = st.st_dev, st.st_ino
        allowed = {file_id(p): p for p in allowed_executables if p.is_file()}
        candidates = []
        for proc in Path('/proc').iterdir():
            if not proc.name.isdecimal() or int(proc.name) == os.getpid():
                continue
            try:
                binary = allowed.get(file_id(proc/'exe'))
                if binary is None or proc.stat().st_uid != os.getuid():
                    continue
                argv = (proc/'cmdline').read_bytes().split(b'\0')
                if b'--vulkan-probe' in argv or b'--game-activity' not in argv:
                    continue
                if not has_lock_fd(int(proc.name), identity):
                    continue
                candidates.append((int(proc.name), binary))
            except (FileNotFoundError, PermissionError):
                continue
        if len(candidates) != 1:
            raise RuntimeError('Profile holder is unknown or ambiguous; close that client manually')
        pid, binary = candidates[0]
        target = Target(pid, binary)
        target.check()
        if file_id(lock) != identity or not has_lock_fd(pid, identity):
            raise RuntimeError('Profile ownership changed before replacement')
        signal.pidfd_send_signal(target.pidfd, signal.SIGTERM)
        if not select.select([target.pidfd], [], [], timeout)[0]:
            raise RuntimeError('Client did not close gracefully; no forced kill attempted')
        # A descendant still holding the same description must also release it.
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('The profile remains locked after the client exited') from exc
        return 0
    finally:
        if target is not None:
            target.close()
        os.close(fd)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--profile-dir', type=Path, required=True)
    ap.add_argument('--allow-executable', type=Path, action='append', required=True)
    ap.add_argument('--replace', action='store_true')
    args = ap.parse_args()
    try:
        return prepare(args.profile_dir, args.allow_executable, args.replace)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f'roblox-cordial: {exc}', file=sys.stderr)
        return 3

if __name__ == '__main__':
    raise SystemExit(main())
