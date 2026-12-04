# Galpet

Galpet 是 Windows 游戏陪玩桌宠。它识别前台游戏窗口里的对白，记住已读剧情，并和你聊天。默认角色是 Fairy，右键菜单可切换到里想奈。

## 启动

1. 安装 Python 3.10 或 3.11，在项目目录打开 PowerShell，运行：

   ```powershell
   py -3.10 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   Copy-Item config.example.toml config.toml
   ```

   使用 Python 3.11 时，把 `-3.10` 改成 `-3.11`。首次进入游戏识别时，RapidOCR 会下载模型。

2. 聊天需要在本机的 `config.toml` 填写 `[llm]` 的 `base_url` 和 `text_model`。默认使用 OpenAI 兼容接口。把 API Key 存为 Windows 用户环境变量 `GALPET_API_KEY`，重新打开启动终端。未填时仍可启动桌宠和记录 OCR。
3. 双击 `start_pet.bat`，选择游戏并切回游戏窗口。双击桌宠提问。右键菜单可选择游戏、切换角色、暂停 OCR 或手动框选姓名与台词区域。

## 添加游戏

复制下方配置到本机的 `config.toml`，填写实际游戏进程名。每款游戏使用一个由小写字母、数字、下划线或连字符组成的 ID。

```toml
[games.my_game]
title = "我的游戏"
process = "MyGame.exe"
```

游戏记忆分别存在 `data/games/<游戏ID>/memory.sqlite3`。从旧版升级时，首次选择游戏会导入旧库中属于该 OCR 游戏的剧情和对话。

## 启用语音

准备 GPT-SoVITS v2Pro 和对应角色的模型权重。把 `[voice]` 的 `server_dir` 指向 GPT-SoVITS 目录，设置 `auto_start = true`。项目的 `assets/voice/` 提供两个角色的推理配置。把配置里 `custom` 的权重路径改成你安装的路径（相对路径以 GPT-SoVITS 目录为准）。也可以手动启动对应的 GPT-SoVITS 服务，并在 `[characters.fairy]`、`[characters.resona]` 填写各自的 `endpoint`。

语音缓存默认最多 128 MiB，七天未使用会删除。日志会轮转，OCR 模型保存在本机。程序只向配置的聊天接口发送文本，截图用于本地 OCR。
