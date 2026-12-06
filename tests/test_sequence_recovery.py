"""Décisions auditées sur une étape dont la livraison est incertaine."""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app import models, schemas
from app.routers.sequences import resolve_processing_enrollment


class SequenceRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.engine = create_engine(f"sqlite:///{self.tmp.name}/recovery.db")
        self.addCleanup(self.engine.dispose)
        models.Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.addCleanup(self.db.close)
        self.member = SimpleNamespace(user_id="owner", name="Owner")
        self.db.add(models.User(id="owner", email="owner@example.test", name="Owner", password_hash="fixture"))
        self.db.flush()
        self.tenant = models.Tenant(id="tenant", name="Test", owner_id="owner")
        self.db.add(self.tenant)
        self.db.flush()
        self.db.add_all(
            [
                models.Contact(id="contact", tenant_id="tenant", email="prospect@example.test"),
                models.EmailSequence(id="sequence", tenant_id="tenant", name="Test", status="active"),
            ]
        )
        self.db.flush()
        self.db.add_all(
            [
                models.SequenceStep(sequence_id="sequence", step_order=1, template_id="intro"),
                models.SequenceStep(sequence_id="sequence", step_order=2, template_id="follow_up", delay_days=2),
                models.SequenceEnrollment(
                    id="enrollment",
                    sequence_id="sequence",
                    contact_id="contact",
                    current_step_order=1,
                    status="processing",
                    error_detail="Vérifier la livraison avant toute reprise.",
                ),
            ]
        )
        self.db.commit()

    def resolve(self, action: str, note: str = ""):
        return resolve_processing_enrollment(
            "tenant",
            "sequence",
            "enrollment",
            schemas.SequenceRecoveryRequest(action=action, note=note),
            self.db,
            self.tenant,
            self.member,
        )

    def reset_processing(self):
        enrollment = self.db.get(models.SequenceEnrollment, "enrollment")
        enrollment.status = "processing"
        enrollment.current_step_order = 1
        enrollment.completed_at = None
        self.db.commit()

    def test_mark_delivered_advances_without_resending(self):
        result = self.resolve("mark_delivered")
        self.assertEqual(result.status, "active")
        self.assertEqual(result.current_step_order, 2)
        audit = self.db.query(models.AuditLog).filter_by(action="crm.sequence_delivery.resolve").one()
        self.assertEqual(audit.detail["decision"], "mark_delivered")
        delivery = self.db.query(models.WebhookDelivery).filter_by(event="sequence.step_completed").all()
        self.assertEqual(delivery, [])

    def test_retry_and_pause_require_processing_state(self):
        result = self.resolve("retry_after_review")
        self.assertEqual(result.status, "active")
        self.assertEqual(result.current_step_order, 1)
        with self.assertRaises(HTTPException) as conflict:
            self.resolve("pause")
        self.assertEqual(conflict.exception.status_code, 409)
        self.reset_processing()
        paused = self.resolve("pause", "Confirmation fournisseur indisponible")
        self.assertEqual(paused.status, "paused")
        self.assertIn("fournisseur", paused.error_detail)


if __name__ == "__main__":
    unittest.main()
