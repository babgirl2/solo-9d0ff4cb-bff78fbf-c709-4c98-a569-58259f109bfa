#!/usr/bin/env python3
"""库位盘点走查：对运行中的服务走一遍库位登记、盘点更正与盘点期间换位。

与 /docs 页面调用的是同一套 OpenAPI 接口。顺序：

A. 日常登记库位，装带计划标出归架库位；
B. 盘点开始后再抽查：有更正、有空位上报，未抽查库位保留提交时登记；
C. 盘点期间换位 → 抽查库位冲突，整批不更新，返回冲突库位；
D. 盘点期间换位后又移回原位 → 仍算冲突；
E. 整批更正后同一卷会占两处 → 冲突；
F. 未登记库位的卷 → 计划提示人工找带。

用法: python3 scripts/inventory_walkthrough.py [base_url]
"""
from __future__ import annotations

import json
import sys

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"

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


def show_table(title: str, body: dict) -> None:
    print(f"  {title}（版本 {body['version']}）")
    for e in body["entries"]:
        occupant = "空位" if e["volume"] is None else f"卷{e['volume']}"
        print(f"    {e['location']:<8} {occupant}")


def show_plan(plan: dict) -> None:
    print(
        f"  计划: 装带 {plan['mounts']} + 回卷 {plan['rewinds']} = {plan['cost']}；"
        f"库位表版本 {plan['location_table_version']}"
    )
    for s in plan["steps"]:
        if s["action"] == "mount":
            loc = s["location"] or "??（未登记，人工找带）"
            print(f"    {s['seq']:>2}. 装带  卷{s['volume']}  归架库位 {loc}")
        elif s["action"] == "rewind":
            print(f"    {s['seq']:>2}. 回卷  卷{s['volume']}")
        else:
            print(f"    {s['seq']:>2}. 读带  文件{s['file']}  卷{s['volume']} 序号{s['position']}")
    if plan["missing_locations"]:
        print(f"  !! 以下卷查不到库位，请人工找带: {plan['missing_locations']}")


def setup(client: httpx.Client) -> None:
    client.delete("/job")
    client.delete("/locations")
    for volume, location in [(1, "A-01"), (2, "A-02"), (3, "A-03")]:
        r = client.post("/locations/register", json={"volume": volume, "location": location})
        r.raise_for_status()
    r = client.post("/jobs", json=DEMO_JOB)
    r.raise_for_status()


def complete(client: httpx.Client, inventory_id: str, checks: list[dict]):
    return client.post(
        f"/inventory/{inventory_id}/complete", json={"checks": checks}
    )


def main() -> int:
    client = httpx.Client(base_url=BASE, timeout=10)
    # /docs 使用的 OpenAPI 文档必须包含本走查用到的接口
    openapi = client.get("/openapi.json").json()
    required = [
        "/locations",
        "/locations/register",
        "/locations/swap",
        "/inventory",
        "/inventory/{inventory_id}/complete",
    ]
    missing = [path for path in required if path not in openapi["paths"]]
    if missing:
        print(f"!! /docs 缺少接口: {missing}")
        return 1
    print(f"== /docs 已包含库位/盘点接口 {required}")

    print("\n== A. 日常登记库位并查看装带计划")
    setup(client)
    show_table("登记后的库位表", client.get("/locations").json())
    show_plan(client.post("/jobs", json=DEMO_JOB).json()["plan"])

    print("\n== B. 盘点：开始盘点，拿到库位表快照")
    inv = client.post("/inventory").json()
    print(f"  盘点 {inv['inventory_id']}，快照版本 {inv['snapshot_version']}")
    print(
        "  抽查: A-01=卷3、A-03=卷1（发现两卷放反了）、A-02=空位；"
        "A-02 未被抽查时会保留登记，这里显式上报空位"
    )
    r = complete(
        client,
        inv["inventory_id"],
        [
            {"location": "A-01", "volume": 3},
            {"location": "A-02", "volume": None},
            {"location": "A-03", "volume": 1},
        ],
    )
    print(f"  HTTP {r.status_code}")
    if r.status_code == 200:
        body = r.json()
        print(
            f"  已抽查 {body['checked_locations']}；"
            f"上报空位 {body['cleared_locations']}；"
            f"未抽查保留 {body['unchecked_locations']}；"
            f"版本 {body['previous_version']} -> {body['location_table_version']}"
        )
        show_table("更正后的库位表", {
            "version": body["location_table_version"], "entries": body["entries"]
        })
        show_plan(client.post("/jobs", json=DEMO_JOB).json()["plan"])
    else:
        print(f"  {json.dumps(r.json(), ensure_ascii=False)}")

    print("\n== C. 盘点期间换位 → 抽查该库位触发冲突")
    setup(client)
    inv = client.post("/inventory").json()
    r = client.post("/locations/swap", json={"volume_a": 1, "volume_b": 2})
    print(f"  盘点开始后对调卷1/卷2，库位表版本 -> {r.json()['version']}")
    before = client.get("/locations").json()
    r = complete(client, inv["inventory_id"], [{"location": "A-01", "volume": 2}])
    print(f"  抽查 A-01=卷2: HTTP {r.status_code}")
    if r.status_code == 409:
        detail = r.json()["detail"]
        print(f"  冲突库位: {detail['locations']}；原因: {detail['conflicts'][0]['message']}")
        after = client.get("/locations").json()
        print(f"  库位表版本仍是 {after['version']}，内容未变: {before == after}")
    print("  改为只抽查没被动过的 A-03；A-01/A-02 保留提交时的登记（对调结果）")
    r = complete(client, inv["inventory_id"], [{"location": "A-03", "volume": 3}])
    print(f"  HTTP {r.status_code}")
    if r.status_code == 200:
        show_table("更正后的库位表", {
            "version": r.json()["location_table_version"], "entries": r.json()["entries"]
        })

    print("\n== D. 盘点期间换位后又移回 → 仍算冲突")
    setup(client)
    inv = client.post("/inventory").json()
    client.post("/locations/swap", json={"volume_a": 1, "volume_b": 2})
    client.post("/locations/swap", json={"volume_a": 1, "volume_b": 2})
    print("  已对调卷1/卷2 再对调回来（库位表恢复原样）")
    r = complete(client, inv["inventory_id"], [{"location": "A-01", "volume": 1}])
    print(f"  抽查 A-01=卷1: HTTP {r.status_code}")
    if r.status_code == 409:
        print(f"  冲突库位: {r.json()['detail']['locations']}")

    print("\n== E. 整批更正后同一卷占两处 → 冲突")
    setup(client)
    inv = client.post("/inventory").json()
    r = complete(client, inv["inventory_id"], [{"location": "A-02", "volume": 1}])
    print(f"  抽查 A-02=卷1（卷1 仍登记在 A-01）: HTTP {r.status_code}")
    if r.status_code == 409:
        detail = r.json()["detail"]
        print(f"  冲突库位: {detail['locations']}")
        print(f"  原因: {detail['conflicts'][0]['message']}")

    print("\n== F. 未登记库位的卷 → 计划提示人工找带")
    client.delete("/locations")
    client.post("/locations/register", json={"volume": 1, "location": "A-01"})
    plan = client.post("/jobs", json=DEMO_JOB).json()["plan"]
    print(f"  只登记了卷1；计划缺失库位的卷: {plan['missing_locations']}")
    show_plan(plan)

    print("\n== 走查结束 ==")
    return 0


if __name__ == "__main__":
    sys.exit(main())
