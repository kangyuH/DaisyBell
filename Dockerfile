FROM golang:1.26-alpine@sha256:d8fb4fff81351d1107e8cf6e1e542e556dcb78bb55e70631c65813e4a4e685dd AS uploader
WORKDIR /build
ENV CGO_ENABLED=0 GOMAXPROCS=2
COPY tools/bot-upload/go.mod tools/bot-upload/go.sum ./
RUN go mod download && go mod verify
COPY tools/bot-upload/*.go ./
RUN go test -trimpath -mod=readonly -timeout=60s ./... && \
    go build -trimpath -mod=readonly -ldflags="-s -w" -o /daisy-bot-upload .

FROM public.ecr.aws/docker/library/python:3.14.8-slim@sha256:9b629e83e1a517e01eaf7a36362563c0c7f620d3e4747f7dcf79564e290b7b48

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/daisy
# Private subprocess integrations can use the distribution's Python shebang.
RUN ln -s /usr/local/bin/python3 /usr/bin/python3
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
COPY daisy_wiki/requirements.txt daisy_wiki/
RUN python3 -m pip install --disable-pip-version-check --no-cache-dir -r daisy_wiki/requirements.txt
COPY LICENSE ./
COPY --from=uploader /daisy-bot-upload /usr/local/bin/daisy-bot-upload
COPY daisy_v2/ daisy_v2/
COPY daisy_wiki/ daisy_wiki/
COPY daisy_ui/ daisy_ui/
COPY daisy_lark/__init__.py daisy_lark/gateway.py daisy_lark/outbound.py daisy_lark/diagnostics.py daisy_lark/stream_upload.py daisy_lark/
COPY daisy_agent/skills/ daisy_agent/skills/

USER 65532:65532
EXPOSE 8090
ENTRYPOINT ["python3", "-m", "daisy_v2.server"]
CMD ["--config", "/run/daisy/service.json"]
