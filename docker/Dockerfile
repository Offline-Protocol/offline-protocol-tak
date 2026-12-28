# SPDX-License-Identifier: AGPL-3.0-only
# The gateway as a container image. Build from the repository root:
#   docker build -f docker/Dockerfile -t offline-protocol-tak .
# Multicast needs the host network (or a macvlan) to reach the phones' Wi-Fi:
#   docker run --network host -v /var/lib/op-tak:/var/lib/op-tak \
#     -v $PWD/gateway.toml:/etc/op-tak/gateway.toml:ro \
#     -e OP_TAK_STORE_KEY offline-protocol-tak
FROM python:3.12-slim-bookworm AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip wheel --no-cache-dir --wheel-dir /wheels .

FROM python:3.12-slim-bookworm
RUN useradd --system --home /var/lib/op-tak --create-home op-tak \
    && mkdir -p /etc/op-tak && chown op-tak /var/lib/op-tak
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
USER op-tak
WORKDIR /var/lib/op-tak
# 8087 TAK TCP clients, 8089 TAK TLS clients, 7878 mesh peer streams,
# 6969/udp and 17012/udp TAK multicast, 8088 status (loopback by default).
EXPOSE 8087 8089 7878 6969/udp 17012/udp
ENTRYPOINT ["op-tak-gateway"]
CMD ["run", "--config", "/etc/op-tak/gateway.toml"]
