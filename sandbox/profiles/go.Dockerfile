RUN dnf install -y golang gcc \
    && dnf clean all \
    && GOTOOLCHAIN=auto GOBIN=/usr/local/bin go install golang.org/x/tools/gopls@v0.20.0 \
    && GOTOOLCHAIN=auto GOBIN=/usr/local/bin go install github.com/golangci/golangci-lint/v2/cmd/golangci-lint@v2.5.0 \
    && go clean -cache -modcache
