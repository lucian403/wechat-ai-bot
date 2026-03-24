# WeChat AI Bot 🤖

基于微信 iLink 协议的 AI 聊天机器人。**无需 OpenClaw**，直接通过微信 ClawBot 插件对接，个人微信即可使用。

兼容任何 OpenAI 格式的 API（OpenAI、Claude、DeepSeek、本地模型等）。

## 架构

```
微信用户 ←→ ClawBot 插件 ←→ iLink 服务器 ←→ wechat_bot.py ←→ AI API
```

与 Telegram Bot API 架构几乎一致：长轮询收消息，HTTP 发消息。

## 快速开始

### 1. 前置条件

- Python 3.9+
- 微信中启用 ClawBot 插件（设置 → 插件 → 搜索「ClawBot」）
- 一个 AI API Key（OpenAI / Claude / 中转站 / 本地模型均可）

### 2. 安装

```bash
git clone https://github.com/lucian403/wechat-ai-bot.git
cd wechat-ai-bot
pip install -r requirements.txt
```

### 3. 配置

复制配置模板并填写：

```bash
cp .env.example .env
```

编辑 `.env`：

```env
# AI API 配置（必填）
AI_API_URL="https://api.openai.com/v1/chat/completions"
AI_API_KEY="sk-你的密钥"
AI_MODEL="gpt-4o"
SYSTEM_PROMPT="你是一个友好的AI助手，用简短口语化的中文回复。"

# 微信 Bot Token（首次运行会自动引导你扫码获取）
WECHAT_BOT_TOKEN=""
```

> **支持哪些 API？** 任何兼容 OpenAI `/v1/chat/completions` 格式的 API 都可以，包括：
> - OpenAI
> - Anthropic Claude
> - DeepSeek
> - 本地模型（Ollama, vLLM 等）

### 4. 首次运行（扫码登录）

```bash
python wechat_bot.py
```

终端会显示一个二维码，用微信扫描确认。扫码成功后，把终端输出的 `WECHAT_BOT_TOKEN` 填入 `.env` 文件。

### 5. 正式运行

填好 Token 后再次运行即可：

```bash
python wechat_bot.py
```

在微信里给 ClawBot 发消息，即可收到 AI 回复 🎉

## Docker 部署

```bash
docker build -t wechat-ai-bot .
docker run -d --name wechat-bot --env-file .env wechat-ai-bot
```

## ⚠️ iLink 协议踩坑指南

这里记录了我们在对接 iLink 协议时踩过的所有坑。如果你自己实现，务必注意：

### 坑 1：二维码字段不是图片数据

`get_bot_qrcode` 返回的 `qrcode_img_content` 是一个 **URL**（类似 `https://liteapp.weixin.qq.com/q/xxx`），**不是 base64 编码的图片**。

```python
# ❌ 错误
img_data = base64.b64decode(qrcode_img_content)

# ✅ 正确
qr = qrcode.QRCode()
qr.add_data(qrcode_img_content)  # 把 URL 编码成二维码
```

### 坑 2：getupdates 正常响应没有 ret 字段

`getupdates` 返回消息时，响应里**可能不包含 `ret` 字段**。

```python
# ❌ 错误 — None != 0 为 True，所有消息都被跳过
if data.get("ret") != 0:
    logger.error("error!")
    continue

# ✅ 正确
ret = data.get("ret")
if ret is not None and ret != 0:
    logger.error("error!")
    continue
```

### 坑 3：sendmessage 必须包含 from_user_id 和 client_id

这是**最致命的坑**。`sendmessage` 的 `msg` 对象必须包含以下字段，**缺任何一个都会导致消息静默丢失**（200 OK 但用户收不到）：

```python
# ❌ 错误 — 缺少 from_user_id 和 client_id
payload = {
    "msg": {
        "to_user_id": user_id,
        "message_type": 2,
        "context_token": ct,
        "item_list": [...]
    }
}

# ✅ 正确 — 参考官方 wechatbot-sdk 的 build_text_message()
payload = {
    "msg": {
        "from_user_id": "",           # ← 空字符串，但必须有！
        "to_user_id": user_id,
        "client_id": str(uuid.uuid4()),  # ← 每条消息唯一 ID！
        "message_type": 2,            # 2 = BOT（不是 1）
        "message_state": 2,           # 2 = FINISH
        "context_token": ct,
        "item_list": [
            {"type": 1, "text_item": {"text": "你的回复"}}
        ],
    },
    "base_info": {"channel_version": "2.0.0"},  # ← 必须带！
}
```

> 💡 **如何发现的：** 直接安装了[官方 Python SDK](https://wechatbot.dev/zh/python)（`pip install wechatbot-sdk`），阅读了 `protocol.py` 源码中的 `build_text_message()` 方法，才找到缺失的字段。

### 坑 4：所有请求体必须包含 base_info

每个 POST 请求的 body 都必须带上：

```json
{
    "base_info": {"channel_version": "2.0.0"},
    ...其他字段
}
```

没有这个字段，请求可能被静默忽略。`channel_version` 用 `"2.0.0"`，不要用旧版本。

### 坑 5：200 OK + {} 不等于成功

iLink 对格式不正确的请求会返回 `HTTP 200` + 空 body `{}`，**不会报错**。这让调试极其困难——你以为消息发送成功了，实际上被静默丢弃了。

**建议：** 如果 sendmessage 返回 `{}`（空），检查你的 payload 格式是否和上面的"正确"格式完全一致。

### 坑 6：context_token 是核心概念

每条入站消息都带有 `context_token`，回复时**必须原样回传**。按 `user_id` 缓存最新的 token。

### 坑 7：sendtyping 需要 typing_ticket

发送"正在输入"状态不能直接用 `context_token`，需要先调 `getconfig` 获取 `typing_ticket`。参见[官方协议文档](https://wechatbot.dev/zh/protocol)。

## 扩展：主动消息

如果你希望 Bot 主动找你聊天（比如每天发早安、随机发消息），可以用 `asyncio.create_task()` 起一个后台定时任务：

```python
import random
from datetime import datetime, timedelta

async def proactive_loop(bot_token: str, user_id: str):
    """每天在随机时间主动发消息"""
    while True:
        now = datetime.now()
        # 生成今天的随机发送时间（比如 10:00-22:00 之间随机 3 次）
        times = sorted([
            now.replace(hour=random.randint(10, 21), minute=random.randint(0, 59))
            for _ in range(3)
        ])

        for t in times:
            wait = (t - datetime.now()).total_seconds()
            if wait > 0:
                await asyncio.sleep(wait)

            ct = context_tokens.get(user_id)
            if not ct:
                continue  # 还没有过对话，没有 context_token

            prompt = "主动跟用户打个招呼，聊点轻松的。"
            reply = await call_ai(prompt)
            await send_message(bot_token, user_id, reply, ct)

        # 等到明天
        tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=1)
        await asyncio.sleep((tomorrow - datetime.now()).total_seconds())

# 在 main() 的 poll_loop 之前启动：
# asyncio.create_task(proactive_loop(WECHAT_BOT_TOKEN, "用户的ilink_user_id"))
```

> **注意：** 主动消息需要 `context_token`，所以必须先和用户有过至少一次对话才能发送。

## 项目结构

```
wechat-ai-bot/
├── wechat_bot.py       # 主程序（完整的 iLink 协议实现）
├── .env.example        # 配置模板
├── requirements.txt    # Python 依赖
├── Dockerfile          # Docker 部署
└── README.md           # 本文件
```

## 相关资源

- [iLink 协议文档](https://wechatbot.dev/zh/protocol) — 官方协议参考
- [wechatbot-sdk](https://github.com/nicekid1/wechatbot) — 官方 SDK（Node.js / Python / Go / Rust）
- [ClawBot 插件](https://clawdbotai.app) — 微信 ClawBot 官网

## License

MIT
