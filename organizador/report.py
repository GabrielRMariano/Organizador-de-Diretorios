from datetime import datetime
import os
import sys
from organizador.config import BACKUP_SLOTS, format_bytes
from organizador.mover import ExecutionSummary, ScanSummary


def get_default_report_directory() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.getcwd()


def format_report_text(
    slot_paths: dict[str, str],
    scan_summary: ScanSummary,
    execution_summary: ExecutionSummary | None = None,
) -> str:
    timestamp = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
    lines = [
        "RELATÓRIO DE ORGANIZAÇÃO DE BACKUPS",
        f"Data/Hora: {timestamp}",
        "=" * 76,
        "",
        "DISCOS E PREVISÃO DE ESPAÇO:",
    ]
    for slot in BACKUP_SLOTS:
        path = slot_paths.get(slot, "")
        forecast = scan_summary.disk_forecasts.get(slot)
        if forecast and forecast.total_bytes > 0:
            deficit_tag = " [ALERTA: ESPAÇO INSUFICIENTE]" if forecast.has_final_deficit else ""
            lines.append(
                f"  - {slot}: {path} | "
                f"Livre atual: {format_bytes(forecast.free_bytes_now)} "
                f"({forecast.used_percent_now:.1f}% usado) | "
                f"Saindo: -{format_bytes(forecast.outgoing_bytes)} | "
                f"Entrando: +{format_bytes(forecast.incoming_net_bytes)} | "
                f"Livre final previsto: {format_bytes(forecast.projected_free_bytes)}"
                f"{deficit_tag}"
            )
        else:
            lines.append(f"  - {slot}: {path}")

    lines.extend(
        [
            "",
            "RESUMO DA ANÁLISE:",
            f"  - Itens já no disco correto: {scan_summary.already_organized_count}",
            f"  - Itens fora do disco correto: {len(scan_summary.tasks)}",
        ]
    )

    if scan_summary.errors:
        lines.append("  - Avisos/Erros na leitura:")
        for err in scan_summary.errors:
            lines.append(f"      * {err}")

    if execution_summary is None:
        lines.append("")
        lines.append("PLANO SIMULADO (NENHUM ARQUIVO FOI ALTERADO):")
        for task in scan_summary.tasks:
            mode = "MESCLAR" if task.will_merge else "MOVER"
            num_txt = str(task.machine_number) if task.machine_number is not None else "S/N"
            lines.append(
                f"  [{mode}] {task.name} (Máq: {num_txt}, Tam: {format_bytes(task.total_source_bytes)}) | "
                f"{task.source_slot} -> {task.target_slot}"
            )
    else:
        lines.extend(
            [
                "",
                "RESUMO DA EXECUÇÃO:",
                f"  - Cancelado pelo usuário: {'Sim' if execution_summary.cancelled else 'Não'}",
                f"  - Itens concluídos com sucesso: {execution_summary.total_succeeded}",
                f"  - Itens mantidos na origem por HD destino cheio: {execution_summary.total_skipped_full_disk}",
                f"  - Manobras automáticas entre HDs cheios: {execution_summary.staging_maneuvers}",
                f"  - Itens com erros: {execution_summary.total_with_errors}",
                f"  - Volume copiado entre discos: {format_bytes(execution_summary.total_transferred_bytes)} "
                f"(velocidade média: {execution_summary.average_speed_mb_s:.1f} MB/s)",
                f"  - Arquivos movidos: {execution_summary.total_moved_files}",
                f"  - Arquivos sobrescritos (mais recentes): {execution_summary.total_overwritten_files}",
                f"  - Arquivos mantidos no destino (já mais recentes): {execution_summary.total_kept_dest_files}",
                "",
                "DETALHAMENTO POR ITEM:",
            ]
        )
        for res in execution_summary.results:
            lines.append(
                f"  [{res.action_taken.upper()}] {res.task.name} "
                f"({format_bytes(res.task.total_source_bytes)}) | "
                f"{res.task.source_slot} -> {res.task.target_slot} | "
                f"movidos={res.moved_files}, atualizados={res.overwritten_newer_files}, "
                f"mantidos={res.kept_newer_dest_files}"
            )
            if res.status_note:
                lines.append(f"      NOTA: {res.status_note}")
            for err in res.errors:
                lines.append(f"      ERRO: {err}")

    lines.append("")
    return "\n".join(lines)


def save_report_file(content: str, target_path: str | None = None) -> str:
    if not target_path:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"relatorio_organizacao_{stamp}.txt"
        target_path = os.path.join(get_default_report_directory(), filename)
    with open(target_path, "w", encoding="utf-8") as handle:
        handle.write(content)
    return target_path
