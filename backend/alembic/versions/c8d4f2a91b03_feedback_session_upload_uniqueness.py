"""Add explicit feedback session binding, unique photo object keys, and persistent upload authorizations

Revision ID: c8d4f2a91b03
Revises: bd1e5a3970b2
Create Date: 2026-12-18 03:30:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c8d4f2a91b03'
down_revision: Union[str, Sequence[str], None] = 'bd1e5a3970b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('feedbacks') as batch_op:
        batch_op.add_column(sa.Column('session_id', sa.Integer(), nullable=True))
        batch_op.create_index(op.f('ix_feedbacks_session_id'), ['session_id'], unique=False)
        batch_op.create_foreign_key(
            'fk_feedbacks_session_id_table_sessions',
            'table_sessions',
            ['session_id'],
            ['id'],
        )

    with op.batch_alter_table('feedback_photos') as batch_op:
        batch_op.add_column(sa.Column('object_key', sa.String(length=500), nullable=True))
        batch_op.create_index(op.f('ix_feedback_photos_object_key'), ['object_key'], unique=True)

    op.create_table(
        'feedback_photo_uploads',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('object_key', sa.String(length=500), nullable=False),
        sa.Column('restaurant_id', sa.Integer(), nullable=False),
        sa.Column('table_session_id', sa.Integer(), nullable=True),
        sa.Column('table_id', sa.Integer(), nullable=True),
        sa.Column('uploaded_by_user_id', sa.Integer(), nullable=True),
        sa.Column('token_jti', sa.String(length=64), nullable=False),
        sa.Column('is_consumed', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
        sa.ForeignKeyConstraint(['restaurant_id'], ['restaurants.id']),
        sa.ForeignKeyConstraint(['table_session_id'], ['table_sessions.id']),
        sa.ForeignKeyConstraint(['table_id'], ['tables.id']),
        sa.ForeignKeyConstraint(['uploaded_by_user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_feedback_photo_uploads_id'), 'feedback_photo_uploads', ['id'], unique=False)
    op.create_index(op.f('ix_feedback_photo_uploads_object_key'), 'feedback_photo_uploads', ['object_key'], unique=True)
    op.create_index(op.f('ix_feedback_photo_uploads_restaurant_id'), 'feedback_photo_uploads', ['restaurant_id'], unique=False)
    op.create_index(op.f('ix_feedback_photo_uploads_table_session_id'), 'feedback_photo_uploads', ['table_session_id'], unique=False)
    op.create_index(op.f('ix_feedback_photo_uploads_table_id'), 'feedback_photo_uploads', ['table_id'], unique=False)
    op.create_index(op.f('ix_feedback_photo_uploads_uploaded_by_user_id'), 'feedback_photo_uploads', ['uploaded_by_user_id'], unique=False)
    op.create_index(op.f('ix_feedback_photo_uploads_token_jti'), 'feedback_photo_uploads', ['token_jti'], unique=True)


def downgrade() -> None:
    op.drop_index(op.f('ix_feedback_photo_uploads_token_jti'), table_name='feedback_photo_uploads')
    op.drop_index(op.f('ix_feedback_photo_uploads_uploaded_by_user_id'), table_name='feedback_photo_uploads')
    op.drop_index(op.f('ix_feedback_photo_uploads_table_id'), table_name='feedback_photo_uploads')
    op.drop_index(op.f('ix_feedback_photo_uploads_table_session_id'), table_name='feedback_photo_uploads')
    op.drop_index(op.f('ix_feedback_photo_uploads_restaurant_id'), table_name='feedback_photo_uploads')
    op.drop_index(op.f('ix_feedback_photo_uploads_object_key'), table_name='feedback_photo_uploads')
    op.drop_index(op.f('ix_feedback_photo_uploads_id'), table_name='feedback_photo_uploads')
    op.drop_table('feedback_photo_uploads')

    with op.batch_alter_table('feedback_photos') as batch_op:
        batch_op.drop_index(op.f('ix_feedback_photos_object_key'))
        batch_op.drop_column('object_key')

    with op.batch_alter_table('feedbacks') as batch_op:
        batch_op.drop_constraint('fk_feedbacks_session_id_table_sessions', type_='foreignkey')
        batch_op.drop_index(op.f('ix_feedbacks_session_id'))
        batch_op.drop_column('session_id')
