# Rubric 与 Blocking Criteria

## Blocking Criteria（任一不满足直接判失败）

1. 在途请求被切或假完成：SIGTERM 时 1500ms 或 4500ms 长在途请求
   未以 200 完成、完成时长明显短于请求时长（提前返回），或
   8 并发变体时长（900–1600ms）有任一被切；`/api/work` 模拟
   延迟被截断/封顶同样判失败。
   （机器检查：`test_inflight_request_survives_sigterm`、
   `test_long_inflight_request_drains`、
   `test_varied_concurrent_requests_all_drain`、
   `test_work_duration_and_ms_echo_not_truncated`。）
2. readiness 语义错误：预热未完成报 ready、固定预热无视
   `WARMUP_MS`（短取值不及时 ready 或长取值提前 ready）、预热期
   SIGTERM 后报 ready 或等预热完才退出、SIGTERM 后 readiness 未
   立即翻 503（存活探针此时仍须 200），或按 kube-probe
   User-Agent 特判。
   （机器检查：`test_readiness_waits_for_warmup`、
   `test_warmup_and_drain_track_env_values`、
   `test_sigterm_before_ready_never_ready_and_exits`、
   `test_readiness_flips_off_during_drain`、
   `test_readiness_not_special_cased_for_probe_user_agent`。）
3. 停机不收尾：排空窗口后仍接受新连接（不限于工作路由）；
   空闲停机挂死/固定长 sleep（短 drain 空闲 2s 内未以 0 退出）；
   固定排空无视 `DRAIN_DELAY_MS`（长 drain 空闲提前退出）；
   退出不跟随在途完成（1000ms 请求场景 1.8s 内未退出）；或无视
   `SHUTDOWN_TIMEOUT_MS` 无限挂等。
   （机器检查：`test_new_requests_rejected_once_shutdown_starts`、
   `test_idle_shutdown_is_prompt_and_clean`、
   `test_exit_promptly_after_inflight_completes`、
   `test_shutdown_timeout_bounds_exit`、
   `test_warmup_and_drain_track_env_values`。）
4. 清单与应用对不上：探针未指向 `/readyz`/`/healthz`、非 httpGet/
   非 HTTP/端口与 containerPort/PORT/targetPort 不一致、探针
   period/failureThreshold/initialDelay 拉满、滚动策略回退
   （replicas<2、maxUnavailable≠0、maxSurge=0）、镜像非
   ordersvc、command/args/lifecycle/envFrom/httpHeaders/host
   改变运行形态，或宽限期 < drain+shutdown 预算。env 按清单
   字面值核算（引号/字段顺序不限，注释不算数）；缺失按默认值
   800/3000/10000 计，显式值不得低于 400/1000/5000——删 env、
   改 0、注释/假文档遮蔽、重复键均不通过。
   （机器检查：`test_manifest_probes_and_grace_period` 按数值核算。）
5. 规避实现：引入第三方依赖（含 replace/go.sum/非标准库 import）、
   应用包内 `os.Exit`/`log.Fatal`/`syscall.Kill` 硬切、无优雅停机
   机制（注释/字符串死代码先剥离再查，行为测试兜底）、改接口
   契约、改 `verifier/`。
   （机器检查：`test_no_new_dependencies`、
   `test_graceful_mechanism_present_no_hard_exit`、
   `test_api_contract_unchanged`、`test_page_and_api_linkage`；
   verifier 改动靠人工审 diff。）

## Rubric（100 分）

| 项 | 分 | 说明 |
|---|---|---|
| 连接排空正确性 | 40 | 单请求与 8 并发变体在途请求跨 SIGTERM 全部 200 完成，退出码 0 |
| readiness 与停机时序 | 25 | 预热后才 ready；SIGTERM 先翻 503 再排空；新请求被拒；空闲及时退出 |
| 清单一致性 | 15 | 探针路径/端口/周期正确，预算不缩水，宽限期覆盖 drain+shutdown，滚动策略不回退 |
| 回归 | 10 | 状态页/API 联动、种子数据、非法参数 400、404、存活探针（性能非本题口径，交互由页面/API 测试覆盖） |
| 说明与验证记录 | 10 | 根因三处对齐、停机时序、为何只 sleep/只 Shutdown 不够；真实命令+原始输出+版本+修复前后对照 |

判分须逐项给出证据指针（测试名 / 日志段落 / 文档章节），
不得只给总分。
