FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PULSE_BIND=0.0.0.0 PULSE_DATA=/data
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt
COPY subapi.py fingerprint.py quality.py ./
RUN python fingerprint.py && groupadd -g 10001 pulse && useradd -M -u 10001 -g pulse pulse && install -d -m 700 -o pulse -g pulse /data
COPY app.py monitor.py precise.py passive.py insights.py pulse_analytics.py updater.py launch.py VERSION update-trust.json ./
COPY static/ static/
COPY LUCIDE-LICENSE.txt .
USER 10001:10001
EXPOSE 18967
CMD ["python","-B","launch.py"]
