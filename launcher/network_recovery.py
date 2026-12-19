#!/usr/bin/env python3
"""Release a Cordial client's TCP connections when their source address vanishes.

The engine can retain pooled HTTPS connections after a VPN address disappears.
Closing only those unusable sockets lets its existing error/retry path reconnect.
No packet contents, authentication data, engine memory, routes or DNS are touched.
This does not handle a route change that retains the same local address.
"""
import argparse
import ctypes
import errno
import ipaddress
import json
import os
from pathlib import Path
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import time

LIBC = ctypes.CDLL(None, use_errno=True)
LIBC.pidfd_getfd.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint]
LIBC.pidfd_getfd.restype = ctypes.c_int
ADDRESS_GROUPS = 0x10 | 0x100  # RTMGRP_IPV4_IFADDR | RTMGRP_IPV6_IFADDR


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}), flush=True)


def local_addresses():
    result = subprocess.run(["ip", "-j", "address", "show"], check=True,
                            capture_output=True, text=True, timeout=5)
    return {str(ipaddress.ip_address(a["local"]))
            for interface in json.loads(result.stdout)
            for a in interface.get("addr_info", [])}


def address_event(data):
    offset = 0
    while offset + 16 <= len(data):
        length, kind = struct.unpack_from("=IH", data, offset)
        if length < 16 or offset + length > len(data):
            raise ValueError("Malformed route event")
        if kind in (20, 21):  # RTM_NEWADDR, RTM_DELADDR
            return True
        offset += (length + 3) & ~3
    return False


class Target:
    def __init__(self, pid, executable):
        self.pid = pid
        self.proc = Path("/proc") / str(pid)
        self.pidfd = os.pidfd_open(pid)
        try:
            self.start = self.starttime()
            expected = Path(executable).stat()
            actual = (self.proc / "exe").stat()
            self.identity = (expected.st_dev, expected.st_ino)
            if (actual.st_dev, actual.st_ino) != self.identity:
                raise ValueError("Target executable does not match")
            self.check()
        except BaseException:
            os.close(self.pidfd)
            raise

    def starttime(self):
        return (self.proc / "stat").read_text().rsplit(")", 1)[1].split()[19]

    def check(self):
        if select.select([self.pidfd], [], [], 0)[0]:
            raise ProcessLookupError("Target exited")
        actual = (self.proc / "exe").stat()
        if self.starttime() != self.start or (actual.st_dev, actual.st_ino) != self.identity:
            raise ProcessLookupError("Target identity changed")
        if (self.proc / "ns/net").readlink() != Path("/proc/self/ns/net").readlink():
            raise ValueError("Recovery and target must share a network namespace")

    def close(self):
        os.close(self.pidfd)


def release_unassigned(target):
    """Inspect metadata only; duplicate fds before validating against reuse."""
    target.check()
    assigned = local_addresses()
    count = 0
    visited = set()
    for entry in list((target.proc / "fd").iterdir()):
        try:
            name = os.readlink(entry)
        except FileNotFoundError:
            continue
        if not name.startswith("socket:["):
            continue
        inode = int(name[8:-1])
        if inode in visited:
            continue
        visited.add(inode)
        duplicate = LIBC.pidfd_getfd(target.pidfd, int(entry.name), 0)
        if duplicate < 0:
            code = ctypes.get_errno()
            if code in (errno.EBADF, errno.ESRCH):
                continue
            raise OSError(code, os.strerror(code))
        try:
            info = os.fstat(duplicate)
            if not stat.S_ISSOCK(info.st_mode) or info.st_ino != inode:
                continue
            with socket.socket(fileno=os.dup(duplicate)) as candidate:
                if candidate.family not in (socket.AF_INET, socket.AF_INET6):
                    continue
                if candidate.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM:
                    continue
                try:
                    local = ipaddress.ip_address(candidate.getsockname()[0])
                    if isinstance(local, ipaddress.IPv6Address) and local.ipv4_mapped:
                        local = local.ipv4_mapped
                    candidate.getpeername()  # Ignore listeners/unconnected sockets.
                except OSError:
                    continue
                if local.is_unspecified or local.is_loopback or local.is_link_local:
                    continue
                if str(local) in assigned:
                    continue
                # Re-read at the effect boundary: a quick reconnect can restore it.
                target.check()
                assigned = local_addresses()
                if str(local) in assigned:
                    continue
                try:
                    candidate.shutdown(socket.SHUT_RDWR)
                except OSError as error:
                    if error.errno == errno.ENOTCONN:
                        continue
                    raise
                count += 1
                emit("released_unassigned_tcp", pid=target.pid, inode=inode,
                     family=candidate.family.name)
        finally:
            os.close(duplicate)
    return count


def discover_child(parent_pid, executable, timeout=30):
    """Bounded launch discovery, never global name-based process selection."""
    parentfd = os.pidfd_open(parent_pid)
    expected = Path(executable).stat()
    identity = (expected.st_dev, expected.st_ino)
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if select.select([parentfd], [], [], 0)[0]:
                raise ProcessLookupError("Launcher exited before client discovery")
            parents, candidates = {}, []
            for proc in Path("/proc").iterdir():
                if not proc.name.isdigit():
                    continue
                try:
                    fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
                    pid = int(proc.name)
                    parents[pid] = int(fields[1])
                    binary = (proc / "exe").stat()
                    if (binary.st_dev, binary.st_ino) == identity:
                        # GTK briefly runs this same executable as a Vulkan
                        # probe. It is not the client whose sockets we own.
                        argv = (proc / "cmdline").read_bytes().split(b"\0")
                        if b"--vulkan-probe" not in argv:
                            candidates.append(pid)
                except (OSError, ValueError):
                    continue
            matches = []
            for pid in candidates:
                ancestor, seen = pid, set()
                while ancestor in parents and ancestor not in seen:
                    if ancestor == parent_pid:
                        matches.append(pid)
                        break
                    seen.add(ancestor)
                    ancestor = parents[ancestor]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise RuntimeError("Ambiguous client descendants")
            select.select([parentfd], [], [], 0.1)
        raise TimeoutError("No exact client descendant appeared")
    finally:
        os.close(parentfd)


def watch(target, delay=2.0, ready=None):
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW | socket.SOCK_CLOEXEC,
                       socket.NETLINK_ROUTE) as route:
        route.bind((0, ADDRESS_GROUPS))
        route.setblocking(False)
        # Subscribe before the initial scan so a concurrent change cannot be lost.
        release_unassigned(target)
        deadline = None
        emit("ready", pid=target.pid, debounce_seconds=delay,
             scope="TCP sockets with removed non-loopback source addresses")
        if ready is not None:
            ready()
        while True:
            wait = max(0, deadline - time.monotonic()) if deadline is not None else None
            readable, _, _ = select.select([route, target.pidfd], [], [], wait)
            if target.pidfd in readable:
                emit("target_exited", pid=target.pid)
                return
            if route in readable:
                while True:
                    try:
                        data, _, flags, sender = route.recvmsg(65536)
                    except BlockingIOError:
                        break
                    except OSError as error:
                        if error.errno == errno.ENOBUFS:
                            deadline = time.monotonic() + delay
                            break
                        raise
                    if sender[0] != 0:
                        continue  # Only kernel-originated route events.
                    if flags & socket.MSG_TRUNC or address_event(data):
                        deadline = time.monotonic() + delay
            if deadline is not None and time.monotonic() >= deadline:
                release_unassigned(target)
                deadline = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--pid", type=int)
    source.add_argument("--parent-pid", type=int)
    parser.add_argument("--executable", type=Path, required=True)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    pid = args.pid or discover_child(args.parent_pid, args.executable)
    target = Target(pid, args.executable)
    try:
        watch(target)
    finally:
        target.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as error:
        emit("stopped", error=str(error))
        raise SystemExit(1)
