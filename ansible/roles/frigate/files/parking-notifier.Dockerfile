FROM python:3.13.3-alpine3.21

RUN apk add --no-cache tzdata \
    && pip install --no-cache-dir paho-mqtt==2.1.0

USER 10001:10001
ENTRYPOINT ["python3", "-u", "/app/parking_notifier.py", "--config", "/config/config.json"]
