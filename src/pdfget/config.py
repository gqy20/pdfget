"""PDF下载器配置"""

import os
from pathlib import Path


def get_cache_dir() -> Path:
    """返回缓存目录路径，默认遵循 XDG 惯例放在 ~/.cache/pdfget。

    可通过环境变量 PDFGET_CACHE_DIR 覆盖。
    """
    custom = os.environ.get("PDFGET_CACHE_DIR")
    if custom:
        return Path(custom)
    return Path.home() / ".cache" / "pdfget"


def get_config_dir() -> Path:
    """返回用户配置目录路径，默认 ~/.config/pdfget。

    凭据等敏感文件存放在此（用户主目录，不进项目输出目录）。
    可通过环境变量 PDFGET_CONFIG_DIR 覆盖。
    """
    custom = os.environ.get("PDFGET_CONFIG_DIR")
    if custom:
        return Path(custom)
    return Path.home() / ".config" / "pdfget"


# 默认输出目录（相对路径，用户运行命令时在当前工作目录下创建）
DEFAULT_OUTPUT_DIR = "pdfs"

# 下载设置
TIMEOUT = 30
MAX_RETRIES = 3
DELAY = 1.0

# API请求设置
RATE_LIMIT = 3  # PubMed API 每秒最多3次请求

# 默认搜索限制
DEFAULT_SEARCH_LIMIT = 200  # 默认搜索/统计的文献数量

# 统计计算设置
AVG_PDF_SIZE_MB = 1.5  # 平均PDF大小(MB)
PUBMED_MAX_RESULTS = 10000  # PubMed单次最多返回10000条

# 并发下载设置
DOWNLOAD_BASE_DELAY = 1.0  # 基础延迟时间(秒)
DOWNLOAD_RANDOM_DELAY = 0.5  # 随机延迟范围(秒)

# API设置
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; PDFGet/1.0)",
    "Accept": "application/pdf,*/*",
}

# 日志设置
LOG_LEVEL = "INFO"
LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

# NCBI API 设置
NCBI_EMAIL = os.environ.get("PDFGET_NCBI_EMAIL", "")
NCBI_API_KEY = os.environ.get("PDFGET_NCBI_API_KEY", "")

# PMCID统计设置
COUNT_BATCH_SIZE = 50  # 每批处理的PMID数量
COUNT_MAX_WORKERS = 20  # 并行处理的线程数
COUNT_OUTPUT_FORMAT = "console"  # 输出格式: console, json, markdown

# PMCID获取设置
PMCID_USE_FALLBACK = (
    False  # 是否对批量获取失败的PMIDs使用逐个获取（默认关闭以提高性能）
)

# 数据源设置
DEFAULT_SOURCE = "pubmed"  # 默认数据源: europe_pmc, pubmed, arxiv, both, all

# DOI转换设置
DOI_QUERY_TIMEOUT = 10  # DOI查询超时时间（秒）
DOI_RATE_LIMIT = 1  # DOI查询速率限制（请求/秒）
DOI_BATCH_SIZE = 10  # 批量DOI查询的批次大小
DOI_USE_FALLBACK = True  # 是否使用CrossRef作为备选方案
DOI_CROSSREF_EMAIL = ""  # CrossRef API邮箱（可选）
DOI_CROSSREF_USER_AGENT = "PDFGet/1.0"  # CrossRef API User-Agent

# OA解析设置（Unpaywall / OpenAlex，用于 DOI-only 记录的开放获取 PDF 解析）
OA_RESOLVER_ENABLED = os.environ.get("PDFGET_OA_RESOLVER", "1") not in {
    "0",
    "false",
    "False",
}  # 设为 0/false 可整体关闭 OA 解析
OA_CONTACT_EMAIL = os.environ.get(
    "PDFGET_OA_EMAIL", ""
)  # Unpaywall 必需；缺省回退到 NCBI 邮箱
OA_UNPAYWALL_RATE_LIMIT = 1  # Unpaywall 限速（请求/秒，礼貌约定）
OA_OPENALEX_RATE_LIMIT = 5  # OpenAlex 限速（请求/秒，礼貌池允许 10）
OA_S2_RATE_LIMIT = 1  # Semantic Scholar 免费档限速（请求/秒）
OA_PREPRINT_RATE_LIMIT = 1  # bioRxiv/medRxiv API 官方约定限速（请求/秒）
OA_QUERY_TIMEOUT = 10  # OA 解析请求超时时间（秒）
S2_API_KEY = os.environ.get(
    "PDFGET_S2_API_KEY", ""
)  # Semantic Scholar key；未配置时该源不参与

# 浏览器下载通道（机构订阅/校园网 IP）：用真实浏览器打开 DOI 落地页取 PDF
BROWSER_DOWNLOAD_ENABLED = os.environ.get("PDFGET_BROWSER_DOWNLOAD", "") in {
    "1",
    "true",
    "True",
}
BROWSER_DOWNLOAD_TIMEOUT = 45  # 单篇浏览器取件超时（秒）
BROWSER_CHALLENGE_WAIT = 30  # Cloudflare/人机校验最长等待（秒）
# 机构取件时绕过系统代理（直连校园网/IP）：默认开启，设 0 关闭
BROWSER_BYPASS_PROXY = os.environ.get("PDFGET_BROWSER_NO_PROXY", "1") != "0"
# 需要人工点击人机验证（Cloudflare Turnstile）时的等待上限（秒）
BROWSER_USER_VERIFY_TIMEOUT = int(
    os.environ.get("PDFGET_BROWSER_VERIFY_TIMEOUT", "120")
)
# 持久化浏览器 profile：点过一次验证后，clearance 对同一站点长期有效
# 同一出版社两次浏览器取件的最小间隔（秒）：降低触发交互式风控的概率
BROWSER_HOST_SPACING = float(os.environ.get("PDFGET_BROWSER_HOST_SPACING", "20"))

# 本地 Zotero 文库联动（通过 zot CLI，无需 Zotero 桌面端运行）
ZOT_CLI = os.environ.get("PDFGET_ZOT_CLI", "zot")
ZOT_INDEX_ENABLED = os.environ.get("PDFGET_ZOT_LIBRARY", "1") != "0"
ZOT_INDEX_TTL = int(os.environ.get("PDFGET_ZOT_TTL", "3600"))
BROWSER_PROFILE_DIR = Path(
    os.environ.get("PDFGET_BROWSER_PROFILE", "")
    or (get_config_dir() / "browser_profile")
)
# 连接你正在运行的 Chrome（CDP）：设置形如 http://127.0.0.1:9222，
# 适用于出版社 Cloudflare 拦截自动化浏览器的场景（用真实浏览器会话）
BROWSER_DOWNLOAD_CDP = os.environ.get("PDFGET_BROWSER_CDP", "")

# CNKI native downloads: first wait for the response, then allow manual Chrome
# multiple-download permission handling without clicking or changing settings.
CNKI_DOWNLOAD_WAIT = max(1, int(os.environ.get("PDFGET_CNKI_DOWNLOAD_WAIT", "15")))
CNKI_PERMISSION_WAIT = max(1, int(os.environ.get("PDFGET_CNKI_PERMISSION_WAIT", "120")))

# 科研通（AbleSci）文献求助设置 —— 用户 opt-in 兜底通道，无凭据时整条通道不存在
ABLESCI_COOKIE = os.environ.get("PDFGET_ABLESCI_COOKIE", "")  # 环境变量优先于凭据文件
ABLESCI_BASE_URL = "https://www.ablesci.com"
ABLESCI_SUBMIT_SPACING = 60.0  # 相邻两次发布求助的间隔（秒），平台低频合规
ABLESCI_MAX_SUBMITS_PER_RUN = 10  # 单次运行最多发布的求助数量（硬闸）
ABLESCI_COLLECT_SPACING = 2.0  # 收货时相邻两次详情页轮询的间隔（秒）
ABLESCI_WAIT_TIMEOUT = int(os.environ.get("PDFGET_ABLESCI_WAIT_TIMEOUT", "1800"))
# --wait 模式的最长等待时间（秒，默认 30 分钟）
ABLESCI_WAIT_POLL_INTERVAL = float(
    os.environ.get("PDFGET_ABLESCI_WAIT_POLL", "60")
)  # --wait 模式的轮询间隔（秒）
ABLESCI_TIMEOUT = 15  # 科研通请求超时时间（秒）
ABLESCI_LOGIN_TIMEOUT = 300  # 浏览器登录等待超时（秒）
ABLESCI_FILE_VALID_HOURS = 24  # 平台规则：求助完结后文件保留时长（小时）
ABLESCI_ASSIST_MAX_PER_RUN = 3  # 单次运行最多应助数量（硬闸）
ABLESCI_ASSIST_SCAN_PAGES = 1  # 扫描大厅页数（站方 page 参数不稳定，单页足够）
ABLESCI_ASSIST_SCAN_ITEMS = 60  # 单次扫描收集的挂单 id 上限
ABLESCI_ASSIST_SPACING = 20.0  # 相邻两次应助的间隔（秒）
