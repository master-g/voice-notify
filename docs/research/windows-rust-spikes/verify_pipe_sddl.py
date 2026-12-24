"""Read back the actual kernel DACL SDDL from a live Named Pipe created by ipc-probe."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import subprocess
import time
from pathlib import Path

IPC_BIN = Path(__file__).resolve().parent / "target" / "release" / "ipc-probe.exe"

READ_CONTROL = 0x00020000
OPEN_EXISTING = 3
SE_KERNEL_OBJECT = 6
DACL_SECURITY_INFORMATION = 0x00000004
SDDL_REVISION_1 = 1

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.LocalFree.argtypes = [wintypes.HLOCAL]

advapi32.GetSecurityInfo.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
    ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.LPVOID),
    ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.LPVOID),
    ctypes.POINTER(wintypes.LPVOID),
]
advapi32.GetSecurityInfo.restype = wintypes.DWORD
advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
    wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
    ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(wintypes.ULONG),
]
advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL

pipe_name = rf"\\.\pipe\vn-sddl-verify-{os.getpid()}"
srv = subprocess.Popen([str(IPC_BIN), "--mode", "pipe", "--target", pipe_name], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
try:
    line = srv.stdout.readline().decode("utf-8").strip()
    print("server:", line)
    h = kernel32.CreateFileW(pipe_name, READ_CONTROL, 0, None, OPEN_EXISTING, 0, None)
    assert h != wintypes.HANDLE(-1).value, f"CreateFileW failed: {ctypes.get_last_error()}"
    try:
        sd = wintypes.LPVOID()
        rc = advapi32.GetSecurityInfo(h, SE_KERNEL_OBJECT, DACL_SECURITY_INFORMATION, None, None, None, None, ctypes.byref(sd))
        assert rc == 0, f"GetSecurityInfo failed: {rc}"
        try:
            sddl_ptr = wintypes.LPWSTR()
            ok = advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, SDDL_REVISION_1, DACL_SECURITY_INFORMATION, ctypes.byref(sddl_ptr), None)
            assert ok, f"ConvertSD failed: {ctypes.get_last_error()}"
            try:
                print("actual_pipe_dacl_sddl:", sddl_ptr.value)
            finally:
                kernel32.LocalFree(sddl_ptr)
        finally:
            kernel32.LocalFree(sd)
    finally:
        kernel32.CloseHandle(h)
finally:
    srv.kill()
    srv.wait(timeout=3.0)
