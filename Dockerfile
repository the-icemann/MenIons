FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /srv

# Production image by default (no test tools). docker-compose.yml builds with requirements-dev.txt.
ARG REQUIREMENTS=requirements.txt
COPY requirements.txt requirements-dev.txt ./
RUN pip install -r ${REQUIREMENTS}

RUN useradd --uid 1000 --create-home app
COPY --chown=app:app . .
USER app

EXPOSE 8000
# Railway (and any host that runs the image as is): migrations, then the API and the worker.
# docker compose overrides this with its own command for each service.
CMD ["bash", "scripts/start-railway.sh"]
