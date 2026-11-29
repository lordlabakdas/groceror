"""
Top-level pytest configuration and session-scoped fixtures.

Fixtures defined here are available to all tests under tests/.
"""
import pytest

from tests._client import client as _shared_client


@pytest.fixture(scope="session")
def client():
    """Session-scoped TestClient shared across all test files.

    Returns the same instance used by integration helpers so that only
    one portal thread (and one DB connection) is active during the run.
    """
    return _shared_client


# Most tests (including module/class-scoped setup fixtures, which run before any
# function-scoped fixture) re-send OTPs for the same phone back-to-back; the
# real send-otp cooldown/hourly cap would 429 them. Relax it for the whole
# session at import time; tests that exercise the throttle itself opt back in
# with @pytest.mark.real_otp_throttle.
from api.helpers import auth_helper as _auth_helper  # noqa: E402

_REAL_THROTTLE = (_auth_helper.OTP_SEND_COOLDOWN_SECONDS, _auth_helper.OTP_SENDS_PER_HOUR)
_auth_helper.OTP_SEND_COOLDOWN_SECONDS = 0
_auth_helper.OTP_SENDS_PER_HOUR = 10_000


@pytest.fixture(autouse=True)
def _real_otp_throttle_for_marked_tests(request, monkeypatch):
    if request.node.get_closest_marker("real_otp_throttle"):
        monkeypatch.setattr(_auth_helper, "OTP_SEND_COOLDOWN_SECONDS", _REAL_THROTTLE[0])
        monkeypatch.setattr(_auth_helper, "OTP_SENDS_PER_HOUR", _REAL_THROTTLE[1])


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_otp_throttle: run with the real send-otp cooldown/hourly cap"
    )
