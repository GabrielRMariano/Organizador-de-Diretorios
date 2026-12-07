import ctypes
from ctypes import wintypes
import os
import shutil
import subprocess
import sys

SEE_MASK_NOCLOSEPROCESS = 0x00000040
SW_SHOWNORMAL = 1
WAIT_TIMEOUT = 0x00000102
DRIVE_REMOTE = 4
ELEVATED_FLAG = "--elevated-attempt"
NO_ELEVATE_FLAG = "--no-elevate"
MB_ICONERROR = 0x00000010
MB_ICONQUESTION = 0x00000020
MB_YESNO = 0x00000004
IDYES = 6


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIconOrMonitor", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


def disable_windows_critical_error_dialogs() -> None:
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetErrorMode.argtypes = [wintypes.UINT]
        kernel32.SetErrorMode.restype = wintypes.UINT
        kernel32.SetErrorMode(0x0001 | 0x8000)
    except Exception:
        pass


def show_native_message(title: str, text: str, flags: int = MB_ICONERROR) -> int:
    try:
        user32 = ctypes.windll.user32
        user32.MessageBoxW.argtypes = [
            wintypes.HWND,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.UINT,
        ]
        user32.MessageBoxW.restype = ctypes.c_int
        return int(user32.MessageBoxW(None, text, title, flags))
    except Exception:
        return 0


def is_admin() -> bool:
    try:
        shell32 = ctypes.windll.shell32
        shell32.IsUserAnAdmin.argtypes = []
        shell32.IsUserAnAdmin.restype = wintypes.BOOL
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


def is_network_or_remote_path(file_path: str) -> bool:
    abs_path = os.path.abspath(file_path)
    if abs_path.startswith("\\\\"):
        return True
    drive, _ = os.path.splitdrive(abs_path)
    if not drive:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetDriveTypeW.restype = wintypes.UINT
        return int(kernel32.GetDriveTypeW(drive + "\\")) == DRIVE_REMOTE
    except Exception:
        return False


def prepare_elevatable_executable() -> tuple[str, str]:
    raw_exe = os.path.abspath(sys.executable)
    if getattr(sys, "frozen", False) and is_network_or_remote_path(raw_exe):
        public_base = os.environ.get("PUBLIC") or os.environ.get("ProgramData") or r"C:\Users\Public"
        staging_dir = os.path.join(public_base, "OrganizaBackupsRuntime")
        try:
            os.makedirs(staging_dir, exist_ok=True)
            staged_exe = os.path.join(staging_dir, os.path.basename(raw_exe))
            shutil.copy2(raw_exe, staged_exe)
            return staged_exe, staging_dir
        except OSError:
            pass
    safe_dir = os.environ.get("SystemRoot") or r"C:\Windows"
    if not getattr(sys, "frozen", False):
        script_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
        if os.path.isdir(script_dir) and not is_network_or_remote_path(script_dir):
            safe_dir = script_dir
    else:
        exe_dir = os.path.dirname(raw_exe)
        if os.path.isdir(exe_dir) and not is_network_or_remote_path(exe_dir):
            safe_dir = exe_dir
    return raw_exe, safe_dir


def build_command_parameters(extra_args: list[str] | None = None) -> str:
    filtered_args = [
        arg
        for arg in sys.argv[1:]
        if arg not in (ELEVATED_FLAG, NO_ELEVATE_FLAG)
    ]
    if extra_args:
        for arg in extra_args:
            if arg not in filtered_args:
                filtered_args.append(arg)
    if getattr(sys, "frozen", False):
        return subprocess.list2cmdline(filtered_args) if filtered_args else ""
    script_path = os.path.abspath(sys.argv[0])
    return subprocess.list2cmdline([script_path, *filtered_args])


def relaunch_as_admin() -> tuple[bool, str]:
    executable, working_dir = prepare_elevatable_executable()
    parameters = build_command_parameters([ELEVATED_FLAG])

    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetLastError.argtypes = []
    kernel32.GetLastError.restype = wintypes.DWORD

    exec_info = SHELLEXECUTEINFOW()
    exec_info.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    exec_info.fMask = SEE_MASK_NOCLOSEPROCESS
    exec_info.hwnd = None
    exec_info.lpVerb = "runas"
    exec_info.lpFile = executable
    exec_info.lpParameters = parameters if parameters else None
    exec_info.lpDirectory = working_dir
    exec_info.nShow = SW_SHOWNORMAL

    try:
        launched = bool(shell32.ShellExecuteExW(ctypes.byref(exec_info)))
    except Exception as exc:
        return False, f"Falha ao chamar elevação UAC: {exc}"

    if not launched:
        err_code = int(kernel32.GetLastError())
        if err_code == 1223:
            return False, "A solicitação de permissão de Administrador foi recusada ou cancelada."
        return False, f"O Windows não pôde iniciar como Administrador (código {err_code})."

    proc_handle = exec_info.hProcess
    if proc_handle:
        try:
            wait_res = int(kernel32.WaitForSingleObject(proc_handle, 1200))
            if wait_res != WAIT_TIMEOUT:
                exit_code = wintypes.DWORD(0)
                kernel32.GetExitCodeProcess(proc_handle, ctypes.byref(exit_code))
                if int(exit_code.value) != 0:
                    return (
                        False,
                        "O processo como Administrador iniciou, mas encerrou imediatamente "
                        f"(código {int(exit_code.value)}). Caso esteja executando de uma pasta "
                        "privada de outro usuário, copie o executável para C:\\Temp ou Área de Trabalho Pública.",
                    )
        finally:
            kernel32.CloseHandle(proc_handle)

    return True, ""


def request_admin_at_startup() -> tuple[bool, str]:
    disable_windows_critical_error_dialogs()
    if is_admin() or NO_ELEVATE_FLAG in sys.argv:
        return True, ""
    if ELEVATED_FLAG in sys.argv:
        return False, "O aplicativo foi reaberto, porém o Windows não concedeu privilégio de Administrador."

    succeeded, error_message = relaunch_as_admin()
    if succeeded:
        sys.exit(0)
    return False, error_message
