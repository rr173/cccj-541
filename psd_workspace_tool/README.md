# psd_workspace

把一份只读的 RGB8 PSD 底稿变成一个**可重开的本地分层改稿工作区**：一个
Python 进程通过 Unix socket 同时服务多个调用者，编辑各自领取快照凭据、
按 128×128 色样格提交改色批次，审签人员凭旧快照随时复核早先版本，
工作室可以整理旧历史压缩磁盘占用，进程被强杀后重开能恢复到最近一次
已确认的状态。

它解决的问题：两位印前编辑从同一份 PSD 底稿修不同的色样，如果分别把
结果另存到同一个交付路径，后保存的整份文件会覆盖先保存的——即使两次
改的是互不重叠的格子。工作区把改动按格存成增量版本，互不相交的改动
基于同一版先后提交也两笔都保留；改动无需另存整份 PSD。

## 版本模型

* 版本 0 是未改动的底稿。每笔**已确认**的批次获得一个递增的整数版本
  （1、2、3……），整批原子出现；被拒绝的批次不占版本号。
* 某个版本中从未改过的格子，读到的是底稿颜色（直接解码底稿图层）。
* **快照凭据**：`create_credential()` 领取当前版，`create_credential(v)`
  领取指定已提交版。凭据在主动 `release_credential()` 前一直能读取
  原版任意格，也可反复作为提交依据。已释放的凭据永久失效（重开后也
  不可重新使用）。
* **冲突规则**：凭据所指版本为 `b`，若任何目标格被版本号大于 `b` 的
  已生效批次写过，整批拒绝并指出全部冲突格。判定只看版本号不看颜色，
  所以即使颜色后来改回原值，也视为改过。
* **整理**：`gc(G)` 把保留起点推进到已提交版 `G`。之后不能再为 `G`
  之前的版本领取新凭据；此前已领到的凭据仍可查、仍可提交，且冲突
  检测不受影响（每格的最后写入版本从完整日志重建，永不裁剪）。整理
  与读写并发进行：旧快照在整理期间仍可读取，整理开始后发出的不冲突
  提交会在整理返回前得到确认。
* **崩溃模型**：每个操作都先持久化再确认——先写载荷文件并 fsync
  （含目录），再写日志记录并 fsync。重开时截断写了一半的日志尾部、
  删除无记录引用的载荷文件、校验被引用文件（长度 + CRC）。已确认的
  提交、仍有效的凭据、已确认的保留起点继续生效；未确认的操作整体
  生效或整体舍弃。

## 具名试色单与放行单

两位编辑可以在同一个工作区各自开一张**具名试色单**，不必复制工作区：

```python
sheet_a = ws.create_trial_sheet("编辑A", version=0)
sheet_b = ws.create_trial_sheet("编辑B", base_version=0)

# 试色改动只属于对应试色单；同一格可在两张单上分别试色。
rev_a = ws.submit_trial(sheet_a, [(1, 0, 0, color_a)])
assert ws.read_trial(sheet_a, 1, 0, 0) == color_a
assert ws.read(None, 1, 0, 0) == base_color  # 正式稿尚未变化
```

试色单从一个可领取的正式版本开出；未试色的格继续读到该版本的颜色。
每张单的底色由内部快照钉住，因此后续 `gc()` 推进正式保留起点后，
试色单的底色、历史试色修订和审签结果仍可读取。

审签人从一张或多张试色单圈出**已经试色**的格，生成一张放行单：

```python
order = ws.create_release_order(
    [
        ("编辑A", [(1, 0, 0)]),
        (sheet_b, [(1, 1, 0), (1, 2, 0)]),
    ],
    name="第一批印前放行",
)

# 放行单保存审签当时的具体试色修订；之后试色单再提交不会改变它。
approved_color = ws.read_release_order_tile(order, 1, 0, 0)
```

同一张放行单中的正式目标格 `(layer, tx, ty)` 不得重复，即使它们来自
不同试色单。圈选只写审签记录，不修改正式稿，也不阻止其他格继续试色。

交印时整张放行单原子进入正式历史：

```python
receipt = ws.deliver_release_order(order)
formal_version = receipt["version"]
assert ws.read(None, 1, 0, 0) == approved_color

# 没有收到回执时重送同一张单：返回原正式版本，不另生版本。
assert ws.deliver_release_order(order)["version"] == formal_version
```

交印前会检查两类漂移，并一次性列出全部问题格及变更侧：

* `side="trial"`：该格在本放行单审签后又在试色单上提交过；
  即使新颜色与审签颜色相同，也算一次新提交。
* `side="formal"`：该正式格自对应试色单开出的正式版本之后被写过；
  即使颜色后来改回原值，也按版本号判定为改过。

任一所选格漂移时，`deliver_release_order()` 抛出
`ReleaseConflictError`（仍是 `ConflictError`），其 `changes` 列出
`tile`、`side`、`sheet_id`、`approved_revision`/`current_revision`
或 `base_version`/`last_version`；整张放行单不生效，未交付颜色不会
出现在正式稿。与本单所选格无关的正式改动不影响交印。失败的交印
不占正式版本号；成功回执和放行单状态随日志重开恢复。

整理不会等待试色单或待交印单：`gc(G)` 照常推进正式保留起点。
整理进行中发出的无冲突放行单仍可在整理返回前交印成功；整理前
领取的正式快照、试色单底色、审签记录、冲突判定所需的完整逐格
最后写入版本，以及成功交印回执均继续可用。

## 磁盘占用

整理后每个色样格只保留：保留起点处的基线一份、起点之后的全部版本、
以及每个存活快照各一份钉住版本。验收场景（8 格 × 2048 次随机数据
覆盖、保留起点在最后 16 次之前、两张旧快照存活）整理后工作区实际
分配约 2 MiB，远低于 24 MiB 上限；底稿本身在工作区目录之外，不计入。

## 支持文档类

底稿为普通像素图层组成的 RGB8 PSD（也接受 PSB）：8 位 RGB、普通
normal 混合像素图层（无编组、蒙版、剪切、特效），通道为 raw 或
PackBits RLE 编码。文件中第一条图层记录是最顶层，图层索引 0 即顶层。
色样格从画布左上角划分，宽高各 128 像素，只用完整落在画布和指定
图层边界内的格。

## 快速开始

```bash
# 初始化工作区（底稿只读，可放在任何路径）
python -m psd_workspace init --workspace /path/to/ws --base /path/to/master.psd

# 启动服务（一个进程，多个调用者；socket 默认在 <ws>/server.sock）
python -m psd_workspace serve --workspace /path/to/ws
```

调用方（每个调用者一个连接；要并发就多开几个 client）：

```python
from psd_workspace import WorkspaceClient, ConflictError

with WorkspaceClient(workspace="/path/to/ws") as c:
    cred, base = c.create_credential()          # 领取当前版快照
    old = c.read(cred, layer=0, tx=1, ty=0)     # 读原版任意格（128*128*3 字节）
    try:
        v = c.commit(cred, [(0, 1, 0, rgb8_bytes)])  # 提交一批格子
    except ConflictError as exc:
        print("冲突格:", exc.conflicts)
    c.release_credential(cred)
    c.gc(2032)                                   # 整理旧历史
```

也可以进程内直接使用同一套语义（服务器就是包了一层协议）：

```python
from psd_workspace import Workspace

ws = Workspace.init("/path/to/ws", "/path/to/master.psd")   # 或 Workspace.open(...)
cred, _ = ws.create_credential()
v = ws.commit(cred, [(0, 1, 0, rgb8_bytes)])
data = ws.read(cred, 0, 1, 0)                   # cred=None 读当前版
ws.gc(v)
ws.close()
```

## 目录布局

```
ws/
  workspace.json    配置：底稿路径与 sha256（底稿被改动会拒绝打开）
  journal.log       追加式操作日志（JSON 行 + CRC32），重开时的唯一事实来源
  data/vNNNNNNNN.bin  每笔正式批次/放行交印的格子载荷
  trial_data/tNNNNNNNN.bin  每笔试色单提交的格子载荷
  workspace.lock    文件锁，保证同一工作区只有一个进程打开
  server.sock       调用方 socket
```

日志记录除正式批次 `c`、凭据 `n/r` 和整理 `g` 外，还包括试色单 `s`、
试色提交 `t`、放行单审签 `a`；带 `order` 的正式 `c` 记录同时是
放行交印的原子版本与幂等回执。

## 错误约定

所有可预期的拒绝都带稳定的 `code`：基础工作区有 `conflict`（附
`conflicts` 冲突格列表）、`unknown_credential`、`released_credential`、
`version_out_of_range`、`invalid_tile`、`bad_tile_data`、
`duplicate_tile`、`empty_batch`、`unknown_version`、`retention_regress`、
`gc_in_progress`、`workspace_in_use`、`base_mismatch`、`corrupt_data`；
试色/放行流程另有 `unknown_trial_sheet`、`trial_sheet_name_exists`、
`unknown_trial_revision`、`tile_not_trialed`、`empty_release_order`、
`duplicate_tile`（放行单目标重复）、`unknown_release_order`、
`release_order_name_exists`、`tile_not_in_order` 和
`release_conflict`（附 `changes`，每项标明 `tile` 与 `side`）。

## 测试

```bash
python tests/run_all.py        # 全部
python tests/test_workspace.py # 语义：图层/格子/快照/冲突/整理（进程内）
python tests/test_review.py    # 试色单/放行单/双侧冲突/幂等交印/GC 交错/恢复
python tests/test_server.py    # 多调用者并发、竞态、优雅停机
python tests/test_gc.py        # 验收：2048 次覆盖 + 24 MiB 预算 + 整理并发
python tests/test_crash.py     # SIGKILL 恢复、撕裂日志、孤儿文件
```

`tests/test_gc.py` 即题目验收场景：8 个固定色样格做 2048 次不可压缩
随机覆盖，覆盖开始前和第 32 次后各保留一张快照，保留起点放在最后
16 次覆盖之前，整理进行中确认一笔不冲突的单格提交；整理返回时两张
旧快照仍有效，随后 SIGKILL 重开继续生效。磁盘按 `st_blocks` 实际分配
核算，并检查 `/proc/<pid>/fd` 无已删除仍被占用的文件。
