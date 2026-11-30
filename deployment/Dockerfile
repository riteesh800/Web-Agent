FROM python:3.11-slim

WORKDIR /workspace

ENV PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    BROWSER_AGENT_HOST=0.0.0.0 \
    BROWSER_AGENT_PORT=5000 \
    BROWSER_AGENT_OPEN_BROWSER=false

RUN apt-get update && apt-get install -y --no-install-recommends \
    wget \
    curl \
    gnupg \
    && rm -rf /var/lib/apt/lists/*

COPY dependencies.txt .
RUN pip install --no-cache-dir -r dependencies.txt

COPY . .

EXPOSE 5000

CMD ["python", "bootstrap.py"]
