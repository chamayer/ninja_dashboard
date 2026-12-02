"""Limit ingest reassessment access to identity decisions and disposition inserts."""

from typing import ClassVar

from django.db import migrations

FORWARD_SQL = """
CREATE VIEW operations.v_identity_operator_decisions WITH (security_barrier = true) AS
SELECT tenant_id, device_id, dimension, value
  FROM operations.device_operator_decisions
 WHERE tenant_id = current_setting('operations.tenant_id')::bigint
   AND dimension IN ('identity_separate', 'identity_excluded_records');
REVOKE ALL ON operations.v_identity_operator_decisions
    FROM PUBLIC, operations_app, operations_readonly, ninja_ingest;
GRANT SELECT ON operations.v_identity_operator_decisions TO operations_app, ninja_ingest;
GRANT EXECUTE ON FUNCTION operations.computer_client_independent_evidence_batch(bigint, uuid[])
    TO ninja_ingest;

CREATE FUNCTION operations.record_reassessment_disposition(
    p_tenant bigint, p_run uuid, p_subject uuid, p_outcome text,
    p_class text, p_reason text, p_previous uuid, p_proposed uuid,
    p_applied boolean, p_evidence jsonb
) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, operations
AS $fn$
BEGIN
    IF p_tenant IS DISTINCT FROM 1 OR p_tenant IS DISTINCT FROM
       nullif(current_setting('operations.tenant_id', true), '')::bigint THEN
        RAISE EXCEPTION 'record_reassessment_disposition: tenant mismatch';
    END IF;
    IF p_applied IS NULL OR NOT (
        (p_outcome = 'move' AND p_applied AND p_proposed IS NOT NULL
         AND p_previous IS DISTINCT FROM p_proposed
         AND p_class IN ('matched_identity', 'unique_new_match'))
        OR (p_outcome = 'keep' AND NOT p_applied
            AND p_class IN ('no_matching_computer', 'ambiguous',
                            'matched_identity_inputs_changed',
                            'unique_new_match_inputs_changed'))
    ) THEN
        RAISE EXCEPTION 'record_reassessment_disposition: invalid outcome';
    END IF;
    IF p_applied AND NOT EXISTS (
        SELECT 1 FROM operations.source_record_subjects s
        JOIN operations.entity_observation_current o
          ON o.tenant_id = s.tenant_id AND o.observation_id = s.observation_id
        WHERE s.tenant_id = p_tenant AND s.id = p_subject
          AND o.device_id = p_proposed
    ) THEN
        RAISE EXCEPTION 'record_reassessment_disposition: association mismatch';
    END IF;
    INSERT INTO operations.source_record_dispositions
        (tenant_id, run_id, subject_id, outcome, disposition_class, reason,
         previous_device_id, proposed_device_id, applied, evidence)
    VALUES (p_tenant, p_run, p_subject, p_outcome, p_class, p_reason,
            p_previous, p_proposed, p_applied, p_evidence);
END
$fn$;
ALTER FUNCTION operations.record_reassessment_disposition(
    bigint, uuid, uuid, text, text, text, uuid, uuid, boolean, jsonb
) OWNER TO operations_migrate;
REVOKE ALL ON FUNCTION operations.record_reassessment_disposition(
    bigint, uuid, uuid, text, text, text, uuid, uuid, boolean, jsonb
) FROM PUBLIC, operations_app, operations_readonly, ninja_ingest;
GRANT EXECUTE ON FUNCTION operations.record_reassessment_disposition(
    bigint, uuid, uuid, text, text, text, uuid, uuid, boolean, jsonb
) TO ninja_ingest;
"""

REVERSE_SQL = """
REVOKE EXECUTE ON FUNCTION operations.computer_client_independent_evidence_batch(bigint, uuid[])
    FROM ninja_ingest;
DROP FUNCTION operations.record_reassessment_disposition(
    bigint, uuid, uuid, text, text, text, uuid, uuid, boolean, jsonb
);
DROP VIEW operations.v_identity_operator_decisions;
"""


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("operations", "0436_software_installations_first_page"),
    ]
    operations: ClassVar[list] = [migrations.RunSQL(FORWARD_SQL, REVERSE_SQL)]
