# VR Subtitle Translator for VRChat

VR Subtitle Translator is a Windows app for real-time VRChat voice translation. It turns your microphone and incoming voice chat into separate subtitles inside a SteamVR headset. You can read translations while playing and share your own translated replies through VRChat's OSC ChatBox.

**[Download the Windows x64 v1.95 beta](https://github.com/WuTaoYin/VRCHAT-VR-Subtitle-Translator/releases/download/v1.95/VRSubtitleTranslator-v1.95-Windows-x64.zip)** · [Release notes](https://github.com/WuTaoYin/VRCHAT-VR-Subtitle-Translator/releases/tag/v1.95) · [简体中文](README.md)

## What you can do

- **Read incoming voice chat in your language.** Use Windows speaker loopback to capture sound from the device playing VRChat. Soniox detects spoken languages, and DeepSeek translates the transcript into your chosen language.
- **Check your translated replies.** The microphone and speaker inputs run separately. Each can show the original transcript, the translation, or both. You can display the two subtitle feeds in separate areas of your SteamVR view.
- **Send a reply to nearby players.** Enable OSC ChatBox in VRChat and the app to share your translation. You can review the text before sending it manually.
- **Adjust subtitles while playing.** Choose live subtitle updates or show text in larger segments. Adjust position, font size, colors, and how long each page of a long caption stays on screen.

## Quick start

The Windows app uses a Chinese interface. The labels below match the settings in v1.95.

1. On Windows 10 or 11 x64, extract the entire download. Keep the `_internal` folder next to `VRSubtitleTranslator_v1.95.exe`, then launch the EXE.
2. Open Settings (「打开设置」) and choose 「② 链路」. Select **Soniox** for the microphone and speaker inputs, enter your Soniox API key once, and turn off Soniox's built-in translation.
3. In 「③ 翻译」, select the **DeepSeek** preset and enter your DeepSeek API key. Use 「测试连接」 to test the connection. Select 「AI 翻译」, enable translation (「启用翻译」), and set the target language for each direction. For a first test with fixed target languages, turn off 「多人多语种」. Click 「保存并应用」.
4. On the main screen, choose your microphone and the Windows output device that plays VRChat audio. Click 「开始监听」 and check the desktop transcript and translation for each direction.
5. Start SteamVR and connect your headset. In 「⑤ VR 字幕」, enable SteamVR Overlay and choose the display mode for each direction. Save the settings and start listening again.

## Frequently asked questions

### Can I translate VRChat voice chat in both directions?

Yes. The microphone input translates your speech into a language other players can read. The speaker input translates incoming audio into the language you want to read. Both inputs can run at the same time.

### Can other players see my SteamVR subtitles?

Your SteamVR subtitle overlay is local to your headset. Enable OSC ChatBox to share a translated message with nearby VRChat players. [ChatBox setup in Chinese](docs/tutorial.md#8-可选发送到-vrchat-chatbox)

### Which speech recognition and translation services do I need?

The recommended setup uses your own Soniox and DeepSeek API keys. Soniox receives the audio from the selected inputs. DeepSeek receives the transcript for translation. The speaker input captures audio played by the selected Windows device, including other apps using it.

The app also includes an optional iFlytek speech recognition engine with a fixed recognition language for each input. Research on iFlytek IME speech recognition is available in a separate repository. [iFlytek IME speech-to-text research](https://github.com/WuTaoYin/xunfei-ime-stt-reverse) · [Integration notes in Chinese](docs/xunfei-reverse-engineering.md)

[Detailed setup in Chinese](docs/tutorial.md) · [Build from source](docs/build.md) · [Report an issue](https://github.com/WuTaoYin/VRCHAT-VR-Subtitle-Translator/issues/new/choose)
