FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg fonts-dejavu-core gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
# tgcrypto (compilé) accélère nettement téléchargements et envois
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py worker.py common.py ./
# Le bot lance bot.py ; le service d'encodage surcharge la commande : python worker.py
CMD ["python", "bot.py"]
