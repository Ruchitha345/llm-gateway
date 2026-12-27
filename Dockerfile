FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.txt requirements-minilm.txt ./
ARG EMBED_MINILM=0
ENV HF_HOME=/srv/hf
RUN pip install --no-cache-dir -r requirements.txt \
 && if [ "$EMBED_MINILM" = "1" ]; then \
      pip install --no-cache-dir -r requirements-minilm.txt \
      && python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2')"; \
    fi
COPY app ./app
COPY mock_provider ./mock_provider
RUN useradd --create-home tomato && chown -R tomato /srv
USER tomato
EXPOSE 8000
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
