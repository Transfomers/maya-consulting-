import secrets
import logging
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash
from app import db
from app.models import EmailOTP, User
from app.services.email_service import send_verification_email

logger = logging.getLogger(__name__)

OTP_EXPIRY_MINUTES = 10
OTP_COOLDOWN_SECONDS = 60
OTP_WINDOW_MINUTES = 15
OTP_MAX_PER_WINDOW = 3


class OTPRateLimitError(Exception):
    pass


class OTPMaxAttemptsError(Exception):
    pass


def generate_otp() -> str:
    """Generate a secure 6-digit numeric OTP."""
    return "".join(secrets.choice("0123456789") for _ in range(6))


def send_otp_email(user: User, purpose: str, lang: str = None) -> bool:
    """
    Generate a secure 6-digit OTP, store it securely hashed,
    and send the bilingual email via the centralized Resend email service.
    Enforces a 60-second resend cooldown and max 3 requests per 15 minutes.
    """
    now = datetime.utcnow()
    is_en = (lang or getattr(user, 'language', None) or 'fr').strip().lower().startswith('en')

    # 1a. Cooldown check (60 seconds between consecutive OTP sends)
    latest_otp = (
        EmailOTP.query.filter_by(user_id=user.id, purpose=purpose)
        .order_by(EmailOTP.created_at.desc())
        .first()
    )
    if latest_otp and latest_otp.created_at:
        elapsed = (now - latest_otp.created_at).total_seconds()
        if elapsed < OTP_COOLDOWN_SECONDS:
            wait_sec = max(1, int(OTP_COOLDOWN_SECONDS - elapsed))
            logger.warning("[OTP] Cooldown active for user=%s purpose=%s wait=%ss", user.id, purpose, wait_sec)
            msg = (
                f"Please wait {wait_sec} seconds before requesting a new code."
                if is_en
                else f"Veuillez patienter {wait_sec} secondes avant de demander un nouveau code."
            )
            raise OTPRateLimitError(msg)

    # 1b. Rolling window rate limit (max 3 requests per 15 minutes)
    window_start = now - timedelta(minutes=OTP_WINDOW_MINUTES)
    recent_otps_count = EmailOTP.query.filter(
        EmailOTP.user_id == user.id,
        EmailOTP.purpose == purpose,
        EmailOTP.created_at >= window_start
    ).count()

    if recent_otps_count >= OTP_MAX_PER_WINDOW:
        logger.warning("[OTP] Rate limit exceeded for user=%s (%s)", user.id, purpose)
        msg = (
            "OTP request limit reached. Please try again in 15 minutes."
            if is_en
            else "Limite de demandes OTP atteinte. Veuillez réessayer dans 15 minutes."
        )
        raise OTPRateLimitError(msg)

    # 2. Invalidate any existing active OTP for this user and purpose
    invalidate_otp(user, purpose)

    # 3. Generate OTP and hash it
    otp_code = generate_otp()
    otp_hash = generate_password_hash(otp_code, method='pbkdf2:sha256')

    # 4. Save to database
    expires_at = now + timedelta(minutes=OTP_EXPIRY_MINUTES)
    otp_record = EmailOTP(
        user_id=user.id,
        purpose=purpose,
        otp_hash=otp_hash,
        expires_at=expires_at,
        is_active=True
    )
    db.session.add(otp_record)
    db.session.commit()

    logger.info("[OTP] Generated OTP for user_id=%s, purpose=%s, expires_at=%s", user.id, purpose, expires_at)

    # 5. Send via centralized Resend email service (bilingual FR/EN responsive template)
    try:
        resolved_lang = 'en' if is_en else 'fr'
        display_name = getattr(user, 'real_name', None) or user.username
        success = send_verification_email(
            to_email=user.email,
            otp_code=otp_code,
            user_name=display_name,
            user_id=user.id,
            lang=resolved_lang,
            purpose=purpose,
            expires_minutes=OTP_EXPIRY_MINUTES,
        )

        if success:
            logger.info("[OTP] Email successfully sent to %s (purpose=%s)", user.email, purpose)
            return True
        logger.error("[OTP] Failed to send email to %s (purpose=%s)", user.email, purpose)
        return False

    except Exception as e:
        db.session.rollback()
        logger.error("[OTP] Error sending email: %s", e, exc_info=True)
        return False

def verify_otp(user: User, otp: str, purpose: str) -> tuple[bool, str]:
    """
    Verify the provided OTP securely. 
    Enforces a maximum of 5 verification attempts and 10-minute expiration.
    Automatically deactivates OTP on success or when max attempts are exceeded.
    """
    otp_record = EmailOTP.query.filter_by(
        user_id=user.id,
        purpose=purpose,
        is_active=True
    ).first()

    if not otp_record:
        logger.warning(f"[OTP] Verification failed: No active OTP record found for user {user.id}")
        return False, "Aucun code de vérification actif trouvé."

    # Increment verification attempts
    otp_record.attempt_count += 1
    db.session.commit()

    # Enforce maximum attempt limit
    if otp_record.attempt_count > 5:
        otp_record.is_active = False
        db.session.commit()
        logger.warning(f"[OTP] Verification failed: Max attempts exceeded for user {user.id}")
        return False, "Nombre maximal de tentatives de validation dépassé. Veuillez demander un nouveau code."

    # Enforce expiration limit
    if datetime.utcnow() > otp_record.expires_at:
        otp_record.is_active = False
        db.session.commit()
        logger.info(f"[OTP] Verification failed: OTP expired for user {user.id}")
        return False, "Ce code de vérification a expiré."

    # Secure verification comparison
    if check_password_hash(otp_record.otp_hash, otp):
        # Mark as verified and deactivate
        otp_record.verified_at = datetime.utcnow()
        otp_record.is_active = False
        db.session.commit()
        logger.info(f"[OTP] Verification successful for user {user.id}")
        return True, "Code validé avec succès."
    
    # Check if this failed attempt hit the max limit of 5
    if otp_record.attempt_count == 5:
        otp_record.is_active = False
        db.session.commit()
        logger.warning(f"[OTP] Verification failed: Hit max attempts on this try for user {user.id}")
        return False, "Nombre maximal de tentatives de validation dépassé. Veuillez demander un nouveau code."

    logger.info(f"[OTP] Verification failed: Incorrect code for user {user.id} (Attempt {otp_record.attempt_count}/5)")
    return False, "Code de vérification incorrect."

def invalidate_otp(user: User, purpose: str) -> None:
    """Invalidate all active OTPs for a user and purpose."""
    EmailOTP.query.filter_by(
        user_id=user.id,
        purpose=purpose,
        is_active=True
    ).update({EmailOTP.is_active: False})
    db.session.commit()
    logger.info(f"[OTP] Invalidated active OTPs for user {user.id} ({purpose})")
