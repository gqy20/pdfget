# PDFGet - 智能文献搜索与批量下载工具

![PyPI](https://img.shields.io/pypi/v/pdfget) ![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue) ![License](https://img.shields.io/pypi/l/pdfget)

智能文献搜索与批量下载工具，支持高级检索和并发下载。

## 0.1.6 更新

- **统一公开入口**：`PDFDownloader` 只暴露 `download_paper(record)`、`PaperSearcher` 只暴露 `search_papers(query, limit, source)`，所有内部支撑（按源分派、文件 IO、原始 API 调用）一律下划线化。
- **`LocalPDFStore`**：新增独立模块 `src/pdfget/storage.py`，把本地 PDF 存档职责（路径解析、存在性、流式写入、列表、清理、统计）从 `PDFDownloader` 中分离。
- **`execute_download_plan`**：`download_service.py` 拆出"输入 plan → 实际下载"纯函数 `execute_download_plan`，CLI workflow 不再复制 façade 逻辑，统一通过它驱动 `UnifiedDownloadManager`。
- **Python API 增加一个可注入钩子**：低层 `LocalPDFStore` 可被外部脚本直接调用（路径、写入、列表、清理、`cache_info()`），便于把 PDF 存档接入更大的工作流。
- **测试套重组**：按"单一公开入口"重写 `test_searcher.py / test_downloader.py / test_arxiv_* / test_integration_pmc_oa.py`；新增 `test_storage.py`；新增公共表面哨兵测试，盯死未来添加新 public 方法的回归。

## 0.1.5 更新

- 新增完整的 arXiv 搜索与下载链路，支持 `-S arxiv` 搜索、直接下载 arXiv PDF，以及通过 `-m "2301.12345"` 这类输入直接触发下载。
- 新增 `-S all` 联合搜索模式，可同时检索 PubMed、Europe PMC 和 arXiv。
- 新增标准化论文记录 schema，以及 schema-first 的 JSON 搜索/下载输出，便于脚本、Agent 和自动化系统稳定消费。
- `--format json` 模式下的日志统一输出到 `stderr`，`stdout` 保持为单一 JSON payload。
- 并发下载结果现在按输入顺序稳定返回，即使存在重复 `PMCID`、`DOI` 或 `arXiv ID` 也不会串位。
- 补齐 arXiv、JSON 输出和统一输入链路的回归测试，并同步清理类型检查与测试基线。

### JSON 输出示例

```bash
# 机器可读搜索输出
pdfget -s "vision transformer" -S arxiv --format json > search.json

# 机器可读下载输出
pdfget -s "vision transformer" -S arxiv -d --format json > download.json
```

在 `0.1.5` 中，以上命令生成的 `search.json` / `download.json` 只包含合法 JSON，日志信息会写入 `stderr`。

### 新能力速览

```bash
# 同时搜索 PubMed + Europe PMC + arXiv
pdfget -s "large language model" -S all -l 30

# 直接下载 arXiv ID
pdfget -m "2301.12345" -d
```

## 项目概述

PDFGet 是一个专为科研工作者设计的智能文献获取工具，集成 PubMed、Europe PMC、arXiv 等常用学术数据源。

### 核心特性

- 🔍 **智能搜索** - 支持高级检索语法，精确查找文献
- 📥 **批量下载** - 自动下载开放获取 PDF，支持并发
- 🌐 **OA 自动解析** - DOI 文献自动经 Unpaywall / OpenAlex 解析开放获取副本
- 📋 **混合输入** - 支持 CSV 文件与命令行中的 PMCID/PMID/DOI/arXiv ID 混合下载
- 🎯 **PMC 过滤** - 使用 `pubmed pmc[sb]` 确保 100% 可下载
- 🧠 **arXiv 支持** - 支持按 `-S arxiv` 搜索并直接下载 arXiv PDF
- 💾 **智能缓存** - 避免重复下载，提升效率

## 快速开始

### 知网浏览器下载

支持知网文章详情链接、旧版详情链接和 `link.cnki.net/urlid/…`，可直接传入 `-m` 或放在 CSV 的 URL 列中。知网链接自动走专用浏览器通道，不要求文章有 DOI。需要已授权的机构访问环境；默认复用项目配置的可见浏览器持久 profile，也可通过 `PDFGET_BROWSER_CDP` 连接已启动调试端口的浏览器。

```powershell
# 项目环境启用可选浏览器依赖
uv sync --extra browser

# 正文与全部增强出版附件
uv run pdfget -m "https://link.cnki.net/urlid/11.3495.R.20250226.1720.003" --with-supplements -o data/cnki

# 只下载附件；不会下载正文
uv run pdfget -m "https://link.cnki.net/urlid/11.3495.R.20250226.1720.003" --supplements-only -o data/cnki

# 正文默认 auto：页面有 PDF 时选 PDF，否则选 CAJ。可明确指定格式。
uv run pdfget -m "知网文章详情链接" --cnki-format caj -o data/cnki

# 可选：复用已经开启 CDP 的浏览器。仅设置地址不会为普通 Chrome 开启调试端口。
$env:PDFGET_BROWSER_CDP = "http://127.0.0.1:9222"

# 续跑需使用原输出目录，校验并跳过已完成文件
uv run pdfget --resume data/cnki/run_summary.json -o data/cnki
```

- 正文保存在 `输出目录/cnki/<原生文献身份哈希>/`，多附件保存在 `输出目录/supplements/cnki_<哈希>/`；分别保存文章状态和附件清单。文件名包含稳定身份哈希，同名附件不会覆盖。
- 通过完整附件接口发现所有附件，包括页面“更多”后面的文件。正文与附件分别记录结果；单个文件失败不会丢弃已完成文件。
- Chrome 出现“下载多个文件”提示时，请手动点击“允许”。程序只点击当前入口一次，记录 `waiting_permission` 并等待下载事件，暂停后续文件；不会修改浏览器权限设置。默认普通下载事件等待 15 秒、权限等待 120 秒，可通过 `PDFGET_CNKI_DOWNLOAD_WAIT` / `PDFGET_CNKI_PERMISSION_WAIT` 调整。
- 原生权限提示不能通过网页 DOM 可靠读取：有文件响应但尚无下载事件时记为 `waiting_permission`；连文件响应也未确认时记为 `waiting_download`，提示检查网络、下载页面及权限，不擅自认定原因。等待超时会保存可续跑状态，关闭本次打开的下载页，防止迟到请求与重试重复下载；再次续跑时，请在等待窗口内处理提示。
- 登录或人工验证未完成会记录 `needs_login` / `needs_verification` 并保留窗口等待，等待时长由现有 `PDFGET_BROWSER_VERIFY_TIMEOUT` 控制（默认 120 秒）。超时后暂停本批后续知网任务，其他来源仍可继续；完成验证后可续跑。
- 链接失效时返回文章页重新发现入口，单个文件每轮最多刷新重试一次；最终下载票据不保存为永久文件链接。续跑先检查大小、SHA-256 和文件签名；损坏、丢失或失败项才重新下载。
- HTTP 200、页面点击成功和网络里的导航中断都不作为成功依据。只有浏览器完成下载、文件实际保存且格式检查通过才标记成功。CAJ 保留原格式，不冒充 PDF；PDF 检查文件头与 EOF，Office/ZIP 检查压缩容器。

本功能不提供知网检索、不绕过登录/验证码/付费权限；只传 DOI 的现有 PMC、官网与浏览器流程保持原有行为。不同机构订购范围和知网页面变化仍可能影响可用性。

### 安装

```bash
# 使用 pip 安装
pip install pdfget

# 使用 uv 安装（推荐）
uv add pdfget
```

### 5分钟上手

```bash
# 1. 搜索并下载 20 篇癌症相关文献
pdfget -s "cancer AND pubmed pmc[sb]" -l 20 -d

# 2. 从 CSV 文件批量下载
pdfget -m pmcids.csv -c pmcid -d

# 3. 下载单个文献
pdfget -m "PMC5764346" -d

# 4. 搜索并下载 arXiv 论文
pdfget -s "vision transformer" -S arxiv -l 20 -d

# 5. 查看统计信息（不下载）
pdfget -s "machine learning" -l 100
```

## 常见使用场景

### 场景1：搜索并下载可下载的文献

使用 PMC 过滤器确保所有结果都能下载：

```bash
# 搜索并下载 50 篇机器学习相关的 PMC 收录文献
pdfget -s "machine learning AND pubmed pmc[sb]" -l 50 -d -o my_papers
```

### 场景2：CSV 批量下载

从 CSV 文件批量下载 PMCID：

```bash
# CSV 文件格式：
# pmcid
# PMC5764346
# PMC5761748
# ...

# 执行下载
pdfget -m pmcids.csv -c pmcid -d -t 5
```

### 场景3：统计开放获取情况

了解某个领域的开放获取比例：

```bash
# 统计癌症免疫疗法文献的 PMCID 情况
pdfget -s "cancer immunotherapy" -l 1000
```

### 场景4：混合标识符下载

支持 PMCID、PMID、DOI、arXiv ID 混合输入：

```bash
# 单个或多个标识符
pdfget -m "PMC123456"
pdfget -m "PMC123456,38238491,10.1186/s12916-020-01690-4,2301.12345" -d
```

### 场景5：arXiv 搜索与下载

适合机器学习、计算机视觉、LLM 等论文的快速获取：

```bash
# 搜索 arXiv
pdfget -s "large language model reasoning" -S arxiv -l 20

# 直接下载 arXiv PDF
pdfget -s "diffusion model" -S arxiv -l 10 -d

# 也可以直接用 arXiv ID 下载
pdfget -m "2301.12345" -d
```

## 安装

### 系统要求
- Python 3.12 或更高版本
- 推荐 uv 包管理器

### 安装方法

```bash
# 从 PyPI 安装
pip install pdfget

# 从源码安装
git clone https://github.com/gqy20/pdfget.git
cd pdfget
pip install -e .
```

### 使用 uv 运行

```bash
uv run pdfget -s "machine learning" -l 20
```

## 核心参数

### 必需参数（三选一）
- `-s QUERY` - 搜索文献
- `-m INPUT` - 批量输入（CSV文件/标识符）
- `--resume REPORT_OR_PLAN` - 从运行报告重试失败项，或从下载计划继续执行
- `-S SOURCE` - 选择搜索数据源

### 常用参数
- `-d` - 下载 PDF（默认为统计模式）
- `-l NUM` - 处理数量（默认 200）
- `-t NUM` - 并发线程数（默认 3）
- `--delay SEC` - 下载延迟秒数（默认 1.0）
- `--dry-run` - 只生成搜索结果和下载计划，不实际下载
- `-o DIR` - 输出目录（默认 data/pdfs）
- `-v` - 详细输出

### 数据源选择
- `-S pubmed` - PubMed（默认）
- `-S europe_pmc` - Europe PMC
- `-S arxiv` - arXiv
- `-S openalex` - OpenAlex（全学科 2.5 亿+ 索引，语义搜索；结果带 PMCID 的直接走 PMC 下载路由）
- `-S both` - 同时使用 PubMed + Europe PMC
- `-S all` - 同时使用 PubMed + Europe PMC + arXiv

### API 配置（可选）
- `-e EMAIL` - NCBI API 邮箱
- `-k KEY` - NCBI API 密钥

**获取 API 密钥**：访问 [NCBI 账户设置](https://www.ncbi.nlm.nih.gov/account/settings/)

### OA 解析配置（可选）

对没有 PMCID 的 DOI 文献，PDFGet 会在计划阶段自动查询 [Unpaywall](https://unpaywall.org/) 和 [OpenAlex](https://openalex.org/) 寻找合法开放获取副本（默认开启，无需密钥）：

- `PDFGET_OA_EMAIL` - OA 解析联系邮箱（Unpaywall 必需；未设置时回退到 NCBI 邮箱 / `-e` 参数）
- `PDFGET_OA_RESOLVER` - 设为 `0` 可整体关闭 OA 解析
- `PDFGET_S2_API_KEY` - [Semantic Scholar](https://www.semanticscholar.org/product/api#api-key-form) 免费 API key（可选，作为第三解析源；未配置时该源不参与）

```bash
# 推荐：配置邮箱后 Unpaywall 也会参与解析
export PDFGET_OA_EMAIL="you@example.com"
```

### 本地 Zotero 文库联动（zot CLI）

通过 [`zot`](https://github.com/) CLI 读取本地 Zotero 文库（**无需 Zotero 桌面端运行**），
建立 DOI → 本地 PDF 索引，三处生效：

```bash
# 下载：本地已有 → 直接复制到输出目录（零网络）
pdfget -m dois.csv -c doi -d -o pdfs

# 科研通提交：本地已有一律跳过（不浪费积分）
pdfget --ablesci-submit -m pdfs/failed_dois.csv -o pdfs

# 科研通应助：本地已有且确认为 OA → 直接上传（秒传，跳过网络解析）
pdfget --ablesci-assist -o pdfs
```

- 索引命令：`zot item find --has-pdf --full --json --all`，缓存 1 小时
  （`~/.cache/pdfget/zot_index.json`，`PDFGET_ZOT_TTL` 可调）
- 未安装 zot CLI 时该项能力自动关闭，不影响其他功能
- 应助上传只做 **OA 确认** 的文献：订阅 PDF 再分发违反订阅协议

### 浏览器下载通道（机构订阅 / 校园网 IP）

付费墙文献在 OA 解析失败后，可用真实浏览器打开 DOI 落地页取 PDF——
访问权来自你的机构订阅或校园网 IP，工具只负责自动化取件：

```bash
pip install "pdfget[browser]"

# 方式一：自动启动浏览器（部分出版社的 Cloudflare 会拦截自动化浏览器）
set PDFGET_BROWSER_DOWNLOAD=1
pdfget -m dois.csv -c doi -d

# 说明：自动化启动会被 Cloudflare 挑战，工具会自动等待其通过（实测约 20 秒）；
# 若 PDF 地址被重定向回摘要页，说明当前网络无订阅权限（需校园网/VPN 或 CARSI）。

# 方式二（推荐，绕过风控）：先以调试端口启动你自己的 Chrome
#   chrome.exe --remote-debugging-port=9222
# 然后让 pdfget 连接它（使用你的真实浏览器指纹与登录态）
set PDFGET_BROWSER_CDP=http://127.0.0.1:9222
set PDFGET_BROWSER_DOWNLOAD=1
pdfget -m dois.csv -c doi -d
```

- 取件流程：同主机 `/doi/pdf/` 优先（Cloudflare 的 cf_clearance 按主机下发）→
  浏览器真实网络栈导航 → CDP 拦截响应体；`context.request` 只作无风控时的快路径
- 需让流量走机构出口（关闭代理 TUN / 或加 DIRECT 规则），系统代理会被自动绕过
- 遇到需要点击的人机验证（Cloudflare Turnstile）：窗口会弹到前台并提示你点一下，
  通过后自动继续；验证结果保存在持久 profile（`~/.config/pdfget/browser_profile`），
  同一出版社后续一般无需重复点击（超时可用 `PDFGET_BROWSER_VERIFY_TIMEOUT` 调整）
- 仅用于**个人**科研取用；机构订阅 PDF 不可再分发给他人（因此不能用于科研通应助）
- 仅在 OA 解析（Unpaywall/OpenAlex/S2/预印本）全部失败后作为末位兜底
- `--source-priority ... ,browser` 可显式控制它在优先级中的位置

### 科研通文献求助通道（可选兜底）

对 OA 解析和 PMC 都拿不到的付费墙文献，PDFGet 支持通过你自己的
[科研通](https://www.ablesci.com)（AbleSci）账号发布文献求助（每篇消耗 10 积分，
AI 机器人约 1 分钟自动应助），并在完成后自动收货下载。

```bash
# 1. 安装可选依赖（自动登录用，未安装时降级为手动粘贴 Cookie）
pip install "pdfget[ablesci]"

# 2. 登录：弹出浏览器窗口，你在页面里正常登录，工具自动提取并保存会话
pdfget --ablesci-login

# 3. 把失败的 DOI 提交为求助（低频串行，单次最多 10 篇）
#    下载结束后会自动在输出目录生成 failed_dois.csv，可直接回喂：
pdfget --ablesci-submit -m pdfs/failed_dois.csv -o pdfs

# 4. 稍后收货：下载已完成的 PDF（完结后文件仅保留 24 小时！）
pdfget --ablesci-collect -o pdfs

# 应助模式：扫描大厅，为可交付挂单上传文献赚积分（单次最多 3 单）
pdfget --ablesci-assist -o pdfs

# 登出（删除本地凭据）
pdfget --ablesci-logout
```

说明与约束：

- **默认关闭**：未配置凭据时该通道完全不存在，不影响其他功能
- 凭据只保存浏览器会话 Cookie（`~/.config/pdfget/ablesci.json`，0600），
  密码全程只输入到浏览器窗口，绝不经过 CLI
- 内置合规护栏：相邻提交间隔 ≥60 秒、单次运行最多 10 篇、逐单明示积分消耗
- 环境变量 `PDFGET_ABLESCI_COOKIE` 可替代凭据文件（CI 场景）
- 收货时，每份文件均从账号的 `/my/point` 页面读取当前积分：确认余额 ≥500 时优先请求免费高速通道；余额不足、登录失效、网络失败或无法识别余额时使用普通通道，不自动使用扣分高速下载。高速令牌获取失败会尝试普通通道。积分门槛依据[官方高速下载说明](https://www.ablesci.com/post/detail?id=Rbkyx7)，发布求助的悬赏积分另计。
- 默认下载线路超时时，可用 `PDFGET_ABLESCI_FILE_SERVER` 指定下载页 `normalServers` 中的普通线路 ID；只收取已有求助，无需重新发布。
- **风险自担**：脚本化求助并非官方接口，请仅用个人账号、低频使用；
  批量求助需 1000+ 积分（平台规则），违规发布可能导致封号

## 使用示例

### 科研通补充附件求助与收货

附件下载会另外生成 `failed_supplements.json`（`supplement_requests.v1`），包含 DOI、官网页、附件名称、失败原因和原清单路径。正文失败清单仍为 `failed_dois.csv`，两者独立。每次运行会刷新本次附件失败清单，成功后写为空清单。

```bash
# 1. 先从官网获取附件，保存缺失清单
uv run pdfget -m dois.csv --supplements-only -o pdfs

# 2. 预览附件求助，不登录、不发布、不扣积分
uv run pdfget --ablesci-submit --request-kind supplements -m pdfs/failed_supplements.json -o pdfs --dry-run

# 3. 明确提交附件专用求助（默认每条悬赏 10 积分）
uv run pdfget --ablesci-submit --request-kind supplements -m pdfs/failed_supplements.json -o pdfs

# 4. 收货；重复执行会验证并复用已经下载的附件
uv run pdfget --ablesci-collect -o pdfs

# 多个不同应助候选时，查看 ablesci_state.json 的 candidates，明确选择
uv run pdfget --ablesci-collect -o pdfs --assist-file-id FILE_ID
# 可重复提供 --assist-file-id，选择多个交付文件
```

只有 DOI、尚未建立附件清单时，可提供具体说明与官网页：

```bash
uv run pdfget --ablesci-submit --request-kind supplements -m "10.1234/example" --supplement-note "需要 Supplementary Information PDF 与 Table S1，不需要正文" --official-url "https://publisher.example/article" -o pdfs
```

无可核对附件名称且没有明确说明的记录会提示补全，避免把“页面尚未识别”误当成确实存在的缺失附件。正文与补充材料分开发布，附件提交不会被本地已有正文或 OA 正文快检跳过。原正文命令保持默认 `--request-kind paper`。

状态文件继续使用 `ablesci_state.v1`：正文保留 DOI 键，附件使用 `supplements:<doi>` 键。请求结果不确定时记为 `submission_unknown`，后续提交不会重复发单，应先核对平台；单号未识别的已提交附件请求可在收货时通过平台列表重新关联。

附件交付使用通用下载、临时文件、校验和失败重试，保存到 `supplements/doi_<哈希>/ablesci/<求助单号>/manifest.json` 及同目录文件。支持 PDF、Excel、Word、CSV、ZIP 等格式；ZIP 只校验和记录成员，不自动解压。单包超过 5000 个成员或总解压体积 512 MiB 时留待人工核对。不同应助人的多个候选不会默认全部下载；同一已识别交付 ID 下的多个文件会一起处理。

下载及所需附件核对全部完成后才自动采纳；部分失败记为 `partial`，再次收货只补下载未完成项。文件名/ZIP 成员不能唯一匹配、校验不符或附件范围未知时保留文件并记录 `needs_review`，可到详情页核对并采纳；已在平台确认的交付可再次收货完成本地记录。采纳接口失败记为 `awaiting_acceptance`，再次收货可重试。这里的文件名、格式及校验核对不等于内容语义核验。

与原清单精确匹配的文件会写入 `fulfillment` 来源信息，保留原官网 URL；ZIP 交付会额外记录 `archive_member`。后续官网/PMC 续跑会验证本地交付文件并复用。ZIP 内文件仍通过 ZIP 路径及成员名定位。请使用同一输出目录，以便安全核对路径和复用文件。

过期附件请求写入 `resubmit_supplements.json`，只能用附件提交命令重新发布，不会混入正文的 `resubmit_dois.csv`。正文和附件收货可在同一次 `--ablesci-collect` 中处理。

### 基础搜索和下载

```bash
# 搜索并显示 PMCID 统计
pdfget -s "cancer immunotherapy" -l 100

# 搜索并下载 PDF
pdfget -s "cancer immunotherapy AND pubmed pmc[sb]" -l 20 -d

# 搜索并下载 arXiv PDF
pdfget -s "vision transformer" -S arxiv -l 20 -d

# 跨三个数据源联合搜索
pdfget -s "large language model" -S all -l 30

# 指定输出目录
pdfget -s "machine learning" -l 50 -d -o ~/papers

# 仅预览下载计划，不实际下载
pdfget -s "vision transformer" -S all -l 30 -d --dry-run
```

### CSV 批量下载

```bash
# 自动检测列名
pdfget -m identifiers.csv -d

# 指定列名
pdfget -m data.csv -c pmcid -d -t 5

# 直接下载 arXiv ID
pdfget -m "2401.01234,2301.12345" -d

# 调整下载速度
pdfget -m pmcids.csv -d --delay 0.5
```

### PMC / DOI 官网补充附件下载

使用 `--with-supplements` 同时获取文献的补充材料，或使用 `--supplements-only` 只下载附件。支持每篇多个 PDF、Excel、CSV、ZIP、视频等文件：

```bash
uv run pdfget -m "PMC7446157,PMC10009416" --with-supplements -o data/pdfs
uv run pdfget -s "cancer AND pubmed pmc[sb]" -l 20 -d --with-supplements

# 只有 DOI 也能只下载附件；不要求正文有开放获取地址
uv run pdfget -m "10.1038/s41586-024-07553-3" --supplements-only -o data/supplements
uv run pdfget -m "PMC7446157" --supplements-only -o data/supplements

# 从报告重试；会保留附件开关并校验已下载文件，只补下载失败、缺失或损坏项
uv run pdfget --resume data/pdfs/run_summary.json -o data/pdfs
```

正文 PDF 保持原有路径；每篇文献另存 `supplements/<PMCID>/manifest.json`，附件位于同目录的文章版本子目录中。清单包含原始文件名、标签、描述、来源 URL、校验值、实际保存路径、状态、错误、是否可重试和累计下载尝试次数。保存文件名附带稳定短哈希，避免同名文件相互覆盖。

没有 PMCID 时，使用 `supplements/doi_<DOI的SHA256前24位>/manifest.json` 保存通用 `supplement_manifest.v1` 清单和附件；完整 DOI、最终官网页及文件 URL 均保留在清单中。原有 PMC 路径和 `pmc_supplements.v1` 格式继续兼容。DOI 会先尝试补全 PMCID；启用附件时，即使已有正文 PDF URL 也会尝试补全。只下载附件时不查询 OA 正文来源。

附件从 PMC 官方 Open Data 获取，依据文章 XML 的 `supplementary-material` / `inline-supplementary-material` 引用识别，不会把目录中的正文插图全部下载。XML、元数据和附件使用同一版本；版本选择沿用正文下载策略，优先选择有正文 PDF 的最大版本号，不代表“正式出版版优先”。外部数据仓库链接只记录为 `external`，PMC 未分发的引用文件标记为 `unavailable`。

DOI 官网发现通过 DOI 重定向进入出版社；重定向请求失败时，尝试 Crossref 注册的出版社 URL。读取补充材料区、补充文件元数据、JSON-LD 和 JATS 引用，并最多跟进 3 个同站明确关联的附件/XML 页面；不会猜测文件地址。识别规则包含 Springer Nature、ScienceDirect、Wiley、ACS 的常见附件路径，但不保证这些平台的所有页面版本或全部出版商都能解析。需要动态页面或已有登录态时，可开启现有 `PDFGET_BROWSER_DOWNLOAD=1` 浏览器通道；浏览器附件取件使用同一会话的 request 通道，仍可能被站点风控拒绝。纯 HTTP 下载按流处理，浏览器响应体由 Playwright 缓冲。

官网明确说明没有补充材料时可返回空清单成功；无法识别时记为 `unrecognized`，需要登录或验证时记为 `needs_login`，网络异常记为 `failed`。外部仓库页面只记录链接，暂未接数据仓库文件枚举或出版社专用 API。网页页面结构尚不支持时，可查看清单中的来源页人工核对。

文件先写入临时文件，验证长度及官方 MD5（如有）后原子保存，并记录本地 SHA-256。每项完成后更新清单；瞬时网络错误自动退避重试。`--resume run_summary.json` 会重试正文或附件存在可重试错误的论文，并保留只下载附件的模式；404、PMC 无分发权限及外链不会被自动反复请求。出版社登录/验证错误保留续跑资格，可恢复浏览器登录态后再执行。若想重新检查全部文献，可续跑 `download_plan.json` 或重新执行原命令。续跑需使用同一输出目录才能复用已有文件；更换目录会重新下载。远端没有校验值时，SHA-256 只检查本地完整性，不检测同 URL 的远端内容更新。`--dry-run` 仅记录下载意图，不访问附件接口或枚举附件。

普通下载或 `--with-supplements` 模式中，结果 `success` / `path` 仍表示正文 PDF，`supplements` 独立记录附件结果。`--supplements-only` 中 `success` 表示附件结果，`pdf_requested=false`、`pdf_success=false`，不会下载或报告正文路径。运行报告在任一所需下载未完成时将论文记为失败，并通过 `stats.supplements` 给出附件统计。正文成功而附件失败，或只下载附件的任务，均不会被导出到正文科研通求助列表。

Python API 同样支持：

```python
results = download_from_unified_input(fetcher, "PMC7446157", with_supplements=True)
# 或 execute_download_plan(plan, fetcher=fetcher, with_supplements=True)
results = download_from_unified_input(fetcher, "10.1038/s41586-024-07553-3", supplements_only=True)
# 只生成附件计划：build_download_plan_from_unified_input(..., supplements_only=True)
```

### 失败续跑（正文与附件）

每次下载都会在输出目录生成 `download_plan.json`、`run_summary.json` 和带时间戳的归档副本。报告包含每条记录的输入、下载结果、错误信息、失败分类、重试建议、每个下载来源的尝试明细和可重试的论文记录。
`run_summary.json` 同时包含下载计划中被跳过的记录，例如重复项、缺少下载路由或无法解析的标识符，并提供按状态、阶段、失败分类、跳过原因、重试原因和下载来源汇总的 `stats`。`--resume` 可以接收 `run_summary.json` 或 `download_plan.json`；前者默认只重试报告中标记为可重试的失败项，后者会按计划继续执行并依赖已有文件检查跳过已完成 PDF。

```bash
# 重试上一次失败的下载项
pdfget --resume data/pdfs/run_summary.json -o data/pdfs -t 3

# 从下载计划继续执行
pdfget --resume data/pdfs/download_plan.json -o data/pdfs -t 3

# 调整下载来源优先级
pdfget -m identifiers.csv -d --source-priority europe_pmc,pmc,arxiv,direct
```

### Python API

如果需要在脚本中调用统一输入下载或只生成下载计划，可以使用包顶层导出的 façade：

```python
from pdfget import (
    PaperFetcher,
    build_download_plan_from_unified_input,
    download_from_unified_input,
)
from pdfget.storage import LocalPDFStore

fetcher = PaperFetcher(output_dir="data/pdfs")

# 组合 façade：构造 plan + 执行下载（一步到位）
results = download_from_unified_input(
    fetcher,
    "identifiers.csv",
    column="ID",
    max_workers=3,
)

# 想要更细粒度：分两步走（CLI 也是这样做的）
plan = build_download_plan_from_unified_input(
    "PMC123456,10.1186/s12916-020-01690-4,2301.12345",
    resolver=fetcher,
    logger=fetcher.logger,
)
downloadable = [e for e in plan["entries"] if e["status"] == "ready"]
records = [e["paper"] for e in downloadable]

results = download_from_unified_input(
    fetcher,
    "identifiers.csv",
    column="ID",
    max_workers=3,
)

# 直接操作本地 PDF 存档（清理、列表、查路径）
store = LocalPDFStore("data/pdfs")
print(store.cache_info())          # 计数 / 字节数
print(store.path_for(records[0]))   # 期望 PDF 路径
store.cleanup_older_than(days=30)  # 清理 30 天前的旧 PDF
```

下载链路使用 `download_plan.v1` 作为边界协议。`UnifiedDownloadManager.download_batch()` 只接收计划产出的论文记录，不再接收裸 DOI 字符串列表；如果要处理 CSV、PMCID、PMID、DOI 或 arXiv 混合输入，请先使用 `build_download_plan_from_unified_input()` 或直接调用 `download_from_unified_input()`。搜索/统计输出可通过 `--format console|json|markdown` 控制，或调用 `StatsFormatter.format(stats, format_type=...)` 时使用 `format_type="console" | "json" | "markdown"`。

### 模块入口收口

| 类 | 公开 API（其他一律下划线化） |
| -- | ---------------------------- |
| `PaperFetcher` | 仍是 façade；新增 Python 入口用 `download_from_unified_input` |
| `PaperSearcher` | `search_papers(query, limit, source, *, require_pmcid, include_arxiv)` |
| `PDFDownloader` | `download_paper(record)` |
| `LocalPDFStore` | `path_for / has / open_writer / list_records / cleanup_older_than / cache_info` |
| `download_service` | `execute_download_plan(plan, ...)` + `download_from_unified_input(...)` |
| `UnifiedDownloadManager` | `download_batch(papers, timeout=30)` |

### PMC 过滤技巧

```bash
# 确保 100% 可下载（推荐）
pdfget -s "your-topic AND pubmed pmc[sb]" -l 50 -d

# 包含所有免费全文（部分可下载）
pdfget -s "your-topic filter[free full text]" -l 100

# 按年份过滤
pdfget -s "machine learning AND pubmed pmc[sb] 2020:2023[pd]" -l 30 -d
```

## 详细文档

完整使用指南请查看：[📚 用户详细文档](docs/USER_GUIDE.md)

如果你希望将 PDFGet 作为智能体或脚本的底层工具来使用，可查看结构化输出协议文档：
[🧩 Schema Guide](docs/SCHEMA.md)

详细文档包含：
- 高级检索语法
- 完整参数说明
- 输出格式详解
- 故障排除

## 许可证

MIT License - 详见 [LICENSE](LICENSE) 文件

## 相关链接

- 🏠 **项目主页**: [GitHub Repository](https://github.com/gqy20/pdfget)
- 📧 **问题反馈**: [GitHub Issues](https://github.com/gqy20/pdfget/issues)
- 📝 **更新日志**: [CHANGELOG.md](CHANGELOG.md)
