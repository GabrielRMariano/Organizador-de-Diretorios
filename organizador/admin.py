import ctypes
import os
import subprocess
import sys


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def build_command_parameters(extra_args: list[str] | None = None) -> str:
    args = list(sys.argv[1:])
    if extra_args:
        args.extend(extra_args)
    if getattr(sys, "frozen", False):
        return subprocess.list2cmdline(args)
    script_path = os.path.abspath(sys.argv[0])
    return subprocess.list2cmdline([script_path, *args])


def relaunch_as_admin() -> bool:
    executable = os.path.abspath(sys.executable)
    parameters = build_command_parameters()
    working_dir = os.getcwd()
    try:
        result = ctypes.windll.shell32.ShellExecuteW(
            None,
            "runas",
            executable,
            parameters,
            working_dir,
            1,
        )
        return int(result) > 32
    except Exception:
        return False


def ensure_admin_or_relaunch() -> bool:
    if is_admin() or "--no-elevate" in sys.argv:
        return True
    if relaunch_as_admin():
        sys.exit(0)
    return False
