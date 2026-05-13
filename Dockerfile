FROM python:3.11-slim

# Системные зависимости для rembg и Pillow
RUN apt-get update && apt-get install -y \
    libgl1 \
    libglib2.0-0 \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY photo_unique_bot_3.py .

CMD ["python", "photo_unique_bot_3.py"]
