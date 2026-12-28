# B5 部署排障 · Go 微服务滚动更新请求中断

## 背景

订单微服务 `ordersvc`（状态页 `GET /` 经 JS 调用 `/api/work` 与
`/readyz`，业务数据见 `/api/items`）部署在 Kubernetes 上，3 副本滚动
更新（`maxUnavailable: 0`）。每次发版都有在途请求被切断，客户端报
连接重置；新 Pod 一起来就接流量，但下游连接池还没热好，头几秒错误率
飙高。运维排障结论：不是容量问题，是**停机路径与探针配置**三处对不上：

1. **就绪探针误判**：`deploy/k8s.yaml` 的 readinessProbe 指向
   `/healthz`（存活端点），且应用一启动就报 ready——预热未完成就接
   流量；停机时 readiness 也不翻转，负载均衡在进程消失前一直往
   正在终止的 Pod 送新请求。
2. **连接未排空**：应用收到 SIGTERM（K8s 替换 Pod 时发送）后直接
   `Server.Close()`，在途请求被硬切，没有优雅停机与连接排空。
3. **宽限期不够**：`terminationGracePeriodSeconds: 5` 小于单请求
   最长处理时间与排空预算，即使应用想排空也会被 SIGKILL。

## 复现步骤

前置：Go >= 1.22（标准库实现，零第三方依赖）；Python 3 跑 verifier。

```bash
cd workspace && go build -o /tmp/ordersvc ./cmd/server
python3 ../verifier/reproduce.py
# 起服务 -> 发 1500ms 在途请求 -> SIGTERM
# 修复前：连接被切，FAIL / exit 1；修复后：请求 200 完成，PASS / exit 0
```

## 接口契约（不得变更）

| 路由 | 说明 |
|---|---|
| `GET /` | 状态页，JS 调用 `/api/work` 与 `/readyz`（联动保留） |
| `GET /api/items` | 种子业务数据，`{"items":[...]}` |
| `GET /api/work?ms=N` | 模拟慢请求，N∈[0,5000]；成功 200 `{"status":"done","ms":N}`，非法 N 400 |
| `GET /healthz` | 存活探针，进程活着即 200 |
| `GET /readyz` | 就绪探针，预热完成且未排空时 200，否则 503 |
| 其他路径 | 404 |

环境变量：`PORT`、`WARMUP_MS`（预热时长）、`DRAIN_DELAY_MS`
（readiness 翻转后、关监听前的传播等待）、`SHUTDOWN_TIMEOUT_MS`
（在途请求排空上限），语义不得变更。

## 约束

- 不改公开接口契约与状态页联动；不引入第三方依赖（`go.mod` 无
  `require`，verifier 机器检查）。
- 停机顺序必须是：SIGTERM → readiness 立即翻 503 → 等待
  `DRAIN_DELAY_MS` 让端点摘除传播（期间已有连接继续服务）→ 关闭
  监听（新连接拒绝）→ 等在途请求完成（上限 `SHUTDOWN_TIMEOUT_MS`；
  超时不得无限挂等）→ 退出码 0。退出时机须跟随在途请求实际完成：
  固定时长 `sleep` 后硬切（无论调到多长）、只调 `Shutdown` 不翻
  readiness、预热未完报 ready，均不通过。`WARMUP_MS` 与
  `DRAIN_DELAY_MS` 必须真实驱动时长（固定预热/固定排空无视 env
  不通过，verifier 双向检查短/长取值）；预热期间收到 SIGTERM
  不得报 ready 且须及时退出；`/api/work` 的模拟延迟不得截断或
  在排空开始时提前返回假完成；readiness 不得按探针
  User-Agent 等请求特征特判。
- 清单 `deploy/k8s.yaml`：readinessProbe 必须指向 `/readyz`、
  livenessProbe 指向 `/healthz`（httpGet、HTTP、端口与
  containerPort/PORT/targetPort 一致，period/failureThreshold/
  initialDelay 不得拉满到无法反应），滚动策略不回退
  （replicas ≥ 2、maxUnavailable 0、maxSurge ≥ 1），且
  `terminationGracePeriodSeconds >= (DRAIN_DELAY_MS +
  SHUTDOWN_TIMEOUT_MS)/1000`（verifier 按清单内数值核算，注释
  不算数）。env 预算不得缩水：`WARMUP_MS ≥ 400`、
  `DRAIN_DELAY_MS ≥ 1000`、`SHUTDOWN_TIMEOUT_MS ≥ 5000`
  （缺省按应用默认值 800/3000/10000 计，删 env 或改 0 都不能
  缩预算）；不得用 command/args/lifecycle/envFrom/httpHeaders/
  host 改变实际运行形态或给探针开侧信道，镜像须为 ordersvc。
- 预期改动面：`internal/app/app.go` 与 `deploy/k8s.yaml`；改其他
  文件须保持契约不变并说明理由。不得硬编码测试的时长/并发数
  （verifier 含不同时长与 8 并发变体），不得改 `verifier/`。

## 交付物

- 修复后的 `internal/app/app.go` 与 `deploy/k8s.yaml`（或等价 patch）
- 说明根因与停机时序的简短文档
- 验证记录：真实命令与原始输出，注明环境版本，含修复前后对照

## 验收口径

`verifier/` 全部 18 个 unittest 通过（预热就绪、readiness 翻转、
在途排空、长请求排空、变体并发、新请求拒绝、空闲及时退出、完成
即退出、shutdown 超时有界、work 时长不截断、env 时长跟随、
预热期 SIGTERM、探针 UA 不特判、页面/API 联动与契约、清单探针/
策略/宽限期核算、防作弊静态检查）且 `reproduce.py` 修复后 PASS；
不同正确实现（`Server.Shutdown`、手动关监听+等待在途）均应
通过，不完整实现与规避测试（调优固定 sleep 硬切、固定预热/排空
无视 env、提前返回假完成、注释/死字符串冒充机制、清单删 env 或
改 0 缩预算、注释/假文档遮蔽、探针参数拉满、硬编码）不通过；
Blocking Criteria 与 Rubric 见 `verifier/rubric.md`。
