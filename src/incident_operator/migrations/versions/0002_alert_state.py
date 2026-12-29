"""incidents.alert_state, alert_state_since: what Alertmanager's alert list says about an open incident's alert

Until now an incident counted as firing for as long as no resolve notice had arrived. That is wrong for an alert
silenced in Alertmanager (it stops notifying and never sends the resolve) and for a notice that was missed. The
operator now reads Alertmanager's list and records firing, muted or gone here (alerts.py, Store.reconcile_alerts).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-29
"""
import sqlalchemy as sa
from alembic import op

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('incidents', sa.Column('alert_state', sa.Text(), nullable=True))
    op.add_column('incidents', sa.Column('alert_state_since', sa.DateTime(timezone=True), nullable=True))
    # Autogenerate doesn't see CHECK constraints (docs/database.md): written by hand, from states.AlertState.
    op.create_check_constraint('incidents_alert_state_check', 'incidents',
                               "alert_state IN ('firing', 'muted', 'gone')")


def downgrade() -> None:
    op.drop_constraint('incidents_alert_state_check', 'incidents', type_='check')
    op.drop_column('incidents', 'alert_state_since')
    op.drop_column('incidents', 'alert_state')
