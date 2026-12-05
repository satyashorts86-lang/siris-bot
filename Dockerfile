FROM python:3.12-slim
RUN pip install --no-cache-dir "python-telegram-bot[webhooks]==21.*" anthropic
WORKDIR /app
COPY bot.py .
CMD ["python", "bot.py"]
