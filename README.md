# 抖音视频转文字服务

## 快速部署

### 方式一：Docker（推荐）

```bash
docker compose up -d
```

### 方式二：直接部署

```bash
chmod +x deploy.sh
./deploy.sh
uvicorn main:app --host 0.0.0.0 --port 8000
```

## API 文档

### 健康检查
```
GET /health
```

### 转录接口
```
POST /transcribe
Content-Type: application/json

{
  "url": "https://www.douyin.com/video/7645001465211194634",
  "model": "base",       // tiny | base | small | medium | large | turbo
  "language": "zh",      // 语言代码
  "return_audio": false  // 是否返回音频文件URL
}
```

### 响应
```json
{
  "success": true,
  "title": "视频标题",
  "author": "作者",
  "text": "完整转录文本",
  "segments": [
    {"start": 0.0, "end": 2.5, "text": "分段文字..."}
  ],
  "duration": 1955
}
```

### 示例请求
```bash
curl -X POST http://localhost:8000/transcribe \
  -H "Content-Type: application/json" \
  -d '{"url": "https://www.douyin.com/video/7645001465211194634"}'
```

## 服务器要求

| 模型 | 最低内存 | 推荐CPU | 处理30分钟视频 |
|------|---------|---------|--------------|
| tiny | 1GB | 2核 | ~5分钟 |
| base | 1GB | 2核 | ~8分钟 |
| small | 2GB | 4核 | ~15分钟 |
| medium | 4GB | 4核 | ~30分钟 |

## 目录结构
```
douyin_service/
├── main.py              # FastAPI 主程序
├── requirements.txt     # Python 依赖
├── Dockerfile           # Docker 镜像
├── docker-compose.yml   # Docker Compose
├── deploy.sh            # 一键部署脚本
└── README.md
```
