FROM python:3.12-slim
WORKDIR /app
# ssh-keygen – подпись запросов к шлюзу облака ключом участника (oafcloud.py): так сервис берёт токен базы YDB
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client && rm -rf /var/lib/apt/lists/*
ADD https://cloud.1yes.pro/oafcloud.py /app/oafcloud.py
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd -r -u 10001 app && chmod 644 /app/oafcloud.py
USER app
EXPOSE 8080
HEALTHCHECK CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/health')"
CMD ["vendor-support"]
