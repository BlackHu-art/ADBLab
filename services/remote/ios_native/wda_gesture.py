"""将本次鼠标接触的逻辑坐标和时间转换成一次完整的 WDA 手势。"""

from __future__ import annotations

import time


def touch_actions(steps: list[dict]) -> dict:
    """以同一根手指发送整段动作，由 iOS 识别长按、滑动和连续点按。"""
    return {"actions": [{
        "type": "pointer", "id": "finger", "parameters": {"pointerType": "touch"}, "actions": steps,
    }]}


class WDAGesture:
    """仅在后台串行使用。记录按下时的会话及窗口，释放前不在设备上留下触点。"""

    def __init__(self, session: str, rect: object, aspect: float, point: dict, timestamp: float):
        self.session = session
        self.rect = rect
        self.checked_at = time.monotonic()
        self.aspect = aspect
        self.start = timestamp
        self.samples = [(point, 0)]

    def append(self, point: dict, timestamp: float) -> None:
        elapsed = max(self.samples[-1][1], round(1000 * (timestamp - self.start)))
        # 对长时间的连续拖动限制内存及协议体积，保留首尾坐标和原始时间。
        if len(self.samples) >= 128:
            self.samples = [self.samples[0], *self.samples[2::2], self.samples[-1]]
        if len(self.samples) >= 2 and self.samples[-1][0] == self.samples[-2][0] == point:
            self.samples[-1] = (point, elapsed)
        else:
            self.samples.append((point, elapsed))

    def command(self, fast: bool, double: bool) -> tuple[str, dict, float]:
        """返回路由、参数和设备执行时长，给 USB 请求保留独立的传输与清理预算。"""
        first = self.samples[0][0]
        last, elapsed = self.samples[-1]
        # 一次 WDA 请求无法在合成手势途中释放；有界回放为关闭预览留出时间。
        duration = min(4.0, max(.05, elapsed / 1000))
        if not fast:
            if double:
                return "/wda/doubleTap", last, .15
            if any(point != first for point, _ in self.samples):
                hold = next(ms for point, ms in self.samples if point != first)
                return "/wda/dragfromtoforduration", {
                    "fromX": first["x"], "fromY": first["y"], "toX": last["x"], "toY": last["y"],
                    "duration": min(hold / 1000, duration),
                }, duration
            if elapsed >= 350:
                return "/wda/touchAndHold", {**first, "duration": duration}, duration
            return "/wda/tap", first, .05

        steps = [{"type": "pointerMove", "duration": 0, "origin": "viewport", **first},
                 {"type": "pointerDown", "button": 0}]
        if double:
            steps.extend([{"type": "pause", "duration": 40}, {"type": "pointerUp", "button": 0},
                          {"type": "pause", "duration": 70}, {"type": "pointerDown", "button": 0},
                          {"type": "pause", "duration": 40}])
            duration = .15
        else:
            last_point, last_offset = first, 0
            for point, offset in self.samples[1:]:
                current = round(offset * duration * 1000 / elapsed) if elapsed else 0
                delay = current - last_offset
                if point != last_point:
                    steps.append({"type": "pointerMove", "duration": delay,
                                  "origin": "viewport", **point})
                elif delay:
                    steps.append({"type": "pause", "duration": delay})
                last_point, last_offset = point, current
            if last_offset == 0:
                steps.append({"type": "pause", "duration": 50})
        steps.append({"type": "pointerUp", "button": 0})
        return "/actions", touch_actions(steps), duration
