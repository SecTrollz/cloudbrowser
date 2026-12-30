FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py accounts.py auth.py launcher.py launcher_ecs.py payments.py vnc.py ./
COPY templates templates
COPY static static
RUN mkdir /data && chown nobody /data

EXPOSE 8080
USER nobody

CMD ["python", "app.py"]
