# ————————————————————————————————
# Base：使用官方 Python slim 映像（符合 VPS 輕量需求）
# ————————————————————————————————
FROM python:3.13-slim

# 設定工作目錄
WORKDIR /app

# 安裝系統依賴
# - ffmpeg：yt-dlp 後處理（音訊格式轉換）所需
# - curl：健康檢查用
# - nodejs：yt-dlp 解碼 YouTube signature / n-parameter JS challenge 必備（Node 20+）
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg curl ca-certificates gnupg && \
    mkdir -p /etc/apt/keyrings && \
    curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg && \
    echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main" > /etc/apt/sources.list.d/nodesource.list && \
    apt-get update && \
    apt-get install -y --no-install-recommends nodejs && \
    node --version && \
    rm -rf /var/lib/apt/lists/*

# 先複製 requirements，利用 Docker layer cache 加速重複 build
COPY requirements.txt .

# 安裝 Python 套件
# yt-dlp[default] 會自動安裝 yt-dlp-ejs (YouTube JS challenge solver 腳本)
RUN pip install --no-cache-dir -r requirements.txt

# 複製應用程式原始碼與可能存在的 cookies.txt (防止 youtube bot 阻擋)
COPY app/ ./app/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
COPY cookies.txt* ./

# 建立 downloads 目錄（容器內暫存下載檔案用）
RUN mkdir -p downloads

# 建立非 root 使用者，提高安全性
RUN useradd --create-home --shell /bin/bash appuser && \
    chown -R appuser:appuser /app

# 建立 yt-dlp 全域設定檔，啟用 Node.js 作為 JS Runtime
# (yt-dlp 預設只啟用 deno，node 需要手動指定)
RUN mkdir -p /home/appuser/.config/yt-dlp && \
    echo "--js-runtimes node" > /home/appuser/.config/yt-dlp/config && \
    chown -R appuser:appuser /home/appuser/.config

USER appuser

# 對外開放 8000 port
EXPOSE 8000

# 健康檢查：定期 ping 根路徑
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/ || exit 1

# 啟動前先更新 yt-dlp（YTDLP_AUTO_UPDATE=false 可關閉），再執行 CMD
# 以 sh 執行，不依賴執行權限，也不需要 BuildKit 才支援的 COPY --chmod
ENTRYPOINT ["sh", "/usr/local/bin/docker-entrypoint.sh"]

# 啟動指令（生產環境建議加 --workers 數量，依 VPS CPU 調整）
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
