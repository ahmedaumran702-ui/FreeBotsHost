FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends php-cli php-curl php-mbstring && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY . .
RUN for f in [0-9]*-*; do mv -- "$f" "${f#*-}"; done && ls -la
RUN pip install --no-cache-dir -r requirements.txt
CMD ["python3", "-u", "bot.py"]
