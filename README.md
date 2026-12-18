# tray_kill（托盘强杀）

常驻系统托盘的「强制结束软件」小工具：**右键托盘图标 → 列出当前有可见窗口的软件 → 点一下对应软件，直接强制结束它的进程**（等价于任务管理器「结束任务」）。

Windows 没有给第三方往任务栏右键菜单加项目的公开接口，所以入口放在自己的托盘图标上。

## 启动

```powershell
# 无控制台窗口运行（推荐）
pythonw.exe tray_kill.py

# 调试时可见日志输出
python tray_kill.py
```

- 脚本：`tray_kill.py`（仅依赖已装的 `psutil`；托盘用纯 ctypes 调 `Shell_NotifyIcon`，无需 pystray / pywin32）
- 图标：`icon.ico`（红底白叉）
- 日志：`%LOCALAPPDATA%\tray_kill\tray_kill.log`
- 配置文件：`%APPDATA%\tray_kill\config.json`（首次运行自动生成）

已加入开机启动：由 `D:\__Codes\Startup\_boot_manager\boot_list.txt` 里的条目托管（`.py` 条目由管理器用 `pythonw` 静默启动）。

## 使用

- 右键（或左键）托盘图标 → 弹出软件列表，点击某一项 = 强制结束该进程。
- 菜单里同名进程会带 `(PID xxxxx)` 区分；列表末尾有「重启脚本」和「退出托盘强杀」。
  - 「重启脚本」：拉起新实例并等旧实例退出后接管，用于重新读取配置（改完配置不必手动杀进程）。
- 强制结束不会给软件保存机会，未保存的内容会丢失。
- 以管理员身份运行的进程，普通权限下结束会失败并弹窗提示；此时请用管理员身份启动本脚本。

## 配置

编辑 `%APPDATA%\tray_kill\config.json` 后，用托盘菜单里的「重启脚本」生效：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `show_background` | `false` | 是否同时列出没有可见窗口的后台进程（显示时每项带 PID） |
| `sort` | `"name"` | 排序方式，见下表 |
| `label_max_chars` | `30` | 菜单项标签最多显示的字符数（按 Unicode 字符计），超出截断并加 `…`；原来固定 90，默认值取它的 1/3；小于 5 回退为 30 |

`sort` 可选值：

| 值 | 含义 |
|---|---|
| `name` | 按进程名 A-Z（默认） |
| `start_time` | 按启动时间，早 → 晚 |
| `start_time_desc` | 按启动时间，晚 → 早（逆序） |
| `memory` | 按占用内存，小 → 大 |
| `memory_desc` | 按占用内存，大 → 小 |

非法值会回退为 `name`；未知字段忽略。`python tray_kill.py --dump-config` 可导出默认配置。

> 未来加 GUI 配置时直接读写这个 JSON 即可。

## 命令行

```
python tray_kill.py --help          # 查看参数
python tray_kill.py --list          # 按当前配置打印软件列表（不启动托盘，用于检查）
python tray_kill.py --dump-config   # 打印默认配置
python tray_kill.py --config 路径   # 指定配置文件
```

## 已知限制

- 只列有可见顶层窗口的进程（`show_background: true` 时列全部，但始终排除关键系统进程和自身）。
- 托盘图标显示在系统「托盘溢出区」时，需要先点任务栏的展开箭头才能看到。
- 配置不支持热加载，改完需用「重启脚本」或重新启动脚本。

## 未来计划（待办）

- 在配置中支持进程别名（自定义菜单里显示的软件名称）。
