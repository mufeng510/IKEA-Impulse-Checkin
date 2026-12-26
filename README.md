# 宜家家居小程序每日自动签到

在 Windows 上通过**电脑微信小程序**自动完成宜家家居（IKEA 宜家家居）的每日签到：
`进入小程序 → 我的 → 可用积分 → 签到赚积分 → 每日签到`

不注入、不逆向、不改小程序，仅通过 Windows UI Automation 读取页面文本结构并模拟鼠标点击，等同人工操作。

## 文件说明

| 文件 | 作用 |
| --- | --- |
| `gui.py` | 图形界面（签到、诊断、计划任务管理、日志、配置编辑全部集中于此） |
| `ikea_checkin.py` | 主程序（签到全流程，GUI 与计划任务都调用它） |
| `config.json` | 配置：各页面入口文字、页面名等，小程序改版时只需改这里 |
| `run_checkin.cmd` | 命令行手动触发（双击即用） |
| `install_task.ps1` | 命令行安装/管理每天定时计划任务 |
| `requirements.txt` | Python 依赖清单 |
| `.github/workflows/build.yml` | GitHub Actions：自动构建 exe 并发布到 Release |
| `logs/` | 运行日志：`checkin-日期.log`（过程）与 `last_result.json`（最近一次结果） |
| `.temp/` | 调试时的页面结构快照（`page_dump.txt` 等），排查问题用 |

## 使用

### 图形界面（推荐）

```
python gui.py
```

一个窗口包含全部常用操作，分三个标签页：

- **签到**：立即签到、只打开小程序、诊断页面；下方实时显示运行日志与最近一次结果；一键打开日志文件夹。
- **计划任务**：设定每天签到时间并安装/更新任务（也可删除、查看任务状态），与命令行 `install_task.ps1` 等效。
- **配置**：在线编辑 `config.json`，保存时自动校验 JSON。

> 打包版 `IKEA-Checkin.exe` 同样支持 `--auto` 参数（计划任务无界面签到时使用）。

### 命令行手动签到
双击 `run_checkin.cmd`，或：

```
python ikea_checkin.py --verbose
```

退出码：`0` 签到成功，`2` 今日已签到，`1` 失败（看日志）。

### 每天自动签到（已配置：每天 11:00）
安装/更新计划任务（默认 11:00）：

```
powershell -ExecutionPolicy Bypass -File .\install_task.ps1
```

常用管理：
- 改时间：`.\install_task.ps1 -Time 09:30`
- 删除任务：`.\install_task.ps1 -Remove`
- 查看任务：任务计划程序中搜索 `IKEA_Impulse_Checkin`

任务已设置：允许电池供电运行、错过时间点（关机/未登录）会在条件满足后补跑一次。

### 其他命令
- `python ikea_checkin.py --open`　只打开宜家小程序（不签到）
- `python ikea_checkin.py --doctor`　诊断：打印当前页面结构与今日签到格状态，出问题时先跑这个

## 下载安装包（GitHub Actions 自动构建）

仓库已配置 CI（`.github/workflows/build.yml`）：推送 `v` 开头的 tag（如 `v1.0.0`）即自动在 Windows 环境用 PyInstaller 打包，并把 zip 安装包发布到 GitHub Release：

```
git tag v1.0.0
git push origin v1.0.0
```

Release 附件 `IKEA-Checkin-vX.Y.Z-windows-x64.zip` 解压即用，内含：

- `IKEA-Checkin.exe`：图形界面，双击打开；被计划任务调用时自动无界面签到
- `config.json`、`README.md`

> exe 运行无需安装 Python。也可在仓库 Actions 页手动触发构建（仅产出 artifact，不发布 Release）。

## 工作原理

1. **唤起小程序**：若宜家小程序窗口未打开，自动聚焦微信主窗口 → `Ctrl+F` 搜索“宜家家居” → 按宜家 LOGO 的亮黄色像素锚点点击“最近使用过的小程序”里的入口（不依赖固定坐标/分辨率）。
2. **逐级导航**：通过 UIA 读取活动页面（小程序页面栈的最上层）里的文本节点（“我的 / 可用积分 / 签到赚积分 / 每日签到”），点击后轮询页面名是否切换到下一页（`积分商城 → 成长乐园 → 签到`），失败自动换点击偏移/父容器中心重试。
3. **签到与校验**：进入签到页后等待日历渲染，读取“今天”格子状态：已是 `success` 即今日已签到；否则点击今天格子，轮询格子是否变为 `success`，并检查“签到成功/明日再来”等提示文本作为校验。

## 运行条件与注意事项

- **微信必须已登录**：电脑微信 4.x（`Weixin.exe`），保持登录状态即可，主窗口可以最小化。
- **桌面需处于解锁状态**：锁屏时鼠标点击不生效，任务会失败并写入日志；11:00 前后请尽量让电脑保持解锁（或当晚解锁后手动双击 `run_checkin.cmd` 补签）。
- **首次点击偶发未生效**：程序对每个入口内置多点位重试，属正常自愈；全程约 1～2 分钟。
- **小程序改版/微信大版本升级**：若运行失败，先执行 `python ikea_checkin.py --doctor` 查看页面结构，一般只需调整 `config.json` 中的入口文字即可适配。
- **已知待验证项**：开发当天（2026-12-26）账号已手动签到，未签到场景的“点击今天格子”分支尚未真实触发过，已内置多点重试与按钮文本兜底；明天 11:00 计划任务首跑即为真实验证，之后可在 `logs/` 查看结果。
- 本工具仅自动化本人账号的日常签到，请自行知悉并遵守宜家小程序相关条款；若平台调整风控策略请及时停用。

## 依赖

Python 3.10+，安装依赖：

```
python -m pip install uiautomation pillow
```

> 注意：计划任务使用的是当前 `python` 对应解释器路径的 `pythonw.exe`（无窗口运行）。若迁移了 Python/微信或换了电脑，重新执行 `install_task.ps1` 即可。

> AI生成
