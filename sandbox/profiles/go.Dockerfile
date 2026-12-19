RUN dnf install -y golang gcc \
    && dnf clean all \
    && GOTOOLCHAIN=auto GOBIN=/usr/local/bin go install golang.org/x/tools/gopls@v0.20.0 \
    && go clean -cache -modcache

# Pin the release archive so the image build does not fetch each linter's module graph.
RUN case "$(uname -m)" in \
        aarch64) arch=arm64; checksum=48693a98a7f4556d1117300aae240d0fe483df8d6f36dfaba56504626101a66e ;; \
        x86_64) arch=amd64; checksum=c77313a77e19b06123962c411d9943cc0d092bbec76b956104d18964e274902e ;; \
        *) exit 1 ;; \
    esac \
    && archive="golangci-lint-2.5.0-linux-$arch" \
    && curl --fail --silent --show-error --location "https://github.com/golangci/golangci-lint/releases/download/v2.5.0/$archive.tar.gz" -o /tmp/golangci-lint.tar.gz \
    && printf '%s  /tmp/golangci-lint.tar.gz\n' "$checksum" | sha256sum --check \
    && tar -xzf /tmp/golangci-lint.tar.gz -C /tmp "$archive/golangci-lint" \
    && install -m 0755 "/tmp/$archive/golangci-lint" /usr/local/bin/golangci-lint \
    && rm -rf "/tmp/$archive" /tmp/golangci-lint.tar.gz
