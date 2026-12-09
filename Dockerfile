# Container for scheduled runs, for example a Cloud Run job.
# Build:  docker build -t gcp-stockout-guard .
# The job's service account needs read access to logs (roles/logging.viewer).
FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .
USER nobody
ENTRYPOINT ["gcp-stockout-guard"]
CMD ["--help"]
