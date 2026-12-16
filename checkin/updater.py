"""版本更新检查与一键替换。

设计原则：
- **检查静默、替换需用户确认**：检查失败不影响签到；替换必须由用户点击确认，
  绝不后台静默替换（开源工具静默执行下载文件风险高、易被杀毒误报）。
- **只从可信源下载**：更新检查优先 GitHub，连不上回退自建更新源
  （国内服务器，见 ``UPDATE_BASE_URL``）；GitHub 下载失败时也切自建源同版本镜像。
  下载地址必须属于本仓库 releases 或自建源同域，防止被劫持。
  自建源的 ``latest.json`` 可带 size/sha256，下载后校验完整性。
- **可回滚**：替换前备份旧 exe，失败时还原。
- **缓存结果**：面板轮询时不会每次都请求 GitHub（默认 1 小时）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from . import __version__

# ---- 配置：用户开源后改成自己的 GitHub 仓库 ----
GITHUB_REPO = "tuxinlab/credit-checkin"
# 优先用 releases.atom（github.com 域名，不受 API 速率限制，无需认证）；
# 匿名 API 每小时仅 60 次/IP，共享出口（公司/校园网）很容易撞限额。
RELEASES_ATOM = "https://github.com/{repo}/releases.atom"
RELEASES_API = "https://api.github.com/repos/{repo}/releases/latest"
CHECK_INTERVAL_SECONDS = 3600  # 缓存 1 小时
HTTP_TIMEOUT = 6

# ---- 自建更新源（国内服务器，可选）----
# 在该地址下放 latest.json 和 exe；GitHub 连不上时才读它，GitHub 下载失败时也用它兜底。
# 读取优先级：环境变量 CREDIT_CHECKIN_UPDATE_BASE > 配置 update.base_url > 本常量。
UPDATE_BASE_URL = "https://tuxinlab.cn/credit-checkin"
MANIFEST_NAME = "latest.json"


@dataclass
class UpdateInfo:
    current: str
    latest: str = ""
    has_update: bool = False
    release_url: str = ""
    download_url: str = ""
    notes: str = ""
    checked_at: float = 0.0
    error: str = ""
    sha256: str = ""      # 自建源提供时用于完整性校验
    size: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "current": self.current,
            "latest": self.latest,
            "has_update": self.has_update,
            "release_url": self.release_url,
            "download_url": self.download_url,
            "notes": self.notes[:500],
            "error": self.error,
        }


_cache: Optional[UpdateInfo] = None


def _configured() -> bool:
    return bool(GITHUB_REPO) and "/" in GITHUB_REPO


def _load_base_url() -> str:
    """自建更新源地址（去掉尾部斜杠）；没配置返回空串。

    优先级：环境变量 > 用户目录 config.json 的 ``update.base_url`` > 模块常量。
    这样换服务器不用重新发版，改配置即可。
    """
    url = (os.environ.get("CREDIT_CHECKIN_UPDATE_BASE") or "").strip()
    if not url:
        try:
            from .paths import config_path

            cfg_file = config_path()
            if cfg_file.is_file():
                data = json.loads(cfg_file.read_text(encoding="utf-8"))
                section = data.get("update") if isinstance(data, dict) else None
                if isinstance(section, dict):
                    url = str(section.get("base_url") or "").strip()
        except Exception:
            url = ""
    if not url:
        url = UPDATE_BASE_URL
    return url.rstrip("/")


def _version_key(value: str) -> tuple:
    """把版本号转成可比较的元组：'0.1.2' -> (0, 1, 2)。非数字段按 0 处理。"""
    parts = re.findall(r"\d+", str(value or ""))
    return tuple(int(p) for p in parts) if parts else (0,)


def _is_newer(latest: str, current: str) -> bool:
    return _version_key(latest) > _version_key(current)


def _pick_asset(release: Dict[str, Any]) -> str:
    """优先选 Windows exe 资产（.exe），否则给 releases 页面。"""
    for asset in (release.get("assets") or []):
        name = str(asset.get("name", "")).lower()
        if name.endswith(".exe"):
            return str(asset.get("browser_download_url", "") or "")
    return str(release.get("html_url", "") or "")


def _fetch_manifest() -> UpdateInfo:
    """从自建源 ``latest.json`` 读版本信息（国内服务器，不受 GitHub 访问限制）。

    期望格式::

        {"version": "0.1.11", "download_url": "https://dl.example.com/cc/CreditCheckin-0.1.11.exe",
         "sha256": "...", "size": 10779030, "notes": "...", "release_url": "..."}
    """
    base = _load_base_url()
    if not base:
        raise ValueError("未配置自建更新源")
    url = f"{base}/{MANIFEST_NAME}"
    req = urllib.request.Request(
        url, headers={"Cache-Control": "no-cache",
                      "User-Agent": "credit-checkin-updater"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        raw = resp.read().decode("utf-8", "replace")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("latest.json 不是对象")
    info = UpdateInfo(current=__version__, checked_at=time.time())
    info.latest = str(data.get("version") or "").lstrip("v")
    if not info.latest:
        raise ValueError("latest.json 缺少 version")
    info.download_url = str(data.get("download_url") or "")
    info.sha256 = str(data.get("sha256") or "").strip().lower()
    try:
        info.size = int(data.get("size") or 0)
    except (TypeError, ValueError):
        info.size = 0
    info.notes = str(data.get("notes") or "")
    info.release_url = str(data.get("release_url") or info.download_url)
    if info.download_url and not _is_allowed_download(info.download_url):
        raise ValueError("latest.json 的下载地址不在信任范围内")
    info.has_update = _is_newer(info.latest, __version__)
    return info


def _fetch_atom() -> UpdateInfo:
    """从 releases.atom 解析最新版本。github.com 域名，不受 API 速率限制。"""
    import xml.etree.ElementTree as ET
    info = UpdateInfo(current=__version__, checked_at=time.time())
    url = RELEASES_ATOM.format(repo=GITHUB_REPO)
    req = urllib.request.Request(
        url, headers={"Accept": "application/atom+xml",
                      "User-Agent": "credit-checkin-updater"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        xml_bytes = resp.read()
    ns = {"a": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(xml_bytes)
    entry = root.find("a:entry", ns)
    if entry is None:
        raise ValueError("feed 中没有 release")
    link_el = entry.find("a:link", ns)
    href = str(link_el.get("href", "")) if link_el is not None else ""
    matched = re.search(r"/releases/tag/([^/]+)/?$", href)
    if not matched:
        raise ValueError("无法从 feed 解析 tag")
    raw_tag = matched.group(1)
    tag = raw_tag.lstrip("v")
    info.latest = tag
    info.release_url = href
    info.download_url = (f"https://github.com/{GITHUB_REPO}"
                         f"/releases/download/{raw_tag}/CreditCheckin.exe")
    title_el = entry.find("a:title", ns)
    info.notes = (title_el.text or "") if title_el is not None else ""
    info.has_update = bool(tag) and _is_newer(tag, __version__)
    return info


def _fetch_api() -> UpdateInfo:
    """GitHub Releases API（能拿到详细说明，但匿名请求有速率限制）。"""
    info = UpdateInfo(current=__version__, checked_at=time.time())
    url = RELEASES_API.format(repo=GITHUB_REPO)
    req = urllib.request.Request(
        url, headers={"Accept": "application/vnd.github+json",
                      "User-Agent": "credit-checkin-updater"})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    tag = str(data.get("tag_name", "") or "").lstrip("v")
    info.latest = tag
    info.release_url = str(data.get("html_url", "") or "")
    info.download_url = _pick_asset(data)
    info.notes = str(data.get("body", "") or "")
    info.has_update = bool(tag) and _is_newer(tag, __version__)
    return info


def _fetch() -> UpdateInfo:
    """按「GitHub atom → GitHub API → 自建源」顺序尝试，都失败则静默降级。

    能连 GitHub 的用户优先走 GitHub（官方 Release）；连不上的才回退到
    国内自建源 latest.json。下载阶段 GitHub 失败时，download_update()
    还会用自建源做同版本镜像兜底。
    """
    info = UpdateInfo(current=__version__, checked_at=time.time())
    sources = []
    if _configured():
        sources.extend((("atom", _fetch_atom), ("api", _fetch_api)))
    if _load_base_url():
        sources.append(("mirror", _fetch_manifest))
    if not sources:
        info.error = "未配置更新源"
        return info
    errors = []
    for name, fetcher in sources:
        try:
            return fetcher()
        except Exception as exc:  # 网络/限流/解析失败：换下一个，都失败则静默降级
            errors.append(f"{name}:{type(exc).__name__}")
    info.error = " / ".join(errors)
    return info


def check_update(*, force: bool = False) -> UpdateInfo:
    """检查更新，带缓存。force=True 忽略缓存（用于手动点"检查更新"）。"""
    global _cache
    now = time.time()
    if (not force and _cache is not None
            and now - _cache.checked_at < CHECK_INTERVAL_SECONDS):
        return _cache
    _cache = _fetch()
    return _cache


def clear_cache() -> None:
    global _cache
    _cache = None


# ---------------- 一键替换 ----------------
MAX_DOWNLOAD_BYTES = 150 * 1024 * 1024  # 远大于实际 11MB，防异常大文件
DOWNLOAD_DEADLINE = 180                 # 下载总耗时上限（秒）
APPLY_STALE_SECONDS = 180               # 更新无进度超过此时长即视为僵死，允许重新发起

# 更新进度（供面板轮询）。下载在后台线程进行，避免长请求把界面卡住，
# 也让用户能看到百分比而不是干等。
_progress: Dict[str, Any] = {
    "phase": "idle",        # idle / downloading / verifying / replacing / restarting / error
    "downloaded": 0,
    "total": 0,
    "latest": "",
    "error": "",
    "updated_at": 0.0,
}
_progress_lock = threading.Lock()
_apply_lock = threading.Lock()
_apply_thread: Optional[threading.Thread] = None


def _set_progress(**kwargs: Any) -> None:
    with _progress_lock:
        _progress.update(kwargs)
        _progress["updated_at"] = time.time()


def download_progress() -> Dict[str, Any]:
    """当前更新进度快照。"""
    with _progress_lock:
        return dict(_progress)


def _is_allowed_download(url: str) -> bool:
    """只接受自建源同域或本仓库 releases 的地址，避免更新被指向任意地址。

    强制 https：http 明文下载可被中间人替换，即使域名对也不能用。
    """
    if not url.startswith("https://"):
        return False
    if url.startswith(f"https://github.com/{GITHUB_REPO}/releases/download/"):
        return True
    base = _load_base_url()
    return bool(base) and url.startswith(base + "/")


def _download_candidates(info: "UpdateInfo") -> list:
    """候选下载地址。

    Release 同时提供 ``CreditCheckin.exe``（固定名）和
    ``CreditCheckin-<版本>.exe``（带版本号）两个附件；任一缺失时回退到另一个，
    避免发版时漏传某个名字导致一键更新直接失败。
    """
    base = info.download_url
    if not base:
        return []
    out = [base]
    folder, _, name = base.rpartition("/")
    if name == "CreditCheckin.exe":
        out.append(f"{folder}/CreditCheckin-{info.latest}.exe")
    elif re.fullmatch(r"CreditCheckin-[\d.]+\.exe", name):
        out.append(f"{folder}/CreditCheckin.exe")
    return list(dict.fromkeys(out))


def _resolve_mirror(info: "UpdateInfo") -> Optional["UpdateInfo"]:
    """GitHub 下载失败时的国内镜像兜底。

    读自建源 latest.json，只有版本与本次目标完全一致才用——否则可能把旧包
    当成新版装给用户。已经在用自建源时返回 None，避免重复尝试。
    """
    base = _load_base_url()
    if not base or not info.download_url:
        return None
    if info.download_url.startswith(base + "/"):
        return None
    try:
        mirror = _fetch_manifest()
    except Exception:
        return None
    if mirror.latest != info.latest or not mirror.download_url:
        return None
    return mirror


def _friendly_network_error(exc: BaseException) -> str:
    """把底层网络异常翻译成用户看得懂的中文。

    ``[SSL: UNEXPECTED_EOF_WHILE_READING]`` 这类错误直接显示给用户毫无意义，
    而且会让人以为程序坏了——实际多半是代理/弱网把 TLS 连接掐断了。
    """
    text = str(exc).lower()
    if "ssl" in text or "eof" in text or "unexpected_eof" in text:
        return "下载中断（网络不稳定或被代理干扰），请重试（会接着已下载的部分继续）"
    if "timed out" in text or "timeout" in text:
        return "下载超时，请检查网络后重试"
    if "getaddrinfo" in text or "name or service" in text or "nodename" in text:
        return "无法连接更新服务器，请检查网络"
    return "下载失败，请检查网络后重试"


def _fetch_once(url: str, dest: Path) -> int:
    """单次下载，支持从已写入的部分续传（Range），返回累计字节数。"""
    have = dest.stat().st_size if dest.exists() else 0
    headers = {"User-Agent": "credit-checkin-updater"}
    if have:
        headers["Range"] = f"bytes={have}-"
    req = urllib.request.Request(url, headers=headers)
    started = time.time()
    # 连接超时 30 秒；同时限制总耗时，避免网络极差时无限挂起、界面永远卡在「下载中」
    with urllib.request.urlopen(req, timeout=30) as resp:
        status = getattr(resp, "status", 200)
        if have and status != 206:  # 服务端不支持续传，只能从头写
            have = 0
        try:
            declared = int(resp.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            declared = 0  # GitHub 走 302 跳转，个别情况下拿不到总长度
        total = declared + have if status == 206 else declared
        _set_progress(phase="downloading", downloaded=have, total=total, error="")
        with dest.open("ab" if have else "wb") as fh:
            while True:
                if time.time() - started > DOWNLOAD_DEADLINE:
                    # 保留已写入部分：下次调用会带 Range 续传
                    raise RuntimeError("下载超时（网络过慢），请稍后重试")
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                have += len(chunk)
                if have > MAX_DOWNLOAD_BYTES:
                    fh.close()
                    dest.unlink(missing_ok=True)
                    raise RuntimeError("下载文件异常偏大，已中止")
                fh.write(chunk)
                _set_progress(downloaded=have)
    return have


def _fetch_to_file(url: str, dest: Path, retries: int = 3) -> int:
    """下载到 dest，网络中断自动重试并续传；返回最终字节数。

    弱网（尤其开着代理）下 TLS 可能在传输中途被掐断，表现为
    ``UNEXPECTED_EOF_WHILE_READING``。这类中断是可恢复的：已写入部分保留，
    下次带 Range 从断点继续，不用从头再下 10MB。
    """
    last: BaseException | None = None
    for attempt in range(retries):
        try:
            return _fetch_once(url, dest)
        except urllib.error.HTTPError:
            raise  # 404 交给上层切候选；其它 HTTP 错误重试也没用
        except Exception as exc:  # noqa: BLE001 - 网络类异常都按可重试处理
            last = exc
            if attempt < retries - 1:
                _set_progress(error=f"网络中断，正在重试（{attempt + 2}/{retries}）…")
                time.sleep(1.0 + attempt)
                continue
            raise RuntimeError(_friendly_network_error(exc)) from None
    raise RuntimeError(_friendly_network_error(last if last else RuntimeError("下载失败")))


def download_update(info: "UpdateInfo", dest_dir: Path) -> Path:
    """下载新版本 exe 并校验 PE 文件头，返回落盘路径。"""
    url = info.download_url
    if not info.has_update or not url:
        raise RuntimeError("没有可用的新版本")
    if not _is_allowed_download(url):
        raise RuntimeError("下载地址不属于本仓库，已拒绝")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    # 带时间戳：允许卡死重试时新旧下载并存，互不覆盖
    tmp = dest_dir / f"CreditCheckin-{int(time.time() * 1000)}.download"
    final = dest_dir / "CreditCheckin.new.exe"

    source_info = info
    errors: list = []

    def _attempt(candidates: list) -> bool:
        """依次尝试候选地址；切换源前删除半截文件，避免不同源的数据混写。"""
        for candidate in candidates:
            try:
                _fetch_to_file(candidate, tmp)
                return True
            except Exception as exc:  # noqa: BLE001 - 换下一个候选 / 换镜像
                errors.append(str(exc) or type(exc).__name__)
                tmp.unlink(missing_ok=True)
                continue
        return False

    ok = _attempt(_download_candidates(info))
    if not ok:
        mirror = _resolve_mirror(info)
        if mirror is not None:
            _set_progress(phase="downloading", downloaded=0, total=0,
                          error="GitHub 下载失败，切换国内镜像…")
            source_info = mirror
            ok = _attempt(_download_candidates(mirror))
    if not ok:
        raise RuntimeError(errors[-1] if errors else "下载失败：发布页找不到 exe 附件")

    _set_progress(phase="verifying")
    with tmp.open("rb") as fh:
        magic = fh.read(2)
    if magic != b"MZ":  # 必须在关闭句柄后删除，否则 Windows 下报占用
        tmp.unlink(missing_ok=True)
        raise RuntimeError("下载内容不是有效的 Windows 程序，已中止")
    # 清单声明了大小时必须严格一致：截断的 exe 能通过 MZ 头检查，
    # 但启动时会报「Could not load PyInstaller's embedded PKG archive」。
    if source_info.size:
        actual_size = tmp.stat().st_size
        if actual_size != source_info.size:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"下载不完整（{actual_size}/{source_info.size} 字节），请重试")
    # 清单带 sha256 时做完整性校验：防止传输截断或被替换
    if source_info.sha256:
        actual = hashlib.sha256(tmp.read_bytes()).hexdigest()
        if actual != source_info.sha256:
            tmp.unlink(missing_ok=True)
            raise RuntimeError("下载文件校验失败（sha256 不匹配），已中止")
    tmp.replace(final)
    return final


def build_apply_script(target: Path, new_file: Path, pid: int) -> Path:
    """生成替换脚本：等面板退出 → 备份旧 exe → 覆盖 → 启动新版 → 清理。

    用系统本地编码（mbcs/GBK）写批处理，保证含中文的路径也能正确解析。
    """
    script = target.parent / "_apply_update.bat"
    # 用「能否把旧 exe 改名」判断文件是否已释放，比查 PID 更可靠：
    # onefile 的 bootloader 可能在子进程退出后仍短暂持有文件句柄。
    content = f"""@echo off
setlocal enabledelayedexpansion
rem 清除 PyInstaller 运行时环境变量：新进程若继承旧的解压目录(_MEIxxxx)
rem 会因该目录已被上一进程清理而启动失败
set "_MEIPASS2="
set "_PYI_APPLICATION_HOME_DIR="
set "_PYI_ARCHIVE_FILE="
set "_PYI_PARENT_PROCESS_LEVEL="
set "_PYI_SPLASH_IPC="
set "OLD={target}"
set "NEW={new_file}"
set "BAK={target}.bak"

set /a n=0
:waitfree
if exist "%BAK%" del /f /q "%BAK%" >nul 2>&1
move /y "%OLD%" "%BAK%" >nul 2>&1
if errorlevel 1 (
  set /a n+=1
  if !n! geq 90 goto giveup
  ping -n 2 127.0.0.1 >nul
  goto waitfree
)

move /y "%NEW%" "%OLD%" >nul 2>&1
if errorlevel 1 goto restore

start "" "%OLD%"
ping -n 3 127.0.0.1 >nul
del /f /q "%BAK%" >nul 2>&1
del /f /q "%NEW%" >nul 2>&1
del /f /q "%~f0" >nul 2>&1
exit /b 0

:restore
if exist "%BAK%" move /y "%BAK%" "%OLD%" >nul 2>&1
if exist "%OLD%" start "" "%OLD%"
exit /b 1

:giveup
if exist "%NEW%" del /f /q "%NEW%" >nul 2>&1
if exist "%OLD%" start "" "%OLD%"
exit /b 2
"""
    # cmd 解析 .bat 必须用 CRLF；LF-only 会把所有命令拼成一行而静默失效。
    script.write_bytes(content.replace("\n", "\r\n").encode("mbcs", "replace"))
    return script


def apply_update(info: "UpdateInfo", data_dir: Path) -> Dict[str, Any]:
    """启动后台更新流程并立即返回，进度通过 :func:`download_progress` 查询。

    面板是 ThreadingHTTPServer，下载放到后台线程，前端才能轮询到进度；
    否则长请求会让界面长时间无反馈，用户无法判断是卡住还是在下载。
    """
    from . import paths
    global _apply_thread
    if not paths.is_frozen():
        return {"ok": False, "message": "源码模式请用 git pull 更新，不支持自动替换"}
    if not info.has_update:
        return {"ok": False, "message": "当前已是最新版本"}
    with _apply_lock:
        if _apply_thread is not None and _apply_thread.is_alive():
            with _progress_lock:
                idle = time.time() - _progress["updated_at"]
            if idle < APPLY_STALE_SECONDS:
                return {"ok": False,
                        "message": "更新正在进行中，请稍候（若长时间无进度，请重启面板后再试）"}
            # 后台线程卡死但没退出：允许重新发起，否则用户会被永久锁在「进行中」
            _set_progress(phase="idle", downloaded=0, total=0, error="")
        _apply_thread = threading.Thread(
            target=_apply_worker, args=(info, Path(data_dir)), daemon=True)
        _apply_thread.start()
    return {"ok": True, "started": True, "latest": info.latest,
            "message": f"开始下载 v{info.latest}…"}


def _apply_worker(info: "UpdateInfo", data_dir: Path) -> None:
    """后台流程：下载 → 校验 → 生成替换脚本 → 启动脚本 → 退出本进程。"""
    try:
        target = Path(sys.executable).resolve()
        new_file = download_update(info, data_dir / "update")
        script = build_apply_script(target, new_file, os.getpid())
        _set_progress(phase="replacing")
        # 直接 cmd /c 调用脚本，不要用 start：无控制台环境下 start 会挂起，
        # 且会把空标题 "" 误当成要打开的文件。Popen 不等待，退出后脚本继续跑。
        subprocess.Popen(
            ["cmd", "/c", str(script)],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            close_fds=True, cwd=str(script.parent),
        )
        _set_progress(phase="restarting")
        time.sleep(1.2)  # 给前端留出读到最终状态并提示的时间
        os._exit(0)
    except Exception as exc:  # noqa: BLE001 - 把失败原因原样告诉用户
        _set_progress(phase="error", error=str(exc))
