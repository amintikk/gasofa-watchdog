FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY bot.py /app/bot.py

USER nobody

CMD ["python", "/app/bot.py"]
