# Basalt 启动器

> **本地修改版 0.3.11.6**：基于上游 0.3.11，默认接入 Basalt-Ada。更新源、环境要求和回退方法见 [Ada 兼容说明](ADA.md)。

## Basalt-Ada 兼容说明

当前源码在本机「运行」页提供 **模型配置方案** 和 **显存调度**。同一模型可保存、比较和切换多套参数，或恢复上次成功启动的配置。空闲自动卸载默认关闭；启用后可保留 API 并按需加载。操作和兼容边界见[模型配置方案与显存调度](docs/model-tools.md)。

本仓库是针对 **Basalt-Ada** 做的兼容维护版，默认将 Basalt-Ada 作为引擎更新源，面向 NVIDIA Ada Lovelace（sm_89）Windows x64 环境。启动器保留上游 Basalt 的管理界面，同时适配 Basalt-Ada 的版本识别、引擎切换、运行参数、自检、GPU 选择与监测流程。兼容基准、CUDA/cuBLAS 要求、Python 版本范围、已知限制以及回退方法见 [ADA.md](ADA.md)。

[![version](https://img.shields.io/badge/version-0.3.11.6-blue)](../../releases)
[简体中文](README.md) · [English](README.en.md)

给 [Basalt](https://github.com/jesdga95/basalt) 推理引擎做的 Windows 图形启动器：管理引擎版本、挑选 `.basalt` 模型、调启动参数、看硬件与引擎指标，需要时开局域网访问。**它不提供对话产品**——对话交给你的 Agent 或客户端，用界面给出的 `http://127.0.0.1:8080/v1` 接入。

从 0.3.0 起，界面运行在 **WebView2 内置窗口**里：不再额外拉起一整个 Edge，不加载浏览器插件，也不会弹首次运行/导入提示。

## 为什么用它

- **一个 exe，开箱即用**：内置 Python 运行时，用户机器不需要装 Python
- **窗口干净**：无浏览器 UI、无插件、无首启弹窗；内置窗口 / Edge / 浏览器 / 不打开四种方式可切
- **引擎全生命周期**：默认 `engines\` 仓库、版本探测与切换、检查更新、镜像下载、zip 安装、删除旧版本
- **自检能修**：Python 依赖、CUDA/cuBLAS 缺失都能一键修复，带进度条；带 `uv.lock` 的引擎会用引擎目录自己的 `.venv` 按锁定版本安装
- **设置改哪存哪**：不用再和「保存」按钮搏斗

## 下载安装

### Basalt-Ada 兼容版

打开 [v0.3.11.6-ada.2 发布页](../../releases/tag/v0.3.11.6-ada.2)，在 **Assets** 下选择 Windows x64 版本。引擎和模型需另行安装。升级前请退出旧版（包括托盘），保留原目录以便回退。

1. 下载 `BasaltLauncher-Ada-v0.3.11.6-ada.2-windows-x64.zip` 和同一版本的 `SHA256SUMS.txt`，按下文[校验下载](#校验下载)
2. 解压到任意可写目录（不要放 `C:\Program Files`，除非用管理员运行）
3. 双击 `BasaltLauncher-Ada\BasaltLauncher-Ada.exe`

```
BasaltLauncher-Ada\
├─ BasaltLauncher-Ada.exe    内置 Python 运行时，双击即用
├─ data\                     首次运行后写入设置/日志/WebView2 数据
└─ engines\                  引擎版本装在这里（默认仓库）
```

也可下载独立的 `BasaltLauncher-Ada.exe` 和校验清单。它与便携包内的程序逐字节相同。请将程序放在单独的可写目录，避免与旧版共用设置。

启动后先在「引擎管理」里安装或选择引擎，再在「模型管理」导入 `.basalt`，就可以在「运行」页启动模型了。

几个提醒：

- 内置窗口需要 **WebView2 Runtime**。Windows 11 自带；Windows 10 随 Edge 安装。缺失时自动回退到 Edge 应用窗口，再不行用默认浏览器，功能不受影响
- 只有引擎 `basalt.exe serve` 需要 Python 3.12–3.14 和依赖；缺什么或版本与 `uv.lock` 不一致，自检会列出来，也可以直接点「一键安装/修复」
- 发行包未签名，运行前请确认下载来源并核对校验值

## 界面

![概览](docs/overview.png)

![运行](docs/run.png)

![监测](docs/monitor.png)

## 功能

### 概览

引擎与模型两栏并排：版本、pid、端口、运行时长、体积、上下文、KV、加载状态、文件路径。下方是解码/预填充速度、草稿命中率、显存与内存占用，以及热门 `.basalt` 榜单和引擎日志。

### 引擎管理

- **引擎仓库**：默认是启动器目录下的 `engines\`，首次运行自动创建；也可以指到别的盘或 NAS
- **版本探测与切换**：自动识别仓库里的 `basalt-v*`，点一下切换当前引擎；仓库根或具体版本目录都能填
- **检查更新**：直接查 GitHub（支持预发布），显示新版本号与更新说明
- **下载安装**：国内镜像（ghproxy、ghfast、hub.gitmirror、gh-proxy 等）、实时进度、随时取消、sha256 校验、自动解压，失败不污染现有版本
- **本地 zip 安装**：选中 zip 包即可安装，不需要先手动解压
- **删除旧版本**：可选只移除记录，或连文件一起删

![引擎管理](docs/engines.png)

### 模型管理

扫描模型目录里的 `.basalt`，也可以手动导入；列表里能设为当前模型、打开所在位置、移除。只登记路径，不联网下载。支持 v2 单文件与 v3 分卷：分卷请选择 `-01.basalt` 启动卷，启动器会校验其余分卷是否齐全；导入到模型目录时会把整个包的所有分卷一起复制。

### 运行

- **占用预估**：显存 / 内存 / 硬盘三档，跟着参数实时重算，给出「能不能跑、怎么跑」的结论
- **全部启动参数**：端口、上下文长度、KV 精度与 KV 驻留、并发、视觉、专家表读取、投机窗口、专家缓存、显存/内存预留、附加参数、局域网
- **控制**：启动 / 停止 / 重启、API Key、实时控制台
- **推荐参数**：一键填入实测过的配置；模型运行时参数锁定，停止后可改
- **多显卡**：显卡多选与 peer / split 工作模式，见下节

### 多显卡

- **显卡多选**：「运行」页可勾选多张 NVIDIA 显卡；Basalt-Ada 主卡需要 Ada Lovelace（sm_89），官方 Basalt 主卡需要 Blackwell。副卡能力取决于模型和引擎构建。
- **工作模式**：`split` 把模型按层拆到两张卡——解码更快，但全新超长提示词的冷预填充更慢；`peer` 让第二张卡分担专家——专家行要走 PCIe，副卡链路慢（如 PCIe x4）时收益有限
- **第二卡显存预留**：第二张卡也要跑显示或其它程序时调大（仅 peer 模式生效）
- **常驻内存专家上限**：限制锁页内存里的专家缓存；内存紧张时调低
- **推荐参数**：检测到双卡时给出按实测调优的多卡预设
- 占用预估逐卡列出权重 / 专家 / 预算分配；概览与监测页每卡独立的负载、显存行与曲线

### 对话测试

自测用的小对话页：每条回复附首字延迟、解码/预填充 tok/s、草稿命中率；统计条汇总本次会话；可调温度、最大输出和思考档位。

### 监测

CPU / 内存 / 磁盘 / 网络 / GPU 负载 / GPU 显存六项实时指标，每项都带折线图；多卡时每张卡各有独立的负载 / 显存行与曲线（主卡、副卡分色）。另有引擎侧指标和**专家图**——每格一个专家，蓝=显存、灰=内存、琥珀=SSD，亮的是最近 1 秒被用到的。

网络吞吐、CPU 频率与磁盘读写速率来自启动器内置的 psutil；缺失时这几项显示「需要 psutil」，其余功能不受影响。

### 设置

- **启动器自检**：引擎目录、Python、模型目录、显卡、CUDA、端口、开机自启、局域网、接口连通
- **一键修复**：Python / CUDA 缺失时直接修，带进度条与当前步骤
- **窗口方式**：内置 WebView2 / Edge 应用窗口 / 默认浏览器标签 / 不自动打开
- **开机自启与自动运行**：登录后在系统托盘中启动（不弹主窗口，点击托盘图标可打开界面），可选自动运行指定模型
- **关闭行为**：关闭窗口时询问 / 退出并停止引擎并释放所有资源 / 最小化到系统托盘；可勾选下次不再提醒；Edge/浏览器模式保留窗口心跳超时
- **外观**：白天 / 夜间 / 跟随系统
- **界面语言**：简体中文 / 繁體中文 / English / 日本語
- **登录与局域网**：访问码、用户名密码、失败锁定、解除锁定
- **榜单来源**：HuggingFace / 魔搭，可填 API Key

## 窗口

| 方式 | 说明 |
| --- | --- |
| 内置窗口（默认） | WebView2 原生窗口，无浏览器 UI/插件/首启弹窗；关闭时可选择退出并停止引擎，或最小化到系统托盘 |
| Edge 应用窗口 | 回退选项，使用独立配置目录，不污染浏览记录 |
| 默认浏览器标签 | 最轻，零新进程，复用你已开的浏览器 |
| 不自动打开 | 只起后台服务，适合服务器或远程调试 |

回退链：

```
WebView2 内置窗口 → Edge 应用窗口 → 默认浏览器
```

点击 WebView2 窗口的 X 时按「关闭行为」执行：每次询问（默认，可在提示里勾选「下次不再提醒」）、退出启动器并停止由它启动的引擎并释放大模型显存/内存，或最小化到系统托盘。最小化到托盘后，双击启动器快捷方式或点击托盘图标都可以恢复原窗口和网页内容，不会启动第二个服务。右键托盘图标可退出并停止引擎；退出选项也会关闭后台自启实例，确保引擎和模型资源全部释放。Edge/浏览器模式仍按窗口心跳超时退出并停止引擎。

![设置 · 窗口](docs/settings-window.png)

## 引擎与 Python 依赖

引擎仓库的典型结构：

```
engines\
└─ basalt-v0.7.3-windows-x64\
   ├─ bin\basalt.exe
   ├─ serve\
   └─ requirements.txt
```

- 已验证引擎版本：0.7.1 / 0.7.3 / 0.8.0 / 0.10.0 / 0.11.0
- 引擎需要 Python 3.12–3.14，依赖：`numpy / jinja2 / pyyaml / regex / tqdm / pillow / pypdf / psutil`；引擎 0.8.0 起会按自带的 `uv.lock` 严格校验版本，启动器的一键修复会在引擎目录建 `.venv` 并安装锁定版本
- 引擎还要 CUDA 13 运行库与 cuBLAS（`cublas64_13.dll`、`cublasLt64_13.dll`）；缺了会以 `-1073741515` 退出
- 启动器 exe 自带 psutil：监测页的网卡吞吐、CPU 频率、磁盘读写速率与引擎进程内存估算依赖它；缺失时这些项显示「需要 psutil」，不影响启动与推理
- 这些都由「设置 → 启动器自检」检查，缺 Python / 缺 CUDA 可以直接一键修复

## 局域网访问与安全

两层互相独立的保护：

1. **访问码 = 路径前缀**。局域网地址形如 `http://<主机IP>:8799/<访问码>/`，不带前缀一律 404。它用来挡端口扫描，不是密码
2. **单用户登录**。打开 `/<访问码>/` 后要输用户名和密码；本机 `127.0.0.1` 免登录

细节：

- 密码用 PBKDF2-HMAC-SHA256（20 万轮 + 随机盐）存散列，接口不返回散列
- 会话是 `HttpOnly` + `SameSite=Lax` 的 cookie，Path 就是访问码前缀，默认 24 小时，只存在内存
- 连续失败达到阈值（默认 5 次）锁定该 IP 30 分钟；没设密码时外部访问一律拒绝

![设置 · 登录](docs/settings-login.png)

## 多语言与主题

界面支持 **简体中文 / 繁體中文 / English / 日本語**，在「设置 → 外观 → 界面语言」切换，立即生效并记住；默认跟随系统语言。主题支持白天 / 夜间 / 跟随系统，侧栏底部还有快捷开关。

![English](docs/overview-en.png)

![日本語](docs/overview-ja.png)

![夜间](docs/overview-dark.png)

![窄屏](docs/responsive.png)

![侧栏快捷配置](docs/sidebar-quick.png)

实现方式：中文是源文案，其它语言是 `web/i18n/<locale>.json` 里的「中文原文 → 译文」字典；渲染出的文本节点、`placeholder`/`title`/`aria-label` 会被就地替换，轮询和弹窗产生的新文本由 `MutationObserver` 继续翻译。

## 数据与隐私

- 仓库不含模型、运行时、日志或密钥
- `data\` 在本机生成：设置、日志、运行配置、WebView2 数据；已被 `.gitignore` 排除
- 里面有访问码、API Key 和会话信息，不要提交
- 默认只监听 `127.0.0.1`；只有显式开启「局域网访问」才会监听 `0.0.0.0`
- 「请求监控」只允许本机回环访问。选中请求后可以预览消息和输出。原始请求/响应 JSON 和完整思考默认收起，展开后可能含敏感信息。读取受引擎保留范围和接口大小上限约束，启动器不会把请求详情写入日志。详见[请求监控说明](ADA.md#请求监控)。

## 从源码运行

```powershell
python -m pip install pywebview        # 内置窗口需要；不装会自动回退 Edge
python -m launcher.main                # 或 .\run.ps1 / start.bat
```

`run.ps1 -NoWindow` 只起服务；`python -m launcher.main --port 8799 --no-window` 同效。

## 构建与发布

在源码根目录运行。离线检查会核对 `launcher/__init__.py` 的版本、Windows 版本资源、文档及发布路径。`.version_info.txt` 由构建脚本生成，未纳入版本控制。若本地保留了旧版本资源，可运行 `python -B tools/make_version_info.py` 更新后再检查。

```powershell
python -B tools/test_version_sync.py
python -m pip install pyinstaller pywebview psutil
powershell -ExecutionPolicy Bypass -File tools\build.ps1 -Package
```

`dist\` 下生成 `BasaltLauncher.exe`、`BasaltLauncher-Ada-<标签>-windows-x64.zip` 和 `SHA256SUMS.txt`。本地默认标签为 `v<源码版本>-ada.2`。`tools\package.ps1` 会检查 EXE 版本、比对包内外程序的 SHA-256，并只为这两个文件生成校验清单。只构建 EXE 可运行 `tools\build.ps1`；本机调试部署可运行 `tools\deploy.ps1 -Exe`。

### 校验下载

在下载目录打开 PowerShell，按下载的文件选择一条命令：

```powershell
Get-FileHash .\BasaltLauncher-Ada-v0.3.11.6-ada.2-windows-x64.zip -Algorithm SHA256
Get-FileHash .\BasaltLauncher-Ada.exe -Algorithm SHA256
```

与同一 Release 的 `SHA256SUMS.txt` 中同名文件的记录比对。若不一致，请勿运行。此版的三个附件来自标签内已验收的 [release 目录](release/)。另行编译会产生不同的校验值。

### 自动构建与发布

`.github/workflows/release.yml` 在推送 `v<源码版本>` 或 `v<源码版本>-ada.<正整数>` 标签时构建。若仓库已有该标签的同名便携 ZIP，工作流仅提供独立构建的 Actions 产物与溯源证明，保留已验收的附件供手动发布。其余匹配的标签自动发布当次构建产物。手动触发工作流只生成构建产物。

以下命令仅适用于从 **Actions** 下载的构建包，在仓库根目录运行：

```bash
gh attestation verify BasaltLauncher-Ada-v0.3.11.6-ada.2-windows-x64.zip --repo "$(gh repo view --json nameWithOwner --jq .nameWithOwner)"
```

`packaging/winget/` 中的清单仍是草稿，实际使用前需填写正式发布地址及对应的 ZIP 校验值。

## 项目结构

```
app.py                 入口
launcher/
  main.py              服务 + 单实例 + 心跳看门狗 + 窗口调度
  window.py            窗口层（WebView2 / Edge / 浏览器回退）
  api.py               HTTP 路由、静态页面、登录闸门
  auth.py              密码散列、会话、失败锁定
  engine.py            引擎进程、配置生成、日志、状态
  engines.py           引擎仓库、版本扫描、下载安装
  fixers.py            一键修复 Python / CUDA
  models.py            .basalt 扫描与校验
  planner.py           占用预估（显存/内存/硬盘）
  telemetry.py         CPU/内存/磁盘/GPU/引擎指标
  probe.py             启动器自检
  settings.py          设置与路径
  hub.py               热门模型榜单
  net.py               局域网地址与防火墙
  pyenv.py             找可用的 Python
web/                   index.html app.js style.css 及 i18n、图标
tools/                 build.ps1 package.ps1 deploy.ps1 regression.py 等
packaging/winget/      winget 清单
docs/                  截图
```

## 开发与回归

- 改文案：中文直接写进 `index.html` / `app.js`，跑 `python tools/extract_i18n.py` 生成待翻译清单，再补到 `web/i18n/*.json`
- 加语言：复制 `en.json` 翻译，扩展 `web/i18n.js` 的 `LOCALES` 和设置页下拉
- 回归：`python tools/regression.py`（启动器在跑、引擎可用），覆盖 49 项接口、权限、引擎启停、对话统计、局域网与登录
- 图标：`python tools/make_icon.py`

## 许可证

[Apache-2.0](LICENSE)。Basalt 引擎、模型与图标中的柱阵几何分别归各自作者所有。
