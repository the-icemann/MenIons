"""Rider self-onboarding, bikes and the roster, shifts, GPS check-ins, bike handovers.

- rider_applications: riders who applied on WhatsApp, waiting for an admin
- bikes; riders.bike_id and riders.rotation_group make the roster (fortnightly rotation)
- shifts: one row per stretch of work; check_ins: GPS check-ins from the one-time link
- bike_checks, bike_photos: the bike's state at each return and receive
- bikes.spiro_id, and each rider's home area and guarantor (from the application)
- rider_events: the activity trail, append-only like order_events

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-30 17:22:34.641826
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('bikes',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('code', sa.String(length=16), nullable=False),
    sa.Column('plate', sa.String(length=16), nullable=True),
    sa.Column('spiro_id', sa.String(length=40), nullable=True),
    sa.Column('active', sa.Boolean(), server_default='true', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_bikes')),
    sa.UniqueConstraint('code', name=op.f('uq_bikes_code'))
    )
    op.create_table('rider_applications',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('phone', sa.String(length=16), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('permit_number', sa.String(length=32), nullable=True),
    sa.Column('national_id', sa.String(length=32), nullable=True),
    sa.Column('plate', sa.String(length=16), nullable=True),
    sa.Column('home_area', sa.Text(), nullable=True),
    sa.Column('guarantor_name', sa.Text(), nullable=True),
    sa.Column('guarantor_phone', sa.String(length=16), nullable=True),
    sa.Column('photos', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('privacy_accepted_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('submitted_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('decided_by', sa.Text(), nullable=True),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('review_token', sa.String(length=64), nullable=False),
    sa.Column('purged_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status IN ('SUBMITTED', 'APPROVED', 'REJECTED')", name=op.f('ck_rider_applications_status')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_rider_applications'))
    )
    op.create_index(op.f('ix_rider_applications_phone'), 'rider_applications', ['phone'], unique=False)
    op.create_index('uq_rider_applications_one_open', 'rider_applications', ['phone'], unique=True, postgresql_where=sa.text("status = 'SUBMITTED'"))
    op.create_table('shifts',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('rider_id', sa.Integer(), nullable=False),
    sa.Column('bike_id', sa.Integer(), nullable=True),
    sa.Column('kind', sa.String(length=8), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('scheduled_start', sa.DateTime(timezone=True), nullable=True),
    sa.Column('scheduled_end', sa.DateTime(timezone=True), nullable=True),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('start_source', sa.String(length=16), nullable=False),
    sa.Column('late_minutes', sa.Integer(), nullable=True),
    sa.Column('last_activity_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('end_reason', sa.String(length=16), nullable=True),
    sa.CheckConstraint("end_reason IS NULL OR end_reason IN ('button', 'handover', 'not_working', 'idle', 'day_end', 'admin')", name=op.f('ck_shifts_end_reason')),
    sa.CheckConstraint("kind IN ('day', 'evening', 'extra')", name=op.f('ck_shifts_kind')),
    sa.CheckConstraint("start_source IN ('message', 'button', 'job', 'admin')", name=op.f('ck_shifts_start_source')),
    sa.CheckConstraint('(ended_at IS NULL) = (end_reason IS NULL)', name=op.f('ck_shifts_ended_has_reason')),
    sa.ForeignKeyConstraint(['bike_id'], ['bikes.id'], name=op.f('fk_shifts_bike_id_bikes')),
    sa.ForeignKeyConstraint(['rider_id'], ['riders.id'], name=op.f('fk_shifts_rider_id_riders')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_shifts'))
    )
    op.create_index(op.f('ix_shifts_day'), 'shifts', ['day'], unique=False)
    op.create_index(op.f('ix_shifts_rider_id'), 'shifts', ['rider_id'], unique=False)
    op.create_index('uq_shifts_one_open', 'shifts', ['rider_id'], unique=True, postgresql_where=sa.text('ended_at IS NULL'))
    op.create_table('bike_checks',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('bike_id', sa.Integer(), nullable=False),
    sa.Column('rider_id', sa.Integer(), nullable=False),
    sa.Column('shift_id', sa.Integer(), nullable=True),
    sa.Column('kind', sa.String(length=8), nullable=False),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('battery_pct', sa.Integer(), nullable=True),
    sa.Column('ok', sa.Boolean(), server_default='true', nullable=False),
    sa.Column('note', sa.Text(), nullable=True),
    sa.Column('after_check_id', sa.Integer(), nullable=True),
    sa.CheckConstraint("kind IN ('return', 'receive')", name=op.f('ck_bike_checks_kind')),
    sa.CheckConstraint('battery_pct IS NULL OR battery_pct BETWEEN 0 AND 100', name=op.f('ck_bike_checks_battery_pct_range')),
    sa.ForeignKeyConstraint(['after_check_id'], ['bike_checks.id'], name=op.f('fk_bike_checks_after_check_id_bike_checks')),
    sa.ForeignKeyConstraint(['bike_id'], ['bikes.id'], name=op.f('fk_bike_checks_bike_id_bikes')),
    sa.ForeignKeyConstraint(['rider_id'], ['riders.id'], name=op.f('fk_bike_checks_rider_id_riders')),
    sa.ForeignKeyConstraint(['shift_id'], ['shifts.id'], name=op.f('fk_bike_checks_shift_id_shifts')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_bike_checks'))
    )
    op.create_index(op.f('ix_bike_checks_bike_id'), 'bike_checks', ['bike_id'], unique=False)
    op.create_index(op.f('ix_bike_checks_rider_id'), 'bike_checks', ['rider_id'], unique=False)
    op.create_table('check_ins',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('rider_id', sa.Integer(), nullable=False),
    sa.Column('shift_id', sa.Integer(), nullable=True),
    sa.Column('purpose', sa.String(length=16), nullable=False),
    sa.Column('token', sa.String(length=64), nullable=False),
    sa.Column('requested_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('reminded_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('done_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('lat', sa.Float(), nullable=True),
    sa.Column('lng', sa.Float(), nullable=True),
    sa.Column('accuracy_m', sa.Float(), nullable=True),
    sa.ForeignKeyConstraint(['rider_id'], ['riders.id'], name=op.f('fk_check_ins_rider_id_riders')),
    sa.ForeignKeyConstraint(['shift_id'], ['shifts.id'], name=op.f('fk_check_ins_shift_id_shifts')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_check_ins')),
    sa.UniqueConstraint('token', name=op.f('uq_check_ins_token'))
    )
    op.create_index(op.f('ix_check_ins_rider_id'), 'check_ins', ['rider_id'], unique=False)
    op.create_index(op.f('ix_check_ins_shift_id'), 'check_ins', ['shift_id'], unique=False)
    op.create_table('rider_events',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('kind', sa.String(length=40), nullable=False),
    sa.Column('rider_id', sa.Integer(), nullable=True),
    sa.Column('bike_id', sa.Integer(), nullable=True),
    sa.Column('shift_id', sa.Integer(), nullable=True),
    sa.Column('order_id', sa.Integer(), nullable=True),
    sa.Column('actor', sa.String(length=16), nullable=False),
    sa.Column('actor_id', sa.Text(), nullable=True),
    sa.Column('data', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.ForeignKeyConstraint(['bike_id'], ['bikes.id'], name=op.f('fk_rider_events_bike_id_bikes')),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], name=op.f('fk_rider_events_order_id_orders')),
    sa.ForeignKeyConstraint(['rider_id'], ['riders.id'], name=op.f('fk_rider_events_rider_id_riders')),
    sa.ForeignKeyConstraint(['shift_id'], ['shifts.id'], name=op.f('fk_rider_events_shift_id_shifts')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_rider_events'))
    )
    op.create_index(op.f('ix_rider_events_at'), 'rider_events', ['at'], unique=False)
    op.create_index(op.f('ix_rider_events_kind'), 'rider_events', ['kind'], unique=False)
    op.create_index(op.f('ix_rider_events_rider_id'), 'rider_events', ['rider_id'], unique=False)
    op.create_table('bike_photos',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('bike_check_id', sa.Integer(), nullable=False),
    sa.Column('url', sa.Text(), nullable=False),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['bike_check_id'], ['bike_checks.id'], name=op.f('fk_bike_photos_bike_check_id_bike_checks')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_bike_photos'))
    )
    op.create_index(op.f('ix_bike_photos_bike_check_id'), 'bike_photos', ['bike_check_id'], unique=False)
    op.add_column('riders', sa.Column('bike_id', sa.Integer(), nullable=True))
    op.add_column('riders', sa.Column('rotation_group', sa.String(length=1), nullable=True))
    op.add_column('riders', sa.Column('checkin_waived_on', sa.Date(), nullable=True))
    op.add_column('riders', sa.Column('home_area', sa.Text(), nullable=True))
    op.add_column('riders', sa.Column('guarantor_name', sa.Text(), nullable=True))
    op.add_column('riders', sa.Column('guarantor_phone', sa.String(length=16), nullable=True))
    op.create_index(op.f('ix_riders_bike_id'), 'riders', ['bike_id'], unique=False)
    op.create_foreign_key(op.f('fk_riders_bike_id_bikes'), 'riders', 'bikes', ['bike_id'], ['id'])
    op.create_check_constraint(op.f('ck_riders_rotation_group'), 'riders', "rotation_group IN ('A', 'B')")
    # reject_change() comes from 0001.
    op.execute(
        "CREATE TRIGGER rider_events_append_only BEFORE UPDATE OR DELETE ON rider_events "
        "FOR EACH ROW EXECUTE FUNCTION reject_change()"
    )
    op.execute(
        "CREATE TRIGGER rider_events_no_truncate BEFORE TRUNCATE ON rider_events "
        "FOR EACH STATEMENT EXECUTE FUNCTION reject_change()"
    )


def downgrade() -> None:
    op.drop_constraint(op.f('ck_riders_rotation_group'), 'riders', type_='check')
    op.drop_constraint(op.f('fk_riders_bike_id_bikes'), 'riders', type_='foreignkey')
    op.drop_index(op.f('ix_riders_bike_id'), table_name='riders')
    op.drop_column('riders', 'guarantor_phone')
    op.drop_column('riders', 'guarantor_name')
    op.drop_column('riders', 'home_area')
    op.drop_column('riders', 'checkin_waived_on')
    op.drop_column('riders', 'rotation_group')
    op.drop_column('riders', 'bike_id')
    op.drop_index(op.f('ix_bike_photos_bike_check_id'), table_name='bike_photos')
    op.drop_table('bike_photos')
    op.drop_index(op.f('ix_rider_events_rider_id'), table_name='rider_events')
    op.drop_index(op.f('ix_rider_events_kind'), table_name='rider_events')
    op.drop_index(op.f('ix_rider_events_at'), table_name='rider_events')
    op.drop_table('rider_events')
    op.drop_index(op.f('ix_check_ins_shift_id'), table_name='check_ins')
    op.drop_index(op.f('ix_check_ins_rider_id'), table_name='check_ins')
    op.drop_table('check_ins')
    op.drop_index(op.f('ix_bike_checks_rider_id'), table_name='bike_checks')
    op.drop_index(op.f('ix_bike_checks_bike_id'), table_name='bike_checks')
    op.drop_table('bike_checks')
    op.drop_index('uq_shifts_one_open', table_name='shifts', postgresql_where=sa.text('ended_at IS NULL'))
    op.drop_index(op.f('ix_shifts_rider_id'), table_name='shifts')
    op.drop_index(op.f('ix_shifts_day'), table_name='shifts')
    op.drop_table('shifts')
    op.drop_index('uq_rider_applications_one_open', table_name='rider_applications', postgresql_where=sa.text("status = 'SUBMITTED'"))
    op.drop_index(op.f('ix_rider_applications_phone'), table_name='rider_applications')
    op.drop_table('rider_applications')
    op.drop_table('bikes')
