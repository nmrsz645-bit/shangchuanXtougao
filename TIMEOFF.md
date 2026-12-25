# 交接入口（公开安全版）

2026-12-25 版本 1.0.24 兼容 A、E 双书名投稿表。投稿只读 E 列，E 列为空时跳过该行。1.0.23 用户可从原安装目录的 Start.cmd 检查更新，详见 [维护交接](HANDOFF.md)。

2026-12-24 版本 1.0.23 包含独立轮询二维码、关闭复制时的原单元回执、多机领取与补写保护、单元 ID 校验。多机切换和故障恢复见 [HANDOFF.md](HANDOFF.md) 的「版本 1.0.23 的出码复制与投稿保护」。正式在线版本以两份 OSS 清单为准。

2026-12-24 在 1.0.21 基线上独立打包并启动 1.0.22 本地验收版，未对外发行该验收版。复制开关独立于自动代理，默认关闭。原单元 10 分钟未出码自动跳过。已修复新安装空 App ID 的凭据读取问题。使用方法见 [README.md](README.md)。

2026-11-01 已补另一台电脑 Codex 的接手顺序、程序执行链、历史成果入口及 OSS 手工上传对应表；只更新文档，没有重建或发布程序。
2026-12-22 源码版本为 1.0.21，新增 72 小时自动清理和上传统计写入保护。用户可收到的版本以 OSS 正式清单为准。另一台电脑先读 [HANDOFF.md](https://github.com/nmrsz645-bit/shangchuanXtougao/blob/main/HANDOFF.md#new-codex)，再读 [RELEASE-GUIDE](https://github.com/nmrsz645-bit/shangchuanXtougao/blob/main/docs/RELEASE-GUIDE.md)。
用户安装、配置和主要操作见 [README.md](README.md)。
清理范围与测试入口见 [HANDOFF.md](HANDOFF.md)。
本程序依赖正式版 Google Chrome。

本文件不包含内部诊断聊天、真实账号、素材记录或本机安装信息。
历史本地诊断原文已保留在被 Git 忽略的本地验收目录，未上传。
请先读 HANDOFF，再按任务打开关键模块；不要复制用户配置或浏览器资料。
