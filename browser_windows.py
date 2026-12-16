"""Minimizar únicamente las ventanas Camoufox hijas de este servicio en Windows."""
import asyncio
import ctypes
import logging
import os
from ctypes import wintypes

log = logging.getLogger(__name__)


def headless_enabled():
    return os.getenv("BOT_HEADLESS", "false" if os.name == "nt" else "true").lower() == "true"


def browser_pids(processes, root_pid):
    descendants = {root_pid}
    while True:
        children = {pid for pid, parent, _ in processes if parent in descendants}
        expanded = descendants | children
        if expanded == descendants:
            break
        descendants = expanded
    return {pid for pid, _, name in processes
            if pid != root_pid and pid in descendants and name.lower() == "camoufox.exe"}


class ProcessEntry(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


class BrowserWindowMinimizer:
    def __init__(self):
        self.root_pid = os.getpid()
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        signatures = [
            (self.kernel.CreateToolhelp32Snapshot, [wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
            (self.kernel.Process32FirstW, [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)], wintypes.BOOL),
            (self.kernel.Process32NextW, [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)], wintypes.BOOL),
            (self.kernel.CloseHandle, [wintypes.HANDLE], wintypes.BOOL),
            (self.user.EnumWindows, [self.callback_type, wintypes.LPARAM], wintypes.BOOL),
            (self.user.GetWindowThreadProcessId, [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            (self.user.IsWindowVisible, [wintypes.HWND], wintypes.BOOL),
            (self.user.IsIconic, [wintypes.HWND], wintypes.BOOL),
            (self.user.ShowWindowAsync, [wintypes.HWND, ctypes.c_int], wintypes.BOOL),
        ]
        for function, arguments, result in signatures:
            function.argtypes = arguments
            function.restype = result

    def processes(self):
        snapshot = self.kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
        if snapshot == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = ProcessEntry()
            entry.dwSize = ctypes.sizeof(entry)
            result = []
            found = self.kernel.Process32FirstW(snapshot, ctypes.byref(entry))
            if not found:
                raise ctypes.WinError(ctypes.get_last_error())
            while found:
                result.append((entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile))
                found = self.kernel.Process32NextW(snapshot, ctypes.byref(entry))
            return result
        finally:
            self.kernel.CloseHandle(snapshot)

    def minimize(self):
        pids = browser_pids(self.processes(), self.root_pid)
        minimized = []
        if not pids:
            return minimized

        @self.callback_type
        def visit(window, _):
            pid = wintypes.DWORD()
            self.user.GetWindowThreadProcessId(window, ctypes.byref(pid))
            if (pid.value in pids and self.user.IsWindowVisible(window)
                    and not self.user.IsIconic(window)):
                # SW_SHOWMINNOACTIVE: minimizar sin activar otra ventana.
                if self.user.ShowWindowAsync(window, 7):
                    minimized.append(pid.value)
            return True

        if not self.user.EnumWindows(visit, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        return minimized

    async def run(self):
        failed = False
        while True:
            try:
                pids = await asyncio.to_thread(self.minimize)
                if pids:
                    log.info("Ventanas SUNAT minimizadas PID=%s", sorted(set(pids)))
                failed = False
            except Exception:
                if not failed:
                    log.exception("No se pudieron minimizar las ventanas SUNAT; se reintentará")
                failed = True
            await asyncio.sleep(0.5)
