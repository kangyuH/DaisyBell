FROM public.ecr.aws/docker/library/python:3.14.8-slim@sha256:9b629e83e1a517e01eaf7a36362563c0c7f620d3e4747f7dcf79564e290b7b48

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /opt/daisy
# Private subprocess integrations can use the distribution's Python shebang.
RUN ln -s /usr/local/bin/python3 /usr/bin/python3
COPY LICENSE ./
COPY daisy_v2/ daisy_v2/
COPY daisy_ui/ daisy_ui/
COPY daisy_lark/__init__.py daisy_lark/gateway.py daisy_lark/outbound.py daisy_lark/diagnostics.py daisy_lark/stream_upload.py daisy_lark/
COPY daisy_agent/skills/daisy-developer/SKILL.md daisy_agent/skills/daisy-developer/SKILL.md

USER 65532:65532
EXPOSE 8090
ENTRYPOINT ["python3", "-m", "daisy_v2.server"]
CMD ["--config", "/run/daisy/service.json"]
