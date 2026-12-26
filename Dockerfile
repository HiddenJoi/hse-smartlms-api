FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /build
COPY pyproject.toml README.md ./
COPY hse_api/ hse_api/
RUN pip install --no-cache-dir . && useradd --uid 10001 --no-create-home lms
USER lms
WORKDIR /tmp
EXPOSE 8083
CMD ["hse-api", "serve"]
