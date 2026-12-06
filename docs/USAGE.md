# sprite v0.4.0 使用参考

安装与构建见 [README](../README.md)，连接、停止和升级见 [STARTUP](STARTUP.md)。本文以当前代码为准，不将未来计划当成已实现功能。

## 桌面五个页面

| 页面 | 功能 | 外部访问与副作用 |
|---|---|---|
| 聊天 | 基于知识库问答、来源展开、失败反馈与重试 | 调用模型；相关问题和检索片段发送给模型服务商 |
| 知识库 | 本地检索、查看命中文本、收藏保护、导入单文件 | 检索本地完成；PDF 导入会调用模型，MD/TXT 直接入库 |
| 任务与存储 | 日报、论文分析、arXiv/HF 摄取、知识整理和确认清理 | 生成与抓取需确认；永久删除需有效计划和人工核对 |
| 平台 | QQ/B站状态、确认启动和停止、NapCat 管理页 | QQ 可发送消息；B站非预演可公开发布；不会启动 NapCat 本体 |
| 设置 | WSL 发行版和项目路径、桌宠置顶、勿扰、显示开关 | 连接或启动本机 API，不会自动启动 QQ/B站 |

聊天不执行任意 shell；平台和任务入口使用允许列表。Enter 发送、Shift+Enter 换行；每条问题最多 12000 字符。HTTP 响应丢失后的聊天重试复用原请求标识；已明确失败后主动再次提交仍可能产生新的模型费用，不能据此保证服务商零重复计费。

文档导入仅接受**单个 PDF、UTF-8 Markdown 或 TXT，最大 20 MiB**；内容哈希用于去重，不把用户选择的 Windows 路径作为后端任意文件路径。

## CLI 命令总表

以下均在 WSL 项目目录执行，以 `.venv/bin/python main.py` 为前缀；完整可用参数以 `--help` 为准。

| 子命令 | 参数示例 | 作用与发布行为 |
|---|---|---|
| `login` | 无 | B站扫码登录，保存本机凭据 |
| `status` | 无 | 请求B站身份与最近投稿，不发布 |
| `watch` | `--once --dry-run` | 搜索、筛选、解析视频；默认非预演可公开发送 |
| `qq` | 无 | 连接已配置的 NapCat，可能回复私聊/群聊 |
| `ask` | `"KV Cache 是什么"` | 检索知识库后调用模型回答，不发布 |
| `agent` | `"解释一个技术问题"` | 工具总线路由知识库、搜索或资讯并回答 |
| `search` | `"检索词"` | 联网搜索，不发布 |
| `gossip` | 无 | 获取资讯并调用模型生成播报预览，不发布 |
| `paper` | `/path/to/paper.pdf` | 生成逐页详细稿；不带路径时扫描待处理论文 |
| `ingest` | `--absorb` | 抓 arXiv/HF 资料；加参数后解析入库，不是B站扫描 |
| `daily-digest` | `--date 2026-10-30 --prune` | 指定日综述；`--prune` 归档来源，不永久删除 |
| `distill` | `"CUDA" --max-files 10 --prune` | 对检索匹配笔记生成主题综述，可归档来源 |
| `card` | `"技术主题"` | 生成知识卡片；只有加 `--post` 才发布图文动态 |
| `reply-loop` | 无 | 常驻回复自己视频下的评论 |
| `social` | `--dry-run` | 预演或真实回复我方评论/动态下的讨论 |
| `dynamic` | `--text "内容"` 或 `--llm --topic "主题"` | 默认人工确认后发动态；`--yes` 会跳过确认 |
| `video` | `demo.mp4 --title "标题" --tags "技术,演示"` | 上传并投稿视频，有真实公开行为 |
| `housekeep` | `--no-notify` | 会话保洁、日志裁尾与体量检查；默认可能发 QQ 账单 |
| `usage` | 无 | 查看本机记录的今日 token 用量，不是服务商账单 |

### B站预演与真实任务

```bash
.venv/bin/python main.py watch --once --dry-run
```

预演不发布评论、动态或专栏，但会访问网络、调用模型且可能保存报告；不是无副作用的空跑。桌面平台按钮固定单轮，命令行省略 `--once` 才循环执行。正式任务的公开行为受 `[watch]` 与 `[safety]` 控制，不能只凭“启动成功”判断内容已经发布。

### 论文详细知识稿

```bash
.venv/bin/python main.py paper
.venv/bin/python main.py paper /path/to/first.pdf /path/to/second.pdf
```

- 无参数时处理 `papers_dir` 中非 `absorbed` 子树的 PDF；具体目录由 `[ingest].papers_dir` 决定。
- Poppler 读取页数、完整分页文本和嵌入图像列表，按页分块调用模型。
- 每段整理成紧凑证据笔记（研究问题、方法要点、公式、实验数字、术语、局限；提示词目标 350 字符，强制上限 700），写得太长或格式不合格时重新生成一次，仍不合格则如实失败。
- 最终稿开头是一篇不超过 2000 字的全文总结（硬上限），之后是逐段证据笔记附录；超限时重写一次，不截断发布。
- 旧版详细稿按 PDF 内容哈希缓存，不会自动改成新版格式。需要精简版时，把旧稿及其 `.dossier.json` 移出 `reports` 目录后重新处理同一份 PDF。
- 详细稿与 `.dossier.json` 配套保存，记录 PDF/报告哈希、页段覆盖和待核对项；重复输入在校验通过后复用，不覆盖用户改动的稿件。
- 出现乱码、少字页、图像或未恢复公式等阻断项时保留 PDF；稿件可能已保存，但 CLI 会用非零退出码报告需核对。
- 成功处理的内部待处理 PDF 可归入 `absorbed`；外部传入的原件不会因分析被删除。
- 该命令不永久删除原 PDF；旧 `absorbed` 库的升级与清理由桌面知识整理流程处理。

### 日报、主题综述与归档

```bash
.venv/bin/python main.py daily-digest
.venv/bin/python main.py daily-digest --date 2026-10-30
.venv/bin/python main.py distill "CUDA" --max-files 10
```

日报读取当日原笔记、归档来源及已整理档案中保留的来源；主题综述按检索结果选择笔记。长文采用有界分块处理，不简单截取每篇开头；输入及输出清单匹配时可跳过重复生成。

`--prune` **仅将普通原笔记移入 archive，不会删除**，归档继续参与 FTS5 检索；详细稿与其清单保持配套。不要把已有日报当成完整覆盖证明，也不要直接删除整个归档目录。

检索索引只收录正文：详细稿里用于校验的哈希注释和空锚点不进入索引，只有标题而没有内容的节会并入相邻节，不会单独成块。分块规则变更后，下次使用知识库时会按新规则把现有文档重新分块一次（本地资料库通常不到 1 秒），文档编号、收藏和访问时间不变。

## 知识整理与永久清理

当前清理入口在桌面「任务与存储 → 知识整理与释放空间」，没有需要用户手工传文件列表的任意删除命令。

### 阶段一：准备

确认费用后，后端处理可整理的 `papers/absorbed` PDF 和 `reports/archive` 笔记，生成或复用详细稿，再生成专题综述。原归档笔记全文放入保真附录，配套清单保存其哈希及定位范围；此阶段不删除原件。

主题文字只是标题和分析角度，**不是筛选条件**。生成可能需要较多模型请求；单篇有阻断项时该 PDF 保留，其他成功材料仍可出现在计划中。没有可删除材料时不能仅因任务成功就认为空间已释放。

### 阶段二：核对

查看本次计划 ID、保留输出、删除候选、保护原因与可释放字节。核对核心创新、术语、公式、图表、实验和限制，并判断详细稿是否满足自己的使用需要。

当前没有 OCR 或 PDF 图像理解；`pdfimages` 未发现嵌入图像也不能证明矢量图或公式完整。机械哈希/覆盖检查只能验证处理链一致性，不能证明模型总结语义无损。

### 阶段三：确认删除

勾选人工核对并接受细节损失后，二次确认本次计划的文件数量和大小。后端检查：

- 目标只能属于受控的 `data/papers/absorbed` 或 `data/reports/archive`，不接收任意路径；配置目录位于项目 `data` 之外时不执行清理。
- 文件、保留文档与清单哈希仍匹配，笔记有完整附录，PDF 有合格详细稿及专题综述。
- 来源及详细稿没有被新增收藏，路径不是符号链接，也没有并发知识写任务。
- 删除过程保存轻量记录并同步文件系统；中途失败保留未完成文件，可按记录重试。

**删除不可撤销，不进入垃圾桶，也不保留永久原件副本。** 计划变动、断线或预览失效后，GUI 会取消先前核对状态。旧无来源清单的摘要、文件年龄和 `absorbed` 名称本身都不能授权删除。

清理后的档案与来源清单仍是知识库的一部分；如果它们缺失或损坏，后续日报会报告错误，而不是悄悄遗漏旧知识。全文附录会保留原笔记字节，减少独立文件但不必然节省 Markdown 总体积；主要空间收益来自原 PDF。

## 配置参考

完整模板见 [config.example.toml](../config.example.toml)。实际配置只存本机 `config.toml`，不要上传。

| 配置段 | 重点字段与边界 |
|---|---|
| `[llm]` | `base_url / api_key / model / temperature / thinking`；按实际模型能力配置，生成及问答可能产生费用 |
| `[llm_screen]` | 轻量快筛/工具路由；空端点与密钥继承主模型 |
| `[watch]` | `keywords / watch_ups / scan_interval_seconds / candidates_per_day / report_dir`；`post_comment / publish_article / social_sweep` 控制公开行为 |
| `[watch].daily_token_budget` | watch 扫描的预算护栏，不是所有命令和全部模型费用的总开关 |
| `[qq]` | `ws_url / access_token / owner_qq`；`group_whitelist=[]` 表示不限制群；私聊、触发词、冷却与额度另有字段 |
| `[qq].session_rounds` | 当前默认 8；历史只作为上下文，不是无限聊天存档 |
| `[qq].vision_model` | QQ 图片理解模型；空值关闭，不代表 PDF 整理具备视觉能力 |
| `[ingest]` | `papers_dir / max_download / lookback_days / hf_daily_limit / hf_blog`；`ingest --absorb` 可消耗较多额度 |
| `[persona]` | 内联 `name / system_prompt`，或 `file` 指向 `personas/*.toml`；包内非空值覆盖内联值 |
| `[obsidian]` | `vault_path / subfolder / sync`；空路径不会写入当前目录，原件清理不删除 vault 副本 |
| `[housekeep]` | 会话/日志保洁与体积提醒；不自动执行论文永久清理 |
| `[safety]` | 发布标识、轮询与回复限额、每用户/线程限制；请按平台规则保持保守 |

模板中的 `pdf_cache_max_mb / pdf_cache_max_age_days` 来自旧的缓存预览设置；当前详细稿清理以证据、保护项和确认计划为准，不按这些值自动删除。

`GLM_API_KEY` 在 WSL 环境中覆盖主模型密钥；从 Windows 自动启动的 WSL 后端能否继承手动终端中设置的环境变量取决于启动方式，不能假定两个进程共享会话环境。对外发送的聊天或资料范围受所配置模型与平台影响。

## 数据与配套文件

以下内容均可能含个人资料，不应提交 Git：

| 路径 | 用途 |
|---|---|
| `config.toml` | 本机密钥、账号和路径配置 |
| `data/credential.json`、`data/qrcode.png` | B站登录凭据和登录二维码 |
| `data/reports/`、`archive/` | 当前和归档笔记，均参与检索 |
| `*_dossier.md` + `*.dossier.json` | 单篇详细稿和校验清单，不要拆开删除 |
| `distill_*.md` + `*.sources.json` | 日报/主题综述与来源记录 |
| `distill_collection_*.md` + `*.collection.json` | 专题综述、原笔记全文附录及定位清单 |
| `data/papers/`、`absorbed/` | 待处理和已归档的论文原件 |
| `data/retention/` | 整理计划、删除进度及来源恢复所需记录 |
| `data/knowledge.sqlite3` | 文档台账、收藏标记与 FTS5 索引；包含资料内容，不是可公开的空缓存 |
| `data/desktop.sqlite3` | 桌面任务、问答历史和请求去重信息 |
| `data/desktop-connection.json` | 本机 API 连接凭据；不可公开 |
| `data/desktop_imports/` | 桌面导入原始内容；不属于当前 absorbed/archive 清理目标 |
| `data/token_usage.sqlite3` | 并发安全的模型用量账本；旧 `token_usage.json` 仅迁移一次并保留 |
| `data/ingest_seen.json`、`memory.json` | 抓取去重与运行配额，删除可能导致重复处理 |
| `data/qq_sessions.json`、`qq_profiles.json` | QQ 上下文及历史摘要 |
| `data/comment_history.json`、`dynamic_history.json` | 已发布内容及社交回访记录 |
| `run.log`、`qq.log` | 平台运行日志，可能含用户内容 |

Windows 设置和小型日志位于 Qt 的用户应用数据目录；全局平台锁和状态位于 WSL 的 `~/.local/state/sprite/platforms/`。锁由进程退出释放，不用删除锁文件解锁。

## 本地桌面 API

API 固定用于本机客户端，绑定 `127.0.0.1:47615`，要求 Bearer 认证并检查 Host/Origin。以下是接口索引，不是无需确认的操作建议：

| 接口 | 用途 |
|---|---|
| `GET /v1/status` | 后端版本、知识与存储概况 |
| `GET /v1/documents`、`GET /v1/search` | 文档及本地检索 |
| `POST /v1/chat` | 带稳定 `request_id` 的异步聊天 |
| `GET /v1/tasks`、`GET /v1/tasks/{id}` | 查询真实任务结果 |
| `POST /v1/tasks` | 允许的日报、摄取、论文任务 |
| `POST /v1/import` | 校验文件类型、大小与内容后导入 |
| `POST /v1/documents/{id}/pin` | 收藏保护 |
| `GET /v1/platforms` | 平台状态 |
| `POST /v1/platforms/{qq或bilibili}/{start或stop}` | 需 `confirm:true`；B站启动默认预演 |
| `GET /v1/storage/preview` | 读取整理计划与候选，不生成或删除 |
| `POST /v1/storage/prepare` | 需确认费用，生成详细稿与综述任务 |
| `POST /v1/storage/cleanup` | 需 `confirm:true / reviewed:true / plan_id`，重新校验后执行清理 |

不要分享 `--connection` 命令输出，它包含连接 token。此服务不提供公网部署接口或任意 shell 路由。

## 测试

WSL：

```bash
.venv/bin/python -B -m unittest discover -s tests -p 'test_*.py'
```

Windows PowerShell，使用 README 中配置好的 `$Python` 和 `$Source`：

```powershell
& $Python "$Source\tools\desktop\app.py" --smoke-test
& $Python "$Source\tools\test_desktop_ui.py" --screenshots D:\sprite-test-artifacts
```

UI 测试会打开临时真实窗口，使用假服务和临时数据；正常流程不启动真实平台、不调用真实模型、不打开管理页或删除私人资料。当前验证基线为 234 项离线测试；测试中的错误响应是刻意覆盖的分支，不代表每条警告都是真实服务故障。

发布前同时检查暂存区和提交内容，确保未包含运行数据、真实配置、私钥、token、个人路径、手动清理记录、截图和构建产物；默认素材与脱敏测试数据可以随源码发布。
