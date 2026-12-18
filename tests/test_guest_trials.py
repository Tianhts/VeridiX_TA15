"""Kuota publik dengan SQLite terisolasi dan keluaran model tiruan."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from tests.test_text_detection_integrity import TEXT, fixture, valid_result
from src.database.models import Base, GuestTrialAttempt, GuestTrialSession


routes = fixture.api_main.trial_routes
detection = fixture.api_main.detection_routes
SESSION = "/api/v1/trial/session"
ANALYZE = "/api/v1/trial/text"


class TestGuestTrials(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        engine = create_engine(f"sqlite:///{Path(directory, 'trials.db').as_posix()}")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine, tables=[GuestTrialSession.__table__, GuestTrialAttempt.__table__])
        self.db = sessionmaker(engine)

        def provide_db():
            with self.db() as session:
                yield session

        self.app = fixture.api_main.app
        self.enterContext(patch.dict(self.app.dependency_overrides, {routes.get_db: provide_db}, clear=True))
        self.enterContext(patch.object(routes.settings, "COOKIE_SECURE", True))
        self.enterContext(patch.object(routes.settings, "COOKIE_SAMESITE", "lax"))
        # Tanpa lifespan, sehingga startup, seeding, dan database aplikasi tidak dipakai.
        self.client = TestClient(self.app, base_url="https://testserver", raise_server_exceptions=False)
        self.addCleanup(self.client.close)
        self.domain = self.enterContext(patch.object(
            detection, "check_political_domain", return_value=(True, "kebijakan", []),
        ))
        self.model = self.enterContext(patch.object(detection, "_classify_without_lime", return_value=valid_result(1)))

    def analyze(self, text=TEXT, *, request_id=None):
        return self.client.post(ANALYZE, json={"text": text, "request_id": str(request_id or uuid4())})

    def test_three_analyses_keep_cookie_and_reject_fourth_before_inference(self):
        self.assertEqual(self.analyze().json()["detail"]["code"], "GUEST_TRIAL_SESSION_REQUIRED")
        session = self.client.post(SESSION)
        self.assertEqual(session.json(), {"limit": 3, "remaining": 3})
        cookie = session.headers["set-cookie"].lower()
        for attribute in ("httponly", "secure", "max-age=2592000", "path=/api/v1/trial", "samesite=lax"):
            self.assertIn(attribute, cookie)

        for remaining in (2, 1, 0):
            response = self.analyze()
            self.assertEqual(response.status_code, 200, response.text)
            payload = response.json()
            self.assertEqual(payload["quota"]["remaining"], remaining)
            self.assertEqual(payload["data"]["process_status"], "ambigu")
            self.assertIn("trial_id", payload["data"])
            self.assertNotIn("id", payload["data"])
            reloaded = self.client.post(SESSION)
            self.assertEqual(reloaded.json()["remaining"], remaining)
            self.assertNotIn("set-cookie", reloaded.headers)

        exhausted = self.analyze()
        self.assertEqual(exhausted.status_code, 429)
        self.assertEqual(exhausted.json()["detail"]["code"], "GUEST_QUOTA_EXHAUSTED")
        self.assertEqual(self.model.call_count, 3)
        self.assertEqual(self.client.post("/api/v1/detect/text", json={"text": TEXT}).status_code, 401)
        with self.db() as db:
            saved = db.scalars(select(GuestTrialAttempt)).all()
            self.assertEqual([attempt.status for attempt in saved], ["completed"] * 3)
            self.assertNotEqual(db.scalars(select(GuestTrialSession)).one().credential_hash,
                                self.client.cookies[routes.COOKIE_NAME])

    def test_rejected_or_failed_analysis_refunds_quota_and_duplicate_is_not_scored(self):
        self.client.post(SESSION)
        self.assertEqual(self.analyze("pemilu " * 61).status_code, 400)
        self.domain.return_value = (False, None, [])
        self.assertEqual(self.analyze().status_code, 400)
        self.model.assert_not_called()
        self.domain.return_value = (True, "kebijakan", [])

        self.model.side_effect = RuntimeError("private test marker")
        failed = self.analyze()
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(failed.json()["detail"]["quota"]["remaining"], 3)
        self.assertNotIn("private test marker", failed.text)
        self.model.side_effect = None
        self.model.return_value = {
            "success": False, "status": "ditolak", "label": "TIDAK DAPAT DINILAI",
            "reason": "Isi tidak memenuhi kelayakan.", "latency_seconds": 0.01,
        }
        rejected = self.analyze()
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(rejected.json()["status"], "rejected")
        self.assertEqual(rejected.json()["quota"]["remaining"], 3)

        self.model.return_value = valid_result()
        request_id = uuid4()
        self.assertEqual(self.analyze(request_id=request_id).json()["quota"]["remaining"], 2)
        duplicate = self.analyze(request_id=request_id)
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.json()["detail"]["code"], "GUEST_TRIAL_ALREADY_PROCESSED")
        self.assertEqual(duplicate.json()["detail"]["quota"]["remaining"], 2)
        self.assertEqual(self.model.call_count, 3)

    def test_concurrency_cannot_reserve_fourth_slot_and_expired_reservation_cannot_finish(self):
        self.client.post(SESSION)
        token = self.client.cookies[routes.COOKIE_NAME]

        def reserve(_):
            with self.db() as db:
                try:
                    return routes.GuestTrialService(db).reserve(token, uuid4())
                except HTTPException as error:
                    self.assertEqual(error.detail["code"], "GUEST_TRIAL_PENDING")
                    return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            reserved = [reservation for reservation in pool.map(reserve, range(6)) if reservation is not None]
        self.assertEqual(len(reserved), 3)
        expired = reserved[0]
        with self.db.begin() as db:
            db.get(GuestTrialAttempt, expired.id).created_at = (
                datetime.now(timezone.utc) - routes.PENDING_TTL - timedelta(seconds=1)
            )
        self.assertEqual(self.analyze().json()["quota"]["remaining"], 2)
        with self.db() as db, self.assertRaises(HTTPException) as late:
            routes.GuestTrialService(db).finish(expired, completed=True)
        self.assertEqual(late.exception.status_code, 409)

    def test_busy_service_releases_slot_for_a_new_request(self):
        self.client.post(SESSION)
        with routes._guest_inference:
            busy = self.analyze()
        self.assertEqual(busy.status_code, 503)
        self.assertEqual(busy.json()["detail"]["code"], "GUEST_TRIAL_BUSY")
        self.assertEqual(busy.json()["detail"]["quota"]["remaining"], 3)
        self.model.assert_not_called()
        self.assertEqual(self.analyze().json()["quota"]["remaining"], 2)
