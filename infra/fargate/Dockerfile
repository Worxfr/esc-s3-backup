# Pinned by digest (Dependabot keeps it fresh). Tag shown for humans: python:3.13-slim
FROM public.ecr.aws/docker/library/python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --require-hashes -r requirements.txt
COPY copier.py .
RUN useradd --system --uid 10001 copier
USER 10001
ENTRYPOINT ["python", "/app/copier.py"]
