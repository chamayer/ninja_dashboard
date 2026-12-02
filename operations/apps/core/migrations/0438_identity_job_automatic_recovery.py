"""Fence identity writes and expose bounded Jobs recovery interfaces."""

from typing import ClassVar

from django.db import migrations

FORWARD_SQL = """
CREATE VIEW operations.v_jobs_recovery_definition_versions WITH (security_barrier = true) AS
SELECT definition_key, definition_digest, handler_version
  FROM operations.job_definition_versions
 WHERE nullif(current_setting('operations.tenant_id', true), '')::bigint = 1;
REVOKE ALL ON operations.v_jobs_recovery_definition_versions
    FROM PUBLIC, operations_app, operations_readonly, ninja_ingest;
GRANT SELECT ON operations.v_jobs_recovery_definition_versions TO ninja_ingest;

CREATE VIEW operations.v_jobs_recovery_assessments WITH (security_barrier = true) AS
SELECT tenant_id, run_id, recovery_mode
  FROM operations.job_recovery_assessments
 WHERE tenant_id = nullif(current_setting('operations.tenant_id', true), '')::bigint;
REVOKE ALL ON operations.v_jobs_recovery_assessments
    FROM PUBLIC, operations_app, operations_readonly, ninja_ingest;
GRANT SELECT ON operations.v_jobs_recovery_assessments TO ninja_ingest;

CREATE VIEW operations.v_identity_recovery_policies WITH (security_barrier = true) AS
SELECT tenant_id, definition_key, definition_digest, recovery_mode
  FROM operations.job_recovery_policies
 WHERE tenant_id = nullif(current_setting('operations.tenant_id', true), '')::bigint
   AND definition_key = 'identity-reassessment';
REVOKE ALL ON operations.v_identity_recovery_policies
    FROM PUBLIC, operations_app, operations_readonly, ninja_ingest;
GRANT SELECT ON operations.v_identity_recovery_policies TO ninja_ingest;

CREATE FUNCTION operations.jobs_fence_identity_disposition_v1(
    p_tenant bigint, p_run uuid, p_claim uuid
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, operations AS $fn$
DECLARE v_cancelled boolean;
BEGIN
    IF p_tenant IS DISTINCT FROM 1 OR p_tenant IS DISTINCT FROM
       nullif(current_setting('operations.tenant_id', true), '')::bigint
       OR p_run IS NULL OR p_claim IS NULL THEN
        RAISE EXCEPTION 'Identity Job fence context is invalid';
    END IF;
    SELECT cancellation_requested_at IS NOT NULL INTO v_cancelled
      FROM operations.operator_job_runs
     WHERE tenant_id = p_tenant AND id = p_run AND job_key = 'identity-reassessment'
       AND contract_version = 1 AND status = 'running' AND claim_token = p_claim
     FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Identity Job is cancelled or fenced'; END IF;
    RETURN NOT v_cancelled;
END
$fn$;
ALTER FUNCTION operations.jobs_fence_identity_disposition_v1(bigint, uuid, uuid)
    OWNER TO operations_migrate;
REVOKE ALL ON FUNCTION operations.jobs_fence_identity_disposition_v1(bigint, uuid, uuid)
    FROM PUBLIC, operations_app, operations_readonly, ninja_ingest;
GRANT EXECUTE ON FUNCTION operations.jobs_fence_identity_disposition_v1(bigint, uuid, uuid)
    TO ninja_ingest;

CREATE FUNCTION operations.jobs_assess_identity_capacity_recovery_v1(p_tenant bigint)
RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, operations AS $fn$
DECLARE v_count bigint;
BEGIN
    IF p_tenant IS DISTINCT FROM 1 OR p_tenant IS DISTINCT FROM
       nullif(current_setting('operations.tenant_id', true), '')::bigint THEN
        RAISE EXCEPTION 'Identity recovery context is invalid';
    END IF;
    WITH eligible AS (
        SELECT run.id, run.job_key, run.definition_digest, policy.evidence_summary,
               count(claim.id)::integer AS released_count
          FROM operations.operator_job_runs run
          JOIN operations.job_definition_versions version
            ON version.definition_key = run.job_key AND version.definition_digest = run.definition_digest
           AND version.handler_version = 'identity-reassessment-v4'
           AND version.metadata->'resource_keys' = '[]'::jsonb
          JOIN operations.job_recovery_policies policy
            ON policy.tenant_id = run.tenant_id AND policy.definition_key = run.job_key
           AND policy.definition_digest = run.definition_digest AND policy.recovery_mode = 'replay_safe'
          JOIN operations.job_resource_claims claim
            ON claim.tenant_id = run.tenant_id AND claim.run_id = run.id
          LEFT JOIN operations.job_recovery_assessments assessment
            ON assessment.tenant_id = run.tenant_id AND assessment.run_id = run.id
         WHERE run.tenant_id = p_tenant AND run.job_key = 'identity-reassessment'
           AND run.status = 'stalled' AND run.terminal_reason IN ('worker_interrupted', 'timeout')
           AND run.cancellation_requested_at IS NULL AND assessment.run_id IS NULL
         GROUP BY run.id, run.job_key, run.definition_digest, policy.evidence_summary
        HAVING bool_and(claim.state = 'released' AND (
                   claim.resource_template LIKE 'capacity:%' OR claim.resource_template LIKE 'lane:%'
                   OR claim.resource_template IN ('execution:deployment', 'execution:emergency-child')))
    ), assessed AS (
        INSERT INTO operations.job_recovery_assessments
            (tenant_id, run_id, definition_key, definition_digest, recovery_mode,
             evidence_summary, released_claim_count)
        SELECT p_tenant, id, job_key, definition_digest, 'replay_safe', evidence_summary, released_count
          FROM eligible
        ON CONFLICT (tenant_id, run_id) DO NOTHING RETURNING run_id
    ), events AS (
        INSERT INTO operations.operator_job_events (tenant_id, job_id, event_type, stage, detail)
        SELECT p_tenant, run_id, 'recovery_reconciled', 'Needs attention',
               'Execution capacity was released; the fenced identity Job can be retried.'
          FROM assessed
    )
    SELECT count(*) INTO v_count FROM assessed;
    RETURN v_count;
END
$fn$;
ALTER FUNCTION operations.jobs_assess_identity_capacity_recovery_v1(bigint) OWNER TO operations_migrate;
REVOKE ALL ON FUNCTION operations.jobs_assess_identity_capacity_recovery_v1(bigint)
    FROM PUBLIC, operations_app, operations_readonly, ninja_ingest;
GRANT EXECUTE ON FUNCTION operations.jobs_assess_identity_capacity_recovery_v1(bigint) TO ninja_ingest;

CREATE FUNCTION operations.jobs_link_identity_recovery_v1(
    p_tenant bigint, p_new uuid, p_prior uuid
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, operations AS $fn$
BEGIN
    IF p_tenant IS DISTINCT FROM 1 OR p_tenant IS DISTINCT FROM
       nullif(current_setting('operations.tenant_id', true), '')::bigint
       OR NOT EXISTS (
           SELECT 1 FROM operations.operator_job_runs prior
           JOIN operations.operator_job_runs fresh
             ON fresh.tenant_id = prior.tenant_id AND fresh.id = p_new
            AND fresh.job_key = prior.job_key AND fresh.trigger_kind = 'recovery'
           JOIN operations.job_definition_versions version
             ON version.definition_key = prior.job_key
            AND version.definition_digest = prior.definition_digest
            AND version.handler_version = 'identity-reassessment-v4'
          WHERE prior.tenant_id = p_tenant AND prior.id = p_prior
            AND prior.job_key = 'identity-reassessment' AND prior.cancellation_requested_at IS NULL
            AND ((prior.status <> 'failed' AND prior.trigger_kind <> 'recovery')
                 OR prior.completed_at <= now() - interval '5 minutes')
            AND (
                (prior.status = 'stalled' AND prior.terminal_reason IN ('worker_interrupted', 'timeout')
                 AND EXISTS (SELECT 1 FROM operations.job_recovery_assessments assessment
                              WHERE assessment.tenant_id = prior.tenant_id AND assessment.run_id = prior.id
                                AND assessment.recovery_mode = 'replay_safe'))
                OR (prior.status = 'failed' AND EXISTS (
                    SELECT 1 FROM operations.job_recovery_policies policy
                     WHERE policy.tenant_id = prior.tenant_id AND policy.definition_key = prior.job_key
                       AND policy.definition_digest = prior.definition_digest AND policy.recovery_mode = 'replay_safe'))
            )
       ) THEN RAISE EXCEPTION 'Identity recovery lineage is invalid'; END IF;
    PERFORM operations.jobs_link_retry_v1(p_tenant, p_new, p_prior);
END
$fn$;
ALTER FUNCTION operations.jobs_link_identity_recovery_v1(bigint, uuid, uuid)
    OWNER TO operations_migrate;
REVOKE ALL ON FUNCTION operations.jobs_link_identity_recovery_v1(bigint, uuid, uuid)
    FROM PUBLIC, operations_app, operations_readonly, ninja_ingest;
GRANT EXECUTE ON FUNCTION operations.jobs_link_identity_recovery_v1(bigint, uuid, uuid)
    TO ninja_ingest;

CREATE FUNCTION operations.guard_identity_recovery_policy_v1()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, operations AS $fn$
BEGIN
    IF NEW.definition_key = 'identity-reassessment' AND NOT EXISTS (
        SELECT 1 FROM operations.job_definition_versions
         WHERE definition_key = NEW.definition_key AND definition_digest = NEW.definition_digest
           AND handler_version = 'identity-reassessment-v4'
    ) THEN RAISE EXCEPTION 'Identity recovery requires the fenced handler revision'; END IF;
    RETURN NEW;
END
$fn$;
ALTER FUNCTION operations.guard_identity_recovery_policy_v1() OWNER TO operations_migrate;
REVOKE ALL ON FUNCTION operations.guard_identity_recovery_policy_v1()
    FROM PUBLIC, operations_app, operations_readonly, ninja_ingest;
CREATE TRIGGER guard_identity_recovery_policy_v1
BEFORE INSERT OR UPDATE ON operations.job_recovery_policies
FOR EACH ROW EXECUTE FUNCTION operations.guard_identity_recovery_policy_v1();

DO $optional_role$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'metabase_ro') THEN
        EXECUTE 'REVOKE ALL ON operations.v_jobs_recovery_definition_versions, '
             || 'operations.v_jobs_recovery_assessments, operations.v_identity_recovery_policies '
             || 'FROM metabase_ro';
        EXECUTE 'REVOKE ALL ON FUNCTION operations.jobs_fence_identity_disposition_v1(bigint,uuid,uuid), '
             || 'operations.jobs_assess_identity_capacity_recovery_v1(bigint), '
             || 'operations.jobs_link_identity_recovery_v1(bigint,uuid,uuid), '
             || 'operations.guard_identity_recovery_policy_v1() FROM metabase_ro';
    END IF;
END
$optional_role$;

DO $guard$
BEGIN
    IF EXISTS (
        SELECT 1 FROM operations.job_recovery_policies policy
        JOIN operations.job_definition_versions version
          ON version.definition_key = policy.definition_key
         AND version.definition_digest = policy.definition_digest
       WHERE policy.definition_key = 'identity-reassessment'
         AND version.handler_version <> 'identity-reassessment-v4'
    ) THEN RAISE EXCEPTION 'Existing identity recovery policy needs review'; END IF;
END
$guard$;

INSERT INTO operations.job_recovery_policy_authorities
    (tenant_id, definition_key, recovery_mode, evidence_summary)
VALUES (1, 'identity-reassessment', 'replay_safe',
    'Identity reassessment rechecks current evidence and commits each association with its audit. A transaction-held Job claim fence prevents stale workers from writing after interruption; replay reassesses current state.')
ON CONFLICT (tenant_id, definition_key) DO UPDATE
    SET recovery_mode = EXCLUDED.recovery_mode,
        evidence_summary = EXCLUDED.evidence_summary,
        reviewed_at = now();
"""

REVERSE_SQL = """
DELETE FROM operations.job_recovery_policies
 WHERE tenant_id = 1 AND definition_key = 'identity-reassessment';
DELETE FROM operations.job_recovery_policy_authorities
 WHERE tenant_id = 1 AND definition_key = 'identity-reassessment';
DROP TRIGGER guard_identity_recovery_policy_v1 ON operations.job_recovery_policies;
DROP FUNCTION operations.guard_identity_recovery_policy_v1();
DROP FUNCTION operations.jobs_link_identity_recovery_v1(bigint, uuid, uuid);
DROP FUNCTION operations.jobs_assess_identity_capacity_recovery_v1(bigint);
DROP FUNCTION operations.jobs_fence_identity_disposition_v1(bigint, uuid, uuid);
DROP VIEW operations.v_identity_recovery_policies;
DROP VIEW operations.v_jobs_recovery_assessments;
DROP VIEW operations.v_jobs_recovery_definition_versions;
"""


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("operations", "0437_identity_reassessment_authorities"),
    ]
    operations: ClassVar[list] = [migrations.RunSQL(FORWARD_SQL, REVERSE_SQL)]
