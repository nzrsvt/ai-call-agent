FROM python:3.13-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends espeak-ng \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src src
RUN pip install --no-cache-dir .
COPY data data
RUN useradd --create-home app && mkdir /state && chown app /state
USER app
ENV API_HOST=0.0.0.0 AUDIOSOCKET_HOST=0.0.0.0 \
    DATABASE_PATH=/state/calls.db RECORDINGS_DIR=/state/recordings
CMD ["voice-agent", "serve"]
