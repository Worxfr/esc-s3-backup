FROM public.ecr.aws/docker/library/python:3.13-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY copier.py .
RUN useradd --system --uid 10001 copier
USER 10001
ENTRYPOINT ["python", "/app/copier.py"]
