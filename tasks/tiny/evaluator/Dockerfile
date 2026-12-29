# syntax=docker/dockerfile:1
# Pinned Python base image digest (multi-arch manifest list).
ARG BASE_IMAGE=python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
FROM ${BASE_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /eval
COPY . /eval
RUN chmod -R a-w /eval
USER 65534:65534
CMD ["python", "/eval/evaluator.py", "--help"]
