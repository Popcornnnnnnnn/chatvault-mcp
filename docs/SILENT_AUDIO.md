# macOS 静音通话预检

[English](#macos-silent-audio-check)

**ChatVault 安装包不含静音驱动。** 默认静音模式需要 ffmpeg、BlackHole 2ch 和一对由同一个驱动提供的单向设备。只安装 BlackHole 无法静音回送 AI 的声音。

不用打电话，也不用先配置模型。先列出设备，再检查静音模式。

```sh
chatvault-mcp call-assistant --list-devices
chatvault-mcp call-assistant --check-audio --route silent --json
```

正常时，第二条命令退出码为 0，返回类似下面的结果。预检不会切换设备、调整音量、录音、接听、恢复上次通话的设置或连接模型。

```json
{
  "schema": "wechat.core.call_audio_check.v1",
  "route": "silent",
  "capture": "BlackHole 2ch",
  "playback": "ChatVault Mic Feed",
  "mic": "ChatVault Mic",
  "monitoring": true
}
```

- `capture` 是接收来电声音的双向回环设备。`playback` 是 AI 写入回复的输出端，`mic` 是微信读取回复的输入端。设备名称不同时，在预检和实际通话中都用 `--capture-device`、`--playback-device` 和 `--mic-device` 指定实际名称。反馈问题时请隐去私人设备名。
- 缺少 Mic 或 Feed、同名设备重复、配对检查失败时，先停在预检。另一个双向回环无法替代这对单向设备。允许房间内听到回复时，才可单独运行 `chatvault-mcp call-assistant --check-audio --route speaker` 检查外放。正式使用也要显式选择 `--route speaker`。
- `monitoring` 表示 CoreAudio 支持监测微信的音频活动。静音模式和 GPT-Live 都需要这项能力。计划使用 GPT-Live 时，预检也加上 `--engine openai-live`。若提示音频路由占用或等待恢复，请先结束已有通话，再按[恢复说明](CONFIG.md#silent-call-routing)处理，不要删除恢复文件。

预检无法确认模型凭据、麦克风授权、微信实际选用的设备或双向音质。按[通话说明](TOOLS.md#call-assistant-on-macos)暂停其他音频，取得对方同意后手动接听测试电话。确认 AI 能回应对方刚说的内容、对方能听见回复、Mac 扬声器保持安静，挂断后默认设备和音量恢复。

## macOS silent audio check

**The ChatVault package does not include the silent driver.** You need ffmpeg, a duplex loopback such as BlackHole 2ch for incoming sound, and two one-way devices from the same driver. The assistant sends replies to the output-only feed. WeChat reads them from the input-only microphone.

Run the two commands above without placing a call. A successful check exits with code 0 and returns the fields shown above. It leaves devices, volumes and any pending recovery untouched. It does not record, answer a call or connect to a model.

- For custom names, use the same `--capture-device`, `--playback-device` and `--mic-device` values for the check and the call. Redact personal device names before sharing diagnostics.
- Stop if either device is missing, duplicated or incorrectly paired. A second duplex loopback cannot replace the pair. Only if audible replies are acceptable, try `chatvault-mcp call-assistant --check-audio --route speaker` and explicitly select `--route speaker` for the call.
- Silent mode and GPT-Live require CoreAudio process monitoring. Add `--engine openai-live` to the check if you plan to use it. If the route is busy or pending recovery, end the call before following the [recovery instructions](CONFIG.md#silent-call-routing). Keep the recovery file intact.

Credentials, microphone permissions, WeChat device selection and two-way sound still need verification. Follow the [call guide](TOOLS.md#call-assistant-on-macos), pause other audio, obtain consent and answer manually. Check that the assistant responds to the caller's words, the caller hears replies, the Mac speakers stay quiet and the previous devices and volumes return after hang-up.
