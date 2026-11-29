"""send-otp throttle, register guard, login lockout, secrets-based OTP."""
from datetime import datetime, timedelta

import pytest
from sqlmodel import select

from api.helpers import auth_helper
from models.db import db_session
from models.entity.phone_verification import PhoneVerification
from tests.integration.helpers import (
    PASSWORD,
    _otp_and_verify,
    _register,
    client,
)


def _row(phone):
    db_session.expire_all()
    return db_session.exec(
        select(PhoneVerification).where(PhoneVerification.phone == phone)
    ).first()


@pytest.mark.real_otp_throttle
class TestSendOtpThrottle:
    def test_second_send_within_cooldown_is_429(self):
        phone = "+19991000001"
        assert client.post("/user/send-otp", json={"phone": phone}).status_code == 200
        r = client.post("/user/send-otp", json={"phone": phone})
        assert r.status_code == 429

    def test_send_allowed_after_cooldown(self):
        phone = "+19991000002"
        client.post("/user/send-otp", json={"phone": phone})
        row = _row(phone)
        row.otp_last_sent_at = datetime.utcnow() - timedelta(
            seconds=auth_helper.OTP_SEND_COOLDOWN_SECONDS + 1
        )
        db_session.commit()
        assert client.post("/user/send-otp", json={"phone": phone}).status_code == 200

    def test_hourly_cap(self):
        phone = "+19991000003"
        for i in range(auth_helper.OTP_SENDS_PER_HOUR):
            row = _row(phone)
            if row:  # skip the cooldown, not the hourly cap
                row.otp_last_sent_at = datetime.utcnow() - timedelta(minutes=5)
                db_session.commit()
            assert client.post("/user/send-otp", json={"phone": phone}).status_code == 200
        row = _row(phone)
        row.otp_last_sent_at = datetime.utcnow() - timedelta(minutes=5)
        db_session.commit()
        assert client.post("/user/send-otp", json={"phone": phone}).status_code == 429

    def test_hourly_window_resets(self):
        phone = "+19991000004"
        client.post("/user/send-otp", json={"phone": phone})
        row = _row(phone)
        row.otp_send_count = auth_helper.OTP_SENDS_PER_HOUR
        row.otp_send_window_start = datetime.utcnow() - timedelta(hours=2)
        row.otp_last_sent_at = datetime.utcnow() - timedelta(hours=2)
        db_session.commit()
        assert client.post("/user/send-otp", json={"phone": phone}).status_code == 200


class TestRegisteredAccountProtection:
    def test_send_otp_does_not_unverify_registered_account(self):
        phone = "+19991000010"
        _otp_and_verify(phone)
        _register(phone, "user")
        client.post("/user/send-otp", json={"phone": phone})
        assert _row(phone).is_phone_verified is True

    def test_register_rejected_for_existing_account(self):
        phone = "+19991000011"
        _otp_and_verify(phone)
        _register(phone, "user")
        _otp_and_verify(phone)  # attacker with a fresh OTP
        r = client.post(
            "/user/register",
            json={"phone": phone, "entity_type": "store", "password": "AttackerPass1!"},
        )
        assert r.status_code == 409
        # Original password and role untouched.
        r = client.post("/user/login", json={"phone": phone, "password": PASSWORD})
        assert r.status_code == 200
        assert _row(phone).entity_type == "user"


class TestLoginLockout:
    def _setup(self, phone):
        _otp_and_verify(phone)
        _register(phone, "user")

    def test_locks_after_max_failures(self):
        phone = "+19991000020"
        self._setup(phone)
        for _ in range(auth_helper.MAX_LOGIN_ATTEMPTS):
            r = client.post("/user/login", json={"phone": phone, "password": "wrong"})
            assert r.status_code == 401
        # Even the right password is refused while locked.
        r = client.post("/user/login", json={"phone": phone, "password": PASSWORD})
        assert r.status_code == 429

    def test_success_resets_counter(self):
        phone = "+19991000021"
        self._setup(phone)
        for _ in range(auth_helper.MAX_LOGIN_ATTEMPTS - 1):
            client.post("/user/login", json={"phone": phone, "password": "wrong"})
        assert client.post(
            "/user/login", json={"phone": phone, "password": PASSWORD}
        ).status_code == 200
        for _ in range(auth_helper.MAX_LOGIN_ATTEMPTS - 1):
            client.post("/user/login", json={"phone": phone, "password": "wrong"})
        assert client.post(
            "/user/login", json={"phone": phone, "password": PASSWORD}
        ).status_code == 200

    def test_lock_expires(self):
        phone = "+19991000022"
        self._setup(phone)
        for _ in range(auth_helper.MAX_LOGIN_ATTEMPTS):
            client.post("/user/login", json={"phone": phone, "password": "wrong"})
        row = _row(phone)
        row.login_locked_until = datetime.utcnow() - timedelta(seconds=1)
        db_session.commit()
        assert client.post(
            "/user/login", json={"phone": phone, "password": PASSWORD}
        ).status_code == 200

    def test_unregistered_phone_is_401_not_500(self):
        phone = "+19991000023"
        client.post("/user/send-otp", json={"phone": phone})  # password == ""
        r = client.post("/user/login", json={"phone": phone, "password": "x"})
        assert r.status_code == 401


def test_generate_otp_is_six_digits():
    for _ in range(50):
        otp = auth_helper.generate_otp(6)
        assert len(otp) == 6 and otp.isdigit()
