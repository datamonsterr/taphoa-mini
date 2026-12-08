# syntax=docker/dockerfile:1
# Build from repository root with --platform linux/amd64.
FROM rust:1-slim-bookworm AS build
RUN apt-get update && apt-get install -y --no-install-recommends g++ pkg-config \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY apps/backend/Cargo.toml apps/backend/Cargo.lock ./
COPY apps/backend/crates/ crates/
RUN CARGO_PROFILE_RELEASE_STRIP=symbols cargo build --locked --release -j 4 -p taphoa-infer

FROM debian:bookworm-slim AS assets
ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl python3 unzip \
    && rm -rf /var/lib/apt/lists/*
COPY apps/backend/scripts/fetch-onnxruntime.sh /scripts/
RUN ORT_INSTALL_DIR=/opt/onnxruntime /scripts/fetch-onnxruntime.sh
COPY infra/edge-infer/fetch-models.py /scripts/
ARG MODELS_CARD=ml/edge/models.json
ARG STUB_MODELS=0
# CI uses the stub payload to exercise card parsing and SHA-256 verification.
COPY infra/edge-infer/testdata/model.txt /tmp/model.txt
COPY ${MODELS_CARD} /tmp/models.json
RUN --mount=type=secret,id=HF_TOKEN \
    python3 /scripts/fetch-models.py /tmp/models.json /opt/models "$STUB_MODELS"

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends libstdc++6 libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /build/target/release/taphoa-infer /usr/local/bin/
COPY --from=assets /opt/onnxruntime/ /opt/onnxruntime/
COPY --from=assets /opt/models/ /opt/models/
ENV INFERENCE_BIND=0.0.0.0:8080 \
    INFERENCE_PROVIDER=cpu \
    MODEL_DIR=/opt/models \
    EDGE_MODELS_CARD=/opt/models/models.json \
    ORT_DYLIB_PATH=/opt/onnxruntime/lib/libonnxruntime.so.1.23.2
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/taphoa-infer"]
