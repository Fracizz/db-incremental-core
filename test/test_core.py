"""独立增量备份与还原规划；不连接数据库或外部服务。"""
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from db_incremental_core import (
    BackupPoint,
    BinlogPosition,
    IncrementalChainBrokenError,
    IncrementalPlan,
    build_binlog_read_args,
    decide_backup_mode,
    parse_snapshot_position,
    plan_incremental_backup,
    plan_restore,
    positions_contiguous,
)


def point(id, *, kind="full", parent_id=None, start=None, end=None, database="business"):
    return BackupPoint(id=id, kind=kind, database=database, parent_id=parent_id,
                       start=start, end=end, status="success", archive=f"{id}.tar.gz")


def test_backup_plan_uses_previous_end_and_fixed_current_position():
    plan = plan_incremental_backup(BinlogPosition("bin.1", 100), BinlogPosition("bin.1", 180),
                                   available_files=["bin.1"], allow_rotation=False)
    assert plan.files == ("bin.1",)
    assert plan.start.position == 100
    assert plan.end.position == 180
    assert "--skip-gtids" in build_binlog_read_args("mysql", plan)
    assert "--read-from-remote-master" in build_binlog_read_args("mariadb", plan)


def test_backup_plan_rejects_missing_log_reverse_position_and_disallowed_rotation():
    with pytest.raises(IncrementalChainBrokenError, match="清理"):
        plan_incremental_backup(BinlogPosition("bin.1", 100), BinlogPosition("bin.2", 200),
                                available_files=["bin.2"], allow_rotation=True)
    with pytest.raises(IncrementalChainBrokenError, match="倒退"):
        plan_incremental_backup(BinlogPosition("bin.1", 200), BinlogPosition("bin.1", 100),
                                available_files=["bin.1"], allow_rotation=False)
    with pytest.raises(IncrementalChainBrokenError, match="轮转"):
        plan_incremental_backup(BinlogPosition("bin.1", 100), BinlogPosition("bin.2", 200),
                                available_files=["bin.1", "bin.2"], allow_rotation=False)


def test_backup_mode_handles_chain_threshold_and_missing_coordinates():
    now = datetime(2026, 9, 24, tzinfo=timezone.utc)
    assert decide_backup_mode(True, previous_end=BinlogPosition("bin.1", 100),
                              current=BinlogPosition("bin.1", 200), depth=1, now=now)[0]
    assert not decide_backup_mode(True, previous_end=BinlogPosition("bin.1", 100),
                                  current=BinlogPosition("bin.1", 200), depth=24, now=now)[0]
    with pytest.raises(IncrementalChainBrokenError):
        decide_backup_mode(True, previous_end=None, current=BinlogPosition("bin.1", 200),
                           depth=1, auto_full_when_chain_broken=False, now=now)


def test_restore_plan_requires_full_root_continuous_successful_chain():
    full = point(1, end=BinlogPosition("bin.1", 100))
    inc = point(2, kind="incremental", parent_id=1, start=BinlogPosition("bin.1", 100),
                end=BinlogPosition("bin.1", 180))
    assert [node.id for node in plan_restore([full, inc], selected_id=2, target_database="business")] == [1, 2]
    with pytest.raises(ValueError, match="坐标"):
        plan_restore([full, point(2, kind="incremental", parent_id=1,
                                  start=BinlogPosition("bin.1", 101), end=BinlogPosition("bin.1", 180))],
                     selected_id=2, target_database="business")
    with pytest.raises(ValueError, match="父子"):
        plan_restore([full, point(2, kind="incremental", parent_id=9,
                                  start=BinlogPosition("bin.1", 100), end=BinlogPosition("bin.1", 180))],
                     selected_id=2, target_database="business")


def test_restore_plan_allows_full_rename_but_rejects_incremental_rename():
    full = point(1, end=BinlogPosition("bin.1", 100))
    assert plan_restore([full], selected_id=1, target_database="other")
    inc = point(2, kind="incremental", parent_id=1, start=BinlogPosition("bin.1", 100),
                end=BinlogPosition("bin.1", 180))
    with pytest.raises(ValueError, match="同名"):
        plan_restore([full, inc], selected_id=2, target_database="other")


def test_restore_plan_checks_status_database_and_cross_file_manifest():
    full = point(1, end=BinlogPosition("bin.1", 100))
    inc = BackupPoint(2, "incremental", "business", 1, BinlogPosition("bin.1", 100),
                      BinlogPosition("bin.2", 200), "success", "2.gz", ("bin.1", "bin.2"))
    assert plan_restore([full, inc], selected_id=2, target_database="business", allow_rotation=True)
    with pytest.raises(ValueError, match="清单"):
        plan_restore([full, BackupPoint(2, "incremental", "business", 1,
                                       inc.start, inc.end, "success", "2.gz")],
                     selected_id=2, target_database="business", allow_rotation=True)
    with pytest.raises(ValueError, match="其他数据库"):
        plan_restore([full, point(2, kind="incremental", parent_id=1, database="other",
                                  start=full.end, end=BinlogPosition("bin.1", 200))],
                     selected_id=2, target_database="business")
    with pytest.raises(ValueError, match="未成功"):
        plan_restore([BackupPoint(1, "full", "business", None, None, full.end, "failure", "1.gz")],
                     selected_id=1, target_database="business")
    with pytest.raises(ValueError, match="根节点"):
        plan_restore([BackupPoint(1, "full", "business", 9, None, full.end, "success", "1.gz")],
                     selected_id=1, target_database="business")


def test_legacy_coordinate_chain_rejects_missing_or_reversed_positions():
    assert positions_contiguous([{"binlog_file": "bin.1", "end_pos": 100},
                                 {"start_file": "bin.1", "start_pos": 100,
                                  "end_file": "bin.1", "end_pos": 200}])
    assert not positions_contiguous([{"end_file": "bin.1"},
                                     {"start_file": "bin.1", "start_pos": 100}])
    assert not positions_contiguous([{"end_file": "bin.1", "end_pos": 100},
                                     {"start_file": "bin.1", "start_pos": 100,
                                      "end_file": "bin.1", "end_pos": 90}])


def test_parse_snapshot_position_supports_mysql_and_mariadb():
    assert parse_snapshot_position("-- CHANGE REPLICATION SOURCE TO SOURCE_LOG_FILE='bin.1', SOURCE_LOG_POS=180;") == BinlogPosition("bin.1", 180)
    assert parse_snapshot_position("-- CHANGE MASTER TO MASTER_LOG_FILE='bin.2', MASTER_LOG_POS=4;") == BinlogPosition("bin.2", 4)
    assert parse_snapshot_position("no coordinate") is None


def test_long_restore_chain_finds_middle_gap_and_preserves_selected_point():
    chain = [point(1, end=BinlogPosition("bin.1", 100))]
    for node_id in range(2, 51):
        chain.append(point(node_id, kind="incremental", parent_id=node_id - 1,
                           start=chain[-1].end, end=BinlogPosition("bin.1", 100 + 50 * (node_id - 1))))
    assert len(plan_restore(chain, selected_id=50, target_database="business")) == 50
    assert [item.id for item in plan_restore(chain[:28], selected_id=28, target_database="business")] == list(range(1, 29))

    broken = list(chain)
    broken[27] = replace(broken[27], start=BinlogPosition("bin.1", broken[27].start.position + 1))
    with pytest.raises(ValueError, match="坐标"):
        plan_restore(broken, selected_id=50, target_database="business")
    assert chain[27].start == chain[26].end


def test_multiple_chains_same_database_cannot_be_crossed_even_with_matching_parent_and_position():
    root_a = BackupPoint(1, "full", "business", None, None, BinlogPosition("bin.1", 100),
                         "success", "a-full.gz", chain_id="chain-a")
    delta_a = BackupPoint(2, "incremental", "business", 1, root_a.end, BinlogPosition("bin.1", 150),
                          "success", "a-inc.gz", chain_id="chain-a")
    root_b = BackupPoint(3, "full", "business", None, None, BinlogPosition("bin.1", 100),
                         "success", "b-full.gz", chain_id="chain-b")
    delta_b = BackupPoint(4, "incremental", "business", 3, root_b.end, BinlogPosition("bin.1", 150),
                          "success", "b-inc.gz", chain_id="chain-b")
    assert [item.id for item in plan_restore([root_a, delta_a], selected_id=2, target_database="business")] == [1, 2]
    assert [item.id for item in plan_restore([root_b, delta_b], selected_id=4, target_database="business")] == [3, 4]
    with pytest.raises(ValueError, match="链 ID"):
        plan_restore([root_a, replace(delta_b, parent_id=1)], selected_id=4, target_database="business")


def test_backup_mode_allows_rotation_only_when_host_opts_in():
    """宿主声明会核对日志清单时，轮转不再是断链；默认行为保持不变。"""
    now = datetime(2026, 11, 3, tzinfo=timezone.utc)
    kwargs = {"previous_end": BinlogPosition("bin.1", 100), "current": BinlogPosition("bin.3", 40), "depth": 1, "now": now}
    enabled, reason = decide_backup_mode(True, allow_rotation=True, **kwargs)
    assert enabled and "增量" in reason
    assert not decide_backup_mode(True, **kwargs)[0]
    # 允许轮转不放过同文件坐标倒退
    assert not decide_backup_mode(True, previous_end=BinlogPosition("bin.1", 100),
                                  current=BinlogPosition("bin.1", 90), depth=1, now=now,
                                  allow_rotation=True)[0]


def test_rotated_coordinates_require_binlog_manifest():
    """跨文件节点须携带首尾匹配的日志清单，才可视为连续。"""
    root = {"end_file": "bin.1", "end_pos": 100}
    rotated = {"start_file": "bin.1", "start_pos": 100, "end_file": "bin.3", "end_pos": 40}
    assert not positions_contiguous([root, rotated], allow_rotation=True)
    assert not positions_contiguous([root, {**rotated, "binlog_files": ["bin.2", "bin.3"]}], allow_rotation=True)
    assert positions_contiguous([root, {**rotated, "binlog_files": ["bin.1", "bin.2", "bin.3"]}], allow_rotation=True)
    assert not positions_contiguous([root, {**rotated, "binlog_files": ["bin.1", "bin.2", "bin.3"]}])


def test_row_guard_pages_across_rotation_and_stops_at_fixed_end():
    from db_incremental_core import verify_row_events

    plan = plan_incremental_backup(BinlogPosition("b.1", 100), BinlogPosition("b.2", 40),
                                   available_files=["b.1", "b.2"], allow_rotation=True)
    pages = {
        ("b.1", 100): [("b.1", 100, "Query", 1, 120, "BEGIN")],
        ("b.1", 120): [("b.1", 120, "Rotate", 1, 160, "")],
        ("b.2", 4): [("b.2", 4, "Write_rows", 1, 40, ""), ("b.2", 40, "Query", 1, 90, "DROP TABLE t")],
    }
    verify_row_events(plan, {"b.1": 160}, lambda f, p: pages.pop((f, p)))
    assert not pages


@pytest.mark.parametrize("rows", [
    [], [("b.1", 101, "Query", 1, 140, "BEGIN")], [("b.1", 100, "Query", 1, 150, "BEGIN")],
    [("b.1", 100, "Transaction_payload", 1, 140, "")], [("b.1", 100, "Query", 1, 140, "RENAME TABLE a TO b")],
    [("b.1", 100, "Query", 1, 100, "BEGIN")], [("b.1", 100, "Query_compressed", 1, 140, "")],
])
def test_row_guard_fails_closed(rows):
    from db_incremental_core import verify_row_events

    plan = plan_incremental_backup(BinlogPosition("b.1", 100), BinlogPosition("b.1", 140),
                                   available_files=["b.1"], allow_rotation=True)
    with pytest.raises(IncrementalChainBrokenError):
        verify_row_events(plan, {}, lambda f, p: rows)


def _ddl_reads(sqls, database="demo"):
    from db_incremental_core import plan_database_reads

    events = [("b.1", i, kind, 1, i + 1, info) for i, (kind, info) in enumerate(sqls, 4)]
    plan = IncrementalPlan(BinlogPosition("b.1", 4), BinlogPosition("b.1", 4 + len(events)), ("b.1",))
    return plan_database_reads(plan, {}, lambda f, p: [events[p - 4]], database=database)


def test_ddl_reads_keep_order_and_isolate_foreign_database_across_pages():
    reads = _ddl_reads([
        ("Anonymous_Gtid", ""), ("Query", "CREATE TABLE demo.t(id INT) /* xid=42 */"),
        ("Query", "BEGIN"), ("Write_rows", ""), ("Xid", ""),
        ("Gtid", ""), ("Query", "use `other`; ALTER TABLE t ADD c INT"),
        ("Query", "use `demo`; ALTER TABLE `t` ADD COLUMN flag INT"),
        ("Update_rows", ""), ("Query", "DROP TABLE IF EXISTS `demo`.`old` /* generated by server */"),
    ])
    assert [(r.plan.start.position, r.plan.end.position, r.table_ddl) for r in reads] == [
        (4, 6, True), (6, 9, False), (11, 12, True), (12, 13, False), (13, 14, True),
    ]


@pytest.mark.parametrize("sql", [
    "CREATE TABLE t (id int)", "DROP TABLE demo.t,other.z", "ALTER TABLE demo.t RENAME TO other.t",
    "CREATE TABLE demo.t LIKE other.t", "CREATE TABLE demo.t (id int) SELECT * FROM other.t",
    "ALTER TABLE demo.t ADD FOREIGN KEY (x) REFERENCES other.t(x)",
    "DROP TABLE demo.t; DROP TABLE other.t", "CREATE TABLE demo.t (id int) /*!50100 SELECT * FROM x */",
    "ALTER TABLE demo.t EXCHANGE PARTITION p WITH TABLE other.t", "DROP TABLE `demo.x`.t",
    "CREATE TABLE demo.t (id int) ENGINE=FEDERATED CONNECTION='unknown'",
])
def test_unprovable_ddl_does_not_become_unfiltered_read(sql):
    with pytest.raises(IncrementalChainBrokenError, match="DDL"):
        _ddl_reads([("Query", sql)])


@pytest.mark.parametrize("kind", [
    "Write_rows_v1", "Update_rows_v1", "Delete_rows_v1", "Update_rows_partial",
])
def test_server_specific_row_event_names_stay_incremental(kind):
    """事件名取自 MariaDB 与 MySQL 源码的 SHOW BINLOG EVENTS 输出，MariaDB 默认写入 v1 行事件。"""
    events = [("Gtid", "BEGIN GTID 0-1-7"), ("Table_map", "table_id: 1"), (kind, ""), ("Xid", "")]
    for database in ("demo", None):
        reads = _ddl_reads(events, database)
        assert [r.table_ddl for r in reads] == [False]


def test_multiline_table_ddl_keeps_order():
    reads = _ddl_reads([("Query", "use `demo`; CREATE TABLE t (\r\n  id INT\r\n)"),
                        ("Query", "ALTER TABLE demo.t\n\tADD c INT")])
    assert [r.table_ddl for r in reads] == [True]


def test_query_inside_transaction_never_splits_it():
    with pytest.raises(IncrementalChainBrokenError):
        _ddl_reads([("Query", "BEGIN"), ("Query", "CREATE TABLE demo.t(id int)")])


def test_foreign_ddl_only_advances_coordinate_without_reading_any_sql():
    reads = _ddl_reads([("Anonymous_Gtid", ""), ("Query", "DROP TABLE other.t")])
    assert len(reads) == 1 and not reads[0].table_ddl
    assert reads[0].plan.start == reads[0].plan.end == BinlogPosition("b.1", 6)


def test_cross_file_reads_do_not_unfilter_rows_or_rotate_event():
    from db_incremental_core import plan_database_reads

    plan = IncrementalPlan(BinlogPosition("bin.1", 4), BinlogPosition("bin.2", 100), ("bin.1", "bin.2"))
    events = {"bin.1": [("bin.1", 4, "Query", 1, 15, "CREATE TABLE demo.t(id int)"),
                        ("bin.1", 15, "Rotate", 1, 20, "")],
              "bin.2": [("bin.2", 4, "Format_desc", 1, 20, ""),
                        ("bin.2", 20, "Write_rows", 1, 60, ""),
                        ("bin.2", 60, "Query", 1, 100, "DROP TABLE demo.t /* generated by server */ /* xid=1 */")]}
    reads = plan_database_reads(plan, {"bin.1": 20}, lambda f, p: events[f], database="demo")
    assert [r.table_ddl for r in reads] == [True, False, True]
    assert reads[1].plan == IncrementalPlan(BinlogPosition("bin.1", 15), BinlogPosition("bin.2", 60), plan.files)
