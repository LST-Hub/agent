# The agent-db: the same postgres:16-alpine as before, plus the pgvector extension (vector search for
# services/rag.py). Same base image and major version, so the existing data folder is used as it is.
FROM postgres:16-alpine

ARG PGVECTOR_VERSION=v0.8.1
RUN apk add --no-cache --virtual .build-deps git build-base \
    && git clone --branch ${PGVECTOR_VERSION} --depth 1 https://github.com/pgvector/pgvector.git /tmp/pgvector \
    && cd /tmp/pgvector \
    && make with_llvm=no OPTFLAGS="" \
    && make with_llvm=no install \
    && cd / && rm -rf /tmp/pgvector \
    && apk del .build-deps
