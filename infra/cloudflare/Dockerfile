# Cloudflare runs images only from its own registry. Building this one line
# copies the image there, so IMAGE can be the same reference as on any host.
# Wrangler builds for linux/amd64, the only architecture Cloudflare runs.
ARG IMAGE
FROM ${IMAGE}
