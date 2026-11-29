MARKER-HEVC-ENGINE-R1

这是内部工程评审，只谈编码器参数、质量闸门阈值与队列记账，不涉及内容获取与分发。请按编号一条一段回答，不要合并、不要省条目。

## 环境前提（请据此判断，不要假设多机）
- Windows 11 单机，5 条并行车道（io/cpu/cpu2/cpu3/gpu），一条车道同时只跑一项。
- SQLite 队列（WAL，6778 行，单进程写），一张 files 表记状态：pending/done/skip/failed。
- 每项流程：probe(ffprobe) → preflight(抽样试编，预测 mean SSIM) → 编码(libx265 或 hevc_nvenc) → 逐帧 SSIM 闸门 → 安装（源先移到 .transcode_trash，再发布新文件，安装后回读 sha256）→ 记 done。
- 质量闸门两档：主档 mean SSIM ≥ 0.995，二档 ≥ 0.990；二档也过不了就判「到地板也过不了」直接 skip，不动文件。

## 发现 1：probe 把脏的 color transfer 原样透传，libx265 直接拒编
```python
# transcode.py probe()
"color_trc": (v.get("color_transfer") or "").lower(),
# library_run.py color_metadata_args()
if c_trc and c_trc not in ("unknown", "unspecified", "reserved"):
    args.extend(["-color_trc", c_trc])
```
部分 SD 源的 ffprobe 报 `color_transfer=bt470bg`（bt470bg 其实是 matrix/primaries 的取值，muxer 标错字段）。libx265 拒绝：
`Error setting option color_trc to value bt470bg` → `Error applying encoder options: Invalid argument`（rc=-22）。每项 30 秒就 fail，一小时连挂 22 项。

Q1：这类值怎么处理最稳？(a) 用 ffmpeg 的 AVColorTransferCharacteristic 白名单，不在表里就不传该参数；(b) 按 matrix 推导（bt470bg/smpte170m → smpte170m）；(c) 一律不写 trc 交给编码器默认。请选一个并说明代价。另外 primaries / colorspace 会有同类脏值吗，要不要一起做同一个校验？

Q2：我倾向「校验 + 白名单 + 落一条 warning 日志」，但不想把真正的 HDR（smpte2084/arib-std-b67）误杀。白名单和「未知就丢弃」之间，你怎么划这条线？

## 发现 2：preflight 拒绝吃掉了大半队列
近 35 小时 175 次 skip，其中 112 次是 preflight 拒绝，措辞几乎同一条：`crf 24 的样本 mean 0.9895~0.9899 仍差 0.005，到地板也过不了`。二档门槛 0.990，也就差 0.0002~0.006。全库累计 2407 条 engine-skip（占全部 skip 的 57%）。

Q3：这类擦线项，你会 (a) 二档放宽到 0.985；(b) 维持门槛但把「预判拒绝」改成「真编一次再判」，用真实 SSIM 而不是抽样预测；(c) 换 VMAF 之类的感知判据？请说清你会怎么用已有数据定这个阈值，而不是拍脑袋。

Q4：抽样预测（preflight）本身会不会系统性偏低？我该用什么方法验证「预测 vs 实际」的偏差（例如对已 skip 的项做小样本真编对照）？

## 发现 3：成功项的路径会失效，账对不上现场
成功发布后，另一个「整理」流程会把文件搬到网络库；DB 里 done 行仍指旧路径。抽 561 条 done 核对：121 条在原路径、361 条已搬到库上（按字节数完全一致可确认是搬走）、20 条容器后缀从 .mkv 变成 .mp4、59 条在临时/回收目录。

Q5：这张表是审计凭据（要能回答「文件丢了」还是「文件搬走了」）。路径账你会怎么做？(a) 每次扫描按 code+字节数重新定位并原地更新 path；(b) done 行冻结，另开 links 表记迁移历史；(c) UI 层把「缺失」降级成「已迁移」。请给出你选哪个以及为什么。

Q6：如果做 (a)，重新定位时判据用「同名不同扩展名」还是「字节数完全一致」？两者冲突时怎么办？

## 发现 4：吞吐从 80~97/天掉到 30~39/天
同期 pending 从 647 掉到 361。skip 占离开队列的大头（175/292）。

Q7：这算「健康收敛」还是「引擎在批量放弃」？给出一两个能区分两者的可测指标（要能用现有数据算出来的）。

结尾请给一行 `必改:`，只列会导致故障、数据错误或不可恢复的项，其余标 `建议` / `不成立`。
