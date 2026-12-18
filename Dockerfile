# Downlink Desk in a container: the console and the fetch job, from one image.
#
#   docker compose up -d          (see compose.yaml; put your settings in config.toml first)
#
# The image holds the code; your settings and the database stay outside it, in config.toml and
# the data/ volume, so rebuilding or updating the image never touches them.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DOWNLINK_DESK_CONFIG=/app/config.toml

WORKDIR /app

# Dependencies first, so a code change doesn't reinstall them.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY downlink_desk/ downlink_desk/
COPY web/ web/
COPY channels/ channels/
COPY catalog/ catalog/
COPY config.example.toml demo-config.toml ./

# Run as an ordinary user, never root. data/ is where the database lives (mount a volume there).
RUN useradd --create-home --uid 1000 desk \
    && mkdir -p data secrets \
    && chown -R desk:desk data secrets
USER desk

EXPOSE 8080

HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/satellites', timeout=4)"

CMD ["python", "-m", "downlink_desk.server"]
