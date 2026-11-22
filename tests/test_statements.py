from mirqab.analyze.statements import preselect_roles, role_overview, select_scope
from mirqab.config import ReviewSettings
from mirqab.models import PeriodStatement, StatementStat


def ps(role, qid, calls, total, query="SELECT * FROM t WHERE id = $1", days=14.0):
    return PeriodStatement(role, qid, calls, total, calls, calls * 5, 0, 0.0, query, days)


def st(role, qid, calls, total, query="SELECT 1"):
    return StatementStat(role, qid, calls, total, calls, 0, 0, 0.0, query)


def test_role_preselection():
    stats = [
        st("app", "1", 1_000_000, 9_000_000.0, "SELECT * FROM orders WHERE id = $1"),
        st("app", "2", 50, 100.0),
        st("rdsadmin", "3", 20_000, 5_000_000.0, "SELECT pg_sleep($1)"),
        st("monitor", "4", 20_000, 900_000.0, "/* RDS internal */ SELECT 1"),
        st("metabase", "5", 12, 3_000_000.0, "SELECT * FROM orders WHERE created_at > '2026-01-01'"),
        st("metabase", "6", 5_000, 1_000.0, "SELECT 1"),
    ]
    roles = {r.rolname: r for r in preselect_roles(role_overview(stats, min_calls=1000))}
    assert roles["app"].preselected
    assert not roles["rdsadmin"].preselected and roles["rdsadmin"].reason == "managed-service monitoring"
    assert not roles["monitor"].preselected
    assert not roles["metabase"].preselected and "ad-hoc" in roles["metabase"].reason
    assert roles["app"].entries == 2
    assert round(roles["metabase"].low_volume_hours * 3_600_000) == 3_000_000


def test_thresholds_and_ordering():
    settings = ReviewSettings(min_calls=1000, min_time_share_pct=1.0, max_findings=3)
    period = [
        ps("app", "big", 5000, 50_000.0),
        ps("app", "mid", 2000, 30_000.0),
        ps("app", "few_calls", 999, 15_000.0),
        ps("app", "dead", 0, 0.0),
        ps("app", "tiny_share", 100_000, 500.0),
        ps("app", "small", 1000, 4_000.0),
        ps("app", "commit", 50_000, 9_000.0, query="COMMIT"),
        ps("app", "fourth", 1500, 2_000.0),
        ps("bi", "other_role", 10_000, 900_000.0),
    ]
    scope = select_scope(period, settings, ["app"])
    ids = [s.queryid for s in scope.candidates]
    assert ids == ["big", "mid", "small"]
    assert "few_calls" not in {s.queryid for s in scope.statements}
    assert "dead" not in {s.queryid for s in scope.statements}
    assert scope.total_ms == 110_500.0


def test_share_is_relative_to_app_roles_only():
    settings = ReviewSettings(min_calls=1, min_time_share_pct=0, max_findings=10)
    scope = select_scope([ps("app", "a", 10, 75.0), ps("app", "b", 10, 25.0), ps("bi", "c", 10, 1e9)],
                         settings, ["app"])
    assert scope.total_ms == 100.0
    assert [s.queryid for s in scope.candidates] == ["a", "b"]


def test_other_database_users():
    from mirqab.analyze.statements import other_users

    def heavy(role, qid, calls, mean_ms, query, blocks=1000.0):
        s = ps(role, qid, calls, calls * mean_ms, query)
        s.shared_blks_hit = int(calls * blocks)
        return s

    period = [
        ps("app", "a1", 100_000, 8_000_000.0),
        heavy("metabase_user", "m1", 10, 120_000.0, "SELECT region, sum(total) FROM orders GROUP BY 1 " + "x" * 200,
              blocks=900_000),
        heavy("metabase_user", "m2", 8, 60_000.0, "SELECT count(*) FROM events"),
        heavy("metabase_user", "m3", 5, 45_000.0, "SELECT * FROM ledger_entries"),
        heavy("metabase_user", "m4", 400, 10.0, "SELECT 1"),
        heavy("rdsadmin", "r1", 50_000, 100.0, "SELECT pg_sleep($1)"),
        heavy("mirqab", "q1", 30, 10_000.0, "SELECT * FROM pg_stat_statements"),
        heavy("tiny_bi", "t1", 3, 1_000.0, "SELECT 2"),
    ]
    roles = preselect_roles(role_overview(period, min_calls=1000))
    users = other_users(period, roles, ["app"], reader="mirqab")
    assert [u.rolname for u in users] == ["metabase_user"]
    u = users[0]
    total = sum(s.total_exec_time for s in period)
    assert round(u.share_pct, 3) == round(100 * (1_200_000 + 480_000 + 225_000 + 4_000) / total, 3)
    assert [s.queryid for s in u.heaviest] == ["m1", "m2", "m3"]
    assert u.slow_statements == 3

    from mirqab.fmt import pct
    from mirqab.models import Review
    from mirqab.report_markdown import other_statement_line, other_user_summary

    review = Review(database="db", source_name="s", server_version="17", generated_at=None, period=None,
                    other_users=users)
    assert other_user_summary(review) == (f"Other database users: `metabase_user` used {pct(u.share_pct)} of "
                                          "database time; 3 statements average more than 30 s each.")
    line = other_statement_line(u.heaviest[0])
    assert line.startswith("SELECT region, sum(total) FROM orders GROUP BY 1 ")
    assert "… — 10 calls, mean 120.0 s, 900,000 blocks per call" in line
    assert len(line.split(" — ")[0]) == 121
