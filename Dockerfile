FROM python:3.12-slim
RUN groupadd --system cap && useradd --system --gid cap --create-home cap
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=cap:cap . .
USER cap
ENV CAP_HOST=0.0.0.0 CAP_PORT=8000
EXPOSE 8000
CMD ["./run_server.sh"]
