FROM python:3.11-slim AS build

ARG MODEL_SIZE=t
ARG IMG_SIZE=320
ARG WEIGHTS_SHA256=""
ARG YOLOV9_COMMIT=5b1ea9a8b3f0ffe4fe0e203ec6232d788bb3fcff

RUN apt-get update \
    && apt-get install --no-install-recommends -y \
        ca-certificates \
        curl \
        git \
        libgl1 \
        libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.10.4 /uv /bin/

WORKDIR /yolov9

RUN git init . \
    && git remote add origin https://github.com/WongKinYiu/yolov9.git \
    && git fetch --depth 1 origin "${YOLOV9_COMMIT}" \
    && git checkout --detach FETCH_HEAD

RUN uv pip install --system --no-cache \
    --index-url https://download.pytorch.org/whl/cpu \
    torch==2.5.1+cpu \
    torchvision==0.20.1+cpu \
    && uv pip install --system --no-cache \
    numpy==1.26.4 \
    opencv-python-headless \
    Pillow \
    PyYAML \
    scipy \
    tqdm \
    matplotlib \
    seaborn \
    pandas \
    requests \
    onnx==1.17.0 \
    onnxruntime \
    ipython \
    psutil

RUN : "${WEIGHTS_SHA256:?WEIGHTS_SHA256 build arg is required}" \
    && curl -fsSL \
        "https://github.com/WongKinYiu/yolov9/releases/download/v0.1/yolov9-${MODEL_SIZE}-converted.pt" \
        -o "yolov9-${MODEL_SIZE}.pt" \
    && echo "${WEIGHTS_SHA256}  yolov9-${MODEL_SIZE}.pt" | sha256sum -c -

RUN sed -i "s/ckpt = torch.load(attempt_download(w), map_location='cpu')/ckpt = torch.load(attempt_download(w), map_location='cpu', weights_only=False)/g" models/experimental.py \
    && grep -q "weights_only=False" models/experimental.py

RUN mkdir -p /out \
    && python3 export.py \
        --weights "./yolov9-${MODEL_SIZE}.pt" \
        --imgsz "${IMG_SIZE}" \
        --include onnx \
    && mv "yolov9-${MODEL_SIZE}.onnx" "/out/yolov9-${MODEL_SIZE}-${IMG_SIZE}.onnx" \
    && python3 -c "import onnx; m = onnx.load('/out/yolov9-${MODEL_SIZE}-${IMG_SIZE}.onnx'); onnx.checker.check_model(m)" \
    && chmod 0644 "/out/yolov9-${MODEL_SIZE}-${IMG_SIZE}.onnx"

FROM scratch
COPY --from=build /out/ /
