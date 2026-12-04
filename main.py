from organizador.admin import ensure_admin_or_relaunch
from organizador.gui import run_gui


def main() -> None:
    ensure_admin_or_relaunch()
    run_gui()


if __name__ == "__main__":
    main()
