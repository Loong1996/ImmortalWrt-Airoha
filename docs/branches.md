# 源码分支与跟进上游

1.2.0 开发时，配置仓库和源码仓库都使用 **`main-airoha-1.2.0`**。GitHub Actions 和 `build.sh` 默认取这条源码分支。开发分支的 `auto` 构建只上传 Artifact，正式发布仍由 `main` 构建 `master-airoha`。

| 分支 | 源码基线 | 设备定义 | 内核 | 配置文件 |
| --- | --- | --- | --- | --- |
| `main-airoha-1.2.0` | immortalwrt `master`，见 [upstream.lock](../upstream.lock) | XG-040G-MD / MF / TF、ZN504XG-D、HG5382A，CI 统一使用 UBI | 6.18 | [各机型配置](../config/) |

旧仓库 [ImmortalWrt-XG-040G-MD](https://github.com/Loong1996/ImmortalWrt-XG-040G-MD) 里的 `master-XG-040G-MD`（同一基线的零散提交版）、`openwrt-25.12-XG-040G-MD`（fzs209 的固定快照，内核 6.12）与 `tcboot` 变体都不再维护；`master-airoha` 是从 `master-XG-040G-MD` 整理出来的，整理过程见 [master-airoha 迁移说明](master-airoha-migration.md)。

## 这条线上有什么

* **网页 U-Boot** 位于 `package/boot/uboot-airoha/`。五款机型的配置与默认环境由 `files/web-uboot/` 生成。网页恢复功能、TCP 发送窗口和内存探测仍由本项目维护。FM25G01B、FM25G02B 及其 Quad I/O 读时序修复已由上游提供。
* **内核与设备** 包括机型设备树、HG5382A 并口 NAND 支持、散热配置、MAC 恢复和 UBI 镜像规则。共享镜像规则使用上游的 `libdeflate-gzip` 压缩内核。

在源码仓库中运行 `git diff --name-status upstream/master...HEAD` 可以查看本分支相对上游的改动。另请查看[漂移报告](upstream-drift.md)，它会列出影响本项目的上游依赖变化。

## 怎么跟进上游

```bash
git clone https://github.com/Loong1996/immortalwrt.git -b main-airoha-1.2.0
cd immortalwrt
git remote add upstream https://github.com/immortalwrt/immortalwrt.git
git fetch upstream master
git merge upstream/master
```

合并后在 `upstream.lock` 记录本次引入的上游提交。检查补丁和设备树，编译固件并完成实机验证后，再按[跟进流程](upstream-drift.md)更新已验证基线。

**节奏建议：小步、定期。** 旧的 25.12 线栽跟头，一半原因是一跳跨过了上游 13 个 airoha 重构补丁（PCS 属性从 `pcs = <...>` 改成 `pcs-handle`，dts 编得过、固件刷得进、开机没网、日志无声）。每月一次、每次的漂移清单短到能读完，比半年一次强得多。

远端被强推之后，`build.sh` 会自己判断本地有没有独有改动再决定是否重置，见[本地编译 → 拉取源码更新与强推](local-build.md#拉取源码更新与强推)。
