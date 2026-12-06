"""Désinscription signée depuis un e-mail et blocage des relances suivantes."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app import mailer, models
from app.config import settings
from app.routers import notifications


class UnsubscribeFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine(f"sqlite:///{self.tmp.name}/unsubscribe.db")
        self.addCleanup(self.engine.dispose)
        models.Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.addCleanup(self.db.close)
        self.old_base_url = settings.app_base_url
        settings.app_base_url = "https://crm.dsig.example"
        self.addCleanup(setattr, settings, "app_base_url", self.old_base_url)
        self.db.add(models.User(id="owner", email="owner@example.test", name="Owner", password_hash="fixture"))
        self.db.flush()
        self.db.add(models.Tenant(id="tenant", name="DSIG Test", owner_id="owner"))
        self.db.flush()
        self.db.add_all(
            [
                models.Contact(
                    id="contact",
                    tenant_id="tenant",
                    first_name="Aminata",
                    last_name="Camara",
                    email="aminata@example.test",
                ),
                models.EmailSequence(id="sequence", tenant_id="tenant", name="Prospection", status="active"),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                models.SequenceStep(sequence_id="sequence", step_order=1, template_id="intro"),
                models.SequenceEnrollment(
                    id="enrollment",
                    sequence_id="sequence",
                    contact_id="contact",
                    status="active",
                ),
            ]
        )
        self.db.commit()

    def test_unsubscribe_link_is_signed_idempotent_and_blocks_next_send(self):
        contact = self.db.get(models.Contact, "contact")
        with patch.object(notifications, "send_email", return_value=(True, "accepted")) as smtp:
            first = notifications.send_email_to_contact(
                self.db,
                "tenant",
                contact,
                "intro",
                actor_user_id="owner",
                actor_name="DSIG",
                tenant_name="DSIG Test",
            )
            self.assertEqual(first.status, "dry_run")
            unsubscribe_url = smtp.call_args.kwargs["unsubscribe_url"]
            self.assertTrue(unsubscribe_url.startswith("https://crm.dsig.example/api/unsubscribe?token="))
            notification = self.db.get(models.Notification, first.notification_id)
            self.assertIn("Se désinscrire", notification.body_text)
            self.assertIn("Se désinscrire", notification.body_html)

            token = parse_qs(urlparse(unsubscribe_url).query)["token"][0]
            response = notifications.unsubscribe_email(token, self.db)
            self.assertEqual(response.status_code, 200)
            self.assertIn("Désinscription confirmée".encode(), response.body)
            self.assertEqual(notifications.unsubscribe_email(token, self.db).status_code, 200)

            self.db.expire_all()
            suppression = self.db.query(models.SuppressionList).filter_by(tenant_id="tenant").one()
            self.assertEqual(suppression.reason, "unsubscribe")
            self.assertEqual(suppression.source, "unsubscribe_link")
            self.assertEqual(self.db.get(models.SequenceEnrollment, "enrollment").status, "paused")

            second = notifications.send_email_to_contact(
                self.db,
                "tenant",
                contact,
                "follow_up",
                actor_user_id="owner",
                actor_name="DSIG",
                tenant_name="DSIG Test",
            )
            self.assertEqual(second.status, "skipped")
            smtp.assert_called_once()

    def test_tampered_token_is_rejected(self):
        token = parse_qs(urlparse(notifications._unsubscribe_url("tenant", self.db.get(models.Contact, "contact"))).query)[
            "token"
        ][0]
        response = notifications.unsubscribe_email(token + "tampered", self.db)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.db.query(models.SuppressionList).count(), 0)

    def test_mailer_adds_one_click_unsubscribe_headers(self):
        url = "https://crm.dsig.example/api/unsubscribe?token=signed"
        with patch.object(mailer, "_smtp_send", return_value=(True, "accepted")) as smtp_send:
            mailer.send_email(
                "aminata@example.test",
                "Sujet",
                "Texte",
                "<p>Texte</p>",
                unsubscribe_url=url,
            )
        message = smtp_send.call_args.args[0]
        self.assertEqual(message["List-Unsubscribe"], f"<{url}>")
        self.assertEqual(message["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")


if __name__ == "__main__":
    unittest.main()
