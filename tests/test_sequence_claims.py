"""Regression tests for durable sequence claims on SQLite and PostgreSQL."""
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app import models
from app.services import sequences
from test_sequence_recovery import SequenceRecoveryTest  # noqa: F401


class SequenceClaimsTest(unittest.TestCase):
    def setUp(self):
        postgres_url = os.getenv("SEQUENCE_TEST_POSTGRES_URL")
        if postgres_url:
            schema = f"sequence_test_{uuid4().hex}"
            self.engine = create_engine(postgres_url, connect_args={"options": f"-c search_path={schema}"})

            def drop_schema():
                with self.engine.begin() as conn:
                    conn.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))

            self.addCleanup(self.engine.dispose)
            self.addCleanup(drop_schema)
            with self.engine.begin() as conn:
                conn.execute(text(f"CREATE SCHEMA {schema}"))
        else:
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            self.engine = create_engine(f"sqlite:///{tmp.name}/sequences.db")
            self.addCleanup(self.engine.dispose)
        models.Base.metadata.create_all(self.engine)
        with Session(self.engine) as db:
            db.add(models.User(id="owner", email="owner@example.test", name="Owner", password_hash="fixture"))
            db.flush()
            db.add(models.Tenant(id="tenant", name="Test", owner_id="owner"))
            db.flush()
            db.add_all([
                models.Contact(id="contact", tenant_id="tenant", email="prospect@example.test"),
                models.EmailSequence(id="seq", tenant_id="tenant", name="Test", status="active"),
            ])
            db.flush()
            db.add_all([
                models.SequenceEnrollment(id="enr", sequence_id="seq", contact_id="contact"),
                models.SequenceStep(sequence_id="seq", step_order=1, template_id="intro"),
            ])
            db.commit()

    def process_manual(self):
        with Session(self.engine) as db:
            return sequences.process_sequence(db, "seq", "tenant")

    def test_concurrent_manual_trigger_during_send(self):
        def accept_and_check(*args, **kwargs):
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertEqual(pool.submit(self.process_manual).result(timeout=10)["processed"], 0)
            return True, "Accepted by test SMTP"

        with (
            patch("app.routers.notifications.send_email", side_effect=accept_and_check) as send,
            Session(self.engine) as db,
        ):
            self.assertEqual(sequences.process_due_enrollments(db)["completed"], 1)
        send.assert_called_once()

    def test_restart_after_acceptance_before_saving_progress(self):
        with (
            patch("app.routers.notifications.send_email", return_value=(True, "Accepted by test SMTP")) as send,
            patch.object(sequences, "emit_event", side_effect=RuntimeError("interruption after acceptance")),
        ):
            with self.assertRaisesRegex(RuntimeError, "interruption after acceptance"):
                self.process_manual()
            self.assertEqual(self.process_manual()["processed"], 0)
            with Session(self.engine) as db:
                self.assertEqual(sequences.process_due_enrollments(db)["processed"], 0)
                enrollment = db.get(models.SequenceEnrollment, "enr")
                self.assertEqual(enrollment.status, "processing")
                self.assertEqual(enrollment.current_step_order, 1)
                self.assertTrue(enrollment.error_detail)
        send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
