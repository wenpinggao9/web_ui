# UI Automation v3 - Dockerfile (UI automation only, no Java/Maven)

FROM python:3.11.6-slim

# 设置工作目录
WORKDIR /app

# 安装基础工具 + 中文 locale
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        wget curl ca-certificates locales unzip git && \
    rm -rf /var/lib/apt/lists/* && \
    sed -i '/zh_CN.UTF-8/s/^# //g' /etc/locale.gen && \
    locale-gen zh_CN.UTF-8

# 复制项目文件
COPY . /app

# 安装 Python 依赖
RUN pip install -r requirements.txt

# 安装 Playwright 浏览器和系统依赖
RUN apt-get update && \
    playwright install-deps chromium && \
    playwright install chromium && \
    rm -rf /var/lib/apt/lists/*

# 环境变量
ENV LANG=zh_CN.UTF-8
ENV LC_ALL=zh_CN.UTF-8
ENV LC_CTYPE=zh_CN.UTF-8

# 暴露端口
EXPOSE 8000

# 启动命令
CMD ["uvicorn", "src.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
