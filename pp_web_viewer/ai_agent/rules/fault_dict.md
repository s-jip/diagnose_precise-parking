# 全局 CSV 结果与关键字段速查

- **结果分类 (`Precise_Parking_Results`)**：
  - `Success_*`：精停成功；若用户反馈偏差，按曲线技能重点核查是否属于精停完成后的动贝或人工接管。
  - `Failure_*`：精停失败；优先结合曲线状态码与日志中的 `cloud_size`、`Init Value From`、`icp_score_result`、`response_status` 定位根因。
  - `None_PP_Reason--*`（如 `wrong_container_request`、`NEW_DESTINATION` 等）：多为调度、状态机、任务请求或箱型条件未满足导致的退出/重置，优先查日志 `reset_reason`、`enable`、`arrival` 及 `lane/qcid/reqid`。
- **补偿关键时刻 (`disable_flag=1`)**：首次出现 `disable_flag=1` 时记录停稳补偿参数（`x` 单位 cm，`yaw` 单位 deg），用于辅助判断实测偏差与提醒人工核对点云补偿。