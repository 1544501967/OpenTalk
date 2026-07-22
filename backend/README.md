# OpenTalk backend

FastAPI + asyncio backend for OpenTalk.

## Install

```bash
cd backend
pip install -e ".[dev]"
```

## Run

```bash
cp .env.example .env   # then fill OPENAI_API_KEY
uvicorn app.main:app --reload
```

Health check: <http://localhost:8000/health>

## Test

```bash
pytest tests/
```

## TTS 语音合成下载（MVP）

会话结束后可把 transcript 合成为完整 wav 下载。后端逐 segment 调小米 MiMo
TTS（`mimo-v2.5-tts`，OpenAI 兼容，经 `openai` SDK），再用 pydub 做打断处的
重叠混音。

### 系统依赖

- **ffmpeg** 必须在 `PATH` 上（pydub 解码/编码 wav 需要）：
  - macOS：`brew install ffmpeg`
  - Linux：`apt install ffmpeg`
  - 缺失时 mixer 启动期 `shutil.which("ffmpeg")` 探测失败 → `MixerConfigError` 早失败。

### 配置

`.env` 增加（key 不要写进版本控制）：

```
MIMO_API_KEY=<your-xiaomi-mimo-key>
```

### API（异步 job）

```bash
# 1. 提交合成任务 → 立即返回 job_id（202 Accepted）
curl -X POST http://localhost:8000/api/tts/<session_id>
# {"job_id": "...", "status": "pending"}

# 2. 轮询 job 状态
curl http://localhost:8000/api/tts/jobs/<job_id>
# done → {"status": "done", "audio_url": "/api/tts/<session_id>/download", ...}
# failed → {"status": "failed", "error_code": "auth|upstream|config|internal", ...}

# 3. 下载 wav
curl -OJ http://localhost:8000/api/tts/<session_id>/download
```

9 个 MiMo voice 可用；host/guest（及各模板两位说话人）使用**不同** voice
（Case A，可凭音色区分角色）。详见 `app/tts/voice_mapping.py`。

