FROM python:3.11-slim

# 安装 ffmpeg
RUN apt-get update && apt-get install -y --no-install-recommends     ffmpeg gcc &&     rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py .

# 预下载 whisper base 模型
RUN python3 -c "\
import ssl; \
ssl._create_default_https_context = ssl._create_unverified_context; \
import whisper; \
whisper.load_model('base') \
"

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
