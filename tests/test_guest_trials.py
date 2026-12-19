"""Kuota publik dengan SQLite terisolasi dan keluaran model tiruan."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from tests.test_text_detection_integrity import TEXT, fixture, valid_result
from tests.test_ocr_routes import accepted as accepted_ocr
from src.core.detection_jobs import DetectionJobs, JobOwner
from src.database.models import Base, GuestTrialAttempt, GuestTrialSession


routes = fixture.api_main.trial_routes
detection = fixture.api_main.detection_routes
SESSION = "/api/v1/trial/session"
ANALYZE = "/api/v1/trial/text"
IMAGE = "/api/v1/trial/image"
DOCUMENT = "/api/v1/trial/document"
EXPLAIN = "/api/v1/trial/explain"


def lime_result(text):
    return {
        "explanation_available": True,
        "teks_dijelaskan": text,
        "tokens": [{"word": "Presiden", "weight": 0.125, "influence": "KE_HOAKS"}],
    }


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
        self.predictor = Mock()
        self.predictor.document_model_identity.return_value = "model-fixture"
        self.predictor.explain_text.return_value = lime_result(TEXT)
        self.predictor.explain_document_segment.return_value = lime_result(TEXT)
        self.enterContext(patch("src.ml.inference.get_predictor", return_value=self.predictor))

    def analyze(self, text=TEXT, *, request_id=None, **extra):
        return self.client.post(ANALYZE, json={"text": text, "request_id": str(request_id or uuid4()), **extra})

    def install_jobs(self):
        jobs = DetectionJobs()
        self.enterContext(patch.object(detection, "_detection_jobs", jobs))
        self.enterContext(patch.object(routes, "SessionLocal", self.db))
        self.addCleanup(jobs._executor.shutdown)
        return jobs

    def wait_for_job(self, path):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            job = response.json()
            if job["status"] in ("completed", "failed"):
                return job
            sleep(0.01)
        self.fail("Pekerjaan uji coba belum selesai.")

    def submit_explanation(self, text, token, *, client=None):
        return (client or self.client).post(EXPLAIN, json={"text": text, "explanation_token": token})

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

    def test_ocr_checks_guest_quota_and_only_analysis_consumes_slot(self):
        file = {"file": ("photo.png", b"photo-fixture", "image/png")}
        with patch.object(detection, "proses_gambar", return_value=accepted_ocr(teks_bersih=TEXT)) as pipeline:
            def body_chunks():
                self.fail("Sesi harus diperiksa sebelum multipart dibaca.")
                yield b""

            no_session = self.client.post(
                IMAGE, headers={"content-type": "multipart/form-data; boundary=test"}, content=body_chunks(),
            )
            self.assertEqual(no_session.status_code, 409)
            self.client.post(SESSION)
            with routes._guest_ocr:
                busy = self.client.post(IMAGE, files=file)
            self.assertEqual(busy.status_code, 503)
            self.assertEqual(busy.json()["detail"]["code"], "GUEST_TRIAL_BUSY")
            bad_mime = {"file": ("photo.gif", b"photo-fixture", "image/gif")}
            self.assertEqual(self.client.post(IMAGE, files=bad_mime).status_code, 400)
            malformed = self.client.post(
                IMAGE, headers={"content-type": "multipart/form-data; boundary=test"}, content=b"malformed",
            )
            self.assertEqual(malformed.status_code, 400)
            with patch.object(detection, "MAX_BYTES", 32):
                for size in (33, 33 + routes.MULTIPART_OVERHEAD):
                    oversized = {"file": ("large.png", b"x" * size, "image/png")}
                    self.assertEqual(self.client.post(IMAGE, files=oversized).status_code, 413)
            pipeline.assert_not_called()

            extracted = self.client.post(IMAGE, files=file)
            self.assertEqual(extracted.status_code, 200, extracted.text)
            self.assertEqual(self.client.post(SESSION).json()["remaining"], 3)
            self.model.assert_not_called()
            image = self.analyze(extracted.json()["data"]["extracted_text"], input_type="IMAGE").json()
            self.assertEqual(image["data"]["input_type"], "IMAGE")
            self.assertEqual(image["quota"]["remaining"], 2)
            self.assertEqual(self.analyze().json()["quota"]["remaining"], 1)
            self.assertEqual(self.analyze().json()["quota"]["remaining"], 0)
            self.assertEqual(self.client.post(IMAGE, files=file).status_code, 429)
            pipeline.assert_called_once_with(b"photo-fixture")

    def test_paged_document_consumes_one_slot_and_replays_only_for_same_guest(self):
        jobs = self.install_jobs()
        self.client.post(SESSION)
        self.analyze()
        self.analyze(input_type="IMAGE")
        payload = {
            "request_id": str(uuid4()),
            "pages": [{"page_number": index, "text": text} for index, text in enumerate([TEXT, None, TEXT], 1)],
        }
        model_started = Event()
        release = Event()

        def score_blocks(blocks):
            model_started.set()
            if not release.wait(5):
                raise TimeoutError("Model fixture belum dilepas.")
            words = len(TEXT.split())
            segments = [
                {
                    "start_char": block["start_char"], "end_char": block["start_char"] + len(TEXT),
                    "start_word": index * words + 1, "end_word": (index + 1) * words,
                    "text": TEXT, "token_count": 40, "status": "ambigu",
                    "label": "PERLU VERIFIKASI (SEED TIDAK SEPAKAT)", "votes_hoax": "1/3", "reason": None,
                    "page_numbers": [number for number, _, _ in block["pages"]],
                    "explanation_token": "unused-test-token", "detection_id": uuid4(),
                }
                for index, block in enumerate(blocks)
            ]
            return segments, "model-fixture", "unanimous"

        with patch.object(detection, "_analyze_document_blocks", side_effect=score_blocks) as compute:
            try:
                receipt = self.client.post(DOCUMENT, json=payload)
                self.assertEqual(receipt.status_code, 202, receipt.text)
                self.assertTrue(model_started.wait(2))
                self.assertEqual(self.client.post(DOCUMENT, json=payload).json(), receipt.json())
                path = f"/api/v1/trial/jobs/{receipt.json()['job_id']}"
                other = TestClient(self.app, base_url="https://testserver")
                self.addCleanup(other.close)
                self.assertEqual(other.get(path).status_code, 409)
                other.post(SESSION)
                self.assertEqual(other.get(path).status_code, 404)
                full = other.post(DOCUMENT, json={**payload, "request_id": str(uuid4())})
                self.assertEqual(full.status_code, 503)
                self.assertEqual(full.json()["detail"]["quota"]["remaining"], 3)
                account_job = jobs.submit(JobOwner(uuid4(), 1), ("document", "fixture"), lambda: None)
                self.assertEqual(account_job.status, "queued")
            finally:
                release.set()

            done = self.wait_for_job(path)
            self.assertEqual(done["status"], "completed")
            self.assertEqual(done["result"]["quota"]["remaining"], 0)
            document = done["result"]["document"]
            self.assertEqual(document["status"], "parsial")
            self.assertEqual(document["missing_pages"], [2])
            self.assertEqual(len(document["segments"]), 2)
            self.assertTrue(all(segment["detection_id"] is None and isinstance(segment["explanation_token"], str)
                                for segment in document["segments"]))
            self.assertEqual(self.client.post(DOCUMENT, json=payload).json(), receipt.json())
            self.assertEqual(self.client.post(DOCUMENT, json={**payload, "request_id": str(uuid4())}).status_code, 429)
            compute.assert_called_once()

        segment = document["segments"][0]
        explanation = self.submit_explanation(segment["text"], segment["explanation_token"])
        self.assertEqual(explanation.status_code, 202, explanation.text)
        explained = self.wait_for_job(f"/api/v1/trial/jobs/{explanation.json()['job_id']}")
        self.assertEqual(explained["status"], "completed")
        self.assertEqual(explained["result"]["explanation"], lime_result(TEXT))
        self.predictor.explain_document_segment.assert_called_once_with(TEXT, 40)
        self.predictor.explain_text.assert_not_called()
        self.assertEqual(self.client.post(SESSION).json()["remaining"], 0)

    def test_document_queue_rejection_and_no_scored_segments_release_slot(self):
        jobs = self.install_jobs()
        self.client.post(SESSION)
        with patch.object(jobs, "submit", side_effect=HTTPException(503, "Antrean penuh.")):
            full = self.client.post(DOCUMENT, json={"request_id": str(uuid4()), "text": TEXT})
        self.assertEqual(full.status_code, 503)
        self.assertEqual(full.json()["detail"]["quota"]["remaining"], 3)

        self.domain.return_value = (False, None, [])
        rejected = self.client.post(DOCUMENT, json={"request_id": str(uuid4()), "text": TEXT})
        self.assertEqual(rejected.status_code, 202, rejected.text)
        result = self.wait_for_job(f"/api/v1/trial/jobs/{rejected.json()['job_id']}")["result"]
        self.assertEqual(result["document"]["status"], "ditolak")
        self.assertEqual(result["quota"]["remaining"], 3)

        self.domain.return_value = (True, "kebijakan", [])
        with patch.object(detection, "_analyze_document_blocks", side_effect=RuntimeError("private test")):
            receipt = self.client.post(DOCUMENT, json={"request_id": str(uuid4()), "text": TEXT})
            failed = self.wait_for_job(f"/api/v1/trial/jobs/{receipt.json()['job_id']}")
        self.assertEqual(failed["status"], "failed")
        self.assertIsNone(failed["result"])
        self.assertNotIn("private test", failed["message"])
        self.assertEqual(self.client.post(SESSION).json()["remaining"], 3)

    def test_claim_lime_uses_original_text_and_reuses_job_after_quota_exhausted(self):
        self.install_jobs()
        self.client.post(SESSION)
        self.analyze()
        self.analyze()
        prepared = TEXT.lower()
        self.model.return_value = {**valid_result(1), "teks_dinilai": prepared}
        self.predictor.explain_text.return_value = lime_result(prepared)
        image = self.analyze(input_type="IMAGE").json()
        self.assertEqual(image["quota"]["remaining"], 0)
        claim = image["data"]
        self.assertIsNone(claim["explanation"])
        self.assertIsInstance(claim["explanation_token"], str)

        response = self.submit_explanation(claim["input_text"], claim["explanation_token"])
        self.assertEqual(response.status_code, 202, response.text)
        explained = self.wait_for_job(f"/api/v1/trial/jobs/{response.json()['job_id']}")
        self.assertEqual(explained["status"], "completed")
        self.assertEqual(explained["result"]["explanation"], lime_result(prepared))
        self.assertEqual(self.submit_explanation(TEXT, claim["explanation_token"]).json(), response.json())
        self.predictor.explain_text.assert_called_once_with(TEXT)
        self.assertEqual(self.client.post(SESSION).json()["remaining"], 0)

    def test_guest_lime_rejects_wrong_owner_text_signature_expiry_and_model(self):
        self.install_jobs()
        self.client.post(SESSION)
        token = self.analyze().json()["data"]["explanation_token"]
        header, payload, signature = token.split(".")
        invalid_signature = ("B" if signature.startswith("A") else "A") + signature[1:]
        self.assertEqual(self.submit_explanation(TEXT, f"{header}.{payload}.{invalid_signature}").status_code, 404)
        self.assertEqual(self.submit_explanation(TEXT.lower(), token).status_code, 404)
        other = TestClient(self.app, base_url="https://testserver")
        self.addCleanup(other.close)
        other.post(SESSION)
        self.assertEqual(self.submit_explanation(TEXT, token, client=other).status_code, 404)

        with patch.object(routes.trial_explanations, "_TTL", -timedelta(minutes=1)):
            expired = self.analyze().json()["data"]["explanation_token"]
        self.assertEqual(self.submit_explanation(TEXT, expired).status_code, 409)
        self.predictor.document_model_identity.return_value = "model-changed"
        self.assertEqual(self.submit_explanation(TEXT, token).status_code, 409)
        self.predictor.document_model_identity.return_value = None
        self.assertIsNone(self.analyze().json()["data"]["explanation_token"])
        self.predictor.explain_text.assert_not_called()

    def test_claim_lime_rejects_explanation_for_another_preprocessed_input(self):
        self.install_jobs()
        self.client.post(SESSION)
        claim = self.analyze().json()["data"]
        self.predictor.explain_text.return_value = lime_result(TEXT.lower())
        response = self.submit_explanation(claim["input_text"], claim["explanation_token"])
        self.assertEqual(response.status_code, 202)
        failed = self.wait_for_job(f"/api/v1/trial/jobs/{response.json()['job_id']}")
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_status"], 502)
        self.assertIsNone(failed["result"])
        self.assertEqual(self.client.post(SESSION).json()["remaining"], 2)
