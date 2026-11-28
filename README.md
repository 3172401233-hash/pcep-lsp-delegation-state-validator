# pcep-lsp-delegation-state-validator

验证 PCEP LSP 委托、更新和状态同步。

纯 Python 3.8.2 实现的 PCEP 状态机与恢复规划器，用于建模 PCE/PCC 之间
LSP 委托（delegation）、更新排序和重启后重同步的并发问题。**本项目不建立
真实 PCEP 会话**：没有 TCP/socket、没有报文编解码，所有 PCInitiate/PCUpd/
PCRpt 等消息都是内存中的 Python 对象，直接喂给状态机。

## 结构

- `pcep/messages.py` — 事件模型：`SessionUp`、`SessionRestart`、`PcInitiate`、
  `PcUpd`、`LocalConfigChange`、`Delegate`、`ConfirmRouterState`、`PcError`。
  每个 PCE 请求携带 `epoch`（委托代数）+ `seq`（代内序号）用于新旧判定。
- `pcep/state_machine.py` — 状态机，逐步消费事件并输出每一步的权威配置
  （authoritative config）、拒绝原因和冲突。
- `pcep/recovery.py` — 恢复规划器：对比持久化快照与重启后观测状态，生成
  有序重同步动作、冲突 LSP 列表和失败原因；`SnapshotStore` 提供 JSON 持久化。
- `tests/` — 单元测试。

## 核心不变式

1. **旧请求不能覆盖新委托**：`epoch` 小于当前委托代、或同代内 `seq` 不大于
   已应用序号的 PCInitiate/PCUpd 一律拒绝（`stale-request`），晚到的旧更新
   无法把新建 LSP 改回旧路径。
2. **撤权两阶段**：`Delegate(delegate=False)` 只把 LSP 置为 `revoke-pending`；
   必须收到与权威配置一致的 `ConfirmRouterState`（模拟 PCRpt 状态确认）才真正
   撤销委托。pending 期间拒绝一切更新和重新委托。
3. **委托期间本地配置不生效**：路由器本地改动被记为冲突，PCE 侧保持权威，
   交由恢复规划器重同步。

## 重同步顺序

恢复规划器输出动作按以下顺序排列：

1. `session-up` — 先重建会话；
2. `state-sync` — 先向路由器请求状态报告（处理分歧/缺失的 LSP）；
3. `redelegate` — 重新委托（epoch 递增，使旧代请求全部失效）；
4. `reapply-update` — 最后重放权威路径/admin 配置。

无法重同步的 LSP 记入 `failures`（如 `lsp-missing-after-restart`、
`delegation owner session ... not operational`、`unknown-lsp-observed-after-restart`）。

## 运行测试

```sh
python -m unittest
```

测试覆盖：双端同时更新（PCE PCUpd vs 路由器本地配置）、晚到旧请求
（同代旧 seq、跨代旧 epoch）、会话断开重连（LSP orphan、重委托升 epoch）、
撤权竞争（pending 期间更新/重委托被拒、路由器状态不匹配阻塞撤权）。
