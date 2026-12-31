# Unified single-process multi-bot Dockerfile (does NOT overwrite legacy root ./dockerfile).
# Runs Bot1 + Bot2 + Bot3 in ONE Python process sharing ONE in-process GlobalFilterEngine.
FROM python:3.10.14-alpine

WORKDIR /app

COPY ./requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY ./main.py /app/main.py
COPY ./kf_bots /app/kf_bots
COPY ./assets /app/assets
COPY ./scripts /app/scripts

# Mount ./config, ./.env, ./data, and ./logs as runtime volumes so secrets and SQLite data persist.
CMD ["python", "main.py"]
