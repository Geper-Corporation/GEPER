-- clinical/migrations/0057_support_desk.sql
--
-- THE SUPPORT DESK'S BASICS FOR GEPER'S OWN TEAM (follows 0049, 0050, 0053, 0054). Four things a help desk needs that the ticket tables did not
-- have, all on the platform side only:
--
--   * INTERNAL NOTES (`support_ticket_notes`). A note on a ticket that only GEPER's support team reads: what was tried, who to ask, why a
--     ticket waits. A note is NOT a reply: no hospital role holds any privilege on the table (asserted below), the hospital's own ticket
--     view (DataAccess) never reads it, and it is NOT part of `_support_ticket_view`, the view GEPER's emails and the signed reply file of an
--     offline hospital are built from. Notes are read with their own function and route, written by a support agent, lead or admin
--     (`ticket_work`), and never changed or deleted. The audit row names the ticket, never the note's text.
--   * SEARCH. `platform_support_search` is the queue's list with a text query on top: the subject, the description, the replies, the
--     internal notes, the hospital's name and the ticket reference (GS- and the first characters of the ticket id).
--   * RESPONSE-TIME TARGETS. Each ticket carries two clocks from the moment it was raised: the FIRST RESPONSE (GEPER's first reply) and the
--     RESOLUTION (the ticket reaching resolved or closed). The targets per priority are the application's setting
--     (clinical/support_tickets.py `sla_targets`, CLINICAL_SUPPORT_SLA_TARGETS), passed in as JSON: the database holds no policy, only the
--     arithmetic. A ticket waiting on the hospital is `paused`: its clock is not counted against GEPER. The list can be filtered to
--     overdue or due-soon tickets.
--   * METRICS. `platform_support_metrics`: counts and medians over a period (tickets raised and solved, open by status and priority,
--     first response and resolution times, how many met their target, open tickets by hospital and by assignee). Aggregates of the
--     support tables only: no ticket text, no patient data.
--
-- WHAT STAYS UNREACHABLE. As in 0049: the platform role still holds NO privilege on any support table (notes included) and none on any
-- clinical table; every function here is a SECURITY DEFINER function that requires the bound, active operator whose role holds the
-- permission (`_platform_operator_may`, 0054) and touches the support tables and the organisation's name only.
--
-- ROLLBACK: clinical/migrations_rollback/0057_support_desk.rollback.sql (refuses while any internal note exists).
--
-- MIGRATION-ASSERT: to_regclass('support_ticket_notes') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'support_ticket_notes' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform'))
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_platform', 'support_ticket_notes', 'SELECT') AND NOT has_any_column_privilege('clinical_web', 'support_ticket_notes', 'SELECT') AND NOT has_any_column_privilege('clinical_worker', 'support_ticket_notes', 'SELECT')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_note_add(uuid,text)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_note_add(uuid,text)', 'EXECUTE')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_notes(uuid)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_notes(uuid)', 'EXECUTE')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_search(text,uuid,uuid,boolean,text,text,jsonb,integer,integer)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_search(text,uuid,uuid,boolean,text,text,jsonb,integer,integer)', 'EXECUTE')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_metrics(integer,jsonb)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_metrics(integer,jsonb)', 'EXECUTE')
-- MIGRATION-ASSERT: NOT has_function_privilege('clinical_platform', 'public._support_sla(public.support_tickets,jsonb,timestamptz)', 'EXECUTE')
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_platform', 'patients', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'reports', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'users', 'SELECT')

-- ── 1. internal notes ────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- Platform-side only, like `platform_operators`: the table has NO `org_id` of its own (it is not an organisation-scoped table a hospital role
-- could ever be bound to); the hospital is the ticket's, read through `ticket_id` by the definer functions below.
CREATE TABLE support_ticket_notes (
    note_id       UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    ticket_id     UUID        NOT NULL,
    body          TEXT        NOT NULL CHECK (btrim(body) <> '' AND char_length(body) <= 5000),
    operator_id   UUID        NOT NULL REFERENCES platform_operators (operator_id),
    -- the operator's display name as it was when they wrote the note
    author_name   TEXT        CHECK (char_length(author_name) <= 200),
    created_at    TIMESTAMPTZ NOT NULL,

    CONSTRAINT support_ticket_notes_ticket_fk FOREIGN KEY (ticket_id) REFERENCES support_tickets (ticket_id)
);

CREATE INDEX support_ticket_notes_by_ticket ON support_ticket_notes (ticket_id, created_at);

-- No role holds any privilege: the definer functions below are the only way in, and none of them is executable by a hospital role.
REVOKE ALL ON support_ticket_notes FROM PUBLIC;
-- Row-level security with NO policy: even a role that were granted the table by mistake would read nothing.
ALTER TABLE support_ticket_notes ENABLE ROW LEVEL SECURITY;

-- ── 2. the response-time clock of one ticket ─────────────────────────────────────────────────────────────────────────────────────
--
-- `p_targets`: {"urgent": {"first_response_minutes": 60, "resolution_minutes": 480}, "high": {...}, "normal": {...}, "low": {...}}, the
-- application's setting. A priority missing from it has no target (state `none`). Answer:
--   first_response_at        GEPER's first reply (null while none)
--   first_response_due_at    raised + the first-response target
--   resolution_due_at        raised + the resolution target
--   resolved_at              when the ticket last reached resolved or closed (null while open)
--   stage                    'first_response' until GEPER has replied, then 'resolution', 'done' once resolved or closed
--   due_at                   the due time of the current stage
--   state                    on_track | due_soon (a quarter of the target or less is left) | overdue | paused (waiting on the hospital) |
--                            met | missed (resolved or closed, against the resolution target) | none (no target for this priority)

CREATE FUNCTION public._support_sla(p_row public.support_tickets, p_targets JSONB, p_now TIMESTAMPTZ) RETURNS JSONB
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_first_min NUMERIC := NULLIF(p_targets -> p_row.priority ->> 'first_response_minutes', '')::numeric;
    v_res_min   NUMERIC := NULLIF(p_targets -> p_row.priority ->> 'resolution_minutes', '')::numeric;
    v_first_at  TIMESTAMPTZ;
    v_resolved  TIMESTAMPTZ;
    v_first_due TIMESTAMPTZ;
    v_res_due   TIMESTAMPTZ;
    v_stage     TEXT;
    v_due       TIMESTAMPTZ;
    v_span      INTERVAL;
    v_state     TEXT;
BEGIN
    SELECT pg_catalog.min(m.created_at) INTO v_first_at FROM public.support_ticket_messages m
     WHERE m.org_id = p_row.org_id AND m.ticket_id = p_row.ticket_id AND m.kind = 'reply' AND m.author_kind = 'geper';
    IF p_row.status IN ('resolved', 'closed') THEN
        SELECT pg_catalog.max(m.created_at) INTO v_resolved FROM public.support_ticket_messages m
         WHERE m.org_id = p_row.org_id AND m.ticket_id = p_row.ticket_id AND m.kind = 'status_change' AND m.to_status IN ('resolved', 'closed');
        v_resolved := COALESCE(v_resolved, p_row.status_changed_at);
    END IF;
    IF v_first_min IS NOT NULL AND v_first_min > 0 THEN
        v_first_due := p_row.created_at + pg_catalog.make_interval(mins => v_first_min::integer);
    END IF;
    IF v_res_min IS NOT NULL AND v_res_min > 0 THEN
        v_res_due := p_row.created_at + pg_catalog.make_interval(mins => v_res_min::integer);
    END IF;

    IF p_row.status IN ('resolved', 'closed') THEN
        v_stage := 'done';
        v_due := v_res_due;
        v_state := CASE WHEN v_res_due IS NULL THEN 'none' WHEN v_resolved <= v_res_due THEN 'met' ELSE 'missed' END;
    ELSE
        IF v_first_at IS NULL THEN
            v_stage := 'first_response'; v_due := v_first_due; v_span := pg_catalog.make_interval(mins => COALESCE(v_first_min, 0)::integer);
        ELSE
            v_stage := 'resolution'; v_due := v_res_due; v_span := pg_catalog.make_interval(mins => COALESCE(v_res_min, 0)::integer);
        END IF;
        IF v_due IS NULL THEN
            v_state := 'none';
        ELSIF p_row.status = 'waiting_on_hospital' THEN
            v_state := 'paused';
        ELSIF p_now > v_due THEN
            v_state := 'overdue';
        ELSIF v_due - p_now <= v_span / 4 THEN
            v_state := 'due_soon';
        ELSE
            v_state := 'on_track';
        END IF;
    END IF;

    RETURN pg_catalog.jsonb_build_object(
        'first_response_at', v_first_at, 'first_response_due_at', v_first_due, 'resolution_due_at', v_res_due,
        'resolved_at', v_resolved, 'stage', v_stage, 'due_at', v_due, 'state', v_state);
END;
$$;

-- ── 3. the queue with search and response-time state ─────────────────────────────────────────────────────────────────────────────
--
-- 0050's `platform_support_list` (kept, unchanged, for Soma's similar-ticket scan) plus: `p_query` (case-insensitive, matched as plain
-- text: % and _ are not wildcards) against the subject, description, replies, internal notes, hospital name and reference; `p_sla`
-- (overdue | due_soon | at_risk = either of the two); `p_targets` (see `_support_sla`). Each item carries `sla`. A list read: no audit row.

CREATE FUNCTION public.platform_support_search(
    p_status TEXT, p_org UUID, p_assignee UUID, p_unassigned BOOLEAN, p_query TEXT, p_sla TEXT, p_targets JSONB,
    p_limit INTEGER, p_offset INTEGER
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD; v JSONB;
    v_now TIMESTAMPTZ := pg_catalog.clock_timestamp();
    v_q TEXT := NULLIF(pg_catalog.btrim(p_query), '');
    v_like TEXT;
    v_ref TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_read');
    IF p_status IS NOT NULL AND p_status NOT IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed') THEN
        RAISE EXCEPTION 'invalid_support_status: unknown status' USING ERRCODE = '22023';
    END IF;
    IF p_sla IS NOT NULL AND p_sla NOT IN ('overdue', 'due_soon', 'at_risk') THEN
        RAISE EXCEPTION 'invalid_support_sla: unknown response-time filter' USING ERRCODE = '22023';
    END IF;
    IF v_q IS NOT NULL THEN
        IF pg_catalog.char_length(v_q) > 200 THEN
            RAISE EXCEPTION 'invalid_support_query: at most 200 characters' USING ERRCODE = '22023';
        END IF;
        v_like := '%' || pg_catalog.replace(pg_catalog.replace(pg_catalog.replace(v_q, '\', '\\'), '%', '\%'), '_', '\_') || '%';
        -- a reference: GS-1A2B3C4D (or part of one) is the start of the ticket id without dashes
        IF v_q ~* '^(gs-?)?[0-9a-f]{4,32}$' THEN
            v_ref := pg_catalog.lower(pg_catalog.regexp_replace(v_q, '^(gs-?)', '', 'i'));
        END IF;
    END IF;
    SELECT COALESCE(pg_catalog.jsonb_agg(s.item ORDER BY s.updated_at DESC, s.ticket_id), '[]'::jsonb) INTO v FROM (
        SELECT t.updated_at, t.ticket_id, pg_catalog.jsonb_build_object(
                   'ticket_id', t.ticket_id, 'org_id', t.org_id, 'organisation_name', o.name, 'subject', t.subject,
                   'category', t.category, 'priority', t.priority, 'status', t.status, 'created_by_name', t.created_by_name,
                   'created_at', t.created_at, 'updated_at', t.updated_at, 'status_changed_at', t.status_changed_at,
                   'assigned_operator_id', t.assigned_operator_id, 'assigned_name', t.assigned_name, 'imported_at', t.imported_at,
                   'has_attachment', EXISTS (SELECT 1 FROM public.support_ticket_attachments x WHERE x.org_id = t.org_id AND x.ticket_id = t.ticket_id),
                   'reply_count', (SELECT pg_catalog.count(*) FROM public.support_ticket_messages m
                                    WHERE m.org_id = t.org_id AND m.ticket_id = t.ticket_id AND m.kind = 'reply'),
                   'note_count', (SELECT pg_catalog.count(*) FROM public.support_ticket_notes n WHERE n.ticket_id = t.ticket_id),
                   'sla', c.sla) AS item
          FROM public.support_tickets t
          JOIN public.organisations o ON o.org_id = t.org_id
          CROSS JOIN LATERAL (SELECT public._support_sla(t, COALESCE(p_targets, '{}'::jsonb), v_now) AS sla) c
         WHERE (p_status IS NULL OR t.status = p_status)
           AND (p_org IS NULL OR t.org_id = p_org)
           AND (p_assignee IS NULL OR t.assigned_operator_id = p_assignee)
           AND (p_unassigned IS NOT TRUE OR t.assigned_operator_id IS NULL)
           AND (p_sla IS NULL
                OR (p_sla = 'overdue' AND c.sla ->> 'state' = 'overdue')
                OR (p_sla = 'due_soon' AND c.sla ->> 'state' = 'due_soon')
                OR (p_sla = 'at_risk' AND c.sla ->> 'state' IN ('overdue', 'due_soon')))
           AND (v_q IS NULL
                OR t.subject ILIKE v_like OR t.description ILIKE v_like OR o.name ILIKE v_like
                OR (v_ref IS NOT NULL AND pg_catalog.replace(t.ticket_id::text, '-', '') LIKE v_ref || '%')
                OR EXISTS (SELECT 1 FROM public.support_ticket_messages m
                            WHERE m.org_id = t.org_id AND m.ticket_id = t.ticket_id AND m.kind = 'reply' AND m.body ILIKE v_like)
                OR EXISTS (SELECT 1 FROM public.support_ticket_notes n WHERE n.ticket_id = t.ticket_id AND n.body ILIKE v_like))
         ORDER BY t.updated_at DESC, t.ticket_id
         LIMIT LEAST(GREATEST(COALESCE(p_limit, 50), 1), 200) OFFSET LEAST(GREATEST(COALESCE(p_offset, 0), 0), 1000000)
    ) s;
    RETURN v;
END;
$$;

-- ── 4. internal notes: read and add ──────────────────────────────────────────────────────────────────────────────────────────────

-- The notes of one ticket, oldest first. Any support role reads them (the viewer included): they are GEPER's own working notes.
CREATE FUNCTION public.platform_support_notes(p_ticket UUID) RETURNS JSONB
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_read');
    IF NOT EXISTS (SELECT 1 FROM public.support_tickets t WHERE t.ticket_id = p_ticket) THEN
        RAISE EXCEPTION 'no such ticket' USING ERRCODE = 'P0002';
    END IF;
    SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
               'note_id', n.note_id, 'body', n.body, 'operator_id', n.operator_id, 'author_name', n.author_name, 'created_at', n.created_at)
               ORDER BY n.created_at, n.note_id), '[]'::jsonb)
      INTO v FROM public.support_ticket_notes n WHERE n.ticket_id = p_ticket;
    RETURN v;
END;
$$;

-- Add a note (a support agent, lead or admin). On any status, closed included: a note changes nothing the hospital sees, so the ticket's
-- `updated_at` is left alone. One audit row in the hospital's trail with the ticket, never the text.
CREATE FUNCTION public.platform_support_note_add(p_ticket UUID, p_body TEXT) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r public.support_tickets; v_body TEXT := pg_catalog.btrim(p_body); v_name TEXT; v_id UUID;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_work');
    IF v_body IS NULL OR pg_catalog.char_length(v_body) NOT BETWEEN 1 AND 5000 THEN
        RAISE EXCEPTION 'invalid_support_note: a note of 1 to 5000 characters is required' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO r FROM public.support_tickets t WHERE t.ticket_id = p_ticket;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such ticket' USING ERRCODE = 'P0002';
    END IF;
    SELECT o.display_name INTO v_name FROM public.platform_operators o WHERE o.operator_id = a.operator_id;
    INSERT INTO public.support_ticket_notes (ticket_id, body, operator_id, author_name, created_at)
    VALUES (p_ticket, v_body, a.operator_id, v_name, pg_catalog.clock_timestamp())
    RETURNING note_id INTO v_id;
    PERFORM public._platform_audit(r.org_id, a.operator_id, 'PlatformOperator', 'support_note_added', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'note_id', v_id), NULL);
    RETURN public.platform_support_notes(p_ticket);
END;
$$;

-- ── 5. metrics ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
--
-- Over the last `p_days` days (1 to 365): tickets raised, tickets solved (reached resolved or closed), the median minutes to GEPER's first
-- reply and to solving, and how many of the tickets raised in the period met each target (a ticket still unanswered after its first-response
-- target counts as missed). Right now: open tickets by status and priority, unassigned, overdue and due soon, and open tickets by hospital
-- and by assignee. Aggregates only; no audit row.

CREATE FUNCTION public.platform_support_metrics(p_days INTEGER, p_targets JSONB) RETURNS JSONB
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD;
    v_now TIMESTAMPTZ := pg_catalog.clock_timestamp();
    v_days INTEGER := LEAST(GREATEST(COALESCE(p_days, 30), 1), 365);
    v_since TIMESTAMPTZ;
    v_targets JSONB := COALESCE(p_targets, '{}'::jsonb);
    v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator_may('ticket_read');
    v_since := v_now - pg_catalog.make_interval(days => v_days);
    WITH t AS (
        SELECT x.*, public._support_sla(x, v_targets, v_now) AS sla FROM public.support_tickets x
    ), solved AS (
        SELECT m.ticket_id, pg_catalog.min(m.created_at) AS solved_at FROM public.support_ticket_messages m
         WHERE m.kind = 'status_change' AND m.to_status IN ('resolved', 'closed') GROUP BY m.ticket_id
    ), raised AS (
        SELECT t.*, (t.sla ->> 'first_response_at')::timestamptz AS first_at, (t.sla ->> 'first_response_due_at')::timestamptz AS first_due,
               s.solved_at
          FROM t LEFT JOIN solved s ON s.ticket_id = t.ticket_id
         WHERE t.created_at >= v_since
    ), open_t AS (
        SELECT * FROM t WHERE t.status <> 'closed' AND t.status <> 'resolved'
    )
    SELECT pg_catalog.jsonb_build_object(
        'days', v_days,
        'since', v_since,
        'generated_at', v_now,
        'raised', (SELECT pg_catalog.count(*) FROM raised),
        'solved', (SELECT pg_catalog.count(DISTINCT m.ticket_id) FROM public.support_ticket_messages m
                    WHERE m.kind = 'status_change' AND m.to_status IN ('resolved', 'closed') AND m.created_at >= v_since),
        'median_first_response_minutes', (SELECT pg_catalog.round((pg_catalog.percentile_cont(0.5) WITHIN GROUP (
                                               ORDER BY EXTRACT(EPOCH FROM (r.first_at - r.created_at)) / 60))::numeric, 1)
                                            FROM raised r WHERE r.first_at IS NOT NULL),
        'median_resolution_minutes', (SELECT pg_catalog.round((pg_catalog.percentile_cont(0.5) WITHIN GROUP (
                                           ORDER BY EXTRACT(EPOCH FROM (r.solved_at - r.created_at)) / 60))::numeric, 1)
                                        FROM raised r WHERE r.solved_at IS NOT NULL),
        'first_response_met', (SELECT pg_catalog.count(*) FROM raised r
                                WHERE r.first_due IS NOT NULL AND r.first_at IS NOT NULL AND r.first_at <= r.first_due),
        'first_response_missed', (SELECT pg_catalog.count(*) FROM raised r
                                   WHERE r.first_due IS NOT NULL AND ((r.first_at IS NOT NULL AND r.first_at > r.first_due)
                                                                     OR (r.first_at IS NULL AND v_now > r.first_due))),
        'resolution_met', (SELECT pg_catalog.count(*) FROM raised r WHERE r.sla ->> 'state' = 'met'),
        'resolution_missed', (SELECT pg_catalog.count(*) FROM raised r
                               WHERE r.sla ->> 'state' = 'missed'
                                  OR (r.sla ->> 'stage' <> 'done' AND (r.sla ->> 'resolution_due_at')::timestamptz < v_now)),
        'open_by_status', (SELECT COALESCE(pg_catalog.jsonb_object_agg(g.status, g.n), '{}'::jsonb)
                             FROM (SELECT status, pg_catalog.count(*) AS n FROM open_t GROUP BY status) g),
        'open_by_priority', (SELECT COALESCE(pg_catalog.jsonb_object_agg(g.priority, g.n), '{}'::jsonb)
                               FROM (SELECT priority, pg_catalog.count(*) AS n FROM open_t GROUP BY priority) g),
        'open_total', (SELECT pg_catalog.count(*) FROM open_t),
        'unassigned_open', (SELECT pg_catalog.count(*) FROM open_t WHERE assigned_operator_id IS NULL),
        'overdue_now', (SELECT pg_catalog.count(*) FROM open_t WHERE sla ->> 'state' = 'overdue'),
        'due_soon_now', (SELECT pg_catalog.count(*) FROM open_t WHERE sla ->> 'state' = 'due_soon'),
        'open_by_hospital', (SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object('org_id', g.org_id, 'organisation_name', g.name,
                                                                                               'open', g.n) ORDER BY g.n DESC, g.name), '[]'::jsonb)
                               FROM (SELECT o.org_id, o.name, pg_catalog.count(*) AS n FROM open_t JOIN public.organisations o ON o.org_id = open_t.org_id
                                     GROUP BY o.org_id, o.name ORDER BY pg_catalog.count(*) DESC, o.name LIMIT 20) g),
        'open_by_assignee', (SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object('operator_id', g.assigned_operator_id,
                                                                                               'name', g.assigned_name, 'open', g.n)
                                                                  ORDER BY g.n DESC, g.assigned_name NULLS FIRST), '[]'::jsonb)
                               FROM (SELECT assigned_operator_id, pg_catalog.max(assigned_name) AS assigned_name, pg_catalog.count(*) AS n
                                       FROM open_t GROUP BY assigned_operator_id) g),
        'replies_by_operator', (SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object('operator_id', g.author_operator_id,
                                                                                                  'name', g.author_name, 'replies', g.n)
                                                                     ORDER BY g.n DESC, g.author_name), '[]'::jsonb)
                                  FROM (SELECT m.author_operator_id, pg_catalog.max(m.author_name) AS author_name, pg_catalog.count(*) AS n
                                          FROM public.support_ticket_messages m
                                         WHERE m.kind = 'reply' AND m.author_kind = 'geper' AND m.created_at >= v_since
                                         GROUP BY m.author_operator_id) g)
    ) INTO v;
    RETURN v;
END;
$$;

REVOKE ALL ON FUNCTION public._support_sla(public.support_tickets, JSONB, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_search(TEXT, UUID, UUID, BOOLEAN, TEXT, TEXT, JSONB, INTEGER, INTEGER) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_notes(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_note_add(UUID, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_metrics(INTEGER, JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.platform_support_search(TEXT, UUID, UUID, BOOLEAN, TEXT, TEXT, JSONB, INTEGER, INTEGER) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_notes(UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_note_add(UUID, TEXT) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_metrics(INTEGER, JSONB) TO clinical_platform;
