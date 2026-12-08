import faulthandler
import os
import sys
import traceback
from organizador.admin import request_admin_at_startup, show_native_message
from organizador.config import APP_TITLE, NATIVE_FAULT_LOG

_fault_handle = None


def enable_native_crash_logger() -> None:
    global _fault_handle
    candidates = [
        NATIVE_FAULT_LOG,
        os.path.join(os.environ.get("LOCALAPPDATA") or ".", "OrganizaBackupsCache", NATIVE_FAULT_LOG),
        os.path.join(os.environ.get("TEMP") or ".", NATIVE_FAULT_LOG),
    ]
    for path in candidates:
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            _fault_handle = open(path, "a", encoding="utf-8")
            faulthandler.enable(file=_fault_handle, all_threads=True)
            return
        except OSError:
            continue


def log_fatal_error(details: str) -> None:
    candidates = [
        "organiza_backups_erro.log",
        os.path.join(os.environ.get("TEMP", "."), "organiza_backups_erro.log"),
    ]
    for path in candidates:
        try:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(details + "\n")
            return
        except OSError:
            continue


def is_cli_invocation() -> bool:
    exe_name = os.path.basename(sys.executable).lower() if getattr(sys, "frozen", False) else ""
    if "cli" in exe_name:
        return True
    return any(flag in sys.argv for flag in ("--cli", "--watchdog", "--cli-worker"))


def main() -> None:
    enable_native_crash_logger()
    try:
        if "--cli-worker" in sys.argv:
            from organizador.cli import run_cli_worker_once

            sys.exit(run_cli_worker_once())

        _, admin_notice = request_admin_at_startup()

        if is_cli_invocation():
            from organizador.cli import run_watchdog_supervisor

            sys.exit(run_watchdog_supervisor())

        from organizador.gui import run_gui

        run_gui(startup_admin_notice=admin_notice)
    except SystemExit:
        raise
    except Exception as exc:
        details = traceback.format_exc()
        log_fatal_error(details)
        show_native_message(
            APP_TITLE,
            f"Falha ao iniciar o aplicativo:\n\n{exc}\n\n"
            "Detalhes salvos em organiza_backups_erro.log",
        )


if __name__ == "__main__":
    main()
