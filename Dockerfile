# 抖音下载台 —— NAS 一键部署镜像
# 网络不通时可换镜像源：--build-arg BASE_IMAGE=docker.m.daocloud.io/library/python:3.11-slim
ARG BASE_IMAGE=python:3.11-slim
FROM ${BASE_IMAGE}

# 国内网络加速：pip 走清华镜像（可按需覆盖）
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    DOUYIN_ENGINE=/app/douyin-downloader \
    WEBUI_DATA=/data \
    WEBUI_DOWNLOADS=/downloads

# ffmpeg 用于直播录制/音频处理；chromium 供 Playwright 驱动（浏览器采集）
# apt 走清华镜像（国内 NAS 必需）
ARG APT_MIRROR=mirrors.tuna.tsinghua.edu.cn
RUN sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates chromium \
    && rm -rf /var/lib/apt/lists/*

# 下载引擎（随项目附带的 engine/ 目录，构建时无需访问 GitHub）
COPY engine /app/douyin-downloader

WORKDIR /app

COPY requirements.txt /app/requirements.txt
# Playwright 仅装 Python 包，浏览器用 apt 的系统 chromium（PLAYWRIGHT 官方 CDN
# 在国内网络不通，不下载其自带浏览器）
ENV CHROMIUM_PATH=/usr/bin/chromium
RUN pip install -r /app/requirements.txt -r /app/douyin-downloader/requirements.txt

COPY webui /app/webui
COPY web /app/web

VOLUME ["/data"]
EXPOSE 8899

# 使用应用现有健康接口；启动阶段留出 Chromium/应用初始化时间。
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8899/api/health', timeout=5)" || exit 1

CMD ["python", "-m", "uvicorn", "webui.app:app", "--host", "0.0.0.0", "--port", "8899"]
