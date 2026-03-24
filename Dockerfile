FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY wechat_bot.py .

CMD ["python", "wechat_bot.py"]
