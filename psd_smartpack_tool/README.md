# psd_smartpack

把带智能对象的 PSD/PSB 主稿打包成**可整体搬走的工作包**：递归收集从主稿可达的
外链/内嵌智能对象素材，按命名空间复制原稿与素材、改写包内链接路径，并保证
搬走原始素材目录后，仍能用 `psd-tools` 打开包内主稿与各级子稿、逐实例取回
原字节素材。

典型场景：印前工作室把带外链 PNG 智能对象的主稿交给离线复核同事。朴素的
“用 psd-tools 另存一份”只会保留文件内已存的合成预览，外链仍指向原机器路径，
移走素材后 `SmartObject.open()` 取不到 PNG。本工具在打包时完成引用图解析、
取材校验与路径重写，产出一个自洽目录。

## 调用方 API

```python
from psd_smartpack import package_workflow, SmartPackError

result = package_workflow(
    master="/path/to/主稿.psd",          # PSD 或 PSB；原文件只读、永不修改
    source_dirs=[                        # 允许取材的目录（一个或多个；也接受单个字符串）
        "/path/to/materials",
        "/path/to/more-assets",
    ],
    output_dir="/path/to/交付目录",      # 必须尚不存在；成功后原子发布
)

result.entry_path   # 包内主稿入口的绝对路径，例如 /path/to/交付目录/主稿.psd
result.entry         # pathlib.Path 形式
result.package_dir   # 工作包根目录
result.root          # 同 package_dir
result.manifest      # .smartpack/manifest.json 的内容（草稿/素材清单与 sha256）
result["entry_path"] # 同时支持下标访问
```

关键字别名同样可用：`master_path=`、`allowed_dirs=` / `allowed_directories=` /
`sources=`、`output=` / `output_path=` / `destination=`。函数名别名包括
`package`、`package_master`、`package_smart_objects`、`pack_smart_objects`、
`build_work_package` 等；异常别名 `PackageError`、`SmartPackagingError`。

也可以用命令行：

```bash
python -m psd_smartpack 主稿.psd \
    --sources /path/to/materials --sources /path/to/more \
    --output /path/to/交付目录 [--verify]
```

成功时在 stdout 打印 JSON（含 `entry_path` 与清单）；被拒绝时 stderr 打印
错误与结构化定位，退出码 2。

## 包布局与搬后复核读法

```
交付目录/
├── 主稿.psd                       # 入口：保留原文件名与 PSD/PSB 类型，仅改写 lnk 链接块
├── assets/
│   ├── m-r001-*.png               # 全局命名空间的末端 PNG（原字节）
│   ├── d1-r001-*.png              # 各子稿自己的素材，带稿号/记录号前缀
│   └── ...
├── drafts/
│   ├── d1/<原 PSB 文件名>.psb      # 外链/内嵌到达的子稿（同样完成链接改写）
│   ├── d1/assets/<同名素材>         # 给 dirname(子稿) 解析方式的硬链接镜像
│   └── e1/<内嵌子稿>.psd
└── .smartpack/
    └── manifest.json              # 全部草稿/素材、原始来源、sha256、包内相对路径
```

重写后的每条 `relPath` 都是**相对包根的 POSIX 路径**（如 `assets/m-r001-a.png`、
`drafts/d1/big-sub.psb`），`fullPath` 同步写为打包时的绝对 `file://` URL
（仅作辅助；搬迁后以 `relPath` 为准）。因此离线复核的标准读法是把包根作为
`external_dir`，对主稿和递归打开的子稿都用同一约定：

```python
from psd_tools import PSDImage

pkg = result.package_dir
psd = PSDImage.open(result.entry)
for layer in psd.descendants():
    if layer.kind != "smartobject":
        continue
    so = layer.smart_object
    if so.kind == "data":          # 内嵌对象：字节就在稿内
        with so.open() as f:
            data = f.read()
    else:                          # 外链对象：相对包根解析
        with so.open(external_dir=str(pkg)) as f:
            data = f.read()
```

若取到的素材魔数是 `8BPS\x00\x01/02`（PSD/PSB 子稿），用
`PSDImage.open(io.BytesIO(data))` 继续递归即可，子稿内的 PNG 链接仍按同一
包根解析。`psd_smartpack.verify_package(result)` 已把这套递归复核与清单
字节校验实现好，返回 `VerifyReport(ok, materials, errors)`。

> 兼容提示：若复核方按“子稿所在目录”传 `external_dir=dirname(子稿路径)`，
> 包内 `drafts/<稿号>/assets/` 下的硬链接镜像保证叶子 PNG 同样可解析。

## 选材与引用规则（与任务约定一致）

* 外链 `relPath` 以**源稿所在目录**为基准解析；`..` 与符号链接先
  `realpath` 规范化，再用 `commonpath`/`relative_to` 判定。
* 稿件中保存的绝对 `fullPath`（含 `file:///...`、Windows 盘符、绝对
  `relPath`）**不参与选材**；空 `relPath` 直接判为无法解析。
* 只有规范化后**实际位于某个允许取材目录之内**的常规文件才会被接受；
  指向允许目录外的符号链接、`../` 逃逸一律拒绝。
* 内嵌的 PSD/PSB 子稿没有自己的磁盘目录，其内部外链相对路径沿用
  **最近一份磁盘源稿的目录**（遍历链上的 `disk_dir`）。
* 同一稿中多个摆放图层共享同一 `Idnt` 时，仍匹配同一条
  `lnkD/lnk2/lnk3/lnkE` 记录、引用同一个包内素材；打包按“稿 → 记录”
  命名空间去重，不合并不同稿的标识。
* 不同稿件复用同一 UUID、或在不同目录各自链接同名 PNG 时，按稿号隔离，
  每个实例取到各自原始字节。
* 末端素材支持 PNG（按原字节复制/保留，sha256 入清单）；PSD/PSB 作为
  可继续取材的子稿递归处理；其他内嵌类型原样保留。

## 保真策略

* 打包核心是**流式二进制手术**：自实现 PSD/PSB 区段扫描与严格成帧校验，
  只重新序列化需要改路径的 `lnk*`  tagged block（用 psd-tools 的
  `LinkedLayers/TaggedBlock/DescriptorBlock` 序列化器），并修正 Layer and
  Mask 长度前缀；其余字节（图层记录、图层通道、`plLd/SoLd` 变形、图像数据
  合成预览等）按区间逐块复制，不经过整文档像素解码。
* 主稿保留原文件名与 PSD/PSB 版本类型；图层顺序、名称、边界、可见性、
  变形矩阵与已存合成预览字节不变（测试逐字段/逐段哈希核对）。
* 内嵌 PSD/PSB 子稿会先改写其自身链接，再把改写后的字节回写父记录的
  `DATA` 负载，因此从父智能对象直接取到的子稿就是可继续取材的版本。

## 失败语义与原子性

任何以下情况都抛 `SmartPackError`（带 `.draft`、`.reference`、`.location`、
`.reason`，消息同时给出出错稿件与引用/结构位置）：

* 主稿/子稿签名、版本、区段或合成预览截断（`truncated_section` /
  `truncated_preview`）；
* 智能对象素材记录长度越过所属 lnk 块/区段、成帧不一致
  （`record_length_overrun` / `malformed_link_block`）；
* 图层 `Idnt` 无匹配、同一 UUID 对应多条记录等无法唯一解析的引用
  （`unresolvable_reference` / `non_unique_reference`）；
* 素材缺失（`missing_material`）、解析到允许目录外（`outside_allowed_dirs`）、
  使用绝对路径（`absolute_path_ignored`）；
* 主稿↔子稿循环引用或嵌套过深（`cyclic_reference`）；
* 交付目录已存在（`output_exists`）。

所有工作先在交付目录**同级**的隐藏暂存目录中完成，全部成功并对每个产出稿
重新扫描通过后，才用一次 `rename` 发布为 `output_dir`。失败时暂存目录被
删除，**交付目录保持不存在**；即使此前已复制过完好素材也一样。模块无全局
可变状态，同一进程可连续打包下一份合法主稿（测试覆盖
“坏稿 → 好稿 → 坏稿 → 好稿”）。

## 内存行为

打包过程不打开/解码大尺寸像素段：8192×8192 RGB8 原始合成 PSB（约
192 MiB 预览）只被分块复制与扫描元数据。在“库已加载、打包尚未开始”时记录
整棵进程树（`/proc/<pid>/statm` 加后代进程）总 RSS，打包返回前的峰值增量
实测约 2 MiB，远低于 80 MiB 预算（见 `tests/test_large_memory.py`）。
输入准备与成品 psd-tools 复核在测量区间之外。`psd_smartpack.rss` 提供
`tree_rss_kb()` 与 `RssPeakSampler` 供调用方自测。

## 依赖与运行

生产包只依赖 `psd-tools>=1.27`（及其 `attrs/Pillow/numpy`）；本工作区
`/workspace/src` 即为对应源码，也可 `pip install psd-tools==1.27.0`。
测试夹具生成器 `tests/smartgen.py` 仅测试用。

```bash
# 功能（含真实仓库夹具 placedLayer.psd，缺夹具时自动跳过）
python tests/test_smartpack.py
# 畸形输入 / 原子性 / 进程复用
python tests/test_malformed.py
# 8192^2 PSB 链 + 80 MiB 进程树 RSS
python tests/test_large_memory.py
# 或统一用 pytest
python -m pytest tests/ -q
```

## 目录

```
psd_smartpack/
  errors.py   # SmartPackError 与别名
  scanner.py  # PSD/PSB 区段/lnk 块流式扫描、严格成帧、图层 Idnt 匹配
  engine.py   # 引用图解析、取材、暂存、二进制拼接、原子发布、PackageResult
  verify.py   # 用 psd-tools 递归回读整个包（复核用）
  rss.py      # Linux 进程树 RSS 测量
  __main__.py # CLI
tests/        # smartgen 夹具生成器 + 三套验收脚本/pytest
```
