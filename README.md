# Lark Mac Pilot

用手机上的 Lark 私聊操控 Mac 上的 Codex 和 Claude Code。离开电脑后，可以接着已有对话讨论代码，回答 Agent 的问题，或截一张模拟器画面检查刚改的界面。

Mac 主动连接 Lark，无需开放公网端口。一个实例只服务一个预先绑定的账号和一个机器人私聊。界面和命令以中文为主。

## 上手体验

在机器人私聊里发送 **工作台**。选择 Codex 或 Claude，下方会出现该 Agent 最近的 5 条对话。点击标题即可进入，项目和时间显示在标题下方。

| 想做什么 | 操作 |
| --- | --- |
| 浏览项目 | 点「查看项目列表」，每页 10 个，点项目展开会话 |
| 从头讨论同一个项目 | 在项目或会话底部点「在项目中新建会话」，保留项目目录和 Agent，清空对话上下文 |
| 开始独立聊天 | 发送「新建会话」，或在无项目对话底部点同名按钮。每次使用独立目录 |
| 找到旧消息 | 发送「最近会话」或「搜索 关键词」。点标题预览，再点「继续对话」 |
| 看界面 | 点「全屏截图」截主屏幕，或点「选择窗口截图」挑选窗口、iOS 或 Android 模拟器 |
| 回答问题 | 在卡片上单选、多选或引用卡片回答。发送「等待我回答」重新打开 |
| 申请改文件 | 发送「修改 任务说明」，核对项目后批准本轮写入。批准可能涉及覆盖或删除文件 |
| 获取产物 | 发送「文件」，从最近的文件中选择发送到私聊 |
| 结束 | 「停止」请求停止当前任务。「退出」只清空当前会话和待批准的写入申请 |

新会话在第一条消息发出后才会有 Agent 历史记录。桌面项目按本机保存的顺序展示，Claude 排序数据缺失时按活动时间补齐。目录名相同时，按钮按完整路径定位。项目不会被复制到手机。

## 安装

需要已登录图形界面的 Mac、Python 3.11 或更高版本、Node.js 和 npm。开发环境使用 Python 3.15、Lark CLI 1.0.100 和 Codex CLI 0.171.0。需要使用哪个 Agent，就先在本机安装、登录并跑通哪个 CLI。桌面侧边栏同步依赖相应桌面客户端的本地数据。

```sh
git clone https://github.com/xiongwilee/lark-mac-pilot.git
cd lark-mac-pilot
npm install -g @larksuite/cli
npm install --prefix "$HOME/.mac-pilot/sidebar" --ignore-scripts classic-level@3.0.0
python3 -m unittest -q
```

Python 部分仅用标准库。Node 依赖用于从 Claude 本地存储的临时副本读取文件夹顺序。

### 1. 连接 Lark

1. 在 [Lark 开放平台](https://open.larksuite.com/) 创建自建应用，启用机器人，先把可用范围限制到自己。启用接收私聊消息、以机器人发消息的权限，需要图片和文件时加上资源上传权限。
2. 将事件和回调配置为长连接，订阅消息事件 `im.message.receive_v1` 和卡片回调 `card.action.trigger`。发布应用版本并确保权限已生效。
3. 用 `lark-cli config init` 配置该应用，选择对应品牌。用 `lark-cli auth status --json` 在本地核对应用。不要把密钥或凭据写进源码。
4. 在 Mac 上临时运行下方命令，然后从自己的账号私聊机器人，发送一条能辨认的测试消息。核对收到的事件确实来自这条私聊，且 `chat_type` 为 `p2p`。记下事件里的 `sender_id` 和 `chat_id`。若收到其他人的消息，请重新获取，切勿绑定陌生账号。

```sh
lark-cli event consume im.message.receive_v1 --max-events 1 --timeout 2m
```

### 2. 绑定并启动

```sh
python3 configure.py
python3 pilot.py
```

按提示输入本应用下自己的 Open ID 和私聊 ID。应用 ID 从本机 CLI 读取。程序会比对应用、操作者和私聊，拒绝过期事件和重复投递。发送「工作台」验证收发，发送「格式测试」检查卡片。可选的「双 Agent 测试」会调用两个模型，消耗相应额度。

前台验证后按 Ctrl+C 停止，再安装登录时自动启动的用户服务。不要同时运行两个实例。若使用版本管理器安装 CLI，请先检查 `install.py` 中的 PATH。

```sh
python3 install.py
lark-cli event status
tail -f ~/.mac-pilot/service.log
```

正常时两个事件各有一个消费者。锁屏后要保持 Mac 登录、联网且未睡眠。注销或重启后需重新登录。停止服务可运行 `launchctl bootout gui/$(id -u)/local.mac-pilot`。升级前先等任务结束，更新代码后重新运行安装脚本。重启不会恢复正在等待的选择。

### 3. 可选截图

安装 Xcode 命令行工具后运行以下命令。默认使用本地临时签名，有开发者证书时可设置环境变量 `SIGN_IDENTITY`。重新签名后可能需要重新授权。

```sh
bash build_capture.sh
open "$HOME/Applications/Mac Pilot Capture.app"
```

在系统设置的隐私与安全性中允许 Mac Pilot Capture 录制屏幕。Mac 画面通过 ScreenCaptureKit 按需获取，锁屏时可能不可用。模拟器分别使用 `xcrun simctl` 和 Android SDK 下的 `adb`，仅列出已启动的设备。

## 权限与边界

- **只绑定自己的私聊。** 任何能控制该账号的人都可能操作 Mac。消息、窗口标题、截图和文件会发送至 Lark，截图不会自动打码。常见凭据过滤无法识别全部敏感信息。
- **默认只读限制写入，并不隔离所有读取。** Codex 可能读取项目外的文件。Claude 使用受限工具，修改时还可能逐文件请求授权。项目目录的文件会在多个会话间共享。
- **桌面接续有独立确认。** 当原会话已有 Codex 写入进程，Mac Pilot 会先提示上次权限。点击确认后，任务进入同一会话的队列，实际沿用桌面权限，可能有完整文件、网络及插件访问权限。请逐次核对。按消息 ID 和轮次 ID 匹配回复，不创建副本。
- **停止等待不等于停止桌面任务。** 尚未执行时会尝试撤回排队消息。已经执行的任务、桌面工具提问和系统授权需在桌面处理。若收不到结果，请先检查原会话再重发。
- 本地配置、私聊绑定、路由数据库、测试目录和独立会话目录位于 `~/.mac-pilot/`。不要公开这个目录。切换账号前先停服务并隔离旧账号数据。项目索引依赖客户端本地格式，版本升级后可能需要适配。

## 代码导览

| 文件 | 用途 |
| --- | --- |
| `pilot.py` | 私聊验证、按钮路由、会话和任务管理 |
| `engines.py` | Codex app-server、桌面队列、Claude stream-json |
| `decisions.py`、`rendering.py` | 问题卡片、Markdown 和移动端布局 |
| `sidebar.py`、`sidebar.cjs`、`history.py` | 项目顺序和本机历史。直接运行历史工具会显示未脱敏预览 |
| `review.py`、`Capture.swift` | 截图、模拟器和图片回传 |
| `test_pilot.py` | 离线回归测试 |

使用 [MIT 许可证](LICENSE)。
