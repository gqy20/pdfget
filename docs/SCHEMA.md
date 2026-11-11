# PDFGet Schema Guide

本文档描述 PDFGet 面向程序和智能体消费的结构化输出协议。

当前稳定版本：

- 搜索结果：`paper_record.v1`
- 下载计划：`download_plan.v1`
- 下载结果：`download_result.v1`
- 运行报告：`run_summary.v2`
- PMC 附件清单：`pmc_supplements.v1`（可选，以 `--with-supplements` 启用）
- DOI 官网附件清单：`supplement_manifest.v1`（同样支持 `--supplements-only`）

## paper_record.v1

`paper_record.v1` 是单条论文记录的标准化结构。搜索结果中的 `results` 数组由该结构组成。

核心字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `source` | string | 当前记录来源，例如 `pubmed` / `europe_pmc` / `arxiv` |
| `raw_source` | string | 原始来源标记，通常与 `source` 一致 |
| `raw_id` | string | 源站原始主标识 |
| `title` | string | 标题 |
| `authors` | string[] | 作者列表 |
| `year` | string | 标准化年份，格式通常为 `YYYY` |
| `published_at` | string | 发布时间字段，当前至少保证可回退到年份 |
| `abstract` | string | 摘要 |
| `journal` | string | 期刊名 |
| `repository` | string | 仓库/平台名，例如 `arXiv` |
| `pmid` | string | PubMed ID |
| `pmcid` | string | PubMed Central ID |
| `doi` | string | DOI |
| `arxiv_id` | string | arXiv ID |
| `pdf_url` | string | 源记录中直接提供的 PDF URL |
| `download_url` | string | 标准化后的推荐下载 URL |
| `download_type` | string | 下载类型，例如 `pmc` / `arxiv` / `pdf` |
| `identifier` | string | 推荐主标识 |
| `identifier_type` | string | 推荐主标识类型，可能为 `pmcid` / `doi` / `arxiv` / `pmid` |
| `is_downloadable` | bool | 是否可直接进入下载流程 |
| `matched_by` | string | 记录是通过哪种标识符构造或命中的 |
| `inPMC` | string | Europe PMC 提供的 PMC 收录标记 |
| `with_supplements` | bool（可选） | 启用 PMC / DOI 官网附件下载；下载计划与运行报告保留该值用于续跑 |
| `supplements_only` | bool（可选） | 只下载附件，隐含 with_supplements=true；不查询 OA 正文来源、不下载正文 |
| `landing_url` | string（可选） | Python 调用可传入已知官网落地页；DOI 身份仍用于校验页面元数据 |

标识符优先级：

1. `pmcid`
2. `doi`
3. `arxiv_id`
4. `pmid`

## 搜索 JSON 输出

当搜索模式使用 `--format json` 时，stdout 和保存文件都会输出如下结构：

```json
{
  "schema": "paper_record.v1",
  "query": "transformer",
  "timestamp": 1775012150.0,
  "total": 1,
  "results": [
    {
      "source": "arxiv",
      "identifier": "2401.00001",
      "identifier_type": "arxiv",
      "arxiv_id": "2401.00001",
      "is_downloadable": true
    }
  ]
}
```

说明：

- stdout 输出与 `search_results_*.json` 落盘内容使用同一 payload 结构
- `schema` 字段用于让上层智能体或脚本显式识别协议版本

## download_plan.v1

下载计划是搜索、直接输入、失败续跑和下载器之间的统一中间协议。它决定哪些论文进入下载器，哪些被跳过，以及跳过原因。

每次下载或 `--dry-run` 都会在输出目录保存下载计划：

- `download_plan.json`：最近一次下载计划
- `download_plan_YYYYMMDD_HHMMSS.json`：同一内容的归档副本

顶层字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `schema` | string | 固定为 `download_plan.v1` |
| `source` | string | 计划来源，例如 `search` / `unified_input` / `resume` |
| `total` | number | 输入条目总数 |
| `ready` | number | 可进入下载器的条目数 |
| `skipped` | number | 被跳过的条目数 |
| `entries` | object[] | 单条计划条目 |

单条 `entries[]` 条目：

| 字段 | 类型 | 说明 |
|------|------|------|
| `index` | number | 原始输入顺序 |
| `status` | string | `ready` 或 `skipped` |
| `strategy` | string | 下载策略：`pmc` / `arxiv` / `direct_pdf` |
| `identifier` | string | 推荐主标识 |
| `identifier_type` | string | 主标识类型 |
| `download_url` | string | 推荐下载 URL |
| `skip_reason` | string | 跳过原因，当前为 `duplicate` / `no_download_route` / `unresolved_identifier` / `missing_identifier` / 空字符串 |
| `duplicate_of` | number | 重复项指向的保留条目 index；非重复时为 `null` |
| `dedupe_key` | string | 去重键 |
| `merged_sources` | string[] | 被合并到保留条目的来源列表 |
| `resolved_by` | string | 解析方式，例如 `pmid_to_pmcid` / `doi_to_pmcid` / `unpaywall` / `openalex` / `semantic_scholar` |
| `resolved_from` | string | 被解析的原始标识符 |
| `source` | string | 计划来源 |
| `paper` | object | 标准化论文记录，遵循 `paper_record.v1` |

去重优先级：

1. `pmcid`
2. `doi`
3. `arxiv_id`
4. `pmid`
5. 标准化标题

默认行为：

- 第一个可下载条目保留为 `ready`
- 后续重复条目标记为 `skipped`，`skip_reason=duplicate`
- 重复来源会合并到保留条目的 `merged_sources`
- DOI/PMID 会在计划阶段尝试解析为 PMCID，并记录 `resolved_by` / `resolved_from`
- 未能解析为 PMCID 的 DOI 会继续尝试 Unpaywall / OpenAlex / Semantic Scholar 开放获取解析（可用 `PDFGET_OA_RESOLVER=0` 关闭；S2 源需 `PDFGET_S2_API_KEY`）；命中时注入 `pdf_url`，`strategy=direct_pdf`，`resolved_by` 记录 `unpaywall` / `openalex` / `semantic_scholar` 或 `biorxiv` / `medrxiv`（预印本源，仅 10.1101/10.64898 前缀 DOI 触发）
- DOI/PMID 无法解析为下载路径时标记为 `skipped`，`skip_reason=unresolved_identifier`
- 缺少可用标识符时标记为 `skipped`，`skip_reason=missing_identifier`
- 有标识符但缺少 `pmcid`、`arxiv_id` 和 `pdf_url` 的条目标记为 `skipped`，`skip_reason=no_download_route`

启用附件后，DOI 即构成附件发现路由，不因缺少正文 PDF 地址而跳过，策略可为 `supplements`。`--supplements-only` 对 DOI/PMCID 使用该策略；没有 DOI/PMCID 的记录仍尝试既有标识符转换，无法转换时跳过。DOI → PMCID 补全在启用附件时也适用于已经有 PDF URL 的记录。

## download_result.v1

下载结果 payload 使用 `download_result.v1`。

顶层字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `schema` | string | 固定为 `download_result.v1` |
| `timestamp` | number | 生成时间戳 |
| `source` | string | 下载来源入口，例如 `search` / `unified_input` |
| `input_value` | string | 当来源为统一输入时，保留原始输入 |
| `total` | number | 结果总数 |
| `success` | number | 成功数 |
| `results` | object[] | 单条下载结果列表 |

当下载模式使用 `--format json` 时：

- stdout 会输出 `download_result.v1`
- `download_results.json` 会保存同一 payload 结构

单条下载结果常见字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `success` | bool | 是否成功 |
| `path` | string | 本地文件路径 |
| `error` | string | 失败原因 |
| `stage` | string | 失败阶段，成功时可能为空 |
| `pmcid` | string | 关联 PMCID |
| `doi` | string | 关联 DOI |
| `arxiv_id` | string | 关联 arXiv ID |
| `supplements` | object（可选） | `pmc_supplements.v1` 或 `supplement_manifest.v1` 附件清单 |
| `pdf_requested` | bool（启用附件时） | 是否请求正文；只下载附件时为 false |
| `pdf_success` | bool（启用附件时） | 正文下载是否成功；未请求正文时为 false |
| `supplements_only` | bool（启用附件时） | 是否为只下载附件模式 |

普通下载和 `--with-supplements` 中，`download_result.v1` 的 `success` 和顶层成功计数继续表示正文 PDF 下载。附件结果独立位于 `supplements`，因此可能出现正文 `success=true` 而 `supplements.success=false`。只下载附件是通过新增的 `pdf_requested=false` / `supplements_only=true` 显式表达的新模式，该模式的 `success` 表示附件是否成功，`path` 不提供正文路径。运行报告把任一所需任务未完成的论文标记为失败；只下载附件的任务不进入正文科研通求助清单。

## pmc_supplements.v1

每篇文章保存 `supplements/<PMCID>/manifest.json`，同一对象嵌入下载结果的 `supplements` 字段。清单在发现结束以及每个文件处理完成后原子更新。文件保存在 `supplements/<PMCID>/<PMCID.version>/`；本地文件名包含基于 S3 key 的稳定短哈希，原始名称保留在 `filename`。

| 字段 | 类型 | 说明 |
|------|------|------|
| `schema` | string | 固定 `pmc_supplements.v1` |
| `pmcid` | string | 所属文章 |
| `version` | string | 本次选定的版本前缀，例如 `PMC7446157.1` |
| `source` | string | `pmc_open_data` |
| `manifest_path` | string | 清单的绝对路径 |
| `timestamp` | number | 本次执行时间 |
| `discovery_status` | string | `success`、`failed` 或 `unavailable`（未在 PMC Open Data 分发） |
| `success` | bool | 发现成功，且所有附件已保存或为仅记录的外链；确认没有附件时为 true |
| `retryable` | bool | 是否有临时发现错误、待完成文件或可重试文件失败 |
| `error` | string | 清单发现/存储阶段错误；单文件错误位于 entries |
| `stats` | object | `total` 及各文件状态数量 |
| `entries` | object[] | 逐文件记录；重复引用按文件 key 去重 |

`entries[]` 字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | string | S3 key，外链则为原始 href |
| `label` / `caption` | string | XML 中的标签（或元素 ID）与描述 |
| `filename` | string | 原始文件名 |
| `key` | string | 同一文章版本下的 S3 key，外链为空 |
| `source_url` | string | PMC HTTPS 下载 URL 或外部链接 |
| `md5` | string | PMC 元数据提供的远程 MD5，缺失时为空 |
| `sha256` | string | 成功保存后计算的本地 SHA-256 |
| `status` | string | `pending` / `success` / `failed` / `unavailable` / `external` |
| `path` | string | 预期保存的绝对路径；下载失败时不保证文件存在 |
| `size` | number | 成功文件的字节数 |
| `error` | string | 单文件错误 |
| `retryable` | bool | 是否应自动续跑 |
| `attempts` | number | 当前清单保留的累计文件请求次数，包含自动退避重试；缓存命中不增加 |

`external` 表示外部数据仓库链接，仅记录不下载；`unavailable` 表示 XML 引用的附件在所选文章版本中未分发。这两类不会进行自动网络重试。404/403 同样不自动续跑；可重新执行原命令或续跑整个计划重新检查。每次执行都重新发现附件，先验证已有文件（远程 MD5 优先，缺失时使用清单中的本地 SHA-256），只补下载未通过验证的文件；流式传输失败从该文件开头重试，不使用字节偏移断点续传。

XML、JSON 元数据与附件固定使用同一版本。版本策略沿用正文下载行为：选择有正文 PDF 的最大版本号，无正文 PDF 时选可用的最大版本号。这是处理顺序策略，不保证为正式出版版。若版本变化，使用新的版本目录，旧版文件保留。`--dry-run` 只保存 `paper.with_supplements=true` 的意图，不枚举实际文件。

## supplement_manifest.v1

DOI 官网来源沿用上述逐文件结构和统计字段，使用独立 schema。路径为 `supplements/doi_<规范化DOI的SHA256前24位>/manifest.json`，文件直接位于该目录；原有 PMC schema 和目录继续保留。

与 PMC 清单的区别：

- `doi` 保存规范化 DOI，`pmcid` 与 `version` 为空；不虚构出版社文章版本号。
- `landing_url` 保存最终官网页；`source` 为 `publisher`、`springer_nature`、`elsevier`、`wiley` 或 `acs`。
- `entries[].id` 是去除已知临时签名参数的文件 URL，`key` 为空，`source_url` 保留实际签名参数；`referer` 保留发现该文件的来源页。
- `md5` 暂为空，使用本地 SHA-256 验证缓存完整性，不推断同 URL 远端内容是否更新。已有文件损坏或缺失时重新下载该文件。
- `discovery_status` 还支持 `unrecognized`（无法确认附件清单，默认不自动重试）和 `needs_login`（恢复登录/验证后可续跑）。只有官网明确说明无附件时，空清单才标记成功。
- 非直接文件的外部数据仓库链接记录为 `external`，未接入仓库文件枚举。无法继续解析的同站附件页或 XML 页记录为 `unavailable`；暂时请求失败则记录可重试的 `failed`。
- 403/401 出版社文件响应保留续跑资格；PMC 仍沿用此前的非自动重试规则。文件请求携带来源页 Referer；开启浏览器通道时，可通过同一浏览器会话补读页面和取文件，但不保证能够通过全部站点风控。

发现顺序：DOI 重定向（失败时尝试 Crossref 注册官网 URL）→ 官网 HTML/元数据/JSON-LD/JATS → 最多 3 个同站显式关联的附件/XML 页面 → 可选浏览器渲染。链接合并去重，不推测附件数量或拼接猜测下载地址。正文任务与附件任务独立，`--resume` 从论文记录恢复附件模式。

## 科研通附件队列与交付

`failed_supplements.json` 和 `resubmit_supplements.json` 使用 `supplement_requests.v1`：

```json
{
  "schema": "supplement_requests.v1",
  "requests": [{
    "doi": "10.1234/example",
    "title": "Paper title",
    "official_url": "https://publisher.example/article",
    "manifest_path": "/absolute/output/supplements/doi_hash/manifest.json",
    "discovery_status": "success",
    "missing_files": [{"id": "original-file-id", "filename": "SI.pdf", "label": "SI", "source_url": "https://publisher.example/SI.pdf", "error": "403"}],
    "needs_review": false
  }]
}
```

`note` 可补充请求说明；没有 `missing_files` 时必须明确提供 `note` / `--supplement-note`，才能提交。该队列与正文失败 DOI 清单独立，只在显式 `--ablesci-submit --request-kind supplements` 时发布；`--dry-run --format json` 返回同结构预览，不进行认证或提交。

`ablesci_state.v1.assists` 的正文键继续是 DOI，附件键为 `supplements:<doi>`，元数据包含 `kind=supplements`、真实 DOI、官网链接、附件要求、求助单号、状态和错误。新增状态：`submission_unknown`（提交结果未知，阻止重复发布）、`partial`（文件未全部完成）、`needs_review`（候选/完整性需要核对）、`awaiting_acceptance`（已保存但未完成平台采纳）。原 `submitted/collected/expired` 状态继续使用。

`candidates` 保存解析出的交付 ID、`assist_file_id`、下载入口、文件名及已采纳标记。多个替代候选需要通过可重复的 `--assist-file-id` 选择；同一平台文件 ID 的多个下载文件会保留不同的本地 ID。`files` 保存逐文件下载记录，`delivery_manifest_path` 指向独立交付清单，`selected_file_ids` 支持续收，`fulfilled_files` / `linked_files` 记录附件要求的匹配结果。

交付清单沿用 `supplement_manifest.v1`，`source=ablesci`，增加 `assist_id`，路径为 `supplements/doi_<哈希>/ablesci/<单号>/manifest.json`。`source_url` 为稳定的科研通下载入口，不持久化一次性下载令牌；每次重试重新获取令牌，沿用已有的免费线路策略。`archive_members` 保存 ZIP 成员的 `filename/size/md5`，Office ZIP 容器只校验格式，不作为独立附件清单展开。

成功核对的原附件记录可以附加 `fulfillment`：`source/assist_id/manifest_path/delivery_id/archive_member`。原 `source_url` 保留，`path` 和 `sha256` 指向已交付的文件或 ZIP；ZIP 成员位置由 `archive_member` 指示。缓存复用前验证路径属于当前输出目录、文件 SHA-256 及原远端 MD5 标识没有变化。文件名或成员存在歧义、MD5 不符时，不自动更新原附件为成功。

## run_summary.v2

每次下载都会在输出目录保存运行报告：

- `run_summary.json`：最近一次下载运行报告
- `run_summary_YYYYMMDD_HHMMSS.json`：同一内容的归档副本

报告用于人工排查，也用于 `--resume` 重试失败项。

顶层字段：

| 字段 | 类型 | 说明 |
|------|------|------|
| `schema` | string | 固定为 `run_summary.v2` |
| `timestamp` | number | 生成时间戳 |
| `source` | string | 下载入口，例如 `search` / `unified_input` / `resume` |
| `output_dir` | string | 本次运行输出目录 |
| `input_value` | string | 原始搜索词、统一输入值或报告路径 |
| `previous_report` | string | 当 `source=resume` 时，记录被重试的报告路径 |
| `download_plan_path` | string | 本次运行对应的 `download_plan.json` 路径 |
| `total` | number | 条目总数 |
| `success` | number | 成功条目数 |
| `failed` | number | 失败条目数 |
| `skipped` | number | 下载计划阶段跳过的条目数 |
| `stats` | object | 按状态、阶段、失败分类、重试原因、跳过原因和下载来源聚合的统计 |
| `results` | object[] | 单条运行条目 |

单条 `results[]` 条目：

| 字段 | 类型 | 说明 |
|------|------|------|
| `index` | number | 本次运行中的顺序 |
| `status` | string | `success`、`failed` 或 `skipped` |
| `stage` | string | 失败阶段，成功时可能为空 |
| `identifier` | string | 推荐主标识 |
| `identifier_type` | string | 主标识类型 |
| `paper` | object | 可重试的标准化论文记录，遵循 `paper_record.v1` |
| `result` | object | 原始下载结果，遵循 `download_result.v1` 单条结果约定 |
| `path` | string | 本地文件路径 |
| `error` | string | 失败原因 |
| `retryable` | bool | 是否默认参与 `--resume` 续跑 |
| `retry_reason` | string | 可重试或不可重试的短原因 |
| `failure_category` | string | 标准化失败分类，成功时为空 |
| `retry_advice` | string | 面向用户的处理建议，成功时为空 |

标准失败阶段：

| 阶段 | 说明 |
|------|------|
| `resolve_identifier` | 输入记录缺少可下载标识符或 URL |
| `download_pdf` | 下载请求失败、超时或所有下载源失败 |
| `download_supplements` | 正文成功，但附件发现、保存或部分文件下载未完成 |
| `validate_response` | 下载响应不是 PDF 等内容校验失败 |
| `save_file` | PDF 文件保存失败或响应体为空 |
| `worker_error` | 并发 worker 执行时捕获到未预期异常 |

标准失败分类：

| 分类 | 说明 |
|------|------|
| `network` | 网络、超时、连接或临时 HTTP 错误 |
| `not_found` | 下载源未找到对应 PDF |
| `access_denied` | 远端拒绝访问或需要权限 |
| `invalid_pdf` | 响应内容不是 PDF |
| `source_exhausted` | 所有可用下载源均已尝试但未成功 |
| `metadata_missing` | 缺少 PMCID、arXiv ID 或 PDF URL 等可下载标识符 |
| `storage_error` | 文件保存失败、响应体为空或输出目录不可写 |
| `worker_error` | 并发任务执行异常 |
| `plan_skip` | 下载计划阶段跳过，例如重复或无下载路径 |
| `unknown` | 无法明确归类的失败 |
| `supplements` | 附件发现、存储或单文件下载未完成，明细见 `result.supplements` |

`stats` 常见聚合字段：

| 字段 | 说明 |
|------|------|
| `by_status` | 按 `success` / `failed` / `skipped` 汇总 |
| `by_stage` | 按失败阶段汇总 |
| `by_failure_category` | 按标准失败分类汇总 |
| `by_retry_reason` | 按重试原因汇总 |
| `by_skip_reason` | 按计划跳过原因汇总 |
| `by_source` | 按最终下载来源汇总 |
| `attempts_by_source` | 按下载尝试来源汇总成功和失败次数 |
| `retryable_failures` | 默认可由 `--resume` 重试的失败条目数 |
| `supplements` | 启用附件时存在：逐状态累计 `total/pending/success/failed/unavailable/external`，以及 `discovery_failed` 篇数 |

`--resume` 行为：

- 只读取 `run_summary.v2` 中 `status=failed` 且 `retryable=true` 的条目
- 优先使用条目中的 `paper` 字段重试
- 不可下载的失败项会被跳过
- 新运行会生成新的 `run_summary.v2`，并在 `previous_report` 中记录来源报告

## 兼容性约定

- 新增字段应尽量保持向后兼容
- 已存在字段的语义不应在同一 schema 版本内改变
- 如需破坏性调整，应提升 schema 版本，例如 `paper_record.v2`
