"""Process identity and normal Windows elevation for the trace collector."""
import ctypes
import os
import subprocess
import sys
from ctypes import wintypes as w
from pathlib import Path


def administrator():
    return os.name == 'nt' and bool(ctypes.windll.shell32.IsUserAnAdmin())


def process_info(pid):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise OSError(ctypes.get_last_error(), f'Cannot inspect process {pid}')
    try:
        name, size = ctypes.create_unicode_buffer(32768), w.DWORD(32768)
        kernel.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
        if not kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        times = [w.FILETIME() for _ in range(4)]
        kernel.GetProcessTimes.argtypes = [w.HANDLE] + [ctypes.POINTER(w.FILETIME)] * 4
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        created = times[0].dwLowDateTime | times[0].dwHighDateTime << 32
        return {'pid': pid, 'exe': name.value, 'created_filetime': created}
    finally:
        kernel.CloseHandle.argtypes = [w.HANDLE]
        kernel.CloseHandle(handle)


def processes():
    psapi = ctypes.WinDLL('psapi', use_last_error=True)
    ids, size = (w.DWORD * 32768)(), w.DWORD()
    if not psapi.EnumProcesses(ids, ctypes.sizeof(ids), ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    result = []
    for pid in ids[:size.value // ctypes.sizeof(w.DWORD)]:
        try:
            result.append(process_info(pid))
        except OSError:
            pass  # Protected system processes are outside the target inventory.
    return result


def same_process(identity):
    try:
        return process_info(identity['pid']) == identity
    except OSError:
        return False


def elevate(request):
    argv = [str(Path(__file__).with_name('trace.py')), '_worker', str(request)]
    shell = ctypes.WinDLL('shell32', use_last_error=True)
    shell.ShellExecuteW.argtypes = [w.HWND, w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, ctypes.c_int]
    shell.ShellExecuteW.restype = ctypes.c_void_p
    rc = shell.ShellExecuteW(None, 'runas', sys.executable, subprocess.list2cmdline(argv), str(request.parent), 0)
    if not rc or rc <= 32:
        raise OSError(f'Windows administrator elevation was not granted ({rc}).')
