import ctypes
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import traceback
from organizador.admin import is_admin, relaunch_as_admin
from organizador.checkpoint import clear_active_checkpoint, save_active_checkpoint
from organizador.cli import launch_detached_watchdog_console
from organizador.config import (
    APP_TITLE,
    BACKUP_SLOTS,
    SLOT_DESCRIPTIONS,
    format_bytes,
    format_duration,
)
from organizador.detector import detect_backup_disks, list_mounted_drives, match_backup_slot
from organizador.estimator import (
    DiskBenchmarkResult,
    benchmark_configured_disks,
    estimate_plan_duration,
)
from organizador.mover import (
    ExecutionSummary,
    MoveTask,
    ScanSummary,
    execute_organization_plan,
    get_disk_safety_reserve,
    query_disk_usage,
    scan_organization_plan,
    to_long_path,
    validate_slot_paths,
)
from organizador.report import format_report_text, save_report_file


def enable_high_dpi() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


class BackupOrganizerApp:
    def __init__(self, root: tk.Tk, startup_admin_notice: str = "") -> None:
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1160x780")
        self.root.minsize(960, 660)
        self.root.report_callback_exception = self._on_tk_exception
        self.root.protocol("WM_DELETE_WINDOW", self._on_close_window)

        self.path_vars: dict[str, tk.StringVar] = {
            slot: tk.StringVar() for slot in BACKUP_SLOTS
        }
        self.slot_desc_vars: dict[str, tk.StringVar] = {
            slot: tk.StringVar(value=f"({SLOT_DESCRIPTIONS[slot]})")
            for slot in BACKUP_SLOTS
        }
        self.status_labels: dict[str, ttk.Label] = {}
        self.ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.is_running = False

        self.last_scan: ScanSummary | None = None
        self.last_execution: ExecutionSummary | None = None
        self.last_slot_paths: dict[str, str] = {}
        self.measured_speed_mb_s: float | None = None
        self.active_transfer_start: float | None = None
        self.using_byte_progress = False

        self._configure_styles()
        self._build_layout()
        self.auto_detect_disks(initial=True)
        self.root.after(80, self._drain_queue)

        if startup_admin_notice and not is_admin():
            self._append_log(f"[PERMISSÃO] {startup_admin_notice}")
            self.root.after(200, lambda: self._prompt_admin_on_open(startup_admin_notice))

    def _on_tk_exception(self, exc_type, exc_value, exc_tb) -> None:
        formatted = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        self._append_log(f"[ERRO INTERNO] {exc_value}")
        try:
            with open("organiza_backups_erro.log", "a", encoding="utf-8") as handle:
                handle.write(formatted + "\n")
        except OSError:
            pass
        messagebox.showerror(
            APP_TITLE,
            f"Ocorreu um erro inesperado, mas o aplicativo permaneceu aberto:\n\n{exc_value}",
        )

    def _on_close_window(self) -> None:
        if self.is_running:
            should_close = messagebox.askyesno(
                APP_TITLE,
                "Há uma operação em andamento.\n"
                "Deseja cancelar de forma segura e fechar o aplicativo?",
            )
            if not should_close:
                return
            self.cancel_event.set()
        self.root.destroy()

    def _prompt_admin_on_open(self, reason: str) -> None:
        retry = messagebox.askyesno(
            APP_TITLE,
            f"{reason}\n\n"
            "Para evitar erros de acesso negado ao mover backups entre os HDs, "
            "é recomendado executar como Administrador.\n\n"
            "Deseja solicitar permissão de Administrador agora?",
        )
        if retry:
            self._handle_elevate()

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        available = style.theme_names()
        if "vista" in available:
            style.theme_use("vista")
        elif "clam" in available:
            style.theme_use("clam")

        style.configure("Header.TLabel", font=("Segoe UI", 15, "bold"))
        style.configure("SubHeader.TLabel", font=("Segoe UI", 9))
        style.configure("SlotName.TLabel", font=("Segoe UI", 10, "bold"))
        style.configure("SlotDesc.TLabel", font=("Segoe UI", 9))
        style.configure("StatusOk.TLabel", foreground="forestgreen", font=("Segoe UI", 9, "bold"))
        style.configure("StatusTight.TLabel", foreground="darkorange3", font=("Segoe UI", 9, "bold"))
        style.configure("StatusFull.TLabel", foreground="firebrick", font=("Segoe UI", 9, "bold"))
        style.configure("StatusWarn.TLabel", foreground="darkorange3", font=("Segoe UI", 9, "bold"))
        style.configure("AdminOk.TLabel", foreground="forestgreen", font=("Segoe UI", 9, "bold"))
        style.configure("AdminWarn.TLabel", foreground="firebrick", font=("Segoe UI", 9, "bold"))
        style.configure("MetricTitle.TLabel", font=("Segoe UI", 8))
        style.configure("MetricValue.TLabel", font=("Segoe UI", 10, "bold"))
        style.configure("Action.TButton", font=("Segoe UI", 10, "bold"), padding=(12, 6))
        style.configure("Treeview", rowheight=25, font=("Segoe UI", 9))
        style.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"))

    def _build_layout(self) -> None:
        container = ttk.Frame(self.root, padding=14)
        container.pack(fill=tk.BOTH, expand=True)

        header_frame = ttk.Frame(container)
        header_frame.pack(fill=tk.X, pady=(0, 10))

        title_box = ttk.Frame(header_frame)
        title_box.pack(side=tk.LEFT, fill=tk.X, expand=True)

        ttk.Label(
            title_box,
            text="Organizador de Backups por Disco",
            style="Header.TLabel",
        ).pack(anchor=tk.W)

        ttk.Label(
            title_box,
            text=(
                "Divisão proporcional à capacidade em GB dos 5 HDs (ordem crescente 1 a 1000 "
                "entre Backup 01..05  |  Não numerados no Backup 05)"
            ),
            style="SubHeader.TLabel",
        ).pack(anchor=tk.W, pady=(2, 0))

        admin_box = ttk.Frame(header_frame)
        admin_box.pack(side=tk.RIGHT, anchor=tk.NE)

        if is_admin():
            ttk.Label(
                admin_box,
                text="Permissão: Administrador Ativo",
                style="AdminOk.TLabel",
            ).pack(anchor=tk.E)
        else:
            ttk.Label(
                admin_box,
                text="Sem Permissão de Administrador",
                style="AdminWarn.TLabel",
            ).pack(anchor=tk.E)
            ttk.Button(
                admin_box,
                text="Pedir Permissão de Administrador",
                command=self._handle_elevate,
            ).pack(anchor=tk.E, pady=(4, 0))

        disks_group = ttk.LabelFrame(
            container,
            text="Discos / Pastas de Backup e Espaço Livre",
            padding=10,
        )
        disks_group.pack(fill=tk.X, pady=(0, 10))
        disks_group.columnconfigure(2, weight=1)

        for row_idx, slot in enumerate(BACKUP_SLOTS):
            ttk.Label(disks_group, text=slot, style="SlotName.TLabel").grid(
                row=row_idx, column=0, sticky=tk.W, padx=(0, 8), pady=3
            )
            ttk.Label(
                disks_group,
                textvariable=self.slot_desc_vars[slot],
                style="SlotDesc.TLabel",
                width=36,
            ).grid(row=row_idx, column=1, sticky=tk.W, padx=(0, 10), pady=3)

            entry = ttk.Entry(disks_group, textvariable=self.path_vars[slot])
            entry.grid(row=row_idx, column=2, sticky=tk.EW, padx=(0, 8), pady=3)
            self.path_vars[slot].trace_add(
                "write",
                lambda *_args, s=slot: self._update_slot_indicator(s),
            )

            status_lbl = ttk.Label(disks_group, text="Pendente", width=28)
            status_lbl.grid(row=row_idx, column=3, sticky=tk.W, padx=(0, 8), pady=3)
            self.status_labels[slot] = status_lbl

            ttk.Button(
                disks_group,
                text="Selecionar...",
                command=lambda s=slot: self._browse_slot(s),
            ).grid(row=row_idx, column=4, sticky=tk.E, pady=3)

        disk_tools = ttk.Frame(disks_group)
        disk_tools.grid(row=len(BACKUP_SLOTS), column=0, columnspan=5, sticky=tk.EW, pady=(8, 0))

        self.btn_detect = ttk.Button(
            disk_tools,
            text="Detectar Discos Automaticamente",
            command=lambda: self.auto_detect_disks(initial=False),
        )
        self.btn_detect.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_parent_folder = ttk.Button(
            disk_tools,
            text="Selecionar Pasta Raiz com Backup 01..05",
            command=self._select_parent_directory,
        )
        self.btn_parent_folder.pack(side=tk.LEFT)

        self.drives_info_label = ttk.Label(disk_tools, text="", style="SubHeader.TLabel")
        self.drives_info_label.pack(side=tk.RIGHT)

        controls_frame = ttk.Frame(container)
        controls_frame.pack(fill=tk.X, pady=(0, 8))

        self.btn_simulate = ttk.Button(
            controls_frame,
            text="1. Simular Organização",
            style="Action.TButton",
            command=lambda: self.start_scan_async(execute_after=False),
        )
        self.btn_simulate.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_execute = ttk.Button(
            controls_frame,
            text="2. Organizar Backups Agora",
            style="Action.TButton",
            command=self.request_execution,
        )
        self.btn_execute.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_watchdog_cli = ttk.Button(
            controls_frame,
            text="3. Modo Terminal Blindado",
            style="Action.TButton",
            command=self.switch_to_watchdog_cli,
        )
        self.btn_watchdog_cli.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_benchmark = ttk.Button(
            controls_frame,
            text="Medir Velocidade",
            command=self.run_disk_benchmark_async,
        )
        self.btn_benchmark.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_cancel = ttk.Button(
            controls_frame,
            text="Cancelar",
            command=self.cancel_execution,
            state=tk.DISABLED,
        )
        self.btn_cancel.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_export = ttk.Button(
            controls_frame,
            text="Salvar Relatório...",
            command=self.export_report,
            state=tk.DISABLED,
        )
        self.btn_export.pack(side=tk.LEFT)

        self.summary_var = tk.StringVar(value="Aguardando análise dos discos.")
        ttk.Label(
            controls_frame,
            textvariable=self.summary_var,
            font=("Segoe UI", 9, "bold"),
        ).pack(side=tk.RIGHT)

        timing_group = ttk.LabelFrame(
            container,
            text="Ferramenta de Tempo Esperado e Velocidade",
            padding=(10, 6),
        )
        timing_group.pack(fill=tk.X, pady=(0, 8))
        for col_idx in range(4):
            timing_group.columnconfigure(col_idx, weight=1)

        self.expected_total_var = tk.StringVar(value="Simule para calcular")
        self.elapsed_time_var = tk.StringVar(value="0s")
        self.remaining_time_var = tk.StringVar(value="—")
        self.live_speed_var = tk.StringVar(value="—")

        metrics = (
            ("Tempo Esperado Total:", self.expected_total_var),
            ("Tempo Decorrido:", self.elapsed_time_var),
            ("Tempo Restante (ETA):", self.remaining_time_var),
            ("Velocidade / Volume:", self.live_speed_var),
        )
        for col_idx, (caption, var) in enumerate(metrics):
            cell = ttk.Frame(timing_group)
            cell.grid(row=0, column=col_idx, sticky=tk.W, padx=(0, 12))
            ttk.Label(cell, text=caption, style="MetricTitle.TLabel").pack(anchor=tk.W)
            ttk.Label(cell, textvariable=var, style="MetricValue.TLabel").pack(anchor=tk.W)

        progress_frame = ttk.Frame(container)
        progress_frame.pack(fill=tk.X, pady=(0, 10))

        self.progress_bar = ttk.Progressbar(
            progress_frame, orient=tk.HORIZONTAL, mode="determinate"
        )
        self.progress_bar.pack(fill=tk.X)

        self.progress_text = tk.StringVar(value="Pronto.")
        ttk.Label(
            progress_frame,
            textvariable=self.progress_text,
            style="SubHeader.TLabel",
        ).pack(anchor=tk.W, pady=(3, 0))

        paned = ttk.PanedWindow(container, orient=tk.VERTICAL)
        paned.pack(fill=tk.BOTH, expand=True)

        table_frame = ttk.LabelFrame(
            paned,
            text="Pré-visualização de Movimentações, Tamanhos e Mesclagens",
            padding=6,
        )
        paned.add(table_frame, weight=3)

        columns = ("name", "kind", "number", "size", "source", "target", "action")
        self.tree = ttk.Treeview(
            table_frame,
            columns=columns,
            show="headings",
            selectmode="browse",
        )
        self.tree.heading("name", text="Pasta / Arquivo")
        self.tree.heading("kind", text="Tipo")
        self.tree.heading("number", text="Nº Máquina")
        self.tree.heading("size", text="Tamanho")
        self.tree.heading("source", text="Origem")
        self.tree.heading("target", text="Destino")
        self.tree.heading("action", text="Operação")

        self.tree.column("name", width=285, anchor=tk.W)
        self.tree.column("kind", width=75, anchor=tk.CENTER)
        self.tree.column("number", width=85, anchor=tk.CENTER)
        self.tree.column("size", width=95, anchor=tk.E)
        self.tree.column("source", width=100, anchor=tk.CENTER)
        self.tree.column("target", width=100, anchor=tk.CENTER)
        self.tree.column("action", width=260, anchor=tk.W)

        tree_scroll = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tree_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        log_frame = ttk.LabelFrame(paned, text="Registro de Eventos e Diagnóstico de Espaço", padding=6)
        paned.add(log_frame, weight=2)

        self.log_widget = tk.Text(
            log_frame,
            height=9,
            wrap=tk.WORD,
            font=("Consolas", 9),
            state=tk.DISABLED,
        )
        log_scroll = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log_widget.yview)
        self.log_widget.configure(yscrollcommand=log_scroll.set)
        self.log_widget.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        log_scroll.pack(side=tk.RIGHT, fill=tk.Y)

    def _handle_elevate(self) -> None:
        succeeded, err_msg = relaunch_as_admin()
        if succeeded:
            self.root.destroy()
            sys.exit(0)
        messagebox.showwarning(
            APP_TITLE,
            err_msg or "Não foi possível obter permissão de Administrador.",
        )

    def _refresh_all_slot_indicators(self) -> None:
        for slot in BACKUP_SLOTS:
            self._update_slot_indicator(slot)

    def _update_slot_indicator(self, slot: str) -> None:
        raw = self.path_vars[slot].get().strip()
        label = self.status_labels[slot]
        if not raw or not os.path.isdir(to_long_path(raw)):
            label.configure(text="Não localizado", style="StatusWarn.TLabel")
            return
        try:
            total_b, _, free_b = query_disk_usage(raw)
            reserve_b = get_disk_safety_reserve(total_b)
            used_pct = ((total_b - free_b) / total_b * 100.0) if total_b > 0 else 0.0
            txt = f"Livre: {format_bytes(free_b)} ({used_pct:.0f}% usado)"
            if free_b <= reserve_b * 2 or used_pct >= 96.0:
                label.configure(text=f"HD CHEIO | {txt}", style="StatusFull.TLabel")
            elif used_pct >= 88.0:
                label.configure(text=txt, style="StatusTight.TLabel")
            else:
                label.configure(text=txt, style="StatusOk.TLabel")
        except OSError:
            label.configure(text="Disponível", style="StatusOk.TLabel")

    def _browse_slot(self, slot: str) -> None:
        current = self.path_vars[slot].get().strip()
        initial_dir = current if current and os.path.isdir(current) else ""
        chosen = filedialog.askdirectory(
            title=f"Selecionar disco ou pasta para {slot}",
            initialdir=initial_dir,
        )
        if chosen:
            self.path_vars[slot].set(os.path.normpath(chosen))

    def _select_parent_directory(self) -> None:
        chosen = filedialog.askdirectory(
            title="Selecionar pasta contendo Backup 01 a Backup 05"
        )
        if not chosen:
            return
        matched = 0
        try:
            for entry in os.scandir(chosen):
                if not entry.is_dir(follow_symlinks=False):
                    continue
                slot = match_backup_slot(entry.name)
                if slot:
                    self.path_vars[slot].set(os.path.abspath(entry.path))
                    matched += 1
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"Erro ao abrir pasta selecionada:\n{exc}")
            return
        if matched == 0:
            for slot in BACKUP_SLOTS:
                candidate = os.path.join(chosen, slot)
                if os.path.isdir(candidate):
                    self.path_vars[slot].set(os.path.abspath(candidate))
                    matched += 1
        self._append_log(f"Subpastas identificadas em '{chosen}': {matched}/5.")

    def auto_detect_disks(self, initial: bool = False) -> None:
        drives = list_mounted_drives()
        formatted_drives = ", ".join(
            f"{root} ({lbl})" if lbl else root for root, lbl in drives
        )
        self.drives_info_label.configure(text=f"Unidades: {formatted_drives}")

        detected = detect_backup_disks()
        found_count = 0
        for slot in BACKUP_SLOTS:
            path = detected.get(slot, "")
            if path:
                self.path_vars[slot].set(path)
                found_count += 1
            else:
                self._update_slot_indicator(slot)

        self._append_log(
            f"Detecção automática concluída: {found_count}/5 discos de backup reconhecidos."
        )
        if not initial and found_count < len(BACKUP_SLOTS):
            messagebox.showinfo(
                APP_TITLE,
                f"Foram detectados automaticamente {found_count} de 5 discos.\n"
                "Verifique e selecione manualmente os discos restantes se necessário.",
            )

    def _collect_slot_paths(self) -> dict[str, str]:
        return {slot: self.path_vars[slot].get().strip() for slot in BACKUP_SLOTS}

    def _populate_preview_table(self, scan: ScanSummary) -> None:
        for row_id in self.tree.get_children():
            self.tree.delete(row_id)

        for task in scan.tasks:
            kind_txt = "Pasta" if task.is_dir else "Arquivo"
            num_txt = str(task.machine_number) if task.machine_number is not None else "Sem Nº"
            size_txt = format_bytes(task.total_source_bytes)
            if task.from_staging:
                action_txt = "Concluir manobra pendente -> disco destino"
            elif task.will_merge:
                action_txt = "Mesclar (sobrescrever se mais recente)"
            else:
                action_txt = "Mover para disco destino"
            self.tree.insert(
                "",
                tk.END,
                values=(
                    task.name,
                    kind_txt,
                    num_txt,
                    size_txt,
                    task.source_slot,
                    task.target_slot,
                    action_txt,
                ),
            )

    def start_scan_async(self, execute_after: bool = False) -> None:
        if self.is_running:
            return
        slot_paths = self._collect_slot_paths()
        problems = validate_slot_paths(slot_paths)
        if problems:
            for err in problems:
                self._append_log(f"[AVISO] {err}")
            messagebox.showerror(
                APP_TITLE,
                "Corrija os problemas abaixo antes de continuar:\n\n"
                + "\n".join(problems),
            )
            return

        self.is_running = True
        self.cancel_event.clear()
        self._set_running_ui_state(True)
        self.progress_bar.configure(mode="determinate", maximum=100, value=15)
        self.progress_text.set("Analisando discos e calculando espaço necessário...")
        self._append_log("Analisando itens e espaço livre em cada HD...")

        worker = threading.Thread(
            target=self._scan_worker,
            args=(slot_paths, execute_after),
            daemon=True,
        )
        worker.start()

    def _scan_worker(self, slot_paths: dict[str, str], execute_after: bool) -> None:
        try:
            def on_scan_progress(msg: str) -> None:
                self.ui_queue.put(("scan_status", msg))

            scan = scan_organization_plan(
                slot_paths=slot_paths,
                progress_callback=on_scan_progress,
                cancel_event=self.cancel_event,
            )
            self.ui_queue.put(("scan_done", (slot_paths, scan, execute_after)))
        except Exception as exc:
            self.ui_queue.put(("worker_error", str(exc)))

    def _on_scan_finished(
        self,
        slot_paths: dict[str, str],
        scan: ScanSummary,
        execute_after: bool,
    ) -> None:
        self.progress_bar.configure(mode="determinate", value=0)
        self.is_running = False
        self._set_running_ui_state(False)
        self._refresh_all_slot_indicators()

        if self.cancel_event.is_set():
            self.progress_text.set("Análise cancelada.")
            self._append_log("Análise cancelada pelo usuário.")
            return

        if scan.errors:
            for err in scan.errors:
                self._append_log(f"[AVISO] {err}")
            messagebox.showerror(
                APP_TITLE,
                "Foram encontrados problemas ao ler os discos:\n\n"
                + "\n".join(scan.errors),
            )
            return

        self.last_scan = scan
        self.last_execution = None
        self.last_slot_paths = slot_paths
        for slot in BACKUP_SLOTS:
            range_label = scan.slot_ranges.get(slot, SLOT_DESCRIPTIONS[slot])
            assigned_b = scan.slot_assigned_bytes.get(slot, 0)
            self.slot_desc_vars[slot].set(
                f"({range_label} | {format_bytes(assigned_b)})"
            )
        self._populate_preview_table(scan)
        self._refresh_time_estimate_display()

        merge_count = sum(1 for t in scan.tasks if t.will_merge)
        move_count = len(scan.tasks) - merge_count
        self.summary_var.set(
            f"Corretos: {scan.already_organized_count} | "
            f"Mover: {move_count} | Mesclar: {merge_count}"
        )
        self.progress_bar.configure(maximum=max(len(scan.tasks), 1), value=0)
        time_est = estimate_plan_duration(scan, slot_paths, self.measured_speed_mb_s)
        est_label = (
            f"~{format_duration(time_est.estimated_seconds)}"
            if scan.tasks
            else "0s"
        )
        self.progress_text.set(
            f"Análise pronta: {len(scan.tasks)} item(ns) | Tempo esperado: {est_label}"
        )
        self.btn_export.configure(state=tk.NORMAL)

        if scan.resumed_from_checkpoint:
            self._append_log(
                "[CHECKPOINT DETECTADO] Retomando plano proporcional em andamento "
                "exatamente a partir das pastas restantes."
            )
        self._append_log(
            f"Simulação concluída: {scan.already_organized_count} já corretos, "
            f"{move_count} para mover, {merge_count} para mesclar | "
            f"Volume de cópia: {format_bytes(time_est.total_bytes_to_copy)} "
            f"({time_est.total_files} arquivos) | Tempo esperado: {est_label}."
        )
        for slot in BACKUP_SLOTS:
            fc = scan.disk_forecasts.get(slot)
            range_txt = scan.slot_ranges.get(slot, "")
            assigned_txt = format_bytes(scan.slot_assigned_bytes.get(slot, 0))
            if fc and fc.total_bytes > 0:
                warn_txt = " [ATENÇÃO: HD FICARÁ NO LIMITE]" if fc.has_final_deficit else ""
                self._append_log(
                    f"   • {slot} [{range_txt} | Peso final={assigned_txt}]: "
                    f"Livre atual={format_bytes(fc.free_bytes_now)} | "
                    f"Saindo=-{format_bytes(fc.outgoing_bytes)} | "
                    f"Entrando=+{format_bytes(fc.incoming_net_bytes)} | "
                    f"Livre previsto={format_bytes(fc.projected_free_bytes)}{warn_txt}"
                )

        if execute_after:
            self._confirm_and_start_execution(scan, slot_paths)

    def request_execution(self) -> None:
        if self.is_running:
            return
        if not is_admin():
            answer = messagebox.askyesnocancel(
                APP_TITLE,
                "O aplicativo NÃO está rodando como Administrador.\n\n"
                "• Clique em SIM para reiniciar agora pedindo permissão de Administrador (Recomendado).\n"
                "• Clique em NÃO para tentar organizar mesmo sem Administrador.\n"
                "• Clique em CANCELAR para voltar.",
            )
            if answer is None:
                return
            if answer is True:
                self._handle_elevate()
                return

        self.start_scan_async(execute_after=True)

    def _confirm_and_start_execution(
        self,
        scan: ScanSummary,
        slot_paths: dict[str, str],
    ) -> None:
        if not scan.tasks:
            messagebox.showinfo(
                APP_TITLE,
                "Todos os backups já estão nos discos corretos! Nenhuma ação necessária.",
            )
            return

        merge_count = sum(1 for t in scan.tasks if t.will_merge)
        move_count = len(scan.tasks) - merge_count
        total_transfer_bytes = sum(t.total_source_bytes for t in scan.tasks)
        time_est = estimate_plan_duration(scan, slot_paths, self.measured_speed_mb_s)
        speed_basis = (
            f"velocidade medida {time_est.reference_speed_mb_s:.0f} MB/s"
            if time_est.used_measured_speed
            else f"estimativa padrão {time_est.reference_speed_mb_s:.0f} MB/s"
        )

        deficit_lines = []
        for slot in BACKUP_SLOTS:
            fc = scan.disk_forecasts.get(slot)
            if fc and fc.total_bytes > 0 and fc.has_final_deficit:
                deficit_lines.append(
                    f"  • {slot}: saldo final previsto {format_bytes(fc.projected_free_bytes)}"
                )

        range_summary_lines = [
            f"  • {slot}: {scan.slot_ranges.get(slot, '')} "
            f"({format_bytes(scan.slot_assigned_bytes.get(slot, 0))})"
            for slot in BACKUP_SLOTS
        ]
        space_note = (
            "\n\nDivisão proporcional calculada (ordem crescente):\n"
            + "\n".join(range_summary_lines)
            + "\n\nProteção para HDs cheios ativada:\n"
            "• O sistema esvaziará primeiro os HDs mais cheios e fará múltiplas rodadas.\n"
            "• Nenhuma pasta será dividida pela metade se faltar espaço."
        )
        if deficit_lines:
            space_note += (
                "\n\nATENÇÃO — Os seguintes HDs têm mais backups destinados a eles "
                "do que sua capacidade livre total (os itens excedentes serão mantidos "
                "intactos no HD de origem sem corromper nada):\n"
                + "\n".join(deficit_lines)
            )

        confirmed = messagebox.askyesno(
            APP_TITLE,
            f"Foram encontrados {len(scan.tasks)} item(ns) ({format_bytes(total_transfer_bytes)}) "
            f"fora do disco correto:\n\n"
            f"  • Mover diretamente: {move_count}\n"
            f"  • Mesclar mantendo arquivos mais recentes: {merge_count}\n"
            f"  • Tempo esperado estimado: ~{format_duration(time_est.estimated_seconds)} ({speed_basis})"
            f"{space_note}\n\n"
            "Deseja iniciar a organização agora?",
        )
        if not confirmed:
            return

        self.is_running = True
        self.cancel_event.clear()
        self.active_transfer_start = time.perf_counter()
        self.using_byte_progress = time_est.total_bytes_to_copy > 0
        self.elapsed_time_var.set("0s")
        self.remaining_time_var.set(f"~{format_duration(time_est.estimated_seconds)}")
        self.live_speed_var.set(f"0.0 MB/s  |  0 B / {format_bytes(time_est.total_bytes_to_copy)}")
        self._set_running_ui_state(True)
        max_bar = 1000 if self.using_byte_progress else max(len(scan.tasks), 1)
        self.progress_bar.configure(mode="determinate", maximum=max_bar, value=0)
        self._append_log("Iniciando transferência inteligente com proteção contra HDs cheios...")

        tasks_copy = list(scan.tasks)
        slots_copy = dict(slot_paths)
        plan_copy = scan.proportional_plan
        worker = threading.Thread(
            target=self._execution_worker,
            args=(tasks_copy, slots_copy, plan_copy),
            daemon=True,
        )
        worker.start()

    def _execution_worker(
        self,
        tasks: list[MoveTask],
        slot_paths: dict[str, str],
        proportional_plan,
    ) -> None:
        try:
            def on_progress(current: int, total: int, detail: str) -> None:
                self.ui_queue.put(("progress", (current, total, detail)))

            def on_log(message: str) -> None:
                self.ui_queue.put(("log", message))

            def on_timing(
                done_bytes: int,
                expected_bytes: int,
                speed_mb_s: float,
                elapsed_s: float,
                eta_s: float | None,
            ) -> None:
                self.ui_queue.put(
                    ("timing", (done_bytes, expected_bytes, speed_mb_s, elapsed_s, eta_s))
                )

            summary = execute_organization_plan(
                tasks=tasks,
                progress_callback=on_progress,
                log_callback=on_log,
                cancel_event=self.cancel_event,
                slot_paths=slot_paths,
                timing_callback=on_timing,
                proportional_plan=proportional_plan,
            )
            self.ui_queue.put(("done", summary))
        except Exception as exc:
            self.ui_queue.put(("worker_error", str(exc)))

    def cancel_execution(self) -> None:
        if self.is_running:
            self.cancel_event.set()
            self.progress_text.set("Cancelando de forma segura...")
            self._append_log("Solicitação de cancelamento enviada...")

    def _refresh_time_estimate_display(self) -> None:
        if self.last_scan is None:
            if self.measured_speed_mb_s is not None:
                self.expected_total_var.set(
                    f"Simule para calcular ({self.measured_speed_mb_s:.0f} MB/s)"
                )
            else:
                self.expected_total_var.set("Simule para calcular")
            return
        if not self.last_scan.tasks:
            self.expected_total_var.set("0s (já organizado)")
            self.remaining_time_var.set("0s")
            self.live_speed_var.set("0 B para copiar")
            return
        est = estimate_plan_duration(
            self.last_scan,
            self.last_slot_paths,
            self.measured_speed_mb_s,
        )
        tag = (
            f"medido {est.reference_speed_mb_s:.0f} MB/s"
            if est.used_measured_speed
            else f"est. {est.reference_speed_mb_s:.0f} MB/s"
        )
        self.expected_total_var.set(f"~{format_duration(est.estimated_seconds)} ({tag})")
        self.remaining_time_var.set(f"~{format_duration(est.estimated_seconds)}")
        self.live_speed_var.set(
            f"Volume a copiar: {format_bytes(est.total_bytes_to_copy)} ({est.total_files} arq.)"
        )

    def switch_to_watchdog_cli(self) -> None:
        if self.is_running:
            return
        slot_paths = self._collect_slot_paths()
        problems = validate_slot_paths(slot_paths)
        if problems:
            messagebox.showerror(
                APP_TITLE,
                "Corrija os caminhos dos HDs antes de abrir o Modo Terminal Blindado:\n\n"
                + "\n".join(problems),
            )
            return

        if not is_admin():
            elevate_now = messagebox.askyesno(
                APP_TITLE,
                "O aplicativo ainda não está com permissão de Administrador.\n"
                "Deseja solicitar permissão de Administrador primeiro?",
            )
            if elevate_now:
                self._handle_elevate()
                return

        confirm = messagebox.askyesno(
            APP_TITLE,
            "Iniciar o MODO SERVIDOR BLINDADO (Terminal + Robocopy + Watchdog Auto-Restart)?\n\n"
            "• A transferência rodará em um console puro do Windows (zero risco de travamento gráfico).\n"
            "• O progresso é salvo a cada pasta (checkpoint).\n"
            "• Se qualquer falha ocorrer, o Watchdog retoma sozinho automaticamente até concluir 100%.\n\n"
            "Esta janela gráfica será fechada e o console blindado assumirá.",
        )
        if not confirm:
            return

        if (
            self.last_scan is not None
            and self.last_scan.proportional_plan is not None
            and self.last_slot_paths == slot_paths
        ):
            save_active_checkpoint(slot_paths, self.last_scan.proportional_plan)
        else:
            clear_active_checkpoint()

        if launch_detached_watchdog_console(slot_paths, auto_yes=True):
            self.root.destroy()
            sys.exit(0)
        messagebox.showerror(
            APP_TITLE,
            "Não foi possível abrir o console do Modo Terminal Blindado.",
        )

    def run_disk_benchmark_async(self) -> None:
        if self.is_running:
            return
        slot_paths = self._collect_slot_paths()
        self.is_running = True
        self._set_running_ui_state(True)
        self.progress_bar.configure(mode="determinate", maximum=100, value=25)
        self.progress_text.set("Medindo velocidade real de gravação entre os HDs...")
        self._append_log("Executando teste rápido de velocidade física entre os discos...")

        worker = threading.Thread(
            target=self._benchmark_worker,
            args=(slot_paths,),
            daemon=True,
        )
        worker.start()

    def _benchmark_worker(self, slot_paths: dict[str, str]) -> None:
        try:
            bench = benchmark_configured_disks(slot_paths, sample_mb=16)
            self.ui_queue.put(("benchmark_done", bench))
        except Exception as exc:
            self.ui_queue.put(("worker_error", str(exc)))

    def _on_benchmark_finished(self, bench: DiskBenchmarkResult) -> None:
        self.progress_bar.configure(mode="determinate", value=0)
        self.is_running = False
        self._set_running_ui_state(False)
        self.measured_speed_mb_s = bench.measured_mb_s
        self._refresh_time_estimate_display()
        self.progress_text.set(
            f"Velocidade real medida ({bench.source_slot} -> {bench.target_slot}): "
            f"{bench.measured_mb_s:.1f} MB/s"
        )
        self._append_log(
            f"[VELOCIDADE DOS HDs] Teste real {bench.source_slot} -> {bench.target_slot} "
            f"({bench.sample_mb} MB sem cache): {bench.measured_mb_s:.1f} MB/s."
        )
        if self.last_scan is not None and self.last_scan.tasks:
            est = estimate_plan_duration(
                self.last_scan,
                self.last_slot_paths,
                self.measured_speed_mb_s,
            )
            messagebox.showinfo(
                APP_TITLE,
                f"Velocidade medida entre {bench.source_slot} e {bench.target_slot}:\n"
                f"  • {bench.measured_mb_s:.1f} MB/s\n\n"
                f"Novo tempo esperado para organizar os {len(self.last_scan.tasks)} item(ns):\n"
                f"  • ~{format_duration(est.estimated_seconds)}",
            )
        else:
            messagebox.showinfo(
                APP_TITLE,
                f"Velocidade medida entre {bench.source_slot} e {bench.target_slot}:\n"
                f"  • {bench.measured_mb_s:.1f} MB/s\n\n"
                "Clique em '1. Simular Organização' para calcular o tempo esperado total.",
            )

    def _set_running_ui_state(self, running: bool) -> None:
        normal_or_disabled = tk.DISABLED if running else tk.NORMAL
        self.btn_simulate.configure(state=normal_or_disabled)
        self.btn_execute.configure(state=normal_or_disabled)
        self.btn_watchdog_cli.configure(state=normal_or_disabled)
        self.btn_benchmark.configure(state=normal_or_disabled)
        self.btn_detect.configure(state=normal_or_disabled)
        self.btn_parent_folder.configure(state=normal_or_disabled)
        self.btn_cancel.configure(state=tk.NORMAL if running else tk.DISABLED)
        self.btn_export.configure(
            state=tk.DISABLED if running or self.last_scan is None else tk.NORMAL
        )

    def _drain_queue(self) -> None:
        latest_scan_status: str | None = None
        latest_progress: tuple[int, int, str] | None = None
        latest_timing: tuple[int, int, float, float, float | None] | None = None
        batched_logs: list[str] = []
        terminal_events: list[tuple[str, object]] = []

        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "scan_status":
                    latest_scan_status = str(payload)
                elif kind == "progress":
                    latest_progress = payload
                elif kind == "timing":
                    latest_timing = payload
                elif kind == "log":
                    batched_logs.append(str(payload))
                else:
                    terminal_events.append((kind, payload))
        except queue.Empty:
            pass

        if self.is_running and self.active_transfer_start is not None:
            live_elapsed = time.perf_counter() - self.active_transfer_start
            self.elapsed_time_var.set(format_duration(live_elapsed))

        if latest_scan_status is not None:
            self.progress_text.set(latest_scan_status)

        if latest_timing is not None:
            done_b, exp_b, mb_s, elapsed_s, eta_s = latest_timing
            self.elapsed_time_var.set(format_duration(elapsed_s))
            self.remaining_time_var.set(
                f"~{format_duration(eta_s)}" if eta_s is not None else "Calculando..."
            )
            if exp_b > 0:
                pct = min(100.0, (done_b / exp_b) * 100.0)
                self.live_speed_var.set(
                    f"{mb_s:.1f} MB/s  |  {format_bytes(done_b)} / {format_bytes(exp_b)} ({pct:.1f}%)"
                )
                if self.using_byte_progress:
                    self.progress_bar.configure(
                        maximum=1000,
                        value=min(1000, int(round(pct * 10.0))),
                    )
            else:
                self.live_speed_var.set(f"{mb_s:.1f} MB/s")

        if latest_progress is not None:
            current, total, detail = latest_progress
            if not self.using_byte_progress:
                self.progress_bar.configure(maximum=max(total, 1), value=current)
            self.progress_text.set(f"[{current}/{total}] {detail}")

        if batched_logs:
            self._append_log("\n".join(batched_logs))

        for kind, payload in terminal_events:
            if kind == "scan_done":
                slot_paths, scan, execute_after = payload
                self._on_scan_finished(slot_paths, scan, execute_after)
            elif kind == "benchmark_done":
                self._on_benchmark_finished(payload)
            elif kind == "done":
                self._finish_execution(payload)
            elif kind == "worker_error":
                self._handle_worker_error(str(payload))

        self.root.after(80, self._drain_queue)

    def _handle_worker_error(self, error_text: str) -> None:
        self.progress_bar.configure(mode="determinate", value=0)
        self.is_running = False
        self.active_transfer_start = None
        self.using_byte_progress = False
        self._set_running_ui_state(False)
        self.progress_text.set("Operação interrompida por erro.")
        self._append_log(f"[ERRO CRÍTICO] {error_text}")
        messagebox.showerror(
            APP_TITLE,
            f"Ocorreu um erro durante a operação:\n\n{error_text}",
        )

    def _finish_execution(self, exec_summary: ExecutionSummary) -> None:
        self.is_running = False
        self.active_transfer_start = None
        self.last_execution = exec_summary
        self.elapsed_time_var.set(format_duration(exec_summary.elapsed_seconds))
        self.remaining_time_var.set("Cancelado" if exec_summary.cancelled else "Concluído (0s)")
        if not exec_summary.cancelled and self.using_byte_progress:
            self.progress_bar.configure(maximum=1000, value=1000)
        self.using_byte_progress = False
        self._set_running_ui_state(False)
        self._refresh_all_slot_indicators()

        report_path = ""
        if self.last_scan is not None:
            try:
                report_content = format_report_text(
                    self.last_slot_paths,
                    self.last_scan,
                    exec_summary,
                    self.measured_speed_mb_s,
                )
                report_path = save_report_file(report_content)
                self._append_log(f"Relatório salvo automaticamente em: {report_path}")
            except OSError as exc:
                self._append_log(f"Não foi possível salvar relatório automático: {exc}")

        speed_info = (
            f" ({exec_summary.average_speed_mb_s:.1f} MB/s)"
            if exec_summary.average_speed_mb_s >= 0.1
            else ""
        )
        status_word = "Cancelado" if exec_summary.cancelled else "Finalizado"
        self.progress_text.set(
            f"{status_word} em {format_duration(exec_summary.elapsed_seconds)}{speed_info} — "
            f"Sucesso: {exec_summary.total_succeeded} | "
            f"Protegidos (HD cheio): {exec_summary.total_skipped_full_disk} | "
            f"Com erros: {exec_summary.total_with_errors}"
        )
        self.summary_var.set(
            f"Tempo: {format_duration(exec_summary.elapsed_seconds)} | "
            f"Movidos: {exec_summary.total_moved_files} | "
            f"HD cheio: {exec_summary.total_skipped_full_disk}{speed_info}"
        )

        speed_line = (
            f"• Volume copiado entre discos: {format_bytes(exec_summary.total_transferred_bytes)} "
            f"(média {exec_summary.average_speed_mb_s:.1f} MB/s)\n"
            if exec_summary.total_transferred_bytes > 0
            else ""
        )
        msg = (
            f"Processo {status_word.lower()}!\n\n"
            f"• Tempo total decorrido: {format_duration(exec_summary.elapsed_seconds)}\n"
            f"• Backups organizados com sucesso: {exec_summary.total_succeeded}\n"
            f"• Mantidos intactos na origem (HD destino cheio): {exec_summary.total_skipped_full_disk}\n"
            f"• Manobras automáticas entre HDs cheios: {exec_summary.staging_maneuvers}\n"
            f"• Backups com erro: {exec_summary.total_with_errors}\n"
            f"{speed_line}"
            f"• Arquivos movidos: {exec_summary.total_moved_files}\n"
            f"• Arquivos sobrescritos (mais novos): {exec_summary.total_overwritten_files}\n"
            f"• Arquivos mantidos no destino (já mais novos): {exec_summary.total_kept_dest_files}"
        )
        if report_path:
            msg += f"\n\nRelatório salvo em:\n{report_path}"

        if exec_summary.total_with_errors > 0 or exec_summary.total_skipped_full_disk > 0:
            messagebox.showwarning(APP_TITLE, msg)
        else:
            messagebox.showinfo(APP_TITLE, msg)

    def export_report(self) -> None:
        if self.last_scan is None:
            return
        chosen = filedialog.asksaveasfilename(
            title="Salvar Relatório",
            defaultextension=".txt",
            filetypes=[("Arquivo de Texto", "*.txt")],
            initialfile="relatorio_organizacao_backups.txt",
        )
        if not chosen:
            return
        try:
            text = format_report_text(
                self.last_slot_paths,
                self.last_scan,
                self.last_execution,
                self.measured_speed_mb_s,
            )
            save_report_file(text, chosen)
            messagebox.showinfo(APP_TITLE, f"Relatório salvo com sucesso em:\n{chosen}")
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"Falha ao salvar relatório:\n{exc}")

    def _append_log(self, message: str) -> None:
        self.log_widget.configure(state=tk.NORMAL)
        self.log_widget.insert(tk.END, message + "\n")
        self.log_widget.see(tk.END)
        self.log_widget.configure(state=tk.DISABLED)


def run_gui(startup_admin_notice: str = "") -> None:
    enable_high_dpi()
    root = tk.Tk()
    BackupOrganizerApp(root, startup_admin_notice=startup_admin_notice)
    root.mainloop()
