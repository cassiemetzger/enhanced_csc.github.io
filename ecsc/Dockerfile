FROM python:3.12-slim
WORKDIR /app
COPY ecsc/requirements.txt requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV ECSC_DATA=/data ECSC_HTTPS=1
VOLUME /data
EXPOSE 8000
CMD ["gunicorn", "-w", "3", "-b", "0.0.0.0:8000", "app:app"]
