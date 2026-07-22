# OpenTalk

> 两个独立 AI Agent 像真人访谈一样自然对话 —— 能在合适的时机**涌现式地打断对方**。

OpenTalk 让两个各有立场与人设的 AI 嘉宾围绕一个话题展开访谈式对话。当一个 Agent 正在阐述观点时，**中央裁判**会在合适的句子边界判定"另一方现在是否该插话"，并执行打断。整个对话**实时流式**地呈现在网页上，最终导出**带打断元数据的结构化 transcript**，可供下游 TTS 项目转成"像两个人真实对话"的语音。

核心价值是**真实涌现**——不是单个 LLM 预写的剧本，而是两个独立智能体各自实时反应、互相打断的不可预测对话（同话题多次运行，产出截然不同）。

---

## ✨ 特性

- 🎙 **双 Agent 涌现对话** —— 主持人 + 嘉宾（可扩展更多模板），真实互动而非剧本
- ✂️ **句子级打断** —— 发言按句逐句产出，另一方在句子边界自然插话（不是逐 token 的硬中断）
- ⚖️ **混合裁判** —— 规则预筛候选点 + 轻量 LLM 判定"要不要打断"，兼顾涌现感与成本
- 🔌 **多供应商** —— 前端网页可切换 OpenAI / 智谱 GLM / DeepSeek / Moonshot / Ollama 本地，无需改代码
- 📡 **实时流式** —— WebSocket 逐句推送，网页实时展示对话流 + 打断高亮
- 🎛 **全参数可调** —— 打断频率、候选规则、裁判温度、最大发言轮次等网页可调
- 📦 **结构化导出** —— 带发言者/句子/打断点/时序的 JSON transcript，供下游 TTS 消费
- 🛡 **工程严谨** —— 原子化 transcript（单一事件源）、发言权状态机、背压、取消契约、220+ 测试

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
| LLM | OpenAI 兼容 SDK（可切智谱 GLM / DeepSeek / Moonshot / Ollama 本地） |
| 测试 | pytest + pytest-asyncio（后端）· vitest（前端） |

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
│   │   ├── main.py              # FastAPI 入口 + WS 路由 + 供应商 API
│   │   ├── config.py            # InterruptConfig / AppConfig
│   │   ├── agents/              # Agent 抽象 + 4 个 persona 模板（访谈/辩论/师生/闲聊）
│   │   ├── dispatcher/          # 发言权状态机 + WS 背压 + 重连续传
│   │   ├── interruption/        # 规则预筛 + LLM 裁判 + judge task + 打断执行
│   │   ├── transcript/          # accumulator + schema + 导出
│   │   ├── llm/                 # OpenAI 兼容 client + 句切
│   │   └── logging.py           # 结构化日志
│   ├── scripts/                 # run_session / replay / eval_emergence / eval_quality
│   └── tests/                   # 300+ 测试
├── frontend/
│   └── src/                     # React App + DialogueStream + ProviderConfig + ConfigPanel + useWebSocket
└── docs/                        # 需求规格 + 实现计划 + 开放问题
```

---

## 🧪 测试与工具

```bash
# 后端
cd backend && pytest                  # 300+ 测试：状态机/打断/取消契约/transcript/供应商/模板/重连/容错

# 前端
cd frontend && npm run test           # 组件 + hook 测试（47）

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
- 🔮 **未来** —— 接入独立 TTS 项目，把文字对话转成"两个人真实对话"的语音

---

## 📄 许可

MIT
