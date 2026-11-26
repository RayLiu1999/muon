import asyncio
import os
import shutil
import tempfile
import time
import urllib.request
import urllib.error
import yt_dlp
from typing import Dict, Any

# 簡單的記憶體狀態管理（實際產品應放 Redis 或可持久化資料庫）
# 儲存格式: { task_id: {"status": ..., "progress": ..., "file_path": ..., "created_at": ...} }
download_tasks: Dict[str, Dict[str, Any]] = {}

DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# 方案②：定期 TTL 清理設定
TASK_TTL_SECONDS = 600      # 任務記錄保留 10 分鐘
FILE_TTL_SECONDS = 600      # 未被取走的檔案保留 10 分鐘
CLEANUP_INTERVAL_SECONDS = 120  # 每 2 分鐘掃描一次

RETRYABLE_YTDLP_ERROR_MARKERS = (
    'js challenge provider',
    'signature solving failed',
    'n challenge solving failed',
    'requested format is not available',
    'only images are available',
    'no solutions',
    'the page needs to be reloaded',
    'sign in to confirm you\'re not a bot',
    'sign in to confirm you\u2019re not a bot',
    'error code: 152',
)

PLAYER_CLIENT_ATTEMPTS = (
    None,                           # 嘗試 0: 讓 yt-dlp 使用內建預設 client 選擇
    ['tv_downgraded'],              # 嘗試 1: logged-in cookies 下最常用的穩定 client
    ['android_vr'],                 # 嘗試 2: yt-dlp 預設 fallback 之一
    ['web_embedded'],               # 嘗試 3: age-gate / embed fallback
    ['ios'],                        # 嘗試 4: iOS API
    ['android'],                    # 嘗試 5: Android API
    ['web_safari'],                 # 嘗試 6: Safari web client
    ['web_creator'],                # 嘗試 7: Creator client
)

# 容器掛載進來的主 cookie 檔；yt-dlp 只會拿到它的暫存副本，主檔不會被改寫
COOKIE_SOURCE_PATH = os.getenv('YTDLP_COOKIES_PATH', 'cookies.txt')

# 下載重試之間的等待秒數，降低 YouTube 風控觸發機率
RETRY_SLEEP_SECONDS = float(os.getenv('YTDLP_RETRY_SLEEP_SECONDS', '2.5'))


class MyLogger(object):
    def debug(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        print(f"yt-dlp Warning: {msg}")

    def error(self, msg: str) -> None:
        print(f"yt-dlp Error: {msg}")


def yt_dlp_progress_hook(d: Dict[str, Any], task_id: str) -> None:
    if d['status'] == 'downloading':
        total_bytes = d.get('total_bytes') or d.get('total_bytes_estimate')
        downloaded_bytes = d.get('downloaded_bytes', 0)
        if total_bytes:
            progress = downloaded_bytes / total_bytes
            download_tasks[task_id]["progress"] = progress
            download_tasks[task_id]["status"] = "downloading"

    elif d['status'] == 'finished':
        # yt-dlp 將副檔名轉換後（如果有後處理），檔名可能會變
        # 先標註 99%，等待 post-processor 完成
        download_tasks[task_id]["progress"] = 0.99
        download_tasks[task_id]["status"] = "processing"


def _download_thumbnail_local(video_id: str, task_id: str) -> str | None:
    """
    依序嘗試抓取 YouTube 封面，儲存為本地 jpg。
    maxresdefault(1280×720) → sddefault(640×480) → hqdefault(480×360)
    """
    candidates = [
        f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
        f"https://i.ytimg.com/vi/{video_id}/sddefault.jpg",
        f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
    ]
    save_path = os.path.join(DOWNLOAD_DIR, f"{task_id}.jpg")
    for url in candidates:
        try:
            urllib.request.urlretrieve(url, save_path)
            print(f"[thumbnail] 成功下載: {url}")
            return save_path
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            print(f"[thumbnail] HTTP 錯誤 {e.code}: {url}")
            break
        except Exception as ex:
            print(f"[thumbnail] 異常: {ex}")
            break
    return None


def _get_quality_config(quality: str) -> dict:
    """
    根據品質等級取得對應的影片 format 篩選條件與音訊 bitrate。

    品質等級對照表：
    - best:   影片無限制 / 音訊 192k
    - high:   影片 ≤1080p / 音訊 128k
    - medium: 影片 ≤720p  / 音訊 96k
    - low:    影片 ≤480p  / 音訊 64k
    """
    configs = {
        'best': {
            'video_format': 'bestvideo[vcodec^=avc1]+bestaudio/bestvideo+bestaudio/best',
            'audio_format_selector': 'bestaudio/best',
            'bitrate': '192',
        },
        'high': {
            'video_format': 'bestvideo[height<=1080][vcodec^=avc1]+bestaudio/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best',
            'audio_format_selector': 'bestaudio/best',
            'bitrate': '128',
        },
        'medium': {
            'video_format': 'bestvideo[height<=720][vcodec^=avc1]+bestaudio/bestvideo[height<=720]+bestaudio/best[height<=720]/best',
            'audio_format_selector': 'bestaudio/best',
            'bitrate': '96',
        },
        'low': {
            'video_format': 'bestvideo[height<=480][vcodec^=avc1]+bestaudio/bestvideo[height<=480]+bestaudio/best[height<=480]/best',
            'audio_format_selector': 'worstaudio/worst',
            'bitrate': '64',
        },
    }
    return configs.get(quality, configs['best'])


def _is_retryable_ytdlp_error(error: Exception) -> bool:
    message = str(error).lower()
    return any(marker in message for marker in RETRYABLE_YTDLP_ERROR_MARKERS)


def _cleanup_partial_downloads(task_id: str) -> None:
    prefix = f"{task_id}."
    try:
        for filename in os.listdir(DOWNLOAD_DIR):
            if not filename.startswith(prefix):
                continue
            filepath = os.path.join(DOWNLOAD_DIR, filename)
            if os.path.isfile(filepath):
                os.remove(filepath)
    except OSError as error:
        print(f"[cleanup] 清理暫存下載檔時發生錯誤: {error}")


def _copy_cookiefile() -> str | None:
    """
    複製主 cookie 檔到暫存檔，交給單次 yt-dlp 使用。

    yt-dlp 結束時會把 cookie jar 寫回 cookiefile；若 YouTube 撤銷了登入 session，
    回應的 Set-Cookie 會刪掉登入 cookie，直接用主檔的話主檔就會被清空。
    """
    if not os.path.isfile(COOKIE_SOURCE_PATH):
        return None
    # mkstemp 建立的檔案權限為 0600，且不放在 DOWNLOAD_DIR，避免被下載清理流程誤刪
    fd, temp_path = tempfile.mkstemp(prefix='muon-cookies-', suffix='.txt')
    try:
        with os.fdopen(fd, 'wb') as temp_file, open(COOKIE_SOURCE_PATH, 'rb') as source:
            shutil.copyfileobj(source, temp_file)
    except BaseException:
        _remove_cookiefile(temp_path)
        raise
    return temp_path


def _remove_cookiefile(path: str | None) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as error:
        print(f"[cleanup] 刪除暫存 cookie 檔時發生錯誤: {error}")


def _build_ydl_opts(
    task_id: str,
    qc: dict,
    audio_format: str,
    player_clients: list[str] | None,
    cookiefile: str | None = None,
) -> dict:
    common_opts = {
        'outtmpl': os.path.join(DOWNLOAD_DIR, f"{task_id}.%(ext)s"),
        'logger': MyLogger(),
        'progress_hooks': [lambda d: yt_dlp_progress_hook(d, task_id)],
        'quiet': True,
        'js_runtimes': {'node': {}},
        'sleep_interval_requests': RETRY_SLEEP_SECONDS,
    }

    if player_clients:
        common_opts['extractor_args'] = {'youtube': {'player_client': player_clients}}

    # 不支援 cookie 的 client（如 android_vr、ios）會由 yt-dlp 自行忽略
    if cookiefile:
        common_opts['cookiefile'] = cookiefile

    if audio_format == 'mp4':
        return {
            **common_opts,
            'format': qc['video_format'],
            'merge_output_format': 'mp4',
            'postprocessors': [{
                'key': 'FFmpegVideoConvertor',
                'preferedformat': 'mp4',
            }],
            'postprocessor_args': {
                'VideoConvertor': ['-c:v', 'libx264', '-c:a', 'aac', '-movflags', '+faststart'],
            },
            'keepvideo': False,
        }

    return {
        **common_opts,
        'format': qc['audio_format_selector'],
        'postprocessors': [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': audio_format,
            'preferredquality': qc['bitrate'],
        }],
        'postprocessor_args': {
            'ExtractAudio': ['-acodec', 'aac', '-movflags', '+faststart'],
        },
    }


def download_audio_sync(source_id: str, task_id: str, quality: str = "best", audio_format: str = "m4a") -> None:
    """
    同步執行 yt_dlp 的函式，應該要被放到 thread pool 裡執行。
    quality 可為 best / high / medium / low，對應不同的影片解析度上限與音訊 bitrate。
    """
    download_tasks[task_id] = {
        "source_id": source_id,
        "status": "queued",
        "progress": 0.0,
        "file_path": None,
        "error": None,
        "created_at": time.time(),  # 記錄建立時間，供 TTL 清理使用
    }

    qc = _get_quality_config(quality)
    download_tasks[task_id]["status"] = "downloading"
    url = f"https://www.youtube.com/watch?v={source_id}"
    last_error: Exception | None = None

    for index, player_clients in enumerate(PLAYER_CLIENT_ATTEMPTS):
        cookiefile: str | None = None
        try:
            if index > 0:
                time.sleep(RETRY_SLEEP_SECONDS)
            _cleanup_partial_downloads(task_id)
            # 每次嘗試都從主檔重新複製，避免上一次嘗試被清掉的登入 cookie 延續下去
            cookiefile = _copy_cookiefile()
            ydl_opts = _build_ydl_opts(task_id, qc, audio_format, player_clients, cookiefile)
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                expected_filename = os.path.join(DOWNLOAD_DIR, f"{task_id}.{audio_format}")

                if os.path.exists(expected_filename):
                    download_tasks[task_id]["file_path"] = expected_filename
                else:
                    base = ydl.prepare_filename(info)
                    name, _ = os.path.splitext(base)
                    download_tasks[task_id]["file_path"] = f"{name}.{audio_format}"

            download_tasks[task_id]["status"] = "completed"
            download_tasks[task_id]["progress"] = 1.0

            thumb_path = _download_thumbnail_local(source_id, task_id)
            download_tasks[task_id]["thumbnail_path"] = thumb_path
            return
        except Exception as error:
            last_error = error
            if not _is_retryable_ytdlp_error(error) or player_clients == PLAYER_CLIENT_ATTEMPTS[-1]:
                break

            next_clients = PLAYER_CLIENT_ATTEMPTS[index + 1] if index + 1 < len(PLAYER_CLIENT_ATTEMPTS) else None
            print(f"[yt-dlp] player client {player_clients or ['default']} 失敗，切換至備援: {next_clients or ['default']}")
        finally:
            _remove_cookiefile(cookiefile)

    download_tasks[task_id]["status"] = "failed"
    download_tasks[task_id]["error"] = str(last_error) if last_error else '下載失敗'


async def start_background_download(source_id: str, task_id: str, quality: str = "best", audio_format: str = "m4a") -> None:
    """
    使用 asyncio.to_thread 讓同步的 yt_dlp 在背景線程執行，不會卡住 FastAPI
    """
    await asyncio.to_thread(download_audio_sync, source_id, task_id, quality, audio_format)


def _delete_task_files(task_id: str) -> None:
    """
    刪除與 task_id 對應的所有實體檔案（包含 .mp4 和對應音訊）
    """
    task = download_tasks.get(task_id)
    if not task:
        return

    file_path = task.get("file_path")
    if file_path and os.path.exists(file_path):
        os.remove(file_path)
        print(f"[cleanup] 已刪除檔案: {file_path}")

    # 刪除本地縮圖
    thumb_path = task.get("thumbnail_path")
    if thumb_path and os.path.exists(thumb_path):
        os.remove(thumb_path)
        print(f"[cleanup] 已刪除縮圖: {thumb_path}")

    # 同時清除可能存在的配對檔（例如 mp4 下載同時產生 m4a）
    if file_path:
        base, ext = os.path.splitext(file_path)
        companion_exts = ['.mp4', '.m4a', '.mp3', '.webm']
        for companion_ext in companion_exts:
            if companion_ext == ext:
                continue
            companion = f"{base}{companion_ext}"
            if os.path.exists(companion):
                os.remove(companion)
                print(f"[cleanup] 已刪除配對檔: {companion}")


def cleanup_task_after_transfer(task_id: str) -> None:
    """
    方案①：傳輸完成後立即清理檔案與任務記錄。
    應由 download.py 的 BackgroundTasks 在 FileResponse 後呼叫。
    """
    _delete_task_files(task_id)
    if task_id in download_tasks:
        del download_tasks[task_id]
        print(f"[cleanup] 已移除任務記錄: {task_id}")


async def periodic_cleanup() -> None:
    """
    方案②：定期掃描清理超時的任務記錄與殘留檔案，作為防護網。
    應於 FastAPI lifespan 中作為背景 task 持續執行。
    """
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
        now = time.time()
        expired_task_ids = [
            tid for tid, task in list(download_tasks.items())
            if now - task.get("created_at", now) > TASK_TTL_SECONDS
        ]

        for task_id in expired_task_ids:
            print(f"[cleanup] TTL 到期，清理任務: {task_id}")
            _delete_task_files(task_id)
            download_tasks.pop(task_id, None)

        # 額外掃描 downloads/ 目錄中所有孤兒檔案（沒有對應任務記錄）
        try:
            for filename in os.listdir(DOWNLOAD_DIR):
                filepath = os.path.join(DOWNLOAD_DIR, filename)
                if not os.path.isfile(filepath):
                    continue
                file_age = now - os.path.getmtime(filepath)
                if file_age > FILE_TTL_SECONDS:
                    os.remove(filepath)
                    print(f"[cleanup] 掃描刪除孤兒檔案: {filepath}")
        except OSError as e:
            print(f"[cleanup] 掃描目錄時發生錯誤: {e}")
