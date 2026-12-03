# VR Subtitle Translator · VRChat 实时字幕翻译器

**专为 VRChat 头显玩家制作的双向语音翻译工具。** 用 Soniox 识别你和其他玩家的语音，用 DeepSeek 翻译，在 SteamVR 头显内显示原文、译文或双语字幕。支持 Windows 10/11 x64，也可以把自己的译文通过 OSC 发到 VRChat ChatBox。

**[下载 Windows x64 内测版 v1.95](https://github.com/WuTaoYin/VRCHAT-VR-Subtitle-Translator/releases/download/v1.95/VRSubtitleTranslator-v1.95-Windows-x64.zip)** · [查看发布说明](https://github.com/WuTaoYin/VRCHAT-VR-Subtitle-Translator/releases/tag/v1.95)

Real-time VRChat voice translation with a SteamVR subtitle overlay and optional OSC ChatBox output. [English README](README.en.md)

完整解压 ZIP，保留 EXE 同级的 `_internal/` 文件夹，再双击 `VRSubtitleTranslator_v1.95.exe`。

戴着头显在 VRChat 里和不同语言的玩家聊天时，可以像看视频一样，直接在游戏视野里读字幕。你听到的外语会翻成你选的语言，显示在自己的 SteamVR 头显里。你也可以照常用中文回答，先看一眼自己这句话的译文，再通过 VRChat ChatBox 发给附近的玩家。

比如在公共房间里，有人问 `Want to join us?`，你在头显里看到「要加入我们吗？」。你回答「好，我马上过来」，自己的字幕可以同时显示中文原话和英文译文 `Sure, I'll be right there.`，方便确认后发送。

- **分别处理双方语音。** 麦克风采集你说的话，扬声器链路采集所选 Windows 输出设备正在播放的声音。两路都可以单独启动，也可以一起使用。所选设备上的其他应用声音同样会被采集。
- **分别设置双方字幕。** 两路都可选择仅原文、仅译文或双语。启用上下分离显示后，双方字幕可分别出现在头显的两个区域。字号、颜色、高度和保留句数可以在「字幕外观」里预览和调整。
- **选择字幕出现的时机。** Soniox 的「实时更新」会在说话途中刷新字幕。「满即上屏」会等到字数达到设定上限或这段话说完再显示。长句可以按设定字数和时间分页。

## 推荐配置

跨语言 VR 对话推荐 **Soniox 识别 + DeepSeek 翻译**。Soniox 把语音转成原文并自动识别语种，DeepSeek 再按双方各自的目标语言生成译文。首次设置可以按下面的中英互译示例操作。

讯飞识别来自早期 VRChat 讯飞识别项目的输入法云识别逆向客户端。v1.95 在原有整段识别流程上增加了超时、重试、错误分类、结果去重和编码器复用，并接入麦克风和扬声器两条链路。按维护者的使用体验，普通话表现较好，英语之外的外语表现较弱。跨语言 VR 对话推荐使用上面的 Soniox + DeepSeek 配置。 [独立讯飞研究仓库](https://github.com/WuTaoYin/xunfei-ime-stt-reverse) · [本项目的讯飞集成说明](docs/xunfei-reverse-engineering.md)

## 项目状态与发布说明

本仓库对应 v1.95 源码整理版。旧内测 ZIP 单独保存，其中包含 EXE、`_internal/` 运行库和随包 HTML 教程。旧归档中的讯飞客户端曾在源码内保存凭据，旧内测包应按可能含旧凭据处理。公开发布使用经检查的新构建。

程序需要用户自行提供 Soniox 和 DeepSeek API Key。Key 保存在本地 `config.json`，请勿提交或分享该文件。录音会发送到所选择的语音识别服务，识别文本会按配置发送到翻译服务。使用前请确认参与者知情，并阅读对应服务商的隐私、保留和计费说明。

## 首次使用流程

### 1. 准备软件和账号

准备 Windows 10 或 11、一只麦克风、能播放 VRChat 语音的输出设备，以及各自的 Soniox 和 DeepSeek API Key。要在头显里看字幕，还需要可用的 SteamVR 环境。源码用户可按构建说明启动。使用 Windows 发布包时，将 ZIP 完整解压到可写目录，保留 EXE 同级的 `_internal/` 后再启动。 [源码运行与构建](docs/build.md)

### 2. 配置 Soniox 识别

在主窗口点「打开设置」，进入「② 链路」。将「麦克风链路」和「扬声器链路」都设为「Soniox（自动识别语种）」。两路共用同一个 Soniox Key，在本页填一次即可。取消勾选「用 Soniox 自带翻译」，由 DeepSeek 处理译文。

### 3. 配置 DeepSeek 和翻译方向

进入「③ 翻译」，服务商模板选 `DeepSeek`，核对 Base URL 为 `https://api.deepseek.com`、模型名为 `deepseek-chat`，填入 DeepSeek Key 后点「测试连接」。出现成功译文后，将翻译引擎设为「AI 翻译」，勾选「启用翻译」。

首次试中英互译时，先取消勾选本页「③ 多人多语种（可选）」下的「开启」，再设置翻译方向。

| 在「③ 翻译」里设置 | 设置值 | 预期结果 |
| --- | --- | --- |
| 「我说的话」中的「我说的语言」和「翻成」 | 中文 → 英语 | 自己说中文时得到英文译文 |
| 「对方说的话」中的「翻成」 | 中文 | 对方说英语时得到中文译文。对方语种由 Soniox 自动判断 |

点「保存并应用」，回到主窗口。

### 4. 先在桌面分开验证两路

1. 在「监听对象」里先只勾「麦克风 —— 我说的话」。在「音频设备」选实际使用的麦克风，点「开始监听」。说「你能听到我吗？」，检查桌面是否显示中文原文和英文译文。
2. 点「停止」，改为只勾「扬声器 —— 对方说的话」。选择实际播放 VRChat 声音的输出设备，点「开始监听」，在该设备播放一句英文。检查桌面是否显示英文原文和中文译文。
3. 两路分别都通过后，点「停止」，把两个监听对象都勾上。接上新的耳机或麦克风时，可点「刷新设备」后重新选择。

听不到某一路时先检查监听对象和设备。有原文但没有译文时，回「③ 翻译」检查目标语言、「启用翻译」和连接结果。

### 5. 开启 SteamVR 头显字幕

确认 SteamVR 正在运行且头显已连接。进「⑤ VR 字幕」，勾选「启用 VR 头显字幕（SteamVR Overlay）」。初次可以将「我说的话显示」设为「双语」，「对方说的话显示」设为「仅译文」，再选择 Soniox 的「实时更新」。如果想让双方字幕分开摆放，可勾选「上下分离显示（双面板）」。

点「保存并应用」，开始监听。戴上头显分别检查双方字幕，再试一段长句，从「长句自动翻页」调整每页字数和停留时间。字号、颜色、高度和保留句数可以打开「字幕外观」预览。

### 6. 需要公开译文时再开启 ChatBox

先在 VRChat 启用 OSC，再到翻译器的「④ 输出」勾选「启用 OSC 输出」和「VRChat 原生 ChatBox」，默认端口为 `9000`。首次测试可以关闭自动发送，核对自己的译文后，在主窗口点「发送到聊天框」，请对方确认能看到。头显字幕个人可见，ChatBox 会显示给附近玩家。

具体按键、头显阅读体验检查以及故障定位见 [详细教程](docs/tutorial.md)。

## VRChat 字幕常见问题

### VRChat 里怎么实时翻译外国玩家的语音？

在「② 链路」将扬声器设为 Soniox，主窗口选择实际播放 VRChat 声音的 Windows 输出设备。在「③ 翻译」配置 DeepSeek，并把「对方说的话」设成翻译成中文。Soniox 自动检测语种，对方说的外语会显示为中文字幕。 [识别与翻译设置](docs/tutorial.md)

### SteamVR 头显里怎么显示双语字幕？

连接头显并启动 SteamVR，在「⑤ VR 字幕」启用 SteamVR Overlay。将需要显示的方向设为「双语」。同时监听自己和对方时，可以把两路字幕放在上下两个区域。 [头显字幕设置](docs/tutorial.md#6-启用头显字幕)

### 对方能看到我在 VRChat 里的译文吗？

SteamVR 叠加字幕供你自己阅读。要让附近玩家看到你的译文，可以在 VRChat 开启 OSC，并在本程序的「④ 输出」启用 VRChat ChatBox。 [ChatBox 设置](docs/tutorial.md#8-可选发送到-vrchat-chatbox)

## 目录结构

```text
src/        应用程序与识别、翻译、OSC、VR Overlay 模块
tests/      QA 与回归测试
scripts/    PyInstaller 配置和发布打包脚本
docs/       详细教程与构建说明
```

## 讯飞逆向客户端的本机配置

每台机器使用对该服务有授权的凭据。程序从 `src/` 目录或 EXE 同级目录的 `xunfei_credentials.json` 读取 `api_key`、`api_secret` 和 `app_id`。文件格式见 [凭据模板](xunfei_credentials.example.json)。普通讯飞开放平台凭据与该旧客户端的兼容性尚未验证。

也可以使用 `XUNFEI_API_KEY`、`XUNFEI_API_SECRET`、`XUNFEI_APP_ID` 三个环境变量，或用 `XUNFEI_CREDENTIALS_FILE` 指定凭据文件路径。项目的 `.gitignore` 已排除本地凭据文件和 UID 缓存。

## 参与贡献

反馈识别、翻译或头显字幕问题时，可以在 GitHub 选「问题反馈」，填写复现步骤和运行环境。提交代码前，可用 Windows CI 的同一组离线检查验证改动。 [反馈问题](https://github.com/WuTaoYin/VRCHAT-VR-Subtitle-Translator/issues/new/choose) · [贡献指南](CONTRIBUTING.md) · [Windows CI](https://github.com/WuTaoYin/VRCHAT-VR-Subtitle-Translator/actions/workflows/ci.yml)

## 许可

仓库附带 MIT License。讯飞逆向客户端、第三方 SDK、讯飞服务和其他外部服务的使用条件仍由相应权利人和服务条款决定。

