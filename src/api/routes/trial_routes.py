"""Analisis klaim tamu dan kuota per sesi browser."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe
from threading import Lock
from uuid import UUID, uuid4

from fastapi import APIRouter, Cookie, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, select, update
from sqlalchemy.orm import Session

from src.api.routes.detection_routes import evaluate_claim
from src.api.schemas import ClaimResultData
from src.core.config import settings
from src.database.models import GuestTrialAttempt, GuestTrialSession
from src.database.session import get_db
from src.utils.input_validation import MAX_CHARS
from src.utils.praproses import MAX_WORDS

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/trial", tags=["Guest trial"])

COOKIE_NAME = "veridix_guest_trial"
SESSION_TTL = timedelta(days=30)
PENDING_TTL = timedelta(minutes=10)
TRIAL_LIMIT = 3
_guest_inference = Lock()


class TrialQuota(BaseModel):
    limit: int = TRIAL_LIMIT
    remaining: int = Field(ge=0, le=TRIAL_LIMIT)


class TrialTextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID
    text: str = Field(min_length=30, max_length=MAX_CHARS)


class TrialResultData(ClaimResultData):
    trial_id: UUID


class TrialTextResponse(BaseModel):
    status: str
    message: str
    data: TrialResultData
    quota: TrialQuota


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

    def reserve(self, token: str | None, request_id: UUID) -> TrialReservation:
        now = datetime.now(timezone.utc)
        with self.db.begin():
            session_id = self._session_id(token, now, lock=True)
            if session_id is None:
                raise trial_error(409, "GUEST_TRIAL_SESSION_REQUIRED", "Muat ulang sesi tamu untuk menganalisis.")
            quota, pending = self._quota(session_id, now)
            prior = self.db.execute(select(self._pending(now)).where(
                GuestTrialAttempt.session_id == session_id, GuestTrialAttempt.request_id == request_id,
            )).one_or_none()
            if prior is not None:
                if prior[0]:
                    raise trial_error(409, "GUEST_TRIAL_PENDING", "Analisis ini sedang diproses.", quota)
                raise trial_error(409, "GUEST_TRIAL_ALREADY_PROCESSED", "Permintaan ini sudah diproses.", quota)
            if quota.remaining == 0:
                raise trial_error(429, "GUEST_QUOTA_EXHAUSTED", "Kuota tamu habis. Masuk atau daftar untuk melanjutkan.", quota)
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
        status, message, claim = evaluate_claim(text, "TEXT")
        data = TrialResultData(
            trial_id=reservation.id, created_at=reservation.created_at, **claim.model_dump(exclude={"created_at"}),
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
