# 床位监护工作站（P1）

这是独立的软件入口，旧 CameraMonitor 的完整模式、傻瓜模式、配置与启动项保持不变。当前开发版为 0.1.0，只提供源代码和本地构建，不发布正式版本。

## 从源码启动

使用 Python 3.12，并安装仓库已有的 `requirements.txt`：

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m bedside_monitor.app
```

Windows 激活虚拟环境后使用 `python -m bedside_monitor.app`，或运行 `start-bedside-windows.bat`。

默认服务器沿用云栖地址，接口前缀为 `/api/bedside-monitor`。开发时可用 `--server http://127.0.0.1:8000/api/bedside-monitor` 指向本机；非本机必须 HTTPS。正式开关未打开时，登录会显示“本机构尚未开启床位监护”，不会绕过后台控制。

## 使用

1. 输入管理员提供的**床位监护用途**授权码。软件自动恢复本工作站仍有效的认领；监控屏用途的授权码会给出中文提示。
2. 在左侧搜索房间、床号或老人姓名。勾选床位即认领，取消勾选即释放（不再二次确认）；本站已认领的床默认已勾上，其他工作站占用的床显示认领方且不可勾选。请求进行中显示“认领中…/释放中…”并暂不可再点，失败时勾选自动恢复并给出原因。列表上方“全部认领”认领所有无人占用的床，“全部取消”释放本站全部认领（需二次确认）。
3. 已认领床位显示在中间。“每行”可选 1–4 个画面（也可在设置里选自动），手动选择不受画面数限制：只有 1 个画面选 3 时，画面按三分之一宽靠左上显示；“自动”才会把单个画面拉满。报警自动放大期间该按钮置灰，悬停提示原因。可以停止或重新打开单床画面；画面上的“释放”与取消勾选等效，同样不需确认。
4. 右侧只显示已认领床位的当前报警。新报警会提示，点击报警或弹窗的“查看画面”打开对应床位。没有视频能力或离线的屏仍可认领并接收报警。
5. “全部取消”释放当前工作站认领；“退出登录”先释放全部，再清除本机登录。正常退出软件也先请求释放全部；网络断开或系统强制结束时，由后台约 30 秒租约回收。
6. 认领记忆：软件按授权码对应的档案 id，在本机记住护工主动认领的床位（QSettings 键 `beds/<档案id>`，不含授权码原文）。只有主动勾选认领成功、取消勾选、全部认领、全部取消才改记忆；退出、租约到期、被他人占用、后台释放都不改。下次登录（含开机自动恢复）拿到第一份床位列表后按记忆自动认领；记忆里的床被其他电脑占用时保留记忆并提示，床已不存在则移除并提示；这个授权码第一次在本机使用时，认领全部无人占用的床，登录时已持有的认领也一并记入。取消勾选在请求发出时即移出记忆，释放失败也不会被自动认回；“全部取消”同时清空记忆、自动认回队列和未完成的恢复，仍在进行中的认领返回成功后立即释放、不写记忆。登录凭证失效后软件在后台自动重新登录时不再按记忆恢复，只有护工登录和开机恢复会话各恢复一次。
7. 断网自动认回：认领因心跳超时（后台 `release_reason` 为 `heartbeat_timeout`，或快照 state 为 `expired`）被释放，且该床在记忆中，网络恢复后自动重新认领，成功后红色提示消失；失败按 5、10、20、40、60 秒退避，最多 6 次后提示手动认领；被他人占用则停止。管理员强制释放等其他原因不自动认领，保留红色提示。红色提示可点“关闭”隐藏。
8. 可设置独立的开机启动、启动全屏和全屏密码。初始全屏密码是 `000000`；F11 进入全屏，Esc/F11/关闭窗口退出全屏时验证密码。它不替代操作系统权限。

## 数据与链路

- 授权码和登录令牌只保存在原生系统安全存储：Windows 凭据管理器 / macOS 钥匙串，服务名为 `BedsideMonitor.session.v1`。不可用时明确提示，不回退为明文文件。
- 认领、播放密码和带密码的 RTSP URL 只在进程内存中，退出后不落盘。QSettings 只存工作站 ID、布局、启动选项及全屏密码的加盐哈希，使用独立的 `BedsideMonitor/Workstation` 命名空间。
- 视频使用局域网 RTSP/TCP，固定 `carepad` 用户、8554 `/live`，只解码视频轨。PyAV/FFmpeg 复用原项目最新帧展示和 LiveEdge 追帧逻辑，探测窗口 300ms，持续缓冲上限与真实首帧/端到端延迟须现场测量，不把参数当成验收结果。
- WebSocket 每 10 秒续租、接收报警；断开时 HTTP 每 10 秒续租、每 2 秒查报警。半开连接会主动重连。服务端 `replaced` 后不抢回连接；失效令牌静默重登，永久拒绝停止监护并回登录页。
- 通过 UDP `connect` / `getsockname` 获取通往床旁屏的本机 IP，不发送测试流量。IP 变化立即续租，采用后台换发凭据，旧解码线程退出后再连接新授权。多网卡且床旁屏不在同一网段时给出提示。
- macOS Cmd+Q 和关闭窗口都先走释放流程。仅创建独立 `com.bedsidemonitor.desktop` / Windows `BedsideMonitor` 启动项；源码运行不修改系统启动项。

## 构建与验证

```sh
.venv/bin/python -m pip install -r packaging/requirements-build.txt
.venv/bin/python -m PyInstaller --noconfirm packaging/BedsideMonitor.spec
# Windows x64 主机上：
python -m PyInstaller --noconfirm packaging/BedsideMonitor-windows.spec

QT_QPA_PLATFORM=offscreen .venv/bin/python -m unittest discover -s tests -p 'test_bedside*.py' -v
```

可选的跨仓库联调脚本 `tests/bedside_backend_smoke.py` 默认跳过；只有明确设置 `BEDSIDE_TEST_BASE_URL` 和 `BEDSIDE_TEST_AUTH_CODE` 才执行，目标只允许 localhost / 环回地址。可设置 `BEDSIDE_TEST_UID` 复用隔离库已绑定的测试工作站。它调用真实 PHP Controller/中间件和真实 WebSocket，跑登录、床位、认领、续租、报警、释放、退出全链路；始终用内存 Vault 和合成画面，不读取本机授权码，不连接假设备的 RTSP，不停止后端进程。

macOS 输出 `dist/Bedside Monitor.app`；Windows 输出独立 `BedsideMonitor.exe`。不得用 Mac 构建结果声称 Windows 已实测，不向仓库上传带凭据配置、生成包或真实老人截图。

现场仍需：正式授权码和机构开关、同网段设备、真实认领/释放、拔网线/崩溃恢复、报警清除、DHCP 换 IP、30 分钟连续播放及首帧和延迟测量。没有真实设备时的 UI 预览使用合成数据，不代表现场验收。

本次本地验证：22 个新增专项、全仓 573 个 unittest 均通过；真实本机 HTTP/WS 模拟端到端及跨仓库 PHP 实际 Controller/中间件/WS 链路均通过；PyAV 对本地合成 H.264 实际解码并输出 QImage 通过；Qt 1024/1440 宽度窗口与合成截图已核对；macOS arm64 `.app` 构建通过。原 CameraMonitor 全量测试仍会输出已有 Qt 窗口定时回调清理警告，旧软件文件没有修改。Windows `.exe` 构建与现场 RTSP 指标未在本机验证。
