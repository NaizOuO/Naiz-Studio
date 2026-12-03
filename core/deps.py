"""模組需要的外部元件:判斷是否已安裝、下載安裝,以及不閃主控台地執行外部程式。

實際要下載什麼由各模組自己宣告 Dependency,這裡只提供通用流程。
"""

import hashlib
import http.client
import platform
import re
import shutil
import socket
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import paths

# 用 pythonw 啟動時,呼叫命令列程式預設會跳出黑色主控台視窗
NO_WINDOW = 0x08000000 if platform.system() == "Windows" else 0
_SHA256_PATTERN = re.compile(r"\b[0-9a-fA-F]{64}\b")


class Cancelled(Exception):
    pass


class ChecksumError(Exception):
    pass


class DiskSpaceError(Exception):
    pass


DISK_FULL = 28      # errno ENOSPC;Windows 的「磁碟已滿」也會對應到這個值
SPACE_MARGIN = 100 * 1024 * 1024


def _check_space(dep, folder, total):
    """壓縮檔和解出來的檔案會同時存在,至少要有兩倍大小再多留一點(單一檔案只要一份);不夠就在下載前停下來。"""
    if not total:
        return
    single = not dep.folder and not dep.installer and list(dep.files.values()) == [None]
    need = total + (0 if single else max(total, dep.install_size)) + SPACE_MARGIN     # 單一檔案下載完直接改名
    free = shutil.disk_usage(folder).free
    if free < need:
        raise DiskSpaceError(f"磁碟空間不足：下載 {dep.name} 約需要 {human_size(need)}，"
                             f"目前只剩 {human_size(free)}，請先清出空間再重試")


def human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}TB"


# 外部程式不接 Naiz Studio 的標準輸入:MCP 模式時標準輸入是和 AI 對話的管線,
# 外部程式(例如 yt-dlp)接到它會一直等著讀,整個工具卡住
def run(args, **kwargs):
    kwargs.setdefault("creationflags", NO_WINDOW)
    if "input" not in kwargs:
        kwargs.setdefault("stdin", subprocess.DEVNULL)
    return subprocess.run([str(a) for a in args], **kwargs)


def popen(args, **kwargs):
    kwargs.setdefault("creationflags", NO_WINDOW)
    kwargs.setdefault("stdin", subprocess.DEVNULL)
    return subprocess.Popen([str(a) for a in args], **kwargs)


def kill_tree(proc):
    """連同子程式一起結束;打包成單一 exe 的工具會再開子程式,只結束外層時裡面會繼續跑。"""
    if proc.poll() is not None:
        return
    if platform.system() == "Windows":
        run(["taskkill", "/T", "/F", "/PID", proc.pid], capture_output=True)
    else:
        proc.kill()


@dataclass
class Dependency:
    """一個要下載的元件。

    files: 安裝後的檔名(相對於 bin/ 或 models/)-> 若下載的是壓縮檔(zip 或 tar.bz2),對應壓縮檔內路徑的結尾
           (例如 "bin/ffmpeg.exe");直接下載單一檔案時值填 None。
           有設定 folder 時,files 只用來判斷是否已安裝。
    folder: 把整個壓縮檔解壓到這個子資料夾(自動去掉共同的最上層資料夾),適合需要一堆 DLL 的程式。
    location: "bin" 放執行檔,"models" 放模型,"fonts" 放下載的字型(setting/fonts/downloads/)。
    check_args: 安裝後用這些參數執行第一個檔案,回傳碼為 0 才算安裝成功。
    sha256: 固定版本的 SHA-256;有填就不再另外抓驗證檔。
    sha256_url: 官方公布的 SHA-256 檔案;有填就會在安裝前驗證下載內容。
    sha256_name: 驗證檔若是「雜湊 檔名」清單,用這個檔名找對應的那一行。
    """

    id: str
    name: str
    purpose: str
    size_text: str
    url: str
    files: dict
    check_args: list = field(default_factory=list)
    sha256: str = ""
    sha256_url: str = ""
    sha256_name: str = ""
    folder: str = ""
    location: str = "bin"
    installer: str = ""         # "msi"/"nsis":下載的是 Windows 安裝檔,只解出檔案,不會真的安裝到系統
    install_size: int = 0       # 解開後大約多大(位元組);沒填就以下載大小推估
    keep: tuple = ()            # 安裝檔裡只留這些檔案(安裝後的相對路徑);沒填就全部留下
    # 要先下載好幾個檔案、再在本地做出 files 的(例如官方模型轉成 whisper.cpp 格式):
    # parts = ((檔名, 網址, 大小, SHA-256), ...) 下載到暫存資料夾;build(暫存資料夾, 目標檔, progress, cancel) 做出目標檔。
    # 下載好的部分會留著,中途取消或失敗時下次不用重下載;做好後暫存資料夾刪掉
    parts: tuple = ()
    build: object = None

    @property
    def base_dir(self):
        if self.location == "fonts":
            return paths.FONTS_DIR / "downloads"
        return paths.MODELS_DIR if self.location == "models" else paths.BIN_DIR

    def path(self, filename=None):
        return self.base_dir / (filename or next(iter(self.files)))

    def place(self) -> str:
        """下載後放在哪個資料夾(相對於程式資料夾),顯示給使用者看,例如「models\\llm」。"""
        folder = self.base_dir / self.folder if self.folder else self.path().parent
        try:
            return str(folder.relative_to(paths.APP_DIR))
        except ValueError:
            return str(folder)

    def installed(self) -> bool:
        return all((self.base_dir / name).is_file() and (self.base_dir / name).stat().st_size > 0
                   for name in self.files)


FFMPEG = Dependency(
    id="ffmpeg",
    name="FFmpeg",
    purpose="處理影片與音訊，例如合併影像和聲音、轉換格式",
    size_text="約 106 MB",
    url="https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
    files={"ffmpeg.exe": "bin/ffmpeg.exe", "ffprobe.exe": "bin/ffprobe.exe"},
    check_args=["-version"],
    sha256_url="https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip.sha256",
)


def fetch_expected_sha256(dep: Dependency) -> str:
    """從官方驗證檔取出雜湊值。支援「雜湊 檔名」清單、只有一串雜湊、PowerShell Get-FileHash 格式。"""
    request = urllib.request.Request(dep.sha256_url, headers={"User-Agent": "NaizStudio"})
    with urllib.request.urlopen(request, timeout=30) as response:
        text = response.read(1024 * 1024).decode("utf-8", "replace")
    for line in text.splitlines():
        match = _SHA256_PATTERN.search(line)
        if not match:
            continue
        if dep.sha256_name and dep.sha256_name not in (token.lstrip("*") for token in line.split()):
            continue
        return match.group(0).lower()
    raise ChecksumError(f"找不到 {dep.name} 的官方驗證碼，為了安全已停止安裝")


def _open_archive(archive_path):
    """回傳 (壓縮檔物件, [(檔內路徑, 開啟函式)]),支援 zip 與 tar.bz2 / tar.gz。"""
    if zipfile.is_zipfile(archive_path):
        archive = zipfile.ZipFile(archive_path)
        entries = [(info.filename.replace("\\", "/"), lambda info=info: archive.open(info))
                   for info in archive.infolist() if not info.is_dir()]
    else:
        archive = tarfile.open(archive_path)
        entries = [(member.name, lambda member=member: archive.extractfile(member))
                   for member in archive.getmembers() if member.isfile()]
    return archive, entries


def _extract_folder(dep: Dependency, archive_path):
    destination = dep.base_dir / dep.folder
    staging = dep.base_dir / f".{dep.folder}.part"
    shutil.rmtree(staging, ignore_errors=True)
    archive, entries = _open_archive(archive_path)
    with archive:
        names = [name for name, _ in entries]
        tops = {name.split("/", 1)[0] for name in names}
        strip = len(next(iter(tops))) + 1 if len(tops) == 1 and all("/" in n for n in names) else 0
        root = staging.resolve()
        for name, opener in entries:
            target = (staging / name[strip:]).resolve()
            # 防止壓縮檔裡用 ../ 把檔案寫到資料夾外面
            if root not in target.parents:
                raise ValueError(f"下載的 {dep.name} 內容異常，已停止安裝")
            target.parent.mkdir(parents=True, exist_ok=True)
            with opener() as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
    shutil.rmtree(destination, ignore_errors=True)
    staging.replace(destination)


def _extract_msi(dep: Dependency, archive_path):
    """用 Windows 內建的 msiexec 把安裝檔的內容解出來(/a 是管理員安裝,只解檔案,不寫登錄檔、不需要系統管理員)。"""
    destination = dep.base_dir / dep.folder
    staging = dep.base_dir / f".{dep.folder}.part"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    result = run(["msiexec", "/a", str(Path(archive_path).resolve()), "/qn",
                  f"TARGETDIR={staging.resolve()}"], capture_output=True, timeout=1800)
    if result.returncode != 0:
        raise RuntimeError(f"{dep.name} 解壓縮失敗(msiexec 代碼 {result.returncode})")
    for leftover in staging.glob("*.msi"):      # 解出來的安裝檔副本用不到
        leftover.unlink(missing_ok=True)
    if not any((staging / name).exists() for name in dep.files):
        # 有些安裝檔會多包一層資料夾,往下找一層
        inner = [p for p in staging.iterdir() if p.is_dir()]
        if len(inner) == 1 and any((inner[0] / name).exists() for name in dep.files):
            for item in list(inner[0].iterdir()):
                item.replace(staging / item.name)
            inner[0].rmdir()
    shutil.rmtree(destination, ignore_errors=True)
    staging.replace(destination)


def _nsis_entries(data):
    """讀 NSIS 3(Unicode、整包 LZMA 壓縮)安裝檔的內容:回傳 (解開的資料, 暫存檔, [(安裝後路徑, 資料位置)])。

    不執行安裝程式,直接照安裝腳本找出「把哪個檔案放到安裝資料夾的哪裡」,
    所以不會寫登錄檔、不會出現系統管理員權限的詢問。
    """
    import lzma
    import mmap
    import struct
    import tempfile

    start = data.find(b"\xef\xbe\xad\xdeNullsoftInst")
    if start < 4:
        raise ValueError("不是可以辨識的安裝檔")
    body = start + 24
    props, dict_size = data[body], struct.unpack_from("<I", data, body + 1)[0]
    if props != 0x5D:
        raise ValueError("安裝檔的壓縮方式不支援")
    decoder = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[
        {"id": lzma.FILTER_LZMA1, "lc": 3, "lp": 0, "pb": 2, "dict_size": dict_size}])
    # 解開後有好幾百 MB,寫到暫存檔再對應回來,不要整個放在記憶體裡
    stream = tempfile.TemporaryFile()
    view = memoryview(data)[body + 5:]
    for offset in range(0, len(view), 4 * 1024 * 1024):
        stream.write(decoder.decompress(view[offset:offset + 4 * 1024 * 1024]))
    stream.flush()
    s = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ)
    header_len = struct.unpack_from("<I", s, 0)[0]
    header = s[4:4 + header_len]
    blocks = [struct.unpack_from("<II", header, 4 + i * 8) for i in range(8)]
    entries_at, entry_count = blocks[2]
    strings_at = blocks[3][0]
    names = {21: "$INSTDIR"}

    def text(index):
        at, chars = strings_at + index * 2, []
        while True:
            code = struct.unpack_from("<H", header, at)[0]
            at += 2
            if code == 0:
                return "".join(chars)
            if code in (1, 2, 3, 4):        # 語言字串、系統資料夾、變數、跳脫字元,後面跟一個參數
                value = struct.unpack_from("<H", header, at)[0]
                at += 2
                if code == 4:
                    chars.append(chr(value))
                else:
                    number = (value & 0x7F) | (((value >> 8) & 0x7F) << 7)
                    chars.append(names.get(number, f"${number}") if code == 3 else f"<{number}>")
            else:
                chars.append(chr(code))

    files, out_dir = [], None
    for index in range(entry_count):
        opcode, *parms = struct.unpack_from("<7I", header, entries_at + index * 28)
        if opcode == 11 and parms[1]:       # 切換輸出資料夾
            out_dir = text(parms[0])
        elif opcode == 20 and out_dir and out_dir.startswith("$INSTDIR"):   # 放一個檔案
            folder = out_dir[len("$INSTDIR"):].strip("\\")
            relative = "/".join(part for part in (folder.replace("\\", "/"), text(parms[1])) if part)
            files.append((relative, 4 + header_len + parms[2]))
    return s, stream, files


def _extract_nsis(dep: Dependency, archive_path):
    """從 NSIS 安裝檔解出 dep.keep 列出的檔案(沒列就全部)到 dep.folder。"""
    import struct

    destination = dep.base_dir / dep.folder
    staging = dep.base_dir / f".{dep.folder}.part"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    root = staging.resolve()
    keep = {name.lower() for name in dep.keep}
    with open(archive_path, "rb") as fp:
        data = fp.read()
    s, stream, files = _nsis_entries(data)
    try:
        for relative, at in files:
            if keep and relative.lower() not in keep:
                continue
            target = (staging / relative).resolve()
            if root not in target.parents:
                raise ValueError(f"下載的 {dep.name} 內容異常，已停止安裝")
            size = struct.unpack_from("<I", s, at)[0] & 0x7FFFFFFF
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(s[at + 4:at + 4 + size])
    finally:
        s.close()
        stream.close()
    if keep and {p.relative_to(staging).as_posix().lower() for p in staging.rglob("*") if p.is_file()} != keep:
        raise ValueError(f"下載的 {dep.name} 少了需要的檔案，已停止安裝")
    shutil.rmtree(destination, ignore_errors=True)
    staging.replace(destination)


def _extract_files(dep: Dependency, download):
    base = dep.base_dir
    archive, entries = (None, [])
    if any(suffix is not None for suffix in dep.files.values()):
        archive, entries = _open_archive(download)
    try:
        for target, member_suffix in dep.files.items():
            destination = base / target
            destination.parent.mkdir(parents=True, exist_ok=True)
            partial = destination.with_name(destination.name + ".part")
            if member_suffix is None and len(dep.files) == 1:
                download.replace(partial)           # 單一大檔(例如十幾 GB 的模型)直接改名,不用再複製一份
            elif member_suffix is None:
                shutil.copyfile(download, partial)
            else:
                opener = next((open_ for name, open_ in entries if name.endswith(member_suffix)), None)
                if opener is None:
                    raise ValueError(f"下載的 {dep.name} 裡找不到 {member_suffix}")
                with opener() as src, open(partial, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            partial.replace(destination)
    finally:
        if archive is not None:
            archive.close()


RETRIES = 5                 # 連線被切斷、逾時時自動重試幾次
TIMEOUT = 20                # 連線或下載中這麼久沒有收到資料就重試(從斷掉的地方接著下載)
NETWORK_ERRORS = (ConnectionError, TimeoutError, urllib.error.URLError, http.client.IncompleteRead,
                  http.client.RemoteDisconnected)


def _open(request, cancel):
    """連線:放在另一個執行緒等,等待中按取消會馬上停(不用等到逾時)。取消後才連上的連線會自己關掉。"""
    box, lock = {}, threading.Lock()

    def connect():
        try:
            response = urllib.request.urlopen(request, timeout=TIMEOUT)
        except BaseException as exc:
            box["error"] = exc
            return
        with lock:
            if box.get("abandoned"):
                response.close()
            else:
                box["response"] = response

    thread = threading.Thread(target=connect, daemon=True)
    thread.start()
    while thread.is_alive():
        if cancel is not None and cancel.wait(0.1):
            with lock:
                box["abandoned"] = True
                if "response" in box:
                    box["response"].close()
            raise Cancelled()
        thread.join(0.05)
    if "error" in box:
        raise box["error"]
    return box["response"]


def _watch_cancel(response, cancel):
    """下載中按取消:直接切斷連線,卡在等資料的讀取會馬上結束。回傳停止監看用的 Event。"""
    stop = threading.Event()
    if cancel is None:
        return stop

    def watch():
        while not stop.is_set():
            if cancel.wait(0.1):
                # Windows 上 shutdown 不會中斷已經在等資料的讀取,要直接關掉連線:
                # 先 detach 再關,原本的物件就不會再關一次同一個連線
                try:
                    handle = response.fp.raw._sock.detach()
                    if handle != -1:
                        socket.socket(fileno=handle).close()
                except Exception:
                    pass
                return

    threading.Thread(target=watch, daemon=True).start()
    return stop


# 同時開好幾條連線、各下載檔案的不同段落:GitHub 一條連線常被限速,
# 2026-10-12 實測(交替各 30 秒、三輪):1 條平均 0.05 MB/s、4 條 0.31 MB/s;8 條和 4 條差不多。
# Hugging Face 一條就跑滿網路(約 11.5 MB/s),多開不會更快也不會更慢。
PARALLEL_MIN = 32 * 1024 * 1024     # 檔案(和剩下要下載的)這麼大以上才分段(小檔案一條就好)
SWITCH_AFTER = 3.0                  # 一條連線下載這麼多秒後看速度
SLOW = 4 * 1024 * 1024              # 一條連線每秒不到這麼多:改成分段(實測 Hugging Face 一條約 11.5 MB/s,分段反而慢一點)
SEGMENT_MIN = 8 * 1024 * 1024       # 每段多大:檔案的 1/18(每條連線約分到 3 段),介於 8～64 MB。
SEGMENT_MAX = 64 * 1024 * 1024      # 太小的段落每段都要重新連線、轉址,實測 4 MB 一段在 Hugging Face 反而比一條慢 25%
START_CONNECTIONS = 2
MAX_CONNECTIONS = 6
GROW_EVERY = 3.0                    # 每隔幾秒看一次速度,變快就再加一條
GROW_GAIN = 1.15                    # 加一條後速度要快 15% 以上才繼續加
BUSY_STATUS = (403, 429, 503)       # 伺服器嫌連線太多:少開一條


def _download_parallel(dep, download, total, progress, cancel, start=0, digest=None):
    """從 start 開始分段同時下載到 download(先把檔案補到完整大小,各段寫到自己的位置);
    前面 start 個位元組是一條連線已經下載好的,digest 是它們的 SHA-256,下載完接著算後面的。
    連線數自動調整:先開 START_CONNECTIONS 條,總速度還在變快就加,伺服器嫌多就減。"""
    with open(download, "r+b" if start else "wb") as fp:
        fp.truncate(total)
    segment = min(max(total // (MAX_CONNECTIONS * 3), SEGMENT_MIN), SEGMENT_MAX)
    pending = [(at, min(at + segment, total)) for at in range(start, total, segment)]
    lock = threading.Lock()
    state = {"done": start, "limit": MAX_CONNECTIONS, "error": None, "failures": 0}
    stop = threading.Event()

    def worker():
        with open(download, "r+b") as fp:
            while not stop.is_set():
                with lock:
                    if not pending or state["workers"] > state["limit"]:
                        state["workers"] -= 1
                        return
                    begin, end = pending.pop(0)
                position = begin
                try:
                    request = urllib.request.Request(dep.url, headers={"User-Agent": "NaizStudio",
                                                                       "Range": f"bytes={begin}-{end - 1}"})
                    response = _open(request, cancel)
                    watching = _watch_cancel(response, cancel)
                    try:
                        with response:
                            if response.status != 206:
                                raise ConnectionError("伺服器不接受分段下載")
                            while position < end and not stop.is_set():
                                chunk = response.read(min(64 * 1024, end - position))
                                if not chunk:
                                    break
                                fp.seek(position)
                                fp.write(chunk)
                                position += len(chunk)
                                with lock:
                                    state["done"] += len(chunk)
                    finally:
                        watching.set()
                    if position < end:
                        raise http.client.IncompleteRead(b"", end - position)
                except Cancelled:
                    stop.set()
                    return
                except (*NETWORK_ERRORS, OSError) as exc:
                    with lock:
                        pending.insert(0, (position, end))      # 沒下載完的部分放回去,下次從斷掉的地方接著下載
                        state["failures"] += 1
                        if isinstance(exc, urllib.error.HTTPError) and exc.code in BUSY_STATUS:
                            state["limit"] = max(1, state["limit"] - 1)
                        if state["failures"] > RETRIES * MAX_CONNECTIONS:
                            state["error"] = exc
                            stop.set()
                            return
                    if cancel is not None and cancel.wait(min(2 ** min(state["failures"], 4), 15)):
                        stop.set()
                        return

    threads = []

    def add():
        with lock:
            state["workers"] = state.get("workers", 0) + 1
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        threads.append(thread)

    for _ in range(START_CONNECTIONS):
        add()
    growing, last_speed = True, 0.0
    mark_time, mark_done = time.monotonic(), start
    while any(t.is_alive() for t in threads):
        if cancel is not None and cancel.wait(0.1):
            stop.set()
            break
        if cancel is None:
            time.sleep(0.1)
        with lock:
            done, limit, workers = state["done"], state["limit"], state["workers"]
        if progress:
            progress(done, total)
        now = time.monotonic()
        if growing and now - mark_time >= GROW_EVERY:
            speed = (done - mark_done) / (now - mark_time)
            if workers < limit and pending and (not last_speed or speed > last_speed * GROW_GAIN):
                add()                       # 還在變快(或第一次量):再加一條
            else:
                growing = False             # 不再變快:維持現在的條數
            last_speed, mark_time, mark_done = speed, now, done
        if workers < 1 and pending and not stop.is_set():
            add()                           # 全部被伺服器嫌多退掉了:至少留一條
    for thread in threads:
        thread.join(1)
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    if state["error"] is not None:
        raise ConnectionError(f"下載 {dep.name} 時網路連線一直被中斷，請確認網路後再按重試") from state["error"]
    if state["done"] < total or pending:
        raise ConnectionError(f"下載 {dep.name} 沒有下載完整，請重試")
    digest = digest or hashlib.sha256()
    with open(download, "rb") as fp:
        fp.seek(start)
        while True:
            block = fp.read(4 * 1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest


def _download(dep, download, base, progress, cancel):
    """下載到 download,回傳 SHA-256 的計算物件。先用一條連線,SWITCH_AFTER 秒後還很慢(大檔案、伺服器支援分段)
    就把剩下的部分改成好幾條連線同時下載(見 _download_parallel);快的伺服器照舊一條,沒有額外的請求。
    連線被對方切斷(例如 WinError 10054)或逾時時,
    等一下自動重試,並請伺服器從已下載的位置接著傳(不支援續傳時從頭再下載一次)。"""
    digest = hashlib.sha256()
    done, total = 0, 0
    switch = False
    with open(download, "wb"):
        pass
    for attempt in range(RETRIES + 1):
        headers = {"User-Agent": "NaizStudio"}
        if done:
            headers["Range"] = f"bytes={done}-"
        if progress and not done:
            progress(0, 0)                  # 還在連線:畫面顯示「連線中」
        stop = None
        try:
            request = urllib.request.Request(dep.url, headers=headers)
            response = _open(request, cancel)
            stop = _watch_cancel(response, cancel)
            with response:
                if done and response.status != 206:
                    # 伺服器不接受續傳:從頭來過
                    digest, done = hashlib.sha256(), 0
                    with open(download, "wb"):
                        pass
                length = int(response.headers.get("Content-Length") or 0)
                if not done:
                    total = length
                    _check_space(dep, base, total)
                ranges = (response.headers.get("Accept-Ranges") or "").lower() == "bytes"
                began, since = time.monotonic(), done
                with open(download, "ab") as fp:
                    while True:
                        if cancel is not None and cancel.is_set():
                            raise Cancelled()
                        chunk = response.read(256 * 1024)
                        if not chunk:
                            break
                        fp.write(chunk)
                        digest.update(chunk)
                        done += len(chunk)
                        if progress:
                            progress(done, total)
                        spent = time.monotonic() - began
                        if (ranges and total >= PARALLEL_MIN and total - done >= PARALLEL_MIN and spent >= SWITCH_AFTER
                                and (done - since) / spent < SLOW):
                            switch = True           # 一條連線太慢:剩下的改成分段同時下載
                            break
            if switch:
                break                       # 在重試的迴圈外面改成分段(分段自己會重試)
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            if total and done < total:
                raise http.client.IncompleteRead(b"", total - done)
            return digest
        except (*NETWORK_ERRORS, OSError) as exc:
            if cancel is not None and cancel.is_set():
                raise Cancelled() from exc
            if not isinstance(exc, NETWORK_ERRORS) and not isinstance(exc, socket.timeout):
                raise
            if attempt == RETRIES:
                raise ConnectionError(f"下載 {dep.name} 時網路連線一直被中斷，請確認網路後再按重試") from exc
            # 等一下再試(1、2、4…秒),等待中按取消也會馬上停
            wait = min(2 ** attempt, 15)
            if cancel is not None and cancel.wait(wait):
                raise Cancelled()
            if cancel is None:
                time.sleep(wait)
        finally:
            if stop is not None:
                stop.set()
    if switch:
        return _download_parallel(dep, download, total, progress, cancel, done, digest)
    return digest


def _install_built(dep: Dependency, progress=None, cancel=None):
    """parts + build 的元件:先下載每個部分(各自驗證),再在本地做出目標檔。
    進度:下載佔大部分,做檔案的時間另外算一小段(約全部的 5%)。"""
    base = dep.base_dir
    staging_name = f".{dep.id}.parts"
    downloads = sum(size for _, _, size, _ in dep.parts)
    total = downloads + max(1, downloads // 20)
    done = 0
    for name, url, size, sha256 in dep.parts:
        part = replace(dep, id=f"{dep.id}-{name}", url=url, sha256=sha256, files={f"{staging_name}/{name}": None},
                       parts=(), build=None, install_size=0, check_args=[])
        if not part.installed():
            def each(now, _total, before=done):
                if progress:
                    progress(before + now if now else 0, total if now else 0)
            install(part, each, cancel)
        done += size
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    target = dep.path()
    target.parent.mkdir(parents=True, exist_ok=True)

    def building(now, whole):
        if progress:
            progress(downloads + int((total - downloads) * now / max(1, whole)), total)

    if dep.build(base / staging_name, target, building, (lambda: cancel.is_set()) if cancel is not None else None) is False:
        raise Cancelled()
    shutil.rmtree(base / staging_name, ignore_errors=True)
    if progress:
        progress(total, total)


def install(dep: Dependency, progress=None, cancel=None):
    if dep.parts:
        _install_built(dep, progress, cancel)
        return
    base = dep.base_dir
    base.mkdir(parents=True, exist_ok=True)
    # 先拿到官方驗證碼才開始下載;拿不到就不下載,避免裝上無法確認來源的程式
    expected = dep.sha256.lower() or (fetch_expected_sha256(dep) if dep.sha256_url else None)
    download = base / f".{dep.id}.download"
    try:
        digest = _download(dep, download, base, progress, cancel)
        if expected is not None and digest.hexdigest() != expected:
            raise ChecksumError(f"下載的 {dep.name} 驗證失敗(SHA-256 不符)，已刪除，請重試")

        if dep.installer == "msi":
            _extract_msi(dep, download)
        elif dep.installer == "nsis":
            _extract_nsis(dep, download)
        elif dep.folder:
            _extract_folder(dep, download)
        else:
            _extract_files(dep, download)
    except BaseException as exc:
        if dep.folder:
            shutil.rmtree(base / f".{dep.folder}.part", ignore_errors=True)
        for target in dep.files:
            (base / target).with_name((base / target).name + ".part").unlink(missing_ok=True)
        if isinstance(exc, OSError) and exc.errno == DISK_FULL:
            # 伺服器沒給檔案大小、或解壓縮時才滿的情況
            raise DiskSpaceError("磁碟空間不足，已停止下載並刪除未完成的檔案，請先清出空間再重試") from exc
        raise
    finally:
        download.unlink(missing_ok=True)

    if dep.check_args:
        result = run([dep.path(), *dep.check_args], capture_output=True, timeout=120)
        if result.returncode != 0:
            if dep.folder:
                shutil.rmtree(base / dep.folder, ignore_errors=True)
            for target in dep.files:
                (base / target).unlink(missing_ok=True)
            raise RuntimeError(f"{dep.name} 下載後無法執行，已移除，請重試")
