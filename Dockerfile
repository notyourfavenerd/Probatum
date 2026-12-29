FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends clamav clamav-freshclam util-linux ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 10001 probatum \
 && useradd --system --uid 10001 --gid probatum --home-dir /app --shell /usr/sbin/nologin probatum

WORKDIR /app
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=probatum:probatum probatum ./probatum
COPY scripts/probatum-container-entrypoint.sh /usr/local/bin/probatum-container-entrypoint
COPY scripts/probatum-clamscan /usr/local/bin/probatum-clamscan
RUN printf 'DatabaseDirectory /data/clamav-db\nDatabaseMirror database.clamav.net\nChecks 12\nConnectTimeout 30\nReceiveTimeout 300\nForeground yes\n' > /etc/clamav/freshclam.conf \
 && chmod 0755 /usr/local/bin/probatum-container-entrypoint /usr/local/bin/probatum-clamscan \
 && mkdir -p /data/probatum-objects /data/clamav-db /backups \
 && chown -R probatum:probatum /app /data /backups

ENV PROBATUM_CLAMSCAN_PATH=/usr/local/bin/probatum-clamscan
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/probatum-container-entrypoint"]
EXPOSE 8000

# Single-container default (Railway): API and worker together, listening on $PORT.
# Production Compose overrides this for the API and separate worker services.
CMD ["python", "-m", "probatum.run_services"]
