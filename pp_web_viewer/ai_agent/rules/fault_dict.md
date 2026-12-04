# 精停指标与常见异常规则

- **精停达标阈值**：`±3cm` 判定标准；重点核对 `afterDisable match_x`、`guide_dist_afterDisable` 以及停稳前后的波动。
- **disable_flag=1 关键时刻**：系统在首次出现 `disable_flag=1` 时记录停稳补偿参数（`x` 单位 cm，`yaw` 单位 deg），核对原文日志时优先检索任务起止行号区间内的 `disable_flag`。
- **任务起止区间**：每个任务从 `task_line_num` 开始，到同文件下一个任务的 `next_task_line_num` 之前结束；排查单次任务时注意不要把其他次数的报错串行归因到当前任务。
- **常见结果分类**：
  - `Success_*`：精停成功，若用户质疑精度，重点查 `match_x` 残差、曲线抖动和点云贴合度。
  - `Failure_*`：精停失败，优先排查超时、越界、匹配跳变、前/后雷达缺失或控制超调。
  - `None_PP_Reason--*`（如 `wrong_container_request`、`NEW_DESTINATION` 等）：多为调度/状态机/任务请求或箱型条件未满足导致的退出或重置，优先核对 `reset_reason`、`container_type`、`work_status` 附近原文日志。