FROM public.ecr.aws/lambda/microvms:al2023-minimal

RUN dnf install -y bash git-core iproute util-linux-core libseccomp nodejs22 nodejs22-npm python3.12 python3.12-pip shadow-utils tar gzip \
    && test -x /usr/sbin/ip && test -x /usr/bin/unshare \
    && python3.12 -IS -c 'import ctypes; ctypes.CDLL("libseccomp.so.2")' \
    && dnf clean all \
    && npm-22 install --global --prefix /usr/local bun@1.3.14 \
    && npm-22 cache clean --force \
    && python3.12 -m pip install --no-cache-dir 'pydantic==2.14.4' 'pydantic-ai-slim==2.79.0' 'pyte==0.8.2' \
    && ln -s /usr/bin/python3.12 /usr/local/bin/python \
    && ln -s /usr/bin/python3.12 /usr/local/bin/python3 \
    && useradd --system --user-group --create-home --shell /bin/bash cipher \
    && install -d -m 0755 /workspaces

RUN case "$(uname -m)" in \
        aarch64) checksum=374f1886be881e8e8683d7107278f7af1b6017fda75eb97de71f5783f42b0110 ;; \
        x86_64) checksum=54268ab4643c00a290a29b0086066d64b3f56236dd805ec64629a86f9bd29fd0 ;; \
        *) exit 1 ;; \
    esac \
    && archive="ripgrep-16.0.0-$(uname -m)-unknown-linux-musl" \
    && curl --fail --silent --show-error --location "https://github.com/BurntSushi/ripgrep/releases/download/16.0.0/$archive.tar.gz" --output /tmp/ripgrep.tar.gz \
    && printf '%s  /tmp/ripgrep.tar.gz\n' "$checksum" | sha256sum --check \
    && tar -xzf /tmp/ripgrep.tar.gz -C /tmp "$archive/rg" \
    && install -m 0755 "/tmp/$archive/rg" /usr/local/bin/rg \
    && rm -rf "/tmp/$archive" /tmp/ripgrep.tar.gz

# PROFILE_LAYERS

WORKDIR /opt/cipher
COPY coding_agent/ coding_agent/
USER cipher
RUN HOME=/home/cipher python3.12 -m coding_agent.microvm_image
USER root
EXPOSE 8080
CMD ["python3.12", "-m", "coding_agent.microvm_runner"]
