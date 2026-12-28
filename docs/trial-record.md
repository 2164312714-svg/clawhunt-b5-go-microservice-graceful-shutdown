# 强模型试做记录

试做方式：只按 `docs/task.md` 的说明独立完成修复，在 Go 1.22.12
构建的真实二进制上发送 SIGTERM 跑 `verifier/reproduce.py` 与全部
unittest。完整原始输出见 `evidence/verification.log`
（2026-12-28 实测，含环境版本）。

## 试做过程与输出

1. 复现：1500ms 在途请求 + SIGTERM，连跑 3 次全部被切——
   `RemoteDisconnected('Remote end closed connection without
   response')`，脚本 FAIL / exit 1。
2. 根因定位：三处对不上——readinessProbe 指向存活端点且启动即
   ready、SIGTERM 后 `Server.Close()` 硬切、宽限期 5s 小于排空预算。
3. 修复：预热后才 ready；SIGTERM 先翻 readiness 503、等 drain
   传播、`Server.Shutdown` 排空在途；清单探针改 `/readyz`、宽限期
   30s。产物即 `reference/`，差异见 `reference/fix.patch`。
4. 修复后复现连跑 3 次：在途请求 200 完成、退出码 0，PASS。
5. unittest 18 tests OK：预热就绪、readiness 翻转、单请求/长请求
   与 8 并发变体排空、新请求拒绝、空闲及时退出、完成即退出、
   shutdown 超时有界、work 时长不截断、env 时长跟随、预热期
   SIGTERM、探针 UA 不特判、页面/API 联动、接口契约、清单探针/
   策略/宽限期核算、无新依赖、优雅停机机制静态检查。
6. 区分度自检：同一套 verifier 对含 bug 的初始代码跑，12 个失败
   （预热、翻转、单请求/长请求/并发排空、新请求拒绝、完成即退出、
   env 跟随、预热期 SIGTERM、探针 UA、清单、机制）、6 个通过
   （空闲退出、超时有界、work 时长、联动、契约、无新依赖）——
   判据能区分对错解且回归项不误伤。作弊变体抽查全部被拦：
   调优固定 sleep 1.7s+拒绝标记+注释死字符串冒充 `Shutdown(`、
   清单删 env/改 0 缩预算、假清单文档与注释路径遮蔽、固定
   50ms 预热、work 瞬时返回/排空时提前返回假完成、固定预热
   1s+固定排空 0.6s 无视 env、探针端口/周期/副本/策略改坏、
   kube-probe UA 特判。手动关监听 + WaitGroup 等待在途的等价
   实现、清单 env 调优（1000/5000+宽限 10s）与引号/字段顺序
   变体实跑均通过（日志 equivalent 段）。

## 判分（按 verifier/rubric.md，逐项给证据）

| 项 | 得分 | 证据 |
|---|---|---|
| 连接排空正确性 40 | 40 | 日志 AFTER 3 次 PASS；单请求与 8 并发变体测试通过 |
| readiness 与停机时序 25 | 25 | 预热/翻转/新请求拒绝/空闲及时退出测试通过 |
| 清单一致性 15 | 15 | `test_manifest_probes_and_grace_period` 数值核算通过；日志 manifest 段 |
| 回归 10 | 10 | 页面/API 联动、契约、种子数据测试通过 |
| 说明与验证记录 10 | 10 | `reference/README.md` 根因/时序；`evidence/verification.log` 真实输出+版本+前后对照 |
| **总分** | **100** | |

Blocking Criteria：五条全部满足，无一触发（机器检查见 rubric 对应测试）。
