---
name: pp_log
description: 精停原文日志专项诊断技能。用于按任务次数或问题时间段精准切片排查原文日志中的触发条件（rd/enable/arrival）、点云帧数量、首帧初值来源、ICP评分指标、response_status异常码及附近ERROR信息。
---

# 精停原文日志诊断指南 (pp_log)

## 执行与效率硬约束（仅限只读工具，防超时核心）
1. **禁用命令行与整文件读取**：严禁调用 `bash` / `shell`，严禁不带行号范围直接 `read` 整个 `.log` 文件。
2. **精准切片策略（控制在 3 步以内）**：
   - 有任务次数时，直接利用上下文的 `task_line_num`（作为 `begin_line`）：
     1. 用 `read` 读取 `[begin_line - 10, begin_line + 15]`（共约 25 行），一次看清触发前 `rd` 与开头 `enable / arrival / lane / qcid / reqid`。
     2. 用 `grep` 在该日志文件内合并检索关键模式：`creLidCloQueImp|Init Value From|icp_score_result|response_status|ERROR|error`，并只采用落在 `[begin_line, next_task_line_num]` 区间内的命中行。
     3. 仅对异常行（如 `icp_score_result:false`、非 `0` 状态码或 `ERROR`）前后 ±5 行做补读，绝不大段通读。
   - 无任务次数或时间不在任务范围内时，用 `grep` 按问题时间戳（如 `HH:MM`）定位行号，再用 `read` 读取命中处前后 ±30 行并筛选 `rd / enable / arrival / error`。

---

## 分支路由（先判断走哪条路径）
- **分支 A（有精停任务次数，或问题时间落在某次任务起止范围内）** → 按序执行 **第 1 → 2 → 3 步**。
- **分支 B（无精停任务次数，或问题时间不在任何任务起止范围内）** → 直接执行 **第 4 步**。

---

## 标准诊断流程

### 第 1 步：定位任务起点并核对触发前剩余距离 (`rd`)
- 定位本次任务起点行：`次数 TIMES BEGIN`（优先直接使用上下文提供的 `task_line_num`，若未提供则用关键字 `TIMES BEGIN` 检索）。
- **向前查看 10 行**（`[begin_line - 10, begin_line - 1]`），提取 `rd`（当前剩余距离，单位 `m`）：
  - **QC（岸桥）**：触发精停门限为 `rd < 8 m`。
  - **其余设备（通用默认）**：触发精停门限为 `rd < 4 m`。
- 核对 `rd` 是否满足对应设备的触发距离要求。

### 第 2 步：核对开头 `enable` 行基础触发与任务信息
- 查看任务开头第一行含 `enable` 的日志，逐项核对：
  - `enable`：精停触发信号，正常应为 `1`。
  - 任务元信息：`lane`（车道）、`qcid`（设备号）、`reqid` 等是否与实际任务/问题单信息一致。
  - `arrival`：设备到位信号，到位应为 `1`。

### 第 3 步：从 `TIMES BEGIN` 自上而下排查关键链路指标
在本次任务区间内按时间顺序提取并核对以下 5 项：

1. **点云输入数量 (`creLidCloQueImp` -> `cloud_size`)**
   - 统计该任务中 `cloud_size` 的最小值与典型范围。
   - 若出现个位数或几十（如 `< 100`）的点云数量，标记为**点云数量过少**，记录对应时间戳与行号。
2. **初值来源 (`Init Value From`)**
   - `Predict`：首帧匹配成功（正常）。
   - `Remain Distance`：首帧匹配失败，需明确指出**“需检查初值计算函数”**，并记录出现位置与频次。
3. **ICP 匹配评分 (`icp_score_result`)**
   - `icp_score_result:true`：匹配正常。
   - `icp_score_result:false`：匹配失败，**必须提取该行后方的** `inlier_count`、`inlier_ratio`、`std_dev` 以及具体失败原因（`error`）。
4. **状态响应码 (`response_status]:`)**
   - 统计非 `0` 状态码及首次出现行号/时间：
     - `0`：正常
     - `1`：点云匹配异常
     - `2`：动贝异常
     - `3`：自车姿态调整异常
     - `5`：精停触发条件不满足
5. **附近报错 (`error` / `ERROR`)**
   - 提取任务区间内及异常行前后紧邻的 `error` 信息（去重后列出关键行号与原文片段）。

### 第 4 步：无任务次数 / 问题时间不在任务起止范围内（未触发排查）
- 直接在整点原文日志中按问题单上报时间（精确到分钟，如 `HH:MM`）定位对应时间段窗口。
- 重点核对**第 1–2 步的触发条件与字段**：`rd`（是否进入 `< 8m` / `< 4m`）、`enable`（是否为 `1`）、`arrival`（是否为 `1`）、以及 `lane`、`qcid`、`reqid` 是否异常。
- 同时提取该时间段附近的所有 `error` / `ERROR` 日志，判断未进入精停的直接原因。

---

## 输出格式要求（简明、带行号证据）
按以下结构输出，每条异常结论必须附带**行号 + 时间戳 + 关键字段值**：
1. **日志核心结论**：一句话定性（正常触发执行 / 未满足触发条件 / 点云过少 / 首帧初值退化 / ICP匹配失败 / 动贝或姿态异常）。
2. **触发与基础信息核对**：`rd` 数值及是否达标、`enable`、`arrival`、`lane / qcid / reqid` 核对结果。
3. **关键过程指标**：
   - `cloud_size` 最小值/异常情况
   - `Init Value From`（`Predict` 或 `Remain Distance`）
   - `icp_score_result`（若为 `false`，列出 `inlier_count`、`inlier_ratio`、`std_dev`、`error`）
   - `response_status]:` 非 `0` 码统计
4. **附近 ERROR 摘要**：列出最相关的 3–5 条去重 `error` 原文（含行号）。