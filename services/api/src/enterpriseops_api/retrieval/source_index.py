"""Publish the lexical and optional vector indexes in one run-scoped transaction."""
from enterpriseops_api.retrieval.embeddings import MODEL_ID
from enterpriseops_api.workflows.workflow_intake import scoped_transaction


def replace_sources(connection, scope, action_id, rows, encoder=None, *, provenance=None, refresh_id=None):
    provenance = provenance or {}
    key = (*scope.key, action_id)
    vectors = [(ref, version, MODEL_ID, encoder.encode(title + "\n" + body))
               for ref, _, version, title, body in rows] if encoder else []
    with scoped_transaction(connection, scope), connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(action_id),))
        if refresh_id is not None:
            cursor.execute("""UPDATE enterpriseops_workflow.source_refreshes SET completed_at=clock_timestamp()
                WHERE (tenant_id,environment,run_id,action_id,refresh_id)=(%s,%s,%s,%s,%s)
                  AND completed_at IS NULL""", (*key, refresh_id))
            if cursor.rowcount != 1:
                raise ValueError("A newer source refresh superseded this snapshot.")
        cursor.execute("""DELETE FROM enterpriseops_workflow.investigation_sources
            WHERE (tenant_id,environment,run_id,action_id)=(%s,%s,%s,%s)""", key)
        cursor.executemany("""INSERT INTO enterpriseops_workflow.investigation_sources
            (tenant_id, environment, run_id, action_id, source_ref, source_kind, source_version, title, body, origin, source_updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            [(*key, *row, *provenance.get(row[0], ("synthetic", None))) for row in rows])
        if vectors:
            cursor.executemany("""INSERT INTO enterpriseops_workflow.investigation_vectors
                (tenant_id,environment,run_id,action_id,source_ref,source_version,model_id,embedding)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s::public.vector)""", [(*key, *row) for row in vectors])
