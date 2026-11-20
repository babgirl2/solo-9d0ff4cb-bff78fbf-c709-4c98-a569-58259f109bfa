"""库位/盘点 API 测试：登记、换位、对调、盘点更正与冲突（含计划库位标注）。"""
import pytest
from fastapi.testclient import TestClient

from app.archive import archive
from app.main import app

client = TestClient(app)

DEMO_JOB = {
    "files": ["A", "B", "C", "D", "E", "F"],
    "copies": [
        {"file": "A", "volume": 1, "position": 2},
        {"file": "A", "volume": 2, "position": 5},
        {"file": "B", "volume": 1, "position": 6},
        {"file": "C", "volume": 2, "position": 1},
        {"file": "C", "volume": 3, "position": 4},
        {"file": "D", "volume": 3, "position": 1},
        {"file": "E", "volume": 3, "position": 6},
        {"file": "F", "volume": 1, "position": 9},
        {"file": "F", "volume": 3, "position": 8},
    ],
}


@pytest.fixture(autouse=True)
def reset_state():
    client.delete("/job")
    archive.reset()
    yield
    client.delete("/job")
    archive.reset()


def register(volume, location):
    return client.post("/locations/register", json={"volume": volume, "location": location})


def register_demo_locations():
    assert register(1, "A-01").status_code == 200
    assert register(2, "A-02").status_code == 200
    assert register(3, "A-03").status_code == 200


def table():
    body = client.get("/locations").json()
    return body["version"], {e["location"]: e["volume"] for e in body["entries"]}


def mount_steps(plan):
    return [(s["volume"], s["location"]) for s in plan["steps"] if s["action"] == "mount"]


# ---------- 日常维护 ----------


def test_register_move_and_occupied_conflict():
    register_demo_locations()
    version, current = table()
    assert current == {"A-01": 1, "A-02": 2, "A-03": 3}

    resp = register(2, "B-07")  # 换位：原库位保留为空位
    assert resp.status_code == 200
    updated = resp.json()
    assert updated["version"] == version + 1
    assert {e["location"]: e["volume"] for e in updated["entries"]} == {
        "A-01": 1,
        "A-02": None,
        "A-03": 3,
        "B-07": 2,
    }

    resp = register(1, "A-03")  # 目标被卷 3 占用
    assert resp.status_code == 409
    assert table()[0] == version + 1  # 版本未变


def test_swap_and_rejections():
    register_demo_locations()
    resp = client.post("/locations/swap", json={"volume_a": 1, "volume_b": 3})
    assert resp.status_code == 200
    assert {e["location"]: e["volume"] for e in resp.json()["entries"]}["A-01"] == 3

    assert client.post(
        "/locations/swap", json={"volume_a": 1, "volume_b": 1}
    ).status_code == 422
    assert client.post(
        "/locations/swap", json={"volume_a": 1, "volume_b": 99}
    ).status_code == 404


def test_invalid_location_name_422():
    resp = register(1, "A 01")
    assert resp.status_code == 422


# ---------- 计划标注 ----------


def test_plan_mounts_carry_locations_from_one_table_version():
    register_demo_locations()
    version, _ = table()
    body = client.post("/jobs", json=DEMO_JOB).json()
    plan = body["plan"]
    assert plan["location_table_version"] == version
    assert plan["missing_locations"] == []
    # 计划用卷 1、3（卷 1 初始即当前卷时不装带；这里空机，两卷都装）
    assert mount_steps(plan) == [(1, "A-01"), (3, "A-03")]
    # 读带步骤不带库位
    assert all(
        s["location"] is None for s in plan["steps"] if s["action"] != "mount"
    )


def test_plan_flags_volumes_without_location():
    register(1, "A-01")  # 只登记卷 1
    body = client.post("/jobs", json=DEMO_JOB).json()
    plan = body["plan"]
    assert mount_steps(plan) == [(1, "A-01"), (3, None)]
    assert plan["missing_locations"] == [3]


def test_plan_reflects_latest_effective_table_after_swap():
    register_demo_locations()
    client.post("/locations/swap", json={"volume_a": 1, "volume_b": 2})
    plan = client.post("/jobs", json=DEMO_JOB).json()["plan"]
    assert mount_steps(plan) == [(1, "A-02"), (3, "A-03")]


# ---------- 盘点 ----------


def start_inventory():
    resp = client.post("/inventory")
    assert resp.status_code == 201, resp.text
    return resp.json()


def complete(inventory_id, checks):
    return client.post(f"/inventory/{inventory_id}/complete", json={"checks": checks})


def test_inventory_flow_corrects_checked_and_keeps_unchecked():
    register_demo_locations()
    inv = start_inventory()
    assert inv["snapshot_version"] == table()[0]
    assert {e["location"]: e["volume"] for e in inv["entries"]} == {
        "A-01": 1, "A-02": 2, "A-03": 3,
    }

    resp = complete(
        inv["inventory_id"],
        [
            {"location": "A-01", "volume": 7},  # 抽查发现卷号登记错了
            {"location": "A-03", "volume": None},  # 上报空位
        ],
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert result["checked_locations"] == ["A-01", "A-03"]
    assert result["cleared_locations"] == ["A-03"]
    assert result["unchecked_locations"] == ["A-02"]
    assert result["location_table_version"] == inv["snapshot_version"] + 1
    assert {e["location"]: e["volume"] for e in result["entries"]} == {
        "A-01": 7, "A-02": 2, "A-03": None,
    }
    assert client.get("/inventory").status_code == 404  # 盘点已结束


def test_inventory_unchecked_location_keeps_swap_done_during_inventory():
    register_demo_locations()
    inv = start_inventory()
    client.post("/locations/swap", json={"volume_a": 2, "volume_b": 3})
    resp = complete(inv["inventory_id"], [{"location": "A-01", "volume": 1}])
    assert resp.status_code == 200, resp.text
    assert {e["location"]: e["volume"] for e in resp.json()["entries"]} == {
        "A-01": 1, "A-02": 3, "A-03": 2,
    }


def test_inventory_conflict_lists_locations_and_updates_nothing():
    register_demo_locations()
    inv = start_inventory()
    client.post("/locations/swap", json={"volume_a": 1, "volume_b": 2})
    version_before, before = table()

    resp = complete(
        inv["inventory_id"],
        # 扫描结果与对调后的现状一致（A-01 上是卷 2），仍因“动过”被拒
        [{"location": "A-01", "volume": 2}, {"location": "A-03", "volume": 3}],
    )
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["locations"] == ["A-01"]  # 只有被动过的 A-01 冲突
    assert detail["conflicts"][0]["type"] == "location_changed_since_inventory_start"
    assert detail["location_table_version"] == version_before
    assert table() == (version_before, before)
    # 盘点仍在进行，可换一批不碰 A-01 的抽查
    assert client.get("/inventory").status_code == 200


def test_inventory_conflict_even_after_moving_back():
    register_demo_locations()
    inv = start_inventory()
    client.post("/locations/swap", json={"volume_a": 1, "volume_b": 2})
    client.post("/locations/swap", json={"volume_a": 1, "volume_b": 2})  # 移回原位
    resp = complete(inv["inventory_id"], [{"location": "A-01", "volume": 1}])
    assert resp.status_code == 409
    assert resp.json()["detail"]["locations"] == ["A-01"]


def test_inventory_conflict_on_duplicate_volume_in_batch():
    register_demo_locations()
    inv = start_inventory()
    version_before, before = table()
    # 抽查说 A-02 上是卷 1；卷 1 仍登记在 A-01（未抽查，保留提交时登记）
    resp = complete(inv["inventory_id"], [{"location": "A-02", "volume": 1}])
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["conflicts"][0]["type"] == "duplicate_volume"
    assert detail["conflicts"][0]["volume"] == 1
    assert detail["locations"] == ["A-01", "A-02"]
    assert table() == (version_before, before)


def test_inventory_batch_can_swap_two_locations_together():
    register_demo_locations()
    inv = start_inventory()
    resp = complete(
        inv["inventory_id"],
        [{"location": "A-01", "volume": 2}, {"location": "A-02", "volume": 1}],
    )
    assert resp.status_code == 200, resp.text
    assert {e["location"]: e["volume"] for e in resp.json()["entries"]} == {
        "A-01": 2, "A-02": 1, "A-03": 3,
    }


def test_inventory_view_reports_dirty_locations():
    register_demo_locations()
    inv = start_inventory()
    client.post("/locations/register", json={"volume": 2, "location": "B-07"})
    client.post("/locations/swap", json={"volume_a": 1, "volume_b": 3})
    view = client.get("/inventory").json()
    # register 动了 A-02/B-07，swap 动了 A-01/A-03
    assert view["dirty_locations"] == ["A-01", "A-02", "A-03", "B-07"]
    assert view["inventory_id"] == inv["inventory_id"]


def test_inventory_conflict_after_register_moved_checked_location():
    register_demo_locations()
    inv = start_inventory()
    client.post("/locations/register", json={"volume": 2, "location": "B-07"})
    resp = complete(inv["inventory_id"], [{"location": "A-02", "volume": 2}])
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    # A-02 动过；且抽查会把卷 2 同时留在 A-02 与 B-07
    assert detail["locations"] == ["A-02", "B-07"]
    assert table()[1]["A-02"] is None  # 登记已生效（原库位变空位），未被更正覆盖


def test_inventory_unknown_or_cancelled():
    inv = start_inventory()
    resp = complete("nope", [{"location": "A-01", "volume": 1}])
    assert resp.status_code == 404
    assert client.delete(f"/inventory/{inv['inventory_id']}").status_code == 204
    assert complete(inv["inventory_id"], [{"location": "A-01", "volume": 1}]).status_code == 404


def test_inventory_start_twice_rejected():
    start_inventory()
    assert client.post("/inventory").status_code == 409


def test_plan_uses_corrected_table_after_inventory():
    register_demo_locations()
    inv = start_inventory()
    resp = complete(inv["inventory_id"], [{"location": "A-01", "volume": 3}, {"location": "A-03", "volume": 1}])
    assert resp.status_code == 200, resp.text
    plan = client.post("/jobs", json=DEMO_JOB).json()["plan"]
    assert plan["location_table_version"] == resp.json()["location_table_version"]
    assert mount_steps(plan) == [(1, "A-03"), (3, "A-01")]
