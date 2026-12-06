"""Notifications & e-mails de prospection (P13). Pont P12 (contacts syncés) → outreach e-mail.

Routes (préfixe /api, toutes scopées par tenant via get_tenant) :
  GET  /tenants/{tid}/notifications/templates         → liste les templates (tout membre)
  POST /tenants/{tid}/crm/contacts/{ctid}/email       → envoie un e-mail templated au contact (RBAC crm.manage)
  GET  /tenants/{tid}/notifications                   → liste paginée (filtre type/status)
  GET  /tenants/{tid}/notifications/feed              → feed in-app non lus (cloche dashboard, tout membre)
  POST /tenants/{tid}/notifications/{nid}/read        → marque comme lu (idempotent)

RGPD : skip si l'email du contact est dans SuppressionList (désinscription respectée).
Skip aussi les emails placeholders (@linkedin.sync — pas un email réel, sync P12 sans email).
Audit : chaque envoi tracé (action crm.email_contact). SMTP via mailer.send_email (dry-run si
smtp_enabled=false → statut dry_run). Multi-tenant strict (filtrage tenant_id partout).
"""

import html
import logging
from datetime import datetime, timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import HTMLResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models, schemas, security
from ..audit import log_audit
from ..config import settings
from ..database import get_db
from ..deps import get_tenant, require_permission
from ..mailer import send_email
from ..pagination import Page, page_dep, set_total
from ..services import templates
from ..services.consent import has_active_consent
from ..services.webhooks import emit_event

router = APIRouter(prefix="/api", tags=["notifications"])
_log = logging.getLogger("revpulse.notifications")

# Emails synthétiques (sync LinkedIn P12 sans email réel) — pas un destinataire valide.
_PLACEHOLDER_DOMAINS = ("@linkedin.sync", "@local.revpulse.io")
_UNSUBSCRIBE_PURPOSE = "email_unsubscribe"


def _is_placeholder_email(email: str) -> bool:
    e = (email or "").strip().lower()
    return any(e.endswith(d) for d in _PLACEHOLDER_DOMAINS)


def _unsubscribe_url(tenant_id: str, contact: models.Contact) -> str:
    token = security.jwt.encode(
        {
            "purpose": _UNSUBSCRIBE_PURPOSE,
            "tid": tenant_id,
            "ctid": contact.id,
            "email": (contact.email or "").strip().lower(),
            "exp": datetime.utcnow() + timedelta(days=3650),
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algo,
    )
    return f"{settings.app_base_url.rstrip('/')}/api/unsubscribe?{urlencode({'token': token})}"


def _unsubscribe_response(title: str, message: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><html lang='fr'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)}</title></head>"
        "<body style='margin:0;background:#f5f3ff;font-family:Arial,sans-serif;color:#24163b'>"
        "<main style='max-width:560px;margin:12vh auto;padding:32px;background:#fff;"
        "border-radius:16px;box-shadow:0 12px 40px rgba(58,28,92,.12)'>"
        f"<h1 style='font-size:24px'>{html.escape(title)}</h1>"
        f"<p style='line-height:1.6'>{html.escape(message)}</p>"
        "</main></body></html>",
        status_code=status_code,
    )


@router.get("/unsubscribe", response_class=HTMLResponse)
@router.post("/unsubscribe", response_class=HTMLResponse)
def unsubscribe_email(token: str, db: Session = Depends(get_db)):
    """Désinscription publique signée, idempotente et compatible one-click."""
    try:
        claims = security.jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algo])
    except security.jwt.PyJWTError:
        return _unsubscribe_response("Lien invalide", "Ce lien de désinscription est invalide ou expiré.", 400)
    tenant_id = claims.get("tid")
    contact_id = claims.get("ctid")
    email = str(claims.get("email") or "").strip().lower()
    if claims.get("purpose") != _UNSUBSCRIBE_PURPOSE or not tenant_id or not contact_id or not email:
        return _unsubscribe_response("Lien invalide", "Ce lien de désinscription est incomplet.", 400)
    tenant = db.get(models.Tenant, tenant_id)
    contact = db.query(models.Contact).filter_by(id=contact_id, tenant_id=tenant_id, email=email).first()
    if tenant is None or contact is None:
        return _unsubscribe_response("Lien invalide", "Ce lien ne correspond plus à un destinataire actif.", 400)

    suppression = db.query(models.SuppressionList).filter_by(tenant_id=tenant_id, email=email).first()
    if suppression is None:
        suppression = models.SuppressionList(
            tenant_id=tenant_id,
            email=email,
            reason="unsubscribe",
            source="unsubscribe_link",
        )
        try:
            with db.begin_nested():
                db.add(suppression)
                db.flush()
        except IntegrityError:
            suppression = db.query(models.SuppressionList).filter_by(tenant_id=tenant_id, email=email).one()
    else:
        suppression.reason = "unsubscribe"
        suppression.source = "unsubscribe_link"
    paused = (
        db.query(models.SequenceEnrollment)
        .filter_by(contact_id=contact_id, status="active")
        .update(
            {"status": "paused", "error_detail": "Désinscription demandée depuis un e-mail."},
            synchronize_session=False,
        )
    )
    log_audit(
        db,
        tenant_id=tenant_id,
        actor_user_id=None,
        actor_name="Destinataire",
        action="crm.suppression.unsubscribe_link",
        target_type="suppression",
        target_id=suppression.id,
        detail={"contact_id": contact_id, "paused_enrollments": paused},
    )
    db.commit()
    return _unsubscribe_response(
        "Désinscription confirmée",
        f"L'adresse {email} ne recevra plus les messages de prospection de {tenant.name}.",
    )


@router.get("/tenants/{tid}/notifications/templates", response_model=list[schemas.TemplateInfo])
def list_templates_endpoint(tid: str, _t: models.Tenant = Depends(get_tenant)):
    """Liste les templates d'e-mail de prospection disponibles (P13)."""
    return [schemas.TemplateInfo(**t) for t in templates.list_templates()]


def send_email_to_contact(
    db: Session,
    tenant_id: str,
    contact: models.Contact,
    template_id: str,
    actor_user_id: str | None,
    actor_name: str,
    tenant_name: str,
    custom_message: str = "",
) -> schemas.EmailSendResult:
    """Envoie un e-mail templated à un contact CRM (helper P13/P15 — réutilisé par l'endpoint
    email_contact ET par le scheduler de séquences P15). Ne lève PAS d'HTTPException (le scheduler
    n'a pas de contexte HTTP) ; l'endpoint traduit les cas d'erreur (contact/template) en HTTP.

    RGPD : skip si email en suppression list OU placeholder (@linkedin.sync). Crée une Notification
    (log durable) + SMTP (dry-run si smtp_enabled=false). Audit crm.email_contact.
    Retourne EmailSendResult (status: sent|dry_run|failed|skipped)."""
    tid = tenant_id
    ctid = contact.id
    email = (contact.email or "").strip().lower()

    # RGPD : désinscription respectée (SuppressionList).
    if email and db.query(models.SuppressionList).filter_by(tenant_id=tid, email=email).first():
        notif = models.Notification(
            tenant_id=tid,
            user_id=actor_user_id,
            type="email",
            channel="email",
            recipient_email=email,
            recipient_contact_id=ctid,
            subject=f"[SKIPPED-RGPD] {template_id}",
            body_text="Désinscription RGPD — envoi bloqué.",
            template_id=template_id,
            status="failed",
            error_detail="Email en suppression list (RGPD) — envoi bloqué.",
        )
        db.add(notif)
        db.commit()
        db.refresh(notif)
        log_audit(
            db,
            tenant_id=tid,
            actor_user_id=actor_user_id,
            actor_name=actor_name,
            action="crm.email_contact",
            target_type="contact",
            target_id=ctid,
            detail={"template": template_id, "status": "skipped_rgpd", "email": email},
        )
        db.commit()
        return schemas.EmailSendResult(
            notification_id=notif.id,
            status="skipped",
            email_sent=False,
            detail="Email en suppression list (RGPD) — envoi bloqué.",
        )

    # P65 (P0-G1) — GDPR Art. 7.3 : consent marketing effectif. Si l'owner du contact a retiré son
    # consent marketing, l'envoi est BLOQUÉ (retrait arrête le traitement). Avant P65, withdrawn_at était
    # posé mais jamais lu → fausse conformité CNIL. has_active_consent = False si retrait enregistré.
    if contact.owner_id and not has_active_consent(db, tid, contact.owner_id, "marketing"):
        notif = models.Notification(
            tenant_id=tid,
            user_id=actor_user_id,
            type="email",
            channel="email",
            recipient_email=email,
            recipient_contact_id=ctid,
            subject=f"[SKIPPED-CONSENT] {template_id}",
            body_text="Consent marketing retiré (Art. 7.3) — envoi bloqué.",
            template_id=template_id,
            status="failed",
            error_detail="Owner du contact a retiré son consent marketing (Art. 7.3) — envoi bloqué.",
        )
        db.add(notif)
        db.commit()
        db.refresh(notif)
        log_audit(
            db,
            tenant_id=tid,
            actor_user_id=actor_user_id,
            actor_name=actor_name,
            action="crm.email_contact",
            target_type="contact",
            target_id=ctid,
            detail={"template": template_id, "status": "skipped_consent", "owner_id": contact.owner_id},
        )
        db.commit()
        return schemas.EmailSendResult(
            notification_id=notif.id,
            status="skipped",
            email_sent=False,
            detail="Consent marketing retiré (Art. 7.3) — envoi bloqué.",
        )

    # Placeholder (sync LinkedIn sans email réel) → skip (pas un destinataire valide).
    if not email or _is_placeholder_email(email):
        notif = models.Notification(
            tenant_id=tid,
            user_id=actor_user_id,
            type="email",
            channel="email",
            recipient_email=email,
            recipient_contact_id=ctid,
            subject=f"[SKIPPED-NO-EMAIL] {template_id}",
            body_text="Pas d'email réel (placeholder sync LinkedIn) — envoi impossible.",
            template_id=template_id,
            status="failed",
            error_detail="Email placeholder (@linkedin.sync) ou absent — pas un destinataire réel.",
        )
        db.add(notif)
        db.commit()
        db.refresh(notif)
        return schemas.EmailSendResult(
            notification_id=notif.id,
            status="skipped",
            email_sent=False,
            detail="Le contact n'a pas d'email réel (sync LinkedIn sans email exposé).",
        )

    # Rendu du template (KeyError → result failed ; l'endpoint traduira en 400).
    company_name = ""
    if getattr(contact, "company_id", None):
        comp = db.query(models.Company).filter_by(tenant_id=tid, id=contact.company_id).first()
        company_name = comp.name if comp else ""
    try:
        unsubscribe_url = _unsubscribe_url(tid, contact)
        subject, body_text, body_html = templates.render(
            template_id,
            contact_name=f"{contact.first_name} {contact.last_name}".strip(),
            company=company_name,
            tenant_name=tenant_name,
            sender_name=actor_name,
            topic=contact.title or "",
            custom_message=custom_message,
            unsubscribe_url=unsubscribe_url,
        )
    except KeyError:
        return schemas.EmailSendResult(
            notification_id=None,
            status="failed",
            email_sent=False,
            detail=f"Template inconnu : {template_id}. Disponibles : cold_outreach, follow_up, intro, re_engagement.",
        )

    # Envoi SMTP (dry-run si smtp_enabled=false).
    ok, detail = send_email(
        email,
        subject,
        body_text,
        body_html,
        from_name=actor_name,
        unsubscribe_url=unsubscribe_url,
    )
    notif_status = "sent" if (ok and settings.smtp_enabled) else ("dry_run" if ok else "failed")
    notif = models.Notification(
        tenant_id=tid,
        user_id=actor_user_id,
        type="email",
        channel="email",
        recipient_email=email,
        recipient_contact_id=ctid,
        subject=subject,
        body_text=body_text,
        body_html=body_html,
        template_id=template_id,
        status=notif_status,
        sent_at=datetime.utcnow() if ok else None,
        error_detail=None if ok else detail,
    )
    db.add(notif)
    db.commit()
    db.refresh(notif)
    # P17 : recompute le score du contact (l'engagement a changé — un e-mail de plus envoyé).
    from .crm import _score_contact

    contact = db.query(models.Contact).filter_by(id=ctid, tenant_id=tid).first()
    if contact:
        _score_contact(db, contact)
        db.commit()
    log_audit(
        db,
        tenant_id=tid,
        actor_user_id=actor_user_id,
        actor_name=actor_name,
        action="crm.email_contact",
        target_type="contact",
        target_id=ctid,
        detail={"template": template_id, "status": notif_status, "email": email},
    )
    if ok:  # email réellement envoyé (sent ou dry_run) → emit webhook email.sent
        emit_event(
            db,
            tenant_id=tid,
            event="email.sent",
            payload={
                "notification_id": notif.id,
                "tenant_id": tid,
                "contact_id": ctid,
                "template": template_id,
                "status": notif_status,
                "email": email,
                "subject": subject,
            },
        )
    db.commit()
    return schemas.EmailSendResult(
        notification_id=notif.id,
        status=notif_status,
        email_sent=ok,
        detail=detail if not ok else f"E-mail {'envoyé' if settings.smtp_enabled else 'simulé (dry-run)'} → {email}.",
    )


@router.post("/tenants/{tid}/crm/contacts/{ctid}/email", response_model=schemas.EmailSendResult)
def email_contact(
    tid: str,
    ctid: str,
    payload: schemas.EmailSendRequest,
    db: Session = Depends(get_db),
    _t: models.Tenant = Depends(get_tenant),
    membership=Depends(require_permission("crm.manage")),
):
    """Envoie un e-mail templated à un contact CRM (P13). Délègue à send_email_to_contact
    (helper réutilisé par le scheduler de séquences P15). Traduit les erreurs en HTTP
    (404 contact introuvable, 400 template inconnu)."""
    contact = db.query(models.Contact).filter_by(tenant_id=tid, id=ctid).first()
    if not contact:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Contact introuvable.")
    result = send_email_to_contact(
        db, tid, contact, payload.template, membership.user_id, membership.name, _t.name, payload.custom_message
    )
    if result.status == "failed" and (result.detail or "").startswith("Template inconnu"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, result.detail) from None
    return result


@router.get("/tenants/{tid}/notifications", response_model=list[schemas.NotificationOut])
def list_notifications(
    tid: str,
    response: Response,
    page: Page = Depends(page_dep),
    ntype: str | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    db: Session = Depends(get_db),
    _t: models.Tenant = Depends(get_tenant),
):
    """Liste paginée des notifications (filtre type/status). Tri desc sur created_at."""
    q = db.query(models.Notification).filter_by(tenant_id=tid)
    if ntype:
        q = q.filter(models.Notification.type == ntype)
    if status_filter:
        q = q.filter(models.Notification.status == status_filter)
    q = q.order_by(models.Notification.created_at.desc())
    set_total(response, q.count())
    return q.offset(page.skip).limit(page.limit).all()


@router.get("/tenants/{tid}/notifications/feed", response_model=list[schemas.NotificationOut])
def notifications_feed(tid: str, db: Session = Depends(get_db), _t: models.Tenant = Depends(get_tenant)):
    """Feed in-app : notifications non lues (read_at IS NULL) pour la cloche dashboard.
    Limite 20 (plus récentes d'abord). Marquées lues via POST /notifications/{nid}/read."""
    return (
        db.query(models.Notification)
        .filter_by(tenant_id=tid, read_at=None)
        .order_by(models.Notification.created_at.desc())
        .limit(20)
        .all()
    )


@router.post("/tenants/{tid}/notifications/{nid}/read", response_model=schemas.NotificationOut)
def mark_notification_read(tid: str, nid: str, db: Session = Depends(get_db), _t: models.Tenant = Depends(get_tenant)):
    """Marque une notification comme lue (in-app feed). Idempotente (read_at déjà set → no-op)."""
    n = db.query(models.Notification).filter_by(tenant_id=tid, id=nid).first()
    if not n:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Notification introuvable.")
    if n.read_at is None:
        n.read_at = datetime.utcnow()
        db.commit()
        db.refresh(n)
    return n
