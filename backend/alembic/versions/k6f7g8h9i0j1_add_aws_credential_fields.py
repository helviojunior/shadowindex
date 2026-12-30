"""add_aws_credential_fields

Adiciona suporte ao tipo de credencial AWS (Amazon S3 e compatíveis) na tabela
credentials: Access Key ID, Secret Access Key e um cache (JSON em texto) com os
dados da conta coletados durante a verificação, para visualização offline.

Revision ID: k6f7g8h9i0j1
Revises: j5e6f7g8h9i0
Create Date: 2026-12-29

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'k6f7g8h9i0j1'
down_revision: Union[str, Sequence[str], None] = 'j5e6f7g8h9i0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(bind, table: str, column: str) -> bool:
    inspector = sa.inspect(bind)
    return column in {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    """Upgrade schema."""
    bind = op.get_bind()
    with op.batch_alter_table('credentials', schema=None) as batch_op:
        if not _has_column(bind, 'credentials', 'aws_access_key_id'):
            batch_op.add_column(sa.Column('aws_access_key_id', sa.String(), nullable=True))
        if not _has_column(bind, 'credentials', 'aws_secret_access_key'):
            batch_op.add_column(sa.Column('aws_secret_access_key', sa.String(), nullable=True))
        if not _has_column(bind, 'credentials', 'aws_account_info'):
            batch_op.add_column(sa.Column('aws_account_info', sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('credentials', schema=None) as batch_op:
        batch_op.drop_column('aws_account_info')
        batch_op.drop_column('aws_secret_access_key')
        batch_op.drop_column('aws_access_key_id')
