FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# LaneTag Link (NFC tag readers and a spool scale, at /lanetag/): a pip
# requirement such as "lanetag-link @ git+https://github.com/DIEHARDave/lanetag-link@main",
# or /tmp/<lanetag_link wheel> for a wheel copied into the build folder. Empty: PrintWarden without it.
ARG LANETAG_LINK=""
COPY requirements.txt lanetag_link*.whl* /tmp/
RUN if [ -n "$LANETAG_LINK" ]; then pip install --no-cache-dir "$LANETAG_LINK"; fi && rm -f /tmp/lanetag_link* /tmp/requirements.txt
# The WebRTC server for live video (MediaMTX, MIT)
COPY printwarden/getmediamtx.py /tmp/
RUN python /tmp/getmediamtx.py /usr/local/bin && rm /tmp/getmediamtx.py
COPY printwarden ./printwarden

# Runs as PUID:PGID (default 1000:1000, Unraid 99:100): docker-entrypoint.sh
# sets the owner of /data, /work and /output, then drops root.
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN useradd --uid 1000 --create-home app \
    && chmod 777 /home/app \
    && chmod 755 /usr/local/bin/docker-entrypoint.sh \
    && mkdir -p /config /work /data /output \
    && chown app:app /work /data /output

EXPOSE 8095 8189/udp 8189/tcp
ENV PYTHONUNBUFFERED=1 PRINTWARDEN_CONFIG=/config/config.yaml PUID=1000 PGID=1000
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["serve"]
