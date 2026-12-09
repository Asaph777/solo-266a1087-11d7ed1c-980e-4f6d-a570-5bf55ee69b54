FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    WAV_DATA_DIR=/data

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ /app/

# 构建期生成内置样带，随镜像只读发布；启动时再复制到可写数据卷
RUN python -I /app/make_samples.py /app/samples

RUN mkdir -p /data/library
VOLUME ["/data"]

EXPOSE 8000

# 容器内以非 root 运行；数据卷挂载点需对该用户可写
RUN useradd --create-home --uid 10001 appuser && chown -R appuser:appuser /data /app
USER appuser

CMD ["python", "-I", "/app/app.py"]
