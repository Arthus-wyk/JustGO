# Offline Replay Evaluation Report — `UNCHANGED`

- **Generated at**: 2026-11-25T08:16:33.536762+00:00
- **Suite**: `all`
- **Cases**: 8 (Hard Gates Passed: 7/8, Avg Score: 85.16)
- **Verdicts**: IMPROVED=0, UNCHANGED=8, REGRESSED=0, BLOCKED=0

## Case Summary

| Case ID | Workflow | Verdict | Hard Gates | Score | High Issues | LLM / AMap | Travel (min) | Notes |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| `hangzhou_1d_retry_recovery` | planning | **UNCHANGED** | PASS | 95.00 | 0 | 3 / 51 | 50 | Matches baseline |
| `hangzhou_2d_guide_normal` | planning | **UNCHANGED** | PASS | 90.50 | 0 | 2 / 67 | 80 | Matches baseline |
| `hangzhou_2d_ocr_image` | planning | **UNCHANGED** | PASS | 90.50 | 0 | 2 / 67 | 80 | Matches baseline |
| `hangzhou_2d_route_degradation` | planning | **UNCHANGED** | FAIL | 40.25 | 2 | 2 / 115 | 100 | Matches baseline |
| `review_clarification_multiturn` | review | **UNCHANGED** | PASS | 90.50 | 0 | 4 / 0 | - | Matches baseline |
| `review_search_and_add_place` | review | **UNCHANGED** | PASS | 93.50 | 0 | 4 / 22 | - | Matches baseline |
| `review_stale_version_rejected` | review | **UNCHANGED** | PASS | 90.50 | 0 | 0 / 0 | - | Matches baseline |
| `review_update_budget_and_duration` | review | **UNCHANGED** | PASS | 90.50 | 0 | 3 / 0 | - | Matches baseline |

## Detailed Findings

### `hangzhou_2d_route_degradation` (UNCHANGED)
- Matches baseline
- Hard Gate FAILED `meal_rules`: meal_issues=1
