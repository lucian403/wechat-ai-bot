"""
WeChat AI Bot — 基于 iLink 协议的微信智能对话机器人

通过微信 ClawBot 插件 + iLink 智联协议直连微信，
无需 OpenClaw，无需企业微信，个人微信即可使用。

功能：
- 扫码登录（QR 码自动生成）
- 长轮询收消息
- 智能等待（等用户说完再回复）
- 调用 AI API 生成回复（兼容 OpenAI / Claude 格式）
- 分段发送长消息

作者：bosuxin
协议参考：https://wechatbot.dev/zh/protocol
"""

import os
import asyncio
import logging
import re
import struct
import base64
import uuid
from typing import Optional

import httpx
from dotenv import load_dotenv

# ============================================================
# 配置
# ============================================================

load_dotenv()

# iLink 配置
ILINK_BASE = os.getenv("ILINK_BASE_URL", "https://ilinkai.weixin.qq.com")
WECHAT_BOT_TOKEN = os.getenv("WECHAT_BOT_TOKEN", "")

# AI API 配置（兼容 OpenAI / Claude 等任何 OpenAI 格式的 API）
AI_API_URL = os.getenv("AI_API_URL", "https://api.openai.com/v1/chat/completions")
AI_API_KEY = os.getenv("AI_API_KEY", "")
AI_MODEL = os.getenv("AI_MODEL", "gpt-4o")
SYSTEM_PROMPT = os.getenv("SYSTEM_PROMPT", "你是一个友好的AI助手，用简短口语化的中文回复。")

# 日志
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("wechat-bot")

# 消息缓冲（等用户说完再回复）
pending_messages: dict[str, list[str]] = {}
pending_tasks: dict[str, asyncio.Task] = {}
context_tokens: dict[str, str] = {}  # 缓存每个用户的最新 context_token

BASE_WAIT = 3  # 基础等待秒数
MAX_WAIT = 10  # 最大等待秒数

# iLink 协议常量（来自官方 SDK）
CHANNEL_VERSION = "2.0.0"
MESSAGE_TYPE_USER = 1   # 用户发的消息
MESSAGE_TYPE_BOT = 2    # Bot 发的回复
MESSAGE_STATE_FINISH = 2


# ============================================================
# iLink 认证 Headers
# ============================================================

def get_ilink_headers(bot_token: str) -> dict:
    """生成 iLink 请求 headers。X-WECHAT-UIN 每次请求随机生成。"""
    rand_bytes = struct.pack(">I", int.from_bytes(os.urandom(4), "big"))
    uin_b64 = base64.b64encode(
        str(struct.unpack(">I", rand_bytes)[0]).encode()
    ).decode()
    return {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "Authorization": f"Bearer {bot_token}",
        "X-WECHAT-UIN": uin_b64,
    }


# ============================================================
# 扫码登录
# ============================================================

async def login_with_qrcode() -> Optional[str]:
    """扫码登录，返回 bot_token。首次运行时使用。"""
    async with httpx.AsyncClient(timeout=30) as client:
        # 1. 获取二维码
        resp = await client.get(
            f"{ILINK_BASE}/ilink/bot/get_bot_qrcode",
            params={"bot_type": "3"},
        )
        data = resp.json()
        qrcode_val = data.get("qrcode", "")
        qrcode_url = data.get("qrcode_img_content", "")

        if not qrcode_val:
            logger.error(f"获取二维码失败: {data}")
            return None

        # ⚠️ 踩坑点 1：qrcode_img_content 是 URL，不是 base64 图片数据！
        # 不要尝试 base64 解码它，直接当 URL 用。

        # 生成终端二维码
        try:
            import qrcode as qr_lib
            qr = qr_lib.QRCode(version=1, box_size=10, border=2)
            qr.add_data(qrcode_url or qrcode_val)
            qr.make(fit=True)

            # 保存图片
            img = qr.make_image(fill_color="black", back_color="white")
            img.save("wechat_qr.png")
            print("\n✅ 二维码已保存到: wechat_qr.png")

            # 终端打印
            print("\n📱 终端二维码（用微信扫描）:")
            qr.print_ascii(invert=True)
        except ImportError:
            print("\n⚠️  未安装 qrcode 库: pip install 'qrcode[pil]'")

        # 打印链接
        if qrcode_url and qrcode_url.startswith("http"):
            print(f"\n🔗 或者在浏览器打开: {qrcode_url}")
            try:
                import webbrowser
                webbrowser.open(qrcode_url)
            except Exception:
                pass

        print(f"\n📱 请用微信扫码（设置 → 插件 → ClawBot）")
        print("⏳ 等待扫码确认...\n")

        # 2. 轮询确认状态
        for _ in range(120):
            await asyncio.sleep(2)
            status_resp = await client.get(
                f"{ILINK_BASE}/ilink/bot/get_qrcode_status",
                params={"qrcode": qrcode_val},
            )
            status_data = status_resp.json()
            status = status_data.get("status", "")

            if status == "confirmed":
                bot_token = status_data.get("bot_token", "")
                base_url = status_data.get("baseurl", ILINK_BASE)
                print(f"\n✅ 扫码成功！")
                print(f"\n请把以下内容写入 .env 文件：")
                print(f'WECHAT_BOT_TOKEN="{bot_token}"')
                print(f'ILINK_BASE_URL="{base_url}"')
                return bot_token
            elif status == "expired":
                logger.error("二维码已过期，请重新运行")
                return None

        logger.error("等待超时，请重新运行")
        return None


# ============================================================
# AI 调用
# ============================================================

async def call_ai(user_message: str) -> str:
    """调用 AI API 生成回复（兼容任何 OpenAI 格式的 API）"""
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(
                AI_API_URL,
                headers={
                    "Authorization": f"Bearer {AI_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": AI_MODEL,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": user_message},
                    ],
                },
            )
            data = resp.json()
            return (
                data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
            ) or "（AI 返回为空）"
    except Exception as e:
        logger.error(f"AI API error: {e}")
        return "信号不好，等一下再试？"


# ============================================================
# 发消息
# ============================================================

async def send_message(bot_token: str, to_user_id: str, text: str, context_token: str):
    """
    发送文字消息。

    ⚠️ 踩坑点 2（最关键！）：msg 对象必须包含以下字段，否则消息静默丢失：
    - from_user_id: ""     （空字符串，必须有这个字段）
    - client_id: uuid      （每条消息的唯一 ID，没有这个字段消息不会投递）
    - message_type: 2      （BOT 类型，不是 1。1 是用户消息）
    - message_state: 2     （FINISH 状态）

    ⚠️ 踩坑点 3：base_info 是必需的，所有请求体都要带。
    channel_version 要用 "2.0.0"，不是旧版本。

    ⚠️ 踩坑点 4：sendmessage 返回 200 + {} 空 body 不一定代表成功！
    iLink 对格式不正确的请求会静默丢弃，不会报错。
    """
    try:
        payload = {
            "msg": {
                "from_user_id": "",
                "to_user_id": to_user_id,
                "client_id": str(uuid.uuid4()),
                "message_type": MESSAGE_TYPE_BOT,
                "message_state": MESSAGE_STATE_FINISH,
                "context_token": context_token,
                "item_list": [
                    {"type": 1, "text_item": {"text": text}}
                ],
            },
            "base_info": {"channel_version": CHANNEL_VERSION},
        }
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{ILINK_BASE}/ilink/bot/sendmessage",
                headers=get_ilink_headers(bot_token),
                json=payload,
            )
            data = resp.json()
            ret = data.get("ret")
            if ret is not None and ret != 0:
                logger.error(f"sendmessage error (ret={ret}): {data}")
            else:
                logger.info(f"[发送] → {text[:50]}...")
    except Exception as e:
        logger.error(f"sendmessage exception: {e}")


async def send_paragraphs(bot_token: str, to_user_id: str, reply: str, context_token: str):
    """把长回复拆分成多段发送，模拟自然聊天节奏"""
    paragraphs = [p.strip() for p in reply.split("\n\n") if p.strip()]
    if not paragraphs:
        paragraphs = [reply]

    for i, part in enumerate(paragraphs):
        if i > 0:
            delay = max(0.5, min(len(part) / 8.0, 4.0))
            await asyncio.sleep(delay)
        await send_message(bot_token, to_user_id, part, context_token)


# ============================================================
# 智能等待（等用户说完再回复）
# ============================================================

def calculate_wait_time(messages: list[str]) -> float:
    """根据消息内容判断用户是否在连续输入"""
    last_msg = messages[-1]

    # 短消息可能是单独一句话，不需要额外等待
    if len(last_msg) <= 4 and len(messages) == 1:
        return BASE_WAIT

    # 消息以未完成标点结尾 → 用户还没说完
    incomplete = ('，', ',', '、', '…', '...', '：', ':')
    if last_msg.rstrip().endswith(incomplete):
        return MAX_WAIT

    # 连续 3 条以上消息 → 用户在连续打字
    if len(messages) >= 3:
        return MAX_WAIT

    msg_len = len(last_msg)
    return BASE_WAIT + min(msg_len / 20.0, MAX_WAIT - BASE_WAIT)


# ============================================================
# 消息处理
# ============================================================

async def process_and_reply(user_id: str, bot_token: str):
    """等待用户说完，合并消息，调 AI，回复"""
    await asyncio.sleep(BASE_WAIT)

    messages = pending_messages.get(user_id, [])
    if messages:
        extra = calculate_wait_time(messages) - BASE_WAIT
        if extra > 0:
            await asyncio.sleep(extra)

    messages = pending_messages.pop(user_id, [])
    pending_tasks.pop(user_id, None)

    if not messages:
        return

    combined = "\n".join(messages)
    ct = context_tokens.get(user_id, "")
    logger.info(f"[处理] {len(messages)} 条消息 from {user_id}: {combined[:60]}...")

    # 调 AI
    reply = await call_ai(combined)

    # 发送回复
    await send_paragraphs(bot_token, user_id, reply, ct)


def handle_incoming_message(msg: dict, bot_token: str):
    """处理收到的微信消息"""
    from_user = msg.get("from_user_id", "")
    ct = msg.get("context_token", "")
    item_list = msg.get("item_list", [])
    msg_type = msg.get("message_type")

    # 只处理用户发的文字消息（message_type=1 是用户消息）
    if msg_type != MESSAGE_TYPE_USER:
        return

    text = ""
    for item in item_list:
        if item.get("type") == 1:
            text = item.get("text_item", {}).get("text", "")
            break

    if not text or not from_user:
        return

    logger.info(f"[收到] {from_user}: {text[:60]}")

    # 缓存 context_token（按用户缓存，保留最新的）
    context_tokens[from_user] = ct

    # 消息缓冲（等用户说完）
    if from_user not in pending_messages:
        pending_messages[from_user] = []
    pending_messages[from_user].append(text)

    # 取消旧任务，用新的 context_token 重新计时
    if from_user in pending_tasks:
        pending_tasks[from_user].cancel()

    loop = asyncio.get_event_loop()
    task = loop.create_task(process_and_reply(from_user, bot_token))
    pending_tasks[from_user] = task


# ============================================================
# 长轮询主循环
# ============================================================

async def poll_loop(bot_token: str):
    """
    持续长轮询收消息。

    ⚠️ 踩坑点 5：getupdates 正常响应可能不包含 ret 字段。
    不要用 `if data.get("ret") != 0` 判断错误，
    因为 None != 0 为 True，会把所有正常消息当错误跳过！
    正确写法：先取 ret，判断 ret is not None and ret != 0。
    """
    get_updates_buf = ""
    logger.info("开始长轮询...")

    async with httpx.AsyncClient(timeout=45) as client:
        while True:
            try:
                resp = await client.post(
                    f"{ILINK_BASE}/ilink/bot/getupdates",
                    headers=get_ilink_headers(bot_token),
                    json={
                        "get_updates_buf": get_updates_buf,
                        "base_info": {"channel_version": CHANNEL_VERSION},
                    },
                )
                data = resp.json()

                # ⚠️ 正确的错误检查方式
                ret = data.get("ret")
                if ret is not None and ret != 0:
                    if ret == -14:
                        logger.error("会话过期（ret=-14），需要重新扫码登录！")
                        return
                    logger.error(f"getupdates error (ret={ret}): {data}")
                    await asyncio.sleep(5)
                    continue

                # 更新游标（不透明 cursor，必须保存）
                get_updates_buf = data.get("get_updates_buf", get_updates_buf)

                # 处理消息
                for msg in data.get("msgs", []):
                    handle_incoming_message(msg, bot_token)

            except httpx.ReadTimeout:
                # 35 秒超时是正常的（长轮询机制），不是错误
                continue
            except Exception as e:
                logger.error(f"poll_loop error: {e}")
                await asyncio.sleep(5)


# ============================================================
# 主入口
# ============================================================

async def main():
    global WECHAT_BOT_TOKEN

    if not AI_API_KEY:
        print("❌ 请在 .env 中填写 AI_API_KEY")
        return

    # 如果没有 token，先扫码登录
    if not WECHAT_BOT_TOKEN:
        print("🔑 未找到 WECHAT_BOT_TOKEN，开始扫码登录...")
        token = await login_with_qrcode()
        if not token:
            return
        WECHAT_BOT_TOKEN = token

    logger.info(f"Bot 已启动 (token: {WECHAT_BOT_TOKEN[:20]}...)")
    await poll_loop(WECHAT_BOT_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
