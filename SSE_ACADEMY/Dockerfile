FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py ./

# Mount /data as a persistent volume and set DATABASE_PATH=/data/academy.db.
CMD ["python", "bot.py"]
