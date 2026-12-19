from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from sqlalchemy import create_engine

from tests import test_auth_roles as auth_fixture
from src.api.routes import detection_routes, feedback_routes
from src.core.detection_jobs import DetectionJobs
from src.database.models import PredictionLog, User, UserFeedback


def mock_classify_result(text):
    """Menirukan keluaran model inferensi yang valid dengan konsensus."""
    return {
        "success": True,
        "status": "dinilai",
        "label": "TIDAK BERPOLA HOAKS",
        "votes_hoax": "0/3",
        "agreement_ratio": 1.0,
        "decision_rule": "unanimous",
        "seed_decisions": {42: 0, 123: 0, 999: 0},
        "sub_topik": "Kebijakan & Bansos",
        "istilah": ["bansos", "pemerintah"],
        "teks_dinilai": text,
        "terpotong": False,
        "flags": [],
        "latency_seconds": 0.185,
        "narrative_text": "Pernyataan resmi pemerintah mengenai alokasi anggaran.",
    }


def mock_image_segments(blocks):
    start_word = 1
    segments = []
    for block, decision in zip(blocks, (
        ("dinilai", "BERPOLA HOAKS", "3/3"),
        ("ambigu", "PERLU VERIFIKASI (SEED TIDAK SEPAKAT)", "2/3"),
    ), strict=True):
        status, label, votes = decision
        text = block["text"]
        word_count = len(text.split())
        segments.append({
            "start_char": block["start_char"],
            "end_char": block["start_char"] + len(text),
            "start_word": start_word,
            "end_word": start_word + word_count - 1,
            "text": text,
            "token_count": word_count + 2,
            "status": status,
            "label": label,
            "votes_hoax": votes,
            "reason": None,
            "page_numbers": [page for page, _, _ in block["pages"]],
        })
        start_word += word_count
    return segments, "fixture-model", "unanimous"


class TestHistoryDetectionFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        auth_fixture.TestLoginRoles.setUpClass()

    @classmethod
    def tearDownClass(cls):
        if hasattr(auth_fixture.TestLoginRoles, "tearDownClass"):
            auth_fixture.TestLoginRoles.tearDownClass()

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        # Polling HTTP dan worker memerlukan koneksi SQLite yang terpisah.
        engine = create_engine(f"sqlite:///{Path(directory, 'history.db').as_posix()}")
        self.memory = auth_fixture.TestLoginRoles(methodName="runTest")
        self.memory.setUp(engine=engine)
        self.client = self.memory.client

        # Pasang router deteksi ke aplikasi pengujian via self.client.app
        app = self.client.app
        if not any(getattr(r, "path", "").startswith("/api/v1/detect") for r in app.routes):
            app.include_router(detection_routes.router, prefix="/api/v1")

        self.user_id = self.memory.ids["USER"]
        self.admin_id = self.memory.ids["ADMIN"]

        self.user_headers = self.memory.login("USER")
        self.admin_headers = self.memory.login("ADMIN")

        # Naskah teks politik valid hasil suntingan OCR (lolos batas 30 karakter & guardrail)
        self.edited_ocr_text = (
            "Presiden Joko Widodo menegaskan bahwa penyaluran bantuan sosial "
            "tahun anggaran baru harus tepat sasaran kepada masyarakat penerima manfaat."
        )

    def tearDown(self):
        if hasattr(self.memory, "tearDown"):
            self.memory.tearDown()

    def test_background_claim_lime_persists_on_existing_owned_log(self):
        with patch.object(detection_routes, "_classify_without_lime", side_effect=mock_classify_result):
            detection = self.client.post("/api/v1/detect/text", json={"text": self.edited_ocr_text},
                                         headers=self.user_headers)
        self.assertEqual(detection.status_code, 200)
        detection_id = detection.json()["data"]["id"]
        explain_url = f"/api/v1/detect/{detection_id}/explain?background=true"
        explanation = {"explanation_available": True, "tokens": [{"word": "Presiden", "weight": -0.25}]}
        jobs = DetectionJobs()
        model_started = Event()
        let_model_finish = Event()

        def explain(text):
            self.assertEqual(text, self.edited_ocr_text)
            model_started.set()
            if not let_model_finish.wait(5):
                raise TimeoutError("Fixture umpan balik model belum dilepas.")
            return explanation

        with patch.object(detection_routes, "SessionLocal", self.memory.session_factory), \
                patch.object(detection_routes, "predictor", SimpleNamespace(explain=explain)), \
                patch.object(detection_routes, "_detection_jobs", jobs):
            try:
                accepted = self.client.post(explain_url, headers=self.user_headers)
                self.assertEqual(accepted.status_code, 202)
                self.assertTrue(model_started.wait(2))
                job_url = f"/api/v1/detect/jobs/{accepted.json()['job_id']}"
                self.assertEqual(self.client.post(explain_url, headers=self.user_headers).json(), accepted.json())
                self.assertEqual(self.client.get(job_url, headers=self.admin_headers).status_code, 404)
                self.assertEqual(self.client.get(job_url, headers=self.user_headers).json()["status"], "processing")
                let_model_finish.set()
                deadline = monotonic() + 5
                while monotonic() < deadline:
                    response = self.client.get(job_url, headers=self.user_headers)
                    self.assertEqual(response.status_code, 200)
                    data = response.json()
                    if data["status"] not in ("queued", "processing"):
                        break
                    sleep(0.01)
                self.assertEqual(data["status"], "completed")
                self.assertEqual(data["result"]["message"], "Penjelasan berhasil dibuat.")
                self.assertEqual(data["result"]["explanation"], explanation)
                self.assertEqual(self.client.post(explain_url, headers=self.user_headers).json()["message"],
                                 "Penjelasan tersedia.")
                with self.memory.session_factory() as db:
                    logs = db.query(PredictionLog).all()
                    self.assertEqual(len(logs), 1)
                    self.assertEqual(logs[0].lime_explanation, explanation)
                deleted = self.client.delete(f"/api/v1/users/history/{detection_id}", headers=self.user_headers)
                self.assertEqual(deleted.status_code, 200)
                self.assertEqual(self.client.get(job_url, headers=self.user_headers).status_code, 404)
            finally:
                let_model_finish.set()
                jobs._executor.shutdown()

    def image_document(self):
        return {
            "pages": [
                {"page_number": 1, "text": self.edited_ocr_text},
                {"page_number": 2, "text": None},
                {"page_number": 3, "text": "DPR melanjutkan pembahasan program bantuan sosial bersama pemerintah di rapat terbuka."},
            ],
            "save_image_segments": True,
        }

    def test_saved_image_segments_link_history_feedback_and_trends(self):
        self.client.app.include_router(feedback_routes.router, prefix="/api/v1")
        with patch.object(detection_routes, "SessionLocal", self.memory.session_factory), \
                patch.object(detection_routes, "_analyze_document_blocks", side_effect=mock_image_segments):
            response = self.client.post("/api/v1/detect/document", json=self.image_document(), headers=self.user_headers)

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual((payload["status"], payload["missing_pages"]), ("parsial", [2]))
        definitive, ambiguous = payload["segments"]
        ids = {definitive["detection_id"], ambiguous["detection_id"]}
        self.assertEqual(len({UUID(value) for value in ids}), 2)

        history = self.client.get("/api/v1/users/history", headers=self.user_headers).json()["data"]
        self.assertEqual({item["id"] for item in history}, ids)
        definitive_id = definitive["detection_id"]
        detail_url = f"/api/v1/users/history/{definitive_id}"
        self.assertEqual(self.client.get(detail_url, headers=self.admin_headers).status_code, 404)
        detail = self.client.get(detail_url, headers=self.user_headers).json()["data"]
        self.assertEqual(detail["input_text"], definitive["text"])
        self.assertEqual(detail["input_type"], "IMAGE")
        self.assertEqual(detail["pattern_label"], definitive["label"])
        self.assertEqual(detail["agreement_ratio"], 1.0)
        self.assertIsNone(detail["latency_seconds"])
        self.assertIsNone(detail["image_url"])
        self.assertIn("Halaman 1", detail["narrative_text"])
        self.assertEqual(self.client.post(f"/api/v1/detect/{definitive_id}/explain", headers=self.user_headers).status_code, 409)

        feedback = {"detection_id": definitive_id, "is_agreed": False,
                    "claimed_label": "TIDAK BERPOLA HOAKS", "user_notes": "Catatan fixture."}
        denied = self.client.post("/api/v1/feedback", json=feedback, headers=self.admin_headers)
        self.assertEqual(denied.status_code, 403)
        saved = self.client.post("/api/v1/feedback", json=feedback, headers=self.user_headers)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["data"]["detection_id"], definitive_id)
        for path, headers in (("/api/v1/feedback/my", self.user_headers),
                              ("/api/v1/admin/feedbacks", self.admin_headers)):
            listed = self.client.get(path, headers=headers)
            self.assertEqual(listed.status_code, 200)
            self.assertEqual([item["detection_id"] for item in listed.json()["data"]], [definitive_id])

        profile = self.client.get("/api/v1/auth/me", headers=self.user_headers).json()
        self.assertEqual((profile["total_detections"], profile["total_hoaxes"], profile["total_feedbacks"]), (2, 1, 1))

        stats = self.client.get("/api/v1/admin/stats", headers=self.admin_headers).json()["data"]
        self.assertEqual((stats["total_detections"], stats["total_hoaxes"], stats["total_ambiguous"]), (2, 1, 1))
        self.assertEqual(stats["feedbacks"]["pending_review"], 1)
        self.assertIsNone(stats["average_latency_seconds"])
        for period in ("minggu", "bulan", "tahun"):
            self.assertEqual(stats["detection_trends"][period][-1]["hoax"], 1)

    def test_background_image_segments_are_saved_once_before_poll(self):
        jobs = DetectionJobs()
        self.addCleanup(jobs._executor.shutdown)
        with patch.object(detection_routes, "SessionLocal", self.memory.session_factory), \
                patch.object(detection_routes, "_detection_jobs", jobs), \
                patch.object(detection_routes, "_analyze_document_blocks", side_effect=mock_image_segments):
            accepted = self.client.post("/api/v1/detect/document?background=true", json=self.image_document(),
                                        headers=self.user_headers)
            self.assertEqual(accepted.status_code, 202, accepted.text)
            job_url = f"/api/v1/detect/jobs/{accepted.json()['job_id']}"
            deadline = monotonic() + 5
            while monotonic() < deadline:
                polled = self.client.get(job_url, headers=self.user_headers)
                self.assertEqual(polled.status_code, 200)
                result = polled.json()
                if result["status"] in ("completed", "failed"):
                    break
                sleep(0.01)
            else:
                self.fail("Pekerjaan fixture belum selesai.")
            self.assertEqual(result["status"], "completed", result)
            ids = {UUID(segment["detection_id"]) for segment in result["result"]["segments"]}
            self.assertEqual(self.client.get(job_url, headers=self.admin_headers).status_code, 404)
            self.assertEqual(self.client.get(job_url, headers=self.user_headers).json(), result)
            with self.memory.session_factory() as db:
                rows = db.query(PredictionLog).all()
                self.assertEqual({row.id for row in rows}, ids)
                self.assertEqual({row.user_id for row in rows}, {self.user_id})
                self.assertEqual(len(rows), 2)
            removed = next(iter(ids))
            deleted = self.client.delete(f"/api/v1/users/history/{removed}", headers=self.user_headers)
            self.assertEqual(deleted.status_code, 200)
            stale = self.client.get(job_url, headers=self.user_headers)
            self.assertEqual(stale.status_code, 404)
            self.assertIn("Riwayat segmen gambar", stale.json()["detail"])
            self.assertIn("Pekerjaan tidak tersedia", self.client.get(job_url, headers=self.user_headers).json()["detail"])
            with self.memory.session_factory() as db:
                self.assertEqual({row.id for row in db.query(PredictionLog).all()}, ids - {removed})

    def test_invalid_image_segment_contract_cannot_be_persisted(self):
        invalid_segments = [
            {"label": "LABEL TIDAK DIKENAL"},
            {"status": "dinilai", "label": "BERPOLA HOAKS"},
            {"votes_hoax": "2/2"},
            {"votes_hoax": "4/3"},
            {"token_count": 129},
        ]
        for invalid in invalid_segments:
            def analyze(blocks):
                rows, model_identity, rule = mock_image_segments(blocks)
                rows[-1].update(invalid)
                return rows, model_identity, rule

            with self.subTest(invalid=invalid), \
                    patch.object(detection_routes, "SessionLocal", self.memory.session_factory), \
                    patch.object(detection_routes, "_analyze_document_blocks", side_effect=analyze):
                response = self.client.post("/api/v1/detect/document", json=self.image_document(), headers=self.user_headers)
                self.assertEqual(response.status_code, 500)
                with self.memory.session_factory() as db:
                    self.assertEqual(db.query(PredictionLog).count(), 0)

    def test_image_segment_validation_respects_majority_rule(self):
        def analyze(blocks):
            rows, model_identity, _ = mock_image_segments(blocks)
            rows[-1].update(status="dinilai", label="BERPOLA HOAKS")
            return rows, model_identity, "majority"

        with patch.object(detection_routes, "SessionLocal", self.memory.session_factory), \
                patch.object(detection_routes, "_analyze_document_blocks", side_effect=analyze):
            response = self.client.post("/api/v1/detect/document", json=self.image_document(), headers=self.user_headers)
        self.assertEqual(response.status_code, 200, response.text)
        segment = response.json()["segments"][-1]
        self.assertEqual((segment["status"], segment["label"], segment["votes_hoax"]), ("dinilai", "BERPOLA HOAKS", "2/3"))
        with self.memory.session_factory() as db:
            row = db.get(PredictionLog, UUID(segment["detection_id"]))
            self.assertEqual((row.process_status, row.pattern_label, row.agreement_ratio), ("dinilai", "BERPOLA HOAKS", 2 / 3))

    def test_image_segment_save_rechecks_session_after_inference(self):
        def score_with_session_change(blocks):
            with self.memory.session_factory() as db:
                db.get(User, self.user_id).token_version += 1
                db.commit()
            return mock_image_segments(blocks)

        with patch.object(detection_routes, "SessionLocal", self.memory.session_factory), \
                patch.object(detection_routes, "_analyze_document_blocks", side_effect=score_with_session_change):
            response = self.client.post("/api/v1/detect/document", json=self.image_document(), headers=self.user_headers)
        self.assertEqual(response.status_code, 401)
        with self.memory.session_factory() as db:
            self.assertEqual(db.query(PredictionLog).count(), 0)

    def test_full_detection_to_history_lifecycle(self):

        # 1. Kirim Analisis Naskah Hasil Suntingan OCR (input_type: IMAGE)
        payload = {
            "text": self.edited_ocr_text,
            "input_type": "IMAGE",
            "image_url": "https://storage.example.com/ocr_samples/sample_panjang_sintetis.png"
        }

        with patch.object(detection_routes, "_classify_without_lime", side_effect=mock_classify_result) as classify_mock:
            res_detect = self.client.post("/api/v1/detect/text", json=payload, headers=self.user_headers)

        self.assertEqual(res_detect.status_code, 200)
        detect_body = res_detect.json()
        self.assertEqual(detect_body["status"], "success")

        detect_data = detect_body["data"]
        detection_id = UUID(detect_data["id"])

        # Verifikasi respons endpoint deteksi awal
        self.assertEqual(detect_data["input_text"], self.edited_ocr_text)
        self.assertEqual(detect_data["input_type"], "IMAGE")
        self.assertEqual(detect_data["image_url"], "https://storage.example.com/ocr_samples/sample_panjang_sintetis.png")
        self.assertEqual(detect_data["process_status"], "dinilai")
        self.assertEqual(detect_data["pattern_label"], "TIDAK BERPOLA HOAKS")
        self.assertEqual(detect_data["agreement_ratio"], 1.0)
        self.assertEqual(detect_data["votes_hoax"], "0/3")
        classify_mock.assert_called_once_with(self.edited_ocr_text)

        # 2. Verifikasi Penyimpanan Data di Database
        with self.memory.session_factory() as db:
            log_db = db.query(PredictionLog).filter(PredictionLog.id == detection_id).first()
            self.assertIsNotNone(log_db)
            self.assertEqual(log_db.user_id, self.user_id)
            self.assertEqual(log_db.input_text, self.edited_ocr_text)
            self.assertEqual(log_db.input_type, "IMAGE")
            self.assertEqual(log_db.process_status, "dinilai")
            self.assertEqual(log_db.pattern_label, "TIDAK BERPOLA HOAKS")
            self.assertEqual(log_db.agreement_ratio, 1.0)

        # 3. Ambil Daftar Riwayat (GET /users/history)
        res_list = self.client.get("/api/v1/users/history", headers=self.user_headers)
        self.assertEqual(res_list.status_code, 200)
        list_data = res_list.json()["data"]

        # Pastikan ada tepat 1 entri riwayat dan nilainya cocok
        self.assertEqual(len(list_data), 1)
        item_list = list_data[0]
        self.assertEqual(item_list["id"], str(detection_id))
        self.assertEqual(item_list["input_text"], self.edited_ocr_text)
        self.assertEqual(item_list["input_type"], "IMAGE")
        self.assertEqual(item_list["process_status"], "dinilai")
        self.assertEqual(item_list["pattern_label"], "TIDAK BERPOLA HOAKS")
        self.assertEqual(item_list["prediction"], "TIDAK BERPOLA HOAKS")
        self.assertEqual(item_list["agreement_ratio"], 1.0)

        # 4. Ambil Detail Riwayat (GET /users/history/{id})
        res_detail = self.client.get(f"/api/v1/users/history/{detection_id}", headers=self.user_headers)
        self.assertEqual(res_detail.status_code, 200)
        item_detail = res_detail.json()["data"]

        self.assertEqual(item_detail["id"], str(detection_id))
        self.assertEqual(item_detail["input_text"], self.edited_ocr_text)
        self.assertEqual(item_detail["input_type"], "IMAGE")
        self.assertEqual(item_detail["process_status"], "dinilai")
        self.assertEqual(item_detail["pattern_label"], "TIDAK BERPOLA HOAKS")
        self.assertEqual(item_detail["prediction"], "TIDAK BERPOLA HOAKS")
        self.assertEqual(item_detail["agreement_ratio"], 1.0)
        self.assertEqual(item_detail["narrative_text"], "Pernyataan resmi pemerintah mengenai alokasi anggaran.")
        self.assertEqual(item_detail["latency_seconds"], 0.185)

        # 5. Uji Idempotensi: Membaca Riwayat Tidak Menambah Entri Database
        with self.memory.session_factory() as db:
            total_logs = db.query(PredictionLog).count()
            self.assertEqual(total_logs, 1)

        # 6. Tambahkan Feedback Pengguna & Uji Penghapusan Atomik (DELETE)
        fb_id = uuid4()
        with self.memory.session_factory() as db:
            fb = UserFeedback(
                id=fb_id,
                detection_id=detection_id,
                user_id=self.user_id,
                is_agreed=True,
                claimed_label="TIDAK BERPOLA HOAKS",
                user_notes="Koreksi teks OCR akurat dan vonis sesuai",
                review_status="PENDING",
                created_at=datetime.now(timezone.utc),
            )
            db.add(fb)
            db.commit()

        # Verifikasi bahwa detail riwayat mengenali feedback tersebut
        res_detail_fb = self.client.get(f"/api/v1/users/history/{detection_id}", headers=self.user_headers)
        self.assertTrue(res_detail_fb.json()["data"]["has_feedback"])
        self.assertEqual(res_detail_fb.json()["data"]["feedback"]["id"], str(fb_id))

        # Eksekusi DELETE /api/v1/users/history/{id}
        res_del = self.client.delete(f"/api/v1/users/history/{detection_id}", headers=self.user_headers)
        self.assertEqual(res_del.status_code, 200)
        self.assertEqual(res_del.json()["data"]["id"], str(detection_id))

        # Verifikasi riwayat dan feedback terhapus bersih dari database
        with self.memory.session_factory() as db:
            self.assertIsNone(db.query(PredictionLog).filter(PredictionLog.id == detection_id).first())
            self.assertIsNone(db.query(UserFeedback).filter(UserFeedback.id == fb_id).first())

        # Pastikan daftar riwayat sekarang kembali kosong
        res_list_after = self.client.get("/api/v1/users/history", headers=self.user_headers)
        self.assertEqual(res_list_after.json()["data"], [])

    def test_cross_user_isolation(self):
        """Memastikan data riwayat dan hak kelola terisolasi ketat antar-akun."""
        # 1. User A membuat analisis
        payload = {"text": self.edited_ocr_text, "input_type": "IMAGE"}
        with patch.object(detection_routes, "_classify_without_lime", side_effect=mock_classify_result):
            res_user = self.client.post("/api/v1/detect/text", json=payload, headers=self.user_headers)
        det_id = res_user.json()["data"]["id"]

        # 2. Akun User B (Admin) tidak boleh melihat riwayat User A di daftarnya
        res_admin_list = self.client.get("/api/v1/users/history", headers=self.admin_headers)
        self.assertEqual(res_admin_list.json()["data"], [])

        # 3. Akun User B tidak boleh membaca detail riwayat milik User A (wajib 404)
        res_admin_detail = self.client.get(f"/api/v1/users/history/{det_id}", headers=self.admin_headers)
        self.assertEqual(res_admin_detail.status_code, 404)

        # 4. Akun User B tidak boleh menghapus riwayat milik User A (wajib 404)
        res_admin_del = self.client.delete(f"/api/v1/users/history/{det_id}", headers=self.admin_headers)
        self.assertEqual(res_admin_del.status_code, 404)

        # 5. Data User A wajib tetap utuh di database
        with self.memory.session_factory() as db:
            self.assertIsNotNone(db.query(PredictionLog).filter(PredictionLog.id == UUID(det_id)).first())


if __name__ == "__main__":
    unittest.main()
