FROM python:3.12-slim

# Don't write .pyc files (the filesystem is read-only at runtime anyway), and
# don't buffer stdout, so log lines show up in `docker compose logs` immediately.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY assistant ./assistant

# Run as an unprivileged user.
RUN useradd --system --uid 10001 app
USER app

CMD ["python", "-m", "assistant.main"]
