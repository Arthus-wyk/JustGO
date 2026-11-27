# Travel Planner Offline Replay & Automated Evaluation (`evals`)

本模块提供离线替身回放（VCR Stub/Mock）、任意阶段切点替换（Cut-Point Replay）与三层自动化评测对比（Auto Eval & Diff），在不连外网、不连 MySQL、零 Token / 地图 API 成本的前提下可复现验证规划、排程、审核与校验逻辑。

## 核心命令

```powershell
# 1. 运行全量黄金评测集（规划 + 审核）并与基线对比
uv run python -m evals eval --suite all --baseline evals/baselines/all.json --match stage_seq

# 2. 规划链路切点替换：沿用录制的 LLM 和地图返回，仅用本地新代码重跑排程与审计
uv run python -m evals eval --suite planning --from-stage schedule_agent --baseline evals/baselines/all.json

# 3. 单用例精确回放与切点调试
uv run python -m evals replay evals/cassettes/planning/hangzhou_2d_guide_normal.json --from-stage route_agent

# 4. 审核助手切点：冻结意图改写结果（post_rewrite）或仅重跑试算提交（commit_only）
uv run python -m evals replay evals/cassettes/review/review_update_budget_and_duration.json --review-cut-point commit_only

# 5. 保存新基线或对比两份评测报告
uv run python -m evals eval --suite all --match stage_seq --write-baseline evals/baselines/all.json --out-md evals/baselines/latest.md
uv run python -m evals diff evals/baselines/all.json candidate_report.json
```

## 退出码约定（可直接接入 CI）

- `0`：`UNCHANGED` 或 `IMPROVED`（全部硬规则通过，无退化）
- `2`：`REGRESSED`（存在硬规则退化、high 级审计问题增加、硬约束满足率下降或质量分/开销超出容差）
- `3`：`BLOCKED`（严格模式下磁带未命中或未找到磁带）

## 本地开发顺手录制真实磁带

启动 API / Worker 时设置环境变量，即可自动将真实交互脱敏录制为磁带（原图只保留 `image_sha256`，密钥自动脱敏）：

```powershell
$env:TRAVEL_REPLAY_RECORD_DIR = "evals/cassettes/recorded"
```
