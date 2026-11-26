#!/bin/sh
# 容器啟動腳本：先更新 yt-dlp，再啟動 API。
# 更新必須在 Python 匯入 yt_dlp 之前完成，否則執行中的程式仍會使用舊版。
set -eu

case "$(printf '%s' "${YTDLP_AUTO_UPDATE:-true}" | tr '[:upper:]' '[:lower:]')" in
    true | 1 | yes)
        echo "[startup] 正在更新 yt-dlp ..."
        # 更新失敗（例如網路中斷）時仍以映像內的版本啟動
        if timeout 120 pip install --quiet --disable-pip-version-check --upgrade "yt-dlp[default]"; then
            echo "[startup] yt-dlp 更新完成"
        else
            echo "[startup] yt-dlp 更新失敗，沿用目前版本" >&2
        fi
        ;;
esac

exec "$@"
