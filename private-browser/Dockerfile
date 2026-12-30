FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py auth.py fargate_mode.py ./
COPY fargate/profiles.json ./fargate/

EXPOSE 8080
USER nobody

CMD ["python", "app.py"]
