"""Analisis klaim tamu dan kuota per sesi browser."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe
from threading import Lock
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from python_multipart.exceptions import FormParserError
from sqlalchemy import and_, func, select, update
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from src.api.routes import detection_routes, trial_explanations
from src.api.schemas import (
    ClaimResultData,
    DetectionJobReceipt,
    DocumentAnalysisResponse,
    DocumentExplanationRequest,
    DocumentSource,
    ExplanationResponse,
    OCRResponse,
)
from src.core.config import settings
from src.core.detection_jobs import GuestJobOwner, JobStatus
from src.database.models import GuestTrialAttempt, GuestTrialSession
from src.database.session import SessionLocal, get_db
from src.utils.input_validation import MAX_CHARS
from src.utils.praproses import MAX_WORDS

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/trial", tags=["Guest trial"])

COOKIE_NAME = "veridix_guest_trial"
SESSION_TTL = timedelta(days=30)
PENDING_TTL = timedelta(minutes=10)
TRIAL_LIMIT = 3
MULTIPART_OVERHEAD = 64 * 1024
_guest_inference = Lock()
_guest_ocr = Lock()


class TrialQuota(BaseModel):
    limit: int = TRIAL_LIMIT
    remaining: int = Field(ge=0, le=TRIAL_LIMIT)


class TrialTextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    text: str = Field(min_length=30, max_length=MAX_CHARS)
    input_type: Literal["TEXT", "IMAGE"] = "TEXT"


class TrialResultData(ClaimResultData):
    trial_id: UUID
    explanation_token: str | None = None


class TrialTextResponse(BaseModel):
    status: str
    message: str
    data: TrialResultData
    quota: TrialQuota


class TrialDocumentRequest(DocumentSource):
    request_id: UUID


class TrialDocumentResult(BaseModel):
    document: DocumentAnalysisResponse
    quota: TrialQuota


class TrialJobResponse(DetectionJobReceipt):
    status: JobStatus
    result: TrialDocumentResult | ExplanationResponse | None = None
    error_status: int | None = None
    message: str | None = None


def trial_error(status: int, code: str, message: str, quota: TrialQuota | None = None):
    detail = {"code": code, "message": message}
    if quota is not None:
        detail["quota"] = quota.model_dump()
    return HTTPException(status, detail, headers={"Cache-Control": "no-store"})


@dataclass(frozen=True)
class TrialReservation:
    id: UUID
    session_id: UUID
    created_at: datetime


class GuestTrialService:
    """Cadangkan slot dalam transaksi singkat sebelum menjalankan model."""

    def __init__(self, db: Session):
        self.db = db

    @staticmethod
    def _lock_session():
        # UPDATE mengunci sesi di PostgreSQL dan menyerialkan penulisan di SQLite.
        return update(GuestTrialSession).values(expires_at=GuestTrialSession.expires_at)

    def _session_id(self, token: str | None, now: datetime, *, lock: bool = False) -> UUID | None:
        if not token or len(token) != 43:
            return None
        statement = self._lock_session().returning(GuestTrialSession.id) if lock else select(GuestTrialSession.id)
        return self.db.scalar(statement.where(
            GuestTrialSession.credential_hash == sha256(token.encode()).hexdigest(),
            GuestTrialSession.expires_at > now,
        ))

    def _require_session(self, token: str | None, now: datetime, *, lock: bool = False) -> UUID:
        session_id = self._session_id(token, now, lock=lock)
        if session_id is None:
            raise trial_error(409, "GUEST_TRIAL_SESSION_REQUIRED", "Muat ulang sesi tamu untuk menganalisis.")
        return session_id

    @staticmethod
    def _pending(now: datetime):
        return and_(GuestTrialAttempt.status == "pending", GuestTrialAttempt.created_at > now - PENDING_TTL)

    def _quota(self, session_id: UUID, now: datetime) -> tuple[TrialQuota, int]:
        completed, pending = self.db.execute(select(
            func.count().filter(GuestTrialAttempt.status == "completed"),
            func.count().filter(self._pending(now)),
        ).where(GuestTrialAttempt.session_id == session_id)).one()
        return TrialQuota(remaining=TRIAL_LIMIT - completed), pending

    def open(self, token: str | None) -> tuple[TrialQuota, str | None]:
        now = datetime.now(timezone.utc)
        with self.db.begin():
            session_id = self._session_id(token, now)
            if session_id is not None:
                quota, _ = self._quota(session_id, now)
                return quota, None
            token = token_urlsafe(32)
            self.db.add(GuestTrialSession(
                credential_hash=sha256(token.encode()).hexdigest(), expires_at=now + SESSION_TTL,
            ))
            return TrialQuota(remaining=TRIAL_LIMIT), token

    @staticmethod
    def _check_exhausted(quota: TrialQuota):
        if quota.remaining == 0:
            raise trial_error(
                429, "GUEST_QUOTA_EXHAUSTED", "Kuota tamu habis. Masuk atau daftar untuk melanjutkan.", quota,
            )

    def access(self, token: str | None, *, require_quota: bool = False) -> UUID:
        now = datetime.now(timezone.utc)
        with self.db.begin():
            session_id = self._require_session(token, now)
            if require_quota:
                quota, _ = self._quota(session_id, now)
                self._check_exhausted(quota)
            return session_id

    def remaining(self, session_id: UUID) -> TrialQuota:
        with self.db.begin():
            quota, _ = self._quota(session_id, datetime.now(timezone.utc))
            return quota

    def reserve(self, token: str | None, request_id: UUID) -> TrialReservation:
        now = datetime.now(timezone.utc)
        with self.db.begin():
            session_id = self._require_session(token, now, lock=True)
            quota, pending = self._quota(session_id, now)
            prior = self.db.execute(select(self._pending(now)).where(
                GuestTrialAttempt.session_id == session_id, GuestTrialAttempt.request_id == request_id,
            )).one_or_none()
            if prior is not None:
                if prior[0]:
                    raise trial_error(409, "GUEST_TRIAL_PENDING", "Analisis ini sedang diproses.", quota)
                raise trial_error(409, "GUEST_TRIAL_ALREADY_PROCESSED", "Permintaan ini sudah diproses.", quota)
            self._check_exhausted(quota)
            if pending >= quota.remaining:
                raise trial_error(409, "GUEST_TRIAL_PENDING", "Tunggu analisis sebelumnya selesai.", quota)
            reservation = TrialReservation(uuid4(), session_id, now)
            self.db.add(GuestTrialAttempt(
                id=reservation.id, session_id=session_id, request_id=request_id, status="pending", created_at=now,
            ))
            return reservation

    def finish(self, reservation: TrialReservation, *, completed: bool) -> TrialQuota:
        with self.db.begin():
            self.db.execute(self._lock_session().where(GuestTrialSession.id == reservation.session_id))
            now = datetime.now(timezone.utc)
            updated = self.db.execute(update(GuestTrialAttempt).where(
                GuestTrialAttempt.id == reservation.id,
                GuestTrialAttempt.session_id == reservation.session_id,
                self._pending(now),
            ).values(status="completed" if completed else "failed", completed_at=now if completed else None))
            if updated.rowcount != 1:
                raise trial_error(409, "GUEST_TRIAL_ALREADY_PROCESSED", "Waktu analisis habis. Kirim percobaan baru.")
            quota, _ = self._quota(reservation.session_id, now)
            return quota


@router.post("/session", response_model=TrialQuota)
def open_trial_session(response: Response, token: str | None = Cookie(None, alias=COOKIE_NAME), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    quota, new_token = GuestTrialService(db).open(token)
    if new_token is not None:
        response.set_cookie(
            COOKIE_NAME, new_token, max_age=int(SESSION_TTL.total_seconds()), path=f"{settings.API_V1_STR}/trial",
            secure=settings.COOKIE_SECURE, httponly=True, samesite=settings.COOKIE_SAMESITE,
        )
    return quota


@router.post("/text", response_model=TrialTextResponse)
def analyze_trial_text(
    payload: TrialTextRequest, response: Response,
    token: str | None = Cookie(None, alias=COOKIE_NAME), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    text = payload.text.strip()
    if len(text.split()) > MAX_WORDS:
        raise trial_error(400, "GUEST_TRIAL_TEXT_TOO_LONG", f"Uji coba teks mendukung maksimal {MAX_WORDS} kata.")

    trials = GuestTrialService(db)
    reservation = trials.reserve(token, payload.request_id)
    if not _guest_inference.acquire(blocking=False):
        quota = trials.finish(reservation, completed=False)
        raise trial_error(503, "GUEST_TRIAL_BUSY", "Layanan analisis tamu sedang digunakan. Silakan coba lagi.", quota)
    try:
        status, message, claim = detection_routes.evaluate_claim(text, payload.input_type)
        data = TrialResultData(
            trial_id=reservation.id, created_at=reservation.created_at,
            explanation_token=trial_explanations.claim_permission(reservation.session_id, claim),
            **claim.model_dump(exclude={"created_at", "explanation"}),
        )
    except Exception as error:
        quota = trials.finish(reservation, completed=False)
        if isinstance(error, HTTPException) and error.status_code < 500:
            raise
        if not isinstance(error, HTTPException):
            logger.error("Analisis tamu gagal (%s)", type(error).__name__)
        raise trial_error(500, "GUEST_TRIAL_FAILED", "Terjadi kesalahan pada mesin AI. Silakan coba lagi.", quota) from None
    finally:
        _guest_inference.release()

    quota = trials.finish(reservation, completed=status == "success")
    return TrialTextResponse(status=status, message=message, data=data, quota=quota)


def require_trial_ocr_quota(
    token: str | None = Cookie(None, alias=COOKIE_NAME), db: Session = Depends(get_db),
) -> None:
    GuestTrialService(db).access(token, require_quota=True)


class TrialUploadTooLarge(MultiPartException):
    pass


async def _bounded_ocr_stream(request: Request):
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > detection_routes.MAX_BYTES + MULTIPART_OVERHEAD:
            raise TrialUploadTooLarge("Ukuran unggahan gambar melebihi batas.")
        yield chunk


@router.post(
    "/image",
    response_model=OCRResponse,
    dependencies=[Depends(require_trial_ocr_quota)],
    openapi_extra={"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
        "type": "object", "required": ["file"], "properties": {"file": {"type": "string", "format": "binary"}},
    }}}}},
)
async def extract_trial_image(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise HTTPException(400, "Kirim satu berkas gambar melalui unggahan multipart.")
    if not _guest_ocr.acquire(blocking=False):
        raise trial_error(503, "GUEST_TRIAL_BUSY", "Layanan pembacaan gambar tamu sedang digunakan. Silakan coba lagi.")
    try:
        try:
            form = await MultiPartParser(request.headers, _bounded_ocr_stream(request), max_files=1, max_fields=0).parse()
        except TrialUploadTooLarge as error:
            raise HTTPException(413, error.message) from None
        except (MultiPartException, FormParserError, ClientDisconnect):
            raise HTTPException(400, "Unggahan gambar tidak valid. Kirim satu berkas gambar.") from None
        try:
            file = form.get("file")
            if not isinstance(file, UploadFile):
                raise HTTPException(400, "Berkas gambar belum disertakan.")
            return await detection_routes.extract_uploaded_image(file)
        finally:
            await form.close()
    finally:
        _guest_ocr.release()


@router.post("/document", status_code=202, response_model=DetectionJobReceipt)
def analyze_trial_document(
    payload: TrialDocumentRequest, response: Response,
    token: str | None = Cookie(None, alias=COOKIE_NAME), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    prepared = detection_routes.prepare_document(payload)
    trials = GuestTrialService(db)
    jobs = detection_routes._detection_jobs
    key = ("guest_document", sha256(payload.model_dump_json().encode()).hexdigest())
    try:
        reservation = trials.reserve(token, payload.request_id)
    except HTTPException as error:
        # Pemanggil yang kehilangan respons awal dapat mengambil ID pekerjaan yang sama.
        detail = error.detail
        if isinstance(detail, dict) and detail.get("code") in ("GUEST_TRIAL_PENDING", "GUEST_TRIAL_ALREADY_PROCESSED"):
            existing = jobs.find_by_key(GuestJobOwner(trials.access(token)), key)
            if existing is not None:
                return DetectionJobReceipt(job_id=existing.id)
        raise

    def score() -> DocumentAnalysisResponse:
        with SessionLocal() as job_db:
            job_trials = GuestTrialService(job_db)
            try:
                document = detection_routes.score_document(
                    *prepared, issue_guest_permission=lambda segment, model: trial_explanations.segment_permission(
                        reservation.session_id, segment.text, model, segment.token_count,
                    ),
                )
            except Exception:
                job_trials.finish(reservation, completed=False)
                raise
            job_trials.finish(reservation, completed=document.analyzed_words > 0)
            return document

    try:
        job = jobs.submit(GuestJobOwner(reservation.session_id), key, score)
    except HTTPException as error:
        quota = trials.finish(reservation, completed=False)
        raise trial_error(503, "GUEST_TRIAL_BUSY", error.detail, quota) from None
    return DetectionJobReceipt(job_id=job.id)


@router.post("/explain", status_code=202, response_model=DetectionJobReceipt)
def explain_trial_result(
    payload: DocumentExplanationRequest, response: Response,
    token: str | None = Cookie(None, alias=COOKIE_NAME), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    session_id = GuestTrialService(db).access(token)
    claims = trial_explanations.verify_permission(session_id, payload)
    key = ("guest_lime", sha256(payload.explanation_token.encode()).hexdigest())
    job = detection_routes._detection_jobs.submit(
        GuestJobOwner(session_id), key, lambda: trial_explanations.explain(payload.text, claims),
        reuse_completed=True,
    )
    return DetectionJobReceipt(job_id=job.id)


@router.get("/jobs/{job_id}", response_model=TrialJobResponse)
def get_trial_job(
    job_id: UUID, response: Response, token: str | None = Cookie(None, alias=COOKIE_NAME), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    trials = GuestTrialService(db)
    session_id = trials.access(token)
    job = detection_routes._detection_jobs.find(job_id, GuestJobOwner(session_id))
    result = job.result
    if isinstance(result, DocumentAnalysisResponse):
        result = TrialDocumentResult(document=job.result, quota=trials.remaining(session_id))
    return TrialJobResponse(
        job_id=job.id, status=job.status, result=result, error_status=job.error_status, message=job.message,
    )
