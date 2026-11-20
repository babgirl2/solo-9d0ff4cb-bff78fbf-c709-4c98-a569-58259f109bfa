"""库位表与盘点的单元测试：登记/换位/对调、快照隔离、冲突规则。"""
import pytest

from app.archive import (
    ArchiveStore,
    InventoryActiveError,
    InventoryConflictError,
    InvalidLocationError,
    LocationOccupiedError,
    UnknownInventoryError,
    UnknownVolumeError,
    SpotCheck,
    normalize_location,
)


def table_map(store: ArchiveStore) -> dict[str, int | None]:
    return {e.location: e.volume for e in store.table().entries}


@pytest.fixture()
def store() -> ArchiveStore:
    s = ArchiveStore()
    s.register(1, "A-01")
    s.register(2, "A-02")
    s.register(3, "A-03")
    return s


# ---------- 日常维护 ----------


def test_register_and_move_keeps_old_location_as_empty(store):
    assert table_map(store) == {"A-01": 1, "A-02": 2, "A-03": 3}
    v = store.table().version
    store.register(1, "A-09")  # 换到新库位
    assert table_map(store) == {"A-01": None, "A-02": 2, "A-03": 3, "A-09": 1}
    assert store.table().version == v + 1


def test_register_same_location_is_idempotent(store):
    v = store.table().version
    store.register(1, "A-01")
    assert store.table().version == v


def test_register_occupied_location_rejected(store):
    with pytest.raises(LocationOccupiedError):
        store.register(1, "A-02")
    assert table_map(store)["A-02"] == 2


def test_swap_two_volumes(store):
    store.swap(1, 3)
    assert table_map(store) == {"A-01": 3, "A-02": 2, "A-03": 1}


def test_swap_with_unregistered_volume_rejected(store):
    before = table_map(store)
    with pytest.raises(UnknownVolumeError):
        store.swap(1, 42)
    assert table_map(store) == before


def test_move_away_leaves_empty_slot(store):
    store.register(2, "B-02")  # 换位：A-02 变空位
    assert table_map(store)["A-02"] is None
    assert store.table().entries[1].location == "A-02"


def test_invalid_location_names():
    for bad in ["", "   ", "A 01", "A/01", "x" * 33]:
        with pytest.raises(InvalidLocationError):
            normalize_location(bad)
    assert normalize_location("  A-01  ") == "A-01"


def test_plan_snapshot_contains_only_occupied_locations(store):
    store.register(2, "B-02")
    mapping, version = store.plan_snapshot()
    assert mapping == {1: "A-01", 2: "B-02", 3: "A-03"}
    assert version == store.table().version


def test_plan_snapshot_is_isolated_from_later_moves(store):
    mapping, version = store.plan_snapshot()
    store.swap(1, 2)  # 计划生成后发生的换位
    assert mapping == {1: "A-01", 2: "A-02", 3: "A-03"}  # 快照不变
    assert store.plan_snapshot() == ({1: "A-02", 2: "A-01", 3: "A-03"}, version + 1)


# ---------- 盘点：快照与更正 ----------


def test_inventory_snapshot_is_frozen_while_table_moves(store):
    view = store.start_inventory()
    assert {e.location: e.volume for e in view.entries} == {
        "A-01": 1, "A-02": 2, "A-03": 3,
    }
    store.swap(1, 2)
    again = store.current_inventory()
    assert {e.location: e.volume for e in again.entries} == {
        "A-01": 1, "A-02": 2, "A-03": 3,
    }  # 快照不变


def test_inventory_correction_uses_scan_and_keeps_unchecked(store):
    view = store.start_inventory()
    result = store.apply_spot_checks(
        view.inventory_id,
        [SpotCheck("A-01", 9), SpotCheck("A-03", None)],
    )
    # A-01 以扫描为准；A-03 上报空位；A-02 未抽查，保留提交时登记
    assert table_map(store) == {"A-01": 9, "A-02": 2, "A-03": None}
    assert result.checked_locations == ("A-01", "A-03")
    assert result.cleared_locations == ("A-03",)
    assert result.unchecked_locations == ("A-02",)
    assert store.current_inventory() is None  # 盘点结束


def test_inventory_keeps_daily_swap_of_unchecked_location(store):
    view = store.start_inventory()
    store.swap(2, 3)  # 盘点期间日常对调
    store.apply_spot_checks(view.inventory_id, [SpotCheck("A-01", 1)])
    # A-02/A-03 未抽查：保留“提交时”的登记（对调后的结果）
    assert table_map(store) == {"A-01": 1, "A-02": 3, "A-03": 2}


def test_inventory_conflict_when_checked_location_moved(store):
    view = store.start_inventory()
    store.swap(1, 2)
    # 抽查结果本身与“扫到的卷”互相自洽（1@A-01、2@A-02），只因库位动过就冲突
    with pytest.raises(InventoryConflictError) as excinfo:
        store.apply_spot_checks(
            view.inventory_id, [SpotCheck("A-01", 1), SpotCheck("A-02", 2)]
        )
    assert excinfo.value.conflicts[0]["type"] == "location_changed_since_inventory_start"
    assert excinfo.value.locations == ["A-01", "A-02"]
    assert table_map(store) == {"A-01": 2, "A-02": 1, "A-03": 3}  # 未更新


def test_inventory_conflict_even_if_moved_back(store):
    view = store.start_inventory()
    before = store.table().version
    store.swap(1, 2)
    store.swap(1, 2)  # 移回原位
    assert table_map(store) == {"A-01": 1, "A-02": 2, "A-03": 3}
    with pytest.raises(InventoryConflictError) as excinfo:
        store.apply_spot_checks(view.inventory_id, [SpotCheck("A-01", 1)])
    assert excinfo.value.locations == ["A-01"]
    assert store.table().version == before + 2  # 两次换位各升一版，更正没有再升


def test_inventory_only_dirty_locations_conflict(store):
    view = store.start_inventory()
    store.swap(1, 2)
    # A-03 没被动过，可以正常抽查；A-01 被动过则整批被拒
    with pytest.raises(InventoryConflictError):
        store.apply_spot_checks(view.inventory_id, [SpotCheck("A-01", 1)])
    result = store.apply_spot_checks(view.inventory_id, [SpotCheck("A-03", 3)])
    assert result.checked_locations == ("A-03",)


def test_inventory_conflict_when_correction_duplicates_volume(store):
    view = store.start_inventory()
    with pytest.raises(InventoryConflictError) as excinfo:
        store.apply_spot_checks(view.inventory_id, [SpotCheck("A-01", 2)])
    conflicts = excinfo.value.conflicts
    assert conflicts[0]["type"] == "duplicate_volume"
    assert conflicts[0]["volume"] == 2
    assert conflicts[0]["locations"] == ["A-01", "A-02"]
    assert table_map(store) == {"A-01": 1, "A-02": 2, "A-03": 3}


def test_inventory_correction_can_move_volume_between_locations(store):
    view = store.start_inventory()
    # 扫描发现 1、2 互换：两处一起上报就不算重复
    result = store.apply_spot_checks(
        view.inventory_id, [SpotCheck("A-01", 2), SpotCheck("A-02", 1)]
    )
    assert table_map(store) == {"A-01": 2, "A-02": 1, "A-03": 3}
    assert result.cleared_locations == ()


def test_inventory_single_batch_only(store):
    view = store.start_inventory()
    store.apply_spot_checks(view.inventory_id, [SpotCheck("A-01", 1)])
    with pytest.raises(UnknownInventoryError):
        store.apply_spot_checks(view.inventory_id, [SpotCheck("A-02", 2)])


def test_inventory_start_twice_rejected_and_cancel(store):
    view = store.start_inventory()
    with pytest.raises(InventoryActiveError):
        store.start_inventory()
    store.cancel_inventory(view.inventory_id)
    assert store.current_inventory() is None
    assert table_map(store) == {"A-01": 1, "A-02": 2, "A-03": 3}
    with pytest.raises(UnknownInventoryError):
        store.cancel_inventory(view.inventory_id)


def test_inventory_validates_duplicate_checked_locations(store):
    view = store.start_inventory()
    with pytest.raises(ValueError):
        store.apply_spot_checks(
            view.inventory_id, [SpotCheck("A-01", 1), SpotCheck("A-01", 2)]
        )
