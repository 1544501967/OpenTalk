# OpenTalk TTS 语音合成（下载 MVP）— 实现计划

**Source spec:** `04-TTS-需求规格.md`（Ambiguity 18%, PASSED）
**Plan generated:** 2026-07-22
**Scope:** brownfield，新增 `backend/app/tts/` + `POST /api/tts/{session_id}` + 前端「合成语音」按钮
**Complexity:** MEDIUM（4 个新模块 + 1 条新路由 + 1 个前端按钮 + 系统依赖 ffmpeg）

---

## 1. Context / 需求摘要

OpenTalk 已完成 Phase 1-3：双 agent 文字对话、transcript 导出（`{session_id}.json`）、4 个 persona 模板（`host_guest` / `debate` / `teacher_student` / `casual_chat`）、前端 ConfigPanel + WebSocket 会话流。

本次新增 **TTS 下载 MVP**：会话结束后，前端「合成语音」按钮 → 后端读取 transcript JSON → **逐 segment** 调小米 MiMo TTS（`model=mimo-v2.5-tts`，OpenAI 兼容）→ 对每个打断点做 **pydub 重叠混音**（被打断 segment 尾部淡出 0.3-0.5s + 打断者音频切入叠加，呈现抢话感）→ 合并为完整 wav → 前端按钮下载。**实时播放明确为 Phase 2 / Non-Goal。**

### 输入数据形态（已确认，源自 `backend/app/transcript/schema.py`）
- `SessionTranscript.messages[]`：每条 `Message{speaker, role, content, segments[MsgSegment{text, order, ...}], interrupted, interrupted_after_segment}`
- `SessionTranscript.interruptions[]`：`Interruption{by, target, at_message, at_segment, reason}`
- `SessionTranscript.agents[]`：`AgentRecord{id, role, persona, stance, interrupt_tendency}`
- `SessionTranscript.template`：用于查语气预设（host_guest / debate / teacher_student / casual_chat）

### MiMo TTS API（spec 已定）
- `POST https://api.xiaomimimo.com/v1/chat/completions`
- body: `messages[{role:"user", content:"语气描述"}, {role:"assistant", content:"要合成的文本"}]` + `audio: {format: "wav", voice: "<voice_id>"}`
- model: `mimo-v2.5-tts`
- 响应: `choices[0].message.audio.data` = base64 wav
- key: `MIMO_API_KEY`（`backend/.env`，gitignored）

---

## 2. Work Objectives

1. **逐 segment 合成**：transcript 每个 `MsgSegment.text` → 一个 MiMo 调用 → base64 wav 片段。
2. **角色 + 模板可区分**：host/guest 不同 voice（前置确认 MiMo voice 列表）；4 模板各对应一个语气预设（→ MiMo user message）。
3. **打断抢话感**：`interruptions[]` 触发 pydub 重叠混音（淡出 + 叠加），听感非硬截断。
4. **一键下载**：`POST /api/tts/{session_id}` 同步合成并返回 `audio_url`，前端会话结束页按钮触发并下载完整 wav。
5. **测试覆盖**：单元（client / mapping / mixer）+ 集成（API 端到端，mock MiMo）+ 听感人工 spot-check。

---

## 3. Guardrails

### Must Have
- 所有 MiMo 调用走 `MIMO_API_KEY` 环境变量；**不得硬编码 key**（对齐 `~/.claude/rules/common/security.md`）。
- `pydub` 加入 `backend/pyproject.toml` 的 `dependencies`；README 增补 ffmpeg 系统依赖说明。
- 复用现有 transcript JSON 作为唯一输入源；**不重新设计 transcript schema**。
- 新代码全部在 `backend/app/tts/` 包内（除 `main.py` 的路由注册 + 前端按钮）。
- 复用现有 `_SESSION_ID_RE` 白名单 + `TRANSCRIPTS_DIR` 路径约定。
- 80%+ 测试覆盖（对齐 `~/.claude/rules/common/testing.md`）。

### Must NOT Have（MVP 边界）
- ❌ 实时播放 / 流式 TTS（Phase 2）
- ❌ voice 定制 UI（只用预设）
- ❌ LLM 二次生成语气（只用模板预设字符串）
- ❌ 音量/语速/音高细调参数
- ❌ mp3 编码（wav 足够；mp3 留作后续）
- ❌ 重写 transcript schema 或 persona registry

---

## 4. Module Responsibilities（`backend/app/tts/`）

| 文件 | 职责 | 关键接口 |
|------|------|---------|
| `backend/app/tts/__init__.py` | 包入口，re-export 公共接口 | `synthesize_session(...)` |
| `backend/app/tts/mimo_client.py` | MiMo TTS HTTP 客户端：单次合成、base64 解码、重试、错误归一化 | `async def synthesize_segment(text: str, voice: str, tone_prompt: str) -> bytes` |
| `backend/app/tts/voice_mapping.py` | 角色 → voice 映射；模板 → 语气预设；前置 voice 列表探测 | `VOICE_MAP`, `TONE_PRESETS`, `resolve_voice(role, template)`, `resolve_tone(template)` |
| `backend/app/tts/synthesizer.py` | 编排：读 transcript → 逐 segment 调 client → 收集 `AudioSegment` 列表（含 order/speaker/duration） | `async def synthesize_transcript(transcript: dict) -> list[SynthesizedSegment]` |
| `backend/app/tts/mixer.py` | pydub 混音：顺序拼接 + 对 `interruptions[]` 应用重叠（淡出 0.3-0.5s + 叠加）；导出 wav bytes | `def mix(segments: list, interruptions: list) -> bytes` |
| `backend/app/main.py`（修改） | 新增 `POST /api/tts/{session_id}` 路由：读 transcript → 调 `synthesize_session` → 写 `transcripts/{session_id}.tts.wav` → 返回 `audio_url` | 路由 handler |
| `frontend/src/App.jsx`（修改） | 会话结束区新增「合成语音」按钮：POST → 拿 `audio_url` → 触发下载 | `handleSynthesize()` |

**`synthesize_session(transcript_dict) -> bytes`** 是顶层管道：`synthesizer.synthesize_transcript` → `mixer.mix` → wav bytes。

---

## 5. Task Flow（分阶段，P-TTS1 → P-TTS6）

```
P-TTS1 (MiMo client + voice 确认)
   └─→ P-TTS2 (逐 segment 合成 synthesizer)
        └─→ P-TTS3 (voice/语气映射 voice_mapping)
             └─→ P-TTS4 (重叠混音 mixer + wav 合并)
                  └─→ P-TTS5 (后端路由 + 前端按钮)
                       └─→ P-TTS6 (测试 + 验证)
```

每阶段交付可独立验证的产物；P-TTS3 依赖 P-TTS1 的 voice 确认结果（fallback 决策点）。

---

## 6. Detailed TODOs（带验收标准）

### P-TTS1 — MiMo client + voice 列表确认
**文件：** `backend/app/tts/__init__.py`（空包）、`backend/app/tts/mimo_client.py`

- [ ] **T1.1** 调研确认 MiMo voice 完整列表（查 MiMo docs / `GET /v1/models` 或类似端点）。**执行前必须完成；若仅 `mimo_default` 可用 → 触发 fallback 决策（见 Open Questions Q1）**。
- [ ] **T1.2** `pip install pydub` 并加入 `backend/pyproject.toml` 的 `dependencies`；README 增补 `brew install ffmpeg` / `apt install ffmpeg` 说明。
- [ ] **T1.3** 实现 `MimoTTSClient`（httpx.AsyncClient）：
  - 单例 / 显式构造两种模式（测试可注入 `httpx.AsyncClient` mock）
  - `async def synthesize_segment(text, voice, tone_prompt) -> bytes`：构造 body → POST → 解 `choices[0].message.audio.data` → `base64.b64decode` → 返回 wav bytes
  - 重试：5xx / 网络错误重试 ≤2 次（指数退避 0.5s/1s）；4xx 不重试，抛 `MimoAuthError` / `MimoRequestError`
  - 超时：单次 30s（MiMo 文档无明确指引，保守值）
  - 日志：调用量、耗时、bytes 大小（不打 body）
- [ ] **T1.4** `MIMO_API_KEY` 从 `os.environ` 读取；缺失时 `MimoConfigError` 即时抛出（不进 if 链）。

**Acceptance Criteria:**
- ✅ 给定 mock httpx 返回固定 base64 wav，`synthesize_segment("测试", "mimo_default", "温和")` 返回非空 bytes 且前 4 字节为 RIFF 头。
- ✅ 401 抛 `MimoAuthError`；500 重试 2 次后抛 `MimoRequestError`。
- ✅ 缺 `MIMO_API_KEY` 时构造 client 立即报错。
- ✅ `test_tts_mimo_client.py` 覆盖：成功 / 401 / 500 重试 / 超时 / 空 key，≥5 个测试用例。

---

### P-TTS2 — 逐 segment 合成（synthesizer 编排）
**文件：** `backend/app/tts/synthesizer.py`

- [ ] **T2.1** 定义 `@dataclass SynthesizedSegment`：`{order: int, speaker: str, role: str, audio: bytes, duration_ms: int, source_segment_text: str}`。
- [ ] **T2.2** 实现 `async def synthesize_transcript(transcript: dict, client: MimoTTSClient, voice_map: dict, tone_map: dict) -> list[SynthesizedSegment]`：
  - 遍历 `transcript["messages"]`，对每条 `msg`：
    - 取 `role` / `speaker` → `voice = voice_map[role]`（P-TTS3 提供）
    - 对每个 `seg in msg["segments"]`：`tone = tone_map[template]` → `client.synthesize_segment(seg["text"], voice, tone)` → 包装为 `SynthesizedSegment`
    - `duration_ms` 用 `pydub.AudioSegment.from_wav(BytesIO(audio)).duration_seconds * 1000` 现算
  - **并发策略（默认串行）**：MiMo 计费 + 速率限制未知，默认 `for` 串行；预留 `concurrency_limit` 参数（P-TTS6 性能验证后可调）。
  - 错误隔离：单 segment 失败不崩全流程 → 记录到 `SynthesisReport.errors[]`，该 segment 用静音占位（duration_ms = 文本字数 × 200ms 估算）以保证后续混音时间轴不塌。
- [ ] **T2.3** 返回 `SynthesisReport{segments, errors, total_duration_ms, total_segments, fallback_count}`。

**Acceptance Criteria:**
- ✅ 给定 2 个 message 各 2 个 segment 的 transcript dict + mock client（返回固定 wav），输出 4 个 `SynthesizedSegment`，order 单调递增。
- ✅ mock client 对第 2 个 segment 抛错 → `SynthesisReport.errors` 非空、该 segment 用静音占位、其他 segment 不受影响。
- ✅ `duration_ms` 与 pydub 实测一致（±50ms）。
- ✅ `test_tts_synthesizer.py` ≥4 个测试用例（happy / 单点失败 / 空 transcript / 全失败）。

---

### P-TTS3 — Voice / 语气映射
**文件：** `backend/app/tts/voice_mapping.py`

- [ ] **T3.1** 实现 `TONE_PRESETS: dict[str, str]`（模板 id → MiMo user message 语气描述）：
  ```
  host_guest:      "温和、专业的访谈语气，节奏平稳"
  debate:          "激烈交锋的辩论语气，语速较快、强调重音"
  teacher_student: "稳重清晰的讲解语气，慢速、咬字清楚"
  casual_chat:     "轻松随意的闲聊语气，自然口语化"
  ```
- [ ] **T3.2** 实现 `VOICE_MAP`：依据 **P-TTS1.1 的 voice 确认结果**：
  - **Case A（≥2 voice 可用）**：例如 `{host: "mimo_default", guest: "mimo_xxx"}`（具体 id 以 MiMo 文档为准）。
  - **Case B（仅 mimo_default）**：fallback 为同 voice + 语气微调（guest 的 user message 追加"音调略高"等修饰），并在 `voice_mapping.py` 顶部 docstring 显式标注降级。
- [ ] **T3.3** `resolve_voice(role: str, template: str) -> str` 与 `resolve_tone(template: str) -> str`：纯函数，未知名抛 `ValueError`（与 persona registry 一致）。

**Acceptance Criteria:**
- ✅ 4 个已知模板调用 `resolve_tone` 各返回非空字符串。
- ✅ 未知模板 `resolve_tone("foo")` 抛 `ValueError`。
- ✅ Case B fallback 在模块 docstring 顶部明示；测试用 `@pytest.mark.parametrize` 覆盖 4 模板的 `resolve_voice`。
- ✅ `test_tts_voice_mapping.py` ≥5 个测试用例。

---

### P-TTS4 — 重叠混音（pydub mixer）+ wav 合并
**文件：** `backend/app/tts/mixer.py`

- [ ] **T4.1** 实现 `def mix(report: SynthesisReport, interruptions: list[dict]) -> bytes`：
  - 第一步：把所有 `SynthesizedSegment.audio` 转 `pydub.AudioSegment`，按 `order` 顺序串行 `overlay` 到一条空 base track。
  - 第二步：对每个 `interruption`：
    - 定位 `target`（被打断者）的最后一个已合成 segment 与 `by`（打断者）的下一个 segment。
    - 把 `target` 那一段尾部 `fade_out(300~500ms)`（随机或固定 400ms）。
    - 把 `by` 的音频 `overlay` 到 `target` 尾部 fade 期间（呈现抢话叠加）。
  - 第三步：`base.export(out, format="wav")` → bytes。
- [ ] **T4.2** 防御性约束：
  - 若 `interruption.at_segment` 越界 → 日志 warning + 跳过该打断（不崩）。
  - 若 fade 时长 > segment 时长 → clamp 到 segment 时长的一半。
  - 总时长上限保护：> 30 分钟只合成前 N segment 并在报告标记 truncated（防长会话爆内存）。
- [ ] **T4.3** 不依赖 `ffmpeg` CLI 直接调用；只用 `pydub` API（pydub 内部仍需 ffmpeg，已在 P-TTS1.2 声明系统依赖）。

**Acceptance Criteria:**
- ✅ 给定 3 个无打断 segment，输出 wav duration ≈ 三段之和（±100ms）。
- ✅ 给定 1 个打断（`target=A seg#2, by=B seg#3`），输出 wav duration **小于** 无重叠版本（证明发生了叠加，而非纯拼接）。
- ✅ 越界 `at_segment` 不抛异常，只记 warning。
- ✅ 输出 bytes 前导为 `RIFF....WAVEfmt` 头。
- ✅ `test_tts_mixer.py` ≥5 个测试用例（纯拼接 / 单打断 / 多打断 / 越界 / 长会话截断）。

---

### P-TTS5 — 后端路由 + 前端按钮
**文件：** `backend/app/main.py`（修改）、`frontend/src/App.jsx`（修改）

- [ ] **T5.1** 在 `main.py` 注册 `POST /api/tts/{session_id}`：
  - 校验 `session_id` 命中 `_SESSION_ID_RE`（复用现有白名单）。
  - 读 `TRANSCRIPTS_DIR / f"{session_id}.json"`（404 if missing）。
  - 构造 `MimoTTSClient`（每次请求新建，避免长生命周期持有 httpx 连接；或用 FastAPI `Depends`）。
  - 调 `synthesize_session(transcript_dict) -> wav_bytes`（synthesizer + mixer 管道）。
  - 写 `TRANSCRIPTS_DIR / f"{session_id}.tts.wav"`。
  - 返回 `{"audio_url": f"/api/tts/{session_id}/download", "duration_ms": ..., "fallback_count": ...}`。
- [ ] **T5.2** 新增 `GET /api/tts/{session_id}/download`：返回 `FileResponse(path, media_type="audio/wav")`，复用 session_id 白名单。
- [ ] **T5.3** 错误语义：
  - `MimoAuthError` → 502 + `{"detail": "MiMo auth failed"}`
  - `MimoRequestError` → 502 + `{"detail": "MiMo upstream error"}`
  - 其他 → 500。
  - 路由用 `async def`，synthesizer 内部已是 async。
- [ ] **T5.4** 前端 `App.jsx` 会话结束区（`transcriptUrl` 那一段附近）新增「合成语音」按钮：
  - 仅在 `sessionEnded` 真值时渲染。
  - 点击 → `fetch('/api/tts/' + sessionId, {method:'POST'})` → 拿 `audio_url` → 用 hidden `<a download>` 触发下载。
  - 进行中状态：按钮 disabled + 显示「合成中…」（合成可能耗时数十秒，必须给反馈）。
  - 失败：alert / 状态条提示错误。
  - 复用现有 `React.createElement` 风格（项目无 JSX 编译、无 TypeScript）。

**Acceptance Criteria:**
- ✅ `POST /api/tts/unknown_id` → 404。
- ✅ `POST /api/tts/<valid>` 配合 mock client → 返回 `audio_url` 非空；`GET` 该 url 返回 200 + `Content-Type: audio/wav`。
- ✅ 前端按钮仅在 `sessionEnded` 时出现；点击后 disabled 至少 1 帧；成功触发下载。
- ✅ `test_tts_api.py`（httpx + mock client monkeypatch）覆盖 4 个分支：成功 / 404 / 502 auth / 500。
- ✅ `App.test.jsx` 新增 ≥2 个测试（按钮在 ended 时渲染 / 点击触发 fetch）。

---

### P-TTS6 — 测试 + 验证
**文件：** `backend/tests/test_tts_*.py`、`frontend/src/App.test.jsx`（扩充）

- [ ] **T6.1** 后端单元测试：
  - `test_tts_mimo_client.py`（P-TTS1）
  - `test_tts_synthesizer.py`（P-TTS2）
  - `test_tts_voice_mapping.py`（P-TTS3）
  - `test_tts_mixer.py`（P-TTS4）
- [ ] **T6.2** 后端集成测试：`test_tts_api.py`（P-TTS5）— httpx + `monkeypatch` 替换 `MimoTTSClient`。
- [ ] **T6.3** 听感人工 spot-check（非自动化）：
  - 用 4 模板各跑一次短会话（max_turns=4），合成后听一遍，确认：
    - 角色 voice 可区分（Case A）或语气可区分（Case B fallback）
    - 打断处有抢话感（不是硬切）
    - 听感连贯，非机械拼接
  - 把听感结论记到 `.omc/plans/open-questions.md`（供验收 AC4）。
- [ ] **T6.4** `cd backend && pytest` 全绿；`cd frontend && npm test` 全绿。
- [ ] **T6.5** 验证 `MIMO_API_KEY` 不出现在任何提交的源文件 / 测试 fixture / 日志中（grep 自检，对齐 security 规则）。

**Acceptance Criteria (Spec AC 映射):**
- ✅ **AC1**（4 模板都能合成）：P-TTS3 参数化测试 + T6.3 听感检查覆盖 4 模板。
- ✅ **AC2**（打断重叠）：P-TTS4 mixer 测试断言"打断时总时长 < 无打断总时长"。
- ✅ **AC3**（前端按钮 + 下载）：P-TTS5.4 前端测试 + 端到端手测。
- ✅ **AC4**（听感连贯）：T6.3 人工听感记录（主观项，用结构化 checklist 存档）。

---

## 7. Risks & Mitigations

| 风险 | 概率 | 影响 | 缓解 |
|------|------|------|------|
| **MiMo voice 仅 `mimo_default`** | 高（文档只展示一个） | AC1「不同 voice」无法满足 | P-TTS1.1 前置确认；fallback 同 voice + 语气区分（已在 voice_mapping 设计 Case B）；更新 spec 标注 |
| **MiMo 速率限制未知 / 高并发被拒** | 中 | 长会话合成失败 | 默认串行合成；预留 `concurrency_limit`；单点失败用静音占位不崩 |
| **base64 wav 体积大（单段 ~100-500KB）** | 中 | 长会话（30+ 段）内存峰值高 | mixer 流式拼接（pydub 支持）；30 分钟总时长截断保护 |
| **pydub 缺 ffmpeg 运行时崩溃** | 中 | 部署环境混音失败 | README 显式说明 + 启动期 `shutil.which("ffmpeg")` 探测，缺失时 `MixerConfigError` 早失败 |
| **打断淡出/对齐精度差（抢话感不自然）** | 中 | AC2 / AC4 不达标 | fade 时长可调（300-500ms）；`at_segment` 越界防御；T6.3 人工调参记录 |
| **长会话合成耗时（30 段 × ~2s/段 = 60s+）** | 高 | 前端按钮等待体验差 | 前端 disabled + "合成中…" 反馈（P-TTS5.4 已设计）；后续可改 async job（Phase 2）|
| **MiMo 返回非 wav / base64 损坏** | 低 | decoder 崩 | 客户端校验前 4 字节 RIFF 头，失败重试一次再抛 `MimoResponseError` |
| **API key 泄漏到日志 / fixture** | 低 | 安全风险 | client 只 log bytes 大小不 log body；测试用 fake key；T6.5 grep 自检 |

---

## 8. Verification Steps

1. `cd backend && pip install -e ".[dev]" && pip install pydub`（pydub 加入 pyproject.toml）
2. `brew install ffmpeg`（mac）/ `apt install ffmpeg`（linux）
3. `cd backend && pytest tests/test_tts_*.py -v` 全绿
4. `cd backend && pytest` 全套不回归
5. `cd frontend && npm test` 全绿
6. 手测：启动 backend + frontend，跑一次 host_guest 会话 → 点「合成语音」→ 听 wav（验证 AC2/AC4）
7. 对 4 模板各跑一次（验证 AC1），结果记入 `.omc/plans/open-questions.md`
8. `grep -rE "MIMO_API_KEY=" backend/ --include="*.py"` 应只命中读取 env 的那一行；`grep -rE "sk-[a-zA-Z0-9]{20}" backend/` 应无命中

---

## 9. RALPLAN-DR Summary（SHORT 模式）

### Principles（5）
1. **输入单一源**：transcript JSON 是唯一真相，TTS 只读不改。
2. **MVP 边界严守**：下载优先，实时播放明确 Phase 2，不做 voice UI / 音调参数。
3. **失败不爆炸**：单 segment 失败用静音占位，interruption 越界跳过，总时长截断保护。
4. **依赖最小化**：只引入 `pydub`；ffmpeg 是 pydub 的运行时要求而非直接调用。
5. **可测可证**：每个模块独立可测，AC 与测试用例显式映射。

### Decision Drivers（Top 3）
1. **MiMo API 形态已固定**（OpenAI 兼容 chat/completions + `audio.format=wav`）：决定 client 接口与重试策略。
2. **transcript 已含 `interruptions[]` 与 segment order**：决定 mixer 可在 segment 边界做重叠而无需重新对齐时间轴。
3. **现有项目栈（FastAPI + python-dotenv + httpx 测试 + React.createElement 无 JSX）**：决定后端用 `httpx.AsyncClient`、测试用 httpx + monkeypatch、前端不能用 TS interface。

### Viable Options（≥2，bounded pros/cons）

#### Decision A：混音库 — **pydub** vs ffmpeg-direct
| 选项 | Pros | Cons |
|------|------|------|
| **pydub（chosen）** | Python API 友好；`overlay`/`fade_out` 一行搞定抢话感；spec 已指定 | 仍需 ffmpeg 系统依赖；长音频内存占用 |
| ffmpeg-direct（subprocess） | 无 Python 中间层；流式处理省内存 | 参数调优痛苦（`adelay`/`amix` 滤镜复杂）；测试难；与现有 Python 栈割裂 |

**Decision: pydub。** Driver #2 + #3（spec 指定 + 项目 Python 栈一致）。

#### Decision B：合成并发 — **串行** vs **并发（asyncio.gather）**
| 选项 | Pros | Cons |
|------|------|------|
| **串行（chosen default）** | MiMo 计费/速率未知时最安全；错误隔离简单；可预测 | 长会话耗时高（30 段 × 2s = 60s+） |
| 并发 gather | 速度快 3-5x | 速率限制风险；计费峰值；并发失败处理复杂 |

**Decision: 串行 + 预留 `concurrency_limit` 参数。** Driver #1（MiMo 限制未知），T6.3 后可调。

#### Decision C：voice 映射 — **硬编码常量** vs **模板配置注入**
| 选项 | Pros | Cons |
|------|------|------|
| **硬编码 voice_mapping.py（chosen）** | 简单；MVP 够用；测试容易 | 加 voice 要改代码 |
| 模板配置注入（persona 模块声明 voice） | 灵活；扩展性好 | 4 个 persona 模块都要改；过度设计 MVP |

**Decision: 硬编码。** Driver #2（MVP 不做 voice UI）+ Over-design avoidance。

### ADR（Architecture Decision Record）

- **Decision**：TTS 下载 MVP 采用 `backend/app/tts/` 包（4 模块）+ `POST /api/tts/{session_id}` 路由 + 前端按钮，逐 segment 调 MiMo + pydub 重叠混音 + wav 下载。
- **Drivers**：(1) MiMo OpenAI 兼容 API；(2) transcript 已含 interruptions；(3) FastAPI + React.createElement 现有栈。
- **Alternatives considered**：
  - ffmpeg-direct subprocess 混音（否决：测试难、滤镜复杂）
  - 并发合成（暂缓：速率未知，串行更稳）
  - voice 注入 persona 模块（否决：过度设计）
  - 实时播放路径（明确 Phase 2 / Non-Goal）
- **Why chosen**：最小化新增依赖（仅 pydub）；复用现有 transcript + .env + 测试栈；每模块可独立测试；fallback 路径（Case B voice）已设计。
- **Consequences**：
  - 正面：4 周期内可交付可听 MVP；不触碰已稳定的对话 / transcript 逻辑。
  - 负面：长会话合成慢（60s+），需前端"合成中"反馈；voice 可能 fallback（待 P-TTS1.1 确认）。
- **Follow-ups**：
  - P-TTS1.1 确认 voice 列表 → 决定 Case A/B
  - Phase 2：async job + 实时播放 + 流式重叠硬切换
  - 性能数据收集后决定是否启用 `concurrency_limit`

---

## 10. 阶段交付里程碑

| 阶段 | 交付物 | 可验证产物 |
|------|--------|-----------|
| P-TTS1 | `mimo_client.py` + voice 确认报告 | `test_tts_mimo_client.py` 全绿；voice 决策记入 open-questions.md |
| P-TTS2 | `synthesizer.py` | `test_tts_synthesizer.py` 全绿 |
| P-TTS3 | `voice_mapping.py`（含 fallback） | `test_tts_voice_mapping.py` 全绿 |
| P-TTS4 | `mixer.py` | `test_tts_mixer.py` 全绿；wav 听感抽查 |
| P-TTS5 | 路由 + 前端按钮 | `test_tts_api.py` + `App.test.jsx` 全绿 |
| P-TTS6 | 全套测试 + 听感验证 | 4 模板手测听感记录；全套 pytest/npm test 绿 |

---

## 11. 与 spec AC 的映射（可测试性自检）

| AC | 测试位置 | 自动化 | 备注 |
|----|---------|--------|------|
| AC1（4 模板合成） | test_tts_voice_mapping.py + T6.3 | 部分 | 4 模板各合成一段 |
| AC2（打断重叠） | test_tts_mixer.py 断言时长收缩 | 自动 | "重叠 < 拼接" |
| AC3（按钮 + 下载） | test_tts_api.py + App.test.jsx | 自动 | 端到端 fetch |
| AC4（听感连贯） | T6.3 人工 checklist | 人工 | 主观项结构化存档 |

自动化覆盖率 ≥ 90%（仅 AC4 听感主观项需人工）。

---

## 12. Revision 2（re-review 补丁，基于 Architect + Critic 反馈）

> 2026-07-22：Architect=APPROVED WITH CONCERNS、Critic=REVISE。本章节是对原文的**修订/补充**，executor 以本章节为准；与原文相冲突处（T1.2 / T4.1 / T5 / 验证步骤 / §9 / §11）以本章节覆盖。

### R1. [Critical] httpx 提为主依赖（阻塞部署）
- **T1.2 修订**：`httpx>=0.27` 加入 `backend/pyproject.toml` 的 `dependencies`（与 pydub 一起），**不只是 dev extras**。现状 httpx 仅在 `[project.optional-dependencies].dev`，`pip install -e .`（无 [dev]）部署 → `import httpx` 即 `ImportError`。
- **验证步骤 1 修订**：`cd backend && pip install -e .`（**不带 [dev]**），专门暴露运行时依赖问题；原 `pip install -e ".[dev]"` 会掩盖。
- **Driver #3 修订**：删"httpx 测试栈"措辞（混淆 dev 与 runtime 依赖）。
- **注**：若 R3 spike 决定用 openai SDK 替代 raw httpx，则 httpx 不必提主依赖（被 SDK 取代）。

### R2. [Major] 异步 job（Decision E，替代同步 POST）
- **T5 修订**：`POST /api/tts/{session_id}` 改为**异步 job**：
  - POST 立即返回 `{job_id}`（202 Accepted），后台 `asyncio.create_task` 跑串行合成 + mix。
  - 复用 `_SESSION_REGISTRY`（`main.py:156`）模式 → `_TTS_JOBS: dict[job_id, TTSJobState]`（status: pending/done/failed + audio_url + warnings + fallback_count）。
  - 新增 `GET /api/tts/jobs/{job_id}`：前端轮询拿 status + audio_url（done 后下载）。
  - mixer 的 CPU 密集工作（pydub overlay/fade/export）用 `asyncio.to_thread(mix, ...)` 包裹，不阻塞事件循环；T2.2 的 pydub `from_wav` 解码同理用 `to_thread` 或推迟到 mixer。
- **ADR 理由**：同步 POST 60s+ 合成 → 反向代理（nginx 默认 60s）502 + pydub CPU 阻塞事件循环（/health 等被饿死）。异步 job 解决两者，复用现有 registry 模式成本 < 50 行。
- **前端 T5.4 修订**：POST 拿 job_id → 每 2s 轮询 `GET /api/tts/jobs/{job_id}` → done 拿 audio_url 下载；pending 显示"合成中…"。多 ~30 行（createElement 风格）。
- **原"每次请求新建 client"（T5.1）修订**：改回单例（对齐 `app/llm/client.py:89` 的 `get_client()` 模式 + `reset_client_cache()` 钩子），复用连接池。

**Executor 实现注意（Architect 次生 concern，Critic 合并改进）**：
1. **task 强引用**：`asyncio.create_task(...)` 返回的 task 必须存入 `TTSJobState.task` 字段持有强引用，否则被 GC 中途回收（asyncio 经典陷阱）。参考 `main.py:962` `_SessionState.sender_task` 模式。
2. **job 清理**：`_TTS_JOBS` 需配 TTL（done/failed 后保留 ~10 min 供前端拉取，之后 evict）或 LRU cap（max ~100），防长跑实例内存泄漏。
3. **单进程约束继承**：`_TTS_JOBS` 与 `_SESSION_REGISTRY` 一样仅适用 single-process uvicorn（`main.py:118-119` 已声明 multi-worker out of scope per P3.3）；多 worker 需 Redis，属 Phase 2。

### R7. [预存 bug，非本 plan 引入] anthropic SDK 依赖未声明
`backend/app/llm/client.py:27` `import anthropic`，但 `backend/pyproject.toml` 的 `dependencies` 未声明（只有 `openai>=1.30`）。这是之前 "switch to Anthropic protocol" 改造的遗漏（pip install 装了但没进 pyproject）。**执行 TTS 时一并修**：`anthropic>=0.40` 加入 `dependencies`（和 R1 的 httpx/pydub 一起），否则 `pip install -e .` 部署缺 anthropic → LLM client 崩。

### R3. [Major] openai SDK vs raw httpx（Decision D，P-TTS1 spike）
- **加 RALPLAN Decision D**：`openai>=1.30` 已声明主依赖（`pyproject.toml:13`），MiMo 是 OpenAI 兼容，`openai.AsyncOpenAI().chat.completions.create(audio={...})` 可能原生处理 `audio` 字段。
- **T1.1 修订（spike）**：优先验证 openai SDK 能否往返 `audio={format:wav, voice}` 调 MiMo。
  - **若能** → 用 SDK（省 raw httpx 依赖 + 手写重试/错误归一化，T1.3 大幅简化，R1 的 httpx 主依赖不再需要）。
  - **若不能** → 在 ADR 记录原因，用 raw httpx（R1 生效）。
- 这决定 R1（httpx 是否真需要）。

### R4. [Major] AC1 / Case B（spec 已同步）
- spec AC1 已改为 Case A/B 分支（见 spec）。
- **§11 AC1 映射修订**：Case A → `test_tts_voice_mapping.py` 断言 host/guest 不同 voice；Case B → 断言同 voice + 不同 tone，模块 docstring 标注降级。

### R5. [Major] AC2 / segment 边界 overlap（spec + T4.1 已同步）
- spec AC2 已改为"segment 边界 overlap"（见 spec）。
- **T4.1 修订**：删"被打断 segment 尾部淡出"措辞（`dropped_tail` 在生产视图被 `exporter._DEBUG_ONLY_MESSAGE_FIELDS` 剥离，mixer 看不到）。改为"target 最后已提交 segment 与 by 首个 segment 的**消息边界**做 fade_out + overlay"。可选：mixer 读 `.debug.json`（dropped_tail 存在，OPEN_TALK_DEV=1）提升精度。
- **§11 AC2 修订**：自动化验收以"重叠发生 + 总时长 < 纯拼接"为准；"抢话感自然"归 AC4 主观项。

### R6. [Major] 其他（Critic Major #5-8 + Minor）
- **T4.4（新增）**：mixer import 或 `mix()` 首调时 `shutil.which("ffmpeg")`，None → `MixerConfigError("ffmpeg not found on PATH")` 早失败（原风险表无主）。
- **T5.1**：`SynthesisReport.fallback_count / total_segments > 0.3` → job 结果加 `warnings: ["high_silence_ratio"]`，前端 T5.4 显示横幅（防 AC4 静默崩）。
- **T2.2**：`concurrency_limit: int | None = None` 加进 `synthesize_transcript` 签名（不只文档）。
- **§11**：删"自动化覆盖率 ≥ 90%"，改为"AC1/AC2/AC3 自动化；AC4 听感 + AC1 Case B 语音区分人工 spot-check"（诚实标注）。

### RALPLAN 新增 Decision D / E
- **Decision D（SDK vs httpx）**：openai SDK（chosen-if-spike-pass）省依赖/手写；raw httpx（fallback）完全可控。选 spike 结果决定。
- **Decision E（同步 POST vs 异步 job）**：异步 job（chosen）解决代理超时 + 事件循环阻塞；同步 POST（rejected）60s+ 502 风险。

### 修订 changelog
基于 Architect（APPROVED WITH CONCERNS）+ Critic（REVISE）反馈：httpx 主依赖（R1）、异步 job（R2）、openai SDK spike（R3）、AC1 Case B（R4）、AC2 segment 边界（R5）、ffmpeg/静音/concurrency/诚实覆盖率（R6）。
