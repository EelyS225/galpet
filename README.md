# Galpet v0.1

Galpet 是 Windows 游戏陪玩桌宠。它识别前台游戏窗口里的对白，记住已读剧情，并和你聊天。默认角色是 Fairy，右键菜单可切换到里想奈。

## 快速启动（Windows）

1. 安装 Python 3.10 或 3.11。下载并解压本仓库，在项目目录打开 PowerShell，运行：

   ```powershell
   py -3.10 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   Copy-Item config.example.toml config.toml
   ```

   使用 Python 3.11 时，把 `-3.10` 改成 `-3.11`。

2. 双击 `start_pet.bat`，选择游戏并切回游戏窗口。RapidOCR 随依赖安装，首次识别会自动下载所需模型到 `data/models/rapidocr/`。换电脑或移动项目目录时，OCR 无须绑定路径。
3. 想聊天时，在本机的 `config.toml` 填写 `[llm]` 的 `base_url` 和 `text_model`，把 API Key 存为 Windows 用户环境变量 `GALPET_API_KEY`。重新启动桌宠后，双击桌宠即可提问。OCR 可以独立使用。

## 添加游戏

复制下方配置到本机的 `config.toml`，填写实际游戏进程名。每款游戏使用一个由小写字母、数字、下划线或连字符组成的 ID。

```toml
[games.my_game]
title = "我的游戏"
process = "MyGame.exe"
```

游戏记忆分别存在 `data/games/<游戏ID>/memory.sqlite3`。从旧版升级时，首次选择游戏会导入旧库中属于该 OCR 游戏的剧情和对话。

进游戏后，右键桌宠可切换游戏、切换角色或暂停 OCR。识别范围不合适时，选「手动框选识别区域」，把角色名和完整台词一起框进去。

右键桌宠选「打开调试台」，可在本机浏览器查看当前游戏的剧情记忆、对话轨迹、语音耗时和 OCR 状态。

## 录制 Fairy 自我介绍

录制 Fairy 与游戏风景的视频时，可右键桌宠选择「播放预录介绍（约40秒）」；也可在桌宠运行时双击 `play_fairy_intro.bat`。点击后留 3 秒切回游戏，桌宠逐句显示台词并播放已准备好的音频。播完保持安静，右键选择「结束录制模式」恢复主动搭话。介绍音频、台词和字幕保存在 `data/recordings/fairy/`；播放时直接读取本地音频。

## 启用语音（可选）

1. 下载并安装带 `api_v2.py` 的 GPT-SoVITS v2Pro，按官方说明准备 v2Pro 预训练模型。装好前可以先用桌宠和 OCR。[下载与安装](https://github.com/RVC-Boss/GPT-SoVITS#installation) · [v2Pro 模型说明](https://github.com/RVC-Boss/GPT-SoVITS#v2pro-release-notes)
2. 在本机 `config.toml` 的现有 `[voice]` 段中改这两项。`server_dir` 填包含 `api_v2.py` 的目录。Windows 整合包一般使用默认的 `runtime/python.exe`。自行安装环境时，还需把 `server_python` 填成 GPT-SoVITS 环境的 Python 路径。

   ```toml
   auto_start = true
   server_dir = "D:/Apps/GPT-SoVITS"
   ```

3. 安装 [Git LFS](https://git-lfs.com/)，运行 `git lfs install`，再用 `git clone https://github.com/EelyS225/galpet.git` 克隆仓库，自动下载随 v0.1 提供的 Fairy 微调权重。已有 Git 仓库时，在仓库目录运行 `git lfs pull` 即可。建议通过 Git 克隆获取完整权重，ZIP 包中的 LFS 文件可能只是指针。

4. 把 `assets/voice_weights/fairy/GPT_weights_v2Pro/` 和 `assets/voice_weights/fairy/SoVITS_weights_v2Pro/` 内的权重分别复制到 GPT-SoVITS 安装目录下的同名文件夹，再重启桌宠。Fairy 和里想奈的参考音频会随角色自动切换，无须手动绑定。

Fairy 默认使用 e10 GPT + e8 SoVITS，另附 e6 SoVITS 供备用配置使用。里想奈的微调权重需自行准备。若权重用了其他文件名或目录，再改 `assets/voice/` 中对应 YAML 的 `custom.t2s_weights_path` 和 `custom.vits_weights_path`。相对路径从 `server_dir` 算起。

| 角色 | 配置文件 | GPT 权重 | SoVITS 权重 |
| --- | --- | --- | --- |
| Fairy | `tts_infer.fairy.yaml` | `GPT_weights_v2Pro/fairy-e10.ckpt` | `SoVITS_weights_v2Pro/fairy_e8_s1008.pth` |
| Fairy（e6 备用） | `tts_infer.fairy_e6.yaml` | `GPT_weights_v2Pro/fairy-e10.ckpt` | `SoVITS_weights_v2Pro/fairy_e6_s756.pth` |
| 里想奈 | `tts_infer.galpet.yaml` | `GPT_weights_v2Pro/ookura_resona-e15.ckpt` | `SoVITS_weights_v2Pro/ookura_resona_e8_s1264.pth` |

已有运行中的语音服务时，可保留 `auto_start = false`，在 `[characters.fairy]` 和 `[characters.resona]` 填写相应的 `endpoint`。语音启动失败时可查看 `data/voice_server.log`。

语音缓存默认最多 128 MiB，七天未使用会删除。日志会轮转，OCR 模型保存在本机。程序只向配置的聊天接口发送文本，截图用于本地 OCR。
