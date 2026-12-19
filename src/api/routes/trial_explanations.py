"""Izin sementara untuk menjelaskan hasil model dari sesi tamu."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import logging
from uuid import UUID

from fastapi import HTTPException
from jose import JWTError, jwt

from src.api.routes import detection_routes
from src.api.schemas import ClaimResultData, DocumentExplanationRequest, ExplanationResponse
from src.core.security import SECRET_KEY
from src.ml.inference import MAX_LEN

logger = logging.getLogger(__name__)
_AUDIENCE = "veridix:trial-explanation:v1"
_KEY = hmac.digest(SECRET_KEY.encode(), _AUDIENCE.encode(), "sha256")
_TTL = timedelta(hours=1)


def _digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _issue(session_id: UUID, text: str, model: str, **binding) -> str:
    return jwt.encode({
        "aud": _AUDIENCE,
        "exp": datetime.now(timezone.utc) + _TTL,
        "sub": str(session_id),
        "model": model,
        "text_sha256": _digest(text),
        **binding,
    }, _KEY, algorithm="HS256")


def claim_permission(session_id: UUID, claim: ClaimResultData) -> str | None:
    from src.ml.inference import get_predictor

    if claim.process_status not in ("dinilai", "ambigu") or not claim.teks_dinilai or not claim.teks_dinilai.strip():
        return None
    try:
        model = get_predictor().document_model_identity()
        if model:
            return _issue(session_id, claim.input_text, model, kind="claim", prepared_sha256=_digest(claim.teks_dinilai))
    except Exception as error:
        logger.warning("Izin penjelasan tamu tidak tersedia (%s)", type(error).__name__)
    return None


def segment_permission(session_id: UUID, text: str, model: str, token_count: int | None) -> str | None:
    if type(token_count) is not int or not 1 <= token_count <= MAX_LEN:
        return None
    return _issue(session_id, text, model, kind="segment", token_count=token_count)


def _verify_model(penilai, claims: dict) -> None:
    if penilai.document_model_identity() != claims["model"]:
        raise HTTPException(409, "Model telah berubah. Analisis ulang untuk meminta penjelasan.")


def verify_permission(session_id: UUID, payload: DocumentExplanationRequest) -> dict:
    from src.ml.inference import get_predictor

    not_found = HTTPException(404, "Hasil analisis untuk penjelasan tidak ditemukan.")
    try:
        claims = jwt.decode(
            payload.explanation_token, _KEY, algorithms=["HS256"], audience=_AUDIENCE,
            # Waktu kedaluwarsa diperiksa setelah sesi dan teks cocok.
            options={"verify_exp": False, "require_aud": True, "require_sub": True},
        )
        text_hash = _digest(payload.text)
    except (JWTError, UnicodeEncodeError):
        raise not_found from None
    model = claims.get("model")
    expires = claims.get("exp")
    if claims.get("sub") != str(session_id) or claims.get("text_sha256") != text_hash:
        raise not_found
    if not isinstance(model, str) or not model or type(expires) is not int:
        raise not_found
    if claims.get("kind") == "segment":
        token_count = claims.get("token_count")
        if type(token_count) is not int or not 1 <= token_count <= MAX_LEN:
            raise not_found
    elif claims.get("kind") != "claim" or not isinstance(claims.get("prepared_sha256"), str):
        raise not_found
    if expires <= int(datetime.now(timezone.utc).timestamp()):
        raise HTTPException(409, "Akses penjelasan telah berakhir. Analisis ulang untuk meminta penjelasan.")
    _verify_model(get_predictor(), claims)
    return claims


def explain(text: str, claims: dict) -> ExplanationResponse:
    from src.ml.inference import get_predictor

    if claims["kind"] == "segment":
        return detection_routes._explain_document_segment(text, claims, wait_for_lock=True)
    with detection_routes._lime_lock:
        penilai = get_predictor()
        _verify_model(penilai, claims)
        explanation = detection_routes._compute_claim_lime(penilai.explain_text, text)
        prepared = explanation.get("teks_dijelaskan")
        if not isinstance(prepared, str) or _digest(prepared) != claims["prepared_sha256"]:
            raise HTTPException(502, "Penjelasan tidak cocok dengan teks yang dinilai. Hasil klasifikasi tetap berlaku.")
        return ExplanationResponse(status="success", message="Penjelasan tersedia.", explanation=explanation)
