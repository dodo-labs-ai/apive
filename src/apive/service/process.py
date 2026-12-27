"""Read process liveness without sending a signal on Windows."""

import ctypes
import os
from typing import Any


def pid_is_running(pid: Any) -> bool:
    try:
        normalized = int(pid)
    except (TypeError, ValueError, OverflowError):
        return False
    if normalized <= 0 or normalized > 0xFFFFFFFF:
        return False
    if os.name == "nt":
        kernel = ctypes.windll.kernel32
        # HANDLE is pointer-sized, including on 64-bit Windows.
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
        kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel.OpenProcess(0x1000, False, normalized)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return kernel.GetLastError() == 5  # ERROR_ACCESS_DENIED
        try:
            code = ctypes.c_ulong()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(normalized, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True
    return True
