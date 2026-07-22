# OpenTalk 项目规则（CLAUDE.md）

本项目的强制工作约束。每次变更必须遵守。

## 🔒 变更同步（强制）

每次功能性变更后，**两件事必做**：

1. **同步更新 `README.md`** —— 特性 / 路线图 / 测试数 / 项目结构等若受影响，必须同步。README 是项目门面。
2. **追加 entry 到 `changelog.html`** —— 在时间线**顶部**加新版本 entry（版本号 / 日期 / 标签 / 内容列表）。changelog 是项目时间线。

> 两者缺一不可。代码变更 + README 同步 + changelog 追加 = 一次完整变更。

## 🧪 测试

- 后端：`cd backend && pytest` 必须全绿（当前 359）
- 前端：`cd frontend && npm run test` 必须全绿（当前 50）
- 变更后跑测试确认无回归
- 新功能必须加测试（单元 + 集成）

## 🔐 安全

- `backend/.env` 含 API key（`OPENAI_API_KEY` / `MIMO_API_KEY`），**绝不进 git**（`.gitignore` 已忽略）
- key 从环境变量读，不硬编码源码
- 测试用 mock，不调真实 LLM/TTS API
- push 前确认 `.env` / `transcripts/` / `.omc/` 未 staged

## 🎨 代码风格

- **后端 Python**：async/await，pydantic schema，pytest，模块化（`app/` 包）
- **前端 JS**：`React.createElement` + `var`（**无 JSX / const / let**，node v16 + vite 4 兼容）
- 匹配现有代码风格，不引入新范式

## 📡 协议与供应商

- **对话 LLM**：Anthropic 协议（`anthropic` SDK，`AsyncAnthropic`）。可切智谱 `/api/anthropic` / 官方 Anthropic / 兼容网关
- **TTS**：小米 MiMo（`openai` SDK，`mimo-v2.5-tts`，9 voice）
- transcript 字段名以 `backend/app/config.py` + 实现计划 §4.5 命名规范表为准

## 🔧 OMC 工作流

- **大功能**：`deep-interview`（需求澄清）→ `omc-plan --consensus`（规划）→ `team`/`ralph`（执行）→ `verify`
- **小改动**：直接 `executor` 或手动改 + 跑测试

## 📁 关键路径

- `backend/app/`：agents / dispatcher / interruption / transcript / llm / tts / main.py
- `frontend/src/`：App.jsx + DialogueStream + ProviderConfig + ConfigPanel + useWebSocket
- `docs/`：需求规格 + 实现计划（01-05，文档自洽）
- `.omc/`：OMC 工作产物（gitignored，docs/ 有副本）

## 🗺 路线图维护

- 路线图在 `README.md`（项目级）+ `changelog.html`（时间线）
- 完成的阶段标 ✅，未来畅想在 README「未来畅想」节
- docs/02 是 Phase 1 历史计划（不动），新阶段写新 docs/0N
