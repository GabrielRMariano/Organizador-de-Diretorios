import ctypes
import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from organizador.admin import is_admin, relaunch_as_admin
from organizador.config import APP_TITLE, BACKUP_SLOTS, SLOT_DESCRIPTIONS
from organizador.detector import detect_backup_disks, list_mounted_drives, match_backup_slot
from organizador.mover import (
    ExecutionSummary,
    ScanSummary,
    execute_organization_plan,
    scan_organization_plan,
    to_long_path,
)
from organizador.report import format_report_text, save_report_file


def enable_high_dpi() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


class BackupOrganizerApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1100x760")
        self.root.minsize(920, 640)

        self.path_vars: dict[str, tk.StringVar] = {
            slot: tk.StringVar() for slot in BACKUP_SLOTS
        }
        self.status_labels: dict[str, ttk.Label] = {}
        self.ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.is_running = False

        self.last_scan: ScanSummary | None = None
        self.last_execution: ExecutionSummary | None = None
        self.last_slot_paths: dict[str, str] = {}

        self._configure_styles()
        self._build_layout()
        self.auto_detect_disks(initial=True)
        self.root.after(80, self._DrainQueue)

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
        style.configure("StatusWarn.TLabel", foreground="darkorange3", font=("Segoe UI", 9, "bold"))
        style.configure("AdminOk.TLabel", foreground="forestgreen", font=("Segoe UI", 9, "bold"))
        style.configure("AdminWarn.TLabel", foreground="firebrick", font=("Segoe UI", 9, "bold"))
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
                "Backup 01: 1-250  |  Backup 02: 251-500  |  Backup 03: 501-750  |  "
                "Backup 04: 751-1000  |  Backup 05: Outros / Não numerados"
            ),
            style="SubHeader.TLabel",
        ).pack(anchor=tk.W, pady=(2, 0))

        admin_box = ttk.Frame(header_frame)
        admin_box.pack(side=tk.RIGHT, anchor=tk.NE)

        if is_admin():
            ttk.Label(
                admin_box,
                text="Modo Administrador Ativo",
                style="AdminOk.TLabel",
            ).pack(anchor=tk.E)
        else:
            ttk.Label(
                admin_box,
                text="Executando sem Administrador",
                style="AdminWarn.TLabel",
            ).pack(anchor=tk.E)
            ttk.Button(
                admin_box,
                text="Reiniciar como Administrador",
                command=self._handle_elevate,
            ).pack(anchor=tk.E, pady=(4, 0))

        disks_group = ttk.LabelFrame(container, text="Discos / Pastas de Backup", padding=10)
        disks_group.pack(fill=tk.X, pady=(0, 10))
        disks_group.columnconfigure(2, weight=1)

        for row_idx, slot in enumerate(BACKUP_SLOTS):
            ttk.Label(disks_group, text=slot, style="SlotName.TLabel").grid(
                row=row_idx, column=0, sticky=tk.W, padx=(0, 8), pady=3
            )
            ttk.Label(
                disks_group,
                text=f"({SLOT_DESCRIPTIONS[slot]})",
                style="SlotDesc.TLabel",
            ).grid(row=row_idx, column=1, sticky=tk.W, padx=(0, 10), pady=3)

            entry = ttk.Entry(disks_group, textvariable=self.path_vars[slot])
            entry.grid(row=row_idx, column=2, sticky=tk.EW, padx=(0, 8), pady=3)
            self.path_vars[slot].trace_add(
                "write",
                lambda *_args, s=slot: self._update_slot_indicator(s),
            )

            status_lbl = ttk.Label(disks_group, text="Pendente", width=15)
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
            command=self.run_simulation,
        )
        self.btn_simulate.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_execute = ttk.Button(
            controls_frame,
            text="2. Organizar Backups Agora",
            style="Action.TButton",
            command=self.run_execution,
        )
        self.btn_execute.pack(side=tk.LEFT, padx=(0, 8))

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
            text="Pré-visualização de Movimentações e Mesclagens",
            padding=6,
        )
        paned.add(table_frame, weight=3)

        columns = ("name", "kind", "number", "source", "target", "action")
        self.tree = ttk.Treeview(
            table_frame,
            columns=columns,
            show="headings",
            selectmode="browse",
        )
        self.tree.heading("name", text="Pasta / Arquivo")
        self.tree.heading("kind", text="Tipo")
        self.tree.heading("number", text="Nº Máquina")
        self.tree.heading("source", text="Origem")
        self.tree.heading("target", text="Destino")
        self.tree.heading("action", text="Operação")

        self.tree.column("name", width=310, anchor=tk.W)
        self.tree.column("kind", width=85, anchor=tk.CENTER)
        self.tree.column("number", width=95, anchor=tk.CENTER)
        self.tree.column("source", width=110, anchor=tk.CENTER)
        self.tree.column("target", width=110, anchor=tk.CENTER)
        self.tree.column("action", width=260, anchor=tk.W)

        tree_scroll = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tree_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        log_frame = ttk.LabelFrame(paned, text="Registro de Eventos", padding=6)
        paned.add(log_frame, weight=2)

        self.log_widget = tk.Text(
            log_frame,
            height=8,
            wrap=tk.WORD,
            font=("Consolas", 9),
            state=tk.DISABLED,
        )
        log_scroll = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log_widget.yview)
        self.log_widget.configure(yscrollcommand=log_scroll.set)
        self.log_widget.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        log_scroll.pack(side=tk.RIGHT, fill=tk.Y)

    def _handle_elevate(self) -> None:
        if relaunch_as_admin():
            sys.exit(0)
        messagebox.showwarning(
            APP_TITLE,
            "Não foi possível obter permissão de Administrador.",
        )

    def _update_slot_indicator(self, slot: str) -> None:
        raw = self.path_vars[slot].get().strip()
        label = self.status_labels[slot]
        if raw and os.path.isdir(to_long_path(raw)):
            label.configure(text="Disponível", style="StatusOk.TLabel")
        else:
            label.configure(text="Não localizado", style="StatusWarn.TLabel")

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
            action_txt = (
                "Mesclar (sobrescrever se mais recente)"
                if task.will_merge
                else "Mover para disco destino"
            )
            self.tree.insert(
                "",
                tk.END,
                values=(
                    task.name,
                    kind_txt,
                    num_txt,
                    task.source_slot,
                    task.target_slot,
                    action_txt,
                ),
            )

    def run_simulation(self) -> ScanSummary | None:
        if self.is_running:
            return None
        slot_paths = self._collect_slot_paths()
        scan = scan_organization_plan(slot_paths)
        if scan.errors:
            for err in scan.errors:
                self._append_log(f"[AVISO] {err}")
            messagebox.showerror(
                APP_TITLE,
                "Corrija os problemas abaixo antes de continuar:\n\n"
                + "\n".join(scan.errors),
            )
            return None

        self.last_scan = scan
        self.last_execution = None
        self.last_slot_paths = slot_paths
        self._populate_preview_table(scan)

        merge_count = sum(1 for t in scan.tasks if t.will_merge)
        move_count = len(scan.tasks) - merge_count
        self.summary_var.set(
            f"Corretos: {scan.already_organized_count} | "
            f"Mover: {move_count} | Mesclar: {merge_count}"
        )
        self.progress_bar.configure(maximum=max(len(scan.tasks), 1), value=0)
        self.progress_text.set(
            f"Simulação pronta: {len(scan.tasks)} item(ns) precisam ser organizados."
        )
        self.btn_export.configure(state=tk.NORMAL)
        self._append_log(
            f"Simulação concluída: {scan.already_organized_count} já corretos, "
            f"{move_count} para mover, {merge_count} para mesclar."
        )
        return scan

    def run_execution(self) -> None:
        if self.is_running:
            return
        scan = self.run_simulation()
        if scan is None:
            return
        if not scan.tasks:
            messagebox.showinfo(
                APP_TITLE,
                "Todos os backups já estão nos discos corretos! Nenhuma ação necessária.",
            )
            return

        merge_count = sum(1 for t in scan.tasks if t.will_merge)
        move_count = len(scan.tasks) - merge_count
        confirmed = messagebox.askyesno(
            APP_TITLE,
            f"Foram encontrados {len(scan.tasks)} item(ns) fora do disco correto:\n\n"
            f"  • Mover diretamente: {move_count}\n"
            f"  • Mesclar pastas/arquivos existentes (mantendo o mais recente): {merge_count}\n\n"
            "Deseja iniciar a organização agora?",
        )
        if not confirmed:
            return

        self.is_running = True
        self.cancel_event.clear()
        self._set_running_ui_state(True)
        self.progress_bar.configure(maximum=len(scan.tasks), value=0)
        self._append_log("Iniciando organização dos backups...")

        tasks_copy = list(scan.tasks)
        worker = threading.Thread(
            target=self._execution_worker,
            args=(tasks_copy,),
            daemon=True,
        )
        worker.start()

    def _execution_worker(self, tasks: list) -> None:
        def on_progress(current: int, total: int, detail: str) -> None:
            self.ui_queue.put(("progress", (current, total, detail)))

        def on_log(message: str) -> None:
            self.ui_queue.put(("log", message))

        summary = execute_organization_plan(
            tasks=tasks,
            progress_callback=on_progress,
            log_callback=on_log,
            cancel_event=self.cancel_event,
        )
        self.ui_queue.put(("done", summary))

    def cancel_execution(self) -> None:
        if self.is_running:
            self.cancel_event.set()
            self.progress_text.set("Cancelando após concluir o arquivo atual...")
            self._append_log("Solicitação de cancelamento enviada...")

    def _set_running_ui_state(self, running: bool) -> None:
        normal_or_disabled = tk.DISABLED if running else tk.NORMAL
        self.btn_simulate.configure(state=normal_or_disabled)
        self.btn_execute.configure(state=normal_or_disabled)
        self.btn_detect.configure(state=normal_or_disabled)
        self.btn_parent_folder.configure(state=normal_or_disabled)
        self.btn_cancel.configure(state=tk.NORMAL if running else tk.DISABLED)
        self.btn_export.configure(
            state=tk.DISABLED if running or self.last_scan is None else tk.NORMAL
        )

    def _DrainQueue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "progress":
                    current, total, detail = payload
                    self.progress_bar.configure(maximum=max(total, 1), value=current)
                    self.progress_text.set(f"[{current}/{total}] {detail}")
                elif kind == "log":
                    self._append_log(str(payload))
                elif kind == "done":
                    self._finish_execution(payload)
        except queue.Empty:
            pass
        self.root.after(80, self._DrainQueue)

    def _finish_execution(self, exec_summary: ExecutionSummary) -> None:
        self.is_running = False
        self.last_execution = exec_summary
        self._set_running_ui_state(False)

        report_path = ""
        if self.last_scan is not None:
            try:
                report_content = format_report_text(
                    self.last_slot_paths,
                    self.last_scan,
                    exec_summary,
                )
                report_path = save_report_file(report_content)
                self._append_log(f"Relatório salvo automaticamente em: {report_path}")
            except OSError as exc:
                self._append_log(f"Não foi possível salvar relatório automático: {exc}")

        status_word = "Cancelado" if exec_summary.cancelled else "Finalizado"
        self.progress_text.set(
            f"{status_word} — Sucesso: {exec_summary.total_succeeded} | "
            f"Com erros: {exec_summary.total_with_errors}"
        )
        self.summary_var.set(
            f"Movidos: {exec_summary.total_moved_files} | "
            f"Atualizados: {exec_summary.total_overwritten_files} | "
            f"Mantidos: {exec_summary.total_kept_dest_files}"
        )

        msg = (
            f"Processo {status_word.lower()}!\n\n"
            f"• Backups processados com sucesso: {exec_summary.total_succeeded}\n"
            f"• Backups com erro: {exec_summary.total_with_errors}\n"
            f"• Arquivos movidos: {exec_summary.total_moved_files}\n"
            f"• Arquivos sobrescritos (mais novos): {exec_summary.total_overwritten_files}\n"
            f"• Arquivos mantidos no destino (já mais novos): {exec_summary.total_kept_dest_files}"
        )
        if report_path:
            msg += f"\n\nRelatório salvo em:\n{report_path}"

        if exec_summary.total_with_errors > 0:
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


def run_gui() -> None:
    enable_high_dpi()
    root = tk.Tk()
    BackupOrganizerApp(root)
    root.mainloop()
