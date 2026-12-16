FROM python:3.12-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake libolm-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip wheel --no-cache-dir --wheel-dir /wheels ".[e2ee]"

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libolm3 && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --home /data dotsbridge
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
USER dotsbridge
WORKDIR /data
VOLUME ["/data"]
ENTRYPOINT ["dotsbridge"]
CMD ["run", "-c", "/config/config.toml"]
