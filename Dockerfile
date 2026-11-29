FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TMP_ROOT=/tmp

# ffmpeg (merge/mp3), git (clone provider) + Node 22 (yt-dlp JS challenge solver + bgutil PO-token server)
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg git curl ca-certificates gnupg \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL -o /tmp/node.tgz https://nodejs.org/dist/v22.14.0/node-v22.14.0-linux-x64.tar.gz \
    && tar -xzf /tmp/node.tgz -C /usr/local --strip-components=1 \
    && rm /tmp/node.tgz && node --version && npm --version

COPY requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt

# bgutil PO-token HTTP server — its git tag must match the installed pip plugin version
RUN VER="$(pip show bgutil-ytdlp-pot-provider | awk '/^Version:/{print $2}')" \
    && git clone --single-branch --branch "$VER" --depth 1 \
        https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
    && cd /opt/bgutil/server && npm ci && npx tsc

# Hugging Face Spaces run as uid 1000
RUN useradd -m -u 1000 user
USER user
WORKDIR /home/user/app
COPY --chown=user:user app.py start.sh ./
RUN chmod +x start.sh

EXPOSE 7860
CMD ["./start.sh"]
