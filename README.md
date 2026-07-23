# OpenTalk

> 两个独立 AI Agent 像真人访谈一样自然对话 —— 能在合适的时机**涌现式地打断对方**。

OpenTalk 让两个各有立场与人设的 AI 嘉宾围绕一个话题展开访谈式对话。当一个 Agent 正在阐述观点时，**中央裁判**会在合适的句子边界判定"另一方现在是否该插话"，并执行打断。整个对话**实时流式**地呈现在网页上，并支持**一键合成语音**（小米 MiMo TTS + 重叠混音），把文字对话变成"像两个人真实对话"的音频——文字→语音闭环。

核心价值是**真实涌现**——不是单个 LLM 预写的剧本，而是两个独立智能体各自实时反应、互相打断的不可预测对话（同话题多次运行，产出截然不同）。

---

## ✨ 特性

- 🎙 **双 Agent 涌现对话** —— 主持人 + 嘉宾（可扩展更多模板），真实互动而非剧本
- ✂️ **句子级打断** —— 发言按句逐句产出，另一方在句子边界自然插话（不是逐 token 的硬中断）
- ⚖️ **混合裁判** —— 规则预筛候选点 + 轻量 LLM 判定"要不要打断"，兼顾涌现感与成本
- 🔌 **多供应商** —— 前端网页可切换 OpenAI / 智谱 GLM / DeepSeek / Moonshot / Ollama 本地，无需改代码
- 📡 **实时流式** —— WebSocket 逐句推送，网页实时展示对话流 + 打断高亮
- 🎛 **全参数可调** —— 打断频率、候选规则、裁判温度、最大发言轮次等网页可调
- 📦 **结构化导出** —— 带发言者/句子/打断点/时序的 JSON transcript
- 🔊 **语音合成（TTS）** —— 一键把 transcript 合成"两人真实对话"音频：逐句调小米 MiMo TTS + pydub 重叠混音（打断抢话感）+ 9 种声音（host/guest 不同音色）+ 异步 job（前端按钮→下载 wav）；**TTS 供应商前端可配**（base_url / key / model / 两个音色下拉）
- 💾 **会话历史** —— SQLite 持久化历史会话（会话结束自动存）：前端历史面板支持搜索 / 筛选 / 查看文字对话 / 播放语音 / 删除
- ✏️ **Transcript 文本编辑** —— 手动修正流式切分（合并碎片 / 改错字 / 拆长句）：对话结束后整段文本框编辑、保存覆盖；主面板 + 历史详情两处可改，改完重新合成语音
- 🎬 **播客视频生成** —— 把合成音频渲染成可发抖音的 mp4：**两种模板**（CD 转盘：上传封面圆裁铺满 + 整盘旋转 / 音谱可视化：上传背景图 + 半透黑遮罩 + 底部 FFT 频谱条）+ 字幕（按 TTS 实际时长对齐）+ 话题标题；9:16 / 1:1 / 16:9 三尺寸；服务端 ffmpeg 异步渲染 + 前端下载
- 🛡 **工程严谨** —— 原子化 transcript（单一事件源）、发言权状态机、背压、取消契约、断线重连、**460 后端 + 104 前端测试**

---

## 🧠 工作原理

```
        ┌─────────────┐
客户端 → │  WebSocket   │ ← 逐句推送 sentence / interruption / turn 事件
        └──────┬──────┘
               │
        ┌──────▼──────────────────────────────────────┐
        │            Dispatcher（中央调度）            │
        │   发言权状态机 · 按句驱动 · 异常路径容错     │
        └──┬───────────────┬──────────────────┬───────┘
           │               │                  │
   ┌───────▼──────┐  ┌─────▼──────┐   ┌───────▼────────┐
   │  Agent A/B   │  │   Judge    │   │   Transcript    │
   │ LLM 按句产出 │←→│ 规则+LLM   │   │  Accumulator    │
   │ pull-based   │  │ 双队列解耦 │   │  (单一事件源)   │
   └──────────────┘  └────────────┘   └─────────────────┘
```

**打断流程**：Agent 按句产出 → 每个**句子边界**由"规则预筛"标出候选打断点 → 命中候选点的送交**轻量 LLM 裁判**判定"另一方现在想插话吗" → 判定 YES 则**丢弃**当前发言剩余部分、切换发言权。

---

## 🛠 技术栈

| 层 | 选型 |
|----|------|
| 后端 | Python 3.11+ · FastAPI · asyncio · WebSocket |
| 前端 | React · Vite |
| LLM | Anthropic 协议（anthropic SDK，可切智谱 GLM / 官方 Anthropic / 兼容网关）|
| TTS | 小米 MiMo TTS（openai SDK，`mimo-v2.5-tts`，9 voice，前端可配供应商/音色）+ pydub 重叠混音 |
| 视频 | ffmpeg + Pillow（CD 转盘旋转 + 字幕/标题渲染 → mp4，服务端异步渲染）|
| 测试 | pytest + pytest-asyncio（后端 460）· vitest（前端 104）|

---

## 🚀 快速开始

### 前置
- Python 3.11+
- Node.js 16+（vite 4，node 18+ 更佳）
- 一个 OpenAI 兼容 LLM 的 API key（智谱 / OpenAI / DeepSeek / Moonshot / 或本地 Ollama）

### 1. 后端
```bash
cd backend
pip install -e ".[dev]"
cp .env.example .env       # 编辑 .env 填你的 key（或启动后在前端面板填）
uvicorn app.main:app --port 8000 --reload
```

`.env` 关键字段：
```
OPENAI_API_KEY=sk-...              # 你的 LLM key
OPENAI_BASE_URL=https://...        # OpenAI 兼容端点（智谱: https://open.bigmodel.cn/api/paas/v4/）
MAIN_MODEL=glm-4-flash             # 主发言模型（两个 Agent 用）
JUDGE_MODEL=glm-4-flash            # 打断裁判用的轻量模型
```

### 2. 前端
```bash
cd frontend
npm install
npm run dev                # 打开 http://localhost:5173
```

### 3. 使用
浏览器打开 `http://localhost:5173`：
1. 输入话题 → 选模板（host_guest）→ 调「最大轮次」→ 点**启动会话**
2. 看两个 Agent 逐句对话 + ⚡ 打断标注
3. 结束后下载 transcript JSON
4. 展开「模型供应商」面板可切换 provider / 模型 / key（保存即写入后端 .env）

---

## 📁 项目结构

```
OpenTalk/
├── backend/
│   ├── app/
│   │   ├── main.py              # FastAPI 入口 + WS 路由 + LLM 供应商 API
│   │   ├── config.py            # InterruptConfig / AppConfig
│   │   ├── env_config.py        # .env 原子读写工具（供应商 API 共享）
│   │   ├── agents/              # Agent 抽象 + 4 个 persona 模板（访谈/辩论/师生/闲聊）
│   │   ├── dispatcher/          # 发言权状态机 + WS 背压 + 重连续传
│   │   ├── interruption/        # 规则预筛 + LLM 裁判 + judge task + 打断执行
│   │   ├── transcript/          # accumulator + schema + 导出 + 文本编辑（editor）
│   │   ├── llm/                 # Anthropic 协议 client + 句切
│   │   ├── tts/                 # MiMo TTS client + voice 映射 + 合成 + pydub 重叠混音 + 字幕时间轴
│   │   ├── video/               # 视频渲染两模板（CD 转盘 + 音谱：cd_frame / text_pane / spectrum_renderer / renderer）
│   │   ├── storage/             # SQLite 历史存储（sessions 表 + CRUD）
│   │   ├── routers/             # 历史 + TTS 供应商 + 视频 API（sessions / tts_provider / video）
│   │   └── logging.py           # 结构化日志
│   ├── scripts/                 # run_session / replay / eval_emergence / eval_quality
│   └── tests/                   # 460 测试
├── frontend/
│   └── src/                     # React App + DialogueStream + ProviderConfig + TtsProviderConfig + ConfigPanel + HistoryPanel + TranscriptEditor + VideoConfig + useWebSocket
├── docs/                        # 需求规格 + 实现计划（01-05）
├── CLAUDE.md                    # 项目规则（变更同步 README + changelog）
└── changelog.html               # 更新日志（时间线网页）
```

---

## 🧪 测试与工具

```bash
# 后端
cd backend && pytest                  # 460 测试：状态机/打断/取消契约/transcript/供应商/模板/重连/容错/TTS/历史/编辑/TTS供应商/视频

# 前端
cd frontend && npm run test           # 组件 + hook 测试（104）

# 调试 / 度量工具
python backend/scripts/run_session.py "话题"                    # 跑一次会话
python backend/scripts/replay.py transcripts/xxx.json           # 重放 transcript 回看对话
python backend/scripts/eval_emergence.py "话题" -n 3            # 涌现性度量（同话题跑 N 次算 diff）
python backend/scripts/eval_quality.py transcripts/xxx.json     # LLM-as-judge 对话质量打分
```

---

## 🗺 路线图

- ✅ **Phase 1 MVP** —— host_guest 端到端：句子级打断 + 实时展示 + transcript 导出
- ✅ **模型供应商配置** —— 前端切换 provider / 模型 / key，原子写 .env
- ✅ **Phase 2** —— `interrupt_frequency` 概率门接入 + 配置热更新 + 前端 ConfigPanel 全参数可调（AC5）+ 对话 prompt 强化 + LLM-as-judge 质量评估（AC3，4.6/5）
- ✅ **Phase 3** —— 4 模板库（访谈/辩论/师生/闲聊）+ 涌现度量脚本（AC1，diff 0.76）+ 工程加固（断线重连+event_seq 续传 / 多级容错 / partial 导出 / structlog）
- ✅ **TTS 语音合成** —— 小米 MiMo TTS 接入：逐句合成 + pydub 重叠混音（抢话感）+ 9 voice（host/guest 不同音色）+ 异步 job API + 前端按钮下载 wav（359+50 测试，真实 2.95MB wav 验证）。**文字→语音闭环完成。**
- ✅ **Transcript 文本编辑** —— 手动修正 LLM 流式切词（如 "超级"|"模式识别机" 被拆两行）：整段文本框编辑（合并 / 改字 / 拆分）+ `PUT /api/sessions/{id}/transcript` 覆盖回写 + 删旧语音 + 同步 segment_count；主面板 / 历史详情两处入口（431+98 测试）
- ✅ **TTS 供应商前端可配** —— MiMo 协议内：base_url / key / model / 两个音色（9 voice 下拉）前端可配，原子写 `.env` + 清 MiMo client 缓存；`.env` 工具抽到 `app/env_config.py`（main.py 减负 ~120 行，LLM/TTS 供应商端点共享）
- ✅ **播客视频生成** —— CD 转盘（上传封面圆裁铺满 + 中心孔 + 整盘旋转）+ 字幕（按 TTS 实际时长精确对齐）+ 话题标题 → mp4；9:16 / 1:1 / 16:9 三尺寸；服务端 ffmpeg + Pillow 异步渲染；前端选尺寸 + 上传封面 → 渲染 → 下载
- ✅ **音谱可视化模板** —— 第二个视频模板（与 CD 并存）：上传背景图 + 半透明黑遮罩（隐约见背景）+ 底部柱状频谱条（numpy FFT 实际音谱）+ 字幕 + 标题；前端选模板（CD / 音谱），后端 renderer 按 template 分发（460 + 104 测试）

---

## 🔮 未来畅想

- 🎙 **实时语音对话** —— 边对话边出声（TTS 流式 + 前端实时播放），从"听录播"到"听直播"
- 👥 **多 Agent 圆桌** —— >2 个 agent（3-5 人圆桌讨论 / 辩论赛），更复杂的多方打断与话题流转
- 🎭 **音色定制** —— 接入 MiMo voice clone/design，用户自定义 agent 声音（甚至克隆自己的声音）
- 💖 **情感感知语音** —— 语气随对话情感动态变化（激烈辩论→高昂、温情闲聊→柔和）
- 🙋 **用户参与** —— 人加入对话（实时插话 / 提问），人机混合访谈
- 🌐 **多语言 / 跨语言** —— 中英 mix、实时翻译 + 双语语音
- 🚀 **产品化** —— 一键部署（Docker）、会话分享链接、订阅制、移动端
- 🎨 **视觉化** —— agent 头像 / 表情 / 实时字幕，播客式呈现

---

## 📄 许可

MIT
