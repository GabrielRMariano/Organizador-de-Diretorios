from datetime import datetime
import os
import sys
from organizador.config import BACKUP_SLOTS, format_bytes, format_duration
from organizador.estimator import estimate_plan_duration
from organizador.mover import ExecutionSummary, ScanSummary


def get_default_report_directory() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.getcwd()


def format_report_text(
    slot_paths: dict[str, str],
    scan_summary: ScanSummary,
    execution_summary: ExecutionSummary | None = None,
    measured_speed_mb_s: float | None = None,
) -> str:
    timestamp = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
    lines = [
        "RELATÓRIO DE ORGANIZAÇÃO DE BACKUPS",
        f"Data/Hora: {timestamp}",
        "=" * 76,
        "",
        "DISCOS, FAIXAS PROPORCIONAIS E PREVISÃO DE ESPAÇO:",
    ]
    for slot in BACKUP_SLOTS:
        path = slot_paths.get(slot, "")
        range_label = scan_summary.slot_ranges.get(slot, "")
        assigned_b = scan_summary.slot_assigned_bytes.get(slot, 0)
        range_prefix = (
            f"[{range_label} | Peso atribuído: {format_bytes(assigned_b)}] "
            if range_label
            else ""
        )
        forecast = scan_summary.disk_forecasts.get(slot)
        if forecast and forecast.total_bytes > 0:
            deficit_tag = " [ALERTA: ESPAÇO INSUFICIENTE]" if forecast.has_final_deficit else ""
            lines.append(
                f"  - {slot}: {path} | {range_prefix}"
                f"Livre atual: {format_bytes(forecast.free_bytes_now)} "
                f"({forecast.used_percent_now:.1f}% usado) | "
                f"Saindo: -{format_bytes(forecast.outgoing_bytes)} | "
                f"Entrando: +{format_bytes(forecast.incoming_net_bytes)} | "
                f"Livre final previsto: {format_bytes(forecast.projected_free_bytes)}"
                f"{deficit_tag}"
            )
        else:
            lines.append(f"  - {slot}: {path} {range_prefix}".rstrip())

    time_est = estimate_plan_duration(scan_summary, slot_paths, measured_speed_mb_s)
    speed_origin = "medida nos HDs" if time_est.used_measured_speed else "referência padrão"
    lines.extend(
        [
            "",
            "RESUMO DA ANÁLISE E TEMPO ESPERADO:",
            f"  - Itens já no disco correto: {scan_summary.already_organized_count}",
            f"  - Itens fora do disco correto: {len(scan_summary.tasks)}",
            f"  - Volume estimado para cópia: {format_bytes(time_est.total_bytes_to_copy)} "
            f"({time_est.total_files} arquivo(s))",
            f"  - Tempo esperado estimado: ~{format_duration(time_est.estimated_seconds)} "
            f"(base {time_est.reference_speed_mb_s:.1f} MB/s - {speed_origin})",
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
                f"  - Tempo total decorrido: {format_duration(execution_summary.elapsed_seconds)}",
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
