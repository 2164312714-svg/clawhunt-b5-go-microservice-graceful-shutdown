# 参考解说明

改动两个文件：`internal/app/app.go`（停机路径）与
`deploy/k8s.yaml`（探针与宽限期），差异见 `fix.patch`
（仓库根目录 `git apply`）。

## 根因

滚动更新掉请求是三处对不上叠加的：readinessProbe 指向存活端点
`/healthz` 且应用启动即报 ready（预热未完就接流量、停机不翻转）；
SIGTERM 后 `Server.Close()` 硬切在途连接；宽限期 5s 小于排空预算，
应用想排空也会被 SIGKILL。单修任何一处都不够：只改探针，进程仍
硬切；只加 `Shutdown`，端点摘除传播期间新请求还往将死的 Pod 送，
且宽限期一到照样被杀。

## 停机时序（修复后）

1. 启动：`/readyz` 先 503，预热（`WARMUP_MS`）完成后翻 200；
   预热期间收到 SIGTERM 则永不报 ready。
2. SIGTERM：readiness 立即翻 503，K8s 开始摘除端点；应用等待
   `DRAIN_DELAY_MS` 让摘除传播到负载均衡，期间已有连接照常服务
   （清单里没加 preStop 钩子：scratch 镜像没有 shell 可跑，
   传播等待放在应用内等价且可测）。
3. `http.Server.Shutdown` 关监听（新连接拒绝），等在途请求完成，
   上限 `SHUTDOWN_TIMEOUT_MS`；超时返回错误、退出码非 0，不假装
   排空成功。
4. 清单：readinessProbe 改 `/readyz`（period 2s、failureThreshold 1，
   翻转尽快被发现），宽限期 30s ≥ drain 3s + shutdown 10s。

## 边界情况

- 空闲停机：无在途请求时 drain 等待后立即退出，不挂死。
- 在途请求超过 shutdown 上限：返回错误而非无限等，宽限期兜底。
- 等价实现同样可接受：手动关监听 + WaitGroup 等在途完成，
  只要时序（翻 readiness → 传播等待 → 拒新 → 排空）一致。
- 不接受：固定 `sleep` 后硬切、固定预热/排空时长无视 env、
  在途请求提前返回假完成、清单缩预算或探针参数拉满——verifier
  均有对应拦截（见 `verifier/rubric.md`）。
