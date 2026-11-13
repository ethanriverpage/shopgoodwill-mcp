FROM python:3.13-slim
# Add OS packages your tools need here (e.g. librsvg2-bin poppler-utils sqlite3).
# RUN apt-get update && apt-get install -y --no-install-recommends <pkgs> && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "mcp>=1.20,<2" "uvicorn>=0.30" tzdata
RUN useradd -u 1000 -M -s /usr/sbin/nologin app
USER 1000
WORKDIR /app
CMD ["python", "-u", "/app/server.py"]
