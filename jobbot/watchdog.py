"""A wall-clock cap on one job's browser work.

Playwright's own timeouts cover clicks, fills and page loads, but not every call: on a page
whose scripts freeze the tab, or in a browser that silently died, `evaluate`, `count` and
`title` wait forever, and the whole cycle with them (seen for a week on
easyofficesoftware.com/career: every company cycle stalled there until the loop's 45-minute
watchdog killed it, so no other company job was tried). The watchdog below runs on a helper
thread. When a job outlives its deadline it kills the browser processes this bot started,
which makes the stuck Playwright call raise, so the runner can log the job as hung and carry
on with a fresh browser.

Windows only (the bot is): the process tree is read with the Toolhelp snapshot API, so no
extra package is needed.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
from typing import Callable

BROWSER_EXES = ("brave.exe", "chrome.exe", "msedge.exe", "chromium.exe")


class Watchdog:
    """`with Watchdog(seconds, on_expire):` runs `on_expire()` once if the block outlives the deadline.

    `fired` tells afterwards whether it did. The callback runs on a helper thread while the
    block is still stuck, so it may only do what is safe from another thread: print, and
    kill processes. Playwright's sync objects must not be touched from there.
    """

    def __init__(self, seconds: float, on_expire: Callable[[], None]) -> None:
        self.seconds = seconds
        self.fired = False
        self._on_expire = on_expire
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True

    def _expire(self) -> None:
        self.fired = True
        self._on_expire()

    def __enter__(self) -> "Watchdog":
        self._timer.start()
        return self

    def __exit__(self, *exc) -> bool:
        self._timer.cancel()
        return False


def _processes() -> dict[int, tuple[int, str]]:
    """pid -> (parent pid, lower-case exe name) for every process on this Windows PC."""
    if sys.platform != "win32":
        return {}
    from ctypes import wintypes

    class Entry(ctypes.Structure):   # PROCESSENTRY32W
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    for fn in (k32.Process32FirstW, k32.Process32NextW):
        fn.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        fn.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)   # TH32CS_SNAPPROCESS
    if snap in (None, wintypes.HANDLE(-1).value):   # INVALID_HANDLE_VALUE
        return {}
    table: dict[int, tuple[int, str]] = {}
    entry = Entry()
    entry.dwSize = ctypes.sizeof(Entry)
    try:
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            table[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile.lower())
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return table


def descendants(pid: int, table: dict[int, tuple[int, str]] | None = None) -> dict[int, str]:
    """Every process started by `pid`, directly or through others: pid -> exe name."""
    table = table if table is not None else _processes()
    found: dict[int, str] = {}
    frontier = [pid]
    while frontier:
        parent = frontier.pop()
        for child, (ppid, exe) in table.items():
            if ppid == parent and child != pid and child not in found:
                found[child] = exe
                frontier.append(child)
    return found


def browser_pids() -> list[int]:
    """The browser processes this bot started (Playwright's driver launches them under us).
    Your own Brave windows are not descendants of the bot, so they are never listed."""
    return [p for p, exe in descendants(os.getpid()).items() if exe in BROWSER_EXES]


def kill_browser() -> int:
    """Force-closes the bot's browser (every one of its processes). Returns how many were hit.
    Pending Playwright calls on it then fail with "Target ... has been closed" instead of hanging."""
    pids = browser_pids()
    if pids:
        subprocess.run(["taskkill", "/F", *(arg for p in pids for arg in ("/PID", str(p)))],
                       capture_output=True)
    return len(pids)
