FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app
# Keep package-index failures fatal, but bound transient Debian mirror stalls so
# the shared Docker smoke runner fails promptly instead of consuming the entire
# job budget. APT's request timeout is supplemented with a whole-command limit.
RUN timeout --signal=TERM --kill-after=10s 120s \
      apt-get \
      -o APT::Update::Error-Mode=any \
      -o Acquire::Retries=4 \
      -o Acquire::http::Timeout=10 \
      -o Acquire::https::Timeout=10 \
      update \
    && timeout --signal=TERM --kill-after=10s 600s \
      apt-get \
      -o Acquire::Retries=4 \
      -o Acquire::http::Timeout=10 \
      -o Acquire::https::Timeout=10 \
      install -y --no-install-recommends ca-certificates srt-tools \
    && rm -rf /var/lib/apt/lists/*
COPY apps/control-api/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
# Shared by Control API readiness and the host-side mountpoint diagnostic.
COPY mountinfo_identity.py ./
# tests/test_control_api_image_packaging.py verifies that the static local-import
# closure of each runtime entrypoint remains present in this explicit source list.
COPY apps/control-api/app.py apps/control-api/node_internal.py \
     apps/control-api/auth_api.py apps/control-api/auth_client_address.py \
     apps/control-api/auth_kdf_admission.py apps/control-api/auth_rate_limit.py \
     apps/control-api/auth_session_gc.py apps/control-api/auth_store.py \
     apps/control-api/asset_upload_intent.py apps/control-api/asset_processing.py \
     apps/control-api/catalog_api.py apps/control-api/catalog_store.py \
     apps/control-api/destination_probe.py apps/control-api/destination_probe_admission.py \
     apps/control-api/destination_url_safety.py \
     apps/control-api/destination_secret_store.py \
     apps/control-api/egress_destination.py apps/control-api/entitlement_store.py \
     apps/control-api/ingest_api.py apps/control-api/ingest_auth_guard.py \
     apps/control-api/ingest_store.py apps/control-api/pipeline_health.py \
     apps/control-api/control_store.py \
     apps/control-api/media_control_delivery.py \
     apps/control-api/session_api.py apps/control-api/session_event_policy.py \
     apps/control-api/session_event_rate_limit.py \
     apps/control-api/session_store.py apps/control-api/session_capacity_inspect_cli.py \
     apps/control-api/session_workflow.py apps/control-api/state_safety.py \
     apps/control-api/state_readiness.py apps/control-api/state_mount_identity.py \
     apps/control-api/state_inspect_cli.py \
     apps/control-api/state_restore_compare_cli.py \
     apps/control-api/provider_state_reconcile_cli.py \
     apps/control-api/control_plane_health_inspect_cli.py \
     apps/control-api/node_heartbeat_inspect_cli.py \
     apps/control-api/reaper.py \
     apps/control-api/reaper_cli.py apps/control-api/fake_provider_for_api.py ./
COPY provider ./provider
COPY apps/control-api/static ./static

HEALTHCHECK --interval=15s --timeout=5s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3).read()" || exit 1

EXPOSE 8080
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080"]
