# MobDeck

**在 macOS 上用一套命令管理 iOS、Android 和 HarmonyOS NEXT 真机。**

MobDeck 根据安装包选择平台，检查签名与目标设备，安装后回查应用版本。连接 iPhone 或 iPad 后，还能用 `mobdeck ui` 查看界面、点按控件、滑动和输入文字。开发者可以直接使用 CLI，也可以让 [MobDeck Skill](skills/mobdeck/SKILL.md) 调用同一套命令。脚本和 AI 客户端共享[版本化 JSON 接口](contracts/v1/result.schema.json)。

[快速开始](#快速开始) · [环境准备](#环境准备) · [设备选择](#设备选择) · [iOS 真机调试](#ios-真机调试) · [IPA 重签](#ipa-重签) · [常用命令](#常用命令) · [Skill](#skill) · [自动化](#自动化) · [故障排查](#故障排查) · [开发](#开发)

```bash
mobdeck devices                          # 列出已连接的真机
mobdeck install Demo.apk                 # 自动选择 Android
mobdeck install Demo.ipa --resign        # 用本机开发身份重签并安装到 iPhone
mobdeck screenshot -p harmony -o ui.jpg  # 保存鸿蒙设备的当前画面
```

| 功能 | iOS | Android | HarmonyOS NEXT |
| --- | --- | --- | --- |
| 应用部署 | IPA 直装、开发重签后安装 | 单 APK | 单 HAP |
| 包检查与签名 | 应用及扩展的签名诊断、重签计划 | 清单解析、密钥库签名 | Stage / FA 清单解析、本地签名 |
| 应用启动 | 按 Bundle ID 启动 | 自动选择入口或指定 Activity | 自动选择入口或指定 Ability |
| 截图与定时录屏 | PNG / MP4，依赖 Xcode 能力 | PNG / MP4 | JPEG / 无声 MP4 |
| 平台专属操作 | XCTest 界面操作、开发证书、描述文件、配对状态 | 前台 Activity、应用权限 | 指定模块启动 Ability |

## 快速开始

需要 macOS、Git 和 **Python 3.11 或更高版本**。CLI 运行时只使用 Python 标准库和对应平台工具。可以先安装 CLI，再按需准备一个平台。

```bash
git clone https://github.com/wangdevstudio/MobDeck.git
cd MobDeck
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
mobdeck --version
mobdeck doctor
mobdeck devices
```

新开终端后，在仓库根目录运行 `source .venv/bin/activate`。若已安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)，也可以在仓库根目录用 `uv tool install .` 将 CLI 安装为独立工具。只想从源码查看帮助时，运行 `PYTHONPATH=src python3 -m mobdeck --help`。

> [!TIP]
> 只想检查环境时运行 `mobdeck doctor -p ios`。这是只读诊断。准备连接 iPhone 时运行 `mobdeck devices -p ios`，会按需安装缺失的 iOS 工具。

如果只配置了一个平台，跨平台查询可能显示其他平台缺少工具。可以用 `-p ios`、`-p android` 或 `-p harmony` 只查询需要的平台。用 `mobdeck --help` 浏览所有命令，或用 `mobdeck install --help` 查看单个命令的选项。

## 环境准备

首次连接请解锁设备、信任电脑，并按设备要求开启开发者模式或 USB 调试。已由平台工具连接的网络设备也可使用。MobDeck 不执行首次无线配对。

### iOS 工具如何安装

| 操作 | 使用的工具 |
| --- | --- |
| 设备发现、详情、日志 | `libimobiledevice` 提供的 `idevice_id`、`ideviceinfo`、`idevicesyslog` |
| 查询、安装、卸载应用及按应用过滤日志 | `ideviceinstaller` 1.2 或更高版本 |
| 启停应用、截图、录屏 | Xcode 的 `xcrun devicectl`，可用子命令取决于 Xcode 版本 |
| XCTest 真机调试 | Xcode 16 或更高版本的 `xcodebuild`、iOS SDK 和 `xcresulttool` |
| IPA 检查与开发重签 | macOS 钥匙串、`security`、`codesign`、`otool` 和本地签名材料 |

**不需要预装 Homebrew。** 在 macOS 上，指定 iOS 平台、选中 iOS 真机或安装 IPA 时，MobDeck 会按当前操作检查所需命令。工具齐全时直接执行。缺少工具时按以下顺序处理。

1. 优先使用已配置的本地 macOS `.pkg`。MobDeck 对安装包副本执行签名和系统安装策略检查，再调用 macOS Installer。校验失败会停止。
2. 没有配置对应安装包时，使用现有 Homebrew。若找不到 `brew`，下载[固定版本的官方安装脚本](https://github.com/Homebrew/install/blob/6e00322e1cb8d4a9f048a35857771ab8a3f4eb00/install.sh)，校验 SHA-256 后启动安装。需要确认或管理员授权时，请在本机终端完成。
3. 只补齐本次缺少的 `libimobiledevice` 或 `ideviceinstaller`，重新检查可执行文件，确认可用后继续原命令。

[libimobiledevice](https://github.com/libimobiledevice/libimobiledevice/releases) 和 [ideviceinstaller](https://github.com/libimobiledevice/ideviceinstaller/releases) 当前上游发布的是源码包。若团队提供了可信的签名安装包，可通过以下变量指定绝对路径。没有这些文件时无需设置。

```bash
export MOBDECK_LIBIMOBILEDEVICE_PKG="/path/to/libimobiledevice.pkg"
export MOBDECK_IDEVICEINSTALLER_PKG="/path/to/ideviceinstaller.pkg"
```

> [!IMPORTANT]
> 自动安装会修改这台 Mac 的软件环境。CI、受管设备或只允许查询的场景可设置 `MOBDECK_NO_AUTO_INSTALL=1`。不带平台的 `devices`、`doctor`、`ipa inspect`、`ipa plan` 和证书查询不会安装工具。MobDeck 不自动安装 Xcode、创建开发证书或登录开发者账号。

### Android 和 HarmonyOS NEXT

| 平台 | 真机连接 | 签名与录屏 | 环境检查 |
| --- | --- | --- | --- |
| Android | Android SDK [Platform Tools](https://developer.android.com/tools/releases/platform-tools) 中的 `adb` | 签名需要 Build Tools 的 `apksigner` | `mobdeck doctor -p android` |
| HarmonyOS NEXT | DevEco Studio 或 SDK 中的 `hdc` | 签名需要 JDK 9+ 和 `hap-sign-tool.jar`。录屏需要支持 libx264 的 FFmpeg | `mobdeck doctor -p harmony` |

MobDeck 会检查常见的 SDK 目录和 `PATH`。自定义安装位置可通过 `MOBDECK_ADB`、`MOBDECK_APKSIGNER`、`MOBDECK_HDC`、`MOBDECK_HAP_SIGN_TOOL_JAR` 指定工具的绝对路径。显式设置的路径优先。

## 设备选择

通用动作直接放在 `mobdeck` 后面。安装时会同时核对文件后缀和包内清单。一台 iPhone 和一台 Android 同时在线时，`mobdeck install Demo.ipa` 只会选择 iPhone。

```bash
mobdeck devices -p ios
mobdeck info -d ios:UDID
mobdeck apps -d android:SERIAL
mobdeck screenshot -d ios:UDID -d android:SERIAL
```

- `-p` 限定平台，可选 `ios`、`android`、`harmony`。只有一台匹配的在线真机时自动选择。
- `-d` 锁定具体设备。请把示例中的 `ios:UDID` 或 `android:SERIAL` 换成 `devices` 输出的完整 ID，网络设备保留端口。
- 多台设备同时匹配时，命令会列出候选项。指定设备离线、未授权或与包类型不符时，命令停止。
- 只有 `install` 和 `screenshot` 支持重复传入 `-d`。批量操作先检查目标，再按顺序执行。首次失败后停止，已完成的操作保留。批量模式下请省略 `-o`。

## iOS 真机调试

`mobdeck ui` 通过 XCTest 操作 iOS 真机上的应用。解锁手机、信任这台 Mac、开启开发者模式，并在 Xcode 中确认设备可用于测试。首次使用需要[开发签名](#没有开发者证书怎么办)，只为 MobDeck 的独立测试程序（Runner）签名，无需修改或重签手机上的应用。

### 用 USB 连接后操作手机

用 `mobdeck devices -p ios` 和 `mobdeck apps -d ios:UDID` 查到实际设备 ID 和 Bundle ID，替换示例中的 `ios:UDID` 和 `com.example.demo`。`ui` 目前只支持 iOS 真机，可选传 `-p ios`。只有一台匹配设备时可以省略 `-d`。

```bash
mobdeck ui check -d ios:UDID                  # 编译并签名 Runner，不安装
mobdeck ui open com.example.demo -d ios:UDID  # 启动会话，将应用带到前台
mobdeck ui tree -d ios:UDID --json            # 从界面树找控件标识
mobdeck ui tap --id searchButton -d ios:UDID  # 替换为实际按钮的 identifier
mobdeck ui wait --id searchField -d ios:UDID
mobdeck ui type --id searchField --text MobDeck -d ios:UDID
mobdeck ui screenshot -o search.png -d ios:UDID
mobdeck ui close -d ios:UDID                  # 结束会话，保留应用运行状态
```

首次操作时，Xcode 会在手机上安装并启动 Runner。每台 USB 设备复用自己的会话，空闲 180 秒后退出。用 `mobdeck ui status` 查会话状态。会话内省略 `--app` 时，沿用上次成功指定的应用。

**网络设备每次单独执行**，操作应用时请显式指定 Bundle ID，例如 `mobdeck ui tree -d ios:UDID --app com.example.demo --activate`。连续操作建议用[脚本](#一次执行多步操作)。

若签名失败，用 `mobdeck ios certificates` 和 `mobdeck ios profiles` 检查本机开发身份和授权该设备的描述文件。多个团队匹配时用 `--team` 指定团队 ID。可用 `--runner-id com.example.MobDeckUITests` 指定测试包标识，Xcode 会为 Runner 加上 `.xctrunner` 后缀。仅在允许 Xcode 访问 Apple 更新签名资料时加 `--allow-provisioning-updates`，该选项不会自动注册设备。

### 定位控件与执行手势

用 `ui state` 查应用状态，`ui activate` 将应用带到前台，`ui launch` 重新启动，`ui terminate` 结束进程，`ui home` 返回主屏幕。读取界面树、截图和操作控件时默认要求应用已在前台，单步命令可加 `--activate`。

先用 `ui tree` 查看控件的 `identifier`、`label`、`type` 和 `frame`，优先按唯一标识定位。遇到同名控件时可用 `--kind` 限定类型，例如 `mobdeck ui tap --label Search --kind searchField -d ios:UDID`。坐标使用屏幕点（pt），截图尺寸使用像素。系统或应用没有公开无障碍属性的控件可能需要按坐标操作。树超过大小限制时 `truncated` 为 `true`。

| 操作 | 接在 `mobdeck ui` 后的参数 |
| --- | --- |
| 点按、双击、长按 | `tap --id searchButton`、`double-tap --point 120 300`、`press --label 收藏 --duration 1`，三种定位方式任选其一 |
| 输入文字 | `type --id searchField --text MobDeck`，也可用 `--label` 定位或用 `--stdin` 读取文字。最多 4096 个字符，标准输入会保留换行 |
| 等待出现或消失 | `wait --label 搜索 --seconds 10`，也可用 `--id` 定位，加 `--absent` 等待消失。超时范围为 0–120 秒 |
| 滑动或拖动 | `swipe --direction up` 支持 `up/down/left/right`，可加 `--id` 或 `--label`。使用 `swipe --from 100 500 --to 100 200 --duration 0.1` 时，时长为拖动前按住的秒数 |

长按和拖动的 `--duration` 范围为 0.01–30 秒。

### 一次执行多步操作

将以下内容保存为 `flow.json`，按实际界面替换控件标识。

```json
[
  {"action": "activate"},
  {"action": "tap", "id": "searchButton"},
  {"action": "wait", "id": "searchField", "timeout": 10},
  {"action": "type", "id": "searchField", "text": "MobDeck"},
  {"action": "screenshot"}
]
```

```bash
mobdeck ui script flow.json -d ios:UDID --app com.example.demo -o results.png --json
```

文件名用 `-` 可从标准输入读 JSON 数组。每步用 `action` 指定操作，双击写作 `doubleTap`。定位用 `id`、`label` 或 `x` 和 `y`。拖动另加 `toX` 和 `toY`，其他选项用 `kind`、`duration`、`direction`、`absent` 等同名字段。

每次最多 50 步、5 张截图，操作参数合计不超过 64 KiB。只有一张截图时可用 `-o` 指定新文件。首次失败即停止，已完成步骤见 `data.results`，截图路径见 `artifacts[].path`。

> [!IMPORTANT]
> 脚本会直接操作手机。请先核对步骤，使用测试数据，并在分享前检查界面树、截图和日志中的敏感信息。

## IPA 重签

仅处理有权使用的未加密真机测试包。**已有效签名且允许目标设备安装的 IPA 可以直装**，本机无需开发证书。重签需要钥匙串中的 Apple Development 身份及匹配的描述文件。

```bash
# 直装，保留原有签名
mobdeck install Demo.ipa

# 或者重签并安装。省略 -o 时只使用临时签名副本
mobdeck install Demo.ipa --resign -o Demo.signed.ipa
```

### 先检查再决定是否安装

```bash
mobdeck ipa inspect Demo.ipa           # 无需手机，读取包信息和签名问题
mobdeck ios certificates               # 查询本机可用开发身份
mobdeck ios profiles                   # 查询本地描述文件
mobdeck ipa plan Demo.ipa -d ios:UDID  # 只生成重签计划
mobdeck ipa resign Demo.ipa -d ios:UDID -o Demo.debug.ipa
```

已知目标 UDID 时，`ipa plan` 和 `ipa resign` 可以离线执行。省略 `-d` 时会查找唯一在线 iOS 真机。单独重签默认生成 `Demo.signed.ipa`，不修改原件。

MobDeck 保留原 Bundle ID，按证书、设备、App ID、有效期和权限为主应用及扩展匹配描述文件，生成具体的 `application-identifier`，从内到外签名并验证。多个团队可用时传入 `--team TEAM_ID`。手动传入 `--profile` 后只使用指定文件，扩展可重复传入。若权限不匹配，先核对错误中的组件和权限名。

### 没有开发者证书怎么办

1. 在 Xcode 的 **Settings → Accounts / Apple Accounts** 中登录，选择团队，打开 **Manage Certificates → + → Apple Development**。已有签名身份时，也可在本机导入自己有权使用且含私钥的 `.p12`。单独的 `.cer` 缺少私钥，无法重签。参阅 [Apple 签名身份管理](https://developer.apple.com/documentation/xcode/sharing-your-teams-signing-certificates)。
2. 让 Xcode 管理描述文件，或由有权限的团队成员为应用和扩展[创建开发描述文件](https://developer.apple.com/help/account/provisioning-profiles/create-a-development-provisioning-profile)。检查 App ID、目标设备 UDID、证书和应用能力。已有匹配的本地文件时无需创建空白工程。
3. 重新运行 `mobdeck ios certificates` 和 `mobdeck ipa plan Demo.ipa -d ios:UDID`。如果无法取得匹配的签名材料，请向应用开发者索取已对目标设备签名的测试包。

安装可能更新已有应用。MobDeck 会阻止签名标识冲突或无法确认的 iOS 覆盖安装。安装完成后会回查应用标识、构建号以及 iOS 签名标识和包中提供的版本号。失败时不会自动卸载、改签或重复安装。

## 常用命令

### 应用管理与平台专属操作

```bash
mobdeck install Demo.apk
mobdeck install entry.hap
mobdeck apps --app com.example.demo -p ios
mobdeck launch com.example.demo -p android --component .MainActivity
mobdeck stop com.example.demo -p android
mobdeck ios pairing
mobdeck android activity
mobdeck android permissions com.example.demo
mobdeck harmony ability start com.example.demo EntryAbility --module entry
```

卸载可能清除应用数据。确认目标后再运行 `mobdeck uninstall com.example.demo -d android:SERIAL --yes`。

### 截图、录屏与日志

```bash
mobdeck screenshot -p ios -o home.png
mobdeck record -p android --duration 15 -o demo.mp4
mobdeck logs -p ios --app com.example.demo --lines 80
```

截图和录屏默认在当前目录生成唯一文件。指定 `-o` 时父目录必须存在，已有文件不会被覆盖。录屏默认 10 秒，可选 1–180 秒。鸿蒙录屏通过连续截图和 FFmpeg 合成无声视频，目标为每秒 5 帧。

日志默认最多返回 100 行，`--lines` 支持 1–5000 行。iOS 采集约 3 秒，Android 和鸿蒙读取最近日志。按应用过滤时需要能识别对应进程。

### APK 与 HAP 签名

准备已对齐的独立 APK 或单个 HAP。通过本地密钥管理器提供环境变量 `MOBDECK_STORE_PASS`。私钥口令不同时再提供 `MOBDECK_KEY_PASS`。不要将口令写入命令参数、聊天或仓库。

```bash
mobdeck apk inspect Demo.apk
mobdeck apk sign Demo.apk --keystore release.jks --alias demo -o Demo.signed.apk

mobdeck hap inspect entry.hap
mobdeck hap sign entry.hap --keystore debug.p12 --alias demo \
  --profile debug.p7b --cert debug.cer -o entry.signed.hap
```

`--resign` 仅适用于 IPA。APK 和 HAP 先签名，再用 `mobdeck install` 安装输出文件。HAP 需要 ECDSA 密钥、应用证书、已签名的描述文件及清单中的最低兼容 API 版本。当前不支持 AAB、Split APK 或整组 HAP 安装。

## Skill

[Skill](skills/mobdeck/SKILL.md) 通过公开 CLI 和 JSON 接口工作。Python 安装包提供 CLI，Skill 源文件位于 `skills/mobdeck`。在仓库根目录执行以下命令，启用 Codex 项目级 Skill。

```bash
mkdir -p .agents/skills
test -e .agents/skills/mobdeck || ln -s ../../skills/mobdeck .agents/skills/mobdeck
```

重新打开项目会话后，可以直接提出任务。

> $mobdeck 检查 Demo.ipa 缺少哪些签名权限，先不要安装。

> $mobdeck 把 Demo.ipa 重签安装到已连接的 iPhone，核对版本后截图。如果有多台 iPhone，先让我选择。

> $mobdeck 用 XCTest 打开 iPhone 上的 com.example.demo，检查搜索按钮能否点开输入框，并截下结果。

跨项目使用时，将整个 `skills/mobdeck` 目录安装到客户端的 [Skill 搜索目录](https://developers.openai.com/codex/skills/)，并确保客户端可以运行 `mobdeck`。

## 自动化

业务命令加 `--json` 后，标准输出只包含一个符合 [v1 Schema](contracts/v1/result.schema.json) 的 JSON 对象。进度与 `--verbose` 诊断写入标准错误。用 `--timeout` 限制单次外部工具调用的秒数。

```bash
mobdeck devices --json
mobdeck info -d ios:UDID --json
mobdeck install Demo.ipa --resign -d ios:UDID --json
```

| 判断目标 | 应读取的字段 |
| --- | --- |
| 查询是否完整 | `status` 为 `partial` 时检查 `warnings`。设备列表读 `data.coverage`，环境诊断读 `data.platforms` |
| iOS 环境缺少什么 | `doctor -p ios` 返回的 `data.platforms.ios` 包含 `tools`、`capabilities`、`auto_install` 和 `guidance` |
| IPA 是否有已知问题 | `ipa inspect` 读取 `data.extra.issues`。检查命令成功仍可能发现签名问题 |
| 安装是否完成 | 单设备安装检查 `status == "ok"` 和 `data.verified == true`。签名副本可能早于安装产生 |
| 如何处理失败 | 读取 `error.code`、`error.stage`、`error.message`。批量中断时查看 `data.results`、`error.failed_target` 和 `error.pending` |
| 如何取得文件 | 读取 `artifacts[].path`。截图另有 `width` 和 `height` |

退出码 `0` 表示成功或部分查询成功，`1` 为内部异常，`2` 为输入或确认错误，`3` 为工具问题，`4` 为目标设备问题，`5` 为安装包或签名问题，`6` 为执行失败，`7` 为设备最终状态未核实，`130` 为用户中断。

## 故障排查

| 症状或错误码 | 下一步 |
| --- | --- |
| `HOMEBREW_INSTALL_FAILED` | 在交互式终端重跑命令并完成系统授权，或参阅 [Homebrew 安装说明](https://docs.brew.sh/Installation) |
| `PKG_UNTRUSTED` / `HOMEBREW_INTEGRITY_FAILED` | 停止使用该安装包，检查来源、网络和 MobDeck 版本，保留签名与完整性检查 |
| `DEPENDENCY_INSTALL_FAILED` | 运行提示中的 `brew install` 命令查看详细错误，再用 `mobdeck doctor -p ios` 检查工具路径 |
| `DEVICE_AMBIGUOUS` / `DEVICE_UNAUTHORIZED` | 用 `devices` 查看完整 ID，解锁并授权后用 `-d` 指定目标 |
| `APP_NOT_FOREGROUND` | 核对应用标识，要切换到该应用时用 `mobdeck ui open com.example.demo -d ios:UDID` |
| `UI_AUTOMATION_TIMEOUT` | 保持手机亮屏解锁，在手机上确认 UI 自动化提示，检查“设置 → 开发者”中的自动化选项 |
| `ELEMENT_AMBIGUOUS` / `ELEMENT_NOT_HITTABLE` | 用 `ui tree` 找唯一标识，检查控件是否已启用、是否在屏幕内或被遮挡 |
| `XCTEST_UNVERIFIED` | 操作可能已生效。先检查原设备上的画面和应用状态，避免重复点按或输入 |
| `CERTIFICATE_MISSING` / `PROFILE_MISSING` | 按[签名准备步骤](#没有开发者证书怎么办)检查证书、私钥与描述文件 |
| `APPLICATION_IDENTIFIER_MISSING` / `ENTITLEMENT_MISMATCH` | 用 `ipa inspect` 定位组件，用 `ipa plan` 确认现有授权能否重签 |
| `SIGNING_ID_CONFLICT` | 检查已安装版本和新包的签名标识，避免卸载造成数据丢失 |
| `INSTALL_UNVERIFIED` | 在同一设备上运行 `mobdeck apps --app com.example.demo -d ios:UDID` 回查。超时后不要盲目重试 |

## 开发

使用 [uv](https://docs.astral.sh/uv/getting-started/installation/) 在仓库根目录运行以下命令。

```bash
make setup   # 安装锁定的开发依赖
make check   # 静态检查、格式检查、测试和版本检查
make dist    # 在 dist/ 下生成 wheel、源码包和 Skill 压缩包
```

[CLI](src/mobdeck/cli) 解析命令和渲染结果，[操作层](src/mobdeck/operations) 选择设备并编排任务，[包处理模块](src/mobdeck/packages) 负责解析与签名，[平台适配器](src/mobdeck/platforms) 调用系统工具。测试使用合成安装包和隔离的工具替身。

欢迎提交 [Issue](https://github.com/wangdevstudio/MobDeck/issues) 或 Pull Request。报告问题时请附上版本、脱敏后的命令和错误码。请移除设备标识、个人路径、证书信息和日志中的敏感内容。

本项目采用 [MIT 许可证](LICENSE)。
