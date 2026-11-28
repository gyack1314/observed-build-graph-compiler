"""文件系统抽象。

* :class:`VirtualFS` 由 ``virtual-files.json`` 的初始素材与带时刻的写入事件驱动，
  用于可重复的本地演练；
* :class:`RealFS` 直接落到本地目录，供 CLI 的 ``build`` 命令使用。

两者只暴露合成操作需要的只读观察接口；写入事件只由虚拟场景注入，配方本身
不能执行任意写盘或启动外部进程。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path


def digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_text(text: str) -> str:
    return digest_bytes(text.encode("utf-8"))


@dataclass
class Observation:
    """一次观察的原始结果：是否存在、字节内容与内容摘要。"""

    exists: bool
    data: bytes | None
    sha256: str | None
    size: int | None

    @classmethod
    def missing(cls) -> "Observation":
        return cls(False, None, None, None)

    @classmethod
    def of(cls, data: bytes) -> "Observation":
        return cls(True, data, digest_bytes(data), len(data))


class VirtualFS:
    """按虚拟时钟提供文件观察。

    写入事件在 ``clock`` 到达对应时刻时生效；目录清单按名排序后整体取摘要，
    因此读取目录的顺序若不参与结果，无关文件的顺序变化不会改变事实。

    虚拟文件层可以叠加一个素材根目录（如设备目录 catalog.json）：叠加文件
    只读，且不会被虚拟写入覆盖。
    """

    def __init__(self, initial: dict[str, str], events: list | None = None,
                 overlay_root: Path | str | None = None,
                 overlay_allow: set[str] | None = None):
        self._initial: dict[str, str] = dict(initial)
        self._files: dict[str, bytes] = {
            path: text.encode("utf-8") for path, text in initial.items()
        }
        write_events = [
            tuple(event) for event in (events or []) if event[1] == "write"
        ]
        # events: [[time, "write", path, text], ...]
        self._all_events = sorted(write_events, key=lambda event: event[0])
        self.clock = 0
        self._apply_until(0)
        self._overlay: dict[str, bytes] = {}
        if overlay_root is not None:
            root = Path(overlay_root)
            for file in root.rglob("*"):
                if not file.is_file():
                    continue
                rel = file.relative_to(root).as_posix()
                if overlay_allow is not None and rel not in overlay_allow:
                    continue
                self._overlay[rel] = file.read_bytes()

    def _apply_until(self, time: int) -> list[str]:
        """从初始状态重放到 ``time``（含），返回生效的写入路径。"""
        files = {
            path: text.encode("utf-8") for path, text in self._initial.items()
        }
        changed = []
        for event_time, _, path, text in self._all_events:
            if event_time <= time:
                files[path] = text.encode("utf-8")
                changed.append(path)
        self._files = files
        return changed

    def advance_to(self, time: int) -> list[str]:
        """推进时钟并重放到该时刻，返回本次新生效的写入路径。"""
        previous = self.clock
        self.clock = max(self.clock, time)
        before = set(self._files)
        changed = self._apply_until(self.clock)
        # 只返回跨越 previous->clock 之间新生效的路径
        fresh = []
        for event_time, _, path, _ in self._all_events:
            if previous < event_time <= self.clock:
                fresh.append(path)
        return fresh

    def observe(self, path: str) -> Observation:
        if path in self._files:
            return Observation.of(self._files[path])
        if path in self._overlay:
            return Observation.of(self._overlay[path])
        return Observation.missing()

    def list_dir(self, path: str) -> tuple[str, ...]:
        prefix = "" if path in ("", ".") else path.rstrip("/") + "/"
        names = set()
        for candidate in set(self._files) | set(self._overlay):
            if candidate.startswith(prefix):
                names.add(candidate[len(prefix):].split("/", 1)[0])
        return tuple(sorted(names))

    def snapshot_paths(self) -> dict[str, str]:
        """当前全部路径 -> 内容摘要，供场景级变化比对。"""
        merged = dict(self._overlay)
        merged.update(self._files)
        return {path: digest_bytes(data) for path, data in sorted(merged.items())}

    def write(self, path: str, text: str) -> None:
        """供测试直接注入变更（绕过时钟）。"""
        self._files[path] = text.encode("utf-8")

    def revert_to(self, time: int) -> None:
        """把虚拟文件系统回放到指定时刻（含），供 start 基线观察使用。"""
        self.clock = time
        self._apply_until(time)


class RealFS:
    """本地目录上的等价只读观察接口。"""

    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        self.clock = 0

    def _resolve(self, path: str) -> Path:
        candidate = (self.root / path).resolve()
        if not candidate.is_relative_to(self.root):
            raise ValueError(f"观察路径越出素材根目录：{path}")
        return candidate

    def observe(self, path: str) -> Observation:
        target = self._resolve(path)
        if not target.is_file():
            return Observation.missing()
        data = target.read_bytes()
        return Observation.of(data)

    def list_dir(self, path: str) -> tuple[str, ...]:
        target = self._resolve(path)
        if not target.is_dir():
            return ()
        return tuple(sorted(child.name for child in target.iterdir()))

    def snapshot_paths(self) -> dict[str, str]:
        out = {}
        for file in self.root.rglob("*"):
            if file.is_file():
                rel = file.relative_to(self.root).as_posix()
                out[rel] = digest_bytes(file.read_bytes())
        return out

    def advance_to(self, time: int) -> list[str]:
        self.clock = max(self.clock, time)
        return []
