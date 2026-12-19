RUN dnf install -y gcc gcc-c++ make \
    && dnf clean all \
    && source="https://static.rust-lang.org/rustup/dist/$(uname -m)-unknown-linux-gnu/rustup-init" \
    && curl -fsSL "$source" -o /tmp/rustup-init \
    && curl -fsSL "$source.sha256" -o /tmp/rustup-init.sha256 \
    && (cd /tmp && sha256sum --check rustup-init.sha256) \
    && chmod +x /tmp/rustup-init \
    && RUSTUP_HOME=/opt/rustup CARGO_HOME=/opt/cargo /tmp/rustup-init -y --no-modify-path \
        --profile minimal --default-toolchain 1.91.0 --component clippy,rust-analyzer,rust-src \
    && cp -a /opt/rustup/toolchains/1.91.0-*/. /usr/local/ \
    && rm -rf /opt/rustup /opt/cargo /tmp/rustup-init /tmp/rustup-init.sha256
