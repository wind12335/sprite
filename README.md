<p align="center">
  <img src="assets/sprite_icon.png" width="160" alt="sprite"/>
</p>

# sprite

Windows 桌宠与本地知识工作台，连接 WSL 中的 Bilibili、QQ 和论文知识库。

当前功能基线为 **v0.4.0**：Windows 使用 **PySide6 / Qt Quick** 提供交互，WSL 保留模型调用、平台适配、资料与索引。可构建单文件 `SpriteDesktop.exe`，但它**不是脱离 WSL 的独立后端**。

仓库只提供源码、配置模板、测试和默认素材；实际配置、账号凭据、聊天记录、论文、报告及本机 EXE 不随源码上传。默认人设可替换，模型通过 OpenAI 兼容接口配置；具体模型可用性与套餐用途以服务商说明为准。

## 本次更新

- **五页工作台**：聊天、知识库、任务与存储、平台、设置；透明桌宠、拖动、托盘、勿扰及窗口位置恢复。
- **平台启停**：确认启动或停止 QQ/B站；同一 WSL 用户下，桌面与命令行入口共同限制每个平台一个实例。B站桌面入口默认单轮预演。
- **认证提示**：OneBot 握手返回 401/403 时停止无效重试，并按故障事件打开一次本机 NapCat 管理页；不会在 URL 中携带 token。
- **归档也能搜索**：SQLite FTS5 增量索引，中英文术语、论文编号与完整分块检索；收藏资料受清理保护。
- **论文总结有字数上限**：逐页提取紧凑证据笔记，据此写一篇不超过 2000 字的全文总结（贡献、核心创新、方法、实验结论、局限）；证据笔记作为附录保留并逐段校验哈希。视频解析报告同样不超过 2000 字，超限重写而不是截断。
- **确认后释放空间**：先生成详细稿和专题综述，归档笔记全文保存在合并档案附录中；核对并二次确认后，才删除本次计划覆盖的原件。
- **可靠性改进**：有界 QQ 消息处理、发送确认后记账、SQLite token 用量账本、桌面聊天请求去重、失败与截断显式反馈。

```text
Windows 桌宠 / 工作台
        │ 本机 HTTP + Bearer 认证
        ▼
WSL: sprite.desktop
  ├─ 知识问答、文档导入与后台任务
  ├─ 平台控制 → QQ 适配器 → 已登录的 NapCat
  │           └ B站 watch → 已保存的 B站登录凭据
  ├─ SQLite FTS5 知识索引与用量记录
  └─ 详细论文稿 → 专题综述与原文附录 → 核对 → 确认清理
```

## 1. 准备 WSL 后端

需要 WSL2 / Ubuntu、Python **3.11 或更新版本**、支持 FTS5 的 SQLite，以及 Poppler。Ubuntu 22.04 的系统 Python 可能低于要求，请先准备合适的 Python，不要覆盖系统解释器。

以下命令在 **WSL 终端**执行；示例使用 Python 3.11，已有较新版本时可替换解释器名称：

```bash
mkdir -p ~/workspace
cd ~/workspace
git clone --branch feat/desktop-knowledge-retention-v0.4 https://github.com/wind12335/sprite.git
cd sprite
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
sudo apt install poppler-utils
```

从 `config.example.toml` 创建本机 `config.toml`，已有实际配置时不要覆盖；至少核对：

| 配置 | 用途 |
|---|---|
| `[llm]` 的 `base_url / api_key / model` | 问答、论文与综述模型；也可用 WSL 环境变量 `GLM_API_KEY` 覆盖主模型密钥 |
| `[llm_screen]` | 快筛及工具路由模型；空端点和密钥继承主模型 |
| `[watch]` | 关键词、订阅 UP、公开发布开关和限额 |
| `[qq]` 的 `ws_url / access_token / owner_qq` | NapCat 通道及主人识别 |
| `[qq].group_whitelist` | 建议先限制为测试群；空列表表示不限制群号，不是禁止群聊 |
| `[obsidian].vault_path` | 可选；空值表示不启用同步 |

没有模型密钥也能连接桌面 API、查看和检索已有知识；需要模型的操作会报告缺少配置。首次使用请先阅读模板中的发布开关和额度设置。

## 2. 在 Windows 启动桌宠

### 从源码运行或构建 EXE

以下示例在 **Windows PowerShell** 执行，推荐 Windows Python 3.11；将 `<linux-user>` 和发行版改成自己的实际值。构建环境、临时目录与产物均放到 D 盘示例目录，和 WSL 的 `.venv` 分开：

```powershell
$Source = "\\wsl.localhost\Ubuntu-22.04\home\<linux-user>\workspace\sprite"
py -3.11 -m venv D:\sprite-build\.venv
$Python = "D:\sprite-build\.venv\Scripts\python.exe"
& $Python -m pip install -r "$Source\tools\requirements-desktop.txt"

New-Item -ItemType Directory -Force D:\sprite-build\tmp | Out-Null
$env:TEMP = "D:\sprite-build\tmp"
$env:TMP = $env:TEMP

& $Python "$Source\tools\desktop\app.py"
# 或构建单文件 EXE，输出目录不能已有同名 EXE：
& $Python "$Source\tools\build_desktop.py" --output D:\sprite-dist\v0.4.0
```

构建完成后输出目录里会有两个文件：`SpriteDesktop.exe` 和 `SpriteDesktop.exe.sha256`。EXE 包含 GUI 依赖和默认素材，不包含 WSL 后端、实际配置、凭据或知识库。

**关于代码签名与 SmartScreen**：本项目没有代码签名证书，Windows 首次运行会显示"Windows 已保护你的电脑"。这是未签名程序的正常现象，不是文件损坏。正确做法：

1. **先校验再运行**。发布者应把 `.sha256` 与 EXE 经不同渠道给出（例如 EXE 走网盘、哈希值写在 GitHub Release 说明里）。拿到后任选其一核对：
   ```powershell
   # 方式一：仓库自带的校验器（读 EXE 旁的 .sha256）
   py -3.11 "\\wsl.localhost\<发行版>\home\<用户>\workspace\sprite\tools\build_desktop.py" verify D:\sprite-dist\v0.4.0\SpriteDesktop.exe
   # 方式二：不依赖任何脚本，手动比对
   Get-FileHash D:\sprite-dist\v0.4.0\SpriteDesktop.exe -Algorithm SHA256
   ```
   输出的哈希必须与发布页给出的值逐字符一致，否则**不要运行**。
2. 校验通过后，在 SmartScreen 提示里点"更多信息 → 仍要运行"。请只对自己校验过的构建这样做，不要为了省事关闭系统防护。
3. 校验只能证明"文件与某次构建一致"，**不能证明发布者身份**——哈希值本身要来自你信任的渠道。

### 首次连接

1. 在 Windows 打开 EXE，进入「设置」。
2. 填写实际 WSL 发行版和 Linux 项目绝对路径，例如 `/home/<linux-user>/workspace/sprite`；公开源码中的项目路径默认留空。
3. 点击「连接后端」：优先复用服务，否则通过项目 `.venv/bin/python` 启动 `sprite.desktop`。
4. 服务使用 `127.0.0.1:47615`；先在「知识库」检索一个已有术语，再尝试问答。

无需为桌宠安装 Windows 端模型 SDK。GUI 偏好与小型日志写入 Windows 用户应用数据目录；单文件 EXE 的临时解包位置由系统临时目录决定，并不因 EXE 放在 D 盘就完全不使用 C 盘。

关闭工作台可从桌宠或托盘重新打开；**退出桌宠不会停止 WSL API、QQ 或 B站任务**。本程序不自动安装开机自启或定时任务。

## 3. 连接 QQ 与 Bilibili

### QQ / NapCat

按 [NapCat 文档](https://napcat.napneko.icu/) 安装协议端，启动并登录测试 QQ，启用 OneBot v11 **正向 WebSocket**，默认端口 `3001`。项目 `[qq].access_token` 必须和该 WebSocket 服务的 token 一致。

- **WebUI token**：登录 NapCat 管理网页使用。
- **OneBot token**：sprite 连接消息通道使用；两者不能混用。
- 桌宠「平台 → QQ → 启动」只启动 sprite 的 QQ 适配器，**不会安装或启动 NapCat，也不会代替扫码登录**。
- 默认管理页为 `http://127.0.0.1:6099/webui`；401/403 会触发一次自动打开，普通网络断线或 QQ 掉线会显示不同状态。
- QQ 可真实回复消息并消耗模型额度；先用主人账号私聊 `/状态`，再在测试群验证。

### Bilibili

先在 WSL 登录并检查身份：

```bash
cd ~/workspace/sprite
.venv/bin/python main.py login
.venv/bin/python main.py status
```

然后使用「平台 → Bilibili → 启动」。默认勾选「预演」，执行单轮 `watch --once --dry-run`：不公开发送，但仍会访问网络、调用模型，并可能保存笔记。取消预演并确认后，可能按配置发布评论、动态、专栏及社交回复；单轮结束进程退出。

平台页显示状态、PID、错误和停止按钮。发现旧版重复实例时会阻止新增并报告冲突，不会擅自批量杀进程。**不要删除正在使用的锁文件，也不要把锁文件内容直接当 PID 执行 kill。**

更多连接与升级排错见 [启动手册](docs/STARTUP.md)。

## 4. 知识整理与清理

在「任务与存储」中使用「知识整理与释放空间」：

1. **生成详细知识稿与综述**：确认模型费用；主题用于分析角度，不是文件过滤条件。处理已归档 PDF 和旧归档笔记，此阶段不删除原件。
2. **核对预览**：查看保留输出、删除候选、保护原因和可释放字节；重点检查创新、术语、公式、图表、实验及限制。
3. **明确确认删除**：勾选人工核对，再确认本次计划。后端重新检查内容哈希、保留证据、收藏状态和允许目录。

重要边界：

- 当前 PDF 提取依赖 `pdftotext / pdfinfo / pdfimages`，**没有 OCR 或完整视觉理解**；空白/乱码、嵌入图像及模型指出的缺失会阻止对应 PDF 清理。
- 没有检测到图像也不等于矢量图、公式和语义无损，详细稿仍需人工核对。
- 原笔记全文附录与来源清单用于清理后的检索和日报来源恢复，不要单独删除这些配套文件。
- 旧日报、目录名 `absorbed` 或文件年龄都不是充分的删除依据；`distill --prune` 只是归档，不是永久删除。
- 删除不进入垃圾桶、不可撤销、不保留永久副本；失败或来源变化时拒绝继续，已开始的部分清理可重试。
- 清理只针对本项目 `data` 范围内的受控目录，不会清理外部 PDF、Obsidian 库、NapCat 缓存或系统文件。
- 全文附录主要减少散落文件，不保证 Markdown 总字节数降低；主要空间收益来自确认删除 PDF。

## 常用命令与测试

WSL 项目目录内：

```bash
.venv/bin/python main.py watch --once --dry-run
.venv/bin/python main.py qq
.venv/bin/python main.py ask "KV Cache 的作用是什么"
.venv/bin/python main.py paper
.venv/bin/python main.py ingest --absorb
.venv/bin/python main.py daily-digest
.venv/bin/python main.py distill "CUDA" --max-files 10
.venv/bin/python main.py usage
.venv/bin/python -B -m unittest discover -s tests -p 'test_*.py'
```

发布前已通过 **234 项离线回归**、原生 GUI 交互测试、EXE 冒烟测试和真实 WSL 只读连接验证；这些验证不等于真实账号发言或真实模型内容质量验证。完整参数、数据目录与测试方式见 [使用手册](docs/USAGE.md)，后续计划见 [ROADMAP](docs/ROADMAP.md)。

旧 Tkinter 客户端已移除。`scripts/start.sh|stop.sh` 现在只是 `PlatformManager` 的薄封装，与桌面平台页共用同一套单实例和停止语义；`scripts/platform.py status|start|stop` 可直接在命令行查看和操作平台。

## 隐私与风险

- `config.toml`、整个 `data/`、日志、个人头像与 NapCat 数据不应提交；`.gitignore` 不能替代对已跟踪文件和暂存区的审核。
- 资料存储在本机，但执行模型问答、解析或总结时，相关文本会发送给所配置的模型服务商；本地存储不等于离线模型或零外发。
- 使用前了解平台协议、自动化与生成内容标识要求；非官方平台接入可能受到限流、冻结或封号，建议测试账号、群白名单和保守频率。
- 不在聊天、截图、日志或仓库中公开 token、二维码与会话凭据；不要将桌面 API 暴露到公网。

## License

[MIT](LICENSE)。使用者需自行管理模型费用、内容责任及平台账号风险。
