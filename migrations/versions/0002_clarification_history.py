from alembic import op


revision = "0002_clarification_history"
down_revision = "0001_learning"


def upgrade():
    op.execute("""
        ALTER TABLE breakthings.courses ADD COLUMN clarification_history jsonb NOT NULL DEFAULT '[]';
        UPDATE breakthings.courses
        SET clarification_history = jsonb_build_array(
            jsonb_build_object('revision', NULL, 'question', NULL, 'reply', intake_reply)
        )
        WHERE intake_reply IS NOT NULL;
    """)


def downgrade():
    op.drop_column("courses", "clarification_history", schema="breakthings")
