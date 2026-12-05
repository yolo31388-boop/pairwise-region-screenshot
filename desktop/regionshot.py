"""区域截图工具的核心模型。

这里不直接操作 GUI/显示器，而是把区域截图的六个关键修复点实现为
可测试的纯函数：

* :func:`rgs_screen_origin` —— 把全局坐标换算到所在显示器的原点；
* :func:`rgs_target_monitor` —— 按选区（或光标）选出目标显示器，
  而不是永远抓主屏；
* :func:`rgs_stable_frame` —— 连续两帧一致才认为抓到了稳定帧；
* :func:`rgs_crop_selection` —— 复制时按选区裁剪，避免整屏粘贴；
* :func:`rgs_overlay_destroy` —— 浮层在退出时只销毁一次；
* :func:`rgs_session_isolate` —— 每次截图会话持有独立的状态副本。

其余 ``load/build/render/...`` 函数把上述行为串成一条可审计、可重放的
流程，便于在测试里验证整个生命周期。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from collections.abc import Mapping, Sequence

# 没有显示器信息时使用一块最小的默认屏，保证函数始终有确定结果。
_DEFAULT_MONITOR = {
    "id": 0,
    "x": 0,
    "y": 0,
    "width": 1920,
    "height": 1080,
    "scale": 1.0,
}

_CLAIMS = (
    "coordinates are translated to the screen origin",
    "capture targets the monitor that owns the selection",
    "only a stable frame is accepted",
    "copy is cropped to the selection",
    "overlay is destroyed exactly once on exit",
    "screenshot sessions are isolated from each other",
)


# ---------------------------------------------------------------------------
# 通用取值辅助
# ---------------------------------------------------------------------------


def _read(obj, *keys, default=None):
    """同时支持 Mapping 与普通对象的字段读取，跳过值为 None 的键。"""
    if isinstance(obj, Mapping):
        for key in keys:
            if key in obj and obj[key] is not None:
                return obj[key]
        return default
    for key in keys:
        if hasattr(obj, key):
            value = getattr(obj, key)
            if value is not None:
                return value
    return default


def _number(value, default=0):
    """把数值/数字字符串归一化成 int 或 float，失败时返回默认值。"""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return int(number) if number.is_integer() else number


def _coerce_point(value, default=(0, 0)):
    """把各种点表示归一化为 ``(x, y)``。"""
    if value is None:
        return default
    if isinstance(value, (str, bytes, bytearray)):
        return default
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = _number(value, default[0])
        return (number, number)
    if isinstance(value, Sequence) and len(value) >= 2:
        return (_number(value[0], default[0]), _number(value[1], default[1]))
    return (
        _number(_read(value, "x", "left", "l", default=default[0]), default[0]),
        _number(_read(value, "y", "top", "t", default=default[1]), default[1]),
    )


def _empty_rect():
    return {
        "x": 0,
        "y": 0,
        "width": 0,
        "height": 0,
        "left": 0,
        "top": 0,
        "right": 0,
        "bottom": 0,
    }


def _coerce_rect(value=None):
    """把选区归一化为带 left/top/right/bottom 的矩形。

    Mapping 支持 ``x/y/width/height``、``left/top/right/bottom`` 以及
    ``x1/y1/x2/y2``；四元序列按 ``(x, y, width, height)`` 解释。
    """
    if value is None or isinstance(value, (str, bytes, bytearray)):
        return _empty_rect()

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        x = y = _number(value)
        width = height = 0
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        if len(value) >= 4:
            x, y, width, height = (
                _number(value[0]),
                _number(value[1]),
                _number(value[2]),
                _number(value[3]),
            )
        elif len(value) >= 2:
            x, y = _number(value[0]), _number(value[1])
            width = height = 0
        else:
            return _empty_rect()
    else:
        x = _number(_read(value, "x", "left", "l", "x1", default=0))
        y = _number(_read(value, "y", "top", "t", "y1", default=0))
        width = _read(value, "width", "w")
        if width is None:
            right = _read(value, "right", "r", "x2")
            width = _number(right) - x if right is not None else 0
        else:
            width = _number(width)
        height = _read(value, "height", "h")
        if height is None:
            bottom = _read(value, "bottom", "b", "y2")
            height = _number(bottom) - y if bottom is not None else 0
        else:
            height = _number(height)

    # 负宽高表示反向拖拽，换算成左上角起点。
    if width < 0:
        x += width
        width = -width
    if height < 0:
        y += height
        height = -height

    return {
        "x": x,
        "y": y,
        "width": width,
        "height": height,
        "left": x,
        "top": y,
        "right": x + width,
        "bottom": y + height,
    }


# ---------------------------------------------------------------------------
# 显示器
# ---------------------------------------------------------------------------


def _normalize_monitors(raw=None):
    """把显示器列表归一化成统一的字典结构。"""
    if raw is None:
        return [dict(_DEFAULT_MONITOR)]

    if isinstance(raw, Mapping):
        nested = _read(raw, "monitors", "screens", "displays")
        if nested is not None and nested is not raw:
            return _normalize_monitors(nested)
        raw = [raw]

    if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, (list, tuple)):
        return [dict(_DEFAULT_MONITOR)]

    monitors = []
    for index, item in enumerate(raw):
        if item is None:
            item = {}
        monitor_id = _read(item, "id", "index", "name", default=index)
        x = _number(_read(item, "x", "left", default=0))
        y = _number(_read(item, "y", "top", default=0))
        width = _number(_read(item, "width", "w", default=1920))
        height = _number(_read(item, "height", "h", default=1080))
        if width <= 0:
            width = 1920
        if height <= 0:
            height = 1080
        scale = _read(item, "scale", "dpr", "device_pixel_ratio", default=1.0)
        try:
            scale = float(scale)
        except (TypeError, ValueError):
            scale = 1.0
        if scale <= 0:
            scale = 1.0
        monitors.append(
            {
                "id": monitor_id,
                "x": x,
                "y": y,
                "width": width,
                "height": height,
                "scale": scale,
            }
        )

    return monitors or [dict(_DEFAULT_MONITOR)]


def _monitor_for_point(px, py, monitors):
    """返回 ``(index, monitor, inside)``；越界时退化为距离最近的显示器。"""
    for index, monitor in enumerate(monitors):
        if (
            monitor["x"] <= px < monitor["x"] + monitor["width"]
            and monitor["y"] <= py < monitor["y"] + monitor["height"]
        ):
            return index, monitor, True

    def distance(index, monitor):
        cx = monitor["x"] + monitor["width"] / 2
        cy = monitor["y"] + monitor["height"] / 2
        return (px - cx) ** 2 + (py - cy) ** 2

    index = min(range(len(monitors)), key=lambda i: distance(i, monitors[i]))
    return index, monitors[index], False


def _overlap_area(rect, monitor):
    left = max(rect["left"], monitor["x"])
    top = max(rect["top"], monitor["y"])
    right = min(rect["right"], monitor["x"] + monitor["width"])
    bottom = min(rect["bottom"], monitor["y"] + monitor["height"])
    return max(0, right - left) * max(0, bottom - top)


def _local_rect(rect, monitor):
    """把全局矩形换算成显示器本地坐标并裁剪到显示器边界。"""
    width = monitor["width"]
    height = monitor["height"]
    left = min(max(rect["left"] - monitor["x"], 0), width)
    top = min(max(rect["top"] - monitor["y"], 0), height)
    right = min(max(rect["right"] - monitor["x"], 0), width)
    bottom = min(max(rect["bottom"] - monitor["y"], 0), height)
    return {
        "x": left,
        "y": top,
        "width": right - left,
        "height": bottom - top,
        "left": left,
        "top": top,
        "right": right,
        "bottom": bottom,
    }


def _coerce_target_input(value):
    """目标显示器函数接受点、矩形或包含 ``selection``/``point`` 的配置。"""
    if isinstance(value, Mapping):
        selection = _read(value, "selection")
        if selection is not None:
            return _coerce_rect(selection), True
        point = _read(value, "point", "cursor", "position")
        if point is not None:
            return _coerce_rect(_coerce_point(point)), False
    rect = _coerce_rect(value)
    return rect, rect["width"] > 0 and rect["height"] > 0


# ---------------------------------------------------------------------------
# 六个核心修复点
# ---------------------------------------------------------------------------


def rgs_screen_origin(point=None, monitors=None, *args, **kwargs):
    """把全局点换算到所在显示器原点，并返回本地坐标。

    返回值同时保留 ``local_x/local_y``（未裁剪的本地坐标）和
    ``x/y``（裁剪到显示器范围内的坐标），便于调用方区分“越界”与
    “屏幕坐标原点不同”这两类问题。
    """
    if isinstance(point, Mapping) and _read(point, "x", "y") is None:
        if monitors is None:
            monitors = _read(point, "monitors", "screens", "displays")
        point = _read(point, "point", "cursor", "position", default=(0, 0))

    px, py = _coerce_point(point)
    monitors = _normalize_monitors(monitors)
    index, monitor, inside = _monitor_for_point(px, py, monitors)

    local_x = px - monitor["x"]
    local_y = py - monitor["y"]
    clamped_x = min(max(local_x, 0), monitor["width"])
    clamped_y = min(max(local_y, 0), monitor["height"])

    return {
        "monitor": monitor["id"],
        "monitor_index": index,
        "monitor_origin": {"x": monitor["x"], "y": monitor["y"]},
        "global": {"x": px, "y": py},
        "global_x": px,
        "global_y": py,
        "local": {"x": local_x, "y": local_y},
        "local_x": local_x,
        "local_y": local_y,
        "x": clamped_x,
        "y": clamped_y,
        "inside": inside,
        "clamped": local_x != clamped_x or local_y != clamped_y,
        "scale": monitor["scale"],
    }


def rgs_target_monitor(selection_or_point=None, monitors=None, *args, **kwargs):
    """选出选区（或光标）所属的目标显示器。

    有面积时按与各显示器的重叠面积取最大者，覆盖“选区横跨两块屏”的
    情况；只给点则按点所在显示器。都找不到时返回最近显示器并标记
    ``found=False``，由抓取流程决定是否回退。
    """
    rect, has_area = _coerce_target_input(selection_or_point)
    if monitors is None and isinstance(selection_or_point, Mapping):
        monitors = _read(selection_or_point, "monitors", "screens", "displays")
    monitors = _normalize_monitors(monitors)

    if has_area:
        areas = [_overlap_area(rect, monitor) for monitor in monitors]
        best = max(range(len(monitors)), key=lambda i: (areas[i], -i))
        index, monitor, found = best, monitors[best], areas[best] > 0
        overlap = areas[best]
    else:
        index, monitor, found = _monitor_for_point(
            rect["x"], rect["y"], monitors
        )
        overlap = 0

    local = _local_rect(rect, monitor)
    return {
        "monitor": dict(monitor),
        "monitor_id": monitor["id"],
        "monitor_index": index,
        "found": found,
        "overlap": overlap,
        "selection": local,
        "bounds": {
            "left": local["left"],
            "top": local["top"],
            "right": local["right"],
            "bottom": local["bottom"],
        },
        "global_selection": rect,
    }


def _frame_sequence(value):
    """把帧集合归一化成列表；单个帧（bytes/str）视为只有一帧。"""
    if value is None:
        return []
    if isinstance(value, Mapping):
        frames = _read(value, "frames", "captures")
        if frames is not None and frames is not value:
            return _frame_sequence(frames)
        return []
    if isinstance(value, (bytes, bytearray, memoryview, str)):
        return [value]
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, Sequence):
        return list(value)
    if hasattr(value, "__iter__"):
        try:
            return list(value)
        except TypeError:
            return []
    return []


def _frame_signature(frame):
    """给帧生成稳定签名：优先原始字节，其次可哈希/可 repr 的表示。"""
    if isinstance(frame, (bytes, bytearray, memoryview)):
        return hashlib.sha256(bytes(frame)).hexdigest()
    tobytes = getattr(frame, "tobytes", None)
    if callable(tobytes):
        try:
            return hashlib.sha256(bytes(tobytes())).hexdigest()
        except Exception:
            pass
    try:
        payload = repr(frame).encode("utf-8", "backslashreplace")
    except Exception:
        payload = f"<{type(frame).__name__}>".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def rgs_stable_frame(frames=None, *args, **kwargs):
    """等待连续两帧一致后再接受该帧，避免截到滚动中的中间帧。

    返回 ``stable=True`` 时 ``frame`` 是确认稳定的当前帧；不足两帧
    或始终在变化时 ``frame`` 为 None，同时给出 ``fallback``（最后一帧）
    供调用方显式决定是否降级。
    """
    frames = _frame_sequence(frames)
    signatures = [_frame_signature(frame) for frame in frames]

    for index in range(1, len(frames)):
        if signatures[index] == signatures[index - 1]:
            return {
                "frame": frames[index],
                "index": index,
                "attempts": index + 1,
                "stable": True,
                "signature": signatures[index],
                "fallback": None,
                "frames": len(frames),
            }

    return {
        "frame": None,
        "index": None,
        "attempts": len(frames),
        "stable": False,
        "signature": signatures[-1] if signatures else None,
        "fallback": frames[-1] if frames else None,
        "frames": len(frames),
    }


def _source_size(source):
    """推断图像/缓冲区尺寸；无法推断时返回 None。"""
    if source is None or isinstance(source, (str, bytes, bytearray) ):
        return None
    if isinstance(source, Mapping):
        width = _read(source, "width", "w")
        height = _read(source, "height", "h")
        if width is not None and height is not None:
            return (_number(width, 0), _number(height, 0))
        image = _read(source, "image", "pixels", "data", "rows")
        if image is not None and image is not source:
            return _source_size(image)
        return None

    width = _read(source, "width")
    height = _read(source, "height")
    if width is not None and height is not None:
        return (_number(width, 0), _number(height, 0))
    size = _read(source, "size")
    if isinstance(size, Sequence) and len(size) >= 2:
        return (_number(size[0], 0), _number(size[1], 0))
    shape = _read(source, "shape")
    if isinstance(shape, Sequence) and len(shape) >= 2:
        return (_number(shape[1], 0), _number(shape[0], 0))
    if isinstance(source, (list, tuple)) and source:
        first = source[0]
        if isinstance(first, (list, tuple)):
            return (len(first), len(source))
    return None


def _crop_descriptor(rect, box, source_size):
    width = box[2] - box[0]
    height = box[3] - box[1]
    return {
        "box": box,
        "selection": rect,
        "source_size": source_size,
        "width": width,
        "height": height,
        "size": (width, height),
        "area": width * height,
        "cropped": width > 0 and height > 0,
        "empty": width <= 0 or height <= 0,
    }


def rgs_crop_selection(source=None, selection=None, *args, **kwargs):
    """按选区裁剪源图/像素缓冲，保证复制的是选区而不是整屏。

    支持三种源：
    * 带 ``crop`` 方法的图像对象（如 PIL.Image）；
    * 含 ``image`` 的映射；
    * 二维行列表（``pixels``/``data``/``rows``）。

    没有可裁剪图像时返回描述裁剪框的字典，仍可用于校验与审计。
    """
    if selection is None and isinstance(source, Mapping):
        stored = _read(source, "selection")
        if stored is not None:
            selection = stored  # 映射本身仍作为图像/尺寸来源

    rect = _coerce_rect(selection)
    source_size = _source_size(source)

    if source_size is not None:
        source_width, source_height = source_size
        left = min(max(rect["left"], 0), source_width)
        top = min(max(rect["top"], 0), source_height)
        right = min(max(rect["right"], 0), source_width)
        bottom = min(max(rect["bottom"], 0), source_height)
        if right < left:
            right = left
        if bottom < top:
            bottom = top
    else:
        left, top = rect["left"], rect["top"]
        right, bottom = rect["right"], rect["bottom"]

    box = (
        int(round(left)),
        int(round(top)),
        int(round(right)),
        int(round(bottom)),
    )
    descriptor = _crop_descriptor(rect, box, source_size)

    # 空选区不调用图像裁剪，避免某些库对空矩形报错。
    if descriptor["empty"]:
        return descriptor

    image = source
    if isinstance(source, Mapping):
        image = _read(source, "image", "source")
        pixels = _read(source, "pixels", "data", "rows")
        grid = pixels if isinstance(pixels, (list, tuple)) else None
        if image is None and grid and isinstance(grid[0], (list, tuple)):
            return [row[box[0] : box[2]] for row in grid[box[1] : box[3]]]
        if image is None:
            return descriptor
    elif (
        isinstance(source, (list, tuple))
        and source
        and isinstance(source[0], (list, tuple))
    ):
        return [row[box[0] : box[2]] for row in source[box[1] : box[3]]]

    crop = getattr(image, "crop", None)
    if callable(crop):
        try:
            return crop(box)
        except Exception as exc:  # 图像库失败时保留可审计的描述
            descriptor = dict(descriptor)
            descriptor["error"] = str(exc)
            descriptor["cropped"] = False
            return descriptor

    return descriptor


def _overlay_destroyed(overlay):
    if overlay is None:
        return True
    if isinstance(overlay, Mapping):
        return bool(overlay.get("destroyed"))
    return bool(getattr(overlay, "destroyed", False))


def rgs_overlay_destroy(overlay=None, reason="exit", *args, **kwargs):
    """退出时销毁浮层，且重复调用保持幂等（不会销毁两次）。"""
    result = {
        "overlay": None,
        "destroyed": True,
        "already_destroyed": False,
        "method": "none",
        "reason": reason,
    }

    # 没有实际浮层句柄（或只有 id）时视为没有残留。
    if overlay is None or isinstance(
        overlay, (int, float, bool, str, bytes, bytearray, memoryview)
    ):
        result["already_destroyed"] = overlay is not None
        return result

    if isinstance(overlay, Mapping):
        already = bool(overlay.get("destroyed"))
        if not already:
            try:
                overlay["destroyed"] = True
                overlay["destroyed_reason"] = reason
                overlay["visible"] = False
            except Exception as exc:
                result["destroyed"] = False
                result["error"] = str(exc)
                return result
        result["already_destroyed"] = already
        result["method"] = "state"
        return result

    already = bool(getattr(overlay, "destroyed", False))
    if already:
        result["already_destroyed"] = True
        return result

    for method_name in ("destroy", "close", "hide"):
        method = getattr(overlay, method_name, None)
        if not callable(method):
            continue
        try:
            method()
        except Exception as exc:
            result["destroyed"] = False
            result["method"] = method_name
            result["error"] = str(exc)
            return result
        try:
            setattr(overlay, "destroyed", True)
        except Exception:
            pass
        result["method"] = method_name
        return result

    # 没有可调用的销毁方法：至少移除引用并标记，避免残影继续被复用。
    try:
        setattr(overlay, "destroyed", True)
    except Exception:
        pass
    result["method"] = "detach"
    return result


def _safe_deepcopy(value):
    try:
        return copy.deepcopy(value)
    except Exception:
        try:
            return copy.copy(value)
        except Exception:
            return value


def rgs_session_isolate(state=None, session_id=None, sessions=None, *args, **kwargs):
    """为一次截图会话返回独立的深拷贝，避免上一张的选区/浮层残留。

    如果传入的是会话列表，会逐个隔离并使用索引生成稳定会话 id；
    重复调用不会共享可变容器。
    """
    if state is None and sessions is not None:
        state = sessions

    if isinstance(state, (list, tuple)):
        isolated = [
            _isolate_one(item, session_id or f"session-{index}")
            for index, item in enumerate(state)
        ]
        return {
            "session_id": session_id or "multi",
            "state": isolated,
            "sessions": isolated,
            "count": len(isolated),
            "isolated": True,
        }

    selected_id = session_id
    if selected_id is None:
        selected_id = _read(state, "session_id", "id")
    selected_id = selected_id or "default"
    isolated = _isolate_one(state, selected_id)
    return {
        "session_id": selected_id,
        "state": isolated,
        "sessions": [isolated],
        "count": 1,
        "isolated": True,
    }


def _isolate_one(state, session_id):
    isolated = _safe_deepcopy(state)
    if isinstance(isolated, Mapping):
        try:
            isolated["session_id"] = session_id
            isolated.setdefault("overlay", None)
            isolated.setdefault("selection", None)
        except Exception:
            isolated = {"session_id": session_id, "source": isolated}
    else:
        isolated = {"session_id": session_id, "source": isolated}
    return isolated


# ---------------------------------------------------------------------------
# 生命周期：加载、构建、渲染、校验、指标、审计、回退、确定性、重放
# ---------------------------------------------------------------------------


def _load_config(source):
    """接受配置映射或 JSON 路径；其他输入使用空配置。"""
    loaded = False
    if isinstance(source, Mapping):
        return dict(source), True
    if isinstance(source, (str, bytes, os.PathLike)):
        path = os.fspath(source)
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                if isinstance(data, Mapping):
                    return dict(data), True
            except (OSError, ValueError, TypeError):
                return {}, False
    return {}, loaded


def load_regionshot(source=None, *args, **kwargs):
    """加载截图配置（映射或 JSON 文件），并返回归一化后的显示器信息。"""
    config, loaded = _load_config(source)
    monitors = _normalize_monitors(
        _read(config, "monitors", "screens", "displays")
    )
    if isinstance(source, (str, bytes, os.PathLike)):
        source_label = os.fspath(source)
    elif source is None:
        source_label = "default"
    else:
        source_label = type(source).__name__
    return {
        "loaded": loaded,
        "source": source_label,
        "config": config,
        "monitors": monitors,
        "claims": list(_CLAIMS),
        "version": _read(config, "version", default=1),
    }


def _session_payload(raw):
    payload = _read(raw, "session")
    if (
        isinstance(payload, Mapping)
        and "state" in payload
        and "session_id" in payload
    ):
        payload = payload["state"]
    return payload


def build_regionshot(config=None, *args, **kwargs):
    """根据配置构建一次截图会话的完整状态快照。"""
    raw, loaded = _load_config(config)
    monitors = _normalize_monitors(
        _read(raw, "monitors", "screens", "displays")
    )
    point = _coerce_point(_read(raw, "point", "cursor", "position", default=(0, 0)))
    selection_value = _read(raw, "selection")
    selection = _coerce_rect(selection_value) if selection_value is not None else None
    frames = _frame_sequence(_read(raw, "frames", "captures"))
    stable = rgs_stable_frame(frames)
    origin = rgs_screen_origin(point, monitors)
    target = rgs_target_monitor(
        selection if selection is not None else point, monitors
    )
    session = rgs_session_isolate(
        _session_payload(raw), session_id=_read(raw, "session_id")
    )
    exited = bool(_read(raw, "exited", "closed", "quit", default=False))
    overlay = _safe_deepcopy(_read(raw, "overlay"))
    # 退出事件即时生效：会话结束时浮层必须已经被销毁。
    if exited and overlay is not None:
        rgs_overlay_destroy(overlay, "exit")

    raw_events = _read(raw, "events", default=[]) or []
    events = [
        dict(event) if isinstance(event, Mapping) else {"type": str(event)}
        for event in raw_events
    ]
    # 重新构建已有快照时不要重复追加同一批生命周期事件。
    if not raw_events:
        events.append({"type": "session", "session_id": session["session_id"]})
        events.append(
            {
                "type": "target-monitor",
                "monitor": target["monitor_id"],
                "index": target["monitor_index"],
            }
        )
        if selection is not None:
            events.append(
                {
                    "type": "selection",
                    "box": target["selection"],
                    "monitor": target["monitor_id"],
                }
            )
        if exited:
            events.append({"type": "exit"})

    return {
        "loaded": loaded,
        "config": raw,
        "monitors": monitors,
        "point": {"x": point[0], "y": point[1]},
        "origin": origin,
        "selection": selection,
        "target": target,
        "frames": frames,
        "stable": stable,
        "session": session,
        "overlay": overlay,
        "exited": exited,
        "events": events,
    }


def _overlay_plan(overlay, exited):
    destroyed = _overlay_destroyed(overlay)
    return {
        "visible": not exited,
        "destroyed": destroyed or exited,
        "destroy_on_exit": True,
        "already_destroyed": destroyed,
    }


def render_regionshot(state=None, *args, **kwargs):
    """生成一次截图渲染计划：目标屏、本地坐标、裁剪框、稳定帧。"""
    state = build_regionshot(state)
    target = state["target"]
    monitor = target["monitor"]
    selection = state["selection"]
    local_selection = (
        target["selection"]
        if selection is not None
        else _empty_rect()
    )
    source = {
        "width": monitor["width"],
        "height": monitor["height"],
        "x": monitor["x"],
        "y": monitor["y"],
    }
    crop = rgs_crop_selection(source, local_selection)
    stable = state["stable"]

    plan = {
        "session_id": state["session"]["session_id"],
        "monitor": dict(monitor),
        "monitor_id": monitor["id"],
        "monitor_index": target["monitor_index"],
        "origin": state["origin"],
        "target": target,
        "selection": local_selection,
        "crop": crop,
        "copy_box": crop["box"],
        "frame": stable["frame"],
        "frame_index": stable["index"],
        "frame_stable": stable["stable"],
        "frame_attempts": stable["attempts"],
        "overlay": _overlay_plan(state["overlay"], state["exited"]),
        "exited": state["exited"],
    }
    return plan


def validate_regionshot(state=None, *args, **kwargs):
    """校验截图计划是否满足六项修复约束，返回错误与检查明细。"""
    state = build_regionshot(state)
    target = state["target"]
    monitor = target["monitor"]
    origin = state["origin"]
    selection = state["selection"]
    stable = state["stable"]
    crop = rgs_crop_selection(
        {"width": monitor["width"], "height": monitor["height"]},
        target["selection"],
    )

    errors = []
    warnings = []
    checks = {
        "target_found": bool(target["found"]),
        "origin_inside": bool(origin["inside"]),
        "stable_frame": bool(stable["stable"]) if state["frames"] else None,
        "session_isolated": bool(state["session"]["isolated"]),
    }

    if not target["found"]:
        errors.append("the selection/point is outside every monitor")

    if not origin["inside"]:
        errors.append("the pointer is outside the target monitor")

    if selection is not None:
        raw_left = selection["left"] - monitor["x"]
        raw_top = selection["top"] - monitor["y"]
        raw_right = selection["right"] - monitor["x"]
        raw_bottom = selection["bottom"] - monitor["y"]
        within = (
            0 <= raw_left <= monitor["width"]
            and 0 <= raw_top <= monitor["height"]
            and 0 <= raw_right <= monitor["width"]
            and 0 <= raw_bottom <= monitor["height"]
        )
        clipped = not within
        checks["selection_within_monitor"] = within
        checks["selection_clipped"] = clipped
        if clipped:
            warnings.append(
                "selection crosses the target monitor and is clipped for capture"
            )
        if selection["width"] == 0 or selection["height"] == 0:
            warnings.append("selection has no area")

    if state["frames"] and not stable["stable"]:
        warnings.append("no stable frame was captured; replay may use a fallback")

    if state["exited"]:
        overlay = state["overlay"]
        destroyed = _overlay_destroyed(overlay)
        checks["overlay_destroyed_on_exit"] = destroyed or overlay is None
        if overlay is not None and not destroyed:
            errors.append("overlay was not destroyed when the session exited")
    else:
        checks["overlay_destroyed_on_exit"] = _overlay_destroyed(state["overlay"])

    checks["crop_matches_selection"] = (
        crop["width"] == target["selection"]["width"]
        and crop["height"] == target["selection"]["height"]
    )
    if selection is not None and selection["width"] > 0 and crop["area"] == 0:
        errors.append("copy area is empty but a non-empty selection was requested")

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
        "monitor": target["monitor_id"],
        "session_id": state["session"]["session_id"],
    }


def metrics_regionshot(state=None, *args, **kwargs):
    """汇总一次截图会话的可观测指标。"""
    state = build_regionshot(state)
    target = state["target"]
    monitor = target["monitor"]
    selection = state["selection"]
    local = target["selection"]
    stable = state["stable"]

    return {
        "monitor_id": target["monitor_id"],
        "monitor_index": target["monitor_index"],
        "monitor_count": len(state["monitors"]),
        "origin": {
            "x": state["origin"]["x"],
            "y": state["origin"]["y"],
            "local_x": state["origin"]["local_x"],
            "local_y": state["origin"]["local_y"],
        },
        "selection_area": local["width"] * local["height"],
        "selection_width": local["width"],
        "selection_height": local["height"],
        "has_selection": selection is not None,
        "selection_clipped": bool(
            selection is not None
            and (
                selection["left"] < monitor["x"]
                or selection["top"] < monitor["y"]
                or selection["right"] > monitor["x"] + monitor["width"]
                or selection["bottom"] > monitor["y"] + monitor["height"]
            )
        ),
        "frames": len(state["frames"]),
        "frame_attempts": stable["attempts"],
        "stable_frame": stable["stable"],
        "frame_index": stable["index"],
        "session_id": state["session"]["session_id"],
        "session_count": state["session"]["count"],
        "overlay_destroyed": _overlay_destroyed(state["overlay"]),
        "exited": state["exited"],
    }


def audit_regionshot(state=None, *args, **kwargs):
    """输出带序号的事件审计记录。"""
    if isinstance(state, (list, tuple)):
        events = list(state)
        state = {}
    else:
        state = build_regionshot(state)
        events = list(state.get("events") or [])

    if not events:
        events = [{"type": "capture"}, {"type": "copy"}]

    normalized = []
    for index, event in enumerate(events):
        if isinstance(event, Mapping):
            item = dict(event)
            item.setdefault("seq", index)
        else:
            item = {"seq": index, "type": str(event)}
        normalized.append(item)

    return {
        "events": normalized,
        "count": len(normalized),
        "session_id": state.get("session", {}).get("session_id")
        if isinstance(state, Mapping)
        else None,
        "monitor": state.get("target", {}).get("monitor_id")
        if isinstance(state, Mapping)
        else None,
        "ok": True,
    }


def fallback_regionshot(state=None, *args, **kwargs):
    """在目标屏越界或没有稳定帧时给出明确的降级策略。"""
    state = build_regionshot(state)
    strategy = "none"
    used = False
    frame = None

    if not state["target"]["found"]:
        strategy = "nearest-monitor"
        used = True
    elif state["frames"] and not state["stable"]["stable"]:
        strategy = "last-frame"
        frame = state["stable"]["fallback"]
        used = True

    return {
        "used": used,
        "strategy": strategy,
        "frame": frame,
        "monitor": state["target"]["monitor"],
        "monitor_id": state["target"]["monitor_id"],
        "selection": state["target"]["selection"],
        "reason": None if not used else strategy,
    }


def _sanitize(value, depth=0):
    if depth > 8:
        return "<depth>"
    if isinstance(value, Mapping):
        return {
            str(key): _sanitize(item, depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, depth + 1) for item in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _frame_signature(value)
    return f"<{type(value).__name__}>"


def determinism_regionshot(state=None, *args, **kwargs):
    """用同一份输入构建两次，比较渲染计划摘要是否一致。"""
    snapshot = _safe_deepcopy(state)
    first = render_regionshot(snapshot)
    second = render_regionshot(_safe_deepcopy(snapshot))
    payload = json.dumps(
        _sanitize(first),
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return {
        "deterministic": _sanitize(first) == _sanitize(second),
        "digest": digest,
        "runs": 2,
        "session_id": first["session_id"],
    }


def replay_regionshot(log=None, *args, **kwargs):
    """重放事件日志并重建会话状态。"""
    events = []
    config = {}

    if isinstance(log, (list, tuple)):
        events = list(log)
    elif isinstance(log, Mapping):
        raw_events = _read(log, "events", default=[])
        events = list(raw_events) if raw_events else []
        candidate = _read(log, "config")
        config = dict(candidate) if isinstance(candidate, Mapping) else dict(log)
        # 如果传入的是 build 结果，直接沿用其中的配置字段。
        if not isinstance(candidate, Mapping):
            config = dict(log)
    elif log is not None:
        config = {}

    config = dict(config)
    for event in events:
        if not isinstance(event, Mapping):
            continue
        if "selection" in event:
            config["selection"] = event["selection"]
        if "point" in event:
            config["point"] = event["point"]
        if event.get("type") in ("exit", "close", "quit"):
            config["exited"] = True

    state = build_regionshot(config)
    return {
        "replayed": True,
        "count": len(events),
        "events": events,
        "state": state,
        "session_id": state["session"]["session_id"],
        "monitor_id": state["target"]["monitor_id"],
    }
