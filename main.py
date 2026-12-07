import os
import traceback
from organizador.admin import request_admin_at_startup, show_native_message
from organizador.config import APP_TITLE
from organizador.gui import run_gui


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


def main() -> None:
    try:
        _, admin_notice = request_admin_at_startup()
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
