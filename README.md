# B5 部署排障 · Go 微服务滚动更新请求中断（Harbor 题包）

ClawHunt problem 22087 交付。全部代码原创（脱敏自建场景，无真实生产
数据/凭证/隐私），授权覆盖训练与评测改写。

## 结构

- `docs/task.md` — 任务说明：背景、复现、契约、约束、验收口径
- `docs/trial-record.md` — 强模型试做记录与判分（证据见 evidence/）
- `workspace/` — 初始 Go 微服务（含 bug：就绪误判+SIGTERM 硬切）、
  状态页与 API 联动、种子业务数据、单元测试、Dockerfile、
  `deploy/k8s.yaml`（含 bug 的探针与宽限期）
- `reference/` — 参考解（`internal/app/app.go` + `deploy/k8s.yaml`，
  路径与 workspace 对应）、`fix.patch`（仓库根目录 `git apply`）、
  根因与停机时序说明
- `verifier/` — 复现脚本、unittest 时序/排空/回归/防作弊测试、
  Rubric 与 Blocking Criteria
- `evidence/verification.log` — 真实验证原始输出（环境版本、修复
  前后各 3 次对照、区分度与作弊拦截抽查）

## 前置条件

- Go >= 1.22（验证环境 1.22.12；标准库实现，零第三方依赖）
- Python 3（跑 verifier，标准库 unittest，无需 pip 安装）

## 快速验证

```bash
cd workspace && go vet ./... && go test ./...
python3 ../verifier/reproduce.py    # 修复前：FAIL 在途请求被切（exit 1）
cp internal/app/app.go /tmp/app.go.buggy
cp deploy/k8s.yaml /tmp/k8s.yaml.buggy
cp ../reference/internal/app/app.go internal/app/app.go
cp ../reference/deploy/k8s.yaml deploy/k8s.yaml
python3 ../verifier/reproduce.py    # 修复后：PASS（exit 0）
cd .. && python3 -m unittest discover -s verifier -v   # 18 tests OK
cp /tmp/app.go.buggy workspace/internal/app/app.go      # 恢复初始状态
cp /tmp/k8s.yaml.buggy workspace/deploy/k8s.yaml
```

部署形态见 `workspace/Dockerfile` 与 `deploy/k8s.yaml`；本地验证直接
跑二进制并发送 SIGTERM，模拟 K8s 替换 Pod 的停机路径。

## 来源与授权

全部代码为资深工程师构建的脱敏自建场景、原创编写，无真实生产数据、
有效凭证、个人隐私或第三方素材；授权覆盖 AI 模型训练与评测并允许
改写加工。服务只用 Go 标准库，无第三方依赖需附许可证；Dockerfile
基础镜像 `golang:1.22-alpine` 与 `scratch` 仅为构建说明，未 vendoring
进仓库。

## 验证环境说明

构建机 VM 禁止容器运行时所需的 setns/netns 操作，Docker 容器无法
在此启动；因此验证是直接构建并运行 Go 二进制、真实发送 SIGTERM
完成的，探针/清单按数值与路径静态核算（宽限期 ≥ drain+shutdown
预算）。验收方在正常环境可用 Dockerfile 构建镜像、按
`deploy/k8s.yaml` 部署复现同一停机时序。
