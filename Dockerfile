FROM python:3.14-alpine
LABEL authors="qetesh" maintainer="local-fork"

# PYTHONDONTWRITEBYTECODE=1 是关键：
# 否则容器跑起来会在 site-packages 和 /app 里重新生成 __pycache__（本镜像实测占 38MB），
# 构建时删掉也会被运行时补回来。
# PYTHONUNBUFFERED 让日志即时输出，等价于 CMD 里的 -u。
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# tzdata 让 TZ=Asia/Shanghai 生效。
# 注意走 apk 而非 pip 的 tzdata 包，后者是重复的 2.7MB。
RUN apk add --no-cache tzdata

# INSTALL_GEMINI=1 时额外装 google-genai（约 +47MB 内存 / +372 模块）。
# 默认不装：llm.provider=openai 时用不到，代码里是懒加载不会报错。
ARG INSTALL_GEMINI=0

COPY requirements.txt requirements-gemini.txt ./
# --no-compile：不生成 .pyc（配合上面的 PYTHONDONTWRITEBYTECODE）
RUN pip3 install --no-cache-dir --no-compile -r requirements.txt && \
    if [ "$INSTALL_GEMINI" = "1" ]; then \
        pip3 install --no-cache-dir --no-compile -r requirements-gemini.txt; \
    fi

COPY . .

# config.yml 通过目录挂载 ./config:/app/config 提供（见根目录 docker-compose.yml）。
# 这里留一个符号链接，让代码里的默认相对路径 'config.yml'（相对 WORKDIR=/app）继续可用。
# 必须是目录挂载：单文件 bind mount 在 macOS 上会被宿主机原子保存改掉 inode。
RUN mkdir -p /app/config && ln -s /app/config/config.yml /app/config.yml

# 瘦身：运行期不需要 pip（12.5MB），也不需要任何 __pycache__。
# 放在最后一步，避免被后续层重新引入。
RUN rm -rf /usr/local/lib/python3.14/site-packages/pip \
           /usr/local/lib/python3.14/site-packages/pip-*.dist-info \
           /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.14 && \
    find /usr/local/lib/python3.14 /app -name __pycache__ -type d -prune -exec rm -rf {} + && \
    find /app -name '*.pyc' -delete

# 非 root 运行。
# 注意：docker-compose 把 ./config 和 ./data/app 两个目录挂进容器。
#   - macOS / Windows (Docker Desktop)：自动做 uid 映射，写入无碍。
#   - Linux 宿主机：需保证宿主机目录/文件属主可写，否则请加 "user: \"$(id -u):$(id -g)\""
#     或 chown 这些文件给 1000。
RUN addgroup -g 1000 -S app && \
    adduser -u 1000 -S -G app -h /app app && \
    chown -R app:app /app
USER app

EXPOSE 80
CMD [ "python3","-u","main.py" ]
