"""A synthetic write-cost comparison on an isolated PostgreSQL instance on the CI runner."""
import json
import math
import subprocess


def benchmark_sql(keys, included, partial):
    # Only the index shape crosses the boundary. Never execute SQL from the review here.
    if keys < 1 or included < 0 or keys + included > 32:
        raise ValueError("unsupported btree shape")
    names = [f"k{i}" for i in range(keys + included)]
    columns = ", ".join(f"{n} uuid" for n in names)
    values = ", ".join(f"md5((i + {j})::text)::uuid AS k{j}" for j in range(len(names)))
    include = f" INCLUDE ({', '.join(names[keys:])})" if included else ""
    predicate = " WHERE active" if partial else ""
    return f"""
CREATE TABLE baseline (id int PRIMARY KEY, active boolean, {columns});
CREATE TABLE candidate (LIKE baseline INCLUDING ALL);
CREATE INDEX ON baseline (k0);
CREATE INDEX ON candidate (k0);
CREATE INDEX ON candidate ({', '.join(names[:keys])}){include}{predicate};
CREATE TEMP TABLE inputs AS SELECT i, true AS active, {values} FROM generate_series(1,1000) i;
CREATE TEMP TABLE samples (arm text, ins double precision, upd double precision);
DO $$
DECLARE
    arm text;
    started timestamptz;
    inserted double precision;
BEGIN
    FOR run IN 0..6 LOOP
        FOREACH arm IN ARRAY (CASE WHEN run % 2 = 0 THEN ARRAY['baseline','candidate']
                              ELSE ARRAY['candidate','baseline'] END) LOOP
            EXECUTE format('TRUNCATE %I', arm);
            started := clock_timestamp();
            EXECUTE format('INSERT INTO %I SELECT * FROM inputs', arm);
            inserted := extract(epoch FROM clock_timestamp() - started)*1000;
            started := clock_timestamp();
            EXECUTE format('UPDATE %I SET k0 = md5((-id)::text)::uuid', arm);
            IF run > 0 THEN
                INSERT INTO samples VALUES (arm, inserted, extract(epoch FROM clock_timestamp() - started)*1000);
            END IF;
        END LOOP;
    END LOOP;
END $$;
SELECT json_object_agg(arm, array[ins,upd]) FROM (
    SELECT arm, percentile_cont(0.5) WITHIN GROUP (ORDER BY ins) ins,
                percentile_cont(0.5) WITHIN GROUP (ORDER BY upd) upd
    FROM samples GROUP BY arm HAVING count(*)=6
) medians;
"""


def measure(candidate):
    script = benchmark_sql(len(candidate.columns), len(candidate.include), bool(candidate.predicate_text))
    # One disposable container, no mounts, network, DB credentials or production connection.
    command = ["docker", "run", "--rm", "-i", "--network", "none", "--memory", "512m",
               "--tmpfs", "/var/lib/postgresql/data:rw,size=256m", "--entrypoint", "bash",
               "postgres:17", "-ceu", """
        chown postgres /var/lib/postgresql/data
        gosu postgres initdb -D "$PGDATA" --auth=trust >/dev/null
        gosu postgres pg_ctl -D "$PGDATA" -o "-c listen_addresses='' -c shared_buffers=32MB" \
            -l /tmp/db.log -w start >/dev/null
        exec gosu postgres psql -XqAt -v ON_ERROR_STOP=1
    """]
    output = subprocess.run(command, input=script, text=True, capture_output=True, check=True, timeout=90)
    result = json.loads(output.stdout)
    for arm in ("baseline", "candidate"):
        insert, update = result[arm]
        if not all(type(t) in (int, float) and math.isfinite(t) and t > 0 for t in (insert, update)):
            raise ValueError("invalid benchmark timings")
    return result
