# The printer simulator. Build it through compose.yaml: the recorded responses come from
# tests/fixtures/printers as a second build context, so there is one copy of them.
FROM python:3.13-slim
RUN pip install --no-cache-dir websockets==17.4 && useradd --uid 1000 --create-home sim \
    && mkdir /data && chown sim /data
WORKDIR /sim
COPY moonraker_sim moonraker_sim
COPY personalities personalities
COPY --from=recordings . /recordings
ENV SIM_RECORDINGS=/recordings SIM_DATA=/data PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER sim
VOLUME /data
ENTRYPOINT ["python", "-m", "moonraker_sim"]
