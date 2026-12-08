"""自动全屏后的保护期计时：床位监护用，Camera Monitor 的同类逻辑见 app.py（行为不变，未改动）。

启动时自动全屏后这么多秒内掉出全屏，算系统（Windows 开机或双击打开时桌面、任务栏还在起）干的：
悄悄拉回去，不弹全屏密码。过了保护期，或用户已输入密码退出、软件正在退出，保护期立即取消。
"""
from __future__ import annotations

import time

FULLSCREEN_GUARD_SECONDS = 60
# 系统挤窗口不一定都报得出状态变化，自动全屏后再隔几拍主动看一眼
FULLSCREEN_CHECKS_MS = (1000, 3000, 10000)


class FullscreenGuard:
    def __init__(self, seconds=FULLSCREEN_GUARD_SECONDS, clock=None):
        self.seconds = seconds
        self.clock = clock or time.monotonic
        self.until = None

    def arm(self):
        self.until = self.clock() + self.seconds

    def cancel(self):
        self.until = None

    @property
    def active(self):
        return self.until is not None and self.clock() < self.until
