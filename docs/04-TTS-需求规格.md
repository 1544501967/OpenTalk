# Deep Interview Spec: OpenTalk TTS 语音合成（小米 MiMo）

## Metadata
- Interview ID: opentalk-tts-20260722
- Rounds: 9（+ Round 0 拓扑确认）
- Final Ambiguity Score: 18%
- Type: brownfield
- Generated: 2026-07-22
- Threshold: 0.2
- Threshold Source: default
- Status: PASSED

---

## Clarity Breakdown
| Dimension | Score | Weight | Weighted |
|-----------|-------|--------|----------|
| Goal Clarity | 0.92 | 0.35 | 0.322 |
| Constraint Clarity | 0.75 | 0.25 | 0.188 |
| Success Criteria | 0.80 | 0.25 | 0.200 |
| Context Clarity | 0.75 | 0.15 | 0.113 |
| **Total Clarity** | | | **0.823** |
| **Ambiguity** | | | **0.178 (18%)** |

---

## Topology
| Component | Status | Description |
|-----------|--------|-------------|
| TTS 合成核心 | active | 调小米 MiMo TTS，transcript 每段文字 → 音频片段 |
| 角色音色语气 | active | host/guest 不同 voice + 模板预设语气 |
| 打断语音呈现 | active | 下载版重叠混音（抢话感）；实时硬切换（Phase 2） |
| 音频合并输出 | active | 逐句片段 + 重叠 → 完整 wav，前端按钮下载 |

---

## Goal
给 OpenTalk 加 **TTS 语音合成（MVP = 下载版）**：会话结束后，前端点「合成语音」按钮 → 后端**逐 segment** 调小米 MiMo TTS 合成（两个 agent **不同 voice** + **模板预设语气**）→ 对打断点做**重叠混音**（被打断者淡出 + 打断者切入叠加，呈现抢话感）→ 合并成完整对话音频文件供下载，听感像两人真实对话。**实时播放**（边对话边出声）作为 Phase 2。

---

## Constraints
- **MiMo TTS API**（OpenAI 兼容）：`POST https://api.xiaomimimo.com/v1/chat/completions`，`model=mimo-v2.5-tts`，body = `messages[{role:user, content:语气描述}, {role:assistant, content:要合成的文本}]` + `audio{format:wav, voice}`，响应 `choices[0].message.audio.data` = base64 音频。
- **key**：`MIMO_API_KEY` 走 `backend/.env`（gitignored），不进源码。
- **合成单位**：逐 segment（每句一个音频片段），才能在句边界做淡出/重叠。
- **角色 voice**：host/guest **不同 voice**（执行时确认 MiMo voice 完整列表；若只有 `mimo_default` 则 fallback 同 voice + 语气区分，并在 spec 标注）。
- **语气来源**：**模板预设**（host_guest=温和访谈 / debate=激烈交锋 / teacher_student=稳重 / casual_chat=轻松），作为 MiMo 的 user message。
- **打断呈现（下载版）**：**重叠混音**——被打断 segment 尾部淡出 0.3–0.5s，打断者音频切入并与淡出尾叠加（抢话感）。库：`pydub`（需 ffmpeg）。
- **输出格式**：wav（MiMo 默认，无损）；mp3 作为可选后续。
- **交付**：后端 `POST /api/tts/{session_id}` 触发合成、返回 `audio_url`；前端会话结束页加「合成语音」按钮 → 下载。

---

## Non-Goals（MVP 明确不做）
- ❌ **实时播放**（边对话边出声）—— Phase 2
- ❌ **实时重叠混音**（实时路径用硬切换）—— Phase 2
- ❌ voice 定制 UI（用预设，不做面板）
- ❌ LLM 二次生成语气（用模板预设）
- ❌ 音量/语速/音高细调参数

---

## Acceptance Criteria
- [ ] **AC1** 4 个模板（host_guest / debate / teacher_student / casual_chat）都能合成语音，各用预设语气；voice 按 P-TTS1.1 确认结果分两种：**Case A**（MiMo 多 voice）host/guest 用不同 voice；**Case B**（MiMo 仅 mimo_default）降级为同 voice + 语气区分（本 spec 显式标注降级，Case B 下 AC1 以"同 voice+语气区分"验收）
- [ ] **AC2** transcript 打断点在音频表现为 **segment 边界的轻微重叠**（被打断方尾部 segment 淡出 + 打断方切入叠加），非硬截断。**约束**：因 transcript 无片段级时间戳、dropped_tail 不持久化于生产视图，淡出粒度=整段尾部 segment（非打断点子片段精度）；"抢话感"为听感目标，自动化验收以"重叠发生且总时长 < 纯拼接"为准
- [ ] **AC3** 前端会话结束页有「合成语音」按钮，点击后后端合成、前端下载完整对话音频
- [ ] **AC4** 合成音频听感连贯、像两人真实对话（角色可区分、节奏自然），非机械拼接

---

## Assumptions Exposed & Resolved
| Assumption | Challenge | Resolution |
|------------|-----------|------------|
| 批量（会话后）够用 | Round 4 Contrarian | 改为「两者都要」，但 MVP 先做下载，实时 Phase 2 |
| 实时 + 下载一起做 | Round 6 Simplifier | 先下载 MVP 跑通，实时后加 |
| 实时也要重叠 | 实时/下载张力 | 实时硬切换 + 下载重叠（平衡流畅与精致）|
| 语气靠 persona 自动生成 | Round 8 | 改用模板预设语气（简单可控，对齐模板库）|

---

## Technical Context (Brownfield)
- 消费 `transcript JSON`：`messages[speaker,role,content,segments]`、`interruptions[by,target,at_segment]`、`agents[role]`。
- 复用 4 模板库（`backend/app/agents/personas/`）+ 现有前端 + `.env`/ProviderConfig 模式。
- 新增：`backend/app/tts/`（MiMo client + 合成 + 混音 + 导出）+ `POST /api/tts/{session_id}` + 前端按钮。
- 依赖：`pydub`（混音）+ ffmpeg。

---

## Ontology (Key Entities)
| Entity | Type | Fields | Relationships |
|--------|------|--------|---------------|
| Transcript | 核心域 | messages, interruptions, agents | TTS 的输入 |
| AudioSegment | 核心域 | audio_bytes, speaker, order, duration | 一句的语音；合成自 transcript segment |
| Voice | 支撑 | id, label | host/guest 不同 voice |
| Interruption | 核心域 | by, target, at_segment | 触发重叠混音 |
| MixTimeline | 支撑 | segments, overlaps, durations | 合并音频的时间轴 |
| AudioStream | 支撑（Phase 2）| stream chunks | 实时播放（MVP 不做）|

---

## Interview Transcript
<details>
<summary>Full Q&A (9 rounds + Round 0)</summary>

- **R0** 拓扑：4 组件（合成/音色语气/打断呈现/输出）→ 都保留
- **R1** 触发形态 → 批量（会话后）
- **R2** 打断听感 → 轻微重叠（抢话感）
- **R3** 角色区分 → 不同 voice
- **R4** 🔄Contrarian 批量 vs 实时 → 两者都要
- **R5** 实时/下载重叠协调 → 实时硬切换 + 下载重叠
- **R6** ✂️Simplifier MVP 范围 → 先下载 MVP
- **R7** 交付形态 → 后端 API + 前端按钮
- **R8** 语气来源 → 模板预设语气
- **R9** 验收（多选）→ 4 模板都能合成 / 听感像真人 / 前端按钮下载 / 打断重叠

</details>

---

## 执行前需确认
- **MiMo voice 完整列表**：文档只展示 `mimo_default`，执行时查 MiMo docs/API 确认有哪些 voice（host/guest 不同声音）。若仅一个 voice，AC1 的"不同 voice"降级为"同 voice + 语气区分"。

## 下一步
本 spec 已通过歧义门控（18% ≤ 20%）。状态：pending approval。
