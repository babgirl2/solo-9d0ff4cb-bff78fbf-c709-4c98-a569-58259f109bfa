"""磁带归架库位：日常换位 / 对调，以及盘点抽查校正。

术语：
- 库位（location）：磁带架上放一卷带的位置，例如 ``A-01``。
- 库位表：``库位 -> 卷号`` 的映射；卷号为空表示该库位是空位。
- 已生效库位表：最近一次成功的登记、换位、对调或盘点更正之后的表，
  带一个单调递增的 ``version``。计划只使用某一版已生效表。

盘点流程：
1. ``start_inventory`` 冻结一份库位表快照，记下版本号；
2. 盘点期间仍可日常换位/对调，所有被改动过的库位都记入 dirty 集合，
   即使之后移回原位也不会清除；
3. ``apply_spot_checks`` 一次提交整批抽查结果：
   - 如果抽查到的库位在盘点开始后动过 -> 冲突（移回原位也算）；
   - 如果整批更正后同一卷会出现在两个库位 -> 冲突；
   - 任一冲突都整批不更新，只返回冲突库位；
   - 没有冲突时，抽查库位以扫描结果为准，未抽查库位保留**提交时**
     的登记（包括盘点期间的换位结果）。
"""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone


class ArchiveError(Exception):
    """库位/盘点相关错误的基类。"""


class InvalidLocationError(ArchiveError, ValueError):
    def __init__(self, location: str):
        super().__init__(f"非法库位: {location!r}")
        self.location = location


class LocationOccupiedError(ArchiveError):
    def __init__(self, location: str, occupant: int):
        super().__init__(f"库位 {location} 已被卷 {occupant} 占用")
        self.location = location
        self.occupant = occupant


class InventoryActiveError(ArchiveError):
    def __init__(self, inventory_id: str):
        super().__init__(f"盘点 {inventory_id} 仍在进行")
        self.inventory_id = inventory_id


class UnknownInventoryError(ArchiveError):
    def __init__(self, inventory_id: str):
        super().__init__(f"盘点不存在或已结束: {inventory_id}")
        self.inventory_id = inventory_id


class UnknownVolumeError(ArchiveError):
    def __init__(self, volumes: list[int]):
        super().__init__(f"以下卷没有登记库位，无法对调: {volumes}")
        self.volumes = volumes


class InventoryConflictError(ArchiveError):
    """整批更正存在冲突；此时库位表与版本均未改变。"""

    def __init__(self, conflicts: list[dict], locations: list[str]):
        super().__init__("盘点更正存在冲突，整批未更新")
        self.conflicts = conflicts
        self.locations = locations


@dataclass(frozen=True)
class LocationEntry:
    location: str
    volume: int | None


@dataclass(frozen=True)
class LocationTable:
    version: int
    entries: tuple[LocationEntry, ...]


@dataclass(frozen=True)
class SpotCheck:
    location: str
    volume: int | None


@dataclass
class Inventory:
    inventory_id: str
    started_at: datetime
    snapshot_version: int
    snapshot: dict[str, int | None]
    dirty_locations: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class InventoryView:
    inventory_id: str
    started_at: datetime
    snapshot_version: int
    entries: tuple[LocationEntry, ...]
    dirty_locations: tuple[str, ...]


@dataclass(frozen=True)
class InventoryResult:
    inventory_id: str
    previous_version: int
    location_table_version: int
    checked_locations: tuple[str, ...]
    cleared_locations: tuple[str, ...]
    unchecked_locations: tuple[str, ...]
    entries: tuple[LocationEntry, ...]


def normalize_location(location: str) -> str:
    """校验并规范化库位名：去首尾空白，不允许空白或斜杠。"""
    value = location.strip()
    if not value or len(value) > 32 or "/" in value or any(ch.isspace() for ch in value):
        raise InvalidLocationError(location)
    return value


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ArchiveStore:
    """内存库位仓库：登记、换位、对调、盘点快照与整批更正。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # 已登记的库位（含空位，值为 None），保持“库位表”的完整视图
        self._locations: dict[str, int | None] = {}
        self._version = 1
        self._inventory: Inventory | None = None

    # ---------- 读写库位表 ----------

    def table(self) -> LocationTable:
        with self._lock:
            return self._table_locked()

    def _table_locked(self) -> LocationTable:
        entries = tuple(
            LocationEntry(location=loc, volume=self._locations[loc])
            for loc in sorted(self._locations)
        )
        return LocationTable(version=self._version, entries=entries)

    def plan_snapshot(self) -> tuple[dict[int, str], int]:
        """取一份“卷号 -> 库位”的只读快照及其版本号，供生成计划使用。

        快照在一次锁内取得，因此同一份计划的所有装带步骤只会看到同一版
        已生效库位表，不会混入生成过程中发生的换位。
        """
        with self._lock:
            mapping = {
                volume: location
                for location, volume in self._locations.items()
                if volume is not None
            }
            return mapping, self._version

    def _location_of_locked(self, volume: int) -> str | None:
        for location, occupant in self._locations.items():
            if occupant == volume:
                return location
        return None

    def register(self, volume: int, location: str) -> LocationTable:
        """登记/换位：把卷放到指定库位。

        - 卷若原本在别的库位，会从原库位移走（原库位保留为空位）；
        - 目标库位必须为空，已被别的卷占用时拒绝，需用 ``swap`` 对调；
        - 幂等：卷已在该库位时不改变版本。
        """
        location = normalize_location(location)
        with self._lock:
            occupant = self._locations.get(location)
            if occupant == volume:
                return self._table_locked()
            if occupant is not None:
                raise LocationOccupiedError(location, occupant)

            old = self._location_of_locked(volume)
            changed: set[str] = set()
            if old is not None and old != location:
                self._locations[old] = None
                changed.add(old)
            self._locations[location] = volume
            changed.add(location)
            self._commit_locked(changed)
            return self._table_locked()

    def swap(self, volume_a: int, volume_b: int) -> LocationTable:
        """对调两卷的库位；两卷都必须已登记库位。"""
        if volume_a == volume_b:
            raise ValueError("对调的两卷不能是同一卷")
        with self._lock:
            loc_a = self._location_of_locked(volume_a)
            loc_b = self._location_of_locked(volume_b)
            missing = sorted(
                v for v, loc in ((volume_a, loc_a), (volume_b, loc_b)) if loc is None
            )
            if missing:
                raise UnknownVolumeError(missing)
            assert loc_a is not None and loc_b is not None
            self._locations[loc_a] = volume_b
            self._locations[loc_b] = volume_a
            self._commit_locked({loc_a, loc_b})
            return self._table_locked()

    def _commit_locked(self, changed: set[str]) -> None:
        self._version += 1
        if self._inventory is not None and changed:
            # “动过”按库位记；移回原位也不会清除，直到盘点结束/取消
            self._inventory.dirty_locations.update(changed)

    # ---------- 盘点 ----------

    def start_inventory(self) -> InventoryView:
        with self._lock:
            if self._inventory is not None:
                raise InventoryActiveError(self._inventory.inventory_id)
            inv = Inventory(
                inventory_id=uuid.uuid4().hex[:12],
                started_at=_now(),
                snapshot_version=self._version,
                snapshot=dict(self._locations),
            )
            self._inventory = inv
            return self._view_locked(inv)

    def current_inventory(self) -> InventoryView | None:
        with self._lock:
            if self._inventory is None:
                return None
            return self._view_locked(self._inventory)

    def cancel_inventory(self, inventory_id: str) -> None:
        with self._lock:
            if self._inventory is None or self._inventory.inventory_id != inventory_id:
                raise UnknownInventoryError(inventory_id)
            self._inventory = None

    def _view_locked(self, inv: Inventory) -> InventoryView:
        return InventoryView(
            inventory_id=inv.inventory_id,
            started_at=inv.started_at,
            snapshot_version=inv.snapshot_version,
            entries=tuple(
                LocationEntry(location=loc, volume=inv.snapshot[loc])
                for loc in sorted(inv.snapshot)
            ),
            dirty_locations=tuple(sorted(inv.dirty_locations)),
        )

    def apply_spot_checks(
        self, inventory_id: str, checks: list[SpotCheck]
    ) -> InventoryResult:
        """提交一批抽查结果；要么整批生效，要么抛冲突且什么都不改。"""
        if not checks:
            raise ValueError("抽查结果不能为空")
        normalized = [SpotCheck(normalize_location(c.location), c.volume) for c in checks]
        seen_locations: set[str] = set()
        for c in normalized:
            if c.location in seen_locations:
                raise ValueError(f"同一批抽查中重复的库位: {c.location}")
            seen_locations.add(c.location)

        with self._lock:
            inv = self._inventory
            if inv is None or inv.inventory_id != inventory_id:
                raise UnknownInventoryError(inventory_id)

            checked = [c.location for c in normalized]
            # 冲突 1：抽查的库位自盘点开始后动过（含移回原位）
            dirty_checked = sorted(set(checked) & inv.dirty_locations)
            conflicts: list[dict] = []
            if dirty_checked:
                conflicts.append(
                    {
                        "type": "location_changed_since_inventory_start",
                        "locations": dirty_checked,
                        "message": "抽查库位自盘点开始后被换位/对调过（即使已移回原位）",
                    }
                )

            # 未抽查的库位保留提交时的登记：以当前已生效表为底，
            # 只覆盖本批抽查到的库位。
            candidate = dict(self._locations)
            for c in normalized:
                candidate[c.location] = c.volume

            # 冲突 2：整批更正后同一卷出现在多个库位
            by_volume: dict[int, list[str]] = {}
            for location, volume in candidate.items():
                if volume is not None:
                    by_volume.setdefault(volume, []).append(location)
            duplicated = {
                volume: sorted(locs)
                for volume, locs in by_volume.items()
                if len(locs) > 1
            }
            for volume in sorted(duplicated):
                locs = duplicated[volume]
                conflicts.append(
                    {
                        "type": "duplicate_volume",
                        "volume": volume,
                        "locations": locs,
                        "message": f"整批更正后卷 {volume} 会同时占用 {len(locs)} 个库位",
                    }
                )

            if conflicts:
                locations = sorted(
                    {loc for conflict in conflicts for loc in conflict["locations"]}
                )
                raise InventoryConflictError(conflicts, locations)

            previous_version = self._version
            previous = self._locations
            cleared = sorted(
                c.location
                for c in normalized
                if c.volume is None and previous.get(c.location) is not None
            )
            self._locations = candidate
            if candidate != previous:
                self._version += 1

            result = InventoryResult(
                inventory_id=inv.inventory_id,
                previous_version=previous_version,
                location_table_version=self._version,
                checked_locations=tuple(sorted(checked)),
                cleared_locations=tuple(cleared),
                unchecked_locations=tuple(sorted(set(candidate) - set(checked))),
                entries=tuple(
                    LocationEntry(location=loc, volume=candidate[loc])
                    for loc in sorted(candidate)
                ),
            )
            self._inventory = None  # 一次盘点只接受一批成功的整批更正
            return result

    # ---------- 测试/演示辅助 ----------

    def reset(self) -> None:
        """清空库位表并取消进行中的盘点（仅用于测试和演示复位）。"""
        with self._lock:
            self._locations = {}
            self._version = 1
            self._inventory = None


archive = ArchiveStore()
