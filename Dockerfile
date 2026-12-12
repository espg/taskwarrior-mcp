# syntax=docker/dockerfile:1
# Stage 1: build Taskwarrior 3.6 from source (no prebuilt Linux binaries are published).
FROM rust:1-bookworm AS taskbuild
ARG TASK_VERSION=3.6.0
RUN apt-get update && apt-get install -y --no-install-recommends cmake g++ uuid-dev pkg-config curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN curl -fsSL -o task.tar.gz https://github.com/GothenburgBitFactory/taskwarrior/releases/download/v${TASK_VERSION}/task-${TASK_VERSION}.tar.gz \
 && tar xzf task.tar.gz --strip-components=1 \
 && cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DENABLE_TLS_NATIVE_ROOTS=ON \
 && cmake --build build -j"$(nproc)" --target task_executable \
 && install -m 0755 build/src/task /usr/local/bin/task

# Stage 2: runtime. The Lambda Web Adapter turns Function URL events into plain HTTP,
# so the same image also runs anywhere with `docker run -p 8080:8080`.
FROM python:3.12-slim-bookworm
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:0.9.1 /lambda-adapter /opt/extensions/lambda-adapter
# timewarrior from Debian bookworm is 1.4.3, the same release as the Mac's; tzdata so TZ works.
RUN apt-get update && apt-get install -y --no-install-recommends libuuid1 ca-certificates timewarrior tzdata \
 && rm -rf /var/lib/apt/lists/* && useradd -r -u 10001 app
COPY --from=taskbuild /usr/local/bin/task /usr/local/bin/task
COPY --from=taskbuild /src/doc/rc /usr/local/share/doc/task/rc

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY taskwarrior_mcp ./taskwarrior_mcp
RUN pip install --no-cache-dir . && rm -rf /root/.cache
USER app
ENV PORT=8080 HOST=0.0.0.0 TW_DATA_DIR=/tmp/taskwarrior-mcp HOME=/tmp TZ=America/Los_Angeles \
    AWS_LWA_READINESS_CHECK_PATH=/health AWS_LWA_PORT=8080 PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "-m", "taskwarrior_mcp", "serve"]
