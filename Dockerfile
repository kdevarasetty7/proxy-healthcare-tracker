FROM python:3.13-slim

# Run as an unprivileged user. mc-edge needs no special permissions.
RUN useradd --system --no-create-home --shell /usr/sbin/nologin mcedge

WORKDIR /app
COPY mc_edge.py /app/mc_edge.py

USER mcedge
EXPOSE 25565 9100

# Needs metrics_listen enabled on 0.0.0.0:9100 (see config.docker.example.json).
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:9100/healthz', timeout=3).status == 200 else 1)"]

ENTRYPOINT ["python", "/app/mc_edge.py"]
CMD ["-c", "/config/config.json"]
