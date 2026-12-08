FROM python:3.15-slim
# Security updates for the Debian base; pip is not needed at runtime and carries its own CVEs.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/* \
 && python -m pip uninstall -y pip setuptools wheel 2>/dev/null; \
    mkdir -p /state && chown 1000:1000 /state
COPY epub_fix.py kindle_fix.py /app/
USER 1000:1000
VOLUME /state
# Healthy while a sweep has finished within the last three intervals.
HEALTHCHECK --interval=5m --timeout=5s --start-period=30m CMD ["python", "-c", "import os,sys,time; i=float(os.environ.get('INTERVAL','300')); sys.exit(time.time()-os.path.getmtime('/state/heartbeat') > 3*i+60)"]
# -E -s rather than -I: -I would also stop the import of epub_fix from /app.
CMD ["python", "-E", "-s", "/app/kindle_fix.py"]
