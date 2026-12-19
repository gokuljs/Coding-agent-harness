RUN dnf install -y libatomic nss nspr atk at-spi2-atk cups-libs libdrm libXcomposite libXdamage libXrandr \
        libXfixes libxkbcommon mesa-libgbm alsa-lib cairo pango dejavu-sans-fonts \
    && dnf clean all \
    && npm-22 install --global --prefix /usr/local typescript@5.9.3 typescript-language-server@4.3.4 eslint@9.39.1 \
    && npm-22 cache clean --force \
    && python3.12 -m pip install --no-cache-dir playwright==1.66.1 \
    && PLAYWRIGHT_BROWSERS_PATH=/opt/cipher-browser python3.12 -m playwright install --no-shell chromium \
    && install -d -o cipher -g cipher /home/cipher/.cache \
    && ln -s /opt/cipher-browser /home/cipher/.cache/ms-playwright
