FROM alpine:3.25

RUN apk add --no-cache \
		ca-certificates \
		curl \
		isync \
		python3 \
		vdirsyncer

COPY fastmail_tools.py /usr/local/bin/fastmail-tools

ENV HOME=/tmp \
	VDIRSYNCER_CONFIG=/config/vdirsyncer.conf \
	FMB_DATA=/data

USER 65534:65534
WORKDIR /data
