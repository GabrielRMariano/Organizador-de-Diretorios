import ctypes
import json
import os
import subprocess
import sys
import tempfile
import time
from organizador.admin import is_admin
from organizador.checkpoint import load_matching_checkpoint, save_active_checkpoint
from organizador.config import BACKUP_SLOTS, format_bytes, format_duration
from organizador.detector import detect_backup_disks
from organizador.estimator import estimate_plan_duration
from organizador.mover import (
    execute_organization_plan,
    scan_organization_plan,
    validate_slot_paths,
)
from organizador.report import format_report_text, save_report_file

CREATE_NEW_CONSOLE = 0x00000010
MAX_WATCHDOG_RESTARTS = 10


def ensure_console_attached() -> None:
    has_stdout = False
    try:
        if sys.stdout is not None and sys.stdout.fileno() >= 0:
            has_stdout = True
    except Exception:
        has_stdout = False

    if not has_stdout:
        try:
            ctypes.windll.kernel32.AllocConsole()
            sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)
            sys.stderr = open("CONOUT$", "w", encoding="utf-8", buffering=1)
            sys.stdin = open("CONIN$", "r", encoding="utf-8")
        except Exception:
            pass
    try:
        ctypes.windll.kernel32.SetConsoleTitleW(
            "Organizador de Backups - Modo Servidor Blindado (Robocopy + Watchdog)"
        )
    except Exception:
        pass


def _extract_arg_value(flag: str) -> str:
    if flag in sys.argv:
        idx = sys.argv.index(flag)
        if idx + 1 < len(sys.argv):
            return sys.argv[idx + 1]
    return ""


def write_temp_slots_config(slot_paths: dict[str, str]) -> str:
    base_dir = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    cache_dir = os.path.join(base_dir, "OrganizaBackupsCache")
    try:
        os.makedirs(cache_dir, exist_ok=True)
    except OSError:
        cache_dir = tempfile.gettempdir()
    cfg_path = os.path.join(cache_dir, "cli_slots_config.json")
    with open(cfg_path, "w", encoding="utf-8") as handle:
        json.dump(slot_paths, handle, ensure_ascii=False, indent=2)
    return cfg_path


def load_slots_from_args_or_detect(interactive: bool = True) -> dict[str, str]:
    cfg_file = _extract_arg_value("--slots-file")
    slot_paths: dict[str, str] = {}
    if cfg_file and os.path.isfile(cfg_file):
        try:
            with open(cfg_file, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
            if isinstance(raw, dict):
                for slot in BACKUP_SLOTS:
                    slot_paths[slot] = str(raw.get(slot, "")).strip()
        except (OSError, ValueError):
            slot_paths = {}

    if not all(slot_paths.get(s) for s in BACKUP_SLOTS):
        detected = detect_backup_disks()
        for slot in BACKUP_SLOTS:
            if not slot_paths.get(slot):
                slot_paths[slot] = detected.get(slot, "")

    if interactive:
        for slot in BACKUP_SLOTS:
            while not slot_paths.get(slot) or not os.path.isdir(slot_paths[slot]):
                print(f"\nDisco '{slot}' não foi localizado automaticamente.")
                try:
                    typed = input(f"Informe o caminho para {slot} (ex: D:\\): ").strip().strip('"')
                except EOFError:
                    break
                if typed and os.path.isdir(typed):
                    slot_paths[slot] = os.path.abspath(typed)
                else:
                    print(f"Caminho inválido ou inacessível: {typed}")

    return slot_paths


def launch_detached_watchdog_console(
    slot_paths: dict[str, str],
    auto_yes: bool = True,
) -> bool:
    cfg_path = write_temp_slots_config(slot_paths)
    extra_flags = ["--watchdog", "--no-elevate", "--slots-file", cfg_path]
    if auto_yes:
        extra_flags.append("--auto-yes")

    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        cli_companion = os.path.join(exe_dir, "OrganizaBackups_CLI.exe")
        target_exe = cli_companion if os.path.isfile(cli_companion) else os.path.abspath(sys.executable)
        cmd = [target_exe, *extra_flags]
    else:
        python_bin = os.path.abspath(sys.executable)
        if python_bin.lower().endswith("pythonw.exe"):
            candidate = os.path.join(os.path.dirname(python_bin), "python.exe")
            if os.path.isfile(candidate):
                python_bin = candidate
        script_path = os.path.abspath(sys.argv[0])
        cmd = [python_bin, script_path, *extra_flags]

    try:
        subprocess.Popen(cmd, creationflags=CREATE_NEW_CONSOLE)
        return True
    except OSError:
        return False


def run_cli_worker_once() -> int:
    ensure_console_attached()
    slot_paths = load_slots_from_args_or_detect(interactive=False)
    problems = validate_slot_paths(slot_paths)
    if problems:
        for err in problems:
            print(f"[ERRO] {err}", flush=True)
        return 2

    print("\n[WORKER] Analisando discos e verificando checkpoint ativo...", flush=True)
    scan = scan_organization_plan(
        slot_paths=slot_paths,
        progress_callback=lambda msg: print(f"  {msg}", flush=True),
        use_saved_checkpoint=True,
    )
    if scan.errors:
        for err in scan.errors:
            print(f"[ERRO] {err}", flush=True)
        return 2

    if not scan.tasks:
        print("\n[CONCLUÍDO] Todos os backups já estão organizados nos discos corretos!", flush=True)
        return 0

    if scan.resumed_from_checkpoint:
        print(
            f"[RETOMADA] Continuando plano salvo: restam {len(scan.tasks)} item(ns).",
            flush=True,
        )
    else:
        if scan.proportional_plan is not None:
            save_active_checkpoint(slot_paths, scan.proportional_plan)

    est = estimate_plan_duration(scan, slot_paths)
    print(
        f"[PLANO] {len(scan.tasks)} item(ns) | Volume a copiar: {format_bytes(est.total_bytes_to_copy)} | "
        f"Tempo esperado: ~{format_duration(est.estimated_seconds)}\n",
        flush=True,
    )

    last_line_time = [0.0]

    def on_progress(done: int, total: int, detail: str) -> None:
        now = time.monotonic()
        if done == total or now - last_line_time[0] >= 1.0:
            last_line_time[0] = now
            print(f"  [{done}/{total}] {detail}", flush=True)

    def on_log(msg: str) -> None:
        print(msg, flush=True)

    try:
        exec_summary = execute_organization_plan(
            tasks=scan.tasks,
            progress_callback=on_progress,
            log_callback=on_log,
            slot_paths=slot_paths,
            proportional_plan=scan.proportional_plan,
        )
    except KeyboardInterrupt:
        print("\n[INTERROMPIDO] Cancelado pelo usuário (Ctrl+C). Checkpoint preservado.", flush=True)
        return 130

    try:
        report_txt = format_report_text(slot_paths, scan, exec_summary)
        report_file = save_report_file(report_txt)
        print(f"\n[RELATÓRIO] Salvo em: {report_file}", flush=True)
    except OSError as exc:
        print(f"\n[AVISO] Não foi possível salvar relatório: {exc}", flush=True)

    print(
        f"\n=== RESUMO FINAL ===\n"
        f"  • Tempo total: {format_duration(exec_summary.elapsed_seconds)}\n"
        f"  • Sucesso: {exec_summary.total_succeeded}\n"
        f"  • Protegidos (HD destino cheio): {exec_summary.total_skipped_full_disk}\n"
        f"  • Com erros: {exec_summary.total_with_errors}\n"
        f"  • Velocidade média: {exec_summary.average_speed_mb_s:.1f} MB/s\n",
        flush=True,
    )
    return 0


def run_watchdog_supervisor() -> int:
    ensure_console_attached()
    auto_yes = "--auto-yes" in sys.argv
    no_pause = "--no-pause" in sys.argv

    print("=" * 74, flush=True)
    print("  ORGANIZADOR DE BACKUPS - MODO SERVIDOR BLINDADO (ROBOCOPY + WATCHDOG)", flush=True)
    print(
        f"  Permissão Administrador: {'ATIVO' if is_admin() else 'NÃO ATIVO'}",
        flush=True,
    )
    print("=" * 74, flush=True)

    slot_paths = load_slots_from_args_or_detect(interactive=not auto_yes)
    problems = validate_slot_paths(slot_paths)
    if problems:
        for err in problems:
            print(f"[ERRO] {err}", flush=True)
        if not no_pause:
            try:
                input("\nPressione ENTER para sair...")
            except EOFError:
                pass
        return 2

    cfg_path = write_temp_slots_config(slot_paths)

    if not auto_yes:
        print("\nAnalisando os 5 HDs e calculando divisão proporcional crescente...", flush=True)
        scan = scan_organization_plan(slot_paths=slot_paths, use_saved_checkpoint=True)
        if scan.errors:
            for err in scan.errors:
                print(f"[ERRO] {err}", flush=True)
            if not no_pause:
                try:
                    input("\nPressione ENTER para sair...")
                except EOFError:
                    pass
            return 2

        if scan.resumed_from_checkpoint:
            print("\n[CHECKPOINT DETECTADO] Existe uma organização anterior em andamento!", flush=True)

        print("\nFAIXAS PROPORCIONAIS E ESPAÇO POR HD:", flush=True)
        for slot in BACKUP_SLOTS:
            fc = scan.disk_forecasts.get(slot)
            rng = scan.slot_ranges.get(slot, "")
            wt = format_bytes(scan.slot_assigned_bytes.get(slot, 0))
            free_now = format_bytes(fc.free_bytes_now) if fc else "?"
            free_end = format_bytes(fc.projected_free_bytes) if fc else "?"
            print(
                f"  • {slot} ({slot_paths[slot]}): {rng} ({wt})\n"
                f"      Livre agora: {free_now} -> Livre previsto: {free_end}",
                flush=True,
            )

        if not scan.tasks:
            print("\nTodos os backups já estão nos HDs corretos! Nada a mover.", flush=True)
            if not no_pause:
                try:
                    input("\nPressione ENTER para fechar...")
                except EOFError:
                    pass
            return 0

        est = estimate_plan_duration(scan, slot_paths)
        print(
            f"\nTotal fora do disco: {len(scan.tasks)} item(ns) | "
            f"Volume a copiar: {format_bytes(est.total_bytes_to_copy)} | "
            f"Tempo esperado: ~{format_duration(est.estimated_seconds)}",
            flush=True,
        )
        try:
            ans = input("\nDeseja iniciar a transferência blindada agora? [S/N]: ").strip().lower()
        except EOFError:
            ans = "n"
        if ans not in ("s", "sim", "y", "yes"):
            print("Operação cancelada.", flush=True)
            return 0
        if scan.proportional_plan is not None and load_matching_checkpoint(slot_paths) is None:
            save_active_checkpoint(slot_paths, scan.proportional_plan)

    if getattr(sys, "frozen", False):
        worker_cmd = [
            os.path.abspath(sys.executable),
            "--cli-worker",
            "--no-elevate",
            "--slots-file",
            cfg_path,
        ]
    else:
        worker_cmd = [
            os.path.abspath(sys.executable),
            os.path.abspath(sys.argv[0]),
            "--cli-worker",
            "--no-elevate",
            "--slots-file",
            cfg_path,
        ]

    attempt = 0
    final_rc = 0
    while attempt <= MAX_WATCHDOG_RESTARTS:
        attempt += 1
        try:
            proc = subprocess.Popen(worker_cmd)
            rc = proc.wait()
        except KeyboardInterrupt:
            print("\n[WATCHDOG] Interrompido pelo usuário.", flush=True)
            final_rc = 130
            break

        if rc == 0:
            print("[WATCHDOG] Organização finalizada com 100% de estabilidade!", flush=True)
            final_rc = 0
            break
        if rc in (2, 130):
            final_rc = rc
            break

        print(
            f"\n[WATCHDOG AUTO-RESTART] O trabalhador encerrou inesperadamente (código {rc}).\n"
            f"Retomando automaticamente a partir do último checkpoint em 3 segundos "
            f"(tentativa {attempt}/{MAX_WATCHDOG_RESTARTS})...\n",
            flush=True,
        )
        time.sleep(3.0)
    else:
        final_rc = 1
        print(
            "\n[WATCHDOG] Limite máximo de retomadas automáticas atingido. "
            "O checkpoint continua salvo para continuar depois.",
            flush=True,
        )

    if not no_pause:
        try:
            input("\nPressione ENTER para fechar esta janela...")
        except EOFError:
            pass
    return final_rc
