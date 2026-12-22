"""
Ponto de entrada para automação cloud.

Chamado pelo Railway como cron job com um argumento:

    python run.py --email          → verifica email e corre sync se houver reserva nova,
                                     depois pipeline pós-sync (pré-check-in + drive
                                     archive + checklists + contactos + WhatsApp).
    python run.py --scheduled      → corre sync incondicionalmente (agendamento),
                                     depois pipeline pós-sync.
    python run.py --pre-check-in   → corre APENAS o envio de emails pré-check-in.
    python run.py --drive-archive  → corre APENAS o arquivo de documentos no Drive.
    python run.py --checklist      → corre APENAS a geração de checklists do Tally.
    python run.py --contacts       → corre APENAS a sync de Google Contacts.
    python run.py --whatsapp       → corre APENAS a notificação WhatsApp interna.

Ordem da pipeline pós-sync:
    1. pre_check_in_sender (email ao hóspede)
    2. drive_archiver (arquivo de docs no Drive)
    3. checklist_runner (geração de checklists)
    4. google_contacts_sync (cria/atualiza contacto na conta ops@)
    5. whatsapp_notification (espera +2h após email; manda alerta interno para ops@)

Cada peça é independente e falha em silêncio (logs + estado em worksheet própria).
"""

import sys
import os
from datetime import datetime, timezone


def log(msg: str):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{ts}] {msg}", flush=True)


def run_sync(trigger: str):
    log(f"A iniciar sync (trigger: {trigger})...")
    try:
        from yescapa_sheets import main
        main(trigger)
        log("Sync concluído com sucesso.")
    except Exception as e:
        log(f"Erro no sync: {e}")
        raise


def _sync_failed(error):
    """A recolha Yescapa falhou (ex.: login ficou na página de entrada). A Via Verde
    não depende dela e corre na mesma; o cron termina com erro para ficar visível."""
    if isinstance(error, KeyboardInterrupt):
        raise error
    log(f"✗ etapa yescapa: {type(error).__name__}: {error}")
    log("A Via Verde corre na mesma; o resto do pipeline fica para a próxima corrida.")
    run_vv()
    sys.exit(1)


def run_pre_check_in():
    """Envia emails de pré-check-in pendentes.

    Falhas aqui não interrompem o cron — o sync já correu com sucesso e os
    erros ficam registados na folha PreCheckIn para revisão manual.
    """
    log("A iniciar envio de emails pré-check-in...")
    try:
        from pre_check_in_sender import main as send_emails
        result = send_emails()
        log(f"Pré-check-in concluído: {result}")
    except Exception as e:
        log(f"Erro no pré-check-in: {e}")
        # NÃO relançar — falha no envio não deve abortar o cron job.


def run_drive_archive():
    """Arquiva no Google Drive os documentos das reservas (contrato, fatura).

    Falhas aqui não interrompem o cron — os erros ficam registados na folha
    Documentos para revisão manual.
    """
    log("A iniciar arquivo de documentos no Drive...")
    try:
        from drive_archiver import main as archive_docs
        result = archive_docs()
        log(f"Arquivo de documentos concluído: {result}")
    except Exception as e:
        log(f"Erro no arquivo de documentos: {e}")
        # NÃO relançar — falha no arquivo não deve abortar o cron job.


def run_checklist():
    """Gera as checklists de preparação a partir das respostas do Tally.

    Falhas aqui não interrompem o cron — os erros ficam registados na folha
    Checklists para revisão manual.
    """
    log("A iniciar geração de checklists...")
    try:
        from checklist_runner import main as gerar_checklists
        result = gerar_checklists()
        log(f"Checklists concluído: {result}")
    except Exception as e:
        log(f"Erro na geração de checklists: {e}")
        # NÃO relançar — falha aqui não deve abortar o cron job.


def run_contacts_sync():
    """Sincroniza Google Contacts: cria/atualiza contacto para cada reserva confirmed.

    Independente do email — falha em silêncio (logs + estado em worksheet Contactos).
    """
    log("A iniciar sync Google Contacts...")
    try:
        from google_contacts_sync import main as sync_contacts
        result = sync_contacts()
        log(f"Contactos concluído: {result}")
    except Exception as e:
        log(f"Erro na sync de contactos: {e}")
        # NÃO relançar — falha aqui não deve abortar o cron job.


def run_whatsapp_notification():
    """Envia notificação interna por email para ops@ com botão wa.me, para reservas
    cujo email pré-check-in já saiu há >= DELAY_APOS_EMAIL_MINUTES (default 120).

    Falha em silêncio (logs + estado em worksheet WhatsApp).
    """
    log("A iniciar notificação WhatsApp interna...")
    try:
        from whatsapp_notification import main as notify_whatsapp
        result = notify_whatsapp()
        log(f"WhatsApp notification concluído: {result}")
    except Exception as e:
        log(f"Erro na notificação WhatsApp: {e}")
        # NÃO relançar — falha aqui não deve abortar o cron job.


def run_vv():
    """Consulta Via Verde para reservas com checkout recente e grava passagens em Cauções.

    Corre várias vezes por dia (de 3 em 3h): 09/12/15/18/21 Lisboa, no 1.º slot
    de 15 min de cada hora. Assim a app mostra passagens mais atualizadas quando a
    Joana carrega em "Atualizar passagens Via Verde".
    Falha em silêncio — não interrompe o cron.
    """
    try:
        from via_verde_delivery import flush
        flush()
    except Exception as error:
        log(f"Entrega Via Verde pendente: {type(error).__name__}")
    from zoneinfo import ZoneInfo
    now_lisbon = datetime.now(ZoneInfo("Europe/Lisbon"))
    if not (now_lisbon.hour in (9, 12, 15, 18, 21) and now_lisbon.minute < 15):
        return
    log("A iniciar consulta Via Verde...")
    try:
        from vv_runner import main as check_vv
        result = check_vv()
        log(f"Via Verde concluído: {result}")
    except Exception as e:
        log(f"Erro na consulta Via Verde: {e}")
        # NÃO relançar — falha aqui não deve abortar o cron job.


def run_haven_documents():
    """Drena a fila de envio de PDFs (contrato/seguro/checklist) ao Haven Desk.

    DESLIGADO por omissão: no-op sem HAVEN_DOCUMENTS_ENABLED=="true" (+ URL/TOKEN).
    Isolado — falha em silêncio e nunca interrompe o cron nem o Drive.
    """
    try:
        from haven_documents_emitter import drain
        result = drain()
        if not result.get("skipped"):
            log(f"Haven Desk (documentos) concluído: {result}")
    except Exception as e:
        log(f"Erro no envio de documentos ao Haven Desk: {e}")
        # NÃO relançar — falha aqui não deve abortar o cron job.


def run_docs_compare():
    """Comparação folha × Desk do arquivo de documentos. SÓ LEITURA e desligada
    por omissão (DOCS_DESK_COMPARE!="true"). Nunca escreve nem envia nada."""
    try:
        from docs_desk_compare import run as compare
        result = compare()
        if not result.get("skipped"):
            log(f"Comparação de documentos (folha × Desk): {result}")
    except Exception as e:
        log(f"Erro na comparação de documentos: {type(e).__name__}")


def run_post_sync_pipeline():
    """Pipeline pós-sync: email → docs → checklist → contactos → WhatsApp → VV.
    Cada peça é independente e falha em silêncio."""
    run_pre_check_in()
    run_drive_archive()
    run_checklist()
    run_haven_documents()   # drena a fila de PDFs p/ o Desk (no-op se desligado)
    run_docs_compare()      # só leitura; no-op se desligado
    run_contacts_sync()
    run_whatsapp_notification()
    run_vv()


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "--scheduled"

    if mode == "--email":
        log("Modo: cron + verificação de email")
        from email_checker import has_new_booking_email, mark_booking_emails_read
        new_email = has_new_booking_email()
        if new_email:
            log("Email novo de reserva detectado.")
        else:
            log("Sem emails novos do Yescapa — sync na mesma (cron).")
        # Sync sempre — mantém a folha em dia com o Yescapa em cada run.
        try:
            run_sync("email" if new_email else "scheduled")
        except BaseException as e:
            _sync_failed(e)
        if new_email:
            mark_booking_emails_read()
        run_post_sync_pipeline()

    elif mode == "--scheduled":
        log("Modo: agendamento")
        try:
            run_sync("scheduled")
        except BaseException as e:
            _sync_failed(e)
        run_post_sync_pipeline()

    elif mode == "--pre-check-in":
        log("Modo: enviar pré-check-in apenas (sem sync)")
        run_pre_check_in()

    elif mode == "--drive-archive":
        log("Modo: arquivo de documentos apenas (sem sync)")
        run_drive_archive()

    elif mode == "--checklist":
        log("Modo: geração de checklists apenas (sem sync)")
        run_checklist()

    elif mode == "--contacts":
        log("Modo: sync Google Contacts apenas (sem sync)")
        run_contacts_sync()

    elif mode == "--whatsapp":
        log("Modo: notificação WhatsApp apenas (sem sync)")
        run_whatsapp_notification()

    elif mode == "--vv":
        log("Modo: consulta Via Verde apenas (sem sync)")
        from vv_runner import main as check_vv
        result = check_vv()
        log(f"Via Verde concluído: {result}")

    elif mode == "--haven-docs":
        log("Modo: drenar fila de documentos p/ Haven Desk apenas (sem sync)")
        run_haven_documents()

    else:
        log(f"Argumento desconhecido: {mode}")
        log("Uso: python run.py --email | --scheduled | --pre-check-in | "
            "--drive-archive | --checklist | --contacts | --whatsapp | "
            "--vv | --haven-docs")
        sys.exit(1)


if __name__ == "__main__":
    main()
