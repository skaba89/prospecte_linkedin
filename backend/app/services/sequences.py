"""Scheduler & logique d'automation des séquences (P15).

process_due_enrollments(db) : traite les enrollments dus (status=active, next_step_at <= now).
Pour chaque : envoie l'e-mail du step courant via send_email_to_contact (P13 helper), avance le
step, calcule next_step_at (now + next_step.delay_days). Dernier step → status=completed. Échec
envoi (real failure, pas skip RGPD) → status=failed. Skip RGPD/placeholder → avance quand même
(ne bloque pas la séquence sur un email désinscrit).

start_scheduler() : background thread daemon (stdlib threading, pas de nouvelle dep). Tourne
toutes les SEQUENCE_SCHEDULER_INTERVAL_SECONDS (défaut 300s, override pour tests). Désactivé si
interval <= 0. Démarré depuis main._startup. Multi-worker caveat : en production multi-workers,
chaque worker lance son scheduler → utiliser --workers 1 OU un process scheduler dédié (noté
dans le README). Pour cette app (single-worker uvicorn), OK.
"""

import logging
import os
import threading
import time
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from ..database import SessionLocal
from ..models import Contact, EmailSequence, SequenceEnrollment, SequenceStep, Tenant
from .task_reminders import process_due_task_reminders  # P23 : rappels de tâches dans le même loop
from .webhooks import emit_event

_log = logging.getLogger("revpulse.sequences")

# Statuts de send_email_to_contact considérés comme « envoi OK » (avance la séquence).
# skipped = RGPD/placeholder — on avance (ne bloque pas la séquence sur un email désinscrit).
# failed = échec réel (SMTP/template) → on bloque l'enrollment.
_OK_STATUSES = {"sent", "dry_run", "skipped"}


def process_due_enrollments(db: Session) -> dict:
    """Traite les étapes dues des séquences actives."""
    return _process_enrollments(db, EmailSequence.status == "active")


def process_sequence(db: Session, sequence_id: str, tenant_id: str) -> dict:
    """Traite les étapes dues d'une séquence du tenant, à la demande."""
    return _process_enrollments(
        db, EmailSequence.id == sequence_id, EmailSequence.tenant_id == tenant_id, manual=True,
    )


def _process_enrollments(db: Session, *sequence_filters, manual: bool = False) -> dict:
    from ..routers.notifications import send_email_to_contact

    now = datetime.utcnow()
    eligible_sequences = db.query(EmailSequence.id).filter(*sequence_filters)
    eligible = (
        SequenceEnrollment.status == "active",
        SequenceEnrollment.next_step_at <= now,
        SequenceEnrollment.sequence_id.in_(eligible_sequences),
    )
    due = db.query(SequenceEnrollment.id, SequenceEnrollment.current_step_order).filter(*eligible).all()
    stats = {"processed": 0, "sent": 0, "skipped": 0, "failed": 0, "completed": 0}
    for enrollment_id, step_order in due:
        # Réserver durablement avant SMTP, même si le helper d'envoi commit.
        # En cas d'arrêt pendant l'envoi, l'état reste "processing" pour revue.
        claimed = (
            db.query(SequenceEnrollment)
            .filter(*eligible, SequenceEnrollment.id == enrollment_id,
                    SequenceEnrollment.current_step_order == step_order)
            .update(
                {"status": "processing", "error_detail": "Vérifier la livraison avant toute reprise."},
                synchronize_session=False,
            )
        )
        db.commit()
        if not claimed:
            continue
        stats["processed"] += 1
        enr = db.get(SequenceEnrollment, enrollment_id)
        if enr is None:
            continue
        seq = db.get(EmailSequence, enr.sequence_id)
        if seq is None:
            continue
        step = db.query(SequenceStep).filter_by(sequence_id=enr.sequence_id, step_order=enr.current_step_order).first()
        contact = db.query(Contact).filter_by(id=enr.contact_id, tenant_id=seq.tenant_id).first()
        if not contact or not step:
            enr.status = "failed"
            enr.error_detail = "Contact ou step introuvable."
            stats["failed"] += 1
            db.commit()
            continue
        tenant = db.query(Tenant).filter_by(id=seq.tenant_id).first()
        tenant_name = tenant.name if tenant else ""
        result = send_email_to_contact(
            db,
            seq.tenant_id,
            contact,
            step.template_id,
            actor_user_id=enr.enrolled_by_user_id,
            actor_name="Sequence scheduler (manual)" if manual else "Sequence scheduler",
            tenant_name=tenant_name,
        )
        if result.status not in _OK_STATUSES:
            # Échec réel (SMTP down, template inconnu) → bloque l'enrollment.
            enr.status = "failed"
            enr.error_detail = result.detail
            stats["failed"] += 1
            db.commit()
            continue
        # Envoi OK (sent/dry_run) ou skip RGPD → avance la séquence.
        if result.status in ("sent", "dry_run"):
            stats["sent"] += 1
        else:
            stats["skipped"] += 1
        enr.error_detail = None
        next_order = step.step_order + 1
        next_step = db.query(SequenceStep).filter_by(sequence_id=enr.sequence_id, step_order=next_order).first()
        if next_step:
            enr.status = "active"
            enr.current_step_order = next_order
            enr.next_step_at = now + timedelta(days=next_step.delay_days)
        else:
            enr.status = "completed"
            enr.completed_at = now
            stats["completed"] += 1
        emit_event(
            db,
            tenant_id=seq.tenant_id,
            event="sequence.step_completed",
            payload={
                "enrollment_id": enr.id,
                "tenant_id": seq.tenant_id,
                "sequence_id": enr.sequence_id,
                "contact_id": enr.contact_id,
                "step_order": step.step_order,
                "template_id": step.template_id,
                "completed": enr.status == "completed",
            },
        )
        db.commit()
    if stats["processed"]:
        _log.info("Sequence processing: %s", stats)
    return stats


# P24-A : overlap guard — lock non-bloquant pour empêcher 2 passes du scheduler de se chevaucher
# (une passe lente > interval ne déclenche pas une 2e passe concurrente → anti double-send).
_sched_lock = threading.Lock()


def start_scheduler() -> None:
    """Démarre le scheduler de séquences (background thread daemon, stdlib threading — pas de
    nouvelle dep). Tourne toutes les SEQUENCE_SCHEDULER_INTERVAL_SECONDS (défaut 300s). Désactivé
    si interval <= 0. P24-A : overlap guard (_sched_lock non-bloquant) — si la passe précédente est
    encore en cours (passe lente > interval), le tick est skipé (pas de double-process). La réservation
    en base protège aussi les appels concurrents entre processus."""
    interval = int(os.getenv("SEQUENCE_SCHEDULER_INTERVAL_SECONDS", "300"))
    if interval <= 0:
        _log.info("Sequence scheduler disabled (SEQUENCE_SCHEDULER_INTERVAL_SECONDS=%s).", interval)
        return

    def _loop():
        while True:
            if not _sched_lock.acquire(blocking=False):  # P24-A : overlap guard — skip si passe en cours
                _log.debug("Sequence scheduler: passe précédente en cours — skip ce tick.")
                time.sleep(interval)
                continue
            db = SessionLocal()
            try:
                process_due_enrollments(db)
                process_due_task_reminders(db)  # P23 : rappels de tâches (même thread, après séquences)
            except Exception as e:  # scheduler ne doit jamais crasher (catch large volontaire)
                _log.exception("Sequence scheduler error: %s", e)
            finally:
                db.close()
                _sched_lock.release()
            time.sleep(interval)

    t = threading.Thread(target=_loop, daemon=True, name="revpulse-seq-scheduler")
    t.start()
    _log.info("Sequence scheduler started (interval=%ss).", interval)
