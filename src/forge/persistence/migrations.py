"""运行仓储迁移，按版本追加。每条 SQL 由调用方在同一事务内执行。"""

MIGRATIONS = (
    (  # v1  运行和消息
        """CREATE TABLE runtime_runs (
            run_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK (revision >= 0),
            status TEXT NOT NULL,
            payload_json TEXT NOT NULL
        )""",
        """CREATE INDEX idx_runtime_runs_session
        ON runtime_runs (session_id, status)""",
        """CREATE TABLE session_messages (
            session_id TEXT NOT NULL,
            sequence INTEGER NOT NULL CHECK (sequence > 0),
            message_id TEXT NOT NULL UNIQUE,
            run_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            PRIMARY KEY (session_id, sequence),
            FOREIGN KEY (run_id)
                REFERENCES runtime_runs (run_id)
                ON DELETE RESTRICT
        )""",
        """CREATE INDEX idx_session_messages_run
        ON session_messages (run_id, sequence)""",
    ),
    (  # v2  工具执行账本
        """CREATE TABLE tool_invocations (
            run_id TEXT NOT NULL,
            tool_call_id TEXT NOT NULL,
            assistant_message_id TEXT NOT NULL,
            call_index INTEGER NOT NULL CHECK (call_index >= 0),
            name TEXT NOT NULL,
            arguments_sha256 TEXT NOT NULL CHECK (length(arguments_sha256) = 64),
            replay_safe INTEGER NOT NULL CHECK (replay_safe IN (0, 1)),
            status TEXT NOT NULL CHECK (
                status IN ('prepared', 'executing', 'succeeded', 'failed')
            ),
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            result_message_id TEXT,
            result_json TEXT,
            PRIMARY KEY (run_id, tool_call_id),
            UNIQUE (run_id, assistant_message_id, call_index),
            FOREIGN KEY (run_id)
                REFERENCES runtime_runs (run_id)
                ON DELETE RESTRICT,
            FOREIGN KEY (assistant_message_id)
                REFERENCES session_messages (message_id)
                ON DELETE RESTRICT,
            FOREIGN KEY (result_message_id)
                REFERENCES session_messages (message_id)
                ON DELETE RESTRICT,
            CHECK (
                (status = 'prepared' AND started_at IS NULL
                 AND finished_at IS NULL AND result_message_id IS NULL
                 AND result_json IS NULL)
                OR
                (status = 'executing' AND started_at IS NOT NULL
                 AND finished_at IS NULL AND result_message_id IS NULL
                 AND result_json IS NULL)
                OR
                (status = 'succeeded' AND started_at IS NOT NULL
                 AND finished_at IS NOT NULL AND result_message_id IS NOT NULL
                 AND result_json IS NOT NULL)
                OR
                (status = 'failed' AND finished_at IS NOT NULL
                 AND result_message_id IS NOT NULL AND result_json IS NOT NULL)
            )
        )""",
        """CREATE INDEX idx_tool_invocations_run_status
        ON tool_invocations (run_id, status, created_at)""",
    ),
    (  # v3  Worker 和运行租约
        """CREATE TABLE runtime_workers (
            worker_id TEXT PRIMARY KEY,
            lease_token TEXT NOT NULL,
            registered_at TEXT NOT NULL,
            heartbeat_at TEXT NOT NULL,
            lease_expires_at TEXT NOT NULL
        )""",
        """CREATE INDEX idx_runtime_workers_expiry
        ON runtime_workers (lease_expires_at)""",
        """CREATE TABLE runtime_run_leases (
            run_id TEXT PRIMARY KEY,
            worker_id TEXT NOT NULL,
            worker_lease_token TEXT NOT NULL,
            lease_token TEXT NOT NULL,
            generation INTEGER NOT NULL CHECK (generation > 0),
            acquired_at TEXT NOT NULL,
            heartbeat_at TEXT NOT NULL,
            lease_expires_at TEXT NOT NULL,
            FOREIGN KEY (run_id)
                REFERENCES runtime_runs (run_id)
                ON DELETE RESTRICT,
            FOREIGN KEY (worker_id)
                REFERENCES runtime_workers (worker_id)
                ON DELETE RESTRICT
        )""",
        """CREATE INDEX idx_runtime_run_leases_expiry
        ON runtime_run_leases (lease_expires_at, worker_id)""",
    ),
    (  # v4  重建执行表以修改 CHECK 约束，保留原记录
        "ALTER TABLE tool_invocations RENAME TO tool_invocations_v3",
        """CREATE TABLE tool_invocations (
            run_id TEXT NOT NULL,
            tool_call_id TEXT NOT NULL,
            assistant_message_id TEXT NOT NULL,
            call_index INTEGER NOT NULL CHECK (call_index >= 0),
            name TEXT NOT NULL,
            arguments_sha256 TEXT NOT NULL CHECK (length(arguments_sha256) = 64),
            replay_safe INTEGER NOT NULL CHECK (replay_safe IN (0, 1)),
            status TEXT NOT NULL CHECK (
                status IN (
                    'prepared', 'executing', 'not_executed', 'succeeded', 'failed'
                )
            ),
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            result_message_id TEXT,
            result_json TEXT,
            PRIMARY KEY (run_id, tool_call_id),
            UNIQUE (run_id, assistant_message_id, call_index),
            FOREIGN KEY (run_id)
                REFERENCES runtime_runs (run_id)
                ON DELETE RESTRICT,
            FOREIGN KEY (assistant_message_id)
                REFERENCES session_messages (message_id)
                ON DELETE RESTRICT,
            FOREIGN KEY (result_message_id)
                REFERENCES session_messages (message_id)
                ON DELETE RESTRICT,
            CHECK (
                (status = 'prepared' AND started_at IS NULL
                 AND finished_at IS NULL AND result_message_id IS NULL
                 AND result_json IS NULL)
                OR
                (status = 'executing' AND started_at IS NOT NULL
                 AND finished_at IS NULL AND result_message_id IS NULL
                 AND result_json IS NULL)
                OR
                (status = 'not_executed' AND replay_safe = 0
                 AND started_at IS NOT NULL AND finished_at IS NOT NULL
                 AND result_message_id IS NULL AND result_json IS NULL)
                OR
                (status = 'succeeded' AND started_at IS NOT NULL
                 AND finished_at IS NOT NULL AND result_message_id IS NOT NULL
                 AND result_json IS NOT NULL)
                OR
                (status = 'failed' AND finished_at IS NOT NULL
                 AND result_message_id IS NOT NULL AND result_json IS NOT NULL)
            )
        )""",
        """INSERT INTO tool_invocations (
            run_id, tool_call_id, assistant_message_id, call_index, name,
            arguments_sha256, replay_safe, status, created_at, started_at,
            finished_at, result_message_id, result_json
        )
        SELECT
            run_id, tool_call_id, assistant_message_id, call_index, name,
            arguments_sha256, replay_safe, status, created_at, started_at,
            finished_at, result_message_id, result_json
        FROM tool_invocations_v3""",
        "DROP TABLE tool_invocations_v3",
        """CREATE INDEX idx_tool_invocations_run_status
        ON tool_invocations (run_id, status, created_at)""",
    ),
    (  # v5  审批
        """CREATE TABLE tool_approvals (
            approval_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            tool_call_id TEXT NOT NULL,
            binding_json TEXT NOT NULL,
            status TEXT NOT NULL CHECK (
                status IN ('pending', 'approved', 'rejected')
            ),
            created_at TEXT NOT NULL,
            resolved_at TEXT,
            reviewer_id TEXT,
            consumed_at TEXT,
            UNIQUE (run_id, tool_call_id),
            FOREIGN KEY (run_id, tool_call_id)
                REFERENCES tool_invocations (run_id, tool_call_id)
                ON DELETE RESTRICT,
            CHECK (
                (status = 'pending' AND resolved_at IS NULL
                 AND reviewer_id IS NULL)
                OR
                (status IN ('approved', 'rejected')
                 AND resolved_at IS NOT NULL AND reviewer_id IS NOT NULL)
            ),
            CHECK (
                consumed_at IS NULL
                OR (status = 'approved' AND resolved_at IS NOT NULL
                    AND consumed_at >= resolved_at)
            )
        )""",
        """CREATE INDEX idx_tool_approvals_run_status
        ON tool_approvals (run_id, status, created_at)""",
    ),
    (  # v6  工作区审查与验证
        """CREATE TABLE workspace_change_reviews (
            review_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            tool_call_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            snapshot_sha256 TEXT NOT NULL
                CHECK (
                    length(snapshot_sha256) = 64
                    AND snapshot_sha256 NOT GLOB '*[^0-9a-f]*'
                ),
            verification_ready INTEGER NOT NULL
                CHECK (verification_ready IN (0, 1)),
            review_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            UNIQUE (run_id, tool_call_id),
            FOREIGN KEY (run_id, tool_call_id)
                REFERENCES tool_invocations (run_id, tool_call_id)
                ON DELETE RESTRICT
        )""",
        """CREATE INDEX idx_workspace_reviews_workspace
        ON workspace_change_reviews (workspace_id, recorded_at, review_id)""",
        """CREATE INDEX idx_workspace_reviews_run
        ON workspace_change_reviews (run_id, recorded_at, review_id)""",
        """CREATE TRIGGER workspace_change_reviews_no_update
        BEFORE UPDATE ON workspace_change_reviews
        BEGIN
            SELECT RAISE(ABORT, 'workspace change review records are immutable');
        END""",
        """CREATE TRIGGER workspace_change_reviews_no_delete
        BEFORE DELETE ON workspace_change_reviews
        BEGIN
            SELECT RAISE(ABORT, 'workspace change review records are immutable');
        END""",
        """CREATE TABLE workspace_change_review_verifications (
            verification_id TEXT PRIMARY KEY,
            review_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            tool_call_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            expected_snapshot_sha256 TEXT NOT NULL
                CHECK (
                    length(expected_snapshot_sha256) = 64
                    AND expected_snapshot_sha256 NOT GLOB '*[^0-9a-f]*'
                ),
            actual_snapshot_sha256 TEXT
                CHECK (
                    actual_snapshot_sha256 IS NULL
                    OR (
                        length(actual_snapshot_sha256) = 64
                        AND actual_snapshot_sha256 NOT GLOB '*[^0-9a-f]*'
                    )
                ),
            verifiable INTEGER NOT NULL CHECK (verifiable IN (0, 1)),
            matches INTEGER CHECK (matches IS NULL OR matches IN (0, 1)),
            reason TEXT,
            verification_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            UNIQUE (run_id, tool_call_id),
            FOREIGN KEY (review_id)
                REFERENCES workspace_change_reviews (review_id)
                ON DELETE RESTRICT,
            FOREIGN KEY (run_id, tool_call_id)
                REFERENCES tool_invocations (run_id, tool_call_id)
                ON DELETE RESTRICT,
            CHECK (
                (verifiable = 1 AND matches IS NOT NULL)
                OR (verifiable = 0 AND matches IS NULL)
            ),
            CHECK (
                (matches = 1 AND reason IS NULL)
                OR (matches = 0 AND reason = 'workspace_changed')
                OR (
                    verifiable = 0
                    AND reason IN (
                        'original_review_not_verifiable',
                        'current_review_not_verifiable'
                    )
                )
            )
        )""",
        """CREATE INDEX idx_workspace_review_verifications_review
        ON workspace_change_review_verifications
            (review_id, recorded_at, verification_id)""",
        """CREATE TRIGGER workspace_review_verifications_no_update
        BEFORE UPDATE ON workspace_change_review_verifications
        BEGIN
            SELECT RAISE(ABORT, 'workspace review verification records are immutable');
        END""",
        """CREATE TRIGGER workspace_review_verifications_no_delete
        BEFORE DELETE ON workspace_change_review_verifications
        BEGIN
            SELECT RAISE(ABORT, 'workspace review verification records are immutable');
        END""",
    ),
    (  # v7  工作区登记
        """CREATE TABLE workspace_registrations (
            workspace_id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            name TEXT NOT NULL,
            name_key TEXT NOT NULL,
            root_path TEXT NOT NULL,
            root_device INTEGER NOT NULL CHECK (root_device >= 0),
            root_inode INTEGER NOT NULL CHECK (root_inode >= 0),
            registered_at TEXT NOT NULL,
            unregistered_at TEXT,
            CHECK (
                unregistered_at IS NULL
                OR unregistered_at >= registered_at
            )
        )""",
        """CREATE UNIQUE INDEX idx_workspace_registrations_owner_name_active
        ON workspace_registrations (owner_id, name_key)
        WHERE unregistered_at IS NULL""",
        """CREATE UNIQUE INDEX idx_workspace_registrations_owner_root_active
        ON workspace_registrations (owner_id, root_path)
        WHERE unregistered_at IS NULL""",
        """CREATE INDEX idx_workspace_registrations_owner_active
        ON workspace_registrations (owner_id, registered_at, workspace_id)
        WHERE unregistered_at IS NULL""",
        """CREATE TRIGGER workspace_registrations_identity_immutable
        BEFORE UPDATE OF
            workspace_id, owner_id, name, name_key, root_path,
            root_device, root_inode, registered_at
        ON workspace_registrations
        BEGIN
            SELECT RAISE(ABORT, 'workspace registration identity is immutable');
        END""",
        """CREATE TRIGGER workspace_registrations_unregister_once
        BEFORE UPDATE OF unregistered_at ON workspace_registrations
        WHEN OLD.unregistered_at IS NOT NULL OR NEW.unregistered_at IS NULL
        BEGIN
            SELECT RAISE(ABORT, 'workspace registration can only be unregistered once');
        END""",
        """CREATE TRIGGER workspace_registrations_no_delete
        BEFORE DELETE ON workspace_registrations
        BEGIN
            SELECT RAISE(ABORT, 'workspace registrations cannot be deleted');
        END""",
    ),
)
