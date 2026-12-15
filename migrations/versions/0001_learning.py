from alembic import op


revision = "0001_learning"
down_revision = None


def upgrade():
    op.execute("SET LOCAL search_path TO breakthings")
    op.execute("""
        CREATE TABLE courses (
            id uuid PRIMARY KEY,
            owner_id uuid NOT NULL,
            creation_key text,
            request jsonb NOT NULL,
            source jsonb NOT NULL,
            title text,
            goal text,
            stage text NOT NULL DEFAULT 'intake',
            clarification text,
            intake_reply text,
            skills jsonb NOT NULL DEFAULT '[]',
            diagnostic jsonb NOT NULL DEFAULT '[]',
            outline jsonb NOT NULL DEFAULT '[]',
            current_lesson_id uuid,
            revision integer NOT NULL DEFAULT 0,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (owner_id, creation_key)
        );
        CREATE INDEX courses_owner_created ON courses (owner_id, created_at DESC);

        CREATE TABLE generation_steps (
            id uuid PRIMARY KEY,
            course_id uuid NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
            revision integer NOT NULL,
            kind text NOT NULL,
            arguments jsonb NOT NULL DEFAULT '{}',
            state text NOT NULL DEFAULT 'queued',
            run_count integer NOT NULL DEFAULT 0,
            retryable boolean NOT NULL DEFAULT false,
            error text,
            updated_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (course_id, revision)
        );

        CREATE TABLE lessons (
            id uuid PRIMARY KEY,
            course_id uuid NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
            generation_id uuid NOT NULL UNIQUE REFERENCES generation_steps(id) ON DELETE CASCADE,
            module_index integer NOT NULL,
            objective_index integer NOT NULL,
            variant text NOT NULL,
            body jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX lessons_course ON lessons (course_id, created_at);

        CREATE TABLE attempts (
            id uuid PRIMARY KEY,
            course_id uuid NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
            kind text NOT NULL,
            target_id uuid NOT NULL,
            answers jsonb NOT NULL,
            feedback jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (course_id, kind, target_id)
        );

        CREATE TABLE skill_evidence (
            sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            course_id uuid NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
            attempt_id uuid NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
            question_id uuid NOT NULL,
            skill_key text NOT NULL,
            correct boolean NOT NULL,
            UNIQUE (course_id, question_id)
        );
        CREATE INDEX skill_evidence_course ON skill_evidence (course_id, skill_key, sequence);
    """)


def downgrade():
    op.execute("SET LOCAL search_path TO breakthings")
    op.execute("DROP TABLE skill_evidence, attempts, lessons, generation_steps, courses")
