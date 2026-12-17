# KyStatsMenu

面向 UKUI 和麒麟桌面的轻量系统监控工具。可以从系统托盘打开监控总览，也可以使用可拖动的桌面状态条，或将实时指标嵌入 UKUI 任务栏。

## 界面预览

截图使用示例数据。

### 监控总览与显示形态

![深色监控总览，显示 CPU、内存、网络、磁盘和温度](docs/screenshots/overview.png)

**桌面状态条**可拖动，单击指标可打开对应详情。

![深色桌面状态条](docs/screenshots/desktop-bar.png)

**UKUI 任务栏小组件**使用透明背景。下图是浅色双行布局的预览。

![UKUI 任务栏小组件的浅色双行布局](docs/screenshots/taskbar-preview.png)

### 单项详情

| CPU 详情 | 网络详情 | 磁盘详情 |
| --- | --- | --- |
| ![CPU 总占用、进程排行和各核心负载](docs/screenshots/cpu-detail.png) | ![网络上下行速率与近期曲线](docs/screenshots/network-detail.png) | ![磁盘用量、读写速率和 SMART 读取入口](docs/screenshots/disk-detail.png) |

### 历史趋势

从托盘菜单选择「历史趋势」，可按指标和时段查询历史数据，并查看最新值、最低值、最高值及平均值。

![最近 24 小时的 CPU 使用率历史查询](docs/screenshots/history.png)

## 功能

- 实时监控 CPU、内存、交换分区、网络流量、磁盘容量与读写速率、硬件温度和系统运行时间。
- CPU 和内存详情显示占用最高的五个进程。网络详情显示当前网卡最近 64 次采样的上下行曲线与峰值。
- 磁盘详情可查看 SMART 健康状态、温度和寿命等信息。此功能需要 `smartmontools`，读取设备需要权限时会通过 Polkit 请求认证。
- 托盘菜单里的「历史趋势」可以查看多项指标的历史数据。每分钟采样，保留最近 30 天。
- 支持深浅色主题和屏幕缩放。可配置显示项、网卡、磁盘挂载点、温度告警阈值及刷新间隔。

## 安装和启动

在 DEB 文件所在目录安装主程序：

```bash
sudo apt install ./kystatsmenu_1.0.17_all.deb
```

如需嵌入 UKUI 任务栏，请一起安装同版本的面板扩展。以下以 `amd64` 为例：

```bash
sudo apt install ./kystatsmenu_1.0.17_all.deb ./kystatsmenu-panel_1.0.17_amd64.deb
```

从应用菜单打开 **KyStatsMenu**，或在终端运行 `kystatsmenu --show`。安装程序会添加图形桌面登录自启动项。升级后可注销并重新登录，让主程序和面板一起载入新版。若曾安装过用户级 QML 覆盖文件，请检查 `~/.local/share/ukui/widgets/org.ukui.statmon/`，其中的旧版本可能优先于 DEB 内的组件。

## 使用任务栏模式

面板扩展面向使用 Qt 5 的 UKUI 4.21 面板。通过托盘右键菜单可切换显示模式。进入桌面状态条模式后，选择「切换到任务栏模式」。

- **三岛任务栏**支持由托盘菜单直接添加小组件。
- **经典任务栏**需要先注册一次小组件。备份 `~/.config/org.ukui/ukui-panel/panel.json`，在面板停止时编辑该文件。在 `_views` 中为目标经典面板的 `widgets` 数组添加下方条目，其中 `instanceId` 必须是该面板中未使用的整数。把相同的编号插入该面板的 `widgetsOrder`，例如放在系统托盘之前。重新启动面板后，即可通过托盘菜单在任务栏和桌面状态条之间切换。

```json
{
  "id": "org.ukui.statmon",
  "instanceId": 42,
  "layoutIndex": 1
}
```

| 操作 | 结果 |
| --- | --- |
| 单击任务栏指标 | 打开对应详情。再次单击同一指标时关闭 |
| 单击另一项任务栏指标 | 切换到对应详情 |
| 双击任务栏指标 | 打开监控总览。再次双击时关闭 |

单击会等待系统双击间隔结束。任务栏组件使用透明背景和固定列宽，在较高的横向任务栏中采用紧凑双行排版。显示项可在设置中调整。

## 从源码运行和构建

主程序依赖 Python 3、GTK 3、PyGObject、cairo、psutil 和 Pillow。Debian 系统可用以下命令安装运行依赖：

```bash
sudo apt install python3 python3-gi python3-gi-cairo gir1.2-gtk-3.0 python3-cairo python3-psutil python3-pil
GDK_BACKEND=x11 /usr/bin/python3 ukui-statmon.py --show
```

DEB 安装的启动器会设置 `GDK_BACKEND=x11`。在 Wayland 桌面会话中，主程序通过 XWayland 运行，任务栏扩展由 UKUI 面板直接加载。托盘优先使用 StatusNotifierItem 和 D-Bus 菜单，注册失败时回退到 GTK 状态图标。

```bash
make check          # 检查 Python 语法
make verify         # 构建主程序 DEB，并校验包内源码
./build-panel.sh    # 构建当前架构的 UKUI 面板扩展 DEB
```

构建面板扩展需要 `g++`、`pkg-config`、`qtbase5-dev` 和 `qtdeclarative5-dev`。构建脚本从 [DEBIAN/control](pkg/kystatsmenu/DEBIAN/control) 读取版本。主程序包名称以 `_all.deb` 结尾，面板扩展包名称包含目标架构。

## 配置和项目结构

| 路径或设置 | 说明 |
| --- | --- |
| `~/.config/ukui-statmon/config.json` | 显示模式和用户设置。模式值为 `card`、`bar` 或 `panel` |
| `~/.local/share/ukui-statmon/metrics.db` | 本地历史数据 |
| `~/.local/state/ukui-statmon/interaction.log` | 点击、拖动和窗口事件日志 |
| `STATMON_SHOW=1` | 等价于启动参数 `--show` |
| `STATMON_DARK=1` 或 `0` | 强制主程序使用深色或浅色配色 |

- [ukui-statmon.py](ukui-statmon.py) 包含 GTK 主程序、数据采集与详情窗口。
- [panel/](panel/) 包含任务栏 QML 界面及 Qt D-Bus 桥。
- [packaging/](packaging/) 包含变更记录和手册源文件。
- [pkg/kystatsmenu/](pkg/kystatsmenu/) 包含 Debian 打包配置、启动器、桌面入口和图标。

项目采用 MIT 许可证。详见 [LICENSE](LICENSE)。
