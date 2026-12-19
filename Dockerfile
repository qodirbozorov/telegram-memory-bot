FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot ./bot
COPY import_memory.py .

# The bot listens on $PORT (8000 by default); Railway's domain points at 8000.
EXPOSE 8000
CMD ["python", "-m", "bot"]
