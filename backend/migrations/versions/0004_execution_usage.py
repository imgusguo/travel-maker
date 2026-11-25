"""Execution reservation and audit fields; retain frozen 0001/0002/0003."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision='0004_execution_usage'
down_revision='0003_run_result_source'
branch_labels=None
depends_on=None


def upgrade():
    op.add_column('usage_records',sa.Column('dispatch_kind',sa.String(16),nullable=False,server_default='LEGACY'))
    op.add_column('usage_records',sa.Column('reserved_input_tokens',sa.BigInteger(),nullable=False,server_default='0'))
    op.add_column('usage_records',sa.Column('reserved_output_tokens',sa.BigInteger(),nullable=False,server_default='0'))
    op.add_column('usage_records',sa.Column('request_hash',sa.String(64)))
    op.add_column('usage_records',sa.Column('audit_json',JSONB(none_as_null=True)))
    op.create_check_constraint('ck_usage_dispatch','usage_records',"dispatch_kind IN ('LEGACY','OUTBOUND','CACHE','COALESCED','REJECTED')")
    op.create_check_constraint('ck_usage_reservation','usage_records',"reserved_input_tokens>=0 AND reserved_output_tokens>=0 AND (request_hash IS NULL OR request_hash ~ '^[0-9a-f]{64}$')")
    op.create_check_constraint('ck_usage_audit','usage_records',"audit_json IS NULL OR tm_snapshot_valid(audit_json)")


def downgrade():
    raise RuntimeError('Execution accounting is durable; use a reviewed forward migration')
