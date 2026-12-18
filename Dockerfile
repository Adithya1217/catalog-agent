FROM python:3.11-slim-trixie AS payments
COPY --from=ghcr.io/astral-sh/uv:0.12.5 /uv /usr/local/bin/uv
ADD --checksum=sha256:2e2d2bef3b2194c974722388201381d496d1d9cc64159b719322bbf3f881b58c https://codeload.github.com/Adithya1217/payments-service/tar.gz/55d3ef3f7cb27a8f6c0da8e2d83e574436eeff54 /tmp/payments.tar.gz
WORKDIR /opt/payments
RUN tar -xzf /tmp/payments.tar.gz --strip-components=1 \
      payments-service-55d3ef3f7cb27a8f6c0da8e2d83e574436eeff54/app \
      payments-service-55d3ef3f7cb27a8f6c0da8e2d83e574436eeff54/alembic \
      payments-service-55d3ef3f7cb27a8f6c0da8e2d83e574436eeff54/alembic.ini \
      payments-service-55d3ef3f7cb27a8f6c0da8e2d83e574436eeff54/pyproject.toml \
      payments-service-55d3ef3f7cb27a8f6c0da8e2d83e574436eeff54/uv.lock \
    && uv sync --locked --no-dev --no-cache --no-python-downloads --python /usr/local/bin/python3.11

FROM python:3.14-slim-trixie
COPY --from=payments /usr/local/bin/python3.11 /usr/local/bin/python3.11
COPY --from=payments /usr/local/lib/libpython3.11.so.1.0 /usr/local/lib/libpython3.11.so.1.0
COPY --from=payments /usr/local/lib/python3.11 /usr/local/lib/python3.11
COPY --from=payments /opt/payments /opt/payments
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd -m app && mkdir -p /app/data && chown -R app /app/data
USER app
ENV DB_PATH=/app/data/store.db PORT=8000
VOLUME /app/data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=7s CMD python -c "import os,urllib.request as u; u.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/health', timeout=6)"
CMD ["python", "start.py"]
