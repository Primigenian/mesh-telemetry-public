FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts

# Unprivileged user; added to dialout (gid 20) at runtime for the serial port.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin mt \
 && mkdir -p /data && chown mt:mt /data
USER mt
