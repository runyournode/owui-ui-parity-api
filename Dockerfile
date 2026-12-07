FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir '.[redis]'
ENV HOST=0.0.0.0 PORT=8000
EXPOSE 8000
USER nobody
CMD ["owui-ui-parity-api"]
