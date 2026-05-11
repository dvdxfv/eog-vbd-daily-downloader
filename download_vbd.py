"""
EOG VIIRS VBD 全量下载器
站点: https://eogdata.mines.edu/wwwdata/viirs_products/vbd/v23-pub/global/final/daily/
特性: OAuth 登录 / 按日期顺序 / 断点续传 / 自动重试 / 会话过期重登

凭证仅从环境变量读取（勿将密码写入代码或提交到 Git）：
  EOG_USERNAME  EOG_PASSWORD
可选复制 .env.example 为 .env 后自行填入（若使用 python-dotenv 等工具加载）。

运行: python download_vbd.py
"""

import os
import re
import sys
import time
import html
import signal
import random
import requests
import concurrent.futures
import threading
from urllib.parse import urljoin
from contextlib import nullcontext

try:
    from tqdm import tqdm  # type: ignore
except Exception:
    tqdm = None

# ---------- 配置 ----------
USERNAME = os.environ.get("EOG_USERNAME", "").strip()
PASSWORD = os.environ.get("EOG_PASSWORD", "").strip()
BASE_URL = "https://eogdata.mines.edu/wwwdata/viirs_products/vbd/v23-pub/global/final/daily/"
SAVE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vbd_daily")
LISTING_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".scratch", "listing.tsv")
# 下载块大小；高速模式可用 2 MB
CHUNK = 1024 * 1024 * 2     # 2 MB
MAX_RETRIES = 6             # 单文件最多重试次数
RETRY_BASE = 3              # 指数退避基数 (秒)
LOGIN_MAX_RETRIES = 10      # 登录阶段重试次数（独立于下载）
LOGIN_COOLDOWN_RANGE = (10, 40)  # 登录失败后的随机冷却区间（秒）
CONNECT_TIMEOUT = 30
READ_TIMEOUT = 300
MAX_WORKERS = 3             # 并发下载线程数
SESSION_ROTATE_EVERY = 40   # 每下载 N 个文件主动重建一次会话
CONSEC_FAIL_RELOGIN = 3     # 连续失败达到阈值后强制重登
RELOGIN_COOLDOWN_SEC = 8    # 强制重登后冷却秒数
REQUEST_JITTER_RANGE = (0.2, 1.0)  # 每个文件请求前随机等待
# 只下载这些扩展名（全量：CSV + 压缩 CSV）
WANT_EXT = (".csv", ".csv.gz")
# --------------------------

os.makedirs(SAVE_DIR, exist_ok=True)
os.makedirs(os.path.dirname(LISTING_CACHE), exist_ok=True)


def log(msg):
    print(time.strftime("[%H:%M:%S]"), msg, flush=True)


# ---------- 认证 ----------
def new_session():
    """走完整 OAuth 流程拿到 Apache 会话 cookie。"""
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0 EOG-VBD-Downloader"})
    log("Logging in ...")
    r = s.get(BASE_URL, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
    m = re.search(r'<form[^>]+id="kc-form-login"[^>]+action="([^"]+)"', r.text)
    if not m:
        raise RuntimeError("Login form not found — site layout changed?")
    action = html.unescape(m.group(1))
    r2 = s.post(
        action,
        data={"username": USERNAME, "password": PASSWORD, "credentialId": ""},
        timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
        allow_redirects=True,
    )
    if "eogauth" in r2.url:
        err = re.search(r'id="input-error"[^>]*>([^<]+)<', r2.text)
        raise RuntimeError("Login failed: " + (err.group(1).strip() if err else "unknown"))
    if "mod_auth_openidc_session" not in s.cookies:
        raise RuntimeError("No auth cookie obtained.")
    log("Login OK.")
    return s


# ---------- 目录列表 ----------
def parse_listing(html_text):
    """从 Apache autoindex 页面解析 (filename, mtime, size_str)。只保留 WANT_EXT 扩展名。"""
    ext_alt = "|".join(re.escape(e.lstrip(".")) for e in WANT_EXT)
    pat = re.compile(
        r'<a href="(VBD_[^"]+\.(?:' + ext_alt + r'))">\1</a></td>'
        r'<td class="indexcollastmod">([^<]+)</td>'
        r'<td class="indexcolsize">\s*(\S+)</td>'
    )
    return [(m.group(1), m.group(2).strip(), m.group(3).strip()) for m in pat.finditer(html_text)]


def load_listing(session):
    log("Fetching directory listing ...")
    r = session.get(BASE_URL, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
    r.raise_for_status()
    rows = parse_listing(r.text)
    if not rows:
        raise RuntimeError("Listing parse returned 0 entries.")
    # 按文件名里的日期 YYYYMMDD 升序；同日按 WANT_EXT 顺序
    ext_order = {e: i for i, e in enumerate(WANT_EXT)}
    def key(row):
        fn = row[0]
        d = re.search(r"d(\d{8})", fn).group(1)
        ext = os.path.splitext(fn)[1].lower()
        return (d, ext_order.get(ext, len(ext_order)))
    rows.sort(key=key)
    # 缓存一份，方便查验
    with open(LISTING_CACHE, "w", encoding="utf-8") as f:
        f.write("filename\tmtime\tsize\n")
        for r in rows:
            f.write("\t".join(r) + "\n")
    log(f"Listing: {len(rows)} files (sorted by date).")
    return rows


# ---------- 单文件下载 ----------
class AuthExpired(Exception):
    pass


def looks_like_login_page(resp):
    ct = resp.headers.get("Content-Type", "")
    return "text/html" in ct and b"kc-form-login" in resp.content[:4096]


def _parse_total_size(resp, offset):
    """从响应头推出文件完整大小。"""
    if resp.status_code == 206:
        # Content-Range: bytes start-end/total
        cr = resp.headers.get("Content-Range", "")
        m = re.search(r"/(\d+)", cr)
        if m:
            return int(m.group(1))
    cl = resp.headers.get("Content-Length")
    if cl is not None:
        return offset + int(cl) if resp.status_code == 206 else int(cl)
    return 0


def _size_to_bytes(size_str):
    """把目录清单里的大小字符串（如 48M / 859K）转为字节数。"""
    s = (size_str or "").strip().upper()
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)([KMGTP]?)$", s)
    if not m:
        return 0
    num = float(m.group(1))
    unit = m.group(2)
    scale = {
        "": 1,
        "K": 1024,
        "M": 1024 ** 2,
        "G": 1024 ** 3,
        "T": 1024 ** 4,
        "P": 1024 ** 5,
    }
    return int(num * scale[unit])

def _is_locally_complete(filename, expected_size):
    """本地是否已完整：final 文件等于 expected_size；或 part 等于 expected_size（并尝试转正）。"""
    if expected_size <= 0:
        return False
    dst = os.path.join(SAVE_DIR, filename)
    tmp = dst + ".part"
    if os.path.exists(dst) and os.path.getsize(dst) == expected_size:
        return True
    if os.path.exists(tmp) and os.path.getsize(tmp) == expected_size:
        try:
            os.rename(tmp, dst)
            return True
        except OSError:
            # 被占用时留给后续下载流程处理
            return False
    return False


def download_one(session, filename, expected_size=0):
    """返回 True = 成功/已完整；抛 AuthExpired 由外层重新登录。"""
    url = urljoin(BASE_URL, filename)
    dst = os.path.join(SAVE_DIR, filename)
    tmp = dst + ".part"

    # 本地已有信息
    offset = 0
    if expected_size > 0 and os.path.exists(dst):
        local_size = os.path.getsize(dst)
        if local_size == expected_size:
            log(f"  DONE  {filename} (already complete-local)")
            return True

    if os.path.exists(tmp):
        offset = os.path.getsize(tmp)
        if expected_size > 0 and offset == expected_size:
            os.rename(tmp, dst)
            log(f"  DONE  {filename} (already complete-local)")
            return True
    elif os.path.exists(dst):
        # 既存的最终文件先当作 .part 续传
        os.rename(dst, tmp)
        offset = os.path.getsize(tmp)

    headers = {
        "Accept-Encoding": "identity",     # 禁用 gzip，保证 Content-Length = 实际字节
    }
    if offset > 0:
        headers["Range"] = f"bytes={offset}-"

    # 轻微抖动，降低被站点限流/封锁概率
    if REQUEST_JITTER_RANGE[1] > 0:
        time.sleep(random.uniform(REQUEST_JITTER_RANGE[0], REQUEST_JITTER_RANGE[1]))
    log(f"  GET   {filename}  (offset={offset/1024/1024:.1f} MB)")

    with session.get(url, headers=headers, stream=True,
                     timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                     allow_redirects=True) as resp:
        if resp.status_code in (401, 403):
            raise AuthExpired()
        if resp.status_code == 416:
            # Range 超出 —— 说明文件已全部下载好
            if os.path.exists(tmp):
                os.rename(tmp, dst)
            log(f"  DONE  {filename} (already complete)")
            return True
        if resp.status_code == 200 and offset > 0:
            # 服务器忽略 Range，从头重写
            offset = 0
            if os.path.exists(tmp):
                os.remove(tmp)
        elif resp.status_code not in (200, 206):
            resp.raise_for_status()
        if looks_like_login_page(resp):
            raise AuthExpired()

        total = _parse_total_size(resp, offset)
        mode = "ab" if offset > 0 else "wb"
        t0 = time.time()
        written = offset
        last_report = t0
        bar_ctx = nullcontext()
        # 并发模式下多进度条会互相干扰，只在单线程时显示 tqdm
        if MAX_WORKERS == 1 and tqdm is not None and total > 0:
            bar_ctx = tqdm(
                total=total,
                initial=offset,
                unit="B",
                unit_scale=True,
                unit_divisor=1024,
                dynamic_ncols=True,
                smoothing=0.1,
                desc=filename,
                leave=False,
            )

        with open(tmp, mode) as f, bar_ctx as bar:
            for chunk in resp.iter_content(chunk_size=CHUNK):
                if not chunk:
                    continue
                f.write(chunk)
                written += len(chunk)
                if MAX_WORKERS == 1 and tqdm is not None and total > 0 and bar is not None:
                    bar.update(len(chunk))
                else:
                    now = time.time()
                    if now - last_report > 5:
                        speed = (written - offset) / max(now - t0, 0.001) / 1024
                        pct = (written / total * 100) if total else 0
                        log(f"        {pct:5.1f}%  {written/1024/1024:.1f} MB  {speed:.0f} KB/s")
                        last_report = now

    final = os.path.getsize(tmp)
    if total > 0 and final != total:
        raise IOError(f"size mismatch: got {final} vs expected {total}")
    os.rename(tmp, dst)
    log(f"  DONE  {filename}  ({final/1024/1024:.1f} MB)")
    return True


# ---------- 主循环 ----------
_interrupted = False
_tls = threading.local()
_login_lock = threading.Lock()
def _sigint(*_):
    global _interrupted
    _interrupted = True
    log("Interrupted — finishing current file and exiting ...")
signal.signal(signal.SIGINT, _sigint)

def _new_session_with_retries():
    last_err = None
    for attempt in range(1, LOGIN_MAX_RETRIES + 1):
        try:
            # 多线程并发下载时，登录过程串行化，降低代理/OAuth 回调失败概率
            with _login_lock:
                return new_session()
        except (requests.exceptions.RequestException, RuntimeError) as e:
            last_err = e
            wait = RETRY_BASE * (2 ** (attempt - 1))
            # 限制指数退避上限，叠加随机冷却，避免固定节奏触发站点风控
            backoff = min(wait, 120)
            jitter = random.uniform(LOGIN_COOLDOWN_RANGE[0], LOGIN_COOLDOWN_RANGE[1])
            total_wait = backoff + jitter
            log(f"  ! login attempt {attempt}/{LOGIN_MAX_RETRIES} failed: {e}; retry in {total_wait:.1f}s")
            time.sleep(total_wait)
    raise RuntimeError(f"Login failed after {LOGIN_MAX_RETRIES} retries: {last_err}")

def _get_worker_session():
    s = getattr(_tls, "session", None)
    if s is None:
        s = _new_session_with_retries()
        _tls.session = s
        _tls.done_count = 0
    return s

def _download_with_retries(task):
    idx, total_n, fn, mtime, size = task
    if _interrupted:
        return (idx, fn, False, "interrupted")
    session = _get_worker_session()
    done_count = getattr(_tls, "done_count", 0)
    if SESSION_ROTATE_EVERY > 0 and done_count > 0 and done_count % SESSION_ROTATE_EVERY == 0:
        log(f"  Session rotate after {done_count} files — re-logging in ...")
        _tls.session = _new_session_with_retries()
        session = _tls.session
        time.sleep(RELOGIN_COOLDOWN_SEC)
    log(f"[{idx}/{total_n}] {fn}  ({mtime}, {size})")
    fail_streak = 0
    for attempt in range(1, MAX_RETRIES + 1):
        if _interrupted:
            return (idx, fn, False, "interrupted")
        try:
            session = _get_worker_session()
            download_one(session, fn, expected_size=_size_to_bytes(size))
            _tls.done_count = getattr(_tls, "done_count", 0) + 1
            return (idx, fn, True, "")
        except AuthExpired:
            log("  Session expired — re-logging in ...")
            _tls.session = _new_session_with_retries()
            fail_streak = 0
            time.sleep(RELOGIN_COOLDOWN_SEC)
        except (requests.exceptions.RequestException, IOError) as e:
            fail_streak += 1
            wait = RETRY_BASE * (2 ** (attempt - 1))
            log(f"  ! attempt {attempt}/{MAX_RETRIES} failed: {e}; retry in {wait}s")
            if fail_streak >= CONSEC_FAIL_RELOGIN:
                log(f"  ! consecutive failures={fail_streak}, force re-login and cooldown {RELOGIN_COOLDOWN_SEC}s")
                _tls.session = _new_session_with_retries()
                fail_streak = 0
                time.sleep(RELOGIN_COOLDOWN_SEC)
            time.sleep(wait)
    log(f"  XX GIVE UP  {fn}")
    return (idx, fn, False, "failed")


def main():
    if not USERNAME or not PASSWORD:
        print(
            "Missing EOG_USERNAME or EOG_PASSWORD in the environment. "
            "See README and .env.example.",
            file=sys.stderr,
        )
        sys.exit(2)
    session = _new_session_with_retries()
    rows = load_listing(session)
    # 单线程模式复用主会话，避免额外登录一次
    _tls.session = session

    # 启动阶段先本地筛选：仅保留“未完成”文件，避免每次从 [1/总量] 过一遍
    pending_rows = []
    local_done = 0
    for fn, mtime, size in rows:
        expected = _size_to_bytes(size)
        if _is_locally_complete(fn, expected):
            local_done += 1
            continue
        pending_rows.append((fn, mtime, size))

    total_n = len(pending_rows)
    log(f"Local precheck: already complete={local_done}, pending={total_n}")
    if total_n == 0:
        log("Summary: ok=0  failed=0  total=0")
        return

    ok = failed = 0
    tasks = [(idx, total_n, fn, mtime, size) for idx, (fn, mtime, size) in enumerate(pending_rows, 1)]

    if MAX_WORKERS <= 1:
        for task in tasks:
            if _interrupted:
                break
            _, _, success, _ = _download_with_retries(task)
            if success:
                ok += 1
            else:
                failed += 1
    else:
        log(f"Parallel mode: workers={MAX_WORKERS}")
        with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            futures = [ex.submit(_download_with_retries, task) for task in tasks]
            for fut in concurrent.futures.as_completed(futures):
                idx, fn, success, reason = fut.result()
                if reason == "interrupted":
                    continue
                if success:
                    ok += 1
                else:
                    failed += 1
            if _interrupted:
                for fut in futures:
                    fut.cancel()

    log(f"Summary: ok={ok}  failed={failed}  total={total_n}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
