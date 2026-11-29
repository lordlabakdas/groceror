"""add send-otp throttle and password-login lockout fields to phoneverification

Revision ID: b8d4f0a2c6e1
Revises: a7c3e9f1b5d2
Create Date: 2026-11-29

"""
from alembic import op

revision = "b8d4f0a2c6e1"
down_revision = "a7c3e9f1b5d2"
branch_labels = None
depends_on = None

_COLUMNS = [
    ("otp_last_sent_at", "TIMESTAMP"),
    ("otp_send_window_start", "TIMESTAMP"),
    ("otp_send_count", "INTEGER NOT NULL DEFAULT 0"),
    ("login_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("login_locked_until", "TIMESTAMP"),
]


def upgrade() -> None:
    for name, ddl in _COLUMNS:
        op.execute(f"ALTER TABLE phoneverification ADD COLUMN IF NOT EXISTS {name} {ddl}")


def downgrade() -> None:
    for name, _ in reversed(_COLUMNS):
        op.execute(f"ALTER TABLE phoneverification DROP COLUMN IF EXISTS {name}")
