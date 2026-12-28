"""Operating-system memory measurements and actual allocation failures."""
import ctypes
import os
import subprocess
import sys
from dataclasses import dataclass

MIB = 1024 ** 2
GIB = 1024 ** 3


@dataclass(frozen=True)
class MemoryInfo:
    physical: int = 0
    available: int = 0
    source: str = "unknown"
    commit: int = 0
    commit_limit: int = 0

    @property
    def used_fraction(self):
        if self.physical and self.source not in ("unknown", "sysconf-physical"):
            return 1 - self.available / self.physical
        return None


def _windows_commit():
    class Performance(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong)] + [
            (name, ctypes.c_size_t) for name in
            ("commit", "limit", "peak", "physical", "available", "cache",
             "kernel", "paged", "nonpaged", "page")] + [
            (name, ctypes.c_ulong) for name in ("handles", "processes", "threads")]

    counters = Performance()
    counters.size = ctypes.sizeof(counters)
    if ctypes.windll.psapi.GetPerformanceInfo(ctypes.byref(counters), counters.size):
        return counters.commit * counters.page, counters.limit * counters.page
    return 0, 0


def memory_info():
    """Read physical and currently available RAM without optional packages."""
    try:
        if os.name == "nt":
            class Status(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                    (name, ctypes.c_ulonglong) for name in
                    ("physical", "available", "page_total", "page_available", "virtual", "virtual_available", "extended")]
            state = Status()
            state.length = ctypes.sizeof(state)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(state)):
                return MemoryInfo(int(state.physical), int(state.available), "GlobalMemoryStatusEx",
                                  *_windows_commit())
        elif os.path.isfile("/proc/meminfo"):
            with open("/proc/meminfo", encoding="ascii") as stream:
                rows = {parts[0].rstrip(":"): int(parts[1]) * 1024 for line in stream
                        if len(parts := line.split()) >= 2 and parts[1].isdigit()}
            return MemoryInfo(rows.get("MemTotal", 0), rows.get("MemAvailable", rows.get("MemFree", 0)), "/proc/meminfo")
        elif sys.platform == "darwin":
            total = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=.4))
            headline, *lines = subprocess.check_output(["vm_stat"], text=True, timeout=.4).splitlines()
            page = int(headline.split("page size of ")[1].split()[0])
            counters = dict(line.rstrip(".").split(":", 1) for line in lines if ":" in line)
            available = page * sum(int(counters[k]) for k in ("Pages free", "Pages inactive", "Pages speculative"))
            return MemoryInfo(total, available, "vm_stat")
        else:
            page = os.sysconf("SC_PAGE_SIZE")
            physical = page * os.sysconf("SC_PHYS_PAGES")
            try:
                return MemoryInfo(physical, page * os.sysconf("SC_AVPHYS_PAGES"), "sysconf")
            except (OSError, ValueError):
                return MemoryInfo(physical, 0, "sysconf-physical")
    except (OSError, AttributeError, ValueError, IndexError, KeyError, subprocess.SubprocessError):
        pass
    return MemoryInfo()


def process_memory(pid=None):
    """Private bytes and working set of one process. Missing counters are None."""
    pid = os.getpid() if pid is None else pid
    try:
        if os.name == "nt":
            class Counters(ctypes.Structure):
                _fields_ = [("cb", ctypes.c_ulong), ("faults", ctypes.c_ulong)] + [
                    (name, ctypes.c_size_t) for name in ("peak_ws", "ws", "peak_paged", "paged", "peak_nonpaged",
                                                       "nonpaged", "pagefile", "peak_pagefile", "private")]
            state = Counters()
            state.cb = ctypes.sizeof(state)
            kernel = ctypes.windll.kernel32
            kernel.OpenProcess.restype = ctypes.c_void_p
            kernel.CloseHandle.argtypes = [ctypes.c_void_p]
            query = ctypes.windll.psapi.GetProcessMemoryInfo
            query.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
            handle = kernel.OpenProcess(0x1000 | 0x0010, False, pid)
            if handle:
                try:
                    if query(handle, ctypes.byref(state), state.cb):
                        return int(state.private), int(state.ws)
                finally:
                    kernel.CloseHandle(handle)
        elif os.path.isdir("/proc"):
            with open(f"/proc/{pid}/status", encoding="ascii") as stream:
                rows = dict(line.split(":", 1) for line in stream if ":" in line)
            rss = int(rows.get("VmRSS", "0").split()[0]) * 1024
            # Anonymous resident pages are Linux's inexpensive private measurement.
            anon = rows.get("RssAnon")
            return int(anon.split()[0]) * 1024 if anon else None, rss
        else:
            rss = subprocess.check_output(["ps", "-p", str(pid), "-o", "rss="], text=True,
                                          timeout=.4, stderr=subprocess.DEVNULL)
            return None, int(rss.strip()) * 1024
    except (OSError, AttributeError, ValueError, IndexError, subprocess.SubprocessError):
        pass
    return None, None


def process_bytes():
    private, resident = process_memory()
    return private or resident or 0


def tree_bytes(pid=None, *, physical=False):
    """Real memory of a process and all its descendants, on any system.

    Windows: private commit (PrivateUsage) per process, read with the Win32 API.
    Linux: resident set (VmRSS) from /proc. macOS and other Unix: resident set
    from ``ps``. Returns (bytes, process count); (0, 0) if it cannot be read.
    These counters describe the router's process tree, independently of the
    physical-memory measurement used to control workers.
    """
    pid = os.getpid() if pid is None else int(pid)
    try:
        if os.name == "nt":
            return _tree_bytes_windows(pid, physical=physical)
        if os.path.isdir("/proc/self"):
            return _tree_bytes_proc(pid)
        return _tree_bytes_ps(pid)
    except Exception:
        return 0, 0


def _descendants(pid, parents):
    """pid and every process whose chain of parents reaches it."""
    children = {}
    for child, parent in parents.items():
        children.setdefault(parent, []).append(child)
    tree, todo = [], [pid]
    while todo:
        p = todo.pop()
        if p in tree:
            continue
        tree.append(p)
        todo.extend(children.get(p, ()))
    return tree


def _tree_bytes_windows(pid, *, physical=False):
    from ctypes import wintypes
    k32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi

    class Entry(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", ctypes.c_long), ("flags", wintypes.DWORD),
                    ("exe", ctypes.c_char * 260)]

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in ("peak_ws", "ws", "peak_paged", "paged", "peak_nonpaged",
                                               "nonpaged", "pagefile", "peak_pagefile", "private")]

    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.OpenProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    parents = {}
    entry = Entry()
    entry.size = ctypes.sizeof(Entry)
    ok = k32.Process32First(snap, ctypes.byref(entry))
    while ok:
        if entry.pid != entry.parent:
            parents[entry.pid] = entry.parent
        ok = k32.Process32Next(snap, ctypes.byref(entry))
    k32.CloseHandle(snap)
    total = count = 0
    for p in _descendants(pid, parents):
        handle = k32.OpenProcess(0x1000 | 0x0010, False, p)
        if not handle:
            continue
        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            total += counters.ws if physical else counters.private
            count += 1
        k32.CloseHandle(handle)
    return total, count


def _tree_bytes_proc(pid):
    parents, rss = {}, {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/status", encoding="ascii", errors="replace") as stream:
                fields = dict(line.split(":", 1) for line in stream if ":" in line)
            parents[int(name)] = int(fields.get("PPid", "0").split()[0])
            rss[int(name)] = int(fields.get("VmRSS", "0 kB").split()[0]) * 1024
        except (OSError, ValueError, IndexError):
            continue
    tree = _descendants(pid, parents)
    return sum(rss.get(p, 0) for p in tree), len(tree)


def _tree_bytes_ps(pid):
    import subprocess
    out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,rss="], capture_output=True, text=True, timeout=5).stdout
    parents, rss = {}, {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3 and all(x.isdigit() for x in parts):
            parents[int(parts[0])] = int(parts[1])
            rss[int(parts[0])] = int(parts[2]) * 1024
    tree = _descendants(pid, parents)
    return sum(rss.get(p, 0) for p in tree), len(tree)

class ResourceLimit(ValueError):
    """A real allocation or an array index limit failed."""

    def __init__(self, report):
        self.report = report
        super().__init__(", ".join(report["reasons"]))

    def __reduce__(self):
        return type(self), (self.report,)
