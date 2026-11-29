import json
import os
import secrets
import string
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Optional, Tuple

import boto3
from botocore.exceptions import ClientError
from firebase_admin import auth as firebase_auth
from google.auth.transport import requests
from google.oauth2 import id_token
from passlib.context import CryptContext
from sqlmodel import select

from api.validators.user_validation import ChangePasswordPayload, UserProfilePayload, StoreProfilePayload, ProfilePayload
from models.db import db_session
from models.entity.phone_verification import PhoneVerification
from models.entity.user_entity import User, UserType
from models.entity.store_entity import Store


def validate_google_token(token, client_id):
    try:
        idinfo = id_token.verify_oauth2_token(token, requests.Request(), client_id)

        if "email" not in idinfo:
            raise ValueError("Email not present in token")

        return idinfo

    except ValueError:
        return None


def register(register_payload: dict):
    user_by_phone = get_user_by_phone(register_payload["phone"])
    if not user_by_phone:
        raise ValueError("User not found")
    if not user_by_phone.is_phone_verified:
        raise ValueError("Phone number not verified")
    if user_by_phone.password:
        # Already registered. A fresh OTP must not let anyone overwrite the
        # password/entity_type of an existing account — password recovery
        # goes through /user/reset-password.
        raise ValueError("Account already registered")

    user = user_by_phone
    user.entity_type = register_payload["entity_type"].value
    user.password = hash_password(register_payload["password"])

    db_session.commit()
    return user


def get_user_by_email(email: str):
    return db_session.exec(select(User).where(User.email == email)).first()


def get_user_by_id(user_id: str):
    return db_session.exec(select(User).where(User.id == user_id)).first()


pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def is_user_exists(phone: str) -> bool:
    return get_user_by_phone(phone) is not None


def register_firebase_user(email: str, password: str):
    try:
        user = firebase_auth.create_user(email=email, password=password)
    except firebase_auth.EmailAlreadyExistsError as e:
        raise e
    else:
        return user.uid


def change_password(user: User, change_password_payload: ChangePasswordPayload):
    user.password = hash_password(change_password_payload.new_password)
    db_session.commit()
    return user


def set_user_profile(entity: PhoneVerification, profile_payload: UserProfilePayload):
    """Set user profile for regular users."""
    user = db_session.exec(select(User).where(User.entity_id == entity.id)).first()

    if user:
        user.name = profile_payload.name
        user.email = profile_payload.email
        user.location = profile_payload.location
        user.updated_at = datetime.utcnow()
    else:
        user = User(
            name=profile_payload.name,
            email=profile_payload.email,
            location=profile_payload.location,
            entity_id=entity.id,  # type: ignore
            is_active=True,
        )
        db_session.add(user)

    db_session.commit()
    return user


def geocode_location(location: str) -> Optional[Tuple[float, float]]:
    """Return (latitude, longitude) for a location string using Nominatim, or None."""
    try:
        params = urllib.parse.urlencode({"q": location, "format": "json", "limit": 1})
        req = urllib.request.Request(
            f"https://nominatim.openstreetmap.org/search?{params}",
            headers={"User-Agent": "groceror/1.0"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            results = json.loads(resp.read())
        if results:
            return float(results[0]["lat"]), float(results[0]["lon"])
    except Exception:
        pass
    return None


def set_store_profile(entity: PhoneVerification, profile_payload: StoreProfilePayload):
    """Set store profile for store users."""
    store = db_session.exec(select(Store).where(Store.entity_id == entity.id)).first()

    coords = geocode_location(profile_payload.location) if profile_payload.location else None

    if store:
        store.name = profile_payload.name
        store.email = profile_payload.email
        store.website = profile_payload.website
        store.location = profile_payload.location
        store.updated_at = datetime.utcnow()
        if coords:
            store.latitude, store.longitude = coords
    else:
        lat, lon = coords if coords else (None, None)
        store = Store(
            name=profile_payload.name,
            email=profile_payload.email,
            website=profile_payload.website,
            location=profile_payload.location,
            entity_id=entity.id,  # type: ignore
            is_active=True,
            latitude=lat,
            longitude=lon,
        )
        db_session.add(store)

    db_session.commit()
    return store


def set_profile(entity: PhoneVerification, profile_payload: ProfilePayload):
    """Set profile based on entity type."""
    if entity.entity_type == "store":
        store_payload = StoreProfilePayload(
            name=profile_payload.name,
            email=profile_payload.email,
            website=profile_payload.website or "",
            location=profile_payload.location,
        )
        return set_store_profile(entity, store_payload)
    else:
        user_payload = UserProfilePayload(
            name=profile_payload.name,
            email=profile_payload.email,
            location=profile_payload.location,
        )
        return set_user_profile(entity, user_payload)


def get_profile(entity: PhoneVerification) -> dict:
    """Return profile fields for the entity's User or Store record."""
    if entity.entity_type == "store":
        store = db_session.exec(select(Store).where(Store.entity_id == entity.id)).first()
        if store:
            return {"name": store.name, "email": store.email,
                    "location": store.location, "website": store.website}
        return {"name": None, "email": None, "location": None, "website": None}
    else:
        user = db_session.exec(select(User).where(User.entity_id == entity.id)).first()
        if user:
            return {"name": user.name, "email": user.email, "location": user.location}
        return {"name": None, "email": None, "location": None}


MAX_OTP_ATTEMPTS = 5
OTP_LOCKOUT_MINUTES = 15


class OtpLockedError(Exception):
    """Raised by _check_otp() when too many wrong guesses against the
    current OTP have locked the phone out. A 6-digit OTP is a 1-in-a-million
    guess, but with no attempt limit it's crackable within its 10-minute
    validity window at a few hundred requests/sec — this bounds guesses per
    issued OTP to MAX_OTP_ATTEMPTS instead."""


class OtpRateLimitedError(Exception):
    """Raised by send_otp() when a phone requests codes too fast."""


# send-otp throttle: one code per cooldown, and a cap per rolling hour. Bounds
# SMS cost/harassment per phone number.
OTP_SEND_COOLDOWN_SECONDS = 60
OTP_SENDS_PER_HOUR = 5

# Password-login lockout, same shape as the OTP one.
MAX_LOGIN_ATTEMPTS = 5
LOGIN_LOCKOUT_MINUTES = 15


class LoginLockedError(Exception):
    """Raised by check_login_not_locked() while a phone is locked out."""


def generate_otp(length: int = 6) -> str:
    """Generate a cryptographically random OTP of specified length."""
    return "".join(secrets.choice(string.digits) for _ in range(length))


def _enforce_send_limits(record: PhoneVerification, now: datetime) -> None:
    # A locked phone can't be un-locked by asking for a new code, otherwise
    # request-new-OTP would hand an attacker an endless supply of guesses.
    if record.otp_locked_until and now < record.otp_locked_until:
        raise OtpLockedError(
            f"Too many incorrect attempts. Try again after "
            f"{record.otp_locked_until.isoformat()}."
        )
    if record.otp_last_sent_at and (
        now - record.otp_last_sent_at
    ) < timedelta(seconds=OTP_SEND_COOLDOWN_SECONDS):
        raise OtpRateLimitedError(
            f"Please wait {OTP_SEND_COOLDOWN_SECONDS} seconds before requesting another code."
        )
    if (
        not record.otp_send_window_start
        or now - record.otp_send_window_start >= timedelta(hours=1)
    ):
        record.otp_send_window_start = now
        record.otp_send_count = 0
    if record.otp_send_count >= OTP_SENDS_PER_HOUR:
        raise OtpRateLimitedError("Too many code requests. Try again later.")
    record.otp_send_count += 1
    record.otp_last_sent_at = now


def send_otp(phone: str) -> str:
    """Generate and store OTP for the given phone number.

    Raises OtpLockedError / OtpRateLimitedError if the phone is locked out or
    requesting codes too fast."""
    now = datetime.utcnow()
    otp = generate_otp(6)
    expires_at = now + timedelta(minutes=10)

    user = db_session.exec(
        select(PhoneVerification).where(PhoneVerification.phone == phone)
    ).first()

    if user:
        _enforce_send_limits(user, now)
        user.otp = otp
        user.otp_expires_at = expires_at
        # Only an account that never finished registering gets its verified
        # flag reset. Flipping it on an already-registered account would let
        # a stranger who knows the number mutate that account's state.
        if not user.password:
            user.is_phone_verified = False
        # A freshly issued code gets its own fresh attempt budget — the
        # lockout guards a specific OTP from being brute-forced, not the
        # phone number permanently (and _enforce_send_limits has already
        # refused to get here while locked).
        user.otp_attempts = 0
    else:
        user = PhoneVerification(
            phone=phone,
            otp=otp,
            otp_expires_at=expires_at,
            is_phone_verified=False,
            password="",
            entity_type="user",
            otp_last_sent_at=now,
            otp_send_window_start=now,
            otp_send_count=1,
        )
        db_session.add(user)

    db_session.commit()

    send_sms(phone, f"Your Groceror OTP is: {otp}. Valid for 10 minutes.")
    return otp


def check_login_not_locked(user: Optional[PhoneVerification]) -> None:
    if user and user.login_locked_until and datetime.utcnow() < user.login_locked_until:
        raise LoginLockedError(
            f"Too many failed logins. Try again after {user.login_locked_until.isoformat()}."
        )


def record_login_result(user: Optional[PhoneVerification], success: bool) -> None:
    """Track consecutive failed password logins; lock after MAX_LOGIN_ATTEMPTS."""
    if not user:
        return
    if success:
        if user.login_attempts or user.login_locked_until:
            user.login_attempts = 0
            user.login_locked_until = None
            db_session.commit()
        return
    user.login_attempts = (user.login_attempts or 0) + 1
    if user.login_attempts >= MAX_LOGIN_ATTEMPTS:
        user.login_locked_until = datetime.utcnow() + timedelta(minutes=LOGIN_LOCKOUT_MINUTES)
        user.login_attempts = 0
    db_session.commit()


def send_sms(phone: str, message: str) -> None:
    """Send SMS via Twilio. Falls back to stdout if credentials are not configured."""
    from config import TwilioConfig
    if not TwilioConfig.ACCOUNT_SID or not TwilioConfig.AUTH_TOKEN:
        print(f"[SMS fallback] OTP for {phone}: {message}")
        return
    from twilio.rest import Client
    Client(TwilioConfig.ACCOUNT_SID, TwilioConfig.AUTH_TOKEN).messages.create(
        body=message,
        from_=TwilioConfig.FROM_NUMBER,
        to=phone,
    )


def _check_otp(phone: str, otp: str) -> Optional[PhoneVerification]:
    """Returns the PhoneVerification row if `otp` is currently valid
    (matches, unexpired) for `phone`, else None. Shared by verify_otp() and
    reset_password() — both need the identical validity check; neither
    clears the OTP itself, so a caller that only wants to *check* validity
    without consuming the code can call this directly.

    Raises OtpLockedError if this phone has exceeded MAX_OTP_ATTEMPTS wrong
    guesses against the current OTP and is still within the lockout window."""
    record = db_session.exec(
        select(PhoneVerification).where(PhoneVerification.phone == phone)
    ).first()

    if not record or not record.otp:
        return None

    if record.otp_locked_until and datetime.utcnow() < record.otp_locked_until:
        raise OtpLockedError(
            f"Too many incorrect attempts. Try again after "
            f"{record.otp_locked_until.isoformat()}."
        )

    if record.otp_expires_at and datetime.utcnow() > record.otp_expires_at:
        return None

    if record.otp != otp:
        record.otp_attempts = (record.otp_attempts or 0) + 1
        if record.otp_attempts >= MAX_OTP_ATTEMPTS:
            record.otp_locked_until = datetime.utcnow() + timedelta(
                minutes=OTP_LOCKOUT_MINUTES
            )
        db_session.commit()
        return None

    record.otp_attempts = 0
    record.otp_locked_until = None
    return record


def verify_otp(phone: str, otp: str) -> bool:
    """Verify OTP for the given phone number."""
    record = _check_otp(phone, otp)
    if not record:
        return False

    record.is_phone_verified = True
    record.otp = None
    record.otp_expires_at = None
    db_session.commit()

    return True


def reset_password(phone: str, otp: str, new_password: str) -> bool:
    """Set a new password after independently re-validating the OTP —
    the unauthenticated counterpart to /user/change-password, for a user
    who by definition doesn't have a JWT (they forgot their password).
    Deliberately does not depend on verify_otp() having already been
    called: that clears the OTP on success, and this needs the same code
    to still be valid at the moment the reset actually happens."""
    record = _check_otp(phone, otp)
    if not record:
        return False

    record.password = hash_password(new_password)
    record.is_phone_verified = True
    record.otp = None
    record.otp_expires_at = None
    db_session.commit()

    return True


def get_user_by_phone(phone: str):
    """Get user by phone number."""
    return db_session.exec(
        select(PhoneVerification).where(PhoneVerification.phone == phone)
    ).first()


def send_sms_via_sns(phone: str, message: str):
    """Send SMS via AWS SNS."""
    sns_client = boto3.client(
        "sns",
        region_name=os.environ.get("AWS_REGION", "us-east-1"),
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY"),
    )

    try:
        response = sns_client.publish(
            PhoneNumber=phone,
            Message=message,
            MessageAttributes={
                'AWS.SNS.SMS.SMSType': {
                    'DataType': 'String',
                    'StringValue': 'Transactional',
                }
            },
        )
        print(f"SMS sent successfully. Message ID: {response['MessageId']}")
        return response
    except ClientError as e:
        print(f"Error sending SMS: {e.response['Error']['Message']}")
        raise e
