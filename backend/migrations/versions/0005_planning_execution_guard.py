"""Persist the filesystem lock scope across loss of PostgreSQL sessions."""
import sqlalchemy as sa
from alembic import op

revision = '0005_planning_execution_guard'
down_revision = '0004_execution_usage'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'planning_execution_guard',
        sa.Column('singleton', sa.Boolean(), primary_key=True),
        sa.Column('lock_scope', sa.String(32), nullable=False),
        sa.CheckConstraint('singleton', name='ck_planning_guard_singleton'),
    )


def downgrade():
    raise RuntimeError('Stop and review the planning owner before removing its execution guard')
