FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends exiftool libraw-bin \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir Pillow
WORKDIR /app
COPY server.py ui.html ./
EXPOSE 8787
CMD ["python3", "server.py"]
