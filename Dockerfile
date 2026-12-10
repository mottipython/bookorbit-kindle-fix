# The converter: kindle-sender's built-in MOBI/AZW3 to EPUB code, built on its own (no calibre).
FROM rust:1-slim AS converter
ARG KINDLE_SENDER_TAG=v1.2.1
ARG CARGO_BUILD_JOBS=7
RUN apt-get update && apt-get install -y --no-install-recommends git pkg-config libdbus-1-dev libssl-dev libfontconfig1-dev \
 && git clone --depth 1 --branch "$KINDLE_SENDER_TAG" https://github.com/mottipython/kindle-sender.git /src
WORKDIR /src
RUN cargo build --release --locked --bin ebook-native-convert

FROM python:3.15-slim
# Security updates for the Debian base; pip is not needed at runtime and carries its own CVEs.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/* \
 && python -m pip uninstall -y pip setuptools wheel 2>/dev/null; \
    mkdir -p /state && chown 1000:1000 /state
COPY --from=converter /src/target/release/ebook-native-convert /usr/local/bin/
COPY epub_fix.py kindle_fix.py /app/
USER 1000:1000
VOLUME /state
# Healthy while a sweep has finished within the last three intervals.
HEALTHCHECK --interval=5m --timeout=5s --start-period=30m CMD ["python", "-c", "import os,sys,time; i=float(os.environ.get('INTERVAL','300')); sys.exit(time.time()-os.path.getmtime('/state/heartbeat') > 3*i+60)"]
# -E -s rather than -I: -I would also stop the import of epub_fix from /app.
CMD ["python", "-E", "-s", "/app/kindle_fix.py"]
